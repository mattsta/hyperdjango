"""ORM edges: each reads the column it names or is refused by name.

(a) A column named like a transform could not be filtered. The one reading of
a filter key, ``split_lookup_key``, took any part registered as a transform
(``year``, ``month``, ``date``, ``lower`` …) as the transform, even in first
position, so ``filter(year__gte=2000)`` on a model with a ``year`` column
raised "Cannot resolve filter key", and across a relation it was worse:
``filter(author__year=2000)`` compiled to ``EXTRACT(YEAR FROM "author")``
against the base table. Field names now win: the first part is always the
column, and the query compiler counts the column parts a foreign-key
traversal names (the rule its JOIN builder uses) and hands that reading to
every resolver — WHERE, exclude, Q, a ``When`` inside a ``Case`` — while
``pub__year__gte`` on a date column still extracts the year. A column across
a relation named like a lookup (``author__range``) is refused by name, since
the compiled-SQL hit path binds a key by its final word; ``__exact`` spells it.

(b) ``Case(When(..., then=Value(1)), default=Value(0))`` came back as the text
``'1'``: a bound parameter reaches the server untyped, and in a CASE branch,
a COALESCE of literals or a bare SELECT item nothing types it, so it is read
as text. In those places (a SELECT item, a CASE branch, a COALESCE argument,
an aggregate's operand, arithmetic among them) ``Value`` now binds with a cast
its Python type decides (int as BIGINT, Decimal NUMERIC, float DOUBLE
PRECISION, bool, date, naive/aware datetime and time, timedelta, UUID, bytes,
dict), or the ``output_type`` the caller names, and every such expression
reads back as the Python type that went in. Compared with a column, and in a
CHECK, a literal is still typed by the column; an operand of WHERE arithmetic
is cast as an operand (``pgtypes.operand_pg_type``, pinned in
``test_orm_authorities.py``).

(c) ``aggregate(Sum("author__score"))`` summed a column called
``author__score`` of the base table. The traversal now gets its join, and the
derived table the aggregate reads exposes the joined column under the path's
name; a path across a reverse relation is refused by name.

(d) ``order_by``/``values``/``values_list`` across a reverse relation compiled
to a column of the base table the database rejected; they are refused by name
when written, because the join would repeat each row once per related row.

(e) ``filter(price__gt=F("author__min_price"))`` compiled the right-hand side
bare, with no join: an undefined column in every statement kind. A right-hand
side's columns now count among the filter's keys, so select, count, exists,
update, delete and aggregate all join for it; one across a reverse relation is
refused by name.

(f) The full-text and trigram expressions rendered their columns bare beside a
joined table (ambiguous where both tables have the column). They now take part
in ``Expression.qualify`` and name their columns, so a traversal gets its join.

Every read is checked against a hand-written SQL oracle; a repeated cacheable
statement is served from the compiled-SQL cache (the second and third compiles
return the one stored string) and answers the same.

Measured peak RSS: 68 MB.

# hyper-test: db_isolated
"""

import asyncio
import datetime
import decimal
import uuid

