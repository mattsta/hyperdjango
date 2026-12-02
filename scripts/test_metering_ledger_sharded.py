# hyper-test: unit
"""The sharded ledger bills every row exactly once and a quota stays exact.

What was wrong, and why it mattered: every ``MeterEngine.record_buffered`` —
one per metered request, from every worker thread — took the one
``BufferedLedger._lock`` and, inside it, folded the event into the one
``_PendingUsage`` table under a second shared lock. Twenty-four threads
recording ran at 8 % of the machine's control: the metered request path
serialised on two locks and one dict.

The ledger now gives each appending thread a shard of its own (a native
thread slot finds it): its own list, key sequence, lock and slice of the
pending-usage view. A shard spills into the shared list when it fills; a take
drains every shard; a row is folded out of the view of the shard it entered
through. Moving work off the shared lock moves the invariants with it, so this
file proves them where they now live:

- N threads x M appends, with a consumer taking, failing before a write,
  committing-then-failing (the lost reply) and settling concurrently: every
  key is written exactly once, no key is issued twice, nothing is lost, and
  the views return to zero. Every shard's view only ever counts rows its own
  thread appended — the -1 lands where the +1 did.
- The shard bound drops nothing: a full shard spills, and only the shared
  list, past ``max_rows``, drops its oldest rows — counted, and folded out.
- An append that does not fill its shard never waits on the ledger lock.
- The engine's pending-usage view, summed over shards, equals the usage
  buffered and not committed, per account, at a quiescent point.
- A quota decision is exact against a flush that commits and settles between
  its database read and its buffered-usage read. Before, the event was then
  counted in neither and the last unit of a ``reject`` cap was handed out
  twice; the settle count now sends the decision round again, and after
  ``_QUOTA_SETTLE_ROUNDS - 1`` such rounds the last one holds the flush lock.
- A drain that finds a shard empty never moves the list the shard still
  holds. It used to decide under the shard's lock whether to replace the list
  and, after letting go, whether to move it: an owner appending in between put
  a row into a list that was now a chunk or a taken batch — written and folded
  out before its own fold-in, then drained again and folded out twice. The
  summed view read below zero and the concurrent cap below let 602 of 600
  through. Driven exactly here: a shard lock whose release runs the owner's
  append on cue.
- A view that has taken out what it never took in subtracts nothing: a cell
  with more events out than in reads as what it took in, and a counter's
  buffered usage below zero reads as zero — each counted.
- Under concurrency — K threads reserving, recording and releasing against one
  cap while a flusher commits, fails and retries — exactly the cap is billed.

Run: uv run hyper-test metering_ledger_sharded
"""

import asyncio
import random
import threading
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango.ledger import BufferedLedger, LedgerEntry, _rows_dropped
from hyperdjango.metering import (
    _QUOTA_SETTLE_ROUNDS,
    MeterEngine,
    _meter_pending_overdrawn,
    _MeterFlusher,
    _MeterRef,
    _PendingEvent,
    _PendingUsage,
    _PendingView,
    _QuotaRow,
)
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, run_main

_PRODUCERS = 8
_PER_PRODUCER = 3000
_METER = "sharded_meter"
_METER_ID = 7
_DIM_ID = 70


