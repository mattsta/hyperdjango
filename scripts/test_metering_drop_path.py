# hyper-test: unit
"""A ledger at its bound drops in O(dropped), counts every row, logs once.

What was wrong, and why it mattered: past ``max_rows`` the ledger trimmed its
one shared list from the front (``del entries[:excess]``) — a move of every
row behind the cut, O(max_rows), under the ledger lock, on the recording
thread whose spill passed the bound — and then logged an ERROR line for that
spill. A database that stays down puts every recording thread through that
path: each shard-full of metered requests paid a memmove of up to a hundred
thousand pointers under the one lock every other recorder's spill waits on,
and wrote one ERROR record. The loss itself was counted only in the generic
ledger series.

The shared buffer is now a deque of chunks (a spilled shard's list, a
re-buffered batch, an unsharded append's run), so a drop pops whole chunks off
the front and slices at most one: it costs the rows it drops. The ledger logs
one ERROR when an outage starts and one WARNING with the rows lost when a
committed write leaves it below the bound; an outage starting within
``DROP_LOG_INTERVAL_SECONDS`` of the last line is only counted, and its rows
are carried into the next line. The meter engine counts its losses in
``hyperdjango_metering_dropped_total``.

What this proves: a drop leaves every chunk it did not reach the same list
object with the same rows (nothing behind the cut is moved), and slices only
the front one when the cut falls inside it; the newest rows are what remain
and the dropped ones are folded out of their views; a meter engine recording
past its hard bound counts every dropped event in both series, and one outage
across dozens of dropping spills writes exactly one ERROR, then exactly one
WARNING naming the total when a write commits; a second outage right after is
silent and its rows appear, carried, in the next outage's ERROR.

Run: uv run hyper-test metering_drop_path
"""

from collections.abc import Coroutine
from dataclasses import dataclass, field

from hyperdjango.ledger import DROP_LOG_INTERVAL_SECONDS, BufferedLedger, _rows_dropped
from hyperdjango.logging import logger
from hyperdjango.metering import (
    MeterEngine,
    _meter_dropped,
    _MeterFlusher,
    _MeterRef,
)
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, override_setting, run_main

_METER = "drop_meter"
_METER_ID = 31
_DIM_ID = 310
_ACCOUNT = "acct:drop"
#: The meter engine's soft limit here; its hard bound is ten times this.
_SOFT = 64


