"""A transaction whose connection is lost is refused by name, never carried on
a fresh connection; outside a transaction a lost connection is replaced.

What was wrong. The driver replaces a failed connection on the next statement
(a thread's own connection that failed, or that the server ended while it sat
between statements, is given back and the statement takes a fresh one). That
held inside a transaction too. The block's next statement then ran on the
fresh connection, outside the block, autocommitted; its COMMIT, sent on a
connection with no transaction, was a warning, not an error. So a backend
ended mid-transaction (a restart, a failover, ``idle_in_transaction_session_
timeout``) lost the block's earlier statements and committed its later ones,
and ``db.transaction()`` reported success.

What the fix is. The connection records whether a transaction block was open
on it when the server last said (``ReadyForQuery`` 'T'/'E'); a wire failure
does not erase that. A connection that failed or was ended by the server with
a block open is never replaced under it: every statement on it is refused,
unsent, with ``TransactionConnectionLost`` (SQLSTATE 08H01), the COMMIT
included, until a ROLLBACK ends the block (the ROLLBACK succeeds unsent: the
server already rolled the block back). Pinned (task-scoped) transactions are
held to the same rule.

What this proves, on the thread-owned path and on a multiplexing loop's
task-scoped path, with the backend ended by ``pg_terminate_backend`` from a
separate pool:

* ended between statements: the block's next statement raises
  ``TransactionConnectionLost``; neither the row written before nor the row of
  the refused statement exists (the refused statement was never sent anywhere,
  so nothing autocommitted it);
* a caller that catches the refusal and carries on is refused again, and the
  block's COMMIT raises ``TransactionConnectionLost`` out of
  ``db.transaction()``; nothing is committed;
* ended mid-statement (thread path): that statement fails once, its row is not
  written by any retry, and a retry by the caller is refused by name;
* after the block, the next statement and the next transaction run on a fresh
  connection (a new backend pid) and commit;
* outside a transaction the same loss is replaced on the next statement (the
  policy): it runs on a new backend and succeeds.

Every wait is bounded by a hang detector; nothing here is a timing assertion.

# hyper-test: db_isolated
"""

import asyncio
import threading

from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.db.pgzig_connection import (
    TRANSACTION_CONNECTION_LOST_SQLSTATE,
    OperationalError,
    TransactionConnectionLost,
)
from hyperdjango.exceptions import exception_to_response
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgactivity import BackendMatch, wait_for_backends

DB_URL = isolated_database_url()

TABLE = "tx_connection_lost_probe"

#: The longest any wait for the server may take before it is reported hung
#: (pg_terminate_backend's own wait for the backend to exit, in ms, and the
#: mid-statement killer's watch for the statement to start, in seconds).
HANG_BOUND_MS = 30_000
HANG_BOUND_S = 30.0

#: A statement that runs until it is ended: the mid-statement case ends it.
SLEEP_INSERT = f"INSERT INTO {TABLE} (label) SELECT $1 FROM pg_sleep(600)"

MUX_POOL_SIZE = 12


async def _terminate(killer: Database, pid: int) -> bool:
    """End backend ``pid`` and wait (bounded) until it has exited."""
    return bool(
        await killer.query_val(
            "SELECT pg_terminate_backend($1, $2)", pid, HANG_BOUND_MS
        )
    )


async def _rows(db: Database, label: str) -> int:
    return int(
        await db.query_val(f"SELECT count(*) FROM {TABLE} WHERE label = $1", label)
    )


async def _pid(db: Database) -> int:
    return int(await db.query_val("SELECT pg_backend_pid()"))


async def _ended_between_statements(db: Database, killer: Database, label: str) -> None:
    """The backend is ended while the block sits between statements."""
    refused: TransactionConnectionLost | None = None
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-a")
            pid = await _pid(db)
            check(f"{label}: the backend is ended", await _terminate(killer, pid))
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-b")
    except TransactionConnectionLost as exc:
        refused = exc
    check(
        f"{label}: the block's next statement is refused with TransactionConnectionLost",
        refused is not None
        and refused.sqlstate == TRANSACTION_CONNECTION_LOST_SQLSTATE,
        repr(refused),
    )
    check(
        f"{label}: the row written before the loss was rolled back",
        await _rows(db, f"{label}-a") == 0,
    )
    check(
        f"{label}: the refused statement ran nowhere (no autocommitted row)",
        await _rows(db, f"{label}-b") == 0,
    )


async def _caller_carries_on(db: Database, killer: Database, label: str) -> None:
    """The caller catches the refusal and goes on: refused again, and the
    block's COMMIT raises out of ``transaction()``."""
    refusals: list[str] = []
    committed_out: TransactionConnectionLost | None = None
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-a")
            check(
                f"{label}: the backend is ended",
                await _terminate(killer, await _pid(db)),
            )
            for suffix in ("b", "c"):
                try:
                    await db.execute(
                        f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-{suffix}"
                    )
                except TransactionConnectionLost as exc:
                    refusals.append(exc.sqlstate)
    except TransactionConnectionLost as exc:
        committed_out = exc
    check(
        f"{label}: every later statement in the block is refused by name",
        refusals == [TRANSACTION_CONNECTION_LOST_SQLSTATE] * 2,
        f"{refusals}",
    )
    check(
        f"{label}: the block's COMMIT raises TransactionConnectionLost",
        committed_out is not None,
    )
    for suffix in ("a", "b", "c"):
        check(
            f"{label}: nothing of the block was committed ({suffix})",
            await _rows(db, f"{label}-{suffix}") == 0,
        )


