#!/usr/bin/env python3
"""Source invariant: a test never writes into the repository's ``scripts/``.

``scripts/`` is where ``hyper-test`` discovers script tests, and it is what
every tree-scanning gate reads — while other test files are running. A test
that drove a nested runner used to do it by writing a stub ``test_zz_*.py``
into ``scripts/`` and deleting it afterwards, so for the length of that test
the repository's source tree held a file no commit contains: half-written for
an instant, and by design breaking the rules a gate checks (a stub starts a
server without ``AppRunner``, hard-codes a path, declares nothing). A gate
that happened to scan during that window failed on a file that was never part
of the change it was judging.

The runner has an explicit discovery root instead: ``HYPER_TEST_SCRIPTS_DIR``
(``hyperdjango.testkit.SCRIPTS_DIR_ENV``) names the directory it discovers in,
and ``hyperdjango.testkit.stub_scripts_dir`` gives a test a private one inside
its per-process scratch directory. Anything else a test generates — a settings
module, an app file, a fixture — belongs in ``testkit.scratch_dir`` too.

The rule: in a test source, no call writes to a path rooted at the scripts
directory. A path is rooted there when it is ``<anything> / "scripts"`` (or a
``"scripts/..."`` literal) and anything joined under it, ``Path("scripts")``,
``Path(__file__).parent`` in a file that itself lives in ``scripts/``, or a
name bound to one of those. A write is ``write_text``, ``write_bytes``,
``touch``, ``mkdir``, ``symlink_to``, ``hardlink_to``, an ``open`` in a
writing mode, a ``rename``/``replace`` onto it, or a ``shutil`` copy or move
onto it. Reading, globbing and passing the path along are not writes. A genuine
exception is annotated ``# scripts-write: <why>``.

Run: uv run python scripts/check_no_writes_into_scripts.py
"""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

from _slop_markers import has_marker

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

MARKER_NAME = "scripts-write"

_ROOT = pathlib.Path(__file__).resolve().parent.parent

#: Methods that create or change the file (or directory) they are called on.
_WRITING_METHODS = frozenset(
    {"write_text", "write_bytes", "touch", "mkdir", "symlink_to", "hardlink_to"}
)
#: Methods that move their receiver ONTO their first argument.
_MOVING_METHODS = frozenset({"rename", "replace"})
#: ``shutil`` functions whose second argument is the destination.
_SHUTIL_DESTINATION = frozenset({"copy", "copy2", "copyfile", "copytree", "move"})
#: Methods that keep a path under the same directory.
_SIBLING_METHODS = frozenset({"with_suffix", "with_name", "with_stem"})
#: Characters of an ``open`` mode that write.
_WRITING_MODE_CHARS = frozenset("wax+")


@dataclass(frozen=True, slots=True)
class Violation:
    """One call in a test that writes into the repository's scripts/."""

    lineno: int
    source: str

    def __str__(self) -> str:
        return (
            "a test writes into the repository's scripts/ (use "
            "testkit.stub_scripts_dir / testkit.scratch_dir) — " + self.source
        )


def check_file(path: pathlib.Path) -> list[Violation]:
    """Report every write into ``scripts/`` in the test source at ``path``."""
    source = read_source(path)
    if source is None:
        return []
    return check_source(source, in_scripts=path.resolve().parent.name == "scripts")


