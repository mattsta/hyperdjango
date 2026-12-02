"""Gate: every advisory lock the platform takes on a name is scoped to the schema.

PostgreSQL scopes an advisory lock to the DATABASE. The rows such a lock stands
for — the registry an application writes, the book of one instrument, a billing
account's closes, a migration run — live in the tables of the session's current
schema, and a schema is the platform's unit of isolation (a ``search_path`` per
pool: one per deployment, one per test file in the runner's shared database).
Hashed from the key text alone, one key in two schemas was one lock: sixteen
concurrent marketplace setups in one database spent a fifth of their working
connection's time queued on each other's keys, and in a loaded full suite four
setups of four different files queued on a single key and ran out of budget
together.

So every lock on a name goes through ``hyperdjango.locks.advisory_key_sql`` —
``hashtextextended(quote_ident(current_schema()) || '.' || text, 0)`` — and
this gate refuses any other spelling in ``hyperdjango/`` and ``services/``: a
bare ``hashtext(`` / ``hashtextextended(`` anywhere but ``locks.py``, and any
``pg_advisory*`` / ``pg_try_advisory*`` call keyed by integers (a key space the
caller picked, shared by every schema).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

#: The source files a lock can be written in.
_SCANNED = (".py", ".sql", ".plpgsql")

#: The one module that spells the hash.
_AUTHORITY = REPO_ROOT / "hyperdjango" / "locks.py"

#: A hash of text computed on the server, outside the authority.
_RAW_HASH = re.compile(r"\bhashtext(?:extended)?\s*\(")
#: An advisory lock call whose first argument is a bind or literal integer —
#: the two-int (classid, objid) form or a bigint key picked by the caller.
_INT_KEYED = re.compile(
    r"\bpg_(?:try_)?advisory_(?:xact_)?(?:un)?lock(?:_shared)?\s*\(\s*"
    r"(?:\$\d+\s*::\s*(?:int|integer|bigint|int4|int8)\b|-?\d+\s*[,)])",
    re.IGNORECASE,
)


def _violations(path: Path) -> list[str]:
    source = read_source(path)
    if source is None:
        return []
    found: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith(("#", "--")):
            continue
        if path != _AUTHORITY and _RAW_HASH.search(line) or _INT_KEYED.search(line):
            found.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {stripped}")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in ("hyperdjango", "services"):
        # SQL files too: a function body shipped as .plpgsql takes its lock
        # in SQL, and a .py-only scan let one keyed on a bare name through.
        for path in sorted(
            p for suffix in _SCANNED for p in shipped((REPO_ROOT / root), f"*{suffix}")
        ):
            if exempt(path, "test_advisory_locks_are_schema_scoped"):
                continue
            out += _violations(path)
    return out


def test_the_gate_reports_both_spellings() -> None:
    """The detectors, on planted text: a raw hash and an integer key are
    reported; the authority's own expression and a prose mention are not."""
    raw = "x = 'SELECT pg_advisory_xact_lock(" + "hashtextextended($1, 0))'"
    ints = "x = 'SELECT pg_advisory_xact_lock(" + "$1::int, $2::int)'"
    literal = "x = 'SELECT pg_try_advisory_lock(" + "42)'"
    scoped = "x = f'SELECT pg_advisory_xact_lock({advisory_key_sql(\"$1\")})'"
    assert _RAW_HASH.search(raw)
    assert _INT_KEYED.search(ints)
    assert _INT_KEYED.search(literal)
    assert not _RAW_HASH.search(scoped) and not _INT_KEYED.search(scoped)


def test_every_advisory_lock_is_schema_scoped() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} advisory lock(s) keyed outside the schema scope. Take the "
        "lock through hyperdjango.locks (locked_key, or advisory_key_sql for a "
        "lock written in SQL) so one schema's writers never queue on another "
        "schema's:\n  " + "\n  ".join(found)
    )
