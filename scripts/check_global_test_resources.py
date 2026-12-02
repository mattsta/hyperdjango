#!/usr/bin/env python3
"""Source invariant: a test may not name a global resource for itself.

A test that spells its own database name::

    subprocess.run(["dropdb", "--if-exists", "hyperdjango_introspect_test"])
    subprocess.run(["createdb", "hyperdjango_introspect_test"])

or its own on-disk fixture directory::

    DEMO_DIR = PROJECT_ROOT / ".test_scratch" / "hypersecret_demo"

is correct alone and destructive in company. Two runs on one machine — a full
suite and a developer re-running one file, or two worktrees — meet on that
name: one drops the database the other is reading, or deletes the certificates
the other is about to load. The failure surfaces in whichever run happened to
be looking, which is never the run that caused it, and it reads as a platform
bug.

The scheme that avoids it already exists: every database the test runner hands
out carries the creating process id as its last name segment, and
``hyper-test --prune-dbs`` keys on that pid to reclaim orphans without touching
a live run elsewhere. ``hyperdjango.testkit.naming`` exposes it —
:func:`unique_db_name` mints a database name in that shape and
:func:`scratch_dir` mints a per-process directory — so a test that needs a
resource of its own asks for one instead of inventing a name.

Two rules, both narrow:

1. **A destructive database call must not carry a literal name.** ``dropdb``
   with a string argument, or a ``DROP DATABASE`` written as a plain (non
   f-string) literal, destroys whatever answers to that name — including
   another run's database. Creation is not flagged: ``createdb`` of the shared
   ``hyperdjango_test`` is the declared contract for ``db_shared`` tests and
   destroys nothing.
2. **A test must not spell ``.test_scratch``.** The directory layout belongs to
   the testkit; reach it through ``scratch_dir`` / ``SCRATCH_ROOT`` so the
   per-process segment cannot be forgotten.

For the rare case that genuinely needs a fixed global name — a test OF the
naming scheme, say — annotate the statement ``# global-resource: <why>``.

Run: uv run python scripts/check_global_test_resources.py
"""

# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

from __future__ import annotations

import ast
import pathlib
import pathlib as _pathlib
import re
import sys
import sys as _sys
from dataclasses import dataclass

from _slop_markers import has_marker

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

from hyperdjango.test_runner import TEST_TREES  # noqa: E402

MARKER_NAME = "global-resource"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
#: Every tree whose tests the runner runs (one list, the runner's).
_SCAN_DIRS = TEST_TREES

#: Commands that destroy a database outright.
_DESTRUCTIVE_CLI = frozenset({"dropdb"})
#: A literal DROP DATABASE naming its target. Anchored at the start of the
#: string so it matches a statement rather than prose that mentions one.
_DROP_DATABASE = re.compile(r"\s*DROP\s+DATABASE\b", re.IGNORECASE)
#: The scratch root, spelled out rather than asked for.
_SCRATCH_LITERAL = re.compile(r"\.test_scratch")


@dataclass(frozen=True, slots=True)
class Violation:
    """One statement that names a resource two runs would share."""

    lineno: int
    reason: str
    source: str

    def __str__(self) -> str:
        return f"{self.reason} — {self.source}"


def check_file(path: pathlib.Path) -> list[Violation]:
    """Report every globally-named resource in ``path``."""
    source = read_source(path)
    if source is None:
        return []
    return check_source(source)


def check_source(source: str) -> list[Violation]:
    """The rule itself, over text — so it can be exercised without a file."""
    lines = source.splitlines()
    hits: list[Violation] = []

    for idx, line in enumerate(lines):
        if not _SCRATCH_LITERAL.search(line):
            continue
        if line.lstrip().startswith("#"):
            continue  # prose about the layout, not a path built from it
        if has_marker(lines, idx + 1, idx + 1, MARKER_NAME):
            continue
        hits.append(
            Violation(
                idx + 1,
                "scratch path spelled out instead of asked for (testkit.scratch_dir)",
                line.strip(),
            )
        )

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sorted(hits, key=lambda v: v.lineno)

    # A name interpolated at runtime is not a literal. Its pieces are Constant
    # nodes inside a JoinedStr, so collect those and skip them: `DROP DATABASE
    # "{name}"` must read as computed, not as a spelled-out target.
    interpolated = {
        id(piece)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for piece in node.values
    }

    for node in ast.walk(tree):
        if id(node) in interpolated:
            continue
        literal = _destructive_literal(node)
        if literal is None:
            continue
        lineno = node.lineno
        if has_marker(lines, lineno, node.end_lineno or lineno, MARKER_NAME):
            continue
        hits.append(
            Violation(
                lineno,
                f"a database dropped by literal name ({literal!r}) — "
                "mint it with testkit.unique_db_name",
                lines[lineno - 1].strip() if lineno <= len(lines) else "",
            )
        )

    return sorted(hits, key=lambda v: v.lineno)


def _destructive_literal(node: ast.AST) -> str | None:
    """Return the literal database name this node destroys, if it does.

    Two shapes: an argv list whose first element is a destroying command, and a
    plain string containing ``DROP DATABASE``. A name built at runtime — an
    f-string, a variable — is not a literal and is never returned.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if _DROP_DATABASE.match(node.value) else None
    if not isinstance(node, ast.List) or not node.elts:
        return None
    head = node.elts[0]
    if not (isinstance(head, ast.Constant) and head.value in _DESTRUCTIVE_CLI):
        return None
    for element in node.elts[1:]:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            continue
        if element.value.startswith("-"):
            continue  # an option, not the target
        return element.value
    return None


def main(argv: list[str]) -> int:
    roots = [pathlib.Path(p) for p in argv[1:]] or [_ROOT / name for name in _SCAN_DIRS]
    files: list[pathlib.Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(tree_files(root, "test_*.py")))
        elif root.suffix == ".py":
            files.append(root)

    total = 0
    for path in files:
        for violation in check_file(path):
            print(f"{path}:{violation.lineno}: {violation}")
            total += 1

    if total:
        print(
            f"\nFAILED: {total} globally-named test resource(s).\n"
            "Two runs on one machine share these, and the one that loses the\n"
            "race reports a failure it did not cause. Mint a database name with\n"
            "hyperdjango.testkit.unique_db_name and a fixture directory with\n"
            "hyperdjango.testkit.scratch_dir — both carry this process's pid,\n"
            "and `hyper-test --prune-dbs` reclaims an abandoned database by it.",
            file=sys.stderr,
        )
        return 1
    print(f"OK: no globally-named test resources in {len(files)} test files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
