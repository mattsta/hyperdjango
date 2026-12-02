#!/usr/bin/env python3
# hyper-test: db_isolated
"""HyperPager's schedule tables and their one writer (plan row A2).

What this proves, against the tables ``hyper setup`` creates from the models:

* the seed's schedule is written through the writer: two layers in force at
  positions 0 and 1 with their rotation, handoffs and restrictions, one
  override, and a version raised once per write;
* the seeded rows read back through ``oncall.load_definition`` resolve as the
  seed describes: next Wednesday noon is the business-hours layer (maya),
  next Saturday noon the weekly rotation's third turn (ines, by layer), and
  inside the override ines (by override);
* a PUBLISHED schedule is never left with a gap (I1 at the writer): a layer
  replacement whose rotation starts in the future and ending the only
  unrestricted layer are refused with the first gap (409) and write nothing;
  publishing a schedule that has a gap is refused naming it, a draft accepts
  the same write; and writers of one schedule are serialised — a second
  writer waits on the first's lock;
* a layer is VERSIONED: putting a layer at a position ends the definition in
  force there at that instant and starts the new one from it, so an instant
  before the edit still resolves to the old definition; the database refuses
  a second definition overlapping the first at the same position;
* every definition the resolver could not honour is refused before anything
  is written — unknown zone, handoff minutes out of the day or repeated, a
  start index past the day's handoffs, an empty rotation, a datetime where a
  date belongs, a bool where a number belongs, restriction spans that leave
  the week, are empty, or overlap — and a layer with no restrictions is
  accepted (it applies at every instant);
* only ACTIVE members of the organization are named: a stranger and a
  suspended member are refused, and nothing is written;
* overrides are UTC instants: a naive datetime and an end before the start
  are refused; two overrides of one schedule never share an instant (the
  ledger's constraint, 409); an override never rewrites the past — one
  wholly before the writer's instant is refused, one under way is written
  from it and every earlier instant resolves as before, and an applied
  roster writes only the shifts still to come;
* shifts are handed off through overrides (row A6): "take my shift" puts
  the taker on call for the shift and the giver after it; a shift its user
  is not on call for, one to its own user, to a stranger, or already over is
  refused; a hand-off inside the giver's own override splits it; a cancelled
  override not begun is closed at its start, one in force ends at the cancel,
  one already over is refused; a swap trades two people's turns, and a
  refused swap writes neither; the published schedule's coverage keeps no
  gap (I1);
* another organization cannot reach the schedule (404 from inside its own
  context), and the generic writers are refused on these tables;
* the platform's own organization purge deletes every HyperPager row of the
  purged organization (its runbook actions and calls included), in its
  transaction, and none of another's.

Peak RSS: 389 MB measured (the service app imported, set up and seeded).
"""

import asyncio
import threading
from datetime import UTC, date, datetime, time, timedelta

from hyperdjango import deadlines
from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.civil import zone_clock
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.intervals import IntervalConflictError
from hyperdjango.orgs import Organization, SystemActor, org_context
from hyperdjango.orgs.roles import PERM_ORG_OPERATE
from hyperdjango.outcalls import OutboundCall, place_call
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.tenancy import TenantKind
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.pgactivity import BackendMatch, wait_for_backends
from hyperdjango.threadstart import platform_thread
from hyperdjango.webhooks import WebhookEndpoint, create_endpoint
from hyperdjango.write_authority import WriteAuthorityError
from services.hyperpager import heartbeats, paging, runbooks, schedules
from services.hyperpager.app import app, orgs
from services.hyperpager.hooks import org_owner
from services.hyperpager.models import (
    LayerHandoff,
    LayerMember,
    LayerRestriction,
    Override,
    PagerService,
    QuietHours,
    RunbookAction,
    Schedule,
    ScheduleLayer,
    Team,
    TeamMember,
)
from services.hyperpager.oncall import (
    CoverKind,
    OnCall,
    coverage,
    load_definition,
    materialize,
    resolve,
)
from services.hyperpager.rostering.schedule import Shift as RosterShift
from services.hyperpager.rostering.schedule import apply_shifts
from services.hyperpager.schedules import (
    CoverageGap,
    LayerSpec,
    OverrideNotFound,
    ScheduleNotFound,
    ScheduleRefused,
    checked_layer,
)
from services.hyperpager.seed import BUSINESS_HOURS, HANDOFF, ZONE

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

HYPERPAGER_TABLES = (
    Team,
    TeamMember,
    PagerService,
    Schedule,
    ScheduleLayer,
    LayerMember,
    LayerHandoff,
    LayerRestriction,
    Override,
    RunbookAction,
)


