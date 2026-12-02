"""The incident machine — the one writer of incidents (plan row B3, §5.1).

Every change of an incident's state is :func:`_transition`: a
compare-and-set on the state it was read in (a racing writer that moved it
first makes this one a no-op answer, never a second move), the ``seq``
raised, a row of the transition log and an activity event — one
transaction. The allowed moves are :data:`MOVES`; anything else is
``IncidentRefused`` (409).

What moves an incident:

* the event intake (:func:`on_alerts`, called inside its transaction): a new
  alert is grouped (``services.hyperpager.grouping``: per alert, the
  window, equal content or similar content — what a rule decided on the
  event that decides the alert, else its service's settings) — and an incident's
  urgency is its service's rule applied to the alert's severity; a source
  acknowledging an alert acknowledges its triggered incident; a resolved
  alert resolves its incident by its ``resolution`` (what the incident-stage
  routing rules decided, by default the service's ``resolution_rule``) — every
  alert resolved (``all_alerts``), any one (``any_alert``), or never
  (``human_only``: a person, or the auto-resolve, does);
* a person (or a key acting for one): :func:`acknowledge`, :func:`resolve`,
  :func:`snooze` (an acknowledged incident, until an instant), :func:`reassign`
  (paged to one member now — an acknowledged incident is triggered again);
* deadlines (``hyperdjango.deadlines``): the service's ack timeout
  (:data:`ACK_TIMEOUT_KIND`, seq the acknowledgement's) and the latest
  snooze's end (:data:`SNOOZE_END_KIND`, seq the snooze count) trigger an
  acknowledged incident again — each only if nothing moved it since. Every
  re-trigger restarts the escalation from level 1.
  The service's auto-resolve (:data:`AUTO_RESOLVE_KIND`, seq the trigger
  count) resolves an incident still open that long after it was last
  triggered.
* A person's resolve leaves the incident's alerts to their sources (the
  fold is theirs): a source still triggering one opens a new incident.

A resolved incident stays resolved. A later alert of the same key is a new
lifetime (row B2), grouped like any new alert; a source that triggers an
alert still open under an incident a person resolved is still firing, so the
alert moves to a new incident (``alert.regrouped`` on the alert) — a
resolved incident pages nobody. What else a person's resolve does to the
alerts it holds is the resolution criteria's (row B10).

Every writer takes its locks in one order — the alert key, the service (only
when an alert may join an incident it did not open), then incidents by id — and every instant it writes
is a lock's clock, the database server's, so writers on two hosts agree on
order (``hyperdjango.locks.locked_key``).
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.audit import SYSTEM_ACTOR, Actor, EntityRef, record_activity
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    cancel,
    register_deadline_kind,
    schedule,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.hyperpager import bus, escalation_runs, grouping
from services.hyperpager.bus import Subject, Transition, status_data
from services.hyperpager.decide import (
    IncidentDecision,
    ServiceView,
    decide_incident,
    service_view,
)
from services.hyperpager.grouping import (
    GROUPING_AGE_MAX,
    SIMILAR_CANDIDATES_MAX,
    GroupingConfig,
    OpenIncident,
    Signature,
)
from services.hyperpager.models.catalog import (
    Grouping,
    PagerService,
    ResolutionRule,
)
from services.hyperpager.models.events import (
    Alert,
    AlertState,
    CorrectionKind,
    EventAction,
    GroupingCorrection,
    PagerEvent,
)
from services.hyperpager.models.incidents import (
    NOTE_MAX,
    POSTMORTEM_MAX,
    Incident,
    IncidentNote,
    IncidentPostmortem,
    IncidentState,
    IncidentTransition,
    TransitionCause,
)

_THIS = sys.modules[__name__]

MOVES: frozendict[IncidentState, frozenset[IncidentState]] = frozendict(
    {
        IncidentState.TRIGGERED: frozenset(
            {IncidentState.ACKNOWLEDGED, IncidentState.RESOLVED}
        ),
        IncidentState.ACKNOWLEDGED: frozenset(
            {IncidentState.RESOLVED, IncidentState.TRIGGERED}
        ),
        IncidentState.RESOLVED: frozenset(),
    }
)
"""Every move an incident may make. Acknowledged → triggered is the ack
timeout's, a snooze's end and a reassignment's — never a person's verb."""


class IncidentRefused(ValueError):
    """A move the incident's state does not allow (409)."""


class NoteRefused(ValueError):
    """A note that is empty or too long (400)."""


class IncidentNotFound(LookupError):
    """No incident with that id in the organization (404)."""


class AlertNotFound(LookupError):
    """No alert with that id in the organization (404)."""


class RegroupRefused(ValueError):
    """A merge or a move that is not one (400): no incident named, one
    merged into itself, incidents of two services, too many at once."""


register_exception_status(IncidentRefused, 409, safe_detail=True)
register_exception_status(IncidentNotFound, 404, safe_detail=True)
register_exception_status(NoteRefused, 400, safe_detail=True)
register_exception_status(AlertNotFound, 404, safe_detail=True)
register_exception_status(RegroupRefused, 400, safe_detail=True)

MERGE_INCIDENTS_MAX = 20
"""The most incidents one merge folds into another."""
MERGE_ALERTS_MAX = 1000
"""The most alerts one merge moves (a larger one is refused by name)."""


@dataclass(frozen=True, slots=True)
class AlertChange:
    """What the intake did to one alert: made it (``before`` None), or
    folded an event into it, its state ``before`` and ``after`` (equal when
    the event moved nothing — a repeated trigger is still news here)."""

    alert_id: int
    before: AlertState | None
    after: AlertState
    made: Alert | None = None
    """The row as the fold just inserted it (its every column written in
    this transaction): the incident stage need not read it back."""


