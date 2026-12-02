#!/usr/bin/env python3
"""A pool that cannot open a connection raises the platform's OperationalError.

When the server a pool was opened against goes away (restarted, failed over),
the next pinned acquire has to open a fresh connection and cannot. That
failure must reach the caller as ``hyperdjango.db.pgzig_connection.
OperationalError`` -- a ``DatabaseError`` -- like every other connection
loss, never as the driver's raw ``DbError``: every recovery path in the
platform is written ``except DatabaseError`` / ``except OperationalError``, and
a raw error walks straight past them. A worker writing its attempt's log lines
during a database restart died exactly that way, and with it its replica's
readiness.

The server going away is real: the pool is opened through a TCP front-end
(scripts/_handshake_proxy.py, forwarding every byte) that is then stopped, so
its port refuses every new connection and the pool's idle connections are cut.

Tests:
1. A multiplexed ``transaction()`` whose acquire cannot open a connection
   raises OperationalError, never the raw driver error -- and the acquire is
   what failed (the driver's "pool connection for this acquire" report).
2. ``server_cursor()`` on the same pool raises OperationalError.
3. ``AttemptLog.write`` during the outage loses the lines, counts the
   failure, and returns 0 -- it does not raise into the worker.
4. The migration advisory lock, whose pinned acquire cannot open, raises
   OperationalError.
5. The Django backend's connection (``PgZigConnection``): a cursor statement
   that needs its pinned session -- an acquire that cannot open, or a cut idle
   session whose BEGIN fails -- raises the backend's OperationalError, and a
   COPY whose acquire cannot open raises it too. None leaves a pinned handle
   behind.

Peak RSS from the run JSON: 169 MB; one pool at a time, single-row statements.
"""

# hyper-test: db_isolated

import asyncio
import pathlib
import sys
from urllib.parse import quote, urlsplit, urlunsplit

# The synthetic PostgreSQL front-end lives beside this file, not on the package
# path — it has to be importable both here and as a child process entry point.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _handshake_proxy import ProxyProcess  # noqa: E402
from hyperdjango._hyperdjango_native import DbError  # noqa: E402

from hyperdjango import telemetry  # noqa: E402
from hyperdjango.database import Database, mark_loop_multiplexing  # noqa: E402
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    OperationalError,
    PgZigConnection,
)
from hyperdjango.jobs.attempt_logs import AttemptLog  # noqa: E402
from hyperdjango.jobs.metrics import ATTEMPT_LOG_WRITE_FAILURES  # noqa: E402
from hyperdjango.migrations import MigrationEngine  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

#: How many transactions are tried after the server goes away: the first may
#: be handed an idle connection the outage cut (its BEGIN fails); the ones
#: after it have nothing idle left and must open -- the acquire under test.
ATTEMPTS = 3
#: The pool's connect budget (read when the pool opens, used by every acquire
#: that has to open). The driver retries a refused connect with backoff until
#: this is spent, so each failing acquire costs about this much; it only has
#: to cover one real handshake through the local front-end.
POOL_CONNECT_TIMEOUT_MS = 2000

_LOCATOR = urlsplit(isolated_database_url())


def upstream() -> tuple[str, int]:
    """The real server the front-end forwards to, read off the run's locator."""
    host = _LOCATOR.hostname or "127.0.0.1"
    # A unix-socket host cannot be proxied over TCP; fall back to loopback.
    if host.startswith("/"):
        host = "127.0.0.1"
    return host, _LOCATOR.port or 5432


def through(port: int) -> str:
    """This file's locator, re-pointed at the front-end on `port`."""
    user = quote(_LOCATOR.username or "postgres", safe="")
    password = quote(_LOCATOR.password or "", safe="")
    return urlunsplit(_LOCATOR._replace(netloc=f"{user}:{password}@127.0.0.1:{port}"))


def raw_driver_error(raised: BaseException | None) -> bool:
    """The raised error IS the driver's own (not the platform's wrapping)."""
    return isinstance(raised, DbError) and not isinstance(raised, OperationalError)


