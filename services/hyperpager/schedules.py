"""The schedule writer — the one module that writes HyperPager's schedule tables.

Every table in :mod:`services.hyperpager.models.schedules` declares this module
as its write authority (plan §5.1). The verbs here:

* refuse a definition that cannot be resolved — an unknown zone, handoff
  minutes out of the day or repeated, a start index past the day's handoffs,
  an empty or oversized rotation, restriction spans that leave the week or
  overlap — before anything is written (:class:`ScheduleRefused`, 400);
* name only accounts that are ACTIVE members of the organization
  (``OrgService.active_members``) — a rotation of strangers or of suspended
  members pages nobody;
* version a layer through its interval ledger: putting a layer at a position
  closes the definition in force there at ``at`` and opens the new one from
  ``at`` in one transaction, so the past keeps the definition it was resolved
  with;
* raise ``Schedule.version`` with every write, in the same transaction — the
  token the on-call cache keys on (row A5).
* lock the schedule row first, so writes to one schedule are serialised;
* refuse (:class:`CoverageGap`, 409, naming the first gap) any layer write
  that would leave a PUBLISHED schedule (``coverage_days > 0``, set by
  :func:`publish`) with an instant of its coverage window uncovered — the
  exact checker (``oncall.coverage``) judges the rows the write's own
  transaction sees, so a refused write leaves nothing behind.
* write an override only from ``at`` on: one already over is refused, one
  under way starts at ``at`` — like every write here, it changes what is still
  to come and never who the schedule resolved before;
* hand shifts off through overrides (row A6): an override is cancelled (one
  in force ends now, one not begun is closed at its start, on the record);
  a shift is taken ("take my shift") or two are swapped only when the person
  handing each off is on call for all of it as the exact resolver lays the
  schedule out, overrides included — the giver's own overrides inside it are
  split around it, so the ledger never holds two that share an instant.

``at`` defaults to the platform clock (``hyperdjango.clock.utc_now``), never
the database's, so a test that moves the clock moves the edits (plan D11).

Every verb runs inside the organization's context (a request already is; a
seed or a job says ``with org_context(org_id)``): the scoped managers are what
make another organization's schedule unreachable, not a filter written here.
"""

import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from hyperdjango.auth.user import User
from hyperdjango.civil import CalendarRangeError, utc_instant, zone_info
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgService, require_org_id
from hyperdjango.windows import MINUTES_PER_DAY
from hyperdjango.write_authority import authority_objects
from services.hyperpager.models.schedules import (
    COVERAGE_DAYS_MAX,
    MAX_BOUNDARIES_PER_TURN,
    MAX_HANDOFFS_PER_DAY,
    MAX_LAYER_MEMBERS,
    MAX_LAYERS,
    MAX_RESTRICTIONS,
    SCHEDULE_DESCRIPTION_MAX,
    SCHEDULE_NAME_MAX,
    LayerHandoff,
    LayerMember,
    LayerRestriction,
    Override,
    Schedule,
    ScheduleLayer,
)
from services.hyperpager.models.teams import Team
from services.hyperpager.oncall import (
    Cover,
    CoverageReport,
    Rotation,
    ScheduleDefinition,
    Span,
    coverage,
    load_definition,
    materialize,
    restriction_window,
)

_THIS = sys.modules[__name__]

_USER_ID_CEILING = row_id_ceiling(User)


class ScheduleRefused(ValueError):
    """A schedule, layer or override that cannot be resolved as stated."""


class ScheduleNotFound(LookupError):
    """No schedule with that id in the acting organization."""


class ScheduleConflict(ValueError):
    """The organization already has a schedule by that name (409)."""


class OverrideNotFound(LookupError):
    """No override with that id on the schedule (404)."""


class CoverageGap(ValueError):
    """A write that would leave a published schedule with nobody on call.

    ``gap`` is the first instant range left uncovered inside the schedule's
    coverage window; the write is rolled back.
    """

    def __init__(self, schedule_id: int, gap: Span) -> None:
        super().__init__(
            f"schedule {schedule_id} would have nobody on call from "
            f"{gap.start.isoformat()} to {gap.end.isoformat()}"
        )
        self.gap = gap


def _gap_errors(exc: BaseException) -> dict[str, list[str]]:
    """The 409 body's ``errors``: the gap as ``[start, end]`` ISO 8601 UTC
    instants, so a client can show the hole without parsing the detail."""
    if isinstance(exc, CoverageGap):
        return {"coverage_gap": [exc.gap.start.isoformat(), exc.gap.end.isoformat()]}
    return {}


