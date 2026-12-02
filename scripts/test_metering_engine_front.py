# hyper-test: unit
"""A thread's front of the meter engine is never staler than the engine.

What was wrong, and why it mattered: every buffered record read the engine's
shared state — the generation recheck instant, the meter table and the ref in
it, the active-account set, the dimension table, the flusher, the ledger and
the backpressure depth. On free-threaded 3.14 a read of a shared object writes
its reference count, so twenty-four threads recording read those at 4-25 % of
the machine's control, whatever the ledger did.

Each thread now resolves a record through a front of its own (a native thread
slot holds it): copies of the meter refs, active accounts and dimension kinds,
its own recheck instant and depth bound, and its shard of the ledger. A copy is
only right while it matches the engine, so the front is labelled with the
engine's state epoch and starts over when the epoch moves. What this proves:

- a generation adopted after a thread cached a meter as active refuses that
  meter on the thread's very next record;
- a meter redefinition that turns a counter dimension into a measure is seen
  on the next record: define_meter moves the epoch, so a negative value the
  counter refused is then accepted;
- a resolution that straddles a generation drop is used for that record but
  not kept in the front, so the next record resolves again rather than
  serving the pre-drop answer until the next drop;
- deactivating an account the front holds as active refuses it next record;
- the depth an event is compared against is the engine's bound, and a record
  from a thread's shard lands in the ledger (depth, key per shard).

Run: uv run hyper-test metering_engine_front
"""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field

from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    MeterInactiveError,
    MeterValueError,
    _MeterFlusher,
    _MeterRef,
)
from hyperdjango.testkit import check, finish, run_main

_METER = "front_meter"
_METER_ID = 11
_DIM_ID = 110


def _drive[T](coro: Coroutine[None, None, T]) -> T:
    """Run a coroutine that completes without suspending."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("the coroutine suspended")


def _refused(coro: Coroutine[None, None, None]) -> BaseException | None:
    try:
        _drive(coro)
    except (MeterInactiveError, MeterValueError) as exc:
        return exc
    return None


@dataclass(slots=True)
class _DefiningDb:
    """Answers define_meter's two statements the way PostgreSQL would."""

    statements: list[str] = field(default_factory=list)

    async def query_one(self, sql: str, *params: object) -> dict[str, object]:
        self.statements.append(sql)
        if "INSERT INTO hyper_meters " in sql:
            return {"id": _METER_ID, "is_active": True}
        # The dimension upsert: its id, and the type it had before (None:
        # it is new, so nothing was retyped).
        return {"id": _DIM_ID, "was": None}


def _reread_dimension(engine: MeterEngine) -> None:
    """What the engine's re-read of the ``requests`` dimension finds (no
    database here): a generation drop empties the dimension cache too."""
    engine._dim_cache[(_METER_ID, "requests")] = _DIM_ID
    engine._dim_counter[_DIM_ID] = True


def _warm_engine() -> MeterEngine:
    engine = MeterEngine(None)
    engine._generation_recheck_monotonic = float("inf")
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, True)
    _reread_dimension(engine)
    engine._account_active["acct:a"] = True
    engine._flusher = _MeterFlusher(engine, 3600.0)
    return engine


def test_a_generation_refuses_a_cached_meter_next_record() -> None:
    print("\n== a meter deactivated elsewhere is refused on the next record ==")
    engine = _warm_engine()
    first = _refused(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    check("the first record is accepted (the front now holds the meter)", not first)
    engine.adopt_generation(1)
    # What the re-read after the drop finds: the meter is off.
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, False)
    engine._account_active["acct:a"] = True
    _reread_dimension(engine)
    second = _refused(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    check(
        "the next record on the same thread is refused by name",
        isinstance(second, MeterInactiveError),
        repr(second),
    )
    check("only the first was buffered", engine.buffer_depth() == 1)


def test_a_redefinition_reaches_the_front() -> None:
    print("\n== define_meter turning a counter into a measure is seen next ==")
    engine = _warm_engine()
    refused = _refused(engine.record_buffered(_METER, "acct:a", {"requests": -1}))
    check(
        "a counter refuses a negative value",
        isinstance(refused, MeterValueError),
        repr(refused),
    )
    engine.db = _DefiningDb()
    asyncio.run(
        engine.define_meter(_METER, [DimensionSpec("requests", "gauge", "req", "avg")])
    )
    accepted = _refused(engine.record_buffered(_METER, "acct:a", {"requests": -1}))
    check(
        "after the redefinition the same thread accepts it as a measure",
        accepted is None,
        repr(accepted),
    )


def test_a_straddling_resolution_is_not_kept() -> None:
    print("\n== a resolution that straddles a drop is not kept in the front ==")
    engine = _warm_engine()
    engine._meter_cache.clear()
    calls = [0]

    async def resolve_during_a_drop(meter_name: str) -> _MeterRef:
        calls[0] += 1
        if calls[0] == 1:
            # The row this resolution read predates a drop that lands while
            # it is in flight.
            engine.adopt_generation(engine._generation + 1)
            # The account's re-read after the drop (no database here).
            engine._account_active["acct:a"] = True
            _reread_dimension(engine)
        return _MeterRef(_METER_ID, True)

    engine._meter_ref = resolve_during_a_drop
    _drive(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    _drive(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    check(
        "the second record resolved the meter again",
        calls[0] == 2,
        f"resolutions {calls[0]}",
    )
    _drive(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    check(
        "and a resolution inside one epoch is kept",
        calls[0] == 2,
        f"resolutions {calls[0]}",
    )


def test_a_deactivated_account_is_refused_next_record() -> None:
    print("\n== an account the front holds as active, then deactivated ==")
    engine = _warm_engine()
    _drive(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    engine.adopt_generation(1)
    engine._meter_cache[_METER] = _MeterRef(_METER_ID, True)
    _reread_dimension(engine)

    async def inactive(account_id: str) -> bool:
        return False

    engine._account_is_active = inactive
    refused = _refused(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    check(
        "the account is refused by name",
        isinstance(refused, MeterInactiveError) and "account" in str(refused),
        repr(refused),
    )


def test_records_land_in_the_ledger_through_the_shard() -> None:
    print("\n== a thread's records land in the ledger through its shard ==")
    engine = _warm_engine()
    for _ in range(5):
        _drive(engine.record_buffered(_METER, "acct:a", {"requests": 1}))
    batch = engine._ledger.take()
    check("all five are buffered and taken", len(batch) == 5, str(len(batch)))
    prefixes = {entry.key.rsplit(".", 1)[0] for entry in batch}
    check(
        "keyed by this thread's shard, one sequence",
        len(prefixes) == 1
        and [int(e.key.rsplit(".", 1)[1]) for e in batch] == [1, 2, 3, 4, 5],
        str([entry.key for entry in batch]),
    )
    engine._ledger.settle(batch, committed=True)


def main() -> bool:
    test_a_generation_refuses_a_cached_meter_next_record()
    test_a_redefinition_reaches_the_front()
    test_a_straddling_resolution_is_not_kept()
    test_a_deactivated_account_is_refused_next_record()
    test_records_land_in_the_ledger_through_the_shard()
    return finish()


if __name__ == "__main__":
    run_main(main)
