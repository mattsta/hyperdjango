"""The escalation-policy writer — the one module that writes policies (row B4).

Every table in :mod:`services.hyperpager.models.escalation` declares this
module its write authority. A policy is written WHOLE: :func:`create_policy`
and :func:`put_policy` take a :class:`PolicySpec` (its levels in order, each
with a timeout and targets, and the fallback) and, in one transaction,

* refuse a definition that cannot be paged as stated (:class:`PolicyRefused`,
  400): no level, too many, a timeout out of range, a level with no target,
  the same target twice in a level, no fallback;
* refuse a target the organization does not have — a schedule or team of
  another organization is unreachable through the scoped managers, an account
  that is not an ACTIVE member of the organization is refused by name;
* refuse a definition that reaches nobody (:class:`PolicyUnreachable`, 409,
  naming the level and the first instant range): every level and the
  fallback must reach an active member at every instant of the next
  :data:`REACH_DAYS` days (:mod:`services.hyperpager.reachability`, exact);
* replace the stored levels and targets and raise the policy's ``version``.

What a policy reaches changes under it — a member suspended, a schedule
edited — and nothing here can refuse those writes; the reachability report
(:func:`report`, ``GET /api/escalation-policies/{id}/reachability``) reads
the present state whenever it is asked, and the doctor reads it for every
policy (row A8). One read lays out at most :data:`REACH_SCHEDULE_DAYS_MAX`
schedule-days (distinct schedules × days); a longer horizon is refused (400)
naming the longest this policy may ask for.

``at`` defaults to the platform clock (plan D11). Every verb runs inside the
organization's context; every write records an activity event with its actor.
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.audit import Actor, EntityRef, record_activity
from hyperdjango.auth.user import User
from hyperdjango.boundedmap import ThreadBoundedMap
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgService, require_org_id
from hyperdjango.write_authority import authority_objects
from services.hyperpager import catalog
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation import (
    FALLBACK_POSITION,
    LEVEL_TIMEOUT_MAX_MINUTES,
    MAX_LEVELS,
    MAX_TARGETS_PER_LEVEL,
    POLICY_DESCRIPTION_MAX,
    POLICY_NAME_MAX,
    REPEAT_COUNT_MAX,
    EscalationLevel,
    EscalationPolicy,
    EscalationTarget,
    TargetKind,
)
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.models.teams import Team, TeamMember
from services.hyperpager.oncall import Span, load_definition, materialize
from services.hyperpager.reachability import (
    LevelView,
    ReachReport,
    Target,
    World,
    reach,
)

_THIS = sys.modules[__name__]

REACH_DAYS = 14
"""How far ahead a written policy must reach somebody at every instant."""

REACH_SCHEDULE_DAYS_MAX = (MAX_LEVELS + 1) * MAX_TARGETS_PER_LEVEL * REACH_DAYS
"""The schedule-days one reachability read may lay out: distinct schedules
named × days of horizon. Each schedule is loaded and materialized over the
whole horizon and every one is held at once, so this is the read's memory
and work. Sized so the write-time check — the largest policy (every level
and the fallback naming distinct schedules) over :data:`REACH_DAYS` — always
fits; a longer report is for a policy naming fewer schedules."""

_POLICY_ID_MAX = row_id_ceiling(EscalationPolicy)
_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_ID_MAX: frozendict[TargetKind, int] = frozendict(
    {
        TargetKind.SCHEDULE: row_id_ceiling(Schedule),
        TargetKind.TEAM: row_id_ceiling(Team),
        TargetKind.USER: row_id_ceiling(User),
    }
)


class PolicyRefused(ValueError):
    """A policy that cannot be paged as stated (400)."""


class PolicyNotFound(LookupError):
    """No policy (or service) with that id in the organization (404)."""


class PolicyConflict(ValueError):
    """A second policy of one name, or a policy in use deleted (409)."""


class PolicyUnreachable(ValueError):
    """A definition with a level that reaches nobody for a while (409)."""

    def __init__(self, position: int, gap: Span) -> None:
        level = "the fallback" if position == FALLBACK_POSITION else f"level {position}"
        super().__init__(
            f"{level} reaches nobody from {gap.start.isoformat()} to "
            f"{gap.end.isoformat()}"
        )
        self.position = position
        self.gap = gap


def _unreachable_errors(exc: BaseException) -> dict[str, list[str]]:
    """The 409 body's ``errors``: the level (``0`` is the fallback) and the
    first range it reaches nobody in, as ISO 8601 UTC instants."""
    if isinstance(exc, PolicyUnreachable):
        return {
            "unreachable": [
                str(exc.position),
                exc.gap.start.isoformat(),
                exc.gap.end.isoformat(),
            ]
        }
    return {}


register_exception_status(PolicyRefused, 400, safe_detail=True)
register_exception_status(PolicyNotFound, 404, safe_detail=True)
register_exception_status(PolicyConflict, 409, safe_detail=True)
register_exception_status(
    PolicyUnreachable, 409, safe_detail=True, errors=_unreachable_errors
)


@dataclass(frozen=True, slots=True)
class LevelSpec:
    """One level: page ``targets``, wait ``timeout_minutes`` for an ack."""

    timeout_minutes: int
    targets: tuple[Target, ...]


@dataclass(frozen=True, slots=True)
class PolicySpec:
    """A whole policy definition."""

    name: str
    levels: tuple[LevelSpec, ...]
    fallback: tuple[Target, ...]
    description: str = ""
    repeat_count: int = 0

    def views(self) -> tuple[LevelView, ...]:
        """The levels as the checker reads them, the fallback at position 0."""
        return (
            *(
                LevelView(position, level.targets)
                for position, level in enumerate(self.levels, start=1)
            ),
            LevelView(FALLBACK_POSITION, self.fallback),
        )


def _targets(targets: tuple[Target, ...], where: str) -> None:
    if not 1 <= len(targets) <= MAX_TARGETS_PER_LEVEL:
        raise PolicyRefused(f"{where} names 1 to {MAX_TARGETS_PER_LEVEL} targets")
    if len(set(targets)) != len(targets):
        raise PolicyRefused(f"{where} names one target twice")
    for target in targets:
        if not 1 <= target.id <= _ID_MAX[target.kind]:
            raise PolicyRefused(f"{where}: no {target.kind.value} {target.id}")


def checked(spec: PolicySpec) -> PolicySpec:
    """``spec``, or the refusal naming what cannot be paged as stated."""
    if not 1 <= len(spec.name) <= POLICY_NAME_MAX:
        raise PolicyRefused(f"a policy name is 1 to {POLICY_NAME_MAX} characters")
    if len(spec.description) > POLICY_DESCRIPTION_MAX:
        raise PolicyRefused(
            f"a description is at most {POLICY_DESCRIPTION_MAX} characters"
        )
    if not 0 <= spec.repeat_count <= REPEAT_COUNT_MAX:
        raise PolicyRefused(f"repeat_count is 0 to {REPEAT_COUNT_MAX}")
    if not 1 <= len(spec.levels) <= MAX_LEVELS:
        raise PolicyRefused(f"a policy has 1 to {MAX_LEVELS} levels")
    for position, level in enumerate(spec.levels, start=1):
        if not 1 <= level.timeout_minutes <= LEVEL_TIMEOUT_MAX_MINUTES:
            raise PolicyRefused(
                f"level {position}: a timeout is 1 to "
                f"{LEVEL_TIMEOUT_MAX_MINUTES} minutes"
            )
        _targets(level.targets, f"level {position}")
    _targets(spec.fallback, "the fallback")
    return spec


def _ids(spec_targets: list[Target], kind: TargetKind) -> list[int]:
    return sorted({t.id for t in spec_targets if t.kind is kind})


async def _require_targets(
    spec: PolicySpec, orgs: OrgService, org_id: int, db: Database
) -> None:
    every = [t for view in spec.views() for t in view.targets]
    schedules = _ids(every, TargetKind.SCHEDULE)
    teams = _ids(every, TargetKind.TEAM)
    users = _ids(every, TargetKind.USER)
    found = (
        set(
            await Schedule.objects.using(db)
            .filter(id__in=schedules)
            .values_list("id", flat=True)
            .all()
        )
        if schedules
        else set()
    )
    if missing := sorted(set(schedules) - found):
        raise PolicyRefused(f"no schedules {missing} in this organization")
    found = (
        set(
            await Team.objects.using(db)
            .filter(id__in=teams)
            .values_list("id", flat=True)
            .all()
        )
        if teams
        else set()
    )
    if missing := sorted(set(teams) - found):
        raise PolicyRefused(f"no teams {missing} in this organization")
    if users:
        active = await orgs.active_members(org_id, users)
        if missing := sorted(set(users) - active):
            raise PolicyRefused(
                f"accounts {missing} are not active members of this organization"
            )


async def world_for(
    views: tuple[LevelView, ...],
    start: datetime,
    end: datetime,
    *,
    orgs: OrgService,
    db: Database,
) -> World:
    """What ``views``' targets resolve to over ``[start, end)``, now.

    Raises:
        PolicyRefused: the schedules named × the horizon's days pass
            :data:`REACH_SCHEDULE_DAYS_MAX` (refused before any is loaded,
            naming the longest horizon this policy may ask for).
    """
    org_id = require_org_id()
    every = [t for view in views for t in view.targets]
    schedules = _ids(every, TargetKind.SCHEDULE)
    days = -((start - end) // timedelta(days=1))
    if schedules and len(schedules) * days > REACH_SCHEDULE_DAYS_MAX:
        raise PolicyRefused(
            f"{len(schedules)} schedules over {days} days is "
            f"{len(schedules) * days} schedule-days; a reachability read lays "
            f"out at most {REACH_SCHEDULE_DAYS_MAX} — at most "
            f"{REACH_SCHEDULE_DAYS_MAX // len(schedules)} days for this policy"
        )
    on_call = {}
    for schedule_id in schedules:
        definition = await load_definition(schedule_id, start, end, db=db)
        on_call[schedule_id] = tuple(materialize(definition, start, end))
    team_ids = _ids(every, TargetKind.TEAM)
    members: dict[int, set[int]] = {team_id: set() for team_id in team_ids}
    if team_ids:
        for row in (
            await TeamMember.objects.using(db).filter(team_id__in=team_ids).all()
        ):
            members[row.team_id].add(row.user_id)
    accounts = (
        set(_ids(every, TargetKind.USER))
        | {u for ids in members.values() for u in ids}
        | {c.user_id for covers in on_call.values() for c in covers}
    )
    active = await orgs.active_members(org_id, sorted(accounts)) if accounts else set()
    return World(
        active=frozenset(active),
        team_members=frozendict({k: frozenset(v) for k, v in members.items()}),
        on_call=frozendict(on_call),
    )


async def _check_reach(
    spec: PolicySpec, at: datetime, orgs: OrgService, db: Database
) -> ReachReport:
    end = at + timedelta(days=REACH_DAYS)
    views = spec.views()
    report = reach(views, await world_for(views, at, end, orgs=orgs, db=db), at, end)
    first = report.first_gap()
    if first is not None:
        raise PolicyUnreachable(first.position, first.unreachable[0])
    return report


async def _write_levels(policy_id: int, spec: PolicySpec, db: Database) -> None:
    for view, timeout in (
        *(
            (view, level.timeout_minutes)
            for view, level in zip(spec.views(), spec.levels, strict=False)
        ),
        (spec.views()[-1], 0),
    ):
        level = EscalationLevel(
            policy_id=policy_id, position=view.position, timeout_minutes=timeout
        )
        await level.save(db=db)
        await (
            authority_objects(EscalationTarget, _THIS)
            .using(db)
            .bulk_create(
                [
                    EscalationTarget(
                        level_id=level.id,
                        kind=t.kind,
                        schedule_id=t.id if t.kind is TargetKind.SCHEDULE else None,
                        user_id=t.id if t.kind is TargetKind.USER else None,
                        team_id=t.id if t.kind is TargetKind.TEAM else None,
                    )
                    for t in view.targets
                ]
            )
        )


def _conflict(exc: IntegrityError, name: str) -> PolicyConflict:
    if not is_unique_violation(exc):
        raise exc
    return PolicyConflict(f"this organization already has a policy named {name!r}")


async def create_policy(
    spec: PolicySpec,
    *,
    orgs: OrgService,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> EscalationPolicy:
    """A new policy, refused unless it reaches somebody throughout
    :data:`REACH_DAYS` from ``at``."""
    org_id = require_org_id()
    checked(spec)
    async with db.transaction():
        await _require_targets(spec, orgs, org_id, db)
        await _check_reach(spec, at if at is not None else utc_now(), orgs, db)
        policy = EscalationPolicy(
            name=spec.name, description=spec.description, repeat_count=spec.repeat_count
        )
        try:
            await policy.save(db=db)
        except IntegrityError as exc:
            raise _conflict(exc, spec.name) from None
        await _write_levels(policy.id, spec, db)
        # The policy is configuration: held per generation by run_plan.
        await CONFIG_WATCH.raise_in(db, require_org_id())
        await record_activity(
            "escalation_policy.created",
            EntityRef("escalation_policy", policy.id),
            actor=by,
            detail={"version": policy.version, "levels": len(spec.levels)},
        )
    return policy


async def _locked(policy_id: int, db: Database) -> EscalationPolicy:
    if not 1 <= policy_id <= _POLICY_ID_MAX:
        raise PolicyNotFound(f"no policy {policy_id}")
    found = (
        await EscalationPolicy.objects.using(db)
        .filter(id=policy_id)
        .select_for_update()
        .first()
    )
    if found is None:
        raise PolicyNotFound(f"no policy {policy_id}")
    return found


async def put_policy(
    policy_id: int,
    spec: PolicySpec,
    *,
    orgs: OrgService,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> EscalationPolicy:
    """Replace ``policy_id``'s whole definition (its ``version`` raised),
    refused as :func:`create_policy` refuses."""
    org_id = require_org_id()
    checked(spec)
    async with db.transaction():
        await _locked(policy_id, db)
        await _require_targets(spec, orgs, org_id, db)
        await _check_reach(spec, at if at is not None else utc_now(), orgs, db)
        policies = authority_objects(EscalationPolicy, _THIS).using(db)
        try:
            await policies.filter(id=policy_id).update(
                name=spec.name,
                description=spec.description,
                repeat_count=spec.repeat_count,
                version=F("version") + 1,
            )
        except IntegrityError as exc:
            raise _conflict(exc, spec.name) from None
        await (
            authority_objects(EscalationLevel, _THIS)
            .using(db)
            .filter(policy_id=policy_id)
            .delete()
        )
        await _write_levels(policy_id, spec, db)
        policy = await EscalationPolicy.objects.using(db).filter(id=policy_id).first()
        assert policy is not None  # locked above
        # The policy is configuration: held per generation by run_plan.
        await CONFIG_WATCH.raise_in(db, require_org_id())
        await record_activity(
            "escalation_policy.updated",
            EntityRef("escalation_policy", policy_id),
            actor=by,
            detail={"version": policy.version, "levels": len(spec.levels)},
        )
    return policy


async def delete_policy(policy_id: int, *, by: Actor, db: Database) -> None:
    """Delete a policy no service uses (409 while one does)."""
    require_org_id()
    async with db.transaction():
        await _locked(policy_id, db)
        users = (
            await PagerService.objects.using(db)
            .filter(escalation_policy_id=policy_id)
            .values_list("id", flat=True)
            .all()
        )
        if users:
            raise PolicyConflict(
                f"policy {policy_id} pages for services {sorted(users)}; assign "
                f"them another first"
            )
        await (
            authority_objects(EscalationPolicy, _THIS)
            .using(db)
            .filter(id=policy_id)
            .delete()
        )
        # The policy is configuration: held per generation by run_plan.
        await CONFIG_WATCH.raise_in(db, require_org_id())
        await record_activity(
            "escalation_policy.deleted",
            EntityRef("escalation_policy", policy_id),
            actor=by,
        )


async def assign_policy(
    service_id: int, policy_id: int | None, *, by: Actor, db: Database
) -> PagerService:
    """Make ``policy_id`` the one ``service_id``'s incidents page (None: none)."""
    require_org_id()
    if not 1 <= service_id <= _SERVICE_ID_MAX:
        raise PolicyNotFound(f"no service {service_id}")
    async with db.transaction():
        if policy_id is not None:
            # Locked, so a concurrent delete of the policy waits for this.
            if not 1 <= policy_id <= _POLICY_ID_MAX or not (
                await EscalationPolicy.objects.using(db)
                .filter(id=policy_id)
                .select_for_update()
                .exists()
            ):
                raise PolicyNotFound(f"no policy {policy_id}")
        moved = await catalog.set_escalation_policy(service_id, policy_id, db=db)
        if not moved:
            raise PolicyNotFound(f"no service {service_id}")
        await record_activity(
            "pager_service.policy_assigned",
            EntityRef("pager_service", service_id),
            actor=by,
            detail={"policy_id": policy_id},
        )
        service = await PagerService.objects.using(db).filter(id=service_id).first()
    assert service is not None
    return service


