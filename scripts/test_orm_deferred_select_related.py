#!/usr/bin/env python3
"""
only() / defer() combined with select_related().

A narrowed query that also joins used to forget it was narrowed: the joined
SELECT emitted every column of every table and hydration recorded no deferral,
so `.only("title").select_related("author_id")` silently returned a full row.
Neither half of the promise held — the transfer was not reduced, and nothing
would have raised if it had been.

These tests pin the corrected behavior: the column list narrows across the base
table AND each joined table, a name may address a joined table through its
relation path, the primary key and the followed FK column are never narrowed
away, and every column left out becomes a DeferredColumn on whichever instance
owns it — base or joined — so using it raises instead of reading as a default.

Usage:
    uv run hyper-test orm_deferred_select_related

# hyper-test: db_isolated
"""

import asyncio
import inspect
import sys
import traceback

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DeferredColumn,
    DeferredFieldError,
    Field,
    Model,
    create_table_for_model,
)
from hyperdjango.testkit import isolated_database_url

RESULTS = {"passed": 0, "failed": 0, "errors": []}
DB_URL = isolated_database_url()


def test(name):
    def decorator(func):
        async def wrapper():
            try:
                if inspect.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                RESULTS["passed"] += 1
                print(f"  ✓ {name}")
            except Exception as e:
                RESULTS["failed"] += 1
                RESULTS["errors"].append((name, traceback.format_exc()))
                print(f"  ✗ {name}: {e}")

        wrapper.__name__ = name
        wrapper._is_test = True
        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Three tables, two hops: Book → Author → Publisher
# ---------------------------------------------------------------------------


class SrPublisher(TimestampMixin, Model):
    class Meta:
        table = "sr_publishers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    city: str = Field(default="")


class SrAuthor(TimestampMixin, Model):
    class Meta:
        table = "sr_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    bio: str = Field(default="")
    publisher_id: int = Field(foreign_key=SrPublisher)


class SrBook(TimestampMixin, Model):
    class Meta:
        table = "sr_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    # Nullable so a row with no author exercises the LEFT JOIN miss path.
    author_id: int | None = Field(foreign_key=SrAuthor, default=None)


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await create_table_for_model(SrPublisher, db=db, drop=True)
    await create_table_for_model(SrAuthor, db=db, drop=True)
    await create_table_for_model(SrBook, db=db, drop=True)
    pub = await SrPublisher(name="Northbound", city="Oslo").save()
    author = await SrAuthor(name="Ada", bio="b" * 40, publisher_id=pub.id).save()
    for i in range(3):
        await SrBook(
            title=f"book-{i}", body=f"body-{i}" * 8, author_id=author.id
        ).save()
    return db


async def teardown_db(db):
    for table in ("sr_books", "sr_authors", "sr_publishers"):
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await db.disconnect()


def _select_list(sql: str) -> list[str]:
    """The SELECT column list of a compiled statement, as emitted."""
    head = sql[len("SELECT ") : sql.index(" FROM ")]
    return [c.strip() for c in head.split(",")]


# ---------------------------------------------------------------------------
# Emitted SQL — base narrowing
# ---------------------------------------------------------------------------


@test("only()+select_related(): the base table's column list is narrowed")
def test_only_narrows_base_columns():
    compiled = SrBook.objects.select_related("author_id").only("title").to_sql()
    cols = _select_list(compiled.sql)
    base = [c for c in cols if c.startswith('"sr_books".')]
    assert base == [
        '"sr_books"."id"',
        '"sr_books"."title"',
        '"sr_books"."author_id"',
    ], base
    assert '"sr_books"."body"' not in cols, compiled.sql
    assert '"sr_books"."created_at"' not in cols, compiled.sql


@test("only()+select_related(): an unnamed joined table keeps all its columns")
def test_only_unnamed_join_is_full():
    compiled = SrBook.objects.select_related("author_id").only("title").to_sql()
    cols = _select_list(compiled.sql)
    joined = [c for c in cols if " AS author_id__" in c]
    names = [c.rsplit("AS author_id__", 1)[1] for c in joined]
    assert names == list(SrAuthor._meta.column_names), names


