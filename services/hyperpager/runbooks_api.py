"""HTTP surface of runbook actions (plan row C4).

    GET    /api/services/{id}/runbooks          → The service's actions
    POST   /api/services/{id}/runbooks          → Register one (201; its secret, shown once)
    PUT    /api/runbooks/{id}                   → Change its URL, moves, on/off, may_resolve
    POST   /api/runbooks/{id}/rotate            → A new secret
    DELETE /api/runbooks/{id}                   → Remove it (its recorded calls stay)
    GET    /api/incidents/{id}/runbook-calls    → An incident's calls, their answers and attempts
    POST   /api/calls/{id}/retry                → Re-arm a dead call (any kind: runbook, chat, ticket): a RetryOutcome; 409 when it is not dead

Every verb is an owner's or an admin's (a key needs ``pager.runbooks.write``,
or ``.read`` to list), and reaches only the acting organization's services,
actions and incidents (another's is the 404 a missing one is). Registering,
changing and rotating an action need the plan's ``automation``
(``entitlements``; the 403 names the plan) — reading, removing and re-arming a
dead call (a ticket's call is one) do not. A secret is
answered once and never cached; an answer's body is given exactly, base64.
"""

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.database import get_db
from hyperdjango.deadletters import DeadLetterNotFound
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.outcalls import (
    URL_MAX,
    OutboundCall,
    OutcallDeadLetters,
)
from hyperdjango.response import Response
from hyperdjango.shortcuts import never_cache
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager import runbooks
from services.hyperpager.calls_json import outcall_json
from services.hyperpager.entitlements import AUTOMATION
from services.hyperpager.incidents import IncidentNotFound
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.incidents import Incident
from services.hyperpager.models.runbooks import RUNBOOK_NAME_MAX, RunbookAction
from services.hyperpager.runbooks import RUNBOOK_TYPES, RunbookNotFound

SCOPE_RUNBOOKS_READ = "pager.runbooks.read"
SCOPE_RUNBOOKS_WRITE = "pager.runbooks.write"
ADMIN_ROLES = ("owner", "admin")

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_ACTION_ID_MAX = row_id_ceiling(RunbookAction)
_INCIDENT_ID_MAX = row_id_ceiling(Incident)
_CALL_ID_MAX = row_id_ceiling(OutboundCall)


class RunbookIn(BaseModel):
    name: str = VField(min_length=1, max_length=RUNBOOK_NAME_MAX)
    url: str = VField(min_length=1, max_length=URL_MAX)
    event_types: list[str] = VField(min_length=1, max_length=len(RUNBOOK_TYPES))
    may_resolve: bool = VField(default=False)


class RunbookChange(BaseModel):
    url: str | None = VField(default=None, min_length=1, max_length=URL_MAX)
    event_types: list[str] | None = VField(
        default=None, min_length=1, max_length=len(RUNBOOK_TYPES)
    )
    enabled: bool | None = None
    may_resolve: bool | None = None


def action_json(action: RunbookAction) -> JSONObject:
    return {
        "id": action.id,
        "service_id": action.service_id,
        "name": action.name,
        "url": action.url,
        "event_types": list(action.event_types),
        "enabled": action.enabled,
        "may_resolve": action.may_resolve,
    }


async def call_json(call: OutboundCall) -> JSONObject:
    body = await outcall_json(call, get_db())
    return {
        **body,
        "action_id": call.source_id,
        "remediated": runbooks.remediated_in(call.response_body),
    }


def _bounded(found: int, ceiling: int, what: str) -> int:
    if not 1 <= found <= ceiling:
        raise RunbookNotFound(f"no {what} {found}")
    return found


async def _incident(incident_id: int) -> Incident:
    if not 1 <= incident_id <= _INCIDENT_ID_MAX:
        raise IncidentNotFound(f"no incident {incident_id}")
    found = await Incident.objects.using(get_db()).filter(id=incident_id).first()
    if found is None:
        raise IncidentNotFound(f"no incident {incident_id}")
    return found


