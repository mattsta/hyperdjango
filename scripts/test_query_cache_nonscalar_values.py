"""The compiled-SQL cache gives back what a fresh compile would, for every value
shape that is not a plain scalar.

A queryset's SQL is compiled once per structural shape and cached; every later
query of that shape takes the HIT path, which never builds the WHERE tree — it
re-collects the bind values straight from the filter list, in the order the
compile numbered them. That only works if the hit path knows every kind of
value a filter can hold, and it did not know ``Exists``.

``filter(Exists(...))`` stores an ``("__exists__", <Exists>)`` entry. The first
query compiled it properly (``_compile_exists_filter`` compiles the inner query
and splices ``OuterRef`` columns in). ``_build_select`` then refused to cache
it, so SELECT happened to stay correct — but ``_build_count``, ``_build_update``
and ``_build_delete`` did not refuse. The native WHERE hash saw the entry as one
scalar value, the COUNT template was stored, and on the next identical count the
hit path's ``_collect_where_params`` fell through to the generic lookup branch
and bound the ``Exists`` OBJECT as a single parameter in place of the inner
query's values: WrongNumberOfParameters on every repeat. An organization roster
count with a role filter is exactly that query, which is how it surfaced.

The same audit found the cache's other blind spot: ``with_cte`` clauses were
emitted by SELECT only, so a ``count()``/``update()``/``delete()``/
``aggregate()`` of a queryset whose ``where_raw`` names the CTE sent SQL that
references a relation that does not exist.

What this proves, for each shape (Exists with OuterRef and ``__in``, NotExists
through ``~`` and through ``exclude``, Exists beside a Q, nested Exists, a
tenant-scoped inner query, an inner query that is itself uncacheable, a
QuerySet ``__in``, F arithmetic, ``where_raw``, ``with_cte``, an ``__in``
list): the same queryset compiled twice gives identical SQL and parameters, the
second compile is served from the cache when the shape is cacheable, a third
queryset of the same shape with DIFFERENT values binds its own values, and all
three execute against PostgreSQL returning the rows the values select. A
Hypothesis property holds the general statement over random trees: the hit
path's (sql, params) for new values equals a fresh compile of them.

Separately: ``filter(fk_id__in=[...])`` treated the FK column as a hop into the
related model because ANY part followed the FK part, and joined the related
table for a comparison on this table's own column. Only a following part that
names something on the related model is a hop now; ``to_sql()`` shows the JOIN
gone for lookups on the FK column and still present for real traversals.

# hyper-test: db_isolated
"""

import asyncio
import re

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Count, Exists, F, OuterRef, Q
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import (
    _compiled_count_cache,
    _compiled_sql_cache,
    clear_compiled_cache,
)
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
    run_property,
)

DB_URL = isolated_database_url()


class QxUser(TimestampMixin, Model):
    class Meta:
        table = "qx_users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(max_length=50)


class QxMembership(TimestampMixin, Model):
    class Meta:
        table = "qx_memberships"

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(default=0)
    user_id: int = Field(foreign_key=QxUser)
    status: str = Field(max_length=20, default="active")


class QxUserGroup(TimestampMixin, Model):
    class Meta:
        table = "qx_user_groups"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=QxUser)
    group_id: int = Field(default=0)


class QxNote(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "qx_notes"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=QxUser)
    body: str = Field(max_length=50, default="")


# user id -> org, status; user id -> groups; (tenant, user id) notes
_MEMBERS = {
    1: (1, "active"),
    2: (1, "active"),
    3: (1, "invited"),
    4: (1, "active"),
    5: (2, "active"),
}
_GROUPS = [(1, 7), (2, 8), (3, 9), (5, 7), (4, 8)]
_NOTES = [(1, 1), (1, 3), (2, 2), (2, 4)]

_PARAM = re.compile(r"\$(\d+)")


def _holders(groups: list[int]) -> set[int]:
    return {u for u, g in _GROUPS if g in groups}


def _entries() -> int:
    return len(_compiled_sql_cache) + len(_compiled_count_cache)


def _max_marker(sql: str) -> int:
    return max((int(n) for n in _PARAM.findall(sql)), default=0)


