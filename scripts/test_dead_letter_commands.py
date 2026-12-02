#!/usr/bin/env python3
# hyper-test: db_isolated
"""The platform's dead letters have operator verbs and a doctor category.

What was wrong: the dead letters outside the job engine had no command line.
A dead-lettered deadline could not be re-armed (and retention deleted the evidence
seven days later), the change feed's dead-lettered records were retried only from
Python, and nothing in ``hyper doctor`` covered the deadline ledger beyond
HyperPager's own ``pager.`` kinds.

What this proves, over a real database:
* ``hyper deadlines dead-letters list|retry`` lists dead-lettered deadlines and
  re-arms them (queued, due now, a fresh attempt budget); a retry naming
  nothing is a usage error (exit 2), ``--dry-run`` changes nothing, an id that
  is not dead-lettered is named and exits 1;
* ``hyper changefeed dead-letters list|retry`` lists the dead-lettered records and
  puts them back in the feed;
* ``deadlines/dead_letters`` WARNs with the count, ``deadlines/lag`` WARNs once the
  oldest due deadline is older than ``DEADLINE_LAG_WARN_SECONDS``;
* the five groups (webhooks too) are named in ``PLATFORM_COMMAND_GROUPS``, so ``hyper
  --help`` lists them and ``hyper <group>`` resolves.

Measured peak RSS: ~150 MB.
"""

import asyncio
import json
from datetime import timedelta

