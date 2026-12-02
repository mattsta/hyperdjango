"""Gate: every catalogue read names the schema it is asking about.

The PostgreSQL catalogue is database-wide. ``pg_indexes WHERE tablename = 'x'``,
``information_schema.columns WHERE table_name = 'x'`` and ``pg_class WHERE
relname = 'x'`` answer about EVERY schema's ``x``: in a database that holds
more than one schema they return another schema's table, several rows where the
caller expected one, or a row where the caller's own schema has none.

That is the everyday shape of two things this platform does. The test runner
isolates each ``db_isolated`` file as a SCHEMA inside one shared run database,
so a test that reads the catalogue by bare table name reads whichever file's
same-named table the catalogue returns first. And an application whose
connection carries a ``search_path`` (schema-per-tenant, a staging schema) has
its tables outside ``public``, so a platform function that reads the catalogue
by bare name — the migration introspector, the schema repairer, a doctor probe —
diffs, repairs or reports on a table the application never wrote to. The
``information_schema`` constraint views add a cost of their own: joined by
``constraint_name`` alone they evaluate privilege functions over every schema of
a busy run database, which has sat a single assertion for minutes.

A catalogue read is scoped when its SQL carries one of: ``schemaname`` /
``table_schema`` / ``constraint_schema`` (the views' own schema columns),
``current_schema``, ``relnamespace`` / ``connamespace`` / ``nspname`` (a
namespace join), or ``::regclass`` / ``to_regclass`` / ``pg_table_is_visible``
(search-path resolution to exactly one relation: ``pg_table_is_visible`` is
true only for the relation an unqualified name resolves to). The scan reads every string literal (implicitly
concatenated literals are one literal; an f-string contributes its literal
parts) in ``scripts/test_*.py``, ``tests/**/*.py`` and ``hyperdjango/**/*.py`` and
fails on a literal that reads a catalogue relation with none of them.

A site that deliberately spans schemas goes in ``ALLOWED`` with its reason; an
allowlisted file that no longer holds an unscoped read is reported too, so the
list cannot outlive what it excuses.

``pg_stat_activity`` has no schema at all, and ``datname = current_database()``
does not give it one: the doctor's ``jobs/housekeeping`` check counted
scheduler sessions there by ``application_name``, so two schemas in one
database read each other's schedulers and a schema with none passed. In the
platform's own code (``hyperdjango/**``) a statement that reads it answers for
a schema only through ``pg_locks`` on a schema-scoped key -- an advisory key
built by ``advisory_key_sql`` (an f-string calling it) or a relation resolved
by ``to_regclass``/``::regclass`` -- and anything else is refused unless its
file is in ``ACTIVITY_ALLOWED`` with the reason it answers for the database or
the host on purpose. Only statements are read (the literal starts with
``SELECT``/``WITH``): a remedy that shows an operator a query is prose.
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

#: A read FROM or JOIN of a catalogue relation that is keyed by relation name.
#: Requiring the FROM/JOIN keeps prose ("visible in pg_indexes") out.
_CATALOG_READ = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:pg_catalog\.)?"
    r"(pg_indexes|pg_tables|pg_views|pg_matviews|pg_sequences"
    r"|pg_stat_user_tables|pg_statio_user_tables"
    r"|pg_class|pg_attribute|pg_constraint|pg_index|pg_trigger"
    r"|information_schema\.[a-z_]+)\b",
    re.IGNORECASE,
)

#: Any one of these in the same literal scopes the read to a schema.
_SCOPE = re.compile(
    r"schemaname|table_schema|constraint_schema|current_schema|relnamespace"
    r"|connamespace|nspname|::regclass|to_regclass|pg_table_is_visible",
    re.IGNORECASE,
)

#: (repo-relative path) -> why its unscoped catalogue read is deliberate.
ALLOWED: dict[str, str] = {}

#: A statement reading ``pg_stat_activity`` (which has no schema).
_ACTIVITY_READ = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:pg_catalog\.)?pg_stat_activity\b", re.IGNORECASE
)

#: A literal that is a statement, not prose quoting one.
_STATEMENT = re.compile(r"\A[\s(]*(?:SELECT|WITH)\b", re.IGNORECASE)

#: (repo-relative path) -> why its pg_stat_activity reads answer for the
#: database or the host, never for one schema.
ACTIVITY_ALLOWED: dict[str, str] = {
    "hyperdjango/test_runner.py": "the runner's own databases on the host "
    "(which runner databases still have sessions), not a schema",
    "hyperdjango/testkit/dbslots.py": "a slot is a whole database: ending every "
    "session of it before a reset or a drop",
    "hyperdjango/testkit/hangreport.py": "a stalled file's report names every "
    "waiting or blocking backend on the host",
    "hyperdjango/testkit/pgactivity.py": "the test kit's activity reader: its "
    "callers state what they count (a pid, a test's own application_name, a "
    "database), never a schema",
}


@dataclass(frozen=True, slots=True)
class CatalogSite:
    """One unscoped catalogue read: where it is and the relation it reads."""

    path: str
    line: int
    relation: str


def _literal_text(node: ast.expr) -> str | None:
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


def unscoped_sites(path: Path) -> list[CatalogSite]:
    """Every unscoped catalogue read in ``path`` (nothing when it is gone)."""
    source = read_source(path)
    if source is None:
        return []
    return unscoped_sites_in(source, path.relative_to(REPO_ROOT).as_posix())


def unscoped_sites_in(source: str, rel: str) -> list[CatalogSite]:
    """Every unscoped catalogue read in one module's source text."""
    tree = ast.parse(source, filename=rel)
    sites: list[CatalogSite] = []
    fstring_parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            fstring_parts.update(id(part) for part in node.values)
    for node in ast.walk(tree):
        if id(node) in fstring_parts:
            continue
        text = _literal_text(node)
        if text is None:
            continue
        read = _CATALOG_READ.search(text)
        if read is None or _SCOPE.search(text):
            continue
        sites.append(CatalogSite(rel, node.lineno, read.group(1)))
    return sites


