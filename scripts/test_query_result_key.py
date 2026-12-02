"""A query-cache result key names exactly one answer, and a hit builds it cheaply.

What was wrong
--------------
``QuerySet.all()`` keyed a cached result by
``qc:g<generation>:<table>:v<version>:<md5(f"{sql}:{params}")[:16]>``. Two
things were missing from it and one was reduced away:

* the MODEL and the SHAPE the rows are handed back in. A proxy and its base run
  the same SQL over the same table; ``values("id")``, ``values_list("id")`` and
  ``values_list("id", flat=True)`` run the same SQL and hand back dicts, tuples
  and scalars. With the key naming only the SQL, whichever ran first filled the
  entry and the other was served its rows: base instances for the proxy, dicts
  where tuples were asked for.
* the prefetches, which are hydrated into the result but are not in the SQL.
* the text itself: a 64-bit digest is a key two different queries can share.

And the hit was slow at width. ``scripts/bench_query_cache_hit_bisect.py`` took
it apart at 1/8/24 threads: working out the tables the key is versioned by
(``_get_involved_tables``, a walk of the filters, ordering and joins) read 29 %
of the machine's control at 24 threads and was the largest cost of a hit; the
digest went to OpenSSL (the text passes the 128-byte builtin cutoff), whose
per-call provider fetch is serialised, 19 %; and formatting the parameter
TUPLE into the f-string reached ``object.__format__``, a shared descriptor, 3 %.

What the fix is
---------------
A result key is ``qr<plan>`` + generation + each table's version + the bind
values encoded by type (``bind_params_text``), with nothing digested. The plan
number stands for one (model, result shape, SQL) in this process and is never
reused; the plan also holds the tables, so a hit finds both with two
identity-compared lookups instead of walking the queryset.

What this proves
----------------
The parameter text reads back into one list of (type, value) pairs — checked
by hand for the values Python calls equal (``1``/``True``/``1.0``/``"1"``) and
for separators hidden in strings, and as a Hypothesis property. For queries
that differ only in a bind value, a table version, an ORDER BY, a projection
mode, the model (proxy vs base), a prefetch, or the tenant, the keys differ;
and where the SQL is identical (asserted), each query is served ITS OWN rows
after the others are cached. A table invalidation still moves the key and the
next ``all()`` goes back to the database. A second queryset of the same shape
gets the same plan object; a model registration forgets the plans and the next
plan gets a new number. A bind text past ``RESULT_KEY_MAX_PARAM_CHARS`` is not
cached at all.

Measured peak RSS: 79 MB (run JSON ``peak_rss_mb``).

# hyper-test: unit
"""

import asyncio

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.cache import LocMemCache
from hyperdjango.models import Field, Model
from hyperdjango.query import QuerySet, _result_plans
from hyperdjango.query_cache import (
    NO_DATABASE,
    RESULT_KEY_MAX_PARAM_CHARS,
    bind_params_text,
    configure_query_cache,
    get_query_cache,
)
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, run_main, run_property


class KeyRow(Model):
    class Meta:
        table = "test_qrk_rows"
        cache_ttl_seconds = 60

    id: int = Field(primary_key=True)
    title: str = Field(max_length=40)
    score: int = Field(default=0)


class KeyRowDraft(KeyRow):
    class Meta:
        proxy = True


class KeyTenantRow(TenantMixin, Model):
    class Meta:
        table = "test_qrk_tenant_rows"
        cache_ttl_seconds = 60

    id: int = Field(primary_key=True)
    title: str = Field(max_length=40)


class StubDB:
    """Answers every SELECT with rows chosen by its first bind value; counts calls."""

    #: A stand-in is result-cached only when it names the source its rows come
    #: from; this one stands for the process with no database, the source a
    #: hand invalidation without ``database=`` bumps in a unit test.
    cache_source = NO_DATABASE

    def __init__(self) -> None:
        self.selects = 0

    async def query(self, sql: str, *params: object) -> list[dict[str, object]]:
        self.selects += 1
        tag = params[0] if params else 0
        return [
            {"id": 1, "title": f"row-{tag}", "score": 5, "tenant_id": tag},
            {"id": 2, "title": f"two-{tag}", "score": 9, "tenant_id": tag},
        ]


# ---------------------------------------------------------------------------
# The bind-value text
# ---------------------------------------------------------------------------


