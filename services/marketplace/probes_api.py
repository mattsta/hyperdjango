"""The operator's synthetic probes, over HTTP (:mod:`services.marketplace.probes`).

::

    PUT    /api/operator/probes/{deployment_id}  → probe a deployment ({cadence_seconds, profile, max_tokens, reason})
    DELETE /api/operator/probes/{deployment_id}  → stop probing it ({reason})
    GET    /api/operator/probes                  → every plan in force and its deployment's last probe

Every verb needs the operator's :data:`PERM_PROBES`.
"""

from datetime import datetime

from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.models import ProbePlan, ProbeProfile, ProbeState
from services.marketplace.probes import (
    ProbeRefused,
    ProbeSpec,
    end_probe_plan,
    set_probe_plan,
)

PERM_PROBES = "probes.manage"
"""The operator's permission over synthetic probes (a platform permission)."""


class ProbeBody(BaseModel):
    cadence_seconds: int = VField(ge=60, le=86_400)
    profile: str = VField(min_length=2, max_length=4)
    max_tokens: int = VField(ge=1, le=4096)
    reason: str = VField(min_length=1, max_length=200)


class EndProbeBody(BaseModel):
    reason: str = VField(min_length=1, max_length=200)


def _plan_json(plan: ProbePlan, state: ProbeState | None) -> dict[str, JSONValue]:
    def instant(at: datetime | None) -> JSONValue:
        return None if at is None else at.isoformat()

    return {
        "deployment_id": plan.deployment_id,
        "cadence_seconds": plan.cadence_seconds,
        "profile": plan.profile.value,
        "max_tokens": plan.max_tokens,
        "valid_from": instant(plan.valid_from),
        "last_probe": None
        if state is None
        else {
            "at": instant(state.last_at),
            "request": state.request_uid,
            "status": state.status,
            "detail": state.detail,
            "failures": state.failures,
        },
    }


def install_probe_routes(app) -> None:
    """The routes of the module docstring on ``app``."""
    managing = (Require.authenticated(), Require.permission(PERM_PROBES))

    @app.put("/api/operator/probes/{deployment_id:int}")
    @guard(*managing)
    async def api_probe_set(request, deployment_id: int, body: ProbeBody):
        """Probe a deployment from now."""
        try:
            profile = ProbeProfile(body.profile)
        except ValueError:
            raise ProbeRefused(
                f"profile is one of {', '.join(p.value for p in ProbeProfile)}"
            ) from None
        db = get_db()
        plan = await set_probe_plan(
            deployment_id,
            ProbeSpec(body.cadence_seconds, profile, body.max_tokens),
            by=request.user.id,
            reason=body.reason,
            db=db,
        )
        return _plan_json(plan, None)

    @app.delete("/api/operator/probes/{deployment_id:int}")
    @guard(*managing)
    async def api_probe_end(request, deployment_id: int, body: EndProbeBody):
        """Stop probing a deployment from now."""
        await end_probe_plan(
            deployment_id, by=request.user.id, reason=body.reason, db=get_db()
        )
        return {"deployment_id": deployment_id, "probed": False}

    @app.get("/api/operator/probes")
    @guard(*managing)
    async def api_probes(request):
        """Every plan in force and its deployment's last probe."""
        db = get_db()
        at = await db.query_val("SELECT clock_timestamp()")
        plans = await ProbePlan.objects.using(db).current(at).order_by("id").all()
        states = {
            s.deployment_id: s
            for s in await ProbeState.objects.using(db)
            .filter(deployment_id__in=[p.deployment_id for p in plans])
            .all()
        }
        return {"plans": [_plan_json(p, states.get(p.deployment_id)) for p in plans]}
