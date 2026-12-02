"""``bulk_create``'s conflict options do what docs/models.md says they do.

What was wrong
--------------
docs/models.md documented ``bulk_create(objs, batch_size=None,
ignore_conflicts=False, update_conflicts=False, update_fields=None,
unique_fields=None)`` with the ``ON CONFLICT`` SQL each option produces.
``QuerySet.bulk_create`` took ``instances`` and nothing else: every documented
call raised ``TypeError``, and an application that needed an idempotent batch
insert or an upsert had no ORM form of it at all.

What this proves
----------------
  * ``ignore_conflicts`` skips the rows that meet an existing key and writes
    the rest; with ``unique_fields`` exactly the inserted instances are marked
    persisted (a later ``save()`` of a skipped one inserts, not updates);
    without it none are;
  * ``update_conflicts`` + ``unique_fields`` + ``update_fields`` inserts new
    rows and updates existing ones in the named columns only, moves
    ``updated_at``, and hands back every instance as the row now stands, key
    included;
  * on a tenant model an upsert that meets another tenant's row is refused and
    writes nothing; ``tenant_id`` and the key cannot be update_fields;
  * ``batch_size`` splits the statements, and a failure in a later batch
    leaves none of the earlier ones behind;
  * bad option combinations and unknown columns are refused by name, and a
    versioned model refuses the options.

Run: uv run hyper-test bulk_create_conflicts
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.mixins import TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import RowScopeWriteRefused
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class BcItem(TimestampMixin, Model):
    class Meta:
        table = "bc_items"

    id: int = Field(primary_key=True, auto=True)
    sku: str = Field(unique=True)
    qty: int = Field(default=0)
    note: str = Field(default="")


class BcTenantItem(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "bc_tenant_items"
        unique_together = [("sku",)]

    id: int = Field(primary_key=True, auto=True)
    sku: str = Field()
    qty: int = Field(default=0)


class BcVer(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "bc_ver"

    id: int = Field(primary_key=True, auto=True)
    sku: str = Field(default="")


async def stock() -> dict[str, tuple[int, str]]:
    return {r.sku: (r.qty, r.note) for r in await BcItem.objects.all()}


async def refused_value(coro) -> str:
    try:
        await coro
    except ValueError as exc:
        return str(exc)
    return ""


async def test_ignore_conflicts() -> None:
    print("\n── ignore_conflicts ──")
    await BcItem.objects.bulk_create([BcItem(sku="a", qty=1), BcItem(sku="b", qty=2)])
    fresh = [BcItem(sku="a", qty=9), BcItem(sku="c", qty=3)]
    await BcItem.objects.bulk_create(
        fresh, ignore_conflicts=True, unique_fields=["sku"]
    )
    check(
        "the existing row is untouched and the new one written",
        await stock() == {"a": (1, ""), "b": (2, ""), "c": (3, "")},
        f"{await stock()}",
    )
    check(
        "only the inserted instance is marked persisted, with its key",
        fresh[0].is_persisted is False
        and fresh[1].is_persisted is True
        and isinstance(fresh[1].id, int),
        f"{fresh[0].is_persisted} {fresh[1].is_persisted} {fresh[1].id}",
    )
    blind = [BcItem(sku="b", qty=9), BcItem(sku="d", qty=4)]
    await BcItem.objects.bulk_create(blind, ignore_conflicts=True)
    check(
        "with no target the conflict is skipped and the rest written",
        (await stock())["b"] == (2, "") and (await stock())["d"] == (4, ""),
        f"{await stock()}",
    )
    check(
        "without unique_fields no instance claims to be persisted",
        not blind[0].is_persisted and not blind[1].is_persisted,
    )


async def test_update_conflicts() -> None:
    print("\n── update_conflicts ──")
    existing = await BcItem.objects.get(sku="a")
    batch = [BcItem(sku="a", qty=50, note="upd"), BcItem(sku="e", qty=5, note="new")]
    await BcItem.objects.bulk_create(
        batch, update_conflicts=True, unique_fields=["sku"], update_fields=["qty"]
    )
    after = await BcItem.objects.get(sku="a")
    check(
        "the existing row takes the named column only",
        after.qty == 50 and after.note == "" and after.id == existing.id,
        f"{after.qty} {after.note!r} {after.id} vs {existing.id}",
    )
    check(
        "updated_at moved with the upsert",
        after.updated_at > existing.updated_at,
        f"{after.updated_at} {existing.updated_at}",
    )
    check(
        "every instance stands for its row, key included",
        batch[0].id == existing.id
        and batch[0].note == ""
        and batch[0].is_persisted
        and batch[1].is_persisted
        and (await BcItem.objects.get(id=batch[1].id)).sku == "e",
        f"{batch[0].id} {batch[0].note!r} {batch[1].id}",
    )
    batch[0].note = "saved"
    await batch[0].save()
    check(
        "a later save() of an upserted instance updates that row",
        (await BcItem.objects.get(sku="a")).note == "saved"
        and await BcItem.objects.filter(sku="a").count() == 1,
    )


async def test_tenant_upsert() -> None:
    print("\n── a tenant model's upsert ──")
    with tenant_context(1):
        await BcTenantItem.objects.bulk_create([BcTenantItem(sku="shared", qty=1)])
    with tenant_context(2):
        refused = False
        try:
            await BcTenantItem.objects.bulk_create(
                [BcTenantItem(sku="own", qty=7), BcTenantItem(sku="shared", qty=99)],
                update_conflicts=True,
                unique_fields=["sku"],
                update_fields=["qty"],
            )
        except RowScopeWriteRefused:
            refused = True
    rows = {
        r.sku: (r.tenant_id, r.qty) for r in await BcTenantItem.objects.unscoped().all()
    }
    check(
        "an upsert that meets another tenant's row is refused and writes nothing",
        refused and rows == {"shared": (1, 1)},
        f"{refused} {rows}",
    )
    with tenant_context(1):
        await BcTenantItem.objects.bulk_create(
            [BcTenantItem(sku="shared", qty=3)],
            update_conflicts=True,
            unique_fields=["sku"],
            update_fields=["qty"],
        )
    check(
        "the owning tenant's upsert updates its row",
        (await BcTenantItem.objects.unscoped().get(sku="shared")).qty == 3,
    )
    scope = ""
    try:
        with tenant_context(1):
            await BcTenantItem.objects.bulk_create(
                [BcTenantItem(sku="shared")],
                update_conflicts=True,
                unique_fields=["sku"],
                update_fields=["tenant_id"],
            )
    except RowScopeWriteRefused as exc:
        scope = str(exc)
    check("tenant_id cannot be an update field", "tenant_id" in scope, scope)


async def test_batches_are_atomic() -> None:
    print("\n── batch_size ──")
    before = await BcItem.objects.count()
    rows = [BcItem(sku=f"batch-{i}") for i in range(5)] + [BcItem(sku="a")]
    failed = False
    try:
        await BcItem.objects.bulk_create(rows, batch_size=2)
    except IntegrityError:
        failed = True
    check(
        "a unique violation in the last batch leaves none of the earlier batches",
        failed and await BcItem.objects.count() == before,
        f"{failed} {await BcItem.objects.count()} vs {before}",
    )
    ok = [BcItem(sku=f"ok-{i}") for i in range(5)]
    await BcItem.objects.bulk_create(ok, batch_size=2)
    check(
        "batch_size=2 writes all five rows and marks them",
        await BcItem.objects.filter(sku__startswith="ok-").count() == 5
        and all(r.is_persisted and r.id for r in ok),
    )


async def test_refusals() -> None:
    print("\n── refused option shapes ──")
    both = await refused_value(
        BcItem.objects.bulk_create(
            [BcItem(sku="z")], ignore_conflicts=True, update_conflicts=True
        )
    )
    check("both conflict answers at once", "pass one" in both, both)
    no_target = await refused_value(
        BcItem.objects.bulk_create(
            [BcItem(sku="z")], update_conflicts=True, update_fields=["qty"]
        )
    )
    check("update_conflicts without unique_fields", "unique_fields" in no_target)
    no_fields = await refused_value(
        BcItem.objects.bulk_create(
            [BcItem(sku="z")], update_conflicts=True, unique_fields=["sku"]
        )
    )
    check("update_conflicts without update_fields", "update_fields" in no_fields)
    stray = await refused_value(
        BcItem.objects.bulk_create([BcItem(sku="z")], update_fields=["qty"])
    )
    check("update_fields without update_conflicts", "update_conflicts" in stray)
    unknown = await refused_value(
        BcItem.objects.bulk_create(
            [BcItem(sku="z")], ignore_conflicts=True, unique_fields=["nope; DROP"]
        )
    )
    check("an unknown column is refused by name", "nope; DROP" in unknown, unknown)
    key = await refused_value(
        BcItem.objects.bulk_create(
            [BcItem(sku="z")],
            update_conflicts=True,
            unique_fields=["sku"],
            update_fields=["id"],
        )
    )
    check("the key is not an update field", "key" in key, key)
    size = await refused_value(
        BcItem.objects.bulk_create([BcItem(sku="z")], batch_size=0)
    )
    check("batch_size must be positive", "batch_size" in size, size)
    versioned = await refused_value(
        BcVer.objects.bulk_create([BcVer(sku="v")], ignore_conflicts=True)
    )
    check("a versioned model refuses the conflict options", "versioned" in versioned)
    check(
        "none of the refused calls wrote a row",
        not await BcItem.objects.filter(sku="z").exists(),
    )


async def run_all(db: Database) -> None:
    for model in (BcItem, BcTenantItem, BcVer):
        await create_table_for_model(model, db=db, drop=True)
    await test_ignore_conflicts()
    await test_update_conflicts()
    await test_tenant_upsert()
    await test_batches_are_atomic()
    await test_refusals()


def main() -> bool:
    db = Database(DB_URL, max_size=3)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:

        async def teardown() -> None:
            for table in ("bc_items", "bc_tenant_items", "bc_ver"):
                await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            await db.disconnect()

        asyncio.run(teardown())
    return finish()


if __name__ == "__main__":
    run_main(main)
