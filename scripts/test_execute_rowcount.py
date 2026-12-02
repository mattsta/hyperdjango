"""`db.execute()` reports what the statement actually affected, at every arity.

`execute()`'s docstring tells callers to branch on its return value, and the
driver has two implementations behind it: bind parameters up to eight go
through comptime-unrolled `conn.exec` calls that read PostgreSQL's
CommandComplete tag, and nine or more fall to a dynamic path. The dynamic path
used to drain the exchange and `return 0`, so the same UPDATE answered
truthfully at eight parameters and claimed nothing at nine.

The arity sweep is the point: these tests are worth little at a single width,
because the bug lived exactly at the seam between the two implementations.

Run: uv run hyper-test execute_rowcount
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "execute_rowcount_probe"

# The seam is at eight: one arity below, one at, and two above.
ARITIES = (1, 4, 8, 9, 12)


async def _setup(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    cols = ", ".join(f"c{i} TEXT" for i in range(1, max(ARITIES) + 1))
    await db.execute(f"CREATE TABLE {TABLE} (id SERIAL PRIMARY KEY, {cols})")


async def _insert_rows(db: Database, n: int, marker: str) -> None:
    for _ in range(n):
        await db.execute(f"INSERT INTO {TABLE} (c1) VALUES ($1)", marker)


async def test_insert_reports_one_at_every_arity(db: Database) -> None:
    """An INSERT of one row says one, however many parameters carried it."""
    for arity in ARITIES:
        cols = ", ".join(f"c{i}" for i in range(1, arity + 1))
        placeholders = ", ".join(f"${i}" for i in range(1, arity + 1))
        values = [f"v{i}" for i in range(1, arity + 1)]
        affected = await db.execute(
            f"INSERT INTO {TABLE} ({cols}) VALUES ({placeholders})", *values
        )
        check(
            f"INSERT with {arity} param(s) reports 1 row",
            affected == 1,
            f"got {affected!r}",
        )


async def test_update_reports_rows_matched_at_every_arity(db: Database) -> None:
    """An UPDATE touching three rows says three, at eight params and at nine."""
    for arity in ARITIES:
        marker = f"upd{arity}"
        await _insert_rows(db, 3, marker)
        # arity - 1 parameters in the SET clause, one in the WHERE.
        sets = ", ".join(f"c{i} = ${i}" for i in range(2, arity + 1))
        values = [f"s{i}" for i in range(2, arity + 1)]
        sql = f"UPDATE {TABLE} SET {sets} WHERE c1 = $1" if sets else None
        if sql is None:
            continue
        affected = await db.execute(sql, marker, *values)
        check(
            f"UPDATE with {arity} param(s) reports 3 rows",
            affected == 3,
            f"got {affected!r}",
        )


async def test_update_matching_nothing_reports_zero(db: Database) -> None:
    """Zero is a real answer, and must not be confused with the old placeholder."""
    for arity in (8, 12):
        sets = ", ".join(f"c{i} = ${i}" for i in range(2, arity + 1))
        values = [f"z{i}" for i in range(2, arity + 1)]
        affected = await db.execute(
            f"UPDATE {TABLE} SET {sets} WHERE c1 = $1", "no-such-marker", *values
        )
        check(
            f"UPDATE with {arity} param(s) matching nothing reports 0",
            affected == 0,
            f"got {affected!r}",
        )


async def test_delete_reports_rows_removed_at_every_arity(db: Database) -> None:
    """DELETE is the third tag shape, and the one a caller most often branches on."""
    for arity in ARITIES:
        marker = f"del{arity}"
        await _insert_rows(db, 2, marker)
        # Pad the statement out to `arity` parameters with always-true terms so
        # the row count stays 2 while the parameter count varies.
        pads = " ".join(
            f"AND (c{i} IS NULL OR ${i} = ${i})" for i in range(2, arity + 1)
        )
        values = [f"p{i}" for i in range(2, arity + 1)]
        affected = await db.execute(
            f"DELETE FROM {TABLE} WHERE c1 = $1 {pads}", marker, *values
        )
        check(
            f"DELETE with {arity} param(s) reports 2 rows",
            affected == 2,
            f"got {affected!r}",
        )


async def test_arity_seam_agrees(db: Database) -> None:
    """The same statement shape must answer identically either side of the seam.

    This is the assertion the defect could not have survived: it compares the
    unrolled implementation against the dynamic one directly.
    """
    results: dict[int, int] = {}
    for arity in (8, 9):
        marker = f"seam{arity}"
        await _insert_rows(db, 5, marker)
        sets = ", ".join(f"c{i} = ${i}" for i in range(2, arity + 1))
        values = [f"x{i}" for i in range(2, arity + 1)]
        results[arity] = await db.execute(
            f"UPDATE {TABLE} SET {sets} WHERE c1 = $1", marker, *values
        )
    check(
        "eight and nine parameters report the same count",
        results[8] == results[9] == 5,
        f"8 params -> {results[8]!r}, 9 params -> {results[9]!r}",
    )


async def main_async() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        await _setup(db)
        await test_insert_reports_one_at_every_arity(db)
        await test_update_reports_rows_matched_at_every_arity(db)
        await test_update_matching_nothing_reports_zero(db)
        await test_delete_reports_rows_removed_at_every_arity(db)
        await test_arity_seam_agrees(db)
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(main_async())
    return finish()


if __name__ == "__main__":
    run_main(main)
