# hyper-test: db_isolated
"""Adding a dimension to a live meter: ``MeterEngine.add_dimensions``.

A meter whose dimensions follow a set that grows while the service runs — a
metric catalog extended by a row — gains a dimension the first time one of
the new codes is recorded. ``define_meter`` is the boot declaration: it
restates every dimension, reorders them to the list given and drops every
thread's cached front. ``add_dimensions`` writes only what is missing and
moves nothing already defined.

What this proves, against a real database:

- the names added come back in the order given; a name already defined is
  left as it is (type, unit, order) and not reported as added; the meter's
  earlier dimensions keep their order and the new ones follow them;
- a second call is answered from the engine with no statement, and does not
  drop the engine's cached state (the state epoch does not move);
- another engine (another process) that never saw the addition records and
  corrects the new dimension — it is resolved from its row;
- two engines adding the same name at once leave ONE row;
- an addition is published to the engine's shared cache only at COMMIT (never
  inside the adding transaction, never after its rollback); a redefinition
  that retypes a dimension raises the metering generation, and an engine
  adopting it reads the new kind;
- an addition made inside a caller's transaction joins it: the rollback
  takes the dimension and the event beside it, the engine forgets the id of
  the row that never committed, adds it again and records against it;
- refused by name, with nothing written: a name the meter already defines
  with another type (even beside a new name in the same call), a name given
  twice, a meter that is not defined.

Run: uv run hyper-test metering_add_dimensions
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    CorrectsEvent,
    DimensionConflictError,
    DimensionSpec,
    MeterEngine,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "catalog_driven"
ACCOUNT = "org:add-dimensions"


async def _dimensions(db: Database) -> list[tuple[str, str, str, int]]:
    rows = await db.query(
        "SELECT d.name, d.dimension_type, d.unit, d.sort_order "
        "FROM hyper_meter_dimensions d JOIN hyper_meters m ON m.id = d.meter_id "
        "WHERE m.name = $1 ORDER BY d.sort_order, d.id",
        METER,
    )
    return [(r["name"], r["dimension_type"], r["unit"], r["sort_order"]) for r in rows]


async def test_adds_only_what_is_missing(engine: MeterEngine, db: Database) -> None:
    epoch = engine._state_epoch  # noqa: SLF001 — the property under test
    added = await engine.add_dimensions(
        METER,
        [
            DimensionSpec("images", "counter", "image", "sum"),
            DimensionSpec("tokens", "counter", "IGNORED", "sum"),
            DimensionSpec("calls", "counter", "call", "sum"),
        ],
    )
    check(
        "the names added come back in the order given; a defined one is not",
        added == ("images", "calls"),
        str(added),
    )
    check(
        "the defined dimensions keep their type, unit and order; the new ones "
        "follow them",
        await _dimensions(db)
        == [
            ("tokens", "counter", "tokens", 0),
            ("latency", "gauge", "ms", 1),
            ("images", "counter", "image", 2),
            ("calls", "counter", "call", 3),
        ],
        str(await _dimensions(db)),
    )
    check(
        "adding does not drop the engine's cached state (the epoch holds)",
        engine._state_epoch == epoch,  # noqa: SLF001 — the property under test
        f"{epoch} → {engine._state_epoch}",  # noqa: SLF001
    )
    again = await engine.add_dimensions(
        METER, [DimensionSpec("images", "counter", "image", "sum")]
    )
    check("a second addition of the same name adds nothing", again == (), str(again))


async def test_another_engine_records_the_new_dimension(db: Database) -> None:
    other = MeterEngine(db)
    await other.record(
        METER, ACCOUNT, {"images": 3, "tokens": 10}, idempotency_key="one"
    )
    total = await db.query_val(
        "SELECT SUM(v.value) FROM hyper_meter_event_values v "
        "JOIN hyper_meter_dimensions d ON d.id = v.dimension_id "
        "WHERE d.name = 'images'",
    )
    check(
        "an engine that never saw the addition records the new dimension",
        total is not None and int(total) == 3,
        str(total),
    )
    outcome = await other.correct(
        METER,
        ACCOUNT,
        CorrectsEvent("one"),
        {"images": -1, "calls": 2},
        idempotency_key="one:fix",
        reason="a counted image did not happen; two calls did",
    )
    check(
        "and corrects it — and another added dimension the event never carried",
        outcome.applied and outcome.deltas.get("images") == -1,
        str(outcome),
    )
    other.shutdown()


async def test_concurrent_additions_leave_one_row(db: Database) -> None:
    first, second = MeterEngine(db), MeterEngine(db)
    spec = [DimensionSpec("seconds", "counter", "second", "sum")]
    results = await asyncio.gather(
        first.add_dimensions(METER, spec), second.add_dimensions(METER, spec)
    )
    rows = [d for d in await _dimensions(db) if d[0] == "seconds"]
    check(
        "two engines adding one name at once leave one row; one of them added it",
        len(rows) == 1 and sorted(results) == [(), ("seconds",)],
        f"{rows} {results}",
    )
    first.shutdown()
    second.shutdown()


class _RolledBack(RuntimeError):
    """Raised to roll a caller's transaction back."""


