"""The buffered ledger: one write-behind primitive for rows that must not be lost.

Two subsystems buffer rows in memory and persist them in batches off the
request path — :class:`hyperdjango.batchwriter.BatchWriter` (audit and access
logs) and :class:`hyperdjango.metering.MeterEngine` (billable usage). Both need
the same three guarantees, and each had implemented a different subset of them:

1. **A failed write loses nothing.** A flush takes a batch out of the buffer
   and persists it. If the write raises, the batch goes back to the FRONT of
   the buffer, in order, for the next flush. The meter engine used to take the
   batch and, on any exception, simply drop it: one database blip deleted
   billable usage.

2. **A retried write duplicates nothing.** "The write raised" does not mean
   "the write did not happen": the COMMIT can succeed and the reply be lost.
   Re-buffering then writes the batch twice. So every row carries an
   idempotency key, assigned once when it enters the buffer and kept across
   retries; the persister writes it into a unique column with
   ``ON CONFLICT DO NOTHING``, so a re-flush of an already-committed row is a
   no-op at the database. The batch writer used to re-buffer on any exception
   with no key, so a lost reply duplicated every row in the batch.

3. **The buffer is bounded, and what the bound costs is counted.** A database
   that stays down cannot be allowed to grow the buffer until the process
   dies. Past ``max_rows`` the OLDEST rows are dropped — counted, row for row,
   in ``hyperdjango_ledger_rows_dropped_total{ledger}`` (and handed to the
   owner's ``on_dropped``), never silently.

Keys are ``<nonce>.<shard>.<sequence>``: a random per-ledger nonce drawn once
when the ledger is built, the number of the shard the row entered through, and
that shard's own sequence number. Unique across processes and restarts without
a round trip, and the append pays one integer increment for it. A caller that
already has a natural key (a request id, an upstream event id) passes it
instead.

The shared buffer
-----------------
The shared buffer is a deque of CHUNKS — lists of rows in append order — and a
row count. A spill or a drain moves a shard's whole list in as one chunk, a
re-buffered batch goes back as one chunk at the front, and an unsharded append
extends the last chunk up to :data:`SHARD_ROWS_MAX` rows. Dropping the oldest
rows at the bound pops whole chunks off the front (and slices at most one),
so a drop costs the rows it drops, never the depth of the buffer: a list
trimmed from the front moved every row behind the cut, under the ledger lock,
on the recording thread whose spill passed the bound.

When the bound is reached the ledger logs ONE line for the whole outage (an
ERROR when it starts dropping) and one when a committed write leaves it below
the bound again (a WARNING with the rows lost in between); the rows in
between are counted, not logged. A second outage starting within
:data:`DROP_LOG_INTERVAL_SECONDS` of the last line is not logged at all; its
rows are carried into the next line that is. A database that is down puts
every recording thread through the drop path; one log line per spill there was
one ERROR record per shard-full of requests.

Shards
------
A ledger built with ``shard_rows`` gives every thread that appends to it a
SHARD of its own: a short list, a lock only the owner and a drain ever take,
a key sequence and — when the owner keeps one — its own slice of the derived
view. The shard is found through a native thread slot (a dict of this thread's
shards, keyed by ledger), so an append touches nothing another thread touches:
no shared lock, no shared list, no shared counter. The meter engine appends
once per metered request from every worker thread; with one lock and one list
for all of them the append ran at a tenth of the machine's control at
twenty-four threads.

A shard holds at most ``shard_rows`` rows (capped at :data:`SHARD_ROWS_MAX`).
The append that fills it SPILLS the shard into the shared buffer, under the
ledger lock — so the lock is taken once per ``shard_rows`` appends, not once
per append — and the bound is applied there. Nothing is dropped at a shard: a
full shard spills, and only the shared buffer, past ``max_rows``, drops. The
depth an append reports is the shared depth this thread saw at its last spill
plus its own shard's rows; it is what a backpressure decision reads, and it is
at most one spill late.

:meth:`BufferedLedger.take` takes the oldest rows of the shared buffer. When
the shared buffer cannot fill the batch it first drains the shards into it, in
the order they were opened, each in its own append order. Re-buffered rows
are already at the front, so a failed batch is still retried first. A
``complete`` take (the default) waits for every shard's lock, so every row
appended before the take began is in the batch or behind it; a take with
``complete=False`` — what a background drain makes — skips a shard whose owner
holds its lock at that instant. That owner is appending, and its rows arrive
by its own spill, or by the next take. The one drainer beside twenty-four
recording threads spent more than half its time parked on the locks it
visited: a lock an owner re-takes a microsecond after it releases it is handed
to a waiter only once the waiter has waited about a millisecond, so every
visit to a busy shard cost that millisecond.

A ledger without ``shard_rows`` (the batch writer, whose flush trigger reads
an exact depth on every append) appends straight to the shared buffer under
the ledger lock.

The derived view
----------------
An owner that keeps a view of what is buffered — the meter engine's
per-account pending usage, which a quota reads — passes ``view_factory``. Every
shard gets a view of its own, and the ledger calls ``view.fold_in(row)`` when
a row enters that shard and ``view.fold_out(rows)`` when rows leave for good
(their write committed, or they were dropped at the bound). A row is folded
out of the view of the shard it ENTERED through, whatever list it has moved to
since — the row carries its shard's index — so the +1 and the -1 of one row
land in the same view, in that order: the +1 is taken with the append, and the
row cannot be taken, written or dropped before it is in a list. The sum of all
the views (:meth:`BufferedLedger.views`) is "everything not yet durable", and a
retried row is counted once.

The two folds take DIFFERENT locks: ``fold_in`` runs under the shard's append
lock, which its owner takes on every append, and ``fold_out`` under the
shard's ``out_lock``, which no append takes — so a flush settling a batch never
waits on, or holds out, the thread that is recording. A view therefore keeps
what comes in and what goes out in separate state, each written by one side
(see :class:`LedgerView`). When a view has grown, ``fold_in`` asks for
:meth:`LedgerView.compact`, which the ledger runs under both locks: the one
moment both sides are still, when state nothing is pending on can go.

Each view may be READ without either lock; a reader that needs a row's +1 to
be visible orders itself after the append by a lock of its own (the meter
engine's reservation lock) rather than by taking twenty-four shard locks.
:meth:`BufferedLedger.settled` counts committed settles, for a reader that has
to know whether a write landed while it was reading elsewhere.

Lock order is ledger lock, then a shard's append lock, then its out lock.
Nothing takes them in any other order, and the out lock is never held while
another lock is taken.

Threads live for the serve: a shard is opened once per thread per ledger and
never closed. A thread that ends leaves its shard registered; the next take
drains it like any other.
"""

