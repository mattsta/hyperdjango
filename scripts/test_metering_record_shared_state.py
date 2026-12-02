# hyper-test: unit
"""A buffered meter record hashes no fresh datetime and binds an installed engine.

What was wrong, and why it mattered: ``MeterEngine.record_buffered`` measured
at 28-34 % of the machine's control at twenty-four threads, beside one
drainer, while every piece of it measured alone scaled. Sampled at width, two
things held the recording threads:

- every event built three fresh bucket starts (``ts.replace(...)``) and folded
  its usage into its shard's view under ``(meter, dimension, account, bucket,
  start)`` keys. Hashing an aware datetime asks its zone for the offset through
  a method looked up by a name built from a C string, and on the free-threaded
  build that lookup queues on a reference count every thread shares — so the
  hash, three per event on the recording thread and three more per event on
  the flush under each shard's lock, serialised the threads and held each
  owner out of its own append;
- every metered call binds the engine as ``self`` in a new frame, three frames
  deep, and the engine is one ordinary object every recording thread shares.

The fix keeps each thread's bucket starts, and the pending keys built from
them, on its engine front for the UTC hour they belong to (a datetime keeps
its hash once computed, and a dict finds an identical key without comparing),
and pins an engine when it is installed (``set_meter_engine``,
``install_organizations``).

What this proves: the pending keys of every event name exactly the bucket
starts ``_bucket_start`` names for its instant — across an hour, a day, a
month and a year boundary, a leap day, a late ``recorded_at`` between two
current ones, and an instant given in another zone — and a quota's
independently built key finds the usage; two events of one hour on one thread
carry the very same start and key objects (the property whose absence was the
cost), and an event at the first instant of the next hour does not; an engine
is ordinary until installed and immortal once ``set_meter_engine`` installs
it.

The drain, second. The one drainer (the flusher's ledger half) beside 8 and
24 recording threads spent most of its time parked on the shard locks every
append takes, and drained 37-64 K events a second where alone it drains over
a million: ``take`` visited every shard's append lock on every batch, and
``settle`` folded each shard's rows out of its view UNDER that same lock,
holding the owner out of its own append for the length of the fold. A lock
its owner re-takes a microsecond after releasing it is handed to a waiter
only after about a millisecond, so every visit cost that. Falling behind, the
row then measured the drop path, because it had put backpressure out of
reach. Now a view keeps what came in (the owner's, under the append lock)
apart from what went out (under the shard's out lock, which no append takes),
compacting settled cells under both when the owner asks; a take visits shards
only when the shared buffer cannot fill its batch, and a background take
(``complete=False``) skips a shard whose owner holds its lock. The row keeps
the default bounds and holds the flush lock in its drainer, so a recording
thread past the soft limit waits for the running flush.

What this proves, for the drain: a committed settle completes while the
owner holds its append lock, and the owner's usage is then out of the view; a
background take returns at once past a busy shard and gets its rows once it is
free, while a complete take waits for it; a take the shared buffer fills does
not wait on any shard; cells whose rows all settled are compacted away when
the owner asks, and pending usage stays exact through it; and the scaling
row's record, past the soft limit with a flush running, suspends in
backpressure and finishes on its thread's loop with nothing dropped.

Run: uv run hyper-test metering_record_shared_state
"""

import sys
import threading
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from hyperdjango.conf import METERING_BUCKETS
from hyperdjango.immortal import is_immortal
from hyperdjango.ledger import _rows_dropped
from hyperdjango.metering import (
    _VIEW_COMPACT_MIN,
    MeterEngine,
    _bucket_start,
    _meter_backpressure_total,
    _MeterFlusher,
    _MeterRef,
    _PendingEvent,
    _PendingView,
    get_meter_engine,
    set_meter_engine,
)
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.workloads import metering as meter_row  # noqa: E402

#: How long a check waits for something that must finish while a lock is held
#: (a bounded negative: had it needed the lock it could not finish at all).
_HELD_WAIT_SECONDS = 30.0

_METER = "shared_state_meter"
_METER_ID = 21
_DIM_ID = 210
_ACCOUNT = "acct:s"


