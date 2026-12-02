"""A transaction can bound its own statements, and the bound ends with it.

What was missing: nothing in the transaction API set a TRANSACTION-LOCAL
statement timeout. A caller wanting one wrote ``SET statement_timeout`` (which
stays on the pooled connection for its next, unrelated user) or ``SET LOCAL``
outside a transaction (a server no-op that bounds nothing), and a cancelled
statement surfaced as a bare ``OperationalError`` the HTTP boundary answered
500.

What the fix is: ``Database.transaction(statement_timeout_seconds=seconds)`` issues
``SET LOCAL statement_timeout`` right after BEGIN on the transaction's own
connection; ``Database.set_statement_timeout(seconds)`` does the same inside an
open transaction and refuses outside one with
``StatementTimeoutOutsideTransactionError``. The value is validated
(``statement_timeout_ms``) before anything is sent. SQLSTATE 57014 is raised as
``QueryCanceled`` (an ``OperationalError``), which the HTTP boundary answers
503.

What this proves, on the thread-owned path and on a multiplexing loop's
task-scoped path: a statement slower than the bound is cancelled with
``QueryCanceled`` carrying 57014 and the transaction's write is rolled back;
the next transaction on the SAME server connection (same backend pid) runs
under the server default again; the bound is refused on a nested block, and
``set_statement_timeout`` outside a transaction is refused by name while inside
one it bounds what follows; bad values are refused before BEGIN; and
``QueryCanceled`` maps to 503.

# hyper-test: db_isolated
"""

import asyncio
import math

from hyperdjango.database import (
    STATEMENT_TIMEOUT_MAX_MS,
    Database,
    StatementTimeoutOutsideTransactionError,
    mark_loop_multiplexing,
    statement_timeout_ms,
)
from hyperdjango.db.pgzig_connection import (
    QUERY_CANCELED_SQLSTATE,
    OperationalError,
    QueryCanceled,
)
from hyperdjango.exceptions import exception_to_response
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

#: The bound under test, and a statement that outlives it by a wide margin: the
#: proof is the SQLSTATE the server answers, never how long anything took.
BOUND_SECONDS = 0.2
BOUND_SHOWN = "200ms"
SLOW_SQL = "SELECT pg_sleep(30)"

TABLE = "stmt_timeout_probe"

#: Task-scoped transactions held open at once on the multiplexing loop, each
#: on a dedicated connection; the pool leaves room beside the thread-owned
#: ones the loop and the offload workers pin.
MUX_CONCURRENT = 3
MUX_POOL_SIZE = 12


async def _default_timeout(db: Database) -> str:
    """What ``statement_timeout`` reads outside any transaction bound."""
    async with db.transaction():
        return str(await db.query_val("SHOW statement_timeout"))


async def _cancelled_write(db: Database, label: str, *, via_method: bool) -> str:
    """Write a row, then run a slow statement under the bound; the SQLSTATE."""
    try:
        if via_method:
            async with db.transaction():
                await db.set_statement_timeout(BOUND_SECONDS)
                await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", label)
                await db.query_val(SLOW_SQL)
        else:
            async with db.transaction(statement_timeout_seconds=BOUND_SECONDS):
                await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", label)
                await db.query_val(SLOW_SQL)
    except QueryCanceled as exc:
        return exc.sqlstate
    return "not cancelled"


async def _rows(db: Database, label: str) -> int:
    return int(
        await db.query_val(f"SELECT count(*) FROM {TABLE} WHERE label = $1", label)
    )


