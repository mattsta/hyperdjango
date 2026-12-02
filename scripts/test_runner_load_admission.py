# hyper-test: unit
"""A file waits to start while the host's run queue is over its limit.

What was wrong
--------------
The runner sized its lanes from memory and capped them at a CPU-derived count,
and never looked at the run queue. A lane counts files, and a file is many
runnable threads — a test process, a 24-thread native server, the PostgreSQL
backends both open — so the Debug full suite filled every lane and ran the
host at load average 82 on ten cores. Every wait in the run stretched eight
times, and the ones with a ceiling (connect budgets, ``hyper setup``
attempts, file timeouts) were reached by work that was only queued: the run
oversubscribed the host by itself, and nothing in it could say so.

What this proves
----------------
Driven through injected load readings (no loaded host needed):

* under the limit, or with nothing of this run in flight, or with the load
  unreadable, a file starts at once and is not counted as held;
* over the limit a file is held, counted, and started once the load falls;
* a hold has NO ceiling: past the sixty seconds after which a file used to be
  started anyway into the overload it was held from, it is still held, and it
  starts only when the load falls or this run's other files have ended (those
  are running, so they end — progress without a timer);
* held files are released one per spacing interval, not all at once;
* ``HYPER_TEST_MAX_LOAD_PER_CORE`` sets the limit, 0 disables it, and a
  malformed value falls back to the default;
* through the real ``_exec_subprocess``: a file held for LONGER than its own
  timeout is still given its whole timeout after the hold, because the hold
  happens before its clock starts — and the hold is recorded on the run's
  admission counters. The file hangs, so its timeout is certain to fire and
  only WHEN it fires is measured, with lower bounds: an earlier version ran a
  0.3 s child under a 1 s timeout, a ceiling a loaded host's process start
  alone could pass.

Peak RSS: under 80 MB — one short child process.

Run: uv run hyper-test runner_load_admission
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path

from hyperdjango import test_runner
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.loadadmission import (
    DEFAULT_MAX_LOAD_PER_CORE,
    MAX_LOAD_PER_CORE_ENV,
    LoadAdmission,
    max_load_per_core,
)

_PROJECT = Path(__file__).resolve().parent.parent


def _constant(value: float):
    return lambda: value


def _falling(high: float, low: float, after: int):
    """A reader that answers ``high`` for ``after`` reads, then ``low``."""
    calls = [0]

    def read() -> float:
        calls[0] += 1
        return high if calls[0] <= after else low

    return read


def _policy(reader, **kw) -> LoadAdmission:
    return LoadAdmission(
        reader=reader, cores=10, per_core=3.0, poll_s=0.01, spacing_s=0.0, **kw
    )


async def _check_immediate_admissions() -> None:
    under = _policy(_constant(12.0))
    d = await under.await_capacity(lambda: 5)
    check("under the limit a file starts at once", d.admitted and d.waited_s == 0.0)
    check("an immediate start is not counted as held", under.held_back == 0)

    idle_run = _policy(_constant(500.0))
    d = await idle_run.await_capacity(lambda: 0)
    check(
        "with nothing of this run in flight a file starts at once",
        d.admitted and d.waited_s == 0.0 and idle_run.held_back == 0,
        d.reason,
    )

    unreadable = _policy(_constant(0.0))
    d = await unreadable.await_capacity(lambda: 5)
    check("an unreadable load average holds nothing", d.waited_s == 0.0, d.reason)


async def _check_hold_then_admit() -> None:
    policy = _policy(_falling(82.0, 20.0, after=5))
    d = await policy.await_capacity(lambda: 5)
    check("over the limit a file is held, then admitted", d.admitted and d.waited_s > 0)
    check("the hold is counted", policy.held_back == 1)
    check("the wait is accumulated", policy.total_waited_s > 0.0)
    check("its longest wait is recorded", policy.longest_wait_s == d.waited_s)


#: Simulated seconds a file stays held: twice the ceiling that used to start
#: it anyway.
NO_CEILING_HOLD_S = 120.0


async def _check_there_is_no_ceiling() -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 1.0  # every reading advances a second
        return now[0]

    def in_flight() -> int:
        # This run's other file ends after the simulated two minutes.
        return 5 if now[0] < NO_CEILING_HOLD_S else 0

    policy = _policy(_constant(500.0))
    d = await policy.await_capacity(in_flight, clock=clock)
    check(
        "a file over the load limit is still held past the old 60 s ceiling",
        d.admitted and d.waited_s >= NO_CEILING_HOLD_S - 1.0,
        f"waited {d.waited_s:.0f}s",
    )
    check(
        "and starts because this run's other files ended, not on a timer",
        d.reason == "nothing of this run is running",
        d.reason,
    )


async def _check_release_spacing() -> None:
    reader = _falling(82.0, 20.0, after=4)
    policy = LoadAdmission(
        reader=reader, cores=10, per_core=3.0, poll_s=0.01, spacing_s=0.3
    )
    loop = asyncio.get_running_loop()
    released: list[float] = []

    async def one() -> None:
        await policy.await_capacity(lambda: 5)
        released.append(loop.time())

    await asyncio.gather(one(), one(), one())
    gaps = [b - a for a, b in zip(sorted(released), sorted(released)[1:])]
    check("three held files are all admitted", len(released) == 3)
    check(
        "held files are released one per spacing interval",
        all(g >= 0.25 for g in gaps),
        f"gaps {[round(g, 3) for g in gaps]}",
    )


def _check_env_knob() -> None:
    # env-boundary: the knob under test is an environment variable.
    previous = os.environ.get(MAX_LOAD_PER_CORE_ENV)
    try:
        os.environ[MAX_LOAD_PER_CORE_ENV] = "1.5"
        check("the env var sets the per-core limit", max_load_per_core() == 1.5)
        check(
            "the limit is per core",
            LoadAdmission(reader=_constant(1.0), cores=8).limit() == 12.0,
        )
        os.environ[MAX_LOAD_PER_CORE_ENV] = "0"
        check(
            "0 disables the hold",
            LoadAdmission(reader=_constant(999.0), cores=8).check(in_flight=5).admitted,
        )
        os.environ[MAX_LOAD_PER_CORE_ENV] = "lots"
        check(
            "a malformed value falls back to the default",
            max_load_per_core() == DEFAULT_MAX_LOAD_PER_CORE,
        )
    finally:
        if previous is None:
            os.environ.pop(MAX_LOAD_PER_CORE_ENV, None)
        else:
            os.environ[MAX_LOAD_PER_CORE_ENV] = previous


#: The blocker holds the file this long; longer than the file's own timeout.
HOLD_S = 2.0
FILE_TIMEOUT_S = 1
#: Two clocks (the file's perf_counter, the hold's monotonic) read at slightly
#: different instants; far below the hold, which is what a wrong clock adds.
_CLOCK_SLACK_S = 0.05

#: A file that never finishes on its own. The runner stops a timed-out file
#: with SIGABRT (for its stack dump); this one answers it by exiting cleanly
#: instead of leaving a crash report behind.
_HANGING_CHILD = """import signal
import sys
import time

