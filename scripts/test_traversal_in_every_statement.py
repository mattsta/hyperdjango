"""A filter across a foreign key selects the same rows in every statement kind.

``Book.objects.filter(author__name="x")`` names a column of another table. The
SELECT and COUNT compilers resolve that path to a LEFT JOIN and qualify every
column against it. ``aggregate()``, ``_build_update`` and ``_build_delete``
never asked: they compiled the WHERE with no join and no table alias, so the
path became a bare column of the base table (``"author__name" = $1``) and the
statement failed with an undefined column — every ``.aggregate()``,
``.update()``, ``.delete()``, ``transition()``, soft delete and bulk write of
a queryset that filters through a relation. The same audit found more holes in
the class. ``select_for_update()`` over the join emitted a bare ``FOR
UPDATE``, which PostgreSQL refuses on the nullable side of an outer join. An
annotation (``values(...).annotate(n=Count("id"))``) rendered bare column
names beside the joined table: ``id`` was ambiguous. ``values("author__name")``
never asked for the join at all. ``exclude(author__name="x")`` compiled to a
bare ``NOT (t1.name = $1)``, which is NULL — and drops the row — for a book
with no author. ``bulk_update()`` wrote ``WHERE pk IN (...)`` and nothing
else, so a filtered or tenant-scoped queryset's own conditions never reached
the statement. And the query-result cache versioned a traversing queryset's key
by the base table only, so renaming the author left the cached answer to
``filter(author__name=...)`` standing until its TTL ran out.

What this proves, for each traversal shape — one hop, two hops, a nullable
foreign key whose missing related row the LEFT JOIN answers for, an exclude —
and for each statement kind (SELECT, count, exists, aggregate, values() with
annotate(), in_bulk, latest/earliest, select_for_update, update with and
without RETURNING and F(), delete, bulk_update, transition): the rows read or
written are exactly the rows a hand-written JOIN query selects; a repeated
statement (the compiled-SQL cache hit) gives the same SQL and the same
outcome; ``to_sql()`` shows the join or the primary-key subquery. The same
holds through a tenant scope, a soft-delete manager, an STI child, a
versioned model and a composite primary key, each of which adds its own
condition to the subquery, and beside an Exists filter correlated inside it.
``~Q`` across a nullable relation keeps the unrelated rows, ``values()``
projects a traversed column, and the result cache follows a rename of the
related row.

The tables are created once for the file and each reseed empties them with
the suite's row-level reset (``reset_tables``), never dropping and recreating
them.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Count, Exists, F, Max, OuterRef, Q, Sum
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import _compiled_sql_cache
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_tables

DB_URL = isolated_database_url()


class TwPublisher(TimestampMixin, Model):
    class Meta:
        table = "tw_publishers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    country: str = Field(max_length=10)


class TwAuthor(TimestampMixin, Model):
    class Meta:
        table = "tw_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    # Same name as the book's column: a bare "score" beside a joined author
    # would be ambiguous.
    score: int = Field(default=0)
    publisher_id: int | None = Field(foreign_key=TwPublisher, default=None)


class TwBook(TimestampMixin, Model):
    class Meta:
        table = "tw_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    score: int = Field(default=0)
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


class TwTBook(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tw_tbooks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


class TwSBook(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "tw_sbooks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


class TwVBook(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "tw_vbooks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


class TwDoc(TimestampMixin, Model):
    class Meta:
        table = "tw_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="doc")
    title: str = Field(max_length=40, default="")
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


class TwMemo(TwDoc):
    class Meta:
        sti = True
        sti_type = "memo"


class TwLine(TimestampMixin, Model):
    class Meta:
        table = "tw_lines"

    order_no: int = Field(primary_key=True)
    line_no: int = Field(primary_key=True)
    qty: int = Field(default=0)
    author_id: int | None = Field(foreign_key=TwAuthor, default=None)


ALL_MODELS = (TwPublisher, TwAuthor, TwBook, TwTBook, TwSBook, TwVBook, TwDoc, TwLine)

# (title, score, author name or None)
_BOOKS = [
    ("t1", 1, "alice"),
    ("t2", 2, "alice"),
    ("t3", 3, "bob"),
    ("t4", 4, "carol"),
    ("t5", 5, None),
    ("t6", 6, "bob"),
]

# name -> (label, queryset builder, oracle WHERE over b / a / p)
_JOIN = (
    "FROM tw_books b LEFT JOIN tw_authors a ON b.author_id = a.id "
    "LEFT JOIN tw_publishers p ON a.publisher_id = p.id"
)
_SHAPES = [
    ("one hop", lambda qs: qs.filter(author__name="alice"), "a.name = 'alice'"),
    (
        "two hops",
        lambda qs: qs.filter(author__publisher__country="uk"),
        "p.country = 'uk'",
    ),
    (
        "nullable FK, no related row",
        lambda qs: qs.filter(author__name__isnull=True),
        "a.name IS NULL",
    ),
    (
        "traversal beside a plain column",
        lambda qs: qs.filter(author__score__gte=200, score__lt=6),
        "a.score >= 200 AND b.score < 6",
    ),
    (
        "exclude across the relation",
        lambda qs: qs.exclude(author__name="alice"),
        "a.name IS DISTINCT FROM 'alice'",
    ),
]


async def provision(db) -> None:
    """The one DDL of the file: whatever an earlier run left, then the tables."""
    for model in reversed(ALL_MODELS):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in ALL_MODELS:
        await create_table_for_model(model, db=db, drop=True)


async def seed(db) -> dict[str, int]:
    """The fixture rows, over emptied tables whose identities start over."""
    await reset_tables(db, ALL_MODELS)
    uk = await TwPublisher(name="p-uk", country="uk").save()
    us = await TwPublisher(name="p-us", country="us").save()
    authors: dict[str, int] = {}
    for name, score, pub in (
        ("alice", 100, uk),
        ("bob", 200, us),
        ("carol", 300, None),
    ):
        a = await TwAuthor(
            name=name, score=score, publisher_id=pub.id if pub else None
        ).save()
        authors[name] = a.id
    for title, score, author in _BOOKS:
        await TwBook(
            title=title, score=score, author_id=authors[author] if author else None
        ).save()
    return authors


async def oracle(db, where: str) -> dict[int, int]:
    """book id -> score, for the rows a hand-written JOIN selects."""
    rows = await db.query(f"SELECT b.id, b.score {_JOIN} WHERE {where}")
    return {r["id"]: r["score"] for r in rows}


async def book_titles(db) -> dict[int, str]:
    return {
        r["id"]: r["title"] for r in await db.query("SELECT id, title FROM tw_books")
    }


async def test_reads(db, authors: dict[str, int]) -> None:
    print("\n── reads ──")
    for label, build, where in _SHAPES:
        want = await oracle(db, where)
        qs = build(TwBook.objects)
        for attempt in ("miss", "hit"):
            tag = f"{label} [{attempt}]"
            got = {b.id for b in await qs.all()}
            check(f"select: {tag}", got == set(want), f"{got} != {set(want)}")
            check(f"count: {tag}", await qs.count() == len(want))
            check(f"exists: {tag}", await qs.exists() == bool(want))
            agg = await qs.aggregate(
                n=Count("id"), total=Sum("score"), m=Max("created_at")
            )
            check(
                f"aggregate: {tag}",
                agg["n"] == len(want)
                and (agg["total"] or 0) == sum(want.values())
                and (agg["m"] is None) == (not want),
                repr(agg),
            )
            bulk = await qs.in_bulk()
            check(f"in_bulk: {tag}", set(bulk) == set(want))
            grouped = await qs.values("author_id").annotate(n=Count("id")).all()
            check(
                f"values().annotate(): {tag}",
                sum(r["n"] for r in grouped) == len(want),
                repr(grouped),
            )
            if want:
                top = max(want, key=want.__getitem__)
                low = min(want, key=want.__getitem__)
                check(f"latest: {tag}", (await qs.latest("score")).id == top)
                check(f"earliest: {tag}", (await qs.earliest("score")).id == low)
            async with db.transaction():
                locked = {b.id for b in await qs.select_for_update().all()}
            check(f"select_for_update: {tag}", locked == set(want), f"{locked}")

    sql = TwBook.objects.filter(author__name="alice").to_sql()
    check("to_sql select joins", "LEFT JOIN" in sql.sql, sql.sql)
    agg_sql = TwBook.objects.filter(author__name="alice").to_sql(
        kind="aggregate", aggregates={"n": Count("id")}
    )
    check(
        "to_sql aggregate reads a joined derived table",
        "LEFT JOIN" in agg_sql.sql and ') AS "tw_books"' in agg_sql.sql,
        agg_sql.sql,
    )
    count_sql = TwBook.objects.filter(author__name="alice").to_sql(kind="count")
    check("to_sql count joins", "LEFT JOIN" in count_sql.sql, count_sql.sql)
    lock_sql = TwBook.objects.filter(author__name="alice").select_for_update().to_sql()
    check(
        "select_for_update locks the base table only",
        'FOR UPDATE OF "tw_books"' in lock_sql.sql,
        lock_sql.sql,
    )
    plain = TwBook.objects.filter(score=1).select_for_update().to_sql()
    check("no join: bare FOR UPDATE", plain.sql.endswith("FOR UPDATE"), plain.sql)

    # A negated Q across the relation keeps the rows with no related row, like
    # exclude() does.
    want = await oracle(db, "a.name IS DISTINCT FROM 'alice'")
    got = {b.id for b in await TwBook.objects.filter(~Q(author__name="alice")).all()}
    check("~Q across a nullable relation", got == set(want), f"{got}")

    # values() projecting a joined column joins it, with no filter to ask.
    rows = await TwBook.objects.values("title", "author__name").order_by("id").all()
    want_rows = await db.query(f"SELECT b.title, a.name {_JOIN} ORDER BY b.id")
    check(
        "values() projects a traversed column",
        [(r["title"], r["author__name"]) for r in rows]
        == [(r["title"], r["name"]) for r in want_rows],
        repr(rows),
    )

    # An annotated SELECT whose joins are for the WHERE only reads the base
    # table in its FROM: the bare names in the annotation cannot collide.
    ann = TwBook.objects.filter(author__name="alice").annotate(n=Count("id"))
    ann_sql = ann.to_sql().sql
    check(
        "annotated SELECT filters by pk semi-join",
        ' IN (SELECT "tw_books"."id" FROM "tw_books" LEFT JOIN' in ann_sql
        and ann_sql.count("LEFT JOIN") == 1,
        ann_sql,
    )

    # Exists correlated inside the traversal subquery of a write.
    await TwSBook(title="s", author_id=authors["alice"]).save()
    has_sbook = Exists(TwSBook.objects.filter(author_id=OuterRef("author_id")))
    qs = TwBook.objects.filter(has_sbook, author__score__lte=300)
    want = await oracle(
        db,
        "a.score <= 300 AND EXISTS (SELECT 1 FROM tw_sbooks s "
        "WHERE s.author_id = b.author_id AND NOT s.is_deleted)",
    )
    for attempt in ("miss", "hit"):
        n = await qs.update(title=f"E{attempt}")
        rows = await db.query("SELECT id FROM tw_books WHERE title = $1", f"E{attempt}")
        check(
            f"Exists beside a traversal in an UPDATE [{attempt}]",
            n == len(want) and {r["id"] for r in rows} == set(want),
            f"{n} {rows}",
        )


async def test_writes(db) -> None:
    print("\n── writes ──")
    for label, build, where in _SHAPES:
        await seed(db)
        want = await oracle(db, where)
        before = await book_titles(db)
        qs = build(TwBook.objects)

        n = await qs.update(title="U1")
        titles = await book_titles(db)
        changed = {i for i, t in titles.items() if t != before[i]}
        check(
            f"update: {label}",
            n == len(want) and changed == set(want),
            f"{n} {changed}",
        )
        # Same shape again: the preview compiles the statement ``update()``
        # sends, so it is the compiled-SQL cache entry ``update()`` above made.
        entries = len(_compiled_sql_cache)
        first = qs.to_sql(kind="update", update_values={"title": "U2"})
        check(
            f"update preview hits the entry update() made: {label}",
            len(_compiled_sql_cache) == entries and '"updated_at" = $' in first.sql,
            first.sql,
        )
        check(
            f"to_sql update selects by pk subquery: {label}",
            '"id" IN (SELECT "tw_books"."id" FROM "tw_books" LEFT JOIN' in first.sql,
            first.sql,
        )
        n = await qs.update(title="U2")
        titles = await book_titles(db)
        check(
            f"update hit: {label}",
            n == len(want) and {i for i, t in titles.items() if t == "U2"} == set(want),
        )

        rows = await qs.update(score=F("score") + 10, returning=["id", "score"])
        check(
            f"update F() RETURNING: {label}",
            {r["id"]: r["score"] for r in rows} == {i: s + 10 for i, s in want.items()},
            repr(rows),
        )

        await seed(db)
        want = await oracle(db, where)
        instances = await TwBook.objects.all()
        for inst in instances:
            inst.title = "BU"
        n = await build(TwBook.objects).bulk_update(instances, ["title"])
        titles = await book_titles(db)
        check(
            f"bulk_update through the filter: {label}",
            n == len(want) and {i for i, t in titles.items() if t == "BU"} == set(want),
            f"{n}",
        )

        await seed(db)
        want = await oracle(db, where)
        all_ids = set(await book_titles(db))
        dsql = build(TwBook.objects).to_sql(kind="delete")
        check(
            f"to_sql delete selects by pk subquery: {label}",
            " IN (SELECT " in dsql.sql and "LEFT JOIN" in dsql.sql,
            dsql.sql,
        )
        n = await build(TwBook.objects).delete()
        left = set(await book_titles(db))
        check(f"delete: {label}", n == len(want) and left == all_ids - set(want))

    await seed(db)
    qs = TwBook.objects.filter(author__name="carol")
    moved = await qs.transition(expect={"score": 4}, set={"score": 40})
    again = await qs.transition(expect={"score": 4}, set={"score": 41})
    check(
        "transition across a relation moves the one row once",
        moved is not None and moved.score == 40 and again is None,
    )
    plain = TwBook.objects.filter(score=1).to_sql(kind="delete")
    check(
        "no traversal: DELETE compiles as before",
        plain.sql == 'DELETE FROM "tw_books" WHERE "score" = $1',
        plain.sql,
    )


async def test_mixins(db, authors: dict[str, int]) -> None:
    print("\n── mixins ──")
    alice, bob = authors["alice"], authors["bob"]

    for tenant, author in ((1, alice), (1, bob), (2, alice)):
        with tenant_context(tenant_id=tenant):
            await TwTBook(tenant_id=tenant, title="t", author_id=author).save()
    with tenant_context(tenant_id=1):
        n = await TwTBook.objects.filter(author__name="alice").update(title="X")
        # A bulk_update from tenant 1 that names every row writes tenant 1's only.
        every = await TwTBook.objects.unscoped().all()
        for inst in every:
            inst.title = "B"
        b = await TwTBook.objects.filter(author__name="alice").bulk_update(
            every, ["title"]
        )
    rows = await db.query("SELECT tenant_id, author_id, title FROM tw_tbooks")
    got = {(r["tenant_id"], r["author_id"], r["title"]) for r in rows}
    check(
        "tenant scope holds inside the traversal subquery",
        n == 1 and b == 1 and got == {(1, alice, "B"), (1, bob, "t"), (2, alice, "t")},
        repr(got),
    )

    s_live = await TwSBook(title="live", author_id=alice).save()
    s_gone = await TwSBook(title="gone", author_id=alice).save()
    s_bob = await TwSBook(title="bob", author_id=bob).save()
    await db.execute(
        "UPDATE tw_sbooks SET is_deleted = TRUE, deleted_at = now() - interval '1 day' "
        "WHERE id = $1",
        s_gone.id,
    )
    gone_at = await db.query_val(
        "SELECT deleted_at FROM tw_sbooks WHERE id = $1", s_gone.id
    )
    n = await TwSBook.objects.filter(author__name="alice").delete()
    rows = {
        r["id"]: r
        for r in await db.query("SELECT id, is_deleted, deleted_at FROM tw_sbooks")
    }
    check(
        "soft delete across a relation marks the live row only",
        n == 1
        and rows[s_live.id]["is_deleted"]
        and rows[s_gone.id]["deleted_at"] == gone_at
        and not rows[s_bob.id]["is_deleted"],
        repr(rows),
    )
    n = await TwSBook.objects.with_deleted().filter(author__name="alice").hard_delete()
    left = {r["id"] for r in await db.query("SELECT id FROM tw_sbooks")}
    check("hard delete across a relation", n == 2 and left == {s_bob.id})

    v = await TwVBook(title="v1", author_id=alice).save()
    v.title = "v2"
    await v.save()
    await TwVBook(title="b1", author_id=bob).save()
    n = await TwVBook.objects.filter(author__name="alice").update(title="VX")
    rows = await db.query(
        "SELECT title, is_current FROM tw_vbooks ORDER BY entity_id, version"
    )
    got = [(r["title"], r["is_current"]) for r in rows]
    # The current version is the one matched and changed; the versions it
    # replaced (v1 by the save, v2 by this update) are kept as history.
    check(
        "versioned: the current version only",
        n == 1 and got == [("v1", False), ("v2", False), ("VX", True), ("b1", True)],
        repr(got),
    )

    await TwDoc(title="d", author_id=alice).save()
    await TwMemo(title="m", author_id=alice).save()
    await TwMemo(title="m", author_id=bob).save()
    n = await TwMemo.objects.filter(author__name="alice").update(title="MX")
    d = await TwMemo.objects.filter(author__name="bob").delete()
    rows = await db.query("SELECT type, title, author_id FROM tw_docs ORDER BY id")
    got = [(r["type"], r["title"], r["author_id"]) for r in rows]
    check(
        "STI: the child's rows only",
        n == 1
        and d == 1
        and got == [(TwDoc._meta.sti_type, "d", alice), ("memo", "MX", alice)],
        repr(got),
    )

    for order_no, line_no, author in ((1, 1, alice), (1, 2, bob), (2, 1, alice)):
        await TwLine(order_no=order_no, line_no=line_no, qty=1, author_id=author).save()
    usql = TwLine.objects.filter(author__name="alice").to_sql(
        kind="update", update_values={"qty": 5}
    )
    check(
        "composite pk compares as a row value",
        '("order_no", "line_no") IN (SELECT "tw_lines"."order_no", "tw_lines"."line_no"'
        in usql.sql,
        usql.sql,
    )
    n = await TwLine.objects.filter(author__name="alice").update(qty=5)
    d = await TwLine.objects.filter(author__name="bob").delete()
    rows = await db.query("SELECT order_no, line_no, qty FROM tw_lines ORDER BY 1, 2")
    got = [(r["order_no"], r["line_no"], r["qty"]) for r in rows]
    check(
        "composite pk update and delete",
        n == 2 and d == 1 and got == [(1, 1, 5), (2, 1, 5)],
        repr(got),
    )


async def test_result_cache(db, authors: dict[str, int]) -> None:
    print("\n── result cache ──")
    qs = TwBook.objects.filter(author__name="alice").cache(60)
    first = {b.id for b in await qs.all()}
    alice = await TwAuthor.objects.get(id=authors["alice"])
    alice.name = "alicia"
    await alice.save()
    after = {
        b.id for b in await TwBook.objects.filter(author__name="alice").cache(60).all()
    }
    check(
        "a cached traversal result follows a rename of the related row",
        len(first) == 2 and after == set(),
        f"{first} then {after}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await provision(db)
        authors = await seed(db)
        await test_reads(db, authors)
        await test_writes(db)
        authors = await seed(db)
        await test_mixins(db, authors)
        authors = await seed(db)
        await test_result_cache(db, authors)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
