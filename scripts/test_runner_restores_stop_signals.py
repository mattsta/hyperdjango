"""A runner launched with Ctrl-C blocked or ignored still stops on it, and so does
everything it starts.

Run: uv run hyper-test runner_restores_stop_signals

What was wrong, in both closing full runs (release and ReleaseSafe): two files
failed that pass alone. ``runner_stops_every_process`` sent SIGINT to a nested
runner, which printed nothing more and was still running 180 s later;
``graceful_shutdown`` sent SIGINT to a server, which shut down exactly 30 s
later — the moment the test gave up and sent SIGTERM. Both reproduce alone,
exactly, when the outer ``hyper-test`` is started with SIGINT BLOCKED in its
signal mask: the mask survives ``exec`` into every file, every nested runner,
every ``AppRunner`` server, so the signal sat pending in processes that never
unblock it (the native server's own ``sigaction`` cannot receive a blocked
signal). Started with SIGINT IGNORED instead, the nested runner hangs the same
way — a Python process that starts with SIGINT ignored installs no
``KeyboardInterrupt`` and ``asyncio.run`` no Ctrl-C handler. Nothing in the
runner set either; they came from how the run was launched, and the runner
passed them on to everything.

The fix (``procsignal.take_stop_signals``, called first in the
runner's ``main``): the runner clears its signal mask and gives SIGINT and
SIGTERM back their default meaning if they arrived ignored, before it starts
anything; it says what it found in the transcript and in the run summary
(``run.inherited_signals``).

What this file proves, with a launcher that blocks SIGINT and ignores SIGINT
and SIGTERM before exec'ing its command:

* the launcher really leaves that state behind (read by the process it execs);
* ``take_stop_signals`` reports it, and a child started afterwards has an empty
  mask, ``KeyboardInterrupt`` for SIGINT and the default for SIGTERM;
* a nested runner started through the launcher, over a stub that sleeps,
  exits with 128 + SIGINT when sent SIGINT, and its transcript names what it
  restored.

Peak RSS from the run JSON: 122 MB (the file and one nested runner over a stub).
"""

# hyper-test-scans: scratch

# hyper-test: unit
# hyper-test-timeout: 300
# hyper-test-concurrency: low

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    scratch_dir,
    stub_scripts_dir,
    wait_until,
)

_PROJECT = Path(__file__).resolve().parent.parent
_LOGS = _PROJECT / "logs"
_SUBPROC_DIR = _LOGS / "test_runs" / "subprocess"
_WORK = scratch_dir("runner_restores_stop_signals")
#: The stub's kind marker, assembled from parts so this file declares one.
_STUB_KIND = "# hyper-" + "test: unit"

#: How long the stub gets to start inside the nested run, and how long the
#: signalled nested runner gets to exit. Deadlines for a condition, not
#: timings: a runner that ignores the signal never exits at all.
_START_DEADLINE_S = 120.0
_EXIT_DEADLINE_S = 120.0

#: Blocks SIGINT and ignores SIGINT and SIGTERM, then becomes its command —
#: the state a launcher can hand a run (a non-interactive shell's `cmd &`
#: ignores SIGINT; a supervisor can start its children with signals blocked).
_LAUNCHER = """\
import os
import signal
import sys

signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGINT])
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.execv(sys.argv[1], sys.argv[1:])
"""

#: Prints this process's own SIGINT / SIGTERM dispositions and mask.
_STATE = """\
import json
import signal


def state():
    def name(handler):
        if handler is signal.default_int_handler:
            return "KeyboardInterrupt"
        if handler is signal.Handlers.SIG_IGN:
            return "ignored"
        if handler is signal.Handlers.SIG_DFL:
            return "default"
        return "caught"

    return {
        "SIGINT": name(signal.getsignal(signal.SIGINT)),
        "SIGTERM": name(signal.getsignal(signal.SIGTERM)),
        "blocked": sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK, [])),
    }
"""

#: Reads the state the launcher left, takes the stop signals back, and starts
#: a child that reports the state it inherited.
_PROBE = (
    _STATE
    + """
import subprocess
import sys

from hyperdjango.procsignal import take_stop_signals

if sys.argv[1:] == ["--child"]:
    print(json.dumps(state()))
    sys.exit(0)

before = state()
report = take_stop_signals()
child = subprocess.run(
    [sys.executable, __file__, "--child"], capture_output=True, text=True, check=True
)
print(
    json.dumps(
        {
            "before": before,
            "blocked": list(report.blocked),
            "ignored": list(report.ignored),
            "child": json.loads(child.stdout),
        }
    )
)
"""
)


