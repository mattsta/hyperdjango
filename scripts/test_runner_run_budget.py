"""The run has a memory budget, the lanes are sized from it, and one host runs
one full suite at a time.

Three semaphores sized from CPU alone let up to 102 files run at once; each
under its own 4 GB ceiling, a hundred moderate files added up to the host —
66-80 GB on a 64 GB machine — and the admission floor of 1 GB free never
throttled. This file proves the three things that stop that: the run budget
refuses a file whose expected cost would push the live total past the budget
and waits — without the host-memory wait cap — for running files to finish;
the lanes are the memory answer capped by the CPU answer; the heaviest file in
flight is stopped once the live total passes the budget; and a second full
run on the host waits for the first.

Every reader is injected: no real memory pressure, no nested runner, nothing
here allocates. Peak RSS: under one sampling tick.

Run: uv run hyper-test runner_run_budget
"""

# hyper-test: unit

import asyncio
import os
import pathlib
import tempfile
import threading
import time

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.hostlanes import ci_lane_widths
from hyperdjango.testkit.hostlock import HELD_ENV, HostLock
from hyperdjango.testkit.memory import (
    RUN_BUDGET_ENV,
    RUN_BUDGET_FLOOR_MB,
    RUN_BUDGET_SHARE_ENV,
    HostMemory,
    MemoryAdmission,
    ProcessTree,
    RssSampler,
    RunBudget,
    lanes_for,
    load_peak_history,
)


def _plenty() -> HostMemory:
    return HostMemory(total_mb=65536, free_mb=40000)


def test_the_budget_is_a_share_of_the_host_with_a_floor() -> None:
    # Both budget knobs cleared for the whole check and restored after: the
    # runner exports them to every file (CI sets the share to 0.75), and the
    # defaults below are what a host with neither set gets.
    saved = {
        name: os.environ.pop(name)
        for name in (RUN_BUDGET_ENV, RUN_BUDGET_SHARE_ENV)
        if name in os.environ
    }
    try:
        check(
            "a 64 GB host budgets 16 GB",
            RunBudget.from_host(65536, {}).limit_mb == 16384,
        )
        check(
            "a small host keeps the floor",
            RunBudget.from_host(8192, {}).limit_mb == RUN_BUDGET_FLOOR_MB,
        )
        os.environ[RUN_BUDGET_ENV] = "3000"
        check(
            "the operator's number wins",
            RunBudget.from_host(65536, {}).limit_mb == 3000,
        )
        del os.environ[RUN_BUDGET_ENV]
        # A host dedicated to the run (CI) gives a larger share instead.
        os.environ[RUN_BUDGET_SHARE_ENV] = "0.75"
        check(
            "a dedicated host's share: 0.75 of 16 GB is 12 GB",
            RunBudget.from_host(16384, {}).limit_mb == 12288,
        )
        for bad in ("0", "1.5", "lots"):
            os.environ[RUN_BUDGET_SHARE_ENV] = bad
            check(
                f"a share that is not in (0, 1] ({bad!r}) keeps the quarter",
                RunBudget.from_host(65536, {}).limit_mb == 16384,
            )
        os.environ[RUN_BUDGET_SHARE_ENV] = "0.75"
        os.environ[RUN_BUDGET_ENV] = "3000"
        check(
            "megabytes win over a share",
            RunBudget.from_host(65536, {}).limit_mb == 3000,
        )
    finally:
        os.environ.pop(RUN_BUDGET_SHARE_ENV, None)
        os.environ.pop(RUN_BUDGET_ENV, None)
        os.environ.update(saved)


def test_lanes_are_the_memory_answer_capped_by_cpu() -> None:
    check(
        "16 GB at 40% over 700 MB e2e files is 9 lanes",
        lanes_for(20, 16384, 700.0, 0.40) == 9,
    )
    check(
        "cpu caps it when memory would allow more",
        lanes_for(4, 16384, 100.0, 0.40) == 4,
    )
    check("never below one lane", lanes_for(20, 512, 700.0, 0.40) == 1)


def test_ci_lanes_follow_the_runner_cores() -> None:
    widths = {
        cores: (w.unit, w.db, w.e2e)
        for cores in (1, 2, 3, 4, 16)
        if (w := ci_lane_widths(cores, low=2))
    }
    check(
        "the CI preset at 4 cores, fewer below (3-core macOS: 4/2/1), at least "
        "one each, never more than the preset",
        widths
        == {1: (1, 1, 1), 2: (3, 1, 1), 3: (4, 2, 1), 4: (6, 3, 2), 16: (6, 3, 2)},
        str(widths),
    )


def test_a_file_that_would_pass_the_budget_waits_for_the_others() -> None:
    live = {"mb": 900.0}
    admission = MemoryAdmission(reader=_plenty, wait_budget_s=0.05)
    admission.budget = RunBudget(limit_mb=1000)
    admission.live_total = lambda: live["mb"]
    refused = admission.check(in_flight=2, expected_mb=300.0)
    check(
        "refused while it would pass the budget", not refused.admitted, refused.reason
    )
    check(
        "the refusal names the run budget",
        refused.reason.startswith("run budget"),
        refused.reason,
    )
    check(
        "a small file still fits",
        admission.check(in_flight=2, expected_mb=50.0).admitted,
    )
    check(
        "nothing in flight always starts",
        admission.check(in_flight=0, expected_mb=5000.0).admitted,
    )

    async def drive() -> tuple[bool, float]:
        async def drain() -> None:
            await asyncio.sleep(0.3)
            live["mb"] = 100.0

        task = asyncio.create_task(drain())
        decision = await admission.await_headroom(lambda: 2, expected_mb=300.0)
        await task
        return decision.admitted, decision.waited_s

    admitted, waited = asyncio.run(drive())
    check(
        "admitted once the running files freed the budget",
        admitted and live["mb"] == 100.0,
    )
    check(
        "the wait outlived the host-memory cap because the run budget was the reason",
        waited >= 0.25,
        f"waited {waited:.2f}s against a 0.05s cap",
    )


