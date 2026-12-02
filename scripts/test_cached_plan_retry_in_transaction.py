"""A statement that fails inside a transaction block surfaces its own error;
the driver's one fresh-parse retry runs only outside a block.

What was wrong. The query paths (``_db_query``, ``_db_query_dicts``,
``_db_query_json`` -- ``query``, ``query_one``, ``query_tuples``,
``query_val``, ``query_json``) retry a statement ONCE with a fresh parse after
the cached-plan family of errors (42P18, 42P01, 42703, 42804, 0A000): the
statement's prepared plan may predate a schema change another session made.
Inside a transaction block the first error has already aborted the block, so
the retry could only be answered 25P02 ("current transaction is aborted"),
and the caller saw that ``InternalError`` instead of the real error: a missing
table queried in ``db.transaction()`` was not ``is_undefined_table``, and a
plan invalidated by another session's ALTER read as an aborted transaction.

What the fix is. The driver never retries inside an open block (the
connection's ReadyForQuery status after the failure says 'E'); the real error
surfaces, the block is aborted as PostgreSQL says, and the caller's
``transaction()`` rolls it back. The stale statement is still evicted, so the
next statement after the rollback parses afresh. Outside a block the one retry
stays: it is what makes a deploy's ALTER invisible to running statements.

What this proves, on the thread-owned path and on a multiplexing loop's
task-scoped path:

* a missing table queried inside ``db.transaction()`` through every query
  method (and ``execute``, which never retried) raises 42P01
  (``is_undefined_table``) out of the block, and the next transaction commits;
* the same query outside a transaction raises 42P01 too;
* (thread path) a statement whose cached plan another session's ALTER
  invalidated, re-run inside a transaction, raises the real invalidation error
  (0A000 "cached plan must not change result type"), never 25P02; after the
  rollback the same statement runs on a fresh parse and sees the new column;
* (thread path) outside a transaction the same invalidation is retried once
  and the statement succeeds with the new column -- the policy kept.

The ALTER goes through the native ``_db_execute`` on a second pool: through
``Database.execute`` the process would drop its own statement cache
(``_after_statement``), and the stale plan this proves -- another session's,
another node's DDL -- would never be reached.

# hyper-test: db_isolated
"""

import asyncio
from collections.abc import Awaitable, Callable

from hyperdjango._hyperdjango_native import _db_execute

from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.db.pgzig_connection import Error, is_undefined_table
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "cached_plan_tx_probe"
MISSING = "cached_plan_tx_no_such_table"

#: SQLSTATEs this file names.
UNDEFINED_TABLE = "42P01"
FEATURE_NOT_SUPPORTED = "0A000"  # "cached plan must not change result type"
IN_FAILED_TRANSACTION = "25P02"

MUX_POOL_SIZE = 4

#: The probe table's columns before any ALTER (id, label).
BASE_WIDTH = 2

#: How many times a statement runs before the ALTER, so whichever prepared
#: name the dict path settles on (registry handle from the second sighting)
#: is the one cached when the stale run comes.
PREPARE_RUNS = 3

type Runner = Callable[[Database, str], Awaitable[object]]


async def _run_query(db: Database, sql: str) -> object:
    return await db.query(sql, 1)


async def _run_query_one(db: Database, sql: str) -> object:
    return await db.query_one(sql, 1)


async def _run_query_tuples(db: Database, sql: str) -> object:
    return await db.query_tuples(sql, 1)


async def _run_query_val(db: Database, sql: str) -> object:
    return await db.query_val(sql, 1)


async def _run_query_json(db: Database, sql: str) -> object:
    return await db.query_json(sql, 1)


async def _run_execute(db: Database, sql: str) -> object:
    return await db.execute(sql, 1)


#: Every Database method a statement can go through, by name.
METHODS: dict[str, Runner] = {
    "query": _run_query,
    "query_one": _run_query_one,
    "query_tuples": _run_query_tuples,
    "query_val": _run_query_val,
    "query_json": _run_query_json,
    "execute": _run_execute,
}

#: The methods whose native path holds the fresh-parse retry.
RETRYING = ("query", "query_one", "query_tuples", "query_val", "query_json")


async def _raised_in_transaction(db: Database, run: Runner, sql: str) -> Error | None:
    """Run ``sql`` inside a transaction; the database error that left it."""
    try:
        async with db.transaction():
            await run(db, sql)
    except Error as exc:
        return exc
    return None


async def _raised_outside(db: Database, run: Runner, sql: str) -> Error | None:
    try:
        await run(db, sql)
    except Error as exc:
        return exc
    return None


async def _rows(db: Database, label: str) -> int:
    return int(
        await db.query_val(f"SELECT count(*) FROM {TABLE} WHERE label = $1", label)
    )


async def _next_transaction_commits(db: Database, label: str) -> None:
    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", label)
    check(f"{label}: the next transaction commits", await _rows(db, label) == 1)


