# hyper-test: unit
"""What the parallel lane costs in memory, and what stops it costing more.

The runner sized its lane by CPU alone. Every cap it applies — unit, database,
end-to-end — is derived from ``os.cpu_count()``, and nothing in that derivation
knows what a file WEIGHS. An e2e file starts a native server with a 24-thread
pool, a connection pool and two caches; the suite has around a hundred of them,
several run at once, and so do the suites of the sibling checkouts sharing the
machine. The result is a scheduler that will happily walk a host into swapping
and then into the OOM killer, whose choice of victim is whichever process is
resident and large — on a developer box running this suite, as likely to be
PostgreSQL as a test. And when it happened there was no number anywhere saying
what the run had cost, because the runner measured wall time and nothing else.

Two things are added. Every file's peak resident footprint is sampled over its
whole process subtree — the memory an e2e file costs is mostly in the server it
spawned, not in the Python process the runner started — and reported per file
in the run JSON, with the ten heaviest printed in the summary. And a file is
admitted into its lane only while the host has headroom: twice the median peak
this run has observed, floored at a gigabyte, overridable with
``HYPER_TEST_MIN_FREE_MB``.

The policy's own failure mode is worse than the problem, so it is bounded from
both sides: a file is admitted immediately when nothing else is running (there
is nothing left to wait for), when the host's memory cannot be read at all, and
in any case once its wait budget is spent. A test runner that deadlocks waiting
for memory to appear has turned a slow run into no run.

These checks drive the policy through an injected memory reader, so the
decisions are exercised without arranging a low-memory machine, and then prove
the measurement end to end: a stub test file that allocates a known amount is
run through the real runner, and its peak must appear in the run's JSON.

Run: uv run hyper-test runner_memory_admission
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    stub_scripts_dir,
)
from hyperdjango.testkit.memory import (
    FLOOR_MIN_FREE_MB,
    MIN_FREE_ENV,
    HostMemory,
    MemoryAdmission,
    ProcessTree,
    RssSampler,
    read_host_memory,
    read_process_tree,
)

_PROJECT = Path(__file__).resolve().parent.parent
_LOG_DIR = _PROJECT / "logs" / "test_runs"

# The stub file the end-to-end check runs through the real runner. It holds a
# known allocation for long enough that the sampler's tick is guaranteed to see
# it, which is the only way its footprint can be asserted on.
STUB_MB = 220
# Built from parts so this file's own marker gate sees exactly one marker.
_STUB_MARKER = "# hyper-" + "test: unit"
STUB_SOURCE = (
    f"{_STUB_MARKER}\n"
    '"""A file with a declared footprint, for the memory summary to report.\n'
    '"""\n\n'
    "import time\n\n"
    f"BALLAST = bytearray({STUB_MB} * 1024 * 1024)\n"
    "for i in range(0, len(BALLAST), 4096):\n"
    "    BALLAST[i] = 1\n"
    "time.sleep(2.0)\n"
    'print("1 passed, 0 failed")\n'
)


def _reader(free_mb: int):
    """A memory reader that always answers ``free_mb``."""
    return lambda: HostMemory(total_mb=65536, free_mb=free_mb)


def _rising_reader(low_mb: int, high_mb: int, flip_after: int):
    """A reader that reports ``low_mb`` for the first ``flip_after`` calls."""
    calls = {"n": 0}

    def read() -> HostMemory:
        calls["n"] += 1
        free = low_mb if calls["n"] <= flip_after else high_mb
        return HostMemory(total_mb=65536, free_mb=free)

    return read


# ── The policy ──────────────────────────────────────────────────────────────


def _check_threshold_is_learned() -> None:
    """The headroom required is twice the median file, floored at a gigabyte."""
    admission = MemoryAdmission(reader=_reader(8000))
    check(
        "a run that has measured nothing requires the floor",
        admission.threshold_mb() == FLOOR_MIN_FREE_MB,
        f"{admission.threshold_mb()} MB",
    )
    for peak in (800.0, 900.0, 1000.0):
        admission.record_peak(peak)
    check(
        "once files have been measured the threshold follows them",
        admission.threshold_mb() == 1800,
        f"{admission.threshold_mb()} MB from peaks {admission.observed_peaks}",
    )
    light = MemoryAdmission(reader=_reader(8000))
    for peak in (60.0, 70.0, 80.0):
        light.record_peak(peak)
    check(
        "a suite of light files never drops below the floor",
        light.threshold_mb() == FLOOR_MIN_FREE_MB,
        f"{light.threshold_mb()} MB",
    )


