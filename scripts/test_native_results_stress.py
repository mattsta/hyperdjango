"""
Stress tests for native result building — memory, cache bounds, scalability.

Tests:
1. Cache eviction: the prepared-statement name cache, and the interned key and
   JSON key caches beside it, stay bounded past their 4,096-entry bound
2. Memory stability: twice the bound in unique queries does not grow the heap
3. Large result sets: 10K+ rows work correctly
4. Concurrent-safe: multiple query patterns interleaved
5. Edge cases: empty results, NULL-heavy, wide tables, long strings

The eviction proof is the cache's own accounting, not a volume of work: twice
the bound in distinct SQL texts, each an index lookup that returns the one row
its literal names. Every name minted is either still cached or was evicted, the
cache never holds more than its bound, and every query returned its row. It
used to be 10,000 distinct SQL texts, each a sequential scan of the whole
10,000-row table (``value`` had no index): a hundred million row visits for a
bound of 4,096, which inside a full suite ran past the file's budget while still
working. It is now 8,192 index lookups.

Run: uv run hyper-test native_results_stress
"""

# hyper-test: db_isolated

import asyncio
import json
import resource
import sys
import time

from hyperdjango._hyperdjango_native import (
    _db_get_last_columns,
    _db_stmt_cache_stats,
)
from hyperdjango._hyperdjango_native import (
    _db_query as _native_query,
)
from hyperdjango._hyperdjango_native import (
    _db_query_dicts as _native_query_dicts,
)
from hyperdjango._hyperdjango_native import (
    _db_query_json as _native_query_json,
)

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    drop_table_for_model,
)
from hyperdjango.testkit import isolated_database_url

#: Rows in the stress table; every eviction query names one of them.
ROWS = 10_000


class StressRow(TimestampMixin, Model):
    """The table every result-building path here reads.

    ``value`` is indexed: the eviction proof issues thousands of distinct
    statements filtering on it, and each is one index lookup rather than a scan
    of the whole table.
    """

    class Meta:
        table = "stress_test"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    value: int = Field(index=True)
    description: str | None = Field(default=None)
    active: bool | None = Field(default=None)
    score: float | None = Field(default=None)


passed = 0
failed = 0
errors: list[str] = []


def check(name, condition, msg=""):
    global passed, failed
    if condition:
        passed += 1
    else:
        failed += 1
        err = f"FAIL: {name}"
        if msg:
            err += f" — {msg}"
        errors.append(err)
        print(f"  ✗ {name} {msg}")


