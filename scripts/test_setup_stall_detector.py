"""``hyper_setup`` stops a setup that has stalled, never one that is slow.

Run: uv run hyper-test setup_stall_detector

What was wrong: ``testkit.hyper_setup`` bounded each ``hyper setup`` attempt by
a total wall-clock ceiling (a share of the calling file's budget: 76 s, then
50 s on the retry). In a full release-build run every hyperticket and
hypernews file failed with ``killed at its 76s ceiling inside database.py`` /
``attempt 2: 51.5s, killed at 50s ceiling``: the evidence the helper itself
collected at the kill showed the setup's backend ``active`` in a DDL batch two
seconds old, with no lock waits — slow under full-suite load, and still
moving. A ceiling can only be too short for a slow setup or too long for a
stuck one; it cannot tell the two apart.

The fix: ``hyper setup`` writes one line per step to the file named by
``HYPER_SETUP_PROGRESS`` when (and only when) it is set — each phase, and each
statement as it is sent, through the database's ``execute_wrapper`` — and the
helper stops an attempt only after that file has not grown for the
no-progress bound, keeping the named ``HyperSetupError`` with the last step it
reported, the frame it was stopped inside and what the database was doing.

What this file proves:

* a setup that reports a step every 0.2 s and runs for 8 s — well past a 3 s
  bound — is never stopped, and succeeds;
* a setup that reports two steps and then goes silent is stopped after the
  bound, both attempts, with ``HyperSetupError`` naming the second step as
  the last one and the Python frame it was parked in;
* the real ``hyper setup`` writes its steps when asked — the app it loads, the
  connection, every DROP/CREATE statement, the seed — and nothing when not.

The fake setups are a stand-in ``uv`` on the child's ``PATH``, so the helper
under test runs its real argv, watch, abort and retry.

Peak RSS from the run JSON: 243 MB (the file, its fake setups, one real
`hyper setup`).
"""

# hyper-test: db_isolated

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from hyperdjango.setup_progress import SETUP_PROGRESS_ENV, SetupProgress
from hyperdjango.testkit import (
    HyperSetupError,
    SetupFailureKind,
    check,
    file_budget_seconds,
    finish,
    hyper_setup,
    run_main,
    scratch_dir,
)
from hyperdjango.testkit.dbsetup import ATTEMPTS, PROJECT_ROOT

_WORK = scratch_dir("setup_stall_detector")
_BIN = _WORK / "bin"

#: The no-progress bound the fakes run under, and the fakes' pace: a step
#: every 0.2 s is fifteen times inside the bound.
_STALL_S = 3.0
_SLOW_STEPS = 40
_SLOW_STEP_S = 0.2

_MODE_ENV = "FAKE_SETUP_MODE"
_DONE_ENV = "FAKE_SETUP_DONE"

#: A stand-in for ``uv run hyper setup ...`` that reports steps the way the
#: real command does. ``slow``: forty steps, 0.2 s apart, then exit 0.
#: ``stall``: two steps, then parked until killed.
_FAKE_UV = """#!{python}
import os
import time


def report(line):
    with open(os.environ["{progress_env}"], "a") as progress:
        progress.write(line + "\\n")


def parked_after_two_steps():
    time.sleep(600)


mode = os.environ["{mode_env}"]
if mode == "slow":
    for n in range({steps}):
        report(f"step {{n + 1}} of the slow fake")
        time.sleep({step_s})
    with open(os.environ["{done_env}"], "w") as done:
        done.write("done")
else:
    report("step 1 of the stalling fake")
    report("step 2 of the stalling fake")
    parked_after_two_steps()
"""


def _install_fake_uv() -> None:
    _BIN.mkdir(parents=True, exist_ok=True)
    fake = _BIN / "uv"
    fake.write_text(
        _FAKE_UV.format(
            python=sys.executable,
            progress_env=SETUP_PROGRESS_ENV,
            mode_env=_MODE_ENV,
            done_env=_DONE_ENV,
            steps=_SLOW_STEPS,
            step_s=_SLOW_STEP_S,
        )
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)


def _fake_env(mode: str, done: Path) -> dict[str, str]:
    # env-boundary: the child's environment, with the stand-in `uv` first on
    # its PATH and the mode it plays.
    return {
        **os.environ,
        "PATH": f"{_BIN}{os.pathsep}{os.environ.get('PATH', '')}",
        _MODE_ENV: mode,
        _DONE_ENV: str(done),
    }


