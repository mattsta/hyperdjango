"""HTTP surface of schedules — define them, publish them, ask who is on call.

    POST   /api/schedules                              → Create an empty schedule (201)
    GET    /api/schedules                              → The organization's schedules (cursor pages)
    GET    /api/schedules/{id}?days=                   → One schedule and its layers / overrides over the next days
    PUT    /api/schedules/{id}/layers/{position}       → Make a layer definition the one at a position from now on
    POST   /api/schedules/{id}/layers/{position}/preview?days= → What that would make of the schedule, written nowhere
    DELETE /api/schedules/{id}/layers/{position}       → End the definition in force at a position now
    POST   /api/schedules/{id}/overrides               → Put somebody on call for an interval (201)
    GET    /api/schedules/{id}/overrides?start=&end=   → The overrides sharing an instant with a horizon
    DELETE /api/schedules/{id}/overrides/{override_id} → Cancel an override (one in force ends now)
    POST   /api/schedules/{id}/shifts/take             → Somebody takes a person's shift (201)
    POST   /api/schedules/{id}/shifts/swap             → Two people trade shifts (201)
    POST   /api/schedules/{id}/publish                 → Require the next coverage_days days covered (0 = draft)
    GET    /api/schedules/{id}/oncall?at=              → Who is on call at an instant (now) and why
    GET    /api/schedules/{id}/coverage?days=          → The exact gaps and single-source spans ahead
    GET    /api/schedules/{id}/materialize?start=&end= → Who is on call over a horizon, as intervals
    GET    /api/schedules/{id}/calendar?days=&user_id= → The same as an iCalendar (RFC 5545), one person's or everyone's

Writes take effect at the platform clock's now: the past keeps the definition
it was resolved with (plan D11, D19), so no caller can rewrite who was on call.
Writes need an owner or admin of the organization the request acts in, and an
organization key additionally needs the write scope (a role check does not
read a key's scopes); reads need membership and, for a key, the read scope.
A shift hand-off (take, swap) is also open to any member for a shift of their
own: the person giving a shift away, or either side of a swap.

A schedule of another organization answers 404, as one that does not exist —
the scoped managers make it unreachable. Refusals are the unified error body:
a definition that cannot be resolved 400 (:class:`ScheduleRefused`), a write
that would leave a published schedule with nobody on call 409 with the first
gap in ``errors.coverage_gap`` (:class:`CoverageGap`), an override sharing an
instant with another 409 (``IntervalConflictError``), a second schedule of
one name 409 (:class:`ScheduleConflict`). The verbs are
:mod:`services.hyperpager.schedules`; resolution is :mod:`services.hyperpager.oncall`.
"""

from datetime import date, datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.civil import CalendarRangeError, TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgService, request_org_roles
from hyperdjango.response import Response
from hyperdjango.rest import CursorPagination
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.windows import MINUTES_PER_WEEK
from services.hyperpager.ical import CONTENT_TYPE as ICAL_CONTENT_TYPE
from services.hyperpager.ical import schedule_calendar
from services.hyperpager.lookup import on_call
from services.hyperpager.models.schedules import (
    COVERAGE_DAYS_MAX,
    MAX_BOUNDARIES_PER_TURN,
    MAX_HANDOFFS_PER_DAY,
    MAX_LAYER_MEMBERS,
    MAX_RESTRICTIONS,
    SCHEDULE_DESCRIPTION_MAX,
    SCHEDULE_NAME_MAX,
    ZONE_KEY_MAX,
    Override,
    Schedule,
    ScheduleLayer,
)
from services.hyperpager.models.teams import Team
from services.hyperpager.oncall import (
    Cover,
    CoverageReport,
    OnCall,
    Rotation,
    Span,
    ahead,
    coverage,
    horizon,
    load_definition,
    materialize,
)
from services.hyperpager.schedules import (
    LayerSpec,
    ScheduleNotFound,
    ScheduleRefused,
    Shift,
    add_override,
    cancel_override,
    checked_layer,
    create_schedule,
    end_layer,
    instant,
    preview_layer,
    publish,
    put_layer,
    swap_shifts,
    take_shift,
)

