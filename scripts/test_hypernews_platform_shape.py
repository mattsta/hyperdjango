"""HyperNews runs on the platform's error path and the platform's scheduler.

What was wrong. The app registered ``@app.exception_handler(Exception)``
returning a bare 500: it ran before the platform's own resolution, so an
unhandled error was never logged and the debug page never shown, and every
500 in the service left no trace. Its ranking refresh, ring scan, counter
reconciliation, graph analytics and retention sweep ran on a daemon
``threading.Thread`` with its own ``asyncio`` event loop and a hand-counted
``cycle % 10`` / ``cycle % 1440`` schedule — in every server process, so N
processes ran every job N times.

The member record, and moderation, are on the platform's user page: the
``Member`` inline is capped at one row by its key (the account's id, so
``max_num`` is not stated), the timeline's warn/ban/mute actions are
``user_actions`` there, and no separate member list is registered. Karma is
a column-scoped write authority owned by ``Member.adjust_karma``: a set-based
update and a ``save()`` of a changed karma are refused naming the verb, the
verb moves it, and a save of the other columns still lands.

What this proves. No handler is registered for ``Exception``/``BaseException``
(the platform's mapper answers and logs); the site's jobs are schedules
declared on its maintenance job queue, rows in ``jorb_schedule`` that every
process shares (``is_process_shared``; once per tick across schedulers is the
engine's, held by the job engine's
``pyjobby_tests/test_interval_schedules.py``); firing the reconciliation schedule
runs a job that puts a drifted forum counter back to the live row count.
Vote-event expiry is the model's ``Meta.retention`` (180 days), and firing
the platform's one retention schedule on that queue removes an aged vote
event and keeps a fresh one.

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

from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402 — after DATABASE_URL
from hyperdjango.retention import SWEEP_JOB_NAME, retained_models  # noqa: E402
from hyperdjango.write_authority import WriteAuthorityError  # noqa: E402
from services.hypernews.app import _maintenance, admin, app  # noqa: E402
from services.hypernews.models import Forum, Member, Post  # noqa: E402
from services.hypernews.schedule import JOBS  # noqa: E402
from services.hypernews.voting import TargetType, VoteEvent  # noqa: E402

RECONCILE = "hypernews.reconcile_forum_counts"


async def _refused(awaitable) -> str:
    """The WriteAuthorityError message a write raised, or '' when it wrote."""
    try:
        await awaitable
    except WriteAuthorityError as exc:
        return str(exc)
    return ""


async def karma_has_one_writer() -> None:
    """``Member.karma`` is owned by ``Member.adjust_karma``: a set-based
    update and a save() of a changed karma are refused naming it and write
    nothing; the verb moves it; a save of the other columns still lands."""
    member = await Member.objects.order_by("id").first()
    start = member.karma
    message = await _refused(
        Member.objects.filter(id=member.id).update(karma=start + 500)
    )
    check(
        "a set-based update of karma is refused, naming adjust_karma",
        "Member.adjust_karma" in message,
        message,
    )
    member.karma = start + 500
    message = await _refused(member.save())
    check(
        "save() of a changed karma is refused, naming adjust_karma",
        "karma" in message and "Member.adjust_karma" in message,
        message,
    )
    stored = await Member.objects.filter(id=member.id).first()
    check("the refused writes left karma as it was", stored.karma == start)
    await Member.adjust_karma(member.id, 7)
    stored = await Member.objects.filter(id=member.id).first()
    check("adjust_karma moves it", stored.karma == start + 7, stored.karma)
    stored.bio = "moved by adjust_karma"
    message = await _refused(stored.save())
    check(
        "a save of the other columns lands",
        message == ""
        and (await Member.objects.filter(id=member.id).first()).bio
        == "moved by adjust_karma",
        message,
    )


async def run() -> None:
    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")
    db = get_db()
    await db.connect()
    # The queue's rows are on the app's database, which the server connects
    # at boot; here the test does, writes the declarations and starts the
    # workers as the app's startup would.
    await app.db.connect()
    await _maintenance.sync_schedules()
    _maintenance.start()
    try:
        forum = await Forum.objects.filter(name="general").first()
        live = await Post.objects.filter(forum_id=forum.id).count()
        await Forum.objects.filter(id=forum.id).update(post_count=live + 40)

        job_id = await _maintenance.fire_schedule(RECONCILE)
        outcome = await _maintenance.client.wait_for_result(job_id, timeout=60)
        check(
            "the reconciliation run completes, naming what it fixed",
            outcome["posts_fixed"] >= 1,
            outcome,
        )
        fixed = await Forum.objects.filter(id=forum.id).first()
        check(
            "the drifted counter is back to the live count",
            fixed.post_count == live,
            (fixed.post_count, live),
        )

        voter, author = await User.objects.order_by("id").limit(2).all()
        ages = {"aged": 200, "fresh": 10}
        planted: dict[str, int] = {}
        for label, days in ages.items():
            event = VoteEvent(
                voter_id=voter.id,
                target_type=TargetType.POST,
                target_id=1,
                target_author_id=author.id,
                value=1,
                voter_karma_at_time=0,
                created_at=datetime.now(UTC) - timedelta(days=days),
            )
            await event.save()
            planted[label] = event.id
        job_id = await _maintenance.fire_schedule(SWEEP_JOB_NAME)
        outcome = await _maintenance.client.wait_for_result(job_id, timeout=60)
        check(
            "the retention run completes, naming what it removed",
            outcome.get("hn_vote_events", 0) >= 1,
            outcome,
        )
        kept = {
            label: await VoteEvent.objects.filter(id=pk).count()
            for label, pk in planted.items()
        }
        check(
            "the retention job removes the aged vote event and keeps the fresh one",
            kept == {"aged": 0, "fresh": 1},
            kept,
        )

        await karma_has_one_writer()
    finally:
        await asyncio.to_thread(_maintenance.stop, 15)
        await app.db.disconnect()
        await db.disconnect()


def main() -> bool:
    handlers = app._exception_handlers  # the registry the app dispatches from
    check(
        "no catch-all exception handler is registered",
        Exception not in handlers and BaseException not in handlers,
        list(handlers),
    )
    check(
        "every job is a schedule declared on the maintenance queue",
        {d.name for d in _maintenance.declared}
        == {job.name for job in JOBS} | {SWEEP_JOB_NAME},
        _maintenance.declared,
    )
    check(
        "vote events expire by declaration, after 180 days",
        retained_models().get("hn_vote_events") is not None
        and [rule.keep for rule in retained_models()["hn_vote_events"]]
        == [timedelta(days=180)],
        sorted(retained_models()),
    )
    check(
        "its schedules and jobs are rows every process shares",
        _maintenance.is_process_shared,
    )
    user_page = admin._models["users"]  # the platform user page's registration
    member_inlines = [i for i in user_page.inlines if i.model_class is Member]
    check(
        "the member record is an inline on the platform user page, one row",
        len(member_inlines) == 1
        and member_inlines[0].max_num == 1
        and "karma" not in (member_inlines[0].fields or []),
        member_inlines,
    )
    action_names = {a.name for a in user_page.actions}
    check(
        "moderation (warn/ban/mute/clear) runs on the platform user page",
        {"set_warned", "set_banned", "set_muted", "clear_moderation"} <= action_names,
        sorted(action_names),
    )
    check(
        "no separate member list: the user page is where a person is managed",
        not any(c.model_class is Member for c in admin._models.values()),
        sorted(admin._models),
    )
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
