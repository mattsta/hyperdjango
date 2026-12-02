"""ORM authorities: one answer to each question the ORM asks in several places.

(a) Which PostgreSQL type a Python type is. The DDL generator read it from
``migrations.PYTHON_TO_PG`` and the expression compiler, casting a literal
where nothing beside it types it, from a second table beside the expression
classes — two tables kept apart by an import cycle, free to disagree about a
type added to one. ``hyperdjango.pgtypes.PG_TYPES`` is now the one table; the
column a model declares for each Python type and the cast a literal of that
type takes are read from it, and differ only where a literal differs from a
column (an int literal's width, a datetime's zone, a str left to the server).
The gate ``tests/test_one_pg_type_authority.py`` refuses a second table.

(b) How a literal is typed inside arithmetic beside a column.
``filter(price__gt=F("floor") + 1.5)`` over integer columns compiled to
``price > (floor + $1)``; the driver sends every parameter untyped, the server
read ``$1`` as an integer from ``floor`` and refused ``1.5``; and
``filter(due__gt=F("pub") + 1)`` over date columns was refused as an
ambiguous ``date + unknown``. The query compiler now renders an expression
right-hand side's literals as operands (``Expression.as_operand_sql``), each
cast to its own type (``pgtypes.operand_pg_type``), an int that fits 32 bits
as INTEGER — what date arithmetic takes. The same rule now governs a literal
beside a column in a SELECT
item: ``annotate(next=F("pub") + 1)`` over a date column had been cast to
BIGINT, and ``date + bigint`` has no operator. The CHECK compiler renders the
same condition without casts — its text is unchanged.

(c) What an aggregate over an annotation reads.
``annotate(m=F("price") - F("floor")).aggregate(Sum("m"))`` compiled to
``SELECT SUM("m") FROM oa_books``: the annotation is a SELECT output, and the
aggregate statement never emitted it, so ``m`` was an undefined column. The
aggregate now reads a derived table whose inner SELECT carries every
annotation an aggregate names (joined for any traversal it names). An
annotation that is itself an aggregate is a value per group, and the
aggregate over it reads the queryset's grouped rows; without ``values()`` to
group by, or naming a column those rows do not hold, it is refused by name.

(d) What ``pk`` means in a ``When``. ``filter(pk=...)`` and
``filter(author__pk=...)`` are rewritten to the primary-key column at the
filter entry; a ``When`` condition is not a filter, reaches no such entry, and
compiled ``"pk" = $1`` — an undefined column — in an annotation, an aggregate
and an UPDATE's SET. The model's reading of a key (``model_key_splitter``) now
reads a ``pk`` alias as the column it stands for, and every statement that
binds a ``When`` hands it that reading, with or without a join. A composite
primary key is no one column and is refused by name.

(e) What a foreign key is called. A fresh table's inline ``REFERENCES`` gets
PostgreSQL's ``<table>_<column>_fkey`` (shortened past 63 bytes the way
PostgreSQL shortens it), and the schema repair adds a missing key under that
name, but ``makemigrations`` — a key added to an existing column, a key a
cycle-broken CREATE TABLE defers — wrote ``fk_<table>_<column>``: one database
held its keys under two conventions depending on which producer made them.
``migrations.foreign_key_name`` is now the one name every producer writes;
``makemigrations`` and the repair both rename a key found under the old name.

Measured peak RSS: 66 MB.

# hyper-test: db_isolated
"""

import asyncio
import datetime
import decimal
import uuid