import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from hyperdjango.database import Database, get_db
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.models import Model
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.native._crypto import token_hex
from hyperdjango.query import insert_returning_columns
from hyperdjango.query_cache import get_query_cache, invalidate_or_defer
from hyperdjango.sqlident import qi
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import thread_slot
from hyperdjango.validation.core.model import owned_store
from hyperdjango.where import BindValue

__all__ = [
    "DROP_LOG_INTERVAL_SECONDS",
    "SHARD_ROWS_MAX",
    "BufferedLedger",
    "LedgerEntry",
    "LedgerShard",
    "LedgerView",
    "insert_new_rows",
]

#: The most rows one thread's shard holds before it spills into the shared
#: buffer, and the most an unsharded append puts in one chunk of it. A spill
#: takes the ledger lock once for this many appends; a larger shard buys little
#: more and hides more rows from the depth a backpressure decision reads.
SHARD_ROWS_MAX = 256

#: The shortest time between two outages' log lines. An outage that starts
#: sooner after the last line is counted and carried into the next line.
DROP_LOG_INTERVAL_SECONDS = 60.0

#: This thread's shards, one per sharded ledger it has appended to: a plain
#: dict keyed by the ledger, which no other thread ever reads.
_SHARDS_SLOT: int = thread_slot("ledger.shards")

