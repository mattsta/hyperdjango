"""
Stopping the runner stops every process a test started, however it was started.

Run: uv run hyper-test runner_stops_every_process

What was wrong: the runner starts each file in a session of its own and, when
it stops one, signals that file's process GROUP. Every launcher the harness
has for servers — ``AppRunner``, ``hyper setup``, a nested runner's own files —
starts its child in ANOTHER new session, which takes it out of that group. So
the servers a file started were never reached by any of the runner's stop
paths, and there were four of them, each with its own hole:

* SIGTERM had no handler. The runner died on the spot, ran no ``finally`` and
  no ``atexit``, and left every running file and every server under init.
* Ctrl-C (and the SIGTERM case once handled) cancelled each file's coroutine,
  whose ``finally`` killed the FILE ALONE — the servers under it were handed
  to init at that moment, before the group kill in ``_kill_all_children`` ran,
  and that could not reach them anyway.
* The runner's own timeout aborted the file alone (for its stack dump) and
  never signalled anything else.
* A file killed for memory had its group killed, while the sampler that
  condemned it had measured its whole subtree BY PARENTAGE — a server in a
  session of its own counted toward the breach and survived the kill.

It was seen as the orgs overhead bench's three servers and the pool-discipline
file's server alive with ppid 1 after a run was stopped, the last one still
connected to the run's database, so ``--prune-dbs`` kept the database because
it was in use.

The fix, in one place (``procsignal.kill_owned_tree``): read the tree
under the file by parentage while the file is still an unreaped child of the
runner — every process in it is the runner's by construction at that instant —
then signal the file's group by the owned-group rule and SIGKILL every
descendant that still carries the pid AND start time it was found with (so a
pid the kernel reused is never touched). Every stop path goes through it: the
cancellation ``finally``, ``_kill_all_children``, the memory kill, and the
timeout path (which reads the tree before the abort and kills it after the
dump). SIGTERM is now a handler that cancels the run exactly as Ctrl-C does.

What this proves, by driving a real nested runner over a stub file that starts
two database-connected servers in sessions of their own — one directly with
``AppRunner``, one through a helper process it started (the bench's shape) —
and then stopping it four ways (SIGTERM, SIGINT, the runner's own timeout, the
memory ceiling): the servers really were in other sessions and really were
connected; after the nested runner has exited, no process that was under it
survives (checked by pid and start time against a snapshot taken just before
the stop), no connection to its run database remains, and the database — a
slot of a private pool — is released and was reset on the way out, not
dropped. A signal stop exits with 128 + the signal number.

Peak RSS from the run JSON: 670 MB (release), the nested run included; the memory case
grows its stub to 700 MB inside the nested run.
"""

