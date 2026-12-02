"""
Group rendering mismatches by CAUSE so they become a backlog instead of a count.

Once every template compiles, the remaining failures are all "output differs",
which is one number and no information. This classifies each diff into a
signature -- whitespace-only, a substring we drop, a substring we add, a value
that came out wrong -- and ranks the signatures, so the next task is whichever
cause covers the most templates.

Classification order matters: cheaper, more-specific checks run first so a
whitespace-only diff is never reported as a content diff.

Usage:
    uv run --no-sync python benchmarks/chat_templates/classify_mismatch.py
    ... --show whitespace-only        # print examples for one class
"""

import argparse
import difflib
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import FIXTURES  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template, render  # noqa: E402
from probe_compat import context_for  # noqa: E402


@dataclass(slots=True)
class Mismatch:
    template: str
    fixture: str
    signature: str
    detail: str
    expected: str
    actual: str


_WS = re.compile(r"\s+")


def classify(expected: str, actual: str) -> tuple[str, str]:
    """Return (signature, human-readable detail) for one diff."""
    if _WS.sub(" ", expected).strip() == _WS.sub(" ", actual).strip():
        # Same content, different spacing: a whitespace-control bug, not a
        # logic bug. Separated because the fix is in the tokenizer.
        return ("whitespace-only", f"{len(expected)} vs {len(actual)} bytes")

    exp_lines = expected.splitlines()
    act_lines = actual.splitlines()
    added: list[str] = []
    removed: list[str] = []
    for line in difflib.unified_diff(exp_lines, act_lines, lineterm="", n=0):
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])

    if removed and not added:
        return (
            "we-drop-content",
            f"missing {len(removed)} line(s): {removed[0][:70]!r}",
        )
    if added and not removed:
        return ("we-add-content", f"extra {len(added)} line(s): {added[0][:70]!r}")

    want = removed[0][:60] if removed else ""
    got = added[0][:60] if added else ""
    if "None" in got and "None" not in want:
        return ("None-leaked", f"want {want!r} got {got!r}")
    if got.strip() == "" and want.strip() != "":
        return ("we-render-empty", f"want {want!r}")
    return ("content-differs", f"want {want!r} got {got!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(HERE / "templates_top"))
    parser.add_argument("--show", default="", help="print examples for one signature")
    parser.add_argument("--limit", type=int, default=3, help="examples per signature")
    parser.add_argument("--template", default="", help="restrict to one template stem")
    parser.add_argument(
        "--dump", default="", help="write expected/actual for --template here"
    )
    args = parser.parse_args()

    engine = build_engine()
    mismatches: list[Mismatch] = []

    for path in sorted(Path(args.dir).glob("*.jinja")):
        if args.template and args.template not in path.stem:
            continue
        source = path.read_text(encoding="utf-8")
        try:
            hf_template = compile_template(source)
        except Exception:
            continue
        for fixture in FIXTURES:
            ctx = context_for(fixture)
            try:
                expected = render(hf_template, **ctx)
            except Exception:
                continue  # template legitimately rejects this input
            try:
                actual = engine.render_string(source, ctx)
            except Exception:
                continue  # compile/render failure is the bisector's job
            if actual == expected:
                continue
            sig, detail = classify(expected, actual)
            mismatches.append(
                Mismatch(path.stem, fixture.name, sig, detail, expected, actual)
            )

    if args.dump and mismatches:
        # Full side-by-side for one template: the ranked view shows only the
        # first differing line, which is not enough when a whole block is
        # missing and the cause is upstream of the diff.
        out = Path(args.dump)
        out.mkdir(parents=True, exist_ok=True)
        m = mismatches[0]
        (out / "expected.txt").write_text(m.expected, encoding="utf-8")
        (out / "actual.txt").write_text(m.actual, encoding="utf-8")
        print(f"wrote {out}/expected.txt and actual.txt for {m.template}/{m.fixture}")

    ranked = Counter(m.signature for m in mismatches)
    print(f"{len(mismatches)} mismatches\n")
    print(f"{'signature':<20}{'count':>7}   templates affected")
    for sig, count in ranked.most_common():
        templates = {m.template for m in mismatches if m.signature == sig}
        print(f"{sig:<20}{count:>7}   {len(templates)}")

    if args.show:
        print(f"\n{'=' * 74}\nexamples: {args.show}")
        shown = 0
        for m in mismatches:
            if m.signature != args.show:
                continue
            print(f"\n--- {m.template}/{m.fixture}\n    {m.detail}")
            for line in difflib.unified_diff(
                m.expected.splitlines(),
                m.actual.splitlines(),
                "huggingface",
                "hyperdjango",
                lineterm="",
                n=1,
            ):
                print(f"    {line[:150]}")
            shown += 1
            if shown >= args.limit:
                break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
