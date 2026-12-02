"""The escalation engine — the one writer of runs and pages (row B6, I5, I7).

When an incident ends its intake still triggered, :func:`start` takes its
service's escalation policy as it is then (the run's ``plan``), pages level
1, and schedules the level's timeout as a deadline
(``hyperdjango.deadlines``, kind :data:`STEP_KIND`, subject the run, seq the
step). Each deadline that fires is :func:`_on_step`: under the incident's
lock it re-reads the run and the incident and, while the incident is still
triggered and the run still at that step, pages the next level — level 1
again for each of the policy's ``repeat_count`` further rounds, then the
fallback, after which the run is EXHAUSTED and schedules nothing (I5).

Acknowledging or resolving the incident is :func:`stop`, called by the
incident machine under the same lock: the run leaves RUNNING and its pending
deadline is cancelled. A step whose deadline was already being fired finds
the run stopped (or a later step) and pages nobody — so after an
acknowledgement no level is paged again (I7), whichever of the two
transactions commits first.

Who a level pages is decided when it pages (:func:`resolve_targets`): a
user target's account, a team's members, a schedule's person on call at the
instant — each only when an ACTIVE member of the organization, each person
once per step.

Deadlines are due by the platform clock: the step instants are the intake's
receive instant and each fire's bound ``at`` (plan D11).
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.audit import SYSTEM_ACTOR, Actor, EntityRef, record_activity
from hyperdjango.auth.user import User
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    cancel,
    register_deadline_kind,
    schedule,
)
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.hyperpager import bus, observability, paging
from services.hyperpager.bus import Subject, Transition, status_data
from services.hyperpager.decide import decide_level, decide_page, service_view
from services.hyperpager.escalation import LevelSpec, PolicySpec, run_plan
from services.hyperpager.lookup import on_call
from services.hyperpager.models.escalation import FALLBACK_POSITION, TargetKind
from services.hyperpager.models.escalation_runs import EscalationRun, Page, RunState
from services.hyperpager.models.incidents import Incident, IncidentState
from services.hyperpager.models.teams import TeamMember
from services.hyperpager.reachability import Target
from services.hyperpager.rules.model import LevelMode

_THIS = sys.modules[__name__]

_pages_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_escalation_steps_total",
    "Escalation steps, by whether they paged anyone (paged) or no target "
    "resolved to an active member (nobody).",
    label_names=("outcome",),
)
_quiet_levels_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_quiet_levels_total",
    "Escalation steps whose people were all quiet and escalating through, by "
    "what the level-stage rules decided: proceed (the next level at once) or "
    "wait (this level's timeout).",
    label_names=("decision",),
)
_unrouted_total = _tel_metrics.Counter(
    "hyperdjango_pager_unrouted_total",
    "Incidents (or re-triggers) whose service has no escalation policy.",
)

STEP_KIND = "pager.escalation_step"
"""The deadline kind of a level's timeout."""
RUN_SUBJECT = "escalation_run"


@dataclass(frozen=True, slots=True)
class Reached:
    """One person a target reaches, and the target that reached them."""

    user_id: int
    via: TargetKind
    target_id: int


def _count_on_commit(
    db: Database, counter: _tel_metrics.CounterVec, labels: tuple[str, ...]
) -> None:
    """Bump ``counter`` when the caller's transaction commits (now, outside
    one): a step or a page that rolls back counted nothing (row C46)."""

    def count() -> None:
        counter.inc_tuple(labels)

    db.on_commit(count)


