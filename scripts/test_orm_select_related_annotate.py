#!/usr/bin/env python3
"""
annotate() survives select_related().

The SELECT has always emitted annotation columns after the joined ones, but the
select_related hydration path read only the columns its join plan knew about:
annotations were neither sliced off the row nor attached to the instance, so
`.select_related("author_id").annotate(x=...)` returned instances with no `x`
at all and no error to say so.

These tests pin both halves — the emitted SQL still carries the annotation
column in the position hydration expects, and the hydrated instance carries the
annotation value alongside its related instance. They cover a plain join, a
`join_related()` alias, a two-hop join, several annotations at once, and the
narrowed case where `only()` shortens the column list the annotations sit
behind.

Usage:
    uv run hyper-test orm_select_related_annotate

# hyper-test: db_isolated
"""

import asyncio
import inspect
import sys
import traceback

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F, Value
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DeferredColumn,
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
# Three tables, two hops: Article → Writer → Desk
# ---------------------------------------------------------------------------


class SraDesk(TimestampMixin, Model):
    class Meta:
        table = "sra_desks"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class SraWriter(TimestampMixin, Model):
    class Meta:
        table = "sra_writers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    bio: str = Field(default="")
    desk_id: int = Field(foreign_key=SraDesk)


class SraArticle(TimestampMixin, Model):
    class Meta:
        table = "sra_articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    views: int = Field(default=0)
    writer_id: int | None = Field(foreign_key=SraWriter, default=None)


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await create_table_for_model(SraDesk, db=db, drop=True)
    await create_table_for_model(SraWriter, db=db, drop=True)
    await create_table_for_model(SraArticle, db=db, drop=True)
    desk = await SraDesk(name="Foreign").save()
    writer = await SraWriter(name="Ada", bio="reporter", desk_id=desk.id).save()
    for i in range(3):
        await SraArticle(
            title=f"story-{i}", body="b" * (i + 1), views=i * 10, writer_id=writer.id
        ).save()
    return db


async def teardown_db(db):
    for table in ("sra_articles", "sra_writers", "sra_desks"):
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await db.disconnect()


def _select_list(sql: str) -> list[str]:
    """The SELECT column list of a compiled statement, as emitted."""
    head = sql[len("SELECT ") : sql.index(" FROM ")]
    return [c.strip() for c in head.split(",")]


# ---------------------------------------------------------------------------
# Emitted SQL
# ---------------------------------------------------------------------------


