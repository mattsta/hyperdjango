"""A wait on ``pg_stat_activity`` sees a backend born after its first read.

# hyper-test: db_isolated

Run: uv run hyper-test pgactivity_live

What was wrong
--------------
PostgreSQL answers ``pg_stat_activity`` inside a transaction from a copy of
the backend status table taken at the transaction's first read of it. A wait
loop that polled "is the other session blocked on my lock" from a connection
inside a transaction therefore never saw a session whose connection opened
after the loop's first poll: the count stayed short until the bound expired,
while the other session was waiting the whole time (the marketplace batch
race harness failed exactly so).

What this proves
----------------
The staging is ordered, not timed: a holder opens a transaction, takes an
advisory lock and reads ``pg_stat_activity`` once; only then does a second
session connect (``application_name`` marks it) and ask for the same lock.
An observer outside any transaction waits until it shows blocked. Then, from
inside the holder's transaction:

* the plain read — the pattern the harnesses used — does not see it (this is
  PostgreSQL's documented behaviour, stated here so a change in it is seen);
* ``pg_locks`` and ``pg_blocking_pids()`` do: they ask the lock manager on
  every call, no copy;
* ``testkit.pgactivity.count_backends`` / ``wait_for_backends`` /
  ``activity_rows`` / ``count_backends_on_pool`` do: each drops the copy
  before it reads;
* a backend that WAS in the copy shows its wait live (its ``wait_event`` is
  read through to the process), so the stale copy hides only late-born
  backends — the exact shape of the flake.

The same holds for the platform's own read, ``lockwait.lock_holders`` (the
backends named when a bounded DDL wait runs out): called inside a transaction
that already read ``pg_stat_activity``, a holder that connected afterwards is
named with its application and statement, not blanks.

The race lock is an advisory lock on a key derived from this file's name; the
one table (for ``lock_holders``) lives in this file's schema.

Peak RSS: under 120 MB — three small pools.
"""

from __future__ import annotations

import asyncio
import threading
import zlib

from hyperdjango.database import Database
from hyperdjango.lockwait import describe_holders, lock_holders
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.nativepool import isolated_native_pool
from hyperdjango.testkit.pgactivity import (
    BackendMatch,
    activity_rows,
    blocking_pids,
    count_backends,
    count_backends_on_pool,
    wait_for_backends,
)

DB_URL = isolated_database_url()

#: The advisory lock the holder takes and the late session asks for.
LOCK_KEY = zlib.crc32(b"test_pgactivity_live")

LATE = "pgactivity_late"
EARLY = "pgactivity_early"

#: The one table this file makes, in its own schema: what ``lock_holders``
#: reports on (it names holders of relation locks).
HOLDERS_TABLE = "pgactivity_holders"
LATE_HOLDER = "pgactivity_late_holder"

#: A failure bound for "the late session shows blocked" — never the answer.
BLOCK_DEADLINE_S = 30.0


def _url(name: str) -> str:
    joiner = "&" if "?" in DB_URL else "?"
    return f"{DB_URL}{joiner}application_name={name}"


def _plain_count_sql(name: str) -> str:
    """The pattern every harness used before: no snapshot handling."""
    return (
        "SELECT count(*) FROM pg_stat_activity "
        f"WHERE application_name = '{name}' AND wait_event_type = 'Lock'"
    )


