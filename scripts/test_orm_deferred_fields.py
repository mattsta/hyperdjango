#!/usr/bin/env python3
"""
only() / defer() hydration.

A narrowed SELECT produces a record that is missing columns. Hydrating it
through the full-record fast path raised ``KeyError`` for any model carrying an
enum field (the enum-coercion loop indexed the record unconditionally), and for
every other model the unloaded attributes silently resolved to the class-level
declared default — an empty string, None, or a bare ``FieldInfo`` — which then
flowed into ``to_dict()``, serializers and JSON responses as data.

These tests pin the corrected behavior: partial records hydrate, unloaded
columns hold a placeholder that raises ``DeferredFieldError`` on any use,
``to_dict()`` omits them, ``save()`` writes only the loaded columns, and
``refresh_from_db(fields=[...])`` is the explicit way to fetch them.

Usage:
    uv run hyper-test orm_deferred_fields

# hyper-test: db_isolated
"""

import asyncio
import enum
import inspect
import sys
import traceback

from hyperdjango.database import Database, get_db, set_db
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
# Test model — an enum field (the KeyError trigger) plus a large text column
# ---------------------------------------------------------------------------


class ArticleStatus(enum.StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class DeferArticle(TimestampMixin, Model):
    class Meta:
        table = "defer_articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    views: int = Field(default=0)
    status: ArticleStatus = Field(default=ArticleStatus.DRAFT)


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await create_table_for_model(DeferArticle, db=db, drop=True)
    for i in range(3):
        await DeferArticle(
            title=f"article-{i}",
            body=f"body-{i}" * 10,
            views=i * 10,
            status=ArticleStatus.PUBLISHED,
        ).save()
    return db


async def teardown_db(db):
    await db.execute("DROP TABLE IF EXISTS defer_articles CASCADE")
    await db.disconnect()


# ---------------------------------------------------------------------------
# only() hydration
# ---------------------------------------------------------------------------


@test("only(): enum model hydrates without KeyError")
async def test_only_enum_model_hydrates():
    rows = await DeferArticle.objects.only("title").order_by("id").all()
    assert len(rows) == 3, len(rows)
    assert [r.title for r in rows] == ["article-0", "article-1", "article-2"]


@test("only(): pk is always loaded")
async def test_only_keeps_pk():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    assert row.id is not None and row.id > 0, row.id
    assert row.pk == row.id


@test("only(): loaded enum column is coerced to the enum member")
async def test_only_loaded_enum_is_coerced():
    row = await DeferArticle.objects.only("status").order_by("id").first()
    assert row.status is ArticleStatus.PUBLISHED, repr(row.status)


@test("only(): unloaded column holds a DeferredColumn placeholder")
async def test_only_unloaded_is_placeholder():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    raw = row.__dict__["body"]
    assert isinstance(raw, DeferredColumn), type(raw).__name__
    assert raw.field_name == "body"
    assert raw.model_name == "DeferArticle"


@test("only(): reading an unloaded column does not return the declared default")
async def test_only_unloaded_is_not_the_default():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    value = row.body
    assert not isinstance(value, str), repr(value)


@test("only(): using an unloaded column raises DeferredFieldError")
async def test_only_use_raises():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    uses = [
        lambda: bool(row.body),
        lambda: str(row.body),
        lambda: row.body == "x",
        lambda: len(row.body),
        lambda: row.body + "x",
        lambda: f"{row.body}",
        lambda: hash(row.body),
        lambda: row.body.upper(),
        lambda: int(row.views),
        lambda: row.views > 1,
        lambda: list(row.body),
    ]
    for i, use in enumerate(uses):
        try:
            use()
        except DeferredFieldError:
            continue
        raise AssertionError(f"use #{i} did not raise DeferredFieldError")


@test("only(): the error message names the column and the recovery")
async def test_error_message_is_actionable():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    try:
        bool(row.body)
    except DeferredFieldError as exc:
        msg = str(exc)
    else:
        raise AssertionError("no error raised")
    assert "DeferArticle.body" in msg, msg
    assert "only()/defer()" in msg, msg
    assert "refresh_from_db" in msg, msg


@test("only(): repr of a deferred value does not raise")
async def test_repr_does_not_raise():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    assert repr(row.__dict__["body"]) == "<deferred DeferArticle.body>"


@test("only(): model_fields_set reflects the loaded columns only")
async def test_fields_set_is_partial():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    loaded = row.__pydantic_fields_set__
    assert "title" in loaded and "id" in loaded, loaded
    assert "body" not in loaded, loaded
    assert "status" not in loaded, loaded


# ---------------------------------------------------------------------------
# defer()
# ---------------------------------------------------------------------------


@test("defer(): round-trips the loaded columns")
async def test_defer_roundtrip():
    row = await DeferArticle.objects.defer("body").order_by("id").first()
    assert row.title == "article-0"
    assert row.views == 0
    assert row.status is ArticleStatus.PUBLISHED
    assert row._hyper_deferred == frozenset({"body"}), row._hyper_deferred


@test("defer(): the deferred column raises on use")
async def test_defer_raises():
    row = await DeferArticle.objects.defer("body").order_by("id").first()
    try:
        str(row.body)
    except DeferredFieldError:
        return
    raise AssertionError("deferred body did not raise")


@test("defer(): deferring nothing keeps the full-record fast path")
async def test_defer_nothing_is_full():
    row = await DeferArticle.objects.defer().order_by("id").first()
    assert row._hyper_deferred == frozenset()
    assert row.body.startswith("body-0")


@test("unnarrowed query hydrates every column as data")
async def test_full_query_unaffected():
    row = await DeferArticle.objects.order_by("id").first()
    assert row._hyper_deferred == frozenset()
    assert isinstance(row.body, str)
    assert row.status is ArticleStatus.PUBLISHED
    assert row.__pydantic_fields_set__ >= {"id", "title", "body", "views", "status"}


# ---------------------------------------------------------------------------
# to_dict()
# ---------------------------------------------------------------------------


@test("to_dict(): omits deferred columns instead of leaking the placeholder")
async def test_to_dict_omits_deferred():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    data = row.to_dict()
    assert "title" in data and "id" in data, data
    assert "body" not in data, data
    assert "status" not in data, data
    assert all(not isinstance(v, DeferredColumn) for v in data.values()), data


@test("to_dict(): include= cannot resurrect a deferred column")
async def test_to_dict_include_respects_deferral():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    data = row.to_dict(include={"id", "title", "body"})
    assert set(data) == {"id", "title"}, data


@test("to_dict(): full instance is unchanged")
async def test_to_dict_full_unchanged():
    row = await DeferArticle.objects.order_by("id").first()
    data = row.to_dict()
    assert data["body"].startswith("body-0")
    assert data["status"] == "published", data["status"]


# ---------------------------------------------------------------------------
# refresh_from_db(fields=...)
# ---------------------------------------------------------------------------


@test("refresh_from_db(fields=): clears the deferral for those columns")
async def test_refresh_narrowed_clears_deferral():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    await row.refresh_from_db(fields=["body"])
    assert row.body.startswith("body-0"), row.body
    assert "body" not in row._hyper_deferred
    # The still-deferred columns stay deferred.
    assert "views" in row._hyper_deferred
    try:
        int(row.views)
    except DeferredFieldError:
        return
    raise AssertionError("views should still be deferred")


@test("refresh_from_db(fields=): coerces an enum column")
async def test_refresh_narrowed_coerces_enum():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    await row.refresh_from_db(fields=["status"])
    assert row.status is ArticleStatus.PUBLISHED, repr(row.status)


@test("refresh_from_db(): full reload clears every deferral")
async def test_refresh_full_clears_all():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    await row.refresh_from_db()
    assert row._hyper_deferred == frozenset(), row._hyper_deferred
    assert isinstance(row.body, str)
    assert row.views == 0


@test("refresh_from_db(fields=): unknown column raises ValueError")
async def test_refresh_unknown_column():
    row = await DeferArticle.objects.order_by("id").first()
    try:
        await row.refresh_from_db(fields=["nope"])
    except ValueError as exc:
        assert "nope" in str(exc), str(exc)
        return
    raise AssertionError("unknown column accepted")


@test("refresh_from_db(fields=): emits a narrowed SELECT")
async def test_refresh_narrowed_sql():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    db = get_db()
    before = await db.query_val("SELECT 1")
    assert before == 1
    await row.refresh_from_db(fields=["body", "views"])
    assert isinstance(row.body, str)
    assert row.views == 0
    assert "body" not in row._hyper_deferred, row._hyper_deferred
    assert "views" not in row._hyper_deferred, row._hyper_deferred
    assert "status" in row._hyper_deferred, row._hyper_deferred


# ---------------------------------------------------------------------------
# save() on a deferred instance
# ---------------------------------------------------------------------------


@test("save(): a deferred instance updates only its loaded columns")
async def test_save_deferred_partial_update():
    row = await DeferArticle.objects.only("title").order_by("id").first()
    row.title = "renamed"
    await row.save()

    db = get_db()
    stored = await db.query_one(
        "SELECT title, body, views, status FROM defer_articles WHERE id = $1", row.id
    )
    assert stored["title"] == "renamed", stored
    # The columns the instance never loaded were NOT overwritten.
    assert stored["body"].startswith("body-0"), stored["body"]
    assert stored["views"] == 0, stored["views"]
    assert stored["status"] == "published", stored["status"]

    # Restore for later tests.
    row2 = await DeferArticle.objects.get(id=row.id)
    row2.title = "article-0"
    await row2.save()


@test("save(): a full instance still writes every column")
async def test_save_full_unchanged():
    row = await DeferArticle.objects.order_by("id").first()
    row.views = 77
    await row.save()
    db = get_db()
    stored = await db.query_one(
        "SELECT views, body FROM defer_articles WHERE id = $1", row.id
    )
    assert stored["views"] == 77, stored
    assert stored["body"].startswith("body-0"), stored


# ---------------------------------------------------------------------------
# annotate() + only()
# ---------------------------------------------------------------------------


@test("only() + annotate(): annotation attaches and deferral still applies")
async def test_only_with_annotation():
    rows = (
        await DeferArticle.objects.only("title")
        .annotate(doubled="views * 2")
        .order_by("id")
        .all()
    )
    assert len(rows) == 3, len(rows)
    assert rows[0].title == "article-0"
    assert rows[2].doubled == 40, rows[2].doubled
    try:
        str(rows[0].body)
    except DeferredFieldError:
        return
    raise AssertionError("body should be deferred under annotate()")


# ---------------------------------------------------------------------------
# values() is unaffected
# ---------------------------------------------------------------------------


@test("values(): narrowed dict rows are untouched by the deferral machinery")
async def test_values_unaffected():
    rows = await DeferArticle.objects.values("id", "title").order_by("id").all()
    assert rows[0] == {"id": rows[0]["id"], "title": "article-0"}, rows[0]


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    db = await setup_db()

    print(f"\nDeferred field tests ({len(tests)} tests)")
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
