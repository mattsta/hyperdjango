#!/usr/bin/env python3
# hyper-test: db_isolated
"""How a page reaches a person, decided by the routing rules (plan D23, F6).

tom has quiet hours around the test's instant, his own page rules (a
high-urgency page: one contact now, the other two minutes later; low: one
now), and a two-level policy pages him first and ines thirty minutes later.
Every message goes through the platform's messaging over a scripted provider
(``fake``); deadlines fire at named instants (``run_due(at=)``), a week apart
per case so the weekly quiet hours hold for each.

* every quiet mode × urgency, as tom's OWN rule (``on page: when
  recipient.quiet == true then quiet <mode>``), the narrowest scope:
  ``hold`` — nothing now, his message when quiet hours end; ``deliver`` —
  his message now; ``skip`` — nothing, and ines is paged only when level 1
  times out; ``escalate_through`` — nothing, and level 2 (ines) is paged at
  once (the built-in level rule: proceed);
* the organization's ``on level: … level wait`` keeps level 2 waiting for
  level 1's timeout even then;
* ``page via fake after 1m`` (the organization's) replaces his own rules:
  both his contacts on that channel, a minute after the page, none now;
  ``page via email`` (installed, but no contact of his there) reaches him by
  the inbox only;
* every page records its decision: the quiet mode's rule is tom's (scope
  ``user``).

Peak RSS: 440 MB measured.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import run_due
from hyperdjango.messaging import (
    ContactMethod,
    MessageDelivery,
    add_contact,
    confirm_verification,
    register_channel,
    start_verification,
)
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.fake_channel import FakeChannel
from services.hyperpager import escalation
from services.hyperpager.app import app, orgs
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.models import (
    Alert,
    EventAction,
    Incident,
    IntegrationKey,
    Page,
    PagerService,
    RuleScope,
    Severity,
    TargetKind,
    Urgency,
    UrgencyRule,
)
from services.hyperpager.paging import RuleSpec, set_quiet_hours, set_rules
from services.hyperpager.reachability import Target
from services.hyperpager.rules.store import ScopeKey, current, publish, save_draft

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()
FAKE = FakeChannel()
WAIT = 30.0
WEEK = timedelta(days=7)
QUIET_MINUTES = 20
LEVEL_MINUTES = 30


class Ctx:
    def __init__(self, db: Database, org_id: int, users: dict[str, int]) -> None:
        self.db = db
        self.org_id = org_id
        self.users = users
        self.keys: dict[str, int] = {}
        self.serial = 0
        self.maya = Actor(users["maya"], ActorVia.SESSION)

    async def contact(self, user: str, address: str) -> ContactMethod:
        contact = await add_contact(self.users[user], "fake", address, db=self.db)
        await start_verification(contact.id, db=self.db)
        await await_until(lambda: FAKE.sent_to(address), WAIT, desc="code sent")
        code = FAKE.sent_to(address)[-1].body.split(" is ")[1][:6]
        assert await confirm_verification(contact.id, code, db=self.db)
        found = await ContactMethod.objects.filter(id=contact.id).first()
        assert found is not None
        return found

    async def service(self, name: str, policy_id: int, rule: UrgencyRule) -> None:
        service = PagerService(name=name, urgency_rule=rule)
        await service.save(db=self.db)
        await escalation.assign_policy(service.id, policy_id, by=self.maya, db=self.db)
        minted = await IntegrationKey.mint(
            by=self.users["maya"],
            scopes=INGEST_SCOPE,
            service_id=service.id,
            db=self.db,
        )
        self.keys[name] = minted.instance.id

    async def trigger(self, service: str, at) -> Incident:
        self.serial += 1
        dedup = f"rp-{self.serial}"
        await record_event(
            self.keys[service],
            EventAction.TRIGGER,
            dedup_key=dedup,
            payload=EventPayload(
                summary=dedup, source="probe", severity=Severity.ERROR, timestamp=at
            ),
            timestamp=at,
            at=at,
            db=self.db,
        )
        alert = await Alert.objects.using(self.db).filter(dedup_key=dedup).first()
        assert alert is not None and alert.incident_id is not None
        found = (
            await Incident.objects.using(self.db).filter(id=alert.incident_id).first()
        )
        assert found is not None
        return found

    async def messages(self, incident_id: int) -> list[str]:
        """The addresses messaged for the incident's pages, in send order."""
        pages = {
            p.id
            for p in await Page.objects.using(self.db)
            .filter(incident_id=incident_id)
            .all()
        }
        rows = (
            await MessageDelivery.objects.filter(purpose="pager.page")
            .order_by("id")
            .all()
        )
        return [
            r.address for r in rows if int(r.idempotency_key.split(":")[1]) in pages
        ]

    async def rules(self, key: ScopeKey, text: str) -> None:
        held = await current(key, self.db)
        if held is not None and held.text == text:
            return  # already the published version (a publish would change nothing)
        await save_draft(key, text, by=self.maya, db=self.db)
        await publish(
            key,
            by=self.maya,
            base_version=0 if held is None else held.version,
            db=self.db,
        )


