"""An aggregate's FILTER takes a Q, compiled as a filter() condition is.

``Count("id", filter_expr={...})`` was the only way to restrict what an
aggregate reads, and it rendered each key as ``key = $N`` joined by AND. No
lookup, no OR, no NOT, no ``F()`` on the right: a count of "published articles
or videos" needed its own ``filter(Q(...)).count()`` statement beside the
aggregate, which is exactly what Content Hub's stats endpoint did — one
aggregate for the per-kind counts and a second query for the one count whose
condition was not an equality conjunction.

``filter=Q(...)`` now reaches the query compiler, which compiles it as it
compiles a ``filter()`` condition of the same queryset: every lookup and
transform, F() on the right, forward traversals (joined for), a key that names
nothing refused by name, the NULL demotion a negated leaf gets under
``exclude()``, and a path across a reverse relation rewritten into a
correlated EXISTS — so counting authors "with a book titled x" counts each
author once, not once per matching book. ``filter_expr`` is the mapping
spelling of ``Q(**filter_expr)`` and goes through the same compiler.

Each check compares the ORM's answer against the same statement written by
hand in SQL over the same rows.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Count, F, Max, Q, Sum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class AqAuthor(TimestampMixin, Model):
    class Meta:
        table = "aq_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    nick: str | None = Field(default=None, max_length=40)


class AqBook(TimestampMixin, Model):
    class Meta:
        table = "aq_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    kind: str = Field(max_length=20)
    status: str = Field(max_length=20)
    featured: bool = Field(default=False)
    price: int = Field(default=0)
    cost: int = Field(default=0)
    label: str | None = Field(default=None, max_length=20)
    author_id: int | None = Field(foreign_key=AqAuthor, default=None)


AUTHORS = (("ann", "a"), ("bob", None), ("cid", "c"))
BOOKS = (
    ("t1", "article", "published", True, 10, 4, "x", "ann"),
    ("t2", "video", "published", False, 20, 25, None, "ann"),
    ("t3", "link", "published", False, 5, 1, "y", "bob"),
    ("t4", "article", "draft", True, 7, 7, None, "bob"),
    ("t5", "video", "draft", False, 30, 10, "x", None),
    ("t1", "article", "published", False, 12, 3, "z", "bob"),
)


async def seed(db: Database) -> None:
    for model in (AqAuthor, AqBook):
        await create_table_for_model(model, db=db, drop=True)
    ids: dict[str, int] = {}
    for name, nick in AUTHORS:
        author = await AqAuthor(name=name, nick=nick).save()
        ids[name] = author.id
    for title, kind, status, featured, price, cost, label, who in BOOKS:
        await AqBook(
            title=title,
            kind=kind,
            status=status,
            featured=featured,
            price=price,
            cost=cost,
            label=label,
            author_id=ids[who] if who else None,
        ).save()


async def oracle(db: Database, sql: str) -> dict[str, int]:
    row = await db.query_one(sql)
    return dict(row)


async def test_one_statement_for_the_stats(db: Database) -> None:
    print("[a] the Content Hub stats shape, in one aggregate")
    got = await AqBook.objects.aggregate(
        total=Count("id"),
        articles=Count("id", filter=Q(kind="article")),
        published=Count("id", filter=Q(status="published")),
        pub_av=Count(
            "id",
            filter=Q(status="published") & (Q(kind="article") | Q(kind="video")),
        ),
        not_featured=Count("id", filter=~Q(featured=True)),
    )
    want = await oracle(
        db,
        "SELECT COUNT(id) AS total, "
        "COUNT(id) FILTER (WHERE kind = 'article') AS articles, "
        "COUNT(id) FILTER (WHERE status = 'published') AS published, "
        "COUNT(id) FILTER (WHERE status = 'published' AND kind IN "
        "('article', 'video')) AS pub_av, "
        "COUNT(id) FILTER (WHERE NOT featured) AS not_featured FROM aq_books",
    )
    check("AND, OR and NOT in the FILTER", got == want, (got, want))
    check("and the answer is the rows'", got["pub_av"] == 3, got)


async def test_lookups_and_expressions(db: Database) -> None:
    print("[b] lookups, F() on the right, IN")
    got = await AqBook.objects.aggregate(
        pricey=Count("id", filter=Q(price__gte=12)),
        loss=Count("id", filter=Q(cost__gt=F("price"))),
        kinds=Sum("price", filter=Q(kind__in=["link", "video"])),
        prefix=Count("id", filter=Q(title__startswith="t1")),
    )
    want = await oracle(
        db,
        "SELECT COUNT(id) FILTER (WHERE price >= 12) AS pricey, "
        "COUNT(id) FILTER (WHERE cost > price) AS loss, "
        "SUM(price) FILTER (WHERE kind IN ('link', 'video')) AS kinds, "
        "COUNT(id) FILTER (WHERE title LIKE 't1%') AS prefix FROM aq_books",
    )
    check("each lookup filters what it names", got == want, (got, want))


async def test_negation_keeps_null_rows(db: Database) -> None:
    print("[c] a negated leaf on a nullable column counts the NULL rows")
    got = await AqBook.objects.aggregate(n=Count("id", filter=~Q(label="x")))
    want = await oracle(
        db,
        "SELECT COUNT(id) FILTER (WHERE label IS DISTINCT FROM 'x') AS n FROM aq_books",
    )
    check("as exclude(label='x') would", got == want and got["n"] == 4, (got, want))
    excluded = await AqBook.objects.exclude(label="x").count()
    check("and agrees with exclude()", got["n"] == excluded, (got, excluded))


async def test_forward_traversal(db: Database) -> None:
    print("[d] a forward traversal in the FILTER is joined for")
    got = await AqBook.objects.aggregate(
        ann=Count("id", filter=Q(author__name="ann")),
        top=Max("price", filter=Q(author__name__in=["bob", "cid"])),
    )
    want = await oracle(
        db,
        "SELECT COUNT(b.id) FILTER (WHERE a.name = 'ann') AS ann, "
        "MAX(b.price) FILTER (WHERE a.name IN ('bob', 'cid')) AS top "
        "FROM aq_books b LEFT JOIN aq_authors a ON a.id = b.author_id",
    )
    check("the joined column is read", got == want, (got, want))
    beside = await AqBook.objects.filter(status="published").aggregate(
        ann=Count("id", filter=Q(author__name="ann") | Q(featured=True))
    )
    check("beside a filter of the queryset", beside == {"ann": 2}, beside)


async def test_reverse_relation_is_an_exists(db: Database) -> None:
    print("[e] a reverse relation in the FILTER is a correlated EXISTS")
    got = await AqAuthor.objects.aggregate(
        wrote_t1=Count("id", filter=Q(aqbook__title="t1")),
        wrote_video=Count("id", filter=Q(aqbook__kind="video")),
        total=Count("id"),
    )
    want = await oracle(
        db,
        "SELECT COUNT(a.id) FILTER (WHERE EXISTS (SELECT 1 FROM aq_books b "
        "WHERE b.author_id = a.id AND b.title = 't1')) AS wrote_t1, "
        "COUNT(a.id) FILTER (WHERE EXISTS (SELECT 1 FROM aq_books b "
        "WHERE b.author_id = a.id AND b.kind = 'video')) AS wrote_video, "
        "COUNT(a.id) AS total FROM aq_authors a",
    )
    check("each author counted once", got == want, (got, want))
    check(
        "not once per matching book (ann and bob each wrote a t1)",
        got["wrote_t1"] == 2,
        got,
    )


async def test_mapping_form_is_the_same_condition(db: Database) -> None:
    print("[f] filter_expr is Q(**filter_expr)")
    got = await AqBook.objects.aggregate(
        a=Count("id", filter_expr={"kind": "article", "featured": True}),
        b=Count("id", filter=Q(kind="article", featured=True)),
        c=Count("id", filter=Q(status="published"), filter_expr={"kind": "video"}),
    )
    check("same answer both spellings", got["a"] == got["b"] == 2, got)
    check("both given means both hold", got["c"] == 1, got)


async def test_annotate(db: Database) -> None:
    print("[g] a FILTER aggregate in annotate()")
    rows = (
        await AqBook.objects.values("kind")
        .annotate(n=Count("id", filter=Q(status="published") | Q(featured=True)))
        .all()
    )
    got = sorted((r["kind"], r["n"]) for r in rows)
    want_rows = await db.query(
        "SELECT kind, COUNT(id) FILTER (WHERE status = 'published' OR featured) "
        "AS n FROM aq_books GROUP BY kind"
    )
    want = sorted((r["kind"], r["n"]) for r in want_rows)
    check("per group", got == want, (got, want))


async def test_refusals() -> None:
    print("[h] what is refused")
    try:
        Count("id", filter={"kind": "article"})
        check("a mapping passed as filter= is refused", False, "accepted")
    except TypeError as exc:
        check("a mapping passed as filter= is refused", "takes a Q" in str(exc), exc)
    try:
        await AqBook.objects.aggregate(n=Count("id", filter=Q(nosuch="x")))
        check("an unknown key is refused by name", False, "accepted")
    except (ValueError, NotImplementedError) as exc:
        check("an unknown key is refused by name", "nosuch" in str(exc), str(exc))
    try:
        Count("id", filter=Q(**{"kind = 'x' OR 1=1 --": True})).as_sql()
        check("an injected key is refused", False, "accepted")
    except ValueError as exc:
        check("an injected key is refused", True, str(exc))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await seed(db)
        await test_one_statement_for_the_stats(db)
        await test_lookups_and_expressions(db)
        await test_negation_keeps_null_rows(db)
        await test_forward_traversal(db)
        await test_reverse_relation_is_an_exists(db)
        await test_mapping_form_is_the_same_condition(db)
        await test_annotate(db)
        await test_refusals()
        for model in (AqBook, AqAuthor):
            await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
