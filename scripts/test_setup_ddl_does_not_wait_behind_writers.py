"""Setup DDL on a live table does not queue behind open writers, and a lock it must wait for is named.

# hyper-test: db_isolated

Run: uv run hyper-test setup_ddl_does_not_wait_behind_writers

What was wrong
--------------
``create_table_for_model`` — what ``hyper setup``, ``ensure_rbac_tables`` and
every subsystem's table provisioning run on every start — executed every
statement of the model's DDL each time, relying on ``IF NOT EXISTS``. For the
table itself that is harmless: ``CREATE TABLE IF NOT EXISTS`` looks in the
catalog before it locks anything. ``CREATE INDEX IF NOT EXISTS`` does not: it
takes a SHARE lock on the table first and only then finds the index is
there. The row triggers (counters, append-only, change token) were worse:
``DROP TRIGGER IF EXISTS`` then ``CREATE TRIGGER``, an ACCESS EXCLUSIVE lock
on every run. So on a table with any open writer — a request's transaction,
another process's, a test's second connection — setup waited for as long as
the writer stayed open, with no bound and nothing saying who held the table,
and while it waited every other writer queued behind it. The next stall
report after the RBAC fixture's TRUNCATE was fixed showed exactly that wait,
at DDL in ``ensure_rbac_tables``.

What this proves
----------------
* With a second backend holding ROW EXCLUSIVE on ``hyper_groups`` (what any
  writer holds) in an open transaction, ``ensure_rbac_tables`` returns
  normally: every index, trigger and guard is already there, and no
  statement asks for a lock.
* The same for a model with an index, counters and an append-only trigger,
  with a real INSERT held open on its table.
* When a statement genuinely has work to do — an index was dropped — it waits
  at most ``SETUP_DDL_LOCK_TIMEOUT_MS`` and raises ``DdlLockTimeout`` naming
  the writer's backend pid, its lock and its statement; the index is still
  absent, and once the writer commits the same call creates it.
* The schema repair is bounded the same way: a missing column it would add
  behind an open writer is refused by name within the bound.
* Run inside a caller's transaction, the bound does not outlive the
  statement: the caller's own ``lock_timeout`` is what it was.

Peak RSS: under 150 MB — two small pools and a handful of tables.
"""

from __future__ import annotations

import asyncio

from _orgs_race import lane_url

from hyperdjango.auth.user import RBAC_MODELS, ensure_rbac_tables
from hyperdjango.counters import CounterCache
from hyperdjango.database import Database, set_db
from hyperdjango.lockwait import DdlLockTimeout
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model, model_ddl
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

#: The bound in the refused cases: the holder never lets go while the
#: statement waits, so any bound ends it; a short one keeps the file short.
BLOCKED_WAIT_MS = 500


class WbForum(TimestampMixin, Model):
    class Meta:
        table = "wb_forums"

    id: int = Field(primary_key=True, auto=True)
    post_count: int = Field(default=0)


class WbPost(TimestampMixin, Model):
    class Meta:
        table = "wb_posts"
        append_only = True
        counters = (CounterCache(WbForum, "post_count", fk="forum_id"),)

    id: int = Field(primary_key=True, auto=True)
    forum_id: int | None = Field(default=None, foreign_key=WbForum)
    slug: str = Field(default="", index=True)
    note: str | None = Field(default=None)


GROUPS = next(m for m in RBAC_MODELS if m._meta.table == "hyper_groups")


async def _holder(name: str) -> Database:
    holder = Database(lane_url(DB_URL, name), max_size=2)
    await holder.connect()
    return holder


async def _index_exists(db: Database, name: str) -> bool:
    return await db.query_val("SELECT to_regclass($1) IS NOT NULL", name)


async def test_rbac_setup_passes_an_open_writer(db: Database) -> None:
    indexed = [s.index for s in model_ddl(GROUPS) if s.index is not None]
    check(
        "hyper_groups' DDL creates indexes, so there is a lock to not take",
        bool(indexed),
        f"{indexed}",
    )
    holder = await _holder("wb_rbac_writer")
    outcome = "returned"
    try:
        async with holder.transaction():
            await holder.execute("LOCK TABLE hyper_groups IN ROW EXCLUSIVE MODE")
            with override_setting("SETUP_DDL_LOCK_TIMEOUT_MS", BLOCKED_WAIT_MS):
                try:
                    await ensure_rbac_tables(db)
                except DdlLockTimeout as exc:
                    outcome = str(exc)
    finally:
        await holder.disconnect()
    check(
        "ensure_rbac_tables returns beside an open writer when everything exists",
        outcome == "returned",
        outcome,
    )


