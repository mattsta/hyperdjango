# hyper-test: unit
"""The host's lanes are one pool, whoever opens it, and die with their holder.

What was wrong
--------------
Every runner sized its lanes for itself and held a file for the one-minute
load average at most sixty seconds, then started it anyway. With the
orchestrator's targeted run and two agents' runs and builds going at once,
three runners filled three sets of lanes, the load reached 55–68 on ten
cores, and four DDL-heavy files were killed at their ``hyper setup`` ceilings
— files that pass alone in fifteen seconds. No runner knew what the others
had in flight, and the load average, lagging and shared, could not tell them.

What this proves
----------------
Against a private lane directory, with real processes and real locks:

* several processes competing for a class of width 2 never hold more than
  two of its lanes at once (every holder records the interval it held a lane
  from inside the held section, so the overlap computed is a lower bound on
  the true one), they do reach two, and the waits are charged to the OTHER
  processes by name;
* a holder killed with SIGKILL frees its lane — the kernel drops the lock —
  and the lane file's content names the holder while it is held and is
  ignored once it is not;
* a lane whose descriptor was handed to a test process stays held after the
  runner closes its own copy, until that process ends;
* a runner inside a lane (``HYPER_TEST_HOST_LANE`` set, as the runner sets
  it for every file) and one opted out keep their pools local, and the real
  ``_exec_subprocess`` hands each file its lane in that variable;
* a file that takes the whole host waits for a lane another process holds
  and starts the moment it is freed, naming who it waited on.

Peak RSS: under 100 MB — a handful of short worker processes.

Run: uv run hyper-test runner_host_lanes
"""

# hyper-test-scans: scratch

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time

from hyperdjango import test_runner
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.hostlanes import (
    HELD_ENV,
    LANES_DIR_ENV,
    LanePool,
    LaneStats,
    RunnerIdentity,
    acquire_whole_host,
    lanes_root,
    probe_holder,
    release_whole_host,
)
from hyperdjango.testkit.hostlock import DISABLE_ENV
from hyperdjango.testkit.naming import scratch_dir

_HERE = pathlib.Path(__file__).resolve()
_PROJECT = _HERE.parent.parent

#: Width of the contested class, workers, and rounds per worker.
WIDTH = 2
WORKERS = 3
ROUNDS = 6
HOLD_S = 0.15


def _pool(root: pathlib.Path | None, name: str, width: int, label: str) -> LanePool:
    return LanePool(
        name=name,
        width=width,
        identity=RunnerIdentity(pid=os.getpid(), checkout=label),
        root=root,
        stats=LaneStats(),
        poll_s=0.02,
    )


# ── worker modes (this file run as a subprocess) ────────────────────────────


async def _compete(
    root: pathlib.Path, out: pathlib.Path, label: str, go: pathlib.Path
) -> None:
    pool = _pool(root, "unit", WIDTH, label)
    # A barrier: every worker is up before any contends, so three workers on
    # a two-lane class are certain to collide -- however slowly a loaded host
    # starts the interpreters.
    out.with_suffix(".ready").write_text("ready")
    while not go.exists():
        await asyncio.sleep(0.01)
    intervals: list[list[float]] = []
    for _ in range(ROUNDS):
        hold = await pool.acquire(f"{label}-file")
        began = time.monotonic()
        await asyncio.sleep(HOLD_S)
        intervals.append([began, time.monotonic()])
        pool.release(hold)
    out.write_text(
        json.dumps(
            {
                "intervals": intervals,
                "waited_on": pool.stats.waited_on_others,
                "own": pool.identity.label(),
            }
        )
    )


async def _hold_forever(root: pathlib.Path, name: str, ready: pathlib.Path) -> None:
    pool = _pool(root, name, 1, "holder")
    hold = await pool.acquire("held_file")
    hold.note_child(os.getpid())
    ready.write_text(pool.identity.label())
    await asyncio.sleep(3600)


def _worker(argv: list[str]) -> None:
    mode, root = argv[0], pathlib.Path(argv[1])
    if mode == "--compete":
        asyncio.run(
            _compete(root, pathlib.Path(argv[2]), argv[3], pathlib.Path(argv[4]))
        )
    elif mode == "--hold":
        asyncio.run(_hold_forever(root, argv[2], pathlib.Path(argv[3])))
    elif mode == "--sleep":
        time.sleep(3600)