async def _transition(
    incident: Incident,
    to: IncidentState,
    cause: TransitionCause,
    actor: Actor,
    *,
    at: datetime,
    now: datetime,
    db: Database,
    plan: dict[str, JSONValue] | None = None,
) -> Incident | None:
    """Move ``incident`` from the state it was read in to ``to``; the moved
    row, or None when another writer moved it first (nothing written).

    ``at`` stamps the move; ``now`` is the platform instant its deadlines are
    measured from (plan D11). Acknowledged: the escalation stops and the
    service's ack timeout is scheduled. Resolved: the escalation stops.
    Triggered again: the escalation restarts (with ``plan`` when given)."""
    if to not in MOVES[incident.state]:
        raise IncidentRefused(
            f"incident {incident.id} is {incident.state.value}; it cannot be {to.value}"
        )
    current = (
        authority_objects(Incident, _THIS)
        .using(db)
        .filter(id=incident.id, state=incident.state, seq=incident.seq)
    )
    seq = incident.seq + 1
    if to is IncidentState.ACKNOWLEDGED:
        moved = await current.update(
            state=to, seq=seq, acknowledged_at=at, acknowledged_by=actor.id
        )
    elif to is IncidentState.TRIGGERED:
        moved = await current.update(
            state=to,
            seq=seq,
            acknowledged_at=None,
            acknowledged_by=None,
            snoozed_until=None,
            triggers=F("triggers") + 1,
        )
    else:
        moved = await current.update(
            state=to,
            seq=seq,
            resolved_at=at,
            resolved_by=actor.id,
            snoozed_until=None,
        )
    if not moved:
        return None
    fresh = await Incident.objects.using(db).filter(id=incident.id).first()
    assert fresh is not None
    if to is IncidentState.TRIGGERED:
        view = await service_view(fresh.service_id, db)
        assert view is not None  # the incident's foreign key
        # Triggered again: the incident-stage rules decide its settings anew,
        # with the event they were decided from at open (a rule reading the
        # event's severity still matches) — while retention keeps it. Settled
        # BEFORE the move is published, so every sink reads the urgency it was
        # triggered at (row C26).
        decided = await decide_incident(
            fresh, await _deciding_event(fresh, db), view, at=now, db=db
        )
        fresh = await _settle(fresh, decided, db)
    await _log(fresh, incident.seq + 1, incident.state, to, cause, actor, at, db)
    if incident.state is IncidentState.ACKNOWLEDGED:
        # Leaving acknowledged: the acknowledgement's timeout and any snooze
        # end are spent — a later acknowledgement schedules its own.
        subject = EntityRef("incident", incident.id)
        await cancel(ACK_TIMEOUT_KIND, subject, db=db)
        await cancel(SNOOZE_END_KIND, subject, db=db)
    # Acknowledged or resolved: its escalation stops, under the same lock a
    # firing step takes (I7).
    ended = escalation_runs.stopped_by(to)
    if ended is not None:
        await escalation_runs.stop(incident.id, state=ended, at=at, actor=actor, db=db)
    if to is IncidentState.ACKNOWLEDGED:
        await _schedule_ack_timeout(fresh, now, db)
    elif to is IncidentState.TRIGGERED:
        await _schedule_auto_resolve(fresh, now, db)
        await escalation_runs.restart(fresh, now=now, actor=actor, db=db, plan=plan)
    return fresh


async def _deciding_event(incident: Incident, db: Database) -> PagerEvent | None:
    """The event the incident's settings were last decided from (None: none
    did, or retention has deleted it)."""
    event_id = incident.decision.get("event_id")
    if not isinstance(event_id, int):
        return None
    return await PagerEvent.objects.using(db).filter(id=event_id).first()


async def _schedule_ack_timeout(
    incident: Incident, now: datetime, db: Database
) -> None:
    if incident.ack_timeout_seconds > 0:
        await schedule(
            ACK_TIMEOUT_KIND,
            EntityRef("incident", incident.id),
            now + timedelta(seconds=incident.ack_timeout_seconds),
            seq=incident.seq,
            db=db,
        )


async def _settle(
    incident: Incident, decided: IncidentDecision, db: Database
) -> Incident:
    """Record what the incident-stage rules decided on ``incident`` (its lock
    is held); the row as it now stands."""
    values = _decided_values(decided)
    values["urgency"] = (
        decided.urgency if decided.urgency is not None else incident.urgency
    )
    if decided.priority is not None:
        values["priority"] = decided.priority
    await (
        authority_objects(Incident, _THIS)
        .using(db)
        .filter(id=incident.id)
        .update(**values)
    )
    for name, value in values.items():
        # dynamic-attr: the columns just written, by the names update() took
        setattr(incident, name, value)
    return incident


def _decided_values(
    decided: IncidentDecision,
) -> dict[str, int | ResolutionRule | None | dict[str, JSONValue]]:
    return {
        "ack_timeout_seconds": decided.ack_timeout_seconds,
        "auto_resolve_seconds": decided.auto_resolve_seconds,
        "resolution": decided.resolution,
        "policy_id": decided.policy_id,
        "decision": decided.trace,
    }


async def _log(
    incident: Incident,
    seq: int,
    before: IncidentState | None,
    to: IncidentState,
    cause: TransitionCause,
    actor: Actor,
    at: datetime,
    db: Database,
) -> None:
    await (
        authority_objects(IncidentTransition, _THIS)
        .using(db)
        .bulk_create(
            [
                IncidentTransition(
                    incident_id=incident.id,
                    seq=seq,
                    from_state=before,
                    to_state=to,
                    cause=cause,
                    actor_id=actor.id,
                    actor_via=actor.via.value,
                    at=at,
                )
            ]
        )
    )
    await record_activity(
        f"incident.{to.value}",
        EntityRef("incident", incident.id),
        actor=actor,
        detail={
            "seq": seq,
            "cause": cause.value,
            "from": None if before is None else before.value,
            "to": to.value,
        },
    )
    await bus.publish(
        Transition(
            Subject.INCIDENT,
            incident.id,
            seq,
            to.value,
            at,
            actor,
            incident.tenant_id,
            incident.service_id,
            status_data(
                previous=None if before is None else before.value,
                cause=cause.value,
                urgency=incident.urgency.value,
                priority=incident.priority,
            ),
        ),
        db,
    )


