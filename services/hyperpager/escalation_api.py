"""HTTP surface of escalation policies (plan row B4).

    POST   /api/escalation-policies                       → Create a policy (201)
    GET    /api/escalation-policies                       → The organization's policies (cursor pages)
    GET    /api/escalation-policies/{id}                  → One policy and its levels
    PUT    /api/escalation-policies/{id}                  → Replace its definition (version raised)
    DELETE /api/escalation-policies/{id}                  → Delete it (409 while a service uses it)
    GET    /api/escalation-policies/{id}/reachability?days= → Where its levels reach nobody, from now
    PUT    /api/services/{id}/escalation-policy           → The policy a service's incidents page
    GET    /api/oncall?service_id=&at=                    → Who a service's incident pages first, at an instant

A definition is refused when it cannot be paged as stated (400), names a
target the organization does not have (400), or reaches nobody at some
instant of the next 14 days (409, ``errors.unreachable`` = the level, ``0``
for the fallback, and the first range). Writes need an owner or admin (an
organization key also needs ``pager.policies.write``); reads need membership
(``pager.policies.read`` for a key). The verbs are
:mod:`services.hyperpager.escalation`.
"""

from datetime import datetime

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgService
from hyperdjango.response import Response
from hyperdjango.rest import CursorPagination
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.escalation import (
    REACH_DAYS,
    LevelSpec,
    PolicyNotFound,
    PolicySpec,
    assign_policy,
    create_policy,
    delete_policy,
    policy_spec,
    put_policy,
    report,
)
from services.hyperpager.escalation_runs import resolve_targets
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation import (
    LEVEL_TIMEOUT_MAX_MINUTES,
    MAX_LEVELS,
    MAX_TARGETS_PER_LEVEL,
    POLICY_DESCRIPTION_MAX,
    POLICY_NAME_MAX,
    REPEAT_COUNT_MAX,
    EscalationPolicy,
    TargetKind,
)
from services.hyperpager.models.schedules import COVERAGE_DAYS_MAX, Schedule
from services.hyperpager.models.teams import Team
from services.hyperpager.reachability import ReachReport, Target
from services.hyperpager.schedules import instant

SCOPE_POLICIES_READ = "pager.policies.read"
SCOPE_POLICIES_WRITE = "pager.policies.write"
WRITER_ROLES = ("owner", "admin")
PAGE_SIZE = 50

_POLICY_ID_MAX = row_id_ceiling(EscalationPolicy)
_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_TARGET_ID_MAX = max(
    row_id_ceiling(Schedule), row_id_ceiling(Team), row_id_ceiling(User)
)


# ── Bodies and queries ───────────────────────────────────────────────────────


class TargetIn(BaseModel):
    """A schedule, a user or a team, by id."""

    kind: TargetKind
    id: int = VField(ge=1, le=_TARGET_ID_MAX)


class LevelIn(BaseModel):
    """Page ``targets``; escalate after ``timeout_minutes`` without an ack."""

    timeout_minutes: int = VField(ge=1, le=LEVEL_TIMEOUT_MAX_MINUTES)
    targets: list[TargetIn] = VField(min_length=1, max_length=MAX_TARGETS_PER_LEVEL)


class PolicyIn(BaseModel):
    """A whole policy: its levels in order and who is paged once they are
    exhausted (``repeat_count`` more rounds first)."""

    name: str = VField(min_length=1, max_length=POLICY_NAME_MAX)
    description: str = VField(default="", max_length=POLICY_DESCRIPTION_MAX)
    repeat_count: int = VField(default=0, ge=0, le=REPEAT_COUNT_MAX)
    levels: list[LevelIn] = VField(min_length=1, max_length=MAX_LEVELS)
    fallback: list[TargetIn] = VField(min_length=1, max_length=MAX_TARGETS_PER_LEVEL)


class AssignIn(BaseModel):
    """The policy a service's incidents page; null for none."""

    policy_id: int | None = VField(default=None, ge=1, le=_POLICY_ID_MAX)


class ReachQuery(QueryParams):
    """``days`` ahead of now."""

    days: int = VField(default=REACH_DAYS, ge=1, le=COVERAGE_DAYS_MAX)


class OnCallQuery(QueryParams):
    """A service and an instant (now when absent)."""

    service_id: int = VField(ge=1, le=_SERVICE_ID_MAX)
    at: datetime | None = None


def _targets(targets: list[TargetIn]) -> tuple[Target, ...]:
    return tuple(Target(t.kind, t.id) for t in targets)


def _spec(body: PolicyIn) -> PolicySpec:
    return PolicySpec(
        name=body.name,
        description=body.description,
        repeat_count=body.repeat_count,
        levels=tuple(
            LevelSpec(level.timeout_minutes, _targets(level.targets))
            for level in body.levels
        ),
        fallback=_targets(body.fallback),
    )


# ── JSON shapes ──────────────────────────────────────────────────────────────


def target_json(target: Target) -> JSONObject:
    return {"kind": target.kind.value, "id": target.id}


def policy_json(policy: EscalationPolicy, spec: PolicySpec) -> JSONObject:
    return {
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "repeat_count": policy.repeat_count,
        "version": policy.version,
        "levels": [
            {
                "position": position,
                "timeout_minutes": level.timeout_minutes,
                "targets": [target_json(t) for t in level.targets],
            }
            for position, level in enumerate(spec.levels, start=1)
        ],
        "fallback": [target_json(t) for t in spec.fallback],
    }


