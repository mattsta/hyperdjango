"""Test runs lease their databases; ending a run drops none.

Run: uv run hyper-test runner_database_slots

What was wrong: every run created its databases (``hd_run_<pid>`` for the
per-file schemas, one more per file that needs a whole database) and dropped
them all when it ended. Every ``DROP DATABASE`` makes PostgreSQL take an
immediate checkpoint, flushing every dirty buffer of the whole server, and a
drop issued while another is in flight waits for its own. Several targeted runs
share one host — the orchestrator and agents in worktrees — and when their
teardowns coincided the checkpoints stacked: a lock snapshot caught eight drops
from other runs 65-71 s in ``IPC:CheckpointStart``/``CheckpointDone``, eleven
more queued behind them on the database lock, and every file on the server
stalled on the I/O. ``scripts/bench_drop_database_checkpoint.py`` measured it
on this server: concurrent drops each forced a checkpoint and waited up to two
minutes behind other runs' drops, while resetting the same databases by
dropping their schemas forced none.

The fix (``testkit.dbslots``): a run LEASES slots from a host-wide pool — an
exclusive ``flock`` on a lease file is the lease, so the kernel releases a dead
run's slots — resets each by dropping its schemas before use and when it lets
go, and never drops one. The outermost run drops only what tests released for
themselves, and only while no other run holds the host lock.

What this file proves, on a private pool (``HYPER_TEST_SLOTS_DIR`` pointed at
this process's scratch, so its slots are nobody else's):

* the lease logic: lowest free index first, a held slot is never handed out
  twice, a released one is handed out again, and a slot held by a process
  that was SIGKILLed is free at once with no cleanup step;
* the reset: a slot a tenant filled with schemas, a table, a function and a
  type in ``public``, a large object and a database-level setting — and left
  a connection open to — comes back with nothing in it, the connection
  terminated, and residue zero;
* the runner, end to end: three runners started at once over the same two
  stub files (one living in a schema of the run database, one needing a whole
  database) all pass, lease disjoint slots, and report zero databases dropped;
  ``pg_stat_activity`` sampled every 100 ms while they ran shows no
  ``DROP DATABASE`` of any of them; every slot still exists afterwards and is
  empty; a second run reuses slots of the pool (``created == 0``) and its
  whole-database file, which creates the same table name the previous tenant
  did, passes — the slot really was reset;
* when the pool's lease directory is gone, its slots are recognised as orphans
  (what ``--prune-dbs`` and the quiet-host reap reclaim), and not before.

Peak RSS from the run JSON: 480 MB — the file and up to three nested runners,
two trivial files each.
"""

# hyper-test: unit
# hyper-test-timeout: 600
# hyper-test-concurrency: low

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    TEST_DB_NAME_RE,
    check,
    finish,
    run_main,
    scratch_dir,
    stub_scripts_dir,
)
from hyperdjango.testkit.dbslots import (
    SLOT_DB_NAME_RE,
    SLOTS_DIR_ENV,
    SlotPool,
    SlotState,
    existing_slot_databases,
    host_tag,
    orphan_slot_databases,
    prepare_slot,
    reset_slot,
    residue,
)

_PROJECT = Path(__file__).resolve().parent.parent

#: Re-running THIS file with this variable set makes it the lease-holding child
#: of the dead-holder check: it leases the slot named, reports, and waits.
_CHILD_ENV = "HYPER_SLOT_LEASE_CHILD"

#: The private pool every check here uses: this process's scratch.
_WORK = scratch_dir("runner_database_slots")
_ROOT = _WORK / "slots"
_STUBS = stub_scripts_dir("runner_database_slots")

_RUNNERS = 3
_PSQL_TIMEOUT_S = 60
_NESTED_TIMEOUT_S = 300

_HASH = "# hyper-"
_KIND = f"{_HASH}test: db_isolated"
_ISOLATION = f"{_HASH}test-isolation: database"
_PATH_RE = re.compile(r"→ Run summary: (\S+)")