async def resolve_targets(
    targets: tuple[Target, ...], at: datetime, db: Database
) -> list[Reached]:
    """The ACTIVE members ``targets`` reach at ``at``, each once (by the
    first target that reaches them), in target order."""
    org_id = require_org_id()
    team_ids = sorted({t.id for t in targets if t.kind is TargetKind.TEAM})
    members: dict[int, list[int]] = {team_id: [] for team_id in team_ids}
    if team_ids:
        for row in (
            await TeamMember.objects.using(db)
            .filter(team_id__in=team_ids)
            .order_by("id")
            .all()
        ):
            members[row.team_id].append(row.user_id)
    found: list[Reached] = []
    for target in targets:
        if target.kind is TargetKind.USER:
            found.append(Reached(target.id, target.kind, target.id))
        elif target.kind is TargetKind.TEAM:
            found.extend(Reached(u, target.kind, target.id) for u in members[target.id])
        else:
            answer = await on_call(target.id, at, db=db)
            if answer.on_call is not None:
                found.append(Reached(answer.on_call.user_id, target.kind, target.id))
    if not found:
        return []
    active = await active_members(db, org_id, sorted({r.user_id for r in found}))
    seen: set[int] = set()
    reached: list[Reached] = []
    for r in found:
        if r.user_id in active and r.user_id not in seen:
            seen.add(r.user_id)
            reached.append(r)
    return reached


# ── The plan a run carries ───────────────────────────────────────────────────


def _targets_json(targets: tuple[Target, ...]) -> list[JSONValue]:
    return [{"kind": t.kind.value, "id": t.id} for t in targets]


def plan_of(spec: PolicySpec) -> dict[str, JSONValue]:
    """The run's copy of a policy definition."""
    return {
        "repeat_count": spec.repeat_count,
        "levels": [
            {
                "timeout_minutes": level.timeout_minutes,
                "targets": _targets_json(level.targets),
            }
            for level in spec.levels
        ],
        "fallback": _targets_json(spec.fallback),
    }


def _targets_of(raw: JSONValue) -> tuple[Target, ...]:
    assert isinstance(raw, list)
    targets: list[Target] = []
    for item in raw:
        assert isinstance(item, dict)
        kind, target_id = item["kind"], item["id"]
        assert isinstance(kind, str) and isinstance(target_id, int)
        targets.append(Target(TargetKind(kind), target_id))
    return tuple(targets)


def levels_of(plan: dict[str, JSONValue]) -> tuple[LevelSpec, ...]:
    raw = plan["levels"]
    assert isinstance(raw, list)
    levels: list[LevelSpec] = []
    for item in raw:
        assert isinstance(item, dict)
        timeout = item["timeout_minutes"]
        assert isinstance(timeout, int)
        levels.append(LevelSpec(timeout, _targets_of(item["targets"])))
    return tuple(levels)


def next_position(
    plan: dict[str, JSONValue], level: int, round_: int
) -> tuple[int, int]:
    """The ``(level, round)`` paged after ``level`` of ``round_`` times out:
    the next level, level 1 of the next round, or the fallback."""
    repeat = plan["repeat_count"]
    assert isinstance(repeat, int)
    if level < len(levels_of(plan)):
        return level + 1, round_
    if round_ < repeat:
        return 1, round_ + 1
    return FALLBACK_POSITION, round_


def _level_targets(plan: dict[str, JSONValue], level: int) -> tuple[Target, ...]:
    if level == FALLBACK_POSITION:
        return _targets_of(plan["fallback"])
    return levels_of(plan)[level - 1].targets


# ── Writes ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Paged:
    """What one step's paging did: who it reached, and whether its level
    gives way to the next at once (everyone it reached is quiet and
    escalating through, and the level-stage rules say proceed)."""

    reached: list[Reached]
    proceed: bool


async def _plans(
    reached: list[Reached], incident: Incident, level: int, at: datetime, db: Database
) -> list[paging.PagePlan]:
    """What the page-stage rules decide for each person reached."""
    view = await service_view(incident.service_id, db)
    assert view is not None  # the incident's foreign key
    ids = [r.user_id for r in reached]
    names = {
        u.id: u.username for u in await User.objects.using(db).filter(id__in=ids).all()
    }
    plans: list[paging.PagePlan] = []
    for person in reached:
        window = await paging.quiet_of(person.user_id, db)
        quiet = window is not None and window.contains(at)
        decision = await decide_page(
            incident,
            level,
            names.get(person.user_id, ""),
            quiet,
            view,
            user_id=person.user_id,
            at=at,
            db=db,
        )
        plans.append(paging.PagePlan(decision, window, quiet))
    return plans


