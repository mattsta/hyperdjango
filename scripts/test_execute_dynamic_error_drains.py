"""A write with nine or more parameters that fails after BindComplete leaves
its connection in step with the server: the ReadyForQuery behind the error is
read, so the next statement on that connection reads its own answer.

What was wrong. ``execute`` binds a statement with more parameters than the
unrolled compile-time arities cover (nine or more) through a runtime bind loop
(``execDmlDynamic`` in ``zig/src/db.zig``), then reads the result with
``Result.next()``. A server error that arrives after the first message behind
BindComplete -- a constraint violation behind a trigger's NOTICE, a division by
zero behind the rows a SELECT already sent -- reached that loop as
``error.PG`` with the ReadyForQuery that ends the statement still unread. The
fixed-arity path reads it (``Conn.execOpts``); the dynamic path returned, so
the connection stayed in the ``query`` state with the server's last word on
the wire and ``_in_block`` saying where the session stood one statement ago.
Every later statement on that connection was refused as busy, and a held or
transaction connection could not even roll back. The path also reported the
error itself before its caller did, so the caller raised a SystemError over
the server's message instead of the server's own error. Before: the first
statement behind a NOTICE raised that SystemError and every statement after
it on the connection failed ``ConnectionBusy``.

An error that is the first message behind BindComplete (a bare unique
violation) was already drained -- ``Stmt.execute`` peeks for exactly that one
-- so the plain constraint violations are here as the control.

What the fix is. ``execDmlDynamic`` ends behind BindComplete exactly as the
fixed-arity path does, through one reader (``Conn.readExecResponse`` in
``zig/src/pg/conn.zig``): the count from CommandComplete, and on a server error
the ReadyForQuery behind it read; the failure is noted for the caller to
report, once.

What this proves, for unique (23505), CHECK (23514) and NOT NULL (23502)
violations of a nine-parameter INSERT -- bare, and behind a trigger's NOTICE
-- and for a nine-parameter SELECT sent through ``execute`` that fails after
its first rows (22012):

* outside a transaction, on a held connection: the server's own error is
  raised, and the next statements on the SAME backend (``pg_backend_pid``) --
  a one-parameter SELECT and a nine-parameter INSERT -- return their own
  results;
* the same on the thread's own connection, without holding it;
* inside a transaction on a held connection: the real error (never 25P02,
  never a busy connection), the ROLLBACK runs, and the next statement and the
  next transaction on the same backend run and commit;
* nine-parameter reads (``query``, ``query_one``, ``query_val``,
  ``query_tuples``) that fail after their first rows leave the connection in
  step the same way.

# hyper-test: db_isolated
"""

import asyncio
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import Error
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

QUIET = "dyn_error_quiet"
NOISY = "dyn_error_noisy"
NOTICE_FN = "dyn_error_notice"

#: SQLSTATEs this file names.
UNIQUE_VIOLATION = "23505"
CHECK_VIOLATION = "23514"
NOT_NULL_VIOLATION = "23502"
DIVISION_BY_ZERO = "22012"
IN_FAILED_TRANSACTION = "25P02"

#: Nine parameters: one past the compile-time bind arities.
INSERT_COLUMNS = ("k", "a", "b", "c", "d", "e", "f", "g", "qty")

#: The key every failing INSERT collides with.
TAKEN = "taken"

#: The nine-parameter SELECT: ``10 / (x - FAIL_AT)`` sends rows for x below
#: FAIL_AT, then fails on division by zero.
FAIL_AT = 3
WIDE_SELECT = (
    f"SELECT 10 / (x - {FAIL_AT}) AS q FROM generate_series(1, 5) AS x "
    "WHERE " + " AND ".join(f"${index}::text IS NOT NULL" for index in range(1, 10))
)
WIDE_ARGS = tuple(f"w{index}" for index in range(9))


def _insert_sql(table: str) -> str:
    placeholders = ", ".join(f"${index}" for index in range(1, 10))
    return f"INSERT INTO {table} ({', '.join(INSERT_COLUMNS)}) VALUES ({placeholders})"


def _row(key: str | None, qty: int) -> tuple[str | int | None, ...]:
    return (key, "a", "b", "c", "d", "e", "f", "g", qty)


#: Each failing INSERT: its name, the row it sends, the SQLSTATE it raises.
VIOLATIONS: tuple[tuple[str, tuple[str | int | None, ...], str], ...] = (
    ("unique", _row(TAKEN, 1), UNIQUE_VIOLATION),
    ("check", _row("fresh-check", -1), CHECK_VIOLATION),
    ("not-null", _row(None, 1), NOT_NULL_VIOLATION),
)


async def _schema(db: Database) -> None:
    for table in (QUIET, NOISY):
        await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.execute(
            f"CREATE TABLE {table} (id serial PRIMARY KEY, k text NOT NULL UNIQUE, "
            "a text, b text, c text, d text, e text, f text, g text, "
            "qty integer CHECK (qty >= 0))"
        )
    # A NOTICE is flushed to the client as it is raised, so the message behind
    # BindComplete is the NOTICE and the violation comes after it.
    await db.execute(
        f"CREATE OR REPLACE FUNCTION {NOTICE_FN}() RETURNS trigger "
        "LANGUAGE plpgsql AS $body$ BEGIN "
        "RAISE NOTICE 'writing %', NEW.k; RETURN NEW; END $body$"
    )
    await db.execute(
        f"CREATE TRIGGER {NOTICE_FN} BEFORE INSERT ON {NOISY} "
        f"FOR EACH ROW EXECUTE FUNCTION {NOTICE_FN}()"
    )
    for table in (QUIET, NOISY):
        await db.execute(_insert_sql(table), *_row(TAKEN, 1))


