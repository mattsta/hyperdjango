"""What a schema holds, as comparable text: the proof that two ways of
building a schema built the same one.

Two installs are "the same schema" when every catalog object either one holds
is the other's too, by its full definition: a table's persistence and storage
parameters, each column's type, nullability, default, identity and
generation, every constraint (its deferrability included), every index (its
predicate, method, operator classes and storage parameters included), every
trigger (its WHEN clause, timing and deferral included), every function by its
whole definition (language, volatility, security, its ``SET`` clauses and its
body), every view by its query, every enum by its labels in order, every
sequence by its parameters, and — when asked — every comment.

It reads the CATALOG, never a recorded version: a version is exactly what a
stale database lies about. Uses: proving an upgraded install is
indistinguishable from a fresh one, and that the schema ``hyper setup`` builds
from models is the one an SQL install built.

The snapshot is of the connection's ``current_schema()``. Its name is taken
out of every line — PostgreSQL qualifies a name its search path does not
show, and a function's ``SET search_path`` names the schema it was pinned to —
so two installs in two schemas compare equal when their shapes do.

Column ORDER is not compared: nothing a model or a query keyed by name can
observe depends on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.immortal import immortal

#: Every catalog object of the current schema, one line each. A ``%s`` in a
#: comment line's text is the comment, so a comment that changed is a line
#: that differs. ``{comments}`` is replaced by the comment branches or
#: nothing.
_OBJECTS_SQL = """
WITH ns AS (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
SELECT line FROM (
    SELECT format('table %s kind=%s persistence=%s options=%s', c.relname,
                  c.relkind, c.relpersistence,
                  coalesce(array_to_string(c.reloptions, ','), '-')) AS line
      FROM pg_class c
     WHERE c.relnamespace = (SELECT oid FROM ns) AND c.relkind IN ('r', 'p', 'v', 'm')
    UNION ALL
    SELECT format('column %s.%s %s notnull=%s default=%s identity=%s generated=%s',
                  c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
                  a.attnotnull, coalesce(pg_get_expr(d.adbin, d.adrelid), '-'),
                  coalesce(nullif(a.attidentity, ''), '-'),
                  coalesce(nullif(a.attgenerated, ''), '-'))
      FROM pg_attribute a
      JOIN pg_class c ON c.oid = a.attrelid
      LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
     WHERE c.relnamespace = (SELECT oid FROM ns) AND c.relkind IN ('r', 'p', 'v', 'm')
       AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT format('constraint %s.%s %s', c.relname, co.conname, pg_get_constraintdef(co.oid))
      FROM pg_constraint co JOIN pg_class c ON c.oid = co.conrelid
     WHERE c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('index %s options=%s', pg_get_indexdef(i.indexrelid),
                  coalesce(array_to_string(ic.reloptions, ','), '-'))
      FROM pg_index i
      JOIN pg_class ic ON ic.oid = i.indexrelid
     WHERE ic.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('trigger %s', pg_get_triggerdef(t.oid))
      FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
     WHERE c.relnamespace = (SELECT oid FROM ns) AND NOT t.tgisinternal
    UNION ALL
    SELECT format('function %s(%s) %s', p.proname,
                  pg_get_function_identity_arguments(p.oid),
                  CASE WHEN p.prokind IN ('a', 'w') THEN p.prokind::text
                       ELSE pg_get_functiondef(p.oid) END)
      FROM pg_proc p
     WHERE p.pronamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('view %s %s', c.relname, pg_get_viewdef(c.oid, true))
      FROM pg_class c
     WHERE c.relnamespace = (SELECT oid FROM ns) AND c.relkind IN ('v', 'm')
    UNION ALL
    SELECT format('enum %s = %s', t.typname,
                  (SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder)
                     FROM pg_enum e WHERE e.enumtypid = t.oid))
      FROM pg_type t
     WHERE t.typnamespace = (SELECT oid FROM ns) AND t.typtype = 'e'
    UNION ALL
    SELECT format('sequence %s owner=%s %s start=%s increment=%s min=%s max=%s cache=%s cycle=%s',
                  c.relname,
                  coalesce((SELECT o.relname || '.' || a.attname
                              FROM pg_depend d
                              JOIN pg_class o ON o.oid = d.refobjid
                              JOIN pg_attribute a ON a.attrelid = d.refobjid
                                                 AND a.attnum = d.refobjsubid
                             WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                               AND d.refclassid = 'pg_class'::regclass
                               AND d.deptype IN ('a', 'i')), '-'),
                  format_type(s.seqtypid, NULL), s.seqstart,
                  s.seqincrement, s.seqmin, s.seqmax, s.seqcache, s.seqcycle)
      FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid
     WHERE c.relnamespace = (SELECT oid FROM ns)
    {comments}
) objects
"""

#: The comment branches: tables, columns, constraints, indexes, triggers,
#: functions and types.
_COMMENTS_SQL = """
    UNION ALL
    SELECT format('comment table %s %s', c.relname, ds.description)
      FROM pg_description ds JOIN pg_class c ON c.oid = ds.objoid
     WHERE ds.classoid = 'pg_class'::regclass AND ds.objsubid = 0
       AND c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('comment column %s.%s %s', c.relname, a.attname, ds.description)
      FROM pg_description ds
      JOIN pg_class c ON c.oid = ds.objoid
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ds.objsubid
     WHERE ds.classoid = 'pg_class'::regclass AND ds.objsubid > 0
       AND c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('comment constraint %s.%s %s', c.relname, co.conname, ds.description)
      FROM pg_description ds
      JOIN pg_constraint co ON co.oid = ds.objoid
      JOIN pg_class c ON c.oid = co.conrelid
     WHERE ds.classoid = 'pg_constraint'::regclass
       AND c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('comment trigger %s.%s %s', c.relname, t.tgname, ds.description)
      FROM pg_description ds
      JOIN pg_trigger t ON t.oid = ds.objoid
      JOIN pg_class c ON c.oid = t.tgrelid
     WHERE ds.classoid = 'pg_trigger'::regclass
       AND c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('comment function %s(%s) %s', p.proname,
                  pg_get_function_identity_arguments(p.oid), ds.description)
      FROM pg_description ds JOIN pg_proc p ON p.oid = ds.objoid
     WHERE ds.classoid = 'pg_proc'::regclass
       AND p.pronamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT format('comment type %s %s', t.typname, ds.description)
      FROM pg_description ds JOIN pg_type t ON t.oid = ds.objoid
     WHERE ds.classoid = 'pg_type'::regclass
       AND t.typnamespace = (SELECT oid FROM ns)