#: A stub that lives in its own schema of the run database.
_SCHEMA_STUB = '''"""Creates a table in its own schema of the run database.

{kind}
"""

import asyncio

from hyperdjango.database import Database
from hyperdjango.testkit import isolated_database_url


async def main() -> None:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        await db.execute("CREATE TABLE zz_slot_rows (v int)")
        await db.execute("INSERT INTO zz_slot_rows (v) VALUES (1)")
        n = await db.query_val("SELECT count(*) FROM zz_slot_rows")
    finally:
        await db.disconnect()
    print("1/1 passed, 0 failed" if n == 1 else "0/1 passed, 1 failed")


asyncio.run(main())
'''

#: A stub that needs a whole database, and proves the slot it was handed is
#: empty: the previous tenant created the same table in ``public``.
_WHOLE_STUB = '''"""Creates a table in public of a whole database it was handed.

{kind}
{isolation}
"""

import asyncio

from hyperdjango.database import Database
from hyperdjango.testkit import isolated_database_url


async def main() -> None:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        before = await db.query_val(
            "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace"
        )
        await db.execute("CREATE TABLE public.zz_slot_whole (v int)")
    finally:
        await db.disconnect()
    print("1/1 passed, 0 failed" if before == 0 else f"0/1 passed, 1 failed ({{before}})")


asyncio.run(main())
'''


def _psql(database: str, sql: str) -> str:
    done = subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-d", database],
        input=sql,
        capture_output=True,
        text=True,
        timeout=_PSQL_TIMEOUT_S,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else f"ERROR {done.stderr}"


# ── Lease logic ───────────────────────────────────────────────────────────


def _child_main() -> int:
    """Lease the slot the parent names, say so, and wait to be killed.

    The pool is the parent's, from ``HYPER_TEST_SLOTS_DIR``: this process's own
    scratch directory carries its own pid.
    """
    pool = SlotPool.for_host()
    index = int(os.environ[_CHILD_ENV])
    lease = pool.try_lease(index)
    print("leased" if lease is not None else "refused", flush=True)
    time.sleep(600)
    return 0


def _check_lease_logic() -> None:
    pool = SlotPool(_ROOT)
    first = pool.lease(2)
    check(
        "the lowest free indices are leased first",
        [lease.index for lease in first] == [0, 1],
        str(first),
    )
    other = SlotPool(_ROOT)
    check("both pools name the same databases", other.tag == pool.tag, other.tag)
    third = other.lease(1)
    check(
        "a held slot is never handed out again",
        [lease.index for lease in third] == [2],
        str(third),
    )
    first[0].release()
    again = other.lease(1)
    check(
        "a released slot is the next one handed out",
        [lease.index for lease in again] == [0],
        str(again),
    )
    holders = {h.index: h for h in pool.holders()}
    check(
        "holders() reports each slot and whether it is held, with its pid",
        holders[0].leased
        and holders[1].leased
        and holders[2].leased
        and f"pid={os.getpid()}" in holders[0].note,
        str(holders),
    )
    for lease in [*first, *third, *again]:
        lease.release()
    check(
        "after release nothing is held",
        not any(h.leased for h in pool.holders()),
        str(pool.holders()),
    )
    check(
        "a slot name is a slot, outside the pruned pattern",
        SLOT_DB_NAME_RE.match(first[1].name) is not None
        and TEST_DB_NAME_RE.match(first[1].name) is None,
        first[1].name,
    )
    check(
        "another lease directory is another pool",
        host_tag(_ROOT / "elsewhere") != pool.tag,
    )


def _check_dead_holder_is_reclaimed() -> None:
    index = 7
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve())],
        stdout=subprocess.PIPE,
        text=True,
        # env-boundary: the child's role and the private pool it leases from.
        env={**os.environ, _CHILD_ENV: str(index), SLOTS_DIR_ENV: str(_ROOT)},
    )
    try:
        assert child.stdout is not None
        said = child.stdout.readline().strip()
        check("the child leased the slot", said == "leased", said)
        pool = SlotPool(_ROOT)
        check(
            "while it lives nobody else gets that slot",
            pool.try_lease(index) is None,
        )
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=30)
    taken = SlotPool(_ROOT).try_lease(index)
    check(
        "the moment the holder is SIGKILLed the slot is free, with no cleanup",
        taken is not None,
    )
    if taken is not None:
        taken.release()


# ── The reset ─────────────────────────────────────────────────────────────


