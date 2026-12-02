"""The incident detail page (plan row D2).

    GET /incidents/{id}   → One incident: its actions, its timeline, its alerts, its responders

The timeline is every move (``IncidentTransition``), every page
(``Page``), every message a page sent (``MessageDelivery``, found by the
page's idempotency-key prefix ``page:<id>:`` — ``paging._key``) and every
note (``IncidentNote``), in time order. Responders are the people paged,
each with how their newest message stands. The actions — acknowledge,
resolve, snooze, reassign, write a note — post to the incident API
(``incidents_api``), the same verbs and audit as any caller
(``static/incident.js``); the page reloads itself when the incident moves
(the dashboard's live stream).

Tenancy is the scoped managers': an incident of another organization is the
404 page a missing one is.
"""

from collections.abc import Callable
from datetime import datetime

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.messaging import MessageDelivery
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import MembershipState, OrgService, require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.incidents import SNOOZE_MAX, IncidentNotFound
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation_runs import Page
from services.hyperpager.models.events import Alert
from services.hyperpager.models.incidents import (
    NOTE_MAX,
    Incident,
    IncidentNote,
    IncidentTransition,
)

TIMELINE_PAGES_MAX = 100
"""The most pages (and their messages) one detail page lays out."""
ALERTS_MAX = 200
MOVES_MAX = 500
NOTES_MAX = 500
REASSIGN_CHOICES_MAX = 200
"""The most members the reassign choice lists (the first, by account id)."""

_INCIDENT_ID_MAX = row_id_ceiling(Incident)


def _entry(at: datetime, kind: str, text: str) -> tuple[datetime, JSONObject]:
    return at, {"at": format_datetime(at), "kind": kind, "text": text}


async def detail(incident: Incident, db: Database) -> JSONObject:
    """Everything the page shows, as plain values."""
    moves = (
        await IncidentTransition.objects.using(db)
        .filter(incident_id=incident.id)
        .order_by("seq")
        .limit(MOVES_MAX)
        .all()
    )
    pages = (
        await Page.objects.using(db)
        .filter(incident_id=incident.id)
        .order_by("at", "id")
        .limit(TIMELINE_PAGES_MAX)
        .all()
    )
    notes = (
        await IncidentNote.objects.using(db)
        .filter(incident_id=incident.id)
        .order_by("at", "id")
        .limit(NOTES_MAX)
        .all()
    )
    alerts = (
        await Alert.objects.using(db)
        .filter(incident_id=incident.id)
        .order_by("id")
        .limit(ALERTS_MAX)
        .all()
    )
    deliveries: dict[int, list[MessageDelivery]] = {}
    for page in pages:
        deliveries[page.id] = (
            await MessageDelivery.objects.using(db)
            .filter(idempotency_key__startswith=f"page:{page.id}:")
            .order_by("created_at", "id")
            .all()
        )
    people = (
        {m.actor_id for m in moves if m.actor_id is not None}
        | {p.user_id for p in pages}
        | {n.author_id for n in notes if n.author_id is not None}
    )
    names = {
        u.id: u.username
        for u in await User.objects.using(db)
        .filter(id__in=sorted(people))
        .only("id", "username")
        .all()
    }
    service = (
        await PagerService.objects.using(db).filter(id=incident.service_id).first()
    )

    def who(user_id: int | None) -> str:
        if user_id is None:
            return "the system"
        return names.get(user_id, f"user {user_id}")

    timeline: list[tuple[datetime, JSONObject]] = []
    for move in moves:
        before = "opened" if move.from_state is None else move.from_state.value
        timeline.append(
            _entry(
                move.at,
                "move",
                f"{before} → {move.to_state.value} ({move.cause.value}) by "
                f"{who(move.actor_id)}",
            )
        )
    responders: dict[int, JSONObject] = {}
    for page in pages:
        timeline.append(
            _entry(
                page.at,
                "page",
                f"paged {who(page.user_id)} (step {page.step}, level {page.level})",
            )
        )
        sent = deliveries[page.id]
        for message in sent:
            timeline.append(
                _entry(
                    message.updated_at,
                    "message",
                    f"to {who(page.user_id)} via {message.channel}: "
                    f"{message.state.value} after {message.attempts} attempt(s)",
                )
            )
        responders[page.user_id] = {
            "name": who(page.user_id),
            "paged_at": format_datetime(page.at),
            "message": sent[-1].state.value if sent else "inbox only",
        }
    for note in notes:
        timeline.append(_entry(note.at, "note", f"{who(note.author_id)}: {note.body}"))
    timeline.sort(key=_by_instant)
    return {
        "incident": {
            "id": incident.id,
            "title": incident.title,
            "state": incident.state.value,
            "urgency": incident.urgency.value,
            "service": service.name if service is not None else "",
            "alert_count": incident.alert_count,
            "triggered_at": format_datetime(incident.triggered_at),
        },
        "timeline": [entry for _at, entry in timeline],
        "responders": list(responders.values()),
        "alerts": [
            {
                "id": a.id,
                "summary": a.summary,
                "source": a.source,
                "state": a.state.value,
                "severity": "" if a.severity is None else a.severity.value,
                "events": a.event_count,
            }
            for a in alerts
        ],
    }


def _by_instant(entry: tuple[datetime, JSONObject]) -> datetime:
    return entry[0]


def install_incident_page(
    app: HyperApp, render: Callable[..., Response], orgs: OrgService
) -> None:
    """Register the detail page; ``render(request, template, ctx)`` is the
    service's page renderer, ``orgs`` the organization service the reassign
    choices are read from."""

    @app.get("/incidents/{incident_id:int}")
    @guard(
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )
    async def incident_page(request, incident_id: int):
        """One incident's page — the 404 page for one this organization does
        not have."""
        found = None
        if 1 <= incident_id <= _INCIDENT_ID_MAX:
            found = (
                await Incident.objects.using(get_db()).filter(id=incident_id).first()
            )
        if found is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        context = await detail(found, get_db())
        roster = await orgs.roster(
            require_org_id(),
            state=MembershipState.ACTIVE,
            limit=REASSIGN_CHOICES_MAX,
            with_email=False,
        )
        context["members"] = [
            {"id": entry.user_id, "name": entry.username} for entry in roster.items
        ]
        context["snooze_max_minutes"] = int(SNOOZE_MAX.total_seconds() // 60)
        context["note_max"] = NOTE_MAX
        return render(request, "incident_detail.html", context)


__all__ = ["detail", "install_incident_page"]
