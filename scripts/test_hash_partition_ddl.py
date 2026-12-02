"""Real PostgreSQL routing, constraints, indexes and pruning for declarative hash DDL."""

# hyper-test: db_isolated

import asyncio
import re
import sys
from dataclasses import replace
from types import SimpleNamespace

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.models import (
    Field,
    HashPartition,
    Index,
    Model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import isolated_database_url


class PartitionOwner(Model):
    class Meta:
        table = "test_hash_owner"
        hash_partition = HashPartition("id", 4)

    id: str = Field(primary_key=True)


class PartitionItem(Model):
    class Meta:
        table = "test_hash_item"
        hash_partition = HashPartition("owner_id", 4)
        change_token = "revision"
        indexes = [
            Index(fields=("owner_id", "position"), unique=True),
            Index(fields=("name",)),
        ]

    owner_id: str = Field(
        primary_key=True, foreign_key=PartitionOwner, on_delete="CASCADE"
    )
    id: str = Field(primary_key=True)
    position: int = Field()
    name: str = Field()
    revision: str = Field(default="", editable=False)


PASS = 0


def check(name, condition):
    global PASS
    assert condition, name
    PASS += 1
    print(f"  PASS  {name}")


def rejects(name, action):
    try:
        action()
    except ValueError:
        check(name, True)
    else:
        check(name, False)


def ddl_with(**kwargs):
    return generate_ddl_for_model(
        SimpleNamespace(_meta=replace(PartitionItem._meta, **kwargs))
    )


async def main():
    for count in (True, 0, 1, 3, 256, 4.0, "4"):
        rejects(f"invalid count {count!r}", lambda: HashPartition("owner_id", count))
    for key in ("owner_id);DROP", "Owner", "a" * 64, "", None):
        rejects(f"unsafe field {key!r}", lambda: HashPartition(key, 4))
    for table in ("test; DROP", "a" * 59, "MixedCase"):
        rejects("unsafe/truncated child names", lambda: ddl_with(table=table))
    rejects("wrong declaration type", lambda: ddl_with(hash_partition="owner_id"))
    rejects(
        "partition key absent",
        lambda: ddl_with(hash_partition=HashPartition("missing", 4)),
    )
    rejects(
        "partition key outside primary key",
        lambda: ddl_with(hash_partition=HashPartition("name", 4)),
    )
    rejects("unlogged partition root", lambda: ddl_with(unlogged=True))
    rejects(
        "unique tuple omits key", lambda: ddl_with(unique_together=[("id", "name")])
    )
    rejects(
        "unique index omits key",
        lambda: ddl_with(indexes=[Index(fields=("id",), unique=True)]),
    )
    rejects(
        "included key cannot enforce uniqueness",
        lambda: ddl_with(
            indexes=[Index(fields=("id",), include=("owner_id",), unique=True)]
        ),
    )
    rejects(
        "unique expression not provably safe",
        lambda: ddl_with(
            indexes=[
                Index(fields=("owner_id",), expressions=("lower(name)",), unique=True)
            ]
        ),
    )
    unique_fields = dict(PartitionItem._meta.fields)
    unique_fields["name"] = replace(unique_fields["name"], unique=True)
    rejects("single-column unique omits key", lambda: ddl_with(fields=unique_fields))
    check(
        "upper bound produces unique untruncated leaves",
        len(set(HashPartition("id", 128).table_names("a" * 58))) == 128,
    )

    db = Database(isolated_database_url())
    await db.connect()
    set_db(db)
    try:
        await db.execute("DROP TABLE IF EXISTS test_hash_item CASCADE")
        await db.execute("DROP TABLE IF EXISTS test_hash_owner CASCADE")
        for _ in range(2):
            for model in (PartitionOwner, PartitionItem):
                for sql in generate_ddl_for_model(model):
                    await db.execute(sql)
        check(
            "idempotent DDL creates both partition roots",
            await db.query_val(
                "SELECT count(*) FROM pg_partitioned_table WHERE partrelid IN ('test_hash_owner'::regclass, 'test_hash_item'::regclass)"
            )
            == 2,
        )
        check(
            "four real leaves",
            await db.query_val(
                "SELECT count(*) FROM pg_partition_tree('test_hash_item') WHERE isleaf"
            )
            == 4,
        )
        check(
            "declared hash key",
            await db.query_val("SELECT pg_get_partkeydef('test_hash_item'::regclass)")
            == "HASH (owner_id)",
        )
        check(
            "secondary index inherited on every leaf",
            await db.query_val(
                "SELECT count(*) FROM pg_indexes WHERE schemaname = current_schema() AND tablename LIKE 'test_hash_item_p%' AND indexdef LIKE '%(name)%'"
            )
            == 4,
        )
        await db.execute(
            "INSERT INTO test_hash_owner SELECT 'owner-' || i FROM generate_series(1,100) i"
        )
        await db.execute(
            "INSERT INTO test_hash_item(owner_id,id,position,name) SELECT 'owner-' || i, 'same-id', 0, 'before' FROM generate_series(1,100) i"
        )
        check(
            "rows route to all four leaves",
            await db.query_val("SELECT count(DISTINCT tableoid) FROM test_hash_item")
            == 4,
        )
        item = await PartitionItem.objects.filter(
            owner_id="owner-1", id="same-id"
        ).first()
        before = item.revision
        item.name = "after"
        await item.save()
        await item.refresh_from_db()
        check(
            "composite ORM update and inherited token trigger",
            item.name == "after" and item.revision != before,
        )
        for sql in (
            "INSERT INTO test_hash_item(owner_id,id,position,name) VALUES ('owner-1','same-id',1,'duplicate')",
            "INSERT INTO test_hash_item(owner_id,id,position,name) VALUES ('owner-1','another-id',0,'duplicate')",
            "INSERT INTO test_hash_item(owner_id,id,position,name) VALUES ('unknown','id',0,'orphan')",
        ):
            try:
                await db.execute(sql)
            except IntegrityError:
                check("database enforces partitioned PK/unique/FK", True)
            else:
                check("database enforces partitioned PK/unique/FK", False)
        plan = await db.query(
            "EXPLAIN (COSTS OFF) SELECT * FROM test_hash_item WHERE owner_id = 'owner-1'"
        )
        plan_text = "\n".join(str(next(iter(row.values()))) for row in plan)
        check(
            "viewer equality prunes to one leaf",
            len(set(re.findall(r"on (test_hash_item_p\d+)\b", plan_text))) == 1
            and "Append" not in plan_text,
        )
        await db.execute("DELETE FROM test_hash_owner WHERE id='owner-1'")
        check(
            "head deletion cascades to partitioned items",
            await db.query_val(
                "SELECT count(*) FROM test_hash_item WHERE owner_id='owner-1'"
            )
            == 0,
        )
        await item.delete()
        check(
            "unrelated owners preserved",
            await db.query_val("SELECT count(*) FROM test_hash_item") == 99,
        )
    finally:
        await db.execute("DROP TABLE IF EXISTS test_hash_item CASCADE")
        await db.execute("DROP TABLE IF EXISTS test_hash_owner CASCADE")
        await db.disconnect()
    print(f"{PASS} tests: {PASS} passed, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
