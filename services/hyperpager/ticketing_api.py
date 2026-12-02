"""HTTP surface of ticketing (plan row C14).

    GET    /api/ticketing                 → The organization's helpdesk (never its key)
    PUT    /api/ticketing                 → Configure it (owners and admins)
    DELETE /api/ticketing                 → Forget it (opened tickets stay linked)
    POST   /api/incidents/{id}/ticket     → Open the incident's ticket (once; 202)
    GET    /api/incidents/{id}/ticket     → Its ticket, and the calls that opened it

The helpdesk's verbs need ``pager.ticketing.read`` / ``.write`` from a key;
an incident's ticket is any responder's (``pager.incidents.write`` to open,
``.read`` to read). Only the acting organization's incidents (another's is
the 404 a missing one is).
"""

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.outcalls import URL_MAX
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager import ticketing
from services.hyperpager.calls_json import outcalls_json
from services.hyperpager.incidents import IncidentNotFound
from services.hyperpager.incidents_api import (
    SCOPE_INCIDENTS_READ,
    SCOPE_INCIDENTS_WRITE,
)
from services.hyperpager.models.incidents import Incident, Urgency
from services.hyperpager.models.ticketing import (
    TICKET_TYPE_MAX,
    IncidentTicket,
    TicketIntegration,
)
from services.hyperpager.ticketing import KEY_MAX, TicketingNotConfigured

SCOPE_TICKETING_READ = "pager.ticketing.read"
SCOPE_TICKETING_WRITE = "pager.ticketing.write"
ADMIN_ROLES = ("owner", "admin")

_INCIDENT_ID_MAX = row_id_ceiling(Incident)


class TicketingIn(BaseModel):
    """The helpdesk: its origin, the organization key it minted, the ticket
    type, and the urgency that opens a ticket on its own (null: none)."""

    base_url: str = VField(min_length=1, max_length=URL_MAX)
    api_key: str = VField(min_length=1, max_length=KEY_MAX)
    ticket_type: str = VField(
        default="incident", min_length=1, max_length=TICKET_TYPE_MAX
    )
    auto_urgency: Urgency | None = None
    enabled: bool = True


def integration_json(found: TicketIntegration) -> JSONObject:
    return {
        "base_url": found.base_url,
        "ticket_type": found.ticket_type,
        "auto_urgency": None
        if found.auto_urgency is None
        else found.auto_urgency.value,
        "enabled": found.enabled,
    }


def ticket_json(found: IncidentTicket) -> JSONObject:
    return {
        "incident_id": found.incident_id,
        "ticket_id": found.ticket_id,
        "ticket_number": found.ticket_number,
        "ticket_url": found.ticket_url,
    }


async def _incident(incident_id: int) -> Incident:
    if not 1 <= incident_id <= _INCIDENT_ID_MAX:
        raise IncidentNotFound(f"no incident {incident_id}")
    found = await Incident.objects.using(get_db()).filter(id=incident_id).first()
    if found is None:
        raise IncidentNotFound(f"no incident {incident_id}")
    return found


def install_ticketing_routes(app: HyperApp) -> None:
    """Register the ticketing routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_TICKETING_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_TICKETING_WRITE))
    responders = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_WRITE))
    watchers = (Require.org_member(), Require.org_scope(SCOPE_INCIDENTS_READ))

    @app.get("/api/ticketing")
    @guard(*readers)
    async def api_ticketing(request):
        found = await ticketing.integration_of(get_db())
        if found is None:
            raise TicketingNotConfigured("the organization has no helpdesk configured")
        return Response.json(integration_json(found))

    @app.put("/api/ticketing")
    @guard(*writers)
    async def api_ticketing_set(request, body: TicketingIn):
        """Configure the helpdesk; 400 for an address the deployment will not
        call or one with a path."""
        saved = await ticketing.configure(
            base_url=body.base_url,
            api_key=body.api_key,
            ticket_type=body.ticket_type,
            auto_urgency=body.auto_urgency,
            enabled=body.enabled,
            db=get_db(),
        )
        return Response.json(integration_json(saved))

    @app.delete("/api/ticketing")
    @guard(*writers)
    async def api_ticketing_delete(request):
        removed = await ticketing.remove(get_db())
        if not removed:
            raise TicketingNotConfigured("the organization has no helpdesk configured")
        return Response.json({"deleted": True})

    @app.post("/api/incidents/{incident_id:int}/ticket")
    @guard(*responders)
    async def api_ticket_open(request, incident_id: int):
        """Open the incident's helpdesk ticket — once: a second open is the
        same call. 202: the ticket is opened by the call, read it at GET."""
        incident = await _incident(incident_id)
        call = await ticketing.open_ticket(incident.id, db=get_db())
        return Response.json(
            {"incident_id": incident.id, "call_id": call.id, "state": call.state.value},
            status=202,
        )

    @app.get("/api/incidents/{incident_id:int}/ticket")
    @guard(*watchers)
    async def api_ticket_read(request, incident_id: int):
        """The incident's ticket (null until the helpdesk answered) and the
        calls that opened it."""
        incident = await _incident(incident_id)
        db = get_db()
        found = await ticketing.ticket_of(incident.id, db)
        calls = await ticketing.calls_of(incident.id, db)
        return Response.json(
            {
                "ticket": None if found is None else ticket_json(found),
                "calls": await outcalls_json(calls, db),
            }
        )


__all__ = [
    "SCOPE_TICKETING_READ",
    "SCOPE_TICKETING_WRITE",
    "install_ticketing_routes",
    "integration_json",
    "ticket_json",
]