def _advisory_keyed(node: ast.expr) -> bool:
    """Whether ``node`` is an f-string that builds its key with
    ``advisory_key_sql`` (the schema-scoped advisory key)."""
    if not isinstance(node, ast.JoinedStr):
        return False
    for part in node.values:
        if not isinstance(part, ast.FormattedValue):
            continue
        call = part.value
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else ""
        )
        if name == "advisory_key_sql":
            return True
    return False


def unscoped_activity_sites_in(source: str, rel: str) -> list[CatalogSite]:
    """Every statement in one module that reads ``pg_stat_activity`` with no
    schema-scoped key through ``pg_locks``."""
    tree = ast.parse(source, filename=rel)
    sites: list[CatalogSite] = []
    fstring_parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            fstring_parts.update(id(part) for part in node.values)
    for node in ast.walk(tree):
        if id(node) in fstring_parts:
            continue
        text = _literal_text(node)
        if text is None or not _STATEMENT.search(text):
            continue
        if _ACTIVITY_READ.search(text) is None:
            continue
        keyed = re.search(r"\bpg_locks\b", text, re.IGNORECASE) is not None and (
            _advisory_keyed(node)
            or re.search(r"::regclass|to_regclass", text, re.IGNORECASE) is not None
        )
        if not keyed:
            sites.append(CatalogSite(rel, node.lineno, "pg_stat_activity"))
    return sites


def _activity_sites() -> list[CatalogSite]:
    found: list[CatalogSite] = []
    for path in shipped((REPO_ROOT / "hyperdjango"), "*.py"):
        source = read_source(path)
        if source is None:
            continue
        found.extend(
            unscoped_activity_sites_in(source, path.relative_to(REPO_ROOT).as_posix())
        )
    return found