async def _page(
    run: EscalationRun, incident: Incident, at: datetime, actor: Actor, db: Database
) -> Paged:
    targets = _level_targets(run.plan, run.level)
    reached = await resolve_targets(targets, at, db)
    _count_on_commit(db, _pages_total, ("paged" if reached else "nobody",))
    if not reached:
        # Every target resolved to nobody active (a schedule's gap, members
        # suspended since the policy was checked): the step still advances,
        # and this is the trace that it paged no one.
        logger.warning(
            "incident {incident}: escalation step {step} (level {level}) reached nobody",
            incident=run.incident_id,
            step=run.step,
            level=run.level,
        )
    proceed = False
    level_trace: JSONValue = None
    if reached:
        plans = await _plans(reached, incident, run.level, at, db)
        # The intake under way, if this is one, has its I10 instant: its
        # pages are written now (row C15), and carry what it measured (C38).
        intake_us = observability.paged()
        pages = await (
            authority_objects(Page, _THIS)
            .using(db)
            .bulk_create(
                [
                    Page(
                        run_id=run.id,
                        incident_id=run.incident_id,
                        step=run.step,
                        level=run.level,
                        round=run.round,
                        user_id=r.user_id,
                        via=r.via.value,
                        target_id=r.target_id,
                        at=at,
                        intake_us=intake_us,
                        decision=plan.decision.trace,
                    )
                    for r, plan in zip(reached, plans, strict=True)
                ]
            )
        )
        # Each page's messages, as the person's plan says (sent now, due
        # later, held to the end of their quiet hours, or withheld).
        await paging.on_pages(list(zip(pages, plans, strict=True)), incident, db)
        if run.level != FALLBACK_POSITION and all(p.escalates_through for p in plans):
            view = await service_view(incident.service_id, db)
            assert view is not None  # the incident's foreign key
            level_decision = await decide_level(incident, run.level, view, at=at, db=db)
            proceed = level_decision.mode is LevelMode.PROCEED
            level_trace = level_decision.trace
            _count_on_commit(
                db, _quiet_levels_total, ("proceed" if proceed else "wait",)
            )
    await record_activity(
        "escalation.paged",
        EntityRef("incident", run.incident_id),
        actor=actor,
        detail={
            "run": run.id,
            "step": run.step,
            "level": run.level,
            "round": run.round,
            "users": [r.user_id for r in reached],
            "all_quiet": level_trace is not None,
            "proceed": proceed,
            "level_decision": level_trace,
        },
    )
    await bus.publish(
        Transition(
            Subject.ESCALATION,
            run.id,
            run.step,
            "paged",
            at,
            actor,
            run.tenant_id,
            incident.service_id,
            status_data(
                incident_id=incident.id,
                level=run.level,
                round=run.round,
                paged=len(reached),
                proceed=proceed or None,
            ),
        ),
        db,
    )
    return Paged(reached, proceed)


async def _schedule_timeout(
    run: EscalationRun, at: datetime, db: Database, *, proceed: bool = False
) -> None:
    """The step's deadline: the level's timeout after ``at`` — or ``at``
    itself when the level gives way at once (``proceed``)."""
    if run.level == FALLBACK_POSITION:
        return
    timeout = levels_of(run.plan)[run.level - 1].timeout_minutes
    await schedule(
        STEP_KIND,
        EntityRef(RUN_SUBJECT, run.id),
        at if proceed else at + timedelta(minutes=timeout),
        seq=run.step,
        db=db,
    )


