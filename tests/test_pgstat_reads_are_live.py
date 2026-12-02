"""Gate: test code reads ``pg_stat_*`` views through ``testkit.pgactivity``.

PostgreSQL answers ``pg_stat_activity`` (and the other statistics views)
inside a transaction from a copy taken at the transaction's first read of
them. A backend born after that read is invisible to every later read in the
same transaction, so a harness that polls "is the other session blocked on my
lock" from a connection inside a transaction can wait out its bound while the
condition is true — the marketplace batch race flaked exactly so.
``hyperdjango.testkit.pgactivity`` drops the copy before each read
(``count_backends``, ``wait_for_backends``, ``count_backends_on_pool``,
``activity_rows``); ``scripts/test_pgactivity_live.py`` proves it sees a
late-born backend where the plain read does not.

The scan reads every string literal (implicitly concatenated literals are one
literal; an f-string contributes its literal parts) in ``scripts/**/*.py``,
``tests/**/*.py``, ``hyperdjango/testkit/**/*.py`` and
``hyperdjango/test_runner.py`` and fails on one that reads FROM or JOINs a
``pg_stat_*`` / ``pg_statio_*`` view, unless the literal is handed to
``activity_rows`` (directly, or through the one name it is bound to) or the
file is in ``ALLOWED`` with the reason it cannot see a stale copy. An
allowlisted file that no longer reads a view is reported too.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: A read FROM or JOIN of a statistics view. Requiring the FROM/JOIN keeps
#: prose ("found in pg_stat_activity") and function calls
#: (``pg_stat_clear_snapshot()``, ``pg_stat_reset()``) out.
_PGSTAT_READ = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:pg_catalog\.)?(pg_stat(?:io)?_[a-z_]+)\b",
    re.IGNORECASE,
)

#: The helpers that drop the statistics copy before running the SQL given.
_HELPERS = frozenset({"activity_rows"})

#: The helper module itself: it is where the reads live.
_HELPER_MODULE = "hyperdjango/testkit/pgactivity.py"

#: (repo-relative path) -> why its direct read cannot see a stale copy.
ALLOWED: dict[str, str] = {
    "tests/test_catalog_queries_are_schema_scoped.py": (
        "no read: the pg_stat_activity statements are the probe source its "
        "detector test parses, never executed"
    ),
    "scripts/test_hyperpager_drills.py": (
        "the pg_stat_replication read is one psql session of its own "
        "(Cluster.query_value) on the primary this file started: a new "
        "session, one autocommit statement, so its own copy"
    ),
    "scripts/test_db_connect_tls_socket_failover.py": (
        "every read is one autocommit statement (its own transaction, so its "
        "own copy) on a cluster this file started; the session reads describe "
        "the reading backend itself, which exists before the read"
    ),
    "scripts/test_db_connect_gssapi.py": (
        "the pg_stat_gssapi reads are one autocommit statement on a new pool "
        "describing the reading backend's own session, which exists before the "
        "read, on a cluster this file started; the wait for the running "
        "statement goes through count_backends_on_pool"
    ),
    "scripts/test_db_query_cancel.py": (
        "every read is one autocommit statement on a raw pool handle (its own "
        "transaction, so its own copy) on a cluster this file started"
    ),
    "scripts/test_pgactivity_live.py": (
        "the proof: it makes the plain read from inside a transaction ON "
        "PURPOSE, to show it misses a late-born backend"
    ),
    "scripts/test_runner_database_slots.py": (
        "every read is its own `psql` process — a new session, so a new "
        "transaction and a new copy per read"
    ),
    "scripts/test_runner_stops_every_process.py": (
        "every read is its own `psql` process (a new session per read)"
    ),
    "scripts/test_runner_lock_snapshot.py": (
        "every read is its own `psql` process (a new session per read)"
    ),
    "scripts/test_slot_reset_progress.py": (
        "every read is its own `psql` process (a new session per read)"
    ),
    "scripts/bench_drop_database_checkpoint.py": (
        "every sample is its own `psql` process (a new session per read)"
    ),
    "hyperdjango/test_runner.py": (
        "a one-shot `psql -Atc` read of which databases have connections"
    ),
    "hyperdjango/testkit/dbslots.py": (
        "`psql` scripts in autocommit; the terminate read is a one-shot of the "
        "session's own, and ends every backend the read lists"
    ),
    "hyperdjango/testkit/hangreport.py": (
        "a one-shot `psql` snapshot of the stalled backends, in a new session"
    ),
    "tests/test_pgstat_reads_are_live.py": (
        "the detector's own probe source, a string the scan is run on"
    ),
}


@dataclass(frozen=True, slots=True)
class PgstatSite:
    """One direct statistics-view read: where it is and the view it reads."""

    path: str
    line: int
    view: str


def _literal_text(node: ast.AST) -> str | None:
    """The literal SQL text of a string constant or an f-string's literal parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    return None


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def direct_sites_in(source: str, rel: str) -> list[PgstatSite]:
    """Every statistics-view read in one module that does not go through a
    helper."""
    if rel == _HELPER_MODULE:
        return []
    tree = ast.parse(source, filename=rel)
    parents: dict[int, ast.AST] = {}
    fstring_parts: set[int] = set()
    helper_names: set[str] = set()
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
        if isinstance(node, ast.JoinedStr):
            fstring_parts.update(id(part) for part in node.values)
        if isinstance(node, ast.Call) and _call_name(node) in _HELPERS:
            helper_names.update(a.id for a in node.args if isinstance(a, ast.Name))
    sites: list[PgstatSite] = []
    for node in ast.walk(tree):
        if id(node) in fstring_parts:
            continue
        text = _literal_text(node)
        if text is None:
            continue
        read = _PGSTAT_READ.search(text)
        if read is None:
            continue
        # Climb through a concatenation to what receives the SQL.
        holder: ast.AST = node
        parent = parents.get(id(holder))
        while isinstance(parent, ast.BinOp):
            holder = parent
            parent = parents.get(id(holder))
        if isinstance(parent, ast.Call) and _call_name(parent) in _HELPERS:
            continue
        if (
            isinstance(parent, ast.Assign)
            and len(parent.targets) == 1
            and isinstance(parent.targets[0], ast.Name)
            and parent.targets[0].id in helper_names
        ):
            continue
        sites.append(PgstatSite(rel, node.lineno, read.group(1)))
    return sites