async def policy_spec(
    policy_id: int, db: Database
) -> tuple[EscalationPolicy, PolicySpec]:
    """``policy_id`` and its stored definition, read back."""
    require_org_id()
    if not 1 <= policy_id <= _POLICY_ID_MAX:
        raise PolicyNotFound(f"no policy {policy_id}")
    policy = await EscalationPolicy.objects.using(db).filter(id=policy_id).first()
    if policy is None:
        raise PolicyNotFound(f"no policy {policy_id}")
    levels = (
        await EscalationLevel.objects.using(db)
        .filter(policy_id=policy_id)
        .order_by("position")
        .all()
    )
    rows = (
        await EscalationTarget.objects.using(db)
        .filter(level_id__in=[level.id for level in levels])
        .order_by("id")
        .all()
    )
    by_level: dict[int, list[Target]] = {level.id: [] for level in levels}
    for row in rows:
        named = {
            TargetKind.SCHEDULE: row.schedule_id,
            TargetKind.USER: row.user_id,
            TargetKind.TEAM: row.team_id,
        }[row.kind]
        assert named is not None  # the one-kind check
        by_level[row.level_id].append(Target(row.kind, named))
    proper = [level for level in levels if level.position != FALLBACK_POSITION]
    fallback = next(level for level in levels if level.position == FALLBACK_POSITION)
    return policy, PolicySpec(
        name=policy.name,
        description=policy.description,
        repeat_count=policy.repeat_count,
        levels=tuple(
            LevelSpec(level.timeout_minutes, tuple(by_level[level.id]))
            for level in proper
        ),
        fallback=tuple(by_level[fallback.id]),
    )