def _drive[T](coro: Coroutine[None, None, T]) -> T:
    """Run a coroutine that completes without suspending."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("the coroutine suspended")


# ── the ledger alone ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Row:
    producer: int
    n: int


@dataclass(slots=True, eq=False)
class _CountingView:
    """Counts rows in and out, and remembers whose rows it was given.

    The two folds run under different locks, so each writes its own count.
    """

    held_in: int = 0
    held_out: int = 0
    producers: set[int] = field(default_factory=set)
    negative: bool = False

    @property
    def held(self) -> int:
        return self.held_in - self.held_out

    def fold_in(self, row: _Row) -> bool:
        self.held_in += 1
        self.producers.add(row.producer)
        return False

    def fold_out(self, rows: list[_Row]) -> None:
        self.held_out += len(rows)
        if self.held_out > self.held_in:
            self.negative = True

    def compact(self) -> None:
        return None


@dataclass(slots=True)
class _FakeTable:
    """ON CONFLICT (key) DO NOTHING."""

    rows: dict[str, _Row] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def write(self, batch: list[LedgerEntry[_Row]]) -> None:
        with self.lock:
            for entry in batch:
                if entry.key not in self.rows:
                    self.rows[entry.key] = entry.row


def _consume_once(
    ledger: BufferedLedger[_Row], table: _FakeTable, rng: random.Random
) -> None:
    batch = ledger.take(rng.choice((None, 7, 64, 500)))
    if not batch:
        return
    mode = rng.random()
    if mode < 0.2:
        # The write never happened.
        ledger.settle(batch, committed=False)
    elif mode < 0.4:
        # The COMMIT landed, the reply was lost: the batch comes back.
        table.write(batch)
        ledger.settle(batch, committed=False)
    else:
        table.write(batch)
        ledger.settle(batch, committed=True)


def test_every_row_is_written_once_under_concurrency() -> None:
    print("\n== N threads x M appends against a failing, retrying consumer ==")
    ledger: BufferedLedger[_Row] = BufferedLedger(
        "sharded-test", max_rows=10**9, view_factory=_CountingView, shard_rows=32
    )
    table = _FakeTable()
    start = threading.Barrier(_PRODUCERS + 1)
    producing = threading.Event()
    producing.set()

    def produce(index: int) -> None:
        start.wait()
        for n in range(_PER_PRODUCER):
            ledger.append(_Row(index, n))

    def consume() -> None:
        rng = random.Random(1)
        start.wait()
        while producing.is_set():
            _consume_once(ledger, table, rng)

    threads = [threading.Thread(target=produce, args=(i,)) for i in range(_PRODUCERS)]
    consumer = threading.Thread(target=consume)
    for thread in (*threads, consumer):
        thread.start()
    for thread in threads:
        thread.join()
    producing.clear()
    consumer.join()

    total = _PRODUCERS * _PER_PRODUCER
    views = ledger.views()
    # Quiescent: every row is in a shard, in the shared list, or committed and
    # settled — or committed and re-buffered (its key is in the table and the
    # row is still counted, to be settled by the retry). So the views count
    # exactly what is buffered.
    counted = sum(view.held for view in views)
    check(
        "at a quiescent point the views count every row not yet settled",
        counted == ledger.depth(),
        f"views={counted} depth={ledger.depth()}",
    )
    rounds = 0
    rng = random.Random(2)
    while ledger.depth() and rounds < 10_000:
        _consume_once(ledger, table, rng)
        rounds += 1
    while ledger.depth():
        batch = ledger.take()
        table.write(batch)
        ledger.settle(batch, committed=True)

    written = [(row.producer, row.n) for row in table.rows.values()]
    # A row re-keyed by a retry would be in the table twice (more keys than
    # rows); two rows issued one key would leave one of them out (fewer).
    check(
        "every appended row was written exactly once, under one key",
        len(table.rows) == total and len(set(written)) == total,
        f"{len(table.rows)} keys, {len(set(written))} distinct rows of {total}",
    )
    check("the ledger is empty and nothing is in flight", ledger.inflight() == 0)
    check(
        "every view is back to zero and never went below it",
        all(view.held == 0 and not view.negative for view in views),
        str([(view.held, view.negative) for view in views]),
    )
    check(
        "each shard's view counted only its own thread's rows",
        all(len(view.producers) <= 1 for view in views)
        and len({p for view in views for p in view.producers}) == _PRODUCERS,
        str([sorted(view.producers) for view in views]),
    )


def test_a_full_shard_spills_and_only_the_shared_list_drops() -> None:
    print("\n== the shard bound spills; the shared bound drops, counted ==")
    tel_metrics.enable()
    ledger: BufferedLedger[_Row] = BufferedLedger(
        "sharded-bound", max_rows=20, view_factory=_CountingView, shard_rows=8
    )
    before = _rows_dropped.value(("sharded-bound",)) or 0
    depths = [ledger.append(_Row(0, n)) for n in range(30)]
    dropped_on_append = (_rows_dropped.value(("sharded-bound",)) or 0) - before
    check(
        "a shard spills when full: the depth reported is exact at each spill",
        depths[7] == 8 and depths[15] == 16 and depths[23] == 20,
        f"depths at spills {depths[7]}, {depths[15]}, {depths[23]}",
    )
    check(
        "the rows past the shared bound at a spill were dropped, counted",
        dropped_on_append == 4,
        f"dropped {dropped_on_append}",
    )
    check("the shard's own rows are never dropped", ledger.depth() == 26)
    batch = ledger.take()
    dropped = (_rows_dropped.value(("sharded-bound",)) or 0) - before
    check(
        "a take drains the shard, applies the bound, and keeps the newest",
        [entry.row.n for entry in batch] == list(range(10, 30)) and dropped == 10,
        f"{[entry.row.n for entry in batch]} dropped={dropped}",
    )
    view = ledger.views()[-1]
    check(
        "dropped rows were folded out; taken rows are still counted",
        view.held == 20,
        f"held={view.held}",
    )
    ledger.settle(batch, committed=True)
    check("committed rows are folded out", view.held == 0, f"held={view.held}")


def test_an_append_that_does_not_fill_its_shard_takes_no_ledger_lock() -> None:
    print("\n== an append below the shard bound never waits on the ledger lock ==")
    ledger: BufferedLedger[_Row] = BufferedLedger(
        "sharded-lock", max_rows=100, view_factory=_CountingView, shard_rows=16
    )
    opened = threading.Event()
    go = threading.Event()
    appended = threading.Event()

    def append_below_bound() -> None:
        # The first append opens this thread's shard, which registers it under
        # the ledger lock — once per thread. Every append after it is the
        # request path.
        ledger.append(_Row(1, 0))
        opened.set()
        go.wait()
        for n in range(1, 15):
            ledger.append(_Row(1, n))
        appended.set()

    worker = threading.Thread(target=append_below_bound)
    worker.start()
    opened.wait()
    with ledger._lock:
        go.set()
        # timing-window: a bounded NEGATIVE — with the lock held here, an
        # append that needed it could not finish at all.
        done = appended.wait(30.0)
    worker.join()
    check("fourteen appends completed while the ledger lock was held", done)
    check("and they are buffered", ledger.depth() == 15)


# ── the meter engine ──────────────────────────────────────────────────────


def _warm_engine() -> MeterEngine:
    """An engine whose every state a record reads is cached; no database."""
    engine = MeterEngine(None)
    engine._generation_recheck_monotonic = float("inf")
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, True)
    engine._dim_cache[(_METER_ID, "requests")] = _DIM_ID
    engine._dim_counter[_DIM_ID] = True
    # Backpressure would flush through the database this engine does not have.
    engine._buffer_max_events = 1 << 40
    # An unstarted flusher stands in for the running one: every flush here is
    # one the test drives.
    engine._flusher = _MeterFlusher(engine, 3600.0)
    return engine


@dataclass(slots=True)
class _FakeMeterDb:
    """What the database would hold: per-account committed usage, by key."""

    usage: Counter[str] = field(default_factory=Counter)
    keys: Counter[tuple[str, str]] = field(default_factory=Counter)
    lock: threading.Lock = field(default_factory=threading.Lock)
    peak: dict[str, float] = field(default_factory=dict)

    def write(self, batch: list[LedgerEntry[_PendingEvent]]) -> None:
        with self.lock:
            for entry in batch:
                ident = (entry.row.account_id, entry.key)
                if self.keys[ident]:
                    continue
                self.keys[ident] += 1
                account = entry.row.account_id
                self.usage[account] += sum(
                    float(value) for _d, value, _c in entry.row.dimensions
                )
                self.peak[account] = max(
                    self.peak.get(account, 0.0), self.usage[account]
                )


def _flush_one(
    engine: MeterEngine, db: _FakeMeterDb, rng: random.Random, limit: int | None
) -> None:
    ledger = engine._ledger
    batch = ledger.take(limit)
    if not batch:
        return
    mode = rng.random()
    if mode < 0.15:
        ledger.settle(batch, committed=False)
    elif mode < 0.3:
        db.write(batch)
        ledger.settle(batch, committed=False)
    else:
        db.write(batch)
        ledger.settle(batch, committed=True)


def _monthly_key(engine: MeterEngine, account: str) -> tuple:
    event = _drive(engine._prepare_event(_METER, account, {"requests": 1}, None, None))
    return next(key for key, _ in event.pending if key[3] == "monthly")


def test_engine_views_equal_uncommitted_usage() -> None:
    print("\n== record_buffered from N threads: pending view = uncommitted ==")
    engine = _warm_engine()
    db = _FakeMeterDb()
    accounts = [f"acct-{i}" for i in range(_PRODUCERS)]
    for account in accounts:
        engine._account_active[account] = True
    start = threading.Barrier(_PRODUCERS + 1)
    producing = threading.Event()
    producing.set()

    def produce(index: int) -> None:
        account = accounts[index]
        start.wait()
        for _ in range(_PER_PRODUCER // 3):
            _drive(engine.record_buffered(_METER, account, {"requests": 2}))

    def flusher() -> None:
        rng = random.Random(3)
        start.wait()
        while producing.is_set():
            _flush_one(engine, db, rng, rng.choice((None, 50, 400)))

    threads = [threading.Thread(target=produce, args=(i,)) for i in range(_PRODUCERS)]
    flush = threading.Thread(target=flusher)
    for thread in (*threads, flush):
        thread.start()
    for thread in threads:
        thread.join()
    producing.clear()
    flush.join()

    each = (_PER_PRODUCER // 3) * 2
    mismatched = []
    for account in accounts:
        key = _monthly_key(engine, account)
        pending = engine._pending.pending(key)
        # Committed-and-settled usage is in the database only; committed and
        # re-buffered is in both until its retry settles it (the stated
        # double count, which errs toward the limit); never in neither.
        if pending + db.usage[account] < each:
            mismatched.append((account, pending, db.usage[account]))
    check(
        "no account's usage is counted nowhere mid-stream",
        not mismatched,
        str(mismatched[:3]),
    )
    ledger = engine._ledger
    while ledger.depth():
        batch = ledger.take()
        db.write(batch)
        ledger.settle(batch, committed=True)
    check(
        "every account's usage is billed exactly once",
        all(db.usage[account] == each for account in accounts),
        str({account: db.usage[account] for account in accounts}),
    )
    check(
        "and nothing is left pending in any shard's view",
        all(engine._pending.pending(_monthly_key(engine, a)) == 0 for a in accounts),
    )


def _quota_engine(
    limit: float, db: _FakeMeterDb, account: str
) -> tuple[MeterEngine, list[int]]:
    """A warm engine whose quota chain is one ``reject`` cap on ``account`` and
    whose database totals are ``db``'s committed usage."""
    engine = _warm_engine()
    engine._account_active[account] = True
    reads = [0]

    async def quota_chain(account_id: str, dim_id: int, period: str) -> list[dict]:
        return [
            {
                "account_id": account,
                "limit_value": limit,
                "action": "reject",
                "valid_until": None,
                "next_limit_value": None,
                "next_action": None,
            }
        ]

    async def subtree_totals(
        meter_id: int,
        dim_id: int,
        accounts: list[str],
        period: str,
        clause: str,
        bucket: datetime,
    ) -> dict[str, dict[str, float]]:
        reads[0] += 1
        with db.lock:
            return {account: {"total_sum": db.usage[account]}}

    engine._quota_chain = quota_chain
    engine._subtree_totals = subtree_totals
    return engine, reads


