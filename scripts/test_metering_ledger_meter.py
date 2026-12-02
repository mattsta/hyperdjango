# hyper-test: db_isolated
"""Buffered usage survives a failed flush, is counted once, and is a number.

What was wrong, each with its consequence:

- A flush took every buffered event out of the buffer and then wrote them. On
  any exception nothing was put back, so one database blip deleted billable
  usage (``MeterEngine._flush_locked`` → ``_MeterBuffer.take``), while the
  flusher's own comment claimed the events were "still buffered".
- A flush whose COMMIT landed but whose reply was lost had no way to be
  retried safely: buffered events carried no key, so a re-write would have
  counted the usage twice.
- ``float(value)`` accepted NaN, the infinities and negative counters. A
  negative counter reduced the bill; one NaN made the aggregate NaN forever,
  and a NaN total compares false against every quota limit.
- Two bucket authorities: ``record()`` bucketed by ``date_trunc(unit, NOW())``
  in the connection's session TimeZone, the buffer by Python UTC, and a
  buffered event's row got the FLUSH time — so a rebuild from events produced
  different numbers than were billed.
- Values and aggregates were float8, so ten 0.1s summed to 0.9999999999999999.
- The idempotency key was unique across ALL accounts, so a key another account
  happened to use silently dropped this account's event.
- The flush held its lock across hook announcements, and the quota hook ran
  two queries per dimension per EVENT inside it.

What this proves, against a real database:

- a flush that fails keeps every event buffered, and the retry writes each
  exactly once, with the aggregate equal to the usage;
- a flush that committed and then raised is retried to the same totals — the
  usage is not counted twice;
- NaN, infinity and a negative counter are refused by name at ``record()`` and
  ``record_buffered()``, and the database's CHECK constraints refuse them from
  any writer;
- an event lands in the UTC bucket of the instant it was recorded, whatever the
  session TimeZone and whenever the flush ran, and its row carries that
  instant;
- ten 0.1s sum to exactly 1.0 and the exact total is what a read returns;
- one key used by two accounts records both events, and repeated by one
  account records one;
- hooks run after the flush lock is released, and the quota hook checks once
  per account and dimension per batch;
- past the soft limit a caller drains the buffer inline, and past the hard
  bound drops are counted, never silent.

Run: uv run hyper-test metering_ledger_meter
"""

import asyncio
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.ledger import LedgerEntry, _rows_dropped
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    MeterHook,
    MeterHookContext,
    MeterValueError,
    QuotaEnforcementHook,
    _PendingEvent,
)
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
METER = "ledger_meter"


def _engine(db: Database, max_events: int = 10_000) -> MeterEngine:
    # The background flusher's first tick is a minute away, so every flush in
    # this file is one the test drives: nothing races the checks.
    with (
        override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0),
        override_setting("METERING_BUFFER_MAX_EVENTS", max_events),
    ):
        return MeterEngine(db)


async def _fresh(db: Database) -> MeterEngine:
    engine = _engine(db)
    await _reset(db, engine)
    return engine


async def _reset(db: Database, engine: MeterEngine) -> None:
    await engine.ensure_tables()
    for table in (
        "hyper_meter_event_values",
        "hyper_meter_events",
        "hyper_meter_aggregates",
        "hyper_meter_quotas",
    ):
        await db.execute(f"DELETE FROM {table}")
    await engine.define_meter(
        METER,
        [
            DimensionSpec("requests", "counter", "req", "sum"),
            DimensionSpec("latency", "gauge", "ms", "avg"),
        ],
    )


async def _events(db: Database, account: str) -> int:
    return await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE account_id = $1", account
    )


async def _monthly(db: Database, account: str, dim: str) -> list[dict]:
    return await db.query(
        "SELECT a.bucket_start, a.value_sum, a.value_count FROM hyper_meter_aggregates a "
        "JOIN hyper_meter_dimensions d ON d.id = a.dimension_id "
        "WHERE a.account_id = $1 AND d.name = $2 AND a.bucket_size = 'monthly' "
        "ORDER BY a.bucket_start",
        account,
        dim,
    )


