#!/usr/bin/env python3
# hyper-test: db_isolated
"""A pooled connection whose backend was terminated while idle is never
handed out.

What was wrong: when a connection sat idle in the pool and its backend was
terminated (`pg_terminate_backend`, a failover, a server restart), the server
wrote "terminating connection" to it and the pool still handed it to the next
caller, whose first statement failed with that error -- about a connection it
had never used. A loop offloading its statements takes a pooled connection
per statement, so every dead resident failed one unrelated statement (a
PyJobby worker whose backends were killed mid-job, then asked `SELECT 1`).

The same held for the connection a thread OWNS -- the fast path every native
worker thread takes, one pinned connection for the thread's life, which never
passed through the pool's check: after a restart or a failover each worker
thread's first statement, however much later it came, failed on the
connection the server had ended (the HyperPager failure drills found it: a
sign-in answered 500 two minutes after a failover).

What this proves, against a real database: with every connection of a pool
terminated while idle, each of the next statements on the offloaded path
succeeds, on a fresh connection; and a thread whose own connection was
terminated while idle runs its next statement on a fresh one. Each such
replacement is counted as ``connections_replaced{reason="server_closed"}``
(it used to go uncounted on the pool's path and to read as ``reset_failed``
on a thread's own connection).

Peak RSS: 70 MB measured (one pool of three connections).
"""

import asyncio
import secrets

from hyperdjango._hyperdjango_native import _db_driver_stats

from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends

DB_URL = isolated_database_url()
POOL_SIZE = 3


def own_url() -> str:
    """The test database under an application_name of its own, so the pool
    (and so its backends) is this test's alone."""
    joiner = "&" if "?" in DB_URL else "?"
    return f"{DB_URL}{joiner}application_name=hd_pool_dead_{secrets.token_hex(4)}"


async def run() -> None:
    url = own_url()
    mark_loop_multiplexing(asyncio.get_running_loop())
    db = Database(url, min_size=POOL_SIZE, max_size=POOL_SIZE)
    admin = Database(DB_URL, max_size=2)
    await db.connect()
    await admin.connect()
    try:
        # connections the pool holds, opened and idle: concurrent
        # statements that each hold their connection a moment, so each runs on
        # its own and reports its backend
        pids = sorted(
            set(
                await asyncio.gather(
                    *(
                        db.query_val("SELECT pg_backend_pid() FROM pg_sleep(0.2)")
                        for _ in range(POOL_SIZE)
                    )
                )
            )
        )
        killed = await admin.query_val(
            "SELECT count(*) FROM unnest($1::int[]) AS p WHERE pg_terminate_backend(p)",
            pids,
        )
        check(
            "the pool's backends were terminated while idle",
            killed == len(pids) >= 2,
            repr((killed, pids)),
        )
        # the server has written its FATAL to every one of them: each backend
        # has left (read through pgactivity, past the statistics snapshot)
        for pid in pids:
            for _ in range(100):
                if await count_backends(admin, BackendMatch(pid=pid)) == 0:
                    break
                await asyncio.sleep(0.02)
        replaced_before = _db_driver_stats()["connections_replaced"]
        failures: list[str] = []
        for _ in range(POOL_SIZE + 2):
            try:
                await db.query_val("SELECT 1")
            except Exception as error:  # noqa: BLE001 -- the failure IS the finding
                failures.append(f"{type(error).__name__}: {error}")
        check(
            "no statement after the termination fails on a dead connection",
            failures == [],
            repr(failures),
        )
        # The free list is last-in first-out, so sequential statements keep
        # reusing the fresh connection on top; hold every slot at once so each
        # resident is handed out, and checked, once.
        await asyncio.gather(
            *(db.query_val("SELECT 1 FROM pg_sleep(0.1)") for _ in range(POOL_SIZE))
        )
        replaced_after = _db_driver_stats()["connections_replaced"]
        check(
            "each connection found ended while idle is counted as server_closed",
            replaced_after["server_closed"] - replaced_before["server_closed"]
            == len(pids),
            repr((replaced_before, replaced_after, pids)),
        )
    finally:
        await db.disconnect()
        await admin.disconnect()


async def run_thread_owned() -> None:
    """No multiplexing mark: every statement runs on this thread, on the
    connection this thread owns."""
    db = Database(own_url(), max_size=POOL_SIZE)
    admin = Database(DB_URL, max_size=2)
    await db.connect()
    await admin.connect()
    try:
        first = await db.query_val("SELECT pg_backend_pid()")
        again = await db.query_val("SELECT pg_backend_pid()")
        check(
            "the thread holds one connection of its own across statements",
            first == again,
            repr((first, again)),
        )
        await admin.query_val("SELECT pg_terminate_backend($1)", first)
        for _ in range(100):
            if await count_backends(admin, BackendMatch(pid=first)) == 0:
                break
            await asyncio.sleep(0.02)
        replaced_before = _db_driver_stats()["connections_replaced"]
        try:
            after = await db.query_val("SELECT pg_backend_pid()")
            failure = ""
        except Exception as error:  # noqa: BLE001 -- the failure IS the finding
            after, failure = None, f"{type(error).__name__}: {error}"
        replaced_after = _db_driver_stats()["connections_replaced"]
        check(
            "the thread's own connection is counted as server_closed, not "
            "as a failed session reset",
            replaced_after["server_closed"] - replaced_before["server_closed"] == 1
            and replaced_after["reset_failed"] == replaced_before["reset_failed"],
            repr((replaced_before, replaced_after)),
        )
        check(
            "the thread's next statement, after its own connection was "
            "terminated while idle, runs on a fresh connection",
            failure == "" and after is not None and after != first,
            repr((first, after, failure)),
        )
    finally:
        await db.disconnect()
        await admin.disconnect()


def main() -> bool:
    asyncio.run(run())
    asyncio.run(run_thread_owned())
    return finish()


if __name__ == "__main__":
    run_main(main)