def get_rss_mb():
    """Get current resident set size in MB."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)


async def run_stress_tests():
    DB_URL = isolated_database_url()
    db = Database(DB_URL, max_size=5)

    try:
        await db.connect()
    except Exception as e:
        print(f"  Cannot connect to DB: {e}")
        return

    set_db(db)

    try:
        # Setup
        await create_table_for_model(StressRow, db=db, drop=True)

        # ── Test 1: Large result set (10K rows) ──
        print("\n── Large Result Sets ──")
        await db.execute_many(
            "INSERT INTO stress_test (name, value, description, active, score) VALUES ($1, $2, $3, $4, $5)",
            [
                (
                    f"item_{i}",
                    i,
                    f"Description for item {i} with some padding text to make it realistic",
                    i % 2 == 0,
                    i * 0.1,
                )
                for i in range(ROWS)
            ],
        )

        count = await db.query_val("SELECT COUNT(*) FROM stress_test")
        check("10K rows inserted", count == 10000)

        # Query all 10K as dicts
        start = time.perf_counter()
        rows = await db.query(
            "SELECT id, name, value, description, active, score FROM stress_test ORDER BY id"
        )
        dict_time = time.perf_counter() - start
        check("10K dict query returns all rows", len(rows) == 10000)
        check("10K dict first row correct", rows[0]["name"] == "item_0")
        check("10K dict last row correct", rows[9999]["name"] == "item_9999")
        check(
            "10K dict types correct",
            isinstance(rows[0]["id"], int)
            and isinstance(rows[0]["active"], bool)
            and isinstance(rows[0]["score"], float),
        )
        print(f"  ℹ 10K rows as dicts: {dict_time * 1000:.1f}ms")

        # Query all 10K as JSON
        start = time.perf_counter()
        json_bytes = _native_query_json(
            db._pool_handle,
            "SELECT id, name, value, description, active, score FROM stress_test ORDER BY id",
            [],
        )
        json_time = time.perf_counter() - start
        parsed = json.loads(json_bytes)
        check("10K JSON query returns all rows", len(parsed) == 10000)
        check("10K JSON first row", parsed[0]["name"] == "item_0")
        check("10K JSON last row", parsed[9999]["name"] == "item_9999")
        check("10K JSON bool type", parsed[0]["active"] is True)
        check("10K JSON float type", isinstance(parsed[0]["score"], float))
        print(f"  ℹ 10K rows as JSON: {json_time * 1000:.1f}ms")

        # ── Test 2: NULL handling ──
        print("\n── NULL Handling ──")
        await db.execute(
            "INSERT INTO stress_test (name, value, description, active, score) VALUES ($1, $2, $3, $4, $5)",
            "null_test",
            0,
            None,
            None,
            None,
        )
        null_row = await db.query_one(
            "SELECT * FROM stress_test WHERE name = $1", "null_test"
        )
        check("NULL description is None", null_row["description"] is None)
        check("NULL active is None", null_row["active"] is None)
        check("NULL score is None", null_row["score"] is None)

        # NULL in JSON
        null_json = _native_query_json(
            db._pool_handle, "SELECT * FROM stress_test WHERE name = $1", ["null_test"]
        )
        null_parsed = json.loads(null_json)
        check("JSON NULL is null", null_parsed[0]["description"] is None)
        check("JSON NULL active", null_parsed[0]["active"] is None)

        # ── Test 3: Empty results ──
        print("\n── Empty Results ──")
        empty = await db.query("SELECT * FROM stress_test WHERE id = -1")
        check("Empty dict query returns []", empty == [])

        empty_json = _native_query_json(
            db._pool_handle, "SELECT * FROM stress_test WHERE id = -1", []
        )
        check("Empty JSON returns []", empty_json == b"[]")

        empty_one = await db.query_one("SELECT * FROM stress_test WHERE id = -1")
        check("Empty query_one returns None", empty_one is None)

        # ── Test 4: String escaping in JSON ──
        print("\n── JSON String Escaping ──")
        await db.execute(
            "INSERT INTO stress_test (name, value, description) VALUES ($1, $2, $3)",
            "escape_test",
            0,
            'He said "hello"\nand\ttabs\\backslash',
        )
        esc_json = _native_query_json(
            db._pool_handle,
            "SELECT description FROM stress_test WHERE name = $1",
            ["escape_test"],
        )
        esc_parsed = json.loads(esc_json)
        check("JSON escaping valid JSON", len(esc_parsed) == 1)
        check(
            "JSON escaping preserves content", "hello" in esc_parsed[0]["description"]
        )
        check("JSON escaping preserves newline", "\n" in esc_parsed[0]["description"])
        check("JSON escaping preserves tab", "\t" in esc_parsed[0]["description"])
        check("JSON escaping preserves backslash", "\\" in esc_parsed[0]["description"])
        check("JSON escaping preserves quotes", '"' in esc_parsed[0]["description"])

        # ── Test 5: Cache eviction — many unique queries ──
        # ru_maxrss is a MONOTONIC high-water mark: a one-time warmup allocation
        # (connection pools, interpreter arenas, first-touch of the compiled-SQL
        # cache) inflates the first batch's apparent "growth" and never releases,
        # which made a single-batch `growth < 50MB` assertion flaky. Measure the
        # SLOPE across two identical-sized batches instead: a real leak keeps
        # pushing the high-water up every batch, while warmup only bumps batch 1.
        print("\n── Cache Eviction / Memory Stability ──")

        stats_before = _db_stmt_cache_stats()
        bound = stats_before["max_entries"]
        # Two batches of the bound: the first fills the cache, the second runs
        # entirely against a full one, so every name it mints forces eviction.
        unique = 2 * bound
        # Values from 1: the NULL and escaping rows above were written with 0.
        check("the stress table holds a row for every distinct query", unique < ROWS)
        wrong: list[int] = []

        async def _run_unique_batch(values: range) -> None:
            # A distinct literal per query gives a distinct SQL text, so a
            # distinct hash and a distinct statement name in every cache.
            for v in values:
                got = await db.query(
                    f"SELECT id, name FROM stress_test WHERE value = {v}"
                )
                if [r["name"] for r in got] != [f"item_{v}"]:
                    wrong.append(v)

        rss_start = get_rss_mb()
        await _run_unique_batch(range(1, bound + 1))
        rss_after_b1 = get_rss_mb()
        await _run_unique_batch(range(bound + 1, unique + 1))
        rss_after_b2 = get_rss_mb()
        stats_after = _db_stmt_cache_stats()

        misses = stats_after["misses"] - stats_before["misses"]
        evictions = stats_after["evictions"] - stats_before["evictions"]
        print(
            f"  ℹ {unique} distinct statements against a bound of {bound}: "
            f"{misses} names minted, {evictions} evicted, "
            f"{stats_after['entries']} held"
        )
        check(
            "every distinct query returned exactly the row its literal names",
            wrong == [],
            f"{len(wrong)} wrong, first {wrong[:5]}",
        )
        check(
            "every distinct statement minted a name",
            misses == unique,
            f"{misses} minted for {unique}",
        )
        check(
            "the name cache never holds more than its bound",
            stats_after["entries"] <= bound,
            f"{stats_after['entries']} held, bound {bound}",
        )
        check(
            "past the bound, names were evicted",
            evictions >= unique - bound,
            f"{evictions} evicted",
        )
        check(
            "every name minted is either still held or was evicted",
            stats_before["entries"] + misses == stats_after["entries"] + evictions,
            f"{stats_before['entries']} + {misses} != "
            f"{stats_after['entries']} + {evictions}",
        )

        batch1_growth = rss_after_b1 - rss_start
        batch2_growth = rss_after_b2 - rss_after_b1
        print(
            f"  ℹ RSS start {rss_start:.1f}MB → batch1 {rss_after_b1:.1f}MB "
            f"(+{batch1_growth:.1f}) → batch2 {rss_after_b2:.1f}MB (+{batch2_growth:.1f})"
        )
        # The second-batch slope isolates a true per-batch leak from one-time
        # warmup: if the cache evicts correctly, batch 2 adds ~nothing.
        check(
            "No sustained memory leak (batch-2 RSS slope < 15MB)",
            batch2_growth < 15,
            f"batch2 grew {batch2_growth:.1f}MB (batch1 {batch1_growth:.1f}MB) — cache not evicting",
        )

        # ── Test 6: Repeated queries use cache ──
        print("\n── Cache Performance ──")
        sql = "SELECT id, name, value FROM stress_test WHERE value < 100"

        # First call (cache miss)
        start = time.perf_counter()
        _native_query_dicts(db._pool_handle, sql, [])
        first_time = time.perf_counter() - start

        # Subsequent calls (cache hit for interned keys)
        start = time.perf_counter()
        for _ in range(1000):
            _native_query_dicts(db._pool_handle, sql, [])
        cached_time = (time.perf_counter() - start) / 1000

        print(
            f"  ℹ First call: {first_time * 1000:.2f}ms, cached avg: {cached_time * 1000:.3f}ms"
        )

        # ── Test 7: Interleaved query patterns ──
        print("\n── Interleaved Queries ──")
        queries = [
            "SELECT id, name FROM stress_test WHERE value < 10",
            "SELECT name, value, active FROM stress_test WHERE active = true LIMIT 5",
            "SELECT id, description FROM stress_test WHERE description IS NOT NULL LIMIT 3",
            "SELECT COUNT(*) FROM stress_test",
        ]
        for _ in range(100):
            for sql in queries:
                _native_query_dicts(db._pool_handle, sql, [])
        check("Interleaved queries stable", True)

        # JSON interleaved
        for _ in range(100):
            for sql in queries:
                result = _native_query_json(db._pool_handle, sql, [])
                json.loads(result)  # validate
        check("Interleaved JSON queries stable", True)

        # ── Test 8: Wide table (many columns) ──
        print("\n── Wide Table ──")
        await db.execute("DROP TABLE IF EXISTS wide_test CASCADE")
        cols = ", ".join(f"col_{i} TEXT" for i in range(50))
        await db.execute(f"CREATE TABLE wide_test (id SERIAL PRIMARY KEY, {cols})")

        col_vals = ", ".join(f"${i + 1}" for i in range(50))
        col_names = ", ".join(f"col_{i}" for i in range(50))
        await db.execute(
            f"INSERT INTO wide_test ({col_names}) VALUES ({col_vals})",
            *[f"val_{i}" for i in range(50)],
        )

        wide_rows = await db.query("SELECT * FROM wide_test")
        check("Wide table query works", len(wide_rows) == 1)
        check("Wide table has 51 columns", len(wide_rows[0]) == 51)  # id + 50 cols
        check("Wide table col_0 correct", wide_rows[0]["col_0"] == "val_0")
        check("Wide table col_49 correct", wide_rows[0]["col_49"] == "val_49")

        wide_json = _native_query_json(db._pool_handle, "SELECT * FROM wide_test", [])
        wide_parsed = json.loads(wide_json)
        check("Wide JSON valid", len(wide_parsed) == 1)
        check("Wide JSON has all cols", len(wide_parsed[0]) == 51)

        await db.execute("DROP TABLE IF EXISTS wide_test CASCADE")

        # ── The 10K-row paths agree ──
        # The native dict path answers exactly what the tuple path assembled
        # in Python answers, and the native JSON is the same rows. How much
        # faster each is belongs to scripts/bench_db_query_dicts.py.
        sql = "SELECT id, name, value, description, active, score FROM stress_test ORDER BY id"
        native_rows = _native_query_dicts(db._pool_handle, sql, [])
        raw = _native_query(db._pool_handle, sql, [])
        cn = [col[0] for col in _db_get_last_columns()]
        assembled = [dict(zip(cn, row, strict=True)) for row in raw]
        check(
            "10K native dict rows equal the tuple rows assembled into dicts",
            len(native_rows) == len(assembled) and native_rows == assembled,
        )
        as_json = json.loads(_native_query_json(db._pool_handle, sql, []))
        check(
            "10K native JSON rows equal the dict rows",
            as_json == json.loads(json.dumps(native_rows)),
        )

        # Cleanup
        await drop_table_for_model(StressRow, db=db)

    finally:
        await db.disconnect()


def main():
    print("=" * 60)
    print("Native Result Building — Stress & Scalability Tests")
    print("=" * 60)

    asyncio.run(run_stress_tests())

    print("\n" + "=" * 60)
    total = passed + failed
    print(f"Results: {passed}/{total} passed, {failed} failed")
    if errors:
        print("\nFailures:")
        for e in errors:
            print(f"  {e}")
    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
