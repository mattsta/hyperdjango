"""HTTP surface of incidents (plan row B3).

    GET  /api/incidents?service_id=&state=        → The organization's incidents (cursor pages)
    GET  /api/incidents/{id}                       → One incident, its alerts and its transitions
    GET  /api/incidents/{id}/explain               → Why: its event, incident and page decisions, with the rules in force then
    POST /api/incidents/{id}/acknowledge           → Acknowledge it (409 unless triggered)
    POST /api/incidents/{id}/resolve               → Resolve it (409 once resolved)
    POST /api/incidents/{id}/snooze                → Hold an acknowledged one for minutes, then trigger it again
    POST /api/incidents/{id}/reassign              → Page one member now (an acknowledged one triggers again)
    POST /api/incidents/{id}/notes                 → Write a note on its timeline (201)

Any member of the organization may acknowledge or resolve (an organization
key also needs ``pager.incidents.write``); every move is recorded with its
actor and cause (``services.hyperpager.incidents``). An incident of another
organization is the 404 a missing one is.
"""

from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.rest import CursorPagination
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.explain import explain_incident
from services.hyperpager.incidents import (
    MERGE_INCIDENTS_MAX,
    SNOOZE_MAX,
    AlertNotFound,
    IncidentNotFound,
    acknowledge,
    add_note,
    merge,
    move_alert,
    reassign,
    resolve,
    snooze,
)
from services.hyperpager.integration_api import alert_json
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import Alert
from services.hyperpager.models.incidents import (
    NOTE_MAX,
    Incident,
    IncidentNote,
    IncidentState,
    IncidentTransition,
)

SCOPE_INCIDENTS_READ = "pager.incidents.read"
SCOPE_INCIDENTS_WRITE = "pager.incidents.write"
PAGE_SIZE = 50
DETAIL_ALERTS_MAX = 200
DETAIL_TRANSITIONS_MAX = 500
DETAIL_NOTES_MAX = 500

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_INCIDENT_ID_MAX = row_id_ceiling(Incident)
_USER_ID_MAX = row_id_ceiling(User)
_ALERT_ID_MAX = row_id_ceiling(Alert)


