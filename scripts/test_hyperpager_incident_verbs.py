#!/usr/bin/env python3
# hyper-test: db_isolated
"""Re-triggering verbs: ack timeout, snooze, reassign (plan row B9).

Through the intake, the incident verbs and the deadline ledger fired at named
instants (``run_due(at=)``), on a service with a ten-minute ack timeout and a
policy that pages tom (fallback maya):

* ack timeout: acknowledged and not resolved for ten minutes, the incident is
  triggered again (cause ``ack_timeout``) and its escalation restarts — tom is
  paged again at a new step; resolved before then, nothing happens; a stale
  timeout (the incident acknowledged again since) does nothing;
* snooze: only an acknowledged incident is snoozed; the snooze cancels the
  ack timeout, and when it runs out the incident triggers again (cause
  ``snooze_ended``) — a later snooze replaces an earlier one, so only the
  latest fires; resolved before then, nothing;
* reassign: a triggered incident handed to ines pages ines at once and keeps
  paging her; an acknowledged one is triggered again (cause ``reassigned``) for
  her; a resolved one, or a stranger, is refused;
* a source's repeated trigger on an alert it acknowledged long ago is not an
  acknowledgement: it neither undoes an ack-timeout re-trigger nor a
  reassignment (B15);
* a snooze ended by a reassignment never fires later, after the incident is
  acknowledged again (B16);
* every transition is in the incident's log, in order.

The instants lie a day ahead of the real clock, so the application's own
sweeper never fires them.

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
from services.hyperpager import escalation
from services.hyperpager.app import app, orgs
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.incidents import (
    IncidentRefused,
    acknowledge,
    reassign,
    resolve,
    snooze,
)
from services.hyperpager.models import (
    Alert,
    EventAction,
    Incident,
    IncidentState,
    IncidentTransition,
    IntegrationKey,
    Page,
    PagerService,
    Severity,
    TargetKind,
    TransitionCause,
)
from services.hyperpager.reachability import Target

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()
ACK_TIMEOUT = timedelta(minutes=10)


class Ctx:
    def __init__(
        self, db: Database, org_id: int, users: dict[str, int], key: int
    ) -> None:
        self.db = db
        self.org_id = org_id
        self.users = users
        self.key = key
        self.serial = 0

    def person(self, name: str) -> Actor:
        return Actor(self.users[name], ActorVia.SESSION)

    async def send(self, action: EventAction, dedup: str, at) -> None:
        """One event from the source, at ``at`` by its clock and ours."""
        with org_context(self.org_id):
            await record_event(
                self.key,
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

    async def trigger(self, at) -> Incident:
        self.serial += 1
        self.last_dedup = dedup = f"verb-{self.serial}"
        await self.send(EventAction.TRIGGER, dedup, at)
        with org_context(self.org_id):
            alert = await Alert.objects.using(self.db).filter(dedup_key=dedup).first()
            assert alert is not None and alert.incident_id is not None
        return await self.incident(alert.incident_id)

    async def incident(self, incident_id: int) -> Incident:
        with org_context(self.org_id):
            found = await Incident.objects.using(self.db).filter(id=incident_id).first()
        assert found is not None
        return found

    async def causes(self, incident_id: int) -> list[str]:
        with org_context(self.org_id):
            rows = (
                await IncidentTransition.objects.using(self.db)
                .filter(incident_id=incident_id)
                .order_by("seq")
                .all()
            )
        return [r.cause.value for r in rows]

    async def paged(self, incident_id: int) -> list[tuple[int, str]]:
        names = {v: k for k, v in self.users.items()}
        with org_context(self.org_id):
            rows = (
                await Page.objects.using(self.db)
                .filter(incident_id=incident_id)
                .order_by("step")
                .all()
            )
        return [(p.step, names[p.user_id]) for p in rows]

    async def call(self, verb, incident_id: int, **kwargs) -> Incident:
        with org_context(self.org_id):
            return await verb(incident_id, db=self.db, **kwargs)

    async def refused(self, verb, incident_id: int, **kwargs) -> bool:
        try:
            await self.call(verb, incident_id, **kwargs)
        except IncidentRefused:
            return True
        return False

    async def sweep(self, at) -> None:
        await run_due(at=at, db=self.db)


async def test_ack_timeout(c: Ctx, t0) -> None:
    print("\n── Ack timeout ──")
    incident = await c.trigger(t0)
    await c.call(
        acknowledge, incident.id, by=c.person("tom"), at=t0 + timedelta(minutes=1)
    )
    await c.sweep(t0 + timedelta(minutes=10))
    early = await c.incident(incident.id)
    await c.sweep(t0 + timedelta(minutes=1) + ACK_TIMEOUT)
    again = await c.incident(incident.id)
    check(
        "not before the timeout; at it, triggered again by ack_timeout",
        early.state is IncidentState.ACKNOWLEDGED
        and again.state is IncidentState.TRIGGERED
        and (await c.causes(incident.id))[-1] == TransitionCause.ACK_TIMEOUT.value,
        repr(await c.causes(incident.id)),
    )
    check(
        "…and its escalation restarted: tom paged again at a new step",
        await c.paged(incident.id) == [(1, "tom"), (2, "tom")],
        repr(await c.paged(incident.id)),
    )
    done = await c.trigger(t0)
    await c.call(acknowledge, done.id, by=c.person("tom"), at=t0 + timedelta(minutes=1))
    await c.call(resolve, done.id, by=c.person("tom"), at=t0 + timedelta(minutes=2))
    await c.sweep(t0 + timedelta(hours=1))
    check(
        "resolved before the timeout: it stays resolved, nobody paged again",
        (await c.incident(done.id)).state is IncidentState.RESOLVED
        and await c.paged(done.id) == [(1, "tom")],
    )


async def test_snooze(c: Ctx, t0) -> None:
    print("\n── Snooze ──")
    incident = await c.trigger(t0)
    triggered_refused = await c.refused(
        snooze, incident.id, until=t0 + timedelta(minutes=30), by=c.person("tom"), at=t0
    )
    check(
        "a triggered incident is not snoozed (acknowledge it first)", triggered_refused
    )
    await c.call(
        acknowledge, incident.id, by=c.person("tom"), at=t0 + timedelta(minutes=1)
    )
    await c.call(
        snooze,
        incident.id,
        until=t0 + timedelta(minutes=30),
        by=c.person("tom"),
        at=t0 + timedelta(minutes=2),
    )
    await c.call(
        snooze,
        incident.id,
        until=t0 + timedelta(minutes=45),
        by=c.person("tom"),
        at=t0 + timedelta(minutes=3),
    )
    await c.sweep(t0 + timedelta(minutes=12))
    after_timeout = await c.incident(incident.id)
    await c.sweep(t0 + timedelta(minutes=31))
    after_first = await c.incident(incident.id)
    await c.sweep(t0 + timedelta(minutes=45))
    after_latest = await c.incident(incident.id)
    check(
        "the snooze cancels the ack timeout, and the replaced snooze never fires",
        after_timeout.state is IncidentState.ACKNOWLEDGED
        and after_first.state is IncidentState.ACKNOWLEDGED
        and after_first.snoozed_until == t0 + timedelta(minutes=45),
        repr((after_timeout.state, after_first.state)),
    )
    check(
        "the latest snooze runs out: triggered again by snooze_ended, paged again",
        after_latest.state is IncidentState.TRIGGERED
        and after_latest.snoozed_until is None
        and (await c.causes(incident.id))[-1] == TransitionCause.SNOOZE_ENDED.value
        and await c.paged(incident.id) == [(1, "tom"), (2, "tom")],
        repr(await c.causes(incident.id)),
    )


async def test_reassign(c: Ctx, t0) -> None:
    print("\n── Reassign ──")
    incident = await c.trigger(t0)
    await c.call(
        reassign,
        incident.id,
        user_id=c.users["ines"],
        by=c.person("tom"),
        at=t0 + timedelta(minutes=1),
    )
    await c.sweep(t0 + timedelta(minutes=31))
    check(
        "a triggered incident handed to ines pages her now, and again at its timeout",
        await c.paged(incident.id) == [(1, "tom"), (2, "ines"), (3, "ines")],
        repr(await c.paged(incident.id)),
    )
    acked = await c.trigger(t0)
    await c.call(
        acknowledge, acked.id, by=c.person("tom"), at=t0 + timedelta(minutes=1)
    )
    moved = await c.call(
        reassign,
        acked.id,
        user_id=c.users["ines"],
        by=c.person("tom"),
        at=t0 + timedelta(minutes=2),
    )
    check(
        "an acknowledged one is triggered again (reassigned) and ines paged",
        moved.state is IncidentState.TRIGGERED
        and (await c.causes(acked.id))[-1] == TransitionCause.REASSIGNED.value
        and await c.paged(acked.id) == [(1, "tom"), (2, "ines")],
        repr(await c.paged(acked.id)),
    )
    await c.call(resolve, acked.id, by=c.person("tom"), at=t0 + timedelta(minutes=3))
    stranger = await User(username="verb-stranger", email="s@example.test").save()
    check(
        "a resolved incident, or a stranger, is refused",
        await c.refused(
            reassign, acked.id, user_id=c.users["ines"], by=c.person("tom"), at=t0
        )
        and await c.refused(
            reassign, incident.id, user_id=stranger.id, by=c.person("tom"), at=t0
        ),
    )


async def test_repeats_do_not_reacknowledge(c: Ctx, t0) -> None:
    print("\n── A source's repeated trigger is not an acknowledgement (B15) ──")
    incident = await c.trigger(t0)
    dedup = c.last_dedup
    await c.send(EventAction.ACKNOWLEDGE, dedup, t0 + timedelta(minutes=1))
    acked = await c.incident(incident.id)
    await c.sweep(t0 + timedelta(minutes=1) + ACK_TIMEOUT)
    await c.send(EventAction.TRIGGER, dedup, t0 + timedelta(minutes=12))
    after = await c.incident(incident.id)
    check(
        "source-acked, re-triggered by the ack timeout, then the monitor repeats: "
        "still triggered and paged again",
        acked.state is IncidentState.ACKNOWLEDGED
        and after.state is IncidentState.TRIGGERED
        and (await c.causes(incident.id))[-1] == TransitionCause.ACK_TIMEOUT.value
        and await c.paged(incident.id) == [(1, "tom"), (2, "tom")],
        repr((after.state, await c.causes(incident.id))),
    )
    handed = await c.trigger(t0)
    hand_dedup = c.last_dedup
    await c.send(EventAction.ACKNOWLEDGE, hand_dedup, t0 + timedelta(minutes=1))
    await c.call(
        reassign,
        handed.id,
        user_id=c.users["ines"],
        by=c.person("tom"),
        at=t0 + timedelta(minutes=2),
    )
    await c.send(EventAction.TRIGGER, hand_dedup, t0 + timedelta(minutes=3))
    check(
        "a reassignment survives the monitor's repeats",
        (await c.incident(handed.id)).state is IncidentState.TRIGGERED,
    )


async def test_stale_snooze_end(c: Ctx, t0) -> None:
    print("\n── A snooze ended by a reassign never fires later (B16) ──")
    incident = await c.trigger(t0)
    await c.call(
        acknowledge, incident.id, by=c.person("tom"), at=t0 + timedelta(minutes=1)
    )
    await c.call(
        snooze,
        incident.id,
        until=t0 + timedelta(hours=4),
        by=c.person("tom"),
        at=t0 + timedelta(minutes=2),
    )
    await c.call(
        reassign,
        incident.id,
        user_id=c.users["ines"],
        by=c.person("tom"),
        at=t0 + timedelta(hours=1),
    )
    await c.call(
        acknowledge,
        incident.id,
        by=c.person("ines"),
        at=t0 + timedelta(hours=1, minutes=5),
    )
    await c.sweep(t0 + timedelta(hours=4))
    # (The service's ack timeout may trigger it again after ines's
    # acknowledgement; what must never happen is the dead snooze firing.)
    check(
        "snooze → reassign → acknowledge: the old snooze never ends anything",
        TransitionCause.SNOOZE_ENDED.value not in await c.causes(incident.id),
        repr(await c.causes(incident.id)),
    )


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        assert acme is not None
        users = {}
        for name in ("maya", "tom", "ines"):
            user = await User.objects.filter(username=name).first()
            assert user is not None
            users[name] = user.id
        with org_context(acme.id):
            policy = await escalation.create_policy(
                escalation.PolicySpec(
                    name="Tom, then maya",
                    levels=(
                        escalation.LevelSpec(
                            60, (Target(TargetKind.USER, users["tom"]),)
                        ),
                    ),
                    fallback=(Target(TargetKind.USER, users["maya"]),),
                ),
                orgs=orgs,
                by=Actor(users["maya"], ActorVia.SESSION),
                db=db,
            )
            service = PagerService(
                name="Timed", ack_timeout_minutes=int(ACK_TIMEOUT.total_seconds() // 60)
            )
            await service.save(db=db)
            await escalation.assign_policy(
                service.id, policy.id, by=Actor(users["maya"], ActorVia.SESSION), db=db
            )
            minted = await IntegrationKey.mint(
                by=users["maya"], scopes=INGEST_SCOPE, service_id=service.id, db=db
            )
        c = Ctx(db, acme.id, users, minted.instance.id)
        t0 = utc_now() + timedelta(days=1)
        await test_ack_timeout(c, t0)
        await test_snooze(c, t0)
        await test_reassign(c, t0)
        await test_repeats_do_not_reacknowledge(c, t0)
        await test_stale_snooze_end(c, t0)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
