"""Who is on call — now and next — and a person's own shifts (plan row D4).

    GET /oncall      → Every schedule (grouped by its team) with who is on call now and who is next; every service with who it pages first now
    GET /oncall/me   → The signed-in person's shifts over the next two weeks, every schedule, and the calendar link for each

Every answer is the exact resolver's: a schedule's now and next are the
first two intervals of ``oncall.materialize`` over the coming week; a
service's first page is ``escalation_api.service_on_call`` — the engine's
own target resolution. Nothing here keeps a copy of who is on call.
"""

from collections.abc import Callable
from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.civil import CalendarRangeError
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.escalation_api import service_on_call
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.models.teams import Team
from services.hyperpager.oncall import Cover, load_definition, materialize

NEXT_HORIZON = timedelta(days=7)
"""How far ahead "next" looks."""
MY_SHIFTS_HORIZON = timedelta(days=14)
"""How far ahead a person's own shifts are listed."""
SCHEDULES_MAX = 200
SERVICES_MAX = 200


def _cover_json(cover: Cover, names: dict[int, str]) -> JSONObject:
    return {
        "user_id": cover.user_id,
        "name": names.get(cover.user_id, f"user {cover.user_id}"),
        "start": format_datetime(cover.start),
        "end": format_datetime(cover.end),
        "kind": cover.kind.value,
    }


async def _layout(
    schedule: Schedule, start: datetime, end: datetime, db: Database
) -> list[Cover]:
    """The schedule's intervals over ``[start, end)``; none when a layer's zone
    cannot read that horizon (years past 9999)."""
    definition = await load_definition(schedule.id, start, end, db=db)
    try:
        return materialize(definition, start, end)
    except CalendarRangeError:
        return []


async def _names(user_ids: set[int], db: Database) -> dict[int, str]:
    return {
        u.id: u.username
        for u in await User.objects.using(db)
        .filter(id__in=sorted(user_ids))
        .only("id", "username")
        .all()
    }


async def overview(db: Database, *, at: datetime | None = None) -> JSONObject:
    """Every schedule's now and next, grouped by team, and every service's
    first page now — as plain values."""
    now = at if at is not None else utc_now()
    schedules = (
        await Schedule.objects.using(db).order_by("name").limit(SCHEDULES_MAX).all()
    )
    teams = {
        t.id: t.name for t in await Team.objects.using(db).only("id", "name").all()
    }
    laid: list[tuple[Schedule, list[Cover]]] = []
    people: set[int] = set()
    for schedule in schedules:
        covers = await _layout(schedule, now, now + NEXT_HORIZON, db)
        laid.append((schedule, covers[:2]))
        people |= {c.user_id for c in covers[:2]}
    services = (
        await PagerService.objects.using(db).order_by("name").limit(SERVICES_MAX).all()
    )
    paged: list[tuple[PagerService, list[int]]] = []
    for service in services:
        first = await service_on_call(service.id, now, db=db)
        ids = [
            entry["user_id"]
            for entry in first["paged"]
            if isinstance(entry, dict) and isinstance(entry["user_id"], int)
        ]
        paged.append((service, ids))
        people |= set(ids)
    names = await _names(people, db)
    groups: dict[str, list[JSONObject]] = {}
    for schedule, covers in laid:
        team = teams.get(schedule.team_id, "") if schedule.team_id is not None else ""
        current = covers[0] if covers and covers[0].start <= now else None
        upcoming = [c for c in covers if c is not current]
        groups.setdefault(team or "No team", []).append(
            {
                "id": schedule.id,
                "name": schedule.name,
                "now": None if current is None else _cover_json(current, names),
                "next": None if not upcoming else _cover_json(upcoming[0], names),
            }
        )
    return {
        "at": format_datetime(now),
        "teams": [
            {"name": team, "schedules": entries}
            for team, entries in sorted(groups.items())
        ],
        "services": [
            {
                "id": service.id,
                "name": service.name,
                "has_policy": service.escalation_policy_id is not None,
                "paged": [names.get(i, f"user {i}") for i in ids],
            }
            for service, ids in paged
        ],
    }


async def my_shifts(
    user_id: int, db: Database, *, at: datetime | None = None
) -> JSONObject:
    """``user_id``'s intervals on every schedule over the next two weeks."""
    now = at if at is not None else utc_now()
    end = now + MY_SHIFTS_HORIZON
    shifts: list[tuple[datetime, JSONObject]] = []
    on_call_now: list[str] = []
    for schedule in (
        await Schedule.objects.using(db).order_by("name").limit(SCHEDULES_MAX).all()
    ):
        for cover in await _layout(schedule, now, end, db):
            if cover.user_id != user_id:
                continue
            if cover.start <= now < cover.end:
                on_call_now.append(schedule.name)
            shifts.append(
                (
                    cover.start,
                    {
                        "schedule_id": schedule.id,
                        "schedule": schedule.name,
                        "start": format_datetime(cover.start),
                        "end": format_datetime(cover.end),
                        "kind": cover.kind.value,
                    },
                )
            )
    shifts.sort(key=_by_start)
    return {
        "at": format_datetime(now),
        "until": format_datetime(end),
        "on_call_now": on_call_now,
        "shifts": [entry for _start, entry in shifts],
    }


def _by_start(entry: tuple[datetime, JSONObject]) -> datetime:
    return entry[0]


def install_oncall_pages(app: HyperApp, render: Callable[..., Response]) -> None:
    """Register the on-call pages; ``render(request, template, ctx)`` is the
    service's page renderer."""
    members = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )

    @app.get("/oncall")
    @guard(*members)
    async def oncall_page(request):
        """Who is on call now and next, per team and per service."""
        return render(request, "oncall.html", await overview(get_db()))

    @app.get("/oncall/me")
    @guard(*members)
    async def my_shifts_page(request):
        """The signed-in person's shifts over the next two weeks."""
        context = await my_shifts(request.user.id, get_db())
        context["user_id"] = request.user.id
        return render(request, "my_shifts.html", context)


__all__ = ["install_oncall_pages", "my_shifts", "overview"]