def check_source(source: str, *, in_scripts: bool) -> list[Violation]:
    """The rule over text. ``in_scripts`` says the file lives in ``scripts/``,
    where its own directory (``Path(__file__).parent``) IS the scripts dir."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    rooted = _Rooted(in_scripts=in_scripts, names=set())
    rooted.bind_names(tree)

    hits: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not rooted.writes(node):
            continue
        end = node.end_lineno or node.lineno
        if has_marker(lines, node.lineno, end, MARKER_NAME):
            continue
        text = lines[node.lineno - 1].strip() if node.lineno <= len(lines) else ""
        hits.append(Violation(node.lineno, text))
    return sorted(hits, key=lambda v: v.lineno)


@dataclass(slots=True)
class _Rooted:
    """Which expressions in one source evaluate to a path under scripts/."""

    in_scripts: bool
    names: set[str]

    def bind_names(self, tree: ast.Module) -> None:
        """Every name assigned a scripts-rooted path, to a fixed point."""
        assigns: list[tuple[str, ast.expr]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                assigns.extend(
                    (target.id, node.value)
                    for target in node.targets
                    if isinstance(target, ast.Name)
                )
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                assigns.append((node.target.id, node.value))
        changed = True
        while changed:
            changed = False
            for name, value in assigns:
                if name not in self.names and self.is_rooted(value):
                    self.names.add(name)
                    changed = True

    def is_rooted(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.names
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if _names_scripts(node.right):
                return True
            return self.is_rooted(node.left)
        if isinstance(node, ast.Call):
            func = node.func
            if _is_path_constructor(func):
                return bool(node.args) and _names_scripts(node.args[0])
            if isinstance(func, ast.Attribute) and func.attr in _SIBLING_METHODS:
                return self.is_rooted(func.value)
            return False
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return self.in_scripts and _is_this_file(node.value)
        return False

    def writes(self, call: ast.Call) -> bool:
        func = call.func
        if isinstance(func, ast.Attribute):
            if func.attr in _WRITING_METHODS:
                return self.is_rooted(func.value)
            if func.attr == "open" and _is_writing_mode(call, mode_index=0):
                return self.is_rooted(func.value)
            if func.attr in _MOVING_METHODS and call.args:
                return self.is_rooted(call.args[0])
            if (
                func.attr in _SHUTIL_DESTINATION
                and isinstance(func.value, ast.Name)
                and func.value.id == "shutil"
                and len(call.args) >= 2
            ):
                return self.is_rooted(call.args[1])
            return False
        if (
            isinstance(func, ast.Name)
            and func.id == "open"
            and call.args
            and _is_writing_mode(call, mode_index=1)
        ):
            return self.is_rooted(call.args[0])
        return False


def _names_scripts(node: ast.expr) -> bool:
    """A literal path segment naming the scripts directory (or a path in it)."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and (node.value == "scripts" or node.value.startswith("scripts/"))
    )


def _is_path_constructor(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id in ("Path", "PurePath")
    return (
        isinstance(func, ast.Attribute)
        and func.attr in ("Path", "PurePath")
        and isinstance(func.value, ast.Name)
        and func.value.id == "pathlib"
    )


def _is_this_file(node: ast.expr) -> bool:
    """``Path(__file__)``, optionally ``.resolve()``/``.absolute()``-d."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("resolve", "absolute")
    ):
        node = node.func.value
    return (
        isinstance(node, ast.Call)
        and _is_path_constructor(node.func)
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "__file__"
    )


def _is_writing_mode(call: ast.Call, *, mode_index: int) -> bool:
    mode: ast.expr | None = None
    if len(call.args) > mode_index:
        mode = call.args[mode_index]
    for keyword in call.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    if mode is None:
        return False  # the default mode reads
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return bool(_WRITING_MODE_CHARS & set(mode.value))
    return True  # a computed mode may write


def sources_under_rule(root: pathlib.Path) -> list[pathlib.Path]:
    """The files the rule applies to: script tests and the pytest tree."""
    return sorted((root / "scripts").glob("test_*.py")) + sorted(
        tree_files((root / "tests"), "*.py")
    )


def main(argv: list[str]) -> int:
    files = [pathlib.Path(p) for p in argv[1:]] or sources_under_rule(_ROOT)
    total = 0
    for path in files:
        for violation in check_file(path):
            print(f"{path}:{violation.lineno}: {violation}")
            total += 1
    if total:
        print(
            f"\nFAILED: {total} write(s) into scripts/ from a test.\n"
            "Every tree-scanning gate reads scripts/ while tests run, and reads\n"
            "a stub there half-written or breaking the rule it checks. Write\n"
            "stubs under hyperdjango.testkit.stub_scripts_dir and point the\n"
            "nested runner at it with SCRIPTS_DIR_ENV; write anything else\n"
            "under hyperdjango.testkit.scratch_dir.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
