"""Gate: a test empties its tables with the reset verb, never with TRUNCATE.

TRUNCATE is DDL. Each one gives every table it names, every index on it, the
TOAST relation and its index and (with RESTART IDENTITY) every owned sequence
a new relation file, schedules the old files for unlink, scans the shared
buffer pool at commit and sends a relation-cache invalidation to every backend
of the database. The suite runs one database per run with a schema per file,
so a fixture that TRUNCATEs before every case pays against the host
filesystem and every other file's backends, not against the rows the case
wrote: the RBAC admin suite, which passes in 30 s alone, was killed at its
180 s ceiling in a loaded run with one TRUNCATE seen ``active`` for 21 s and
nothing blocking it.

``hyperdjango.testkit.tablereset`` is the one table-reset verb: ``DELETE``
dependents first and ``setval`` the owned sequences, in one transaction under
a lock bound that names the holder. This gate refuses a ``TRUNCATE``
statement handed to a database call (``execute``, ``query`` and the other
query verbs) in a test (``scripts/test_*.py``), a test helper
(``scripts/_*.py``), ``tests/`` or ``hyperdjango/testkit/``, except in the
files listed in ``ALLOWED``, each with the reason in words. TRUNCATE text that
is only data — input to the migration runner's destructive-statement
detector, a template filter named ``truncate`` — is not a statement run
against the database and is not refused. Benchmarks are not fixtures and are
not scanned.
"""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: A literal that starts a TRUNCATE statement: optional whitespace, the
#: keyword, then whitespace (``TRUNCATED`` in prose does not match).
_STATEMENT = re.compile(r"\s*truncate\s", re.IGNORECASE)

#: The calls that run SQL: ``Database`` query verbs and a DB-API cursor's.
_RUNS_SQL = frozenset(
    {
        "execute",
        "executemany",
        "execute_many",
        "query",
        "query_one",
        "query_val",
        "query_tuples",
        "query_json",
    }
)

#: Files that may run a TRUNCATE statement, and why. Empty: no test needs one.
ALLOWED: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class Truncate:
    """One TRUNCATE statement handed to a database call."""

    path: str
    line: int
    text: str


def _literal_head(node: ast.AST) -> str | None:
    """The leading text of a string literal or f-string, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _runs_sql(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr in _RUNS_SQL
    return isinstance(func, ast.Name) and func.id in _RUNS_SQL


def truncates_in(source: str, path: str) -> list[Truncate]:
    """Every database call in ``source`` whose statement is a TRUNCATE."""
    found: list[Truncate] = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and node.args and _runs_sql(node)):
            continue
        head = _literal_head(node.args[0])
        if head is None or not _STATEMENT.match(head):
            continue
        found.append(
            Truncate(path=path, line=node.lineno, text=head.strip().split("\n")[0])
        )
    return found


def _scanned() -> list[Path]:
    paths = [
        *sorted((REPO_ROOT / "scripts").glob("test_*.py")),
        *sorted((REPO_ROOT / "scripts").glob("_*.py")),
        *sorted(shipped((REPO_ROOT / "tests"), "*.py")),
        *sorted((REPO_ROOT / "hyperdjango" / "testkit").glob("*.py")),
    ]
    return paths


def test_no_truncate_in_test_fixtures() -> None:
    offenders: list[str] = []
    for path in _scanned():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in ALLOWED:
            continue
        source = read_source(path)
        if source is None:
            continue
        offenders.extend(
            f"{hit.path}:{hit.line}: {hit.text}" for hit in truncates_in(source, rel)
        )
    assert not offenders, (
        "a test fixture runs TRUNCATE, which rewrites every relation file of the "
        "tables and invalidates every backend of the run database; empty the "
        "tables with hyperdjango.testkit.tablereset.reset_tables / "
        "reset_named_tables:\n  " + "\n  ".join(offenders)
    )


def test_every_allowed_file_still_truncates() -> None:
    """An allowance whose file no longer runs a TRUNCATE is stale and goes."""
    stale: list[str] = []
    for rel in ALLOWED:
        source = read_source(REPO_ROOT / rel)
        if source is None or not truncates_in(source, rel):
            stale.append(rel)
    assert not stale, f"allowances with nothing left to allow: {stale}"


def test_the_detector_sees_each_spelling() -> None:
    source = (
        'await db.execute("TRUNCATE t")\n'
        'await h.db.execute(f"TRUNCATE {t}")\n'
        'cursor.execute("  truncate t RESTART IDENTITY")\n'
        'await db.execute("DELETE FROM t")\n'
        'runner._check_destructive(["TRUNCATE sessions;"])\n'
        'check("truncate basic", render("{{ s|truncate(5) }}") == "x")\n'
        'log("the value TRUNCATED at 200 characters")\n'
    )
    lines = sorted(hit.line for hit in truncates_in(source, "x.py"))
    assert lines == [1, 2, 3], lines
