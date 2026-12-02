"""``setup_schema``: what ``hyper setup`` does, called in-process.

``hyperdjango.schema_setup.setup_schema(models, db=db)`` is the schema half
of ``hyper setup`` (the command calls it). What this file holds beyond the
setup suites that drive the command:

- a table missing a column that carries ``Field(description=...)`` is
  repaired: the column is added AND commented in the same setup (the table's
  comment block runs before the repair adds the column, and used to fail
  with "column does not exist");
- a table whose DDL PostgreSQL refuses is named in ``SchemaSetupFailed``
  with the SQLSTATE it was refused with, after every other table was still
  attempted;
- a missing index is named in the repair plan's description, not counted;
- setups of one schema run one at a time: two started together on an empty
  schema both succeed and leave exactly the catalog one setup builds, and a
  setup that waits past ``SETUP_LOCK_WAIT_SECONDS`` for a held lock is
  refused, naming the session that holds it.

Peak RSS: under 200 MB (three small tables).

Run: uv run hyper-test schema_setup
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.conf import search_path_url
from hyperdjango.database import Database, set_db
from hyperdjango.locks import advisory_key_sql, advisory_key_text
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index
from hyperdjango.schema_setup import SchemaSetupFailed, SetupLockTimeout, setup_schema
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.catalog import snapshot
from hyperdjango.testkit.settings import override_setting

DB_URL = isolated_database_url()

NOTE_TEXT = "What the operator wrote about this row."


class Documented(TimestampMixin):
    class Meta:
        table = "test_ss_documented"
        indexes = [Index(fields=("label",), name="test_ss_label_idx")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    note: str | None = Field(default=None, description=NOTE_TEXT)


class Healthy(TimestampMixin):
    class Meta:
        table = "test_ss_healthy"

    id: int = Field(primary_key=True, auto=True)


class Refused(TimestampMixin):
    class Meta:
        table = "test_ss_refused"
        indexes = [
            Index(expressions=("no_such_function(name)",), name="test_ss_bad_idx")
        ]

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


async def check_repaired_column(db: Database) -> None:
    await setup_schema([Documented], db=db, drop=True)
    await db.execute("ALTER TABLE test_ss_documented DROP COLUMN note")
    await setup_schema([Documented], db=db)
    comment = await db.query_val(
        "SELECT col_description(a.attrelid, a.attnum) FROM pg_attribute a "
        "WHERE a.attrelid = to_regclass('test_ss_documented') AND a.attname = 'note'"
    )
    check(
        "a dropped described column is added back with its comment",
        comment == NOTE_TEXT,
        f"{comment!r}",
    )
    await db.execute("DROP INDEX test_ss_label_idx")
    plan = await SchemaRepairer.plan(db, Documented)
    check(
        "the repair plan names a missing index",
        any("test_ss_label_idx" in line for line in plan.describe()),
        f"{plan.describe()}",
    )
    await setup_schema([Documented], db=db)


async def check_refusal(db: Database) -> None:
    refused: SchemaSetupFailed | None = None
    try:
        await setup_schema([Healthy, Refused], db=db, drop=True)
    except SchemaSetupFailed as exc:
        refused = exc
    check(
        "a refused table is named with its SQLSTATE",
        refused is not None
        and [(f.table, f.sqlstate) for f in refused.failures]
        == [("test_ss_refused", "42883")],
        f"{refused!r} {[] if refused is None else refused.failures!r}",
    )
    check(
        "every other table was still created",
        await db.query_val("SELECT to_regclass('test_ss_healthy') IS NOT NULL") is True,
        "",
    )


async def _schema_db(admin: Database, schema: str) -> Database:
    await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    await admin.execute(f"CREATE SCHEMA {schema}")
    db = Database(search_path_url(DB_URL, schema))
    await db.connect()
    return db


async def check_serialised(admin: Database) -> None:
    models = [Documented, Healthy]
    reference = await _schema_db(admin, "ss_reference")
    first = await _schema_db(admin, "ss_concurrent")
    second = Database(search_path_url(DB_URL, "ss_concurrent"))
    await second.connect()
    try:
        await setup_schema(models, db=reference)
        results = await asyncio.gather(
            setup_schema(models, db=first),
            setup_schema(models, db=second),
            return_exceptions=True,
        )
        check(
            "two setups of one schema started together both succeed (each "
            "takes the lock on a session of its own)",
            not any(isinstance(r, BaseException) for r in results),
            f"{results!r}",
        )
        difference = (await snapshot(reference)).difference(await snapshot(first))
        check(
            "and leave exactly the catalog one setup builds",
            difference.same,
            difference.report("one setup", "two at once"),
        )

        key = advisory_key_text("hyper.setup")
        # Its own application_name: a pool of its own, so a session of its own
        # (two Database objects with equal locators share the driver's pool).
        holder = Database(
            search_path_url(DB_URL, "ss_concurrent") + "&application_name=ss-holder",
            min_size=1,
            max_size=2,
        )
        await holder.connect()
        try:
            await holder.execute(
                f"SELECT pg_advisory_lock({advisory_key_sql('$1')})", key
            )
            holder_pid = await holder.query_val("SELECT pg_backend_pid()")
            refused: SetupLockTimeout | None = None
            with override_setting("SETUP_LOCK_WAIT_SECONDS", 1):
                try:
                    await setup_schema(models, db=first)
                except SetupLockTimeout as exc:
                    refused = exc
            check(
                "a setup that waits past the bound is refused, naming the holder",
                refused is not None and f"pid {holder_pid}" in str(refused),
                f"{refused!r}",
            )
            await holder.execute(
                f"SELECT pg_advisory_unlock({advisory_key_sql('$1')})", key
            )
        finally:
            await holder.disconnect()
        await setup_schema(models, db=first)
        check("once the lock is free, setup runs", True, "")
    finally:
        await second.disconnect()
        await first.disconnect()
        await reference.disconnect()
        for schema in ("ss_reference", "ss_concurrent"):
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


async def main_async() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await check_repaired_column(db)
        await check_refusal(db)
        await check_serialised(db)
    finally:
        for table in ("test_ss_documented", "test_ss_healthy", "test_ss_refused"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