def _check_env_override() -> None:
    """The operator's number wins over the learned one."""
    admission = MemoryAdmission(reader=_reader(8000))
    for peak in (2000.0, 2000.0):
        admission.record_peak(peak)
    os.environ[MIN_FREE_ENV] = "512"
    try:
        check(
            f"{MIN_FREE_ENV} overrides the learned threshold",
            admission.threshold_mb() == 512,
            f"{admission.threshold_mb()} MB",
        )
    finally:
        del os.environ[MIN_FREE_ENV]


def _check_admission_follows_free_memory() -> None:
    """A file is held back below the threshold and admitted above it."""
    below = MemoryAdmission(reader=_reader(200))
    decision = below.check(in_flight=4)
    check(
        "a file is held back when the host is short",
        not decision.admitted,
        f"{decision}",
    )
    check(
        "and the decision says what it wanted",
        decision.threshold_mb == FLOOR_MIN_FREE_MB and decision.free_mb == 200,
        f"{decision}",
    )
    above = MemoryAdmission(reader=_reader(40000))
    check(
        "a file is admitted when the host has room",
        above.check(in_flight=4).admitted,
        f"{above.check(in_flight=4)}",
    )


def _check_no_deadlock() -> None:
    """The policy never becomes the reason a run cannot proceed."""
    empty = MemoryAdmission(reader=_reader(1))
    decision = empty.check(in_flight=0)
    check(
        "with nothing running, a file starts however short the host is",
        decision.admitted,
        f"{decision}",
    )
    check(
        "and says why it did not wait",
        "nothing else is running" in decision.reason,
        decision.reason,
    )
    blind = MemoryAdmission(reader=_reader(0))
    unreadable = blind.check(in_flight=8)
    check(
        "a host whose memory cannot be read does not block the suite",
        unreadable.admitted and "unreadable" in unreadable.reason,
        f"{unreadable}",
    )


def _check_wait_then_admit() -> None:
    """A held-back file starts as soon as the host recovers."""
    admission = MemoryAdmission(reader=_rising_reader(100, 40000, flip_after=2))
    started = time.monotonic()
    decision = asyncio.run(admission.await_headroom(lambda: 4))
    waited = time.monotonic() - started
    check("the file is eventually admitted", decision.admitted, f"{decision}")
    check("it waited for the host to recover", waited > 0.1, f"waited {waited:.2f}s")
    check(
        "and the run counted the file it held back",
        admission.held_back == 1 and admission.total_waited_s > 0.0,
        f"held_back={admission.held_back} waited={admission.total_waited_s}",
    )


def _check_wait_budget_is_bounded() -> None:
    """A host that never recovers costs the budget, not the run."""
    admission = MemoryAdmission(reader=_reader(10), wait_budget_s=1.0)
    started = time.monotonic()
    decision = asyncio.run(admission.await_headroom(lambda: 4))
    waited = time.monotonic() - started
    check(
        "the file is admitted once the budget is spent",
        decision.admitted and "budget" in decision.reason,
        f"{decision}",
    )
    # That it returned at all is "did not wait indefinitely"; that it waited
    # at least its budget is what a lower bound can say without timing the host.
    check(
        "and it spent its budget before giving up",
        waited >= 0.9,
        f"waited {waited:.2f}s",
    )


# ── The measurement ─────────────────────────────────────────────────────────


def _check_subtree_is_attributed_to_the_file() -> None:
    """A file's footprint includes everything it spawned."""
    tree = ProcessTree(
        rss_kb={100: 50_000, 200: 300_000, 300: 20_000, 999: 900_000},
        parent={100: 1, 200: 100, 300: 200, 999: 1},
    )
    check(
        "a root's peak counts its children and grandchildren",
        abs(tree.subtree_mb(100) - (370_000 / 1024.0)) < 0.01,
        f"{tree.subtree_mb(100)} MB",
    )
    check(
        "and counts nothing outside the subtree",
        abs(tree.subtree_mb(999) - (900_000 / 1024.0)) < 0.01,
        f"{tree.subtree_mb(999)} MB",
    )
    check(
        "an untracked pid has no footprint",
        tree.subtree_mb(12345) == 0.0,
        f"{tree.subtree_mb(12345)} MB",
    )