async def _missing_table(db: Database, path: str) -> None:
    """A missing table raises 42P01, inside a transaction and outside one."""
    for name, run in METHODS.items():
        sql = f"SELECT * FROM {MISSING} WHERE 1 = $1"
        if name == "execute":
            sql = f"DELETE FROM {MISSING} WHERE 1 = $1"
        inside = await _raised_in_transaction(db, run, sql)
        check(
            f"{path} {name}: a missing table inside a transaction raises 42P01",
            inside is not None and inside.sqlstate == UNDEFINED_TABLE,
            repr(inside),
        )
        check(
            f"{path} {name}: ... and is_undefined_table answers it",
            inside is not None and is_undefined_table(inside),
        )
        await _next_transaction_commits(db, f"{path}-{name}-after-missing")
        outside = await _raised_outside(db, run, sql)
        check(
            f"{path} {name}: a missing table outside a transaction raises 42P01",
            outside is not None and outside.sqlstate == UNDEFINED_TABLE,
            repr(outside),
        )


async def _alter_elsewhere(other: Database, column: str) -> None:
    """Add a column from another session, past this process's cache drop."""
    _db_execute(
        other._pool_handle,
        f"ALTER TABLE {TABLE} ADD COLUMN {column} int DEFAULT 7",
        [],
    )


def _sql_for(name: str) -> str:
    # One statement text per method, so each has its own cached plan.
    return f"SELECT * FROM {TABLE} WHERE id = $1 AND label <> '{name}'"


def _sees_column(result: object, column: str, width: int) -> bool:
    """Whether ``result`` is the row read with ``column`` in it (``width``
    columns wide); a scalar read answers the seed row's id."""
    match result:
        case [dict() as row, *_]:
            return column in row
        case dict() as row:
            return column in row
        case [tuple() as row, *_]:
            return len(row) == width
        case bytes() as body:
            return f'"{column}"'.encode() in body
        case int() as first:
            return first == 1
    return False


async def _stale_plan_in_transaction(db: Database, other: Database) -> None:
    """Another session's ALTER invalidates a cached plan; the statement re-run
    inside a transaction raises the real error, never 25P02."""
    for index, name in enumerate(RETRYING):
        run = METHODS[name]
        sql = _sql_for(f"tx-{name}")
        for _ in range(PREPARE_RUNS):
            await run(db, sql)
        column = f"tx_added_{index}"
        await _alter_elsewhere(other, column)
        raised = await _raised_in_transaction(db, run, sql)
        check(
            f"thread {name}: a stale plan inside a transaction raises the "
            "invalidation error (0A000), not 25P02",
            raised is not None and raised.sqlstate == FEATURE_NOT_SUPPORTED,
            repr(raised),
        )
        check(
            f"thread {name}: ... never 'current transaction is aborted'",
            raised is None or raised.sqlstate != IN_FAILED_TRANSACTION,
        )
        after = await run(db, sql)
        check(
            f"thread {name}: after the rollback the statement parses afresh "
            "and sees the new column",
            _sees_column(after, column, BASE_WIDTH + index + 1),
            repr(after),
        )
        await _next_transaction_commits(db, f"thread-{name}-after-stale")


async def _stale_plan_outside(db: Database, other: Database) -> None:
    """Outside a transaction the one retry after invalidation stays."""
    for index, name in enumerate(RETRYING):
        run = METHODS[name]
        sql = _sql_for(f"out-{name}")
        for _ in range(PREPARE_RUNS):
            await run(db, sql)
        column = f"out_added_{index}"
        await _alter_elsewhere(other, column)
        result: object = None
        raised: Error | None = None
        try:
            result = await run(db, sql)
        except Error as exc:
            raised = exc
        check(
            f"thread {name}: a stale plan outside a transaction is retried "
            "and succeeds with the new column",
            raised is None and _sees_column(result, column, BASE_WIDTH + index + 1),
            repr(raised) if raised is not None else repr(result),
        )


async def _fresh_table(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text)")
    await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "seed")


async def thread_path() -> None:
    db = Database(DB_URL, max_size=4)
    other = Database(DB_URL, max_size=2)
    await db.connect()
    await other.connect()
    try:
        await _fresh_table(db)
        await _missing_table(db, "thread")
        # Every ALTER adds a column, so each stale-plan run gets a table whose
        # first id row is the seed; the column count only grows.
        await _fresh_table(db)
        await _stale_plan_outside(db, other)
        await _fresh_table(db)
        await _stale_plan_in_transaction(db, other)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await other.disconnect()
        await db.disconnect()


async def multiplexed_path() -> None:
    mark_loop_multiplexing(asyncio.get_running_loop())
    db = Database(DB_URL, max_size=MUX_POOL_SIZE)
    await db.connect()
    try:
        await _fresh_table(db)
        await _missing_table(db, "multiplexed")
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(thread_path())
    asyncio.run(multiplexed_path())
    return finish()


if __name__ == "__main__":
    run_main(main)
