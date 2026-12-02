"""Racing real transactions through ``locked_key``, and seeing who waited.

Each job runs on its own thread with its own event loop, in an empty context,
so each holds its own PostgreSQL backend and its own transaction — nothing
serialises two jobs but the database. :func:`wait_for_lock_waiter` is the
pause a job takes while it holds a key: it returns once another backend is
queued on that exact advisory lock (read from ``pg_locks``, matched by the
key's 64-bit hash, so another file's locks in the same database cannot answer
for it) or once the other job has finished without ever queueing — the
outcome a missing lock produces. It reports which of the two happened, which
is what a race test asserts on.

The collector is off while jobs run. A thread blocked inside the native driver
(a lock wait) keeps its thread state attached, so a stop-the-world started on
another thread would wait for it — and the thread holding the lock it waits on
would be the one stopped. For the same reason a job must not install or pin
anything process-wide: ``set_db`` pins the Database (``immortal``), which is
such a stop, and a job that ran it while another job was queued on a lock hung
the whole file. The process's Database is a module global the main thread
installs before the jobs start; every job already sees it.
"""

import asyncio
import contextvars
import gc
import threading
import time
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database
from hyperdjango.locks import advisory_key_sql

#: How long a paused job waits for the other to queue or finish before the race
#: is declared broken. A failure bound, never the answer.
PAUSE_DEADLINE_SECONDS = 30.0

# Ungranted advisory locks on one key: a bigint key shows in pg_locks as its
# high 32 bits in classid and low 32 bits in objid, objsubid 1. The key's id is
# the one locked_key takes — scoped to this session's schema, which is the
# racing jobs' schema too (they share the file's locator).
_KEY_ID = advisory_key_sql("$1")
_WAITERS_SQL = (
    "SELECT count(*) FROM pg_catalog.pg_locks l "
    "WHERE l.locktype = 'advisory' AND NOT l.granted AND l.objsubid = 1 "
    "AND l.database = (SELECT oid FROM pg_catalog.pg_database "
    "                  WHERE datname = current_database()) "
    f"AND l.classid = (({_KEY_ID} >> 32) & 4294967295)::oid "
    f"AND l.objid = ({_KEY_ID} & 4294967295)::oid"
)


async def lock_waiters(db: Database, key_text: str) -> int:
    """How many backends are queued on the advisory lock for ``key_text``."""
    return await db.query_val(_WAITERS_SQL, key_text)


async def wait_for_lock_waiter(
    db: Database, key_text: str, other_done: threading.Event
) -> bool:
    """Wait until another backend queues on ``key_text`` (True) or the other
    job finishes (False). Raises when neither happens by the deadline."""
    deadline = time.monotonic() + PAUSE_DEADLINE_SECONDS
    while True:
        if await lock_waiters(db, key_text) > 0:
            return True
        if other_done.is_set():
            return False
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"nobody queued on {key_text!r} and the other job never finished"
            )
        await asyncio.sleep(0.005)


def run_threads[T](
    jobs: list[Callable[[], Awaitable[T]]],
) -> list[T | BaseException | None]:
    """Each job on its own thread and loop; returns each result or exception.

    Every thread keeps its loop open until all jobs are done: closing a loop
    stops the world on this interpreter, which a job still blocked in the
    driver would stall.
    """
    out: list[T | BaseException | None] = [None] * len(jobs)
    all_done = threading.Barrier(len(jobs), timeout=PAUSE_DEADLINE_SECONDS * 2)

    async def held(job: Callable[[], Awaitable[T]]) -> T:
        try:
            return await job()
        finally:
            all_done.wait()

    def worker(i: int) -> None:
        try:
            out[i] = asyncio.run(held(jobs[i]))
        # blind-except: the job's outcome IS what it raised; the test asserts on it
        except BaseException as exc:
            out[i] = exc

    threads = [
        threading.Thread(target=worker, args=(i,), context=contextvars.Context())
        for i in range(len(jobs))
    ]
    gc.disable()
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=PAUSE_DEADLINE_SECONDS * 3)
    finally:
        gc.enable()
    return out


__all__ = ["lock_waiters", "run_threads", "wait_for_lock_waiter"]
