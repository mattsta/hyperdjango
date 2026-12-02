#!/usr/bin/env python3
# hyper-test: db_isolated
"""A single-table child keeps every queryset mixin its parent composed.

Run: uv run hyper-test sti_queryset_mixins

What was wrong
--------------
A concrete model collects the queryset class of every mixin it lists —
soft-delete, versioned, tenant, or one an application wrote — and composes them
into the manager it gets, so ``Doc.objects`` compiles ``"is_deleted" = FALSE``
or ``"tenant_id" = $1`` into everything it runs. A single-table child of that
model got a queryset class built from the discriminator layer ALONE. Its SQL
carried ``"type" = $1`` and nothing its parent had: soft-deleted rows came back
through the child, superseded versions came back, and a child of a
tenant-scoped model read every tenant's rows — with no tenant active, where
the parent fails closed to zero rows, the child answered with all of them. The
escape hatches did not exist on the child either (``with_deleted()``,
``unscoped()`` raised ``AttributeError``), so the child was not merely
unfiltered, it was a different kind of queryset.

The contract now: an STI child is filtered by everything its parent is filtered
by, AND by its own discriminator. An STI child of a tenant-scoped parent is
tenant-scoped — same column, same fail-closed rule, same ``unscoped()``.

What this proves
----------------
For SoftDelete, Tenant, Versioned, Ownership (which composes no queryset and
must stay out of the way) and an application mixin with its own queryset class,
each through ``to_sql()`` AND through rows read back from PostgreSQL:

* the child's default queryset carries the parent's filter and exactly one
  discriminator;
* the escape hatches behave on the child as on the parent;
* ``count``/``exists``/``update``/``delete`` honour the mixin (a soft-deleted
  row is neither counted, updated nor hard-deleted through the child);
* two mixins listed in both orders compose the same filters, and the cached
  bind parameters (the compiled-SQL cache HIT path, which never builds the
  tree) come out in the same order the tree binds them;
* a three-level chain carries the root's mixins and ONE discriminator — its
  own — rather than its parent's and its own ANDed into zero rows;
* compiled-SQL cache keys differ parent vs child and child vs child;
* 24 threads querying two children at once each get their own child's rows.

Composing the filters exposed a second way a child lost its rows: the row
itself carried the wrong type. ``Model.save`` stamps the discriminator, but
the versioned mixin's save and ``bulk_create`` never pass through it, so a
versioned child's rows and a bulk-created child's rows held the column
default (the parent's type) and the child's own queryset could not see them.
Two checks read the stored discriminator back from PostgreSQL for exactly
those two writers.

Reverting the composition in ``ModelMeta.__new__`` fails the shape, filter,
escape hatch, count/update/delete, three-level, both-orders and thread checks
by name (66 checks); reverting the stamp in ``Model._prepare_insert_values``
fails the two stamp checks and the two versioned read checks.

One more: the discriminator clause was written bare (``"type" = $1``) even
when ``select_related`` aliases the base table, so a joined table with its
own ``type`` column made the statement ambiguous and PostgreSQL refused it.
The JOIN checks compile and run such a read; reverting the qualification
fails both.

Measured peak RSS: 113 MB (run JSON ``peak_rss_mb``), mostly the interpreter
and the native extension; it builds a dozen model classes and a few dozen rows.
"""

import asyncio
import threading

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.mixins import (
    OwnershipMixin,
    SoftDeleteMixin,
    TimestampMixin,
    VersionedMixin,
)
from hyperdjango.models import Field, Model, STIQuerySet, create_table_for_model
from hyperdjango.query import QuerySet
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.where import WhereNode

DB_URL = isolated_database_url()

#: Threads in the concurrent read check — the native server's worker count.
THREADS: int = 24
#: Queries each of those threads runs.
ROUNDS: int = 12


# ── An application mixin with its own queryset class ─────────────────────


