"""The status timeline's compound and partial indexes exist after an ordinary build.

The timeline replaces boolean status flags with rows, which means every "is this
user banned" question is a query rather than a column read. Four indexes are what
make that affordable: ``idx_stev_current`` for the latest event in a category,
``idx_stev_active`` for the non-ended scan that sits on the guard path,
``idx_stev_expires`` for the expiry sweep, and ``idx_stev_tenant`` for
tenant-scoped history.

They used to be four literal ``CREATE INDEX`` strings run by an
``ensure_indexes()`` method an application had to know to call from its startup
hook. One service called it. Every other service built the table through
``hyper setup`` — the documented and only DDL authority — and got none of the
four, so the active-status scan the design rests on ran without its index and
nothing anywhere reported the difference.

The indexes are now declared in ``StatusEvent.Meta.indexes``, so creating the
table is what creates them.

These checks build the table the ordinary way and call nothing else. They read
``pg_indexes`` to confirm each index exists with the columns, the ordering and
the predicate it is supposed to have, and then prove each predicate actually
binds by asking the planner for a query the index MUST refuse — a partial index
is only usable when the query implies its predicate, so an index whose predicate
was dropped or widened would be picked up for a query it has no business
answering.

Run: uv run hyper-test timeline_schema_indexes
"""

# hyper-test: db_isolated

import asyncio
from datetime import timedelta

from hyperdjango import timeline as timeline_module
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import StatusEvent, TimelineManager

DB_URL = isolated_database_url()

TABLE = "hyper_status_events"


async def indexes_on(db: Database, table: str) -> dict[str, str]:
    """Every index on ``table``, name → its CREATE statement, from the catalog."""
    rows = await db.query(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        table,
    )
    return {r["indexname"]: r["indexdef"] for r in rows}


async def explain(db: Database, sql: str) -> str:
    """The plan for ``sql`` with the sequential and bitmap paths taken away.

    Runs inside a transaction so the ``SET LOCAL`` lands on the same pinned
    connection as the ``EXPLAIN``, and is undone when it ends. Without the two
    paths disabled a small table is always a sequential scan and the plan says
    nothing about whether an index is usable at all.
    """
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        await db.execute("SET LOCAL enable_bitmapscan = off")
        rows = await db.query(f"EXPLAIN {sql}")
    return "\n".join(str(r["QUERY PLAN"]) for r in rows)


async def seed(db: Database) -> None:
    """Enough rows, spread over enough values, for the planner to have a choice.

    A (entity, category) key recurs every 40 rows, each older than the last.
    The table holds one status per key at any instant, so every row but the
    newest of its key is a closed history row (it ended before the next one
    started); only the newest row of a key may still be open.
    """
    now = utc_now()
    for i in range(400):
        entity_id = i % 40
        status = ("banned", "muted", "warned", "staff")[i % 4]
        category = "moderation" if i % 4 < 3 else "access"
        if i >= 40:
            ended = now - timedelta(minutes=i) + timedelta(seconds=30)
        else:
            ended = None if i % 3 else now - timedelta(days=1)
        expires = now + timedelta(days=i % 7) if i % 5 == 0 else None
        # A few open rows carry a follow-up instant, some already due.
        due = (
            now + timedelta(hours=(i % 3) - 1) if ended is None and i % 8 == 0 else None
        )
        await db.execute(
            f"INSERT INTO {TABLE} (entity_type, entity_id, category, status, "
            "started_at, ended_at, expires_at, tenant_id, detail, due_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, '{}'::jsonb, $9)",
            "user",
            entity_id,
            category,
            status,
            now - timedelta(minutes=i),
            ended,
            expires,
            i % 4,
            due,
        )
    await db.execute(f"ANALYZE {TABLE}")


# ── 1. hyper setup emits each index, with the shape it is meant to have ──────


async def test_indexes_exist(db: Database) -> None:
    found = await indexes_on(db, TABLE)

    check(
        "idx_stev_current exists",
        "idx_stev_current" in found,
        f"indexes={sorted(found)}",
    )
    ddl = found.get("idx_stev_current", "")
    check(
        "idx_stev_current carries (entity_type, entity_id, category, started_at DESC)",
        "(entity_type, entity_id, category, started_at DESC)" in ddl,
        ddl,
    )
    check(
        "idx_stev_current is unconditional",
        ddl != "" and "WHERE" not in ddl,
        ddl,
    )

    check(
        "idx_stev_active exists",
        "idx_stev_active" in found,
        f"indexes={sorted(found)}",
    )
    ddl = found.get("idx_stev_active", "")
    check(
        "idx_stev_active carries (entity_type, status, started_at DESC)",
        "(entity_type, status, started_at DESC)" in ddl,
        ddl,
    )
    check(
        "idx_stev_active is restricted to non-ended events",
        "WHERE (ended_at IS NULL)" in ddl,
        ddl,
    )

    check(
        "idx_stev_expires exists",
        "idx_stev_expires" in found,
        f"indexes={sorted(found)}",
    )
    ddl = found.get("idx_stev_expires", "")
    check(
        "idx_stev_expires is restricted to events that can still expire",
        "ended_at IS NULL" in ddl and "expires_at IS NOT NULL" in ddl,
        ddl,
    )

    check(
        "idx_stev_tenant exists",
        "idx_stev_tenant" in found,
        f"indexes={sorted(found)}",
    )
    ddl = found.get("idx_stev_tenant", "")
    check(
        "idx_stev_tenant carries (tenant_id, entity_type, entity_id, started_at DESC)",
        "(tenant_id, entity_type, entity_id, started_at DESC)" in ddl,
        ddl,
    )
    check(
        "idx_stev_tenant is restricted to tenant-owned rows",
        "WHERE (tenant_id > 0)" in ddl,
        ddl,
    )

    check(
        "idx_stev_due exists",
        "idx_stev_due" in found,
        f"indexes={sorted(found)}",
    )
    ddl = found.get("idx_stev_due", "")
    check(
        "idx_stev_due carries (entity_type, status, due_at) over statuses in "
        "force with a follow-up",
        "(entity_type, status, due_at)" in ddl
        and "ended_at IS NULL" in ddl
        and "due_at IS NOT NULL" in ddl,
        ddl,
    )

    check(
        "no duplicate of the five was created beside them",
        len([n for n in found if n.startswith("idx_stev_")]) == 5,
        f"indexes={sorted(found)}",
    )


