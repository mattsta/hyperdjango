"""--fail-fast stops the run at the first failed file.

Run: uv run hyper-test runner_fail_fast

Why: a full suite takes about ninety minutes on CI, and a run with a defect in
its first minute still spent the other eighty-nine before anyone saw it.
``hyper-test --fail-fast`` ends the run when a file fails: nothing more
starts, every file still running is stopped through its own stop path (its
whole process tree killed, as a Ctrl-C does), and the run exits non-zero
saying which file stopped it.

What this proves, over a nested run of three stub files: two that start and
then sleep far longer than this file is allowed to run, and one that fails as
soon as both sleepers are up:

* the nested run exits non-zero, before either sleeper could have finished
  (neither wrote its "finished" marker);
* both sleepers' processes are gone when it has exited;
* its transcript names the file that stopped it.

Peak RSS: ~200 MB (a nested runner and three small interpreters).
"""

# hyper-test: unit
# hyper-test-timeout: 300
# hyper-test-concurrency: low

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from hyperdjango.procsignal import process_alive
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.dbslots import SLOTS_DIR_ENV
from hyperdjango.testkit.naming import (
    SCRIPTS_DIR_ENV,
    scratch_dir,
    stub_scripts_dir,
)

_PROJECT = Path(__file__).resolve().parent.parent
_LOGS = _PROJECT / "logs"
#: A private slot pool for the nested run.
_SLOTS = scratch_dir("runner_fail_fast_slots")
#: Markers assembled from parts so this file declares none of them itself.
_KIND = "# hyper-" + "test: unit"
#: Longer than this file's own timeout: a sleeper that finishes means the run
#: did not stop it.
_SLEEP_S = 900
#: How long the nested run may take to start its files, fail and stop.
_EXIT_DEADLINE_S = 240.0
_SLEEPERS = ("a", "b")


def _sleeper_source(work: Path, label: str) -> str:
    return f'''"""A file that starts and then outlives the run."""
{_KIND}
import os
import re
import time
from pathlib import Path

work = Path({str(work)!r})
(work / "sleeper_{label}.started").write_text(str(os.getpid()))
time.sleep({_SLEEP_S})
(work / "sleeper_{label}.finished").write_text("finished")
'''


def _failer_source(work: Path) -> str:
    markers = [f"sleeper_{label}.started" for label in _SLEEPERS]
    return f'''"""A file that fails once both sleepers are running."""
{_KIND}
import time
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

work = Path({str(work)!r})


def main() -> bool:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not all(
        (work / name).exists() for name in {markers!r}
    ):
        time.sleep(0.05)
    check("this file fails on purpose", False, "the defect a fail-fast run stops at")
    return finish()


if __name__ == "__main__":
    run_main(main)
'''


def main() -> bool:
    work = scratch_dir("runner_fail_fast")
    work.mkdir(parents=True, exist_ok=True)
    stubs = stub_scripts_dir("runner_fail_fast")
    stubs.mkdir(parents=True, exist_ok=True)
    for label in _SLEEPERS:
        (stubs / f"test_zz_ff_sleeper_{label}.py").write_text(
            _sleeper_source(work, label)
        )
    (stubs / "test_zz_ff_fails.py").write_text(_failer_source(work))
    log_path = _LOGS / "runner_fail_fast_nested.log"
    # env-boundary: the nested runner inherits this run's environment (host
    # lock, drop ledger, port offset) plus its own stub directory and slots.
    env = {**os.environ, SCRIPTS_DIR_ENV: str(stubs), SLOTS_DIR_ENV: str(_SLOTS)}
    with log_path.open("wb") as log:
        runner = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "hyperdjango.test_runner",
                "--fail-fast",
                "--no-log",
                "zz_ff_",
            ],
            cwd=_PROJECT,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            code = runner.wait(timeout=_EXIT_DEADLINE_S)
        except subprocess.TimeoutExpired:
            runner.kill()
            code = runner.wait(timeout=30)
            check("the nested run stopped on its own", False, f"killed; see {log_path}")
    (_LOGS / "test_runs" / "subprocess" / "zz_ff_fails.log").unlink(missing_ok=True)
    transcript = log_path.read_text(errors="replace")
    tail = transcript[-3000:]
    check("the nested run exits non-zero", code not in (0, None), f"exit {code}")
    finished = [
        label for label in _SLEEPERS if (work / f"sleeper_{label}.finished").exists()
    ]
    check("no sleeper ran to its end", not finished, str(finished))
    started = {
        label: int((work / f"sleeper_{label}.started").read_text())
        for label in _SLEEPERS
        if (work / f"sleeper_{label}.started").exists()
    }
    check("both sleepers had started", len(started) == len(_SLEEPERS), tail)
    alive = [label for label, pid in started.items() if process_alive(pid)]
    check("both sleepers' processes are gone once the run exits", not alive, tail)
    check(
        "the transcript names the file that stopped the run",
        "--fail-fast: zz_ff_fails failed" in transcript,
        tail,
    )
    check(
        "its result line says how far the run had got: the first of three",
        re.search(r"FAIL  zz_ff_fails .*\[1/3 \(33%\), ", transcript) is not None,
        tail,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
