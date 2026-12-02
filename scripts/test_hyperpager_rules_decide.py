#!/usr/bin/env python3
# hyper-test: db_isolated
"""Ingest and incidents decided by the routing rules (plan D23, row F5).

Acme publishes organization rules, and events are recorded through the real
intake (``record_event``) against a service whose own settings are defaults
(window grouping, a 10-minute ack timeout). One row per action:

* ``suppress`` — the event is recorded and folded into its alert, and no
  incident is opened; ``event.hops`` (its origin chain's length, row C18)
  is a fact a rule suppresses on, below the deployment's hard bound;
* ``set priority`` / ``label`` — on the event, carried to the incident it
  opens, where an incident-stage rule reads the label: ``set ack_timeout``
  and ``route policy`` by name, the run pages that policy;
* ``route service`` — the event and its incident are the other service's,
  the key's service kept as ``routed_from_service_id``; a route to a name the
  organization no longer has (renamed since the rule was published) leaves
  the event where it was;
* ``set urgency`` — the organization's rule overrides the service's
  by-severity default; ``set severity`` decides the severity while the
  stated one is kept;
* no rule — the service's settings decide (by-severity urgency, its 10-minute
  ack timeout), and the trace names their default rule;
* ``set auto_resolve`` — the incident's deadline is due when it says;
* ``set resolution any_alert`` — one of two grouped alerts resolving
  resolves the incident;
* re-triggered after a newer version was published, an incident takes the
  newer version's settings, and its trace names that version.

The instants lie a day ahead of the real clock, so the application's own
sweeper never fires them (plan D21).

Peak RSS: 440 MB measured.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia, EntityRef
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.deadlines import Deadline, DeadlineState, run_due
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.incidents import AUTO_RESOLVE_KIND, acknowledge
from services.hyperpager.models import (
    Alert,
    EscalationPolicy,
    EscalationRun,
    EventAction,
    Grouping,
    Incident,
    IncidentState,
    IntegrationKey,
    PagerEvent,
    PagerService,
    RuleScope,
    Severity,
    Urgency,
)
from services.hyperpager.rules.store import ScopeKey, publish, save_draft

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

ORG = ScopeKey(RuleScope.ORGANIZATION, 0)

RULES = """
on event:
  automated: when event.hops >= 2 then suppress
  staging: when event.source matches "staging-*" then suppress stop
  gold: when event.details.tier == "gold" then set priority 2, label tier = "gold"
  when event.summary matches "*reroute*" then route service "dec-b"
  when event.summary matches "*nowhere*" then route service "dec-c"
  when event.summary matches "*quiet*" then set urgency low
  when event.summary matches "*upgrade*" then set severity critical, set urgency high
on incident:
  when labels.tier == "gold" then set ack_timeout 5m, route policy "{policy}"
  when event.details.tier == "platinum" then route policy "{policy}"
  when incident.title matches "*fast*" then set auto_resolve 1h
  when incident.title matches "*any*" then set resolution any_alert