# ── checks ──────────────────────────────────────────────────────────────────


def _max_overlap(intervals: list[tuple[float, float]]) -> int:
    events = sorted(
        [(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals],
        key=lambda e: (e[0], e[1]),
    )
    live = peak = 0
    for _, delta in events:
        live += delta
        peak = max(peak, live)
    return peak


def _spawn(*args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, str(_HERE), *args])


def _wait_for(path: pathlib.Path, proc: subprocess.Popen[bytes]) -> bool:
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.02)
    return False


def check_competing_processes_never_exceed_the_width(work: pathlib.Path) -> None:
    root = work / "compete"
    root.mkdir()
    outs = [work / f"compete_{i}.json" for i in range(WORKERS)]
    go = work / "compete.go"
    procs = [
        _spawn("--compete", str(root), str(out), f"worker-{i}", str(go))
        for i, out in enumerate(outs)
    ]
    up = all(
        _wait_for(out.with_suffix(".ready"), proc)
        for out, proc in zip(outs, procs, strict=True)
    )
    check("every competing worker came up", up)
    go.write_text("go")
    codes = [p.wait(timeout=120) for p in procs]
    check("every competing worker finished", codes == [0] * WORKERS, str(codes))
    if codes != [0] * WORKERS:
        return
    docs = [json.loads(o.read_text()) for o in outs]
    intervals = [(a, b) for d in docs for a, b in d["intervals"]]
    check(
        "every round of every worker held a lane",
        len(intervals) == WORKERS * ROUNDS,
    )
    peak = _max_overlap(intervals)
    check(
        f"no more than {WIDTH} lanes were ever held at once across processes",
        peak <= WIDTH,
        f"peak {peak}",
    )
    check("the class was used to its width", peak == WIDTH, f"peak {peak}")
    waited = [d for d in docs if d["waited_on"]]
    check(
        "a worker that waited names the other workers it waited on",
        bool(waited)
        and all(
            d["own"] not in d["waited_on"]
            and all(label.startswith("worker-") for label in d["waited_on"])
            for d in waited
        ),
        str([d["waited_on"] for d in docs]),
    )


def check_a_killed_holder_frees_its_lane(work: pathlib.Path) -> None:
    root = work / "killed"
    root.mkdir()
    ready = work / "killed.ready"
    holder = _spawn("--hold", str(root), "db", str(ready))
    try:
        up = _wait_for(ready, holder)
        check("the holder took the lane", up)
        if not up:
            return
        seen = probe_holder(root, "db", 0)
        check(
            "the held lane names its holder and its test process",
            seen is not None
            and seen.runner_pid == holder.pid
            and seen.child_pid == holder.pid
            and seen.file == "held_file",
            str(seen),
        )
        pool = _pool(root, "db", 1, "prober")
        check("a held lane cannot be taken", pool.try_any("x") is None)
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
        check(
            "once the holder is killed the lane reads as free",
            probe_holder(root, "db", 0) is None,
        )
        taken = pool.try_any("x")
        check("and can be taken at once", taken is not None)
        if taken is not None:
            taken.release()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=30)


def check_a_descriptor_handed_to_a_child_keeps_the_lane(work: pathlib.Path) -> None:
    root = work / "inherited"
    root.mkdir()
    pool = _pool(root, "e2e", 1, "runner")
    hold = pool.try_any("file_with_child")
    check("the runner took the lane", hold is not None)
    if hold is None:
        return
    child = subprocess.Popen(
        [sys.executable, str(_HERE), "--sleep", str(root)],
        pass_fds=tuple(hold.fds),
    )
    try:
        hold.release()
        check(
            "after the runner closes its copy the child still holds the lane",
            probe_holder(root, "e2e", 0) is not None,
        )
        child.kill()
        child.wait(timeout=30)
        check(
            "when the child is gone the lane is free",
            probe_holder(root, "e2e", 0) is None,
        )
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)


def _with_env(name: str, value: str | None) -> str | None:
    # env-boundary: the knobs under test are environment variables.
    previous = os.environ.get(name)
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
    return previous


