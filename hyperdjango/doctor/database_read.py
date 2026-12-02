"""One database read per check, for checks that ask the run's database.

A check that reads application tables (a service's backlog, its ledger's
balance, a table of recorded losses) runs on a connection of its own to the
run's database, so one check's failure or a slow query never leaves another
check a connection in an unknown state. The run may have no database
(``--no-db``, or none configured), or the database may not answer: either is
a SKIP naming why — the ``database`` category reports the connection itself,
so a check that could not read is not also a failure of its own.

Usage::

    from hyperdjango.doctor import CheckResult, CheckStatus
    from hyperdjango.doctor.database_read import read_database

    async def _backlog(db: Database) -> CheckResult: ...

    @app.doctor_check("acme", "backlog")
    def backlog(ctx: DoctorContext) -> list[CheckResult]:
        return read_database(ctx, "acme", "backlog", _backlog)
"""

import asyncio
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.doctor._registry import CheckResult, CheckStatus, DoctorContext


def read_database(
    ctx: DoctorContext,
    category: str,
    name: str,
    read: Callable[[Database], Awaitable[CheckResult]],
) -> list[CheckResult]:
    """Run ``read`` on a connection of its own to the run's database and
    return its result; SKIP ``category.name`` when the run has no database
    or it cannot be reached, naming why."""
    if ctx.skip_db or not ctx.database_url:
        return [
            CheckResult(
                name=name,
                category=category,
                status=CheckStatus.SKIP,
                message="no database for this run",
            )
        ]
    url = ctx.database_url

    async def run() -> CheckResult:
        db = Database(url, max_size=1)
        await db.connect()
        try:
            return await read(db)
        finally:
            await db.disconnect()

    try:
        return [asyncio.run(run())]
    except (DatabaseError, OSError) as exc:
        return [
            CheckResult(
                name=name,
                category=category,
                status=CheckStatus.SKIP,
                message="the database could not be read",
                detail=f"{type(exc).__name__}: {exc}",
            )
        ]