def spec(**overrides: object) -> LayerSpec:
    """A valid layer definition with one field replaced."""
    base = {
        "zone": ZONE,
        "start_date": date(2027, 1, 4),
        "handoff_minutes": (HANDOFF,),
        "member_user_ids": (1,),
    }
    base.update(overrides)
    return LayerSpec(**base)


def refused_by(reason: str, **overrides: object) -> None:
    """``checked_layer`` refuses the definition with ``overrides`` applied."""
    message = ""
    try:
        checked_layer(spec(**overrides))
    except ScheduleRefused as exc:
        message = str(exc)
    check(f"refused: {reason}", message != "", f"accepted {overrides}")


async def counts() -> dict[str, int]:
    """Rows per HyperPager table across every organization."""
    return {
        model._meta.table: await model.objects.unscoped().count()
        for model in HYPERPAGER_TABLES
    }


async def seeded_schedule(acme: Organization) -> Schedule | None:
    with org_context(acme.id):
        return await Schedule.objects.filter(name="Operations primary").first()


async def test_seed(acme: Organization, users: dict[str, User]) -> None:
    print("\n── The seed writes through the writer ──")
    schedule = await seeded_schedule(acme)
    if not check("the seed made the primary schedule", schedule is not None):
        return
    with org_context(acme.id):
        layers = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id).current().all()
        )
        by_position = {layer.position: layer for layer in layers}
        check("layers 0 and 1 are in force", sorted(by_position) == [0, 1])
        rotation = (
            await LayerMember.objects.filter(layer_id=by_position[0].id)
            .order_by("position")
            .all()
        )
        check(
            "the weekly rotation is maya, tom, ines in that order",
            [m.user_id for m in rotation]
            == [users["maya"].id, users["tom"].id, users["ines"].id],
        )
        check(
            "…a seven-boundary turn with a Monday 09:00 handoff",
            by_position[0].boundaries_per_turn == 7
            and [
                h.minute_of_day
                for h in await LayerHandoff.objects.filter(
                    layer_id=by_position[0].id
                ).all()
            ]
            == [HANDOFF],
        )
        spans = sorted(
            (r.start_minute, r.end_minute)
            for r in await LayerRestriction.objects.filter(
                layer_id=by_position[1].id
            ).all()
        )
        check(
            "the business-hours layer is restricted to weekdays 9–5",
            spans == sorted(BUSINESS_HOURS),
        )
        check(
            "one override",
            await Override.objects.filter(schedule_id=schedule.id).count() == 1,
        )
        check(
            "the version was raised once for each of the four writes",
            schedule.version == 5,
            str(schedule.version),
        )


async def test_resolution(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── The seeded rows resolve through the pure core ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    clock = zone_clock(ZONE)
    with org_context(acme.id):
        weekly = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id, position=0)
            .current()
            .first()
        )
        monday = weekly.start_date
        wednesday = clock.at_or_after(
            datetime.combine(monday + timedelta(days=16), time(12))
        )
        saturday = clock.at_or_after(
            datetime.combine(monday + timedelta(days=19), time(12))
        )
        override = await Override.objects.filter(schedule_id=schedule.id).first()
        middle = override.valid_from + (override.valid_until - override.valid_from) / 2
        lo = min(middle, wednesday) - timedelta(hours=1)
        definition = await load_definition(
            schedule.id, lo, saturday + timedelta(hours=1), db=db
        )
    check(
        "next Wednesday at noon is the business-hours layer: maya",
        resolve(definition, wednesday) == OnCall(users["maya"].id, CoverKind.LAYER, 1),
        repr(resolve(definition, wednesday)),
    )
    check(
        "next Saturday at noon is the weekly rotation's third turn: ines, by layer",
        resolve(definition, saturday) == OnCall(users["ines"].id, CoverKind.LAYER, 0),
        repr(resolve(definition, saturday)),
    )
    check(
        "inside the override, ines",
        resolve(definition, middle) == OnCall(users["ines"].id, CoverKind.OVERRIDE, -1),
        repr(resolve(definition, middle)),
    )


