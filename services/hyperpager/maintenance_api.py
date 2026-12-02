"""HTTP surface of maintenance windows (plan row C11).

    GET    /api/services/{id}/maintenance      → The service's windows (the last 7 days on)
    POST   /api/services/{id}/maintenance      → Open one (201)
    PUT    /api/maintenance/{id}               → Move its end
    POST   /api/maintenance/{id}/end           → End it now

Owners and admins (a key needs ``pager.maintenance.write``, or ``.read`` to
list); only the acting organization's services and windows (another's is
the 404 a missing one is).
"""

from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager import maintenance_windows
from services.hyperpager.maintenance_windows import (
    MaintenanceNotFound,
    MaintenanceRefused,
)
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import Severity
from services.hyperpager.models.maintenance import REASON_MAX, MaintenanceWindow

SCOPE_MAINTENANCE_READ = "pager.maintenance.read"
SCOPE_MAINTENANCE_WRITE = "pager.maintenance.write"
ADMIN_ROLES = ("owner", "admin")

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_WINDOW_ID_MAX = row_id_ceiling(MaintenanceWindow)
_MINUTES_MAX = int(maintenance_windows.WINDOW_MAX.total_seconds() // 60)


class WindowIn(BaseModel):
    """A window: from ``starts_at`` (now when absent) to ``ends_at`` — or for
    ``duration_minutes``."""

    starts_at: datetime | None = None
    ends_at: datetime | None = None
    duration_minutes: int | None = VField(default=None, ge=1, le=_MINUTES_MAX)
    reason: str = VField(default="", max_length=REASON_MAX)
    pass_severities: list[Severity] = VField(default_factory=list, max_length=4)


class WindowEnd(BaseModel):
    ends_at: datetime


def window_json(window: MaintenanceWindow) -> JSONObject:
    return {
        "id": window.id,
        "service_id": window.service_id,
        "starts_at": format_datetime(window.starts_at),
        "ends_at": format_datetime(window.ends_at),
        "reason": window.reason,
        "pass_severities": list(window.pass_severities),
        "created_by": window.created_by,
        "released_at": None
        if window.released_at is None
        else format_datetime(window.released_at),
    }


def _bounded(found: int, ceiling: int, what: str) -> int:
    if not 1 <= found <= ceiling:
        raise MaintenanceNotFound(f"no {what} {found}")
    return found


def install_maintenance_routes(app: HyperApp) -> None:
    """Register the maintenance-window routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_MAINTENANCE_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_MAINTENANCE_WRITE))

    @app.get("/api/services/{service_id:int}/maintenance")
    @guard(*readers)
    async def api_windows(request, service_id: int):
        _bounded(service_id, _SERVICE_ID_MAX, "service")
        if (
            not await PagerService.objects.using(get_db())
            .filter(id=service_id)
            .exists()
        ):
            raise MaintenanceNotFound(f"no service {service_id}")
        found = await maintenance_windows.windows_of(service_id, db=get_db())
        return Response.json({"results": [window_json(w) for w in found]})

    @app.post("/api/services/{service_id:int}/maintenance")
    @guard(*writers)
    async def api_window_create(request, service_id: int, body: WindowIn):
        """Open a window; 400 for a span that is not one (ends before it
        starts, in the past, longer than 30 days) or both ends_at and
        duration_minutes, or neither."""
        if (body.ends_at is None) == (body.duration_minutes is None):
            raise MaintenanceRefused("give ends_at or duration_minutes")
        start = body.starts_at if body.starts_at is not None else utc_now()
        ends_at = (
            body.ends_at
            if body.ends_at is not None
            else start + timedelta(minutes=body.duration_minutes or 0)
        )
        created = await maintenance_windows.create(
            _bounded(service_id, _SERVICE_ID_MAX, "service"),
            starts_at=start,
            ends_at=ends_at,
            reason=body.reason,
            pass_severities=[s.value for s in body.pass_severities],
            by=request.user.id,
            db=get_db(),
        )
        return Response.json(window_json(created), status=201)

    @app.put("/api/maintenance/{window_id:int}")
    @guard(*writers)
    async def api_window_extend(request, window_id: int, body: WindowEnd):
        moved = await maintenance_windows.extend(
            _bounded(window_id, _WINDOW_ID_MAX, "maintenance window"),
            ends_at=body.ends_at,
            db=get_db(),
        )
        return Response.json(window_json(moved))

    @app.post("/api/maintenance/{window_id:int}/end")
    @guard(*writers)
    async def api_window_end(request, window_id: int):
        ended = await maintenance_windows.end(
            _bounded(window_id, _WINDOW_ID_MAX, "maintenance window"), db=get_db()
        )
        return Response.json(window_json(ended))


__all__ = [
    "SCOPE_MAINTENANCE_READ",
    "SCOPE_MAINTENANCE_WRITE",
    "install_maintenance_routes",
    "window_json",
]
