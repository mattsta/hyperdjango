"""Bounded lock waits, and the backends a wait that ran out was waiting for.

PostgreSQL waits for a lock as long as the holder keeps it. For a statement a
person or a startup path is waiting on — schema DDL, a test fixture emptying
its tables — that turns any transaction left open on the table into a hang
with nothing saying who holds it. Statements like these run under
``lock_timeout``; when it fires (SQLSTATE ``55P03``) the caller asks
:func:`lock_holders` for every other backend holding a lock on the tables
involved and raises with them named: pid, state, application, lock modes and
statement.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError

#: SQLSTATE lock_not_available — what an expired ``lock_timeout`` raises.
LOCK_NOT_AVAILABLE = "55P03"

#: Drops the transaction's copy of the statistics views (a no-op outside one).
_CLEAR_STATS_SNAPSHOT = "SELECT pg_stat_clear_snapshot()"

_HOLDERS = (
    "SELECT l.pid, coalesce(a.state, ''), coalesce(a.application_name, ''),"
    " string_agg(DISTINCT c.relname || ' ' || l.mode, ', '),"
    " left(regexp_replace(coalesce(a.query, ''), '\\s+', ' ', 'g'), 160)"
    " FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
    " LEFT JOIN pg_stat_activity a ON a.pid = l.pid"
    " WHERE l.granted AND l.pid <> pg_backend_pid()"
    " AND l.relation = ANY(ARRAY(SELECT to_regclass(t) FROM unnest($1::text[]) t"
    " WHERE to_regclass(t) IS NOT NULL))"
    " GROUP BY l.pid, a.state, a.application_name, a.query ORDER BY l.pid"
)


@dataclass(frozen=True, slots=True)
class LockHolder:
    """A backend holding a lock on one of the tables when a bounded wait ran out."""

    pid: int
    state: str
    application: str
    locks: str
    query: str

    def __str__(self) -> str:
        return (
            f"pid {self.pid} ({self.state or 'no state'}, "
            f"application {self.application or '-'}) holds {self.locks}; "
            f"its statement: {self.query or '-'}"
        )


def describe_holders(holders: Sequence[LockHolder]) -> str:
    """One line per holder, or what it means that there was none left."""
    return (
        "\n  ".join(str(h) for h in holders)
        or "no holder was left by the time it was asked"
    )


async def lock_holders(db: Database, tables: Sequence[str]) -> tuple[LockHolder, ...]:
    """Every other backend holding a granted lock on one of ``tables``.

    ``tables`` are names as a statement would spell them (resolved through the
    search path); a name that resolves to nothing is left out.

    The statistics copy is dropped first: inside a caller's transaction that
    already read ``pg_stat_activity``, PostgreSQL would answer from the copy
    taken then, and a holder that connected afterwards — found live through
    ``pg_locks`` — would be named with no state, application or statement.
    """
    await db.query_val(_CLEAR_STATS_SNAPSHOT)
    rows = await db.query_tuples(_HOLDERS, list(tables))
    return tuple(
        LockHolder(pid=r[0], state=r[1], application=r[2], locks=r[3], query=r[4])
        for r in rows
    )


class DdlLockTimeout(RuntimeError):
    """A schema statement waited its bound for a lock and names who held it."""

    statement: str
    waited_ms: int
    holders: tuple[LockHolder, ...]

    def __init__(
        self, statement: str, waited_ms: int, holders: tuple[LockHolder, ...]
    ) -> None:
        self.statement = statement
        self.waited_ms = waited_ms
        self.holders = holders
        text = statement.strip()
        first_line = text.splitlines()[0] if text else ""
        super().__init__(
            f"schema statement waited {waited_ms}ms for a lock and gave up "
            f"(SETUP_DDL_LOCK_TIMEOUT_MS): {first_line}\nheld by:\n  "
            f"{describe_holders(holders)}"
        )


async def execute_bounded_ddl(
    db: Database,
    sql: str,
    tables: Sequence[str],
    *,
    timeout_ms: int | None = None,
) -> None:
    """Run one schema statement under ``lock_timeout``; name the holders if it fires.

    ``tables`` are the tables the statement locks (its own, and a table a
    foreign key it creates references); a statement that waits
    ``SETUP_DDL_LOCK_TIMEOUT_MS`` (or ``timeout_ms``) for a lock on any of
    them raises :class:`DdlLockTimeout` naming every backend holding one.
    Any other failure propagates unchanged. See :func:`execute_bounded_ddl_batch`
    for how the bound is set.
    """
    await execute_bounded_ddl_batch(db, (sql,), tables, timeout_ms=timeout_ms)


async def execute_bounded_ddl_batch(
    db: Database,
    statements: Sequence[str],
    tables: Sequence[str],
    *,
    timeout_ms: int | None = None,
) -> None:
    """Run schema statements as one transaction under one ``lock_timeout``.

    Every lock any of ``statements`` asks for is waited on at most
    ``SETUP_DDL_LOCK_TIMEOUT_MS`` (or ``timeout_ms``); when one runs out,
    nothing in the batch has taken effect and :class:`DdlLockTimeout` names
    every backend holding a lock on one of ``tables``. Any other failure
    propagates unchanged, and outside a caller's transaction it too leaves
    nothing of the batch behind.

    Outside a transaction the bound and the statements travel as ONE message
    (:meth:`Database.execute_script`): ``SET LOCAL`` lasts until the
    message's implicit transaction ends, so the bound never outlives the
    batch, and the batch costs one round trip and one commit — not a BEGIN, a
    SET, the statement and a COMMIT for each statement, which is what made a
    setup of a few hundred statements slow on a busy host.

    Inside the caller's transaction the batch runs in a savepoint, and the
    caller's ``lock_timeout`` is read first and put back afterwards, so the
    bound never leaks into the rest of the caller's transaction.
    """
    bound = (
        int(get_setting("SETUP_DDL_LOCK_TIMEOUT_MS"))
        if timeout_ms is None
        else timeout_ms
    )
    set_bound = f"SET LOCAL lock_timeout = '{bound}ms'"
    try:
        if not db.in_transaction():
            await db.execute_script((set_bound, *statements))
            return
        async with db.transaction():
            previous = await db.query_val("SELECT current_setting('lock_timeout')")
            await db.execute(set_bound)
            for sql in statements:
                await db.execute(sql)
            await db.query_val("SELECT set_config('lock_timeout', $1, true)", previous)
    except DatabaseError as exc:
        if exc.sqlstate != LOCK_NOT_AVAILABLE:
            raise
        raise DdlLockTimeout(
            ";\n".join(statements), bound, await lock_holders(db, tables)
        ) from exc
