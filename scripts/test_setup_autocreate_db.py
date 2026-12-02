#!/usr/bin/env python3
"""ensure_database_exists: hyper setup's missing-database auto-provisioning.

Covers the DDL-authority extension that lets `hyper setup` (and any harness
built on it) run against a database that does not exist yet — no secret
`createdb` step. Uses a unique throwaway database name and releases it after.

The release is through `testkit.release_database`, not a `DROP DATABASE` of the
file's own. Every drop forces a server-wide immediate checkpoint, and one issued
while the rest of a suite is running stalls every file's I/O behind it — so
inside a run the name is handed to the run's deferred-drop ledger and the
outermost runner drops it after its last file. The check is therefore on what
the release did from where this file stands: inside a run, that the name is in
the ledger (and the database still present, because nothing dropped it
mid-run); run by hand, that the database is gone.

Usage:
    uv run hyper-test setup_autocreate_db
"""

# hyper-test: db_isolated

import asyncio
import uuid
from urllib.parse import urlsplit, urlunsplit

from hyperdjango.conf import fill_url_auth, resolve_database_url
from hyperdjango.database import Database, ensure_database_exists
from hyperdjango.testkit import (
    DropLedger,
    ReleaseOutcome,
    check,
    finish,
    release_database,
    run_main,
    unique_db_name,
)


async def _run_checks() -> None:
    base_url = fill_url_auth(resolve_database_url())
    parts = urlsplit(base_url)
    # Unique per run AND shaped so `hyper-test --prune-dbs` reclaims it if
    # this process dies between creating and dropping it.
    name = unique_db_name(f"autocreate_{uuid.uuid4().hex[:12]}")
    target_url = urlunsplit(parts._replace(path=f"/{name}"))

    created = await ensure_database_exists(target_url)
    check("missing database gets created", created)

    db = Database(target_url, min_size=1, max_size=2)
    await db.connect()
    one = await db.query_val("SELECT 1")
    check("created database is connectable", one == 1)
    await db.disconnect()

    created_again = await ensure_database_exists(target_url)
    check("existing database reports already-existed", not created_again)

    no_db_url = urlunsplit(parts._replace(path=""))
    check(
        "URL without a database name is a no-op",
        not await ensure_database_exists(no_db_url),
    )

    ledger = DropLedger.active()
    outcome = release_database(name)
    maint = Database(
        urlunsplit(parts._replace(path="/postgres")), min_size=1, max_size=2
    )
    await maint.connect()
    present = await maint.query_val(
        "SELECT 1 FROM pg_database WHERE datname = $1", name
    )
    await maint.disconnect()
    if ledger is not None:
        check(
            "inside a run the throwaway database is handed to the run's ledger",
            outcome is ReleaseOutcome.DEFERRED and name in ledger.names(),
            f"outcome={outcome} ledger={ledger.names()}",
        )
        check(
            "and nothing dropped it mid-run",
            present == 1,
            f"present={present!r}",
        )
    else:
        check(
            "run by hand the throwaway database is dropped",
            outcome is ReleaseOutcome.DROPPED and present is None,
            f"outcome={outcome} present={present!r}",
        )


def main() -> bool:
    asyncio.run(_run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
