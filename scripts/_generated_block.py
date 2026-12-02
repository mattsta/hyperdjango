"""A region of a document that is rendered from the code, between two markers.

A list the code owns -- the job engine's tables, the checks of a doctor
category, the verbs of a command group -- drifts the moment it is copied into
prose by hand. The documentation keeps such a list between HTML comment
markers instead, a generator renders the region from the code, and a gate
fails when the page and the code disagree. ``scripts/gen_doctor_reference.py``
and ``scripts/gen_services_table.py`` are the first two of these; a generator
that renders several regions declares a :class:`GeneratedBlock` for each and
hands them to :func:`run_generator`, which gives every one the same
print / ``--write`` / ``--check`` command line.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class GeneratedBlock:
    """One marked region: the document, the region's name, and its renderer."""

    #: The document carrying the region.
    path: Path
    #: The region's name, spelled in both markers.
    name: str
    #: The region's body, rendered from the code (no markers).
    render: Callable[[], str]
    #: The command that regenerates the region, stated inside it.
    regenerate: str

    @property
    def begin(self) -> str:
        return f"<!-- BEGIN generated {self.name} -->"

    @property
    def end(self) -> str:
        return f"<!-- END generated {self.name} -->"

    @property
    def where(self) -> str:
        return str(self.path.relative_to(REPO_ROOT))

    def rendered(self) -> str:
        """The whole region, markers included."""
        return "\n".join(
            [
                self.begin,
                f"<!-- regenerate: {self.regenerate} -->",
                "",
                self.render(),
                "",
                self.end,
            ]
        )

    def splice(self, doc: str) -> str:
        """``doc`` with its marked region replaced by :meth:`rendered`."""
        start = doc.find(self.begin)
        end = doc.find(self.end)
        if start == -1 or end == -1 or end < start:
            raise SystemExit(
                f"markers not found in {self.where} — expected {self.begin} ... {self.end}"
            )
        return doc[:start] + self.rendered() + doc[end + len(self.end) :]

    def is_current(self) -> bool:
        """Whether the document's region is exactly what the code renders."""
        doc = self.path.read_text(encoding="utf-8")
        return self.splice(doc) == doc


def run_generator(blocks: tuple[GeneratedBlock, ...], description: str) -> int:
    """The command line every multi-region generator has: print the regions,
    ``--write`` them into their documents, or ``--check`` (exit 1 when any
    region is stale)."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--write", action="store_true", help="rewrite the docs in place"
    )
    parser.add_argument("--check", action="store_true", help="fail if a doc is stale")
    args = parser.parse_args()
    if not (args.write or args.check):
        for block in blocks:
            print(f"# {block.where}: {block.name}")
            print(block.rendered())
        return 0
    stale = 0
    for block in blocks:
        doc = block.path.read_text(encoding="utf-8")
        updated = block.splice(doc)
        if updated == doc:
            print(f"{block.where}: {block.name} matches the code")
        elif args.check:
            stale += 1
            print(
                f"{block.where}: {block.name} is out of date — run: {block.regenerate}",
                file=sys.stderr,
            )
        else:
            block.path.write_text(updated, encoding="utf-8")
            print(f"{block.where}: {block.name} regenerated")
    return 1 if stale else 0
