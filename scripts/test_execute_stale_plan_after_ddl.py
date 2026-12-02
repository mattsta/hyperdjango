"""A write sent through ``execute`` recovers from another session's DDL the
way a query does: its stale plan is forgotten, and outside a transaction block
the statement is re-sent once with a fresh parse.

What was wrong. ``execute`` caches the prepared form of an INSERT, UPDATE,
DELETE, SELECT, WITH or VALUES on the connection, as the query paths do, but
had neither half of their recovery. After another session (a rolling deploy's
migration on another node) changed a column's type beyond an implicit cast --
``text`` to ``integer`` with a USING, or the column dropped and re-added as
``integer`` -- the server re-analysed the prepared statement with the
parameter types it was first parsed with and refused it (42804 "column is of
type integer but expression is of type text"). The driver kept the statement
in its cache, so every later ``execute`` of that text on that connection
failed the same way, until the process happened to drop its cache: a write
path broken after a deploy.

What the fix is. ``_db_execute`` follows the query paths' one rule
(``retriesWithFreshParse`` in ``zig/src/db.zig``): a cached-plan error forgets
the plan either way, and the statement is re-sent once with a fresh parse only
outside a transaction block, only when it went out through the extended
protocol with a cached plan (a parameterless ``execute`` is a simple-protocol
message, possibly several statements -- ``execute_script`` -- that never used
a cached plan), and only when it never ran. A plan the server refuses at
revalidation is refused at Bind: the server skips the Execute, so the
statement wrote nothing and re-sending it repeats nothing. A failure after
BindComplete came from running the statement (a trigger naming a dropped
table): a fresh parse does not change it, and a re-send would repeat what it
did that a rollback does not undo -- so it is never re-sent, on the write path
or the query paths (the rule is one function, ``_bind_completed`` on the
connection).

What this proves, on the thread-owned path and on a multiplexing loop's
task-scoped path:

* an INSERT, an UPDATE and a nine-parameter UPDATE (the dynamic bind path)
  prepared before another session changed ``qty`` from text to integer run
  afterwards outside a transaction -- twice, each attempt writing exactly once
  -- and the value stored is the integer;
* the same after the column was dropped and re-added as integer;
* (thread path) inside a transaction the stale plan raises the real error
  (42804), never 25P02, and after the rollback the same statement runs on a
  fresh parse;
* ``execute_many`` and ``pipeline`` prepare afresh on every call, so the ALTER
  does not reach them;
* (thread path) a statement that failed while running -- an INSERT whose
  trigger, and a SELECT whose function, takes a sequence value and then reads
  a table that does not exist (42P01, a cached-plan SQLSTATE) -- is sent once:
  the sequence advanced once per call, not twice.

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
from hyperdjango.db.pgzig_connection import Error
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "stale_write_probe"

#: SQLSTATEs this file names.
DATATYPE_MISMATCH = "42804"  # column is of type integer, expression is text
IN_FAILED_TRANSACTION = "25P02"
UNDEFINED_TABLE = "42P01"

#: The statement that fails while running: the sequence it advances, the
#: function that advances it and then reads a table that does not exist
#: (PL/pgSQL parses that query only when it runs), and the trigger that calls
#: it on every INSERT into ``TABLE``.
TICKS = "stale_write_ticks"
TICK_FN = "stale_write_tick"
TICK_TRIGGER_FN = "stale_write_tick_trigger"
MISSING = "stale_write_no_such_table"

#: How many times each statement that fails while running is called.
FAILING_CALLS = 2

MUX_POOL_SIZE = 4

#: How many times a statement runs before the ALTER, so its prepared form is
#: cached on the connection that runs it next.
PREPARE_RUNS = 3

#: How many times the statement runs after the ALTER outside a transaction:
#: the second attempt is the one that stayed broken.
AFTER_RUNS = 2

#: The labels the nine-parameter UPDATE matches (eight IN-list parameters
#: beside the value: past the eight-parameter compile-time bind path).
WIDE_LABELS = tuple(f"wide-{index}" for index in range(8))

#: What the statements write into ``qty`` before the ALTER (text), and after it
#: (parsed as an integer): a value the ALTER's USING cannot have produced.
BEFORE_QTY = "1"
QTY = "7"

#: What another session runs, by name: each leaves ``qty`` an integer column.
ALTERS: dict[str, str] = {
    "type-change": f"ALTER TABLE {TABLE} ALTER COLUMN qty TYPE integer USING qty::integer",
    "drop-readd": f"ALTER TABLE {TABLE} DROP COLUMN qty, ADD COLUMN qty integer",
}


async def _fresh_table(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(
        f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text, qty text)"
    )
    for label in WIDE_LABELS:
        await db.execute(
            f"INSERT INTO {TABLE} (label, qty) VALUES ($1, $2)", label, BEFORE_QTY
        )


def _alter_elsewhere(other: Database, alter: str) -> None:
    """Change ``qty`` from another session, past this process's cache drop."""
    _db_execute(other._pool_handle, ALTERS[alter], [])


