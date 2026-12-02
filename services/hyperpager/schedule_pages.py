"""The schedule pages (plan row D3).

    GET /schedules        → The organization's schedules
    GET /schedules/{id}   → One schedule's editor: its layers in force, a layer
                            form with a preview of the coming weeks (the exact
                            checker's intervals, its gaps highlighted, and
                            whether a published schedule would refuse the
                            save), and publish

The editor writes nothing itself: the preview is
``POST /api/schedules/{id}/layers/{position}/preview`` and the save is the
layer PUT — the schedule writer's verbs and refusals, the same as any
caller's (``static/schedule.js``).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs import MembershipState, OrgService, require_org_id
from hyperdjango.response import Response
from services.hyperpager.models.schedules import (
    COVERAGE_DAYS_MAX,
    MAX_LAYERS,
    SCHEDULE_NAME_MAX,
    Schedule,
)
from services.hyperpager.oncall import Rotation, load_definition
from services.hyperpager.schedule_api import rotation_json
from services.hyperpager.schedules import ScheduleNotFound

SCHEDULES_MAX = 200
MEMBERS_MAX = 500
"""The most members the editor offers by name (the first, by account id)."""
_LOOK_AHEAD = timedelta(days=1)
"""A layer version starting within a day is shown as the one in force."""
_SCHEDULE_ID_MAX = row_id_ceiling(Schedule)


@dataclass(frozen=True, slots=True)
class EditorLayer:
    """One layer in force, as the editor shows it; ``json`` is its definition
    for the form (``schedule_api.rotation_json``)."""

    position: int
    name: str
    zone: str
    start_date: str
    handoffs: list[str]
    boundaries_per_turn: int
    members: list[str]
    restricted: bool
    json: str


def _clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def install_schedule_pages(
    app: HyperApp, render: Callable[..., Response], orgs: OrgService
) -> None:
    """Register the schedule pages; ``render(request, template, ctx)`` is the
    service's page renderer, ``orgs`` where the member names come from."""
    members = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )

    @app.get("/schedules")
    @guard(*members)
    async def schedules_page(request):
        """The organization's schedules."""
        listed = (
            await Schedule.objects.using(get_db())
            .order_by("name")
            .limit(SCHEDULES_MAX)
            .all()
        )
        return render(
            request,
            "schedules.html",
            {
                "schedules": [
                    {
                        "id": s.id,
                        "name": s.name,
                        "zone": s.zone,
                        "coverage_days": s.coverage_days,
                    }
                    for s in listed
                ]
            },
        )

    @app.get("/schedules/{schedule_id:int}")
    @guard(*members)
    async def schedule_editor(request, schedule_id: int):
        """One schedule's editor."""
        db = get_db()
        schedule = None
        if 1 <= schedule_id <= _SCHEDULE_ID_MAX:
            schedule = await Schedule.objects.using(db).filter(id=schedule_id).first()
        if schedule is None:
            raise ScheduleNotFound(f"no schedule {schedule_id}")
        now = utc_now()
        definition = await load_definition(schedule.id, now, now + _LOOK_AHEAD, db=db)
        roster = await orgs.roster(
            require_org_id(),
            state=MembershipState.ACTIVE,
            limit=MEMBERS_MAX,
            with_email=False,
        )
        names = {entry.user_id: entry.username for entry in roster.items}
        missing = sorted(
            {u for r in definition.rotations for u in r.members} - set(names)
        )
        if missing:
            names |= {
                u.id: u.username
                for u in await User.objects.using(db)
                .filter(id__in=missing)
                .only("id", "username")
                .all()
            }
        in_force: dict[int, EditorLayer] = {}
        for rotation in sorted(definition.rotations, key=_by_start):
            in_force[rotation.position] = EditorLayer(
                position=rotation.position,
                name=rotation.name,
                zone=rotation.zone,
                start_date=rotation.start_date.isoformat(),
                handoffs=[_clock(m) for m in rotation.handoffs],
                boundaries_per_turn=rotation.boundaries_per_turn,
                members=[names.get(u, f"user {u}") for u in rotation.members],
                restricted=bool(rotation.restrictions),
                json=fast_json_dumps(rotation_json(rotation)).decode(),
            )
        return render(
            request,
            "schedule_editor.html",
            {
                "schedule": {
                    "id": schedule.id,
                    "name": schedule.name,
                    "zone": schedule.zone,
                    "version": schedule.version,
                    "coverage_days": schedule.coverage_days,
                },
                "layers": [in_force[p] for p in sorted(in_force)],
                "positions": list(range(MAX_LAYERS)),
                "members": [{"id": i, "name": n} for i, n in sorted(names.items())],
                "name_max": SCHEDULE_NAME_MAX,
                "coverage_max": COVERAGE_DAYS_MAX,
            },
        )


def _by_start(rotation: Rotation) -> datetime:
    return rotation.valid_from


__all__ = ["install_schedule_pages"]
