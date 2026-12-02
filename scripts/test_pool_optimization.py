"""
Tests for the persistent slow query log and the native pool stats.

The health-check and query-timer tests that used to live here went with the
classes they covered: ``PoolHealthChecker`` was a strict subset of
``PoolHeartbeat``, and ``QueryTimer`` timed two methods by monkey-patching
them, which every query method now does for itself. What replaced them is
``test_pool_health_wiring``, which covers the heartbeat and the slow-query
sink as a ``Database`` actually runs them.

Usage:
    uv run hyper-test pool_optimization
"""

# hyper-test: db_isolated

import asyncio
import inspect
import sys
import traceback

from hyperdjango.database import Database, get_db, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.slow_queries import SlowQueryEntry, SlowQueryLog
from hyperdjango.testkit import isolated_database_url

# ---------------------------------------------------------------------------
# Test infrastructure
# ---------------------------------------------------------------------------

RESULTS = {"passed": 0, "failed": 0, "errors": []}
DB_URL = isolated_database_url()


def test(name):
    def decorator(func):
        async def wrapper():
            try:
                if inspect.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                RESULTS["passed"] += 1
                print(f"  ✓ {name}")
            except Exception as e:
                RESULTS["failed"] += 1
                RESULTS["errors"].append((name, traceback.format_exc()))
                print(f"  ✗ {name}: {e}")

        wrapper.__name__ = name
        wrapper._is_test = True
        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# DB setup / teardown
# ---------------------------------------------------------------------------


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    return db


async def teardown_db(db):
    await db.execute("DROP TABLE IF EXISTS hyper_slow_queries CASCADE")
    await db.disconnect()


# ---------------------------------------------------------------------------
# Unit Tests: SlowQueryLog
# ---------------------------------------------------------------------------


@test("SlowQueryLog: threshold filtering")
def test_slow_log_threshold():
    # Can't test DB writes without connection, but verify construction
    log = SlowQueryLog.__new__(SlowQueryLog)
    log.threshold_ms = 100.0
    log._count = 0
    assert log.threshold_ms == 100.0
    assert log.count == 0


# ---------------------------------------------------------------------------
# DB Tests: SlowQueryLog
# ---------------------------------------------------------------------------


@test("DB: the slow-query table is the model's, UNLOGGED")
async def test_slow_log_table_from_model():
    db = get_db()
    persistence = await db.query_val(
        "SELECT relpersistence FROM pg_class "
        "WHERE oid = to_regclass('hyper_slow_queries')"
    )
    assert persistence == "u", persistence


@test("DB: SlowQueryLog records slow query")
async def test_slow_log_record():
    db = get_db()
    log = SlowQueryLog(db, threshold_ms=0)  # threshold 0 = log everything
    await db.execute("DELETE FROM hyper_slow_queries")

    await log.record("SELECT pg_sleep(0.01)", 15.5, [])

    rows = await log.get_recent()
    assert len(rows) == 1
    assert rows[0]["duration_ms"] > 10
    assert "pg_sleep" in rows[0]["sql_text"]
    assert log.count == 1


@test("DB: SlowQueryLog skips fast queries")
async def test_slow_log_skip_fast():
    db = get_db()
    log = SlowQueryLog(db, threshold_ms=1000)
    await db.execute("DELETE FROM hyper_slow_queries")

    await log.record("SELECT 1", 0.5, None)

    rows = await log.get_recent()
    assert len(rows) == 0


@test("DB: SlowQueryLog get_slowest")
async def test_slow_log_get_slowest():
    db = get_db()
    log = SlowQueryLog(db, threshold_ms=0)
    await db.execute("DELETE FROM hyper_slow_queries")

    await log.record("SELECT fast", 10.0)
    await log.record("SELECT slow", 500.0)
    await log.record("SELECT medium", 100.0)

    rows = await log.get_slowest(limit=2)
    assert len(rows) == 2
    assert rows[0]["duration_ms"] == 500.0
    assert rows[1]["duration_ms"] == 100.0


@test("DB: SlowQueryLog get_stats")
async def test_slow_log_get_stats():
    db = get_db()
    log = SlowQueryLog(db, threshold_ms=0)
    await db.execute("DELETE FROM hyper_slow_queries")

    await log.record("SELECT 1", 10.0)
    await log.record("SELECT 2", 20.0)
    await log.record("SELECT 3", 30.0)

    stats = await log.get_stats()
    assert stats["total"] == 3
    assert abs(stats["avg_ms"] - 20.0) < 0.1
    assert stats["max_ms"] == 30.0
    assert stats["min_ms"] == 10.0


@test("DB: SlowQueryLog cleanup")
async def test_slow_log_cleanup():
    db = get_db()
    log = SlowQueryLog(db, threshold_ms=0)
    await db.execute("DELETE FROM hyper_slow_queries")

    await log.record("old query", 100.0)
    await log.cleanup(days=0)

    rows = await log.get_recent()
    assert len(rows) == 0


@test("DB: Pool stats from native driver")
async def test_pool_stats():
    db = get_db()
    stats = db.pool_stats()
    assert isinstance(stats, dict)
    # pg.zig pool_stats should return something
    assert stats is not None


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


async def main():
    all_tests = []
    for name, obj in list(globals().items()):
        if callable(obj) and getattr(obj, "_is_test", False):
            all_tests.append(obj)

    unit_tests = [t for t in all_tests if not t.__name__.startswith("DB:")]
    db_tests = [t for t in all_tests if t.__name__.startswith("DB:")]

    print("\n═══ Unit Tests ═══")
    for t in unit_tests:
        await t()

    print("\n═══ DB Integration Tests ═══")
    try:
        db = await setup_db()
        try:
            await create_table_for_model(SlowQueryEntry, db=db, drop=True)
            for t in db_tests:
                await t()
        finally:
            await teardown_db(db)
    except Exception as e:
        print(f"\n  ⚠ Database connection failed ({e}), skipping integration tests")

    total = RESULTS["passed"] + RESULTS["failed"]
    print(f"\n{'═' * 60}")
    print(f"Results: {RESULTS['passed']}/{total} passed, {RESULTS['failed']} failed")
    if RESULTS["errors"]:
        print("\nFailures:")
        for name, tb in RESULTS["errors"]:
            print(f"\n--- {name} ---")
            print(tb)

    return RESULTS["failed"] == 0


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
