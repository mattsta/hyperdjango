"""HTTP surface of an organization's outbound webhooks (plan row C2).

    GET    /api/webhooks                                  → The endpoints, and the events one may subscribe to
    POST   /api/webhooks                                  → Register one (201; its secret, shown once)
    POST   /api/webhooks/{id}/rotate                      → A new secret (the old one signs beside it 24 h)
    PUT    /api/webhooks/{id}/active                      → Switch it on or off
    PUT    /api/webhooks/{id}/filters                     → Replace which services and urgencies it receives
    DELETE /api/webhooks/{id}                             → Remove it (its deliveries go with it)
    GET    /api/webhooks/{id}/deliveries                  → Its latest deliveries
    POST   /api/webhooks/deliveries/{id}/redeliver        → Send a finished delivery again

Every verb is an owner's or an admin's (a key needs ``pager.webhooks.write``,
or ``.read`` to list), and reaches only the acting organization's endpoints
(another's is the 404 a missing one is). Registering, rotating, switching
and filtering an endpoint and redelivering need the plan's ``automation``
(``entitlements``; the 403 names the plan) — listing, reading deliveries and
removing do not. An endpoint subscribes to
transition event types (``hooks.EVENT_TYPES``; none: all of them) and may
narrow them to some of the organization's services and to an urgency. A
secret is answered once and never cached.
"""

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.shortcuts import never_cache
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.webhooks import (
    MAX_DESCRIPTION_LENGTH,
    MAX_FILTER_VALUES,
    MAX_URL_LENGTH,
    EndpointSubscription,
    FilterValue,
    WebhookDelivery,
    WebhookEndpoint,
    create_endpoint,
    delete_endpoint,
    deliveries_for,
    endpoint_subscriptions,
    endpoints_for,
    redeliver,
    rotate_secret,
    set_endpoint_active,
    set_endpoint_filters,
)
from services.hyperpager.entitlements import AUTOMATION
from services.hyperpager.hooks import EVENT_NAMES, EVENT_TYPES, org_owner
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.incidents import Urgency

SCOPE_WEBHOOKS_READ = "pager.webhooks.read"
SCOPE_WEBHOOKS_WRITE = "pager.webhooks.write"
ADMIN_ROLES = ("owner", "admin")

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_ENDPOINT_ID_MAX = row_id_ceiling(WebhookEndpoint)
_DELIVERY_ID_MAX = row_id_ceiling(WebhookDelivery)


class FiltersIn(BaseModel):
    """Which of the organization's services, and which urgencies, an
    endpoint receives (empty: all)."""

    service_ids: list[int] = VField(default_factory=list, max_length=MAX_FILTER_VALUES)
    urgencies: list[Urgency] = VField(default_factory=list, max_length=2)


class WebhookIn(FiltersIn):
    url: str = VField(min_length=1, max_length=MAX_URL_LENGTH)
    event_types: list[str] = VField(default_factory=list, max_length=len(EVENT_TYPES))
    description: str = VField(default="", max_length=MAX_DESCRIPTION_LENGTH)


class ActiveIn(BaseModel):
    active: bool


def endpoint_json(
    endpoint: WebhookEndpoint, subscription: EndpointSubscription
) -> JSONObject:
    filters: dict[str, JSONValue] = {
        k: list(v) for k, v in subscription.filters.items()
    }
    return {
        "id": endpoint.id,
        "url": endpoint.url,
        "description": endpoint.description,
        "event_types": list(subscription.event_types),
        "filters": filters,
        "active": endpoint.is_active,
        "disabled_reason": endpoint.disabled_reason,
        "consecutive_failures": endpoint.consecutive_failures,
    }


def _bounded(found: int, ceiling: int, what: str) -> int:
    if not 1 <= found <= ceiling:
        raise HTTPException(404, f"no {what} {found}")
    return found


async def _filters(body: FiltersIn) -> dict[str, list[FilterValue]]:
    """The platform filters ``body`` names, its services checked to be the
    organization's."""
    wanted = sorted(set(body.service_ids))
    for service_id in wanted:
        _bounded(service_id, _SERVICE_ID_MAX, "service")
    if wanted:
        found = await PagerService.objects.using(get_db()).filter(id__in=wanted).count()
        if found != len(wanted):
            raise HTTPException(
                400, "a filter names a service this organization does not have"
            )
    filters: dict[str, list[FilterValue]] = {}
    if wanted:
        filters["service_id"] = list(wanted)
    if body.urgencies:
        filters["urgency"] = sorted({u.value for u in body.urgencies})
    return filters