def test_the_expected_cost_comes_from_history_then_kind() -> None:
    budget = RunBudget(limit_mb=1000, history={"e2e_thing": 640.0})
    check(
        "a file seen last run costs what it cost",
        budget.expected_mb("e2e_thing") == 640.0,
    )
    check(
        "an unseen e2e file costs the e2e default",
        budget.expected_mb("new_e2e", "e2e") == 700.0,
    )
    budget.record("another", 250.0)
    check(
        "after a measurement the median stands in for unknown files",
        budget.expected_mb("unknown") == 250.0,
    )


def test_history_is_read_back_from_the_last_run_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        logs = pathlib.Path(tmp)
        (logs / "20260101_000000_all.json").write_text(
            '{"results": [{"name": "heavy_file", "kind": "e2e", "peak_rss_mb": 812.5},'
            ' {"name": "light_file", "kind": "unit", "peak_rss_mb": 0.0}]}'
        )
        peaks = load_peak_history(logs)
    check(
        "the heavy file's peak is known before it starts",
        peaks.get("heavy_file") == 812.5,
        str(peaks),
    )
    check("a file that measured nothing teaches nothing", "light_file" not in peaks)


def test_the_heaviest_live_file_is_stopped_when_the_total_passes_the_budget() -> None:
    tree = ProcessTree(
        rss_kb={11: 400 * 1024, 22: 700 * 1024, 33: 300 * 1024}, parent={}
    )
    sampler = RssSampler(reader=lambda: tree)
    sampler.track("a", 11)
    sampler.track("b", 22)
    sampler.track("c", 33)
    sampler.sample()
    check(
        "the live total is the sum of the latest samples",
        sampler.live_total_mb() == 1400.0,
    )
    sampler.note_live_total()
    check(
        "the run keeps the peak of its live totals",
        sampler.peak_live_total_mb == 1400.0,
    )
    check("under the budget nothing is reported", not sampler.take_breaches())
    check("over it, the heaviest is reported", sampler.breach_heaviest_live(1000))
    breaches = sampler.take_breaches()
    check(
        "exactly one breach, the heaviest, for the run budget",
        len(breaches) == 1
        and breaches[0].name == "b"
        and breaches[0].reason == "run budget",
        str(breaches),
    )
    check(
        "the same file is not reported twice",
        not (
            sampler.breach_heaviest_live(1000)
            and [x for x in sampler.take_breaches() if x.name == "b"]
        ),
    )


def test_a_second_full_run_waits_for_the_first() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "host.lock"
        os.environ.pop(HELD_ENV, None)
        first = HostLock(kind="hyper-test full", exclusive=True, path=path)
        first.acquire()
        held_env = os.environ.get(HELD_ENV)
        del os.environ[HELD_ENV]  # the second run is not our child
        started = threading.Event()
        got = threading.Event()
        waited: dict[str, float] = {}

        def second() -> None:
            lock = HostLock(kind="hyper-test full", exclusive=True, path=path)
            started.set()
            lock.acquire()
            waited["s"] = lock.waited_s
            got.set()
            lock.release()

        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        started.wait(2.0)
        # timing-window: a held lock cannot be observed being NOT acquired except
        # by waiting; 0.4 s is the bounded negative, the positive below waits.
        time.sleep(0.4)
        check(
            "the second full run has not started while the first holds the lock",
            not got.is_set(),
        )
        os.environ[HELD_ENV] = held_env or str(os.getpid())
        first.release()
        got.wait(6.0)
        check(
            "it starts once the first releases",
            got.is_set() and waited.get("s", 0.0) > 0.0,
            str(waited),
        )
        thread.join(2.0)

        os.environ[HELD_ENV] = "1"
        try:
            nested = HostLock(kind="hyper-test targeted", exclusive=False, path=path)
            nested.acquire()
            check(
                "a run inside the holder inherits the lock instead of waiting on its parent",
                nested.inherited,
            )
            nested.release()
        finally:
            del os.environ[HELD_ENV]


def main() -> bool:
    print("\n── the run has a budget and the host has one full suite ──")
    test_the_budget_is_a_share_of_the_host_with_a_floor()
    test_lanes_are_the_memory_answer_capped_by_cpu()
    test_ci_lanes_follow_the_runner_cores()
    test_a_file_that_would_pass_the_budget_waits_for_the_others()
    test_the_expected_cost_comes_from_history_then_kind()
    test_history_is_read_back_from_the_last_run_json()
    test_the_heaviest_live_file_is_stopped_when_the_total_passes_the_budget()
    test_a_second_full_run_waits_for_the_first()
    return finish()


if __name__ == "__main__":
    run_main(main)