def _drive[T](coro: Coroutine[None, None, T]) -> T:
    """Run a coroutine that completes without suspending."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("the coroutine suspended")


def _warm_engine() -> MeterEngine:
    engine = MeterEngine(None)
    engine._generation_recheck_monotonic = float("inf")
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, True)
    engine._dim_cache[(_METER_ID, "requests")] = _DIM_ID
    engine._dim_counter[_DIM_ID] = True
    engine._account_active[_ACCOUNT] = True
    engine._flusher = _MeterFlusher(engine, 3600.0)
    return engine


def _record(engine: MeterEngine, at: datetime | None) -> _PendingEvent:
    _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 1}, recorded_at=at))
    batch = engine._ledger.take()
    engine._ledger.settle(batch, committed=True)
    return batch[-1].row


def _starts(event: _PendingEvent) -> dict[str, datetime]:
    return {key[3]: key[4] for key, _amount in event.pending}


def test_pending_keys_name_the_bucket_starts() -> None:
    print("\n== every event's keys name _bucket_start of its own instant ==")
    engine = _warm_engine()
    now = datetime.now(UTC)
    instants: list[tuple[str, datetime]] = [
        ("an hour's last microsecond", datetime(2026, 3, 9, 13, 59, 59, 999_999, UTC)),
        ("the next hour's first instant", datetime(2026, 3, 9, 14, 0, tzinfo=UTC)),
        ("later in that hour", datetime(2026, 3, 9, 14, 42, 7, 1, UTC)),
        ("a day's last microsecond", datetime(2026, 3, 9, 23, 59, 59, 999_999, UTC)),
        ("the next day", datetime(2026, 3, 10, 0, 0, tzinfo=UTC)),
        ("a year's last microsecond", datetime(2026, 12, 31, 23, 59, 59, 999_999, UTC)),
        ("the next year", datetime(2027, 1, 1, 0, 0, tzinfo=UTC)),
        ("a leap day", datetime(2028, 2, 29, 12, 30, tzinfo=UTC)),
        ("now", now),
        ("a late record, years back", datetime(2020, 7, 1, 8, 15, tzinfo=UTC)),
        ("now again", now + timedelta(microseconds=1)),
        (
            "an offset instant (stored as UTC)",
            datetime(2026, 3, 10, 0, 30, tzinfo=timezone(timedelta(hours=5))),
        ),
    ]
    wrong: list[str] = []
    for name, at in instants:
        event = _record(engine, at)
        utc = at.astimezone(UTC)
        want = {bucket: _bucket_start(utc, bucket) for bucket in METERING_BUCKETS}
        got = _starts(event)
        if got != want or any(v.tzinfo is not UTC for v in got.values()):
            wrong.append(f"{name}: {got} != {want}")
    check("every instant's keys are its bucket starts", not wrong, "; ".join(wrong))


def test_a_quota_key_finds_the_usage() -> None:
    print("\n== a key built by the quota path finds the buffered usage ==")
    engine = _warm_engine()
    at = datetime(2026, 5, 17, 9, 20, tzinfo=UTC)
    for minute in range(3):
        _drive(
            engine.record_buffered(
                _METER,
                _ACCOUNT,
                {"requests": 2},
                recorded_at=at + timedelta(minutes=minute),
            )
        )
    for bucket in METERING_BUCKETS:
        key = (_METER_ID, _DIM_ID, _ACCOUNT, bucket, _bucket_start(at, bucket))
        pending = engine._pending.pending(key)
        check(f"{bucket}: 3 events of 2 pending", pending == 6.0, str(pending))


def test_one_hour_shares_its_start_objects() -> None:
    print("\n== two events of one hour carry the same start objects ==")
    engine = _warm_engine()
    base = datetime(2026, 6, 2, 17, 0, 1, tzinfo=UTC)
    first_event = _record(engine, base)
    second_event = _record(engine, base + timedelta(minutes=59))
    first = _starts(first_event)
    second = _starts(second_event)
    check(
        "the same start objects, so each is hashed once",
        all(first[b] is second[b] for b in METERING_BUCKETS),
    )
    check(
        "the same key objects, so a view finds its cell by identity",
        all(
            a is b
            for (a, _x), (b, _y) in zip(
                first_event.pending, second_event.pending, strict=True
            )
        ),
    )
    third = _starts(_record(engine, datetime(2026, 6, 2, 18, 0, tzinfo=UTC)))
    check(
        "the next hour's first instant is a new hour",
        third["hourly"] == datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
        and third["hourly"] is not first["hourly"],
        str(third),
    )


def test_an_engine_is_pinned_when_installed() -> None:
    print("\n== an engine is ordinary until installed ==")
    engine = _warm_engine()
    check("a constructed engine is ordinary", not is_immortal(engine))
    previous = get_meter_engine()
    try:
        set_meter_engine(engine)
        check("installed, it is immortal", is_immortal(engine))
        check("and it is the process's engine", get_meter_engine() is engine)
    finally:
        set_meter_engine(previous)


# ── the drain ─────────────────────────────────────────────────────────────


def _monthly(event: _PendingEvent) -> tuple:
    return next(key for key, _amount in event.pending if key[3] == "monthly")


def _run_while_held(lock: threading.Lock, fn) -> tuple[bool, list]:
    """Run ``fn`` on another thread while this thread holds ``lock``; return
    whether it finished and what it returned."""
    out: list = []
    done = threading.Event()

    def body() -> None:
        out.append(fn())
        done.set()

    worker = threading.Thread(target=body)
    with lock:
        worker.start()
        # timing-window: a bounded NEGATIVE — had ``fn`` needed the lock held
        # here, it could not have finished at all.
        finished = done.wait(_HELD_WAIT_SECONDS)
    worker.join()
    return finished, out


def test_a_settle_does_not_wait_on_the_recording_thread() -> None:
    print("\n== a committed settle folds out without the owner's append lock ==")
    engine = _warm_engine()
    for _ in range(5):
        _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 2}))
    shard = engine._ledger.shard()
    batch = engine._ledger.take()
    key = _monthly(batch[0].row)
    check(
        "five events are pending before the settle",
        engine._pending.pending(key) == 10.0,
        str(engine._pending.pending(key)),
    )
    finished, _ = _run_while_held(
        shard.lock, lambda: engine._ledger.settle(batch, committed=True)
    )
    check("the settle finished while the owner held its append lock", finished)
    check(
        "and the usage left the owner's view",
        engine._pending.pending(key) == 0.0,
        str(engine._pending.pending(key)),
    )


def test_a_background_take_passes_a_busy_shard() -> None:
    print("\n== complete=False skips a busy shard; complete waits for it ==")
    engine = _warm_engine()
    ledger = engine._ledger
    for _ in range(5):
        _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 1}))
    shard = ledger.shard()
    finished, out = _run_while_held(
        shard.lock, lambda: ledger.take(100, complete=False)
    )
    check(
        "a background take returned at once, empty, past the busy shard",
        finished and out == [[]],
        f"finished={finished} rows={[len(b) for b in out]}",
    )
    batch = ledger.take(100, complete=False)
    check("once free, the shard's rows are taken", len(batch) == 5, str(len(batch)))
    ledger.settle(batch, committed=True)

    for _ in range(3):
        _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 1}))
    started = threading.Event()
    taken: list[list] = []

    def complete_take() -> None:
        started.set()
        taken.append(ledger.take(100))

    worker = threading.Thread(target=complete_take)
    with shard.lock:
        worker.start()
        started.wait()
        # timing-window: a bounded NEGATIVE — the take must still be waiting
        # for the lock this thread holds.
        worker.join(0.2)
        waited = worker.is_alive()
    worker.join()
    check("a complete take waits for the busy shard", waited)
    check(
        "and takes its rows when it is released",
        len(taken) == 1 and len(taken[0]) == 3,
        str([len(b) for b in taken]),
    )
    ledger.settle(taken[0], committed=True)


def test_a_filled_take_visits_no_shard() -> None:
    print("\n== a take the shared buffer fills waits on no shard ==")
    engine = _warm_engine()
    ledger = engine._ledger
    shard = ledger.shard()
    # One shard-full spills into the shared buffer; three more stay in the
    # shard.
    for _ in range(shard.capacity + 3):
        _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 1}))
    finished, out = _run_while_held(shard.lock, lambda: ledger.take(100))
    check(
        "a complete take of 100 from a spilled shard-full finished with the "
        "shard's lock held",
        finished and len(out[0]) == 100,
        f"finished={finished}",
    )
    ledger.settle(out[0], committed=True)
    while batch := ledger.take():
        ledger.settle(batch, committed=True)


def test_settled_cells_are_compacted() -> None:
    print("\n== a view drops cells nothing is pending on, when its owner asks ==")
    engine = _warm_engine()
    ledger = engine._ledger
    accounts = [f"acct:c{i}" for i in range(_VIEW_COMPACT_MIN)]
    for account in accounts:
        engine._account_active[account] = True
    for account in accounts[:-1]:
        _drive(engine.record_buffered(_METER, account, {"requests": 1}))
    # The last account's usage is left pending: its cells must survive.
    shard = ledger.shard()
    view: _PendingView = shard.view
    batch = ledger.take()
    ledger.settle(batch, committed=True)
    keep = accounts[-1]
    _drive(engine.record_buffered(_METER, keep, {"requests": 3}))
    keep_key = _monthly(
        _drive(engine._prepare_event(_METER, keep, {"requests": 1}, None, None))
    )
    # New accounts until the owner asks for a compaction: each record of a
    # new account adds one cell per bucket, and the count falls when the
    # compaction runs.
    grown = len(view._cells)
    compacted = False
    for i in range(4 * view._compact_rows):
        account = f"acct:d{i}"
        engine._account_active[account] = True
        _drive(engine.record_buffered(_METER, account, {"requests": 1}))
        if len(view._cells) < grown:
            compacted = True
            break
        grown = len(view._cells)
    live = [cell for cell in view._cells.values() if cell.inn[1] != cell.out[1]]
    check(
        "the owner asked for a compaction and the settled cells went",
        compacted and len(view._cells) == len(live),
        f"grown to {grown}, now {len(view._cells)}, live {len(live)}",
    )
    check(
        "the pending account still reads its usage",
        engine._pending.pending(keep_key) == 3.0,
        str(engine._pending.pending(keep_key)),
    )
    while batch := ledger.take():
        ledger.settle(batch, committed=True)
    check(
        "and reads nothing once it settles",
        engine._pending.pending(keep_key) == 0.0,
        str(engine._pending.pending(keep_key)),
    )


def test_the_row_backpressures_instead_of_dropping() -> None:
    print("\n== the scaling row: past the soft limit a record waits ==")
    tel_metrics.enable()
    engine = meter_row._ENGINE
    ledger = engine._ledger
    check(
        "the row keeps the default soft limit and hard bound",
        engine._buffer_max_events == 10_000 and ledger.max_rows == 100_000,
        f"soft={engine._buffer_max_events} hard={ledger.max_rows}",
    )
    dropped_before = _rows_dropped.value(("meter",)) or 0
    waits_before = _meter_backpressure_total.value()
    finished: list[int] = []

    def record_past_the_limit() -> None:
        work = meter_row.make_meter_record_buffered(0)
        # Past the soft limit, with the flush lock held below: the last few
        # records wait for the "running flush" (a bounded wait) and return.
        for _ in range(engine._buffer_max_events + 3):
            work(0)
        finished.append(ledger.depth())

    worker = threading.Thread(target=record_past_the_limit)
    with engine._flush_lock:
        worker.start()
        worker.join()
    while batch := ledger.take():
        ledger.settle(batch, committed=True)
    waits = _meter_backpressure_total.value() - waits_before
    check(
        "every record completed, and nothing was dropped",
        finished
        and finished[0] == engine._buffer_max_events + 3
        and (_rows_dropped.value(("meter",)) or 0) == dropped_before,
        f"depth={finished} dropped={(_rows_dropped.value(('meter',)) or 0) - dropped_before}",
    )
    check(
        "the records past the limit waited in backpressure",
        waits > 0,
        f"backpressure waits {waits}",
    )


def main() -> bool:
    test_pending_keys_name_the_bucket_starts()
    test_a_quota_key_finds_the_usage()
    test_one_hour_shares_its_start_objects()
    test_an_engine_is_pinned_when_installed()
    test_a_settle_does_not_wait_on_the_recording_thread()
    test_a_background_take_passes_a_busy_shard()
    test_a_filled_take_visits_no_shard()
    test_settled_cells_are_compacted()
    test_the_row_backpressures_instead_of_dropping()
    return finish()


if __name__ == "__main__":
    run_main(main)