async def _ids(qs) -> set[int]:
    return {row.user_id for row in await qs.all()}


async def _shape(
    name: str,
    make,
    value_a,
    value_b,
    expect,
    *,
    cacheable: bool = True,
) -> None:
    """Compile ``make(value_a)`` twice and ``make(value_b)`` once, execute all
    three, and hold each to a fresh compile and to the rows it must select."""
    clear_compiled_cache()
    first = make(value_a)
    sql1, params1 = first._build_select()
    after_first = _entries()
    second = make(value_a)
    key = second._fast_cache_key(second._model._meta)
    served = key in _compiled_sql_cache
    sql2, params2 = second._build_select()
    third = make(value_b)
    sql3, params3 = third._build_select()
    after_third = _entries()

    check(
        f"{name}: the second compile is the same SQL",
        sql1 == sql2,
        f"{sql1!r} vs {sql2!r}",
    )
    check(
        f"{name}: and the same parameters",
        params1 == params2,
        f"{params1!r} vs {params2!r}",
    )
    check(
        f"{name}: every parameter is a bind value, never an expression object",
        all(not isinstance(p, (Exists, Q, OuterRef)) for p in params1 + params3),
        repr(params3),
    )
    check(
        f"{name}: the parameter count matches the highest marker",
        len(params1) == _max_marker(sql1) and len(params3) == _max_marker(sql3),
        f"{len(params3)} params for ${_max_marker(sql3)}",
    )
    if cacheable:
        check(f"{name}: the second compile is served from the cache", served)
        check(
            f"{name}: and new values reuse the entry, not add one",
            after_first == after_third and after_first > 0,
            f"{after_first} -> {after_third}",
        )
    else:
        check(
            f"{name}: an uncacheable shape is never stored",
            key not in _compiled_sql_cache,
        )
    clear_compiled_cache()
    fresh_sql, fresh_params = make(value_b)._build_select()
    check(
        f"{name}: new values through the cache equal a fresh compile of them",
        (sql3, params3) == (fresh_sql, fresh_params),
        f"{(sql3, params3)!r} vs {(fresh_sql, fresh_params)!r}",
    )

    clear_compiled_cache()
    rows_a1 = await _ids(make(value_a))
    rows_a2 = await _ids(make(value_a))
    rows_b = await _ids(make(value_b))
    count_a1 = await make(value_a).count()
    count_a2 = await make(value_a).count()
    count_b = await make(value_b).count()
    exists_b = await make(value_b).exists()
    check(
        f"{name}: the first run selects the right rows",
        rows_a1 == expect(value_a),
        f"{rows_a1} vs {expect(value_a)}",
    )
    check(f"{name}: the repeat selects the same rows", rows_a2 == rows_a1, f"{rows_a2}")
    check(
        f"{name}: other values select their own rows",
        rows_b == expect(value_b),
        f"{rows_b} vs {expect(value_b)}",
    )
    check(
        f"{name}: count() agrees, first and repeated",
        count_a1 == count_a2 == len(expect(value_a))
        and count_b == len(expect(value_b)),
        f"{count_a1}/{count_a2}/{count_b}",
    )
    check(f"{name}: exists() agrees", exists_b == bool(expect(value_b)), str(exists_b))


def _members(status: str | None = "active"):
    qs = QxMembership.objects.filter(org_id=1)
    return qs.filter(status=status) if status is not None else qs


def _active_org1() -> set[int]:
    return {u for u, (org, st_) in _MEMBERS.items() if org == 1 and st_ == "active"}


