#!/usr/bin/env python3
# hyper-test: db_isolated
"""The on-call lookup: answered from a held definition, never a stale one
(plan row A5).

What this proves about ``services.hyperpager.lookup.on_call``, against the
tables ``hyper setup`` creates and the seed's published schedule:

* the first lookup reads the definition; the next ones on the same thread at
  any instant of its held horizon answer from it — the same answer the pure
  resolver gives the definition read fresh;
* a write raises the schedule's version, and the next lookup reads again and
  answers the new definition. Nothing in the writer tells the lookup: the
  version read IS the invalidation, which is why a write committed by another
  process is seen the same way (the two-replica e2e proves it over the wire);
* an instant outside the held horizon reads again;
* another organization's schedule is the 404 a missing one is, and its held
  definition is never answered from;
* inside a caller's transaction the lookup reads that transaction's snapshot
  (no second isolation level is asked for);
* refusals: a naive instant, an id past the column (400);
* a thread holds at most HELD_PER_THREAD schedules; past it the oldest held
  gives way (FIFO), the rest stay.

Peak RSS: 390 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager import schedules
from services.hyperpager.app import app, orgs
from services.hyperpager.lookup import (
    HELD_PER_THREAD,
    Held,
    held_count,
    held_for,
    hold,
    on_call,
)
from services.hyperpager.models import Schedule
from services.hyperpager.oncall import (
    CoverKind,
    ScheduleDefinition,
    load_definition,
    resolve,
)
from services.hyperpager.schedules import ScheduleNotFound, ScheduleRefused

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()


async def _primary(acme: Organization) -> Schedule | None:
    with org_context(acme.id):
        return await Schedule.objects.filter(name="Operations primary").first()


async def test_held(acme: Organization, db: Database) -> None:
    print("\n── Held after the first read; the same answer as a fresh read ──")
    schedule = await _primary(acme)
    if not check("the seeded schedule exists", schedule is not None):
        return
    now = utc_now()
    later = now + timedelta(hours=3)
    with org_context(acme.id):
        first = await on_call(schedule.id, now, db=db)
        again = await on_call(schedule.id, now, db=db)
        then = await on_call(schedule.id, later, db=db)
        fresh = await load_definition(schedule.id, now, now + timedelta(days=1), db=db)
    check("the first lookup reads the definition", first.loaded, repr(first))
    check(
        "…the next one at the same instant answers from the held one",
        not again.loaded and again.on_call == first.on_call,
        repr(again),
    )
    check(
        "…and so does one three hours on, inside the held horizon",
        not then.loaded,
        repr(then),
    )
    check(
        "the held answers are the pure resolver's over a fresh read",
        first.on_call == resolve(fresh, now) and then.on_call == resolve(fresh, later),
        f"{first.on_call} / {then.on_call}",
    )
    check(
        "the answer carries the schedule's version",
        first.version == schedule.version,
        f"{first.version} vs {schedule.version}",
    )
    far = now + timedelta(days=5)
    with org_context(acme.id):
        away = await on_call(schedule.id, far, db=db)
    check("an instant outside the held horizon reads again", away.loaded)


async def test_a_write_is_seen(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── A write raises the version; the next lookup reads it ──")
    schedule = await _primary(acme)
    if schedule is None:
        return
    soon = utc_now() + timedelta(minutes=30)
    with org_context(acme.id):
        before = await on_call(schedule.id, soon, db=db)
        held = await on_call(schedule.id, soon, db=db)
        covering = next(
            u
            for u in ("maya", "tom", "ines")
            if before.on_call is None or users[u].id != before.on_call.user_id
        )
        await schedules.add_override(
            schedule.id,
            users[covering].id,
            valid_from=soon - timedelta(minutes=5),
            valid_until=soon + timedelta(minutes=5),
            orgs=orgs,
            by=users["maya"].id,
            db=db,
        )
        after = await on_call(schedule.id, soon, db=db)
    check("before the write the lookup was answering from held", not held.loaded)
    check(
        "after it, the lookup read again at a higher version",
        after.loaded and after.version > held.version,
        f"{held.version} → {after.version} loaded={after.loaded}",
    )
    check(
        "…and answers the override",
        after.on_call is not None
        and after.on_call.kind is CoverKind.OVERRIDE
        and after.on_call.user_id == users[covering].id,
        repr(after.on_call),
    )


async def test_tenancy(acme: Organization, globex: Organization, db: Database) -> None:
    print("\n── Another organization's schedule is not found, held or not ──")
    schedule = await _primary(acme)
    if schedule is None:
        return
    now = utc_now()
    with org_context(acme.id):
        await on_call(schedule.id, now, db=db)
    missing = ""
    with org_context(globex.id):
        try:
            await on_call(schedule.id, now, db=db)
        except ScheduleNotFound as exc:
            missing = str(exc)
    check(
        "from another organization the held schedule is the 404",
        missing != "",
        missing,
    )


async def test_in_a_transaction(acme: Organization, db: Database) -> None:
    print("\n── Inside a caller's transaction, its snapshot is the read ──")
    schedule = await _primary(acme)
    if schedule is None:
        return
    far = utc_now() + timedelta(days=9)
    with org_context(acme.id):
        async with db.transaction():
            inside = await on_call(schedule.id, far, db=db)
    check("a lookup inside a transaction reads and answers", inside.loaded)


async def test_refusals(acme: Organization, db: Database) -> None:
    print("\n── Refusals ──")
    schedule = await _primary(acme)
    if schedule is None:
        return
    for what, schedule_id, at in (
        ("a naive instant", schedule.id, datetime(2026, 11, 2, 9)),
        ("an id past the column", 10**12, None),
    ):
        refused = ""
        with org_context(acme.id):
            try:
                await on_call(schedule_id, at, db=db)
            except ScheduleRefused as exc:
                refused = str(exc)
        check(f"refused: {what}", refused != "", refused)


def test_bound() -> None:
    print("\n── A thread holds a bounded number of schedules ──")
    lo = datetime(2026, 11, 2, tzinfo=UTC)
    empty = ScheduleDefinition(rotations=())
    for n in range(HELD_PER_THREAD + 5):
        hold(("bound-test", n), Held(1, 1, lo, lo + timedelta(days=2), empty))
    check(
        "past HELD_PER_THREAD the table holds exactly its bound",
        held_count() == HELD_PER_THREAD,
        str(held_count()),
    )
    check(
        "…the latest held is still answered",
        held_for(("bound-test", HELD_PER_THREAD + 4), 1, 1, lo) is not None,
    )
    check(
        "…and only the oldest gave way: one stored a bound ago is still held",
        held_for(("bound-test", 5), 1, 1, lo) is not None
        and held_for(("bound-test", 4), 1, 1, lo) is None,
    )


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        if not check("the seed made Acme", acme is not None):
            return
        users = {
            u.username: u
            for u in await User.objects.filter(
                username__in=["maya", "tom", "ines"]
            ).all()
        }
        globex = await orgs.create_org(users["tom"], "globex-lookup", "Globex")
        await test_held(acme, db)
        await test_a_write_is_seen(acme, users, db)
        await test_tenancy(acme, globex, db)
        await test_in_a_transaction(acme, db)
        await test_refusals(acme, db)
    test_bound()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
