#!/usr/bin/env python3
# hyper-test: db_isolated
"""Resolution criteria, table-driven (plan row B10, I9).

An incident resolves exactly when its service's criterion holds, never on a
partial signal. For every ``resolution_rule`` — ``all_alerts``,
``any_alert``, ``human_only`` — an incident of two alerts (one window) is
driven through each source sequence (neither alert resolves, one does, both
do) and its state compared with the table; a person's resolve works under
every rule. Then the auto-resolve: an incident still open that long after it
was last triggered is resolved (cause ``auto_resolved``); one triggered again
in between (an ack timeout) is resolved only that long after the RE-trigger.

Peak RSS: 420 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import run_due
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
from services.hyperpager.incidents import acknowledge, resolve
from services.hyperpager.models import (
    Alert,
    EventAction,
    Grouping,
    Incident,
    IncidentState,
    IncidentTransition,
    IntegrationKey,
    PagerService,
    ResolutionRule,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

OPEN, RESOLVED = IncidentState.TRIGGERED, IncidentState.RESOLVED
#: (rule, how many of the two alerts the source resolves) → state, last cause
TABLE: tuple[tuple[ResolutionRule, int, IncidentState, str], ...] = (
    (ResolutionRule.ALL_ALERTS, 0, OPEN, "alert_triggered"),
    (ResolutionRule.ALL_ALERTS, 1, OPEN, "alert_triggered"),
    (ResolutionRule.ALL_ALERTS, 2, RESOLVED, "alerts_resolved"),
    (ResolutionRule.ANY_ALERT, 0, OPEN, "alert_triggered"),
    (ResolutionRule.ANY_ALERT, 1, RESOLVED, "alert_resolved"),
    (ResolutionRule.ANY_ALERT, 2, RESOLVED, "alert_resolved"),
    (ResolutionRule.HUMAN_ONLY, 0, OPEN, "alert_triggered"),
    (ResolutionRule.HUMAN_ONLY, 1, OPEN, "alert_triggered"),
    (ResolutionRule.HUMAN_ONLY, 2, OPEN, "alert_triggered"),
)


class Ctx:
    def __init__(self, db: Database, org_id: int, maya: int) -> None:
        self.db = db
        self.org_id = org_id
        self.maya = Actor(maya, ActorVia.SESSION)
        self.serial = 0

    def fresh(self) -> str:
        self.serial += 1
        return f"res-{self.serial}"

    async def service(self, **rules) -> int:
        with org_context(self.org_id):
            service = PagerService(
                name=self.fresh(),
                grouping=Grouping.WINDOW,
                grouping_window_seconds=600,
                **rules,
            )
            await service.save(db=self.db)
            minted = await IntegrationKey.mint(
                by=self.maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=self.db
            )
        return minted.instance.id

    async def send(self, key: int, action: EventAction, dedup: str, at) -> None:
        with org_context(self.org_id):
            await record_event(
                key,
                action,
                dedup_key=dedup,
                payload=EventPayload(
                    summary=dedup, source="probe", severity=Severity.ERROR, timestamp=at
                )
                if action is EventAction.TRIGGER
                else None,
                timestamp=at,
                at=at,
                db=self.db,
            )

    async def incident_of(self, dedup: str) -> Incident:
        with org_context(self.org_id):
            alert = await Alert.objects.using(self.db).filter(dedup_key=dedup).first()
            assert alert is not None and alert.incident_id is not None
            found = (
                await Incident.objects.using(self.db)
                .filter(id=alert.incident_id)
                .first()
            )
        assert found is not None
        return found

    async def last_cause(self, incident_id: int) -> str:
        with org_context(self.org_id):
            row = (
                await IncidentTransition.objects.using(self.db)
                .filter(incident_id=incident_id)
                .order_by("-seq")
                .first()
            )
        assert row is not None
        return row.cause.value


async def test_table(c: Ctx, t0) -> None:
    print("\n── Every rule × every source sequence (I9) ──")
    keys = {rule: await c.service(resolution_rule=rule) for rule in ResolutionRule}
    for rule, resolved, state, cause in TABLE:
        a, b = c.fresh(), c.fresh()
        await c.send(keys[rule], EventAction.TRIGGER, a, t0)
        await c.send(keys[rule], EventAction.TRIGGER, b, t0 + timedelta(seconds=1))
        for n, dedup in enumerate((a, b)[:resolved]):
            await c.send(
                keys[rule], EventAction.RESOLVE, dedup, t0 + timedelta(seconds=2 + n)
            )
        incident = await c.incident_of(a)
        same = (await c.incident_of(b)).id == incident.id
        got = (incident.state, await c.last_cause(incident.id))
        check(
            f"{rule.value}, {resolved} of 2 alerts resolved: {state.value} ({cause})",
            same and got == (state, cause),
            repr(got),
        )
        if incident.state is not RESOLVED:
            with org_context(c.org_id):
                moved = await resolve(
                    incident.id, by=c.maya, at=t0 + timedelta(minutes=1), db=c.db
                )
            check(
                f"…{rule.value}: a person resolves it",
                moved.state is RESOLVED
                and await c.last_cause(incident.id) == "resolved",
            )


async def test_auto_resolve(c: Ctx, t0) -> None:
    print("\n── Auto-resolve ──")
    key = await c.service(auto_resolve_minutes=60)
    dedup = c.fresh()
    await c.send(key, EventAction.TRIGGER, dedup, t0)
    incident = await c.incident_of(dedup)
    await run_due(at=t0 + timedelta(minutes=59), db=c.db)
    early = await c.incident_of(dedup)
    await run_due(at=t0 + timedelta(minutes=60), db=c.db)
    late = await c.incident_of(dedup)
    check(
        "open an hour after it was triggered: resolved (auto_resolved), not before",
        early.state is OPEN
        and late.state is RESOLVED
        and await c.last_cause(incident.id) == "auto_resolved",
        repr((early.state, late.state)),
    )
    key = await c.service(auto_resolve_minutes=60, ack_timeout_minutes=10)
    again = c.fresh()
    await c.send(key, EventAction.TRIGGER, again, t0)
    retriggered = await c.incident_of(again)
    with org_context(c.org_id):
        await acknowledge(
            retriggered.id, by=c.maya, at=t0 + timedelta(minutes=1), db=c.db
        )
    await run_due(at=t0 + timedelta(minutes=11), db=c.db)
    await run_due(at=t0 + timedelta(minutes=60), db=c.db)
    stale = await c.incident_of(again)
    await run_due(at=t0 + timedelta(minutes=71), db=c.db)
    fresh = await c.incident_of(again)
    check(
        "triggered again at +11m: the first auto-resolve is stale, the second "
        "resolves it an hour after the re-trigger",
        stale.state is OPEN
        and stale.triggers == 2
        and fresh.state is RESOLVED
        and await c.last_cause(retriggered.id) == "auto_resolved",
        repr((stale.state, stale.triggers, fresh.state)),
    )


async def run_tests() -> None:
    async with app.lifespan():
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        c = Ctx(app.db, acme.id, maya.id)
        t0 = utc_now() + timedelta(days=1)
        await test_table(c, t0)
        await test_auto_resolve(c, t0)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
