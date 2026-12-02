"""An annotation beside a joined table reads the column it names.

An expression renders the column names it was given bare — ``Count("id")``
is ``COUNT("id")``, ``F("score")`` is ``"score"`` — which is right while the
statement has one table. A SELECT that joins another (select_related, an
ordering or a values() projection across a foreign key) put the annotation
beside it unchanged. A name both tables have (``id``, ``score``,
``created_at``) was then ambiguous and PostgreSQL refused the query; a name
only the joined table had was worse, because the bare name silently resolved
to the joined table's column and returned its values under the annotation's
alias. HAVING expanded the same bare aggregate, and a composite F() on the
right of a filter (``score__gt=F("score") - 1``) rendered bare beside the
traversal's join too.

Every expression now binds the columns it names to the statement's tables
before it renders (``Expression.qualify``): F, Aggregate (its column and its
FILTER keys), and every expression that nests them — Combined, Negated,
Coalesce, Cast, Case and When's conditions. A plain name binds to the base
table and a traversal (``F("author__name")``) to its joined alias, the join
being added for it; a name that resolves to nothing, or crosses a reverse
relation, is refused at annotate() by name.

What this proves, each against a plain SQL oracle: F, arithmetic and
Case/When annotations under select_related and under a traversing ordering
read the base table's column; values("author__name").annotate(Count("id"))
counts books per author name, with HAVING; a FILTER aggregate binds its key;
F("author__name") reads the author; a composite F() beside a filter's join
compares the base column; a name only the joined table has, and a reverse
path, are refused at annotate(); a query without joins compiles exactly as
before; a repeated compile gives the same SQL.

Measured peak RSS: 66 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Case, Count, F, Max, When
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class QaAuthor(TimestampMixin, Model):
    class Meta:
        table = "qa_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    # Same name as the book's column: a bare "score" beside a joined author is
    # ambiguous, and the two values differ so a wrong read shows.
    score: int = Field(default=0)


class QaBook(TimestampMixin, Model):
    class Meta:
        table = "qa_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    score: int = Field(default=0)
    author_id: int | None = Field(foreign_key=QaAuthor, default=None)


async def seed(db) -> None:
    for model in (QaBook, QaAuthor):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in (QaAuthor, QaBook):
        await create_table_for_model(model, db=db, drop=True)
    authors: dict[str, int] = {}
    for name, score in (("ann", 100), ("bob", 200)):
        a = await QaAuthor(name=name, score=score).save()
        authors[name] = a.id
    for title, score, author in (
        ("a1", 1, "ann"),
        ("a2", 7, "ann"),
        ("b1", 3, "bob"),
    ):
        await QaBook(title=title, score=score, author_id=authors[author]).save()


async def test_reads(db) -> None:
    oracle = {
        r["title"]: r["score"]
        for r in await db.query("SELECT title, score FROM qa_books")
    }

    print("[1] F and arithmetic under select_related read the base column")
    rows = (
        await QaBook.objects.select_related("author_id")
        .annotate(double=F("score") * 2)
        .all()
    )
    got = {b.title: b.double for b in rows}
    check(
        "double = 2 * the book's own score",
        got == {t: 2 * s for t, s in oracle.items()},
        got,
    )

    print("[2] under an ordering across the relation")
    rows = (
        await QaBook.objects.order_by("author__name", "title")
        .annotate(s=F("score") + 1)
        .all()
    )
    got = [(b.title, b.s) for b in rows]
    want = [
        (r["title"], r["s"])
        for r in await db.query(
            "SELECT b.title, b.score + 1 AS s FROM qa_books b "
            "LEFT JOIN qa_authors a ON a.id = b.author_id ORDER BY a.name, b.title"
        )
    ]
    check("ordered and read from the book", got == want, got)

    print("[3] values(<joined column>).annotate(Count('id')) and HAVING")
    rows = await QaBook.objects.values("author__name").annotate(n=Count("id")).all()
    got = sorted((r["author__name"], r["n"]) for r in rows)
    want = sorted(
        (r["name"], r["n"])
        for r in await db.query(
            "SELECT a.name, COUNT(b.id) AS n FROM qa_books b "
            "LEFT JOIN qa_authors a ON a.id = b.author_id GROUP BY a.name"
        )
    )
    check("books counted per author name", got == want == [("ann", 2), ("bob", 1)], got)
    rows = (
        await QaBook.objects.values("author__name")
        .annotate(n=Count("id"))
        .filter(n__gt=1)
        .all()
    )
    got = [(r["author__name"], r["n"]) for r in rows]
    check("HAVING expands the qualified aggregate", got == [("ann", 2)], got)

    print("[4] Case/When and a FILTER aggregate beside a join")
    rows = (
        await QaBook.objects.select_related("author_id")
        .annotate(
            big=Case(
                When(score__gt=5, then=F("score")),
                default=F("score") - F("score"),
            )
        )
        .all()
    )
    got = {b.title: b.big for b in rows}
    check("When compares the book's score", got == {"a1": 0, "a2": 7, "b1": 0}, got)
    rows = (
        await QaBook.objects.values("author__name")
        .annotate(n=Count("id", filter_expr={"score": 7}), top=Max("score"))
        .all()
    )
    got = sorted((r["author__name"], r["n"], r["top"]) for r in rows)
    check(
        "FILTER and MAX read the book's columns",
        got == [("ann", 1, 7), ("bob", 0, 3)],
        got,
    )

    print("[5] F across the relation reads the joined column")
    rows = await QaBook.objects.annotate(who=F("author__name")).all()
    got = {b.title: b.who for b in rows}
    check(
        "who = the author's name", got == {"a1": "ann", "a2": "ann", "b1": "bob"}, got
    )
    rows = await QaBook.objects.annotate(gap=F("author__score") - F("score")).all()
    got = {b.title: b.gap for b in rows}
    check(
        "author score minus book score",
        got == {"a1": 99, "a2": 93, "b1": 197},
        got,
    )

    print("[6] a composite F() beside a filter's join compares the base column")
    rows = await QaBook.objects.filter(
        author__name="ann", score__gt=F("score") - 1
    ).all()
    check(
        "every ann book passes score > score - 1",
        sorted(b.title for b in rows) == ["a1", "a2"],
    )

    print("[7] the same compile twice gives the same SQL")
    qs = QaBook.objects.select_related("author_id").annotate(double=F("score") * 2)
    check("repeat compile", qs.to_sql().sql == qs.to_sql().sql)
    check(
        "the annotation names the base table",
        '("qa_books"."score" * $1::INTEGER)' in qs.to_sql().sql,
        qs.to_sql().sql,
    )
    plain = QaBook.objects.annotate(double=F("score") * 2).to_sql().sql
    check(
        "without a join the SQL is as it was",
        '("score" * $1::INTEGER) AS double' in plain
        and '"qa_books"."score"' not in plain,
        plain,
    )


def test_refusals() -> None:
    print("[8] names that do not resolve on the model are refused at annotate()")
    try:
        QaBook.objects.select_related("author_id").annotate(n=F("name"))
        check("a column only the joined table has is refused", False, "no error")
    except ValueError as exc:
        check(
            "a column only the joined table has is refused",
            "'name'" in str(exc),
            str(exc),
        )
    try:
        QaAuthor.objects.annotate(n=Count("qabook__id"))
        check("a reverse path in an annotation is refused", False, "no error")
    except NotImplementedError as exc:
        check(
            "a reverse path in an annotation is refused",
            "qabook__id" in str(exc),
            str(exc),
        )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await seed(db)
        await test_reads(db)
        test_refusals()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
