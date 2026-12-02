# hyper-test: db_isolated
"""Threads the platform starts take a pool connection per op; they never pin one.

What was wrong. pg.zig pins one pool connection to every thread that queries,
for the thread's life (the thread-owned slot fast path). The pool equation
(``capacity.resolve_pool_size``) counts one per resolved request worker plus
headroom, and nothing else can be counted: a marketplace process runs two
durable queues, their lease renewers, a scheduler, the order-book job and the
executors behind their loops, and each of those threads pinned a connection the
first time it queried and kept it while it slept. Beside 24 request workers they
pinned all 40 connections of a 40-connection pool, and the next thread to ask —
a schedule tick claim, a request handler — was refused "Pool undersized". A
registry of declared holders counted some of them, but a pool is sized once, at
connect, and every thread nobody declared (the book job, an executor thread)
still pinned.

What the fix is. A request worker pins for life, as designed: one logical flow,
a query on nearly every request, a bounded working set the equation counts. A
thread the platform starts is none of those — it runs unrelated work items one
after another, is idle most of its life, and how many of them a process runs is
not a thing the equation can know — so it never pins: ``threadstart.platform_thread``
and every ``ContextIsolatingExecutor`` thread mark themselves per-op
(``_db_mark_per_op_thread``) before running anything, and from then on take a
connection for each operation and give it back, session reset. They share the
headroom by turns, and the only connections held for life are the request
workers'. (A pinned connection also carried one work item's session state into
the next without that reset.)

What this proves, with barriers and events only — never a clock:

1. On a raw pool of ``WORKERS + SPARE`` connections, ``WORKERS`` plain threads
   (pinning, as native request workers do) each own a connection and stay
   alive; then ``BACKGROUND`` platform threads — more than the spare — all
   start together, query repeatedly, and wait for each other alive at the end.
   Every query answers, none is refused "Pool undersized", and the pool still
   has exactly ``WORKERS`` thread-owned connections: the platform threads
   pinned none. Under the old behaviour the first ``SPARE`` of them pinned the
   spare and every later one was refused.
2. The same through a ``ContextIsolatingExecutor`` with more threads than the
   spare, all inside one barrier at once.
3. A job queue with more workers than the application's pool has
   connections starts, and a batch of jobs that each query that pool, meet
   every other job at a barrier (so every worker is mid-job at once) and query
   again all succeed; the pool has no connection owned by any of its threads.
4. A transaction on a platform thread is still one transaction on one
   connection. The single-flow transaction path issues BEGIN and every later
   statement on the pool handle and relies on the thread-owned connection to
   keep them together; a per-op thread has none, so ``Database.transaction``
   gives it a dedicated pinned connection (the task-scoped path multiplexing
   loops use). Two reads of ``pg_current_xact_id()`` agree, a savepoint sees
   its own ``SET LOCAL``, and after COMMIT or ROLLBACK none of it is left.
5. So is a transaction on a plain thread that found every thread-owned slot
   taken. The native slot table is fixed (``MAX_THREAD_SLOTS`` in
   ``zig/src/db.zig``); a thread past it is not per-op, yet its statements
   each take a pool connection and give it back. The transaction used to
   trust the thread's connection there: BEGIN on one connection, the next
   statement autocommitted on another, the savepoint refused "SAVEPOINT can
   only be used in transaction blocks" -- found by the HyperPager soak at 64
   worker threads a replica, where it also let two writers of one alert key
   past their advisory lock (deadlocks, an exclusion violation).
   ``_db_thread_holds_conn`` says the thread holds no connection, and the
   transaction takes a dedicated one: the same checks as 4 hold.

Peak RSS: about 60 MB (the interpreter, the extension, a few dozen parked
threads); nothing here builds a large input.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_pool_stats,
    _db_query,
    _db_release_thread_conn,
    _db_thread_holds_conn,
)

from hyperdjango.database import Database, set_db
from hyperdjango.jobs import Job, schema
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.nativepool import isolated_native_pool
from hyperdjango.threadstart import ContextIsolatingExecutor, platform_thread

DB_URL = isolated_database_url()

#: Threads that pin, as native request workers do.
WORKERS = 4
#: Connections the pool has beyond the workers'.
SPARE = 2
#: Platform threads started beside the workers — several times the spare.
BACKGROUND = 10
#: Queries each platform thread runs.
QUERIES = 20
#: The pool's acquire timeout. A per-op thread may wait its turn for a spare
#: connection; this only bounds a wait that the old behaviour never reached.
ACQUIRE_TIMEOUT_MS = 60_000
#: Bound on a barrier the test itself set up. Not an assertion: a party that
#: never arrives breaks the barrier and the check reading it fails.
SETUP_BOUND_S = 60.0


@dataclass(slots=True)
class Outcomes:
    """What the platform threads saw."""

    errors: list[str] = field(default_factory=list)
    answered: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def ok(self) -> None:
        with self.lock:
            self.answered += 1

    def failed(self, exc: Exception) -> None:
        with self.lock:
            self.errors.append(str(exc))


@dataclass(slots=True)
class Workers:
    """Plain threads that each own one pool connection until released."""

    threads: list[threading.Thread]
    release: threading.Event


def pin_workers(pool: int) -> Workers:
    release = threading.Event()
    pinned = threading.Barrier(WORKERS + 1)

    def work() -> None:
        _db_query(pool, "SELECT 1", [])
        pinned.wait(timeout=SETUP_BOUND_S)
        release.wait(timeout=SETUP_BOUND_S * 4)

    threads = [threading.Thread(target=work, daemon=True) for _ in range(WORKERS)]
    for t in threads:
        t.start()
    pinned.wait(timeout=SETUP_BOUND_S)
    return Workers(threads, release)


def run_queries(pool: int, outcomes: Outcomes) -> None:
    for i in range(QUERIES):
        try:
            _db_query(pool, "SELECT $1::int", [i])
            outcomes.ok()
        except Exception as exc:  # noqa: BLE001
            # blind-except: the exception IS the subject; the checks read it.
            outcomes.failed(exc)


def test_platform_threads_beside_pinning_workers() -> None:
    print("\n── platform threads beside pinning workers on a tight pool ──")
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", ACQUIRE_TIMEOUT_MS):
        pool = isolated_native_pool(WORKERS + SPARE)
    workers = pin_workers(pool)
    try:
        check(
            "every request worker owns its connection",
            _db_pool_stats(pool)["thread_owned"] == WORKERS,
            str(_db_pool_stats(pool)),
        )
        outcomes = Outcomes()
        start = threading.Barrier(BACKGROUND)
        alive = threading.Barrier(BACKGROUND + 1)

        def background() -> None:
            start.wait(timeout=SETUP_BOUND_S)
            run_queries(pool, outcomes)
            alive.wait(timeout=SETUP_BOUND_S)

        threads = [
            platform_thread(background, name=f"never-pin-{i}")
            for i in range(BACKGROUND)
        ]
        for t in threads:
            t.start()
        # Every platform thread is alive here, past its queries.
        alive.wait(timeout=SETUP_BOUND_S)
        owned = _db_pool_stats(pool)["thread_owned"]
        for t in threads:
            t.join(timeout=SETUP_BOUND_S)
        check(
            f"{BACKGROUND} platform threads x {QUERIES} queries all answered",
            outcomes.answered == BACKGROUND * QUERIES and not outcomes.errors,
            f"answered={outcomes.answered} errors={outcomes.errors[:3]}",
        )
        check(
            "none was refused as undersized",
            not any("Pool undersized" in e for e in outcomes.errors),
        )
        check(
            "the platform threads pinned nothing: only the workers own connections",
            owned == WORKERS,
            f"thread_owned={owned}",
        )

        print("\n── executor threads beside pinning workers ──")
        executor_outcomes = Outcomes()
        together = threading.Barrier(BACKGROUND)

        def item() -> None:
            together.wait(timeout=SETUP_BOUND_S)
            run_queries(pool, executor_outcomes)

        with ContextIsolatingExecutor(max_workers=BACKGROUND) as ex:
            futures = [ex.submit(item) for _ in range(BACKGROUND)]
            for f in futures:
                f.result(timeout=SETUP_BOUND_S)
            executor_owned = _db_pool_stats(pool)["thread_owned"]
        check(
            "every executor query answered, none refused",
            executor_outcomes.answered == BACKGROUND * QUERIES
            and not executor_outcomes.errors,
            f"answered={executor_outcomes.answered} "
            f"errors={executor_outcomes.errors[:3]}",
        )
        check(
            "executor threads pinned nothing",
            executor_owned == WORKERS,
            f"thread_owned={executor_owned}",
        )
    finally:
        workers.release.set()
        for t in workers.threads:
            t.join(timeout=SETUP_BOUND_S)
        _db_close_pool(pool)


# ── a durable queue with more workers than its pool has connections ──────────

TASKS = 6
DB: Database | None = None
MEET = threading.Barrier(TASKS)


async def meet_and_query(n: int) -> int:
    """Query, wait until every task is mid-run on its own worker, query again."""
    assert DB is not None
    first = int(await DB.query_val("SELECT $1::int", n))
    MEET.wait(timeout=SETUP_BOUND_S)
    return first + int(await DB.query_val("SELECT $1::int", n))


class MeetAndQuery(Job):
    async def task(self, n: int) -> int:
        return await meet_and_query(n)


async def run_job_queue() -> None:
    global DB
    print("\n── a job queue wider than the pool its jobs query ──")
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    DB = db
    await schema.install(db)
    queue = JobQueue(
        db,
        name="never-pin",
        workers=TASKS,
        poll_interval_seconds=0.05,
        scheduler_interval_seconds=None,
    )
    ids = await queue.enqueue_many(MeetAndQuery, [{"n": n} for n in range(TASKS)])
    queue.start()
    try:
        results = [
            await queue.client.wait_for_result(job_id, timeout=SETUP_BOUND_S)
            for job_id in ids
        ]
        check(
            f"{TASKS} workers beside a pool of 4 ran {TASKS} jobs that met mid-run",
            results == [2 * n for n in range(TASKS)],
            str(results),
        )
        owned = db.pool_stats()["thread_owned"]
        check(
            "no queue thread owns a connection (only this main thread may)",
            owned <= 1,
            f"thread_owned={owned}",
        )
    finally:
        await asyncio.to_thread(queue.stop, SETUP_BOUND_S)
        await db.disconnect()


# ── a transaction on a platform thread ───────────────────────────────────────


@dataclass(slots=True)
class TxSeen:
    """What a transaction on a platform thread observed, statement by statement."""

    inside: list[str] = field(default_factory=list)
    xacts: list[int] = field(default_factory=list)
    after: str = ""
    rolled_back_after: str = ""
    error: str = ""


async def transact_on_this_thread(db: Database, seen: TxSeen) -> None:
    async with db.transaction():
        await db.execute("SET LOCAL application_name = 'never-pin-outer'")
        seen.xacts.append(
            int(await db.query_val("SELECT pg_current_xact_id()::text::bigint"))
        )
        async with db.transaction():
            await db.execute("SET LOCAL application_name = 'never-pin-inner'")
            seen.inside.append(
                await db.query_val("SELECT current_setting('application_name')")
            )
            seen.xacts.append(
                int(await db.query_val("SELECT pg_current_xact_id()::text::bigint"))
            )
        seen.inside.append(
            await db.query_val("SELECT current_setting('application_name')")
        )
    seen.after = await db.query_val("SELECT current_setting('application_name')")
    try:
        async with db.transaction():
            await db.execute("SET LOCAL application_name = 'never-pin-doomed'")
            raise LookupError("roll back")
    except LookupError:
        pass
    seen.rolled_back_after = await db.query_val(
        "SELECT current_setting('application_name')"
    )


async def run_transaction_on_platform_thread() -> None:
    print("\n── a transaction on a platform thread ──")
    db = Database(DB_URL, max_size=4)
    await db.connect()
    seen = TxSeen()

    def body() -> None:
        try:
            asyncio.run(transact_on_this_thread(db, seen))
        except Exception as exc:  # noqa: BLE001
            # blind-except: the exception IS the subject; the checks read it.
            seen.error = repr(exc)

    try:
        thread = platform_thread(body, name="never-pin-transaction")
        thread.start()
        thread.join(timeout=SETUP_BOUND_S)
        check("the transaction ran without error", seen.error == "", seen.error)
        check(
            "every statement of it ran in ONE transaction on one connection",
            len(seen.xacts) == 2 and seen.xacts[0] == seen.xacts[1],
            str(seen.xacts),
        )
        check(
            "the savepoint saw its own SET LOCAL, and the outer block saw the "
            "savepoint's after RELEASE",
            seen.inside == ["never-pin-inner", "never-pin-inner"],
            str(seen.inside),
        )
        check(
            "after COMMIT nothing of the transaction's session state is left",
            seen.after not in ("never-pin-outer", "never-pin-inner"),
            seen.after,
        )
        check(
            "a rolled-back block leaves nothing either",
            seen.rolled_back_after != "never-pin-doomed",
            seen.rolled_back_after,
        )
        owned = db.pool_stats()["thread_owned"]
        check(
            "the platform thread owns no connection (only this main thread may)",
            owned <= 1,
            f"thread_owned={owned}",
        )
    finally:
        await db.disconnect()


#: Plain threads that each touch the pool and stay alive holding what they
#: got: more than the native slot table holds (db.zig MAX_THREAD_SLOTS, 64),
#: so every slot is taken whatever this process already owned.
SLOT_HOLDERS = 72


async def run_transaction_past_the_slot_table() -> None:
    print("\n── a transaction on a thread that found every slot taken ──")
    db = Database(DB_URL, max_size=SLOT_HOLDERS + 8)
    await db.connect()
    handle = db.pool_handle
    held = threading.Barrier(SLOT_HOLDERS + 1)
    release = threading.Event()

    def hold() -> None:
        _db_query(handle, "SELECT 1", [])
        held.wait(timeout=SETUP_BOUND_S)
        release.wait(timeout=SETUP_BOUND_S * 4)
        _db_release_thread_conn(handle)

    holders = [threading.Thread(target=hold, daemon=True) for _ in range(SLOT_HOLDERS)]
    for t in holders:
        t.start()
    seen = TxSeen()
    holds: list[bool] = []

    def body() -> None:
        try:
            holds.append(_db_thread_holds_conn(handle))
            asyncio.run(transact_on_this_thread(db, seen))
        except Exception as exc:  # noqa: BLE001
            # blind-except: the exception IS the subject; the checks read it.
            seen.error = repr(exc)

    try:
        held.wait(timeout=SETUP_BOUND_S)
        # A plain thread, as a native request worker is -- not a platform one.
        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        thread.join(timeout=SETUP_BOUND_S)
        check(
            "with every slot taken the thread holds no connection of its own",
            holds == [False],
            str(holds),
        )
        check("the transaction ran without error", seen.error == "", seen.error)
        check(
            "every statement of it ran in ONE transaction on one connection",
            len(seen.xacts) == 2 and seen.xacts[0] == seen.xacts[1],
            str(seen.xacts),
        )
        check(
            "its savepoint is a savepoint: it saw its own SET LOCAL",
            seen.inside == ["never-pin-inner", "never-pin-inner"],
            str(seen.inside),
        )
        check(
            "after COMMIT and after ROLLBACK nothing of it is left",
            seen.after not in ("never-pin-outer", "never-pin-inner")
            and seen.rolled_back_after != "never-pin-doomed",
            f"{seen.after} {seen.rolled_back_after}",
        )
    finally:
        release.set()
        for t in holders:
            t.join(timeout=SETUP_BOUND_S)
        await db.disconnect()


def main() -> bool:
    test_platform_threads_beside_pinning_workers()
    asyncio.run(run_job_queue())
    asyncio.run(run_transaction_on_platform_thread())
    asyncio.run(run_transaction_past_the_slot_table())
    return finish()


if __name__ == "__main__":
    run_main(main)