"""

_WITH_COMMENTS = _OBJECTS_SQL.replace("{comments}", _COMMENTS_SQL)
_WITHOUT_COMMENTS = _OBJECTS_SQL.replace("{comments}", "")

#: What stands in for the schema's own name in a line.
SCHEMA_TOKEN = "<schema>"

#: The words of a line that name a table, in the order the line kinds put
#: them: ``table <name>``, ``column <name>.``, ``constraint <name>.``,
#: ``comment column|constraint|trigger <name>.``, ``comment table <name>``.
_LINE_TABLE = immortal(
    re.compile(
        r"(?:table|column|constraint|comment (?:table|column|constraint|trigger)) "
        r"([^ .]+)"
    )
)

#: The table a ``sequence`` line's owning column is in (``owner=table.column``).
_OWNER = immortal(re.compile(r" owner=([^ .]+)\."))

#: A function definition's pinned search path, to the end of its line.
_SEARCH_PATH = immortal(re.compile(r"SET search_path TO [^\n]*"))

#: The table an ``index``/``trigger`` line is ON (``... ON [ONLY] name ...``).
_ON_TABLE = immortal(re.compile(r" ON (?:ONLY )?([^ (]+)"))


@dataclass(frozen=True, slots=True)
class CatalogDifference:
    """What one snapshot holds that the other does not: each side's lines,
    sorted. Empty on both sides when the schemas are the same."""

    only_left: tuple[str, ...]
    only_right: tuple[str, ...]

    @property
    def same(self) -> bool:
        return not self.only_left and not self.only_right

    def report(self, left: str = "left", right: str = "right") -> str:
        """The difference as text a failed assertion prints."""
        out = [f"only in {left}:", *(f"  {line}" for line in self.only_left)]
        out += [f"only in {right}:", *(f"  {line}" for line in self.only_right)]
        return "\n".join(out)


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Every catalog object of one schema, as sorted lines with the schema's
    name replaced by :data:`SCHEMA_TOKEN`."""

    lines: tuple[str, ...]

    def kinds(self) -> frozendict[str, int]:
        """How many lines of each kind (``table``, ``index``, ``comment``...)."""
        counts: dict[str, int] = {}
        for line in self.lines:
            kind = line.partition(" ")[0]
            counts[kind] = counts.get(kind, 0) + 1
        return frozendict(counts)

    def difference(self, other: CatalogSnapshot) -> CatalogDifference:
        mine = frozenset(self.lines)
        theirs = frozenset(other.lines)
        return CatalogDifference(
            only_left=tuple(sorted(mine - theirs)),
            only_right=tuple(sorted(theirs - mine)),
        )


def _line_table(line: str) -> str | None:
    """The table a line belongs to, when it belongs to one."""
    kind = line.partition(" ")[0]
    if kind == "sequence":
        found = _OWNER.search(line)
    elif kind in ("index", "trigger"):
        found = _ON_TABLE.search(line)
    else:
        found = _LINE_TABLE.match(line)
    return found.group(1) if found is not None else None


def _without_schema(line: str, schema: str) -> str:
    """``line`` with every ``schema.`` qualifier (bare or quoted) dropped, and
    the schema named in a function's ``SET search_path`` replaced by
    :data:`SCHEMA_TOKEN`. Only there: the same word in a comment or a string
    is the line's own text."""
    name = re.escape(schema)
    line = re.sub(rf'(?:"{name}"|\b{name}\b)\.', "", line)
    word = re.compile(rf"""(?:"{name}"|'{name}'|\b{name}\b)""")
    return _SEARCH_PATH.sub(lambda found: word.sub(SCHEMA_TOKEN, found.group(0)), line)


async def snapshot(
    database: Database,
    *,
    comments: bool = True,
    exclude_tables: frozenset[str] = frozenset(),
) -> CatalogSnapshot:
    """The catalog snapshot of ``database``'s current schema.

    ``comments=False`` leaves comments out (an upgrade that only re-worded
    one is the same schema for an upgrade check). ``exclude_tables`` names
    tables whose lines (columns, constraints, indexes, triggers, comments)
    are left out — a harness's own bookkeeping table in the schema it
    snapshots.
    """
    schema = await database.query_val("SELECT current_schema()")
    if schema is None:
        raise LookupError(
            "the connection has no current schema: its search_path names no "
            "schema that exists"
        )
    rows = await database.query(_WITH_COMMENTS if comments else _WITHOUT_COMMENTS)
    lines = sorted(
        cleaned
        for row in rows
        if (cleaned := _without_schema(row["line"], schema))
        and _line_table(cleaned) not in exclude_tables
    )
    return CatalogSnapshot(lines=tuple(lines))


__all__ = [
    "SCHEMA_TOKEN",
    "CatalogDifference",
    "CatalogSnapshot",
    "snapshot",
]
