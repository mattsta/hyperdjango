"""A counter declared with ``Meta.counters`` is exact under every writer.

What was wrong. Denormalized counts (a forum's post count, a post's comment
count, a poll option's vote count) were kept by hand: each call site that
inserted, deleted, soft-deleted, restored, published or moved a child row also
had to remember ``F("post_count") ± 1`` on the parent, and a nightly job
reconciled whatever one of them forgot. hypernews kept eleven such pairs; the
forum-creation path set ``subscriber_count=1`` beside the creator's membership
row, publishing a draft counted it but saving the draft did not, and the
reconciler counted drafts — so the job itself moved counts the handlers then
contradicted. Nothing could say, for a given parent column, which writes move
it.

What the platform does now. The child declares
``CounterCache(Parent, "column", fk=..., where=Q(...))`` and ``hyper setup``
installs a row trigger on the child table that moves the parent's column in
the same statement as the child write.

What this proves, against a live database: an insert that matches ``where``
counts and one that does not is not counted; publishing (an update of a
``where`` column) counts, a soft delete uncounts, a restore recounts, a move
to another parent moves the count, a hard delete of a live row uncounts and of
a soft-deleted row does not; a set-based ``QuerySet.update()`` and a raw SQL
insert are counted the same; the trigger fires only on updates of the key and
the ``where`` columns; forty threads creating and deleting children at once
leave the count exact; a count written directly is reported by
``counter_drift`` and put back by ``reconcile_counters``, which reports the
value it replaced; a declaration naming a missing column or a key that is not
a foreign key to the parent is refused at class creation; and ``Greatest`` /
``Least`` clamp a set-based update in one statement.

# hyper-test: db_isolated
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

from hyperdjango.counters import (
    CounterCache,
    counter_drift,
    counters_of,
    reconcile_counters,
)
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F, Greatest, Least, Q
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class CcForum(TimestampMixin, Model):
    class Meta:
        table = "cc_forums"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")
    live_posts: int = Field(default=0)
    all_posts: int = Field(default=0)
    floor: int = Field(default=0)


class CcPost(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "cc_posts"
        counters = (
            CounterCache(
                CcForum,
                "live_posts",
                fk="forum_id",
                where=Q(is_deleted=False, state="published"),
            ),
            CounterCache(CcForum, "all_posts", fk="forum_id"),
        )

    id: int = Field(primary_key=True, auto=True)
    forum_id: int | None = Field(default=None, foreign_key=CcForum)
    title: str = Field(default="")
    state: str = Field(default="published")


async def _counts(forum_id: int) -> tuple[int, int]:
    forum = await CcForum.objects.filter(id=forum_id).first()
    return forum.live_posts, forum.all_posts


async def test_writes_move_the_count(db: Database) -> None:
    a = CcForum(name="a")
    await a.save()
    b = CcForum(name="b")
    await b.save()

    post = CcPost(forum_id=a.id, title="one")
    await post.save()
    check("an insert that matches is counted", await _counts(a.id) == (1, 1))

    draft = CcPost(forum_id=a.id, title="draft", state="draft")
    await draft.save()
    check(
        "an insert that does not match is not counted, every row is in the "
        "unconditional count",
        await _counts(a.id) == (1, 2),
        await _counts(a.id),
    )
    await CcPost.objects.filter(id=draft.id).update(state="published")
    check("publishing counts it", await _counts(a.id) == (2, 2))

    await post.delete()
    check("a soft delete uncounts", await _counts(a.id) == (1, 2))
    await post.restore()
    check("a restore counts it again", await _counts(a.id) == (2, 2))

    await CcPost.objects.filter(id=post.id).update(forum_id=b.id)
    check(
        "a move takes it from one parent to the other",
        (await _counts(a.id), await _counts(b.id)) == ((1, 1), (1, 1)),
    )
    await CcPost.objects.filter(id=post.id).update(forum_id=None)
    check("a move to no parent uncounts it", await _counts(b.id) == (0, 0))

    await CcPost.objects.filter(id=draft.id).delete()
    check("soft-deleted", await _counts(a.id) == (0, 1))
    await CcPost.objects.with_deleted().filter(id=draft.id).hard_delete()
    check(
        "a hard delete of a soft-deleted row takes only the unconditional count",
        await _counts(a.id) == (0, 0),
        await _counts(a.id),
    )

    await CcPost(forum_id=a.id, title="x").save()
    await CcPost(forum_id=a.id, title="y").save()
    await CcPost.objects.filter(forum_id=a.id).update(forum_id=b.id)
    check(
        "a set-based update moves every row it touched",
        (await _counts(a.id), await _counts(b.id)) == ((0, 0), (2, 2)),
    )
    await db.execute(
        "INSERT INTO cc_posts (forum_id, title, state, is_deleted, created_at, "
        "updated_at) VALUES ($1, 'raw', 'published', false, now(), now())",
        b.id,
    )
    check("a raw SQL insert is counted", await _counts(b.id) == (3, 3))


async def test_trigger_watches_only_its_columns(db: Database) -> None:
    rows = await db.query_tuples(
        "SELECT pg_get_triggerdef(t.oid) FROM pg_trigger t "
        "WHERE t.tgrelid = to_regclass('cc_posts') AND NOT t.tgisinternal "
        "ORDER BY t.tgname"
    )
    definitions = [r[0] for r in rows]
    live = [d for d in definitions if "is_deleted, state" in d]
    check("one trigger per counter", len(definitions) == 2, definitions)
    check(
        "the conditional counter fires on updates of its key and condition only",
        len(live) == 1
        and "UPDATE OF forum_id, is_deleted, state" in live[0]
        and "title" not in live[0],
        live,
    )
    forum = CcForum(name="quiet")
    await forum.save()
    post = CcPost(forum_id=forum.id)
    await post.save()
    await CcForum.objects.filter(id=forum.id).update(live_posts=40)
    await CcPost.objects.filter(id=post.id).update(title="renamed")
    check(
        "an update of another column leaves the parent alone",
        (await _counts(forum.id))[0] == 40,
    )


CONCURRENT = 40


def _create_then_delete(forum_id: int, index: int) -> None:
    async def work() -> None:
        post = CcPost(forum_id=forum_id, title=f"c{index}")
        await post.save()
        if index % 4 == 0:
            await CcPost.objects.filter(id=post.id).delete()

    asyncio.run(work())


async def test_concurrent_writers_are_exact(db: Database) -> None:
    forum = CcForum(name="busy")
    await forum.save()
    with ThreadPoolExecutor(max_workers=16) as pool:
        await asyncio.gather(
            *(
                asyncio.wrap_future(pool.submit(_create_then_delete, forum.id, i))
                for i in range(CONCURRENT)
            )
        )
    live = await CcPost.objects.filter(forum_id=forum.id).count()
    every = await CcPost.objects.with_deleted().filter(forum_id=forum.id).count()
    check(
        f"{CONCURRENT} concurrent writers leave both counts exact",
        await _counts(forum.id) == (live, every) and live == CONCURRENT * 3 // 4,
        (await _counts(forum.id), live, every),
    )


async def test_reconcile(db: Database) -> None:
    forum = CcForum(name="drifted")
    await forum.save()
    await CcPost(forum_id=forum.id).save()
    await CcForum.objects.filter(id=forum.id).update(live_posts=9)
    drift = [d for d in await counter_drift(CcForum) if d.parent_key == forum.id]
    check(
        "a directly written count is reported, with what it holds and what is there",
        [(d.column, d.stored, d.counted) for d in drift] == [("live_posts", 9, 1)],
        drift,
    )
    fixed = [d for d in await reconcile_counters(CcForum) if d.parent_key == forum.id]
    check(
        "reconcile puts it back and reports the value it replaced",
        [(d.column, d.stored, d.counted) for d in fixed] == [("live_posts", 9, 1)]
        and await _counts(forum.id) == (1, 1),
        (fixed, await _counts(forum.id)),
    )
    check("nothing is left to reconcile", await reconcile_counters(CcForum) == [])
    check(
        "the parent knows both counters its children declared",
        [b.column for b in counters_of(CcForum)] == ["live_posts", "all_posts"],
    )


def test_refusals() -> None:
    refused: list[str] = []
    try:

        class _NoColumn(TimestampMixin, Model):
            class Meta:
                table = "cc_no_column"
                counters = (CounterCache(CcForum, "missing", fk="forum_id"),)

            id: int = Field(primary_key=True, auto=True)
            forum_id: int | None = Field(default=None, foreign_key=CcForum)

    except TypeError as exc:
        refused.append(str(exc))
    try:

        class _NotAForeignKey(TimestampMixin, Model):
            class Meta:
                table = "cc_not_fk"
                counters = (CounterCache(CcForum, "all_posts", fk="forum_id"),)

            id: int = Field(primary_key=True, auto=True)
            forum_id: int = Field(default=0)

    except TypeError as exc:
        refused.append(str(exc))
    check(
        "a missing parent column and a key that is not a foreign key are refused",
        len(refused) == 2
        and "'missing' is not a column" in refused[0]
        and "must be a foreign key" in refused[1],
        refused,
    )


async def test_greatest_least(db: Database) -> None:
    forum = CcForum(name="clamped")
    await forum.save()
    await CcForum.objects.filter(id=forum.id).update(floor=Greatest(F("floor") - 1, 0))
    after = await CcForum.objects.filter(id=forum.id).first()
    check("Greatest keeps a decrement at zero", after.floor == 0, after.floor)
    await CcForum.objects.filter(id=forum.id).update(floor=Least(F("floor") + 10, 3))
    after = await CcForum.objects.filter(id=forum.id).first()
    check("Least caps an increment", after.floor == 3, after.floor)
    row = (
        await CcForum.objects.filter(id=forum.id)
        .annotate(top=Greatest(F("floor"), F("live_posts"), 7))
        .values("top")
        .first()
    )
    check("Greatest annotates over columns and literals", row["top"] == 7, row)
    refused = False
    try:
        Greatest(F("floor"))
    except ValueError:
        refused = True
    check("Greatest of one expression is refused", refused)


async def test_search_path_cannot_redirect(db: Database) -> None:
    """A session whose search_path names another schema's copy of the parent
    table still counts into this schema's parent: the trigger's function
    resolves its tables where ``hyper setup`` installed it."""
    forum = CcForum(name="pinned")
    await forum.save()
    schema = await db.query_val("SELECT current_schema()")
    other = f"{schema}_cc_other"
    await db.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")
    await db.execute(f"CREATE SCHEMA {other}")
    await db.execute(f"CREATE TABLE {other}.cc_forums (LIKE {schema}.cc_forums)")
    await db.execute(
        f"INSERT INTO {other}.cc_forums SELECT * FROM {schema}.cc_forums WHERE id = $1",
        forum.id,
    )
    try:
        async with db.transaction():
            await db.execute(f"SET LOCAL search_path = {other}")
            await db.execute(
                f"INSERT INTO {schema}.cc_posts (forum_id, title, state, "
                "is_deleted, created_at, updated_at) "
                "VALUES ($1, 'elsewhere', 'published', false, now(), now())",
                forum.id,
            )
        shadow = await db.query_val(
            f"SELECT live_posts FROM {other}.cc_forums WHERE id = $1", forum.id
        )
        check(
            "the count lands in the trigger's schema, not the session's",
            await _counts(forum.id) == (1, 1) and shadow == 0,
            f"counts={await _counts(forum.id)} shadow={shadow}",
        )
    finally:
        await db.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(CcForum, db=db, drop=True)
        await create_table_for_model(CcPost, db=db, drop=True)
        await test_writes_move_the_count(db)
        await test_trigger_watches_only_its_columns(db)
        await test_concurrent_writers_are_exact(db)
        await test_reconcile(db)
        await test_greatest_least(db)
        await test_search_path_cannot_redirect(db)
    finally:
        await db.disconnect()


def main() -> bool:
    test_refusals()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
