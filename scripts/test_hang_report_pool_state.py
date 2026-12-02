#!/usr/bin/env python3
"""A timed-out file's hang report names a wait inside the process: a thread
parked in a pool's acquire.

What was missing: the report read the server (``pg_stat_activity``: lock
waits, stalled backends, the stopped process's own connections) and the
process's stacks. A thread waiting for a pooled connection because every
connection was checked out waits on nothing the server can see — its backend
rows are idle or absent — so a file stopped there left a stack ending in a
native call and a database section that named nothing. Two pyjobby files ran
their whole budget inside the native ``execute_script`` that way, and the
report could not say whether the pool or the server held them.

Now every process a file starts that opens a ``Database`` pool arms a probe
(``hyperdjango.poolprobe``): one thread parked on a request FIFO in a
directory the runner names. At the timeout the runner asks each process of
the stopped tree, and the report carries every live pool's size, in use,
waiters, the most that waited and the thread-owned connections
(``hangreport.client_pool_snapshot``).

What this proves, each by its outcome:

* A child that pins every connection of its pool and then runs
  ``execute_script`` on a thread that must acquire one (the acquire timeout
  set to ten minutes, so only the runner's budget ends it) is timed out by the
  runner, and its report carries the pool section naming one waiter and
  every connection in use.
* The same wait on a pool the Django backend opened
  (``PgZigConnection``, a cursor on a thread that must acquire one) is in the
  same section, named as a Django connection's pool.
* A ``hyper setup`` attempt stopped at its no-progress bound
  (``testkit.dbsetup``) while a thread waits on its exhausted pool carries
  the same section in its stall report — with no probe directory inherited
  from a runner, so the attempt made its own.
* A process whose probe is not parked on its request is reported as not
  waiting for one, and one that never answers as not answering — neither as
  a process with no pools.
* A tree in which no process opened a pool is reported as such.

Peak RSS: 273 MB measured (this file and its child together); one child
process at a time, each with one pool of two connections.

Run: uv run hyper-test hang_report_pool_state
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import textwrap
import threading
from pathlib import Path

from hyperdjango.poolprobe import (
    POOL_PROBE_ENV,
    SOURCE_DATABASE,
    SOURCE_DJANGO,
    request_path,
)
from hyperdjango.test_runner import _exec_subprocess
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.dbsetup import (
    PROJECT_ROOT,
    SetupAttempt,
    SetupFailure,
    SetupFailureKind,
    _run_once,
)
from hyperdjango.testkit.hangreport import (
    POOL_MARKER,
    ClientPoolSnapshot,
    PoolState,
    ProcessPools,
    client_pool_snapshot,
    make_pool_probe_dir,
)

DB_URL = isolated_database_url()

#: The runner's budget for the child, in seconds: long enough for it to open
#: its pool and park, short against the acquire timeout it is given.
CHILD_BUDGET_S = 6

#: The child's acquire timeout: far past its budget, so the pool never ends
#: the wait itself.
CHILD_ACQUIRE_TIMEOUT_MS = 600_000

#: The Django-backend child's pool size (``POOL_SIZE``, the one setting its
#: pool is sized by): two, as the ``Database`` child's.
CHILD_POOL_SIZE = 2

#: The no-progress bound the stalled setup attempt runs under: long enough
#: for the child to open its pool and park.
SETUP_STALL_S = 6.0

_EXHAUSTED_CHILD = """
import asyncio
import sys

from hyperdjango._hyperdjango_native import _db_conn_acquire, _db_pool_stats
from hyperdjango.database import Database
from hyperdjango.threadstart import platform_thread


async def open_pool() -> Database:
    db = Database(sys.argv[1], min_size=1, max_size=2)
    await db.connect()
    return db


db = asyncio.run(open_pool())
handle = db._pool_handle
pins = []
while True:
    stats = _db_pool_stats(handle)
    if stats["available"] == 0 and stats["missing"] == 0:
        break
    pins.append(_db_conn_acquire(handle))


def blocked_setup() -> None:
    # A per-op thread: it takes a connection from the pool for the
    # statement, and there is none to take.
    asyncio.run(db.execute_script(["SELECT 1"]))


waiter = platform_thread(blocked_setup, name="blocked-setup")
waiter.start()
print("pool exhausted:", _db_pool_stats(handle)["total"], "connections", flush=True)
waiter.join()
"""

#: The same wait on a pool the Django backend opened: a ``PgZigConnection``
#: (sized by ``POOL_SIZE``, from the environment), every connection pinned,
#: and a cursor on a thread that must acquire one.
_DJANGO_EXHAUSTED_CHILD = """
import sys
from urllib.parse import unquote, urlsplit