def install_runbook_routes(app: HyperApp) -> None:
    """Register the runbook routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_RUNBOOKS_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_RUNBOOKS_WRITE))
    # Registering or changing an action is the plan's `automation`; reading,
    # removing, and re-arming a dead call (a ticket's too) are not.
    automating = (*writers, Require.entitlement(AUTOMATION))

    @app.get("/api/services/{service_id:int}/runbooks")
    @guard(*readers)
    async def api_runbooks(request, service_id: int):
        _bounded(service_id, _SERVICE_ID_MAX, "service")
        service = (
            await PagerService.objects.using(get_db()).filter(id=service_id).first()
        )
        if service is None:
            raise RunbookNotFound(f"no service {service_id}")
        actions = await runbooks.actions_for(service_id, get_db())
        return Response.json(
            {
                "event_types": sorted(RUNBOOK_TYPES),
                "results": [action_json(a) for a in actions],
            }
        )

    @app.post("/api/services/{service_id:int}/runbooks")
    @guard(*automating)
    @never_cache
    async def api_runbook_create(request, service_id: int, body: RunbookIn):
        """Register an action; its secret is in this answer only. 400 for a
        URL the deployment will not call or a move that is not an incident's."""
        created = await runbooks.create_action(
            _bounded(service_id, _SERVICE_ID_MAX, "service"),
            name=body.name,
            url=body.url,
            event_types=body.event_types,
            may_resolve=body.may_resolve,
            db=get_db(),
        )
        return Response.json(
            {**action_json(created.action), "secret": created.secret}, status=201
        )

    @app.put("/api/runbooks/{action_id:int}")
    @guard(*automating)
    async def api_runbook_change(request, action_id: int, body: RunbookChange):
        changed = await runbooks.update_action(
            _bounded(action_id, _ACTION_ID_MAX, "runbook action"),
            url=body.url,
            event_types=body.event_types,
            enabled=body.enabled,
            may_resolve=body.may_resolve,
            db=get_db(),
        )
        return Response.json(action_json(changed))

    @app.post("/api/runbooks/{action_id:int}/rotate")
    @guard(*automating)
    @never_cache
    async def api_runbook_rotate(request, action_id: int):
        secret = await runbooks.rotate_secret(
            _bounded(action_id, _ACTION_ID_MAX, "runbook action"), get_db()
        )
        return Response.json({"id": action_id, "secret": secret})

    @app.delete("/api/runbooks/{action_id:int}")
    @guard(*writers)
    async def api_runbook_delete(request, action_id: int):
        await runbooks.delete_action(
            _bounded(action_id, _ACTION_ID_MAX, "runbook action"), get_db()
        )
        return Response.json({"id": action_id, "deleted": True})

    @app.get("/api/incidents/{incident_id:int}/runbook-calls")
    @guard(*readers)
    async def api_runbook_calls(request, incident_id: int):
        incident = await _incident(incident_id)
        calls = await runbooks.calls_of(incident.id, get_db())
        return Response.json({"results": [await call_json(c) for c in calls]})

    @app.post("/api/calls/{call_id:int}/retry")
    @guard(*writers)
    async def api_call_retry(request, call_id: int):
        """Re-arm one of the organization's dead outbound calls (a runbook
        call, a chat post, a ticket open): a fresh attempt budget, sent again,
        recorded as ``outcall.retried`` -- the platform's ``RetryOutcome``;
        404 for a call that is not there (or is another organization's),
        409 for one that is not dead."""
        if not 1 <= call_id <= _CALL_ID_MAX:
            raise DeadLetterNotFound(f"no call {call_id}")
        outcome = await OutcallDeadLetters(get_db()).retry(
            [call_id], actor=actor_of(request)
        )
        outcome.require(call_id)
        return Response.json(outcome.to_json())


__all__ = [
    "SCOPE_RUNBOOKS_READ",
    "SCOPE_RUNBOOKS_WRITE",
    "action_json",
    "call_json",
    "install_runbook_routes",
]