async def _drop(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {QUIET}")
    await db.execute(f"DROP TABLE IF EXISTS {NOISY}")
    await db.execute(f"DROP FUNCTION IF EXISTS {NOTICE_FN}()")


async def _pid(db: Database) -> int:
    return int(await db.query_val("SELECT pg_backend_pid()"))


type Failing = tuple[str, Callable[[Database], Awaitable[object]], str]


def _failing_statements() -> list[Failing]:
    """Every nine-parameter statement that fails after BindComplete: its
    name, how it is sent, the SQLSTATE it raises."""
    statements: list[Failing] = []
    for table in (QUIET, NOISY):
        for name, row, sqlstate in VIOLATIONS:
            statements.append(
                (
                    f"{table} {name}",
                    lambda db, table=table, row=row: db.execute(
                        _insert_sql(table), *row
                    ),
                    sqlstate,
                )
            )
    statements.append(
        (
            "execute SELECT failing after its rows",
            lambda db: db.execute(WIDE_SELECT, *WIDE_ARGS),
            DIVISION_BY_ZERO,
        )
    )
    return statements


#: The nine-parameter reads that fail after their first rows.
READS: dict[str, Callable[[Database], Awaitable[object]]] = {
    "query": lambda db: db.query(WIDE_SELECT, *WIDE_ARGS),
    "query_one": lambda db: db.query_one(WIDE_SELECT + " OFFSET 1", *WIDE_ARGS),
    "query_val": lambda db: db.query_val(WIDE_SELECT + " OFFSET 1", *WIDE_ARGS),
    "query_tuples": lambda db: db.query_tuples(WIDE_SELECT, *WIDE_ARGS),
}


async def _next_statements_answer(
    db: Database, label: str, pid: int | None, serial: int
) -> None:
    """The next statements on the connection read their own answers."""
    doubled, failed = await _attempt(db.query_val("SELECT $1::int * 2", 21))
    check(
        f"{label}: the next SELECT returns its own result",
        failed is None and doubled == 42,
        repr(failed) if failed is not None else repr(doubled),
    )
    written, failed = await _attempt(
        db.execute(_insert_sql(QUIET), *_row(f"after-{serial}", 1))
    )
    check(
        f"{label}: the next nine-parameter INSERT writes its one row",
        failed is None and written == 1,
        repr(failed) if failed is not None else repr(written),
    )
    if pid is not None:
        check(f"{label}: ... on the same backend", await _pid(db) == pid)


async def _attempt(pending: Awaitable[object]) -> tuple[object, Error | None]:
    try:
        return await pending, None
    except Error as exc:
        return None, exc


async def _outside(db: Database, path: str, base: int, held: bool) -> None:
    for serial, (name, run, sqlstate) in enumerate(_failing_statements(), base):
        label = f"{path} {name}"
        pid = await _pid(db) if held else None
        _, raised = await _attempt(run(db))
        check(
            f"{label}: raises the server's own error ({sqlstate})",
            raised is not None and raised.sqlstate == sqlstate,
            repr(raised),
        )
        await _next_statements_answer(db, label, pid, serial)


async def _in_block(db: Database, run: Callable[[Database], Awaitable[object]]) -> None:
    async with db.transaction():
        await run(db)


async def _inside(db: Database, base: int) -> None:
    for serial, (name, run, sqlstate) in enumerate(_failing_statements(), base):
        label = f"transaction {name}"
        pid = await _pid(db)
        _, raised = await _attempt(_in_block(db, run))
        check(
            f"{label}: raises the real error ({sqlstate})",
            raised is not None and raised.sqlstate == sqlstate,
            repr(raised),
        )
        check(
            f"{label}: ... never 'current transaction is aborted'",
            raised is None or raised.sqlstate != IN_FAILED_TRANSACTION,
        )
        await _next_statements_answer(db, f"{label} after ROLLBACK", pid, serial)
        key = f"tx-{serial}"
        _, failed = await _attempt(_committed(db, key))
        check(f"{label}: the next transaction commits", failed is None, repr(failed))
        stored = await db.query_val(f"SELECT count(*) FROM {QUIET} WHERE k = $1", key)
        check(f"{label}: ... and its row is there", stored == 1, repr(stored))
        check(f"{label}: ... on the same backend", await _pid(db) == pid)


async def _committed(db: Database, key: str) -> None:
    async with db.transaction():
        await db.execute(_insert_sql(QUIET), *_row(key, 1))


async def _reads(db: Database, base: int) -> None:
    for serial, (name, read) in enumerate(READS.items(), base):
        pid = await _pid(db)
        _, raised = await _attempt(read(db))
        check(
            f"read {name}: raises division by zero after its first rows",
            raised is not None and raised.sqlstate == DIVISION_BY_ZERO,
            repr(raised),
        )
        await _next_statements_answer(db, f"read {name}", pid, serial)


async def thread_path() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await _schema(db)
        await _outside(db, "thread", 0, held=False)
        async with db.hold_connection():
            await _outside(db, "held", 100, held=True)
            await _inside(db, 200)
            await _reads(db, 300)
    finally:
        await _drop(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(thread_path())
    return finish()


if __name__ == "__main__":
    run_main(main)
