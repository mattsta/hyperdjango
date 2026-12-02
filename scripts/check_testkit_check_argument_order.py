#!/usr/bin/env python
"""Audit gate: no ``check()`` call written with its arguments the wrong way round.

The testkit harness takes the NAME first::

    check("the counter reached ten", counter == 10)

A file that writes it the other way round::

    check(counter == 10, "the counter reached ten")

does not fail. It records the COMPARISON as the assertion's name and the
MESSAGE as the condition — and a non-empty string is truthy, so the check
passes unconditionally, forever, whatever the code under test does. The test
prints a green line naming a boolean and nobody reads assertion names closely
enough to notice. It happened once in this cycle: a detector written that way
stayed green with the fix it existed to detect reverted, and it was caught only
because somebody probed it by hand.

That is the worst failure a test suite can have, because every other verdict
rests on the assumption that a red test means a real defect and a green one
means a real guarantee. This gate refuses the shape statically.

What is reported: a ``check(`` call whose FIRST positional argument is clearly
a condition — a comparison, an ``and``/``or``, a ``not``, a bool literal, or a
call to one of the predicates tests use to build one. An assertion's name is a
string, always, so a condition standing in that position is a defect whatever
follows it; the message being a literal or an f-string is the usual companion
and is named in the report, but it is not required for the call to be wrong. A
computed NAME is fine — only a condition in the name's place is not.

Only files whose ``check`` is name-first are judged. A good many older test
files predate the harness and carry their own ``def check(condition, msg)``,
where condition-first is that file's own correct order; the scan reads the
local definition's first parameter and leaves those alone. A file that defines
a name-first ``check`` of its own is judged like one that imports the harness,
because the defect is identical there.

The harness raises a ``TypeError`` naming the call site at runtime too, so a
spelling this scan cannot see statically — a condition built into a variable
and passed as the first argument — fails the first time it runs rather than
passing green.

Run: uv run python scripts/check_testkit_check_argument_order.py [paths...]
Default paths: scripts/ tests/
"""

# hyper-test-scans: scripts/test_*.py tests/test_*.py

from __future__ import annotations

import ast
import pathlib
import pathlib as _pathlib
import sys
import sys as _sys
from dataclasses import dataclass

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

#: Calls that a test writes to BUILD a condition. A call to one of these in the
#: name's position is a condition in the name's position, however it is spelled.
CONDITION_CALLS: frozenset[str] = frozenset(
    {
        "all",
        "any",
        "bool",
        "callable",
        "hasattr",
        "is_immortal",
        "isinstance",
        "issubclass",
    }
)


@dataclass(frozen=True, slots=True)
class Violation:
    """One ``check()`` call with the condition where the name belongs."""

    lineno: int
    col: int
    shape: str

    def __str__(self) -> str:
        return (
            f"check() called with a {self.shape} where the assertion's name "
            f"belongs — the harness signature is check(name, cond, detail), so "
            f"this assertion passes whatever the code does"
        )


def _is_condition(node: ast.expr) -> str | None:
    """Name the condition shape ``node`` is, or None when it is not one."""
    if isinstance(node, ast.Compare):
        operators = {type(op).__name__ for op in node.ops}
        if operators & {"Is", "IsNot"}:
            return "identity test"
        return "comparison"
    if isinstance(node, ast.BoolOp):
        return "and/or expression"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return "not expression"
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return "bool literal"
    if isinstance(node, ast.Call):
        func = node.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else ""
        )
        if name in CONDITION_CALLS:
            return f"{name}() call"
    return None


def _is_message(node: ast.expr) -> bool:
    """True when ``node`` is a literal message — a string constant or f-string."""
    if isinstance(node, ast.JoinedStr):
        return True
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_bare_check_call(node: ast.Call) -> bool:
    """True for ``check(...)`` and ``testkit.check(...)``, not ``thing.check(...)``.

    An arbitrary object's ``check`` method is a different API with a different
    signature, and judging it by this rule would report shapes that are correct.
    """
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "check"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "check"
        and isinstance(func.value, ast.Name)
        and func.value.id == "testkit"
    )


#: First-parameter names that say a ``check`` is name-first, and the ones that
#: say it is condition-first. A local definition using neither vocabulary is
#: ambiguous and its file is left alone rather than guessed at.
NAME_FIRST_PARAMS: frozenset[str] = frozenset(
    {"name", "label", "title", "what", "description", "desc"}
)
CONDITION_FIRST_PARAMS: frozenset[str] = frozenset(
    {"cond", "condition", "ok", "expr", "passed", "value", "result", "truth"}
)