def test_a_flush_between_the_two_reads_is_not_lost() -> None:
    print("\n== a flush landing between the database and pending reads ==")
    account = "acct-hole"
    db = _FakeMeterDb()
    engine, reads = _quota_engine(1.0, db, account)
    _drive(engine.record_buffered(_METER, account, {"requests": 1}))
    inner = engine._subtree_totals

    async def read_then_flush(*args: object) -> dict[str, dict[str, float]]:
        totals = await inner(*args)
        # The flusher commits and settles right after the read: the event is
        # now in the database (which this read did not see) and out of the
        # pending view (which the decision is about to read).
        if engine._flush_lock.acquire(blocking=False):
            try:
                batch = engine._ledger.take()
                if batch:
                    db.write(batch)
                    engine._ledger.settle(batch, committed=True)
            finally:
                engine._flush_lock.release()
        return totals

    engine._subtree_totals = read_then_flush
    decision, reservation = asyncio.run(
        engine.reserve_headroom(account, _METER, "requests", "monthly")
    )
    check(
        "the unit already used is counted: the second unit of a cap of one is refused",
        not decision.allowed and reservation is None,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    check(
        "the decision was taken again after the settle",
        reads[0] == 2,
        f"database reads {reads[0]}",
    )


def test_the_last_round_holds_the_flush_lock() -> None:
    print("\n== a flush in every round: the last round excludes flushes ==")
    account = "acct-rounds"
    db = _FakeMeterDb()
    engine, reads = _quota_engine(float(_QUOTA_SETTLE_ROUNDS), db, account)
    for _ in range(_QUOTA_SETTLE_ROUNDS):
        _drive(engine.record_buffered(_METER, account, {"requests": 1}))
    inner = engine._subtree_totals
    flushed = [0]

    async def read_then_flush_one(*args: object) -> dict[str, dict[str, float]]:
        totals = await inner(*args)
        if engine._flush_lock.acquire(blocking=False):
            try:
                batch = engine._ledger.take(1)
                if batch:
                    db.write(batch)
                    engine._ledger.settle(batch, committed=True)
                    flushed[0] += 1
            finally:
                engine._flush_lock.release()
        return totals

    engine._subtree_totals = read_then_flush_one
    decision, reservation = asyncio.run(
        engine.reserve_headroom(account, _METER, "requests", "monthly")
    )
    check(
        "every round but the last saw a flush land",
        flushed[0] == _QUOTA_SETTLE_ROUNDS - 1 and reads[0] == _QUOTA_SETTLE_ROUNDS,
        f"flushed={flushed[0]} reads={reads[0]}",
    )
    check(
        "and the decision counts every used unit: a full cap refuses",
        not decision.allowed and reservation is None,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    check("the flush lock was released", engine._flush_lock.acquire(blocking=False))
    engine._flush_lock.release()


@dataclass(slots=True, eq=False)
class _ReleaseHookLock:
    """A shard lock that, armed, runs ``hook`` on the drainer's thread right
    after the drainer lets go of it — the instant an owner can append again,
    and the one the drain race lived in."""

    hook: Callable[[], None]
    drainer: int
    inner: threading.Lock = field(default_factory=threading.Lock)
    armed: bool = False
    fired: int = 0

    def acquire(self, blocking: bool = True) -> bool:
        return self.inner.acquire(blocking)

    def release(self) -> None:
        self.inner.release()
        if self.armed and threading.get_ident() == self.drainer:
            self.armed = False
            self.fired += 1
            self.hook()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


@dataclass(slots=True)
class _Owner:
    """A thread that owns a shard: it runs ``action`` each time it is asked
    and says when it is done, so a test places each append exactly."""

    action: Callable[[], None]
    go: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    stop: bool = False
    thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop)
        self.thread.start()

    def _loop(self) -> None:
        while True:
            self.go.wait()
            self.go.clear()
            if self.stop:
                return
            self.action()
            self.done.set()

    def run_once(self) -> None:
        self.done.clear()
        self.go.set()
        # timing-window: a bounded NEGATIVE — the action takes no lock the
        # caller holds, so a wait that ran out means it never completed.
        if not self.done.wait(30.0):
            raise AssertionError("the owner's append did not complete")

    def close(self) -> None:
        self.stop = True
        self.go.set()
        if self.thread is not None:
            self.thread.join()


def test_a_drain_never_moves_a_list_its_shard_still_holds() -> None:
    print("\n== an append landing as a drain lets go of an empty shard ==")
    ledger: BufferedLedger[_Row] = BufferedLedger(
        "sharded-drain-race", max_rows=100, view_factory=_CountingView, shard_rows=32
    )
    rows = iter(range(10))
    owner = _Owner(lambda: ledger.append(_Row(1, next(rows))))
    owner.start()
    try:
        # The owner's first append opens its shard; that row is taken and
        # written, so the shard is EMPTY when the next drain visits it.
        owner.run_once()
        shard = ledger._shards[-1]
        first = ledger.take()
        ledger.settle(first, committed=True)
        hook = _ReleaseHookLock(owner.run_once, threading.get_ident())
        shard.lock = hook
        hook.armed = True
        # The drain finds the shard empty under its lock and lets go; the
        # owner appends a row at that instant (the hook), before the drain
        # has finished with the shard.
        batches = [ledger.take()]
        check(
            "the owner appended between the drain's release and its decision",
            hook.fired == 1 and len(shard.entries) + len(batches[0]) == 1,
            f"fired={hook.fired} shard={len(shard.entries)} batch={len(batches[0])}",
        )
        check(
            "the shard's list is never a taken batch or a chunk of the buffer",
            all(shard.entries is not b for b in batches)
            and all(shard.entries is not c for c in ledger._chunks),
        )
        # An empty batch is not settled (``take``'s contract).
        if batches[0]:
            ledger.settle(batches[0], committed=True)
        while ledger.depth():
            batch = ledger.take()
            batches.append(batch)
            ledger.settle(batch, committed=True)
    finally:
        owner.close()
    taken = Counter(entry.key for batch in (first, *batches) for entry in batch)
    view = shard.view
    check(
        "each row was taken and written exactly once",
        sorted(taken.values()) == [1, 1],
        str(taken),
    )
    check(
        "the view never folded out a row it had not folded in, and is empty",
        not view.negative and view.held == 0,
        f"negative={view.negative} held={view.held}",
    )


def test_a_record_landing_as_a_drain_lets_go_is_capped() -> None:
    print("\n== the drain race against a reject cap: billed once, cap holds ==")
    tel_metrics.enable()
    account = "acct-drain-race"
    db = _FakeMeterDb()
    engine, _reads = _quota_engine(2.0, db, account)
    ledger = engine._ledger
    overdrawn_before = _meter_pending_overdrawn.value()
    owner = _Owner(
        lambda: _drive(engine.record_buffered(_METER, account, {"requests": 1}))
    )
    owner.start()
    try:
        # First unit: recorded (opening the owner's front and shard), written.
        owner.run_once()
        shard = ledger._shards[-1]
        batch = ledger.take()
        db.write(batch)
        ledger.settle(batch, committed=True)
        # Second unit: recorded as the drain lets go of the empty shard.
        hook = _ReleaseHookLock(owner.run_once, threading.get_ident())
        shard.lock = hook
        hook.armed = True
        while True:
            batch = ledger.take()
            if batch:
                db.write(batch)
                ledger.settle(batch, committed=True)
            if not ledger.depth():
                break
    finally:
        owner.close()
    key = _monthly_key(engine, account)
    cell = shard.view._cells[key]
    check("the second unit was recorded inside the drain", hook.fired == 1)
    check(
        "both units are billed, once each",
        db.usage[account] == 2.0 and sorted(db.keys.values()) == [1, 1],
        f"usage={db.usage[account]} keys={dict(db.keys)}",
    )
    check(
        "no row was folded out of the view twice or before its fold-in",
        cell.out[1] == cell.inn[1] == 2,
        f"inn={cell.inn} out={cell.out}",
    )
    decision, reservation = asyncio.run(
        engine.reserve_headroom(account, _METER, "requests", "monthly")
    )
    check(
        "a third unit against a cap of two is refused",
        not decision.allowed and reservation is None,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    check(
        "and no read found the view overdrawn",
        _meter_pending_overdrawn.value() == overdrawn_before,
        f"overdrawn {_meter_pending_overdrawn.value() - overdrawn_before}",
    )


def _event(engine: MeterEngine, account: str, value: float) -> _PendingEvent:
    return _drive(
        engine._prepare_event(_METER, account, {"requests": value}, None, None)
    )


def test_an_overdrawn_view_never_subtracts_usage() -> None:
    print("\n== a view that took out what it never took in subtracts nothing ==")
    tel_metrics.enable()
    engine = _warm_engine()
    account = "acct-overdrawn"
    engine._account_active[account] = True
    key = _monthly_key(engine, account)
    before = _meter_pending_overdrawn.value()

    # One event in, the same event out twice: more out than in, by count.
    view = _PendingView()
    one = _event(engine, account, 1)
    view.fold_in(one)
    view.fold_out([one, one])
    read = view.pending(key)
    check(
        "a cell with more events out than in reads as everything it took in",
        read == 1.0,
        f"pending={read}",
    )
    check(
        "and the read is counted",
        _meter_pending_overdrawn.value() == before + 1,
        f"overdrawn {_meter_pending_overdrawn.value() - before}",
    )

    # Fewer events out than in, but one of them out twice: the count cannot
    # see it, the sum is below zero — impossible for a counter.
    ledger: BufferedLedger[_PendingEvent] = BufferedLedger(
        "overdrawn", max_rows=100, view_factory=_PendingView
    )
    small, other, big = (_event(engine, account, v) for v in (1, 1, 5))
    home = ledger.views()[0]
    for event in (small, other, big):
        home.fold_in(event)
    home.fold_out([big, big])
    usage = _PendingUsage(ledger)
    check("the view itself reads below zero", usage.pending(key) == -3.0)
    row = _QuotaRow(key, 10.0, 11.0, "reject")
    counted = _meter_pending_overdrawn.value()
    decided = usage.decide(key, [row], 1.0, "requests", False, None, True)
    check(
        "a counter's decision reads it as zero: the database total binds",
        decided is not None and decided[0].remaining == 1.0 and decided[0].allowed,
        f"{decided}",
    )
    check(
        "and counts the read",
        _meter_pending_overdrawn.value() == counted + 1,
    )
    measure = usage.decide(key, [row], 1.0, "requests", False, None, False)
    check(
        "a measure, which may record below zero, takes its sum as read",
        measure is not None and measure[0].remaining == 4.0,
        f"{measure}",
    )


def test_a_cap_is_billed_exactly_under_concurrency() -> None:
    print("\n== K threads reserve/record/release against one cap, flusher running ==")
    account = "acct-cap"
    limit = 600
    db = _FakeMeterDb()
    engine, _reads = _quota_engine(float(limit), db, account)
    workers = 8
    start = threading.Barrier(workers + 1)
    producing = threading.Event()
    producing.set()
    allowed = Counter[int]()

    def worker(index: int) -> None:
        async def body() -> None:
            start.wait()
            for _ in range(limit // 2):
                decision, reservation = await engine.reserve_headroom(
                    account, _METER, "requests", "monthly"
                )
                if reservation is None:
                    continue
                await engine.record_buffered(_METER, account, {"requests": 1})
                engine.release_headroom(reservation)
                allowed[index] += 1

        asyncio.run(body())

    def flusher() -> None:
        rng = random.Random(4)
        start.wait()
        while producing.is_set():
            with engine._flush_lock:
                _flush_one(engine, db, rng, rng.choice((None, 3, 40)))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    flush = threading.Thread(target=flusher)
    for thread in (*threads, flush):
        thread.start()
    for thread in threads:
        thread.join()
    producing.clear()
    flush.join()
    ledger = engine._ledger
    while ledger.depth():
        batch = ledger.take()
        db.write(batch)
        ledger.settle(batch, committed=True)
    check(
        "the database never held more than the cap",
        db.peak.get(account, 0.0) <= limit,
        f"peak {db.peak.get(account)}",
    )
    check(
        "exactly the cap was allowed and billed",
        sum(allowed.values()) == limit and db.usage[account] == limit,
        f"allowed={sum(allowed.values())} billed={db.usage[account]}",
    )


def main() -> bool:
    test_every_row_is_written_once_under_concurrency()
    test_a_full_shard_spills_and_only_the_shared_list_drops()
    test_an_append_that_does_not_fill_its_shard_takes_no_ledger_lock()
    test_engine_views_equal_uncommitted_usage()
    test_a_flush_between_the_two_reads_is_not_lost()
    test_the_last_round_holds_the_flush_lock()
    test_a_drain_never_moves_a_list_its_shard_still_holds()
    test_a_record_landing_as_a_drain_lets_go_is_capped()
    test_an_overdrawn_view_never_subtracts_usage()
    test_a_cap_is_billed_exactly_under_concurrency()
    return finish()


if __name__ == "__main__":
    run_main(main)
