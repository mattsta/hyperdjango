#!/usr/bin/env python3
"""List the totals of every runner JSON summary, newest first.

Companion to ``diff_run_counts.py``: finding the two runs worth diffing means
first seeing which totals moved and by how much.

Run::

    uv run python scripts/list_run_totals.py [glob-or-dir ...]
"""

# hyper-test-scans: scratch

from __future__ import annotations

import json
import sys
from pathlib import Path

_DEFAULT = Path("logs/test_runs")


def main(argv: list[str]) -> int:
    roots = [Path(a) for a in argv[1:]] or [_DEFAULT]
    paths: list[Path] = []
    for root in roots:
        paths.extend(sorted(root.glob("*_all.json")) if root.is_dir() else [root])

    for path in sorted(paths, reverse=True):
        payload = json.loads(path.read_text())
        run = payload["run"]
        totals = run["totals"]
        print(
            f"{path.stem:<28} {totals['tests_passed']:>6} passed "
            f"{totals['tests_failed']:>3} failed  "
            f"{totals['files_passed']:>3}/{totals['files_passed'] + totals['files_failed']:<3} files  "
            f"{run['duration_s']:>7.1f}s  {run['started']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