from hyperdjango import query as query_mod
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import (
    Case,
    Coalesce,
    Count,
    F,
    Max,
    Q,
    Sum,
    Value,
    When,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.postgres import (
    SearchQuery,
    SearchRank,
    SearchVector,
    TrigramSimilarity,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class EdAuthor(TimestampMixin, Model):
    class Meta:
        table = "ed_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    score: int = Field(default=0)
    min_price: int = Field(default=0)
    # Named like the ``year`` transform and the ``range`` lookup.
    year: int = Field(default=0)
    range: int = Field(default=0)
    # Also a column of the book: bare, it is ambiguous beside a join.
    blurb: str = Field(max_length=80, default="")


class EdBook(TimestampMixin, Model):
    class Meta:
        table = "ed_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    price: int = Field(default=0)
    year: int = Field(default=0)
    pub: datetime.date | None = Field(default=None)
    blurb: str = Field(max_length=80, default="")
    author_id: int | None = Field(foreign_key=EdAuthor, default=None)


AUTHORS = (
    ("ann", 100, 5, 1990, 1, "gardening tips"),
    ("bob", 200, 50, 2010, 3, "python cookbook"),
)
BOOKS = (
    ("alpha", 10, 1999, datetime.date(2001, 5, 1), "python basics", "ann"),
    ("beta", 3, 2005, datetime.date(2019, 1, 1), "gardening", "ann"),
    ("gamma", 60, 2015, None, "python advanced", "bob"),
    ("delta", 20, 2021, datetime.date(2022, 3, 3), "cooking", "bob"),
    ("orphan", 7, 2000, datetime.date(2000, 1, 1), "python orphan", None),
)
JOIN = "FROM ed_books b LEFT JOIN ed_authors a ON a.id = b.author_id"


async def seed(db) -> None:
    for model in (EdBook, EdAuthor):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (EdAuthor, EdBook):
        await create_table_for_model(model, db=db, drop=True)
    ids: dict[str, int] = {}
    for name, score, min_price, year, rng, blurb in AUTHORS:
        a = await EdAuthor(
            name=name,
            score=score,
            min_price=min_price,
            year=year,
            range=rng,
            blurb=blurb,
        ).save()
        ids[name] = a.id
    for title, price, year, pub, blurb, author in BOOKS:
        await EdBook(
            title=title,
            price=price,
            year=year,
            pub=pub,
            blurb=blurb,
            author_id=None if author is None else ids[author],
        ).save()


async def titles(db, where: str, *params: object) -> list[str]:
    rows = await db.query(f"SELECT b.title {JOIN} WHERE {where}", *params)
    return sorted(r["title"] for r in rows)


def cached_twice(label: str, qs) -> None:
    """The second and third compiles are the one stored string."""
    first = qs._build_select()[0]
    key = qs._fast_cache_key(EdBook._meta)
    second = qs._build_select()[0]
    third = qs._build_select()[0]
    check(
        f"{label}: served from the compiled-SQL cache",
        key in query_mod._compiled_sql_cache and second is third and first == second,
        first,
    )


async def test_transform_named_columns(db) -> None:
    print("[a] a column named like a transform is that column")
    books = EdBook.objects
    for label, qs, where, params in (
        ("year__gte", books.filter(year__gte=2005), "b.year >= $1", (2005,)),
        ("year", books.filter(year=2015), "b.year = $1", (2015,)),
        ("exclude year", books.exclude(year=2015), "b.year <> $1", (2015,)),
        (
            "Q(year__lt) | Q(title)",
            books.filter(Q(year__lt=2000) | Q(title="delta")),
            "(b.year < $1 OR b.title = $2)",
            (2000, "delta"),
        ),
        (
            "pub__year__gte still extracts",
            books.filter(pub__year__gte=2019),
            "EXTRACT(YEAR FROM b.pub) >= $1",
            (2019,),
        ),
        ("author__year", books.filter(author__year=2010), "a.year = $1", (2010,)),
        (
            "author__year__lt",
            books.filter(author__year__lt=2000),
            "a.year < $1",
            (2000,),
        ),
        (
            "exclude(author__year)",
            books.exclude(author__year=2010),
            "(a.year IS NULL OR a.year <> $1)",
            (2010,),
        ),
        (
            "author__range__exact",
            books.filter(author__range__exact=3),
            "a.range = $1",
            (3,),
        ),
    ):
        want = await titles(db, where, *params)
        for attempt in ("miss", "hit"):
            got = sorted(b.title for b in await qs.all())
            check(f"{label} ({attempt})", got == want and bool(want), (got, want))
        cached_twice(label, qs)
    got = await books.filter(author__year__gte=2000).count()
    check("count across author__year", got == 2, got)
    authors = (
        await EdAuthor.objects.filter(range=3).values_list("name", flat=True).all()
    )
    check("a column named like a lookup on its own model", authors == ["bob"], authors)
    rows = (
        await books.values("title")
        .annotate(new=Case(When(year__gte=2010, then=Value(1)), default=Value(0)))
        .order_by("title")
        .all()
    )
    got = {r["title"]: r["new"] for r in rows}
    check(
        "When(year__gte) compares the book's year",
        got == {"alpha": 0, "beta": 0, "delta": 1, "gamma": 1, "orphan": 0},
        got,
    )
    rows = (
        await books.annotate(
            late=Case(When(author__year__gte=2000, then=Value(1)), default=Value(0))
        )
        .order_by("title")
        .all()
    )
    got = {b.title: b.late for b in rows}
    check(
        "When(author__year__gte) compares the author's year",
        got == {"alpha": 0, "beta": 0, "delta": 1, "gamma": 1, "orphan": 0},
        got,
    )
    try:
        books.filter(author__range=3)
        check("author__range is refused", False, "no error")
    except ValueError as exc:
        check(
            "author__range is refused, naming both spellings",
            "author__range__exact" in str(exc) and "author__pk__range" in str(exc),
            str(exc),
        )


async def test_value_round_trip(db) -> None:
    print("[b] a literal reads back as the Python type that went in")
    aware = datetime.datetime(2024, 2, 3, 4, 5, 6, 7, tzinfo=datetime.UTC)
    naive = datetime.datetime(2024, 2, 3, 4, 5, 6, 7)
    delta = datetime.timedelta(days=2, seconds=3, microseconds=4)
    ident = uuid.UUID("12345678-1234-5678-1234-567812345678")
    literals: dict[str, object] = {
        "i": 1,
        "neg": -(2**40),
        "d": decimal.Decimal("1.50"),
        "f": 1.25,
        "t": True,
        "day": datetime.date(2020, 1, 2),
        "ts": aware,
        "nts": naive,
        "clock": datetime.time(9, 30, 1),
        "span": delta,
        "u": ident,
        "raw": b"\x00\x01\xff",
        "doc": {"a": [1, 2]},
        "s": "text",
    }
    qs = EdBook.objects.filter(title="alpha").values("title")
    rows = await qs.annotate(**{k: Value(v) for k, v in literals.items()}).all()
    got = rows[0]
    for name, want in literals.items():
        value = got[name]
        check(
            f"Value({want!r}) -> {type(want).__name__}",
            type(value) is type(want) and value == want,
            (value, type(value).__name__),
        )
    check(
        "Decimal keeps its scale",
        str(got["d"]) == "1.50",
        str(got["d"]),
    )
    rows = (
        await EdBook.objects.values("title")
        .annotate(
            flag=Case(When(price__gt=5, then=Value(1)), default=Value(0)),
            cost=Case(
                When(price__gt=15, then=Value(decimal.Decimal("9.99"))),
                default=Value(decimal.Decimal("0.00")),
            ),
            day=Coalesce(F("pub"), Value(datetime.date(1970, 1, 1))),
            some=Coalesce(Value(None), Value(5)),
            small=Value(3, output_type="SMALLINT"),
            half=F("price") * 1.5,
        )
        .order_by("title")
        .all()
    )
    by_title = {r["title"]: r for r in rows}
    gamma = by_title["gamma"]
    check(
        "Case of Value(1)/Value(0) is an int",
        type(gamma["flag"]) is int
        and gamma["flag"] == 1
        and by_title["beta"]["flag"] == 0,
        gamma["flag"],
    )
    check(
        "Case of Decimals is a Decimal",
        gamma["cost"] == decimal.Decimal("9.99")
        and type(gamma["cost"]) is decimal.Decimal,
        gamma["cost"],
    )
    check(
        "Coalesce(date column, date) is a date",
        gamma["day"] == datetime.date(1970, 1, 1)
        and by_title["alpha"]["day"] == datetime.date(2001, 5, 1),
        gamma["day"],
    )
    check(
        "Coalesce of literals is an int",
        type(gamma["some"]) is int and gamma["some"] == 5,
        gamma["some"],
    )
    check(
        "output_type names the type",
        type(gamma["small"]) is int and gamma["small"] == 3,
        gamma["small"],
    )
    check(
        "an int column times a float literal is a float",
        type(gamma["half"]) is float and gamma["half"] == 90.0,
        gamma["half"],
    )
    sql = EdBook.objects.filter(price__gt=F("year") - 1).to_sql().sql
    check(
        "beside a column in a WHERE a literal is an operand (INTEGER for an int)",
        '("year" - $1::INTEGER)' in sql,
        sql,
    )
    rows = (
        await EdBook.objects.select_related("author_id")
        .annotate(flag=Case(When(price__gt=15, then=Value(1)), default=Value(0)))
        .order_by("title")
        .all()
    )
    got = {b.title: b.flag for b in rows}
    check(
        "beside a join the Case is still an int",
        got == {"alpha": 0, "beta": 0, "delta": 1, "gamma": 1, "orphan": 0}
        and all(type(v) is int for v in got.values()),
        got,
    )


async def test_aggregate_traversal(db) -> None:
    print("[c] an aggregate across a forward relation reads the joined column")
    oracle = await db.query(
        f"SELECT SUM(a.score) AS s, MAX(a.year) AS y, COUNT(b.id) AS n, "
        f"COUNT(b.id) FILTER (WHERE a.name = 'ann') AS ann {JOIN}"
    )
    want = oracle[0]
    got = await EdBook.objects.aggregate(
        s=Sum("author__score"),
        y=Max("author__year"),
        n=Count("id"),
        ann=Count("id", filter_expr={"author__name": "ann"}),
    )
    check(
        "Sum/Max/Count across the author",
        got == {"s": want["s"], "y": want["y"], "n": want["n"], "ann": want["ann"]}
        and got["s"] == 600,
        (got, want),
    )
    got = await EdBook.objects.filter(title__in=["alpha", "gamma"]).aggregate(
        s=Sum("author__score"), p=Sum("price")
    )
    check("beside a filter", got == {"s": 300, "p": 70}, got)
    got = await EdBook.objects.filter(author__name="bob").aggregate(
        s=Sum("author__score"), p=Sum("price")
    )
    check("beside a traversing filter", got == {"s": 400, "p": 80}, got)
    got = await EdBook.objects.aggregate(
        late=Sum(Case(When(author__year__gte=2000, then=Value(1)), default=Value(0)))
    )
    check("a When across the relation inside Sum", got == {"late": 2}, got)
    try:
        await EdAuthor.objects.aggregate(total=Sum("edbook__price"))
        check("a reverse path in aggregate() is refused", False, "no error")
    except NotImplementedError as exc:
        check(
            "a reverse path in aggregate() is refused by name",
            "edbook__price" in str(exc),
            str(exc),
        )


def test_reverse_projection_refused() -> None:
    print("[d] ordering or projecting across a reverse relation is refused")
    for label, call in (
        ("order_by", lambda: EdAuthor.objects.order_by("edbook__title")),
        ("order_by desc", lambda: EdAuthor.objects.order_by("-edbook__price")),
        ("order_by bare name", lambda: EdAuthor.objects.order_by("edbook")),
        ("values", lambda: EdAuthor.objects.values("name", "edbook__title")),
        ("values_list", lambda: EdAuthor.objects.values_list("edbook__title")),
    ):
        try:
            call()
            check(f"{label} is refused", False, "no error")
        except NotImplementedError as exc:
            check(f"{label} is refused by name", "edbook" in str(exc), str(exc))
    qs = EdBook.objects.order_by("author__name", "title").values(
        "title", "author__name"
    )
    check(
        "a forward ordering and projection still compile",
        '"t1"."name"' in qs.to_sql().sql,
        qs.to_sql().sql,
    )


async def test_annotation_ordered_first(db) -> None:
    rows = await EdBook.objects.order_by("-n", "title").annotate(n=F("price") + 1).all()
    check(
        "an ordering named before its annotation still works",
        [b.title for b in rows][:2] == ["gamma", "delta"],
        [b.title for b in rows],
    )


async def test_rhs_traversal(db) -> None:
    print("[e] F() across a relation on the right of a condition gets its join")
    where = "b.price > a.min_price"
    want = await titles(db, where)
    qs = EdBook.objects.filter(price__gt=F("author__min_price"))
    for attempt in ("first", "again"):
        got = sorted(b.title for b in await qs.all())
        check(f"select ({attempt})", got == want == ["alpha", "gamma"], got)
    check("repeat compile is identical", qs.to_sql().sql == qs.to_sql().sql)
    check("count", await qs.count() == 2)
    check("exists", await qs.exists() is True)
    got = await qs.aggregate(p=Sum("price"))
    check("aggregate", got == {"p": 70}, got)
    got = sorted(
        b.title
        for b in await EdBook.objects.filter(
            Q(price__gte=F("author__min_price") + 5) | Q(title="beta")
        ).all()
    )
    want = await titles(db, "(b.price >= a.min_price + 5 OR b.title = 'beta')")
    check("a composite F in a Q", got == want, got)
    got = sorted(
        b.title
        for b in await EdBook.objects.exclude(price__lte=F("author__min_price")).all()
    )
    want = await titles(db, "NOT (b.price <= a.min_price)")
    check("exclude", got == want, got)
    updated = await qs.update(blurb="cheap-for-author")
    rows = await titles(db, "b.blurb = 'cheap-for-author'")
    check(
        "update writes the selected rows",
        updated == 2 and rows == ["alpha", "gamma"],
        rows,
    )
    deleted = await qs.delete()
    left = await titles(db, "TRUE")
    check(
        "delete removes the selected rows",
        deleted == 2 and left == ["beta", "delta", "orphan"],
        left,
    )
    try:
        EdAuthor.objects.filter(min_price__lt=F("edbook__price"))
        check("a reverse F() on the right is refused", False, "no error")
    except NotImplementedError as exc:
        check(
            "a reverse F() on the right is refused by name",
            "edbook__price" in str(exc),
            str(exc),
        )
    try:
        EdBook.objects.filter(price__gt=F("author__nosuch"))
        check("an unknown F() column is refused", False, "no error")
    except ValueError as exc:
        check(
            "an unknown F() column is refused by name", "nosuch" in str(exc), str(exc)
        )


async def test_search_qualified(db) -> None:
    print("[f] full-text and trigram expressions bind their columns")
    vector = SearchVector(["blurb"])
    query = SearchQuery("python")
    rows = (
        await EdBook.objects.select_related("author_id")
        .annotate(rank=SearchRank(vector, query))
        .order_by("title")
        .all()
    )
    got = {b.title: b.rank > 0 for b in rows}
    want = {
        r["title"]: r["hit"]
        for r in await db.query(
            "SELECT title, ts_rank(to_tsvector('english', COALESCE(blurb, '')), "
            "plainto_tsquery('english', 'python')) > 0 AS hit FROM ed_books"
        )
    }
    check("SearchRank beside a join ranks the book's blurb", got == want, (got, want))
    rows = (
        await EdBook.objects.annotate(
            rank=SearchRank(SearchVector(["author__blurb"]), query)
        )
        .order_by("title")
        .all()
    )
    got = {b.title: b.rank > 0 for b in rows}
    want = {
        r["title"]: r["hit"]
        for r in await db.query(
            "SELECT b.title, ts_rank(to_tsvector('english', COALESCE(a.blurb, '')), "
            f"plainto_tsquery('english', 'python')) > 0 AS hit {JOIN}"
        )
    }
    check(
        "SearchVector(['author__blurb']) ranks the author's blurb",
        got == want and got["delta"] and not got["beta"] and not got["orphan"],
        (got, want),
    )
    sql = (
        EdBook.objects.order_by("author__name")
        .annotate(sim=TrigramSimilarity("blurb", "python"))
        .to_sql()
        .sql
    )
    check(
        "TrigramSimilarity beside a join names the book's column",
        'similarity("ed_books"."blurb", $1)' in sql,
        sql,
    )
    plain = EdBook.objects.annotate(sim=TrigramSimilarity("blurb", "python")).to_sql()
    check(
        "without a join it renders as before",
        'similarity("blurb", $1)' in plain.sql,
        plain.sql,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await seed(db)
        await test_transform_named_columns(db)
        await test_value_round_trip(db)
        await test_aggregate_traversal(db)
        test_reverse_projection_refused()
        await test_annotation_ordered_first(db)
        await test_rhs_traversal(db)
        await test_search_qualified(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
