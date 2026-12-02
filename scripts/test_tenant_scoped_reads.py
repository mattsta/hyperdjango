"""A read of one tenant row by its key is scoped to the row's tenant.

What was wrong
--------------
``Model.refresh_from_db`` read ``SELECT ... WHERE <pk> = $1`` and
``VersionedMixin.get_history`` read ``WHERE entity_id = $1``: the key alone,
with no tenant predicate, while every queryset read and every instance write
of a ``TenantMixin`` row matches ``tenant_id`` too. So from tenant A's context
an object that named tenant B's row — carried across through ``unscoped()``,
or simply built with B's id — reloaded B's row into A's hands, and a history
read returned B's versions.

Why it mattered
---------------
The tenant is the boundary between customers; a read by key that ignores it
is a cross-tenant read reached with nothing more than an id.

What this proves
----------------
  * refreshing another tenant's row from a tenant context is refused by name
    (``TenantReadRefused``) and the instance is left as it was;
  * an instance built in A's context with B's key reloads nothing of B's row;
  * the row's own tenant context, and no context at all, refresh it — and the
    refresh matches the tenant the row was READ in, so a locally reassigned
    ``tenant_id`` is put back rather than used;
  * a versioned entity's history is refused from another tenant's context,
    is empty for an instance built in A with B's entity key, and is complete
    in its own tenant.

Run: uv run hyper-test tenant_scoped_reads
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.tenancy import TenantMixin, TenantReadRefused, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

A = 1
B = 2


class TsrNote(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tsr_notes"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


class TsrVer(TenantMixin, VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "tsr_ver"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


async def test_refresh(db: Database) -> None:
    await TsrNote.objects.unscoped().create(tenant_id=A, body="a")
    b_row = await TsrNote.objects.unscoped().create(tenant_id=B, body="b-old")
    carried = await TsrNote.objects.unscoped().filter(id=b_row.id).first()
    await db.execute("UPDATE tsr_notes SET body = 'b-new' WHERE id = $1", b_row.id)

    try:
        with tenant_context(A):
            await carried.refresh_from_db()
        refused = False
    except TenantReadRefused:
        refused = True
    check("refreshing B's row from A's context is refused", refused)
    check(
        "and the carried instance holds nothing new of B's row",
        carried.body == "b-old",
        carried.body,
    )

    with tenant_context(A):
        forged = TsrNote(id=b_row.id, tenant_id=A, body="forged")
        await forged.refresh_from_db()
    check(
        "an instance built in A with B's key reloads nothing of B's row",
        forged.body == "forged" and forged.tenant_id == A,
        (forged.body, forged.tenant_id),
    )

    with tenant_context(B):
        await carried.refresh_from_db()
    check("the row's own tenant refreshes it", carried.body == "b-new", carried.body)

    other = await TsrNote.objects.unscoped().filter(id=b_row.id).first()
    other.tenant_id = A
    await other.refresh_from_db()
    check(
        "with no context the refresh reads the row's own tenant and puts a "
        "reassigned tenant_id back",
        other.tenant_id == B and other.body == "b-new",
        (other.tenant_id, other.body),
    )


async def test_history() -> None:
    with tenant_context(B):
        entity = TsrVer(body="v1")
        await entity.save()
        entity.body = "v2"
        await entity.save()
        current = await TsrVer.objects.filter(id=entity.id).first()

    with tenant_context(B):
        history = await current.get_history()
    check(
        "the entity's history is complete in its own tenant",
        [row.body for row in history] == ["v1", "v2"],
        [row.body for row in history],
    )

    try:
        with tenant_context(A):
            await current.get_history()
        refused = False
    except TenantReadRefused:
        refused = True
    check("B's history is refused from A's context", refused)

    with tenant_context(A):
        forged = TsrVer(
            id=current.id, entity_id=current.entity_id, tenant_id=A, body="x"
        )
        leaked = await forged.get_history()
    check(
        "an instance built in A with B's entity key reads no history",
        leaked == [],
        [(row.tenant_id, row.body) for row in leaked],
    )


async def run_all(db: Database) -> None:
    for model in (TsrNote, TsrVer):
        await create_table_for_model(model, db=db, drop=True)
    await test_refresh(db)
    await test_history()


def main() -> bool:
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
