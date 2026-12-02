"""
Shrink a leaking template to the smallest source that still leaks.

`bisect_compile_leak.py` walks a hand-written ladder, which only finds leaks in
constructs someone thought to list. When a real template leaks and every ladder
row is clean, the construct is one nobody guessed — so reduce the template
itself instead: repeatedly delete chunks, keep any deletion that still compiles
and still leaks, and stop when nothing more can go.

What survives is a minimal reproduction, usually small enough to read.

Usage:
    uv run --no-sync python scripts/reduce_compile_leak.py <template.jinja>
    uv run --no-sync python scripts/reduce_compile_leak.py --worst
"""

import argparse
import sys
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
)

CORPUS = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "chat_templates"
    / "templates_top"
)


def drift(source: str, repeats: int = 30) -> float:
    """Bytes retained per compile-then-drop cycle; <=0 when clean."""
    try:
        for _ in range(3):
            settle = _template_compile(source, "<reduce>")
            del settle
    except Exception:
        return 0.0  # does not compile: cannot be the reproduction
    _template_alloc_reset()
    _a, _f, _ab, _fb, before, _p = _template_alloc_stats()
    for _ in range(repeats):
        capsule = _template_compile(source, "<reduce>")
        del capsule
    _a2, _f2, _ab2, _fb2, after, _p2 = _template_alloc_stats()
    return (after - before) / repeats


def leaks(source: str) -> bool:
    return drift(source) > 0


def reduce_source(source: str) -> str:
    """Greedy delta reduction over lines, then over tag-sized fragments.

    Coarse passes first so large uninteresting regions disappear cheaply, then
    single-line passes to trim the remainder. Any candidate that stops
    compiling simply fails the leak check and is rejected, so no separate
    validity test is needed.
    """
    lines = source.splitlines(keepends=True)
    chunk = max(len(lines) // 2, 1)
    while chunk >= 1:
        i = 0
        while i < len(lines):
            candidate = lines[:i] + lines[i + chunk :]
            if candidate and leaks("".join(candidate)):
                lines = candidate
            else:
                i += chunk
        if chunk == 1:
            break
        chunk = max(chunk // 2, 1)
    return "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", nargs="?", help="path to a .jinja template")
    parser.add_argument(
        "--worst", action="store_true", help="pick the biggest leaker in the corpus"
    )
    args = parser.parse_args()

    if args.worst:
        candidates = [
            (p, drift(p.read_text(encoding="utf-8")))
            for p in sorted(CORPUS.glob("*.jinja"))
        ]
        leaking = [(p, d) for p, d in candidates if d > 0]
        if not leaking:
            print("no corpus template leaks")
            return 0
        leaking.sort(key=lambda pair: -pair[1])
        print(f"{len(leaking)} leaking; reducing worst:")
        for p, d in leaking:
            print(f"  {d:>8.0f} B/compile  {p.name}")
        path = leaking[0][0]
    elif args.template:
        path = Path(args.template)
    else:
        parser.error("give a template path or --worst")

    source = path.read_text(encoding="utf-8")
    before = drift(source)
    print(f"\n{path.name}: {len(source)} bytes, {before:.0f} B/compile")
    if before <= 0:
        print("does not leak — nothing to reduce")
        return 0

    reduced = reduce_source(source)
    after = drift(reduced)
    print(f"reduced to {len(reduced)} bytes, {after:.0f} B/compile\n")
    print("─" * 70)
    sys.stdout.write(reduced if reduced.endswith("\n") else reduced + "\n")
    print("─" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