def _drive[T](coro: Coroutine[None, None, T]) -> T:
    """Run a coroutine that completes without suspending."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("the coroutine suspended")


@dataclass(slots=True, eq=False)
class _CountingView:
    held_in: int = 0
    held_out: int = 0

    def fold_in(self, row: int) -> bool:
        self.held_in += 1
        return False

    def fold_out(self, rows: list[int]) -> None:
        self.held_out += len(rows)

    def compact(self) -> None:
        return None


def test_a_drop_moves_nothing_behind_the_cut() -> None:
    print("\n== a drop pops whole chunks and slices at most one ==")
    ledger: BufferedLedger[int] = BufferedLedger(
        "drop-chunks", max_rows=1000, view_factory=_CountingView, shard_rows=100
    )
    for n in range(1000):
        ledger.append(n)
    chunks = list(ledger._chunks)
    check(
        "ten spills are ten chunks of a hundred",
        len(chunks) == 10 and all(len(c) == 100 for c in chunks),
        str([len(c) for c in chunks]),
    )
    # Two more spills: each passes the bound by a hundred rows.
    for n in range(1000, 1200):
        ledger.append(n)
    after = list(ledger._chunks)
    check(
        "the two oldest chunks were popped whole",
        after[:8] == chunks[2:] and all(a is b for a, b in zip(after, chunks[2:])),
    )
    check(
        "every chunk behind the cut is the same list with the same rows",
        all(len(c) == 100 for c in after)
        and [c[0].row for c in after] == list(range(200, 1200, 100)),
        str([c[0].row for c in after]),
    )
    view = ledger.views()[-1]
    check(
        "the dropped rows were folded out of the view",
        view.held_in - view.held_out == 1000,
        f"in={view.held_in} out={view.held_out}",
    )

    unsharded: BufferedLedger[int] = BufferedLedger("drop-slice", max_rows=600)
    for n in range(600):
        unsharded.append(n)
    before = list(unsharded._chunks)
    unsharded.append(600)
    after = list(unsharded._chunks)
    check(
        "a cut inside the front chunk slices only that chunk",
        [c is b for c, b in zip(after, before)] == [True, True, True]
        and [len(c) for c in after] == [255, 256, 89]
        and after[0][0].row == 1
        and after[-1][-1].row == 600,
        f"{[len(c) for c in after]} first={after[0][0].row}",
    )
    batch = unsharded.take()
    check(
        "and the newest rows remain, in order",
        [entry.row for entry in batch] == list(range(1, 601)),
    )
    unsharded.settle(batch, committed=True)


@dataclass(slots=True, frozen=True)
class _InTransaction:
    """Backpressure never flushes inside a transaction: with this stand-in a
    record past the soft limit returns at once, so the hard bound is reached."""

    def in_transaction(self) -> bool:
        return True


def _engine() -> MeterEngine:
    with override_setting("METERING_BUFFER_MAX_EVENTS", _SOFT):
        engine = MeterEngine(_InTransaction())
    engine._generation_recheck_monotonic = float("inf")
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, True)
    engine._dim_cache[(_METER_ID, "requests")] = _DIM_ID
    engine._dim_counter[_DIM_ID] = True
    engine._account_active[_ACCOUNT] = True
    engine._flusher = _MeterFlusher(engine, 3600.0)
    return engine


@dataclass(slots=True)
class _Lines:
    lines: list[tuple[str, str]] = field(default_factory=list)

    def sink(self, record, message) -> None:
        if "ledger meter " in str(message):
            self.lines.append((record["level"].name, str(message)))


def _record(engine: MeterEngine, n: int) -> None:
    for _ in range(n):
        _drive(engine.record_buffered(_METER, _ACCOUNT, {"requests": 1}))


def _settle_one(engine: MeterEngine) -> None:
    batch = engine._ledger.take(_SOFT)
    engine._ledger.settle(batch, committed=True)


def test_an_outage_is_counted_and_logged_once() -> None:
    print("\n== a meter engine past its hard bound: counted, one line an outage ==")
    tel_metrics.enable()
    engine = _engine()
    ledger = engine._ledger
    hard = ledger.max_rows
    check("the hard bound is ten times the soft limit", hard == 10 * _SOFT)
    lines = _Lines()
    handler = logger.add(lines.sink, level="DEBUG", enqueue=False)
    try:
        metered_before = _meter_dropped.value()
        ledger_before = _rows_dropped.value(("meter",)) or 0
        _record(engine, hard + 60)
        dropped = _meter_dropped.value() - metered_before
        check(
            "every dropped event is counted in hyperdjango_metering_dropped_total",
            dropped == 60,
            f"counted {dropped}",
        )
        check(
            "and in the ledger series",
            (_rows_dropped.value(("meter",)) or 0) - ledger_before == 60,
        )
        check("the buffer holds its bound", ledger.depth() == hard)
        logger.complete()
        errors = [m for level, m in lines.lines if level == "ERROR"]
        check(
            "sixty dropping spills wrote exactly one ERROR",
            len(errors) == 1 and len(lines.lines) == 1,
            str(lines.lines),
        )
        _settle_one(engine)
        logger.complete()
        warnings = [m for level, m in lines.lines if level == "WARNING"]
        check(
            "a committed write below the bound writes one WARNING with the total",
            len(warnings) == 1 and "60 rows" in warnings[0],
            str(lines.lines),
        )

        # A second outage straight after (the settle left one batch of room,
        # so five of these are dropped): counted, not logged.
        lines.lines.clear()
        _record(engine, _SOFT + 5)
        _settle_one(engine)
        logger.complete()
        check(
            "an outage within the interval of the last line is silent",
            lines.lines == [],
            str(lines.lines),
        )
        # The next outage after the interval carries the silent one's rows.
        ledger._last_drop_line -= DROP_LOG_INTERVAL_SECONDS
        _record(engine, _SOFT + 1)
        logger.complete()
        errors = [m for level, m in lines.lines if level == "ERROR"]
        check(
            "the next logged outage names the rows the silent one lost",
            len(errors) == 1 and "(5 rows were lost in earlier outages" in errors[0],
            str(lines.lines),
        )
        check(
            "the counter holds every dropped event across all three",
            _meter_dropped.value() - metered_before == 60 + 5 + 1,
            str(_meter_dropped.value() - metered_before),
        )
    finally:
        logger.remove(handler)
    while batch := ledger.take():
        ledger.settle(batch, committed=True)
    check(
        "every row that left, committed or dropped, is out of the views",
        all(
            cell.inn[1] == cell.out[1]
            for view in ledger.views()
            for cell in view._cells.values()
        ),
    )


def main() -> bool:
    test_a_drop_moves_nothing_behind_the_cut()
    test_an_outage_is_counted_and_logged_once()
    return finish()


if __name__ == "__main__":
    run_main(main)
