#!/usr/bin/env python3
"""Run one test file repeatedly and report which check NAMES come and go.

A per-file count that moves between runs at an identical tree means some check
is conditional on something environmental. The count alone does not say which;
the set of emitted check names does. This runs a file N times, collects the
``PASS``/``FAIL`` lines it prints, and prints the names that are not present in
every run.

Run::

    uv run python scripts/diff_check_names.py scripts/test_signing.py --runs 6
"""

from __future__ import annotations

import argparse
import collections
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_LINE = re.compile(r"^\s{2}(?:PASS|FAIL|ok)\s+(.*?)(?:\s+—.*)?$")


def names_of(path: Path) -> list[str]:
    proc = subprocess.run(
        [sys.executable, str(path)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=600,
    )
    out: list[str] = []
    for line in proc.stdout.splitlines():
        match = _LINE.match(line)
        if match:
            out.append(match.group(1).strip())
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--runs", type=int, default=6)
    args = ap.parse_args()

    path = Path(args.path).resolve()
    runs = [names_of(path) for _ in range(args.runs)]
    for index, names in enumerate(runs):
        print(f"run {index}: {len(names)} checks")

    seen = collections.Counter()
    for names in runs:
        seen.update(set(names))
    unstable = sorted(n for n, count in seen.items() if count != len(runs))

    if not unstable:
        print("\nevery check name appeared in every run")
    else:
        print(f"\n{len(unstable)} check name(s) not present in every run:")
        for name in unstable:
            print(f"  [{seen[name]}/{len(runs)} runs] {name}")

    # A name can be stable while its MULTIPLICITY moves (a check inside a loop
    # whose length varies), which the set comparison above cannot see.
    for index, names in enumerate(runs):
        counts = collections.Counter(names)
        dupes = {n: c for n, c in counts.items() if c > 1}
        if dupes:
            print(f"run {index} repeats: {dupes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