def _scanned_files() -> list[Path]:
    return sorted(
        [
            *(REPO_ROOT / "scripts").glob("test_*.py"),
            *shipped((REPO_ROOT / "tests"), "*.py"),
            *shipped((REPO_ROOT / "hyperdjango"), "*.py"),
        ]
    )


def _all_sites() -> list[CatalogSite]:
    return [site for path in _scanned_files() for site in unscoped_sites(path)]


def test_every_catalogue_read_is_schema_scoped() -> None:
    offenders = [site for site in _all_sites() if site.path not in ALLOWED]
    assert not offenders, (
        "catalogue reads with no schema scope (add schemaname/table_schema = "
        "current_schema(), relnamespace, or resolve the table with "
        "'name'::regclass / to_regclass(...)):\n"
        + "\n".join(f"  {s.path}:{s.line}  reads {s.relation}" for s in offenders)
    )


def test_allowlist_holds_only_live_entries() -> None:
    live = {site.path for site in _all_sites()}
    stale = sorted(path for path in ALLOWED if path not in live)
    assert not stale, f"allowlisted files with no unscoped catalogue read: {stale}"


def test_the_scan_sees_an_unscoped_read() -> None:
    """The detector itself: an unscoped read is found, a scoped one is not."""
    source = (
        'A = "SELECT indexname FROM pg_indexes WHERE tablename = $1"\n'
        'B = ("SELECT column_name FROM information_schema.columns "\n'
        '     "WHERE table_schema = current_schema() AND table_name = $1")\n'
        "C = f\"SELECT relpersistence FROM pg_class WHERE relname = '{A}'\"\n"
        'D = "SELECT 1 FROM pg_class WHERE oid = to_regclass($1)"\n'
        'E = "the index is visible in pg_indexes"\n'
    )
    found = unscoped_sites_in(source, "probe.py")
    assert [(s.line, s.relation) for s in found] == [
        (1, "pg_indexes"),
        (4, "pg_class"),
    ], found


def test_no_activity_read_answers_for_a_schema() -> None:
    offenders = [
        site for site in _activity_sites() if site.path not in ACTIVITY_ALLOWED
    ]
    assert not offenders, (
        "pg_stat_activity has no schema: these statements count or name "
        "sessions with nothing scoping them to one (hold a schema-scoped "
        "advisory key -- hyperdjango.locks.advisory_key_sql -- and read "
        "pg_locks for it, as jobs.db.FIRERS_SQL does; or, when the read answers "
        "for the database or the host on purpose, add the file to "
        "ACTIVITY_ALLOWED with why):\n"
        + "\n".join(f"  {s.path}:{s.line}" for s in offenders)
    )


def test_activity_allowlist_holds_only_live_entries() -> None:
    live = {site.path for site in _activity_sites()}
    stale = sorted(path for path in ACTIVITY_ALLOWED if path not in live)
    assert not stale, f"allowlisted files with no unscoped activity read: {stale}"


def test_the_scan_sees_an_activity_count_answering_for_a_schema() -> None:
    """The detector: a session count by application_name -- even confined to
    the current database -- is found; a pg_locks read on a schema-scoped
    advisory key or on a relation is not; prose quoting a query is not."""
    source = (
        'A = ("SELECT COUNT(*) FROM pg_stat_activity "\n'
        '     "WHERE datname = current_database() AND application_name = ANY($1)")\n'
        "B = (f\"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) \"\n"
        '     "SELECT a.pid FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid, k "\n'
        "     \"WHERE l.locktype = 'advisory'\")\n"
        'C = ("SELECT l.pid FROM pg_locks l LEFT JOIN pg_stat_activity a "\n'
        '     "ON a.pid = l.pid WHERE l.relation = to_regclass($1)")\n'
        'D = "find it with \\"SELECT pid FROM pg_stat_activity\\" and end it"\n'
        'E = "SELECT pid FROM pg_locks l JOIN pg_stat_activity a USING (pid)"\n'
    )
    found = unscoped_activity_sites_in(source, "probe.py")
    assert [s.line for s in found] == [1, 9], found
