"""An incident's postmortem: drafted from its timeline, edited, exported
(plan row D12).

    GET  /api/incidents/{id}/postmortem      → The postmortem (a draft from the timeline until one is saved)
    PUT  /api/incidents/{id}/postmortem      → Save its text
    GET  /api/incidents/{id}/postmortem.md   → The same, as a Markdown document to export
    GET  /incidents/{id}/postmortem          → The editor

The draft is written from what the platform recorded — the incident's facts,
every move, page, message and note in time order (the incident page's own
``incident_page.detail``) and links back to the incident and its service —
with the sections people fill in (impact, cause, what went well, what to
change) left for them. Once saved it is theirs: the saved text is what every
read answers, and a later move of the incident does not rewrite it.

One postmortem per incident (``IncidentPostmortem``), written by the incident
machine's module (the incidents' write authority) and deleted with its
incident.
"""

from collections.abc import Callable

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response, content_disposition_attachment
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.incident_page import detail
from services.hyperpager.incidents import IncidentNotFound, save_postmortem
from services.hyperpager.incidents_api import (
    SCOPE_INCIDENTS_READ,
    SCOPE_INCIDENTS_WRITE,
)
from services.hyperpager.models.incidents import (
    POSTMORTEM_MAX,
    Incident,
    IncidentPostmortem,
)

MARKDOWN = "text/markdown; charset=utf-8"
_INCIDENT_ID_MAX = row_id_ceiling(Incident)


class PostmortemIn(BaseModel):
    """The postmortem's text (Markdown)."""

    body: str = VField(min_length=1, max_length=POSTMORTEM_MAX)


async def _incident(incident_id: int, db: Database) -> Incident:
    found = None
    if 1 <= incident_id <= _INCIDENT_ID_MAX:
        found = await Incident.objects.using(db).filter(id=incident_id).first()
    if found is None:
        raise IncidentNotFound(f"no incident {incident_id}")
    return found


async def draft(incident: Incident, db: Database) -> str:
    """The postmortem as the record writes it, before anyone has."""
    facts = await detail(incident, db)
    shown = facts["incident"]
    assert isinstance(shown, dict)
    lines = [
        f"# Postmortem: incident #{incident.id} — {incident.title}",
        "",
        f"- Service: {shown['service']}",
        f"- Urgency: {incident.urgency.value}",
        f"- State: {incident.state.value}",
        f"- Triggered: {format_datetime(incident.triggered_at)}",
    ]
    if incident.acknowledged_at is not None:
        lines.append(f"- Acknowledged: {format_datetime(incident.acknowledged_at)}")
    if incident.resolved_at is not None:
        lines.append(f"- Resolved: {format_datetime(incident.resolved_at)}")
        lines.append(f"- Open for: {incident.resolved_at - incident.triggered_at}")
    lines.append(f"- Alerts: {incident.alert_count}")
    lines += ["", "## Timeline", ""]
    timeline = facts["timeline"]
    assert isinstance(timeline, list)
    for entry in timeline:
        assert isinstance(entry, dict)
        lines.append(f"- {entry['at']} — {entry['kind']}: {entry['text']}")
    lines += [
        "",
        "## Impact",
        "",
        "_Who and what was affected, and for how long._",
        "",
        "## Cause",
        "",
        "_What happened, and why._",
        "",
        "## What went well",
        "",
        "## What to change",
        "",
        "## Links",
        "",
        f"- Incident: /incidents/{incident.id}",
        f"- Service: /services/{incident.service_id}",
        f"- Incidents of the service: /incidents?service_id={incident.service_id}",
        "",
    ]
    return "\n".join(lines)


async def postmortem_of(incident: Incident, db: Database) -> JSONObject:
    """The saved postmortem, or the draft when none is."""
    saved = (
        await IncidentPostmortem.objects.using(db)
        .filter(incident_id=incident.id)
        .first()
    )
    if saved is None:
        return {
            "incident_id": incident.id,
            "body": await draft(incident, db),
            "saved": False,
            "updated_at": None,
            "updated_by": None,
        }
    return {
        "incident_id": incident.id,
        "body": saved.body,
        "saved": True,
        "updated_at": format_datetime(saved.updated_at),
        "updated_by": saved.updated_by,
    }


def install_postmortem_routes(app: HyperApp, render: Callable[..., Response]) -> None:
    """Register the postmortem routes and editor page."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_READ))
    writers = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_WRITE))

    @app.get("/api/incidents/{incident_id:int}/postmortem")
    @guard(*readers)
    async def api_postmortem(request, incident_id: int):
        """The postmortem (a draft from the timeline until one is saved)."""
        incident = await _incident(incident_id, get_db())
        return Response.json(await postmortem_of(incident, get_db()))

    @app.put("/api/incidents/{incident_id:int}/postmortem")
    @guard(*writers)
    async def api_save_postmortem(request, incident_id: int, body: PostmortemIn):
        """Save the postmortem's text."""
        await save_postmortem(incident_id, body.body, by=actor_of(request), db=get_db())
        incident = await _incident(incident_id, get_db())
        return Response.json(await postmortem_of(incident, get_db()))

    @app.get("/api/incidents/{incident_id:int}/postmortem.md")
    @guard(*readers)
    async def api_postmortem_markdown(request, incident_id: int):
        """The postmortem as a Markdown document."""
        incident = await _incident(incident_id, get_db())
        found = await postmortem_of(incident, get_db())
        body = found["body"]
        assert isinstance(body, str)
        return Response(
            body=body.encode("utf-8"),
            content_type=MARKDOWN,
            headers={
                "content-disposition": content_disposition_attachment(
                    f"incident-{incident.id}-postmortem.md"
                )
            },
        )

    @app.get("/incidents/{incident_id:int}/postmortem")
    @guard(
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )
    async def postmortem_page(request, incident_id: int):
        """The postmortem's editor."""
        incident = await _incident(incident_id, get_db())
        context = await postmortem_of(incident, get_db())
        context["title"] = incident.title
        context["max"] = POSTMORTEM_MAX
        return render(request, "postmortem.html", context)


__all__ = ["draft", "install_postmortem_routes", "postmortem_of"]
