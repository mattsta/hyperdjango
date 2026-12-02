"""The slow-query log's table is a model: hyper setup creates it, retention bounds it.

What was wrong. ``hyper_slow_queries`` was hand-written DDL in
``hyperdjango/pool.py`` — a ``CREATE UNLOGGED TABLE`` string, two ``CREATE
INDEX`` strings with their errors suppressed, and a fallback that rewrote the
statement to a logged table when UNLOGGED failed — run by ``Database.connect()``
through ``SlowQueryLog.ensure_table()``. It could not be a model because
``hyperdjango.database`` imported ``hyperdjango.pool`` at the top and the model
layer imports ``hyperdjango.database``: a model in ``pool.py`` would have been
defined before ``Model`` existed. So the one platform table outside the model
layer was invisible to ``hyper setup``, to the migration differ and to the
schema repairer, and its rows were only ever deleted by a ``cleanup()`` nobody
scheduled.

What the fix is. The table is ``SlowQueryEntry`` in ``hyperdjango.slow_queries``,
a module above the model layer, with ``Meta.unlogged``, its two indexes in
``Meta.indexes`` and ``Meta.retention`` over ``timestamp``. ``Database`` names
only a three-method protocol and builds the log through a factory that module
installs at import; ``HyperApp`` imports it. ``pool.py`` keeps only the
heartbeat.

What this proves. Importing ``hyperdjango.app`` registers the model, so ``hyper
setup`` creates the table; the DDL the model produces is an UNLOGGED table with
both indexes; the retention sweeper knows the table and ``expire`` deletes a row
past ``SLOW_QUERY_RETENTION_DAYS`` and keeps a fresh one; a ``Database`` with
``DB_SLOW_QUERY_LOG_ENABLED`` builds the installed log and its ``connect()``
creates no table (the table is ``hyper setup``'s to create); ``pool.py`` holds
no DDL; and the factory slot refuses a second, different factory.

Run: uv run hyper-test slow_query_log_is_a_model
"""

# hyper-test: db_isolated

import asyncio
import contextlib
import pathlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import hyperdjango.app  # noqa: F401  — the import under test registers the model
import hyperdjango.database as _database
from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.database import Database, install_slow_query_log, set_db
from hyperdjango.models import create_table_for_model, generate_ddl_for_model
from hyperdjango.query import _model_registry
from hyperdjango.retention import expire, retained_models
from hyperdjango.slow_queries import SlowQueryEntry, SlowQueryLog
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
ROOT = pathlib.Path(__file__).resolve().parent.parent
TABLE = "hyper_slow_queries"


@contextlib.contextmanager
def _settings(**values: bool | int) -> Iterator[None]:
    clear_settings_cache()
    try:
        with patch.dict(DEFAULTS, values):
            clear_settings_cache()
            yield
    finally:
        clear_settings_cache()


def _declared() -> None:
    print("\n=== the declaration ===")
    check(
        "importing the app registers the table's model for hyper setup",
        _model_registry.get(TABLE) is SlowQueryEntry,
        f"{_model_registry.get(TABLE)!r}",
    )
    ddl = "\n".join(generate_ddl_for_model(SlowQueryEntry))
    check("the model's table is UNLOGGED", "CREATE UNLOGGED TABLE" in ddl, ddl)
    check(
        "both read orders are indexed",
        "idx_slow_ts" in ddl and "idx_slow_dur" in ddl,
        ddl,
    )
    check(
        "the retention sweeper knows the table, over its timestamp",
        TABLE in retained_models()
        and [rule.field for rule in retained_models()[TABLE]] == ["timestamp"],
        f"{sorted(retained_models())}",
    )
    pool_source = (ROOT / "hyperdjango" / "pool.py").read_text()
    check(
        "pool.py holds no DDL",
        "CREATE " not in pool_source and TABLE not in pool_source,
    )
    try:
        install_slow_query_log(SlowQueryLog)
        refused = False
    except ValueError:
        refused = True
    check("a second, different slow-query log factory is refused", refused)


async def _no_ddl_on_connect() -> None:
    print("\n=== connect() issues no DDL ===")
    probe = Database(DB_URL)
    await probe.connect()
    await probe.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    await probe.disconnect()
    with _settings(DB_SLOW_QUERY_LOG_ENABLED=True, DB_HEALTHCHECK_ENABLED=False):
        db = Database(DB_URL)
        built = db._slow_query_log
        await db.connect()
        try:
            exists = await db.query_val("SELECT to_regclass($1) IS NOT NULL", TABLE)
        finally:
            await db.disconnect()
    check(
        "a Database asked for the log builds the installed one",
        isinstance(built, SlowQueryLog),
        f"{built!r}",
    )
    check("and connect() does not create its table", exists is False, f"{exists!r}")
    check("disconnect clears the sink", _database._slow_query_sink is None)


async def _retention_bounds_it() -> None:
    print("\n=== retention ===")
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(SlowQueryEntry, db=db, drop=True)
        log = SlowQueryLog(db, threshold_ms=0)
        await log.record("SELECT 'old'", 10.0)
        await log.record("SELECT 'new'", 10.0)
        await db.execute(
            f"UPDATE {TABLE} SET timestamp = $1 WHERE sql_text = $2",
            datetime.now(UTC) - timedelta(days=400),
            "SELECT 'old'",
        )
        with _settings(SLOW_QUERY_RETENTION_DAYS=30):
            deleted = await expire(SlowQueryEntry, db=db)
        kept = [str(r["sql_text"]) for r in await log.get_recent(limit=10)]
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()
    check("expire deletes the row past the window", deleted == 1, f"{deleted}")
    check("and keeps the fresh one", kept == ["SELECT 'new'"], f"{kept}")


async def run() -> None:
    await _no_ddl_on_connect()
    await _retention_bounds_it()


def main() -> bool:
    _declared()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