async def _break_values_table(db: Database) -> None:
    await db.execute(
        "ALTER TABLE hyper_meter_event_values RENAME TO hyper_meter_event_values_off"
    )


async def _mend_values_table(db: Database) -> None:
    await db.execute(
        "ALTER TABLE hyper_meter_event_values_off RENAME TO hyper_meter_event_values"
    )


async def test_failed_flush_keeps_every_event(db: Database) -> None:
    engine = await _fresh(db)
    for _ in range(5):
        await engine.record_buffered(METER, "acct:blip", {"requests": 1})
    await _break_values_table(db)
    failed = None
    try:
        await engine.flush_buffer()
    except Exception as exc:  # noqa: BLE001 - the failure is the input here
        failed = exc
    finally:
        await _mend_values_table(db)
    check("the flush reported the failure", failed is not None, repr(failed))
    check(
        "every event is still buffered after the failure",
        engine.buffer_depth() == 5,
        f"depth={engine.buffer_depth()}",
    )
    check("nothing was written", await _events(db, "acct:blip") == 0)
    written = await engine.flush_buffer()
    check("the retry writes all five", written == 5, f"wrote {written}")
    rows = await _monthly(db, "acct:blip", "requests")
    check(
        "and the aggregate is exactly the usage",
        len(rows) == 1 and rows[0]["value_sum"] == 5 and rows[0]["value_count"] == 5,
        str(rows),
    )
    engine.shutdown()


async def test_lost_reply_is_not_counted_twice(db: Database) -> None:
    engine = await _fresh(db)
    for _ in range(4):
        await engine.record_buffered(METER, "acct:reply", {"requests": 2})
    real_write = engine._write_events

    async def commit_then_fail(
        entries: list[LedgerEntry[_PendingEvent]],
    ) -> tuple[list[tuple[LedgerEntry[_PendingEvent], int]], int]:
        await real_write(entries)
        raise ConnectionError("connection reset after COMMIT")

    engine._write_events = commit_then_fail
    failed = None
    try:
        await engine.flush_buffer()
    except ConnectionError as exc:
        failed = exc
    engine._write_events = real_write
    check("the flush was told it failed", failed is not None)
    check(
        "so the events are back in the buffer",
        engine.buffer_depth() == 4,
        f"depth={engine.buffer_depth()}",
    )
    check("though their rows committed", await _events(db, "acct:reply") == 4)
    written = await engine.flush_buffer()
    check(
        "the retry finds every key and writes nothing new",
        written == 0,
        f"wrote {written}",
    )
    check("four events, not eight", await _events(db, "acct:reply") == 4)
    rows = await _monthly(db, "acct:reply", "requests")
    check(
        "the aggregate is the usage, not twice it",
        len(rows) == 1 and rows[0]["value_sum"] == 8 and rows[0]["value_count"] == 4,
        str(rows),
    )
    check("and the buffer is empty", engine.buffer_depth() == 0)
    engine.shutdown()


async def _refused(call) -> str | None:
    try:
        await call
    except MeterValueError as exc:
        return str(exc)
    return None