# Label values are ledger names, chosen by code when a ledger is built (one per
# meter engine, one per batch writer) — never by traffic — so the series count
# is bounded by the application's own construction.
_rows_dropped = _tel_metrics.CounterVec(
    "hyperdjango_ledger_rows_dropped_total",
    "Buffered rows dropped because the ledger reached its bound. Non-zero "
    "means rows were lost: the database stayed down longer than the buffer "
    "could hold",
    label_names=("ledger",),
)
_rows_rebuffered = _tel_metrics.CounterVec(
    "hyperdjango_ledger_rows_rebuffered_total",
    "Rows returned to the buffer after a failed write, to be retried",
    label_names=("ledger",),
)
_rows_committed = _tel_metrics.CounterVec(
    "hyperdjango_ledger_rows_committed_total",
    "Rows whose write committed and which left the buffer",
    label_names=("ledger",),
)


class LedgerView[R](Protocol):
    """An owner's derived view of the rows buffered through one shard.

    ``fold_in`` and ``fold_out`` run under different locks and may run at the
    same time, on different threads: what each writes must be state the other
    does not write (a view keeps what came in and what went out apart, and a
    reader combines them).
    """

    def fold_in(self, row: R) -> bool:
        """Count ``row`` in. Called under the shard's append lock, once per
        row, as the row enters the shard. Returns whether the view wants
        :meth:`compact` run now."""

    def fold_out(self, rows: list[R]) -> None:
        """Count ``rows`` out — every one of them was folded in, and none has
        been folded out. Called under the shard's out lock, once per run of
        rows leaving together, so a view can apply one change per thing it
        counts rather than one per row."""

    def compact(self) -> None:
        """Drop state nothing is pending on. Called under BOTH of the shard's
        locks, when :meth:`fold_in` asked for it."""


pin_class(LedgerView)


@dataclass(slots=True, eq=False)
class LedgerShard[R]:
    """One thread's slice of a ledger: its rows, keys and view.

    Written by its owner thread under ``lock``; a spill and a take take the
    same lock to move its rows. Rows leaving for good are folded out of its
    view under ``out_lock``, which the owner's append never takes. ``seen`` is
    the shared depth at this shard's last spill or drain — what the owner adds
    its own rows to when it reports a depth. Index 0 is the ledger's own shard:
    the one ``new_key`` and an unsharded append draw from.

    A caller that appends from one thread many times may hold its shard
    (:meth:`BufferedLedger.shard`) and call :meth:`append` on it: that path
    reads only the shard, where :meth:`BufferedLedger.append` also reads the
    ledger — a shared object whose reference count every appending thread
    would write.
    """

    index: int
    prefix: str
    capacity: int
    view: LedgerView[R] | None
    ledger: BufferedLedger[R]
    lock: threading.Lock = field(default_factory=threading.Lock)
    out_lock: threading.Lock = field(default_factory=threading.Lock)
    entries: list[LedgerEntry[R]] = field(default_factory=list)
    seq: int = 0
    seen: int = 0

    def append(self, row: R, key: str | None = None) -> int:
        """Buffer one row through this shard; return the depth now pending
        (the shared depth last seen plus this shard's rows). Call it only
        from the thread the shard belongs to."""
        with self.lock:
            if key is None:
                seq = self.seq + 1
                self.seq = seq
                key = f"{self.prefix}{seq}"
            entries = self.entries
            entries.append(LedgerEntry(key, row, self.index))
            view = self.view
            if view is not None and view.fold_in(row):
                with self.out_lock:
                    view.compact()
            held = len(entries)
        if held < self.capacity:
            return self.seen + held
        return self.ledger._spill(self)


pin_class(LedgerShard)


@dataclass(slots=True, init=False)
class LedgerEntry[R]:
    """One buffered row, the key that identifies it across retries, and the
    index of the shard it entered through (whose view it is folded out of).

    Built on every append, which is a request path, so the constructor is
    written rather than generated: a generated one reads closure cells every
    constructing thread shares (``tests/test_hot_dataclass_shape.py``). The
    shard is named by its index, not referenced: a reference would be written
    by the owner on every append and released by the flushing thread on every
    settle — one reference count, two threads, every row.
    """

    key: str
    row: R
    origin: int

    def __init__(self, key: str, row: R, origin: int = 0) -> None:
        self.key = key
        self.row = row
        self.origin = origin


