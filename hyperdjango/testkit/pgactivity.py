"""Reading which backends exist, and what they wait on, as the server stands.

``pg_stat_activity`` (and every ``pg_stat_*`` view built on the backend
status table) is answered, inside a transaction, from a copy taken at the
transaction's FIRST read of it. The copy lasts until the transaction ends or
``pg_stat_clear_snapshot()`` drops it. A backend that connects after that
first read is absent from every later read in the same transaction, however
long a loop polls — so a wait for "the other session is blocked on my lock"
run from a connection that is inside a transaction can time out while the
condition has long been true. (The live parts of a row — ``wait_event`` of a
backend already in the copy — are read through to the process, which is why
the defect shows only for a backend born after the first read.)

``pg_locks`` and ``pg_blocking_pids()`` are not copies: each call asks the
lock manager. They answer "is this pid waiting, and on whom" live in any
transaction; finding a backend by ``application_name`` or by its statement
still needs ``pg_stat_activity``.

Everything here drops the copy before it reads, so a read is current whether
the caller's connection is in a transaction or not (outside one, each
statement is its own transaction and the drop is a no-op). The proof is
``scripts/test_pgactivity_live.py``: a holder inside a transaction that read
``pg_stat_activity`` once, and a backend born afterwards that waits on the
holder's lock — the plain read misses it, these functions see it.

Test and testkit code reads ``pg_stat_activity`` through this module; the gate
``tests/test_pgstat_reads_are_live.py`` refuses a direct read elsewhere
unless it is allowlisted with the reason it cannot see a stale copy (a fresh
``psql`` session per read, a one-shot read of a string stand-in).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from hyperdjango.database import Database, _db_query
from hyperdjango.testkit.determinism import await_until
from hyperdjango.where import BindValue

#: Drops the transaction's copy of the statistics views; the next read of
#: one takes a new copy. Executable by every role (PostgreSQL grants it to
#: PUBLIC); a no-op outside a transaction.
CLEAR_SNAPSHOT_SQL = "SELECT pg_stat_clear_snapshot()"

_BLOCKERS_SQL = (
    "SELECT p AS pid, pg_blocking_pids(p) AS blockers FROM unnest($1::int[]) AS p"
)


@dataclass(frozen=True, slots=True)
class BackendMatch:
    """Which backends a count or a wait is about. Every field given must hold;
    at least one of ``pid``, ``application_name``, ``query_like`` or
    ``this_database`` must be given, so a match is never "every backend on
    the server". The reading connection itself never matches."""

    #: The backend's process id.
    pid: int = 0
    #: The ``application_name`` its connection gave (a lane URL's
    #: ``?application_name=``).
    application_name: str = ""
    #: An ``ILIKE`` pattern its current (or last) statement matches — a
    #: marker comment, or ``'LISTEN%'``.
    query_like: str = ""
    #: Only backends connected to the reading connection's database.
    this_database: bool = False
    #: Only backends waiting for a heavyweight lock (``wait_event_type =
    #: 'Lock'``: a row, a table, an advisory lock, a transaction id).
    waiting_on_lock: bool = False
    #: Only backends waiting on this event right now -- ``'PgSleep'`` is a
    #: statement inside ``pg_sleep``, executing (``query_like`` alone also
    #: matches the backend idle after it, or between its Parse and Execute).
    wait_event: str = ""

    def __post_init__(self) -> None:
        if not (
            self.pid or self.application_name or self.query_like or self.this_database
        ):
            raise ValueError(
                "BackendMatch names no backend: give a pid, an application_name, "
                "a query_like pattern or this_database"
            )

    def where(self) -> tuple[str, list[BindValue]]:
        """The ``WHERE`` clause over ``pg_stat_activity`` and its parameters."""
        clauses = ["pid <> pg_backend_pid()"]
        params: list[BindValue] = []
        if self.pid:
            params.append(self.pid)
            clauses.append(f"pid = ${len(params)}")
        if self.application_name:
            params.append(self.application_name)
            clauses.append(f"application_name = ${len(params)}")
        if self.query_like:
            params.append(self.query_like)
            clauses.append(f"query ILIKE ${len(params)}")
        if self.this_database:
            clauses.append("datname = current_database()")
        if self.waiting_on_lock:
            clauses.append("wait_event_type = 'Lock'")
        if self.wait_event:
            params.append(self.wait_event)
            clauses.append(f"wait_event = ${len(params)}")
        return " AND ".join(clauses), params

    def count_sql(self) -> tuple[str, list[BindValue]]:
        where, params = self.where()
        return f"SELECT count(*) FROM pg_stat_activity WHERE {where}", params


async def activity_rows(
    db: Database, sql: str, *params: BindValue
) -> list[dict[str, BindValue]]:
    """Run ``sql`` (a read of ``pg_stat_activity`` or another statistics
    view) on ``db`` after dropping the statistics copy, so the rows are as of
    this read even when ``db`` is inside a transaction."""
    await db.query_val(CLEAR_SNAPSHOT_SQL)
    return await db.query(sql, *params)


async def count_backends(db: Database, match: BackendMatch) -> int:
    """How many backends ``match`` names, as the server stands now."""
    sql, params = match.count_sql()
    await db.query_val(CLEAR_SNAPSHOT_SQL)
    return int(await db.query_val(sql, *params))


async def wait_for_backends(
    db: Database,
    match: BackendMatch,
    *,
    timeout_s: float,
    at_least: int = 1,
    desc: str = "",
) -> None:
    """Return once ``match`` names at least ``at_least`` backends; raise
    ``TimeoutError`` (naming ``desc``) when ``timeout_s`` passes first. Each
    poll reads the server as it stands (see the module docstring)."""

    async def enough() -> bool:
        return await count_backends(db, match) >= at_least

    await await_until(enough, timeout_s=timeout_s, desc=desc or repr(match))


def count_backends_on_pool(pool: int, match: BackendMatch) -> int:
    """:func:`count_backends` over a raw native pool handle (the driver-level
    tests that poll from a plain thread with no event loop)."""
    sql, params = match.count_sql()
    _db_query(pool, CLEAR_SNAPSHOT_SQL, [])
    return int(_db_query(pool, sql, params)[0][0])


async def blocking_pids(
    db: Database, pids: Sequence[int]
) -> dict[int, tuple[int, ...]]:
    """Who blocks each of ``pids``, from the lock manager as it stands
    (``pg_blocking_pids``, never a statistics copy). A pid that has exited is
    reported with no blockers."""
    if not pids:
        return {}
    rows = await db.query(_BLOCKERS_SQL, list(pids))
    return {int(row["pid"]): tuple(row["blockers"] or ()) for row in rows}