async def test_model_setup_passes_an_open_insert(db: Database) -> None:
    forum = WbForum()
    await forum.save()
    holder = await _holder("wb_post_writer")
    outcome = "returned"
    try:
        async with holder.transaction():
            await holder.execute(
                "INSERT INTO wb_posts (forum_id, slug, created_at, updated_at) "
                "VALUES ($1, 'held', now(), now())",
                forum.id,
            )
            with override_setting("SETUP_DDL_LOCK_TIMEOUT_MS", BLOCKED_WAIT_MS):
                try:
                    await create_table_for_model(WbPost, db=db)
                except DdlLockTimeout as exc:
                    outcome = str(exc)
    finally:
        await holder.disconnect()
    check(
        "re-running a table's setup (index, counter, append-only) passes an open insert",
        outcome == "returned",
        outcome,
    )


async def test_needed_ddl_names_the_writer(db: Database) -> None:
    await db.execute("DROP INDEX idx_wb_posts_slug")
    forum = WbForum()
    await forum.save()
    holder = await _holder("wb_blocking_writer")
    blocked: DdlLockTimeout | None = None
    holder_pid = 0
    try:
        async with holder.transaction():
            holder_pid = await holder.query_val("SELECT pg_backend_pid()")
            await holder.execute(
                "INSERT INTO wb_posts (forum_id, slug, created_at, updated_at) "
                "VALUES ($1, 'blocking', now(), now())",
                forum.id,
            )
            with override_setting("SETUP_DDL_LOCK_TIMEOUT_MS", BLOCKED_WAIT_MS):
                try:
                    await create_table_for_model(WbPost, db=db)
                except DdlLockTimeout as exc:
                    blocked = exc
    finally:
        await holder.disconnect()
    check(
        "a missing index behind an open writer ends in DdlLockTimeout, not a wait",
        blocked is not None,
    )
    named = [h for h in blocked.holders if h.pid == holder_pid] if blocked else []
    message = str(blocked) if blocked is not None else ""
    check(
        "the error names the writer's backend, its lock and its statement",
        len(named) == 1
        and f"pid {holder_pid}" in message
        and "wb_posts RowExclusiveLock" in named[0].locks
        and "INSERT INTO wb_posts" in named[0].query,
        message,
    )
    check(
        "and says which statement gave up, and after how long",
        blocked is not None
        and blocked.waited_ms == BLOCKED_WAIT_MS
        and "idx_wb_posts_slug" in blocked.statement,
        message,
    )
    check(
        "the refused index was not created",
        not await _index_exists(db, "idx_wb_posts_slug"),
    )
    await create_table_for_model(WbPost, db=db)
    check(
        "with the writer gone the same call creates it",
        await _index_exists(db, "idx_wb_posts_slug"),
    )


async def test_repair_names_the_writer(db: Database) -> None:
    await db.execute("ALTER TABLE wb_posts DROP COLUMN note")
    holder = await _holder("wb_repair_writer")
    blocked: DdlLockTimeout | None = None
    holder_pid = 0
    try:
        async with holder.transaction():
            holder_pid = await holder.query_val("SELECT pg_backend_pid()")
            await holder.execute("LOCK TABLE wb_posts IN ROW EXCLUSIVE MODE")
            with override_setting("SETUP_DDL_LOCK_TIMEOUT_MS", BLOCKED_WAIT_MS):
                try:
                    await SchemaRepairer.repair_all(db, [WbPost])
                except DdlLockTimeout as exc:
                    blocked = exc
    finally:
        await holder.disconnect()
    check(
        "the repair's ADD COLUMN behind an open writer is refused by name",
        blocked is not None
        and any(h.pid == holder_pid for h in blocked.holders)
        and "note" in blocked.statement,
        str(blocked),
    )
    repaired = await SchemaRepairer.repair_all(db, [WbPost])
    check(
        "with the writer gone the repair adds the column",
        repaired[0].added_columns == ("note",),
        f"{repaired}",
    )


async def test_bound_does_not_outlive_the_statement(db: Database) -> None:
    async with db.transaction():
        await db.execute("SET LOCAL lock_timeout = '7s'")
        await create_table_for_model(WbPost, db=db)
        after = await db.query_val("SELECT current_setting('lock_timeout')")
    check(
        "a caller's own lock_timeout is what it was after setup DDL in its transaction",
        after == "7s",
        after,
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db)
        await create_table_for_model(WbForum, db=db)
        await create_table_for_model(WbPost, db=db)
        await test_rbac_setup_passes_an_open_writer(db)
        await test_model_setup_passes_an_open_insert(db)
        await test_needed_ddl_names_the_writer(db)
        await test_repair_names_the_writer(db)
        await test_bound_does_not_outlive_the_statement(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