def _check_reset_empties_a_slot() -> None:
    pool = SlotPool(_ROOT)
    lease = pool.lease(1)[0]
    held: subprocess.Popen[str] | None = None
    try:
        exists = lease.name in existing_slot_databases(pool.tag)
        made = prepare_slot(pool, lease.name, exists)
        if not check(
            "a new slot is created, an old one reset",
            made.state in (SlotState.CREATED, SlotState.REUSED),
            str(made),
        ):
            return
        out = _psql(
            lease.name,
            "CREATE SCHEMA tenant_a; CREATE TABLE tenant_a.t (v int);"
            "CREATE SCHEMA tenant_b;"
            "CREATE TABLE public.left_behind (v int);"
            "CREATE FUNCTION public.f() RETURNS int LANGUAGE sql AS 'SELECT 1';"
            "CREATE TYPE public.mood AS ENUM ('ok');"
            "SELECT lo_create(0) > 0;"
            f"ALTER DATABASE \"{lease.name}\" SET work_mem = '8MB';",
        )
        check("the tenant filled the slot", "ERROR" not in out, out)
        check("residue counts what the tenant left", residue(lease.name) > 0)
        # A connection the tenant left open, as a server a run abandoned would.
        # test-database-call: the open connection is the subject — the reset
        # must terminate it; it is bounded by the wait below and killed in the
        # finally.
        held = subprocess.Popen(
            ["psql", "-X", "-At", "-d", lease.name, "-c", "SELECT pg_sleep(600)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _connections(lease.name) < 1:
            time.sleep(0.1)
        check("the leftover connection is open", _connections(lease.name) >= 1)

        report = reset_slot(lease.name)
        check(
            "the reset leaves nothing behind",
            report.state is SlotState.REUSED and residue(lease.name) == 0,
            str(report),
        )
        check(
            "and terminated the leftover connection",
            held.wait(timeout=30) != 0,
            "psql still running",
        )
        check(
            "public exists again, empty, as in a fresh database",
            _psql(lease.name, "SELECT to_regnamespace('public') IS NOT NULL") == "t",
        )
    finally:
        if held is not None and held.poll() is None:
            held.kill()
            held.wait(timeout=30)
        lease.release()


def _connections(name: str) -> int:
    raw = _psql(
        "postgres",
        f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{name}'",
    )
    return int(raw) if raw.isdigit() else -1


# ── The runner, end to end ────────────────────────────────────────────────


@dataclass(slots=True)
class DropWatch:
    """Samples pg_stat_activity while nested runs are going."""

    tag: str
    stop: threading.Event = field(default_factory=threading.Event)
    ours: list[str] = field(default_factory=list)
    others_on_checkpoint: int = 0
    samples: int = 0
    thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self.stop.is_set():
            out = _psql(
                "postgres",
                "SELECT coalesce(wait_event, '') || '|' || query "
                "FROM pg_stat_activity WHERE query ILIKE 'DROP DATABASE%' "
                "AND pid <> pg_backend_pid()",
            )
            self.samples += 1
            for line in out.splitlines():
                wait, _, query = line.partition("|")
                if f"hd_slot_{self.tag}_" in query:
                    self.ours.append(query)
                elif wait in ("CheckpointStart", "CheckpointDone"):
                    self.others_on_checkpoint += 1
            time.sleep(0.1)

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def finish(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=30)


@dataclass(frozen=True, slots=True)
class NestedRun:
    returncode: int
    summary: dict[str, dict[str, dict[str, int | float | list[str]]]] | None
    output: str
    summary_path: str

    def databases(self) -> dict[str, int | float | list[str]]:
        return self.summary["run"]["databases"] if self.summary else {}


def _start_nested() -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "hyperdjango.test_runner", "zz_slot", "--scripts-only"],
        cwd=_PROJECT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # env-boundary: the nested run discovers the stubs in their private
        # root and leases from the private pool.
        env={**os.environ, SCRIPTS_DIR_ENV: str(_STUBS), SLOTS_DIR_ENV: str(_ROOT)},
    )


def _finish_nested(proc: subprocess.Popen[str]) -> NestedRun:
    try:
        out, _ = proc.communicate(timeout=_NESTED_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=30)
    found = _PATH_RE.search(out)
    summary = None
    path = found.group(1) if found is not None else ""
    if path and Path(path).is_file():
        summary = json.loads(Path(path).read_text())
    return NestedRun(proc.returncode, summary, out, path)