async def _open_incident(
    alert: Alert,
    view: ServiceView,
    event: PagerEvent,
    sig: Signature,
    actor: Actor,
    at: datetime,
    now: datetime,
    db: Database,
) -> Incident:
    """A new incident of one alert, triggered at ``at`` by ``event``: the
    event's urgency, priority and labels, and what the incident-stage rules
    decide (at ``now``, when the event was received). Not yet published: the
    caller attaches its alert, then :func:`_published_open` (row C26)."""
    assert event.urgency is not None, "the service's default rules decide every urgency"
    incident = Incident(
        service_id=view.service.id,
        title=alert.summary,
        urgency=event.urgency,
        priority=event.priority,
        labels=dict(event.labels),
        state=IncidentState.TRIGGERED,
        seq=1,
        triggered_at=at,
        alert_count=0,
        grouping_key=sig.key,
        grouping_tokens=sorted(sig.tokens),
        grouped_at=at,
    )
    decided = await decide_incident(incident, event, view, at=now, db=db)
    if decided.urgency is not None:
        incident.urgency = decided.urgency
    if decided.priority is not None:
        incident.priority = decided.priority
    incident.ack_timeout_seconds = decided.ack_timeout_seconds
    incident.auto_resolve_seconds = decided.auto_resolve_seconds
    incident.resolution = decided.resolution
    incident.policy_id = decided.policy_id
    incident.decision = decided.trace
    await incident.save(db=db)
    return incident


async def _published_open(
    incident: Incident, actor: Actor, at: datetime, db: Database
) -> None:
    """A new incident's first transition, once its alert is attached — so a
    sink reads the incident it announces (its alert count, row C26)."""
    await _log(
        incident,
        1,
        None,
        IncidentState.TRIGGERED,
        TransitionCause.ALERT_TRIGGERED,
        actor,
        at,
        db,
    )


def _as_open(incident: Incident) -> OpenIncident:
    return OpenIncident(
        incident.id,
        incident.grouping_key,
        frozenset(incident.grouping_tokens),
        incident.triggered_at,
        incident.triggered_at if incident.grouped_at is None else incident.grouped_at,
    )


async def _open_pool(
    service_id: int,
    plans: dict[int, tuple[GroupingConfig, Signature]],
    at: datetime,
    db: Database,
) -> list[OpenIncident]:
    """The service's open incidents an alert of ``plans`` may join at
    ``at`` (read under the service's lock): per mode, the ones its window
    still holds — for ``window`` the newest triggered, for ``content`` those
    of the alerts' keys, for ``similar`` the most recently grouped into."""
    configs = [cfg for cfg, _ in plans.values() if cfg.groups]
    # The open incidents only (a partial index each mode reads in order), and
    # only the columns grouping reads.
    open_ = (
        Incident.objects.using(db)
        .filter(
            service_id=service_id,
            state__in=[IncidentState.TRIGGERED, IncidentState.ACKNOWLEDGED],
        )
        .only("id", "grouping_key", "grouping_tokens", "triggered_at", "grouped_at")
    )
    found: dict[int, Incident] = {}
    for mode in sorted({c.mode for c in configs}, key=lambda m: m.value):
        span = timedelta(
            seconds=max(c.window_seconds for c in configs if c.mode is mode)
        )
        if mode is Grouping.WINDOW:
            query = (
                open_.filter(triggered_at__gte=at - span)
                .order_by("-triggered_at", "-id")
                .limit(1)
            )
        else:
            query = open_.filter(
                triggered_at__gte=at - GROUPING_AGE_MAX, grouped_at__gte=at - span
            )
            if mode is Grouping.CONTENT:
                keys = {sig.key for cfg, sig in plans.values() if cfg.mode is mode}
                query = query.filter(grouping_key__in=sorted(keys))
            query = query.order_by("-grouped_at", "-id").limit(SIMILAR_CANDIDATES_MAX)
        for incident in await query.all():
            found[incident.id] = incident
    return [_as_open(i) for i in found.values()]


async def _attach(
    alert: Alert, incident: Incident, actor: Actor, at: datetime, db: Database
) -> None:
    """Make ``incident`` the alert's (at ``at``: a rolling grouping window
    runs from here); an alert moved off a resolved incident leaves it (its
    count falls, the move is recorded on the alert)."""
    previous = alert.incident_id
    await (
        authority_objects(Alert, _THIS)
        .using(db)
        .filter(id=alert.id)
        .update(incident_id=incident.id)
    )
    incidents = authority_objects(Incident, _THIS).using(db)
    await incidents.filter(id=incident.id).update(
        alert_count=F("alert_count") + 1, grouped_at=at
    )
    incident.alert_count += 1
    incident.grouped_at = at
    if previous is not None:
        await incidents.filter(id=previous).update(alert_count=F("alert_count") - 1)
        await record_activity(
            "alert.regrouped",
            EntityRef("alert", alert.id),
            actor=actor,
            detail={"from_incident": previous, "to_incident": incident.id},
        )
    alert.incident_id = incident.id