pin_class(LedgerEntry)


@dataclass(slots=True, frozen=True)
class _DropNotice:
    """One log line about the bound, decided under the ledger lock and
    written outside it. ``started``: the ledger began dropping; otherwise it
    recovered, having dropped ``rows`` since it began. ``carried``: rows lost
    in earlier outages too short after a logged one to be logged themselves."""

    started: bool
    rows: int
    carried: int


@dataclass(slots=True, eq=False)
class BufferedLedger[R]:
    """A bounded, keyed, retry-safe write-behind buffer.

    Free-threaded: the shared buffer is guarded by one plain lock and the
    persist round trip runs outside it, so appenders never wait on database
    latency. With ``shard_rows`` an append takes only its own thread's shard
    lock (see the module docstring). Identity-hashed (``eq=False``): a thread
    finds its shard of this ledger by the ledger itself.

    ``on_dropped`` is told how many rows each drop at the bound lost, beside
    the ledger's own counter — an owner's metric of its own.
    """

    name: str
    max_rows: int
    view_factory: Callable[[], LedgerView[R]] | None = None
    shard_rows: int = 0
    on_dropped: Callable[[int], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _chunks: deque[list[LedgerEntry[R]]] = field(default_factory=deque)
    _count: int = 0
    _nonce: str = field(default_factory=lambda: token_hex(12))
    _inflight: int = 0
    _settled: int = 0
    _sharded: bool = False
    _home: LedgerShard[R] | None = None
    _shards: tuple[LedgerShard[R], ...] = ()
    _views: tuple[LedgerView[R], ...] = ()
    # The bound's outage state, under ``_lock`` (see the module docstring).
    _dropping: bool = False
    _outage_rows: int = 0
    _outage_logged: bool = False
    _carried_rows: int = 0
    _last_drop_line: float = float("-inf")

    def __post_init__(self) -> None:
        if self.max_rows < 1:
            raise ValueError(
                f"ledger {self.name!r}: max_rows must be at least 1, got "
                f"{self.max_rows}"
            )
        if self.shard_rows < 0:
            raise ValueError(
                f"ledger {self.name!r}: shard_rows must not be negative, got "
                f"{self.shard_rows}"
            )
        self._sharded = self.shard_rows > 0
        self._home = self._new_shard_locked(0)

    # ── keys ──────────────────────────────────────────────────────────────

    def new_key(self) -> str:
        """A key no other row of any ledger has, without a round trip."""
        home = self._home
        with home.lock:
            home.seq += 1
            return f"{home.prefix}{home.seq}"

    # ── producer side ─────────────────────────────────────────────────────

    def append(self, row: R, key: str | None = None) -> int:
        """Buffer one row; return the depth now pending.

        Sharded, the depth is the shared depth this thread last saw plus its
        own shard's rows (see the module docstring). Past ``max_rows`` the
        oldest rows are dropped and counted.
        """
        if not self._sharded:
            return self._append_shared(row, key)
        shards = _tls_get(_SHARDS_SLOT)
        shard = shards.get(self) if shards is not None else None
        if shard is None:
            shard = self._open_shard(shards)
        return shard.append(row, key)

    def shard(self) -> LedgerShard[R] | None:
        """This thread's shard of a sharded ledger, opened on first use;
        ``None`` for an unsharded one. See :class:`LedgerShard`."""
        if not self._sharded:
            return None
        shards = _tls_get(_SHARDS_SLOT)
        shard = shards.get(self) if shards is not None else None
        if shard is None:
            shard = self._open_shard(shards)
        return shard

    def depth(self) -> int:
        """Rows buffered and not currently being written."""
        with self._lock:
            return self._count + sum(len(s.entries) for s in self._shards)

    def inflight(self) -> int:
        """Batches taken by a flush whose write has not settled yet."""
        with self._lock:
            return self._inflight

    def views(self) -> tuple[LedgerView[R], ...]:
        """Every shard's view, the ledger's own first. Their sum is what is
        buffered or in flight and not yet durable."""
        return self._views

    def settled(self) -> int:
        """How many batches have settled as committed. It moves BEFORE their
        rows are folded out of the views."""
        return self._settled

    # ── consumer side ─────────────────────────────────────────────────────

    def take(
        self, limit: int | None = None, *, complete: bool = True
    ) -> list[LedgerEntry[R]]:
        """Remove up to ``limit`` of the oldest rows for one write.

        When the shared buffer holds fewer than ``limit`` rows, every shard is
        drained into it first (in the order the shards were opened), so the
        batch is the re-buffered rows, then the spilled and drained rows in
        their order. ``complete=False`` skips a shard whose owner holds its
        lock at that instant (see the module docstring); the default waits for
        it. The caller MUST hand the batch back to :meth:`settle`, whatever
        the write did. An empty batch needs no settling.
        """
        dropped: list[list[LedgerEntry[R]]] = []
        notice: _DropNotice | None = None
        with self._lock:
            if self._sharded and (limit is None or self._count < limit):
                self._drain_shards_locked(complete)
                dropped = self._trim_locked()
                if dropped:
                    notice = self._note_dropped_locked()
            batch = self._take_locked(limit)
        if dropped:
            self._dropped(dropped, notice)
        return batch

    def settle(self, batch: list[LedgerEntry[R]], *, committed: bool) -> None:
        """Close out one taken batch.

        Committed: the rows are durable; they leave the ledger for good, and
        each is folded out of the view of the shard it entered through.
        Not committed: they go back to the front of the buffer, in order, for
        the next flush — their keys unchanged, so a write that DID commit
        before the failure was reported is a no-op when it is retried — and
        they stay counted where they are.
        """
        dropped: list[list[LedgerEntry[R]]] = []
        notice: _DropNotice | None = None
        with self._lock:
            self._inflight -= 1
            if committed:
                # Before the folds: a reader that sees a row gone from the
                # views sees the settle count moved.
                self._settled += 1
                if self._dropping and self._count < self.max_rows:
                    notice = self._note_recovered_locked()
            elif batch:
                # A copy: the caller still holds ``batch``, and the chunk is
                # the ledger's to extend and slice from here on.
                self._chunks.appendleft(list(batch))
                self._count += len(batch)
                dropped = self._trim_locked()
                if dropped:
                    notice = self._note_dropped_locked()
        if committed:
            self._fold_out(batch)
            _rows_committed.inc_tuple((self.name,), len(batch))
            if notice is not None:
                self._log_notice(notice)
            return
        _rows_rebuffered.inc_tuple((self.name,), len(batch))
        if dropped:
            self._dropped(dropped, notice)

    async def flush(
        self,
        persist: Callable[[list[LedgerEntry[R]]], Awaitable[None]],
        *,
        limit: int | None = None,
        complete: bool = True,
    ) -> list[LedgerEntry[R]]:
        """Take one batch, persist it, settle it. Returns the batch written.

        A write that raises settles the batch as not committed — it is back in
        the buffer — and the exception propagates to the caller, which decides
        whether a failed flush is an error (a read that needs the rows durable)
        or something to log and retry (a background flusher).
        """
        batch = self.take(limit, complete=complete)
        if not batch:
            return batch
        try:
            await persist(batch)
        except BaseException:
            self.settle(batch, committed=False)
            raise
        self.settle(batch, committed=True)
        return batch

    # ── internals ─────────────────────────────────────────────────────────

    def _new_shard_locked(self, index: int) -> LedgerShard[R]:
        """Build and register shard ``index``. Caller holds the lock (or is
        the constructor)."""
        factory = self.view_factory
        shard: LedgerShard[R] = LedgerShard(
            index,
            f"{self._nonce}.{index}.",
            max(1, min(self.shard_rows, SHARD_ROWS_MAX)),
            factory() if factory is not None else None,
            self,
        )
        # Republished whole, so a reader holding the old tuple iterates a
        # tuple nobody mutates.
        self._shards = (*self._shards, shard)
        if shard.view is not None:
            self._views = (*self._views, shard.view)
        return shard

    def _open_shard(
        self, shards: dict[BufferedLedger[R], LedgerShard[R]] | None
    ) -> LedgerShard[R]:
        """This thread's first append to this ledger: open its shard."""
        if shards is None:
            shards = {}
            _tls_set(_SHARDS_SLOT, shards)
        with self._lock:
            shard = self._new_shard_locked(len(self._shards))
            shard.seen = self._count
        shards[self] = shard
        return shard

    def _append_shared(self, row: R, key: str | None) -> int:
        """An unsharded append: onto the last chunk of the shared buffer."""
        home = self._home
        notice: _DropNotice | None = None
        with self._lock:
            with home.lock:
                if key is None:
                    home.seq += 1
                    key = f"{home.prefix}{home.seq}"
                entry = LedgerEntry(key, row, 0)
                view = home.view
                if view is not None and view.fold_in(row):
                    with home.out_lock:
                        view.compact()
            chunks = self._chunks
            if chunks and len(chunks[-1]) < SHARD_ROWS_MAX:
                chunks[-1].append(entry)
            else:
                chunks.append([entry])
            self._count += 1
            dropped = self._trim_locked()
            if dropped:
                notice = self._note_dropped_locked()
            depth = self._count
        if dropped:
            self._dropped(dropped, notice)
        return depth

    def _spill(self, shard: LedgerShard[R]) -> int:
        """Move a full shard onto the shared buffer; return the shared depth."""
        notice: _DropNotice | None = None
        with self._lock:
            with shard.lock:
                moved = shard.entries
                shard.entries = []
            if moved:
                self._chunks.append(moved)
                self._count += len(moved)
            dropped = self._trim_locked()
            if dropped:
                notice = self._note_dropped_locked()
            depth = self._count
            shard.seen = depth
        if dropped:
            self._dropped(dropped, notice)
        return depth

    def _drain_shards_locked(self, complete: bool) -> None:
        """Move every shard's rows onto the shared buffer, one chunk each.
        Caller holds the ledger lock. Without ``complete``, a shard whose
        lock is held right now is left for its owner's spill or the next
        take — and one that looks empty is not visited at all.

        Whether a shard's list moves is decided ONCE, under its lock, by the
        count of rows it held there. A list found empty stays the shard's,
        and its owner goes on appending to it the moment the lock is released;
        reading it again after the release found that owner's new row and
        moved the shard's own list into the shared buffer while the shard
        still held it. Every row the owner appended after that went into a
        list that was already a chunk — or a taken batch — under no lock the
        drain or the flush takes: written and folded out of the view before
        its own fold-in had run (the view read below zero), and then drained
        a second time with the list and folded out twice. A quota decision
        that summed the view then subtracted usage the database already
        counted, and let the cap through by as much."""
        chunks = self._chunks
        moved_rows = 0
        for shard in self._shards:
            lock = shard.lock
            if complete:
                lock.acquire()
            elif not shard.entries or not lock.acquire(blocking=False):
                continue
            try:
                moved = shard.entries
                held = len(moved)
                if held:
                    shard.entries = []
            finally:
                lock.release()
            if held:
                chunks.append(moved)
                moved_rows += held
        self._count += moved_rows

    def _take_locked(self, limit: int | None) -> list[LedgerEntry[R]]:
        chunks = self._chunks
        count = self._count
        if not count:
            batch: list[LedgerEntry[R]] = []
        elif limit is None or limit >= count:
            if len(chunks) == 1:
                batch = chunks.pop()
            else:
                batch = []
                for chunk in chunks:
                    batch.extend(chunk)
                chunks.clear()
            self._count = 0
        else:
            batch = []
            need = limit
            while need:
                chunk = chunks[0]
                if len(chunk) <= need:
                    chunks.popleft()
                    batch.extend(chunk)
                    need -= len(chunk)
                else:
                    batch.extend(chunk[:need])
                    del chunk[:need]
                    need = 0
            self._count = count - limit
        if self._sharded:
            left = self._count
            for shard in self._shards:
                shard.seen = left
        if batch:
            self._inflight += 1
        return batch

    def _trim_locked(self) -> list[list[LedgerEntry[R]]]:
        """Remove the oldest rows past ``max_rows``; return them, in chunks.
        Caller holds the lock, and hands the result to :meth:`_dropped` after
        releasing it. Whole chunks are popped; at most one is sliced."""
        excess = self._count - self.max_rows
        if excess <= 0:
            return []
        self._count -= excess
        self._outage_rows += excess
        chunks = self._chunks
        dropped: list[list[LedgerEntry[R]]] = []
        while excess:
            chunk = chunks[0]
            if len(chunk) <= excess:
                chunks.popleft()
                dropped.append(chunk)
                excess -= len(chunk)
            else:
                dropped.append(chunk[:excess])
                del chunk[:excess]
                excess = 0
        return dropped

    def _note_dropped_locked(self) -> _DropNotice | None:
        """A drop happened. The first of an outage is logged, unless the last
        line was less than :data:`DROP_LOG_INTERVAL_SECONDS` ago."""
        if self._dropping:
            return None
        self._dropping = True
        now = time.monotonic()
        if now - self._last_drop_line < DROP_LOG_INTERVAL_SECONDS:
            self._outage_logged = False
            return None
        self._outage_logged = True
        self._last_drop_line = now
        carried = self._carried_rows
        self._carried_rows = 0
        return _DropNotice(True, 0, carried)

    def _note_recovered_locked(self) -> _DropNotice | None:
        """A committed write left the buffer below the bound: the outage is
        over. Logged if its start was."""
        self._dropping = False
        rows = self._outage_rows
        self._outage_rows = 0
        if self._outage_logged:
            return _DropNotice(False, rows, 0)
        self._carried_rows += rows
        return None

    def _dropped(
        self, chunks: list[list[LedgerEntry[R]]], notice: _DropNotice | None
    ) -> None:
        """After a drop, outside the ledger lock: fold the rows out of their
        views, count them and — once per outage — say so."""
        rows = 0
        for chunk in chunks:
            rows += len(chunk)
            self._fold_out(chunk)
        _rows_dropped.inc_tuple((self.name,), rows)
        on_dropped = self.on_dropped
        if on_dropped is not None:
            on_dropped(rows)
        if notice is not None:
            self._log_notice(notice)

    def _log_notice(self, notice: _DropNotice) -> None:
        if notice.started:
            logger.error(
                "ledger {name} reached its bound of {cap} rows and is dropping "
                "its oldest rows — they are lost. Counted in "
                "hyperdjango_ledger_rows_dropped_total; logged again when a "
                "write succeeds ({carried} rows were lost in earlier outages "
                "not logged)",
                name=self.name,
                cap=self.max_rows,
                carried=notice.carried,
            )
        else:
            logger.warning(
                "ledger {name} is below its bound again; {n} rows were dropped "
                "while it was full",
                name=self.name,
                n=notice.rows,
            )

    def _fold_out(self, entries: list[LedgerEntry[R]]) -> None:
        """Fold rows that left the ledger for good out of their shards' views.

        One ``fold_out`` — one out-lock acquire, and one change per thing the
        view counts — per run of rows from the same shard. A batch is mostly
        long runs: a spill or a drain moves each shard's rows together. The
        out lock is not the one the shard's owner appends under, so the fold
        never waits on the recording thread or holds it up.
        """
        if not self._views:
            return
        shards = self._shards
        run: list[R] = []
        current = -1
        for entry in entries:
            origin = entry.origin
            if origin != current:
                if run:
                    _fold_out_run(shards[current], run)
                    run = []
                current = origin
            run.append(entry.row)
        if run:
            _fold_out_run(shards[current], run)


pin_class(BufferedLedger)


def _fold_out_run[R](shard: LedgerShard[R], rows: list[R]) -> None:
    view = shard.view
    if view is None:
        return
    with shard.out_lock:
        view.fold_out(rows)


# Built per append (LedgerEntry) or reached by method on every append
# (BufferedLedger.append, LedgerShard.append): free-threading rule 5.
for _cls in (LedgerEntry, LedgerShard, BufferedLedger):
    pin_class(_cls)


async def insert_new_rows[M: "Model"](
    model_cls: type[M],
    instances: list[M],
    *,
    conflict: tuple[str, ...],
    db: Database | None = None,
) -> list[M]:
    """INSERT the rows, skip every one whose ``conflict`` key already exists.

    Returns the instances the statement actually inserted, hydrated with what
    the database generated for them; a row that met an existing key is left
    out. ``conflict`` must name the columns of a unique constraint or index on
    the table — that is what ``ON CONFLICT`` infers, and it is the guarantee:
    a retry of a write whose COMMIT succeeded but whose reply was lost, or a
    concurrent writer of the same row, finds the key and inserts nothing,
    instead of a pre-read racing a bulk insert into a unique violation.

    Rows are prepared exactly as ``bulk_create`` prepares them
    (``_stamp_managed_columns`` + ``_prepare_insert_values``), so an enum, a
    custom field's stored form and the managed timestamps go to the wire the
    same way on both paths. Every row must resolve to the same column tuple —
    a batch that mixes supplied and database-defaulted columns is refused by
    name rather than split into statements with different conflict behaviour.
    """
    if not instances:
        return []
    meta = model_cls._meta
    target = db if db is not None else get_db()
    columns: tuple[str, ...] | None = None
    params: list[BindValue] = []
    value_rows: list[str] = []
    prepared: list[tuple[M, list[BindValue]]] = []
    for inst in instances:
        # A scoped (tenant) row is stamped or refused as bulk_create's are.
        inst._scope_insert(False)
    for inst in instances:
        inst._stamp_managed_columns()
        cols, values = inst._prepare_insert_values(meta)
        prepared.append((inst, values))
        if columns is None:
            columns = cols
        elif cols != columns:
            raise ValueError(
                f"insert_new_rows({model_cls.__name__}): every row must supply "
                f"the same columns; got {columns} and {cols}"
            )
        placeholders: list[str] = []
        for value in values:
            params.append(value)
            placeholders.append(f"${len(params)}")
        value_rows.append(f"({', '.join(placeholders)})")
    if columns is None or not columns:
        raise ValueError(
            f"insert_new_rows({model_cls.__name__}): a row with no columns has "
            "no conflict key to deduplicate on"
        )
    missing = [c for c in conflict if c not in columns]
    if missing:
        raise ValueError(
            f"insert_new_rows({model_cls.__name__}): conflict column(s) "
            f"{missing} are not written by the INSERT"
        )
    return_cols = tuple(
        dict.fromkeys(insert_returning_columns(meta, columns) + conflict)
    )
    sql = (
        f"INSERT INTO {qi(meta.table)} ({', '.join(qi(c) for c in columns)}) "
        f"VALUES {', '.join(value_rows)} "
        f"ON CONFLICT ({', '.join(qi(c) for c in conflict)}) DO NOTHING "
        f"RETURNING {', '.join(qi(c) for c in return_cols)}"
    )
    rows = await target.query(sql, *params)
    positions = [columns.index(c) for c in conflict]
    by_key: dict[tuple[BindValue, ...], M] = {}
    for inst, values in prepared:
        by_key.setdefault(tuple(values[p] for p in positions), inst)
    inserted: list[M] = []
    mark_loaded = owned_store(model_cls)
    for row in rows:
        inst = by_key[tuple(row[c] for c in conflict)]
        inst._apply_returned_row(row, return_cols)
        mark_loaded(inst, "_loaded_from_db", True)
        inserted.append(inst)
    if inserted:
        await invalidate_or_defer(get_query_cache(), meta.table, db=target)
    return inserted
