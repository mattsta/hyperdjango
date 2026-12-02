"""Tenant ownership is enforced by the ORM on every writer, not by a signal.

What was wrong
--------------
A ``TenantMixin`` row's tenant was decided by one ``pre_save`` receiver. That
receiver forced ``tenant_id`` onto the active tenant inside a context and let
any explicit ``tenant_id`` through outside one. Every writer that does not
fire ``pre_save``, and every write whose WHERE is a primary key alone, went
around it:

  * ``bulk_create`` fired no signal, so a batch inside tenant A's request
    could carry ``tenant_id=B`` rows straight into B;
  * an instance ``save()``/``delete()`` matched ``WHERE id = $1`` — an object
    read through ``unscoped()`` from tenant B could be changed or deleted
    from tenant A's context, and the receiver's forcing of ``tenant_id`` onto
    A MOVED the row into A on the way;
  * ``update(tenant_id=B)`` and ``bulk_update(fields=["tenant_id"])`` re-homed
    rows; a soft delete and a versioned save wrote by key alone too;
  * with no context, any code could write a row into any tenant it named.

Why it mattered
---------------
The tenant is the boundary between customers. One writer that skips it is a
cross-tenant write.

What this proves
----------------
  * ``bulk_create`` stamps the active tenant; a row naming another tenant is
    refused by name and nothing of the batch is written; with no context a
    batch is refused unless it goes through ``unscoped()``, which must name a
    tenant for every row;
  * an instance ``save()``, ``delete()``, soft delete, versioned save and a
    no-op save of another tenant's row are refused inside a context and the
    row is unchanged;
  * ``tenant_id`` is not updatable: a save that changes it, ``update()`` and
    ``bulk_update()`` naming it and a ``transition()`` setting it are refused;
    the row stays where it was;
  * set-based ``update``/``delete``/``transition`` inside a context touch only
    that tenant's rows;
  * the operator path works: ``unscoped().create``/``get_or_create``/
    ``bulk_create`` name their tenants with no context, and a row read through
    ``unscoped()`` is saved and deleted in its own tenant;
  * the predicate is part of the compiled templates (UPDATE and DELETE carry
    ``tenant_id`` in the WHERE, never in the SET) and every tenant shares one
    compiled SELECT template.

Run: uv run hyper-test tenant_compiler
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model, update_template
from hyperdjango.query import RowScopeWriteRefused
from hyperdjango.tenancy import TenantMixin, TenantWriteRefused, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

A = 1
B = 2


class TcNote(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tc_notes"
        # A note's body is unique within its tenant: get_or_create looks
        # notes up by it, and the scope column completes the key.
        unique_together = [("tenant_id", "body")]

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")
    n: int = Field(default=0)


class TcSoft(TenantMixin, SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "tc_soft"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


class TcVer(TenantMixin, VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "tc_ver"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


async def refused(coro) -> bool:
    """True when awaiting ``coro`` raised the tenant write refusal."""
    try:
        await coro
    except RowScopeWriteRefused:
        return True
    return False


async def tenant_counts() -> dict[int, int]:
    counts: dict[int, int] = {}
    for note in await TcNote.objects.unscoped().all():
        counts[note.tenant_id] = counts.get(note.tenant_id, 0) + 1
    return counts


async def reset() -> None:
    await TcNote.objects.unscoped().delete()


async def seed_one(tenant: int, body: str) -> TcNote:
    with tenant_context(tenant):
        return await TcNote.objects.create(body=body)


async def test_bulk_create() -> None:
    print("\n── bulk_create ──")
    await reset()
    with tenant_context(A):
        made = await TcNote.objects.bulk_create(
            [TcNote(body="a1"), TcNote(body="a2", tenant_id=A)]
        )
    check(
        "a batch inside tenant A is stamped with A",
        [n.tenant_id for n in made] == [A, A] and await tenant_counts() == {A: 2},
        f"{[n.tenant_id for n in made]} {await tenant_counts()}",
    )
    before = await tenant_counts()
    with tenant_context(A):
        forged = await refused(
            TcNote.objects.bulk_create(
                [TcNote(body="ok"), TcNote(body="x", tenant_id=B)]
            )
        )
    check(
        "a row naming tenant B inside A's context is refused, and none of the "
        "batch is written",
        forged and await tenant_counts() == before,
        f"{forged} {await tenant_counts()}",
    )
    no_context = await refused(
        TcNote.objects.bulk_create([TcNote(body="x", tenant_id=B)])
    )
    check(
        "with no context a batch naming a tenant is refused",
        no_context and await tenant_counts() == before,
    )
    await TcNote.objects.unscoped().bulk_create(
        [TcNote(body="ob", tenant_id=B), TcNote(body="oa", tenant_id=A)]
    )
    check(
        "unscoped().bulk_create writes each row into the tenant it names",
        await tenant_counts() == {A: 3, B: 1},
        f"{await tenant_counts()}",
    )
    unnamed = await refused(TcNote.objects.unscoped().bulk_create([TcNote(body="?")]))
    check("an unscoped batch row naming no tenant is refused", unnamed)


async def test_create_paths() -> None:
    print("\n── create / save inserts ──")
    await reset()
    no_context = await refused(TcNote(body="x", tenant_id=A).save())
    check("save() of a new row with no context is refused", no_context)
    check("and nothing was written", await tenant_counts() == {})
    with tenant_context(A):
        forged = await refused(TcNote(body="x", tenant_id=B).save())
    check("save() naming tenant B inside A's context is refused", forged)
    check("and nothing was written", await tenant_counts() == {})
    made = await TcNote.objects.unscoped().create(body="op", tenant_id=B)
    got, created = await TcNote.objects.unscoped().get_or_create(
        body="op2", defaults={"tenant_id": A}
    )
    check(
        "unscoped().create / get_or_create write into the tenant they name",
        made.tenant_id == B and created and got.tenant_id == A,
        f"{made.tenant_id} {created} {got.tenant_id}",
    )
    check("rows landed", await tenant_counts() == {A: 1, B: 1})


async def test_instance_writes_across_tenants() -> None:
    print("\n── instance writes of another tenant's row ──")
    await reset()
    theirs = await seed_one(B, "theirs")
    other = await TcNote.objects.unscoped().get(id=theirs.id)
    with tenant_context(A):
        other.body = "hijacked"
        saved = await refused(other.save())
        deleted = await refused(other.delete())
        noop = await refused(TcNote.objects.unscoped().get(id=theirs.id))
    stored = await TcNote.objects.unscoped().get(id=theirs.id)
    check(
        "A cannot save B's row read through unscoped()",
        saved and stored.body == "theirs" and stored.tenant_id == B,
        f"{saved} {stored.body} {stored.tenant_id}",
    )
    check("A cannot delete B's row", deleted and await tenant_counts() == {B: 1})
    check("reading it unscoped is still allowed (a read, not a write)", not noop)

    unchanged = await TcNote.objects.unscoped().get(id=theirs.id)
    with tenant_context(A):
        nothing_changed = await refused(unchanged.save())
    check("even a save that changes nothing is refused for B's row", nothing_changed)


async def test_tenant_id_immutable() -> None:
    print("\n── tenant_id is not updatable ──")
    await reset()
    mine = await seed_one(A, "mine")
    await seed_one(B, "theirs")
    with tenant_context(A):
        mine.tenant_id = B
        moved = await refused(mine.save())
        update = await refused(TcNote.objects.filter(id=mine.id).update(tenant_id=B))
        loaded = await TcNote.objects.get(id=mine.id)
        loaded.tenant_id = B
        bulk = await refused(TcNote.objects.bulk_update([loaded], ["tenant_id"]))
        trans = await refused(
            TcNote.objects.filter(id=mine.id).transition(
                expect={"body": "mine"}, set={"tenant_id": B}
            )
        )
    stored = await TcNote.objects.unscoped().get(id=mine.id)
    check(
        "save / update / bulk_update / transition naming tenant_id are refused",
        moved and update and bulk and trans,
        f"{moved} {update} {bulk} {trans}",
    )
    check("the row is still tenant A's", stored.tenant_id == A, f"{stored.tenant_id}")

    op = await TcNote.objects.unscoped().get(id=mine.id)
    op.tenant_id = B
    no_context = await refused(op.save())
    check("with no context a save that changes tenant_id is refused too", no_context)


async def test_set_based_writes_stay_in_tenant() -> None:
    print("\n── set-based writes inside a context ──")
    await reset()
    a = await seed_one(A, "same")
    b = await seed_one(B, "same")
    with tenant_context(A):
        n = await TcNote.objects.filter(body="same").update(n=5)
        t = await TcNote.objects.filter(id=b.id).transition(
            expect={"body": "same"}, set={"n": 9}
        )
    rows = {r.id: r.n for r in await TcNote.objects.unscoped().all()}
    check(
        "update() inside A changes A's row only",
        n == 1 and rows == {a.id: 5, b.id: 0},
        f"{n} {rows}",
    )
    check("transition() of B's row inside A finds no row", t is None)
    with tenant_context(A):
        gone = await TcNote.objects.filter(body="same").delete()
    check(
        "delete() inside A removes A's row only",
        gone == 1 and await tenant_counts() == {B: 1},
        f"{gone} {await tenant_counts()}",
    )


async def test_operator_instance_path() -> None:
    print("\n── operator: rows read through unscoped(), no context ──")
    await reset()
    theirs = await seed_one(B, "b")
    row = await TcNote.objects.unscoped().get(id=theirs.id)
    row.body = "edited"
    await row.save()
    stored = await TcNote.objects.unscoped().get(id=theirs.id)
    check(
        "a row read through unscoped() is saved in its own tenant",
        stored.body == "edited" and stored.tenant_id == B,
        f"{stored.body} {stored.tenant_id}",
    )
    gone = await row.delete()
    check("and deleted from it", gone == 1 and await tenant_counts() == {})


async def test_mixins() -> None:
    print("\n── soft delete and versioned saves ──")
    with tenant_context(B):
        soft = await TcSoft.objects.create(body="s")
        ver = TcVer(body="v1")
        await ver.save()
    soft_other = await TcSoft.objects.unscoped().get(id=soft.id)
    ver_other = await TcVer.objects.unscoped().get(id=ver.id)
    with tenant_context(A):
        soft_refused = await refused(soft_other.delete())
        ver_other.body = "v2"
        ver_refused = await refused(ver_other.save())
    soft_row = await TcSoft.objects.unscoped().with_deleted().get(id=soft.id)
    versions = (
        await TcVer.objects.unscoped().with_versions().filter(entity_id=ver.id).count()
    )
    check(
        "A cannot soft-delete B's row",
        soft_refused and soft_row.is_deleted is False,
        f"{soft_refused} {soft_row.is_deleted}",
    )
    check(
        "A cannot write a new version of B's entity",
        ver_refused and versions == 1,
        f"{ver_refused} {versions}",
    )
    with tenant_context(B):
        mine = await TcVer.objects.get(id=ver.id)
        mine.body = "v2"
        await mine.save()
    versions = (
        await TcVer.objects.unscoped().with_versions().filter(entity_id=ver.id).count()
    )
    check("B writes its own new version", versions == 2, f"{versions}")


def test_compiled_templates() -> None:
    print("\n── the predicate is compiled into the templates ──")
    meta = TcNote._meta
    cols, sql = update_template(meta, ("tenant_id", "body", "n"))
    set_part, where_part = sql.split(" WHERE ", 1)
    check(
        "an instance UPDATE never SETs tenant_id and matches it in the WHERE",
        "tenant_id" not in set_part
        and where_part == '"id" = $3 AND "tenant_id" = $4'
        and cols == ("body", "n"),
        sql,
    )
    check(
        "the row WHERE of a scoped model names the key and the tenant",
        meta.row_where_clause(1) == '"id" = $1 AND "tenant_id" = $2',
        meta.row_where_clause(1),
    )
    with tenant_context(A):
        qa = TcNote.objects.filter(body="x")
        ka = qa._fast_cache_key(meta)
        pa = qa._collect_where_params()
    with tenant_context(B):
        qb = TcNote.objects.filter(body="x")
        kb = qb._fast_cache_key(meta)
        pb = qb._collect_where_params()
    check(
        "two tenants share one compiled SELECT template, the tenant bound",
        ka == kb and pa == ["x", A] and pb == ["x", B],
        f"{ka} {kb} {pa} {pb}",
    )
    refused_kind = False
    try:
        with tenant_context(A):
            TcNote(body="x", tenant_id=B)._scope_insert(False)
    except TenantWriteRefused:
        refused_kind = True
    check("the refusal is TenantWriteRefused (a PermissionError)", refused_kind)


async def run_all(db: Database) -> None:
    for model in (TcNote, TcSoft, TcVer):
        await create_table_for_model(model, db=db, drop=True)
    await test_bulk_create()
    await test_create_paths()
    await test_instance_writes_across_tenants()
    await test_tenant_id_immutable()
    await test_set_based_writes_stay_in_tenant()
    await test_operator_instance_path()
    await test_mixins()


def main() -> bool:
    test_compiled_templates()
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:

        async def teardown() -> None:
            for table in ("tc_notes", "tc_soft", "tc_ver"):
                await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            await db.disconnect()

        asyncio.run(teardown())
    return finish()


if __name__ == "__main__":
    run_main(main)