SCOPE_READ = "pager.schedules.read"
"""The scope an organization key needs to read schedules."""

SCOPE_WRITE = "pager.schedules.write"
"""The scope an organization key needs to change them."""

WRITER_ROLES = ("owner", "admin")
"""The organization roles that may change a schedule."""

CALENDAR_DAYS = 28
"""How far ahead a calendar export reaches when the caller does not say."""

DEFAULT_HORIZON_DAYS = 7
"""How far ahead a read looks when the caller does not say."""

PAGE_SIZE = 50

_SCHEDULE_ID_MAX = row_id_ceiling(Schedule)
_TEAM_ID_MAX = row_id_ceiling(Team)
_USER_ID_MAX = row_id_ceiling(User)


# ── Bodies and queries ───────────────────────────────────────────────────────


class ScheduleIn(BaseModel):
    """A new schedule: a name, the zone its pages are shown in, an owner team."""

    # Stored exactly as sent: a name read back is the name written (claim I12).
    name: str = VField(min_length=1, max_length=SCHEDULE_NAME_MAX)
    zone: str = VField(min_length=1, max_length=ZONE_KEY_MAX)
    description: str = VField(default="", max_length=SCHEDULE_DESCRIPTION_MAX)
    team_id: int | None = VField(default=None, ge=1, le=_TEAM_ID_MAX)


class RestrictionIn(BaseModel):
    """One span of the local week (Monday 00:00 = minute 0) the layer applies in."""

    start_minute: int = VField(ge=0, le=MINUTES_PER_WEEK - 1)
    end_minute: int = VField(ge=0, le=MINUTES_PER_WEEK - 1)


class LayerIn(BaseModel):
    """One layer definition (:class:`services.hyperpager.schedules.LayerSpec`)."""

    zone: str = VField(min_length=1, max_length=ZONE_KEY_MAX)
    start_date: date
    handoff_minutes: list[int] = VField(min_length=1, max_length=MAX_HANDOFFS_PER_DAY)
    member_user_ids: list[int] = VField(min_length=1, max_length=MAX_LAYER_MEMBERS)
    name: str = VField(default="", max_length=SCHEDULE_NAME_MAX)
    start_index: int = VField(default=0, ge=0, le=MAX_HANDOFFS_PER_DAY - 1)
    boundaries_per_turn: int = VField(default=1, ge=1, le=MAX_BOUNDARIES_PER_TURN)
    restrictions: list[RestrictionIn] = VField(
        default_factory=list, max_length=MAX_RESTRICTIONS
    )


class OverrideIn(BaseModel):
    """``user_id`` on call for ``[valid_from, valid_until)`` (zoned instants)."""

    user_id: int = VField(ge=1, le=_USER_ID_MAX)
    valid_from: datetime
    valid_until: datetime


class TakeShiftIn(BaseModel):
    """``to_user_id`` covers ``from_user_id``'s shift ``[start, end)``."""

    from_user_id: int = VField(ge=1, le=_USER_ID_MAX)
    to_user_id: int = VField(ge=1, le=_USER_ID_MAX)
    start: datetime
    end: datetime


class ShiftIn(BaseModel):
    """``user_id``'s shift ``[start, end)``."""

    user_id: int = VField(ge=1, le=_USER_ID_MAX)
    start: datetime
    end: datetime


class SwapShiftsIn(BaseModel):
    """Two people trade the two shifts."""

    first: ShiftIn
    second: ShiftIn


class PublishIn(BaseModel):
    """How many days ahead must always be covered; 0 makes a draft."""

    coverage_days: int = VField(ge=0, le=COVERAGE_DAYS_MAX)


class HorizonQuery(QueryParams):
    """``days`` ahead of now."""

    days: int = VField(default=DEFAULT_HORIZON_DAYS, ge=1, le=COVERAGE_DAYS_MAX)


class InstantQuery(QueryParams):
    """One zoned instant; now when absent."""

    at: datetime | None = None


class CalendarQuery(QueryParams):
    """``days`` from the start of today (UTC); ``user_id``'s shifts only, or
    everyone's."""

    days: int = VField(default=CALENDAR_DAYS, ge=1, le=COVERAGE_DAYS_MAX)
    user_id: int | None = VField(default=None, ge=1, le=_USER_ID_MAX)