def direct_sites(path: Path) -> list[PgstatSite]:
    source = read_source(path)
    if source is None:
        return []
    return direct_sites_in(source, path.relative_to(REPO_ROOT).as_posix())


def _scanned_files() -> list[Path]:
    return sorted(
        {
            *shipped((REPO_ROOT / "scripts"), "*.py"),
            *shipped((REPO_ROOT / "tests"), "*.py"),
            *shipped((REPO_ROOT / "hyperdjango" / "testkit"), "*.py"),
            REPO_ROOT / "hyperdjango" / "test_runner.py",
        }
    )


def _all_sites() -> list[PgstatSite]:
    return [site for path in _scanned_files() for site in direct_sites(path)]


def test_every_pgstat_read_in_test_code_is_live() -> None:
    offenders = [site for site in _all_sites() if site.path not in ALLOWED]
    assert not offenders, (
        "direct pg_stat_* reads in test code (read through "
        "hyperdjango.testkit.pgactivity — count_backends / wait_for_backends / "
        "count_backends_on_pool / activity_rows — which drop PostgreSQL's "
        "per-transaction statistics copy first; or allowlist with the reason "
        "the read cannot see a stale copy):\n"
        + "\n".join(f"  {s.path}:{s.line}  reads {s.view}" for s in offenders)
    )


def test_allowlist_holds_only_live_entries() -> None:
    live = {site.path for site in _all_sites()}
    stale = sorted(path for path in ALLOWED if path not in live)
    assert not stale, f"allowlisted files with no direct pg_stat_* read: {stale}"


def test_the_scan_sees_a_direct_read() -> None:
    """The detector itself: a direct read is found; one handed to the helper,
    prose and a function call are not."""
    source = (
        'A = "SELECT count(*) FROM pg_stat_activity WHERE pid = $1"\n'
        'B = ("SELECT pid FROM pg_stat_activity "\n'
        '     "WHERE application_name = $1")\n'
        "rows = activity_rows(db, B)\n"
        "C = f\"SELECT count(*) FROM pg_stat_activity WHERE datname = '{A}'\"\n"
        'D = "the backend is found in pg_stat_activity"\n'
        'E = "SELECT pg_stat_clear_snapshot()"\n'
        'F = activity_rows(db, "SELECT 1 FROM pg_catalog.pg_stat_activity")\n'
        'G = "SELECT num_requested FROM pg_stat_checkpointer"\n'
        'H = "SELECT * FROM pg_locks l JOIN pg_stat_activity a USING (pid)"\n'
    )
    found = direct_sites_in(source, "probe.py")
    assert [(s.line, s.view) for s in found] == [
        (1, "pg_stat_activity"),
        (5, "pg_stat_activity"),
        (9, "pg_stat_checkpointer"),
        (10, "pg_stat_activity"),
    ], found