def _local_check_is_name_first(tree: ast.Module) -> bool | None:
    """Whether a locally defined ``check`` takes the name first, or None if none."""
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name != "check":
            continue
        params = node.args.args or node.args.posonlyargs
        if not params:
            return None
        first = params[0]
        annotation = first.annotation
        if isinstance(annotation, ast.Name):
            if annotation.id == "str":
                return True
            if annotation.id == "bool":
                return False
        if first.arg in NAME_FIRST_PARAMS:
            return True
        if first.arg in CONDITION_FIRST_PARAMS:
            return False
        return None
    return None


def _imports_harness_check(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("testkit"):
            if any(alias.name in {"check", "testkit"} for alias in node.names):
                return True
        if isinstance(node, ast.Import) and any(
            alias.name.endswith("testkit") for alias in node.names
        ):
            return True
    return False


def check_source(source: str) -> list[Violation]:
    """Every wrong-way-round ``check()`` call in one file's text."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # A file that does not parse is a different problem, reported by
        # whatever runs it. This gate has nothing to say about it.
        return []
    local = _local_check_is_name_first(tree)
    if local is None:
        # No local definition: the harness's order applies when it is imported,
        # and there is nothing named `check` to judge otherwise.
        if not _imports_harness_check(tree):
            return []
    elif local is False:
        # This file's own check takes the condition first. Condition-first is
        # correct here, and reporting it would be the false positive that
        # teaches everyone to ignore the gate.
        return []
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_bare_check_call(node):
            continue
        if len(node.args) < 2:
            continue
        shape = _is_condition(node.args[0])
        if shape is None:
            continue
        if _is_message(node.args[1]):
            shape = f"{shape} first and a message"
        violations.append(Violation(node.lineno, node.col_offset, shape))
    return violations


def check_file(path: pathlib.Path) -> list[Violation]:
    """Every violation in one file, or nothing when the file is gone."""
    source = read_source(path)
    if source is None:
        return []
    return check_source(source)


def undecidable_source(source: str) -> list[Violation]:
    """Calls whose first argument is not VISIBLY a string, for the runtime to judge.

    A condition computed into a variable and passed in the name's place looks
    exactly like a computed NAME passed in the name's place, and both are
    ordinary things to write. The static rule cannot separate them, so every
    call whose first argument is not plainly a string literal or an f-string is
    listed rather than refused — ``--suspicious`` prints them — and the
    harness's own type check decides each one the first time it runs. The list
    is therefore the complete set of calls that guard can possibly reject,
    which is what makes adding the guard a bounded change rather than a
    gamble.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    local = _local_check_is_name_first(tree)
    if local is None and not _imports_harness_check(tree):
        return []
    if local is False:
        return []
    found: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_bare_check_call(node):
            continue
        if not node.args or _is_message(node.args[0]):
            continue
        if _is_condition(node.args[0]) is not None:
            # Already refused outright by the rule above.
            continue
        kind = type(node.args[0]).__name__
        found.append(Violation(node.lineno, node.col_offset, kind))
    return found


def undecidable_file(path: pathlib.Path) -> list[Violation]:
    source = read_source(path)
    if source is None:
        return []
    return undecidable_source(source)


def is_judged(path: pathlib.Path) -> bool:
    """Whether this file's ``check`` is one the rule applies to.

    Exposed so the REACH of the scan is itself inspectable: a rule that quietly
    stopped applying to the whole tree would report nothing and read exactly
    like a clean tree.
    """
    source = read_source(path)
    if source is None:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    local = _local_check_is_name_first(tree)
    if local is None:
        return _imports_harness_check(tree)
    return local


def main(argv: list[str]) -> int:
    report = "--report" in argv
    suspicious = "--suspicious" in argv
    argv = [arg for arg in argv if arg not in {"--report", "--suspicious"}]
    root = pathlib.Path(__file__).resolve().parent.parent
    roots = [pathlib.Path(arg) for arg in argv] or [root / "scripts", root / "tests"]
    findings: list[str] = []
    unresolved: list[str] = []
    judged = 0
    skipped = 0
    for base in roots:
        paths = [base] if base.is_file() else sorted(tree_files(base, "test_*.py"))
        for path in paths:
            if is_judged(path):
                judged += 1
            else:
                skipped += 1
            findings += [f"{path}:{v.lineno}: {v}" for v in check_file(path)]
            if suspicious:
                unresolved += [
                    f"{path}:{v.lineno} ({v.shape})" for v in undecidable_file(path)
                ]
    if suspicious:
        print(
            f"{len(unresolved)} call(s) whose name is not visibly a string; "
            f"the harness decides each at runtime:"
        )
        for site in unresolved:
            print(f"  {site}")
    if report:
        print(
            f"{judged} file(s) judged by the name-first rule, {skipped} left "
            f"alone (their own condition-first check, or no check at all)"
        )
    if findings:
        print(f"{len(findings)} check() call(s) with the arguments reversed:")
        for finding in findings:
            print(f"  {finding}")
        return 1
    print("no check() call has its arguments reversed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
