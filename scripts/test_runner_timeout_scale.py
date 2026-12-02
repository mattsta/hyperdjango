"""HYPER_TEST_TIMEOUT_SCALE lengthens every file's time budget, where it is enforced.

# hyper-test: unit
# hyper-test-concurrency: low

Run: uv run hyper-test runner_timeout_scale

Why: each file's budget is measured on a developer machine. A CI runner four
cores wide and oversubscribed runs them several times slower (a 37 s property
test passed the 180 s default there), and declaring a larger budget one file
per CI run is a run per file. The scale multiplies every budget at once.

What this proves:

* scaled_timeout: the scale multiplies; unset, unparseable or below 1 leaves
  the budget alone (the scale never shortens one);
* in a nested run, a stub that sleeps 3 s with a declared 2 s budget times
  out with no scale, and passes with a scale of 3 -- the budget the runner
  ENFORCES is the scaled one; and the scale is not passed on into the file's
  own environment (its own children keep the budgets they declare).

Peak RSS: ~150 MB (two nested runs of one stub).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from hyperdjango.test_runner import TIMEOUT_SCALE_ENV, scaled_timeout
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.dbslots import SLOTS_DIR_ENV
from hyperdjango.testkit.naming import (
    SCRIPTS_DIR_ENV,
    scratch_dir,
    stub_scripts_dir,
)

_PROJECT = Path(__file__).resolve().parent.parent
_SLOTS = scratch_dir("runner_timeout_scale_slots")
#: Markers assembled from parts so this file declares none of them itself.
_HASH = "# hyper-"
_STUB = f'''"""Sleeps past its declared budget unless the budget is scaled."""
{_HASH}test: unit
{_HASH}test-timeout: 2
import os
import time

from hyperdjango.testkit import check, finish, run_main


def main() -> bool:
    time.sleep(3)
    check("woke up", True)
    check(
        "the run's timeout scale is not in this file's environment",
        "{TIMEOUT_SCALE_ENV}" not in os.environ,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
'''


def _nested(scale: str | None) -> tuple[int, str]:
    stubs = stub_scripts_dir("runner_timeout_scale")
    stubs.mkdir(parents=True, exist_ok=True)
    (stubs / "test_zz_scale_sleeper.py").write_text(_STUB)
    # env-boundary: the nested runner inherits this run's environment plus
    # its own stub directory, slot pool and (maybe) the scale.
    env = {**os.environ, SCRIPTS_DIR_ENV: str(stubs), SLOTS_DIR_ENV: str(_SLOTS)}
    env.pop(TIMEOUT_SCALE_ENV, None)
    if scale is not None:
        env[TIMEOUT_SCALE_ENV] = scale
    done = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", "--no-log", "zz_scale_"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def main() -> bool:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(TIMEOUT_SCALE_ENV, None)
        check("unset: the budget as declared", scaled_timeout(180) == 180)
        for raw, want in (("3", 540), ("1.5", 270), ("0.5", 180), ("lots", 180)):
            os.environ[TIMEOUT_SCALE_ENV] = raw
            check(
                f"scale {raw!r}: {want} s (never shorter than declared)",
                scaled_timeout(180) == want,
                str(scaled_timeout(180)),
            )
    code, out = _nested(None)
    check(
        "unscaled, the stub past its 2 s budget is stopped (a timeout: exit -1)",
        code != 0 and "zz_scale_sleeper: 1 failures (exit -1)" in out,
        f"exit {code}: {out[-400:]}",
    )
    code, out = _nested("3")
    check(
        "scaled by 3, the same stub finishes inside its 6 s budget",
        code == 0 and "pass  zz_scale_sleeper" in out,
        f"exit {code}: {out[-400:]}",
    )
    (_PROJECT / "logs" / "test_runs" / "subprocess" / "zz_scale_sleeper.log").unlink(
        missing_ok=True
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