async def run() -> None:
    mark_loop_multiplexing(asyncio.get_running_loop())
    host, port = upstream()
    proxy = ProxyProcess(host, port, reset_count=0)
    proxy.start()
    with override_setting("CONNECT_TIMEOUT_MS", POOL_CONNECT_TIMEOUT_MS):
        database = Database(through(proxy.port), min_size=1, max_size=2)
        await database.connect()
    try:
        async with database.transaction():
            answer = await database.query_val("SELECT 1")
        check("the pool works while the server is there", answer == 1, repr(answer))

        proxy.stop()

        print("\n── transaction() after the server went away ──")
        raised: list[BaseException | None] = []
        for _ in range(ATTEMPTS):
            try:
                async with database.transaction():
                    await database.execute("SELECT 1")
                raised.append(None)
            except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
                raised.append(error)
        names = [type(error).__name__ for error in raised]
        check(
            "every attempt raises the platform's OperationalError",
            all(isinstance(error, OperationalError) for error in raised),
            repr(names),
        )
        check(
            "none raises the driver's raw error",
            not any(raw_driver_error(error) for error in raised),
            repr(names),
        )
        check(
            "the pool's acquire is what failed",
            any("for this acquire" in str(error) for error in raised),
            repr([str(error)[:160] for error in raised]),
        )

        print("\n── server_cursor() after the server went away ──")
        cursor_error: BaseException | None = None
        try:
            cursor = await database.server_cursor("SELECT 1")
            await cursor.close()
        except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
            cursor_error = error
        check(
            "server_cursor raises the platform's OperationalError",
            isinstance(cursor_error, OperationalError),
            f"{type(cursor_error).__name__}: {cursor_error}",
        )

        print("\n── an attempt log written during the outage ──")
        telemetry.enable()
        before = ATTEMPT_LOG_WRITE_FAILURES.value() or 0
        log = AttemptLog(job_id=1, attempt=1, max_lines=10)
        log.note("INFO", "the server is restarting")
        written: int | None = None
        write_error: BaseException | None = None
        try:
            written = await log.write(database)
        except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
            write_error = error
        check(
            "the write does not raise into the worker",
            write_error is None,
            f"{type(write_error).__name__}: {write_error}",
        )
        check("it wrote nothing", written == 0, repr(written))
        check(
            "the lost write is counted",
            ATTEMPT_LOG_WRITE_FAILURES.value() == before + 1,
            f"{before} -> {ATTEMPT_LOG_WRITE_FAILURES.value()}",
        )

        print("\n── the migration lock after the server went away ──")
        lock_error: BaseException | None = None
        try:
            async with MigrationEngine()._migration_lock(database):
                pass
        except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
            lock_error = error
        check(
            "the migration lock raises the platform's OperationalError",
            isinstance(lock_error, OperationalError),
            f"{type(lock_error).__name__}: {lock_error}",
        )
    finally:
        proxy.stop()
        await database.disconnect()


def django_connection() -> None:
    """The Django backend's connection, through a front-end that then stops."""
    host, port = upstream()
    proxy = ProxyProcess(host, port, reset_count=0)
    proxy.start()
    connection = PgZigConnection(
        host="127.0.0.1",
        port=proxy.port,
        dbname=_LOCATOR.path.lstrip("/"),
        user=_LOCATOR.username or "postgres",
        password=_LOCATOR.password or "",
    )
    try:
        with override_setting("CONNECT_TIMEOUT_MS", POOL_CONNECT_TIMEOUT_MS):
            connection.connect()
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        check(
            "the Django connection works while the server is there",
            cursor.fetchone()[0] == 1,
        )
        connection.commit()

        proxy.stop()

        print("\n── a Django cursor after the server went away ──")
        raised: list[BaseException | None] = []
        for _ in range(ATTEMPTS):
            try:
                connection.cursor().execute("SELECT 1")
                raised.append(None)
            except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
                raised.append(error)
            connection.rollback()
        names = [type(error).__name__ for error in raised]
        check(
            "every statement raises the backend's OperationalError",
            all(isinstance(error, OperationalError) for error in raised),
            repr(names),
        )
        check(
            "none raises the driver's raw error",
            not any(raw_driver_error(error) for error in raised),
            repr(names),
        )
        check(
            "no pinned session is left behind",
            connection._pinned_handle is None,
            repr(connection._pinned_handle),
        )

        print("\n── a Django COPY after the server went away ──")
        copy_error: BaseException | None = None
        try:
            with connection.cursor().copy("COPY t FROM STDIN"):
                pass
        except BaseException as error:  # noqa: BLE001 -- the type IS the assertion
            copy_error = error
        check(
            "COPY raises the backend's OperationalError",
            isinstance(copy_error, OperationalError),
            f"{type(copy_error).__name__}: {copy_error}",
        )
    finally:
        proxy.stop()
        connection.close()


def main() -> bool:
    asyncio.run(run())
    django_connection()
    return finish()


if __name__ == "__main__":
    run_main(main)