def check_nested_and_opted_out_runs_are_local(work: pathlib.Path) -> None:
    private = work / "private"
    saved = {
        HELD_ENV: _with_env(HELD_ENV, None),
        DISABLE_ENV: _with_env(DISABLE_ENV, None),
        LANES_DIR_ENV: _with_env(LANES_DIR_ENV, str(private)),
    }
    try:
        check("a top-level runner shares the lane directory", lanes_root() == private)
        _with_env(HELD_ENV, "db/3@/some/checkout")
        check("a runner inside a lane keeps its pools local", lanes_root() is None)
        _with_env(HELD_ENV, None)
        _with_env(DISABLE_ENV, "1")
        check("an opted-out runner keeps its pools local", lanes_root() is None)
    finally:
        for name, value in saved.items():
            _with_env(name, value)

    local = _pool(None, "unit", 1, "nested")

    async def _local_round() -> str:
        hold = await local.acquire("f")
        local.release(hold)
        return hold.label

    label = asyncio.run(_local_round())
    check(
        "a local pool hands out a local lane and touches no file",
        label == "unit/local" and not list(private.glob("*.lane")),
        f"{label} {sorted(p.name for p in private.glob('*.lane'))}",
    )


async def _check_exec_hands_the_lane_to_the_file(work: pathlib.Path) -> None:
    root = work / "exec"
    root.mkdir()
    seen = work / "exec_seen.txt"
    script = work / "report_lane.py"
    script.write_text(
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(seen)!r}).write_text(os.environ.get({HELD_ENV!r}, ''))\n"
        'print("1 passed, 0 failed")\n'
    )
    pool = _pool(root, "unit", 1, str(work))
    result = await test_runner._exec_subprocess(
        name="report_lane",
        cmd=[sys.executable, str(script)],
        cwd=str(work),
        env=dict(os.environ),
        sem=pool,
    )
    check("the file ran in its lane", result.exit_code == 0, result.error)
    check(
        "the file was told which lane it runs in",
        seen.exists() and seen.read_text() == f"unit/0@{work}",
        seen.read_text() if seen.exists() else "(not written)",
    )
    check(
        "the result carries the lane and the interval it was held",
        result.lane == "unit/0" and 0.0 < result.lane_held_from < result.lane_held_to,
        f"{result.lane} {result.lane_held_from} {result.lane_held_to}",
    )
    check(
        "the lane is free once the file is over",
        probe_holder(root, "unit", 0) is None,
    )


async def _check_whole_host_waits_for_a_foreign_holder(work: pathlib.Path) -> None:
    root = work / "whole"
    root.mkdir()
    ready = work / "whole.ready"
    holder = _spawn("--hold", str(root), "db", str(ready))
    try:
        up = await asyncio.to_thread(_wait_for, ready, holder)
        check("the foreign holder took db/0", up)
        if not up:
            return
        foreign = ready.read_text()
        pools = [
            _pool(root, "exclusive", 1, "me"),
            _pool(root, "db", 1, "me"),
        ]
        loop = asyncio.get_running_loop()
        loop.call_later(1.5, holder.send_signal, signal.SIGKILL)
        hold = await acquire_whole_host(pools, "measuring_file", poll_s=0.05)
        check(
            "the whole-host file waited until the foreign lane was freed",
            hold.waited_s >= 1.0 and len(hold.fds) == 2,
            f"waited {hold.waited_s:.2f}s, {len(hold.fds)} lane(s)",
        )
        check(
            "and names who it waited on",
            foreign in hold.waited_on,
            f"{hold.waited_on} vs {foreign}",
        )
        check(
            "it holds every lane while it runs",
            probe_holder(root, "exclusive", 0) is not None
            and probe_holder(root, "db", 0) is not None,
        )
        release_whole_host(pools, hold)
        check(
            "and frees every lane after",
            probe_holder(root, "exclusive", 0) is None
            and probe_holder(root, "db", 0) is None,
        )
    finally:
        if holder.poll() is None:
            holder.kill()
        await asyncio.to_thread(holder.wait, 30)


def main() -> int:
    work = scratch_dir("runner_host_lanes")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        check_competing_processes_never_exceed_the_width(work)
        check_a_killed_holder_frees_its_lane(work)
        check_a_descriptor_handed_to_a_child_keeps_the_lane(work)
        check_nested_and_opted_out_runs_are_local(work)
        asyncio.run(_check_exec_hands_the_lane_to_the_file(work))
        asyncio.run(_check_whole_host_waits_for_a_foreign_holder(work))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1].startswith("--"):
        _worker(sys.argv[1:])
    else:
        run_main(main)