from hyperdjango.constraints import compile_condition
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Avg, Case, Count, F, Max, Q, Sum, Value, When
from hyperdjango.migrations import (
    CreateTable,
    DatabaseIntrospector,
    ModelColumn,
    ModelExtractor,
    Operation,
    RenameConstraint,
    SchemaDiffer,
    SchemaRepairer,
    foreign_key_name,
    legacy_foreign_key_name,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, _field_to_sql_type, create_table_for_model
from hyperdjango.pgtypes import PG_TYPES, literal_pg_type
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class OaTyped(TimestampMixin, Model):
    """One column per Python type the authority maps."""

    class Meta:
        table = "oa_typed"

    id: int = Field(primary_key=True, auto=True)
    c_int: int = Field(default=0)
    c_float: float = Field(default=0.0)
    c_str: str = Field(default="")
    c_bool: bool = Field(default=False)
    c_dict: dict[str, int] = Field(default_factory=dict)
    c_bytes: bytes = Field(default=b"")
    c_datetime: datetime.datetime | None = Field(default=None)
    c_date: datetime.date | None = Field(default=None)
    c_time: datetime.time | None = Field(default=None)
    c_timedelta: datetime.timedelta | None = Field(default=None)
    c_uuid: uuid.UUID | None = Field(default=None)
    c_decimal: decimal.Decimal | None = Field(default=None)


# One literal of each Python type, and the column of OaTyped declared with it.
SAMPLES: tuple[tuple[type, str, object], ...] = (
    (int, "c_int", 7),
    (float, "c_float", 1.5),
    (str, "c_str", "x"),
    (bool, "c_bool", True),
    (dict, "c_dict", {"a": 1}),
    (bytes, "c_bytes", b"\x00\x01"),
    (
        datetime.datetime,
        "c_datetime",
        datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
    ),
    (datetime.date, "c_date", datetime.date(2026, 1, 2)),
    (datetime.time, "c_time", datetime.time(3, 4, 5)),
    (datetime.timedelta, "c_timedelta", datetime.timedelta(hours=1)),
    (uuid.UUID, "c_uuid", uuid.UUID(int=5)),
    (decimal.Decimal, "c_decimal", decimal.Decimal("1.50")),
)

# Where a literal is not bound as the column type its Python type declares,
# and why (see ``pgtypes.literal_pg_type``).
LITERAL_DIFFERS = {
    int: "BIGINT",  # a literal has no declared width
    str: None,  # the server's own reading, so varchar/citext/enum compare
}


def test_one_type_authority() -> None:
    print("[a] a column and a literal of one Python type are one type")
    check(
        "every Python type the table maps has a sample here",
        {kind for kind, _, _ in SAMPLES} == set(PG_TYPES),
        sorted(k.__name__ for k in PG_TYPES),
    )
    for kind, column, sample in SAMPLES:
        declared = _field_to_sql_type(OaTyped, column)
        check(
            f"{kind.__name__}: the column is the table's type",
            declared == PG_TYPES[kind],
            f"{declared} vs {PG_TYPES[kind]}",
        )
        expected = LITERAL_DIFFERS.get(kind, PG_TYPES[kind])
        check(
            f"{kind.__name__}: the literal is cast to the same authority's answer",
            literal_pg_type(sample) == expected,
            f"{literal_pg_type(sample)} vs {expected}",
        )
    check(
        "a naive time literal is TIME, a zoned one TIMETZ",
        literal_pg_type(datetime.time(1)) == "TIME"
        and literal_pg_type(datetime.time(1, tzinfo=datetime.UTC)) == "TIMETZ",
    )
    check(
        "an int past 64 bits is NUMERIC; a bool is BOOLEAN, not an int",
        literal_pg_type(2**70) == "NUMERIC" and literal_pg_type(False) == "BOOLEAN",
    )


async def test_literal_round_trip(db) -> None:
    print("[a] each literal reads back as the type that went in")
    await OaTyped(c_int=1).save()
    for kind, _, sample in SAMPLES:
        row = await OaTyped.objects.values("id").annotate(v=Value(sample)).first()
        got = row["v"]
        check(
            f"{kind.__name__}: annotate(Value(...)) round-trips",
            type(got) is type(sample) and got == sample,
            repr(got),
        )


class OaAuthor(TimestampMixin, Model):
    class Meta:
        table = "oa_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    score: int = Field(default=0)


class OaBook(TimestampMixin, Model):
    class Meta:
        table = "oa_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    price: int = Field(default=0)
    floor: int = Field(default=0)
    cost: decimal.Decimal = Field(
        default=decimal.Decimal(0), max_digits=10, decimal_places=2
    )
    pub: datetime.date | None = Field(default=None)
    due: datetime.date | None = Field(default=None)
    author_id: int | None = Field(foreign_key=OaAuthor, default=None)


AUTHORS = (("ann", 10), ("bob", 20))
# title, price, floor, cost, pub, due, author
BOOKS = (
    (
        "alpha",
        10,
        9,
        "4.00",
        datetime.date(2026, 1, 1),
        datetime.date(2026, 1, 3),
        "ann",
    ),
    (
        "beta",
        11,
        9,
        "7.50",
        datetime.date(2026, 1, 1),
        datetime.date(2026, 1, 1),
        "ann",
    ),
    (
        "gamma",
        12,
        10,
        "2.25",
        datetime.date(2026, 2, 1),
        datetime.date(2026, 2, 9),
        "bob",
    ),
    ("delta", 30, 29, "9.99", None, None, None),
)


async def seed_books(db) -> None:
    for model in (OaBook, OaAuthor):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (OaAuthor, OaBook):
        await create_table_for_model(model, db=db, drop=True)
    ids: dict[str, int] = {}
    for name, score in AUTHORS:
        author = await OaAuthor(name=name, score=score).save()
        ids[name] = author.id
    for title, price, floor, cost, pub, due, author in BOOKS:
        await OaBook(
            title=title,
            price=price,
            floor=floor,
            cost=decimal.Decimal(cost),
            pub=pub,
            due=due,
            author_id=None if author is None else ids[author],
        ).save()


async def oracle(db, where: str, *params: object) -> list[str]:
    rows = await db.query(f"SELECT title FROM oa_books WHERE {where}", *params)
    return sorted(r["title"] for r in rows)


async def titles(qs) -> list[str]:
    return sorted(row["title"] for row in await qs.values("title").all())


async def test_operand_literals(db) -> None:
    print("[b] a literal in WHERE arithmetic is typed as an operand")
    books = OaBook.objects
    for label, qs, where in (
        (
            "float beside int",
            books.filter(price__gt=F("floor") + 1.5),
            "price > floor + 1.5",
        ),
        (
            "float, exclude",
            books.exclude(price__gt=F("floor") + 1.5),
            "NOT (price > floor + 1.5)",
        ),
        (
            "float in a Q",
            books.filter(Q(price__gt=F("floor") + 1.5) | Q(title="delta")),
            "price > floor + 1.5 OR title = 'delta'",
        ),
        (
            "float in a ~Q",
            books.filter(~Q(price__lte=F("floor") * 1.1)),
            "NOT (price <= floor * 1.1)",
        ),
        (
            "Decimal beside int",
            books.filter(price__gte=F("floor") * decimal.Decimal("1.2")),
            "price >= floor * 1.2",
        ),
        (
            "Decimal beside numeric",
            books.filter(cost__lt=F("cost") * decimal.Decimal("0.5") + 3),
            "cost < cost * 0.5 + 3",
        ),
        (
            "int past 32 bits",
            books.filter(price__lt=F("floor") + 3_000_000_000),
            "price < floor + 3000000000",
        ),
        ("int beside int", books.filter(price__gt=F("floor") + 1), "price > floor + 1"),
        ("date plus days", books.filter(due__gt=F("pub") + 1), "due > pub + 1"),
        (
            "date plus timedelta",
            books.filter(due__gte=F("pub") + datetime.timedelta(days=2)),
            "due >= pub + interval '2 days'",
        ),
        (
            "across a join",
            books.filter(price__gt=F("author__score") + 0.5),
            "price > (SELECT score FROM oa_authors a WHERE a.id = author_id) + 0.5",
        ),
    ):
        got = await titles(qs)
        want = await oracle(db, where)
        check(f"{label}: the rows the SQL oracle returns", got == want, (got, want))
    sql = books.filter(price__gt=F("floor") + 1).to_sql().sql
    check(
        "an int that fits 32 bits is an INTEGER operand",
        "$1::INTEGER)" in sql,
        sql,
    )
    sql = books.filter(price__gt=F("floor") + 1.5).to_sql().sql
    check("a float is cast to its own type", "$1::DOUBLE PRECISION" in sql, sql)
    sql = books.filter(price=Value(10)).to_sql().sql
    check("a bare Value is still typed by its column", "::" not in sql, sql)


async def test_select_operands(db) -> None:
    print("[b] a literal beside a column in a SELECT item is an operand too")
    rows = (
        await OaBook.objects.filter(title="alpha")
        .values("title")
        .annotate(
            next_day=F("pub") + 1,
            ratio=F("price") * 1.5,
            both=Value(2) + Value(3),
            flag=Case(
                When(price__gt=F("floor") + 0.5, then=Value(1)), default=Value(0)
            ),
        )
        .all()
    )
    got = rows[0]
    check(
        "date + 1 is the next day",
        got["next_day"] == datetime.date(2026, 1, 2),
        repr(got["next_day"]),
    )
    check(
        "int column * 1.5 is float arithmetic", got["ratio"] == 15.0, repr(got["ratio"])
    )
    check(
        "two literals take their own types",
        type(got["both"]) is int and got["both"] == 5,
        repr(got["both"]),
    )
    check("a When condition with a float operand", got["flag"] == 1, repr(got["flag"]))


def test_check_text_unchanged() -> None:
    print("[b] the CHECK compiler writes the condition as before")
    columns = frozenset({"price", "floor", "cost"})
    for label, condition, want in (
        ("float", Q(price__gt=F("floor") + 1.5), '"price" > ("floor" + 1.5)'),
        (
            "Decimal",
            Q(cost__lt=F("cost") * decimal.Decimal("0.5")),
            '"cost" < ("cost" * 0.5)',
        ),
        ("int", Q(price__gte=F("floor") + 1), '"price" >= ("floor" + 1)'),
    ):
        got = compile_condition(condition, columns, "oa_books check")
        check(f"CHECK {label}: literal written as itself, no cast", got == want, got)


async def test_aggregate_over_annotation(db) -> None:
    print("[c] aggregate() reads an annotation the queryset carries")
    books = OaBook.objects
    margin = F("price") - F("floor")

    async def val(sql: str) -> object:
        return await db.query_val(sql)

    for label, got, want in (
        (
            "Sum of an annotation",
            (await books.annotate(m=margin).aggregate(s=Sum("m")))["s"],
            await val("SELECT sum(price - floor) FROM oa_books"),
        ),
        (
            "filtered",
            (
                await books.filter(title__in=["alpha", "beta"])
                .annotate(m=margin)
                .aggregate(s=Sum("m"))
            )["s"],
            await val(
                "SELECT sum(price - floor) FROM oa_books "
                "WHERE title IN ('alpha', 'beta')"
            ),
        ),
        (
            "filtered across a join",
            (
                await books.filter(author__name="ann")
                .annotate(m=margin)
                .aggregate(s=Sum("m"))
            )["s"],
            await val(
                "SELECT sum(b.price - b.floor) FROM oa_books b "
                "JOIN oa_authors a ON a.id = b.author_id WHERE a.name = 'ann'"
            ),
        ),
        (
            "an annotation across a join",
            (
                await books.annotate(boost=F("author__score") + F("price")).aggregate(
                    top=Max("boost")
                )
            )["top"],
            await val(
                "SELECT max(a.score + b.price) FROM oa_books b "
                "LEFT JOIN oa_authors a ON a.id = b.author_id"
            ),
        ),
        (
            "an annotation beside a traversing aggregate",
            await books.annotate(m=margin).aggregate(
                s=Sum("m"), top=Max("author__score")
            ),
            {
                "s": await val("SELECT sum(price - floor) FROM oa_books"),
                "top": await val("SELECT max(score) FROM oa_authors"),
            },
        ),
        (
            "an annotation holding a literal",
            (await books.annotate(half=F("price") * 0.5).aggregate(s=Sum("half")))["s"],
            await val("SELECT sum(price * 0.5::float8) FROM oa_books"),
        ),
        (
            "a When over an annotation",
            (
                await books.annotate(m=margin).aggregate(
                    n=Sum(Case(When(m__gte=2, then=Value(1)), default=Value(0)))
                )
            )["n"],
            await val(
                "SELECT sum(CASE WHEN price - floor >= 2 THEN 1 ELSE 0 END) "
                "FROM oa_books"
            ),
        ),
        (
            "an aggregate of per-group aggregates",
            await books.values("author_id")
            .annotate(n=Count("id"))
            .aggregate(avg=Avg("n"), top=Max("n")),
            {
                "avg": await val(
                    "SELECT avg(n) FROM (SELECT count(id) AS n FROM oa_books "
                    "GROUP BY author_id) g"
                ),
                "top": await val(
                    "SELECT max(n) FROM (SELECT count(id) AS n FROM oa_books "
                    "GROUP BY author_id) g"
                ),
            },
        ),
    ):
        check(f"{label}: the value the SQL oracle returns", got == want, (got, want))

    refused = ""
    try:
        await books.annotate(n=Count("id")).aggregate(s=Sum("n"))
    except NotImplementedError as exc:
        refused = str(exc)
    check(
        "an ungrouped aggregate annotation is refused by name",
        "values(" in refused,
        refused,
    )
    refused = ""
    try:
        await (
            books.values("author_id")
            .annotate(n=Count("id"))
            .aggregate(a=Sum("n"), b=Sum("price"))
        )
    except NotImplementedError as exc:
        refused = str(exc)
    check(
        "a column the grouped rows do not hold is refused by name",
        "'price'" in refused,
        refused,
    )


class OaPair(TimestampMixin, Model):
    """A composite primary key: ``pk`` is no one column."""

    class Meta:
        table = "oa_pairs"

    left: int = Field(primary_key=True)
    right: int = Field(primary_key=True)


async def test_when_pk(db) -> None:
    print("[d] a When condition reads pk as the primary-key column")
    books = OaBook.objects
    alpha = await books.get(title="alpha")
    ann = await OaAuthor.objects.get(name="ann")
    rows = (
        await books.values("title")
        .annotate(
            me=Case(When(pk=alpha.id, then=Value(1)), default=Value(0)),
            anns=Case(When(author__pk=ann.id, then=Value(1)), default=Value(0)),
            few=Case(When(pk__in=[alpha.id], then=Value(1)), default=Value(0)),
        )
        .all()
    )
    by_title = {r["title"]: r for r in rows}
    check(
        "When(pk=) marks that row alone",
        {t for t, r in by_title.items() if r["me"] == 1} == {"alpha"},
        rows,
    )
    check(
        "When(author__pk=) marks the author's rows",
        {t for t, r in by_title.items() if r["anns"] == 1}
        == set(await oracle(db, f"author_id = {ann.id}")),
        rows,
    )
    check(
        "When(pk__in=) marks the listed rows",
        {t for t, r in by_title.items() if r["few"] == 1} == {"alpha"},
        rows,
    )
    got = await books.aggregate(
        n=Sum(Case(When(author__pk=ann.id, then=Value(1)), default=Value(0))),
        m=Sum(Case(When(pk=alpha.id, then=F("price")), default=Value(0))),
    )
    check(
        "aggregate(): When(author__pk=) and When(pk=)",
        got
        == {
            "n": await db.query_val(
                f"SELECT count(*) FROM oa_books WHERE author_id = {ann.id}"
            ),
            "m": alpha.price,
        },
        got,
    )
    await books.update(
        floor=Case(When(pk=alpha.id, then=Value(100)), default=F("floor"))
    )
    floors = {
        r["title"]: r["floor"]
        for r in await db.query("SELECT title, floor FROM oa_books")
    }
    check(
        "update(): Case(When(pk=)) sets that row alone",
        floors == {t: (100 if t == "alpha" else f) for t, _, f, *_ in BOOKS},
        floors,
    )
    refused = ""
    try:
        OaPair.objects.annotate(
            x=Case(When(pk=(1, 2), then=Value(1)), default=Value(0))
        ).to_sql()
    except ValueError as exc:
        refused = str(exc)
    check(
        "When(pk=) on a composite key is refused, naming the members",
        "left" in refused and "right" in refused,
        refused,
    )


class OaLongOwner(TimestampMixin, Model):
    class Meta:
        table = "oa_owner_whose_table_name_is_long"

    id: int = Field(primary_key=True, auto=True)


class OaLongChild(TimestampMixin, Model):
    """A foreign-key name past 63 bytes: PostgreSQL shortens it."""

    class Meta:
        table = "oa_child_whose_table_name_runs_long_enough"

    id: int = Field(primary_key=True, auto=True)
    owner_reference_identifier_id: int | None = Field(
        foreign_key=OaLongOwner, default=None
    )


async def fk_names(db, table: str) -> list[str]:
    rows = await db.query(
        "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass($1) "
        "AND contype = 'f' ORDER BY conname",
        table,
    )
    return [r["conname"] for r in rows]


async def book_constraint_ops(db) -> list[Operation]:
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"oa_books"})
    )
    return SchemaDiffer._diff_constraints(
        ModelExtractor.extract(OaBook), snapshot.tables["oa_books"]
    )