def _stub_source(marker: Path) -> str:
    return f'''"""Sleeps until the nested runner is stopped.

{_STUB_KIND}
"""

import time
from pathlib import Path

Path({str(marker)!r}).write_text("started")
time.sleep(3600)
'''


def _write(name: str, source: str) -> Path:
    path = _WORK / name
    path.write_text(source)
    return path


def check_take_stop_signals(launcher: Path) -> None:
    probe = _write("probe.py", _PROBE)
    done = subprocess.run(
        [sys.executable, str(launcher), sys.executable, str(probe)],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    check("the probe ran", done.returncode == 0, done.stderr[-500:])
    if done.returncode != 0:
        return
    seen = json.loads(done.stdout)
    before = seen["before"]
    check(
        "the launcher leaves SIGINT blocked and both stop signals ignored",
        before["SIGINT"] == "ignored"
        and before["SIGTERM"] == "ignored"
        and int(signal.SIGINT) in before["blocked"],
        str(before),
    )
    check(
        "take_stop_signals reports SIGINT blocked",
        seen["blocked"] == ["SIGINT"],
        str(seen["blocked"]),
    )
    check(
        "and both stop signals ignored",
        seen["ignored"] == ["SIGINT", "SIGTERM"],
        str(seen["ignored"]),
    )
    child = seen["child"]
    check(
        "a child started afterwards blocks nothing",
        child["blocked"] == [],
        str(child),
    )
    check(
        "and takes SIGINT as KeyboardInterrupt, SIGTERM at its default",
        child["SIGINT"] == "KeyboardInterrupt" and child["SIGTERM"] == "default",
        str(child),
    )


def check_nested_runner_stops(launcher: Path) -> None:
    marker = _WORK / "started"
    stubs = stub_scripts_dir("runner_restores_stop_signals")
    stubs.mkdir(parents=True, exist_ok=True)
    stem = "test_zz_stop_signals"
    stub = stubs / f"{stem}.py"
    stub.write_text(_stub_source(marker))
    log_path = _LOGS / "runner_restores_stop_signals_nested.log"
    # env-boundary: the nested runner inherits this run's environment (host
    # lock, drop ledger, port offset) plus the stub directory.
    env = {**os.environ, SCRIPTS_DIR_ENV: str(stubs)}
    try:
        with log_path.open("wb") as log:
            runner = subprocess.Popen(
                [
                    sys.executable,
                    str(launcher),
                    sys.executable,
                    "-m",
                    "hyperdjango.test_runner",
                    stem,
                ],
                cwd=_PROJECT,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            try:
                # Ends on the stub's marker, or on the runner exiting without
                # ever starting it; a TimeoutError is the third outcome.
                with contextlib.suppress(TimeoutError):
                    wait_until(
                        lambda: marker.exists() or runner.poll() is not None,
                        _START_DEADLINE_S,
                        desc="the stub starts",
                    )
                started = marker.exists()
                check("the nested runner started its file", started, f"see {log_path}")
                if not started:
                    return
                runner.send_signal(signal.SIGINT)
                try:
                    code = runner.wait(timeout=_EXIT_DEADLINE_S)
                except subprocess.TimeoutExpired:
                    check("the nested runner exits on SIGINT", False, f"see {log_path}")
                    return
                check(
                    "the nested runner exits on SIGINT with 128 + SIGINT",
                    code == 128 + signal.SIGINT,
                    f"exit {code}",
                )
            finally:
                if runner.poll() is None:
                    runner.kill()
                    runner.wait(timeout=30)
        transcript = log_path.read_text(errors="replace")
        check(
            "its transcript names what it restored",
            "stop signals blocked: SIGINT; ignored: SIGINT, SIGTERM" in transcript,
            f"see {log_path}",
        )
    finally:
        stub.unlink(missing_ok=True)
        stubs.rmdir()
        marker.unlink(missing_ok=True)
        (_SUBPROC_DIR / f"{stem.removeprefix('test_')}.log").unlink(missing_ok=True)


def main() -> bool:
    _WORK.mkdir(parents=True, exist_ok=True)
    launcher = _write("launcher.py", _LAUNCHER)
    try:
        check_take_stop_signals(launcher)
        check_nested_runner_stops(launcher)
    finally:
        for leftover in _WORK.iterdir():
            leftover.unlink()
        _WORK.rmdir()
    return finish()


if __name__ == "__main__":
    run_main(main)
