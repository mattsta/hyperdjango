"""A timed-out file is reported with what the database was doing.

# hyper-test: db_isolated
# hyper-test-databases: probe

Run: uv run hyper-test runner_lock_snapshot

What was wrong
--------------
A file that hung in a ``CREATE TABLE`` or a startup query was reported as
TIMEOUT with its Python stack: that names the statement that stalled and
nothing about what held it. The snapshot added for that listed lock waiters
and statements ``active`` for over 20 s — and only in backends whose database
name was a run database. A client blocked opening a pool waits on a backend
that is still STARTING: it has no database name yet (pg_stat_activity shows
NULL until its start-up finishes), and its state is neither a lock wait on a
named database nor ``active``. A session that took a lock and went quiet is
``idle in transaction``, also not ``active``. Both were invisible, so a file
killed inside ``Database.connect`` was reported with a snapshot that said
nothing — which read as "the database was fine".

What this proves
----------------
* With one backend holding an ACCESS EXCLUSIVE lock and another waiting on it
  in this run's database, the snapshot lists the waiter with its lock wait and
  the holder's pid as its blocker, and the holder with its statement.
* A connection held in start-up — its database is being renamed in an open
  transaction, so the new backend blocks on the database lock before it has a
  database name — is listed as a ``starting`` client backend with its lock
  wait and the renaming session as its blocker.
* A session ``idle in transaction`` past the threshold is listed with its
  state and backend type.
* The stopped process's own connection is listed and marked ``*`` whatever
  its state, and when it is idle the report says the server had answered it.
  Before, a file stopped inside a native ``execute`` whose own statement was
  idle, or had been active for 19 s, got the same empty snapshot and the same
  sentence — "not waiting on the server" — and the two cannot be told apart
  without its own rows.
* A probe psql could not run against the server is reported as "could not be
  asked" with psql's reason. Before, it returned the same empty string as a
  quiet server and was reported as "no lock waits".
* On a busy server the rows a check builds are still listed. The listing
  stopped at 20 rows, the stopped process's own first and then the OLDEST —
  so inside a full run, with eight DROP DATABASE statements waiting on a
  checkpoint for over a minute and their queued waiters older than
  anything a check built, the starting backend, the session it waited on and
  the idle-in-transaction session were cut off while the report's first
  sentence still said qualifying backends existed. Every check here runs with
  24 older lock waiters queued, and a listing cut at its bound says how many
  qualifying backends it did not list.

(The snapshot reads every run database, so each check finds its own backends
by statement or pid rather than expecting the snapshot to hold nothing else.)

Peak RSS: 386 MB for the file's process tree (measured, run JSON) — the file
plus the 25 busy psql sessions and each check's own.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field

from hyperdjango.test_runner import _lock_snapshot
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.hangreport import SNAPSHOT_ROWS, database_snapshot
from hyperdjango.testkit.isolation import database_name

DB_URL = isolated_database_url()
PROBE_URL = isolated_database_url(alias="probe")

#: How long the holder keeps its lock: long enough for the waiter to queue
#: behind it and the snapshot to be taken, short enough to end the file.
HOLD_SECONDS = 6

#: The longest any psql session in this file may run. Each is a few seconds
#: of work (the longest holds a lock for HOLD_SECONDS); past this one is
#: killed and the file fails instead of waiting on it.
SESSION_TIMEOUT_S = HOLD_SECONDS + 30

#: Lock waiters queued before the checks run: more than the 20 rows the
#: listing used to stop at, and all older than anything a check builds.
BUSY_WAITERS = 24

BUSY_MARKER = "busy_probe_waiter"


def _psql(sql: str, url: str = DB_URL) -> list[str]:
    return ["psql", "--no-psqlrc", "-XAtq", "-d", url, "-c", sql]


def _finish(proc: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
    """Wait for a psql session, bounded: kill it and fail past the limit."""
    try:
        proc.wait(timeout=SESSION_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise


def _rows(snapshot: str) -> list[str]:
    return [ln for ln in snapshot.splitlines() if "│" in ln][1:]


def _pid_of(row: str) -> str:
    # `own | pid | ...`
    return row.split("│", 1)[1].split("|", 2)[1].strip()


def _check_lock_waiter() -> None:
    subprocess.run(_psql("create table lock_probe (x int)"), check=True)
    holder = subprocess.Popen(
        _psql(
            "begin; lock table lock_probe in access exclusive mode; "
            f"select pg_sleep({HOLD_SECONDS}); commit;"
        )
    )
    time.sleep(1.0)
    waiter = subprocess.Popen(_psql("select * from lock_probe"))
    time.sleep(1.5)
    snapshot = _lock_snapshot().describe("timeout")
    _finish(holder)
    _finish(waiter)

    rows = _rows(snapshot)
    waiting = [
        r for r in rows if "Lock:relation" in r and "select * from lock_probe" in r
    ]
    holding = [r for r in rows if "lock table lock_probe" in r]
    check("the waiter is listed with its lock wait", len(waiting) == 1, snapshot)
    check("the holder is listed with its statement", len(holding) == 1, snapshot)
    if waiting and holding:
        check(
            "the waiter names the holder as its blocker",
            f"{{{_pid_of(holding[0])}}}" in waiting[0],
            snapshot,
        )


def _check_starting_backend() -> None:
    probe = database_name(PROBE_URL)
    renamer = subprocess.Popen(
        _psql(
            f'begin; alter database "{probe}" rename to "{probe}_held"; '
            f"select pg_sleep({HOLD_SECONDS}); rollback;",
            url="postgres",
        )
    )
    time.sleep(1.0)
    connecting = subprocess.Popen(_psql("select 'connected'", url=PROBE_URL))
    time.sleep(1.5)
    snapshot = _lock_snapshot().describe("timeout")
    _finish(renamer)
    _finish(connecting)

    rows = _rows(snapshot)
    starting = [r for r in rows if "| starting |" in r and "Lock:object" in r]
    renaming = [r for r in rows if f"rename to {probe}_held" in r.replace('"', "")]
    check(
        "a connection still starting up is listed, with its lock wait",
        len(starting) >= 1,
        snapshot or "(empty snapshot)",
    )
    check(
        "it is listed as a client backend with no database name yet",
        any("client backend" in r and "<none yet>" in r for r in starting),
        snapshot,
    )
    check("the session it waits on is listed", len(renaming) == 1, snapshot)
    if starting and renaming:
        check(
            "the starting backend names that session as its blocker",
            any(f"{{{_pid_of(renaming[0])}}}" in r for r in starting),
            snapshot,
        )
    check(
        "the held connection completed once the rename rolled back",
        connecting.returncode == 0,
    )


def _check_idle_in_transaction() -> None:
    marker = "idle_in_tx_probe"
    # test-database-call: two sessions at once are the subject (a transaction left
    # open while the snapshot is taken); every wait on it is bounded by _finish.
    quiet = subprocess.Popen(
        ["psql", "--no-psqlrc", "-XAtq", "-d", DB_URL],
        stdin=subprocess.PIPE,
        text=True,
    )
    assert quiet.stdin is not None
    quiet.stdin.write(f"begin; select '{marker}';\n")
    quiet.stdin.flush()
    time.sleep(2.5)
    snapshot = database_snapshot(stalled_s=1).describe("timeout")
    quiet.stdin.write("rollback;\n")
    quiet.stdin.close()
    _finish(quiet)

    rows = [r for r in _rows(snapshot) if marker in r]
    check(
        "a session idle in transaction past the threshold is listed",
        len(rows) == 1 and "idle in transaction" in rows[0],
        snapshot or "(empty snapshot)",
    )
    check(
        "with its backend type",
        bool(rows) and "client backend" in rows[0],
        snapshot,
    )


def _check_own_idle_connection() -> None:
    marker = "own_idle_probe"
    # test-database-call: the stopped process is the subject — a client that
    # ran one statement and sits on its answered connection; bounded by _finish.
    stopped = subprocess.Popen(
        ["psql", "--no-psqlrc", "-XAtq", "-d", DB_URL],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
    )
    assert stopped.stdin is not None
    stopped.stdin.write(f"select '{marker}';\n")
    stopped.stdin.flush()
    time.sleep(1.5)
    snap = _lock_snapshot([stopped.pid])
    stopped.stdin.close()
    _finish(stopped)

    own = [r for r in snap.rows if r.startswith("*") and marker in r]
    check(
        "the stopped process's idle connection is listed and marked own",
        len(own) == 1 and "| idle |" in own[0],
        snap.block() or f"(no rows; ports {snap.own})",
    )
    text = snap.describe("timeout")
    check(
        "and the report says the server had answered it",
        "Every connection of the stopped process was idle" in text,
        text,
    )


def _check_probe_that_cannot_ask() -> None:
    snap = database_snapshot(database="hd_no_such_database_for_the_probe")
    text = snap.describe("kill")
    check(
        "a probe the server refused is reported as not asked, with the reason",
        bool(snap.probe_error)
        and "could not be asked" in text
        and "psql exited" in text
        and "no lock waits" not in text,
        text,
    )


@dataclass(slots=True)
class BusyServer:
    """Older qualifying backends than any check builds: one session holding an
    ACCESS EXCLUSIVE lock and ``BUSY_WAITERS`` queued behind it — the shape a
    busy shared server showed (DROP DATABASE statements and their waiters)."""

    holder: subprocess.Popen[str]
    waiters: list[subprocess.Popen[bytes]] = field(default_factory=list)

    def release(self) -> None:
        assert self.holder.stdin is not None
        self.holder.stdin.write("rollback;\n")
        self.holder.stdin.close()
        _finish(self.holder)
        for waiter in self.waiters:
            _finish(waiter)


def _queued_busy_waiters() -> int:
    out = subprocess.run(
        _psql(
            "select count(*) from pg_stat_activity where wait_event_type = 'Lock'"
            f" and query like '%{BUSY_MARKER}%'"
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    return int(out.stdout.strip())


def _holder_has_lock() -> bool:
    """Whether an ACCESS EXCLUSIVE lock on this file's busy_probe is granted."""
    out = subprocess.run(
        _psql(
            "select count(*) from pg_locks where relation = to_regclass('busy_probe')"
            " and database = (select oid from pg_database"
            " where datname = current_database())"
            " and mode = 'AccessExclusiveLock' and granted"
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=SESSION_TIMEOUT_S,
    )
    return out.stdout.strip() not in ("", "0")


def _busy_server() -> BusyServer:
    subprocess.run(_psql("create table busy_probe (x int)"), check=True)
    # test-database-call: a session held open under a lock is the subject;
    # released and bounded by BusyServer.release.
    holder = subprocess.Popen(
        ["psql", "--no-psqlrc", "-XAtq", "-d", DB_URL],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
    )
    assert holder.stdin is not None
    holder.stdin.write("begin; lock table busy_probe in access exclusive mode;\n")
    holder.stdin.flush()
    busy = BusyServer(holder=holder)
    # The waiters queue only behind a lock that is already HELD: one whose
    # select runs before the holder's LOCK is granted reads the empty table,
    # exits, and never queues. Writing the statement to psql's stdin says
    # nothing about when the server grants it, so wait for the grant.
    deadline = time.monotonic() + SESSION_TIMEOUT_S
    while not _holder_has_lock():
        if time.monotonic() > deadline:
            busy.release()
            raise TimeoutError("the holder never took its lock")
        time.sleep(0.05)
    for _ in range(BUSY_WAITERS):
        busy.waiters.append(
            subprocess.Popen(
                _psql(f"select '{BUSY_MARKER}' from busy_probe"),
                stdout=subprocess.DEVNULL,
            )
        )
    # Queued before any check starts, so every one is older than its rows.
    deadline = time.monotonic() + SESSION_TIMEOUT_S
    while _queued_busy_waiters() < BUSY_WAITERS:
        if time.monotonic() > deadline:
            busy.release()
            raise TimeoutError(f"{BUSY_WAITERS} busy waiters never queued")
        time.sleep(0.1)
    return busy


def _check_cut_listing_says_so() -> None:
    snap = database_snapshot(max_rows=5)
    text = snap.describe("timeout")
    check(
        "a listing cut at its bound lists that many rows and counts the rest",
        len(snap.rows) == 5 and snap.qualifying > BUSY_WAITERS,
        text,
    )
    check(
        "and the report says how many qualifying backends it did not list",
        f"{snap.qualifying - 5} more qualifying backends are not listed" in text,
        text,
    )


def main() -> bool:
    busy = _busy_server()
    try:
        snap = database_snapshot()
        check(
            "the server is busier than the listing's old 20-row bound",
            snap.qualifying > 20
            and len(snap.rows) == min(snap.qualifying, SNAPSHOT_ROWS),
            snap.describe("timeout"),
        )
        _check_lock_waiter()
        _check_starting_backend()
        _check_idle_in_transaction()
        _check_own_idle_connection()
        _check_cut_listing_says_so()
    finally:
        busy.release()
    _check_probe_that_cannot_ask()
    return finish()


if __name__ == "__main__":
    run_main(main)