class WindowQuery(QueryParams):
    """``[start, end)``; now and :data:`DEFAULT_HORIZON_DAYS` later when absent."""

    start: datetime | None = None
    end: datetime | None = None


# ── JSON shapes ──────────────────────────────────────────────────────────────


def schedule_json(schedule: Schedule) -> JSONObject:
    return {
        "id": schedule.id,
        "name": schedule.name,
        "description": schedule.description,
        "zone": schedule.zone,
        "team_id": schedule.team_id,
        "version": schedule.version,
        "coverage_days": schedule.coverage_days,
        "published": schedule.coverage_days > 0,
    }


def _until(value: datetime | None) -> JSONValue:
    return None if value is None else format_datetime(value)


def rotation_json(rotation: Rotation) -> JSONObject:
    return {
        "position": rotation.position,
        "name": rotation.name,
        "zone": rotation.zone,
        "start_date": rotation.start_date.isoformat(),
        "start_index": rotation.start_index,
        "boundaries_per_turn": rotation.boundaries_per_turn,
        "handoff_minutes": list(rotation.handoffs),
        "member_user_ids": list(rotation.members),
        "restrictions": [
            {"start_minute": start, "end_minute": end}
            for start, end in rotation.restrictions
        ],
        "valid_from": format_datetime(rotation.valid_from),
        "valid_until": _until(rotation.valid_until),
    }


def layer_json(layer: ScheduleLayer, spec: LayerSpec) -> JSONObject:
    """A written layer version; ``spec`` is the definition as stored
    (:func:`~services.hyperpager.schedules.checked_layer`), so the answer is
    what a read of the schedule gives back."""
    return {
        "id": layer.id,
        "position": layer.position,
        "name": layer.name,
        "zone": layer.zone,
        "start_date": layer.start_date.isoformat(),
        "start_index": layer.start_index,
        "boundaries_per_turn": layer.boundaries_per_turn,
        "handoff_minutes": list(spec.handoff_minutes),
        "member_user_ids": list(spec.member_user_ids),
        "restrictions": [
            {"start_minute": start, "end_minute": end}
            for start, end in spec.restrictions
        ],
        "valid_from": format_datetime(layer.valid_from),
        "valid_until": _until(layer.valid_until),
    }


def override_json(override: Override) -> JSONObject:
    return {
        "id": override.id,
        "user_id": override.user_id,
        "valid_from": format_datetime(override.valid_from),
        "valid_until": _until(override.valid_until),
    }


def layer_spec(body: LayerIn) -> LayerSpec:
    """The writer's definition of a layer from its request body."""
    return LayerSpec(
        zone=body.zone,
        start_date=body.start_date,
        handoff_minutes=tuple(body.handoff_minutes),
        member_user_ids=tuple(body.member_user_ids),
        name=body.name,
        start_index=body.start_index,
        boundaries_per_turn=body.boundaries_per_turn,
        restrictions=tuple(
            (span.start_minute, span.end_minute) for span in body.restrictions
        ),
    )


def span_json(span: Span) -> JSONObject:
    return {"start": format_datetime(span.start), "end": format_datetime(span.end)}


def cover_json(cover: Cover) -> JSONObject:
    return {
        "user_id": cover.user_id,
        "start": format_datetime(cover.start),
        "end": format_datetime(cover.end),
        "kind": cover.kind.value,
        "position": cover.position,
    }


def on_call_json(on_call: OnCall | None) -> JSONValue:
    if on_call is None:
        return None
    return {
        "user_id": on_call.user_id,
        "kind": on_call.kind.value,
        "position": on_call.position,
    }


def _spans(spans: tuple[Span, ...]) -> list[JSONValue]:
    return [
        {"start": format_datetime(span.start), "end": format_datetime(span.end)}
        for span in spans
    ]


def report_json(report: CoverageReport) -> JSONObject:
    return {
        "start": format_datetime(report.start),
        "end": format_datetime(report.end),
        "covered": report.covered,
        "gaps": _spans(report.gaps),
        "thin": _spans(report.thin),
    }


# ── Readers ──────────────────────────────────────────────────────────────────


