"""Empty a test's tables between cases without rewriting their storage.

The one table-reset verb of the test suite. A fixture that starts every case
from empty tables used ``TRUNCATE``. TRUNCATE is DDL: it gives every table,
every index on it, its TOAST relation and TOAST index, and (with RESTART
IDENTITY) every identity sequence a NEW relation file, schedules the old ones
for unlink, scans the whole shared buffer pool at commit to drop the old
files' pages, and broadcasts a relation-cache invalidation to every backend in
the database. The cost is the host filesystem's and every other backend's in
the run database — the suite runs one database per run with a schema per file
— not the handful of rows a case wrote, so a file that passes in seconds alone
crawls when the suite is creating and dropping schemas beside it; the
statement shows as ``active`` with no wait event, because file creation and
unlink are not instrumented waits.

:func:`reset_tables` does the same job with row operations: ``DELETE`` from
every table, dependents first, and ``setval`` on every sequence the tables own.
No relation gets a new file, nothing is invalidated, and the work is the rows
that are there. :func:`reset_named_tables` is the same verb for tables a test
created by hand rather than from a model.

Its lock waits are bounded. The reset runs in one transaction under
``SET LOCAL lock_timeout``; a transaction that holds one of the tables — in
another process, or in THIS one on another connection, which would otherwise
wait for the event loop that is blocked in this very statement — ends the
reset with :class:`TableResetBlocked`, which names every backend holding a
lock on the tables: pid, state, application and statement.
"""

from __future__ import annotations

from collections.abc import Sequence

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.lockwait import (
    LOCK_NOT_AVAILABLE,
    LockHolder,
    describe_holders,
    lock_holders,
)
from hyperdjango.models import Model, drop_order
from hyperdjango.sqlident import qi

#: The longest the reset waits for any one lock before it names the holder.
#: A failure bound, far above what a case's own transactions hold, far below a
#: file's timeout.
LOCK_WAIT_S = 30.0

_OWNED_SEQUENCES = (
    "SELECT s.oid::regclass::text FROM pg_depend d"
    " JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'"
    " WHERE d.classid = 'pg_class'::regclass AND d.refobjid = to_regclass($1)"
    " AND d.deptype IN ('a', 'i') ORDER BY 1"
)


class TableResetBlocked(RuntimeError):
    """The reset waited ``lock_wait_s`` for a lock and names who held it."""

    holders: tuple[LockHolder, ...]

    def __init__(self, waited_s: float, holders: tuple[LockHolder, ...]) -> None:
        self.holders = holders
        super().__init__(
            f"the table reset waited {waited_s:g}s for a lock and gave up; "
            f"held by:\n  {describe_holders(holders)}"
        )


async def owned_sequences(db: Database, table: str) -> list[str]:
    """The sequences ``table`` owns (serial and identity columns)."""
    rows = await db.query_tuples(_OWNED_SEQUENCES, table)
    return [row[0] for row in rows]


async def reset_named_tables(
    db: Database,
    tables: Sequence[str],
    *,
    lock_wait_s: float = LOCK_WAIT_S,
) -> None:
    """Empty ``tables`` and start their identities over.

    ``tables`` in deletion order: every table before the tables it
    references. Raises :class:`TableResetBlocked` when a lock is not granted
    within ``lock_wait_s``.
    """
    try:
        async with db.transaction():
            await db.execute(f"SET LOCAL lock_timeout = '{int(lock_wait_s * 1000)}ms'")
            for table in tables:
                await db.execute(f"DELETE FROM {qi(table)}")
            for table in tables:
                for sequence in await owned_sequences(db, table):
                    await db.query_val(
                        "SELECT setval($1::regclass, 1, false)", sequence
                    )
    except DatabaseError as exc:
        if exc.sqlstate != LOCK_NOT_AVAILABLE:
            raise
        raise TableResetBlocked(lock_wait_s, await lock_holders(db, tables)) from exc


async def reset_tables(
    db: Database,
    models: Sequence[type[Model]],
    *,
    lock_wait_s: float = LOCK_WAIT_S,
) -> None:
    """Empty ``models``' tables and start their identities over.

    ``models`` in creation order (every foreign-key target before the tables
    that reference it); rows are deleted in the reverse. Raises
    :class:`TableResetBlocked` when a lock is not granted within
    ``lock_wait_s``.
    """
    await reset_named_tables(
        db,
        [model._meta.table for model in drop_order(models)],
        lock_wait_s=lock_wait_s,
    )