def _write_stubs() -> None:
    _STUBS.mkdir(parents=True, exist_ok=True)
    (_STUBS / "test_zz_slot_schema.py").write_text(_SCHEMA_STUB.format(kind=_KIND))
    (_STUBS / "test_zz_slot_whole.py").write_text(
        _WHOLE_STUB.format(kind=_KIND, isolation=_ISOLATION)
    )


def _check_runner_end_to_end() -> None:
    _write_stubs()
    pool = SlotPool(_ROOT)
    watch = DropWatch(pool.tag)
    watch.start()
    try:
        procs = [_start_nested() for _ in range(_RUNNERS)]
        runs = [_finish_nested(p) for p in procs]
    finally:
        watch.finish()

    for i, run in enumerate(runs):
        dbs = run.databases()
        if not check(
            f"concurrent run {i} passed and wrote a summary",
            run.returncode == 0 and run.summary is not None,
            run.output[-800:],
        ):
            continue
        check(
            f"concurrent run {i} leased two slots and dropped nothing",
            dbs["requested"] == 2
            and dbs["failed"] == 0
            and dbs["dropped"] == 0
            and dbs["reset_at_release"] == 2,
            str(dbs),
        )
    paths = [run.summary_path for run in runs]
    check(
        "runs started together with the same arguments keep separate summaries",
        all(paths) and len(set(paths)) == len(paths),
        str(paths),
    )
    leased = [name for run in runs for name in run.databases().get("slots", [])]
    check(
        "the concurrent runs leased disjoint slots",
        len(leased) == 2 * _RUNNERS and len(set(leased)) == len(leased),
        str(leased),
    )
    check(
        "no DROP DATABASE of any slot was seen while they ran",
        watch.samples > 0 and not watch.ours,
        f"{watch.samples} samples; ours: {watch.ours[:3]}",
    )
    print(
        f"  (other runs' drops seen waiting on a checkpoint meanwhile: "
        f"{watch.others_on_checkpoint} sample(s))"
    )
    present = existing_slot_databases(pool.tag)
    check(
        "every slot still exists after the runs ended",
        set(leased) <= present,
        f"missing: {sorted(set(leased) - present)}",
    )
    dirty = {name: residue(name) for name in leased}
    check(
        "and each was reset when its run let it go",
        all(v == 0 for v in dirty.values()),
        str(dirty),
    )

    second = _finish_nested(_start_nested())
    dbs = second.databases()
    check(
        "a second run passes — its whole-database file found the slot empty",
        second.returncode == 0,
        second.output[-800:],
    )
    check(
        "and reused the pool: nothing created, nothing dropped",
        dbs.get("created") == 0 and dbs.get("reused") == 2 and dbs.get("dropped") == 0,
        str(dbs),
    )
    check(
        "its slots are slots the first runs used",
        set(dbs.get("slots", [])) <= set(leased),
        str(dbs.get("slots")),
    )


def _check_orphan_pool() -> None:
    pool = SlotPool(_ROOT)
    ours = existing_slot_databases(pool.tag)
    orphans_while_live = {o.name for o in orphan_slot_databases()}
    check(
        "a live pool's slots are not orphans",
        not (ours & orphans_while_live),
        str(sorted(ours & orphans_while_live)),
    )
    shutil.rmtree(_ROOT, ignore_errors=True)
    orphans = {o.name for o in orphan_slot_databases()}
    check(
        "once the pool's lease directory is gone, every slot of it is an orphan",
        ours and ours <= orphans,
        f"slots {sorted(ours)} orphans {sorted(orphans)}",
    )


def main() -> bool:
    shutil.rmtree(_WORK, ignore_errors=True)
    _ROOT.mkdir(parents=True, exist_ok=True)
    try:
        _check_lease_logic()
        _check_dead_holder_is_reclaimed()
        _check_reset_empties_a_slot()
        _check_runner_end_to_end()
        _check_orphan_pool()
    finally:
        # The pool's databases stay on the server as orphans of a vanished
        # pool; the outermost run reclaims them when it ends alone on the host
        # (a drop here, mid-run, is exactly what this change removes).
        shutil.rmtree(_WORK, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    # env-boundary: the dead-holder check re-runs this file as the lease holder.
    if os.environ.get(_CHILD_ENV):
        raise SystemExit(_child_main())
    run_main(main)