@test("the annotation column is emitted after every joined column")
def test_annotation_is_last_in_the_select_list():
    compiled = (
        SraArticle.objects.select_related("writer_id")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    assert cols[-1] == "LENGTH(sra_articles.title) AS title_len", cols[-1]
    # Every other column belongs to the join plan — the base table's columns
    # first, then the joined table's, and nothing after them but annotations.
    base = [c for c in cols if c.startswith('"sra_articles".')]
    joined = [c for c in cols if " AS writer_id__" in c]
    assert cols[: len(base)] == base, cols
    assert cols[len(base) : len(base) + len(joined)] == joined, cols
    assert len(base) + len(joined) == len(cols) - 1, cols
    assert any(" AS writer_id__name" in c for c in cols), cols


@test("several annotations keep their declared order behind the join")
def test_multiple_annotations_keep_order():
    compiled = (
        SraArticle.objects.select_related("writer_id")
        .annotate(a="1", b="2", c="3")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    assert cols[-3:] == ["1 AS a", "2 AS b", "3 AS c"], cols[-3:]


@test("an Expression annotation binds its params after the WHERE params")
def test_expression_annotation_params():
    compiled = (
        SraArticle.objects.select_related("writer_id").annotate(flag=Value(7)).to_sql()
    )
    assert compiled.params == [7], compiled.params
    assert _select_list(compiled.sql)[-1] == "$1::BIGINT AS flag", compiled.sql


@test("only() narrows the columns the annotation sits behind")
def test_only_narrows_and_annotation_still_last():
    compiled = (
        SraArticle.objects.select_related("writer_id")
        .only("title", "writer_id__name")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .to_sql()
    )
    cols = _select_list(compiled.sql)
    assert cols[-1] == "LENGTH(sra_articles.title) AS title_len", cols[-1]
    assert '"sra_articles"."body"' not in cols, compiled.sql
    joined = [c for c in cols if " AS writer_id__" in c]
    names = [c.rsplit("AS writer_id__", 1)[1] for c in joined]
    # pk is never narrowed away; desk_id is not, because this query does not
    # follow that second hop, so nothing needs its FK column.
    assert names == ["id", "name"], names


# ---------------------------------------------------------------------------
# Hydrated instances
# ---------------------------------------------------------------------------


@test("the annotation lands on the instance alongside the related object")
async def test_annotation_attached_with_relation():
    rows = (
        await SraArticle.objects.select_related("writer_id")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .order_by("id")
        .all()
    )
    assert len(rows) == 3, len(rows)
    for row in rows:
        assert isinstance(row.writer_id, SraWriter), type(row.writer_id)
        assert row.writer_id.name == "Ada", row.writer_id.name
        assert row.title_len == len(row.title), (row.title_len, row.title)


@test("several annotations all land, each with its own value")
async def test_multiple_annotations_attached():
    row = (
        await SraArticle.objects.select_related("writer_id")
        .annotate(
            title_len="LENGTH(sra_articles.title)",
            body_len="LENGTH(sra_articles.body)",
            doubled=F("views") * 2,
        )
        .order_by("-views")
        .first()
    )
    assert row.title_len == len(row.title), row.title_len
    assert row.body_len == len(row.body), row.body_len
    assert row.doubled == row.views * 2, (row.doubled, row.views)
    assert isinstance(row.writer_id, SraWriter), type(row.writer_id)


@test("a two-hop join still puts the annotation on the base instance")
async def test_nested_join_annotation():
    row = (
        await SraArticle.objects.select_related("writer_id__desk_id")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .order_by("id")
        .first()
    )
    assert isinstance(row.writer_id, SraWriter), type(row.writer_id)
    assert isinstance(row.writer_id.desk_id, SraDesk), type(row.writer_id.desk_id)
    assert row.title_len == len(row.title), row.title_len
    # The annotation belongs to the base row, not to a joined instance.
    assert "title_len" not in row.writer_id.__dict__, row.writer_id.__dict__


@test("join_related() aliases and annotations coexist")
async def test_join_related_alias_with_annotation():
    row = (
        await SraArticle.objects.join_related(writer="writer_id")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .order_by("id")
        .first()
    )
    assert isinstance(row.writer_id, int), type(row.writer_id)
    assert isinstance(row.writer, SraWriter), type(row.writer)
    assert row.title_len == len(row.title), row.title_len


@test("only() + select_related() + annotate(): all three hold at once")
async def test_narrowed_join_with_annotation():
    row = (
        await SraArticle.objects.select_related("writer_id")
        .only("title", "writer_id__name")
        .annotate(title_len="LENGTH(sra_articles.title)")
        .order_by("id")
        .first()
    )
    assert row.title == "story-0", row.title
    assert row.title_len == len("story-0"), row.title_len
    assert isinstance(row.writer_id, SraWriter), type(row.writer_id)
    assert row.writer_id.name == "Ada", row.writer_id.name
    # Narrowing still records what it left out, on both sides of the join.
    assert isinstance(row.__dict__["body"], DeferredColumn), row.__dict__["body"]
    assert isinstance(row.writer_id.__dict__["bio"], DeferredColumn), (
        row.writer_id.__dict__["bio"]
    )


@test("a LEFT JOIN miss still carries the annotation")
async def test_null_relation_keeps_annotation():
    orphan = await SraArticle(title="orphan", body="x", views=1).save()
    try:
        row = (
            await SraArticle.objects.select_related("writer_id")
            .annotate(title_len="LENGTH(sra_articles.title)")
            .filter(id=orphan.id)
            .first()
        )
        assert row.writer_id is None, row.writer_id
        assert row.title_len == len("orphan"), row.title_len
    finally:
        await SraArticle.objects.filter(id=orphan.id).delete()


@test("an unannotated joined query is unchanged")
async def test_no_annotation_is_untouched():
    row = await SraArticle.objects.select_related("writer_id").order_by("id").first()
    assert isinstance(row.writer_id, SraWriter), type(row.writer_id)
    assert row.title == "story-0", row.title


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    db = await setup_db()

    print(f"\nselect_related() + annotate() tests ({len(tests)} tests)")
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