async def test_versioning(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── A layer is versioned, never rewritten ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    edit_at = utc_now() + timedelta(days=3)
    with org_context(acme.id):
        old = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id, position=0)
            .current()
            .first()
        )
        new = await schedules.put_layer(
            schedule.id,
            0,
            spec(
                member_user_ids=(users["tom"].id, users["ines"].id),
                boundaries_per_turn=7,
                start_date=old.start_date,
            ),
            orgs=orgs,
            by=users["maya"].id,
            at=edit_at,
            db=db,
        )
        history = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id, position=0)
            .history()
            .all()
        )
        check("position 0 now has two versions", len(history) == 2, str(len(history)))
        ended = await ScheduleLayer.objects.filter(id=old.id).first()
        check(
            "the old version ends exactly where the new one begins",
            ended.valid_until == edit_at == new.valid_from and new.valid_until is None,
            f"{ended.valid_until} {new.valid_from}",
        )
        before = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id, position=0)
            .current(edit_at - timedelta(seconds=1))
            .first()
        )
        after = (
            await ScheduleLayer.objects.filter(schedule_id=schedule.id, position=0)
            .current(edit_at)
            .first()
        )
        check(
            "an instant before the edit resolves to the old definition, after to the new",
            before.id == old.id and after.id == new.id,
        )
        refreshed = await Schedule.objects.filter(id=schedule.id).first()
        check("the version was raised", refreshed.version == schedule.version + 1)
        conflict = ""
        try:
            await ScheduleLayer.open(
                {"schedule_id": schedule.id, "position": 0},
                valid_until=None,
                valid_from=edit_at + timedelta(hours=1),
                db=db,
                zone=ZONE,
                start_date=date(2027, 1, 4),
            )
        except IntervalConflictError as exc:
            conflict = str(exc)
        check(
            "the database refuses a second definition overlapping at one position",
            conflict != "",
        )
        conflict = ""
        try:
            await schedules.put_layer(
                schedule.id,
                0,
                spec(member_user_ids=(users["tom"].id,), start_date=old.start_date),
                orgs=orgs,
                by=users["maya"].id,
                db=db,
            )
        except IntervalConflictError as exc:
            conflict = str(exc)
        check(
            "replacing from now while a later version is scheduled is a 409, "
            "not an overwrite of the scheduled version",
            conflict != "",
        )


