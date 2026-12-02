#!/usr/bin/env python3
"""Source invariant: a test's database commands are bounded, and pytest files
never make databases of their own.

The database directory of the pytest suite ran as one process behind one
runner timeout, and its files made databases for themselves: ``createdb`` and
``dropdb`` through ``subprocess.run`` with no ``timeout``, several of them from
function-scoped fixtures, so once PER TEST. CREATE and DROP DATABASE copy and
remove a whole catalogue and largely serialize against each other; on a server
busy with a full parallel run each call queued behind every other file's. Over
successive full runs the directory went from 20 s to 71 s to past its 180 s
budget, and it was finally killed inside a ``dropdb`` teardown that nothing
bounded. The files are now given their tables by the runner, and three rules
keep it that way:

1. **A database command run as a subprocess carries a timeout.** A
   ``subprocess.run``/``call``/``check_call``/``check_output`` whose argv
   starts with ``createdb``, ``dropdb`` or ``psql`` passes ``timeout=``; one
   started through ``Popen`` or ``asyncio.create_subprocess_exec`` cannot and
   is flagged. An unbounded call turns a slow server into a hung file, and the
   runner can then only report the file's whole budget as spent. Applies to
   ``scripts/test_*.py`` and every Python file under ``tests/``.
2. **No pytest file makes a database.** Under ``tests/`` a ``createdb`` or a
   literal ``CREATE DATABASE`` is flagged: the runner provisions each
   table-owning pytest file a schema (or, with ``# hyper-test-isolation:
   database``, a database) in its own batch, and the file reads it through
   ``hyperdjango.testkit.isolated_database_url``.
3. **No fixture makes a database per test.** A ``@pytest.fixture`` without a
   ``module``/``package``/``session`` scope whose body runs ``createdb``,
   ``dropdb`` or a literal CREATE/DROP DATABASE pays that cost for every test
   that uses it. Applies wherever pytest fixtures are written.
4. **Nothing drops a database directly.** Every ``DROP DATABASE`` makes the
   server take an immediate checkpoint that flushes every dirty buffer it
   holds, and one issued while a suite is running stalled every other file's
   I/O behind it (a nested runner's teardown sat in ``IPC:CheckpointStart``
   for a minute while a DDL-heavy file ran out its budget). A ``dropdb``
   subprocess, a string that starts a ``dropdb`` shell command, or a literal
   ``DROP DATABASE`` is flagged: a test releases a database through
   ``hyperdjango.testkit.release_database``, which hands the name to the
   running suite's deferred-drop ledger and drops only outside a run. Applies
   to every scanned file AND to the runner and the testkit — the one spelling
   of a drop is ``hyperdjango/testkit/dbrelease.py``, which is not scanned.

A genuine exception is annotated ``# test-database-call: <why>``.

Run: uv run python scripts/check_test_database_calls.py
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
from dataclasses import dataclass

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _slop_markers import has_marker  # noqa: E402
from _treescan import read_source, repo_files, tree_files  # noqa: E402

MARKER_NAME = "test-database-call"

_ROOT = pathlib.Path(__file__).resolve().parent.parent

#: Commands whose run time is the database server's to decide.
_DB_COMMANDS = frozenset({"createdb", "dropdb", "psql"})
#: The ones that make or remove a database.
_DB_LIFECYCLE = frozenset({"createdb", "dropdb"})
#: Calls that accept ``timeout=``.
_BOUNDABLE = frozenset({"run", "call", "check_call", "check_output"})
#: Calls that start a process with no way to bound it at the call.
_UNBOUNDABLE = frozenset({"Popen", "create_subprocess_exec"})
#: Fixture scopes that run once for many tests.
_SHARED_SCOPES = frozenset({"module", "package", "session"})
_CREATE_DATABASE = re.compile(r"\s*CREATE\s+DATABASE\b", re.IGNORECASE)
#: A statement or shell command that drops a database, at the start of a string
#: (an f-string's leading literal part included). A bare ``"dropdb"`` is an
#: argv head, which the call rule already reports once.
_DROP_DATABASE = re.compile(r"\s*(?:DROP\s+DATABASE\b|dropdb\s+\S)", re.IGNORECASE)
_DROP_REASON = (
    "a database dropped directly — release it through "
    "testkit.release_database (a drop mid-run forces a server-wide checkpoint)"
)
#: The one module allowed to spell a drop: the release function and the
#: outer runner's post-run drop both go through it.
_RELEASE_MODULE = "hyperdjango/testkit/dbrelease.py"
_LIFECYCLE_SQL = re.compile(r"\s*(CREATE|DROP)\s+DATABASE\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Violation:
    """One database call a test may not make as written."""

    lineno: int
    reason: str
    source: str

    def __str__(self) -> str:
        return f"{self.reason} — {self.source}"


def scanned_files() -> list[pathlib.Path]:
    """Every file the rules apply to: script tests, all of tests/, the runner
    and the testkit, as the repository has them — an ignored local scratch file
    is not judged. The release module is the one place a drop is spelled."""
    shipped = repo_files(_ROOT)
    candidates = (
        sorted((_ROOT / "scripts").glob("test_*.py"))
        + sorted(tree_files((_ROOT / "tests"), "*.py"))
        + [_ROOT / "hyperdjango" / "test_runner.py"]
        + sorted(tree_files((_ROOT / "hyperdjango" / "testkit"), "*.py"))
    )
    release = (_ROOT / _RELEASE_MODULE).resolve()
    return [p for p in candidates if p.resolve() in shipped and p.resolve() != release]


def check_file(path: pathlib.Path) -> list[Violation]:
    source = read_source(path)
    if source is None:
        return []
    under_tests = (_ROOT / "tests") in path.resolve().parents
    return check_source(source, pytest_file=under_tests)


def _command_head(node: ast.expr) -> str:
    """The command an argv list literal starts with, or ``""``."""
    if not isinstance(node, ast.List) or not node.elts:
        return ""
    head = node.elts[0]
    if isinstance(head, ast.Constant) and isinstance(head.value, str):
        return head.value
    return ""


def _callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _db_command_of(node: ast.Call) -> str:
    """The database command this call runs, from its first argument."""
    if not node.args:
        return ""
    first = node.args[0]
    head = _command_head(first)
    if head in _DB_COMMANDS:
        return head
    # create_subprocess_exec("createdb", name) spells the argv positionally.
    if (
        isinstance(first, ast.Constant)
        and isinstance(first.value, str)
        and first.value in _DB_COMMANDS
    ):
        return first.value
    return ""


def _is_fixture(func: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, str]:
    """Whether ``func`` is a pytest fixture, and the scope it declared."""
    for deco in func.decorator_list:
        target = deco.func if isinstance(deco, ast.Call) else deco
        name = (
            target.attr
            if isinstance(target, ast.Attribute)
            else target.id
            if isinstance(target, ast.Name)
            else ""
        )
        if name != "fixture":
            continue
        scope = "function"
        if isinstance(deco, ast.Call):
            for kw in deco.keywords:
                if (
                    kw.arg == "scope"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    scope = kw.value.value
        return True, scope
    return False, ""


def _makes_database(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and _db_command_of(sub) in _DB_LIFECYCLE:
            return True
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and _LIFECYCLE_SQL.match(sub.value)
        ):
            return True
    return False


def check_source(source: str, *, pytest_file: bool) -> list[Violation]:
    """The rules over text, so they can be exercised without a file."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    hits: list[Violation] = []
    # Prose is not a statement: a docstring that happens to open with the
    # words is not a drop.
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))

    def _flag(node: ast.AST, reason: str) -> None:
        lineno = node.lineno
        end = node.end_lineno or lineno
        if has_marker(lines, lineno, end, MARKER_NAME):
            return
        text = lines[lineno - 1].strip() if lineno <= len(lines) else ""
        hits.append(Violation(lineno, reason, text))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            command = _db_command_of(node)
            if not command:
                continue
            callee = _callee(node)
            if callee in _BOUNDABLE and not any(
                kw.arg == "timeout" for kw in node.keywords
            ):
                _flag(node, f"`{command}` run with no timeout")
            elif callee in _UNBOUNDABLE:
                _flag(node, f"`{command}` started where no timeout can bound it")
            if command == "dropdb":
                _flag(node, _DROP_REASON)
            if pytest_file and command == "createdb":
                _flag(
                    node,
                    "a pytest file creating a database — the runner provisions "
                    "its tables (testkit.isolated_database_url)",
                )
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            if _DROP_DATABASE.match(node.value):
                _flag(node, _DROP_REASON)
            elif pytest_file and _CREATE_DATABASE.match(node.value):
                _flag(
                    node,
                    "a pytest file creating a database — the runner provisions "
                    "its tables (testkit.isolated_database_url)",
                )
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            is_fixture, scope = _is_fixture(node)
            if is_fixture and scope not in _SHARED_SCOPES and _makes_database(node):
                _flag(
                    node,
                    f"fixture `{node.name}` (scope {scope!r}) makes or drops a "
                    "database for every test that uses it",
                )

    return sorted(hits, key=lambda v: v.lineno)


def main(argv: list[str]) -> int:
    files = [pathlib.Path(p) for p in argv[1:]] or scanned_files()
    total = 0
    for path in files:
        for violation in check_file(path):
            print(f"{path}:{violation.lineno}: {violation}")
            total += 1
    if total:
        print(
            f"\nFAILED: {total} database call(s) a test may not make as written.\n"
            "Pass timeout= to every createdb/dropdb/psql subprocess, take a\n"
            "pytest file's tables from the runner (testkit.isolated_database_url)\n"
            "instead of creating a database — never once per test — and release a\n"
            "database through testkit.release_database, never by dropping it.",
            file=sys.stderr,
        )
        return 1
    print(f"OK: database calls bounded in {len(files)} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
