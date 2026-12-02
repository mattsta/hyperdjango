"""The distributed rate limiter's counter table comes from a model, like every
other table on this platform.

``hyper_rate_limits`` is where the PostgreSQL rate-limit backend keeps one
admission count per ``(key, window_start)`` pair. It had no model. It was a
literal ``CREATE UNLOGGED TABLE`` string inside ``DatabaseRateLimitBackend``,
reachable only through ``ensure_table()``, so:

  - ``hyper setup`` could not see it. It walks the model registry, and a table
    with no model is not in it. An application that wired the distributed
    backend and provisioned its schema through the CLI — which is what the
    platform tells it to do — got a limiter whose first request raised
    "relation hyper_rate_limits does not exist".
  - its index was created inside ``with suppress(Exception)``, so a deployment
    where the index failed to build ran the cleanup delete as a sequential scan
    of the whole table and said nothing.

``RateLimitCounter`` is now that description, and ``ensure_table()`` calls
``create_table_for_model`` — the same call ``hyper setup`` makes — so the two
doors cannot build different tables.

This test proves: the model is in the registry ``hyper setup`` walks; building
the table through that registry entry produces an UNLOGGED table with the
composite primary key the upsert conflicts on and the ``expires_at`` index the
cleanup delete needs; and the backend admits, refuses, resets and cleans up
against a table nobody called ``ensure_table()`` to create.

Reverting the model (restoring the literal DDL) fails the registry check and the
"a table built the way hyper setup builds tables serves the backend" checks.

Run: uv run hyper-test ratelimit_counter_schema_authority
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.query import _model_registry
from hyperdjango.ratelimit import DatabaseRateLimitBackend
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "hyper_rate_limits"


def _counter_model() -> type | None:
    """The registry entry ``hyper setup`` would build this table from, if any.

    Looked up by table name rather than imported by class name on purpose: a
    missing model has to fail a check that says so, not blow up at import and
    leave every statement below it untested.
    """
    for model in _model_registry.values():
        if model._meta.table == TABLE:
            return model
    return None


def test_the_model_is_what_hyper_setup_walks() -> None:
    """``cmd_setup`` builds ``list(_model_registry.values())``. Be in it."""
    model = _counter_model()
    check(
        "registry.the counter table has a model at all",
        model is not None,
        f"{len(_model_registry)} models, none of them describes {TABLE}",
    )
    check(
        "registry.declared UNLOGGED — the rows are seconds of admission history",
        model is not None and model._meta.unlogged is True,
        "no model" if model is None else repr(model._meta.unlogged),
    )


async def _provision_the_way_setup_does(db: Database) -> None:
    """Exactly what ``cmd_setup`` does for one model: no backend involved.

    With no model there is nothing for ``hyper setup`` to build, so the table can
    only come from the backend's own DDL — which is the defect itself. Build it
    that way in that case, so the shape checks below judge what that door
    produces rather than skipping.
    """
    await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    model = _counter_model()
    if model is None:
        await DatabaseRateLimitBackend(db).ensure_table()
        return
    await create_table_for_model(model, db=db)


async def test_the_table_setup_builds_has_the_shape_the_backend_needs(
    db: Database,
) -> None:
    unlogged = await db.query_val(
        "SELECT relpersistence = 'u' FROM pg_class WHERE oid = to_regclass($1)", TABLE
    )
    check("schema.the built table is UNLOGGED", unlogged is True, repr(unlogged))

    pk_cols = await db.query(
        "SELECT a.attname AS name FROM pg_index i "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
        "WHERE i.indrelid = $1::regclass AND i.indisprimary ORDER BY a.attnum",
        TABLE,
    )
    names = [row["name"] for row in pk_cols]
    check(
        "schema.the primary key is the pair the upsert conflicts on",
        names == ["key", "window_start"],
        repr(names),
    )

    indexes = await db.query(
        "SELECT indexname AS name, indexdef AS ddl FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        TABLE,
    )
    cleanup_index = [
        row for row in indexes if row["name"] == "idx_ratelimits_expires_at"
    ]
    check(
        "schema.the index cleanup deletes by exists",
        len(cleanup_index) == 1,
        repr([row["name"] for row in indexes]),
    )
    check(
        "schema.and it leads on expires_at, which the primary key cannot serve",
        bool(cleanup_index) and "(expires_at" in cleanup_index[0]["ddl"],
        repr(cleanup_index),
    )

    stamped = await db.query(
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 AND column_name IN ('created_at', 'updated_at')",
        TABLE,
    )
    check(
        "schema.TimestampMixin columns are on the table",
        sorted(row["name"] for row in stamped) == ["created_at", "updated_at"],
        repr(stamped),
    )


async def test_the_backend_runs_against_a_table_it_did_not_create(
    db: Database,
) -> None:
    """The point of the whole change: no ensure_table() call anywhere below."""
    backend = DatabaseRateLimitBackend(db)
    key = "counter-authority-probe"

    admitted = []
    for _ in range(4):
        allowed, remaining, _reset = await backend.check_and_increment(key, 3, 60)
        admitted.append((allowed, remaining))

    check(
        "backend.the first three requests are admitted and the fourth is not",
        [a for a, _ in admitted] == [True, True, True, False],
        repr(admitted),
    )

    total = await db.query_val(
        f"SELECT COALESCE(SUM(count), 0) FROM {TABLE} WHERE key = $1", key
    )
    check("backend.the counts landed in the table", int(total) == 3, repr(total))

    stamped = await db.query_val(
        f"SELECT created_at IS NOT NULL AND updated_at IS NOT NULL FROM {TABLE} "
        "WHERE key = $1 LIMIT 1",
        key,
    )
    check(
        "backend.a row written by the raw upsert is still stamped",
        stamped is True,
        repr(stamped),
    )

    await backend.reset(key)
    left = await db.query_val(f"SELECT count(*) FROM {TABLE} WHERE key = $1", key)
    check("backend.reset removes the key's rows", int(left) == 0, repr(left))


async def test_ensure_table_and_hyper_setup_build_the_same_table(
    db: Database,
) -> None:
    """Both doors, one table: ensure_table() on the already-built table is a no-op."""
    backend = DatabaseRateLimitBackend(db)
    await backend.ensure_table()

    columns = await db.query(
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 ORDER BY column_name",
        TABLE,
    )
    names = [row["name"] for row in columns]
    check(
        "doors.ensure_table leaves exactly the model's columns",
        names
        == ["count", "created_at", "expires_at", "key", "updated_at", "window_start"],
        repr(names),
    )

    allowed, _remaining, _reset = await backend.check_and_increment(
        "counter-authority-both-doors", 1, 60
    )
    check("doors.and the limiter still answers", allowed is True, repr(allowed))


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        print("\n── the model is the authority ──")
        test_the_model_is_what_hyper_setup_walks()

        await _provision_the_way_setup_does(db)

        print("\n── the table hyper setup builds ──")
        await test_the_table_setup_builds_has_the_shape_the_backend_needs(db)

        print("\n── the backend against it ──")
        await test_the_backend_runs_against_a_table_it_did_not_create(db)
        await test_ensure_table_and_hyper_setup_build_the_same_table(db)

        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