async def _resolved_by_alerts(
    rule: ResolutionRule, incident_id: int, db: Database
) -> TransitionCause | None:
    """Whether a resolved alert resolves its incident, by the service's rule:
    the cause to record, or None (plan §3, I9)."""
    if rule is ResolutionRule.HUMAN_ONLY:
        return None
    if rule is ResolutionRule.ANY_ALERT:
        return TransitionCause.ALERT_RESOLVED
    if await _all_resolved(incident_id, db):
        return TransitionCause.ALERTS_RESOLVED
    return None


async def _schedule_auto_resolve(
    incident: Incident, now: datetime, db: Database
) -> None:
    if incident.auto_resolve_seconds > 0:
        await schedule(
            AUTO_RESOLVE_KIND,
            EntityRef("incident", incident.id),
            now + timedelta(seconds=incident.auto_resolve_seconds),
            seq=incident.triggers,
            db=db,
        )


async def _all_resolved(incident_id: int, db: Database) -> bool:
    return not (
        await Alert.objects.using(db)
        .filter(incident_id=incident_id)
        .exclude(state=AlertState.RESOLVED)
        .exists()
    )


async def _deciders(
    grouping: set[int],
    alerts: dict[int, Alert],
    event: PagerEvent,
    action: EventAction,
    db: Database,
) -> dict[int, PagerEvent]:
    """The event each alert's new incident is decided from: the trigger
    that opened the alert — not whichever event this intake brought (a
    resolve that split a lifetime, an acknowledge) — and, for an open alert
    whose incident a person resolved, the trigger firing it again. An alert
    whose opening trigger a rule suppressed gets an incident only from a
    later trigger that was not; an acknowledge or a resolve opens none."""
    wanted = {
        alerts[a].opened_by_event_id for a in grouping if alerts[a].incident_id is None
    }
    openers = (
        {
            e.id: e
            for e in await PagerEvent.objects.using(db)
            .filter(id__in=sorted(wanted))
            .all()
        }
        if wanted
        else {}
    )
    out: dict[int, PagerEvent] = {}
    for alert_id in grouping:
        alert = alerts[alert_id]
        if alert.incident_id is not None:
            out[alert_id] = event  # triggered again past a resolved incident
            continue
        opener = openers.get(alert.opened_by_event_id)
        if opener is None or opener.suppressed:
            if action is EventAction.TRIGGER:
                out[alert_id] = event
            continue
        out[alert_id] = opener
    return out


def _needs_incident(
    change: AlertChange, incident: Incident | None, action: EventAction
) -> bool:
    """An alert with no incident gets one; so does an open alert a source
    triggers again after its incident was resolved — the source is still
    firing, and a resolved incident pages nobody."""
    if incident is None:
        return True
    return (
        incident.state is IncidentState.RESOLVED
        and change.after is not AlertState.RESOLVED
        and action is EventAction.TRIGGER
    )


