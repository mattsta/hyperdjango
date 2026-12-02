"""Emptying a test's tables rewrites no relation file, and a lock it cannot get is named.

# hyper-test: db_isolated

Run: uv run hyper-test table_reset_rewrites_nothing

What was wrong
--------------
The RBAC admin suite started every case with ``TRUNCATE <all RBAC tables>
RESTART IDENTITY CASCADE``. TRUNCATE is DDL: every table, every index on it,
its TOAST relation and index, and every identity sequence got a new relation
file, the old files were scheduled for unlink, the shared buffer pool was
scanned at commit and a relation-cache invalidation went to every backend of
the run database. Its cost was the host's filesystem and the whole run
database's, not the rows the case wrote. Alone the file passed in ~30 s; in a
loaded suite one TRUNCATE was seen ``active`` for 21 s with no wait event and
no lock held against it, and the file was killed at its 180 s ceiling, each
time at a different case (the stall reports of four runs name four different
statements, none waiting on a lock). The reset also had no bound on a lock
wait: a transaction holding one of the tables — another process's, or this
process's own on a second connection, whose commit waits for the event loop
the reset is blocking — held it until the file's timeout, reported as a hang
with nothing naming the holder.

What this proves
----------------
* After ``reset_tables`` every table, index and sequence of the RBAC set has
  the relation file it had before (``pg_relation_filenode`` unchanged), every
  table is empty, and identities start over at 1.
* With a second connection of this same process holding a SHARE lock on one of
  the tables in an open transaction, the reset ends with ``TableResetBlocked``
  instead of waiting, the error names that connection's backend pid and its
  statement, and the rows the reset would have deleted are still there.

Peak RSS: under 200 MB — one schema of RBAC tables and two pools.
"""

from __future__ import annotations

import asyncio

from _orgs_race import lane_url

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import RBAC_MODELS, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import TableResetBlocked, reset_tables

DB_URL = isolated_database_url()

#: A passphrase the password validators accept.
FIXTURE_PASSWORD = "Harbour-Quill-5307"

#: The reset's lock bound in the blocked case: the holder never lets go while
#: the reset runs, so any bound ends it; one second keeps the file short.
BLOCKED_WAIT_S = 1.0

_FILENODES = (
    "SELECT c.oid::regclass::text, pg_relation_filenode(c.oid) FROM pg_class c"
    " WHERE c.relnamespace = current_schema()::regnamespace"
    " AND c.relkind IN ('r', 'i', 'S') ORDER BY 1"
)


async def _filenodes(db: Database) -> dict[str, int]:
    return {row[0]: row[1] for row in await db.query_tuples(_FILENODES)}


async def _row_counts(db: Database) -> dict[str, int]:
    counts: dict[str, int] = {}
    for model in RBAC_MODELS:
        table = model._meta.table
        counts[table] = await db.query_val(f"SELECT count(*) FROM {table}")
    return counts


async def _seed(checker: PermissionChecker) -> None:
    viewer = await checker.create_group("viewer")
    await checker.create_group("editor", parent_id=viewer.id)
    await checker.create_default_permissions("post", "Post")
    await checker.grant_group_perm(viewer.id, "view_post", "post")
    user = await checker.create_user("resetter", FIXTURE_PASSWORD)
    await checker.add_user_to_group(user.id, viewer.id)


async def _check_rewrites_nothing(db: Database, checker: PermissionChecker) -> None:
    await _seed(checker)
    before = await _filenodes(db)
    seeded = await _row_counts(db)
    check(
        "the seeded tables hold rows to delete",
        sum(seeded.values()) > 0,
        str(seeded),
    )
    check(
        "the RBAC set has tables, indexes and sequences to watch",
        len(before) >= len(RBAC_MODELS) * 2,
        str(before),
    )

    await reset_tables(db, RBAC_MODELS)

    after = await _filenodes(db)
    rewritten = sorted(name for name in before if after.get(name) != before[name])
    check(
        "no table, index or sequence got a new relation file",
        not rewritten and after.keys() == before.keys(),
        f"rewritten: {rewritten}",
    )
    counts = await _row_counts(db)
    check(
        "every RBAC table is empty",
        not any(counts.values()),
        str(counts),
    )
    group = await checker.create_group("first-again")
    check("identities start over at 1", group.id == 1, f"id={group.id}")


async def _check_blocked_names_holder(db: Database, checker: PermissionChecker) -> None:
    await _seed(checker)
    seeded = await _row_counts(db)
    # A second pool — a second backend — in this process and on this thread:
    # its open transaction waits on this event loop, which the reset holds.
    holder = Database(lane_url(DB_URL, "reset_lock_holder"), max_size=2)
    await holder.connect()
    blocked: TableResetBlocked | None = None
    holder_pid = 0
    try:
        async with holder.transaction():
            holder_pid = await holder.query_val("SELECT pg_backend_pid()")
            await holder.execute("LOCK TABLE hyper_groups IN SHARE MODE")
            try:
                await reset_tables(db, RBAC_MODELS, lock_wait_s=BLOCKED_WAIT_S)
            except TableResetBlocked as exc:
                blocked = exc
    finally:
        await holder.disconnect()

    check(
        "the reset ends with TableResetBlocked instead of waiting", blocked is not None
    )
    message = str(blocked) if blocked is not None else ""
    named = [h for h in blocked.holders if h.pid == holder_pid] if blocked else []
    check(
        "the error names the holding backend by pid",
        len(named) == 1 and f"pid {holder_pid}" in message,
        message,
    )
    check(
        "and names the lock and its statement",
        bool(named)
        and "hyper_groups ShareLock" in named[0].locks
        and "LOCK TABLE hyper_groups" in named[0].query,
        message,
    )
    check(
        "the blocked reset deleted nothing",
        await _row_counts(db) == seeded,
        str(await _row_counts(db)),
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db)
        checker = PermissionChecker(db)
        await _check_rewrites_nothing(db, checker)
        await reset_tables(db, RBAC_MODELS)
        await _check_blocked_names_holder(db, checker)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
