# hyper-test: db_isolated
"""The DatabaseCache and SecurityLog tables come from models, like every table.

What was wrong. ``hyperdjango/cache.py`` carried ``CREATE_CACHE_TABLE_SQL`` and
``CREATE_CACHE_INDEX_SQL`` and ``hyperdjango/security.py`` carried
``CREATE_SECURITY_LOG_SQL`` and ``CREATE_SECURITY_INDEXES_SQL``: literal DDL
run by each backend's ``ensure_table()``, beside no model. ``hyper setup``
could not see either table, so a database built the documented way did not
have them; a schema diff could not describe them; and ``ensure_table``
retried a failed ``CREATE UNLOGGED TABLE`` as a logged table (whatever the
failure was) and swallowed every index error — a cache whose expiry sweep
scans the table and a security log whose four reads scan it, reported as
success.

What the fix is. ``DatabaseCacheEntry`` (in ``hyperdjango.query_cache_versions``,
the module that already holds the shared query-cache counters' table and is
part of every application's schema) and ``SecurityLogEntry`` (in
``hyperdjango.security``) describe the two tables with ``Meta.unlogged`` and
``Meta.indexes``. ``SecurityLog.ensure_table`` is ``create_table_for_model``,
the call ``hyper setup`` makes, and raises on failure; ``DatabaseCache`` has no
DDL of its own.

What this proves, against a real database: neither module carries a CREATE
statement; both models are in the registry ``hyper setup`` reads; built from
their models the tables are UNLOGGED and carry exactly the indexes the reads
need; ``DatabaseCache`` set/get/incr/cleanup and ``SecurityLog`` log/read work
on those tables; and ``SecurityLog.ensure_table`` raises when the table cannot
be created instead of reporting success.

Run: uv run hyper-test cache_security_tables_from_models
"""

import asyncio
import pathlib
import re

import hyperdjango  # noqa: F401  — the application import hyper setup performs
from hyperdjango.database import Database, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.models import create_table_for_model
from hyperdjango.query import _model_registry
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.security import SecurityEvent, SecurityLog, SecurityLogEntry
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
ROOT = pathlib.Path(__file__).resolve().parent.parent
DDL = re.compile(r"CREATE\s+(UNLOGGED\s+)?(TABLE|INDEX)", re.IGNORECASE)


async def persistence(db: Database, table: str) -> str | None:
    return await db.query_val(
        "SELECT relpersistence::text FROM pg_class WHERE oid = to_regclass($1)",
        table,
    )


async def index_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename = $1",
        table,
    )
    return {r["indexname"] for r in rows}


async def run_tests() -> None:
    for module in ("hyperdjango/cache.py", "hyperdjango/security.py"):
        source = (ROOT / module).read_text(encoding="utf-8")
        check(f"{module} carries no CREATE statement", DDL.search(source) is None)

    registered = {cls._meta.table for cls in _model_registry.values()}
    check(
        "hyper_cache and hyper_security_log are model tables hyper setup creates",
        {"hyper_cache", "hyper_security_log"} <= registered,
    )

    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        for model in (DatabaseCacheEntry, SecurityLogEntry):
            await create_table_for_model(model, db=db, drop=True)

        print("\n── built from the models ──")
        check(
            "hyper_cache is UNLOGGED",
            await persistence(db, "hyper_cache") == "u",
        )
        check(
            "hyper_security_log is UNLOGGED",
            await persistence(db, "hyper_security_log") == "u",
        )
        cache_indexes = await index_names(db, "hyper_cache")
        check(
            "hyper_cache carries the expiry index",
            "idx_cache_expires" in cache_indexes,
            f"{sorted(cache_indexes)}",
        )
        log_indexes = await index_names(db, "hyper_security_log")
        check(
            "hyper_security_log carries its four read indexes",
            {"idx_seclog_event", "idx_seclog_user", "idx_seclog_ip", "idx_seclog_ts"}
            <= log_indexes,
            f"{sorted(log_indexes)}",
        )

        print("\n── the backends work on those tables ──")
        cache = DatabaseCache(db, default_ttl=60)
        await cache.set("tables:doc", {"a": [1, 2]})
        check(
            "DatabaseCache round-trips a document",
            await cache.get("tables:doc") == {"a": [1, 2]},
        )
        await cache.incr("tables:n", 3)
        check("DatabaseCache counts", await cache.get("tables:n") == 3)
        await cache.set("tables:gone", "x", ttl=-1)
        await cache.cleanup()
        check(
            "DatabaseCache cleanup sweeps the expired entry",
            not await cache.has("tables:gone"),
        )

        log = SecurityLog(db)
        await log.ensure_table()
        await log.log(
            SecurityEvent.LOGIN_FAILED, user_id=7, ip="10.0.0.9", detail="bad"
        )
        recent = await log.get_recent(limit=5)
        check(
            "SecurityLog writes and reads an event",
            len(recent) == 1
            and recent[0]["event"] == "login_failed"
            and recent[0]["user_id"] == 7
            and recent[0]["timestamp"] is not None,
            f"{recent}",
        )

        print("\n── a table that cannot be created is an error ──")
        await db.execute("DROP TABLE hyper_security_log")
        await db.execute("CREATE VIEW hyper_security_log AS SELECT 1 AS id")
        failed: BaseException | None = None
        try:
            await SecurityLog(db).ensure_table()
        # blind-except: the test records whichever database error the refused DDL raises, and asserts one was raised
        except Exception as exc:
            failed = exc
        check(
            "SecurityLog.ensure_table raises when the table cannot be built",
            failed is not None,
            repr(failed),
        )
        await db.execute("DROP VIEW hyper_security_log")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
