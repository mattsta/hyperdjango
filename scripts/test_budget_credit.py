# hyper-test: unit
"""A file's budget is extended by the watched, progressing work it credits.

What was wrong. The runner stops a file when its wall-clock budget runs out
(240 s for an e2e file). ``e2e_metering_api`` provisions its service twice, and
in a Debug full run held at the runner's load limit each ``hyper setup`` took
about 100 s — 4 s alone — spread evenly over its 166 statements, every one of
them progressing (the setup watcher, which stops a setup only after a silent
bound, accepted both). The budget counted that accepted progress as if the
file had hung and killed it while its second server was booting.

What the fix is. A watched step that ends having made progress
(``hyper_setup``) appends its elapsed seconds to the file named by
``HYPER_TEST_BUDGET_CREDIT``, and the runner's deadline for that file is its
budget plus the credit, re-read while it waits.

What this proves, by condition only:

1. ``credit_budget`` writes nothing outside the runner, appends one line per
   call inside it, and ``read_budget_credit`` sums them, ignoring a line that
   is not a positive finite number.
2. With a budget of zero and no credit, the runner's wait raises at once for a
   file that has not finished; with a budget of zero and credit, the same wait
   returns the file's result when it finishes — the credit, not the budget,
   kept it alive.
3. The credit accrues while the step progresses (``LiveCredit``), at
   instants the test gives it: under one credit step nothing is written, a
   step's worth is written at once, a stall credits the progress seen and not
   the silence after it, and a step that ends is credited to its end. An
   attempt credited only when it ended left one long setup exposed: four
   marketplace files were stopped at their budget inside setups the watcher
   had accepted as progressing, because the attempt had not ended yet.
4. A real watched attempt (``_run_once`` on a stand-in child that writes
   progress lines) sees its credit reach the budget file WHILE it is still
   running: the child exits 0 only once it finds credit there.

Peak RSS: about 40 MB; nothing here builds a large input.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from hyperdjango.setup_progress import SETUP_PROGRESS_ENV
from hyperdjango.test_runner import _await_within_budget
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.budgetcredit import (
    BUDGET_CREDIT_ENV,
    LIVE_CREDIT_STEP_S,
    LiveCredit,
    credit_budget,
    read_budget_credit,
)
from hyperdjango.testkit.dbsetup import _run_once
from hyperdjango.testkit.stallwatch import scratch_path

#: The stand-in child's pace: a progress line each step, so the watcher keeps
#: seeing progress; its line limit is far more steps than one live-credit
#: interval needs, so reaching it means the credit never came.
CHILD_STEP_S = 0.05
CHILD_MAX_STEPS = int(60 * LIVE_CREDIT_STEP_S / CHILD_STEP_S)
#: The watcher's no-progress bound for the stand-in: many child steps long.
CHILD_STALL_S = 30.0


def _set_credit_env(value: str | None) -> str | None:
    # env-boundary: the runner's contract with its files is the subject here.
    previous = os.environ.get(BUDGET_CREDIT_ENV)
    if value is None:
        os.environ.pop(BUDGET_CREDIT_ENV, None)
    else:
        os.environ[BUDGET_CREDIT_ENV] = value
    return previous


def test_credit_round_trip() -> None:
    print("\n── credit is written only inside the runner, and summed ──")
    path = scratch_path("budget_credit_test_")
    previous = _set_credit_env(None)
    try:
        credit_budget(5.0)
        check("outside the runner nothing is written", path.read_text() == "")
        _set_credit_env(str(path))
        credit_budget(1.5)
        credit_budget(2.25)
        credit_budget(0.0)
        credit_budget(-3.0)
        with path.open("a", encoding="ascii") as f:
            f.write("nan\ninf\nnot-a-number\n")
        check(
            "one line per positive credit, summed; junk credits nothing",
            read_budget_credit(path) == 3.75,
            f"{read_budget_credit(path)} from {path.read_text()!r}",
        )
    finally:
        _set_credit_env(previous)
        path.unlink(missing_ok=True)
    check("a missing file credits nothing", read_budget_credit(path) == 0.0)


async def _deadline_follows_credit() -> None:
    print("\n── the runner's deadline is the budget plus the credit ──")
    path = scratch_path("budget_credit_wait_")
    try:
        loop = asyncio.get_running_loop()
        pending: asyncio.Future[tuple[bytes, bytes, int]] = loop.create_future()
        refused = False
        try:
            await _await_within_budget(
                pending, start=time.perf_counter(), timeout=0, credit_path=path
            )
        except TimeoutError:
            refused = True
        check("no budget and no credit: an unfinished file is out of time", refused)

        path.write_text("600\n", encoding="ascii")
        finishing: asyncio.Future[tuple[bytes, bytes, int]] = loop.create_future()
        loop.call_soon(finishing.set_result, (b"out", b"err", 0))
        result = await _await_within_budget(
            finishing, start=time.perf_counter(), timeout=0, credit_path=path
        )
        check(
            "no budget but credit: the file is waited for and its result kept",
            result == (b"out", b"err", 0),
            repr(result),
        )
        pending.cancel()
    finally:
        path.unlink(missing_ok=True)


def test_live_credit_arithmetic() -> None:
    print("\n── live credit: progress is credited as it is seen, silence is not ──")
    path = scratch_path("budget_credit_live_")
    previous = _set_credit_env(str(path))
    try:
        credit = LiveCredit(credited_until=100.0, step_s=1.0)
        credit.progressed(100.25)
        check(
            "under one step of progress nothing is written yet", path.read_text() == ""
        )
        credit.progressed(101.5)
        check(
            "a step of progress is credited while the work still runs",
            read_budget_credit(path) == 1.5 and credit.credited_until == 101.5,
            f"{read_budget_credit(path)} until {credit.credited_until}",
        )
        credit.progressed(101.75)
        credit.stalled()
        check(
            "a stall credits the progress seen, not the silence that ended it",
            read_budget_credit(path) == 1.75 and credit.credited_s == 1.75,
            f"{read_budget_credit(path)}",
        )
        done = LiveCredit(credited_until=10.0, step_s=1.0)
        done.progressed(10.5)
        done.finished(12.0)
        check(
            "a step that ends without a stall is credited to its end",
            done.credited_s == 2.0,
            f"{done.credited_s}",
        )
    finally:
        _set_credit_env(previous)
        path.unlink(missing_ok=True)


# A stand-in for `hyper setup`: it writes a progress line, then looks at the
# budget-credit file, until it finds credit there — which can only have been
# written by the watcher WHILE this child is still running — and exits 0. It
# exits 3 if it reaches its line limit without seeing any.
_CHILD = f"""
import os, sys, time
progress = os.open(os.environ[{SETUP_PROGRESS_ENV!r}], os.O_WRONLY | os.O_APPEND)
credit = os.environ[{BUDGET_CREDIT_ENV!r}]
for step in range({CHILD_MAX_STEPS}):
    os.write(progress, f"step {{step}}\\n".encode())
    if os.path.exists(credit) and os.path.getsize(credit) > 0:
        sys.exit(0)
    time.sleep({CHILD_STEP_S})
sys.exit(3)
"""


def test_credit_arrives_while_the_attempt_runs() -> None:
    print("\n── a watched attempt's credit reaches the runner before it exits ──")
    path = scratch_path("budget_credit_attempt_")
    path.unlink()
    previous = _set_credit_env(str(path))
    try:
        run = _run_once(
            [sys.executable, "-c", _CHILD],
            stall_s=CHILD_STALL_S,
            env=dict(os.environ),
            cwd=Path.cwd(),
        )
        check(
            "the attempt saw its own credit before it ended",
            run.returncode == 0 and not run.stalled,
            f"rc={run.returncode} stalled={run.stalled} output={run.output[-300:]!r}",
        )
        check(
            "the whole attempt is credited once it ends",
            read_budget_credit(path) > 0,
            f"{read_budget_credit(path)}",
        )
    finally:
        _set_credit_env(previous)
        path.unlink(missing_ok=True)


def main() -> bool:
    test_credit_round_trip()
    asyncio.run(_deadline_follows_credit())
    test_live_credit_arithmetic()
    test_credit_arrives_while_the_attempt_runs()
    return finish()


if __name__ == "__main__":
    run_main(main)