async def test_coverage(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── A published schedule is never left with a gap ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    with org_context(acme.id):
        check(
            "the seeded schedule is published for four weeks",
            schedule.coverage_days == 28,
            str(schedule.coverage_days),
        )
        before = await counts()
        gap = None
        put_at = utc_now()
        try:
            await schedules.put_layer(
                schedule.id,
                0,
                spec(member_user_ids=(users["tom"].id,), start_date=date(2030, 1, 7)),
                orgs=orgs,
                by=users["maya"].id,
                db=db,
            )
        except CoverageGap as exc:
            gap = exc.gap
        check(
            "a replacement whose rotation starts in 2030 is refused with its gap",
            # The first uncovered span from the replacement on: the seed's
            # weekday business-hours layer still covers its own hours, so
            # the gap may start later today, never before the replacement.
            gap is not None
            and put_at <= gap.start < gap.end
            and gap.start < put_at + timedelta(days=1),
            repr(gap),
        )
        gap = None
        try:
            await schedules.end_layer(schedule.id, 0, by=users["maya"].id, db=db)
        except CoverageGap as exc:
            gap = exc.gap
        check(
            "ending the only unrestricted layer is refused: business hours alone "
            "leave nights uncovered",
            gap is not None,
        )
        after = await Schedule.objects.filter(id=schedule.id).first()
        check(
            "…and neither refusal wrote anything",
            await counts() == before and after.version == schedule.version,
            f"{after.version} vs {schedule.version}",
        )

        draft = await schedules.create_schedule(name="Draft rota", zone=ZONE, db=db)
        start = datetime(2030, 1, 7)
        await schedules.put_layer(
            draft.id,
            0,
            spec(member_user_ids=(users["tom"].id,), start_date=start.date()),
            orgs=orgs,
            by=users["maya"].id,
            db=db,
        )
        check("a draft accepts a layer that leaves a gap", True)
        at = utc_now()
        first_handoff = zone_clock(ZONE).at_or_after(start.replace(hour=9))
        gap = None
        try:
            await schedules.publish(draft.id, 7, at=at, db=db)
        except CoverageGap as exc:
            gap = exc.gap
        check(
            "publishing it is refused, naming the gap from now to its first handoff",
            gap is not None
            and gap.start == at
            and gap.end == min(first_handoff, at + timedelta(days=7)),
            repr(gap),
        )
        check(
            "making it a draft again is accepted",
            await schedules.publish(draft.id, 0, db=db) is None,
        )

    print("\n── Writers of one schedule are serialised ──")
    held = asyncio.Event()
    release = asyncio.Event()
    window = utc_now() + timedelta(days=20)

    async def first_writer() -> None:
        with org_context(acme.id):
            async with db.transaction():
                await (
                    Schedule.objects.using(db)
                    .filter(id=schedule.id)
                    .select_for_update()
                    .first()
                )
                held.set()
                await release.wait()

    # The second writer runs where a concurrent writer really arrives: on a
    # thread of its own. A second task on THIS thread would share its pinned
    # connection and nest inside the first transaction (brief data-model §7).
    written = threading.Event()

    async def second_writer() -> None:
        with org_context(acme.id):
            await schedules.add_override(
                schedule.id,
                users["tom"].id,
                valid_from=window,
                valid_until=window + timedelta(hours=2),
                orgs=orgs,
                by=users["maya"].id,
                db=db,
            )
        written.set()

    def second_thread() -> None:
        asyncio.run(second_writer())

    holder = asyncio.create_task(first_writer())
    await held.wait()
    waiter = platform_thread(second_thread, name="hyperpager-second-writer")
    waiter.start()
    await wait_for_backends(
        db,
        BackendMatch(
            query_like="%hp_schedules%FOR UPDATE%",
            this_database=True,
            waiting_on_lock=True,
        ),
        timeout_s=60,
        desc="the second writer waiting on the schedule's lock",
    )
    check(
        "a second writer waits on the first writer's schedule lock",
        not written.is_set(),
    )
    release.set()
    await holder
    await asyncio.to_thread(waiter.join)
    check("…and finishes once the lock is released", written.is_set())
    with org_context(acme.id):
        check(
            "…and writes once the lock is released",
            await Override.objects.filter(
                schedule_id=schedule.id, valid_from=window
            ).count()
            == 1,
        )


def test_refusals() -> None:
    print("\n── A definition the resolver could not honour is refused ──")
    refused_by("an unknown zone", zone="Mars/Olympus_Mons")
    refused_by("a handoff past the end of the day", handoff_minutes=(1440,))
    refused_by("a negative handoff", handoff_minutes=(-1,))
    refused_by("a handoff named twice", handoff_minutes=(540, 540))
    refused_by("no handoffs", handoff_minutes=())
    refused_by("a start index past the day's handoffs", start_index=1)
    refused_by("a turn of zero boundaries", boundaries_per_turn=0)
    refused_by("an empty rotation", member_user_ids=())
    refused_by("a bool where a member id belongs", member_user_ids=(True,))
    refused_by(
        "a datetime where a date belongs", start_date=datetime(2027, 1, 4, tzinfo=UTC)
    )
    refused_by("a restriction past the end of the week", restrictions=((0, 10080),))
    refused_by("an empty restriction span", restrictions=((600, 600),))
    refused_by("overlapping restrictions", restrictions=((540, 1020), (600, 700)))
    accepted = checked_layer(spec(handoff_minutes=(1140, 420)))
    check(
        "handoffs are accepted in any order and stored sorted",
        accepted.handoff_minutes == (420, 1140),
    )
    check(
        "a layer with no restrictions is accepted — it applies at every instant",
        checked_layer(spec()).restrictions == (),
    )
    check(
        "a restriction wrapping the week is accepted",
        checked_layer(spec(restrictions=((10000, 60),))).restrictions == ((10000, 60),),
    )


async def test_membership(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── Only active members are named ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    stranger = users["quinn"]
    before = await counts()
    for who, member_ids in (
        ("a stranger", (stranger.id,)),
        ("a suspended member", (users["ines"].id,)),
    ):
        refusal = ""
        with org_context(acme.id):
            try:
                await schedules.put_layer(
                    schedule.id,
                    2,
                    spec(member_user_ids=member_ids),
                    orgs=orgs,
                    by=users["maya"].id,
                    db=db,
                )
            except ScheduleRefused as exc:
                refusal = str(exc)
        check(f"{who} is refused", "not active members" in refusal, refusal)
        if who == "a stranger":
            await orgs.suspend_member(users["maya"], acme, users["ines"])
    await orgs.unsuspend_member(users["maya"], acme, users["ines"])
    check("…and nothing was written", await counts() == before)


async def test_overrides(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── Overrides are instants and never overlap ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    start = utc_now() + timedelta(days=10)
    with org_context(acme.id):
        first = await schedules.add_override(
            schedule.id,
            users["tom"].id,
            valid_from=start,
            valid_until=start + timedelta(hours=8),
            orgs=orgs,
            by=users["maya"].id,
            db=db,
        )
        check("an override is written", first.valid_from == start)
        conflict = ""
        try:
            await schedules.add_override(
                schedule.id,
                users["ines"].id,
                valid_from=start + timedelta(hours=4),
                valid_until=start + timedelta(hours=12),
                orgs=orgs,
                by=users["maya"].id,
                db=db,
            )
        except IntervalConflictError as exc:
            conflict = str(exc)
        check("an overlapping override is refused by the ledger", conflict != "")
        adjacent = await schedules.add_override(
            schedule.id,
            users["ines"].id,
            valid_from=start + timedelta(hours=8),
            valid_until=start + timedelta(hours=12),
            orgs=orgs,
            by=users["maya"].id,
            db=db,
        )
        check("one that begins where another ends is accepted", adjacent.id > first.id)
        for reason, valid_from, valid_until in (
            (
                "a naive start",
                datetime(2027, 3, 1, 9, 0),
                datetime(2027, 3, 1, 17, 0, tzinfo=UTC),
            ),
            ("an end before the start", start + timedelta(days=1), start),
        ):
            message = ""
            try:
                await schedules.add_override(
                    schedule.id,
                    users["tom"].id,
                    valid_from=valid_from,
                    valid_until=valid_until,
                    orgs=orgs,
                    by=users["maya"].id,
                    db=db,
                )
            except ScheduleRefused as exc:
                message = str(exc)
            check(f"refused: {reason}", message != "")


async def test_overrides_keep_the_past(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── An override never rewrites who was on call ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    hour = timedelta(hours=1)
    at = utc_now()
    lead = users["maya"].id
    with org_context(acme.id):
        before = await _definition(schedule.id, at - 3 * hour, at + hour, db)
        past = [
            resolve(before, at - 3 * hour + i * 30 * timedelta(minutes=1))
            for i in range(6)
        ]
        over = ""
        try:
            await schedules.add_override(
                schedule.id,
                users["tom"].id,
                valid_from=at - 3 * hour,
                valid_until=at - hour,
                orgs=orgs,
                by=lead,
                at=at,
                db=db,
            )
        except ScheduleRefused as exc:
            over = str(exc)
        check("an override wholly in the past is refused", "already over" in over, over)
        running = await schedules.add_override(
            schedule.id,
            users["tom"].id,
            valid_from=at - 3 * hour,
            valid_until=at + hour,
            orgs=orgs,
            by=lead,
            at=at,
            db=db,
        )
        after = await _definition(schedule.id, at - 3 * hour, at + hour, db)
        check(
            "one under way is written from the writer's instant, and every "
            "instant before it resolves as it did",
            running.valid_from == at
            and running.valid_until == at + hour
            and [
                resolve(after, at - 3 * hour + i * 30 * timedelta(minutes=1))
                for i in range(6)
            ]
            == past
            and resolve(after, at + 30 * timedelta(minutes=1)).user_id
            == users["tom"].id,
            repr((running.valid_from, at)),
        )
        await schedules.cancel_override(schedule.id, running.id, by=lead, at=at, db=db)

        # A roster applied part-way through its horizon writes what is to come.
        rota = await schedules.create_schedule(
            name="Rostered part-way", zone=ZONE, db=db
        )
        tom, ines = users["tom"].id, users["ines"].id
        roster = (
            RosterShift(tom, at - 6 * hour, at - 3 * hour),
            RosterShift(ines, at - 3 * hour, at + 2 * hour),
            RosterShift(tom, at + 2 * hour, at + 5 * hour),
        )
        written = await apply_shifts(rota.id, roster, orgs=orgs, by=lead, at=at, db=db)
        check(
            "an applied roster writes only what is still to come: the shift "
            "already over is left out, the one under way starts at the writer's "
            "instant",
            [(o.user_id, o.valid_from, o.valid_until) for o in written]
            == [(ines, at, at + 2 * hour), (tom, at + 2 * hour, at + 5 * hour)]
            and await Override.objects.using(db)
            .filter(schedule_id=rota.id, valid_from__lt=at)
            .count()
            == 0,
            repr(written),
        )
        stale = await _attempt(
            apply_shifts(rota.id, roster[:1], orgs=orgs, by=lead, at=at, db=db)
        )
        check("a roster wholly in the past is refused", _refused(stale), repr(stale))


async def _definition(schedule_id: int, start: datetime, end: datetime, db: Database):
    return await load_definition(schedule_id, start, end, db=db)


def _refused(outcome: BaseException | None) -> bool:
    return isinstance(outcome, ScheduleRefused)


async def _attempt(coro) -> BaseException | None:
    try:
        await coro
    except (ScheduleRefused, OverrideNotFound) as exc:
        return exc
    return None


async def test_handoffs(
    acme: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── Shifts are handed off through overrides (row A6) ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    hour = timedelta(hours=1)
    members = [users[name].id for name in ("maya", "tom", "ines")]
    lead = users["maya"].id
    now = utc_now()
    with org_context(acme.id):
        horizon_end = now + timedelta(days=schedule.coverage_days)
        gaps_before = coverage(
            await _definition(schedule.id, now, horizon_end, db), now, horizon_end
        ).gaps

        # Take my shift: a layer's turn of at least three hours.
        lo = now + timedelta(days=20)
        layout = materialize(
            await _definition(schedule.id, lo, lo + 2 * timedelta(days=1), db),
            lo,
            lo + 2 * timedelta(days=1),
        )
        turn = next(
            c
            for c in layout
            if c.kind is CoverKind.LAYER and c.end - c.start >= 3 * hour
        )
        giver = turn.user_id
        taker = next(m for m in members if m != giver)
        shift = schedules.Shift(giver, turn.start, turn.start + 2 * hour)
        taken = await schedules.take_shift(
            schedule.id, shift, taker, orgs=orgs, by=lead, db=db
        )
        definition = await _definition(schedule.id, turn.start, turn.end, db)
        check(
            "take my shift: the taker is on call for it by override, the giver "
            "again after it",
            taken.user_id == taker
            and resolve(definition, turn.start + hour)
            == OnCall(taker, CoverKind.OVERRIDE, -1)
            and resolve(
                definition, turn.start + 2 * hour + timedelta(minutes=30)
            ).user_id
            == giver,
            repr((taken, turn)),
        )
        refusals = {
            "a shift its user is not on call for": await _attempt(
                schedules.take_shift(
                    schedule.id,
                    schedules.Shift(
                        taker, turn.start + 2 * hour, turn.start + 3 * hour
                    ),
                    giver,
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
            "a shift handed to its own user": await _attempt(
                schedules.take_shift(
                    schedule.id,
                    schedules.Shift(
                        giver, turn.start + 2 * hour, turn.start + 3 * hour
                    ),
                    giver,
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
            "a shift handed to a stranger": await _attempt(
                schedules.take_shift(
                    schedule.id,
                    schedules.Shift(
                        giver, turn.start + 2 * hour, turn.start + 3 * hour
                    ),
                    users["quinn"].id,
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
            "a shift already over": await _attempt(
                schedules.take_shift(
                    schedule.id,
                    schedules.Shift(giver, now - 2 * hour, now - hour),
                    taker,
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
        }
        check(
            "refused: " + ", ".join(refusals),
            all(_refused(r) for r in refusals.values()),
            repr(refusals),
        )

        # The giver's own override inside a shift is split around it.
        s2 = now + timedelta(days=25)
        held = await schedules.add_override(
            schedule.id,
            users["tom"].id,
            valid_from=s2,
            valid_until=s2 + 4 * hour,
            orgs=orgs,
            by=lead,
            db=db,
        )
        await schedules.take_shift(
            schedule.id,
            schedules.Shift(users["tom"].id, s2 + hour, s2 + 2 * hour),
            users["ines"].id,
            orgs=orgs,
            by=lead,
            db=db,
        )
        pieces = [
            (o.user_id, o.valid_from, o.valid_until)
            for o in await Override.objects.using(db)
            .filter(schedule_id=schedule.id)
            .overlapping(s2, s2 + 4 * hour)
            .order_by("valid_from")
            .all()
        ]
        check(
            "a hand-off inside the giver's own override splits it: before, the "
            "shift, after — never two sharing an instant",
            pieces
            == [
                (users["tom"].id, s2, s2 + hour),
                (users["ines"].id, s2 + hour, s2 + 2 * hour),
                (users["tom"].id, s2 + 2 * hour, s2 + 4 * hour),
            ],
            repr((held.id, pieces)),
        )

        # Cancel: one not begun is closed at its start; one in force ends then.
        s3 = now + timedelta(days=26)
        later = await schedules.add_override(
            schedule.id,
            lead,
            valid_from=s3,
            valid_until=s3 + hour,
            orgs=orgs,
            by=lead,
            db=db,
        )
        never = await schedules.cancel_override(schedule.id, later.id, by=lead, db=db)
        running = await schedules.add_override(
            schedule.id,
            lead,
            valid_from=s3 + 2 * hour,
            valid_until=s3 + 4 * hour,
            orgs=orgs,
            by=lead,
            db=db,
        )
        midway = s3 + 3 * hour
        stopped = await schedules.cancel_override(
            schedule.id, running.id, by=lead, at=midway, db=db
        )
        again = await _attempt(
            schedules.cancel_override(
                schedule.id, running.id, by=lead, at=s3 + 5 * hour, db=db
            )
        )
        missing = await _attempt(
            schedules.cancel_override(schedule.id, 10**9, by=lead, db=db)
        )
        check(
            "cancel: an override not begun is closed at its start, one in force "
            "ends at the cancel; one already over is refused, an unknown id is 404",
            never.valid_until == never.valid_from == s3
            and never.reason == "cancelled"
            and stopped.valid_until == midway
            and _refused(again)
            and isinstance(missing, OverrideNotFound),
            repr((never, stopped, again, missing)),
        )

        # Swap: two people's layer turns, traded in one transaction.
        lo2 = now + timedelta(days=12)
        layout2 = materialize(
            await _definition(schedule.id, lo2, lo2 + timedelta(days=3), db),
            lo2,
            lo2 + timedelta(days=3),
        )
        turns = [
            c
            for c in layout2
            if c.kind is CoverKind.LAYER and c.end - c.start >= 2 * hour
        ]
        a = turns[0]
        b = next(c for c in turns if c.user_id != a.user_id and c.start >= a.end)
        first = schedules.Shift(a.user_id, a.start, a.start + hour)
        second = schedules.Shift(b.user_id, b.start, b.start + hour)
        overrides_before = (
            await Override.objects.using(db).filter(schedule_id=schedule.id).count()
        )
        swap_refusals = {
            "a swap whose second shift its user is not on call for": await _attempt(
                schedules.swap_shifts(
                    schedule.id,
                    first,
                    schedules.Shift(a.user_id, b.start, b.start + hour),
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
            "a swap of shifts sharing an instant": await _attempt(
                schedules.swap_shifts(
                    schedule.id,
                    first,
                    schedules.Shift(b.user_id, a.start, a.start + hour),
                    orgs=orgs,
                    by=lead,
                    db=db,
                )
            ),
        }
        unchanged = (
            await Override.objects.using(db).filter(schedule_id=schedule.id).count()
            == overrides_before
        )
        await schedules.swap_shifts(
            schedule.id, first, second, orgs=orgs, by=lead, db=db
        )
        swapped = await _definition(schedule.id, a.start, b.end, db)
        check(
            "swap: each covers the other's shift; a refused swap (the second "
            "shift not its user's, or the two sharing an instant) writes neither",
            all(_refused(r) for r in swap_refusals.values())
            and unchanged
            and resolve(swapped, a.start + timedelta(minutes=30)).user_id == b.user_id
            and resolve(swapped, b.start + timedelta(minutes=30)).user_id == a.user_id,
            repr((swap_refusals, unchanged, a, b)),
        )

        gaps_after = coverage(
            await _definition(schedule.id, now, horizon_end, db), now, horizon_end
        ).gaps
        check(
            "I1 holds: the published schedule's coverage window has the same "
            "(no) gaps after every hand-off",
            schedule.coverage_days > 0 and gaps_before == gaps_after == (),
            repr((gaps_before, gaps_after)),
        )


async def test_tenancy(
    acme: Organization, globex: Organization, users: dict[str, User], db: Database
) -> None:
    print("\n── Another organization cannot reach it; generic writers are refused ──")
    schedule = await seeded_schedule(acme)
    if schedule is None:
        return
    with org_context(globex.id):
        check(
            "the schedule is invisible from another organization",
            await Schedule.objects.filter(id=schedule.id).first() is None,
        )
        missing = False
        try:
            await schedules.put_layer(
                schedule.id,
                3,
                spec(member_user_ids=(users["tom"].id,)),
                orgs=orgs,
                by=users["tom"].id,
                db=db,
            )
        except ScheduleNotFound:
            missing = True
        check("…and writing a layer into it is a 404", missing)
        owned = ""
        try:
            await schedules.create_schedule(
                name="Borrowed team", zone=ZONE, team_id=schedule.team_id, db=db
            )
        except ScheduleRefused as exc:
            owned = str(exc)
        check(
            "…and a schedule cannot be given its organization's team",
            schedule.team_id is not None and "no team" in owned,
            owned,
        )
    with org_context(acme.id):
        refused = ""
        try:
            await Schedule.objects.filter(id=schedule.id).update(name="renamed")
        except WriteAuthorityError as exc:
            refused = str(exc)
        check("a generic update of a schedule is refused", refused != "")
        refused = ""
        try:
            await LayerMember.objects.bulk_create(
                [LayerMember(layer_id=1, position=99, user_id=users["tom"].id)]
            )
        except WriteAuthorityError as exc:
            refused = str(exc)
        check("a generic insert of rotation members is refused", refused != "")


async def test_purge(users: dict[str, User], db: Database) -> None:
    print("\n── The platform's purge takes an organization's rows with it ──")
    doomed = await orgs.create_org(users["tom"], "doomed", "Doomed Ltd")
    with org_context(doomed.id):
        team = Team(name="Doomed team")
        await team.save(db=db)
        await TeamMember(team_id=team.id, user_id=users["tom"].id).save(db=db)
        doomed_service = PagerService(name="Doomed service", team_id=team.id)
        await doomed_service.save(db=db)
        with (
            override_setting("PAGER_RUNBOOK_ALLOW_HTTP", True),
            override_setting(
                "PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]
            ),
        ):
            await runbooks.create_action(
                doomed_service.id,
                name="doomed",
                url="http://127.0.0.1:9/fix",
                event_types=["pager.incident.triggered"],
                db=db,
            )
        await place_call(
            runbooks.KIND.name,
            EntityRef("incident", 1),
            "http://127.0.0.1:9/fix",
            idempotency_key=f"doomed-{doomed.id}",
            db=db,
        )
        # Rows no root cascades (row C28): a member's quiet hours, and a
        # deadline scheduled under the organization.
        await paging.set_quiet_hours(users["tom"].id, "UTC", ((0, 60),), db=db)
        await deadlines.schedule(
            heartbeats.MISS_KIND,
            EntityRef("heartbeat", 999999),
            utc_now() + timedelta(days=1),
            db=db,
        )
        schedule = await schedules.create_schedule(name="Doomed rota", zone=ZONE, db=db)
        await schedules.put_layer(
            schedule.id,
            0,
            spec(member_user_ids=(users["tom"].id,), restrictions=((0, 600),)),
            orgs=orgs,
            by=users["tom"].id,
            db=db,
        )
        await schedules.add_override(
            schedule.id,
            users["tom"].id,
            valid_from=utc_now(),
            valid_until=utc_now() + timedelta(hours=1),
            orgs=orgs,
            by=users["tom"].id,
            db=db,
        )
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", True),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
    ):
        await create_endpoint(org_owner(doomed.id), "http://127.0.0.1:9/hooks")
    before = await counts()
    owned = {
        model._meta.table: await model.objects.unscoped()
        .filter(tenant_id=doomed.id)
        .count()
        for model in HYPERPAGER_TABLES
    }
    check(
        "the doomed organization owns a row in every table",
        all(owned.values()),
        str(owned),
    )
    deletion = await orgs.schedule_deletion(users["tom"], doomed)
    operator = SystemActor("pager-purge-test", frozenset({PERM_ORG_OPERATE}))
    purged = await orgs.purge_due_organizations(
        operator, at=deletion.purge_after + timedelta(seconds=1)
    )
    check("the platform purged the organization", purged == [doomed.id], str(purged))
    after = await counts()
    check(
        "every one of its HyperPager rows went, and no other organization's",
        all(after[t] == before[t] - owned[t] for t in before),
        f"{before} {owned} {after}",
    )
    left = await WebhookEndpoint.objects.filter(
        owner_type="org", owner_id=doomed.id
    ).count()
    check("and its webhook endpoints went with it", left == 0, str(left))
    calls = await OutboundCall.objects.filter(
        tenant_kind=TenantKind.ORGANIZATION, tenant_id=doomed.id
    ).count()
    check("and its runbook calls went with it", calls == 0, str(calls))
    quiet = await QuietHours.objects.unscoped().filter(tenant_id=doomed.id).count()
    pending = await db.query_val(
        "SELECT count(*) FROM hyper_deadlines "
        "WHERE tenant_kind = 'org' AND tenant_id = $1",
        doomed.id,
    )
    check(
        "and its members' quiet hours and its deadlines went with it",
        quiet == 0 and pending == 0,
        repr((quiet, pending)),
    )


async def run_tests() -> None:
    # The application's lifespan, as the seed runs it: it connects app.db
    # (which the organization layer's meter engine is bound to) and adopts it
    # as the process default, on the runner's database and schema.
    async with app.lifespan():
        await _run(app.db)


async def _run(db: Database) -> None:
    acme = await Organization.objects.filter(slug="acme").first()
    if not check("the seed made Acme", acme is not None):
        return
    users = {
        u.username: u
        for u in await User.objects.filter(username__in=["maya", "tom", "ines"]).all()
    }
    users["quinn"] = await User.objects.create(
        username="quinn", email="quinn@elsewhere.test", password_hash="x"
    )
    globex = await orgs.create_org(users["tom"], "globex", "Globex")
    check(
        "ines is an active Acme member to begin with",
        await orgs.active_members(acme, [users["ines"].id]) == {users["ines"].id},
    )
    await test_seed(acme, users)
    await test_resolution(acme, users, db)
    await test_coverage(acme, users, db)
    await test_versioning(acme, users, db)
    test_refusals()
    await test_membership(acme, users, db)
    await test_overrides(acme, users, db)
    await test_overrides_keep_the_past(acme, users, db)
    await test_handoffs(acme, users, db)
    await test_tenancy(acme, globex, users, db)
    await test_purge(users, db)
    check(
        "ines was reactivated",
        (await orgs.active_members(acme, [users["ines"].id])) == {users["ines"].id},
    )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
