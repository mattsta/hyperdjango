"""--skip-exclusive and --only-exclusive split the suite into two stages, exactly.

# hyper-test: unit

Run: uv run hyper-test runner_exclusive_stage

Why: the exclusive lane (files that measure the machine, run one at a time
with the whole host) ran serially in front of every CI suite -- ~13 minutes
before anything else started. CI now runs it as a job of its own beside the
suite: the suite with --skip-exclusive, the lane with --only-exclusive. A file
that fell between the two would silently never run on CI, and one in both
would run twice; so this lists all three selections and proves:

* the two stages share no file;
* together they are exactly the full selection;
* every file --only-exclusive lists declares the exclusive lane, and the
  stage is not empty;
* asking for both at once is refused (exit 2), never "run nothing".

Peak RSS: ~150 MB (three listing runs of the runner).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

_PROJECT = Path(__file__).resolve().parent.parent
#: One listed entry: two spaces, the name, then its bracketed kind (scripts)
#: or its path (pytest suites).
_ENTRY = re.compile(r"^  (?P<name>\S+)\s+(?:\[|tests/|services/)")
_EXCLUSIVE_MARKER = "# hyper-test-" + "concurrency: exclusive"


def _listed(*flags: str) -> tuple[int, set[str]]:
    done = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", "--list", "--no-log", *flags],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    names = {
        m["name"] for line in done.stdout.splitlines() if (m := _ENTRY.match(line))
    }
    return done.returncode, names


def _declares_exclusive(name: str) -> bool:
    path = _PROJECT / "scripts" / f"{name}.py"
    return path.is_file() and _EXCLUSIVE_MARKER in path.read_text(encoding="utf-8")


def main() -> bool:
    _, full = _listed()
    _, rest = _listed("--skip-exclusive")
    _, lane = _listed("--only-exclusive")
    check("the full listing is not empty", bool(full), str(len(full)))
    check("the two stages share no file", not (rest & lane), str(sorted(rest & lane)))
    check(
        "together the two stages are exactly the full selection",
        rest | lane == full,
        f"missing {sorted(full - (rest | lane))[:10]}, extra {sorted((rest | lane) - full)[:10]}",
    )
    scripts_in_lane = {n for n in lane if not n.startswith(("pytest:", "tests/"))}
    check("the exclusive stage is not empty", bool(scripts_in_lane))
    not_exclusive = [n for n in scripts_in_lane if not _declares_exclusive(n)]
    check(
        "every script the exclusive stage lists declares the exclusive lane",
        not not_exclusive,
        str(not_exclusive),
    )
    code, both = _listed("--skip-exclusive", "--only-exclusive")
    check(
        "both flags at once are refused, not 'run nothing'",
        code == 2 and not both,
        f"exit {code}, {len(both)} listed",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