async def test_fk_name_authority(db) -> None:
    print("[e] one name for a foreign key, the one PostgreSQL gives it")
    key = foreign_key_name("oa_books", "author_id")
    check("the name is PostgreSQL's", key == "oa_books_author_id_fkey", key)
    check(
        "a fresh table carries it",
        await fk_names(db, "oa_books") == [key],
        await fk_names(db, "oa_books"),
    )
    for model in (OaLongChild, OaLongOwner):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (OaLongOwner, OaLongChild):
        await create_table_for_model(model, db=db, drop=True)
    long_key = foreign_key_name(
        OaLongChild._meta.table, "owner_reference_identifier_id"
    )
    check(
        "past 63 bytes it is shortened the way PostgreSQL shortens it",
        await fk_names(db, OaLongChild._meta.table) == [long_key]
        and len(long_key) == 63,
        (long_key, await fk_names(db, OaLongChild._meta.table)),
    )

    await db.execute(f"ALTER TABLE oa_books DROP CONSTRAINT {key}")
    ops = await book_constraint_ops(db)
    check(
        "makemigrations adds a missing key under that name",
        [type(op).__name__ for op in ops] == ["AddConstraint"] and ops[0].name == key,
        [op.description() for op in ops],
    )

    owner = ModelColumn(
        name="b_id",
        type_sql="INTEGER",
        nullable=True,
        is_pk=False,
        is_auto=False,
        is_unique=False,
        has_index=False,
        default_sql=None,
        foreign_key="oa_cycle_b",
    )
    other = ModelColumn(
        name="a_id",
        type_sql="INTEGER",
        nullable=True,
        is_pk=False,
        is_auto=False,
        is_unique=False,
        has_index=False,
        default_sql=None,
        foreign_key="oa_cycle_a",
    )
    _, deferred = SchemaDiffer._order_creates(
        [
            CreateTable(table="oa_cycle_a", columns=[owner]),
            CreateTable(table="oa_cycle_b", columns=[other]),
        ]
    )
    check(
        "a cycle-broken CREATE TABLE adds its key under that name",
        [op.name for op in deferred] == [foreign_key_name("oa_cycle_a", "b_id")],
        [op.description() for op in deferred],
    )

    legacy = legacy_foreign_key_name("oa_books", "author_id")
    await db.execute(
        f"ALTER TABLE oa_books ADD CONSTRAINT {legacy} "
        f"FOREIGN KEY (author_id) REFERENCES oa_authors(id)"
    )
    ops = await book_constraint_ops(db)
    check(
        "makemigrations renames a key under the old name",
        [op.up_sql() for op in ops]
        == [RenameConstraint(table="oa_books", name=legacy, new_name=key).up_sql()],
        [op.description() for op in ops],
    )
    plan = await SchemaRepairer.plan(db, OaBook)
    check(
        "the repair plans the rename and nothing else of the key",
        [(op.name, op.new_name) for op in plan.rename_constraints] == [(legacy, key)]
        and not plan.add_foreign_keys
        and not plan.validate_constraints,
        plan.describe(),
    )
    repair = await SchemaRepairer.repair(db, OaBook)
    check(
        "the repair renames it",
        repair.renamed_constraints == (key,)
        and await fk_names(db, "oa_books") == [key],
        (repair, await fk_names(db, "oa_books")),
    )
    again = await SchemaRepairer.plan(db, OaBook)
    check("the repaired table plans no drift", not again.has_drift, again.describe())
    check("and makemigrations has nothing to do", not await book_constraint_ops(db))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(OaTyped, db=db, drop=True)
        test_one_type_authority()
        await test_literal_round_trip(db)
        await seed_books(db)
        await test_operand_literals(db)
        await test_select_operands(db)
        test_check_text_unchanged()
        await test_aggregate_over_annotation(db)
        await test_when_pk(db)
        await test_fk_name_authority(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
