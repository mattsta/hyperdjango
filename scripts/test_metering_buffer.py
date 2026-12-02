"""Buffered metering writes every event exactly once, coalesced, and binds quotas.

The metering middleware used to put a three-statement write transaction on
every request, and every request from one account contended for the SAME
aggregate row in each of the three buckets. Measured at 45,090 rps without it
and 2,845 with, and — worse than the constant — it did not scale: throughput
peaked at four concurrent connections and FELL from there while latency grew,
which is a per-account ceiling no hardware moves.

Events are now buffered and the aggregate deltas coalesced, so N requests cost
one batch rather than N transactions. That is only worth anything if the data
is still exact, which is what these checks are for:

- every event is written, exactly once, with nothing lost or duplicated;
- the coalesced sums, counts, minima and maxima equal what per-event writes
  would have produced;
- an event lands in the bucket it HAPPENED in, not the one its flush happened
  in, so a buffer spanning a boundary does not move usage between periods;
- a quota sees usage that is buffered but not yet written, because otherwise
  the limit has a hole exactly one flush interval wide;
- shutdown writes what is pending, so a deployment does not lose usage.

Run: uv run hyper-test metering_buffer
"""

# hyper-test: db_isolated

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    _bucket_start,
)
from hyperdjango.testkit import (
    await_until,
    check,
    event_wait_ceiling,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

METER = "buffer_probe"


async def _fresh(db: Database) -> MeterEngine:
    engine = MeterEngine(db)
    await engine.ensure_tables()
    await db.execute("DELETE FROM hyper_meter_event_values")
    await db.execute("DELETE FROM hyper_meter_events")
    await db.execute("DELETE FROM hyper_meter_aggregates")
    await db.execute("DELETE FROM hyper_meter_quotas")
    await engine.define_meter(
        METER,
        [
            DimensionSpec("requests", "counter", "req", "sum"),
            DimensionSpec("bytes", "gauge", "b", "sum"),
        ],
    )
    return engine


async def _agg(db: Database, account: str, dim: str, bucket: str) -> dict:
    rows = await db.query(
        "SELECT a.value_sum, a.value_count, a.value_min, a.value_max "
        "FROM hyper_meter_aggregates a "
        "JOIN hyper_meter_dimensions d ON d.id = a.dimension_id "
        "WHERE a.account_id = $1 AND d.name = $2 AND a.bucket_size = $3",
        account,
        dim,
        bucket,
    )
    return rows[0] if rows else {}


async def test_no_event_is_lost_or_duplicated(db: Database) -> None:
    """The baseline promise: buffering changes when, never whether."""
    engine = await _fresh(db)
    for i in range(250):
        await engine.record_buffered(METER, f"acct:{i % 5}", {"requests": 1})
    check("everything is pending before the flush", engine.buffer_depth() == 250)

    written = await engine.flush_buffer()
    check("the flush reports what it wrote", written == 250, f"wrote {written}")
    check("and the buffer is empty after", engine.buffer_depth() == 0)

    total = await db.query_val("SELECT count(*) FROM hyper_meter_events")
    check("every event has a row", total == 250, f"{total} rows")
    values = await db.query_val("SELECT count(*) FROM hyper_meter_event_values")
    check("and every event has its dimension value", values == 250, f"{values} rows")
    engine.shutdown()


async def test_coalesced_aggregates_match_per_event_arithmetic(db: Database) -> None:
    """The sums must equal what unbuffered writes would have produced."""
    engine = await _fresh(db)
    sizes = [10.0, 3.0, 25.0, 7.0, 25.0, 1.0]
    for size in sizes:
        await engine.record_buffered(METER, "acct:math", {"bytes": size})
    await engine.flush_buffer()

    row = await _agg(db, "acct:math", "bytes", "monthly")
    check("the sum is exact", row.get("value_sum") == sum(sizes), str(row))
    check("the count is exact", row.get("value_count") == len(sizes), str(row))
    check("the minimum is exact", row.get("value_min") == min(sizes), str(row))
    check("the maximum is exact", row.get("value_max") == max(sizes), str(row))
    engine.shutdown()


async def test_coalescing_actually_collapses_the_writes(db: Database) -> None:
    """If it did not, there would be no reason to accept the durability trade."""
    engine = await _fresh(db)
    for i in range(300):
        await engine.record_buffered(METER, f"acct:{i % 3}", {"requests": 1})
    await engine.flush_buffer()

    rows = await db.query_val("SELECT count(*) FROM hyper_meter_aggregates")
    # 3 accounts x 1 dimension x 3 bucket sizes.
    check(
        "300 events produce 9 aggregate rows, not 900 upserts",
        rows == 9,
        f"{rows} aggregate rows",
    )
    engine.shutdown()


async def test_an_event_lands_in_the_bucket_it_happened_in(db: Database) -> None:
    """A buffer spanning a boundary must not move usage into the later period."""
    engine = await _fresh(db)
    now = datetime.now(UTC)
    earlier = now - timedelta(days=40)
    check(
        "two timestamps 40 days apart fall in different monthly buckets",
        _bucket_start(earlier, "monthly") != _bucket_start(now, "monthly"),
    )
    await engine.record_buffered(
        METER, "acct:time", {"requests": 1}, recorded_at=earlier
    )
    await engine.record_buffered(METER, "acct:time", {"requests": 1})
    await engine.flush_buffer()

    rows = await db.query(
        "SELECT a.bucket_start, a.value_sum FROM hyper_meter_aggregates a "
        "JOIN hyper_meter_dimensions d ON d.id = a.dimension_id "
        "WHERE a.account_id = $1 AND d.name = 'requests' "
        "AND a.bucket_size = 'monthly' ORDER BY a.bucket_start",
        "acct:time",
    )
    check(
        "the two events land in two monthly buckets, not one",
        len(rows) == 2 and all(r["value_sum"] == 1.0 for r in rows),
        str([(str(r["bucket_start"]), r["value_sum"]) for r in rows]),
    )
    engine.shutdown()


async def test_a_quota_sees_usage_that_is_still_buffered(db: Database) -> None:
    """Otherwise the limit has a hole exactly one flush interval wide."""
    engine = await _fresh(db)
    await engine.set_quota("acct:quota", METER, "requests", "monthly", 3.0, "reject")

    for _ in range(3):
        await engine.record_buffered(METER, "acct:quota", {"requests": 1})
    check("nothing is written yet", engine.buffer_depth() == 3)

    decision = await engine.check_quota("acct:quota", METER, "requests", "monthly")
    check(
        "the quota binds on buffered usage alone",
        not decision.allowed,
        f"allowed={decision.allowed} remaining={decision.remaining} — the limit "
        "is blind for a whole flush interval",
    )

    await engine.flush_buffer()
    after = await engine.check_quota("acct:quota", METER, "requests", "monthly")
    check(
        "and still binds once the same usage is written",
        not after.allowed,
        "the buffered usage was counted twice or not at all",
    )
    engine.shutdown()


async def test_shutdown_writes_what_is_pending(db: Database) -> None:
    """Without it every deployment loses usage, not only a crash."""
    engine = await _fresh(db)
    for _ in range(17):
        await engine.record_buffered(METER, "acct:bye", {"requests": 1})
    check("events are pending", engine.buffer_depth() == 17)

    engine.shutdown()

    # The flusher writes on its way out, on its own thread: converge on the
    # rows, under the file's budget (it polled a fixed 5 s).
    async def written_now() -> int:
        return await db.query_val(
            "SELECT count(*) FROM hyper_meter_events e WHERE e.account_id = 'acct:bye'"
        )

    async def all_written() -> bool:
        return await written_now() == 17

    with contextlib.suppress(TimeoutError):
        await await_until(all_written, event_wait_ceiling(), desc="shutdown flush")
    written = await written_now()
    check(
        "shutdown wrote every pending event",
        written == 17,
        f"{written} of 17 written",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── nothing lost, nothing doubled ──")
        await test_no_event_is_lost_or_duplicated(db)
        await test_coalesced_aggregates_match_per_event_arithmetic(db)
        await test_coalescing_actually_collapses_the_writes(db)

        print("\n── time and limits ──")
        await test_an_event_lands_in_the_bucket_it_happened_in(db)
        await test_a_quota_sees_usage_that_is_still_buffered(db)

        print("\n── and shutdown ──")
        await test_shutdown_writes_what_is_pending(db)
    finally:
        await db.disconnect()


#: The background flusher's interval here: its maximum. Every check in this
#: file flushes explicitly (or by shutdown) and counts what is pending first;
#: at the 1 s default, a record loop that took longer than a second on a slow
#: runner had one event written by a timed tick mid-loop ("wrote 249").
FLUSHER_OUT_OF_THE_WAY_S = 60.0


def main() -> bool:
    with override_setting("METERING_FLUSH_INTERVAL_SECONDS", FLUSHER_OUT_OF_THE_WAY_S):
        asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
