# hyper-test: db_isolated
"""Rebuilding aggregates reproduces what was billed, or refuses.

What was wrong: ``MeterEngine.reaggregate`` deleted a range of aggregates and
then re-inserted them bucket size by bucket size, each its own statement with
no transaction — a failure between the DELETE and the INSERTs left the range
empty, and a concurrent write in the gap was lost or counted twice. It took
any range: an unaligned one deleted whole months by their start and rebuilt
only the part of each inside the range. After ``cleanup`` had deleted old raw
events it would still delete that period's billed aggregates and rebuild
nothing. And it grouped by tenant id inside the conflict key's bucket, so two
tenants' events in one bucket made the upsert touch one row twice.

What this proves, against a real database:

- a rebuild over whole months reproduces every aggregate row exactly —
  bucket, sum, count, extremes — including a bucket holding two tenants'
  events;
- a range that does not start and end on a bucket of every size is refused,
  and nothing is deleted;
- after ``cleanup`` removed a month's raw events, rebuilding that month is
  refused and its aggregates are kept;
- a rebuild whose insert fails rolls back its delete: the aggregates are
  exactly as they were.

Run: uv run hyper-test metering_ledger_reaggregate
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.tenancy import TenantKind, TenantRef
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
METER = "ledger_reagg"


def _month(ts: datetime, delta: int) -> datetime:
    """The first instant of the month ``delta`` months from ``ts``'s, in UTC."""
    index = ts.year * 12 + (ts.month - 1) + delta
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)


async def _snapshot(db: Database) -> list[tuple]:
    rows = await db.query(
        "SELECT account_id, dimension_id, bucket_size, bucket_start, value_sum, "
        "value_count, value_min, value_max, tenant_kind, tenant_id "
        "FROM hyper_meter_aggregates "
        "ORDER BY account_id, dimension_id, bucket_size, bucket_start"
    )
    return [tuple(r.values()) for r in rows]


async def _engine(db: Database) -> MeterEngine:
    with override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0):
        engine = MeterEngine(db)
    await engine.ensure_tables()
    for table in (
        "hyper_meter_event_values",
        "hyper_meter_events",
        "hyper_meter_aggregates",
    ):
        await db.execute(f"DELETE FROM {table}")
    await db.execute("UPDATE hyper_meters SET events_retained_from = NULL")
    await engine.define_meter(
        METER,
        [
            DimensionSpec("requests", "counter", "req", "sum"),
            DimensionSpec("latency", "gauge", "ms", "avg"),
        ],
    )
    return engine


async def test_rebuild_reproduces_what_was_billed(db: Database) -> None:
    engine = await _engine(db)
    now = datetime.now(UTC)
    last_month = _month(now, -1) + timedelta(days=3, hours=5)
    # Two id spaces share id 1: the rebuild keeps each event's kind with its id.
    for tenant, kind, value in (
        (1, TenantKind.TENANT, 3),
        (2, TenantKind.ORGANIZATION, 4),
        (1, TenantKind.ORGANIZATION, 5),
    ):
        await engine.record(
            METER,
            "acct:r",
            {"requests": value, "latency": value * 1.5},
            tenant=TenantRef(tenant, kind=kind),
            recorded_at=last_month,
        )
    await engine.record(METER, "acct:r", {"requests": 2, "latency": 0.25})
    before = await _snapshot(db)
    written = await engine.reaggregate(METER, _month(now, -1), _month(now, 1))
    after = await _snapshot(db)
    check(
        "the rebuild writes the rows it replaced",
        written == len(before),
        f"wrote {written} of {len(before)}",
    )
    check(
        "and every aggregate is exactly what was billed",
        after == before,
        f"before={before[:2]} after={after[:2]}",
    )


async def test_unaligned_range_is_refused(db: Database) -> None:
    engine = await _engine(db)
    now = datetime.now(UTC)
    await engine.record(
        METER,
        "acct:u",
        {"requests": 7},
        recorded_at=_month(now, -1) + timedelta(days=2),
    )
    before = await _snapshot(db)
    refused = None
    try:
        await engine.reaggregate(
            METER, _month(now, -1) + timedelta(days=10), _month(now, 1)
        )
    except ValueError as exc:
        refused = str(exc)
    check(
        "a range starting mid-month is refused, naming the bucket",
        refused is not None and "monthly" in refused,
        str(refused),
    )
    check("and nothing was deleted", await _snapshot(db) == before)


async def test_cleaned_range_is_refused(db: Database) -> None:
    engine = await _engine(db)
    now = datetime.now(UTC)
    old = _month(now, -3) + timedelta(days=1)
    await engine.record(METER, "acct:c", {"requests": 9}, recorded_at=old)
    await engine.cleanup(retain_events_days=30, retain_aggregates_days=3650)
    left = await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE account_id = 'acct:c'"
    )
    check("cleanup removed the old raw event", left == 0, str(left))
    before = await _snapshot(db)
    refused = None
    try:
        await engine.reaggregate(METER, _month(now, -3), _month(now, -2))
    except ValueError as exc:
        refused = str(exc)
    check(
        "rebuilding a month whose events are gone is refused",
        refused is not None and "raw events" in refused,
        str(refused),
    )
    check(
        "and its billed aggregates are kept",
        await _snapshot(db) == before and len(before) > 0,
        f"{len(before)} rows",
    )


async def test_failed_rebuild_rolls_back(db: Database) -> None:
    engine = await _engine(db)
    now = datetime.now(UTC)
    await engine.record(
        METER,
        "acct:f",
        {"requests": 4},
        recorded_at=_month(now, -1) + timedelta(days=1),
    )
    before = await _snapshot(db)
    await db.execute(
        "ALTER TABLE hyper_meter_event_values RENAME TO hyper_meter_event_values_off"
    )
    failed = None
    try:
        await engine.reaggregate(METER, _month(now, -1), _month(now, 0))
    except Exception as exc:  # noqa: BLE001 - the failure is the input here
        failed = exc
    finally:
        await db.execute(
            "ALTER TABLE hyper_meter_event_values_off RENAME TO hyper_meter_event_values"
        )
    check("the rebuild failed", failed is not None, repr(failed))
    check(
        "and its delete rolled back with it",
        await _snapshot(db) == before and len(before) > 0,
        f"{len(before)} rows before",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await test_rebuild_reproduces_what_was_billed(db)
        await test_unaligned_range_is_refused(db)
        await test_cleaned_range_is_refused(db)
        await test_failed_rebuild_rolls_back(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