def _check_sampler_measures_a_live_process() -> None:
    """The sampler reads a real process, not just a synthetic tree."""
    sampler = RssSampler()
    sampler.track("self", os.getpid())
    sampler.sample()
    peak = sampler.untrack("self")
    check(
        "sampling this process reports a non-zero footprint",
        peak > 1.0,
        f"{peak} MB",
    )
    check(
        "the peak survives untracking, for the run summary",
        sampler.peak_mb("self") == peak,
        f"{sampler.peak_mb('self')} vs {peak}",
    )


def _check_host_memory_is_readable() -> None:
    """The kernel sources the policy depends on answer on this platform."""
    host = read_host_memory()
    check("the host reports its total memory", host.total_mb > 0, f"{host}")
    check("the host reports free memory", host.free_mb > 0, f"{host}")
    check(
        "free memory does not exceed total",
        host.free_mb <= host.total_mb,
        f"{host}",
    )
    tree = read_process_tree()
    check(
        "the process tree reads this process",
        os.getpid() in tree.rss_kb,
        f"{len(tree.rss_kb)} processes read",
    )


# ── End to end, through the real runner ─────────────────────────────────────


def _check_run_json_carries_each_file_peak() -> None:
    """A file with a declared footprint is reported in the run's JSON."""
    # The nested run's discovery root: private scratch, never the repo's scripts/.
    stubs = stub_scripts_dir("runner_memory_admission")
    stubs.mkdir(parents=True, exist_ok=True)
    stub = stubs / "test_zz_memory_ballast.py"
    stub.write_text(STUB_SOURCE)
    before = {p.name for p in _LOG_DIR.glob("*.json")} if _LOG_DIR.exists() else set()
    try:
        res = subprocess.run(
            [sys.executable, "-m", "hyperdjango.test_runner", "zz_memory_ballast"],
            cwd=_PROJECT,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            # env-boundary: the nested run inherits this environment and
            # discovers the stub in its private root.
            env={**os.environ, SCRIPTS_DIR_ENV: str(stubs)},
        )
        check("the stub run succeeds", res.returncode == 0, res.stdout[-500:])
        # The summary is written through the platform logger, which is on
        # stderr; the per-file result lines are on stdout.
        printed = res.stdout + res.stderr
        check(
            "the summary reports the run's memory",
            "Peak memory:" in printed and "Heaviest:" in printed,
            printed[-800:],
        )
        produced = [
            p
            for p in _LOG_DIR.glob("*.json")
            if p.name not in before and "zz_memory_ballast" in p.name
        ]
        check("the run wrote a JSON summary", bool(produced), f"{produced}")
        if not produced:
            return
        payload = json.loads(produced[0].read_text())
        files = {str(entry["name"]): entry for entry in payload["files"]}
        entry = files.get("zz_memory_ballast")
        check("the JSON names the file", entry is not None, f"{sorted(files)}")
        if entry is None:
            return
        peak = float(entry["peak_rss_mb"])
        check(
            "the JSON carries the file's peak footprint",
            peak >= STUB_MB * 0.5,
            f"{peak} MB for a file holding {STUB_MB} MB",
        )
        run_memory = payload["run"]["memory"]
        check(
            "and the run records the threshold it admitted against",
            int(run_memory["min_free_mb"]) >= FLOOR_MIN_FREE_MB,
            f"{run_memory}",
        )
        check(
            "and the run's peak is at least that file's",
            float(run_memory["peak_rss_mb"]) >= peak,
            f"{run_memory} vs {peak}",
        )
    finally:
        shutil.rmtree(stubs.parent, ignore_errors=True)


def main() -> int:
    _check_threshold_is_learned()
    _check_env_override()
    _check_admission_follows_free_memory()
    _check_no_deadlock()
    _check_wait_then_admit()
    _check_wait_budget_is_bounded()
    _check_subtree_is_attributed_to_the_file()
    _check_sampler_measures_a_live_process()
    _check_host_memory_is_readable()
    _check_run_json_carries_each_file_peak()
    return finish()


if __name__ == "__main__":
    run_main(main)