def check_param_text_by_hand() -> None:
    equal_in_python = [[1], [True], [1.0], ["1"], [None], [False], [0], [""], []]
    texts = [bind_params_text(v) for v in equal_in_python]
    check(
        "1, True, 1.0, '1', None, False, 0, '' and no values are nine texts",
        len(set(texts)) == len(texts),
        repr(texts),
    )
    hidden = [["a\x1es1:b"], ["a", "b"], ["a\x1e", "b"], ["a", "\x1eb"]]
    texts = [bind_params_text(v) for v in hidden]
    check(
        "a separator inside a string cannot split it into two values",
        len(set(texts)) == len(texts),
        repr(texts),
    )
    containers = [[[1]], [[True]], [[1.0]], [(1,)], [b"1"], [1]]
    texts = [bind_params_text(v) for v in containers]
    check(
        "lists, tuples and bytes of equal-comparing members are distinct texts",
        len(set(texts)) == len(texts),
        repr(texts),
    )


_scalars = st.one_of(
    st.integers(min_value=-(2**70), max_value=2**70),
    st.text(max_size=12, alphabet=st.characters(codec="utf-8")),
    st.booleans(),
    st.none(),
    st.floats(allow_nan=False),
    st.lists(st.integers(-3, 3), max_size=3),
)


@settings(max_examples=300, deadline=None, derandomize=True)
@given(a=st.lists(_scalars, max_size=4), b=st.lists(_scalars, max_size=4))
def param_text_is_injective(a: list[object], b: list[object]) -> None:
    same_values = [(type(x), repr(x)) for x in a] == [(type(x), repr(x)) for x in b]
    same_text = bind_params_text(a) == bind_params_text(b)
    assert same_values == same_text, (a, b, bind_params_text(a), bind_params_text(b))


# ---------------------------------------------------------------------------
# Result keys of whole querysets
# ---------------------------------------------------------------------------


async def key_of(qs: QuerySet) -> str | None:
    return await qs.result_cache_key()


async def check_keys_differ(db: StubDB) -> None:
    base = KeyRow.objects.using(db)
    pairs = {
        "a bind value": (base.filter(score__gte=0), base.filter(score__gte=1)),
        "an ORDER BY": (base.order_by("id"), base.order_by("-id")),
        "a LIMIT": (base.order_by("id"), base.order_by("id").limit(1)),
        "a projection column": (base.values("id"), base.values("title")),
        "values vs values_list": (base.values("id"), base.values_list("id")),
        "values_list vs flat": (
            base.values_list("id"),
            base.values_list("id", flat=True),
        ),
        "model vs values": (base.only("id"), base.values("id")),
        "proxy vs base model": (
            KeyRowDraft.objects.using(db).filter(score__gte=0),
            base.filter(score__gte=0),
        ),
        "a prefetch": (base, base.prefetch_related("nothing_here")),
    }
    for what, (left, right) in pairs.items():
        if what == "a prefetch":
            # An unresolvable prefetch is never cached (its key is None), so
            # the shape the plan is found under is what must differ.
            check(
                f"queries differing only in {what} have different shapes",
                left._result_shape() != right._result_shape(),
            )
            continue
        k1, k2 = await key_of(left), await key_of(right)
        check(
            f"queries differing only in {what} have different keys",
            k1 is not None and k2 is not None and k1 != k2,
            f"{k1!r} / {k2!r}",
        )

    with tenant_context(tenant_id=1):
        t1 = await key_of(KeyTenantRow.objects.using(db).order_by("id"))
    with tenant_context(tenant_id=2):
        t2 = await key_of(KeyTenantRow.objects.using(db).order_by("id"))
    check("two tenants' identical queries have different keys", t1 != t2, f"{t1!r}")

    qs = base.filter(score__gte=3)
    before = await key_of(qs)
    await get_query_cache().invalidate_table(KeyRow._meta.table)
    after = await key_of(qs)
    check("a table version bump moves the key", before != after, f"{before!r}")


