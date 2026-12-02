"""Statement-shape tests — the ONE authority for "what kind of statement is this".

A statement's leading keyword decides things that must be decided identically on
every path that can execute SQL. Today that is one question with real teeth:

**Is this DDL?** If it is, every prepared statement cached against this
connection may now be describing a schema that no longer exists. PostgreSQL
pins a prepared statement's PARAMETER type OIDs at Parse time and reports only
a subset of staleness as a retryable SQLSTATE — a column that changed TYPE
(``integer`` → ``bigint``, ``text`` → ``numeric``) produces none of them, so
the cached statement keeps binding the OLD parameter type and every execution
through it fails for the life of the process. The cure is to drop the cache the
moment DDL runs, which requires both dispatch paths — the direct-SQL/ORM
interface in ``database.py`` and the Django backend's cursor in
``db/pgzig_connection.py`` — to agree on what DDL is. They agree by importing
this.

Import-cycle-free by construction: this module imports nothing at all, so the
lowest layers can use it without pulling the ORM or the driver in behind it.
"""

__all__ = ["is_ddl_statement"]

#: Leading keywords that can change the shape a cached prepared statement was
#: parsed against. CREATE (a table dropped and recreated with a different column
#: type), ALTER (a column's type, a dropped column), DROP (the relation itself)
#: and TRUNCATE (a new relfilenode). Statements that only move rows or read
#: catalogs are deliberately absent — clearing the cache is cheap but not free,
#: and a false positive costs a re-Parse on the next query of every shape.
_DDL_KEYWORDS: frozenset[str] = frozenset({"create", "alter", "drop", "truncate"})

#: How much of a statement is read to find its leading keyword. A bounded prefix
#: rather than ``strip()`` on the whole string: this runs once per executed
#: statement, and a multi-kilobyte pretty-printed query must not be copied to
#: learn its first word. Long enough for every keyword above plus leading
#: whitespace or indentation.
_LEADING_KEYWORD_PREFIX = 16


def _keyword_start(sql: str) -> int:
    """Where the statement's first keyword starts: past leading whitespace,
    ``--`` line comments and ``/* */`` block comments (nested, as PostgreSQL
    allows). ``len(sql)`` when there is no keyword. Scans in place: a long
    comment header is walked, never copied."""
    i, n = 0, len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            if end < 0:
                return n
            i = end + 1
        elif sql.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            return i
    return n


def is_ddl_statement(sql: str) -> bool:
    """Whether ``sql`` is DDL that can invalidate cached prepared statements.

    Decided by the leading keyword alone, case-insensitively, ignoring leading
    whitespace, newlines and comments (an ORM emits pretty-printed SQL, and a
    schema file opens with a comment header: a statement's kind must not
    depend on its layout or on what is written before it).
    """
    start = _keyword_start(sql)
    words = sql[start : start + _LEADING_KEYWORD_PREFIX].split(maxsplit=1)
    return bool(words) and words[0].lower() in _DDL_KEYWORDS
