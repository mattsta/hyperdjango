"""An UNLOGGED table's own sequences are LOGGED: its ids survive a failover.

``Meta.unlogged`` makes a table UNLOGGED (no WAL; emptied by a crash), and
PostgreSQL makes the sequences such a table owns -- its serial or identity
column's -- unlogged with it. On PostgreSQL 18.3 an unlogged sequence that a
standby received through WAL (the table was created after the standby's base
backup -- every table ``hyper setup`` creates once a replica exists) is
zero-filled when that standby is promoted: every insert then fails ``bad
magic number in sequence ... 00000000``, for good. Sessions, caches, rate
limits and the security log all stopped writing after a failover drill.

A LOGGED sequence on an UNLOGGED table survives promotion and crash recovery
alike (ids continue past the cached values; the rows keep their unlogged
semantics). So every CREATE of an unlogged table is followed by
:func:`logged_sequences_sql`, which sets each unlogged sequence the table owns
(``pg_depend``: the serial's ``auto`` and the identity's ``internal`` link)
to LOGGED. It reads the catalog first and changes nothing when there is none,
so a re-run of ``hyper setup`` repairs a table created before this rule, and
takes no lock on one already right. ``hyper doctor``'s
``database/unlogged_sequences`` names any that remains.
"""

from __future__ import annotations

from typing import Final

from hyperdjango.sqlident import escape_sql_literal, qi

#: Unlogged sequences owned by a table in the current schema, with the table:
#: what the doctor reports. Ordered for a stable message.
UNLOGGED_OWNED_SEQUENCES_SQL: Final = """
    SELECT s.relname AS sequence, t.relname AS owner
      FROM pg_depend d
      JOIN pg_class s ON s.oid = d.objid
      JOIN pg_class t ON t.oid = d.refobjid
     WHERE d.classid = 'pg_class'::regclass
       AND d.refclassid = 'pg_class'::regclass
       AND d.deptype IN ('a', 'i')
       AND s.relkind = 'S' AND s.relpersistence = 'u'
       AND t.relnamespace = current_schema()::regnamespace
     ORDER BY t.relname, s.relname
"""


def logged_sequences_sql(table: str) -> str:
    """The statement that makes every unlogged sequence ``table`` owns
    LOGGED -- a no-op, taking no lock, when there is none."""
    target = escape_sql_literal(qi(table))
    return f"""DO $hyper_logged_sequences$
DECLARE
    owned regclass;
BEGIN
    FOR owned IN
        SELECT s.oid::regclass
          FROM pg_depend d
          JOIN pg_class s ON s.oid = d.objid
         WHERE d.classid = 'pg_class'::regclass
           AND d.refclassid = 'pg_class'::regclass
           AND d.refobjid = to_regclass('{target}')
           AND d.deptype IN ('a', 'i')
           AND s.relkind = 'S' AND s.relpersistence = 'u'
    LOOP
        EXECUTE format('ALTER SEQUENCE %s SET LOGGED', owned);
    END LOOP;
END
$hyper_logged_sequences$"""


__all__ = ["UNLOGGED_OWNED_SEQUENCES_SQL", "logged_sequences_sql"]