# hyper-test: unit
# hyper-test-timeout: 600
# hyper-test-concurrency: low
# hyper-test-max-rss-mb: 3072

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.procsignal import (
    DescendantProcess,
    read_process_snapshot,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.dbslots import (
    SLOT_DB_NAME_RE,
    SLOTS_DIR_ENV,
    SlotPool,
    residue,
)
from hyperdjango.testkit.naming import (
    SCRIPTS_DIR_ENV,
    scratch_dir,
    stub_scripts_dir,
)

_PROJECT = Path(__file__).resolve().parent.parent
#: The real scripts directory, put on the stub's ``sys.path`` for its helpers.
#: The stub itself lives in the case's private scratch, never in here.
_SCRIPTS = _PROJECT / "scripts"
_LOGS = _PROJECT / "logs"
_SUBPROC_DIR = _LOGS / "test_runs" / "subprocess"
#: A private slot pool for the nested runs, so the slot each one leased can be
#: inspected afterwards without another run on the host leasing it first.
_SLOTS = scratch_dir("runner_tree_stop_slots")

#: Markers assembled from parts so this file declares none of them itself.
_HASH = "# hyper-"
_KIND = f"{_HASH}test: db_isolated"
_TIMEOUT_MARKER = f"{_HASH}test-timeout:"

#: How long the servers get to come up inside the nested run, and how long a
#: stopped nested runner gets to exit.
_READY_DEADLINE_S = 180.0
_EXIT_DEADLINE_S = 180.0
#: How long PostgreSQL gets to notice the killed servers' sockets closed.
_DISCONNECT_DEADLINE_S = 20.0

#: The file's own ceiling in the timeout case: long enough for two servers to
#: start under load, short enough that the runner, not this file, ends it.
_STUB_TIMEOUT_S = 60

#: The server every stub starts: connected to the file's database from boot
#: (``get_db`` opens the pool, whose minimum connections stay open).
_APP = """
from hyperdjango import HyperApp
from hyperdjango.database import get_db

app = HyperApp(title="RunnerTreeStop")


@app.on_startup
async def _hold_connection() -> None:
    await get_db().query_val("SELECT 1")


app.run(host="127.0.0.1", port={port})
"""


def _stub_source(case: str) -> str:
    """A test file that starts both servers, reports them, then waits.

    Run with ``--helper`` it is the helper process instead: it starts the
    indirect server, writes that server's pid, and sleeps until killed.
    """
    timeout_line = f"{_TIMEOUT_MARKER} {_STUB_TIMEOUT_S}" if case == "timeout" else ""
    return f'''"""Starts servers in sessions of their own, then waits to be stopped.

{_KIND}
{timeout_line}
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, {str(_SCRIPTS)!r})

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

APP = {_APP!r}
# The parent passes its scratch paths through the environment: a path
# written into this file would be a spelled-out scratch location.
HANDOFF = Path(os.environ["TREE_STOP_HANDOFF"])
GO = Path(os.environ["TREE_STOP_GO"])
CASE = {case!r}


def serve(name: str) -> AppRunner:
    port = TEST_PORTS[name]
    runner = AppRunner(app_source=APP.format(port=port), port=port)
    runner.start()
    return runner


if sys.argv[1:] == ["--helper"]:
    indirect = serve("runner_tree_stop_indirect")
    HANDOFF.with_suffix(".helper").write_text(str(indirect.pid))
    time.sleep(3600)
    sys.exit(0)

direct = serve("runner_tree_stop_direct")
helper = subprocess.Popen([sys.executable, __file__, "--helper"])
helper_note = HANDOFF.with_suffix(".helper")
while not helper_note.exists():
    if helper.poll() is not None:
        print("helper exited before its server was up")
        sys.exit(1)
    time.sleep(0.1)
HANDOFF.write_text(
    json.dumps(
        {{
            "direct": direct.pid,
            "helper": helper.pid,
            "indirect": int(helper_note.read_text()),
            "database": os.environ["PGDATABASE"],
        }}
    )
)
while not GO.exists():
    time.sleep(0.1)
if CASE == "memory":
    blocks = []
    for step in range(7):
        block = bytearray(100 * 1024 * 1024)
        for i in range(0, len(block), 4096):
            block[i] = 1
        blocks.append(block)
        time.sleep(0.4)
time.sleep(3600)
'''


@dataclass(frozen=True, slots=True)
class Case:
    """One way of stopping the nested runner."""

    name: str
    #: The signal sent to the nested runner, or 0 when the runner stops the
    #: file itself (its timeout, its memory ceiling).
    signal_number: int
    #: Extra environment for the nested runner.
    env: dict[str, str]


CASES = (
    Case(name="sigterm", signal_number=signal.SIGTERM, env={}),
    Case(name="sigint", signal_number=signal.SIGINT, env={}),
    Case(name="timeout", signal_number=0, env={}),
    Case(name="memory", signal_number=0, env={"HYPER_TEST_MAX_RSS_MB": "512"}),
)


def _psql(database: str, sql: str) -> str:
    """One scalar from the maintenance database, or "" if psql cannot answer."""
    res = subprocess.run(
        ["psql", "--no-psqlrc", "-tAc", sql, "-d", database],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _connections_to(db_name: str) -> int:
    raw = _psql(
        "postgres",
        f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{db_name}'",
    )
    return int(raw) if raw.isdigit() else -1


def _database_exists(db_name: str) -> bool:
    return (
        _psql("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{db_name}'")
        == "1"
    )


def _survivors(found: list[DescendantProcess]) -> list[int]:
    """The pids from ``found`` that are still the same processes."""
    now = read_process_snapshot().started
    return [p.pid for p in found if now.get(p.pid) == p.started]


def _wait_for(path: Path, runner: subprocess.Popen[bytes], deadline_s: float) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if path.exists():
            return True
        if runner.poll() is not None:
            return False
        time.sleep(0.1)
    return False


def _run_case(case: Case) -> None:
    work = scratch_dir(f"runner_tree_stop_{case.name}")
    work.mkdir(parents=True, exist_ok=True)
    handoff = work / "handoff.json"
    go = work / "go"
    stem = f"test_zz_tree_stop_{case.name}"
    stubs = stub_scripts_dir(f"runner_tree_stop_{case.name}")
    stubs.mkdir(parents=True, exist_ok=True)
    stub = stubs / f"{stem}.py"
    stub.write_text(_stub_source(case.name))
    log_path = _LOGS / f"runner_stops_every_process_{case.name}.log"
    # env-boundary: the nested runner inherits this run's environment (host
    # lock, drop ledger, port offset) plus the case's own knobs.
    env = {
        **os.environ,
        **case.env,
        "TREE_STOP_HANDOFF": str(handoff),
        "TREE_STOP_GO": str(go),
        SCRIPTS_DIR_ENV: str(stubs),
        SLOTS_DIR_ENV: str(_SLOTS),
    }
    try:
        with log_path.open("wb") as log:
            runner = subprocess.Popen(
                [sys.executable, "-m", "hyperdjango.test_runner", stem],
                cwd=_PROJECT,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            try:
                _drive(case, runner, handoff, go, log_path)
            finally:
                if runner.poll() is None:
                    runner.kill()
                    runner.wait(timeout=30)
    finally:
        stub.unlink(missing_ok=True)
        stubs.rmdir()
        (_SUBPROC_DIR / f"{stem.removeprefix('test_')}.log").unlink(missing_ok=True)
        for leftover in (handoff, go, handoff.with_suffix(".helper")):
            leftover.unlink(missing_ok=True)
        work.rmdir()


#: How much of the nested runner's transcript a failure carries.
_EVIDENCE_TAIL_BYTES = 6000


def _nested_evidence(runner: subprocess.Popen[bytes], log_path: Path) -> str:
    """How the nested runner ended, and the end of its transcript."""
    code = runner.poll()
    ended = "still running" if code is None else f"exited {code}"
    tail = log_path.read_bytes()[-_EVIDENCE_TAIL_BYTES:].decode(errors="replace")
    return f"nested runner {ended}; {log_path} ends:\n{tail}"


def _drive(
    case: Case,
    runner: subprocess.Popen[bytes],
    handoff: Path,
    go: Path,
    log_path: Path,
) -> None:
    label = case.name
    up = _wait_for(handoff, runner, _READY_DEADLINE_S)
    # The nested transcript lives at a fixed path the next run overwrites, so
    # a failure carries its own evidence into THIS run's record: how the nested
    # runner ended and the tail of what it printed.
    check(
        f"{label}: the stub's servers came up",
        up,
        "" if up else _nested_evidence(runner, log_path),
    )
    if not up:
        return
    pids = json.loads(handoff.read_text())
    db_name = pids["database"]

    # The scenario is the escaping one: both servers are in sessions other
    # than the stub's, and both hold connections to the run's database.
    stub_pid = read_process_snapshot().parent.get(pids["direct"], 0)
    check(
        f"{label}: the direct server runs in a session of its own",
        stub_pid > 0 and os.getsid(pids["direct"]) != os.getsid(stub_pid),
        f"server {pids['direct']} stub {stub_pid}",
    )
    check(
        f"{label}: the indirect server runs in a session of its own",
        os.getsid(pids["indirect"]) != os.getsid(pids["helper"]),
        f"server {pids['indirect']} helper {pids['helper']}",
    )
    held = _connections_to(db_name)
    check(
        f"{label}: the servers are connected to the run database",
        held >= 2,
        f"{held} connection(s) to {db_name}",
    )

    # Everything under the nested runner, read just before the stop.
    under_runner = read_process_snapshot().descendants(runner.pid)
    under_pids = {p.pid for p in under_runner}
    check(
        f"{label}: both servers are under the nested runner",
        pids["direct"] in under_pids and pids["indirect"] in under_pids,
        f"{sorted(under_pids)}",
    )

    go.write_text("go")
    if case.signal_number:
        runner.send_signal(case.signal_number)
    try:
        code = runner.wait(timeout=_EXIT_DEADLINE_S)
    except subprocess.TimeoutExpired:
        check(f"{label}: the nested runner exits", False, f"see {log_path}")
        return
    if case.signal_number:
        check(
            f"{label}: the run exits with 128 + the signal number",
            code == 128 + case.signal_number,
            f"exit {code}",
        )

    survivors = _survivors(under_runner)
    check(
        f"{label}: no process the run started survives it",
        not survivors,
        f"alive: {survivors} (servers {pids['direct']}, {pids['indirect']})",
    )

    deadline = time.monotonic() + _DISCONNECT_DEADLINE_S
    remaining = _connections_to(db_name)
    while remaining > 0 and time.monotonic() < deadline:
        time.sleep(0.2)
        remaining = _connections_to(db_name)
    check(
        f"{label}: nothing is left connected to the run database",
        remaining == 0,
        f"{remaining} connection(s) to {db_name}",
    )
    # The run database is a slot of this file's private pool: released means
    # its lease is free and it was reset on the way out, never dropped.
    slot = SLOT_DB_NAME_RE.match(db_name)
    lease = SlotPool(_SLOTS).try_lease(int(slot.group(2))) if slot else None
    try:
        check(
            f"{label}: the run database's slot is released",
            lease is not None,
            f"{db_name} is still leased",
        )
        check(
            f"{label}: and was reset, not dropped",
            _database_exists(db_name) and residue(db_name) == 0,
            f"{db_name}: residue {residue(db_name)}",
        )
    finally:
        if lease is not None:
            lease.release()


def main() -> bool:
    try:
        for case in CASES:
            _run_case(case)
    finally:
        # The private pool's slot stays on the server as an orphan of a
        # vanished pool, reclaimed by the outermost run when it ends alone.
        shutil.rmtree(_SLOTS, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
