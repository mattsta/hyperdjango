"""Find a method defined twice in one class body.

Python binds a class body's names in order, so a second ``def name`` in the same
class silently replaces the first: the first body is dead code that reads as
live, and every caller runs whichever definition came last. ruff's F811
(redefinition of an unused name) has let a duplicated method through in this
tree, so this check holds the rule on its own, over every class body.

What is NOT a duplicate, because the language gives the second definition a
meaning of its own:

- ``@typing.overload`` stubs followed by their implementation;
- a property's ``@name.setter`` / ``@name.deleter`` / ``@name.getter``;
- ``@name.register`` of a ``functools.singledispatchmethod``.

Usage:
    uv run python scripts/check_duplicate_class_members.py            # report
    uv run python scripts/check_duplicate_class_members.py --file=PATH
"""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

_SCRIPTS = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _treescan import read_source, repo_files, tree_files  # noqa: E402

ROOT = _SCRIPTS.parent

#: The trees whose classes are held to it: the framework and the services it
#: ships.
SCANNED: tuple[str, ...] = ("hyperdjango", "services")


@dataclass(frozen=True, slots=True)
class DuplicateMember:
    """One method name bound twice in one class body."""

    path: str
    class_name: str
    name: str
    first_line: int
    line: int

    def render(self) -> str:
        return (
            f"{self.path}:{self.line}: {self.class_name}.{self.name} is defined "
            f"again (first at line {self.first_line}); the earlier body is dead"
        )


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names: list[str] = []
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.append(target.id)
        elif isinstance(target, ast.Attribute):
            names.append(target.attr)
    return names


def _rebinds_by_design(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A definition the language reads as part of the earlier one."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == node.name
            and target.attr in {"setter", "deleter", "getter", "register"}
        ):
            return True
    return "overload" in _decorator_names(node)


def duplicates_in(source: str, path: str) -> list[DuplicateMember]:
    """Every method bound twice in one class body of ``source``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[DuplicateMember] = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        first: dict[str, int] = {}
        for node in cls.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if _rebinds_by_design(node):
                continue
            # An overloaded name's implementation follows its stubs; the stubs
            # were skipped above, so the implementation is the first binding.
            if node.name in first:
                found.append(
                    DuplicateMember(
                        path, cls.name, node.name, first[node.name], node.lineno
                    )
                )
            else:
                first[node.name] = node.lineno
    return found


def check_file(path: pathlib.Path) -> list[DuplicateMember]:
    """The duplicates in one file; nothing for a file that is gone."""
    source = read_source(path)
    if source is None:
        return []
    try:
        shown = str(path.relative_to(ROOT))
    except ValueError:
        shown = str(path)
    return duplicates_in(source, shown)


def scanned_files() -> list[pathlib.Path]:
    shipped = repo_files(ROOT)
    files: list[pathlib.Path] = []
    for tree in SCANNED:
        files.extend(
            p for p in sorted(tree_files((ROOT / tree), "*.py")) if p in shipped
        )
    return files


def check_tree() -> list[DuplicateMember]:
    found: list[DuplicateMember] = []
    for path in scanned_files():
        found.extend(check_file(path))
    return found


def main(argv: list[str]) -> int:
    targets = [arg.split("=", 1)[1] for arg in argv if arg.startswith("--file=")]
    found: list[DuplicateMember] = []
    if targets:
        for target in targets:
            found.extend(check_file(pathlib.Path(target).resolve()))
    else:
        found = check_tree()
    for duplicate in found:
        print(duplicate.render())
    print(f"{len(found)} duplicate method definition(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