@dataclass(frozen=True, slots=True)
class PolicyPlan:
    """What a run starts from: the policy's id, version and definition."""

    policy_id: int
    version: int
    spec: PolicySpec


@dataclass(frozen=True, slots=True)
class _HeldPlan:
    generation: int
    plan: PolicyPlan


PLANS_PER_THREAD = 1024
"""Policy plans one thread holds; past it the plan held longest gives way and
is read again when a run next needs it."""

_PLANS = ThreadBoundedMap[tuple[str, int, int], _HeldPlan](
    "hyperpager.policy_plans", PLANS_PER_THREAD
)


async def run_plan(policy_id: int, db: Database) -> PolicyPlan:
    """``policy_id``'s plan for a run, held per thread at the organization's
    configuration generation (every policy write raises it): an incident's
    escalation reads the policy's three tables only when a write moved it."""
    tenant_id = require_org_id()
    generation = await CONFIG_WATCH.current(db, tenant_id)
    held = _PLANS.mine()
    key = (database_tag(db), tenant_id, policy_id)
    found = held.get(key)
    if found is not None and found.generation == generation:
        return found.plan
    policy, spec = await policy_spec(policy_id, db)
    plan = PolicyPlan(policy.id, policy.version, spec)
    held[key] = _HeldPlan(generation, plan)
    return plan