def _check_slow_setup_is_never_stopped() -> None:
    done = _WORK / "slow.done"
    started = time.monotonic()
    try:
        hyper_setup("fake.app:app", stall=_STALL_S, env=_fake_env("slow", done))
    except HyperSetupError as exc:
        check("a slow, progressing setup succeeds", False, str(exc))
        return
    elapsed = time.monotonic() - started
    check("a slow, progressing setup succeeds", True)
    check(
        "it ran to its end (the fake wrote its completion mark)",
        done.read_text() == "done" if done.exists() else False,
    )
    check(
        "and it ran well past the no-progress bound without being stopped",
        elapsed >= 2 * _STALL_S,
        f"{elapsed:.1f}s against a {_STALL_S:.0f}s bound",
    )


def _check_stalled_setup_is_stopped_by_name() -> None:
    done = _WORK / "stall.done"
    try:
        hyper_setup("fake.app:app", stall=_STALL_S, env=_fake_env("stall", done))
    except HyperSetupError as exc:
        failure = exc.failure
        check("a stalled setup raises HyperSetupError", True)
        check(
            "classified as stalled, every attempt",
            failure.kind is SetupFailureKind.STALLED
            and len(failure.attempts) == ATTEMPTS
            and all(a.stalled for a in failure.attempts),
            repr(failure.attempts),
        )
        check(
            "each attempt reported its two steps and was stopped at the second",
            all(
                a.progress_marks == 2
                and a.last_progress == "step 2 of the stalling fake"
                for a in failure.attempts
            ),
            repr([(a.progress_marks, a.last_progress) for a in failure.attempts]),
        )
        check(
            "no attempt was stopped before the bound of silence had passed",
            all(a.elapsed_s >= _STALL_S for a in failure.attempts),
            repr([round(a.elapsed_s, 2) for a in failure.attempts]),
        )
        message = str(exc)
        check(
            "the error names the last step and the frame it was parked in",
            "The last step it reported: step 2 of the stalling fake" in message
            and "parked_after_two_steps" in message,
            message,
        )
        check("the stalled fake never finished", not done.exists())
    else:
        check("a stalled setup raises HyperSetupError", False, "no exception")


#: A service small enough that provisioning it is a sub-second operation on a
#: quiet machine.
_LIVE_APP = "services.cms_lite.app:app"
_LIVE_SEED = "services.cms_lite.seed:run"


def _check_real_setup_reports_its_steps() -> None:
    progress = _WORK / "live.progress"
    progress.unlink(missing_ok=True)
    progress.touch()
    # env-boundary: the real command, asked for its progress by name.
    env = {**os.environ, SETUP_PROGRESS_ENV: str(progress)}
    done = subprocess.run(
        ["uv", "run", "hyper", "setup", "--app", _LIVE_APP, "--drop", "--yes"]
        + ["--seed", _LIVE_SEED],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        # The file's own budget is the backstop; the subject here is what the
        # command writes, not how long it takes.
        timeout=file_budget_seconds() / 2,
        check=False,
    )
    if not check(
        "hyper setup provisions the live app", done.returncode == 0, done.stdout[-800:]
    ):
        return
    lines = progress.read_text().splitlines()
    check(
        "the first step names the app it loads",
        bool(lines) and lines[0] == f"loading {_LIVE_APP}",
        repr(lines[:2]),
    )
    check("the connection is a step", "connected" in lines, repr(lines[:4]))
    statements = [line for line in lines if line.startswith("sql ")]
    check(
        "every table drop and create is reported as it is sent",
        any("DROP TABLE" in line for line in statements)
        and any("CREATE TABLE" in line for line in statements),
        repr(statements[:5]),
    )
    check(
        "the seed is a step, followed by its statements",
        f"seed {_LIVE_SEED}" in lines
        and lines.index(f"seed {_LIVE_SEED}") < len(lines) - 1,
        repr(lines[-3:]),
    )
    check(
        "no step is longer than one bounded line",
        all(len(line) <= 200 for line in lines),
        str(max((len(line) for line in lines), default=0)),
    )


def _check_no_progress_without_the_variable() -> None:
    # env-boundary: the variable's absence is the subject.
    saved = os.environ.pop(SETUP_PROGRESS_ENV, None)
    try:
        check(
            "without the variable the command opens no progress file",
            SetupProgress.from_environment() is None,
        )
    finally:
        if saved is not None:
            os.environ[SETUP_PROGRESS_ENV] = saved


def main() -> bool:
    shutil.rmtree(_WORK, ignore_errors=True)
    _WORK.mkdir(parents=True, exist_ok=True)
    try:
        _install_fake_uv()
        _check_slow_setup_is_never_stopped()
        _check_stalled_setup_is_stopped_by_name()
        _check_real_setup_reports_its_steps()
        _check_no_progress_without_the_variable()
    finally:
        shutil.rmtree(_WORK, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
