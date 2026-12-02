"""HTTP surface of heartbeat monitors (plan row C10).

    GET    /api/services/{id}/heartbeats       → The service's heartbeats
    POST   /api/services/{id}/heartbeats       → Create one (201)
    PUT    /api/heartbeats/{id}                → Interval, grace, severity, paused
    DELETE /api/heartbeats/{id}                → Remove it
    POST   /v2/heartbeats/{name}/ping          → The job checked in (the
                                                 service's integration key)

The management verbs are an owner's or an admin's (a key needs
``pager.heartbeats.write``, or ``.read`` to list) and reach only the acting
organization's services and heartbeats; a ping is the integration key's —
the heartbeat is looked up on the key's own service.
"""

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.resource_keys import request_resource_key_id, resource_key
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager import heartbeats
from services.hyperpager.events import INGEST_SCOPE
from services.hyperpager.heartbeats import HeartbeatNotFound
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import IntegrationKey, Severity
from services.hyperpager.models.heartbeats import (
    GRACE_MAX_SECONDS,
    HEARTBEAT_NAME_MAX,
    INTERVAL_MAX_SECONDS,
    INTERVAL_MIN_SECONDS,
    Heartbeat,
)

SCOPE_HEARTBEATS_READ = "pager.heartbeats.read"
SCOPE_HEARTBEATS_WRITE = "pager.heartbeats.write"
ADMIN_ROLES = ("owner", "admin")

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_HEARTBEAT_ID_MAX = row_id_ceiling(Heartbeat)


class HeartbeatIn(BaseModel):
    name: str = VField(min_length=1, max_length=HEARTBEAT_NAME_MAX)
    interval_seconds: int = VField(ge=INTERVAL_MIN_SECONDS, le=INTERVAL_MAX_SECONDS)
    grace_seconds: int = VField(default=0, ge=0, le=GRACE_MAX_SECONDS)
    severity: Severity = Severity.CRITICAL


class HeartbeatChange(BaseModel):
    interval_seconds: int | None = VField(
        default=None, ge=INTERVAL_MIN_SECONDS, le=INTERVAL_MAX_SECONDS
    )
    grace_seconds: int | None = VField(default=None, ge=0, le=GRACE_MAX_SECONDS)
    severity: Severity | None = None
    paused: bool | None = None


def heartbeat_json(heartbeat: Heartbeat) -> JSONObject:
    return {
        "id": heartbeat.id,
        "service_id": heartbeat.service_id,
        "name": heartbeat.name,
        "interval_seconds": heartbeat.interval_seconds,
        "grace_seconds": heartbeat.grace_seconds,
        "severity": heartbeat.severity.value,
        "state": heartbeat.state.value,
        "pings": heartbeat.pings,
        "last_ping_at": None
        if heartbeat.last_ping_at is None
        else format_datetime(heartbeat.last_ping_at),
        "expected_by": None
        if heartbeat.expected_by is None
        else format_datetime(heartbeat.expected_by),
        "alert_dedup_key": heartbeats.dedup_key_of(heartbeat),
    }


def _bounded(found: int, ceiling: int, what: str) -> int:
    if not 1 <= found <= ceiling:
        raise HeartbeatNotFound(f"no {what} {found}")
    return found


def install_heartbeat_routes(app: HyperApp) -> None:
    """Register the heartbeat routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_HEARTBEATS_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_HEARTBEATS_WRITE))

    @app.get("/api/services/{service_id:int}/heartbeats")
    @guard(*readers)
    async def api_heartbeats(request, service_id: int):
        _bounded(service_id, _SERVICE_ID_MAX, "service")
        if (
            not await PagerService.objects.using(get_db())
            .filter(id=service_id)
            .exists()
        ):
            raise HeartbeatNotFound(f"no service {service_id}")
        found = await heartbeats.heartbeats_of(service_id, get_db())
        return Response.json({"results": [heartbeat_json(h) for h in found]})

    @app.post("/api/services/{service_id:int}/heartbeats")
    @guard(*writers)
    async def api_heartbeat_create(request, service_id: int, body: HeartbeatIn):
        created = await heartbeats.create(
            _bounded(service_id, _SERVICE_ID_MAX, "service"),
            name=body.name,
            interval_seconds=body.interval_seconds,
            grace_seconds=body.grace_seconds,
            severity=body.severity,
            db=get_db(),
        )
        return Response.json(heartbeat_json(created), status=201)

    @app.put("/api/heartbeats/{heartbeat_id:int}")
    @guard(*writers)
    async def api_heartbeat_change(request, heartbeat_id: int, body: HeartbeatChange):
        changed = await heartbeats.update(
            _bounded(heartbeat_id, _HEARTBEAT_ID_MAX, "heartbeat"),
            interval_seconds=body.interval_seconds,
            grace_seconds=body.grace_seconds,
            severity=body.severity,
            paused=body.paused,
            db=get_db(),
        )
        return Response.json(heartbeat_json(changed))

    @app.delete("/api/heartbeats/{heartbeat_id:int}")
    @guard(*writers)
    async def api_heartbeat_delete(request, heartbeat_id: int):
        await heartbeats.delete(
            _bounded(heartbeat_id, _HEARTBEAT_ID_MAX, "heartbeat"), get_db()
        )
        return Response.json({"id": heartbeat_id, "deleted": True})

    @app.post("/v2/heartbeats/{name}/ping")
    @guard(
        resource_key(IntegrationKey),
        Require.org_member(),
        Require.org_scope(INGEST_SCOPE),
    )
    async def heartbeat_ping(request, name: str):
        """The job checked in: its next miss moves an interval and a grace
        on, and a heartbeat that was down is up (its alert resolved)."""
        key_id = request_resource_key_id(request, IntegrationKey)
        key = await IntegrationKey.objects.using(get_db()).filter(id=key_id).first()
        assert key is not None  # it authenticated this request
        if len(name) > HEARTBEAT_NAME_MAX:
            raise HeartbeatNotFound(f"the service has no heartbeat {name[:40]!r}…")
        pinged = await heartbeats.ping(key.service_id, name, db=get_db())
        return Response.json(
            {
                "name": pinged.name,
                "state": pinged.state.value,
                "expected_by": None
                if pinged.expected_by is None
                else format_datetime(pinged.expected_by),
            },
            status=202,
        )


__all__ = [
    "SCOPE_HEARTBEATS_READ",
    "SCOPE_HEARTBEATS_WRITE",
    "heartbeat_json",
    "install_heartbeat_routes",
]