def _locker(
    name: str, pid_out: list[int], release: threading.Event
) -> threading.Thread:
    """A session on its own thread, loop and connection that asks for
    ``LOCK_KEY`` inside a transaction, then (once it has it) holds it until
    ``release`` is set."""

    async def body() -> None:
        db = Database(_url(name), max_size=1)
        await db.connect()
        try:
            async with db.transaction():
                pid_out.append(await db.query_val("SELECT pg_backend_pid()"))
                await db.query_val("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)
                await asyncio.to_thread(release.wait, BLOCK_DEADLINE_S)
        finally:
            await db.disconnect()

    thread = threading.Thread(target=lambda: asyncio.run(body()), daemon=True)
    thread.start()
    return thread


async def _connected(db: Database, name: str) -> None:
    await wait_for_backends(
        db,
        BackendMatch(application_name=name),
        timeout_s=BLOCK_DEADLINE_S,
        desc=f"{name} connected",
    )


async def test_a_late_backend_is_seen_live() -> None:
    holder = Database(_url("pgactivity_holder"), max_size=1)
    observer = Database(_url("pgactivity_observer"), max_size=1)
    await holder.connect()
    await observer.connect()
    pool = isolated_native_pool(1)
    release = threading.Event()
    late_pid: list[int] = []
    early_pid: list[int] = []
    threads: list[threading.Thread] = []
    early_release = threading.Event()
    try:
        async with holder.transaction():
            holder_pid = await holder.query_val("SELECT pg_backend_pid()")
            await holder.query_val("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)

            # The EARLY session exists before the holder's first read: it is
            # connected, idle in its transaction, not yet asking for the lock.
            early_go = threading.Event()

            async def early_body() -> None:
                db = Database(_url(EARLY), max_size=1)
                await db.connect()
                try:
                    async with db.transaction():
                        early_pid.append(await db.query_val("SELECT pg_backend_pid()"))
                        await asyncio.to_thread(early_go.wait, BLOCK_DEADLINE_S)
                        await db.query_val("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)
                        await asyncio.to_thread(early_release.wait, BLOCK_DEADLINE_S)
                finally:
                    await db.disconnect()

            early = threading.Thread(
                target=lambda: asyncio.run(early_body()), daemon=True
            )
            early.start()
            threads.append(early)
            await _connected(observer, EARLY)

            # The holder's FIRST read of pg_stat_activity: the copy is taken.
            first = await holder.query_val(_plain_count_sql(LATE))
            check("before the late session exists the holder counts none", first == 0)

            # Only now: the late session is born and blocks on the lock.
            threads.append(_locker(LATE, late_pid, release))
            early_go.set()
            await wait_for_backends(
                observer,
                BackendMatch(application_name=LATE, waiting_on_lock=True),
                timeout_s=BLOCK_DEADLINE_S,
                desc="the late session blocked on the holder's lock",
            )
            await wait_for_backends(
                observer,
                BackendMatch(application_name=EARLY, waiting_on_lock=True),
                timeout_s=BLOCK_DEADLINE_S,
                desc="the early session blocked on the holder's lock",
            )
            pid = late_pid[0]

            stale = await holder.query_val(_plain_count_sql(LATE))
            check(
                "inside the holder's transaction the plain read misses the "
                "late session (PostgreSQL's per-transaction copy)",
                stale == 0,
                f"counted {stale}",
            )
            stale_rows = await holder.query_val(
                "SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid
            )
            check(
                "not even its row is there",
                stale_rows == 0,
                f"counted {stale_rows}",
            )
            check(
                "while the early session, in the copy, shows its wait live",
                await holder.query_val(_plain_count_sql(EARLY)) == 1,
            )
            ungranted = await holder.query_val(
                "SELECT count(*) FROM pg_locks WHERE pid = $1 AND NOT granted", pid
            )
            check(
                "pg_locks, read in the same transaction, shows it waiting",
                ungranted == 1,
                f"counted {ungranted}",
            )
            blockers = await blocking_pids(holder, [pid])
            check(
                "pg_blocking_pids, read in the same transaction, names the holder",
                holder_pid in blockers.get(pid, ()),
                f"{blockers} holder={holder_pid}",
            )
            live = await count_backends(
                holder, BackendMatch(application_name=LATE, waiting_on_lock=True)
            )
            check("count_backends sees it from inside the transaction", live == 1, live)
            await holder.query_val(_plain_count_sql(LATE))  # a new copy, then:
            waited = True
            try:
                await wait_for_backends(
                    holder,
                    BackendMatch(pid=pid, waiting_on_lock=True),
                    timeout_s=BLOCK_DEADLINE_S,
                    desc="the late session, from inside the holder's transaction",
                )
            except TimeoutError:
                waited = False
            check("wait_for_backends returns from inside the transaction", waited)
            rows = await activity_rows(
                holder,
                "SELECT application_name FROM pg_stat_activity WHERE pid = $1",
                pid,
            )
            check(
                "activity_rows reads its row from inside the transaction",
                [r["application_name"] for r in rows] == [LATE],
                rows,
            )
            check(
                "count_backends_on_pool sees it through a raw native pool",
                count_backends_on_pool(
                    pool, BackendMatch(application_name=LATE, waiting_on_lock=True)
                )
                == 1,
            )
    finally:
        release.set()
        early_release.set()
        for thread in threads:
            thread.join(BLOCK_DEADLINE_S)
        await holder.disconnect()
        await observer.disconnect()


def test_a_match_names_some_backend() -> None:
    refused = False
    try:
        BackendMatch(waiting_on_lock=True)
    except ValueError:
        refused = True
    check("a match that names no backend is refused", refused)
    sql, params = BackendMatch(
        pid=7,
        application_name="a",
        query_like="%m%",
        this_database=True,
        waiting_on_lock=True,
    ).count_sql()
    check(
        "every field given becomes a clause with its own parameter",
        sql
        == "SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
        "AND pid = $1 AND application_name = $2 AND query ILIKE $3 "
        "AND datname = current_database() AND wait_event_type = 'Lock'"
        and params == [7, "a", "%m%"],
        f"{sql} {params}",
    )


async def test_lock_holders_names_a_late_holder() -> None:
    """``lockwait.lock_holders`` from inside a transaction that already read
    ``pg_stat_activity``: a holder that connected afterwards is found through
    ``pg_locks`` either way, and is named with its application and statement
    only because the statistics copy is dropped first."""
    reader = Database(_url("pgactivity_reader"), max_size=1)
    await reader.connect()
    await reader.execute(f"DROP TABLE IF EXISTS {HOLDERS_TABLE}")
    await reader.execute(f"CREATE TABLE {HOLDERS_TABLE} (id integer)")
    locked = threading.Event()
    release = threading.Event()

    async def late_holder() -> None:
        db = Database(_url(LATE_HOLDER), max_size=1)
        await db.connect()
        try:
            async with db.transaction():
                await db.execute(f"LOCK TABLE {HOLDERS_TABLE} IN ACCESS SHARE MODE")
                locked.set()
                await asyncio.to_thread(release.wait, BLOCK_DEADLINE_S)
        finally:
            await db.disconnect()

    thread: threading.Thread | None = None
    try:
        async with reader.transaction():
            await reader.query_val("SELECT count(*) FROM pg_stat_activity")
            thread = threading.Thread(
                target=lambda: asyncio.run(late_holder()), daemon=True
            )
            thread.start()
            check(
                "setup: the late session holds its lock",
                await asyncio.to_thread(locked.wait, BLOCK_DEADLINE_S),
            )
            holders = await lock_holders(reader, [HOLDERS_TABLE])
            check(
                "the late holder is named with its application and statement",
                [(h.application, "LOCK TABLE" in h.query) for h in holders]
                == [(LATE_HOLDER, True)],
                describe_holders(holders),
            )
    finally:
        release.set()
        if thread is not None:
            thread.join(BLOCK_DEADLINE_S)
        await reader.execute(f"DROP TABLE IF EXISTS {HOLDERS_TABLE}")
        await reader.disconnect()


def main() -> bool:
    test_a_match_names_some_backend()
    asyncio.run(test_a_late_backend_is_seen_live())
    asyncio.run(test_lock_holders_names_a_late_holder())
    return finish()


if __name__ == "__main__":
    run_main(main)