async def test_values_are_refused_by_name(db: Database) -> None:
    engine = await _fresh(db)
    nan = await _refused(engine.record(METER, "acct:v", {"requests": float("nan")}))
    check(
        "NaN is refused at record(), naming the dimension",
        nan is not None and "requests" in nan and "finite" in nan,
        str(nan),
    )
    inf = await _refused(
        engine.record_buffered(METER, "acct:v", {"latency": float("inf")})
    )
    check("infinity is refused at record_buffered()", inf is not None, str(inf))
    neg = await _refused(engine.record(METER, "acct:v", {"requests": -50}))
    check(
        "a negative counter is refused",
        neg is not None and ">= 0" in neg,
        str(neg),
    )
    text = await _refused(engine.record(METER, "acct:v", {"requests": "5"}))
    check("a string is not a number", text is not None, str(text))
    check("nothing was buffered or written", engine.buffer_depth() == 0)
    check("and no event row exists", await _events(db, "acct:v") == 0)

    gauge = await engine.record(METER, "acct:v", {"latency": -5})
    check("a negative gauge is a legitimate measurement", gauge is not None)

    for label, sql in (
        (
            "hyper_mev_value_finite",
            "INSERT INTO hyper_meter_event_values (event_id, dimension_id, value, "
            "counter) SELECT e.id, d.id, 'NaN'::numeric, false "
            "FROM hyper_meter_events e, hyper_meter_dimensions d LIMIT 1",
        ),
        (
            "hyper_mev_counter_nonneg",
            "INSERT INTO hyper_meter_event_values (event_id, dimension_id, value, "
            "counter) SELECT e.id, d.id, -1, true "
            "FROM hyper_meter_events e, hyper_meter_dimensions d LIMIT 1",
        ),
        (
            "hyper_ma_sum_finite",
            "UPDATE hyper_meter_aggregates SET value_sum = 'NaN'::numeric",
        ),
    ):
        error = None
        try:
            await db.execute(sql)
        except Exception as exc:  # noqa: BLE001 - the refusal is the outcome
            error = str(exc)
        check(
            f"the database refuses it too ({label})",
            error is not None and label in error,
            str(error),
        )
    engine.shutdown()


async def test_one_utc_bucket_authority(db: Database) -> None:
    engine = await _fresh(db)
    # 23:30 UTC on the last day of a month: in a UTC+14 session this instant
    # is already the next month, which is where date_trunc(..., NOW()) put it.
    month_start = datetime.now(UTC).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    last_day = month_start - timedelta(days=1)
    late = last_day.replace(hour=23, minute=30)
    async with db.transaction():
        await db.execute("SET LOCAL TimeZone = 'Pacific/Kiritimati'")
        await engine.record(METER, "acct:tz", {"requests": 1}, recorded_at=late)
    rows = await _monthly(db, "acct:tz", "requests")
    want = late.replace(day=1, hour=0, minute=0)
    check(
        "the event lands in the UTC month it happened in",
        len(rows) == 1 and rows[0]["bucket_start"] == want,
        f"{[str(r['bucket_start']) for r in rows]} want {want}",
    )
    stamp = await db.query_val(
        "SELECT \"timestamp\" FROM hyper_meter_events WHERE account_id = 'acct:tz'"
    )
    check("and its row carries the instant it was recorded", stamp == late, str(stamp))

    earlier = datetime.now(UTC) - timedelta(days=40)
    await engine.record_buffered(
        METER, "acct:when", {"requests": 1}, recorded_at=earlier
    )
    await engine.record_buffered(METER, "acct:when", {"requests": 1})
    await engine.flush_buffer()
    rows = await _monthly(db, "acct:when", "requests")
    check(
        "buffered events keep their own instants through one flush",
        len(rows) == 2 and all(r["value_sum"] == 1 for r in rows),
        str(rows),
    )
    engine.shutdown()


async def test_sums_are_exact(db: Database) -> None:
    engine = await _fresh(db)
    for _ in range(10):
        await engine.record_buffered(METER, "acct:dec", {"latency": 0.1})
    await engine.flush_buffer()
    rows = await _monthly(db, "acct:dec", "latency")
    check(
        "ten 0.1s sum to exactly 1.0 in the database",
        len(rows) == 1 and rows[0]["value_sum"] == Decimal("1.0"),
        str(rows),
    )
    now = datetime.now(UTC)
    result = await engine.query(
        METER,
        "acct:dec",
        "latency",
        "monthly",
        now - timedelta(days=40),
        now + timedelta(days=40),
    )
    check(
        "and the exact total is what a read returns",
        result.exact_sum == Decimal("1.0") and not math.isnan(result.value_sum),
        f"exact={result.exact_sum} float={result.value_sum}",
    )
    engine.shutdown()


