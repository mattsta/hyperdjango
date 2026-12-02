"""HyperNews keeps its counts, pages, searches and references on the platform.

What was wrong. HyperNews hand-built four things the platform now provides,
and each had drifted into a defect:

- Keyset pages. Every listing (front page, forum tabs, members, saved items,
  inbox, search) paged with row-value SQL written per tab over the private
  ``rest._encode_cursor``/``_decode_cursor``. When that codec changed shape the
  service kept passing a string and indexing the result, so every request
  carrying ``?cursor=`` raised: no listing had a working second page.
- Counts. Eleven call sites moved ``F("post_count")``, ``subscriber_count``,
  ``comment_count``, the vote and agreement tallies and a poll option's
  ``vote_count`` (in raw ``GREATEST`` SQL) by hand; forum creation set
  ``subscriber_count=1`` beside the creator's membership row, a soft-deleted
  comment was never uncounted, and the reconciler counted drafts the
  handlers did not.
- Search. The index was ``title || COALESCE(text, '')`` and the query
  ``title || text``, so every search read the whole table — and it returned
  other members' drafts.
- References. ``forum_id``, ``post_id``, ``comment_id``, ``actor_id``,
  ``reporter_id`` and friends were integers with ``0`` for "none" and no
  foreign key: automod's report (``reporter_id=0``) and its audit line
  (``moderator_id=0``) violated the keys that did exist, and a vote could
  name both a post and a comment.

What this proves, on a seeded database. Every model that declares a search
EXPLAINs to its own GIN index (sequential scans priced out), and a post
search finds a published post and not a draft. The counters are exact after
the writes the handlers make: a post, a draft, its publish and soft delete;
a comment and its soft delete; a membership joined and left; a vote cast,
flipped and removed; an agreement; a poll vote — and ``counter_drift`` finds
nothing. The front-page and forum listings page by keyset: the second page of
a forum tab over the HTTP route answers 200 with exactly the rows after the
first, every post appears once across the pages in hot order, and a cursor
from one tab replayed on another is refused (400), as is garbage. A vote naming both a
post and a comment is refused by the database; an automod report with no
reporter saves; a front-page post in no forum is listed on the front page; a
bare key encodes to its post's external id (``encode_external_id``, in place
of the private ``_id_manager``). A hidden forum leaves the directory while
its status is active and returns once the status has expired
(``timeline.active_status``, one reading of "active" for queries).

# hyper-test: db_isolated
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta

from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

os.environ["DATABASE_URL"] = isolated_database_url()

from hyperdjango.auth.user import User  # noqa: E402 — after DATABASE_URL
from hyperdjango.counters import counter_drift  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.db.pgzig_connection import IntegrityError  # noqa: E402
from hyperdjango.keyset import CursorRefusal, CursorRefused  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from services.hypernews.app import (  # noqa: E402
    POSTS_PER_PAGE,
    _listed_forums,
    _posts_page,
    app,
)
from services.hypernews.models import (  # noqa: E402
    Comment,
    Forum,
    ForumMember,
    ForumRole,
    Poll,
    PollOption,
    PollVote,
    Post,
    PostState,
    SpamReport,
    Vote,
)
from services.hypernews.voting import AgreementVote  # noqa: E402

PAGED_POSTS = POSTS_PER_PAGE + 7


async def _plan(sql: str, *params: object) -> str:
    db = get_db()
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        rows = await db.query_tuples(f"EXPLAIN {sql}", *params)
    return "\n".join(r[0] for r in rows)


async def test_search(author: int) -> None:
    print("\n── search: one declaration, its index, published posts only ──")
    for model in (Post, Forum):
        compiled = model.objects.search("python").to_sql()
        plan = await _plan(compiled.sql, *compiled.params)
        index = f"idx_{model._meta.table}_search"
        check(f"{model.__name__}.search() uses {index}", index in plan, plan)
    await Post(
        title="Python draft nobody should find",
        slug="draft",
        author_id=author,
        state=PostState.DRAFT,
    ).save()
    found = [
        p.title
        for p in await Post.objects.filter(state=PostState.PUBLISHED.value)
        .search("python")
        .all()
    ]
    check(
        "a published post is found and a draft is not",
        any("Free-Threading" in t for t in found)
        and not any("draft" in t for t in found),
        found,
    )
    forums = [f.name for f in await Forum.objects.search("python").all()]
    check("a forum is found by its name", "python" in forums, forums)


async def _counts(forum_id: int) -> tuple[int, int]:
    forum = await Forum.objects.filter(id=forum_id).first()
    return forum.post_count, forum.subscriber_count


async def test_counters(alice: int, bob: int) -> None:
    print("\n── counters follow every write ──")
    forum = await Forum.objects.filter(name="general").first()
    posts0, subs0 = await _counts(forum.id)

    post = Post(title="Counted", slug="counted", author_id=alice, forum_id=forum.id)
    await post.save()
    draft = Post(
        title="Draft",
        slug="draft",
        author_id=alice,
        forum_id=forum.id,
        state=PostState.DRAFT,
    )
    await draft.save()
    check(
        "a post counts, a draft does not",
        await _counts(forum.id) == (posts0 + 1, subs0),
    )
    await Post.objects.filter(id=draft.id).update(state=PostState.PUBLISHED.value)
    check("publishing counts it", (await _counts(forum.id))[0] == posts0 + 2)
    await Post.objects.filter(id=draft.id).delete()
    check("a soft delete uncounts it", (await _counts(forum.id))[0] == posts0 + 1)

    comment = Comment(post_id=post.id, author_id=bob, text="first")
    await comment.save()
    reply = Comment(post_id=post.id, author_id=alice, text="re", parent_id=comment.id)
    await reply.save()
    counted = await Post.objects.filter(id=post.id).first()
    check("comments count", counted.comment_count == 2, counted.comment_count)
    await Comment.objects.filter(id=reply.id).delete()
    counted = await Post.objects.filter(id=post.id).first()
    check("a soft-deleted comment uncounts", counted.comment_count == 1)

    membership = ForumMember(forum_id=forum.id, user_id=bob, role=ForumRole.MODERATOR)
    existing = await ForumMember.objects.filter(forum_id=forum.id, user_id=bob).first()
    if existing is not None:
        await ForumMember.objects.filter(id=existing.id).delete()
        subs0 -= 1
    await membership.save()
    check("a membership counts", (await _counts(forum.id))[1] == subs0 + 1)
    await ForumMember.objects.filter(id=membership.id).delete()
    check("leaving uncounts", (await _counts(forum.id))[1] == subs0)

    vote = Vote(user_id=bob, post_id=post.id, value=1)
    await vote.save()
    tallies = (
        await Post.objects.filter(id=post.id).values("upvotes", "downvotes").first()
    )
    check("an upvote counts", (tallies["upvotes"], tallies["downvotes"]) == (1, 0))
    await Vote.objects.filter(id=vote.id).update(value=-1)
    tallies = (
        await Post.objects.filter(id=post.id).values("upvotes", "downvotes").first()
    )
    check("a flip moves it", (tallies["upvotes"], tallies["downvotes"]) == (0, 1))
    await Vote.objects.filter(id=vote.id).delete()
    tallies = (
        await Post.objects.filter(id=post.id).values("upvotes", "downvotes").first()
    )
    check("a removal uncounts", (tallies["upvotes"], tallies["downvotes"]) == (0, 0))

    await AgreementVote(user_id=alice, comment_id=comment.id, value=1).save()
    agreed = await Comment.objects.filter(id=comment.id).first()
    check("an agreement counts on its comment", agreed.agree_count == 1)

    poll = Poll(post_id=post.id, question="?")
    await poll.save()
    option = PollOption(poll_id=poll.id, text="yes")
    await option.save()
    await PollVote(poll_id=poll.id, option_id=option.id, user_id=bob).save()
    voted = await PollOption.objects.filter(id=option.id).first()
    check("a poll vote counts on its option", voted.vote_count == 1)

    drift = [
        *await counter_drift(Forum),
        *await counter_drift(Post),
        *await counter_drift(Comment),
        *await counter_drift(PollOption),
    ]
    check("no counter has drifted from its rows", drift == [], drift)


async def test_keyset_pages(alice: int) -> None:
    print("\n── listings page by keyset ──")
    forum = await Forum.objects.filter(name="rust").first()
    for i in range(PAGED_POSTS):
        post = Post(
            title=f"paged {i:03d}",
            slug=f"paged-{i}",
            author_id=alice,
            forum_id=forum.id,
        )
        await post.save()
        await Post.objects.filter(id=post.id).update(hot_score=float(i % 5))
    expected = [
        p.id
        for p in await Post.objects.filter(forum_id=forum.id)
        .order_by("-hot_score", "-id")
        .all()
    ]
    first = await _posts_page("hot", "", POSTS_PER_PAGE, forum_id=forum.id)
    second = await _posts_page(
        "hot", first.next_cursor or "", POSTS_PER_PAGE, forum_id=forum.id
    )
    seen = [p.id for p in first.items] + [p.id for p in second.items]
    check(
        "two pages hold every post once, in hot order",
        seen == expected and second.next_cursor is None,
        (seen, expected),
    )
    refusal = None
    try:
        await _posts_page(
            "new", first.next_cursor or "", POSTS_PER_PAGE, forum_id=forum.id
        )
    except CursorRefused as exc:
        refusal = exc.reason
    check(
        "a hot-tab cursor replayed on the new tab is refused (signature), "
        "never that tab's first page",
        refusal is CursorRefusal.SIGNATURE,
        refusal,
    )
    response = TestClient(app).get(f"/f/{forum.name}/?cursor=garbage")
    check(
        "GET /f/<forum>/?cursor=garbage answers 400, never a page",
        response.status == 400,
        response.text()[:300],
    )

    front = Post(title="Front page", slug="front", author_id=alice)
    await front.save()
    listed = await _posts_page("new", "", POSTS_PER_PAGE, visible_forum_ids=frozenset())
    check(
        "a post in no forum is on the front page",
        front.id in [p.id for p in listed.items],
    )

    # The same second page through the route (it answered 500 before).
    response = TestClient(app).get(f"/f/{forum.name}/?cursor={first.next_cursor}")
    body = response.text()
    check("GET /f/<forum>/?cursor= answers 200", response.status == 200, body[:300])
    check(
        "the route lists exactly the posts after the first page",
        all(p.title in body for p in second.items)
        and not any(p.title in body for p in first.items),
        [p.title for p in second.items],
    )


async def test_references(alice: int) -> None:
    print("\n── references are foreign keys ──")
    post = await Post.objects.order_by("id").first()
    comment = await Comment.objects.order_by("id").first()
    refused = False
    try:
        await Vote(user_id=alice, post_id=post.id, comment_id=comment.id).save()
    except IntegrityError:
        refused = True
    check("a vote naming a post and a comment is refused", refused)
    report = SpamReport(reporter_id=None, post_id=post.id, reason="automod")
    await report.save()
    check("an automod report with no reporter saves", report.id is not None)
    check(
        "a bare key encodes to the post's external id",
        Post.encode_external_id(post.id) == post.get_external_id(),
    )
    # A delete of a post or comment checks every foreign key naming it; each
    # referencing column must lead an index, or that check reads the whole
    # referencing table once per deleted row.
    unindexed = await get_db().query_tuples(
        "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.confrelid IN "
        "(to_regclass('hn_posts'), to_regclass('hn_comments')) "
        "AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid "
        "AND i.indkey[0] = c.conkey[1]) ORDER BY 1, 2"
    )
    check(
        "every foreign key to a post or comment leads an index",
        unindexed == [],
        unindexed,
    )


async def test_hidden_forums(admin: int) -> None:
    print("\n── a hidden forum leaves the directory while its status is active ──")
    forum = await Forum.objects.filter(name="startups").first()
    listed = {f.id for f in await _listed_forums().all()}
    check("a public forum is listed", forum.id in listed)
    await forum.set_status("visibility", "hidden", actor_id=admin)
    listed = {f.id for f in await _listed_forums().all()}
    check("hidden, it is not", forum.id not in listed)
    # The same status, rewritten as having run its course an hour ago (the
    # timeline's own verbs only record from now).
    now = datetime.now(UTC)
    await get_db().execute(
        "UPDATE hyper_status_events SET started_at = $1, expires_at = $2 "
        "WHERE entity_type = 'forum' AND entity_id = $3 AND status = 'hidden' "
        "AND ended_at IS NULL",
        now - timedelta(hours=2),
        now - timedelta(hours=1),
        forum.id,
    )
    listed = {f.id for f in await _listed_forums().all()}
    check("a hidden status past its expiry no longer hides it", forum.id in listed)


async def run() -> None:
    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")
    db = get_db()
    await db.connect()
    try:
        users = {u.username: u.id for u in await User.objects.all()}
        await test_search(users["alice"])
        await test_counters(users["alice"], users["bob"])
        await test_keyset_pages(users["alice"])
        await test_references(users["alice"])
        await test_hidden_forums(users["admin"])
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