async def test_an_addition_rolls_back_with_its_caller(
    engine: MeterEngine, db: Database
) -> None:
    try:
        async with db.transaction():
            await engine.add_dimensions(
                METER, [DimensionSpec("minutes", "counter", "minute", "sum")]
            )
            await engine.record(
                METER, ACCOUNT, {"minutes": 4}, idempotency_key="rolled-back"
            )
            raise _RolledBack
    except _RolledBack:
        pass
    kept = [d for d in await _dimensions(db) if d[0] == "minutes"]
    event = await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE idempotency_key = $1",
        "rolled-back",
    )
    check(
        "an addition made inside a caller's transaction rolls back with it, "
        "the event beside it too",
        kept == [] and int(event) == 0,
        f"{kept} {event}",
    )
    added = await engine.add_dimensions(
        METER, [DimensionSpec("minutes", "counter", "minute", "sum")]
    )
    check(
        "the engine forgot the rolled-back row: the name is added again",
        added == ("minutes",),
        str(added),
    )
    await engine.record(METER, ACCOUNT, {"minutes": 2}, idempotency_key="after")
    total = await db.query_val(
        "SELECT SUM(v.value) FROM hyper_meter_event_values v "
        "JOIN hyper_meter_dimensions d ON d.id = v.dimension_id "
        "WHERE d.name = 'minutes'",
    )
    check(
        "and the engine that added it records against it after the rollback",
        total is not None and int(total) == 2,
        str(total),
    )


async def test_published_only_after_commit(engine: MeterEngine, db: Database) -> None:
    """The engine's shared cache — what every other thread's record resolves
    from — learns an added dimension's id at COMMIT, never before: before,
    another thread would take an id whose row it cannot see (blocking on the
    foreign key), and after a rollback carry a dead id in its buffer."""
    meter_id = await engine._resolve_meter(METER)  # noqa: SLF001 — the resolution under test
    key = (meter_id, "hours")
    seen_inside: list[bool] = []
    async with db.transaction():
        await engine.add_dimensions(
            METER, [DimensionSpec("hours", "counter", "hour", "sum")]
        )
        # The adding transaction itself resolves (and records against) it.
        await engine.record(METER, ACCOUNT, {"hours": 1}, idempotency_key="hours-1")
        seen_inside.append(key in engine._dim_cache)  # noqa: SLF001 — the property under test
    check(
        "inside the adding transaction the shared cache does not hold the new id",
        seen_inside == [False],
        str(seen_inside),
    )
    check(
        "after its COMMIT it does",
        key in engine._dim_cache,  # noqa: SLF001 — the property under test
    )
    rolled = (meter_id, "days")
    try:
        async with db.transaction():
            await engine.add_dimensions(
                METER, [DimensionSpec("days", "counter", "day", "sum")]
            )
            raise _RolledBack
    except _RolledBack:
        pass
    check(
        "after a rollback it never did",
        rolled not in engine._dim_cache,  # noqa: SLF001 — the property under test
    )