async def report(
    policy_id: int,
    *,
    days: int = REACH_DAYS,
    at: datetime | None = None,
    orgs: OrgService,
    db: Database,
) -> ReachReport:
    """Where ``policy_id``'s levels reach nobody over the next ``days`` days,
    from the present state of its schedules and the organization."""
    _policy, spec = await policy_spec(policy_id, db)
    start = at if at is not None else utc_now()
    end = start + timedelta(days=days)
    views = spec.views()
    return reach(
        views, await world_for(views, start, end, orgs=orgs, db=db), start, end
    )


async def delete_all(*, db: Database) -> int:
    """Every policy of the acting organization (the organization's purge;
    its services, which reference them, are deleted first)."""
    require_org_id()
    return await authority_objects(EscalationPolicy, _THIS).using(db).delete()


for _cls in (LevelSpec, PolicySpec, PolicyPlan, _HeldPlan):
    pin_class(_cls)
del _cls

__all__ = [
    "REACH_DAYS",
    "REACH_SCHEDULE_DAYS_MAX",
    "LevelSpec",
    "PolicyConflict",
    "PolicyNotFound",
    "PolicyRefused",
    "PolicySpec",
    "PolicyUnreachable",
    "assign_policy",
    "checked",
    "create_policy",
    "delete_all",
    "delete_policy",
    "PolicyPlan",
    "policy_spec",
    "run_plan",
    "put_policy",
    "report",
    "world_for",
]