async def _qty_type(db: Database) -> str:
    return str(
        await db.query_val(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = $1 "
            "AND column_name = 'qty'",
            TABLE,
        )
    )


async def _rows(db: Database, label: str) -> int:
    return int(
        await db.query_val(f"SELECT count(*) FROM {TABLE} WHERE label = $1", label)
    )


async def _qty_of(db: Database, label: str) -> object:
    return await db.query_val(
        f"SELECT qty FROM {TABLE} WHERE label = $1 ORDER BY id DESC LIMIT 1", label
    )


type Write = Callable[[Database, str, str], Awaitable[int]]


async def _insert(db: Database, label: str, qty: str) -> int:
    return await db.execute(
        f"INSERT INTO {TABLE} (label, qty) VALUES ($1, $2)", label, qty
    )


async def _update(db: Database, label: str, qty: str) -> int:
    return await db.execute(f"UPDATE {TABLE} SET qty = $1 WHERE label = $2", qty, label)


async def _wide_update(db: Database, _label: str, qty: str) -> int:
    placeholders = ", ".join(f"${index + 2}" for index in range(len(WIDE_LABELS)))
    return await db.execute(
        f"UPDATE {TABLE} SET qty = $1 WHERE label IN ({placeholders})",
        qty,
        *WIDE_LABELS,
    )


#: Every write this file sends through ``execute``, by name.
WRITES: dict[str, Write] = {
    "insert": _insert,
    "update": _update,
    "wide-update": _wide_update,
}


async def _run_write(
    db: Database, name: str, label: str
) -> tuple[int | None, Error | None]:
    try:
        return await WRITES[name](db, label, QTY), None
    except Error as exc:
        return None, exc


async def _prepare(db: Database, name: str, label: str) -> None:
    if name == "update":
        await db.execute(
            f"INSERT INTO {TABLE} (label, qty) VALUES ($1, $2)", label, BEFORE_QTY
        )
    for _ in range(PREPARE_RUNS):
        await WRITES[name](db, label, BEFORE_QTY)


async def _check_written(
    db: Database, path: str, case: str, name: str, label: str
) -> None:
    """The write landed once per successful run, as an integer."""
    match name:
        case "insert":
            rows = await _rows(db, label)
            expected = PREPARE_RUNS + AFTER_RUNS
            check(
                f"{path} {case} {name}: every run wrote exactly one row",
                rows == expected,
                f"{rows} rows, expected {expected}",
            )
            stored = await _qty_of(db, label)
        case "update":
            stored = await _qty_of(db, label)
        case _:
            stored = await _qty_of(db, WIDE_LABELS[-1])
    check(
        f"{path} {case} {name}: the value is stored as the integer",
        stored == int(QTY),
        repr(stored),
    )


async def _stale_outside(db: Database, other: Database, path: str, runs: int) -> None:
    """After another session's ALTER, each write prepared before it runs
    outside a transaction, every time."""
    for alter in ALTERS:
        for name in WRITES:
            await _fresh_table(db)
            label = f"{path}-{alter}-{name}"
            await _prepare(db, name, label)
            _alter_elsewhere(other, alter)
            check(
                f"{path} {alter}: qty is an integer column now",
                await _qty_type(db) == "integer",
            )
            for attempt in range(runs):
                result, raised = await _run_write(db, name, label)
                check(
                    f"{path} {alter} {name}: attempt {attempt + 1} after the "
                    "ALTER succeeds outside a transaction",
                    raised is None and isinstance(result, int) and result >= 1,
                    repr(raised) if raised is not None else repr(result),
                )
            if runs == AFTER_RUNS:
                await _check_written(db, path, alter, name, label)


async def _stale_in_transaction(db: Database, other: Database) -> None:
    """Inside a transaction the stale plan raises the real error; the plan is
    forgotten, so the statement runs after the rollback."""
    for name in WRITES:
        await _fresh_table(db)
        label = f"tx-{name}"
        await _prepare(db, name, label)
        _alter_elsewhere(other, "type-change")
        raised: Error | None = None
        try:
            async with db.transaction():
                await WRITES[name](db, label, QTY)
        except Error as exc:
            raised = exc
        check(
            f"thread {name}: a stale plan inside a transaction raises the real "
            "error (42804)",
            raised is not None and raised.sqlstate == DATATYPE_MISMATCH,
            repr(raised),
        )
        check(
            f"thread {name}: ... never 'current transaction is aborted'",
            raised is None or raised.sqlstate != IN_FAILED_TRANSACTION,
        )
        result, after = await _run_write(db, name, label)
        check(
            f"thread {name}: after the rollback the statement parses afresh and runs",
            after is None and isinstance(result, int) and result >= 1,
            repr(after) if after is not None else repr(result),
        )
        again: int | None = None
        failed: Error | None = None
        try:
            async with db.transaction():
                again = await WRITES[name](db, label, QTY)
        except Error as exc:
            failed = exc
        check(
            f"thread {name}: ... and runs inside the next transaction",
            failed is None and isinstance(again, int) and again >= 1,
            repr(failed) if failed is not None else repr(again),
        )