async def _after_the_block(db: Database, lost_pid: int, label: str) -> None:
    """The ROLLBACK ended the block: the next statement and transaction run on
    a fresh connection and commit."""
    pid = await _pid(db)
    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-next")
    check(
        f"{label}: the next statement runs on a fresh connection",
        pid != lost_pid,
        f"{lost_pid} -> {pid}",
    )
    check(
        f"{label}: the next transaction commits",
        await _rows(db, f"{label}-next") == 1,
    )


def _kill_when_sleeping(url: str, pid: int, outcome: list[bool]) -> None:
    """On its own thread and pool: end backend ``pid`` once it is inside
    ``pg_sleep``, bounded by the hang detector."""

    async def run() -> None:
        killer = Database(url, max_size=2)
        await killer.connect()
        try:
            await wait_for_backends(
                killer,
                BackendMatch(pid=pid, wait_event="PgSleep"),
                timeout_s=HANG_BOUND_S,
                desc="the block's statement inside pg_sleep",
            )
            outcome.append(await _terminate(killer, pid))
        except TimeoutError:
            outcome.append(False)
        finally:
            await killer.disconnect()

    asyncio.run(run())


async def _ended_mid_statement(db: Database, label: str) -> None:
    """The backend is ended while a statement of the block runs: that statement
    fails once (never re-sent), and the caller's retry is refused by name."""
    first: OperationalError | None = None
    retry: TransactionConnectionLost | None = None
    killed: list[bool] = []
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-a")
            killer = threading.Thread(
                target=_kill_when_sleeping, args=(DB_URL, await _pid(db), killed)
            )
            killer.start()
            try:
                await db.execute(SLEEP_INSERT, f"{label}-sleep")
            except OperationalError as exc:
                first = exc
            finally:
                killer.join(HANG_BOUND_S)
            await db.execute(SLEEP_INSERT, f"{label}-sleep")
    except TransactionConnectionLost as exc:
        retry = exc
    check(f"{label}: the backend is ended mid-statement", killed == [True], f"{killed}")
    check(
        f"{label}: the running statement fails with a connection error",
        first is not None and not isinstance(first, TransactionConnectionLost),
        repr(first),
    )
    check(
        f"{label}: the caller's retry is refused with TransactionConnectionLost",
        retry is not None,
        repr(retry),
    )
    check(
        f"{label}: neither the block's row nor the statement's was written",
        await _rows(db, f"{label}-a") == 0 and await _rows(db, f"{label}-sleep") == 0,
    )


async def _outside_a_transaction(db: Database, killer: Database, label: str) -> None:
    """The policy outside a transaction: a lost connection is replaced on the
    next statement, which runs and succeeds."""
    pid = await _pid(db)
    check(f"{label}: the backend is ended", await _terminate(killer, pid))
    await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", f"{label}-after")
    after = await _pid(db)
    check(
        f"{label}: the next statement runs on a fresh connection and succeeds",
        after != pid and await _rows(db, f"{label}-after") == 1,
        f"{pid} -> {after}",
    )


async def thread_path() -> None:
    db = Database(DB_URL, max_size=4)
    killer = Database(DB_URL, max_size=2)
    await db.connect()
    await killer.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text)")

        await _outside_a_transaction(db, killer, "thread outside")

        lost_pid = await _pid(db)
        await _ended_between_statements(db, killer, "thread idle")
        await _after_the_block(db, lost_pid, "thread idle")

        lost_pid = await _pid(db)
        await _caller_carries_on(db, killer, "thread carry-on")
        await _after_the_block(db, lost_pid, "thread carry-on")

        lost_pid = await _pid(db)
        await _ended_mid_statement(db, "thread mid-statement")
        await _after_the_block(db, lost_pid, "thread mid-statement")

        await _outside_a_transaction(db, killer, "thread outside again")
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await killer.disconnect()
        await db.disconnect()


async def multiplexed_path() -> None:
    mark_loop_multiplexing(asyncio.get_running_loop())
    db = Database(DB_URL, max_size=MUX_POOL_SIZE)
    killer = Database(DB_URL, max_size=2)
    await db.connect()
    await killer.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (id serial PRIMARY KEY, label text)")
        await _ended_between_statements(db, killer, "multiplexed idle")
        await _caller_carries_on(db, killer, "multiplexed carry-on")
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "mux-next")
        check(
            "multiplexed: the next transaction commits",
            await _rows(db, "mux-next") == 1,
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await killer.disconnect()
        await db.disconnect()


def test_status() -> None:
    exc = TransactionConnectionLost(
        "the connection this transaction was open on failed",
        sqlstate=TRANSACTION_CONNECTION_LOST_SQLSTATE,
    )
    # Raised and caught, as the boundary sees it: a 5xx is logged with its
    # traceback, which needs an exception in flight.
    try:
        raise exc
    except TransactionConnectionLost as caught:
        response = exception_to_response(caught)
    check(
        "TransactionConnectionLost is an OperationalError",
        isinstance(exc, OperationalError),
    )
    check("TransactionConnectionLost answers 503", response.status == 503)


def main() -> bool:
    test_status()
    asyncio.run(thread_path())
    asyncio.run(multiplexed_path())
    return finish()


if __name__ == "__main__":
    run_main(main)