class SnoozeIn(BaseModel):
    """Hold it this many minutes."""

    minutes: int = VField(ge=1, le=int(SNOOZE_MAX.total_seconds() // 60))


class ReassignIn(BaseModel):
    """The member it is handed to."""

    user_id: int = VField(ge=1, le=_USER_ID_MAX)


class MergeIn(BaseModel):
    """The incidents that are the same problem as this one."""

    incidents: list[int] = VField(min_length=1, max_length=MERGE_INCIDENTS_MAX)


class MoveIn(BaseModel):
    """Where the alert belongs: an open incident of its service, or null —
    an incident of its own."""

    incident_id: int | None = VField(default=None, ge=1, le=_INCIDENT_ID_MAX)


class NoteIn(BaseModel):
    """A note on the incident's timeline."""

    body: str = VField(min_length=1, max_length=NOTE_MAX)


def note_json(note: IncidentNote) -> JSONObject:
    return {
        "id": note.id,
        "author_id": note.author_id,
        "body": note.body,
        "at": format_datetime(note.at),
    }


class IncidentQuery(QueryParams):
    """GET /api/incidents — the filters; an empty value is no filter."""

    service_id: int | None = VField(default=None, ge=1, le=_SERVICE_ID_MAX)
    state: IncidentState | None = None


def _instant(value: datetime | None) -> JSONValue:
    return None if value is None else format_datetime(value)


def incident_json(incident: Incident) -> JSONObject:
    return {
        "id": incident.id,
        "service_id": incident.service_id,
        "title": incident.title,
        "state": incident.state.value,
        "urgency": incident.urgency.value,
        "seq": incident.seq,
        "alert_count": incident.alert_count,
        "triggered_at": format_datetime(incident.triggered_at),
        "acknowledged_at": _instant(incident.acknowledged_at),
        "acknowledged_by": incident.acknowledged_by,
        "resolved_at": _instant(incident.resolved_at),
        "resolved_by": incident.resolved_by,
        "snoozed_until": _instant(incident.snoozed_until),
    }


def transition_json(row: IncidentTransition) -> JSONObject:
    return {
        "seq": row.seq,
        "from": None if row.from_state is None else row.from_state.value,
        "to": row.to_state.value,
        "cause": row.cause.value,
        "actor_id": row.actor_id,
        "actor_via": row.actor_via,
        "at": format_datetime(row.at),
    }


def _bounded(incident_id: int) -> int:
    """A path id beyond the key column's range names no incident."""
    if not 1 <= incident_id <= _INCIDENT_ID_MAX:
        raise IncidentNotFound(f"no incident {incident_id}")
    return incident_id


async def _found(incident_id: int) -> Incident:
    _bounded(incident_id)
    incident = await Incident.objects.using(get_db()).filter(id=incident_id).first()
    if incident is None:
        raise IncidentNotFound(f"no incident {incident_id}")
    return incident


def install_incident_routes(app: HyperApp) -> None:
    """Register the incident routes on ``app``."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_READ))
    writers = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_WRITE))

    @app.get("/api/incidents")
    @guard(*readers)
    async def list_incidents(request, query: IncidentQuery):
        """The organization's incidents, newest first."""
        qs = Incident.objects.using(get_db())
        if query.service_id is not None:
            qs = qs.filter(service_id=query.service_id)
        if query.state is not None:
            qs = qs.filter(state=query.state)
        paginator = CursorPagination()
        paginator.page_size = PAGE_SIZE
        paginator.ordering = "-id"
        page = await paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response([incident_json(i) for i in page])

    @app.get("/api/incidents/{incident_id:int}/explain")
    @guard(*readers)
    async def incident_explain(request, incident_id: int):
        """Why the incident went as it did: its event's, its own and each
        page's decision, made again with the rules in force then
        (``services.hyperpager.explain``)."""
        incident = await _found(incident_id)
        return Response.json(
            await explain_incident(incident, get_db(), viewer_id=actor_of(request).id)
        )

    @app.get("/api/incidents/{incident_id:int}")
    @guard(*readers)
    async def incident_detail(request, incident_id: int):
        """One incident with its alerts and every move it made, in order."""
        incident = await _found(incident_id)
        alerts = (
            await Alert.objects.using(get_db())
            .filter(incident_id=incident.id)
            .order_by("id")
            .limit(DETAIL_ALERTS_MAX)
            .all()
        )
        moves = (
            await IncidentTransition.objects.using(get_db())
            .filter(incident_id=incident.id)
            .order_by("seq")
            .limit(DETAIL_TRANSITIONS_MAX)
            .all()
        )
        notes = (
            await IncidentNote.objects.using(get_db())
            .filter(incident_id=incident.id)
            .order_by("at", "id")
            .limit(DETAIL_NOTES_MAX)
            .all()
        )
        body = incident_json(incident)
        body["alerts"] = [alert_json(a) for a in alerts]
        body["transitions"] = [transition_json(m) for m in moves]
        body["notes"] = [note_json(n) for n in notes]
        return Response.json(body)

    @app.post("/api/incidents/{incident_id:int}/notes")
    @guard(*writers)
    async def note_incident(request, incident_id: int, body: NoteIn):
        """Write a note on the incident's timeline."""
        note = await add_note(
            _bounded(incident_id), body.body, by=actor_of(request), db=get_db()
        )
        return Response.json(note_json(note), status=201)

    @app.post("/api/incidents/{incident_id:int}/acknowledge")
    @guard(*writers)
    async def acknowledge_incident(request, incident_id: int):
        """Acknowledge the incident: someone is on it."""
        moved = await acknowledge(
            _bounded(incident_id), by=actor_of(request), db=get_db()
        )
        return Response.json(incident_json(moved))

    @app.post("/api/incidents/{incident_id:int}/resolve")
    @guard(*writers)
    async def resolve_incident(request, incident_id: int):
        """Resolve the incident."""
        moved = await resolve(_bounded(incident_id), by=actor_of(request), db=get_db())
        return Response.json(incident_json(moved))

    _install_more(app, writers)
    _install_regroup(app, writers)


def _install_more(app, writers) -> None:
    @app.post("/api/incidents/{incident_id:int}/snooze")
    @guard(*writers)
    async def snooze_incident(request, incident_id: int, body: SnoozeIn):
        """Hold an acknowledged incident, then trigger it again."""
        now = utc_now()
        moved = await snooze(
            _bounded(incident_id),
            until=now + timedelta(minutes=body.minutes),
            by=actor_of(request),
            at=now,
            db=get_db(),
        )
        return Response.json(incident_json(moved))

    @app.post("/api/incidents/{incident_id:int}/reassign")
    @guard(*writers)
    async def reassign_incident(request, incident_id: int, body: ReassignIn):
        """Hand the incident to one member, who is paged now."""
        moved = await reassign(
            _bounded(incident_id),
            user_id=body.user_id,
            by=actor_of(request),
            db=get_db(),
        )
        return Response.json(incident_json(moved))


def _install_regroup(app, writers) -> None:
    @app.post("/api/incidents/{incident_id:int}/merge")
    @guard(*writers)
    async def merge_incidents(request, incident_id: int, body: MergeIn):
        """Fold other open incidents of the service into this one: their
        alerts move here and they resolve (cause ``merged``)."""
        merged = await merge(
            _bounded(incident_id),
            [_bounded(i) for i in body.incidents],
            by=actor_of(request),
            db=get_db(),
        )
        return Response.json(incident_json(merged))

    @app.post("/api/alerts/{alert_id:int}/move")
    @guard(*writers)
    async def move_alert_route(request, alert_id: int, body: MoveIn):
        """Move an alert to another open incident of its service, or out to
        an incident of its own (which pages); the incident it is in now."""
        if not 1 <= alert_id <= _ALERT_ID_MAX:
            raise AlertNotFound(f"no alert {alert_id}")
        moved = await move_alert(
            alert_id, body.incident_id, by=actor_of(request), db=get_db()
        )
        return Response.json(incident_json(moved))


__all__ = [
    "SCOPE_INCIDENTS_READ",
    "SCOPE_INCIDENTS_WRITE",
    "install_incident_routes",
]
