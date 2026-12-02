"""
Batched row writer for high-volume, never-drop inserts.

An append-only stream (audit trails, access logs, event ledgers) that would
pay one INSERT per row instead buffers rows in memory and persists them in
size- or interval-triggered batches. The common write pays a list append; a
periodic background flush (or a burst that fills the batch) pays one multi-row
INSERT.

The buffer is a :class:`hyperdjango.ledger.BufferedLedger`, the same primitive
the meter engine writes billable usage through, and it carries that
primitive's three guarantees:

- a failed flush loses nothing — the whole batch goes back to the front of the
  buffer for a later flush (never retried row by row), with a short inline
  backoff so a still-down database is not hammered on every append;
- a retried flush duplicates nothing — every row carries an idempotency key,
  assigned once when it is recorded and kept across retries. A flush whose
  COMMIT succeeded but whose reply was lost is retried with the same keys, and
  a persister that writes the key into a unique column with ``ON CONFLICT DO
  NOTHING`` (:func:`hyperdjango.ledger.insert_new_rows`) turns the retry
  into a no-op instead of a second copy of every row;
- the buffer is bounded by ``max_pending``; past it the OLDEST rows are
  dropped, logged and counted in ``hyperdjango_ledger_rows_dropped_total``.

The persister is caller-supplied and model-agnostic:
``async def persist(entries: list[LedgerEntry[T]]) -> None``. Each entry is the
recorded row and its key; the persister stores ``entry.key`` in the row's
idempotency column and inserts. ``record(row)`` takes an already-built model
instance, so the writer knows nothing about the row's shape.

In-transaction safety (the invariant that motivates the whole design)
---------------------------------------------------------------------
A flush must **never** run on a database connection that is inside an open
transaction. ``record()`` is called from request handlers, and a handler may be
inside ``async with db.transaction():`` — if the size trigger flushed inline
there, a later ``ROLLBACK`` in that same block would silently destroy the entire
buffered batch, including the denial/access rows that must survive precisely
when a request fails. So an inline flush is **deferred** whenever a transaction
is active on the default database: the rows stay buffered and are drained by the
periodic background flush, which runs on a task-worker thread with its own
autocommit connection where no request transaction is ever open. Detection reads
the same per-thread / per-task transaction state the database layer itself
consults (see ``hyperdjango.query_cache`` for the sibling read-only use).

The converse is deliberate: a row recorded inside a transaction that then rolls
back is still written. An access log records that the access HAPPENED, which a
rollback of the handler's own writes does not undo.

Background-only writers
-----------------------
A writer built with ``inline_flush=False`` never flushes from ``record()``:
the recording request pays the append and nothing else — never the INSERT
round trip a due trigger would otherwise cost the one request that trips it.
Its rows are written by the periodic flush ``install()`` schedules
(``flush_background()``), the shutdown drain, and any ``flush_pending()``.
For telemetry recorded on a request path whose budget is zero synchronous
database round trips. Since ``record()`` never reads the depth, its ledger is
sharded: each recording thread appends under its own shard's lock and the
shared buffer's lock is taken once per shard-full; the periodic flush skips a
shard whose owner is appending at that instant rather than wait for it.

Dropped rows
------------
Past ``max_pending`` the ledger drops the oldest rows and counts them in
``hyperdjango_ledger_rows_dropped_total`` — a counter of THIS process since it
started. A writer built with ``persist_drops`` also tallies them and, after the
next flush that succeeds (the database is back), hands the tally to
``persist_drops`` as a :class:`DroppedRows`, so a loss is recorded where every
process's losses can be read together, over any window, after the process that
suffered it is gone. A report that fails is merged back into the tally. A
process that dies with an unreported tally loses only that tally; its counter
was never durable either.

Self-management
---------------
``install(app)`` wires the writer's own periodic flush onto the framework task
scheduler and its own drain onto the app's shutdown hook, so consumers never
babysit it. ``flush_pending()`` remains public for read-your-writes callers that
must see their own buffered rows before a query.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.clock import utc_now
from hyperdjango.database import transaction_db
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.ledger import SHARD_ROWS_MAX, BufferedLedger, LedgerEntry
from hyperdjango.logging import logger
from hyperdjango.tasks import TaskQueue, TaskScheduler
from hyperdjango.tasks import task as _task

# Sane defaults: a quarter-second bounds staleness for readers while keeping the
# batch large enough that a busy stream amortizes the INSERT cost well.
DEFAULT_FLUSH_INTERVAL = 0.25
DEFAULT_FLUSH_BATCH = 500
# Buffer cap as a multiple of the batch size when the caller doesn't set one.
# Generous enough to ride out a transient DB outage without dropping audit rows,
# bounded enough that a persistent outage can't grow the buffer without limit.
DEFAULT_MAX_PENDING_FACTOR = 40
# flush_pending's wait on flushes in flight on OTHER threads/loops polls the
# counter at this cadence — cheap enough to stay responsive, coarse enough to
# not spin (the wait ends when the concurrent INSERT round-trip completes).
INFLIGHT_POLL_SECONDS = 0.005
# The longest flush_pending waits on another thread's flush. A persist is one
# database round trip with the driver's own statement and socket bounds, so
# this is a backstop, not a tuning knob: past it the reader returns and says so
# rather than waiting on a flush that is never going to report back.
INFLIGHT_WAIT_SECONDS = 30.0
# One drain, then at most one more round for rows a FAILED concurrent flush
# re-buffered during the wait. A still-failing database won't be cured by more
# rounds — the periodic flush is the retry path.
READ_YOUR_WRITES_ROUNDS = 2


def _default_db_in_transaction() -> bool:
    """True iff a framework transaction is CURRENTLY open on this thread/task
    — on the default database or any handle this flow opened one on.

    Delegates to :func:`~hyperdjango.database.transaction_db`, the one
    definition of "inside a transaction" across the framework. A flow in no
    transaction, with no default database installed, has no transaction a
    flush could be inside.
    """
    return transaction_db() is not None


@dataclass(frozen=True, slots=True)
class DroppedRows:
    """Rows a writer's bound dropped between two durable reports: how many,
    and the first and last drop's instants. Handed to the writer's
    ``persist_drops`` after a flush that succeeded."""

    ledger: str
    rows: int
    first_at: datetime
    last_at: datetime


class BatchWriter[T]:
    """In-memory batch + trigger-based flush for a stream of model rows.

    Free-threading (3.14t): the rows live in a :class:`BufferedLedger`, whose
    lock guards every mutation; the persist round-trip runs OUTSIDE it so
    concurrent recorders never serialize on database latency. The trigger
    state (last flush, inline backoff) has its own small lock.
    """

    def __init__(
        self,
        persist: Callable[[list[LedgerEntry[T]]], Awaitable[None]],
        *,
        flush_batch: int = DEFAULT_FLUSH_BATCH,
        flush_interval_seconds: float = DEFAULT_FLUSH_INTERVAL,
        name: str = "batch",
        in_transaction: Callable[[], bool] | None = None,
        max_pending: int | None = None,
        inline_flush: bool = True,
        persist_drops: Callable[[DroppedRows], Awaitable[None]] | None = None,
    ):
        self._persist = persist
        # Where rows the bound dropped are reported durably, after the next
        # flush that succeeds (see "Dropped rows" in the module docstring).
        self._persist_drops = persist_drops
        self._drop_rows = 0
        self._drop_first: datetime | None = None
        self._drop_last: datetime | None = None
        # False: record() only appends; the periodic flush writes (see the
        # module docstring, "Background-only writers").
        self._inline_flush = inline_flush
        self._flush_batch = flush_batch
        self._flush_interval = flush_interval_seconds
        self._name = name
        # Swappable for tests; defaults to the real default-database detector.
        self._in_transaction = in_transaction or _default_db_in_transaction
        self._ledger: BufferedLedger[T] = BufferedLedger(
            name,
            max_rows=(
                max_pending
                if max_pending is not None
                else flush_batch * DEFAULT_MAX_PENDING_FACTOR
            ),
            # Background-only: record() never reads the depth, so each
            # recording thread appends to its own shard (one lock no other
            # thread takes) and the shared buffer's lock is taken once per
            # shard-full, not once per row. An inline writer reads the exact
            # depth on every append for its size trigger, so it stays unsharded.
            shard_rows=0 if inline_flush else min(SHARD_ROWS_MAX, flush_batch),
            on_dropped=self._note_dropped,
        )
        self._lock = threading.Lock()
        self._last_flush = time.monotonic()
        self._scheduler = None  # set by install()
        # After a failed flush the rows are re-buffered; suppress INLINE
        # record()-triggered re-flushes until this monotonic deadline so a
        # still-down DB isn't hammered on every subsequent append. The periodic
        # background flush (flush_pending) is the throttled retry path and
        # ignores this suppression.
        self._suppress_inline_until = 0.0

    def _due(self, depth: int, now: float) -> bool:
        return (
            depth >= self._flush_batch or now - self._last_flush >= self._flush_interval
        )

    async def record(self, row: T) -> None:
        """Buffer one row; flush inline when the batch or interval trigger trips
        AND no request transaction is open on the default database.

        When a transaction IS open the flush is deferred (the row stays
        buffered): flushing on that connection would let a later rollback
        destroy the whole batch. The periodic background flush installed by
        ``install()`` drains the buffer on a clean connection.
        """
        depth = self._ledger.append(row)
        if not self._inline_flush:
            return
        now = time.monotonic()
        with self._lock:
            due = self._due(depth, now)
            suppressed = now < self._suppress_inline_until
        # Back off inline re-flush attempts after a recent failure so a still-down
        # DB isn't hammered on every append; the periodic flush retries instead.
        if not due or suppressed:
            return
        # A flush is due — pay the transaction-detection cost only now (rare:
        # once per batch or interval), not on every append.
        if self._in_transaction():
            return
        await self._flush_once()

    async def _flush_once(self, *, complete: bool = True) -> None:
        """Take everything buffered and write it; on failure it stays buffered.
        ``complete=False`` leaves a recording thread's shard whose lock its
        owner holds at that instant (see :meth:`flush_background`)."""
        with self._lock:
            self._last_flush = time.monotonic()
        try:
            await self._ledger.flush(self._persist, complete=complete)
        # blind-except: a flush must never fail the request that tripped it. The
        # ledger has already put the whole batch back, keys unchanged, so the
        # retry cannot duplicate what a lost reply may have committed. Inline
        # re-flushes are suppressed briefly so appends don't re-drive the doomed
        # INSERT; the periodic flush is the retry path.
        except Exception as exc:
            now = time.monotonic()
            with self._lock:
                self._suppress_inline_until = now + self._flush_interval
                self._last_flush = now
            logger.error(
                "{name} batch flush failed ({err}); the batch is re-buffered for retry",
                name=self._name,
                err=exc,
            )
            return
        await self._report_drops()

    def _note_dropped(self, rows: int) -> None:
        """The ledger dropped ``rows`` at its bound: tally them for the next
        durable report (called by the ledger, outside its lock)."""
        now = utc_now()
        with self._lock:
            self._drop_rows += rows
            if self._drop_first is None:
                self._drop_first = now
            self._drop_last = now

    async def _report_drops(self) -> None:
        """Hand the tally of dropped rows to ``persist_drops`` — after a flush
        that succeeded, so the database is there to take it. A report that
        fails is merged back and reported with the next one."""
        if self._persist_drops is None:
            return
        with self._lock:
            rows, first, last = self._drop_rows, self._drop_first, self._drop_last
            if rows == 0 or first is None or last is None:
                return
            self._drop_rows = 0
            self._drop_first = self._drop_last = None
        try:
            await self._persist_drops(DroppedRows(self._name, rows, first, last))
        # blind-except: as the flush above — reporting a loss must never fail
        # the flush that preceded it; the tally is put back for the next one.
        except Exception as exc:
            with self._lock:
                self._drop_rows += rows
                held = self._drop_first
                self._drop_first = first if held is None else min(held, first)
                self._drop_last = max(self._drop_last or last, last)
            logger.error(
                "{name}: {rows} dropped row(s) could not be recorded ({err}); "
                "kept for the next flush",
                name=self._name,
                rows=rows,
                err=exc,
            )

    def dropped_unreported(self) -> int:
        """Rows the bound dropped that no successful report has recorded yet."""
        with self._lock:
            return self._drop_rows

    async def flush_pending(self) -> None:
        """Drain everything buffered AND wait out flushes already in flight.
        Called by the periodic flush, at shutdown, and before a read that must
        see its own writes.

        Read-your-writes needs both halves: draining only this buffer would
        return early when a concurrent flusher (an inline record() trigger or
        the periodic task on another thread) swapped the batch out moments ago
        and is still mid-INSERT — the reader would then query the table before
        rows it already caused were committed. So after draining, wait until no
        flush is in flight anywhere; if a FAILED concurrent flush re-buffered
        its rows during that wait, drain once more (bounded — a still-failing
        database is the periodic flush's problem, not the reader's).

        Honors the same in-transaction guard as ``record()``: if called from
        inside an open transaction the rows stay buffered rather than risking a
        rollback destroying them (a read endpoint is not normally inside a
        transaction, so read-your-writes is unaffected in practice). The
        periodic flush and shutdown drain run outside any request transaction,
        so the guard passes and the buffer empties.
        """
        if self._in_transaction():
            return
        for _ in range(READ_YOUR_WRITES_ROUNDS):
            await self._flush_once()
            deadline = time.monotonic() + INFLIGHT_WAIT_SECONDS
            while self._ledger.inflight() > 0:
                if time.monotonic() >= deadline:
                    logger.error(
                        "{name}: a concurrent flush has not settled after {s}s; "
                        "returning without read-your-writes",
                        name=self._name,
                        s=INFLIGHT_WAIT_SECONDS,
                    )
                    return
                await asyncio.sleep(INFLIGHT_POLL_SECONDS)
            if self._ledger.depth() == 0:
                return

    async def flush_background(self) -> None:
        """The periodic flush: write what is buffered, without waiting on a
        recording thread.

        A background-only writer's rows sit in each recording thread's
        shard until it spills; a complete take waits for every shard's
        lock, and a lock its owner re-takes a microsecond after releasing it
        is handed over only after about a millisecond — per shard, with the
        ledger lock held, so every recording thread that fills its shard
        meanwhile waits behind the flusher. This take skips a shard whose
        owner holds its lock at that instant: those rows are written by the
        owner's own spill or the next flush. Read-your-writes and the
        shutdown drain use :meth:`flush_pending`, which takes everything.
        Honors the in-transaction guard as ``record()`` does.
        """
        if self._in_transaction():
            return
        await self._flush_once(complete=self._ledger.shard_rows == 0)

    def pin_process_lifetime(self) -> None:
        """Declare this writer the process's own, and pin it with its ledger.

        Every recording request calls ``record`` on the one module-level
        writer, and each call binds the writer as ``self`` and reads its
        ledger — two references taken and dropped on counts every recording
        thread shares (free-threading rule 1; the same reason
        ``MeterEngine.pin_process_lifetime`` exists). Called by the module
        that owns a process's writer, never by the constructor, so a writer
        a test builds and drops is freed like any other object. Idempotent.
        """
        immortal(self)
        immortal(self._ledger)

    def pending_count(self) -> int:
        """Number of rows currently buffered (test/observability helper)."""
        return self._ledger.depth()

    def install(self, app, *, scheduler=None) -> None:
        """Register the periodic flush and shutdown drain on the app's lifecycle.

        The periodic flush fires every ``flush_interval_seconds`` seconds on the
        framework task scheduler. It runs on a task-worker thread with its own
        loop and its own autocommit database connection — no request transaction
        is ever open there, so the flush lands safely and drains any rows that
        ``record()`` deferred because a transaction was active.

        Pass an existing ``scheduler`` (a ``hyperdjango.tasks.TaskScheduler``) to
        reuse the app's scheduler thread; omit it and the writer creates and
        owns a dedicated scheduler, starting it on app startup. Either way the
        shutdown hook stops the owned scheduler (if any) and drains the buffer.
        """
        writer = self

        async def _flush_batch_writer() -> None:
            await writer.flush_background()

        # Distinct name per writer so the scheduler's logging AND the task
        # queue's per-function circuit breaker / logs don't conflate two writers.
        # TaskDecorator.delay enqueues the INNER function and the queue keys its
        # circuit breaker and logs on ITS __name__ — so the plain function must be
        # renamed BEFORE decorating; renaming the wrapper alone leaves every
        # writer showing as "_flush_batch_writer" queue-side.
        _flush_batch_writer.__name__ = f"flush_{self._name}"
        owns_scheduler = scheduler is None
        if owns_scheduler:
            # Per process by design: each process flushes the rows it
            # buffered, on a queue and scheduler of the writer's own.
            own_queue = TaskQueue(workers=1, per_process=True)
            _flush_batch_writer = _task(_flush_batch_writer, queue=own_queue)
            sched = TaskScheduler(own_queue, per_process=True)
        else:
            _flush_batch_writer = _task(_flush_batch_writer)
            sched = scheduler
        sched.add(
            _flush_batch_writer,
            every_seconds=self._flush_interval,
            max_active_runs=1,
        )
        self._scheduler = sched

        if owns_scheduler:

            @app.on_startup
            async def _start_batch_writer() -> None:
                sched.start()

        # After the task drain: a task still draining may record through this
        # writer, and its rows must be in the last flush.
        @app.on_shutdown(after_task_drain=True)
        async def _drain_batch_writer() -> None:
            if owns_scheduler:
                sched.stop()
            await writer.flush_pending()


pin_class(BatchWriter)


pin_class(BatchWriter)


# Every recording request calls a method of a process writer: free-threading
# rule 5 (the class and the functions its methods are).
pin_class(BatchWriter)