async def test_key_is_scoped_to_the_account(db: Database) -> None:
    engine = await _fresh(db)
    a = await engine.record(METER, "acct:ka", {"requests": 1}, idempotency_key="req-1")
    b = await engine.record(METER, "acct:kb", {"requests": 1}, idempotency_key="req-1")
    again = await engine.record(
        METER, "acct:ka", {"requests": 1}, idempotency_key="req-1"
    )
    check("the first account's event is recorded", a is not None)
    check("another account's event with the same key is recorded too", b is not None)
    check("the same key on the same account is a duplicate", again is None)
    check(
        "one event each",
        await _events(db, "acct:ka") == 1 and await _events(db, "acct:kb") == 1,
    )
    engine.shutdown()


class _LockWatcher(MeterHook):
    def __init__(self, engine: MeterEngine) -> None:
        self.engine = engine
        self.locked_during: list[bool] = []

    async def on_events(self, contexts: list[MeterHookContext]) -> None:
        self.locked_during.append(self.engine._flush_lock.locked())


async def test_hooks_after_the_lock_and_once_per_account(db: Database) -> None:
    engine = await _fresh(db)
    watcher = _LockWatcher(engine)
    engine.register_hook(watcher)
    quota = QuotaEnforcementHook(engine)
    engine.register_hook(quota)
    calls: list[tuple[str, str]] = []
    real_check = engine.check_quota

    async def counting_check(
        account_id, meter_name, dimension_name, period, amount=1.0
    ):
        calls.append((account_id, dimension_name))
        return await real_check(account_id, meter_name, dimension_name, period, amount)

    engine.check_quota = counting_check
    for i in range(60):
        await engine.record_buffered(
            METER, f"acct:h{i % 2}", {"requests": 1, "latency": 3}
        )
    await engine.flush_buffer()
    check(
        "hooks ran with the flush lock released",
        watcher.locked_during == [False],
        str(watcher.locked_during),
    )
    check(
        "the quota hook checked once per account and dimension, not per event",
        sorted(calls)
        == sorted(
            [(f"acct:h{i}", d) for i in range(2) for d in ("requests", "latency")]
        ),
        f"{len(calls)} checks: {calls[:6]}",
    )
    engine.shutdown()


async def test_backpressure_and_the_bound(db: Database) -> None:
    engine = _engine(db, max_events=4)
    await _reset(db, engine)
    for _ in range(4):
        await engine.record_buffered(METER, "acct:bp", {"requests": 1})
    check(
        "at the soft limit the caller drained the buffer inline",
        engine.buffer_depth() == 0 and await _events(db, "acct:bp") == 4,
        f"depth={engine.buffer_depth()}",
    )

    await _break_values_table(db)
    try:
        before = _rows_dropped.value(("meter",)) or 0
        raised = None
        try:
            for _ in range(55):
                await engine.record_buffered(METER, "acct:bp", {"requests": 1})
        except Exception as exc:  # noqa: BLE001 - recording must not raise
            raised = exc
        after = _rows_dropped.value(("meter",)) or 0
    finally:
        await _mend_values_table(db)
    check("recording never raised while the database refused", raised is None)
    check(
        "the buffer holds at its hard bound (ten times the soft limit)",
        engine.buffer_depth() == 40,
        f"depth={engine.buffer_depth()}",
    )
    check(
        "and the fifteen dropped are counted",
        after - before == 15,
        f"counted {after - before}",
    )
    engine.shutdown()


async def run_tests() -> None:
    tel_metrics.enable()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── a failed flush loses nothing, a retry doubles nothing ──")
        await test_failed_flush_keeps_every_event(db)
        await test_lost_reply_is_not_counted_twice(db)
        print("\n── a value is a finite number ──")
        await test_values_are_refused_by_name(db)
        print("\n── time and arithmetic ──")
        await test_one_utc_bucket_authority(db)
        await test_sums_are_exact(db)
        await test_key_is_scoped_to_the_account(db)
        print("\n── hooks and backpressure ──")
        await test_hooks_after_the_lock_and_once_per_account(db)
        await test_backpressure_and_the_bound(db)
    finally:
        tel_metrics.disable()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