from hyperdjango import (
    changefeed,
    deadletter_commands,  # noqa: F401 -- registers the verbs
)
from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.commands import PLATFORM_COMMAND_GROUPS
from hyperdjango.database import Database, set_db
from hyperdjango.deadlines import (
    Deadline,
    DeadlineKind,
    DeadlineState,
    Due,
    register_deadline_kind,
    run_due,
    schedule,
)
from hyperdjango.doctor._checks_deadlines import check_dead_letters, check_lag
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import (
    check,
    finish,
    invoke_command,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock

DB_URL = isolated_database_url()


async def _always_fails(due: Due, db: Database) -> None:
    raise RuntimeError("the handler is broken on purpose")


FAILING = DeadlineKind("b6.failing", _always_fails, max_attempts=1)


def _cli(*args: str) -> tuple[int, str]:
    run = invoke_command([*args[:2], "--database", DB_URL, *args[2:]])
    return run.exit_code, run.output


async def _state(db: Database, deadline_id: int) -> DeadlineState:
    row = await Deadline.objects.using(db).filter(id=deadline_id).first()
    assert row is not None
    return row.state


async def test_deadlines(db: Database) -> None:
    print("\n── deadlines: dead letters and doctor ──")
    register_deadline_kind(FAILING, replace=True)
    past = utc_now() - timedelta(minutes=5)
    for n in range(2):
        await schedule("b6.failing", EntityRef("thing", n + 1), past, db=db)
    await run_due(db=db)
    failed = [
        d.id for d in await Deadline.objects.using(db).filter(kind="b6.failing").all()
    ]
    ctx = DoctorContext(database_url=DB_URL)
    verdict = (await asyncio.to_thread(check_dead_letters, ctx))[0]
    check(
        "deadlines/dead_letters WARNs with the count of dead-lettered deadlines",
        verdict.status is CheckStatus.WARN and verdict.metric_value == "2",
        f"{verdict.status} {verdict.message}",
    )
    code, out = await asyncio.to_thread(
        _cli, "deadlines", "dead-letters", "list", "--json"
    )
    check(
        "dead-letters list names the dead-lettered deadlines",
        code == 0 and sorted(r["id"] for r in json.loads(out)) == sorted(failed),
        out,
    )
    code, out = await asyncio.to_thread(_cli, "deadlines", "dead-letters", "retry")
    check("a retry naming nothing is a usage error", code == 2 and "--all" in out, out)
    code, out = await asyncio.to_thread(
        _cli, "deadlines", "dead-letters", "retry", "--all", "--dry-run", "--json"
    )
    check(
        "--dry-run names them and changes nothing",
        code == 0
        and json.loads(out)["taken"] == sorted(failed)
        and {await _state(db, i) for i in failed} == {DeadlineState.DEAD_LETTERED},
        out,
    )
    code, out = await asyncio.to_thread(
        _cli, "deadlines", "dead-letters", "retry", str(failed[0]), "999999999"
    )
    row = await Deadline.objects.using(db).filter(id=failed[0]).first()
    check(
        "a retry re-arms the deadline (queued, attempts 0) and names an id it did "
        "not take, exit 1",
        code == 1
        and row is not None
        and row.state is DeadlineState.QUEUED
        and row.attempts == 0
        and "no deadline 999999999 (not retried)" in out,
        f"{code} {out} {row}",
    )
    # A deadline due ten minutes ago that no sweeper has fired.
    await schedule(
        "b6.failing", EntityRef("thing", 99), utc_now() - timedelta(minutes=10), db=db
    )
    with override_setting("DEADLINE_LAG_WARN_SECONDS", 1.0):
        lag = (await asyncio.to_thread(check_lag, ctx))[0]
    check(
        "deadlines/lag WARNs on a due deadline older than the threshold",
        lag.status is CheckStatus.WARN and "late" in lag.message,
        f"{lag.status} {lag.message}",
    )
    with override_setting("DEADLINE_LAG_WARN_SECONDS", 86400.0):
        calm = (await asyncio.to_thread(check_lag, ctx))[0]
    check(
        "deadlines/lag passes under the threshold",
        calm.status is CheckStatus.PASS,
        calm.message,
    )
    # A due_at is written on the platform clock and run_due fires by it; the
    # doctor judges "due" on the same clock, not the database's now(). Two
    # hours on, a deadline due in one hour is due to both.
    waiting = int(calm.message.split()[0])
    await schedule(
        "b6.failing", EntityRef("thing", 100), utc_now() + timedelta(hours=1), db=db
    )
    with (
        override_setting("DEADLINE_LAG_WARN_SECONDS", 86400.0),
        shifted_wall_clock() as clock,
    ):
        clock.advance(timedelta(hours=2))
        moved = (await asyncio.to_thread(check_lag, ctx))[0]
    check(
        "deadlines/lag judges due on the platform clock run_due fires by",
        moved.message.startswith(f"{waiting + 1} due deadline(s)"),
        f"{waiting} before; {moved.message}",
    )


async def test_changefeed(db: Database) -> None:
    print("\n── change feed: dead-lettered records ──")
    now = utc_now()
    rows = await changefeed._writes.using(db).bulk_create(
        [
            changefeed.ChangeRecord(
                subject=f"b6/{n}",
                kind="b6.changed",
                metadata={},
                dedupe_key=f"b6-{n}",
                state=changefeed.ChangeState.DEAD_LETTERED,
                next_attempt_at=now,
                last_error="refused by the hub",
            )
            for n in range(2)
        ]
    )
    ids = sorted(r.id for r in rows)
    code, out = await asyncio.to_thread(
        _cli, "changefeed", "dead-letters", "list", "--json"
    )
    check(
        "changefeed dead-letters list names the dead-lettered records",
        code == 0 and sorted(r["id"] for r in json.loads(out)) == ids,
        out,
    )
    code, out = await asyncio.to_thread(
        _cli, "changefeed", "dead-letters", "retry", str(ids[0]), "--json"
    )
    states = {
        r.id: r.state
        for r in await changefeed.ChangeRecord.objects.using(db)
        .filter(id__in=ids)
        .all()
    }
    check(
        "changefeed dead-letters retry puts the named record back in the feed",
        code == 0
        and json.loads(out)["taken"] == [ids[0]]
        and states[ids[0]] is changefeed.ChangeState.QUEUED
        and states[ids[1]] is changefeed.ChangeState.DEAD_LETTERED,
        f"{out} {states}",
    )


def test_groups_are_platform_groups() -> None:
    check(
        "messaging, outcalls, changefeed, deadlines and webhooks are platform "
        "command groups (one dead-letters list|retry shape)",
        {"messaging", "outcalls", "changefeed", "deadlines", "webhooks"}
        <= set(PLATFORM_COMMAND_GROUPS),
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    for model in (Deadline, changefeed.ChangeRecord):
        await create_table_for_model(model, db=db, drop=True)
    try:
        await test_deadlines(db)
        await test_changefeed(db)
    finally:
        await db.disconnect()


def main() -> bool:
    test_groups_are_platform_groups()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