async def test_value_shapes() -> None:
    print("\n── Exists / NotExists ──")
    await _shape(
        "Exists with OuterRef and an __in list",
        lambda groups: _members().filter(
            Exists(
                QxUserGroup.objects.filter(
                    user_id=OuterRef("user_id"), group_id__in=groups
                )
            )
        ),
        [7, 8],
        [9],
        lambda groups: _active_org1() & _holders(groups),
    )
    await _shape(
        "NotExists through ~Exists",
        lambda groups: _members().filter(
            ~Exists(
                QxUserGroup.objects.filter(
                    user_id=OuterRef("user_id"), group_id__in=groups
                )
            )
        ),
        [7],
        [8],
        lambda groups: _active_org1() - _holders(groups),
    )
    await _shape(
        "Exists passed to exclude()",
        lambda group: _members().exclude(
            Exists(
                QxUserGroup.objects.filter(user_id=OuterRef("user_id"), group_id=group)
            )
        ),
        8,
        7,
        lambda group: _active_org1() - _holders([group]),
    )
    await _shape(
        "Exists beside a Q, with a Q inside the inner query",
        lambda v: QxMembership.objects.filter(
            Q(status="active") | Q(status=v[0]),
            Exists(
                QxUserGroup.objects.filter(
                    Q(group_id=v[1]) | Q(group_id=v[2]), user_id=OuterRef("user_id")
                )
            ),
        ),
        ("invited", 7, 9),
        ("none", 8, 8),
        lambda v: (
            {u for u, (_, st_) in _MEMBERS.items() if st_ in ("active", v[0])}
            & _holders([v[1], v[2]])
        ),
    )
    await _shape(
        "nested Exists",
        lambda v: _members(None).filter(
            Exists(
                QxUserGroup.objects.filter(
                    Exists(
                        QxUser.objects.filter(id=OuterRef("user_id"), username=v[1])
                    ),
                    user_id=OuterRef("user_id"),
                    group_id=v[0],
                )
            )
        ),
        (7, "u1"),
        (8, "u2"),
        lambda v: {
            u
            for u, g in _GROUPS
            if g == v[0] and f"u{u}" == v[1] and _MEMBERS[u][0] == 1
        },
    )
    await _shape(
        "Exists over an inner query that cannot itself be cached",
        lambda groups: _members().filter(
            Exists(
                QxUserGroup.objects.filter(
                    user_id=OuterRef("user_id"),
                    group_id__in=groups,
                    id__gte=F("user_id"),
                )
            )
        ),
        [7, 8],
        [9],
        lambda groups: _active_org1() & _holders(groups),
        cacheable=False,
    )

    print("\n── a tenant-scoped inner query ──")
    for tenant in (1, 2):
        with tenant_context(tenant_id=tenant):
            await _shape(
                f"Exists over a tenant-scoped query, tenant {tenant}",
                lambda body: _members(None).filter(
                    Exists(
                        QxNote.objects.filter(user_id=OuterRef("user_id"), body=body)
                    )
                ),
                "n",
                "none",
                lambda body, t=tenant: {
                    u for tt, u in _NOTES if tt == t and body == "n"
                },
            )

    print("\n── the other non-scalar values ──")
    await _shape(
        "a QuerySet __in",
        lambda group: _members(None).filter(
            user_id__in=QxUserGroup.objects.filter(group_id=group).values_list(
                "user_id", flat=True
            )
        ),
        7,
        8,
        lambda group: {u for u in _holders([group]) if _MEMBERS[u][0] == 1},
        cacheable=False,
    )
    await _shape(
        "F arithmetic",
        lambda delta: _members(None).filter(user_id__lte=F("org_id") + delta),
        1,
        3,
        lambda delta: {
            u for u, (org, _) in _MEMBERS.items() if org == 1 and u <= 1 + delta
        },
        cacheable=False,
    )
    await _shape(
        "where_raw parameters",
        lambda v: _members(None).where_raw(
            "user_id BETWEEN {idx} AND {idx}", v[0], v[1]
        ),
        (1, 2),
        (3, 4),
        lambda v: {u for u in range(v[0], v[1] + 1) if _MEMBERS[u][0] == 1},
    )
    await _shape(
        "an __in list",
        lambda ids: _members(None).filter(user_id__in=ids),
        [1, 2],
        [3, 5],
        lambda ids: {u for u in ids if _MEMBERS[u][0] == 1},
    )
    await _shape(
        "with_cte named by where_raw",
        lambda group: (
            _members(None)
            .with_cte(
                "holders",
                f"SELECT user_id FROM {QxUserGroup._meta.table} WHERE group_id = {{idx}}",
                group,
            )
            .where_raw("user_id IN (SELECT user_id FROM holders) AND org_id = {idx}", 1)
        ),
        7,
        8,
        lambda group: {u for u in _holders([group]) if _MEMBERS[u][0] == 1},
        cacheable=False,
    )