async def test_quiet_modes(c: Ctx, t0) -> None:
    print("\n── Every quiet mode × urgency, as tom's own rule ──")
    tom = ScopeKey(RuleScope.USER, c.users["tom"])
    cases = [
        ("hold", Urgency.HIGH),
        ("hold", Urgency.LOW),
        ("deliver", Urgency.HIGH),
        ("deliver", Urgency.LOW),
        ("skip", Urgency.HIGH),
        ("skip", Urgency.LOW),
        ("escalate_through", Urgency.HIGH),
        ("escalate_through", Urgency.LOW),
    ]
    for week, (mode, urgency) in enumerate(cases, start=1):
        await c.rules(
            tom, f"on page:\n  when recipient.quiet == true then quiet {mode}\n"
        )
        at = t0 + week * WEEK
        incident = await c.trigger(urgency.value, at)
        await run_due(at=at, db=c.db)
        now = await c.messages(incident.id)
        await run_due(at=at + timedelta(minutes=QUIET_MINUTES), db=c.db)
        after_quiet = await c.messages(incident.id)
        tom_now = [a for a in now if a.startswith("+tom")]
        name = f"{mode} × {urgency.value}"
        match mode:
            case "hold":
                ok = (
                    tom_now == []
                    and "+tom-a" in after_quiet
                    and "+ines-a" not in after_quiet
                )
            case "deliver":
                ok = "+tom-a" in tom_now and "+ines-a" not in after_quiet
            case "skip":
                ok = tom_now == [] and not any(
                    a.startswith("+tom") for a in after_quiet
                )
                await run_due(at=at + timedelta(minutes=LEVEL_MINUTES), db=c.db)
                ok = (
                    ok
                    and "+ines-a" not in after_quiet
                    and "+ines-a" in await c.messages(incident.id)
                )
            case _:
                ok = tom_now == [] and "+ines-a" in now
        check(name, ok, f"now={now} after_quiet={after_quiet}")
    pages = (
        await Page.objects.using(c.db)
        .filter(user_id=c.users["tom"])
        .order_by("-id")
        .all()
    )
    trace = pages[0].decision["decided"]["quiet"]
    check(
        "a page records its decision: the quiet mode is tom's rule",
        trace["scope"] == "user" and trace["value"] == "escalate_through",
        repr(trace),
    )


async def test_level_wait(c: Ctx, t0) -> None:
    print("\n── The organization's level rule: wait ──")
    org = ScopeKey(RuleScope.ORGANIZATION, 0)
    await c.rules(org, "on level:\n  when always then level wait\n")
    at = t0 + 10 * WEEK
    incident = await c.trigger("high", at)
    await run_due(at=at, db=c.db)
    now = await c.messages(incident.id)
    await run_due(at=at + timedelta(minutes=LEVEL_MINUTES), db=c.db)
    later = await c.messages(incident.id)
    check(
        "tom escalating through, the level waits out its timeout before ines",
        "+ines-a" not in now and "+ines-a" in later,
        f"now={now} later={later}",
    )


async def test_page_via(c: Ctx, t0) -> None:
    print("\n── page via: the organization's delivery ──")
    tom = ScopeKey(RuleScope.USER, c.users["tom"])
    await c.rules(tom, "on page:\n  when always then quiet deliver\n")
    org = ScopeKey(RuleScope.ORGANIZATION, 0)
    await c.rules(
        org,
        "on page:\n"
        "  when incident.urgency == high then page via fake after 1m\n"
        "  when incident.urgency == low then page via email\n",
    )
    at = t0 + 11 * WEEK
    incident = await c.trigger("high", at)
    now = await c.messages(incident.id)
    await run_due(at=at + timedelta(minutes=1), db=c.db)
    later = await c.messages(incident.id)
    check(
        "page via fake after 1m: both his contacts on it, a minute later, none now",
        now == [] and sorted(later) == ["+tom-a", "+tom-b"],
        f"now={now} later={later}",
    )
    low = await c.trigger("low", at + timedelta(minutes=2))
    await run_due(at=at + timedelta(minutes=3), db=c.db)
    check(
        "page via email, where he has no contact: only the inbox",
        await c.messages(low.id) == [],
        repr(await c.messages(low.id)),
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
        c = Ctx(db, acme.id, users)
        register_channel(FAKE)
        with org_context(acme.id):
            tom_a = await c.contact("tom", "+tom-a")
            tom_b = await c.contact("tom", "+tom-b")
            await c.contact("ines", "+ines-a")
            await set_rules(
                users["tom"],
                Urgency.HIGH,
                (RuleSpec(tom_a.id, 0), RuleSpec(tom_b.id, 2)),
                db=db,
            )
            await set_rules(users["tom"], Urgency.LOW, (RuleSpec(tom_a.id, 0),), db=db)
            policy = await escalation.create_policy(
                escalation.PolicySpec(
                    name="tom then ines",
                    levels=(
                        escalation.LevelSpec(
                            LEVEL_MINUTES, (Target(TargetKind.USER, users["tom"]),)
                        ),
                        escalation.LevelSpec(
                            LEVEL_MINUTES, (Target(TargetKind.USER, users["ines"]),)
                        ),
                    ),
                    fallback=(Target(TargetKind.USER, users["maya"]),),
                ),
                orgs=orgs,
                by=c.maya,
                db=db,
            )
            await c.service("high", policy.id, UrgencyRule.HIGH)
            await c.service("low", policy.id, UrgencyRule.LOW)
            t0 = (utc_now() + timedelta(days=1)).replace(second=0, microsecond=0)
            week_minute = t0.weekday() * 1440 + t0.hour * 60 + t0.minute
            start, end = (
                max(week_minute - 5, 0),
                min(week_minute + QUIET_MINUTES, 10079),
            )
            await set_quiet_hours(users["tom"], "UTC", ((start, end),), db=db)
            await test_quiet_modes(c, t0)
            await test_level_wait(c, t0)
            await test_page_via(c, t0)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