async def start(
    incident: Incident, *, now: datetime, actor: Actor, db: Database
) -> EscalationRun | None:
    """Start ``incident``'s run at ``now`` (inside the intake's transaction,
    which holds the incident's lock), paging the policy its rules decided
    (``incident.policy_id``); None when there is none — recorded as
    ``incident.unrouted``."""
    if incident.policy_id is None:
        _unrouted_total.inc()
        logger.warning(
            "incident {incident}: no escalation policy (service {service}) — "
            "nobody is paged",
            incident=incident.id,
            service=incident.service_id,
        )
        await record_activity(
            "incident.unrouted",
            EntityRef("incident", incident.id),
            actor=actor,
            detail={"service_id": incident.service_id},
        )
        return None
    held = await run_plan(incident.policy_id, db)
    run = EscalationRun(
        incident_id=incident.id,
        policy_id=held.policy_id,
        policy_version=held.version,
        plan=plan_of(held.spec),
        state=RunState.RUNNING,
        step=1,
        level=1,
        round=0,
        started_at=now,
    )
    await run.save(db=db)
    paged = await _page(run, incident, now, actor, db)
    await _schedule_timeout(run, now, db, proceed=paged.proceed)
    return run


async def stop(
    incident_id: int, *, state: RunState, at: datetime, actor: Actor, db: Database
) -> None:
    """End the incident's running run as ``state`` and cancel its pending
    timeout (the caller holds the incident's lock)."""
    run = (
        await EscalationRun.objects.using(db)
        .filter(incident_id=incident_id, state=RunState.RUNNING)
        .first()
    )
    if run is None:
        return
    await (
        authority_objects(EscalationRun, _THIS)
        .using(db)
        .filter(id=run.id, state=RunState.RUNNING)
        .update(state=state, ended_at=at)
    )
    await cancel(STEP_KIND, EntityRef(RUN_SUBJECT, run.id), db=db)
    await record_activity(
        "escalation.stopped",
        EntityRef("incident", incident_id),
        actor=actor,
        detail={"run": run.id, "state": state.value, "step": run.step},
    )
    service_id = (
        await Incident.objects.using(db)
        .filter(id=incident_id)
        .values_list("service_id", flat=True)
        .first()
    )
    assert service_id is not None  # the run's incident, whose lock is held
    await bus.publish(
        Transition(
            Subject.ESCALATION,
            run.id,
            run.step,
            "stopped",
            at,
            actor,
            run.tenant_id,
            service_id,
            status_data(incident_id=incident_id, state=state.value),
        ),
        db,
    )


REASSIGN_TIMEOUT_MINUTES = 30
"""How long a person an incident was handed to has before it pages them again."""


def user_plan(user_id: int) -> dict[str, JSONValue]:
    """A run's plan that pages one person, and again, until answered."""
    target = {"kind": TargetKind.USER.value, "id": user_id}
    return {
        "repeat_count": 0,
        "levels": [{"timeout_minutes": REASSIGN_TIMEOUT_MINUTES, "targets": [target]}],
        "fallback": [target],
    }


async def restart(
    incident: Incident,
    *,
    now: datetime,
    actor: Actor,
    db: Database,
    plan: dict[str, JSONValue] | None = None,
) -> EscalationRun | None:
    """Run ``incident``'s escalation again from level 1 at ``now`` (it was
    triggered again, or handed to someone): with ``plan``, else the policy
    the incident's rules decided (``incident.policy_id``), as it is now. The incident's one run row goes on — its step keeps
    counting, so every step's deadline stays its own — and its pending
    timeout is cancelled. None when there is nothing to run (no policy)."""
    run = await EscalationRun.objects.using(db).filter(incident_id=incident.id).first()
    policy_id: int | None = None
    version = 1 if run is None else run.policy_version
    if plan is None:
        if incident.policy_id is None:
            _unrouted_total.inc()
            await record_activity(
                "incident.unrouted",
                EntityRef("incident", incident.id),
                actor=actor,
                detail={"service_id": incident.service_id},
            )
            return None
        held = await run_plan(incident.policy_id, db)
        plan, policy_id, version = plan_of(held.spec), held.policy_id, held.version
    if run is None:
        run = EscalationRun(
            incident_id=incident.id,
            policy_id=policy_id,
            policy_version=version,
            plan=plan,
            state=RunState.RUNNING,
            step=1,
            level=1,
            round=0,
            started_at=now,
        )
        await run.save(db=db)
    else:
        await cancel(STEP_KIND, EntityRef(RUN_SUBJECT, run.id), db=db)
        step = run.step + 1
        await (
            authority_objects(EscalationRun, _THIS)
            .using(db)
            .filter(id=run.id)
            .update(
                policy_id=policy_id,
                policy_version=version,
                plan=plan,
                state=RunState.RUNNING,
                step=step,
                level=1,
                round=0,
                ended_at=None,
            )
        )
        run.policy_id, run.policy_version, run.plan = policy_id, version, plan
        run.state, run.step, run.level, run.round = RunState.RUNNING, step, 1, 0
    await record_activity(
        "escalation.restarted",
        EntityRef("incident", incident.id),
        actor=actor,
        detail={"run": run.id, "step": run.step},
    )
    paged = await _page(run, incident, now, actor, db)
    await _schedule_timeout(run, now, db, proceed=paged.proceed)
    return run