async def test_update_and_delete_repeat(db) -> None:
    print("\n── UPDATE / DELETE / aggregate through the cache ──")
    clear_compiled_cache()

    def holding(groups):
        return _members(None).filter(
            Exists(
                QxUserGroup.objects.filter(
                    user_id=OuterRef("user_id"), group_id__in=groups
                )
            )
        )

    first = await holding([7]).update(status="active")
    again = await holding([7]).update(status="active")
    other = await holding([9]).update(status="invited")
    expect_7 = len({u for u in _holders([7]) if _MEMBERS[u][0] == 1})
    check(
        "update() with an Exists filter, first and repeated",
        first == again == expect_7,
        f"{first}/{again}",
    )
    check("and with other values updates its own rows", other == 1, str(other))

    cte = (
        _members(None)
        .with_cte(
            "holders",
            f"SELECT user_id FROM {QxUserGroup._meta.table} WHERE group_id = {{idx}}",
            8,
        )
        .where_raw("user_id IN (SELECT user_id FROM holders)")
    )
    counted = await cte.count()
    check(
        "count() of a queryset naming its CTE emits the CTE", counted == 2, str(counted)
    )
    total = await cte.aggregate(n=Count("id"))
    check("aggregate() of it too", total["n"] == 2, repr(total))
    updated = await cte.update(status="active")
    check("update() of it too", updated == 2, str(updated))

    await QxMembership(org_id=9, user_id=1, status="doomed").save()
    await QxMembership(org_id=9, user_id=2, status="doomed").save()

    def doomed(groups):
        return QxMembership.objects.filter(org_id=9).filter(
            Exists(
                QxUserGroup.objects.filter(
                    user_id=OuterRef("user_id"), group_id__in=groups
                )
            )
        )

    gone_1 = await doomed([7]).delete()
    gone_again = await doomed([7]).delete()
    gone_2 = await doomed([8]).delete()
    check(
        "delete() with an Exists filter, first, repeated and with other values",
        (gone_1, gone_again, gone_2) == (1, 0, 1),
        f"{(gone_1, gone_again, gone_2)}",
    )
    doomed_cte = (
        QxMembership.objects.filter(org_id=9)
        .with_cte(
            "h",
            f"SELECT user_id FROM {QxUserGroup._meta.table} WHERE group_id = {{idx}}",
            7,
        )
        .where_raw("user_id IN (SELECT user_id FROM h)")
    )
    await QxMembership(org_id=9, user_id=1, status="doomed").save()
    check(
        "delete() of a queryset naming its CTE emits the CTE",
        await doomed_cte.delete() == 1,
    )


def test_outerref_needs_a_direct_comparison() -> None:
    qs = _members().filter(
        Exists(QxUser.objects.filter(username__icontains=OuterRef("status")))
    )
    try:
        qs._build_select()
    except TypeError as exc:
        check(
            "an OuterRef under a value-rewriting lookup is refused by name",
            "OuterRef('status')" in str(exc),
            str(exc),
        )
    else:
        check("an OuterRef under a value-rewriting lookup is refused by name", False)


def test_fk_lookup_does_not_join() -> None:
    print("\n── a lookup on the FK column is not a JOIN ──")
    for label, qs in (
        ("user_id__in", QxMembership.objects.filter(user_id__in=[1, 2])),
        ("user_id__isnull", QxMembership.objects.filter(user_id__isnull=False)),
        ("user_id__gt", QxMembership.objects.filter(user_id__gt=1)),
        ("exclude user_id__in", QxMembership.objects.exclude(user_id__in=[1])),
        (
            "Q(user_id__in)",
            QxMembership.objects.filter(Q(user_id__in=[1]) | Q(org_id=2)),
        ),
    ):
        sql = qs.to_sql().sql
        check(f"{label}: no JOIN", "JOIN" not in sql, sql)
        count_sql = qs._build_count()[0]
        check(
            f"{label}: no JOIN in the count either", "JOIN" not in count_sql, count_sql
        )
    traversal = QxMembership.objects.filter(user__username="u1").to_sql().sql
    check(
        "user__username: a real traversal still joins",
        "LEFT JOIN" in traversal,
        traversal,
    )
    traversal_id = QxMembership.objects.filter(user__username__in=["u1"]).to_sql().sql
    check("user__username__in: still joins", "LEFT JOIN" in traversal_id, traversal_id)
    ordered = QxMembership.objects.order_by("user__username").to_sql().sql
    check("order_by(user__username): still joins", "LEFT JOIN" in ordered, ordered)