async def check_same_sql_served_its_own_rows(db: StubDB) -> None:
    base = KeyRow.objects.using(db).filter(score__gte=7)
    shapes = {
        "model": base,
        "proxy": KeyRowDraft.objects.using(db).filter(score__gte=7),
    }
    sqls = {name: qs._build_select()[0] for name, qs in shapes.items()}
    check(
        "a proxy and its base compile the same SQL",
        len(set(sqls.values())) == 1,
        repr(sqls),
    )
    for _ in range(2):  # fill every entry, then read every entry back
        rows = await shapes["model"].all()
        proxy_rows = await shapes["proxy"].all()
    check(
        "the base query is served base instances",
        [type(r) for r in rows] == [KeyRow, KeyRow],
        repr([type(r) for r in rows]),
    )
    check(
        "the proxy query is served proxy instances",
        [type(r) for r in proxy_rows] == [KeyRowDraft, KeyRowDraft],
        repr([type(r) for r in proxy_rows]),
    )

    projected = {
        "values": base.values("id"),
        "values_list": base.values_list("id"),
        "flat": base.values_list("id", flat=True),
    }
    sqls = {name: qs._build_select()[0] for name, qs in projected.items()}
    check(
        "values, values_list and flat compile the same SQL",
        len(set(sqls.values())) == 1,
        repr(sqls),
    )
    selects = db.selects
    answers: dict[str, list[object]] = {}
    for _ in range(2):
        for name, qs in projected.items():
            answers[name] = await qs.all()
    check(
        "each projection filled its own entry and then hit it",
        db.selects == selects + 3,
        f"{db.selects - selects} selects",
    )
    check(
        "values() is served dicts",
        answers["values"] == [{"id": 1}, {"id": 2}],
        repr(answers["values"]),
    )
    check(
        "values_list() is served tuples",
        answers["values_list"] == [(1,), (2,)],
        repr(answers["values_list"]),
    )
    check(
        "values_list(flat=True) is served scalars",
        answers["flat"] == [1, 2],
        repr(answers["flat"]),
    )

    for tenant_id in (1, 2, 1, 2):
        with tenant_context(tenant_id=tenant_id):
            got = await KeyTenantRow.objects.using(db).order_by("id").all()
            check(
                f"tenant {tenant_id} is served its own rows",
                [r.title for r in got] == [f"row-{tenant_id}", f"two-{tenant_id}"],
                repr([r.title for r in got]),
            )


async def check_invalidation_refetches(db: StubDB) -> None:
    qs = KeyRow.objects.using(db).filter(score__gte=11)
    await qs.all()
    selects = db.selects
    await qs.all()
    check("a repeat is a hit", db.selects == selects, f"{db.selects - selects}")
    await get_query_cache().invalidate_table(KeyRow._meta.table)
    await qs.all()
    check(
        "after the table is invalidated the next all() reads the database",
        db.selects == selects + 1,
        f"{db.selects - selects}",
    )


async def check_plans(db: StubDB) -> None:
    first = KeyRow.objects.using(db).filter(score__gte=21).order_by("id")
    second = KeyRow.objects.using(db).filter(score__gte=22).order_by("id")
    sql = first._build_select()[0]
    plan = first._result_plan(sql)
    check(
        "a second queryset of the same shape gets the same plan object",
        plan is not None and second._result_plan(second._build_select()[0]) is plan,
    )
    check(
        "the plan holds the table the result reads",
        plan is not None and plan.tables == (KeyRow._meta.table,),
        repr(plan),
    )
    other = KeyRowDraft.objects.using(db).filter(score__gte=21).order_by("id")
    other_plan = other._result_plan(other._build_select()[0])
    check(
        "the proxy's plan for the same SQL has another number",
        other_plan is not None
        and plan is not None
        and other_plan.prefix != plan.prefix,
    )

    class LateRow(Model):
        class Meta:
            table = "test_qrk_late_rows"

        id: int = Field(primary_key=True)

    check("a model registration forgets every plan", not _result_plans)
    again = first._result_plan(sql)
    check(
        "the plan made after it has a new number",
        again is not None and plan is not None and again.prefix != plan.prefix,
        f"{again!r} / {plan!r}",
    )
    check("LateRow registered", LateRow._meta.table == "test_qrk_late_rows")


async def check_bound(db: StubDB) -> None:
    long_text = "x" * (RESULT_KEY_MAX_PARAM_CHARS + 1)
    qs = KeyRow.objects.using(db).filter(title=long_text)
    check(
        "a bind text past the bound has no result key",
        await qs.result_cache_key() is None,
    )
    selects = db.selects
    await qs.all()
    await qs.all()
    check(
        "and its result is not cached",
        db.selects == selects + 2,
        f"{db.selects - selects}",
    )
    near = KeyRow.objects.using(db).filter(title="x" * 100)
    check("a bind text under it has one", await near.result_cache_key() is not None)


async def run_all() -> None:
    configure_query_cache(backend=LocMemCache(max_size=500), default_ttl=60)
    db = StubDB()
    await check_keys_differ(db)
    await check_same_sql_served_its_own_rows(db)
    await check_invalidation_refetches(db)
    await check_plans(db)
    await check_bound(db)


def main() -> bool:
    check_param_text_by_hand()
    run_property(param_text_is_injective)
    asyncio.run(run_all())
    return finish()


if __name__ == "__main__":
    run_main(main)