"""


class Ctx:
    def __init__(self, db, org_id: int, maya: int) -> None:
        self.db = db
        self.org_id = org_id
        self.maya = Actor(maya, ActorVia.SESSION)
        self.key = 0
        self.grouped_key = 0

    async def mint(self, service: PagerService) -> int:
        minted = await IntegrationKey.mint(
            by=self.maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=self.db
        )
        return minted.instance.id

    async def service(self, name: str, **settings) -> PagerService:
        service = PagerService(name=name, **settings)
        await service.save(db=self.db)
        return service

    async def send(
        self,
        dedup: str,
        at,
        *,
        summary: str = "plain",
        source: str = "probe",
        severity: Severity = Severity.ERROR,
        details: dict[str, str] | None = None,
        action: EventAction = EventAction.TRIGGER,
        key: int = 0,
        received=None,
        origin: tuple[str, ...] = (),
    ) -> PagerEvent:
        return await record_event(
            key or self.key,
            action,
            dedup_key=dedup,
            payload=EventPayload(
                summary=summary,
                source=source,
                severity=severity,
                timestamp=at,
                custom_details=details,
            )
            if action is EventAction.TRIGGER
            else None,
            timestamp=at,
            origin=origin,
            at=at if received is None else received,
            db=self.db,
        )

    async def alert(self, dedup: str) -> Alert:
        found = (
            await Alert.objects.using(self.db)
            .filter(dedup_key=dedup)
            .order_by("-id")
            .first()
        )
        assert found is not None
        return found

    async def incident(self, dedup: str) -> Incident:
        alert = await self.alert(dedup)
        assert alert.incident_id is not None, f"{dedup} has no incident"
        found = (
            await Incident.objects.using(self.db).filter(id=alert.incident_id).first()
        )
        assert found is not None
        return found


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        c = Ctx(db, acme.id, maya.id)
        t0 = utc_now() + timedelta(days=1)
        with org_context(acme.id):
            policy = await EscalationPolicy.objects.using(db).order_by("id").first()
            assert policy is not None
            home = await c.service("dec-a", ack_timeout_minutes=10)
            grouped = await c.service(
                "dec-any", grouping=Grouping.WINDOW, grouping_window_seconds=600
            )
            other = await c.service("dec-b")
            doomed = await c.service("dec-c")
            c.key = await c.mint(home)
            c.grouped_key = await c.mint(grouped)
            await save_draft(ORG, RULES.format(policy=policy.name), by=c.maya, db=db)
            await publish(ORG, by=c.maya, base_version=0, db=db)
            # Renamed since the rule was published: its route names nothing.
            doomed.name = "dec-c-renamed"
            await doomed.save(db=db)
            await _event_stage(c, t0, home, other)
            await _incident_stage(c, t0, policy)
            await _retrigger(c, t0, policy)
            await _decided_from_the_right_event(c, t0, policy)


async def _event_stage(c: Ctx, t0, home: PagerService, other: PagerService) -> None:
    print("\n── The event stage ──")
    once = await c.send("auto-1", t0, origin=("ext.1",))
    twice = await c.send("auto-2", t0, origin=("ext.1", "ext.2"))
    check(
        "event.hops is a fact: a rule suppresses an event two automated moves deep, "
        "below the deployment's hard bound",
        not once.suppressed
        and (await c.alert("auto-1")).incident_id is not None
        and twice.suppressed
        and not twice.looped
        and (await c.alert("auto-2")).incident_id is None,
        repr((once.suppressed, twice.suppressed, twice.looped)),
    )
    staged = await c.send("staging", t0, source="staging-7")
    alert = await c.alert("staging")
    check(
        "suppress: recorded and folded, no incident",
        staged.suppressed
        and alert.incident_id is None
        and staged.decision["decided"]["suppress"]["label"] == "staging",
        repr((staged.suppressed, alert.incident_id)),
    )

    routed = await c.send("reroute", t0, summary="please reroute this")
    incident = await c.incident("reroute")
    check(
        "route service: the event and its incident are the other service's",
        routed.service_id == other.id
        and routed.routed_from_service_id == home.id
        and incident.service_id == other.id,
        repr((routed.service_id, routed.routed_from_service_id, incident.service_id)),
    )
    nowhere = await c.send(
        "nowhere", t0 + timedelta(minutes=20), summary="nowhere to go"
    )
    check(
        "a route to a service renamed since: the event stays on the key's",
        nowhere.service_id == home.id and nowhere.routed_from_service_id is None,
    )

    quiet = await c.send("quiet", t0 + timedelta(minutes=40), summary="quiet please")
    check(
        "set urgency: the organization's low over the service's by-severity high",
        quiet.urgency is Urgency.LOW
        and (await c.incident("quiet")).urgency is Urgency.LOW,
    )
    upgraded = await c.send(
        "upgrade",
        t0 + timedelta(minutes=60),
        summary="upgrade me",
        severity=Severity.WARNING,
    )
    check(
        "set severity: decided critical, the stated warning kept; urgency high",
        upgraded.severity is Severity.CRITICAL
        and upgraded.stated_severity is Severity.WARNING
        and upgraded.urgency is Urgency.HIGH,
        repr((upgraded.severity, upgraded.stated_severity, upgraded.urgency)),
    )

    plain = await c.send("plain", t0 + timedelta(minutes=80))
    opened = await c.incident("plain")
    trace = plain.decision["decided"]["urgency"]
    check(
        "no rule: the service's settings decide, and the trace names their rule",
        plain.urgency is Urgency.HIGH
        and opened.ack_timeout_seconds == 600
        and trace["scope"] == "service_settings"
        and trace["label"] == "service_urgency",
        repr((plain.urgency, opened.ack_timeout_seconds, trace)),
    )


async def _incident_stage(c: Ctx, t0, policy: EscalationPolicy) -> None:
    print("\n── The incident stage ──")
    gold = await c.send("gold", t0 + timedelta(minutes=100), details={"tier": "gold"})
    incident = await c.incident("gold")
    run = (
        await EscalationRun.objects.using(c.db).filter(incident_id=incident.id).first()
    )
    check(
        "priority and label on the event, carried to the incident",
        gold.priority == 2
        and gold.labels == {"tier": "gold"}
        and incident.priority == 2
        and incident.labels == {"tier": "gold"},
        repr((gold.priority, gold.labels, incident.priority, incident.labels)),
    )
    check(
        "an incident rule reads the label: ack timeout 5m and the named policy, paged",
        incident.ack_timeout_seconds == 300
        and incident.policy_id == policy.id
        and run is not None
        and run.policy_id == policy.id
        and incident.decision["decided"]["policy"]["scope"] == "organization",
        repr((incident.ack_timeout_seconds, incident.policy_id, run and run.policy_id)),
    )

    at = t0 + timedelta(minutes=120)
    await c.send("fast", at, summary="fast one")
    fast = await c.incident("fast")
    due = (
        await Deadline.objects.using(c.db)
        .filter(kind=AUTO_RESOLVE_KIND, subject_id=fast.id, state=DeadlineState.QUEUED)
        .first()
    )
    check(
        "set auto_resolve 1h: the incident's deadline is due an hour after it opened",
        fast.auto_resolve_seconds == 3600
        and due is not None
        and due.due_at == at + timedelta(hours=1),
        repr((fast.auto_resolve_seconds, due and due.due_at)),
    )

    at = t0 + timedelta(minutes=140)
    k = c.grouped_key
    await c.send("any-1", at, summary="any first", key=k)
    await c.send("any-2", at + timedelta(minutes=1), summary="any second", key=k)
    grouped = await c.incident("any-2")
    await c.send("any-1", at + timedelta(minutes=2), action=EventAction.RESOLVE, key=k)
    after = await c.incident("any-2")
    check(
        "set resolution any_alert: one of two grouped alerts resolving resolves it",
        grouped.resolution.value == "any_alert"
        and grouped.alert_count == 2
        and after.state is IncidentState.RESOLVED,
        repr((grouped.resolution, grouped.alert_count, after.state)),
    )


async def _retrigger(c: Ctx, t0, policy: EscalationPolicy) -> None:
    print("\n── Triggered again: decided again ──")
    at = t0 + timedelta(minutes=200)
    await c.send("retrig", at, summary="retrig me")
    opened = await c.incident("retrig")
    await acknowledge(opened.id, by=c.maya, at=at + timedelta(minutes=1), db=c.db)
    await save_draft(
        ORG,
        RULES.format(policy=policy.name)
        .replace(
            '  when event.summary matches "*nowhere*" then route service "dec-c"\n', ""
        )
        .replace(
            "on incident:\n",
            'on incident:\n  when incident.title matches "*retrig*" then set auto_resolve 2h\n',
        ),
        by=c.maya,
        db=c.db,
    )
    newer = await publish(ORG, by=c.maya, base_version=1, db=c.db)
    await run_due(at=at + timedelta(minutes=12), db=c.db)
    again = await c.incident("retrig")
    check(
        "the ack timeout triggers it again under the newer rules: auto-resolve 2h, version 2 in the trace",
        again.state is IncidentState.TRIGGERED
        and again.triggers == 2
        and opened.auto_resolve_seconds == 0
        and again.auto_resolve_seconds == 7200
        and any(
            v["scope"] == "organization" and v["version"] == newer.version
            for v in again.decision["versions"]
        ),
        repr(
            (
                again.state,
                again.triggers,
                again.auto_resolve_seconds,
                again.decision.get("versions"),
            )
        ),
    )
    subject = EntityRef("incident", again.id)
    due = await (
        Deadline.objects.using(c.db)
        .filter(
            kind=AUTO_RESOLVE_KIND, subject_id=subject.id, state=DeadlineState.QUEUED
        )
        .first()
    )
    check("…and its auto-resolve is scheduled from the re-trigger", due is not None)


async def _decided_from_the_right_event(c: Ctx, t0, policy: EscalationPolicy) -> None:
    print("\n── Decided from the right event ──")
    at = t0 + timedelta(minutes=300)
    await c.send("platinum", at, details={"tier": "platinum"})
    opened = await c.incident("platinum")
    await acknowledge(opened.id, by=c.maya, at=at + timedelta(minutes=1), db=c.db)
    await run_due(at=at + timedelta(minutes=12), db=c.db)
    again = await c.incident("platinum")
    run = await EscalationRun.objects.using(c.db).filter(incident_id=again.id).first()
    check(
        "re-triggered by its ack timeout, an event-routed incident keeps its policy "
        "(decided again with the event it opened with)",
        opened.policy_id == policy.id
        and again.triggers == 2
        and again.policy_id == policy.id
        and run is not None
        and run.policy_id == policy.id
        and again.decision.get("event_id") == opened.decision.get("event_id"),
        repr(
            (opened.policy_id, again.triggers, again.policy_id, run and run.policy_id)
        ),
    )

    at = t0 + timedelta(minutes=400)
    await c.send("sup-ack", at, source="staging-9")
    await c.send("sup-ack", at + timedelta(minutes=1), action=EventAction.ACKNOWLEDGE)
    await c.send("sup-ack", at + timedelta(minutes=2), action=EventAction.RESOLVE)
    quiet = await c.alert("sup-ack")
    check(
        "an alert opened by a suppressed trigger: its acknowledge and resolve open no incident",
        quiet.incident_id is None,
        repr(quiet.incident_id),
    )

    at = t0 + timedelta(minutes=500)
    await c.send("split", at, severity=Severity.WARNING)
    t2 = await c.send("split", at + timedelta(minutes=2), severity=Severity.CRITICAL)
    # A resolve the source stamped between the two triggers, received after
    # both: the fold splits the lifetime, and the second trigger opens an
    # alert of its own.
    await c.send(
        "split",
        at + timedelta(minutes=1),
        action=EventAction.RESOLVE,
        received=at + timedelta(minutes=3),
    )
    newest = await c.alert("split")
    split = await c.incident("split")
    check(
        "a lifetime split by a late resolve: the new alert's incident is decided "
        "from its own trigger (critical: high), not from the resolve",
        newest.opened_by_event_id == t2.id
        and split.urgency is Urgency.HIGH
        and split.decision.get("event_id") == t2.id,
        repr(
            (
                newest.opened_by_event_id,
                t2.id,
                split.urgency,
                split.decision.get("event_id"),
            )
        ),
    )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
