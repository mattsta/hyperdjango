#!/usr/bin/env python3
"""Diff per-file test counts across two or more runner JSON summaries.

A full-suite total that moves by one at an identical tree means some file's
check count depends on the environment rather than on the code. The runner's
own summaries already record per-file counts, so the answer is a diff — this
prints exactly the files whose numbers differ, which is otherwise a manual
comparison of five hundred rows.

Run::

    uv run python scripts/diff_run_counts.py logs/test_runs/*_all.json
    uv run python scripts/diff_run_counts.py a.json b.json
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RunCounts:
    """One run's per-file pass/fail counts."""

    label: str
    total: int
    per_file: dict[str, tuple[int, int]]


def _load(path: Path) -> RunCounts:
    payload = json.loads(path.read_text())
    per_file: dict[str, tuple[int, int]] = {
        row["name"]: (int(row["passed"]), int(row["failed"]))
        for row in payload["files"]
    }
    total = int(payload["run"]["totals"]["tests_passed"])
    return RunCounts(label=path.stem, total=total, per_file=per_file)


def main(argv: list[str]) -> int:
    paths = [Path(p) for p in argv[1:]]
    if len(paths) < 2:
        print("need at least two runner JSON summaries", file=sys.stderr)
        return 2

    runs = [_load(p) for p in paths]
    for run in runs:
        print(f"{run.label}: {run.total} passed across {len(run.per_file)} files")

    names = set()
    for run in runs:
        names |= set(run.per_file)

    differing = 0
    for name in sorted(names):
        counts = [run.per_file.get(name) for run in runs]
        if len({c for c in counts}) == 1:
            continue
        differing += 1
        rendered = "  ".join(
            f"{run.label}={'absent' if c is None else f'{c[0]}/{c[0] + c[1]}'}"
            for run, c in zip(runs, counts, strict=True)
        )
        print(f"  {name:<45} {rendered}")

    print(f"\n{differing} file(s) differ between runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
