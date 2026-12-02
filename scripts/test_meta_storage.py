"""``Meta.storage``: a table's storage parameters are its model's.

A hot-churn table's ``fillfactor`` and autovacuum tuning used to be hand-run
``ALTER TABLE ... SET`` statements that a fresh ``hyper setup`` never made.
``Meta.storage = TableStorage(...)`` declares them (``hyperdjango.table_storage``).

What this file holds:

- a value PostgreSQL would refuse is a ``ValueError`` when the declaration
  is made (out of range, wrong type, non-finite, nothing declared), a
  ``Meta.storage`` that is not a ``TableStorage`` is a ``TypeError`` at class
  creation, a child sharing the table may not declare another, and a hash-
  partitioned table may declare none;
- the CREATE TABLE ``hyper setup`` runs carries ``WITH (...)``, and the live
  table holds exactly the declared options;
- the migration path's CREATE TABLE is the same table: ``WITH (...)`` and,
  for ``Meta.unlogged``, ``UNLOGGED`` (which it used to leave out);
- the repair brings a drifted table back: a changed value is SET and an
  option the model does not declare is RESET, then nothing is left to do;
- a float written ``0.020`` by hand is the declared ``0.02``;
- a model that declares no storage leaves the live table's options alone;
- the migration differ emits the same change, and its reverse restores what
  the table held.

Peak RSS: under 200 MB (four small tables, a handful of catalog reads).

Run: uv run hyper-test meta_storage
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.hash_partition import HashPartition
from hyperdjango.migrations import (
    AlterTableStorage,
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model, generate_ddl_for_model
from hyperdjango.table_storage import TableStorage, parse_reloptions
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

HOT = TableStorage(
    fillfactor=85,
    autovacuum_vacuum_scale_factor=0.02,
    autovacuum_vacuum_threshold=1000,
)


class HotRow(TimestampMixin):
    class Meta:
        table = "test_storage_hot"
        storage = HOT

    id: int = Field(primary_key=True, auto=True, big=True)
    state: str = Field(default="queued")


class ScratchRow(TimestampMixin):
    class Meta:
        table = "test_storage_scratch"
        unlogged = True
        storage = TableStorage(autovacuum_enabled=False)

    id: int = Field(primary_key=True, auto=True)


class PlainRow(TimestampMixin):
    class Meta:
        table = "test_storage_plain"

    id: int = Field(primary_key=True, auto=True)


class HotProxy(HotRow):
    class Meta:
        proxy = True


def _raises(kind: type[BaseException], build) -> str | None:
    """The message ``build()`` raised as ``kind``, None when it did not."""
    try:
        build()
    except kind as exc:
        return str(exc)
    return None


def check_declarations() -> None:
    for what, build in (
        ("a fillfactor below 10", lambda: TableStorage(fillfactor=5)),
        ("a fillfactor above 100", lambda: TableStorage(fillfactor=101)),
        ("a float where an int goes", lambda: TableStorage(fillfactor=85.0)),
        ("a bool where an int goes", lambda: TableStorage(fillfactor=True)),
        ("an int where a bool goes", lambda: TableStorage(autovacuum_enabled=1)),
        (
            "a NaN scale factor",
            lambda: TableStorage(autovacuum_vacuum_scale_factor=float("nan")),
        ),
        (
            "a negative scale factor",
            lambda: TableStorage(autovacuum_vacuum_scale_factor=-0.1),
        ),
        ("a cost limit of 0", lambda: TableStorage(autovacuum_vacuum_cost_limit=0)),
        ("a declaration of nothing", lambda: TableStorage()),
    ):
        message = _raises(ValueError, build)
        check(f"refused at declaration: {what}", message is not None, "accepted")

    def wrong_type() -> None:
        class Wrong(TimestampMixin):
            class Meta:
                table = "test_storage_wrong"
                storage = {"fillfactor": 85}

            id: int = Field(primary_key=True, auto=True)

    message = _raises(TypeError, wrong_type)
    check(
        "a Meta.storage that is not a TableStorage is refused at class creation",
        message is not None and "TableStorage" in message,
        f"{message!r}",
    )

    def other_on_proxy() -> None:
        class OtherProxy(HotRow):
            class Meta:
                proxy = True
                storage = TableStorage(fillfactor=50)

    message = _raises(TypeError, other_on_proxy)
    check(
        "a child sharing the table cannot declare other storage",
        message is not None and "Meta.storage" in message,
        f"{message!r}",
    )
    check(
        "a child sharing the table carries the owner's storage",
        HotProxy._meta.storage == HOT,
        f"{HotProxy._meta.storage!r}",
    )

    def partitioned() -> None:
        class Parted(TimestampMixin):
            class Meta:
                table = "test_storage_parted"
                hash_partition = HashPartition(field="id", count=4)
                storage = TableStorage(fillfactor=90)

            id: int = Field(primary_key=True)

    message = _raises(TypeError, partitioned)
    check(
        "a hash-partitioned table cannot declare storage",
        message is not None and "partitioned" in message,
        f"{message!r}",
    )

    create = generate_ddl_for_model(HotRow)[0]
    check(
        "the CREATE TABLE carries the declared WITH clause",
        create.endswith(
            ") WITH (fillfactor = 85, autovacuum_vacuum_threshold = 1000, "
            "autovacuum_vacuum_scale_factor = 0.02)"
        ),
        create[-160:],
    )
    migrated = SchemaDiffer._create_table_op(
        ModelExtractor.extract(ScratchRow)
    ).up_sql()
    check(
        "the migration path's CREATE TABLE is UNLOGGED and carries WITH",
        "CREATE UNLOGGED TABLE" in migrated
        and "WITH (autovacuum_enabled = false)" in migrated,
        migrated,
    )


async def _options(db: Database, table: str) -> dict[str, str]:
    raw = await db.query_val(
        "SELECT reloptions FROM pg_class WHERE oid = to_regclass($1)", table
    )
    return dict(parse_reloptions(raw))


async def check_live(db: Database) -> None:
    for model in (HotRow, ScratchRow, PlainRow):
        await create_table_for_model(model, db=db, drop=True)
    check(
        "the live table holds exactly the declared options",
        await _options(db, "test_storage_hot")
        == {
            "fillfactor": "85",
            "autovacuum_vacuum_threshold": "1000",
            "autovacuum_vacuum_scale_factor": "0.02",
        },
        f"{await _options(db, 'test_storage_hot')}",
    )
    persistence = await db.query_val(
        "SELECT relpersistence FROM pg_class WHERE oid = to_regclass($1)",
        "test_storage_scratch",
    )
    check("an unlogged table is unlogged", persistence == "u", f"{persistence!r}")
    plan = await SchemaRepairer.plan(db, HotRow)
    check("a table as declared has no drift", not plan.has_drift, f"{plan.describe()}")

    await db.execute(
        "ALTER TABLE test_storage_hot SET (fillfactor = 70, toast_tuple_target = 4000)"
    )
    plan = await SchemaRepairer.plan(db, HotRow)
    storage = plan.set_storage
    check(
        "a drifted table's plan SETs the changed value and RESETs the undeclared",
        storage is not None
        and dict(storage.drift.set_options) == {"fillfactor": "85"}
        and storage.drift.reset_options == ("toast_tuple_target",),
        f"{storage!r}",
    )
    check(
        "the doctor's description names the change",
        any(
            "fillfactor=85" in line and "reset toast_tuple_target" in line
            for line in plan.describe()
        ),
        f"{plan.describe()}",
    )
    repair = await SchemaRepairer.apply(db, plan)
    check(
        "the repair reports what it set",
        repair.set_storage is not None and repair.changed,
        f"{repair!r}",
    )
    check(
        "the repaired table holds the declaration again",
        await _options(db, "test_storage_hot")
        == {
            "fillfactor": "85",
            "autovacuum_vacuum_threshold": "1000",
            "autovacuum_vacuum_scale_factor": "0.02",
        },
        f"{await _options(db, 'test_storage_hot')}",
    )
    plan = await SchemaRepairer.plan(db, HotRow)
    check(
        "after the repair there is nothing left to do",
        not plan.has_drift,
        f"{plan.describe()}",
    )

    await db.execute(
        "ALTER TABLE test_storage_hot SET (autovacuum_vacuum_scale_factor = 0.020)"
    )
    plan = await SchemaRepairer.plan(db, HotRow)
    check(
        "a float written 0.020 is the declared 0.02",
        not plan.has_drift,
        f"{plan.describe()}",
    )

    await db.execute("ALTER TABLE test_storage_plain SET (fillfactor = 60)")
    plan = await SchemaRepairer.plan(db, PlainRow)
    check(
        "a model that declares no storage leaves the live options alone",
        not plan.has_drift
        and await _options(db, "test_storage_plain") == {"fillfactor": "60"},
        f"{plan.describe()}",
    )

    await db.execute("ALTER TABLE test_storage_hot SET (fillfactor = 70)")
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_storage_hot"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(HotRow)], live)
    storage_ops = [op for op in ops if isinstance(op, AlterTableStorage)]
    check(
        "the migration differ emits the storage change",
        len(storage_ops) == 1
        and storage_ops[0].up_sql()
        == 'ALTER TABLE "test_storage_hot" SET (fillfactor = 85);',
        f"{[op.up_sql() for op in storage_ops]}",
    )
    check(
        "its reverse restores what the table held",
        len(storage_ops) == 1
        and storage_ops[0].down_sql()
        == 'ALTER TABLE "test_storage_hot" SET (fillfactor = 70);',
        f"{[op.down_sql() for op in storage_ops]}",
    )


async def main_async() -> bool:
    check_declarations()
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await check_live(db)
    finally:
        for table in ("test_storage_hot", "test_storage_scratch", "test_storage_plain"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
