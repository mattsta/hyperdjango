"""``pk`` on a filter's right-hand side is the primary-key column.

What was wrong
--------------
``filter(parent_id=F("pk"))`` compiled to ``"parent_id" = "pk"``: the bare
``F`` short-circuited in ``lookups._render_expression_rhs`` straight to the
model-free column qualifier, which knows nothing of the ``pk`` alias, and a
composite right-hand side (``F("pk") + 1``, ``F("author__pk")`` beside a join)
was bound through the same qualifier. The left-hand side, a ``When`` and an
annotation already read ``pk`` as the key; the right-hand side of a filter did
not, so PostgreSQL refused a column the table does not have.

What this proves
----------------
  * ``filter(x=F("pk"))``, ``exclude(x=F("pk"))`` and ``filter(x__gt=F("pk"))``
    select the rows the same comparison against ``F("id")`` selects;
  * ``F("pk") + 1`` and ``F("author__pk")`` through a join read the key;
  * a composite key on the right-hand side is refused, naming its members;
  * a model with a real column named ``pk`` keeps that column.

Run: uv run hyper-test filter_rhs_pk
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class RpAuthor(TimestampMixin, Model):
    class Meta:
        table = "rp_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    fav: int = Field(default=0)


class RpNode(TimestampMixin, Model):
    class Meta:
        table = "rp_nodes"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    parent_id: int = Field(default=0)
    author_id: int | None = Field(foreign_key=RpAuthor, default=None)


class RpPair(TimestampMixin, Model):
    class Meta:
        table = "rp_pairs"

    left: int = Field(primary_key=True)
    right: int = Field(primary_key=True)
    v: int = Field(default=0)


class RpOwnPk(TimestampMixin, Model):
    class Meta:
        table = "rp_own_pk"

    id: int = Field(primary_key=True, auto=True)
    pk: int = Field(default=0)
    v: int = Field(default=0)


def names(rows: list[RpNode]) -> list[str]:
    return sorted(r.name for r in rows)


async def run_all(db: Database) -> None:
    for model in (RpAuthor, RpNode, RpPair, RpOwnPk):
        await create_table_for_model(model, db=db, drop=True)
    ann = await RpAuthor.objects.create(name="ann")
    root = await RpNode.objects.create(name="root", author_id=ann.id)
    await RpNode.objects.filter(id=root.id).update(parent_id=root.id)
    await RpNode.objects.create(name="child", parent_id=root.id)
    await RpNode.objects.create(name="ahead", parent_id=root.id + 100)
    await RpAuthor.objects.filter(id=ann.id).update(fav=root.id)

    by_pk = names(await RpNode.objects.filter(parent_id=F("pk")).all())
    by_id = names(await RpNode.objects.filter(parent_id=F("id")).all())
    check("filter(x=F('pk')) is filter(x=F('id'))", by_pk == by_id == ["root"], by_pk)
    ex = names(await RpNode.objects.exclude(parent_id=F("pk")).all())
    check("exclude(x=F('pk')) is its complement", ex == ["ahead", "child"], ex)
    gt = names(await RpNode.objects.filter(parent_id__gt=F("pk")).all())
    check("a comparison lookup against F('pk')", gt == ["ahead"], gt)
    plus = names(await RpNode.objects.filter(parent_id=F("pk") + 0).all())
    check("F('pk') + 0 on the right-hand side reads the key", plus == ["root"], plus)
    joined = names(await RpNode.objects.filter(author__fav=F("pk")).all())
    check(
        "F('pk') beside a join reads the base table's key", joined == ["root"], joined
    )
    ann_rows = names(await RpNode.objects.filter(author_id=F("author__pk")).all())
    check(
        "F('author__pk') reads the related key: author_id = author.pk holds for "
        "the row that has an author",
        ann_rows == ["root"],
        ann_rows,
    )
    shifted = names(await RpNode.objects.filter(author_id=F("author__pk") + 1).all())
    check("F('author__pk') + 1 matches nothing", shifted == [], shifted)

    refused = ""
    try:
        await RpPair.objects.filter(v=F("pk")).all()
    except ValueError as exc:
        refused = str(exc)
    check(
        "a composite key on the right-hand side is refused, naming its members",
        "left" in refused and "right" in refused,
        refused,
    )

    await RpOwnPk.objects.create(pk=5, v=5)
    await RpOwnPk.objects.create(pk=5, v=6)
    own = await RpOwnPk.objects.filter(v=F("pk")).count()
    check("a real column named pk keeps its name", own == 1, f"{own}")


def main() -> bool:
    db = Database(DB_URL, max_size=3)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:

        async def teardown() -> None:
            for table in ("rp_nodes", "rp_authors", "rp_pairs", "rp_own_pk"):
                await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            await db.disconnect()

        asyncio.run(teardown())
    return finish()


if __name__ == "__main__":
    run_main(main)