from hyperdjango._hyperdjango_native import _db_conn_acquire, _db_pool_stats
from hyperdjango.db.pgzig_connection import PgZigConnection
from hyperdjango.threadstart import platform_thread

parts = urlsplit(sys.argv[1])
conn = PgZigConnection(
    host=parts.hostname or "localhost",
    port=parts.port or 5432,
    dbname=unquote(parts.path.lstrip("/")),
    user=unquote(parts.username or ""),
    password=unquote(parts.password or ""),
)
conn.connect()
conn.autocommit = True
handle = conn._pool_handle
pins = []
while True:
    stats = _db_pool_stats(handle)
    if stats["available"] == 0 and stats["missing"] == 0:
        break
    pins.append(_db_conn_acquire(handle))


def blocked_cursor() -> None:
    conn.cursor().execute("SELECT 1")


waiter = platform_thread(blocked_cursor, name="blocked-django-cursor")
waiter.start()
print("pool exhausted:", _db_pool_stats(handle)["total"], "connections", flush=True)
waiter.join()
"""


def check_describe_shapes() -> None:
    empty = ClientPoolSnapshot().describe("timeout")
    check(
        "a tree with no pool says so",
        "no process of the stopped tree had a database pool open" in empty,
        empty,
    )
    pool = PoolState(
        source=SOURCE_DATABASE,
        handle=3,
        refs=1,
        database="hd_x",
        search_path="s1",
        total=2,
        in_use=2,
        available=0,
        missing=0,
        waiters=1,
        max_waiters=1,
        wait_count=1,
        timeout_count=0,
        thread_owned=1,
        acquire_timeout_ms=10_000,
    )
    text = ClientPoolSnapshot((ProcessPools(pid=42, pools=(pool,)),)).describe(
        "timeout"
    )
    check("a waiter is counted in the sentence", "1 thread(s) were waiting" in text)
    check("the pool line names its process", "pid 42 pool 3 (hd_x/s1" in text, text)
    check(
        "the pool line names who opened it",
        "(hd_x/s1, 1 Database)" in text,
        text,
    )
    check(
        "the pool line names size, in use and waiters",
        "size 2, in use 2" in text and "waiters 1 (max 1)" in text,
        text,
    )


def check_unanswered_probes() -> None:
    """Not waiting and not answering are each named; neither is 'no pools'."""
    directory = make_pool_probe_dir()
    try:
        # A request FIFO nobody has open for reading: the probe is not parked.
        os.mkfifo(request_path(directory, 1001), 0o600)
        # One a reader holds open and never answers.
        os.mkfifo(request_path(directory, 1002), 0o600)
        opened = threading.Event()
        release = threading.Event()

        def silent_reader() -> None:
            fd = os.open(request_path(directory, 1002), os.O_RDONLY)
            opened.set()
            release.wait()
            os.close(fd)

        reader = threading.Thread(target=silent_reader, daemon=True)
        reader.start()
        # A writer that opens and closes once lets the reader's open return.
        wake = os.open(request_path(directory, 1002), os.O_WRONLY)
        os.close(wake)
        opened.wait()
        # The reader now holds its end open, so the snapshot's write lands and
        # nothing ever answers it.
        snap = client_pool_snapshot(directory, [1001, 1002, 1003], timeout_s=0.5)
        release.set()
        reader.join()
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    by_pid = {p.pid: p for p in snap.processes}
    check(
        "a process with no request FIFO is not listed",
        1003 not in by_pid,
        repr(snap),
    )
    check(
        "a probe nobody is reading is reported as not waiting",
        "not waiting for a request" in by_pid[1001].error,
        by_pid[1001].error,
    )
    check(
        "a probe that never answers is reported as not answering",
        "did not answer within 0.5s" in by_pid[1002].error,
        by_pid[1002].error,
    )
    text = snap.describe("timeout")
    check(
        "the sentence says not every process answered",
        "not every process could say" in text,
        text,
    )


async def check_exhausted_pool_is_named(tmp: Path) -> None:
    script = tmp / "exhausted_pool_child.py"
    script.write_text(textwrap.dedent(_EXHAUSTED_CHILD))
    env = dict(os.environ)
    env["HYPER_DB_POOL_ACQUIRE_TIMEOUT_MS"] = str(CHILD_ACQUIRE_TIMEOUT_MS)
    # The child's directory is the one _exec_subprocess makes; an inherited
    # one (this file's own) must not be what it arms in.
    env.pop(POOL_PROBE_ENV, None)
    result = await _exec_subprocess(
        name="exhausted_pool_child",
        cmd=[sys.executable, "-X", "faulthandler", str(script), DB_URL],
        cwd=str(tmp),
        env=env,
        timeout=CHILD_BUDGET_S,
    )
    # The report as filed, so the run transcript shows what a reader gets.
    print(result.error)
    check("the parked child is a TIMEOUT", "TIMEOUT" in result.error, result.error)
    check(
        "the report carries the client-side pool section",
        POOL_MARKER in result.error,
        result.error[-1500:],
    )
    check(
        "it names the one thread waiting for a connection",
        "1 thread(s) were waiting for a pooled connection" in result.error
        and "waiters 1 (max 1)" in result.error,
        result.error[-1500:],
    )
    check(
        "it names every connection in use",
        "size 2, in use 2, available 0, unopened 0" in result.error,
        result.error[-1500:],
    )
    check(
        "it names the connection the main thread owns for life",
        "thread-owned 1" in result.error,
        result.error[-1500:],
    )


async def check_django_pool_is_named(tmp: Path) -> None:
    script = tmp / "exhausted_django_pool_child.py"
    script.write_text(textwrap.dedent(_DJANGO_EXHAUSTED_CHILD))
    env = dict(os.environ)
    env["HYPER_DB_POOL_ACQUIRE_TIMEOUT_MS"] = str(CHILD_ACQUIRE_TIMEOUT_MS)
    env["HYPER_POOL_SIZE"] = str(CHILD_POOL_SIZE)
    env.pop(POOL_PROBE_ENV, None)
    result = await _exec_subprocess(
        name="exhausted_django_pool_child",
        cmd=[sys.executable, "-X", "faulthandler", str(script), DB_URL],
        cwd=str(tmp),
        env=env,
        timeout=CHILD_BUDGET_S,
    )
    print(result.error)
    check(
        "the parked Django child is a TIMEOUT", "TIMEOUT" in result.error, result.error
    )
    check(
        "its report carries the client-side pool section",
        POOL_MARKER in result.error,
        result.error[-1500:],
    )
    check(
        "the pool is named as a Django connection's",
        f"1 {SOURCE_DJANGO})" in result.error,
        result.error[-1500:],
    )
    check(
        "it names the one thread waiting on the Django connection's pool",
        "1 thread(s) were waiting for a pooled connection" in result.error
        and "size 2, in use 2, available 0, unopened 0, waiters 1 (max 1)"
        in result.error,
        result.error[-1500:],
    )


def check_setup_stall_carries_pools(tmp: Path) -> None:
    """A ``hyper setup`` attempt stopped at its no-progress bound while a
    thread waits on its exhausted pool: the stall report names the wait."""
    script = tmp / "stalled_setup_child.py"
    script.write_text(textwrap.dedent(_EXHAUSTED_CHILD))
    env = dict(os.environ)
    env["HYPER_DB_POOL_ACQUIRE_TIMEOUT_MS"] = str(CHILD_ACQUIRE_TIMEOUT_MS)
    # No runner directory to inherit: the attempt makes its own.
    env.pop(POOL_PROBE_ENV, None)
    run = _run_once(
        [sys.executable, str(script), DB_URL],
        stall_s=SETUP_STALL_S,
        env=env,
        cwd=PROJECT_ROOT,
    )
    check("the parked attempt is stopped as stalled", run.stalled)
    failure = SetupFailure(
        app="stalled_setup_child",
        seed=None,
        kind=SetupFailureKind.STALLED,
        attempts=(
            SetupAttempt(
                index=1,
                elapsed_s=run.elapsed_s,
                stall_s=SETUP_STALL_S,
                returncode=None,
                stalled=True,
                stack=run.stack,
                innermost=run.innermost,
                pools=run.pools,
                db_snapshot=run.db_snapshot,
            ),
        ),
        load_average=(1.0, 1.0, 1.0),
        output_tail="",
    )
    text = failure.describe()
    print(text)
    check(
        "the stall report carries the client-side pool section",
        POOL_MARKER in text,
        text[-1500:],
    )
    check(
        "it names the one thread waiting for a connection",
        "1 thread(s) were waiting for a pooled connection" in text
        and f"1 {SOURCE_DATABASE})" in text
        and "size 2, in use 2, available 0, unopened 0, waiters 1 (max 1)" in text,
        text[-1500:],
    )
    check(
        "the pool section comes before what the server showed",
        text.find(POOL_MARKER) < text.find("At the kill the database"),
        text[-1500:],
    )


def main() -> bool:
    check_describe_shapes()
    tmp = Path(__file__).resolve().parent.parent / "logs" / "hang_report_pool_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        check_unanswered_probes()
        asyncio.run(check_exhausted_pool_is_named(tmp))
        asyncio.run(check_django_pool_is_named(tmp))
        check_setup_stall_carries_pools(tmp)
    finally:
        # A tree: the runner files the timed-out child's output under its
        # working directory, which is this one.
        shutil.rmtree(tmp, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
