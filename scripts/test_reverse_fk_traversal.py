"""A filter across a reverse foreign key selects the parents that have a match.

``Author.objects.filter(book__title="x")`` names the ``book`` relation from the
side the foreign key points AT. Nothing resolved that name: the JOIN builder
only walks keys this model declares, so ``book`` was not a hop, and the whole
path compiled as a column of the author table (``"book__title" = $1``) — an
undefined-column error from PostgreSQL in every statement kind, far from the
filter() that wrote it. The same happened to every other name the model does
not have: ``filter(nme="x")``, ``filter(name__bogus=1)``,
``filter(publisher__nosuch=1)`` each reached the database as a column.

A reverse relation is many-valued, so it cannot be a JOIN without multiplying
the parent rows (and then DISTINCT, and then wrong counts, aggregates and
writes). ``filter()`` now rewrites a condition that crosses one into a
correlated ``EXISTS`` over the related model's manager, at the moment it is
written; the conditions written together in one call (or one AND group of a Q)
share one EXISTS, so they must hold for the same related row, as in Django.
The reverse name is resolved by the one authority ``prefetch_related`` also
asks (the FK's ``related_name``, else ``<model>``/``<model>s``/``<model>_set``).
Anything that is not a field, a forward FK or a reverse FK is refused by name
at filter() time.

What this proves, each against a hand-written SQL oracle: the three default
names and a related_name select the same authors; a parent with several
matching children appears once and counts once; conditions in one call bind to
one child row and in two calls to any; exclude() and ~Q keep the parents with
no children; a bare reverse name compares the child's primary key and
``__isnull`` asks whether a child exists; nested reverse hops and a forward
hop before a reverse one resolve; count(), aggregate(), update() and delete()
act on exactly the selected parents; the child model's tenant scope and soft
deletion decide which children count; a repeated query compiles once and
answers the same (compiled-SQL cache hit); to_sql() shows the EXISTS; prefetch
by related_name uses the same relation; and every unresolvable name, F() and
OuterRef across the relation is refused at filter() with the name in the
message.

Measured peak RSS: 67 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Count, F, OuterRef, Q, Sum
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import _compiled_sql_cache
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class RvPublisher(TimestampMixin, Model):
    class Meta:
        table = "rv_publishers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)


class RvAuthor(TimestampMixin, Model):
    class Meta:
        table = "rv_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    score: int = Field(default=0)
    publisher_id: int | None = Field(foreign_key=RvPublisher, default=None)


class RvBook(TimestampMixin, Model):
    class Meta:
        table = "rv_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    pub_year: int = Field(default=0)
    author_id: int | None = Field(foreign_key=RvAuthor, default=None)
    editor_id: int | None = Field(
        foreign_key=RvAuthor, default=None, related_name="edited"
    )


class RvReview(TimestampMixin, Model):
    class Meta:
        table = "rv_reviews"

    id: int = Field(primary_key=True, auto=True)
    stars: int = Field(default=0)
    book_id: int = Field(foreign_key=RvBook)


class RvTBook(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "rv_tbooks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=RvAuthor, default=None)


class RvSBook(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "rv_sbooks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=RvAuthor, default=None)


class RvQuote(TimestampMixin, Model):
    """Two keys to RvAuthor and no related_name: its default name is ambiguous."""

    class Meta:
        table = "rv_quotes"

    id: int = Field(primary_key=True, auto=True)
    author_id: int | None = Field(foreign_key=RvAuthor, default=None)
    coauthor_id: int | None = Field(foreign_key=RvAuthor, default=None)


ALL_MODELS = (RvPublisher, RvAuthor, RvBook, RvReview, RvTBook, RvSBook)


async def seed(db) -> dict[str, int]:
    for model in reversed(ALL_MODELS):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in ALL_MODELS:
        await create_table_for_model(model, db=db, drop=True)
    p1 = await RvPublisher(name="p1").save()
    p2 = await RvPublisher(name="p2").save()
    ids: dict[str, int] = {}
    for name, pub in (("ann", p1), ("bob", p2), ("cat", None), ("dan", p1)):
        a = await RvAuthor(name=name, publisher_id=pub.id if pub else None).save()
        ids[name] = a.id
    for title, pub_year, author, editor in (
        ("Alpha", 2000, "ann", "bob"),
        ("Beta", 2001, "ann", None),
        ("Gamma", 2000, "bob", None),
        ("Delta", 1999, None, None),
    ):
        b = await RvBook(
            title=title,
            pub_year=pub_year,
            author_id=ids[author] if author else None,
            editor_id=ids[editor] if editor else None,
        ).save()
        ids[title] = b.id
    for book, stars in (("Alpha", 5), ("Alpha", 2), ("Gamma", 3)):
        await RvReview(stars=stars, book_id=ids[book]).save()
    for tenant, title, author in ((1, "T1", "ann"), (2, "T2", "bob")):
        with tenant_context(tenant_id=tenant):
            await RvTBook(tenant_id=tenant, title=title, author_id=ids[author]).save()
    gone = await RvSBook(title="S", author_id=ids["ann"]).save()
    await gone.delete()
    await RvSBook(title="S", author_id=ids["bob"]).save()
    return ids


async def names(qs) -> list[str]:
    return sorted(a.name for a in await qs.all())


async def oracle(db, where: str, *params) -> list[str]:
    rows = await db.query(
        f"SELECT a.name FROM rv_authors a WHERE {where} ORDER BY a.name", *params
    )
    return [r["name"] for r in rows]


def _exists_books(cond: str) -> str:
    return f"EXISTS (SELECT 1 FROM rv_books b WHERE b.author_id = a.id AND {cond})"


async def test_reads(db) -> None:
    print("[1] reverse traversal selects exactly the parents with a match")
    want = await oracle(db, _exists_books("b.title = $1"), "Alpha")
    for spelled in ("rvbook", "rvbooks", "rvbook_set"):
        got = await names(RvAuthor.objects.filter(**{f"{spelled}__title": "Alpha"}))
        check(f"{spelled}__title matches the oracle", got == want == ["ann"], got)
    got = await names(RvAuthor.objects.filter(edited__title="Alpha"))
    want = await oracle(
        db,
        "EXISTS (SELECT 1 FROM rv_books b WHERE b.editor_id = a.id AND b.title = $1)",
        "Alpha",
    )
    check("related_name 'edited' names the editor key", got == want == ["bob"], got)

    print("[2] a parent with several matches appears and counts once")
    qs = RvAuthor.objects.filter(rvbook__pub_year__gte=1990)
    want = await oracle(db, _exists_books("b.pub_year >= $1"), 1990)
    rows = await qs.all()
    check(
        "ann (two books) is one row",
        sorted(a.name for a in rows) == want == ["ann", "bob"],
        [a.name for a in rows],
    )
    check("count() counts parents", await qs.count() == 2)
    agg = await qs.aggregate(n=Count("id"), s=Sum("id"))
    raw = await db.query_one(
        "SELECT COUNT(a.id) AS n, SUM(a.id) AS s FROM rv_authors a WHERE "
        + _exists_books("b.pub_year >= $1"),
        1990,
    )
    check("aggregate() sees each parent once", agg == {"n": raw["n"], "s": raw["s"]})

    print("[3] conditions written together bind to one child row")
    same_call = await names(
        RvAuthor.objects.filter(rvbook__title="Alpha", rvbook__pub_year=2001)
    )
    want = await oracle(
        db, _exists_books("b.title = $1 AND b.pub_year = $2"), "Alpha", 2001
    )
    check("one call: one book must be both", same_call == want == [], same_call)
    two_calls = await names(
        RvAuthor.objects.filter(rvbook__title="Alpha").filter(rvbook__pub_year=2001)
    )
    check("two calls: any book each", two_calls == ["ann"], two_calls)
    q_and = await names(
        RvAuthor.objects.filter(Q(rvbook__title="Alpha", rvbook__pub_year=2001))
    )
    check("one Q AND group: one book", q_and == [], q_and)

    print("[4] exclude() and ~Q keep the parents with no child")
    got = await names(RvAuthor.objects.exclude(rvbook__title="Alpha"))
    want = await oracle(db, "NOT " + _exists_books("b.title = $1"), "Alpha")
    check("exclude keeps cat and dan", got == want == ["bob", "cat", "dan"], got)
    got = await names(RvAuthor.objects.filter(~Q(rvbook__pub_year=2000)))
    want = await oracle(db, "NOT " + _exists_books("b.pub_year = $1"), 2000)
    check("~Q is NOT EXISTS", got == want == ["cat", "dan"], got)
    got = await names(RvAuthor.objects.exclude(name="dan", rvbook__isnull=True))
    check("exclude(a, reverse) negates the group", got == ["ann", "bob", "cat"], got)
    got = await names(RvAuthor.objects.filter(Q(rvbook__title="Gamma") | Q(name="cat")))
    want = await oracle(
        db, _exists_books("b.title = $1") + " OR a.name = $2", "Gamma", "cat"
    )
    check("Q OR mixes a reverse leaf and a column", got == want == ["bob", "cat"], got)

    print("[5] a bare reverse name compares the child key; __isnull asks existence")
    ids = {b.title: b.id for b in await RvBook.objects.all()}
    got = await names(RvAuthor.objects.filter(rvbook=ids["Beta"]))
    check("rvbook=<pk>", got == ["ann"], got)
    got = await names(RvAuthor.objects.filter(rvbook__in=[ids["Gamma"]]))
    check("rvbook__in=[pk]", got == ["bob"], got)
    got = await names(RvAuthor.objects.filter(rvbook__pk=ids["Gamma"]))
    check("rvbook__pk=<pk>", got == ["bob"], got)
    got = await names(RvAuthor.objects.filter(rvbook__isnull=True))
    want = await oracle(
        db, "NOT EXISTS (SELECT 1 FROM rv_books b WHERE b.author_id = a.id)"
    )
    check("isnull=True: no child", got == want == ["cat", "dan"], got)
    got = await names(RvAuthor.objects.filter(rvbook__isnull=False))
    check("isnull=False: some child", got == ["ann", "bob"], got)

    print("[6] nested reverse hops and a forward hop before a reverse one")
    got = await names(RvAuthor.objects.filter(rvbook__rvreview__stars__gte=4))
    want = await oracle(
        db,
        _exists_books(
            "EXISTS (SELECT 1 FROM rv_reviews r WHERE r.book_id = b.id AND r.stars >= $1)"
        ),
        4,
    )
    check("book -> review", got == want == ["ann"], got)
    got = await names(RvAuthor.objects.filter(publisher__rvauthor__name="dan"))
    want = await oracle(
        db,
        "EXISTS (SELECT 1 FROM rv_publishers p WHERE p.id = a.publisher_id AND "
        "EXISTS (SELECT 1 FROM rv_authors o WHERE o.publisher_id = p.id AND o.name = $1))",
        "dan",
    )
    check("publisher -> its authors", got == want == ["ann", "dan"], got)
    got = await names(RvAuthor.objects.exclude(publisher__rvauthor__name="dan"))
    check("exclude keeps the NULL publisher", got == ["bob", "cat"], got)
    books = sorted(
        b.title for b in await RvBook.objects.filter(author__rvbook__title="Beta").all()
    )
    check("book -> author -> books", books == ["Alpha", "Beta"], books)

    print("[7] the child model's manager decides which children count")
    with tenant_context(tenant_id=1):
        got = await names(RvAuthor.objects.filter(rvtbook__title__startswith="T"))
    check("tenant 1 sees its own book's author", got == ["ann"], got)
    with tenant_context(tenant_id=2):
        got = await names(RvAuthor.objects.filter(rvtbook__title__startswith="T"))
    check("tenant 2 sees its own book's author", got == ["bob"], got)
    got = await names(RvAuthor.objects.filter(rvtbook__title__startswith="T"))
    check("no tenant: strict scope matches nothing", got == [], got)
    got = await names(RvAuthor.objects.filter(rvsbook__title="S"))
    check("a soft-deleted child does not count", got == ["bob"], got)

    print("[8] a repeated query compiles once and answers the same")
    qs_a = RvAuthor.objects.filter(rvbook__title="Gamma", name="bob")
    sql_a, params_a = qs_a._build_select()
    size = len(_compiled_sql_cache)
    qs_b = RvAuthor.objects.filter(rvbook__title="Alpha", name="ann")
    sql_b, params_b = qs_b._build_select()
    check("same SQL template", sql_a == sql_b, f"{sql_a}\n{sql_b}")
    check("the second compile was a cache hit", len(_compiled_sql_cache) == size)
    check("params follow the values", params_b == ["ann", "Alpha"], params_b)
    check("hit answers the oracle", await names(qs_b) == ["ann"])
    shown = RvAuthor.objects.filter(rvbook__title="x").to_sql()
    check(
        "to_sql shows the correlated EXISTS",
        "EXISTS (SELECT" in shown.sql and '"rv_authors"."id"' in shown.sql,
        shown.sql,
    )
    check("to_sql binds the value", shown.params == ["x"], shown.params)

    print("[9] prefetch_related uses the same relation authority")
    authors = await RvAuthor.objects.prefetch_related("edited").order_by("name").all()
    edited = {a.name: sorted(b.title for b in a.edited) for a in authors}
    check(
        "bob edited Alpha", edited["bob"] == ["Alpha"] and edited["ann"] == [], edited
    )


async def test_writes(db) -> None:
    print("[10] update() and delete() write exactly the selected parents")
    n = await RvAuthor.objects.filter(rvbook__pub_year=2000).update(
        score=F("score") + 7
    )
    rows = await db.query("SELECT name, score FROM rv_authors ORDER BY name")
    check("update count", n == 2, n)
    check(
        "only ann and bob moved",
        {r["name"]: r["score"] for r in rows}
        == {"ann": 7, "bob": 7, "cat": 0, "dan": 0},
        rows,
    )
    n = await RvAuthor.objects.filter(rvbook__isnull=True).delete()
    left = await oracle(db, "TRUE")
    check("delete removed the childless", n == 2 and left == ["ann", "bob"], (n, left))


def test_refusals() -> None:
    print("[11] every name that does not resolve is refused at filter(), by name")
    cases = (
        ("unknown column", lambda: RvAuthor.objects.filter(nme="x"), "nme"),
        ("unknown lookup", lambda: RvAuthor.objects.filter(name__bogus=1), "bogus"),
        (
            "past a forward FK",
            lambda: RvAuthor.objects.filter(publisher__nosuch=1),
            "nosuch",
        ),
        (
            "past a reverse FK",
            lambda: RvAuthor.objects.filter(rvbook__nosuch=1),
            "nosuch",
        ),
        ("in exclude", lambda: RvAuthor.objects.exclude(nme="x"), "nme"),
        ("in a Q", lambda: RvAuthor.objects.filter(Q(nme="x") | Q(name="y")), "nme"),
        (
            "a default name two keys share",
            lambda: RvAuthor.objects.filter(rvquote__id=1),
            "rvquote",
        ),
    )
    for label, build, name in cases:
        try:
            build()
            check(f"{label} refused", False, "no error")
        except ValueError as exc:
            check(f"{label} refused naming {name!r}", repr(name) in str(exc), str(exc))
    for label, build in (
        (
            "F() across a reverse relation",
            lambda: RvAuthor.objects.filter(rvbook__title=F("name")),
        ),
        (
            "OuterRef across a reverse relation",
            lambda: RvAuthor.objects.filter(rvbook__title=OuterRef("name")),
        ),
    ):
        try:
            build()
            check(f"{label} refused", False, "no error")
        except TypeError as exc:
            check(f"{label} refused", "rvbook__title" in str(exc), str(exc))
    ok = RvAuthor.objects.filter(publisher_id__in=[1], name__icontains="a", pk=1)
    check("real columns, FK lookups and pk still pass", ok is not None)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await seed(db)
        await test_reads(db)
        await test_writes(db)
        test_refusals()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