@test("only()+select_related(): a path-prefixed name narrows the joined table")
def test_only_narrows_joined_columns():
    compiled = (
        SrBook.objects.select_related("author_id")
        .only("title", "author_id__name")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    names = [c.rsplit("AS author_id__", 1)[1] for c in cols if " AS author_id__" in c]
    # id survives as the joined table's pk; name is what the caller asked for.
    # bio, the timestamps and the untraversed publisher_id FK are all gone.
    assert names == ["id", "name"], names
    assert not any("bio" in c for c in cols), compiled.sql


@test("defer()+select_related(): the deferred base column is not selected")
def test_defer_narrows_base():
    compiled = SrBook.objects.select_related("author_id").defer("body").to_sql()
    cols = _select_list(compiled.sql)
    assert '"sr_books"."body"' not in cols, compiled.sql
    assert '"sr_books"."title"' in cols, compiled.sql


@test("defer()+select_related(): a path-prefixed name defers a joined column")
def test_defer_narrows_joined():
    compiled = (
        SrBook.objects.select_related("author_id")
        .defer("body", "author_id__bio")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    assert not any(c.endswith("AS author_id__bio") for c in cols), compiled.sql
    assert any(c.endswith("AS author_id__name") for c in cols), compiled.sql


@test("only()+select_related(): the pk and the followed FK survive narrowing")
def test_required_columns_survive():
    compiled = SrBook.objects.select_related("author_id").only("body").to_sql()
    cols = _select_list(compiled.sql)
    assert '"sr_books"."id"' in cols, compiled.sql
    assert '"sr_books"."author_id"' in cols, compiled.sql
    assert '"sr_books"."title"' not in cols, compiled.sql


@test("defer()+select_related(): deferring the FK or pk cannot break the join")
def test_defer_cannot_drop_required():
    compiled = (
        SrBook.objects.select_related("author_id").defer("id", "author_id").to_sql()
    )
    cols = _select_list(compiled.sql)
    assert '"sr_books"."id"' in cols, compiled.sql
    assert '"sr_books"."author_id"' in cols, compiled.sql


@test("only()+select_related(): a name for an unjoined path is refused")
def test_unmatched_related_name_raises():
    try:
        SrBook.objects.select_related("author_id").only(
            "title", "editor_id__name"
        ).to_sql()
    except ValueError as exc:
        assert "editor_id" in str(exc), str(exc)
        assert "select_related" in str(exc), str(exc)
        return
    raise AssertionError("a name for an unjoined path was accepted")


@test("select_related() alone still selects every column of every table")
def test_unnarrowed_control():
    compiled = SrBook.objects.select_related("author_id").to_sql()
    cols = _select_list(compiled.sql)
    expected = len(SrBook._meta.column_names) + len(SrAuthor._meta.column_names)
    assert len(cols) == expected, (len(cols), expected)


@test("two-hop select_related(): both joined tables contribute columns")
def test_two_hop_columns():
    compiled = SrBook.objects.select_related("author_id__publisher_id").to_sql()
    cols = _select_list(compiled.sql)
    assert any(c.endswith("AS author_id__name") for c in cols), compiled.sql
    assert any(c.endswith("AS author_id__publisher_id__city") for c in cols), (
        compiled.sql
    )


@test("two-hop select_related(): only() narrows the deepest table by its path")
def test_two_hop_only():
    compiled = (
        SrBook.objects.select_related("author_id__publisher_id")
        .only("title", "author_id__publisher_id__name")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    deep = [
        c.rsplit("AS author_id__publisher_id__", 1)[1]
        for c in cols
        if " AS author_id__publisher_id__" in c
    ]
    assert deep == ["id", "name"], deep
    # The intermediate hop was not named, so it keeps everything.
    mid = [
        c
        for c in cols
        if " AS author_id__" in c and " AS author_id__publisher_id__" not in c
    ]
    assert len(mid) == len(SrAuthor._meta.column_names), mid


# ---------------------------------------------------------------------------
# Hydration
# ---------------------------------------------------------------------------


@test("only()+select_related(): the base instance records its deferral")
async def test_base_deferral_recorded():
    book = await SrBook.objects.select_related("author_id").only("title").first()
    assert "body" in book._hyper_deferred, book._hyper_deferred
    assert isinstance(book.__dict__["body"], DeferredColumn), type(
        book.__dict__["body"]
    ).__name__
    assert book.title == "book-0", book.title


@test("only()+select_related(): using a deferred base column raises")
async def test_base_deferred_use_raises():
    book = await SrBook.objects.select_related("author_id").only("title").first()
    try:
        len(book.body)
    except DeferredFieldError as exc:
        assert "SrBook.body" in str(exc), str(exc)
        return
    raise AssertionError("a deferred base column was usable")


@test("only()+select_related(): the joined instance is fully loaded when unnamed")
async def test_joined_instance_full_when_unnamed():
    book = await SrBook.objects.select_related("author_id").only("title").first()
    author = book.author_id
    assert isinstance(author, SrAuthor), type(author).__name__
    assert author.name == "Ada", author.name
    assert author.bio.startswith("b"), author.bio
    assert author._hyper_deferred == frozenset(), author._hyper_deferred


@test("only()+select_related(): the joined instance records its own deferral")
async def test_joined_deferral_recorded():
    book = await (
        SrBook.objects.select_related("author_id")
        .only("title", "author_id__name")
        .first()
    )
    author = book.author_id
    assert author.name == "Ada", author.name
    assert "bio" in author._hyper_deferred, author._hyper_deferred
    assert isinstance(author.__dict__["bio"], DeferredColumn), type(
        author.__dict__["bio"]
    ).__name__


@test("only()+select_related(): using a deferred joined column raises")
async def test_joined_deferred_use_raises():
    book = await (
        SrBook.objects.select_related("author_id")
        .only("title", "author_id__name")
        .first()
    )
    try:
        len(book.author_id.bio)
    except DeferredFieldError as exc:
        assert "SrAuthor.bio" in str(exc), str(exc)
        return
    raise AssertionError("a deferred joined column was usable")


@test("to_dict(): the base instance omits exactly its deferred columns")
async def test_base_to_dict_omits():
    # join_related keeps the FK scalar, so to_dict() reports the base row as the
    # query loaded it rather than the attached instance.
    book = await SrBook.objects.join_related(author="author_id").only("title").first()
    out = book.to_dict()
    assert "body" not in out, out
    assert "created_at" not in out, out
    assert out["title"] == "book-0", out
    assert out["author_id"] == book.author.id, out


@test("to_dict(): the joined instance omits exactly its deferred columns")
async def test_joined_to_dict_omits():
    book = await (
        SrBook.objects.select_related("author_id")
        .only("title", "author_id__name")
        .first()
    )
    out = book.author_id.to_dict()
    assert "bio" not in out, out
    assert "updated_at" not in out, out
    assert out["name"] == "Ada", out
    assert out["id"] == book.author_id.id, out


@test("defer()+select_related(): both instances hydrate against the narrowed row")
async def test_defer_hydration():
    book = await (
        SrBook.objects.select_related("author_id")
        .defer("body", "author_id__bio")
        .first()
    )
    assert book.title == "book-0", book.title
    assert book.author_id.name == "Ada", book.author_id.name
    assert book._hyper_deferred == frozenset({"body"}), book._hyper_deferred
    assert book.author_id._hyper_deferred == frozenset({"bio"}), (
        book.author_id._hyper_deferred
    )


@test("join_related()+only(): the FK stays scalar and the alias narrows")
async def test_join_related_with_only():
    book = await (
        SrBook.objects.join_related(author="author_id")
        .only("title", "author_id__name")
        .first()
    )
    assert isinstance(book.author_id, int), type(book.author_id).__name__
    assert book.author.name == "Ada", book.author.name
    assert "bio" in book.author._hyper_deferred, book.author._hyper_deferred


@test("two-hop select_related(): the intermediate instance is attached too")
async def test_two_hop_hydration():
    book = await SrBook.objects.select_related("author_id__publisher_id").first()
    author = book.author_id
    assert isinstance(author, SrAuthor), type(author).__name__
    assert isinstance(author.publisher_id, SrPublisher), type(
        author.publisher_id
    ).__name__
    assert author.publisher_id.city == "Oslo", author.publisher_id.city


@test("two-hop select_related()+only(): the deepest instance defers correctly")
async def test_two_hop_deferral():
    book = await (
        SrBook.objects.select_related("author_id__publisher_id")
        .only("title", "author_id__publisher_id__name")
        .first()
    )
    pub = book.author_id.publisher_id
    assert pub.name == "Northbound", pub.name
    assert "city" in pub._hyper_deferred, pub._hyper_deferred
    try:
        len(pub.city)
    except DeferredFieldError:
        return
    raise AssertionError("a deferred two-hop column was usable")


@test("select_related() control: an unnarrowed join records no deferral")
async def test_unnarrowed_hydration_control():
    book = await SrBook.objects.select_related("author_id").first()
    assert book._hyper_deferred == frozenset(), book._hyper_deferred
    assert book.author_id._hyper_deferred == frozenset(), book.author_id._hyper_deferred
    assert book.body.startswith("body-0"), book.body
    assert book.author_id.bio.startswith("b"), book.author_id.bio


@test("only()+select_related(): a LEFT JOIN miss still hydrates as None")
async def test_join_miss_is_none():
    orphan = await SrBook(title="orphan", body="x", author_id=None).save()
    try:
        book = await (
            SrBook.objects.select_related("author_id")
            .only("title", "author_id__name")
            .filter(id=orphan.id)
            .first()
        )
        assert book.author_id is None, book.author_id
    finally:
        await SrBook.objects.filter(id=orphan.id).delete()


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    db = await setup_db()

    print(f"\nonly()/defer() + select_related() tests ({len(tests)} tests)")
    print("=" * 60)

    for t in tests:
        await t()

    print(f"\n{'=' * 60}")
    print(f"Results: {RESULTS['passed']} passed, {RESULTS['failed']} failed")

    if RESULTS["errors"]:
        print("\nFailures:")
        for name, tb in RESULTS["errors"]:
            print(f"\n--- {name} ---")
            print(tb)

    await teardown_db(db)
    return 0 if RESULTS["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
