"""ORM leftovers: statements that compiled to SQL PostgreSQL refuses, or to
the wrong rows, and one constraint name spelled two ways.

(a) An annotation values() names. ``annotate(v=F("price") + 1).values("title",
"v")`` compiled to ``SELECT "title", "v", ("price" + $1) AS v`` — the values()
field was qualified as a column and the annotation appended beside it, so the
statement named a column ``v`` the table does not have. The annotation is now
the SELECT item at the position values() gave it, once (``values_list("v",
flat=True)`` reads position 0), and the rows carry it once. An aggregate
annotation values() names is the value per group and is left out of GROUP BY.

(b) A sliced aggregate. ``order_by("price").limit(2).aggregate(Sum("price"))``
summed every row: the aggregate statement never carried the LIMIT (and a LIMIT
on it would limit the one result row). A sliced queryset now aggregates over a
derived table whose inner SELECT carries the ordering, the LIMIT and the
OFFSET, joined for an ordering or a filter that traverses.

(c) A literal inside SET arithmetic. ``update(floor=F("floor") + 1.4)`` over an
integer column compiled to ``"floor" = ("floor" + $1)``: the server read the
untyped ``$1`` as an integer from its column and refused 1.4. The SET operand
is now rendered as an operand (``Expression.as_operand_sql``), cast to its own
type, and the result is assigned to the column; a bare Value is still assigned
untyped, taking the column's type.

(d) ``pk`` in an annotation or aggregate. ``annotate(k=F("pk"))``,
``aggregate(n=Count("pk"))`` and ``annotate(a=F("author__pk"))`` rendered
``"pk"`` — an undefined column. The column a statement's scope gives a path is
now read with the model's reading of a ``pk`` alias (the primary-key column,
across hops too); a composite key is refused by name.

(e) A ``When(pk=...)`` on a filter's right-hand side.
``filter(price=Case(When(pk=..., then=F("price")), default=Value(-1)))``
compiled the condition with the model-free key reading, ``"pk" = $1``: the
right-hand side's scope never carried the statement's splitter. It does now,
with or without a join.

(f) What a UNIQUE constraint is called. A fresh table's inline UNIQUE (a
column's, or ``Meta.unique_together``'s) gets PostgreSQL's
``<table>_<cols>_key`` and the repair adds a missing one under that name, but
``makemigrations`` wrote ``uq_<table>_<cols>``. ``migrations.
unique_constraint_name`` is now the one name; ``makemigrations`` and the
repair rename a constraint found under the old name.

Measured peak RSS: 65 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Case, Count, F, Max, Sum, Value, When
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    Operation,
    RenameConstraint,
    SchemaDiffer,
    SchemaRepairer,
    legacy_unique_constraint_name,
    unique_constraint_name,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class LoAuthor(TimestampMixin, Model):
    class Meta:
        table = "lo_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    score: int = Field(default=0)


class LoBook(TimestampMixin, Model):
    class Meta:
        table = "lo_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    price: int = Field(default=0)
    floor: int = Field(default=0)
    author_id: int | None = Field(foreign_key=LoAuthor, default=None)


class LoPair(TimestampMixin, Model):
    class Meta:
        table = "lo_pairs"

    left: int = Field(primary_key=True)
    right: int = Field(primary_key=True)
    v: int = Field(default=0)


class LoTag(TimestampMixin, Model):
    class Meta:
        table = "lo_tags"
        unique_together = [("grp", "code")]

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)
    grp: str = Field()
    code: str = Field()


AUTHORS = (("ann", 10), ("bob", 20))
# title, price, floor, author
BOOKS = (
    ("alpha", 10, 9, "ann"),
    ("beta", 11, 9, "ann"),
    ("gamma", 12, 10, "bob"),
    ("delta", 30, 29, None),
)


async def seed(db) -> dict[str, int]:
    for model in (LoBook, LoAuthor, LoPair, LoTag):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (LoAuthor, LoBook, LoPair, LoTag):
        await create_table_for_model(model, db=db)
    authors: dict[str, int] = {}
    for name, score in AUTHORS:
        authors[name] = (await LoAuthor(name=name, score=score).save()).id
    ids: dict[str, int] = {}
    for title, price, floor, author in BOOKS:
        book = await LoBook(
            title=title,
            price=price,
            floor=floor,
            author_id=None if author is None else authors[author],
        ).save()
        ids[title] = book.id
    return ids


async def test_values_annotation(db) -> None:
    print("[a] an annotation values() names is one SELECT item")
    qs = LoBook.objects.annotate(v=F("price") + 1)
    sql = qs.values("title", "v").to_sql().sql
    check(
        "the annotation is emitted once and never as a bare column",
        sql.count(" AS v") == 1 and ', "v"' not in sql and ", v," not in sql,
        sql,
    )
    rows = await qs.values("title", "v").order_by("price").all()
    check(
        "values() rows carry the annotation once, with its value",
        rows == [{"title": t, "v": p + 1} for t, p, _, _ in BOOKS],
        rows,
    )
    flat = await qs.values_list("v", flat=True).order_by("price").all()
    check(
        "values_list(flat=True) of an annotation reads the annotation",
        flat == [p + 1 for _, p, _, _ in BOOKS],
        flat,
    )
    pairs = await qs.values_list("v", "title").order_by("price").all()
    check(
        "values_list() tuples in the order values() named, annotation first",
        pairs == [(p + 1, t) for t, p, _, _ in BOOKS],
        pairs,
    )
    grouped = (
        await LoBook.objects.values("author_id")
        .annotate(n=Count("id"))
        .values("author_id", "n")
        .order_by("author_id")
        .all()
    )
    want = await db.query(
        "SELECT author_id, COUNT(id) AS n FROM lo_books GROUP BY author_id "
        "ORDER BY author_id"
    )
    check(
        "an aggregate annotation values() names is the value per group",
        grouped == [dict(r) for r in want],
        (grouped, want),
    )


async def test_sliced_aggregate(db) -> None:
    print("[b] a sliced aggregate aggregates the slice")
    books = LoBook.objects
    for label, qs, sql in (
        (
            "the two cheapest",
            books.order_by("price").limit(2),
            "SELECT price FROM lo_books ORDER BY price LIMIT 2",
        ),
        (
            "an offset window",
            books.order_by("price").offset(1).limit(2),
            "SELECT price FROM lo_books ORDER BY price LIMIT 2 OFFSET 1",
        ),
        (
            "the priciest of a traversing filter",
            books.filter(author__name="ann").order_by("-price").limit(1),
            "SELECT b.price FROM lo_books b JOIN lo_authors a ON a.id = b.author_id "
            "WHERE a.name = 'ann' ORDER BY b.price DESC LIMIT 1",
        ),
        (
            "ordered across a join",
            books.filter(author_id__isnull=False)
            .order_by("-author__score", "price")
            .limit(2),
            "SELECT b.price FROM lo_books b JOIN lo_authors a ON a.id = b.author_id "
            "ORDER BY a.score DESC, b.price LIMIT 2",
        ),
    ):
        got = await qs.aggregate(total=Sum("price"), top=Max("price"))
        rows = await db.query(sql)
        prices = [r["price"] for r in rows]
        check(
            f"{label}: SUM and MAX of the slice",
            got == {"total": sum(prices), "top": max(prices)},
            (got, prices),
        )
    whole = await books.order_by("price").aggregate(total=Sum("price"))
    check(
        "an unsliced aggregate still reads every row",
        whole == {"total": sum(p for _, p, _, _ in BOOKS)},
        whole,
    )


async def test_set_operands(db) -> None:
    print("[c] a literal in SET arithmetic is typed as an operand")
    want = {
        r["title"]: r["v"]
        for r in await db.query(
            "SELECT title, (floor + 1.4::float8)::integer AS v FROM lo_books"
        )
    }
    await LoBook.objects.update(floor=F("floor") + 1.4)
    got = {r["title"]: r["floor"] for r in await db.query("SELECT * FROM lo_books")}
    check("float beside an integer column", got == want, (got, want))
    await LoBook.objects.filter(title="alpha").update(floor=Value(3))
    alpha = await db.query_val("SELECT floor FROM lo_books WHERE title = 'alpha'")
    check("a bare Value is assigned as before", alpha == 3, alpha)


async def test_pk_alias_columns(db, ids: dict[str, int]) -> None:
    print("[d] pk in an annotation or aggregate is the primary-key column")
    rows = await (
        LoBook.objects.annotate(k=F("pk")).values("title", "k").order_by("id").all()
    )
    check(
        "annotate(k=F('pk')) reads the id",
        rows == [{"title": t, "k": ids[t]} for t, *_ in BOOKS],
        rows,
    )
    got = await LoBook.objects.aggregate(n=Count("pk"), m=Max(F("pk")))
    check(
        "aggregate(Count('pk'), Max(F('pk')))",
        got == {"n": len(BOOKS), "m": max(ids.values())},
        got,
    )
    rows = await (
        LoBook.objects.filter(author_id__isnull=False)
        .annotate(a=F("author__pk"))
        .values("author_id", "a")
        .all()
    )
    check(
        "annotate(a=F('author__pk')) reads the author's id",
        bool(rows) and all(r["a"] == r["author_id"] for r in rows),
        rows,
    )
    got = await LoBook.objects.filter(title="gamma").aggregate(s=Sum("author__pk"))
    bob = await db.query_val("SELECT id FROM lo_authors WHERE name = 'bob'")
    check("aggregate over author__pk", got == {"s": bob}, got)
    refused = ""
    try:
        LoPair.objects.annotate(k=F("pk")).to_sql()
    except ValueError as exc:
        refused = str(exc)
    check(
        "F('pk') on a composite key is refused, naming the members",
        "left" in refused and "right" in refused,
        refused,
    )


async def test_when_pk_on_rhs(db, ids: dict[str, int]) -> None:
    print("[e] When(pk=) on a filter's right-hand side")
    alpha = ids["alpha"]
    rhs = Case(When(pk=alpha, then=F("price")), default=Value(-1))
    got = sorted(
        r["title"] for r in await LoBook.objects.filter(price=rhs).values("title").all()
    )
    check("without a join: only the row the When names", got == ["alpha"], got)
    got = sorted(
        r["title"]
        for r in await LoBook.objects.filter(author__name="ann", price=rhs)
        .values("title")
        .all()
    )
    check("beside a join: the same row", got == ["alpha"], got)
    got = sorted(
        r["title"]
        for r in await LoBook.objects.exclude(price=rhs).values("title").all()
    )
    check(
        "exclude(): every other row",
        got == sorted(t for t, *_ in BOOKS if t != "alpha"),
        got,
    )


async def unique_names(db, table: str) -> list[str]:
    rows = await db.query(
        "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass($1) "
        "AND contype = 'u' ORDER BY conname",
        table,
    )
    return [r["conname"] for r in rows]


async def tag_constraint_ops(db) -> list[Operation]:
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"lo_tags"})
    )
    return SchemaDiffer._diff_constraints(
        ModelExtractor.extract(LoTag), snapshot.tables["lo_tags"]
    )


async def test_unique_name_authority(db) -> None:
    print("[f] one name for a UNIQUE constraint, the one PostgreSQL gives it")
    name_key = unique_constraint_name("lo_tags", ("name",))
    pair_key = unique_constraint_name("lo_tags", ("grp", "code"))
    check(
        "the names are PostgreSQL's",
        (name_key, pair_key) == ("lo_tags_name_key", "lo_tags_grp_code_key"),
        (name_key, pair_key),
    )
    check(
        "a fresh table carries them",
        await unique_names(db, "lo_tags") == sorted([name_key, pair_key]),
        await unique_names(db, "lo_tags"),
    )
    check("makemigrations has nothing to do", not await tag_constraint_ops(db))

    await db.execute(f"ALTER TABLE lo_tags DROP CONSTRAINT {name_key}")
    await db.execute(f"ALTER TABLE lo_tags DROP CONSTRAINT {pair_key}")
    ops = await tag_constraint_ops(db)
    check(
        "makemigrations adds missing ones under that name",
        sorted((type(op).__name__, op.name) for op in ops)
        == sorted([("AddConstraint", name_key), ("AddConstraint", pair_key)]),
        [op.description() for op in ops],
    )

    legacy_name = legacy_unique_constraint_name("lo_tags", ("name",))
    legacy_pair = legacy_unique_constraint_name("lo_tags", ("grp", "code"))
    await db.execute(f"ALTER TABLE lo_tags ADD CONSTRAINT {legacy_name} UNIQUE (name)")
    await db.execute(
        f"ALTER TABLE lo_tags ADD CONSTRAINT {legacy_pair} UNIQUE (grp, code)"
    )
    ops = await tag_constraint_ops(db)
    check(
        "makemigrations renames a constraint under the old name",
        sorted(op.up_sql() for op in ops)
        == sorted(
            [
                RenameConstraint(
                    table="lo_tags", name=legacy_name, new_name=name_key
                ).up_sql(),
                RenameConstraint(
                    table="lo_tags", name=legacy_pair, new_name=pair_key
                ).up_sql(),
            ]
        ),
        [op.description() for op in ops],
    )
    plan = await SchemaRepairer.plan(db, LoTag)
    check(
        "the repair plans the renames and nothing else of them",
        sorted((op.name, op.new_name) for op in plan.rename_constraints)
        == sorted([(legacy_name, name_key), (legacy_pair, pair_key)])
        and not plan.add_uniques
        and not plan.drop_stale_uniques,
        plan.describe(),
    )
    repair = await SchemaRepairer.repair(db, LoTag)
    check(
        "the repair renames them",
        sorted(repair.renamed_constraints) == sorted([name_key, pair_key])
        and await unique_names(db, "lo_tags") == sorted([name_key, pair_key]),
        (repair, await unique_names(db, "lo_tags")),
    )
    again = await SchemaRepairer.plan(db, LoTag)
    check("the repaired table plans no drift", not again.has_drift, again.describe())
    check("and makemigrations has nothing to do", not await tag_constraint_ops(db))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        ids = await seed(db)
        await test_values_annotation(db)
        await test_sliced_aggregate(db)
        await test_pk_alias_columns(db, ids)
        await test_when_pk_on_rhs(db, ids)
        await test_set_operands(db)
        await test_unique_name_authority(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
