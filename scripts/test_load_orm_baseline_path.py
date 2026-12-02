#!/usr/bin/env python3
"""The load benchmark's baseline is a file the repository can actually keep.

What was wrong
--------------
`scripts/bench_load_orm.py` compared every endpoint's throughput against
`logs/load_orm_baseline.json` and wrote it there under `--save-baseline`.
`logs/` is in `.gitignore`. So the file could never leave the machine that
produced it: a second developer had no baseline at all and was told "No
baseline yet"; a CI job started from nothing on every run and compared against
nothing; and the one machine that did have a file was comparing against its own
last run, which is a self-fulfilling gate — whatever it did last time became the
standard, including a slow build.

The second half was the load. The generator was fixed at 16 threads and 200
connections regardless of the machine, which on a ten-core box means the
generator fighting the server's own workers for cores while holding 200 requests
outstanding against a server that can work on a couple of dozen. Most of every
request's life was queueing, the accept queue overflowed into socket errors, and
the throughput a run reported depended on how the scheduler split the cores that
time: three of six endpoints measured ±14%, ±21% and ±14% across three runs,
against a stability rule that asks for under 5%.

The fix
-------
The baseline moved to `benchmarks/baselines/load_orm.json`, beside
`hyper benchmark`'s, where both are tracked. The load is sized from the
machine's cores and from the worker count the server will actually start — the
same authority the server sizes itself by — and is recorded in the baseline, so
a run at a different load is told that it is not comparable instead of reporting
the difference as a regression.

What this proves
----------------
The baseline path is one git will track, and the directory it came from is one
git ignores — so the check has teeth rather than restating a constant. A written
baseline reads back with its shape. A baseline from another load, or from before
shapes were recorded, is refused for comparison. And the load the benchmark
chooses stays inside what the machine and the server have: never more generator
threads than cores, never fewer connections than workers, never a run shorter
than the stability rule's five seconds.

Measured peak RSS: 60 MB.

Run: uv run hyper-test load_orm_baseline_path
"""

# hyper-test: unit

import importlib.util
import json
import subprocess
import tempfile
from argparse import Namespace
from pathlib import Path

from hyperdjango.benchmark import BASELINE_FILE
from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent
_BENCH = _ROOT / "scripts" / "bench_load_orm.py"


def _bench_module():
    """The benchmark, imported as a module so its decisions can be called."""
    spec = importlib.util.spec_from_file_location("_bench_load_orm", _BENCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_ignores(path: Path) -> bool:
    """Whether git would refuse to track `path`."""
    proc = subprocess.run(
        ["git", "check-ignore", "-q", str(path)],
        cwd=str(_ROOT),
        capture_output=True,
    )
    return proc.returncode == 0


def test_the_baseline_lives_where_git_keeps_it() -> None:
    bench = _bench_module()
    baseline = Path(bench.BASELINE_PATH)

    check(
        "the baseline sits in benchmarks/baselines/, beside hyper benchmark's",
        baseline.parent == _ROOT / "benchmarks" / "baselines"
        and baseline.parent == (_ROOT / BASELINE_FILE).parent,
        str(baseline),
    )
    check(
        "git will track the baseline",
        not _git_ignores(baseline),
        f"{baseline} is ignored, so it can never be a shared reference",
    )
    # The teeth: the directory it used to live in really is ignored, so the
    # check above is a property of the path and not of this repository's luck.
    check(
        "and git ignores the logs directory it used to live in",
        _git_ignores(_ROOT / "logs" / "load_orm_baseline.json"),
        "logs/ is no longer ignored — this check has stopped meaning anything",
    )


def test_a_saved_baseline_reads_back_with_its_load() -> None:
    bench = _bench_module()
    shape = bench.LoadShape(threads=4, connections=48, duration="10s", runs=3)
    results = [bench.BenchResult(name="List", url="http://x/list", rps=1234.5)]

    with tempfile.TemporaryDirectory() as tmp:
        bench.BASELINE_PATH = Path(tmp) / "load_orm.json"
        decision = bench.resolve_baseline(
            results,
            "wrk",
            shape,
            Namespace(save_baseline=True, force_baseline=False, runs=3),
            False,
        )
        check("saving reports where it went", "Baseline saved" in decision, decision)

        stored = bench.load_baseline()
        check("the recorded throughput reads back", stored.rps["List"] == 1234.5)
        check(
            "the load it was taken under reads back with it",
            stored.shape == shape.as_json(),
            str(stored.shape),
        )
        check(
            "and a run at that same load is comparable to it",
            stored.comparable_to(shape),
        )

        payload = json.loads(bench.BASELINE_PATH.read_text())
        check(
            "the file itself carries the shape, for a reader with no code",
            payload["shape"] == shape.as_json(),
            str(payload.get("shape")),
        )


def test_a_baseline_from_another_load_is_not_compared() -> None:
    bench = _bench_module()
    taken_at = bench.LoadShape(threads=16, connections=200, duration="10s", runs=3)
    measured_at = bench.LoadShape(threads=4, connections=48, duration="10s", runs=3)

    stored = bench.Baseline(
        rps={"List": 5000.0}, shape=taken_at.as_json(), timestamp="2026-01-01T00:00:00"
    )
    check(
        "a baseline taken at 200 connections is not comparable to a run at 48",
        not stored.comparable_to(measured_at),
    )
    check(
        "and is comparable to a run at the load it was taken at",
        stored.comparable_to(taken_at),
    )

    legacy = bench.Baseline(rps={"List": 5000.0}, shape={}, timestamp="")
    check(
        "a baseline that recorded no load at all is not comparable to anything",
        not legacy.comparable_to(measured_at),
    )


def test_the_load_fits_the_machine_and_the_server() -> None:
    bench = _bench_module()
    shape = bench.resolve_load_shape(3)
    cores = bench.os.cpu_count() or 4
    workers = bench.resolve_thread_count().resolved

    check(
        "the generator takes less of the machine than the server does",
        shape.threads <= max(2, cores // 2),
        f"{shape.threads} generator threads on {cores} cores",
    )
    check(
        "every worker has work outstanding",
        shape.connections >= workers,
        f"{shape.connections} connections for {workers} workers",
    )
    check(
        "the queue is not where the run is spent",
        shape.connections <= workers * 4,
        f"{shape.connections} connections for {workers} workers",
    )
    check(
        "a scored run is at least the five seconds the stability rule asks for",
        int(shape.duration.rstrip("s")) >= 5,
        shape.duration,
    )
    check(
        "the shape prints as one string for the report and the baseline",
        shape.label
        == f"{shape.threads}t/{shape.connections}c/{shape.duration}×{shape.runs}",
        shape.label,
    )


def main() -> bool:
    test_the_baseline_lives_where_git_keeps_it()
    test_a_saved_baseline_reads_back_with_its_load()
    test_a_baseline_from_another_load_is_not_compared()
    test_the_load_fits_the_machine_and_the_server()
    return finish()


if __name__ == "__main__":
    run_main(main)