async def on_alerts(
    changes: list[AlertChange],
    *,
    event: PagerEvent,
    action: EventAction,
    actor: Actor,
    at: datetime,
    now: datetime,
    db: Database,
) -> None:
    """Move incidents for what the intake did to the alerts of one key, in
    its transaction (it holds the key's lock; ``at`` is that lock's clock,
    ``now`` the platform instant the event was received at — what an
    escalation's deadlines are measured from, plan D11). An incident opened
    here that is still triggered at the end starts its escalation; one born
    acknowledged or resolved pages nobody.

    Locks are taken in one order — the key (the caller's), the service when
    an alert may be grouped into a window, then every incident by id — and
    every decision reads the incidents once their locks are held, so two
    intakes and a person's verb never move one incident from two readings, a
    trigger racing a person's resolve still finds the incident resolved, and
    the last alert of an incident to resolve sees every other one resolved.
    """
    require_org_id()
    alerts = {c.alert_id: c.made for c in changes if c.made is not None}
    unread = [c.alert_id for c in changes if c.made is None]
    if unread:
        alerts |= {
            a.id: a for a in await Alert.objects.using(db).filter(id__in=unread).all()
        }
    first = alerts[changes[0].alert_id]
    view = await service_view(first.service_id, db)
    assert view is not None  # the alerts' foreign key
    service = view.service
    held_ids = sorted({a.incident_id for a in alerts.values() if a.incident_id})
    # Whether an alert may need an incident is known before any lock (it has
    # none, or a source triggered it again while it is open); whether it does
    # is decided from the incidents read under their locks.
    may_group = {
        c.alert_id
        for c in changes
        if alerts[c.alert_id].incident_id is None
        or (action is EventAction.TRIGGER and c.after is not AlertState.RESOLVED)
    }
    # How each alert that may need an incident is grouped follows from the
    # event that decides it — known before any lock (row C12).
    deciders = await _deciders(may_group, alerts, event, action, db)
    plans: dict[int, tuple[GroupingConfig, Signature]] = {}
    for alert_id, decider in deciders.items():
        config = grouping.config_of(service, decider)
        plans[alert_id] = (
            config,
            grouping.signature(grouping.facts_of(decider, view), config),
        )
    chosen: dict[int, int] = {}
    if any(config.groups for config, _ in plans.values()):
        at = max(at, await locked_key(db, PagerService._meta.table, service.id))
        pool = await _open_pool(service.id, plans, at, db)
        for alert_id, (config, sig) in plans.items():
            choice = grouping.choose(sig, config, at, pool)
            if choice.incident_id is not None:
                chosen[alert_id] = choice.incident_id
    lock_ids = sorted(set(held_ids) | set(chosen.values()))
    for incident_id in lock_ids:
        at = max(at, await locked_key(db, Incident._meta.table, incident_id))
    incidents = {
        i.id: i for i in await Incident.objects.using(db).filter(id__in=lock_ids).all()
    }
    # A target a person resolved before its lock was ours takes no alert.
    chosen = {
        a: i
        for a, i in chosen.items()
        if incidents[i].state is not IncidentState.RESOLVED
    }
    grouping_ids = {
        c.alert_id
        for c in changes
        if _needs_incident(
            c,
            None
            if alerts[c.alert_id].incident_id is None
            else incidents[alerts[c.alert_id].incident_id],
            action,
        )
    }
    opened: list[int] = []
    for change in changes:
        alert = alerts[change.alert_id]
        incident = None if alert.incident_id is None else incidents[alert.incident_id]
        if alert.id in grouping_ids and alert.id not in deciders:
            # Opened by a suppressed trigger, and moved now by an acknowledge
            # or a resolve: there is nothing to page about.
            continue
        if alert.id in grouping_ids:
            config, sig = plans[alert.id]
            target_id = chosen.get(alert.id)
            if (
                target_id is None
                or incidents[target_id].state is IncidentState.RESOLVED
            ):
                # An incident this intake opened may take it (alerts of one
                # key split into lifetimes group like any two alerts).
                fresh = [
                    _as_open(incidents[i])
                    for i in opened
                    if incidents[i].state is not IncidentState.RESOLVED
                ]
                target_id = grouping.choose(sig, config, at, fresh).incident_id
            if target_id is None:
                target = await _open_incident(
                    alert, view, deciders[alert.id], sig, actor, at, now, db
                )
                opened.append(target.id)
                incidents[target.id] = target
                target_id = target.id
            incident = incidents[target_id]
            await _attach(alert, incident, actor, at, db)
            if target_id in opened and incident.alert_count == 1:
                await _published_open(incident, actor, at, db)
        assert incident is not None
        # Only the alert's move INTO acknowledged acknowledges its incident: a
        # repeated trigger on an alert the source acknowledged long ago is not
        # an acknowledgement, and must not undo a re-trigger (ack timeout,
        # reassign) or silence a new incident it was regrouped into.
        if (
            change.after is AlertState.ACKNOWLEDGED
            and change.before is not AlertState.ACKNOWLEDGED
            and incident.state is IncidentState.TRIGGERED
        ):
            moved = await _transition(
                incident,
                IncidentState.ACKNOWLEDGED,
                TransitionCause.ALERT_ACKNOWLEDGED,
                actor,
                at=at,
                now=now,
                db=db,
            )
            assert moved is not None  # its lock is held
            incident = incidents[incident.id] = moved
        cause = (
            await _resolved_by_alerts(incident.resolution, incident.id, db)
            if alert.state is AlertState.RESOLVED
            and incident.state is not IncidentState.RESOLVED
            else None
        )
        if cause is not None:
            moved = await _transition(
                incident,
                IncidentState.RESOLVED,
                cause,
                actor,
                at=at,
                now=now,
                db=db,
            )
            assert moved is not None  # its lock is held
            incidents[incident.id] = moved  # resolved: it takes no more alerts
    for incident_id in opened:
        opened_incident = incidents[incident_id]
        if opened_incident.state is not IncidentState.RESOLVED:
            await _schedule_auto_resolve(opened_incident, now, db)
        if opened_incident.state is IncidentState.TRIGGERED:
            await escalation_runs.start(opened_incident, now=now, actor=actor, db=db)


async def _move(
    incident_id: int,
    to: IncidentState,
    cause: TransitionCause,
    by: Actor,
    at: datetime | None,
    db: Database,
) -> Incident:
    """A person's verb: under the incident's lock, from its current state."""
    require_org_id()
    async with db.transaction():
        locked_at = await locked_key(db, Incident._meta.table, incident_id)
        incident = await Incident.objects.using(db).filter(id=incident_id).first()
        if incident is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        moved = await _transition(
            incident,
            to,
            cause,
            by,
            at=at if at is not None else locked_at,
            now=at if at is not None else utc_now(),
            db=db,
        )
        assert moved is not None  # its lock is held
        return moved


async def acknowledge(
    incident_id: int, *, by: Actor, at: datetime | None = None, db: Database
) -> Incident:
    """A person acknowledges the incident (409 unless it is triggered)."""
    return await _move(
        incident_id,
        IncidentState.ACKNOWLEDGED,
        TransitionCause.ACKNOWLEDGED,
        by,
        at,
        db,
    )


async def resolve(
    incident_id: int, *, by: Actor, at: datetime | None = None, db: Database
) -> Incident:
    """A person resolves the incident (409 once it is resolved)."""
    return await _move(
        incident_id, IncidentState.RESOLVED, TransitionCause.RESOLVED, by, at, db
    )


async def add_note(
    incident_id: int, body: str, *, by: Actor, at: datetime | None = None, db: Database
) -> IncidentNote:
    """``by`` writes ``body`` on the incident's timeline (plan row D2): any
    state, open or resolved. Refused when empty or past :data:`NOTE_MAX`; an
    incident of another organization is the 404 a missing one is."""
    text = body.strip() if isinstance(body, str) else ""
    if not 1 <= len(text) <= NOTE_MAX:
        raise NoteRefused(f"a note is 1 to {NOTE_MAX} characters")
    when = at if at is not None else utc_now()
    async with db.transaction():
        incident = await Incident.objects.using(db).filter(id=incident_id).first()
        if incident is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        (note,) = await (
            authority_objects(IncidentNote, _THIS)
            .using(db)
            .bulk_create(
                [
                    IncidentNote(
                        incident_id=incident.id, author_id=by.id, body=text, at=when
                    )
                ]
            )
        )
        await record_activity(
            "incident.noted",
            EntityRef("incident", incident.id),
            actor=by,
            detail={"note": note.id},
        )
    return note