def install_webhook_routes(app: HyperApp) -> None:
    """Register the organization's webhook routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_WEBHOOKS_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_WEBHOOKS_WRITE))
    # Changing what fires, or sending it again, is the plan's `automation`;
    # reading and removing are not (a downgraded organization can always
    # see and delete what it configured).
    automating = (*writers, Require.entitlement(AUTOMATION))

    @app.get("/api/webhooks")
    @guard(*readers)
    async def api_webhooks(request):
        endpoints = await endpoints_for(org_owner(require_org_id()))
        subscriptions = await endpoint_subscriptions(endpoints)
        return Response.json(
            {
                "events": [{"name": t.name, "label": t.label} for t in EVENT_TYPES],
                "endpoints": [endpoint_json(e, subscriptions[e.id]) for e in endpoints],
            }
        )

    @app.post("/api/webhooks")
    @guard(*automating)
    @never_cache
    async def api_webhook_create(request, body: WebhookIn):
        """Register an endpoint; its secret is in this answer only. 400 for a
        URL the platform will not send to, an unknown event type or a service
        not the organization's; 409 past the endpoint limit."""
        unknown = sorted(set(body.event_types) - EVENT_NAMES)
        if unknown:
            raise HTTPException(
                400,
                f"unknown event type(s) {', '.join(unknown)}; see GET /api/webhooks",
            )
        created = await create_endpoint(
            org_owner(require_org_id()),
            body.url,
            event_types=body.event_types,
            filters=await _filters(body),
            description=body.description,
            db=get_db(),
        )
        return Response.json(
            {
                **endpoint_json(created.endpoint, created.subscription),
                "secret": created.secret,
            },
            status=201,
        )

    @app.post("/api/webhooks/{endpoint_id:int}/rotate")
    @guard(*automating)
    @never_cache
    async def api_webhook_rotate(request, endpoint_id: int):
        secret = await rotate_secret(
            org_owner(require_org_id()),
            _bounded(endpoint_id, _ENDPOINT_ID_MAX, "endpoint"),
        )
        return Response.json({"id": endpoint_id, "secret": secret})

    @app.put("/api/webhooks/{endpoint_id:int}/active")
    @guard(*automating)
    async def api_webhook_active(request, endpoint_id: int, body: ActiveIn):
        await set_endpoint_active(
            org_owner(require_org_id()),
            _bounded(endpoint_id, _ENDPOINT_ID_MAX, "endpoint"),
            body.active,
        )
        return Response.json({"id": endpoint_id, "active": body.active})

    @app.put("/api/webhooks/{endpoint_id:int}/filters")
    @guard(*automating)
    async def api_webhook_filters(request, endpoint_id: int, body: FiltersIn):
        filters = await _filters(body)
        await set_endpoint_filters(
            org_owner(require_org_id()),
            _bounded(endpoint_id, _ENDPOINT_ID_MAX, "endpoint"),
            filters,
        )
        listed: dict[str, JSONValue] = {k: list(v) for k, v in filters.items()}
        return Response.json({"id": endpoint_id, "filters": listed})

    @app.delete("/api/webhooks/{endpoint_id:int}")
    @guard(*writers)
    async def api_webhook_delete(request, endpoint_id: int):
        await delete_endpoint(
            org_owner(require_org_id()),
            _bounded(endpoint_id, _ENDPOINT_ID_MAX, "endpoint"),
        )
        return Response.json({"id": endpoint_id, "deleted": True})

    @app.get("/api/webhooks/{endpoint_id:int}/deliveries")
    @guard(*readers)
    async def api_webhook_deliveries(request, endpoint_id: int):
        rows = await deliveries_for(
            org_owner(require_org_id()),
            _bounded(endpoint_id, _ENDPOINT_ID_MAX, "endpoint"),
        )
        return Response.json(
            {
                "results": [
                    {
                        "id": row.id,
                        "event_id": row.event_id,
                        "event_type": row.event_type,
                        "state": row.state.value,
                        "attempts": row.attempts,
                        "last_status": row.last_status,
                    }
                    for row in rows
                ]
            }
        )

    @app.post("/api/webhooks/deliveries/{delivery_id:int}/redeliver")
    @guard(*automating)
    async def api_webhook_redeliver(request, delivery_id: int):
        again = await redeliver(
            _bounded(delivery_id, _DELIVERY_ID_MAX, "delivery"),
            owner=org_owner(require_org_id()),
        )
        if not again:
            raise HTTPException(404, f"delivery {delivery_id} cannot be sent again")
        return Response.json({"id": delivery_id, "redelivered": True})


__all__ = [
    "SCOPE_WEBHOOKS_READ",
    "SCOPE_WEBHOOKS_WRITE",
    "endpoint_json",
    "install_webhook_routes",
]