def summary_json(policy: EscalationPolicy) -> JSONObject:
    return {
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "repeat_count": policy.repeat_count,
        "version": policy.version,
    }


def reach_json(found: ReachReport) -> JSONObject:
    return {
        "start": format_datetime(found.start),
        "end": format_datetime(found.end),
        "reachable": found.reachable,
        "levels": [
            {
                "position": level.position,
                "fallback": level.is_fallback,
                "unreachable": [
                    {
                        "start": format_datetime(span.start),
                        "end": format_datetime(span.end),
                    }
                    for span in level.unreachable
                ],
            }
            for level in found.levels
        ],
    }


def _bounded(policy_id: int) -> int:
    if not 1 <= policy_id <= _POLICY_ID_MAX:
        raise PolicyNotFound(f"no policy {policy_id}")
    return policy_id


# ── Routes ───────────────────────────────────────────────────────────────────


def install_escalation_routes(app: HyperApp, orgs: OrgService) -> None:
    """Register the escalation routes on ``app``; ``orgs`` is the installed
    organization service membership is read through."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_POLICIES_READ))
    writers = (
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
        Require.org_scope(SCOPE_POLICIES_WRITE),
    )

    @app.post("/api/escalation-policies")
    @guard(*writers)
    async def api_create_policy(request, body: PolicyIn):
        """Create a policy; refused unless every level reaches somebody."""
        spec = _spec(body)
        policy = await create_policy(spec, orgs=orgs, by=actor_of(request), db=get_db())
        return Response.json(policy_json(policy, spec), status=201)

    @app.get("/api/escalation-policies")
    @guard(*readers)
    async def api_list_policies(request):
        """The organization's policies."""
        paginator = CursorPagination()
        paginator.page_size = PAGE_SIZE
        paginator.ordering = "id"
        page = await paginator.paginate_queryset(
            EscalationPolicy.objects.using(get_db()), request
        )
        return paginator.get_paginated_response([summary_json(p) for p in page])

    @app.get("/api/escalation-policies/{policy_id:int}")
    @guard(*readers)
    async def api_policy(request, policy_id: int):
        """One policy and its levels."""
        policy, spec = await policy_spec(_bounded(policy_id), get_db())
        return Response.json(policy_json(policy, spec))

    @app.put("/api/escalation-policies/{policy_id:int}")
    @guard(*writers)
    async def api_put_policy(request, policy_id: int, body: PolicyIn):
        """Replace the policy's definition."""
        spec = _spec(body)
        policy = await put_policy(
            _bounded(policy_id), spec, orgs=orgs, by=actor_of(request), db=get_db()
        )
        return Response.json(policy_json(policy, spec))

    @app.delete("/api/escalation-policies/{policy_id:int}")
    @guard(*writers)
    async def api_delete_policy(request, policy_id: int):
        """Delete a policy no service uses."""
        await delete_policy(_bounded(policy_id), by=actor_of(request), db=get_db())
        return Response.json({"id": policy_id, "deleted": True})

    @app.get("/api/escalation-policies/{policy_id:int}/reachability")
    @guard(*readers)
    async def api_reachability(request, policy_id: int, query: ReachQuery):
        """Where the policy's levels reach nobody over the next days, read
        from the present state of its schedules, teams and members (400
        past ``REACH_SCHEDULE_DAYS_MAX`` schedule-days, naming the longest
        horizon this policy may ask for)."""
        found = await report(
            _bounded(policy_id), days=query.days, orgs=orgs, db=get_db()
        )
        return Response.json(reach_json(found))

    @app.put("/api/services/{service_id:int}/escalation-policy")
    @guard(*writers)
    async def api_assign_policy(request, service_id: int, body: AssignIn):
        """Make a policy the one a service's incidents page."""
        service = await assign_policy(
            service_id, body.policy_id, by=actor_of(request), db=get_db()
        )
        return Response.json(
            {"id": service.id, "escalation_policy_id": service.escalation_policy_id}
        )

    @app.get("/api/oncall")
    @guard(*readers)
    async def api_service_oncall(request, query: OnCallQuery):
        """Who an incident of the service pages first at ``at``: its policy's
        first level, each target resolved to the active members it reaches,
        each person once (``escalation_runs.resolve_targets``)."""
        return Response.json(
            await service_on_call(
                query.service_id, instant(query.at, "at"), db=get_db()
            )
        )


async def service_on_call(
    service_id: int, when: datetime, *, db: Database
) -> JSONObject:
    """Who an incident of the service pages first at ``when``: its policy's
    first level, each target resolved to the active members it reaches,
    each person once — the engine's own resolution
    (``escalation_runs.resolve_targets``). 404 for a service the
    organization lacks."""
    service = await PagerService.objects.using(db).filter(id=service_id).first()
    if service is None:
        raise PolicyNotFound(f"no service {service_id}")
    body: JSONObject = {
        "service_id": service.id,
        "policy_id": service.escalation_policy_id,
        "at": format_datetime(when),
        "level": 1,
        "paged": [],
    }
    if service.escalation_policy_id is None:
        return body
    _policy, spec = await policy_spec(service.escalation_policy_id, db)
    paged: list[JSONValue] = [
        {"user_id": r.user_id, "via": r.via.value, "target_id": r.target_id}
        for r in await resolve_targets(spec.levels[0].targets, when, db)
    ]
    body["paged"] = paged
    return body


__all__ = [
    "SCOPE_POLICIES_READ",
    "SCOPE_POLICIES_WRITE",
    "install_escalation_routes",
    "service_on_call",
]