async def save_postmortem(
    incident_id: int, body: str, *, by: Actor, db: Database
) -> IncidentPostmortem:
    """Save the incident's postmortem text (plan row D12): the first save
    makes the row, every later one replaces its text. Refused when empty or
    past :data:`POSTMORTEM_MAX`."""
    if not isinstance(body, str) or not 1 <= len(body.strip()) <= POSTMORTEM_MAX:
        raise NoteRefused(f"a postmortem is 1 to {POSTMORTEM_MAX} characters")
    async with db.transaction():
        incident = await Incident.objects.using(db).filter(id=incident_id).first()
        if incident is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        await locked_key(db, IncidentPostmortem._meta.table, incident.id)
        writes = authority_objects(IncidentPostmortem, _THIS).using(db)
        moved = await writes.filter(incident_id=incident.id).update(
            body=body, updated_by=by.id
        )
        if not moved:
            await writes.bulk_create(
                [
                    IncidentPostmortem(
                        incident_id=incident.id, body=body, updated_by=by.id
                    )
                ]
            )
        saved = (
            await IncidentPostmortem.objects.using(db)
            .filter(incident_id=incident.id)
            .first()
        )
        assert saved is not None  # written in this transaction
        await record_activity(
            "incident.postmortem",
            EntityRef("incident", incident.id),
            actor=by,
            detail={"postmortem": saved.id},
        )
    return saved


async def remediated(
    incident_id: int, *, by: Actor, at: datetime | None = None, db: Database
) -> Incident | None:
    """A runbook action reports the incident remediated (row C4): resolved,
    cause ``remediated``, when it is still open and resolves on its own —
    None, nothing moved, when it is already resolved or resolves by a person
    only (``human_only``, the incident's own decided rule)."""
    require_org_id()
    async with db.transaction():
        locked_at = await locked_key(db, Incident._meta.table, incident_id)
        incident = await Incident.objects.using(db).filter(id=incident_id).first()
        if (
            incident is None
            or incident.state is IncidentState.RESOLVED
            or incident.resolution is ResolutionRule.HUMAN_ONLY
        ):
            return None
        return await _transition(
            incident,
            IncidentState.RESOLVED,
            TransitionCause.REMEDIATED,
            by,
            at=at if at is not None else locked_at,
            now=at if at is not None else utc_now(),
            db=db,
        )


SNOOZE_MAX = timedelta(days=7)

ACK_TIMEOUT_KIND = "pager.ack_timeout"
AUTO_RESOLVE_KIND = "pager.auto_resolve"
SNOOZE_END_KIND = "pager.snooze_end"


async def _locked_incident(incident_id: int, db: Database) -> Incident | None:
    await locked_key(db, Incident._meta.table, incident_id)
    return await Incident.objects.using(db).filter(id=incident_id).first()


async def _locked_with_clock(
    incident_id: int, db: Database
) -> tuple[datetime, Incident | None]:
    """The incident under its lock, and that lock's clock — the database's,
    which every transition is stamped with (a deadline's own instant is the
    platform's: it decides WHEN the handler runs, not what the log says)."""
    clock = await locked_key(db, Incident._meta.table, incident_id)
    return clock, await Incident.objects.using(db).filter(id=incident_id).first()


async def _on_ack_timeout(due: Due, db: Database) -> None:
    """Acknowledged and still not resolved: trigger it again — unless it moved
    since that acknowledgement (its seq) or was snoozed."""
    clock, incident = await _locked_with_clock(due.subject.id, db)
    if (
        incident is None
        or incident.state is not IncidentState.ACKNOWLEDGED
        or incident.seq != due.seq
        or incident.snoozed_until is not None
    ):
        return
    await _transition(
        incident,
        IncidentState.TRIGGERED,
        TransitionCause.ACK_TIMEOUT,
        SYSTEM_ACTOR,
        at=clock,
        now=due.at,
        db=db,
    )


async def _on_snooze_end(due: Due, db: Database) -> None:
    """The latest snooze ran out with the incident still acknowledged."""
    clock, incident = await _locked_with_clock(due.subject.id, db)
    if (
        incident is None
        or incident.state is not IncidentState.ACKNOWLEDGED
        or incident.snoozed_until is None
        or incident.snoozes != due.seq
    ):
        return
    await _transition(
        incident,
        IncidentState.TRIGGERED,
        TransitionCause.SNOOZE_ENDED,
        SYSTEM_ACTOR,
        at=clock,
        now=due.at,
        db=db,
    )


async def _on_auto_resolve(due: Due, db: Database) -> None:
    """Open for the service's auto-resolve time since it was last triggered:
    resolve it — unless it was triggered again since (its trigger count)."""
    clock, incident = await _locked_with_clock(due.subject.id, db)
    if (
        incident is None
        or incident.state is IncidentState.RESOLVED
        or incident.triggers != due.seq
    ):
        return
    await _transition(
        incident,
        IncidentState.RESOLVED,
        TransitionCause.AUTO_RESOLVED,
        SYSTEM_ACTOR,
        at=clock,
        now=due.at,
        db=db,
    )


register_deadline_kind(DeadlineKind(AUTO_RESOLVE_KIND, _on_auto_resolve))
register_deadline_kind(DeadlineKind(ACK_TIMEOUT_KIND, _on_ack_timeout))
register_deadline_kind(DeadlineKind(SNOOZE_END_KIND, _on_snooze_end))


