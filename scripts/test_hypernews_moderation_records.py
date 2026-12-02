"""HyperNews moderation writes land the records they describe.

What was wrong. Three moderation paths wrote rows the schema refuses, so the
work before them committed and the record of it did not:

- Auto-hide (three flag tags on a post or comment) hid the content and then
  saved a ``ModAction`` with ``moderator_id=0``. The column is a foreign key to
  the accounts table and there is no account 0, so the insert failed: the
  content was hidden, its votes and tags deleted, and the audit line missing,
  with the request that added the third flag answered 500. The forum's post
  count was never decremented either.
- The admin's "Delete spam posts" action marked each report ``"deleted"``, a
  value ``ReportState`` does not have; the validated update refused it after
  the post was already soft-deleted, so the action failed half-way and the
  report stayed pending.
- The three audit views read keys the handlers did not produce
  (``created_at``/``actor_name``/``target_display`` against ``time_ago``/
  ``moderator``/``target_user``), so every row rendered with no time and no
  actor (covered end to end in ``test_e2e_hypernews_forums``).

Posts and comments are soft-deleted through the platform's
``SoftDeleteMixin`` rather than a hand-kept ``is_deleted`` flag every query had
to remember to filter: a hidden row is absent from every ordinary query and
kept, with ``deleted_at``, behind ``with_deleted()``.

What this proves. On a seeded database: the third flag hides the post, drops
its forum's post count by one, removes its tags, and records an ``auto_hide``
action with no moderator in that forum, which the audit rows show as
``automod``; a comment hidden the same way records its post's forum; the spam
action soft-deletes the reported post, decrements the forum count and leaves
the report ``actioned``; "mark reviewed" leaves it ``reviewed``.

# hyper-test: db_isolated
"""

import asyncio
import os

from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

os.environ["DATABASE_URL"] = isolated_database_url()

from hyperdjango.auth.user import User  # noqa: E402 — after DATABASE_URL
from hyperdjango.database import get_db  # noqa: E402
from services.hypernews.app import (  # noqa: E402
    _audit_rows,
    delete_spam_posts,
    mark_spam_reviewed,
)
from services.hypernews.models import (  # noqa: E402
    Comment,
    Forum,
    Post,
    ReportState,
    SpamReport,
)
from services.hypernews.voting import (  # noqa: E402
    FLAG_TAGS,
    ContentTag,
    ModAction,
    check_auto_hide,
)


async def _flag_three_times(
    accounts: list[int], post_id: int | None, comment_id: int | None
) -> None:
    tag = min(FLAG_TAGS)
    for account_id in accounts:
        await ContentTag(
            user_id=account_id, post_id=post_id, comment_id=comment_id, tag=tag
        ).save()


async def test_auto_hide_post(accounts: list[int]) -> None:
    print("\n── auto-hide of a post ──")
    post = await Post.objects.order_by("id").first()
    forum = await Forum.objects.filter(id=post.forum_id).first()
    await _flag_three_times(accounts, post.id, None)
    await check_auto_hide(post_id=post.id)

    check(
        "the post is gone from every ordinary query",
        await Post.objects.filter(id=post.id).first() is None,
    )
    after = await Post.objects.with_deleted().filter(id=post.id).first()
    check(
        "and kept, soft-deleted, with the time it was hidden",
        after is not None and after.is_deleted is True and after.deleted_at is not None,
    )
    counted = await Forum.objects.filter(id=forum.id).first()
    check(
        "its forum's post count dropped by one",
        counted.post_count == forum.post_count - 1,
        (forum.post_count, counted.post_count),
    )
    check(
        "its tags are gone",
        await ContentTag.objects.filter(post_id=post.id).count() == 0,
    )
    action = await ModAction.objects.filter(post_id=post.id, action="auto_hide").first()
    check("an auto_hide action is recorded", action is not None)
    check("it names no moderator", action.moderator_id is None, action.moderator_id)
    check("it is in the post's forum", action.forum_id == forum.id, action.forum_id)
    rows = await _audit_rows([action])
    check(
        "the audit row reads it as automod in that forum",
        rows[0]["moderator"] == "automod" and rows[0]["forum_name"] == forum.name,
        rows[0],
    )


async def test_auto_hide_comment(accounts: list[int]) -> None:
    print("\n── auto-hide of a comment ──")
    comment = await Comment.objects.order_by("id").first()
    post = await Post.objects.with_deleted().filter(id=comment.post_id).first()
    await _flag_three_times(accounts, None, comment.id)
    await check_auto_hide(comment_id=comment.id)

    after = await Comment.objects.with_deleted().filter(id=comment.id).first()
    check(
        "the comment is soft-deleted",
        await Comment.objects.filter(id=comment.id).first() is None
        and after is not None
        and after.is_deleted is True,
    )
    action = await ModAction.objects.filter(
        comment_id=comment.id, action="auto_hide"
    ).first()
    check("an auto_hide action is recorded", action is not None)
    check("it names no moderator", action.moderator_id is None, action.moderator_id)
    check("it is in the post's forum", action.forum_id == post.forum_id)


async def test_spam_actions(reporter: int) -> None:
    print("\n── admin spam-report actions ──")
    post = await Post.objects.order_by("-id").first()
    forum = await Forum.objects.filter(id=post.forum_id).first()
    report = SpamReport(reporter_id=reporter, post_id=post.id, reason="spam")
    await report.save()
    message = await delete_spam_posts(None, None, [str(report.id)])
    check("the action reports its work", message.startswith("Deleted 1"), message)
    check(
        "the reported post is hidden",
        await Post.objects.filter(id=post.id).first() is None
        and (await Post.objects.with_deleted().filter(id=post.id).first()).is_deleted,
    )
    counted = await Forum.objects.filter(id=forum.id).first()
    check(
        "its forum's post count dropped by one",
        counted.post_count == forum.post_count - 1,
        (forum.post_count, counted.post_count),
    )
    stored = await SpamReport.objects.filter(id=report.id).first()
    check(
        "the report is actioned",
        stored.state == ReportState.ACTIONED,
        stored.state,
    )

    second = SpamReport(reporter_id=reporter, comment_id=1, reason="spam")
    await second.save()
    await mark_spam_reviewed(None, None, [str(second.id)])
    stored = await SpamReport.objects.filter(id=second.id).first()
    check(
        "mark reviewed leaves it reviewed",
        stored.state == ReportState.REVIEWED,
        stored.state,
    )


async def run() -> None:
    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")
    db = get_db()
    await db.connect()
    try:
        accounts = [u.id for u in await User.objects.order_by("id").all()]
        check("the seed made three accounts", len(accounts) == 3, accounts)
        await test_auto_hide_post(accounts)
        await test_auto_hide_comment(accounts)
        await test_spam_actions(accounts[1])
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
