#!/usr/bin/env python
"""Insert an ``# error-contract: <why>`` marker above named lines of a file.

The prover comment ``scripts/check_error_contract.py`` reads is a source
annotation, so annotating a batch of sites is a mechanical edit that has to
happen bottom-up or the line numbers it was given go stale halfway through.
This does that, once, correctly, at the indentation of the line it annotates.

Run: uv run python scripts/_mark_error_contract.py <file> <why> <line> [line...]
"""

from __future__ import annotations

import pathlib
import sys


def mark(path: pathlib.Path, why: str, linenos: list[int]) -> int:
    """Insert the marker above each 1-based line in ``linenos``. Returns count."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    inserted = 0
    for lineno in sorted(set(linenos), reverse=True):
        idx = lineno - 1
        if not 0 <= idx < len(lines):
            raise SystemExit(f"{path}: no line {lineno}")
        target = lines[idx]
        indent = target[: len(target) - len(target.lstrip())]
        lines.insert(idx, f"{indent}# error-contract: {why}\n")
        inserted += 1
    path.write_text("".join(lines), encoding="utf-8")
    return inserted


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(__doc__)
        return 2
    path = pathlib.Path(argv[1])
    why = argv[2]
    count = mark(path, why, [int(a) for a in argv[3:]])
    print(f"{path}: {count} marker(s) inserted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