async def snooze(
    incident_id: int,
    *,
    until: datetime,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> Incident:
    """Hold an acknowledged incident until ``until`` (at most
    :data:`SNOOZE_MAX` ahead), then trigger it again unless it is resolved
    first. A later snooze replaces an earlier one; its ack timeout is
    cancelled (409 unless acknowledged)."""
    require_org_id()
    now = at if at is not None else utc_now()
    if not now < until <= now + SNOOZE_MAX:
        raise IncidentRefused(
            f"a snooze ends after now and at most {SNOOZE_MAX.days} days ahead"
        )
    async with db.transaction():
        incident = await _locked_incident(incident_id, db)
        if incident is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        if incident.state is not IncidentState.ACKNOWLEDGED:
            raise IncidentRefused(
                f"incident {incident_id} is {incident.state.value}; only an "
                f"acknowledged incident is snoozed"
            )
        snoozes = incident.snoozes + 1
        await (
            authority_objects(Incident, _THIS)
            .using(db)
            .filter(id=incident.id)
            .update(snoozed_until=until, snoozes=snoozes)
        )
        subject = EntityRef("incident", incident.id)
        await cancel(ACK_TIMEOUT_KIND, subject, db=db)
        await cancel(SNOOZE_END_KIND, subject, db=db)
        await schedule(SNOOZE_END_KIND, subject, until, seq=snoozes, db=db)
        await record_activity(
            "incident.snoozed",
            subject,
            actor=by,
            detail={"until": until.isoformat(), "snoozes": snoozes},
        )
        moved = await Incident.objects.using(db).filter(id=incident.id).first()
    assert moved is not None
    return moved


async def reassign(
    incident_id: int,
    *,
    user_id: int,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> Incident:
    """Hand the incident to ``user_id`` (an active member): they are paged
    now, and again until somebody answers. An acknowledged incident is
    triggered again for it (409 once resolved)."""
    org_id = require_org_id()
    now = at if at is not None else utc_now()
    plan = escalation_runs.user_plan(user_id)
    async with db.transaction():
        # The incident first: another organization's is the 404 a missing one
        # is, whatever the rest of the request says.
        incident = await _locked_incident(incident_id, db)
        if incident is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        if not await active_members(db, org_id, [user_id]):
            raise IncidentRefused(f"account {user_id} is not an active member")
        if incident.state is IncidentState.RESOLVED:
            raise IncidentRefused(f"incident {incident_id} is resolved")
        await record_activity(
            "incident.reassigned",
            EntityRef("incident", incident.id),
            actor=by,
            detail={"user_id": user_id},
        )
        if incident.state is IncidentState.ACKNOWLEDGED:
            moved = await _transition(
                incident,
                IncidentState.TRIGGERED,
                TransitionCause.REASSIGNED,
                by,
                at=now,
                now=now,
                db=db,
                plan=plan,
            )
            assert moved is not None  # its lock is held
            return moved
        await escalation_runs.restart(incident, now=now, actor=by, db=db, plan=plan)
        return incident


# ── People correcting grouping (row C20) ─────────────────────────────────────


async def _corrected(
    alerts: list[Alert],
    kind: CorrectionKind,
    to: Incident,
    by: Actor,
    at: datetime,
    db: Database,
) -> None:
    """Each alert's correction: the label a history becomes a corpus by."""
    await (
        authority_objects(GroupingCorrection, _THIS)
        .using(db)
        .bulk_create(
            [
                GroupingCorrection(
                    service_id=alert.service_id,
                    alert_id=alert.id,
                    kind=kind,
                    from_incident_id=alert.incident_id,
                    to_incident_id=to.id,
                    actor_id=by.id,
                    actor_via=by.via.value,
                    at=at,
                )
                for alert in alerts
            ]
        )
    )


async def merge(
    into_id: int,
    from_ids: list[int],
    *,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> Incident:
    """A person says ``from_ids`` are the problem ``into_id`` is: every alert
    of theirs moves into it (each a correction, kind ``merge``) and each is
    resolved, cause ``merged`` — its escalation stops. All open, all of one
    service (400 otherwise; 409 when one is resolved; 404 for one the
    organization lacks).

    Locks in the intake's order: every moved alert's key (sorted), then the
    incidents by id; an alert grouped into one of them between the read and
    the locks is a 409 (try again), never left behind on a resolved one."""
    require_org_id()
    sources = sorted(set(from_ids))
    if not sources:
        raise RegroupRefused("name the incidents to merge")
    if into_id in sources:
        raise RegroupRefused(f"incident {into_id} cannot be merged into itself")
    if len(sources) > MERGE_INCIDENTS_MAX:
        raise RegroupRefused(f"at most {MERGE_INCIDENTS_MAX} incidents per merge")
    now = at if at is not None else utc_now()
    every = sorted([into_id, *sources])
    async with db.transaction():
        found = {
            i.id for i in await Incident.objects.using(db).filter(id__in=every).all()
        }
        for incident_id in every:
            if incident_id not in found:
                raise IncidentNotFound(f"no incident {incident_id}")
        read = (
            await Alert.objects.using(db)
            .filter(incident_id__in=sources)
            .order_by("id")
            .limit(MERGE_ALERTS_MAX + 1)
            .all()
        )
        if len(read) > MERGE_ALERTS_MAX:
            raise RegroupRefused(f"at most {MERGE_ALERTS_MAX} alerts per merge")
        clock = now
        for service_id, dedup_key in sorted(
            {(a.service_id, a.dedup_key) for a in read}
        ):
            clock = max(
                clock, await locked_key(db, Alert._meta.table, service_id, dedup_key)
            )
        for incident_id in every:
            clock = max(clock, await locked_key(db, Incident._meta.table, incident_id))
        stamp = at if at is not None else clock
        incidents = {
            i.id: i for i in await Incident.objects.using(db).filter(id__in=every).all()
        }
        target = incidents[into_id]
        for incident_id in every:
            incident = incidents[incident_id]
            if incident.service_id != target.service_id:
                raise RegroupRefused("merge incidents of one service")
            if incident.state is IncidentState.RESOLVED:
                raise IncidentRefused(f"incident {incident_id} is resolved")
        held = await Alert.objects.using(db).filter(incident_id__in=sources).all()
        if {a.id for a in held} - {a.id for a in read}:
            raise IncidentRefused(
                "an alert joined one of the incidents while merging; try again"
            )
        await _corrected(held, CorrectionKind.MERGE, target, by, stamp, db)
        await (
            authority_objects(Alert, _THIS)
            .using(db)
            .filter(id__in=[a.id for a in held])
            .update(incident_id=target.id)
        )
        writes = authority_objects(Incident, _THIS).using(db)
        await writes.filter(id=target.id).update(
            alert_count=F("alert_count") + len(held), grouped_at=stamp
        )
        await writes.filter(id__in=sources).update(alert_count=0)
        await record_activity(
            "incident.merged",
            EntityRef("incident", target.id),
            actor=by,
            detail={"from_incidents": sources, "alerts": len(held)},
        )
        for incident_id in sources:
            # Read under its lock above; only its alert count moved since.
            source = incidents[incident_id]
            source.alert_count = 0
            moved = await _transition(
                source,
                IncidentState.RESOLVED,
                TransitionCause.MERGED,
                by,
                at=stamp,
                now=now,
                db=db,
            )
            assert moved is not None  # its lock is held
        merged = await Incident.objects.using(db).filter(id=target.id).first()
        assert merged is not None
        return merged


async def move_alert(
    alert_id: int,
    to_id: int | None,
    *,
    by: Actor,
    at: datetime | None = None,
    db: Database,
) -> Incident:
    """A person says the alert belongs to ``to_id`` (an open incident of its
    service; a correction, kind ``move``) — or, None, to an incident of its
    own (kind ``split``: an open alert's, opened from the event that opened
    it, which pages as any new incident). The incident it leaves with no
    alert is resolved, cause ``merged``. The incident it is in now."""
    require_org_id()
    now = at if at is not None else utc_now()
    async with db.transaction():
        seen = await Alert.objects.using(db).filter(id=alert_id).first()
        if seen is None:
            raise AlertNotFound(f"no alert {alert_id}")
        clock = max(
            now,
            await locked_key(db, Alert._meta.table, seen.service_id, seen.dedup_key),
        )
        alert = await Alert.objects.using(db).filter(id=alert_id).first()
        assert alert is not None  # its key is locked
        if to_id is not None and to_id == alert.incident_id:
            raise RegroupRefused(f"alert {alert_id} is in incident {to_id} already")
        for incident_id in sorted(
            {i for i in (alert.incident_id, to_id) if i is not None}
        ):
            clock = max(clock, await locked_key(db, Incident._meta.table, incident_id))
        stamp = at if at is not None else clock
        previous = (
            None
            if alert.incident_id is None
            else await Incident.objects.using(db).filter(id=alert.incident_id).first()
        )
        view = await service_view(alert.service_id, db)
        assert view is not None  # the alert's foreign key
        if to_id is not None:
            target = await Incident.objects.using(db).filter(id=to_id).first()
            if target is None:
                raise IncidentNotFound(f"no incident {to_id}")
            if target.service_id != alert.service_id:
                raise RegroupRefused("move an alert to an incident of its service")
            if target.state is IncidentState.RESOLVED:
                raise IncidentRefused(f"incident {to_id} is resolved")
            kind = CorrectionKind.MOVE
            opened = False
        else:
            if alert.state is AlertState.RESOLVED:
                raise IncidentRefused(
                    f"alert {alert_id} is resolved: an incident of its own would page nobody"
                )
            opener = (
                await PagerEvent.objects.using(db)
                .filter(id=alert.opened_by_event_id)
                .first()
            )
            assert opener is not None  # an open alert's events are kept
            sig = grouping.signature(
                grouping.facts_of(opener, view),
                grouping.config_of(view.service, opener),
            )
            target = await _open_incident(alert, view, opener, sig, by, stamp, now, db)
            kind = CorrectionKind.SPLIT
            opened = True
        await _corrected([alert], kind, target, by, stamp, db)
        await _attach(alert, target, by, stamp, db)
        if opened:
            await _published_open(target, by, stamp, db)
        if previous is not None and previous.state is not IncidentState.RESOLVED:
            # The incident it left: with no alert it is resolved (merged);
            # otherwise its own resolution criteria decide, as when one of its
            # alerts resolves (row C27, I9) — every remaining alert resolved,
            # under all_alerts, resolves it.
            cause = (
                TransitionCause.MERGED
                if previous.alert_count <= 1
                else TransitionCause.ALERTS_RESOLVED
                if previous.resolution is ResolutionRule.ALL_ALERTS
                and await _all_resolved(previous.id, db)
                else None
            )
            if cause is not None:
                moved = await _transition(
                    previous,
                    IncidentState.RESOLVED,
                    cause,
                    by,
                    at=stamp,
                    now=now,
                    db=db,
                )
                assert moved is not None  # its lock is held
        if opened and target.state is IncidentState.TRIGGERED:
            await _schedule_auto_resolve(target, now, db)
            await escalation_runs.start(target, now=now, actor=by, db=db)
        fresh = await Incident.objects.using(db).filter(id=target.id).first()
        assert fresh is not None
        return fresh


for _cls in (AlertChange,):
    pin_class(_cls)
del _cls

__all__ = [
    "MERGE_ALERTS_MAX",
    "NoteRefused",
    "add_note",
    "save_postmortem",
    "MERGE_INCIDENTS_MAX",
    "MOVES",
    "AlertChange",
    "AlertNotFound",
    "IncidentNotFound",
    "IncidentRefused",
    "RegroupRefused",
    "acknowledge",
    "merge",
    "move_alert",
    "on_alerts",
    "reassign",
    "remediated",
    "resolve",
    "snooze",
]