async def test_retyped_dimension_moves_the_generation(
    engine: MeterEngine, db: Database
) -> None:
    """A redefinition that changes a dimension's type raises the metering
    generation, which makes every other process's engine drop what it
    resolved — so none keeps judging a gauge as a counter."""
    other = MeterEngine(db)
    meter_id = await other._resolve_meter(METER)  # noqa: SLF001 — the resolution under test
    await other._resolve_dimension(meter_id, "latency")  # noqa: SLF001
    before = await db.query_val(
        "SELECT value FROM hyper_auth_generations WHERE name = 'metering'"
    )
    dims = await _dimensions(db)
    await engine.define_meter(
        METER,
        [
            DimensionSpec(name, "counter" if name == "latency" else kind, unit, "sum")
            for name, kind, unit, _ in dims
        ],
    )
    after = await db.query_val(
        "SELECT value FROM hyper_auth_generations WHERE name = 'metering'"
    )
    other.adopt_generation(int(after))
    _, counter = await other._resolve_dimension_kind(meter_id, "latency")  # noqa: SLF001
    check(
        "retyping latency gauge → counter raised the metering generation, and "
        "another engine adopting it reads the new kind",
        int(after) > int(before or 0) and counter,
        f"{before} → {after}, counter={counter}",
    )
    unchanged = await db.query_val(
        "SELECT value FROM hyper_auth_generations WHERE name = 'metering'"
    )
    await engine.define_meter(
        METER,
        [
            DimensionSpec(name, kind, unit, "sum")
            for name, kind, unit, _ in await _dimensions(db)
        ],
    )
    check(
        "a redefinition that retypes nothing leaves the generation alone",
        await db.query_val(
            "SELECT value FROM hyper_auth_generations WHERE name = 'metering'"
        )
        == unchanged,
    )
    other.shutdown()


async def test_refusals_write_nothing(engine: MeterEngine, db: Database) -> None:
    before = await _dimensions(db)
    try:
        await engine.add_dimensions(
            METER,
            [
                DimensionSpec("fresh", "counter", "unit", "sum"),
                DimensionSpec("latency", "counter", "ms", "sum"),
            ],
        )
        refused = False
    except DimensionConflictError as exc:
        refused = "latency" in str(exc) and "gauge" in str(exc)
    check(
        "a name defined with another type is refused by name, and the new name "
        "beside it is not written",
        refused and await _dimensions(db) == before,
        str(await _dimensions(db)),
    )
    try:
        await engine.add_dimensions(
            METER,
            [
                DimensionSpec("twice", "counter", "unit", "sum"),
                DimensionSpec("twice", "counter", "unit", "sum"),
            ],
        )
        twice = False
    except ValueError as exc:
        twice = "twice" in str(exc)
    check("a name given twice is refused", twice and await _dimensions(db) == before)
    try:
        await engine.add_dimensions(
            "no_such_meter", [DimensionSpec("x", "counter", "unit", "sum")]
        )
        missing = False
    except ValueError as exc:
        missing = "no_such_meter" in str(exc)
    check("a meter that is not defined is refused", missing)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await engine.define_meter(
            METER,
            [
                DimensionSpec("tokens", "counter", "tokens", "sum"),
                DimensionSpec("latency", "gauge", "ms", "last"),
            ],
        )
        print("\n── only what is missing ──")
        await test_adds_only_what_is_missing(engine, db)
        print("\n── across engines ──")
        await test_another_engine_records_the_new_dimension(db)
        await test_concurrent_additions_leave_one_row(db)
        print("\n── inside a caller's transaction ──")
        await test_an_addition_rolls_back_with_its_caller(engine, db)
        await test_published_only_after_commit(engine, db)
        print("\n── refused by name ──")
        await test_refusals_write_nothing(engine, db)
        print("\n── a retyped dimension reaches other processes ──")
        await test_retyped_dimension_moves_the_generation(engine, db)
        engine.shutdown()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