register_exception_status(ScheduleRefused, 400, safe_detail=True)
register_exception_status(ScheduleNotFound, 404, safe_detail=True)
register_exception_status(ScheduleConflict, 409, safe_detail=True)
register_exception_status(OverrideNotFound, 404, safe_detail=True)
register_exception_status(CoverageGap, 409, safe_detail=True, errors=_gap_errors)


@dataclass(frozen=True, slots=True)
class LayerSpec:
    """One layer definition, as a caller states it.

    ``handoff_minutes`` are minutes of the local day (``0 .. 1439``) at which a
    turn may end; a turn is ``boundaries_per_turn`` of them, starting at the
    ``start_index``-th handoff of ``start_date`` in ``zone`` (plan D17).
    ``restrictions`` are ``(start_minute, end_minute)`` spans of the local week
    (Monday 00:00 = 0); none means the layer applies at every instant.
    """

    zone: str
    start_date: date
    handoff_minutes: tuple[int, ...]
    member_user_ids: tuple[int, ...]
    name: str = ""
    start_index: int = 0
    boundaries_per_turn: int = 1
    restrictions: tuple[tuple[int, int], ...] = ()


def _whole(value: int, what: str, lo: int, hi: int) -> int:
    """``value`` as an int in ``[lo, hi]``, or the refusal naming ``what``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScheduleRefused(f"{what} must be a whole number, got {value!r}")
    if not lo <= value <= hi:
        raise ScheduleRefused(f"{what} must be between {lo} and {hi}, got {value}")
    return value


def _zone(key: str) -> str:
    try:
        zone_info(key)
    except (TypeError, ValueError) as exc:
        raise ScheduleRefused(f"zone {key!r}: {exc}") from None
    return key


def instant(value: datetime | None, what: str) -> datetime:
    """``value`` as a UTC instant (the platform clock when None), or the
    refusal naming ``what`` — a naive or non-datetime value is the caller's
    mistake, never a 500. The API reads every instant a caller sends through
    this, so a write and a read refuse the same values the same way."""
    if value is None:
        return utc_now()
    try:
        return utc_instant(value, what)
    except (TypeError, ValueError) as exc:
        raise ScheduleRefused(str(exc)) from None


def checked_layer(spec: LayerSpec) -> LayerSpec:
    """``spec`` as it is stored — its handoffs and restriction spans sorted,
    the order the reader gives them back in — or the first reason it is
    refused. ``start_index`` counts the day's handoffs in time order, whatever
    order they were named in.

    Pure: no database, so a caller (an editor's preview, a test) can ask
    whether a definition would be accepted without writing it.
    """
    if not isinstance(spec.name, str) or len(spec.name) > SCHEDULE_NAME_MAX:
        raise ScheduleRefused(f"layer name is at most {SCHEDULE_NAME_MAX} characters")
    zone = _zone(spec.zone)
    if isinstance(spec.start_date, datetime) or not isinstance(spec.start_date, date):
        raise ScheduleRefused(
            f"start_date is a calendar date, got {type(spec.start_date).__name__}"
        )
    count = len(spec.handoff_minutes)
    if not 1 <= count <= MAX_HANDOFFS_PER_DAY:
        raise ScheduleRefused(
            f"a layer names 1 to {MAX_HANDOFFS_PER_DAY} handoff times, got {count}"
        )
    handoffs = tuple(
        sorted(
            _whole(m, "handoff minute", 0, MINUTES_PER_DAY - 1)
            for m in spec.handoff_minutes
        )
    )
    if len(set(handoffs)) != count:
        raise ScheduleRefused("a handoff time is named twice")
    _whole(spec.start_index, "start_index", 0, count - 1)
    _whole(spec.boundaries_per_turn, "boundaries_per_turn", 1, MAX_BOUNDARIES_PER_TURN)
    members = len(spec.member_user_ids)
    if not 1 <= members <= MAX_LAYER_MEMBERS:
        raise ScheduleRefused(
            f"a rotation has 1 to {MAX_LAYER_MEMBERS} turns, got {members}"
        )
    for user_id in spec.member_user_ids:
        _whole(user_id, "member user id", 1, _USER_ID_CEILING)
    if len(spec.restrictions) > MAX_RESTRICTIONS:
        raise ScheduleRefused(
            f"a layer has at most {MAX_RESTRICTIONS} restriction spans, "
            f"got {len(spec.restrictions)}"
        )
    if spec.restrictions:
        # No spans is a layer that applies at every instant; the weekly window
        # type refuses an empty span set (it would never be open), so only a
        # restricted layer is checked through it.
        try:
            restriction_window(zone, spec.restrictions)
        except (TypeError, ValueError) as exc:
            raise ScheduleRefused(str(exc)) from None
    return LayerSpec(
        zone=zone,
        start_date=spec.start_date,
        handoff_minutes=handoffs,
        member_user_ids=spec.member_user_ids,
        name=spec.name,
        start_index=spec.start_index,
        boundaries_per_turn=spec.boundaries_per_turn,
        restrictions=tuple(sorted(spec.restrictions)),
    )


async def _require_members(orgs: OrgService, org_id: int, user_ids: list[int]) -> None:
    active = await orgs.active_members(org_id, user_ids)
    missing = sorted(set(user_ids) - active)
    if missing:
        raise ScheduleRefused(
            f"accounts {missing} are not active members of this organization"
        )


async def _schedule(schedule_id: int, db: Database) -> Schedule:
    """The schedule, locked for the rest of the caller's transaction.

    Every writer takes this lock first, so writes to one schedule are
    serialised: two edits of different layers cannot each pass their own
    coverage check and together leave a gap neither saw."""
    _whole(schedule_id, "schedule id", 1, row_id_ceiling(Schedule))
    found = (
        await Schedule.objects.using(db)
        .filter(id=schedule_id)
        .select_for_update()
        .first()
    )
    if found is None:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    return found


async def _require_coverage(
    schedule: Schedule, at: datetime, db: Database
) -> CoverageReport | None:
    """Refuse (``CoverageGap``) a published schedule's state that leaves an
    instant of ``[at, at + coverage_days)`` uncovered, as the caller's open
    transaction sees it; None for a draft."""
    if schedule.coverage_days == 0:
        return None
    end = at + timedelta(days=schedule.coverage_days)
    definition = await load_definition(schedule.id, at, end, db=db)
    report = coverage(definition, at, end)
    if report.gaps:
        raise CoverageGap(schedule.id, report.gaps[0])
    return report


async def _bump(schedule_id: int, db: Database) -> None:
    await (
        authority_objects(Schedule, _THIS)
        .using(db)
        .filter(id=schedule_id)
        .update(version=F("version") + 1)
    )


async def create_schedule(
    *,
    name: str,
    zone: str,
    description: str = "",
    team_id: int | None = None,
    db: Database,
) -> Schedule:
    """A new, empty schedule in the acting organization, owned by ``team_id``
    when given — a team of this organization, or the refusal: the team table's
    scoped manager is what makes another organization's team unreachable."""
    require_org_id()
    if team_id is not None:
        _whole(team_id, "team id", 1, row_id_ceiling(Team))
        if not await Team.objects.using(db).filter(id=team_id).exists():
            raise ScheduleRefused(f"no team {team_id} in this organization")
    if not isinstance(name, str) or not 1 <= len(name) <= SCHEDULE_NAME_MAX:
        raise ScheduleRefused(f"a schedule name is 1 to {SCHEDULE_NAME_MAX} characters")
    if not isinstance(description, str) or len(description) > SCHEDULE_DESCRIPTION_MAX:
        raise ScheduleRefused(
            f"a description is at most {SCHEDULE_DESCRIPTION_MAX} characters"
        )
    schedule = Schedule(
        name=name, zone=_zone(zone), description=description, team_id=team_id
    )
    try:
        await schedule.save(db=db)
    except IntegrityError as exc:
        # The (organization, name) unique key decides, not a read before the
        # insert: two concurrent creates of one name both pass a read.
        if not is_unique_violation(exc):
            raise
        raise ScheduleConflict(
            f"this organization already has a schedule named {name!r}"
        ) from None
    return schedule


async def put_layer(
    schedule_id: int,
    position: int,
    spec: LayerSpec,
    *,
    orgs: OrgService,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> ScheduleLayer:
    """Make ``spec`` the layer at ``position`` from ``at`` (now) on.

    The definition in force at ``position`` (if any) ends at ``at``; the new
    one begins there, with its members, handoffs and restrictions, and the
    schedule's version is raised — one transaction under the layer's key lock.
    """
    org_id = require_org_id()
    _whole(position, "position", 0, MAX_LAYERS - 1)
    layer_spec = checked_layer(spec)
    when = instant(at, "at")
    await _require_members(orgs, org_id, list(layer_spec.member_user_ids))
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        layer = await ScheduleLayer.replace(
            {"schedule_id": schedule.id, "position": position},
            valid_until=None,
            at=when,
            by=by,
            reason="replaced",
            db=db,
            name=layer_spec.name,
            zone=layer_spec.zone,
            start_date=layer_spec.start_date,
            start_index=layer_spec.start_index,
            boundaries_per_turn=layer_spec.boundaries_per_turn,
        )
        await (
            authority_objects(LayerMember, _THIS)
            .using(db)
            .bulk_create(
                [
                    LayerMember(layer_id=layer.id, position=turn, user_id=user_id)
                    for turn, user_id in enumerate(layer_spec.member_user_ids)
                ]
            )
        )
        await (
            authority_objects(LayerHandoff, _THIS)
            .using(db)
            .bulk_create(
                [
                    LayerHandoff(layer_id=layer.id, minute_of_day=minute)
                    for minute in layer_spec.handoff_minutes
                ]
            )
        )
        if layer_spec.restrictions:
            await (
                authority_objects(LayerRestriction, _THIS)
                .using(db)
                .bulk_create(
                    [
                        LayerRestriction(
                            layer_id=layer.id, start_minute=start, end_minute=end
                        )
                        for start, end in layer_spec.restrictions
                    ]
                )
            )
        await _require_coverage(schedule, when, db)
        await _bump(schedule.id, db)
    return layer


async def end_layer(
    schedule_id: int,
    position: int,
    *,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> ScheduleLayer | None:
    """End the layer definition in force at ``position`` at ``at`` (now).

    None when no definition was in force there.
    """
    require_org_id()
    _whole(position, "position", 0, MAX_LAYERS - 1)
    when = instant(at, "at")
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        ended = await ScheduleLayer.close(
            {"schedule_id": schedule.id, "position": position},
            at=when,
            by=by,
            reason="ended",
            db=db,
        )
        if ended is not None:
            await _require_coverage(schedule, when, db)
            await _bump(schedule.id, db)
    return ended


async def add_override(
    schedule_id: int,
    user_id: int,
    *,
    valid_from: datetime,
    valid_until: datetime,
    orgs: OrgService,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> Override:
    """``user_id`` covers the schedule for the part of ``[valid_from,
    valid_until)`` not yet past at ``at`` (now).

    The past is not rewritten, as a shift hand-off does not rewrite it
    (:func:`take_shift`): an interval already over at ``at`` is refused, and
    one under way is written from ``at`` — who was on call before ``at`` stays
    who the schedule resolved then. Refused (409, ``IntervalConflictError``)
    when another override of the schedule shares an instant with it — the
    split is explicit (row A6).
    """
    org_id = require_org_id()
    _whole(user_id, "user id", 1, _USER_ID_CEILING)
    if valid_from is None or valid_until is None:
        raise ScheduleRefused("an override names both its start and its end")
    start = instant(valid_from, "valid_from")
    end = instant(valid_until, "valid_until")
    when = instant(at, "at")
    if end <= start:
        raise ScheduleRefused("an override ends after it starts")
    if end <= when:
        raise ScheduleRefused(
            f"that interval is already over at {when.isoformat()} — an override "
            "covers what is still to come; the past keeps who was on call"
        )
    start = max(start, when)
    await _require_members(orgs, org_id, [user_id])
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        override = await Override.open(
            {"schedule_id": schedule.id},
            valid_from=start,
            valid_until=end,
            db=db,
            user_id=user_id,
            created_by=by,
        )
        await _bump(schedule.id, db)
    return override


async def cancel_override(
    schedule_id: int,
    override_id: int,
    *,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> Override:
    """End an override at ``at`` (now): one in force stops covering then; one
    not begun is closed at its own start (an empty interval, kept on the
    record with who cancelled it). Refused when it is already over; a
    published schedule left with a gap is refused (``CoverageGap``)."""
    require_org_id()
    _whole(override_id, "override id", 1, row_id_ceiling(Override))
    when = instant(at, "at")
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        found = (
            await Override.objects.using(db)
            .filter(id=override_id, schedule_id=schedule.id)
            .first()
        )
        if found is None:
            raise OverrideNotFound(
                f"no override {override_id} on schedule {schedule_id}"
            )
        if found.valid_until is not None and found.valid_until <= when:
            raise ScheduleRefused(f"override {override_id} is already over")
        ended = await Override.close(
            {"schedule_id": schedule.id},
            at=max(when, found.valid_from),
            by=by,
            reason="cancelled",
            db=db,
        )
        assert ended is not None  # the schedule's lock is held: nobody closed it
        await _require_coverage(schedule, when, db)
        await _bump(schedule.id, db)
    return ended


@dataclass(frozen=True, slots=True)
class Shift:
    """``user_id``'s on-call over ``[start, end)``, as a hand-off names it."""

    user_id: int
    start: datetime
    end: datetime


def _shift(shift: Shift, when: datetime) -> Shift:
    """The shift as it can still be handed off: its instants checked, and one
    already under way taken from ``when`` — the past is not rewritten."""
    _whole(shift.user_id, "user id", 1, _USER_ID_CEILING)
    start = instant(shift.start, "start")
    end = instant(shift.end, "end")
    if end <= start:
        raise ScheduleRefused("a shift ends after it starts")
    if end <= when:
        raise ScheduleRefused("that shift is already over")
    return Shift(shift.user_id, max(start, when), end)


async def _take_held(
    schedule: Schedule, shift: Shift, to_user_id: int, by: int | None, db: Database
) -> Override:
    """``to_user_id`` covers ``shift`` (whose user must be on call at every
    instant of it, as the schedule resolves now — overrides included), in the
    caller's transaction holding the schedule's lock.

    The giver's own overrides inside the shift are split around it: the part
    before stays, the part after is re-opened, so the ledger never holds two
    overrides sharing an instant."""
    definition = await load_definition(schedule.id, shift.start, shift.end, db=db)
    reach = shift.start
    for cover in materialize(definition, shift.start, shift.end):
        if cover.start > reach or cover.user_id != shift.user_id:
            break
        reach = cover.end
    if reach < shift.end:
        raise ScheduleRefused(
            f"user {shift.user_id} is not on call from {reach.isoformat()} — a "
            "shift is handed off only by the person on call for all of it"
        )
    overlapping = (
        await Override.objects.using(db)
        .filter(schedule_id=schedule.id)
        .overlapping(shift.start, shift.end)
        .order_by("valid_from")
        .all()
    )
    for held in overlapping:
        ended = await Override.close(
            {"schedule_id": schedule.id},
            at=max(shift.start, held.valid_from),
            by=by,
            reason="handed off",
            db=db,
        )
        assert ended is not None  # the schedule's lock is held
        if held.valid_until is None or held.valid_until > shift.end:
            await Override.open(
                {"schedule_id": schedule.id},
                valid_from=shift.end,
                valid_until=held.valid_until,
                db=db,
                user_id=held.user_id,
                created_by=held.created_by,
            )
    return await Override.open(
        {"schedule_id": schedule.id},
        valid_from=shift.start,
        valid_until=shift.end,
        db=db,
        user_id=to_user_id,
        created_by=by,
    )


async def take_shift(
    schedule_id: int,
    shift: Shift,
    to_user_id: int,
    *,
    orgs: OrgService,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> Override:
    """``to_user_id`` takes ``shift`` — "take my shift": an override for the
    part of it not yet past, refused unless the shift's user is on call for
    all of it (the exact resolver judges)."""
    org_id = require_org_id()
    when = instant(at, "at")
    handed = _shift(shift, when)
    _whole(to_user_id, "user id", 1, _USER_ID_CEILING)
    if to_user_id == handed.user_id:
        raise ScheduleRefused("a shift is handed to somebody else")
    await _require_members(orgs, org_id, [to_user_id])
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        taken = await _take_held(schedule, handed, to_user_id, by, db)
        await _require_coverage(schedule, when, db)
        await _bump(schedule.id, db)
    return taken


async def swap_shifts(
    schedule_id: int,
    first: Shift,
    second: Shift,
    *,
    orgs: OrgService,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> tuple[Override, Override]:
    """Two people trade shifts: ``second``'s user covers ``first``, and
    ``first``'s user covers ``second`` — both judged as :func:`take_shift`
    judges one, in one transaction (both or neither)."""
    org_id = require_org_id()
    when = instant(at, "at")
    a = _shift(first, when)
    b = _shift(second, when)
    if a.user_id == b.user_id:
        raise ScheduleRefused("a swap is between two people")
    if a.start < b.end and b.start < a.end:
        raise ScheduleRefused("the two shifts of a swap share an instant")
    await _require_members(orgs, org_id, [a.user_id, b.user_id])
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        # The shifts share no instant, so the first hand-off leaves the
        # second's span as it was; a refusal of either rolls back both.
        covered_a = await _take_held(schedule, a, b.user_id, by, db)
        covered_b = await _take_held(schedule, b, a.user_id, by, db)
        await _require_coverage(schedule, when, db)
        await _bump(schedule.id, db)
    return covered_a, covered_b


@dataclass(frozen=True, slots=True)
class LayerPreview:
    """What putting a layer would make of the schedule over a horizon:
    who is on call (``covers``), where nobody is (``report.gaps``) and where
    one source alone covers (``report.thin``); ``would_refuse`` when the
    schedule is published and the write would be refused for a gap."""

    covers: tuple[Cover, ...]
    report: CoverageReport
    would_refuse: bool


async def preview_layer(
    schedule_id: int,
    position: int,
    spec: LayerSpec,
    *,
    days: int,
    at: datetime | None = None,
    db: Database,
) -> LayerPreview:
    """Lay the schedule out as :func:`put_layer` would leave it — ``spec`` at
    ``position`` from ``at`` (now), the definition in force there ending then
    — over the next ``days`` days. Writes nothing (row D3's editor shows it
    before the save); refused exactly as :func:`put_layer` refuses an
    unresolvable definition."""
    require_org_id()
    _whole(position, "position", 0, MAX_LAYERS - 1)
    _whole(days, "days", 1, COVERAGE_DAYS_MAX)
    layer_spec = checked_layer(spec)
    when = instant(at, "at")
    end = when + timedelta(days=days)
    schedule = (
        await Schedule.objects.using(db)
        .filter(id=_whole(schedule_id, "schedule id", 1, row_id_ceiling(Schedule)))
        .first()
    )
    if schedule is None:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    # The published window is judged whole, however short the preview: the
    # save is refused for a gap anywhere in it.
    published_end = when + timedelta(days=schedule.coverage_days)
    current = await load_definition(schedule.id, when, max(end, published_end), db=db)
    kept = tuple(
        rotation
        if rotation.position != position
        or (rotation.valid_until is not None and rotation.valid_until <= when)
        else replace(rotation, valid_until=when)
        for rotation in current.rotations
        if rotation.position != position or rotation.valid_from < when
    )
    proposed = Rotation(
        position=position,
        zone=layer_spec.zone,
        start_date=layer_spec.start_date,
        handoffs=layer_spec.handoff_minutes,
        members=layer_spec.member_user_ids,
        valid_from=when,
        start_index=layer_spec.start_index,
        boundaries_per_turn=layer_spec.boundaries_per_turn,
        restrictions=layer_spec.restrictions,
        name=layer_spec.name,
    )
    definition = ScheduleDefinition(
        rotations=(*kept, proposed), overrides=current.overrides
    )
    try:
        covers = materialize(definition, when, end)
        report = coverage(definition, when, end)
        would_refuse = (
            schedule.coverage_days > 0
            and not coverage(definition, when, published_end).covered
        )
    except CalendarRangeError as exc:
        raise ScheduleRefused(str(exc)) from None
    return LayerPreview(tuple(covers), report, would_refuse)


async def publish(
    schedule_id: int, coverage_days: int, *, at: datetime | None = None, db: Database
) -> CoverageReport | None:
    """Require every instant of the next ``coverage_days`` days to be covered
    (0 makes the schedule a draft again).

    Refused with the first gap (``CoverageGap``, 409) when the schedule as it
    stands does not cover the window; from then on every layer write that
    would leave a gap inside it is refused too. Returns the coverage report
    (its ``thin`` spans are the single points of failure), None for a draft.
    """
    require_org_id()
    _whole(coverage_days, "coverage_days", 0, COVERAGE_DAYS_MAX)
    when = instant(at, "at")
    async with db.transaction():
        schedule = await _schedule(schedule_id, db)
        schedule.coverage_days = coverage_days
        report = await _require_coverage(schedule, when, db)
        await (
            authority_objects(Schedule, _THIS)
            .using(db)
            .filter(id=schedule.id)
            .update(coverage_days=coverage_days, version=F("version") + 1)
        )
    return report


async def delete_all(*, db: Database) -> int:
    """Delete every schedule of the acting organization — its layers, their
    members, handoffs and restrictions, and its overrides go with it.

    For the organization purge (:mod:`services.hyperpager.purge`), inside the
    purge's transaction.
    """
    require_org_id()
    return await authority_objects(Schedule, _THIS).using(db).delete()