# ── 2. each index is usable for the query it exists for ─────────────────────


async def test_indexes_serve_their_queries(db: Database) -> None:
    plan = await explain(
        db,
        f"SELECT * FROM {TABLE} WHERE entity_type = 'user' "
        "AND status = 'banned' AND ended_at IS NULL AND due_at <= now()",
    )
    check(
        "the due-follow-up scan (an organization's due deletions) reads idx_stev_due",
        "idx_stev_due" in plan,
        plan,
    )
    plan = await explain(
        db,
        f"SELECT * FROM {TABLE} WHERE entity_type = 'user' AND entity_id = 7 "
        "AND category = 'moderation' ORDER BY started_at DESC LIMIT 1",
    )
    check(
        "current_status()'s query reads idx_stev_current",
        "idx_stev_current" in plan,
        plan,
    )
    check(
        "and needs no sort, because the index already descends by started_at",
        "Sort" not in plan,
        plan,
    )

    plan = await explain(
        db,
        f"SELECT DISTINCT entity_id FROM {TABLE} WHERE entity_type = 'user' "
        "AND status = 'banned' AND ended_at IS NULL",
    )
    check(
        "holders()'s active scan reads idx_stev_active",
        "idx_stev_active" in plan,
        plan,
    )

    plan = await explain(
        db,
        f"SELECT id FROM {TABLE} WHERE ended_at IS NULL "
        "AND expires_at IS NOT NULL AND expires_at <= now()",
    )
    check(
        "the expiry sweep reads idx_stev_expires",
        "idx_stev_expires" in plan,
        plan,
    )

    plan = await explain(
        db,
        f"SELECT id FROM {TABLE} WHERE tenant_id = 3 AND entity_type = 'user' "
        "AND entity_id = 7 ORDER BY started_at DESC",
    )
    check(
        "a tenant-scoped history read reads idx_stev_tenant",
        "idx_stev_tenant" in plan,
        plan,
    )


# ── 3. each predicate binds: the index refuses what it excludes ─────────────


async def test_predicates_bind(db: Database) -> None:
    """A partial index is only usable when the query implies its predicate.

    So asking for rows the predicate excludes is the way to prove the predicate
    is really on the index: if it had been dropped or widened the planner would
    happily use the index here.
    """
    plan = await explain(
        db,
        f"SELECT DISTINCT entity_id FROM {TABLE} "
        "WHERE entity_type = 'user' AND status = 'banned'",
    )
    check(
        "idx_stev_active refuses a scan that does not exclude ended events",
        "idx_stev_active" not in plan,
        plan,
    )

    plan = await explain(
        db,
        f"SELECT id FROM {TABLE} WHERE expires_at <= now()",
    )
    check(
        "idx_stev_expires refuses a sweep that does not exclude ended events",
        "idx_stev_expires" not in plan,
        plan,
    )

    plan = await explain(
        db,
        f"SELECT id FROM {TABLE} WHERE tenant_id = 0 AND entity_type = 'user' "
        "AND entity_id = 7",
    )
    check(
        "idx_stev_tenant refuses the untenanted rows it excludes",
        "idx_stev_tenant" not in plan,
        plan,
    )


# ── 4. nothing is left that an application has to remember to call ──────────


def test_no_startup_hook_remains() -> None:
    # dir() rather than an attribute read: the assertion is about the ABSENCE
    # of a name, which is the one thing a normal attribute access cannot state.
    check(
        "TimelineManager has no ensure_indexes() left to forget",
        "ensure_indexes" not in dir(TimelineManager),
        "an index an application must ask for is an index most databases lack",
    )
    check(
        "the literal index SQL is gone from the module's exported surface",
        "TIMELINE_INDEXES" not in timeline_module.__all__,
        str(timeline_module.__all__),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        # The ordinary build, and nothing else: no ensure_indexes(), no literal
        # DDL. Whatever the table has is what `hyper setup` would have given it.
        await create_table_for_model(StatusEvent, db=db, drop=True)
        await seed(db)

        print("\n── the ordinary build emits all four ──")
        await test_indexes_exist(db)

        print("\n── and the planner can use each one ──")
        await test_indexes_serve_their_queries(db)

        print("\n── and each predicate actually restricts it ──")
        await test_predicates_bind(db)

        print("\n── with nothing left to call ──")
        test_no_startup_hook_remains()

        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