async def _found(schedule_id: int) -> Schedule:
    """The acting organization's schedule ``schedule_id``, or 404 — another
    organization's is unreachable through the scoped manager, so it is
    indistinguishable from one that does not exist."""
    if not 1 <= schedule_id <= _SCHEDULE_ID_MAX:
        raise ScheduleRefused(
            f"schedule id must be between 1 and {_SCHEDULE_ID_MAX}, got {schedule_id}"
        )
    schedule = await Schedule.objects.using(get_db()).filter(id=schedule_id).first()
    if schedule is None:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    return schedule


def _window(query: WindowQuery) -> tuple[datetime, datetime]:
    """The query's horizon, checked before anything is read: a reversed or
    over-long one is the resolver's own reason (``oncall.horizon``), as the
    400 — never a range PostgreSQL refuses mid-query."""
    start = instant(query.start, "start")
    end = (
        ahead(start, timedelta(days=DEFAULT_HORIZON_DAYS))
        if query.end is None
        else instant(query.end, "end")
    )
    try:
        return horizon(start, end)
    except ValueError as exc:
        raise ScheduleRefused(str(exc)) from None


# ── Routes ───────────────────────────────────────────────────────────────────


def install_schedule_routes(app: HyperApp, orgs: OrgService) -> None:
    """Register the schedule routes on ``app``; ``orgs`` is the installed
    organization service the writer checks membership through."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_READ))
    writers = (
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
        Require.org_scope(SCOPE_WRITE),
    )
    handoff = (Require.org_member(), Require.org_scope(SCOPE_WRITE))

    @app.post("/api/schedules")
    @guard(*writers)
    async def api_create_schedule(request, body: ScheduleIn):
        """Create an empty, draft schedule in the organization."""
        schedule = await create_schedule(
            name=body.name,
            zone=body.zone,
            description=body.description,
            team_id=body.team_id,
            db=get_db(),
        )
        return Response.json(schedule_json(schedule), status=201)

    @app.get("/api/schedules")
    @guard(*readers)
    async def api_list_schedules(request):
        """The organization's schedules, newest first, a cursor page at a time."""
        paginator = CursorPagination()
        paginator.page_size = PAGE_SIZE
        paginator.ordering = "-id"
        page = await paginator.paginate_queryset(
            Schedule.objects.using(get_db()), request
        )
        return paginator.get_paginated_response([schedule_json(s) for s in page])

    @app.get("/api/schedules/{schedule_id:int}")
    @guard(*readers)
    async def api_schedule(request, schedule_id: int, query: HorizonQuery):
        """One schedule, with every layer version and override that shares an
        instant with the next ``days`` days — what the coming on-call is
        resolved from."""
        schedule = await _found(schedule_id)
        now = utc_now()
        definition = await load_definition(
            schedule.id, now, now + timedelta(days=query.days), db=get_db()
        )
        body = schedule_json(schedule)
        body["layers"] = [rotation_json(r) for r in definition.rotations]
        body["overrides"] = [
            {
                "user_id": cover.user_id,
                "valid_from": format_datetime(cover.start),
                "valid_until": format_datetime(cover.end),
            }
            for cover in definition.overrides
        ]
        return Response.json(body)

    @app.put("/api/schedules/{schedule_id:int}/layers/{position:int}")
    @guard(*writers)
    async def api_put_layer(request, schedule_id: int, position: int, body: LayerIn):
        """Make the definition the layer at ``position`` from now on; the one
        in force there ends now (refused 409 when a published schedule would
        be left with a gap)."""
        # The answer is the definition as stored (handoffs and spans in the
        # order a read gives them back), not as the request named it.
        spec = checked_layer(layer_spec(body))
        layer = await put_layer(
            schedule_id, position, spec, orgs=orgs, by=request.user.id, db=get_db()
        )
        return Response.json(layer_json(layer, spec))

    @app.post("/api/schedules/{schedule_id:int}/layers/{position:int}/preview")
    @guard(*writers)
    async def api_preview_layer(
        request, schedule_id: int, position: int, body: LayerIn, query: HorizonQuery
    ):
        """What the schedule would be with this layer at ``position`` from now,
        over the next ``days`` days — written nowhere: who is on call, the gaps,
        the single-source spans, and whether a published schedule would refuse
        the save."""
        preview = await preview_layer(
            schedule_id, position, layer_spec(body), days=query.days, db=get_db()
        )
        return Response.json(
            {
                "covers": [cover_json(c) for c in preview.covers],
                "gaps": [span_json(g) for g in preview.report.gaps],
                "thin": [span_json(t) for t in preview.report.thin],
                "would_refuse": preview.would_refuse,
            }
        )

    @app.delete("/api/schedules/{schedule_id:int}/layers/{position:int}")
    @guard(*writers)
    async def api_end_layer(request, schedule_id: int, position: int):
        """End the definition in force at ``position`` now (404 when none is)."""
        ended = await end_layer(schedule_id, position, by=request.user.id, db=get_db())
        if ended is None:
            raise ScheduleNotFound(
                f"no layer is in force at position {position} of schedule {schedule_id}"
            )
        return Response.json(
            {
                "id": ended.id,
                "position": ended.position,
                "valid_from": format_datetime(ended.valid_from),
                "valid_until": _until(ended.valid_until),
            }
        )

    @app.post("/api/schedules/{schedule_id:int}/overrides")
    @guard(*writers)
    async def api_add_override(request, schedule_id: int, body: OverrideIn):
        """Put ``user_id`` on call for the interval, over every layer."""
        override = await add_override(
            schedule_id,
            body.user_id,
            valid_from=body.valid_from,
            valid_until=body.valid_until,
            orgs=orgs,
            by=request.user.id,
            db=get_db(),
        )
        return Response.json(override_json(override), status=201)

    @app.get("/api/schedules/{schedule_id:int}/overrides")
    @guard(*readers)
    async def api_overrides(request, schedule_id: int, query: WindowQuery):
        """The schedule's overrides that share an instant with ``[start,
        end)`` (now and a week on), earliest first, a cursor page at a time."""
        schedule = await _found(schedule_id)
        start, end = _window(query)
        paginator = CursorPagination()
        paginator.page_size = PAGE_SIZE
        paginator.ordering = "valid_from"
        page = await paginator.paginate_queryset(
            Override.objects.using(get_db())
            .filter(schedule_id=schedule.id)
            .overlapping(start, end),
            request,
        )
        return paginator.get_paginated_response([override_json(o) for o in page])

    @app.delete("/api/schedules/{schedule_id:int}/overrides/{override_id:int}")
    @guard(*writers)
    async def api_cancel_override(request, schedule_id: int, override_id: int):
        """Cancel an override: one in force stops covering now, one not begun
        never does (both stay on the record)."""
        cancelled = await cancel_override(
            schedule_id, override_id, by=request.user.id, db=get_db()
        )
        return Response.json(override_json(cancelled))

    def require_party(request, *user_ids: int) -> None:
        """A writer hands off anybody's shift; any other member only their
        own (403 otherwise)."""
        if request_org_roles(request) & frozenset(WRITER_ROLES):
            return
        if request.user.id not in user_ids:
            raise HTTPException(
                403, "Only the person whose shift it is, or an owner or admin"
            )

    @app.post("/api/schedules/{schedule_id:int}/shifts/take")
    @guard(*handoff)
    async def api_take_shift(request, schedule_id: int, body: TakeShiftIn):
        """``to_user_id`` takes ``from_user_id``'s shift — refused unless
        ``from_user_id`` is on call for all of it."""
        require_party(request, body.from_user_id)
        taken = await take_shift(
            schedule_id,
            Shift(body.from_user_id, body.start, body.end),
            body.to_user_id,
            orgs=orgs,
            by=request.user.id,
            db=get_db(),
        )
        return Response.json(override_json(taken), status=201)

    @app.post("/api/schedules/{schedule_id:int}/shifts/swap")
    @guard(*handoff)
    async def api_swap_shifts(request, schedule_id: int, body: SwapShiftsIn):
        """The two people trade shifts — both hand-offs or neither."""
        require_party(request, body.first.user_id, body.second.user_id)
        covered_first, covered_second = await swap_shifts(
            schedule_id,
            Shift(body.first.user_id, body.first.start, body.first.end),
            Shift(body.second.user_id, body.second.start, body.second.end),
            orgs=orgs,
            by=request.user.id,
            db=get_db(),
        )
        return Response.json(
            {
                "first": override_json(covered_first),
                "second": override_json(covered_second),
            },
            status=201,
        )

    @app.post("/api/schedules/{schedule_id:int}/publish")
    @guard(*writers)
    async def api_publish(request, schedule_id: int, body: PublishIn):
        """Require every instant of the next ``coverage_days`` days covered,
        from now on (409 naming the first gap when it is not); 0 makes the
        schedule a draft again."""
        report = await publish(schedule_id, body.coverage_days, db=get_db())
        return Response.json(
            {
                "id": schedule_id,
                "coverage_days": body.coverage_days,
                "coverage": None if report is None else report_json(report),
            }
        )

    @app.get("/api/schedules/{schedule_id:int}/oncall")
    @guard(*readers)
    async def api_on_call(request, schedule_id: int, query: InstantQuery):
        """Who is on call at ``at`` (now), and the layer or override that put
        them there; ``on_call`` is null when nobody is. ``version`` is the
        schedule's version the answer was resolved at — the one committed when
        the lookup ran, or a later one (:mod:`services.hyperpager.lookup`)."""
        answer = await on_call(schedule_id, query.at, db=get_db())
        return Response.json(
            {
                "schedule_id": answer.schedule_id,
                "version": answer.version,
                "at": format_datetime(answer.at),
                "on_call": on_call_json(answer.on_call),
            }
        )

    @app.get("/api/schedules/{schedule_id:int}/coverage")
    @guard(*readers)
    async def api_coverage(request, schedule_id: int, query: HorizonQuery):
        """The exact gaps and single-source spans of the next ``days`` days."""
        schedule = await _found(schedule_id)
        now = utc_now()
        end = now + timedelta(days=query.days)
        definition = await load_definition(schedule.id, now, end, db=get_db())
        return Response.json(report_json(coverage(definition, now, end)))

    @app.get("/api/schedules/{schedule_id:int}/calendar")
    @guard(*readers)
    async def api_calendar(request, schedule_id: int, query: CalendarQuery):
        """Who is on call from the start of today (UTC) for ``days``, as an
        iCalendar a calendar application reads — one VEVENT per interval,
        ``user_id``'s alone when given."""
        schedule = await _found(schedule_id)
        now = utc_now()
        start = utc_truncate(now, TruncUnit.DAY)
        end = start + timedelta(days=query.days)
        definition = await load_definition(schedule.id, start, end, db=get_db())
        try:
            covers = materialize(definition, start, end)
        except CalendarRangeError as exc:
            raise ScheduleRefused(str(exc)) from None
        if query.user_id is not None:
            covers = [c for c in covers if c.user_id == query.user_id]
        people = sorted({c.user_id for c in covers})
        names = {
            u.id: u.username
            for u in await User.objects.using(get_db())
            .filter(id__in=people)
            .only("id", "username")
            .all()
        }
        return Response(
            body=schedule_calendar(schedule, covers, names, at=now),
            content_type=ICAL_CONTENT_TYPE,
        )

    @app.get("/api/schedules/{schedule_id:int}/materialize")
    @guard(*readers)
    async def api_materialize(request, schedule_id: int, query: WindowQuery):
        """Who is on call over ``[start, end)``, as sorted intervals; an
        instant in none of them is a gap."""
        schedule = await _found(schedule_id)
        start, end = _window(query)
        definition = await load_definition(schedule.id, start, end, db=get_db())
        try:
            covers = materialize(definition, start, end)
        except CalendarRangeError as exc:
            # A layer's zone reads the horizon outside years 1..9999.
            raise ScheduleRefused(str(exc)) from None
        return Response.json(
            {
                "schedule_id": schedule.id,
                "version": schedule.version,
                "start": format_datetime(start),
                "end": format_datetime(end),
                "covers": [cover_json(c) for c in covers],
            }
        )


__all__ = [
    "SCOPE_READ",
    "SCOPE_WRITE",
    "WRITER_ROLES",
    "install_schedule_routes",
]