# ── Property: the hit path equals a fresh compile, over random trees ─────

_leaf = st.one_of(
    st.tuples(st.just("status"), st.sampled_from(["active", "invited", None])),
    st.tuples(st.just("org_id"), st.integers(min_value=0, max_value=3)),
    st.tuples(st.just("user_id__in"), st.lists(st.integers(1, 5), max_size=3)),
    st.tuples(st.just("user_id__gt"), st.integers(0, 5)),
)
_q_tree = st.recursive(
    _leaf.map(lambda kv: Q(**{kv[0]: kv[1]})),
    lambda children: st.one_of(
        st.tuples(children, children).map(lambda ab: ab[0] | ab[1]),
        st.tuples(children, children).map(lambda ab: ab[0] & ab[1]),
        children.map(lambda q: ~q),
    ),
    max_leaves=4,
)
_exists = st.tuples(
    st.booleans(),
    st.lists(st.integers(6, 10), max_size=3),
    st.sampled_from(["user_id", "id"]),
    st.booleans(),
)


def _tree_query(conds, exists_specs, excluded):
    qs = QxMembership.objects.filter()
    for q in conds:
        qs = qs.filter(q)
    for negate, groups, outer, in_exclude in exists_specs:
        inner = QxUserGroup.objects.filter(user_id=OuterRef(outer), group_id__in=groups)
        expr = ~Exists(inner) if negate else Exists(inner)
        qs = qs.exclude(expr) if in_exclude else qs.filter(expr)
    for q in excluded:
        qs = qs.exclude(q)
    return qs


_BUILDERS = (
    ("select", lambda qs: qs._build_select()),
    ("count", lambda qs: qs._build_count()),
    ("delete", lambda qs: qs._build_delete()),
)


@settings(max_examples=60)
@given(
    shape=st.tuples(
        st.lists(_q_tree, max_size=2),
        st.lists(_exists, min_size=1, max_size=2),
        st.lists(_q_tree, max_size=1),
    ),
    data=st.data(),
)
def prop_hit_path_equals_a_fresh_compile(shape, data) -> None:
    conds, exists_specs, excluded = shape
    # Same shape, new values: redraw every group list at the same length, so
    # only VALUES change (an empty list and a full one are different shapes).
    redrawn = [
        (n, [data.draw(st.integers(6, 10)) for _ in g], o, e)
        for n, g, o, e in exists_specs
    ]
    clear_compiled_cache()
    for label, build in _BUILDERS:
        build(_tree_query(conds, exists_specs, excluded))
        hit = build(_tree_query(conds, redrawn, excluded))
        clear_compiled_cache()
        fresh = build(_tree_query(conds, redrawn, excluded))
        assert hit == fresh, f"{label}: hit {hit!r} != fresh {fresh!r}"
        assert len(hit[1]) == _max_marker(hit[0]), hit


async def seed(db) -> None:
    for model in (QxNote, QxUserGroup, QxMembership, QxUser):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (QxUser, QxMembership, QxUserGroup, QxNote):
        await create_table_for_model(model, db=db, drop=True)
    for uid in range(1, 6):
        await QxUser(username=f"u{uid}").save()
    for uid, (org, status) in _MEMBERS.items():
        await QxMembership(org_id=org, user_id=uid, status=status).save()
    for uid, gid in _GROUPS:
        await QxUserGroup(user_id=uid, group_id=gid).save()
    for tenant, uid in _NOTES:
        with tenant_context(tenant_id=tenant):
            await QxNote(tenant_id=tenant, user_id=uid, body="n").save()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await seed(db)
        await test_value_shapes()
        await test_update_and_delete_repeat(db)
        test_outerref_needs_a_direct_comparison()
        test_fk_lookup_does_not_join()
        print("\n── property ──")
        run_property(prop_hit_path_equals_a_fresh_compile)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