signal.signal(signal.SIGABRT, lambda *_: sys.exit(3))
print("started", flush=True)
time.sleep(3600)
"""


async def _check_hold_is_outside_the_file_timeout(tmp: Path) -> None:
    """A held file is given its WHOLE timeout after the hold.

    The file never finishes, so its timeout is certain to fire: what is
    measured is WHEN, and every bound below is a lower bound (or a relation
    between two readings of one call). A clock that counted the hold would
    fire at most ``FILE_TIMEOUT_S`` into the call, which the hold alone
    outlasts, and the call would end about the hold's length in; one that
    starts after admission ends it no sooner than hold + timeout. Nothing here
    depends on how quickly the host starts a process.
    """
    script = tmp / "hanging_child.py"
    script.write_text(_HANGING_CHILD)
    blocker_script = tmp / "blocker_child.py"
    blocker_script.write_text(f"import time\ntime.sleep({HOLD_S})\n")
    original = test_runner._load_admission
    held_policy = LoadAdmission(
        reader=_constant(1000.0),
        cores=1,
        per_core=1.0,
        poll_s=0.05,
        spacing_s=0.0,
    )
    test_runner._load_admission = held_policy
    # Something of "this run" in flight, so the hold applies; it leaves the
    # run's in-flight set when it exits, which is what ends the hold.
    blocker = await asyncio.create_subprocess_exec(
        sys.executable, str(blocker_script), stdout=asyncio.subprocess.DEVNULL
    )
    test_runner._active_procs.add(blocker)

    async def _retire_blocker() -> None:
        await blocker.wait()
        test_runner._active_procs.discard(blocker)

    retire = asyncio.create_task(_retire_blocker())
    try:
        called = time.monotonic()
        result = await test_runner._exec_subprocess(
            name="held_hanging_child",
            cmd=[sys.executable, str(script)],
            cwd=str(tmp),
            env=dict(os.environ),
            timeout=FILE_TIMEOUT_S,
        )
        whole_call_s = time.monotonic() - called
    finally:
        await retire
        test_runner._load_admission = original
    hold_s = held_policy.longest_wait_s
    check(
        "the file was held longer than its own timeout",
        hold_s >= FILE_TIMEOUT_S,
        f"held {hold_s:.2f}s, timeout {FILE_TIMEOUT_S}s",
    )
    check(
        "it was stopped by its own timeout",
        result.error.startswith("TIMEOUT") and result.exit_code == -1,
        f"exit {result.exit_code} error={result.error[:80]!r}",
    )
    check(
        "which ran its whole length on the file's clock",
        result.elapsed_ms / 1000 >= FILE_TIMEOUT_S,
        f"elapsed {result.elapsed_ms:.0f}ms",
    )
    check(
        "and started only after the hold: the call lasted hold + timeout",
        whole_call_s >= hold_s + FILE_TIMEOUT_S,
        f"call {whole_call_s:.2f}s, hold {hold_s:.2f}s, timeout {FILE_TIMEOUT_S}s",
    )
    # The hold and the file's clock are two disjoint stretches of the one call,
    # so together they fit inside it; a clock that included the hold would
    # count it twice and overrun the call by the hold's length.
    check(
        "its elapsed time excludes the hold",
        result.elapsed_ms / 1000 + hold_s <= whole_call_s + _CLOCK_SLACK_S,
        f"elapsed {result.elapsed_ms:.0f}ms + hold {hold_s * 1000:.0f}ms "
        f"vs call {whole_call_s * 1000:.0f}ms",
    )
    check("the hold is on the run's counters", held_policy.held_back == 1)
    check(
        "and it was released by the other file ending",
        hold_s > 0.0 and blocker.returncode == 0,
        f"{hold_s:.2f}s",
    )


async def _main_async(tmp: Path) -> None:
    await _check_immediate_admissions()
    await _check_hold_then_admit()
    await _check_there_is_no_ceiling()
    await _check_release_spacing()
    _check_env_knob()
    await _check_hold_is_outside_the_file_timeout(tmp)


def main() -> int:
    tmp = _PROJECT / "logs" / f"runner_load_admission_{os.getpid()}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(_main_async(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