_STOPPED_BY: frozendict[IncidentState, RunState] = frozendict(
    {
        IncidentState.ACKNOWLEDGED: RunState.ACKNOWLEDGED,
        IncidentState.RESOLVED: RunState.RESOLVED,
    }
)


def stopped_by(state: IncidentState) -> RunState | None:
    """The state a run ends in when its incident moves to ``state``."""
    return _STOPPED_BY.get(state)


async def _on_step(due: Due, db: Database) -> None:
    """A level's timeout fired: page the next level, unless the incident or
    the run moved on (then nothing)."""
    async with observability.TRACER.start_span_async("pager.escalation.step") as span:
        if span.handle != 0:
            span.set_attr_int("pager.run_id", due.subject.id)
            span.set_attr_int("pager.step", due.seq)
        await _step(due, db)


async def _step(due: Due, db: Database) -> None:
    first = await EscalationRun.objects.using(db).filter(id=due.subject.id).first()
    if first is None:
        return  # its incident was deleted
    await locked_key(db, Incident._meta.table, first.incident_id)
    run = await EscalationRun.objects.using(db).filter(id=due.subject.id).first()
    if run is None or run.state is not RunState.RUNNING or run.step != due.seq:
        return
    incident = await Incident.objects.using(db).filter(id=run.incident_id).first()
    assert incident is not None  # the run's foreign key
    ended = stopped_by(incident.state)
    if ended is not None:
        await stop(incident.id, state=ended, at=due.at, actor=SYSTEM_ACTOR, db=db)
        return
    level, round_ = next_position(run.plan, run.level, run.round)
    exhausted = level == FALLBACK_POSITION
    step = run.step + 1
    await (
        authority_objects(EscalationRun, _THIS)
        .using(db)
        .filter(id=run.id, state=RunState.RUNNING, step=run.step)
        .update(
            step=step,
            level=level,
            round=round_,
            state=RunState.EXHAUSTED if exhausted else RunState.RUNNING,
            ended_at=due.at if exhausted else None,
        )
    )
    run.step, run.level, run.round = step, level, round_
    paged = await _page(run, incident, due.at, SYSTEM_ACTOR, db)
    await _schedule_timeout(run, due.at, db, proceed=paged.proceed)
    # How late the level fired, from when it was first due (a retried
    # attempt's own instant would hide the retries), counted only when its
    # pages commit — an attempt that rolls back fired nothing (row C37).
    late = due.at - due.first_due_at
    db.on_commit(lambda: observability.step_fired(late))


register_deadline_kind(DeadlineKind(STEP_KIND, _on_step))

for _cls in (Reached,):
    pin_class(_cls)
del _cls

__all__ = [
    "RUN_SUBJECT",
    "STEP_KIND",
    "Reached",
    "next_position",
    "plan_of",
    "user_plan",
    "resolve_targets",
    "restart",
    "start",
    "stop",
    "stopped_by",
]