class PublishedQuerySet(QuerySet):
    """Hides drafts unless asked — the shape an application would write."""

    def __init__(self, *args, include_drafts: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._include_drafts = include_drafts

    def _clone(self, **kwargs):
        qs = super()._clone(**kwargs)
        qs._include_drafts = self._include_drafts
        return qs

    def with_drafts(self):
        qs = self._clone()
        qs._include_drafts = True
        return qs

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        root = super()._build_where_tree(table_alias, join_aliases)
        if not self._include_drafts:
            root.children.append(WhereNode(template='"published" = TRUE'))
        return root

    def _mixin_cache_key(self):
        return ("pub", self._include_drafts) + super()._mixin_cache_key()


class PublishedMixin(Model):
    class Meta:
        abstract = True

    _queryset_class = PublishedQuerySet

    published: bool = Field(default=True)


# ── Models ────────────────────────────────────────────────────────────────


class SdDoc(SoftDeleteMixin, TimestampMixin):
    class Meta:
        table = "stimx_sd_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="sddoc")
    name: str = Field(default="")


class SdMemo(SdDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class SdNote(SdDoc):
    class Meta:
        sti = True
        sti_type = "note"


class SdUrgentMemo(SdMemo):
    """Three levels: root → memo → urgent memo, one table."""

    class Meta:
        sti = True
        sti_type = "urgent"


class TDoc(TenantMixin, TimestampMixin):
    class Meta:
        table = "stimx_t_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="tdoc")
    name: str = Field(default="")


class TMemo(TDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class TNote(TDoc):
    class Meta:
        sti = True
        sti_type = "note"


class VDoc(VersionedMixin, TimestampMixin):
    class Meta:
        table = "stimx_v_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="vdoc")
    name: str = Field(default="")


class VMemo(VDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class ODoc(OwnershipMixin, SoftDeleteMixin, TimestampMixin):
    class Meta:
        table = "stimx_o_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="odoc")
    name: str = Field(default="")


class OMemo(ODoc):
    class Meta:
        sti = True
        sti_type = "memo"


class PDoc(PublishedMixin, TimestampMixin):
    class Meta:
        table = "stimx_p_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="pdoc")
    name: str = Field(default="")


class PMemo(PDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class TsDoc(TenantMixin, SoftDeleteMixin, TimestampMixin):
    """Two queryset mixins, tenant listed first."""

    class Meta:
        table = "stimx_ts_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="tsdoc")
    name: str = Field(default="")


class TsMemo(TsDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class StDoc(SoftDeleteMixin, TenantMixin, TimestampMixin):
    """The same two mixins, soft-delete listed first."""

    class Meta:
        table = "stimx_st_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="stdoc")
    name: str = Field(default="")


class StMemo(StDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class JOwner(TimestampMixin):
    """A joined table that also has a column named ``type``."""

    class Meta:
        table = "stimx_j_owners"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="owner")


class JDoc(SoftDeleteMixin, TimestampMixin):
    class Meta:
        table = "stimx_j_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="jdoc")
    name: str = Field(default="")
    owner_id: int = Field(foreign_key="stimx_j_owners")


class JMemo(JDoc):
    class Meta:
        sti = True
        sti_type = "memo"


ALL_ROOTS: tuple[type[Model], ...] = (
    SdDoc,
    TDoc,
    VDoc,
    ODoc,
    PDoc,
    TsDoc,
    StDoc,
    JOwner,
    JDoc,
)


# ── Helpers ───────────────────────────────────────────────────────────────


def _names(rows: list[Model]) -> list[str]:
    return sorted(r.name for r in rows)


def _sql(qs: QuerySet, kind: str = "select") -> str:
    if kind == "update":
        return qs.to_sql(kind="update", update_values={"name": "x"}).sql
    return qs.to_sql(kind=kind).sql


def _sti_nodes(sql: str, column: str = "type") -> int:
    return sql.count(f'"{column}" = $')


def _call(label: str, fn):
    """Run a queryset factory, recording a missing escape hatch as a FAIL."""
    try:
        return fn()
    except AttributeError as exc:
        check(label, False, f"{type(exc).__name__}: {exc}")
        return None


# ── Checks ────────────────────────────────────────────────────────────────


def test_the_composed_class_shape() -> None:
    for child, mixin_qs in (
        (SdMemo, (SoftDeleteMixin._queryset_class,)),
        (SdUrgentMemo, (SoftDeleteMixin._queryset_class,)),
        (TMemo, (TenantMixin._queryset_class,)),
        (VMemo, (VersionedMixin._queryset_class,)),
        (OMemo, (SoftDeleteMixin._queryset_class,)),
        (PMemo, (PublishedQuerySet,)),
        (TsMemo, (TenantMixin._queryset_class, SoftDeleteMixin._queryset_class)),
        (StMemo, (SoftDeleteMixin._queryset_class, TenantMixin._queryset_class)),
    ):
        qs_cls = type(child.objects)
        mro = qs_cls.__mro__
        check(
            f"{child.__name__}'s queryset composes {[c.__name__ for c in mixin_qs]}",
            all(issubclass(qs_cls, c) for c in mixin_qs),
            f"mro={[c.__name__ for c in mro]}",
        )
        sti_layers = [
            c for c in mro if issubclass(c, STIQuerySet) and c is not STIQuerySet
        ]
        check(
            f"{child.__name__}'s queryset carries exactly one discriminator layer",
            len(sti_layers) == 1 and sti_layers[0] is qs_cls,
            f"layers={[c.__name__ for c in sti_layers]}",
        )
        if STIQuerySet in mro and all(c in mro for c in mixin_qs):
            check(
                f"{child.__name__}: every mixin precedes the discriminator layer",
                all(mro.index(c) < mro.index(STIQuerySet) for c in mixin_qs),
                "the discriminator names QuerySet as its base, so a mixin "
                "after it is never reached",
            )


def test_the_filters_reach_the_child_sql() -> None:
    cases = (
        (SdMemo, '"is_deleted" = FALSE'),
        (SdUrgentMemo, '"is_deleted" = FALSE'),
        (VMemo, '"is_current" = TRUE'),
        (OMemo, '"is_deleted" = FALSE'),
        (PMemo, '"published" = TRUE'),
    )
    for child, clause in cases:
        for kind in ("select", "count", "update", "delete"):
            if kind == "count":
                sql, _ = child.objects._build_count()
            else:
                sql = _sql(child.objects, kind)
            check(
                f"{child.__name__} {kind} carries {clause}",
                clause in sql,
                sql,
            )
            check(
                f"{child.__name__} {kind} carries one discriminator",
                _sti_nodes(sql) == 1,
                sql,
            )
    with tenant_context(1):
        for child in (TMemo, TsMemo, StMemo):
            compiled = child.objects.to_sql()
            check(
                f"{child.__name__} select is tenant-scoped inside a tenant context",
                '"tenant_id" = $' in compiled.sql and 1 in compiled.params,
                str(compiled),
            )
    # Outside any tenant context the tenant filter fails closed, parent and child alike.
    for child in (TMemo, TsMemo, StMemo):
        sql = _sql(child.objects)
        check(
            f"{child.__name__} with no tenant active fails closed like its parent",
            "1 = 0" in sql,
            sql,
        )


def test_both_listing_orders_bind_in_tree_order() -> None:
    """Cache MISS binds from the tree; cache HIT from the hooks — same order."""
    with tenant_context(7):
        for child in (TsMemo, StMemo):
            qs = child.objects.filter(name="n")
            compiled = qs.to_sql()
            hit_params = qs._collect_where_params()
            check(
                f"{child.__name__}: cached-path params equal compiled params",
                list(compiled.params) == list(hit_params),
                f"compiled={compiled.params} hit={hit_params}",
            )
            check(
                f"{child.__name__}: tenant, soft-delete and discriminator all present",
                '"tenant_id" = $' in compiled.sql
                and '"is_deleted" = FALSE' in compiled.sql
                and _sti_nodes(compiled.sql) == 1,
                compiled.sql,
            )


def test_cache_keys_are_distinct() -> None:
    parent_key = SdDoc.objects._fast_cache_key(SdDoc._meta)
    memo_key = SdMemo.objects._fast_cache_key(SdMemo._meta)
    note_key = SdNote.objects._fast_cache_key(SdNote._meta)
    urgent_key = SdUrgentMemo.objects._fast_cache_key(SdUrgentMemo._meta)
    check("cache key: parent differs from child", parent_key != memo_key)
    check("cache key: child differs from sibling", memo_key != note_key)
    check("cache key: child differs from grandchild", memo_key != urgent_key)
    deleted_key = (
        _call(
            "SdMemo has with_deleted()",
            lambda: SdMemo.objects.with_deleted()._fast_cache_key(SdMemo._meta),
        )
        or memo_key
    )
    check(
        "cache key: child with_deleted() differs from child default",
        deleted_key != memo_key,
    )


async def test_soft_delete_rows() -> None:
    for name, model, deleted in (
        ("doc", SdDoc, False),
        ("memo-live", SdMemo, False),
        ("memo-gone", SdMemo, True),
        ("note-live", SdNote, False),
        ("note-gone", SdNote, True),
        ("urgent-live", SdUrgentMemo, False),
        ("urgent-gone", SdUrgentMemo, True),
    ):
        await model(name=name, is_deleted=deleted).save()

    check(
        "parent hides soft-deleted rows",
        _names(await SdDoc.objects.all())
        == ["doc", "memo-live", "note-live", "urgent-live"],
        f"{_names(await SdDoc.objects.all())}",
    )
    got = _names(await SdMemo.objects.all())
    check("child hides soft-deleted rows", got == ["memo-live"], f"{got}")
    got = _names(await SdUrgentMemo.objects.all())
    check("grandchild hides soft-deleted rows", got == ["urgent-live"], f"{got}")
    check("child count honours soft-delete", await SdMemo.objects.count() == 1)
    check(
        "child exists() honours soft-delete",
        not await SdMemo.objects.filter(name="memo-gone").exists(),
    )

    qs = _call("SdMemo has with_deleted()", lambda: SdMemo.objects.with_deleted())
    if qs is not None:
        got = _names(await qs.all())
        check(
            "child with_deleted() includes its own deleted rows only",
            got == ["memo-gone", "memo-live"],
            f"{got}",
        )
    qs = _call("SdMemo has only_deleted()", lambda: SdMemo.objects.only_deleted())
    if qs is not None:
        got = _names(await qs.all())
        check("child only_deleted()", got == ["memo-gone"], f"{got}")
    qs = _call(
        "with_deleted() survives a chain on the child",
        lambda: SdMemo.objects.with_deleted().filter(name="memo-gone").order_by("id"),
    )
    if qs is not None:
        check(
            "with_deleted() survives _clone on the composed class",
            _names(await qs.all()) == ["memo-gone"],
        )

    updated = await SdMemo.objects.update(name="memo-renamed")
    check("child update touches only live rows of its type", updated == 1, f"{updated}")
    raw = await SdDoc.objects.with_deleted().filter(name="memo-gone").count()
    check("child update left the soft-deleted row alone", raw == 1, f"{raw}")

    removed = await SdNote.objects.delete()
    check("child delete removes only live rows of its type", removed == 1, f"{removed}")
    raw = await SdDoc.objects.with_deleted().filter(name="note-gone").count()
    check("child delete left the soft-deleted row in place", raw == 1, f"{raw}")


async def test_tenant_rows() -> None:
    for tenant in (1, 2):
        with tenant_context(tenant):
            for model, label in ((TDoc, "doc"), (TMemo, "memo"), (TNote, "note")):
                await model(name=f"{label}-{tenant}").save()

    with tenant_context(1):
        got = _names(await TDoc.objects.all())
        check(
            "parent reads its tenant only",
            got == ["doc-1", "memo-1", "note-1"],
            f"{got}",
        )
        got = _names(await TMemo.objects.all())
        check("child reads its tenant only", got == ["memo-1"], f"{got}")
        check("child count is tenant-scoped", await TMemo.objects.count() == 1)
        check(
            "child exists() is tenant-scoped",
            not await TMemo.objects.filter(name="memo-2").exists(),
        )
        qs = _call("TMemo has unscoped()", lambda: TMemo.objects.unscoped())
        if qs is not None:
            got = _names(await qs.all())
            check(
                "child unscoped() reads every tenant, its type only",
                got == ["memo-1", "memo-2"],
                f"{got}",
            )
        updated = await TMemo.objects.update(name="memo-1b")
        check("child update is tenant-scoped", updated == 1, f"{updated}")

    got = _names(await TMemo.objects.all())
    check(
        "child with no tenant active reads nothing (fail closed)", got == [], f"{got}"
    )
    with tenant_context(2):
        removed = await TNote.objects.delete()
        check("child delete is tenant-scoped", removed == 1, f"{removed}")
    with tenant_context(1):
        got = _names(await TNote.objects.all())
        check(
            "other tenant's rows survived the child delete", got == ["note-1"], f"{got}"
        )


async def test_versioned_rows() -> None:
    for name, model in (("doc", VDoc), ("memo-a", VMemo), ("memo-b", VMemo)):
        await model(name=name).save()
    stored = await VDoc.objects.with_versions().filter(name="memo-a").all()
    check(
        "a versioned child's save stamps its discriminator",
        [r.type for r in stored] == ["memo"],
        f"{[r.type for r in stored]}",
    )
    # A change through the root's queryset supersedes memo-b: its current
    # version takes the new name and the one it replaced is kept as history.
    await VDoc.objects.filter(name="memo-b").update(name="memo-c")
    got = _names(await VMemo.objects.all())
    check("child hides superseded versions", got == ["memo-a", "memo-c"], f"{got}")
    qs = _call("VMemo has with_versions()", lambda: VMemo.objects.with_versions())
    if qs is not None:
        got = _names(await qs.all())
        check("child with_versions()", got == ["memo-a", "memo-b", "memo-c"], f"{got}")


async def test_ownership_rows() -> None:
    live = OMemo(name="memo-live")
    await live.save_as(41)
    gone = OMemo(name="memo-gone", is_deleted=True)
    await gone.save_as(41)
    await ODoc(name="doc").save_as(41)
    got = await OMemo.objects.all()
    check(
        "ownership child hides soft-deleted rows",
        _names(got) == ["memo-live"],
        f"{_names(got)}",
    )
    check(
        "ownership columns survive on the child",
        len(got) == 1 and got[0].created_by == 41,
        f"{[(r.name, r.created_by) for r in got]}",
    )


async def test_application_mixin_rows() -> None:
    for name, model, published in (
        ("doc", PDoc, True),
        ("memo-pub", PMemo, True),
        ("memo-draft", PMemo, False),
    ):
        await model(name=name, published=published).save()
    got = _names(await PMemo.objects.all())
    check("application mixin filters the child", got == ["memo-pub"], f"{got}")
    qs = _call("PMemo has with_drafts()", lambda: PMemo.objects.with_drafts())
    if qs is not None:
        got = _names(await qs.all())
        check(
            "application escape hatch on the child",
            got == ["memo-draft", "memo-pub"],
            f"{got}",
        )
    await PMemo.objects.bulk_create([PMemo(name="memo-bulk")])
    stored = await PDoc.objects.filter(name="memo-bulk").all()
    check(
        "a child's bulk_create stamps its discriminator",
        [r.type for r in stored] == ["memo"],
        f"{[r.type for r in stored]}",
    )


async def test_two_mixins_rows() -> None:
    for root, child in ((TsDoc, TsMemo), (StDoc, StMemo)):
        for tenant in (1, 2):
            with tenant_context(tenant):
                await child(name=f"live-{tenant}").save()
                await child(name=f"gone-{tenant}", is_deleted=True).save()
                await root(name=f"root-{tenant}").save()
        with tenant_context(2):
            first = _names(await child.objects.filter(name="live-2").all())
            again = _names(await child.objects.filter(name="live-2").all())
            check(
                f"{child.__name__}: tenant + soft-delete + type, cold and cached",
                first == again == ["live-2"],
                f"cold={first} cached={again}",
            )
            got = _names(await child.objects.all())
            check(f"{child.__name__}: default read", got == ["live-2"], f"{got}")


async def test_a_join_names_the_discriminator_table() -> None:
    """``select_related`` aliases the base table; the discriminator must too."""
    sql = JMemo.objects.select_related("owner_id").to_sql().sql
    check(
        "a JOIN qualifies the discriminator with the base table",
        '"stimx_j_docs"."type" = $' in sql,
        sql,
    )
    owner = JOwner()
    await owner.save()
    await JMemo(name="memo", owner_id=owner.id).save()
    await JDoc(name="doc", owner_id=owner.id).save()
    try:
        got = _names(await JMemo.objects.select_related("owner_id").all())
    except DatabaseError as exc:
        got = [f"DatabaseError: {exc}"]
    check(
        "a child read with select_related runs and finds its rows",
        got == ["memo"],
        f"{got}",
    )


def test_threads_get_their_own_rows(db: Database) -> None:
    """Two children read at once from 24 threads, each under its own tenant."""
    expected: dict[tuple[str, int], list[str]] = {
        ("TMemo", 1): ["memo-1b"],
        ("TNote", 1): ["note-1"],
        ("TMemo", 2): ["memo-2"],
        ("TNote", 2): [],
    }
    wrong: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        model = TMemo if index % 2 == 0 else TNote
        tenant = 1 + (index // 2) % 2
        want = expected[(model.__name__, tenant)]

        async def run() -> None:
            with tenant_context(tenant):
                for _ in range(ROUNDS):
                    got = _names(await model.objects.all())
                    if got != want:
                        with lock:
                            wrong.append(f"{model.__name__}@{tenant}: {got} != {want}")
                        return

        barrier.wait()
        asyncio.run(run())

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"{THREADS} threads over two children each read their own rows",
        not wrong,
        "; ".join(wrong[:4]),
    )


async def run_db_checks() -> Database:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    for root in ALL_ROOTS:
        await create_table_for_model(root, db=db, drop=True)
    await test_soft_delete_rows()
    await test_tenant_rows()
    await test_versioned_rows()
    await test_ownership_rows()
    await test_application_mixin_rows()
    await test_two_mixins_rows()
    await test_a_join_names_the_discriminator_table()
    return db


async def drop_tables(db: Database) -> None:
    for root in ALL_ROOTS:
        await db.execute(f'DROP TABLE IF EXISTS "{root._meta.table}" CASCADE')


def main() -> bool:
    test_the_composed_class_shape()
    test_the_filters_reach_the_child_sql()
    test_both_listing_orders_bind_in_tree_order()
    test_cache_keys_are_distinct()
    db = asyncio.run(run_db_checks())
    test_threads_get_their_own_rows(db)
    asyncio.run(drop_tables(db))
    return finish()


if __name__ == "__main__":
    run_main(main)
