"""Every UPDATE pyjobby makes moves the row's ``updated_at``.

Every pyjobby table is a TimestampMixin model (``hyperdjango/jobs/models.py``):
``updated_at`` says when the row was last written. ``save()`` keeps it on
the ORM path, but pyjobby writes with SQL statements, so each statement must
set it itself. Before this gate the tables that gained the column in the
TimestampMixin conversion were never updated by anything: a worker's
heartbeat, a DXE step re-recorded, a mailbox message consumed and a DAG
completed all left ``updated_at`` at the row's insert time.

What this holds: every ``UPDATE <pyjobby table> SET ...`` and every ``ON
CONFLICT ... DO UPDATE SET ...`` in the package's Python and PL/pgSQL names
``updated_at`` in its SET clause, except the sites in :data:`_EXEMPT`, each
with its reason.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from hyperdjango.immortal import immortal

PACKAGE = Path(__file__).resolve().parents[3] / "hyperdjango" / "jobs"

#: An UPDATE (or upsert's DO UPDATE) and its SET clause, to where the clause
#: ends: WHERE, RETURNING, FROM, the statement's end.
_STATEMENT = immortal(
    re.compile(
        r"(?:\bUPDATE\s+(?P<table>jorb[a-z_]*)(?:\s+(?:AS\s+)?[a-z_]+)?\s+SET\b"
        r"|\bON\s+CONFLICT\b[^;]*?\bDO\s+UPDATE\s+SET\b)"
        r"(?P<clause>.*?)(?=\bWHERE\b|\bRETURNING\b|\bFROM\b|;|\Z)",
        re.DOTALL | re.IGNORECASE,
    )
)

#: (file relative to the package, a text the SET clause starts with) → why it
#: does not set updated_at.
_EXEMPT: frozendict[tuple[str, str], str] = frozendict(
    {
        ("client.py", "awaited = TRUE"): (
            "the demand latch a waiter sets before it waits: not a change to "
            "the job, and it must stay a HOT update -- jorb_inflight_idx indexes "
            "(state, updated_at), so moving updated_at would rewrite every index "
            "entry on the waiter's path"
        ),
        ("live_feed.py", "awaited = TRUE"): (
            "the same demand latch, set by the dashboard's waiters"
        ),
        ("bench.py", "awaited = TRUE"): (
            "the same demand latch, in the benchmark's waiters"
        ),
        ("admin_api.py", "{}"): (
            "the SET clause is built from a list, and updated_at is appended to "
            "it on every edit (update_schedule)"
        ),
    }
)

#: Modules whose UPDATEs shape synthetic rows rather than write domain state.
_EXEMPT_MODULES: frozendict[str, str] = frozendict(
    {
        "bench.py": (
            "hyper jobs bench shapes the synthetic rows a plan is measured against "
            "(states, lanes, groups); the shapes are the measurement and are "
            "not the jobs' history"
        ),
    }
)


def _texts(path: Path) -> list[tuple[int, str]]:
    """Every SQL-bearing string of a module: whole f-strings (with ``{}`` for
    each interpolation) and plain constants that are not f-string parts; a
    ``.plpgsql`` body whole."""
    source = path.read_text()
    if path.suffix == ".plpgsql":
        return [(1, source)]
    tree = ast.parse(source)
    parts = {
        id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values
    }
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in parts:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            found.append(
                (
                    node.lineno,
                    "".join(
                        v.value if isinstance(v, ast.Constant) else "{}"
                        for v in node.values
                    ),
                )
            )
    return found


def missing_updated_at(text: str) -> list[str]:
    """The SET clauses in ``text`` that do not name updated_at."""
    return [
        m.group("clause").strip()
        for m in _STATEMENT.finditer(text)
        if "updated_at" not in m.group("clause")
    ]


def _offenders() -> list[str]:
    found: list[str] = []
    for path in sorted([*PACKAGE.rglob("*.py"), *PACKAGE.rglob("*.plpgsql")]):
        relative = path.relative_to(PACKAGE).as_posix()
        if relative in _EXEMPT_MODULES:
            continue
        for line, text in _texts(path):
            for clause in missing_updated_at(text):
                if any(
                    name == relative and clause.startswith(start)
                    for name, start in _EXEMPT
                ):
                    continue
                found.append(f"{relative}:{line}: SET {clause[:70]!r}")
    return found


def test_every_update_sets_updated_at() -> None:
    offenders = _offenders()
    assert offenders == [], (
        "an UPDATE of a pyjobby table that does not set updated_at = now() "
        "(add it, or exempt the site here with why):\n  " + "\n  ".join(offenders)
    )


def test_the_detector_sees_the_shapes() -> None:
    assert missing_updated_at("UPDATE jorb SET priority = $2 WHERE id = $1") == [
        "priority = $2"
    ]
    assert (
        missing_updated_at(
            "UPDATE jorb SET priority = $2, updated_at = now() WHERE id = $1"
        )
        == []
    )
    assert missing_updated_at("UPDATE jorb_worker w SET idle = $2 WHERE w.id = $1") == [
        "idle = $2"
    ]
    upsert = "INSERT INTO jorb_step (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET b = 2 RETURNING id"
    assert missing_updated_at(upsert) == ["b = 2"]
    assert missing_updated_at("SELECT 1 FROM jorb FOR UPDATE SKIP LOCKED") == []
