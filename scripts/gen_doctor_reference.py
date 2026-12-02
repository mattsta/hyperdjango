"""Render the doctor checks reference in docs/doctor.md from the check registry.

What a check reads, and what its WARN/FAIL means, is written once -- in the
check function's docstring -- and ``hyper doctor --list`` reads it from the
registry (``hyperdjango.doctor.list_checks``). This renders the same listing
into the published docs, between HTML comment markers, so an operator can see
what every check asks before one fails; ``tests/test_doctor_reference_is_generated.py``
fails when the page and the registry disagree.

Usage:
    uv run python scripts/gen_doctor_reference.py            # print the reference
    uv run python scripts/gen_doctor_reference.py --write    # rewrite the doc
    uv run python scripts/gen_doctor_reference.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hyperdjango.doctor import CheckDescription, list_checks  # noqa: E402

DOC_PATH = REPO_ROOT / "docs" / "doctor.md"
BEGIN = "<!-- BEGIN generated doctor checks -->"
END = "<!-- END generated doctor checks -->"

# reStructuredText inline literals (``x``) as Markdown code spans (`x`).
_RST_LITERAL = re.compile(r"``([^`]+?)``")


def _markdown(text: str) -> str:
    """A docstring's prose as Markdown: literals converted, and no line
    indented far enough to turn into a code block."""
    converted = _RST_LITERAL.sub(r"`\1`", text)
    return "\n".join(line.lstrip() for line in converted.splitlines())


def _render_check(check: CheckDescription) -> list[str]:
    lines = [f"#### `{check.category}/{check.name}`", "", _markdown(check.summary), ""]
    if check.detail:
        lines.extend([_markdown(check.detail), ""])
    lines.extend([f"<small>Defined in `{check.module}`.</small>", ""])
    return lines


def render_reference() -> str:
    listing = list_checks()
    if listing.failures:
        raise SystemExit(
            "check modules failed to load, so the reference would be incomplete: "
            + "; ".join(f"{f.name}: {f.message}" for f in listing.failures)
        )
    categories: list[str] = []
    for check in listing.checks:
        if check.category not in categories:
            categories.append(check.category)
    lines = [
        BEGIN,
        "<!-- regenerate: uv run python scripts/gen_doctor_reference.py --write -->",
        "",
        "Categories, in run order: "
        + ", ".join(f"[`{name}`](#category-{name})" for name in categories)
        + ".",
        "",
    ]
    for category in categories:
        lines.extend([f"### `{category}` {{ #category-{category} }}", ""])
        for check in listing.checks:
            if check.category == category:
                lines.extend(_render_check(check))
    lines.append(END)
    return "\n".join(lines)


def splice(doc: str, reference: str) -> str:
    """Replace the marked region of ``doc`` with ``reference``."""
    start = doc.find(BEGIN)
    end = doc.find(END)
    if start == -1 or end == -1:
        raise SystemExit(
            f"markers not found in {DOC_PATH} — expected {BEGIN} ... {END}"
        )
    return doc[:start] + reference + doc[end + len(END) :]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite the doc in place")
    parser.add_argument("--check", action="store_true", help="fail if the doc is stale")
    args = parser.parse_args()

    reference = render_reference()
    if not (args.write or args.check):
        print(reference)
        return 0
    doc = DOC_PATH.read_text(encoding="utf-8")
    updated = splice(doc, reference)
    if args.check:
        if updated != doc:
            print(
                f"{DOC_PATH} is out of date with the doctor check registry — "
                "run: uv run python scripts/gen_doctor_reference.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"{DOC_PATH}: doctor reference matches the registry")
        return 0
    DOC_PATH.write_text(updated, encoding="utf-8")
    print(f"{DOC_PATH}: doctor reference regenerated from the registry")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