async def thread_path() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text)")
        default = await _default_timeout(db)
        check(
            "the server default is not the bound under test",
            default != BOUND_SHOWN,
            default,
        )

        async with db.transaction(statement_timeout_seconds=BOUND_SECONDS):
            shown = str(await db.query_val("SHOW statement_timeout"))
            pid_inside = int(await db.query_val("SELECT pg_backend_pid()"))
        check(
            "transaction(statement_timeout_seconds=) sets it",
            shown == BOUND_SHOWN,
            shown,
        )

        async with db.transaction():
            after = str(await db.query_val("SHOW statement_timeout"))
            pid_after = int(await db.query_val("SELECT pg_backend_pid()"))
        check(
            "the next transaction on the same server connection has the default",
            pid_after == pid_inside and after == default,
            f"pid {pid_inside}->{pid_after} timeout {after!r} default {default!r}",
        )

        state = await _cancelled_write(db, "kwarg", via_method=False)
        check(
            "a slow statement is cancelled with QueryCanceled (57014)",
            state == QUERY_CANCELED_SQLSTATE,
            state,
        )
        check(
            "and the transaction's write is rolled back", await _rows(db, "kwarg") == 0
        )
        async with db.transaction():
            after_cancel = str(await db.query_val("SHOW statement_timeout"))
        check(
            "a cancelled transaction leaves no bound behind",
            after_cancel == default,
            after_cancel,
        )

        state = await _cancelled_write(db, "method", via_method=True)
        check(
            "set_statement_timeout bounds what follows it in the transaction",
            state == QUERY_CANCELED_SQLSTATE and await _rows(db, "method") == 0,
            state,
        )

        refused = ""
        try:
            await db.set_statement_timeout(BOUND_SECONDS)
        except StatementTimeoutOutsideTransactionError as exc:
            refused = str(exc)
        check(
            "set_statement_timeout outside a transaction is refused by name",
            "outside a transaction" in refused,
            refused,
        )

        nested = ""
        async with db.transaction():
            try:
                async with db.transaction(statement_timeout_seconds=BOUND_SECONDS):
                    pass
            except ValueError as exc:
                nested = str(exc)
            still = str(await db.query_val("SHOW statement_timeout"))
        check(
            "a nested block's statement_timeout is refused, and sets nothing",
            "outermost transaction" in nested and still == default,
            f"{nested!r} {still!r}",
        )

        bad_value_opened = False
        try:
            async with db.transaction(statement_timeout_seconds=0):
                bad_value_opened = True
        except ValueError:
            pass
        check(
            "a refused value never opens a transaction",
            not bad_value_opened and not db.in_transaction(),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()


async def multiplexed_path() -> None:
    mark_loop_multiplexing(asyncio.get_running_loop())
    db = Database(DB_URL, max_size=MUX_POOL_SIZE)
    await db.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text)")
        default = await _default_timeout(db)
        async with db.transaction(statement_timeout_seconds=BOUND_SECONDS):
            shown = str(await db.query_val("SHOW statement_timeout"))
        check(
            "multiplexed: transaction(statement_timeout_seconds=) sets it on its connection",
            shown == BOUND_SHOWN,
            shown,
        )
        state = await _cancelled_write(db, "mux", via_method=False)
        check(
            "multiplexed: a slow statement is cancelled and its write rolled back",
            state == QUERY_CANCELED_SQLSTATE and await _rows(db, "mux") == 0,
            state,
        )
        state = await _cancelled_write(db, "mux-method", via_method=True)
        check(
            "multiplexed: set_statement_timeout bounds the task's transaction",
            state == QUERY_CANCELED_SQLSTATE and await _rows(db, "mux-method") == 0,
            state,
        )
        # Several dedicated connections at once, each asked: no transaction
        # ends until every one holds its own connection.
        seen: dict[int, str] = {}
        all_open = asyncio.Barrier(MUX_CONCURRENT)

        async def ask() -> None:
            async with db.transaction():
                pid = int(await db.query_val("SELECT pg_backend_pid()"))
                seen[pid] = str(await db.query_val("SHOW statement_timeout"))
                await all_open.wait()

        await asyncio.gather(*(ask() for _ in range(MUX_CONCURRENT)))
        check(
            "multiplexed: the connections the next transactions hold, "
            "concurrently, carry no bound",
            len(seen) == MUX_CONCURRENT and set(seen.values()) == {default},
            f"{seen}",
        )
        nested = ""
        async with db.transaction():
            try:
                async with db.transaction(statement_timeout_seconds=BOUND_SECONDS):
                    pass
            except ValueError as exc:
                nested = str(exc)
        check(
            "multiplexed: a nested block's statement_timeout is refused",
            "outermost transaction" in nested,
            nested,
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()


def test_values() -> None:
    check("seconds become whole ms", statement_timeout_ms(1.5) == 1500)
    check("an int is seconds", statement_timeout_ms(30) == 30_000)
    check("1 ms is the floor", statement_timeout_ms(0.001) == 1)
    check(
        "the server's int ceiling is the ceiling",
        statement_timeout_ms(STATEMENT_TIMEOUT_MAX_MS / 1000)
        == STATEMENT_TIMEOUT_MAX_MS,
    )
    refused: list[str] = []
    for value in (0, 0.0004, -1, math.inf, math.nan, 2**31):
        try:
            statement_timeout_ms(value)
        except ValueError:
            refused.append(repr(value))
    check("zero, sub-ms, negative, non-finite and huge are refused", len(refused) == 6)
    kinds: list[str] = []
    for value in (True, "5", None):
        try:
            statement_timeout_ms(value)  # type: ignore[arg-type]
        except TypeError:
            kinds.append(repr(value))
    check("a bool, str or None is not a duration", len(kinds) == 3, f"{kinds}")


def test_status() -> None:
    exc = QueryCanceled(
        "canceling statement due to statement timeout",
        sqlstate=QUERY_CANCELED_SQLSTATE,
    )
    # Raised and caught, as the boundary sees it: a 5xx is logged with its
    # traceback, which needs an exception in flight.
    try:
        raise exc
    except QueryCanceled as caught:
        response = exception_to_response(caught)
    check("QueryCanceled is an OperationalError", isinstance(exc, OperationalError))
    check("QueryCanceled answers 503", response.status == 503)


def main() -> bool:
    test_values()
    test_status()
    asyncio.run(thread_path())
    asyncio.run(multiplexed_path())
    return finish()


if __name__ == "__main__":
    run_main(main)
