"""Two concurrent ``hyper-test`` runs share one set of host lanes.

What was wrong
--------------
Each runner sized its own lanes and knew only its own in-flight files. The
orchestrator's targeted run and two agents' runs, started in three checkouts
at once, each filled a full set of lanes; the host ran at load 55–68 on ten
cores and DDL-heavy files were killed at their setup ceilings, then passed
alone in fifteen seconds. The runners' only shared signal was the load
average, which lags and cannot say whose files to hold.

What this proves
----------------
Two real nested runners, started together over their own tiny unit files
with the unit class two lanes wide and a private lane directory:

* both runs pass, and both report the lane directory they shared;
* every file ran in a named lane, and the intervals the lanes were held —
  read from the two runs' JSON — never overlap more than two deep across
  BOTH runs, while reaching two (the class was used to its width);
* the runs contended — a file of one run waited for a lane during an
  interval in which the other run's files held them (the precondition of
  everything above) — and that wait is reported under the other runner's
  name.

Peak RSS: two nested runners and their stubs, under 600 MB.

Run: uv run hyper-test runner_host_lanes_shared
"""

# hyper-test: unit
# hyper-test-timeout: 300

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.hostlanes import HELD_ENV as LANE_HELD_ENV
from hyperdjango.testkit.hostlanes import LANES_DIR_ENV
from hyperdjango.testkit.hostlock import DISABLE_ENV
from hyperdjango.testkit.hostlock import HELD_ENV as LOCK_HELD_ENV
from hyperdjango.testkit.naming import SCRIPTS_DIR_ENV, scratch_dir, stub_scripts_dir

_PROJECT = Path(__file__).resolve().parent.parent
#: The nested runs' discovery root: private scratch, never the repo's scripts/.
_STUBS = stub_scripts_dir("runner_host_lanes_shared_stubs")
_LOGS = _PROJECT / "logs"

#: Lanes in the contested class, files per run, and how long each file runs.
WIDTH = 2
FILES_PER_RUN = 4
STUB_S = 2.0
RUNS = ("a", "b")

#: The kind marker, assembled so this file declares only its own.
_MARKER = "# hyper-" + "test: unit"

_SESSION_RE = re.compile(r"Session log: (\S+)")


def _stub_names(run: str) -> list[str]:
    return [f"test_zz_host_lanes_{run}_{i}" for i in range(FILES_PER_RUN)]


def _write_stubs() -> None:
    body = (
        f'"""Holds a unit lane for a moment, for the shared-lanes detector."""\n\n'
        f"{_MARKER}\n\nimport time\n\ntime.sleep({STUB_S})\n"
        'print("1 passed, 0 failed")\n'
    )
    _STUBS.mkdir(parents=True, exist_ok=True)
    for run in RUNS:
        for stem in _stub_names(run):
            path = _STUBS / f"{stem}.py"
            path.write_text(body)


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


def _session_json(output: Path) -> Path | None:
    match = _SESSION_RE.search(output.read_text(errors="replace"))
    if match is None:
        return None
    return (_PROJECT / match.group(1)).with_suffix(".json")


def main() -> int:
    lanes = scratch_dir("runner_host_lanes_shared")
    shutil.rmtree(lanes, ignore_errors=True)
    lanes.mkdir(parents=True)
    _write_stubs()
    # env-boundary: the nested runners inherit this run's environment, minus
    # the lane this file runs in (so they share a pool of their own instead of
    # running inside it), with the host lock marked held so they do not wait
    # on the real one.
    env = {k: v for k, v in os.environ.items() if k not in (LANE_HELD_ENV, DISABLE_ENV)}
    env[LANES_DIR_ENV] = str(lanes)
    env[SCRIPTS_DIR_ENV] = str(_STUBS)
    env["HYPER_TEST_UNIT_CONCURRENCY"] = str(WIDTH)
    env.setdefault(LOCK_HELD_ENV, str(os.getpid()))
    outputs = {run: _LOGS / f"runner_host_lanes_shared_{run}.log" for run in RUNS}
    try:
        procs = {}
        handles = {}
        for run in RUNS:
            handles[run] = outputs[run].open("wb")
            procs[run] = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "hyperdjango.test_runner",
                    f"zz_host_lanes_{run}",
                ],
                cwd=_PROJECT,
                stdout=handles[run],
                stderr=subprocess.STDOUT,
                env=env,
            )
        codes = {run: procs[run].wait(timeout=240) for run in RUNS}
        for handle in handles.values():
            handle.close()
        check(
            "both concurrent runs pass",
            all(code == 0 for code in codes.values()),
            f"{codes}; see {outputs}",
        )
        docs = {}
        for run in RUNS:
            path = _session_json(outputs[run])
            if path is None or not path.exists():
                check(f"run {run} wrote its JSON summary", False, str(outputs[run]))
                continue
            docs[run] = json.loads(path.read_text())
        if len(docs) != len(RUNS):
            return finish()

        check(
            "both runs drew from the same lane directory",
            all(docs[r]["run"]["lanes"]["root"] == str(lanes) for r in RUNS),
            str([docs[r]["run"]["lanes"]["root"] for r in RUNS]),
        )
        files = {r: docs[r]["files"] for r in RUNS}
        check(
            "every file of both runs ran in a unit lane",
            all(
                len(files[r]) == FILES_PER_RUN
                and all(f["lane"] in ("unit/0", "unit/1") for f in files[r])
                for r in RUNS
            ),
            str({r: [f["lane"] for f in files[r]] for r in RUNS}),
        )
        spans = {
            r: [(f["lane_held_from"], f["lane_held_to"]) for f in files[r]]
            for r in RUNS
        }
        combined = spans["a"] + spans["b"]
        peak = _max_overlap(combined)
        check(
            f"across both runs no more than {WIDTH} files held a lane at once",
            peak <= WIDTH,
            f"peak {peak}",
        )
        check("the lanes were used to their width", peak == WIDTH, f"peak {peak}")
        # The two runs contended: some file of one run was waiting for a lane
        # while a file of the other held one.
        contended = any(
            f["lane_held_from"] - f["lane_wait_s"] < o1 and o0 < f["lane_held_from"]
            for r in RUNS
            for f in files[r]
            if f["lane_wait_s"] > 0.0
            for other in RUNS
            if other != r
            for o0, o1 in spans[other]
        )
        check(
            "a file of one run waited while the other run held the lanes",
            contended,
            str({r: [f["lane_wait_s"] for f in files[r]] for r in RUNS}),
        )
        pids = {r: docs[r]["run"]["lanes"]["runner_pid"] for r in RUNS}
        named = [
            r
            for r in RUNS
            if any(
                f"(pid {pids[o]})" in label
                for o in RUNS
                if o != r
                for label in docs[r]["run"]["lanes"]["waited_on_others"]
            )
        ]
        check(
            "a run that waited for a lane names the other runner it waited on",
            bool(named),
            str({r: docs[r]["run"]["lanes"]["waited_on_others"] for r in RUNS}),
        )
    finally:
        # The nested runs' transcripts and summaries stay in logs/ as the
        # evidence of a failure; the stubs and the private lanes go.
        shutil.rmtree(_STUBS.parent, ignore_errors=True)
        shutil.rmtree(lanes, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