async def _batch_paths(db: Database, other: Database) -> None:
    """execute_many and pipeline prepare afresh every call."""
    await _fresh_table(db)
    sql = f"INSERT INTO {TABLE} (label, qty) VALUES ($1, $2)"
    for _ in range(PREPARE_RUNS):
        await db.execute_many(sql, [["many", QTY], ["many", QTY]])
        await db.pipeline(
            [f"INSERT INTO {TABLE} (label, qty) VALUES ('pipe', '{QTY}')"]
        )
    _alter_elsewhere(other, "type-change")
    raised: Error | None = None
    try:
        await db.execute_many(sql, [["many", QTY], ["many", QTY]])
        await db.pipeline(
            [f"INSERT INTO {TABLE} (label, qty) VALUES ('pipe', '{QTY}')"]
        )
    except Error as exc:
        raised = exc
    check(
        "thread execute_many / pipeline: unaffected by another session's ALTER",
        raised is None,
        repr(raised),
    )
    check(
        "thread execute_many: every row written",
        await _rows(db, "many") == 2 * (PREPARE_RUNS + 1),
    )
    check(
        "thread pipeline: every row written",
        await _rows(db, "pipe") == PREPARE_RUNS + 1,
    )


async def _ticks(db: Database) -> int:
    return int(await db.query_val(f"SELECT last_value FROM {TICKS}"))


async def _ticking_table(db: Database) -> None:
    await _fresh_table(db)
    await db.execute(f"DROP SEQUENCE IF EXISTS {TICKS}")
    await db.execute(f"CREATE SEQUENCE {TICKS}")
    await db.execute(
        f"CREATE OR REPLACE FUNCTION {TICK_FN}(n integer) RETURNS integer "
        "LANGUAGE plpgsql AS $body$ BEGIN "
        f"PERFORM nextval('{TICKS}'); PERFORM 1 FROM {MISSING}; RETURN n; "
        "END $body$"
    )
    await db.execute(
        f"CREATE OR REPLACE FUNCTION {TICK_TRIGGER_FN}() RETURNS trigger "
        f"LANGUAGE plpgsql AS $body$ BEGIN PERFORM {TICK_FN}(1); RETURN NEW; "
        "END $body$"
    )
    await db.execute(
        f"CREATE TRIGGER {TICK_TRIGGER_FN} BEFORE INSERT ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {TICK_TRIGGER_FN}()"
    )


async def _ran_then_failed(db: Database) -> None:
    """A statement that failed while running is sent once: its sequence
    value is taken once per call."""
    await _ticking_table(db)
    statements: dict[str, Callable[[], Awaitable[object]]] = {
        "execute": lambda: db.execute(
            f"INSERT INTO {TABLE} (label, qty) VALUES ($1, $2)", "tick", QTY
        ),
        "query_val": lambda: db.query_val(f"SELECT {TICK_FN}($1)", 1),
    }
    taken = 0
    for name, run in statements.items():
        for call in range(FAILING_CALLS):
            raised: Error | None = None
            try:
                await run()
            except Error as exc:
                raised = exc
            check(
                f"thread {name}: call {call + 1} fails while running with 42P01",
                raised is not None and raised.sqlstate == UNDEFINED_TABLE,
                repr(raised),
            )
        taken += FAILING_CALLS
        ticks = await _ticks(db)
        check(
            f"thread {name}: a statement that ran before failing is never "
            "re-sent (one sequence value per call)",
            ticks == taken,
            f"{ticks} values taken, expected {taken}",
        )
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"DROP FUNCTION IF EXISTS {TICK_TRIGGER_FN}()")
    await db.execute(f"DROP FUNCTION IF EXISTS {TICK_FN}(integer)")
    await db.execute(f"DROP SEQUENCE IF EXISTS {TICKS}")


async def thread_path() -> None:
    db = Database(DB_URL, max_size=4)
    other = Database(DB_URL, max_size=2)
    await db.connect()
    await other.connect()
    try:
        await _stale_outside(db, other, "thread", AFTER_RUNS)
        await _stale_in_transaction(db, other)
        await _batch_paths(db, other)
        await _ran_then_failed(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await other.disconnect()
        await db.disconnect()


async def multiplexed_path() -> None:
    mark_loop_multiplexing(asyncio.get_running_loop())
    db = Database(DB_URL, max_size=MUX_POOL_SIZE)
    other = Database(DB_URL, max_size=2)
    await db.connect()
    await other.connect()
    try:
        # Every pooled connection may hold the plan: run past the pool's size.
        await _stale_outside(db, other, "multiplexed", 2 * MUX_POOL_SIZE)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await other.disconnect()
        await db.disconnect()


def main() -> bool:
    asyncio.run(thread_path())
    asyncio.run(multiplexed_path())
    return finish()


if __name__ == "__main__":
    run_main(main)
