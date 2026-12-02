#!/usr/bin/env python3
# hyper-test: db_isolated
"""A page reaches a person by their rules (plan row B7, with B8's messaging).

Through the intake, the escalation engine, the deadline ledger fired at named
instants (``run_due(at=)``) and the platform's messaging over a scripted
provider (``hyperdjango.testkit.fake_channel``, registered as ``fake`` in this
process, where the application's message queue sends):

* tom's rules for a high-urgency page — one contact at once, another two
  minutes later — send the first message in the page's transaction and the
  second when its deadline fires; acknowledged before then, the second is
  never sent;
* a low-urgency page inside his quiet hours waits until they end, then goes;
  a high-urgency one does not wait;
* a person with no rules is messaged at every verified contact at once;
  an unverified contact is never messaged, and a rule naming one, or naming
  somebody else's contact, is refused;
* a delayed message of a step the run has moved past (a reassignment) is
  never sent (B20);
* each page is one inbox row (``hyperdjango.notifications``) about its
  incident;
* every message has its own idempotency key, so firing again sends nothing
  twice;
* replying to a page through a channel that takes inbound messages (row H2):
  ``ack`` acknowledges the incident and ``resolve`` resolves it, as the
  person paged (``ActorVia.CHANNEL``); a callback the channel cannot verify
  is 401 and changes nothing; other text is ignored; a reply from an address
  no verified contact has does nothing; a reply answers the newest message
  SENT to the person, never a newer page whose message did not go; a
  message the provider gave no id is never acted on, and a retried or
  replayed callback acts once (``duplicate``) — never on the person's newer
  page.

The instants lie a day ahead of the real clock, so the application's own
sweeper never fires them.

Peak RSS: 397 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import run_due
from hyperdjango.messaging import (
    ChannelCapability,
    ContactMethod,
    DeliveryState,
    MessageDelivery,
    add_contact,
    confirm_verification,
    register_channel,
    start_verification,
)
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import hmac_sha256_hex, signing_key
from hyperdjango.notifications import Notification
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testing import TestClient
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
from services.hyperpager.incidents import acknowledge, reassign
from services.hyperpager.models import (
    Alert,
    EventAction,
    Incident,
    IncidentState,
    IntegrationKey,
    Page,
    PagerService,
    Severity,
    TargetKind,
    Urgency,
    UrgencyRule,
)
from services.hyperpager.paging import (
    PAGE_KIND,
    PagingRefused,
    RuleSpec,
    set_quiet_hours,
    set_rules,
)
from services.hyperpager.reachability import Target

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()
INBOUND_SECRET = "h2-provider-secret"
FAKE = FakeChannel(
    capabilities=frozenset(
        {
            ChannelCapability.SEND,
            ChannelCapability.RECEIPTS,
            ChannelCapability.VERIFICATION,
            ChannelCapability.INBOUND,
        }
    ),
    inbound_secret=INBOUND_SECRET,
)
WAIT = 30.0


class Ctx:
    def __init__(self, db: Database, org_id: int, users: dict[str, int]) -> None:
        self.db = db
        self.org_id = org_id
        self.users = users
        self.keys: dict[str, int] = {}
        self.serial = 0

    def fresh(self) -> str:
        self.serial += 1
        return f"pg-{self.serial}"

    async def contact(
        self, user: str, address: str, *, verify: bool = True
    ) -> ContactMethod:
        contact = await add_contact(self.users[user], "fake", address, db=self.db)
        if verify:
            await start_verification(contact.id, db=self.db)
            await await_until(lambda: FAKE.sent_to(address), WAIT, desc="code sent")
            code = FAKE.sent_to(address)[-1].body.split(" is ")[1][:6]
            assert await confirm_verification(contact.id, code, db=self.db)
        found = await ContactMethod.objects.filter(id=contact.id).first()
        assert found is not None
        return found

    async def service(self, name: str, policy_id: int, rule: UrgencyRule) -> None:
        with org_context(self.org_id):
            service = PagerService(name=name, urgency_rule=rule)
            await service.save(db=self.db)
            await escalation.assign_policy(
                service.id,
                policy_id,
                by=Actor(self.users["maya"], ActorVia.SESSION),
                db=self.db,
            )
            minted = await IntegrationKey.mint(
                by=self.users["maya"],
                scopes=INGEST_SCOPE,
                service_id=service.id,
                db=self.db,
            )
        self.keys[name] = minted.instance.id

    async def trigger(self, service: str, at) -> Incident:
        dedup = self.fresh()
        with org_context(self.org_id):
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
            incident = (
                await Incident.objects.using(self.db)
                .filter(id=alert.incident_id)
                .first()
            )
        assert incident is not None
        return incident

    async def deliveries(
        self, incident_id: int, *, state: DeliveryState | None = None
    ) -> list[MessageDelivery]:
        """The messages of the incident's pages, in send order — found by
        their idempotency keys (``page:<page id>:…``), since a message's text
        is encrypted and cleared once sent; only those in ``state`` when one
        is named."""
        with org_context(self.org_id):
            pages = {
                p.id
                for p in await Page.objects.using(self.db)
                .filter(incident_id=incident_id)
                .all()
            }
        rows = MessageDelivery.objects.filter(purpose="pager.page")
        if state is not None:
            rows = rows.filter(state=state)
        return [
            r
            for r in await rows.order_by("id").all()
            if int(r.idempotency_key.split(":")[1]) in pages
        ]

    async def messages(self, incident_id: int) -> list[str]:
        """The addresses messaged for the incident's pages, in send order."""
        return [r.address for r in await self.deliveries(incident_id)]


async def test_rules(c: Ctx, t0) -> None:
    print("\n── Rules: at once, then two minutes later ──")
    incident = await c.trigger("high", t0)
    first = await c.messages(incident.id)
    await run_due(at=t0 + timedelta(minutes=1), db=c.db)
    early = await c.messages(incident.id)
    await run_due(at=t0 + timedelta(minutes=2), db=c.db)
    both = await c.messages(incident.id)
    inbox = await Notification.objects.filter(
        recipient_id=c.users["tom"], kind=PAGE_KIND, target_id=incident.id
    ).all()
    check(
        "the page is one inbox row for tom, about the incident",
        len(inbox) == 1 and inbox[0].target_type == "incident",
        repr(inbox),
    )
    check(
        "the first contact is messaged in the page's transaction, the second at +2m",
        first == ["+tom-a"] and early == ["+tom-a"] and both == ["+tom-a", "+tom-b"],
        f"{first} {early} {both}",
    )
    await await_until(lambda: FAKE.sent_to("+tom-b"), WAIT, desc="second message sent")
    await run_due(at=t0 + timedelta(minutes=3), db=c.db)
    check(
        "firing again sends nothing twice (one delivery per rule per page)",
        await c.messages(incident.id) == ["+tom-a", "+tom-b"],
    )
    acked = await c.trigger("high", t0)
    with org_context(c.org_id):
        await acknowledge(
            acked.id,
            by=Actor(c.users["tom"], ActorVia.SESSION),
            at=t0 + timedelta(minutes=1),
            db=c.db,
        )
    await run_due(at=t0 + timedelta(minutes=5), db=c.db)
    check(
        "acknowledged before +2m: the second message is never sent",
        await c.messages(acked.id) == ["+tom-a"],
        repr(await c.messages(acked.id)),
    )


async def test_superseded(c: Ctx, t0) -> None:
    print("\n── A run that moved on stops the old step's messages (B20) ──")
    incident = await c.trigger("high", t0)
    with org_context(c.org_id):
        await reassign(
            incident.id,
            user_id=c.users["ines"],
            by=Actor(c.users["maya"], ActorVia.SESSION),
            at=t0 + timedelta(minutes=1),
            db=c.db,
        )
    await run_due(at=t0 + timedelta(minutes=5), db=c.db)
    check(
        "reassigned at +1m: ines is messaged, tom's +2m text never goes",
        await c.messages(incident.id) == ["+tom-a", "+ines-a"],
        repr(await c.messages(incident.id)),
    )


async def test_quiet_hours(c: Ctx, t0) -> None:
    print("\n── Quiet hours ──")
    week_minute = t0.weekday() * 1440 + t0.hour * 60 + t0.minute
    start = max(week_minute - 5, 0)
    # Quiet hours that end inside the level's 30-minute timeout: the deferred
    # message is still the current step's when they end.
    end = min(week_minute + 20, 10079)
    with org_context(c.org_id):
        await set_quiet_hours(c.users["tom"], "UTC", ((start, end),), db=c.db)
    low = await c.trigger("low", t0)
    held = await c.messages(low.id)
    quiet_end = t0.replace(second=0, microsecond=0) + timedelta(
        minutes=end - week_minute
    )
    await run_due(at=quiet_end, db=c.db)
    sent = await c.messages(low.id)
    check(
        "a low-urgency page inside quiet hours waits until they end, then goes",
        held == [] and sent == ["+tom-a"],
        f"{held} {sent}",
    )
    high = await c.trigger("high", t0)
    check(
        "a high-urgency page does not wait",
        await c.messages(high.id) == ["+tom-a"],
    )
    with org_context(c.org_id):
        await set_quiet_hours(c.users["tom"], "UTC", (), db=c.db)


async def test_defaults_and_refusals(c: Ctx, t0, unverified: ContactMethod) -> None:
    print("\n── Defaults and refusals ──")
    incident = await c.trigger("ines-first", t0)
    check(
        "no rules: every verified contact at once; the unverified one never",
        await c.messages(incident.id) == ["+ines-a"],
        repr(await c.messages(incident.id)),
    )
    refusals = []
    for rules in (
        (RuleSpec(unverified.id, 0),),
        (RuleSpec((await c.contact("maya", "+maya-a")).id, 0),),
    ):
        try:
            with org_context(c.org_id):
                await set_rules(c.users["ines"], Urgency.HIGH, rules, db=c.db)
        except PagingRefused:
            refusals.append(True)
        else:
            refusals.append(False)
    check(
        "a rule naming an unverified or someone else's contact is refused",
        refusals == [True, True],
    )


def _callback(client: TestClient, messages: list[dict[str, str]], *, secret: str):
    body = fast_json_dumps({"messages": messages})
    return client.post(
        "/messaging/inbound/fake/fake",
        data=body,
        headers={
            "content-type": "application/json",
            "x-fake-signature": hmac_sha256_hex(signing_key(secret), body),
        },
    )


async def _state(c: Ctx, incident_id: int) -> Incident:
    with org_context(c.org_id):
        found = await Incident.objects.using(c.db).filter(id=incident_id).first()
    assert found is not None
    return found


async def _tom_a_quiet() -> bool:
    """No message to ``+tom-a`` is queued or being sent."""
    return not await MessageDelivery.objects.filter(
        address="+tom-a",
        state__in=[DeliveryState.QUEUED, DeliveryState.SENDING],
    ).exists()


async def _paged(
    c: Ctx, at, state: DeliveryState, *, answer: tuple[str, ...] = ()
) -> Incident:
    """A low-urgency page to tom, once THIS page's message to ``+tom-a`` is
    in ``state``. A reply that does not thread answers the contact's newest
    SENT message (``messaging._answered``), so a reply sent before this
    page's own message is SENT answers an earlier page.

    The page is triggered only once no earlier message to +tom-a is in
    flight, and ``answer`` (the fake's scripted modes) is set between that
    and the trigger. On a slow runner an earlier page's message still queued
    was sent AFTER this one -- the newest SENT, so a reply meant for this
    page acknowledged that one -- or took the scripted failure meant for this
    page's message, whose dead letter the wait below then never saw."""
    await await_until(_tom_a_quiet, WAIT, desc="earlier messages to +tom-a settled")
    if answer:
        FAKE.script("+tom-a", *answer)
    incident = await c.trigger("low", at)

    async def settled() -> bool:
        return any(
            r.address == "+tom-a" for r in await c.deliveries(incident.id, state=state)
        )

    await await_until(settled, WAIT, desc=f"page message {state.value}")
    return incident


async def test_replies(c: Ctx, t0) -> None:
    print("\n── Replies through the channel (H2) ──")
    client = TestClient(app)
    incident = await _paged(c, t0 + timedelta(hours=3), DeliveryState.SENT)
    forged = _callback(
        client, [{"address": "+tom-a", "text": "ack", "id": "m-forged"}], secret="wrong"
    )
    check(
        "a callback the channel cannot verify is 401 and changes nothing",
        forged.status == 401
        and (await _state(c, incident.id)).state is IncidentState.TRIGGERED,
        f"{forged.status} {forged.text()}",
    )
    noise = _callback(
        client,
        [{"address": "+tom-a", "text": "on my way", "id": "m-noise"}],
        secret=INBOUND_SECRET,
    )
    stranger = _callback(
        client,
        [{"address": "+nobody", "text": "ack", "id": "m-stranger"}],
        secret=INBOUND_SECRET,
    )
    unidentified = _callback(
        client, [{"address": "+tom-a", "text": "ack"}], secret=INBOUND_SECRET
    )
    check(
        "other text is ignored; an address no verified contact has does nothing",
        noise.json()["results"] == ["ignored"]
        and stranger.json()["results"] == ["unknown"]
        and (await _state(c, incident.id)).state is IncidentState.TRIGGERED,
        f"{noise.text()} {stranger.text()}",
    )
    check(
        "a message the provider gave no id is never acted on (it could not be "
        "acted on once)",
        unidentified.json()["results"] == ["unidentified"]
        and (await _state(c, incident.id)).state is IncidentState.TRIGGERED,
        unidentified.text(),
    )

    # A newer page whose message never reached tom: the reply below cannot be
    # an answer to it, so it answers the newest message that was SENT.
    unsent = await _paged(
        c,
        t0 + timedelta(hours=4),
        DeliveryState.DEAD_LETTERED,
        answer=("permanent",),
    )
    acked = _callback(
        client,
        [{"address": "+tom-a", "text": "ACK, looking", "id": "m-ack"}],
        secret=INBOUND_SECRET,
    )
    after = await _state(c, incident.id)
    check(
        "replying ack acknowledges the incident, as the person paged",
        acked.status == 200
        and acked.json()["results"] == ["ack"]
        and after.state is IncidentState.ACKNOWLEDGED
        and after.acknowledged_by == c.users["tom"],
        f"{acked.text()} {after.state} {after.acknowledged_by}",
    )
    untouched = await _state(c, unsent.id)
    check(
        "a reply answers the newest message sent: a page whose message never "
        "went is untouched",
        untouched.state is IncidentState.TRIGGERED,
        repr(untouched.state),
    )
    resolve_reply = [{"address": "+tom-a", "text": "resolve", "id": "m-resolve"}]
    resolved = _callback(client, resolve_reply, secret=INBOUND_SECRET)
    check(
        "replying resolve resolves it",
        resolved.json()["results"] == ["resolve"]
        and (await _state(c, incident.id)).state is IncidentState.RESOLVED,
        resolved.text(),
    )
    # The provider retries (or someone replays) that signed callback after
    # tom is paged again: a reply that does not thread answers the newest
    # message, so acting on it again would resolve the NEW incident.
    newer = await _paged(c, t0 + timedelta(hours=5), DeliveryState.SENT)
    replayed = _callback(client, resolve_reply, secret=INBOUND_SECRET)
    check(
        "a retried or replayed callback acts once: duplicate, and the newer "
        "incident is untouched",
        replayed.status == 200
        and replayed.json()["results"] == ["duplicate"]
        and (await _state(c, newer.id)).state is IncidentState.TRIGGERED,
        f"{replayed.text()} {(await _state(c, newer.id)).state}",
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
        tom_a = await c.contact("tom", "+tom-a")
        tom_b = await c.contact("tom", "+tom-b")
        await c.contact("ines", "+ines-a")
        unverified = await c.contact("ines", "+ines-b", verify=False)
        with org_context(acme.id):
            await set_rules(
                users["tom"],
                Urgency.HIGH,
                (RuleSpec(tom_a.id, 0), RuleSpec(tom_b.id, 2)),
                db=db,
            )
            await set_rules(users["tom"], Urgency.LOW, (RuleSpec(tom_a.id, 0),), db=db)
            policies = {}
            for who in ("tom", "ines"):
                policies[who] = await escalation.create_policy(
                    escalation.PolicySpec(
                        name=f"{who} first",
                        levels=(
                            escalation.LevelSpec(
                                30, (Target(TargetKind.USER, users[who]),)
                            ),
                        ),
                        fallback=(Target(TargetKind.USER, users["maya"]),),
                    ),
                    orgs=orgs,
                    by=Actor(users["maya"], ActorVia.SESSION),
                    db=db,
                )
        await c.service("high", policies["tom"].id, UrgencyRule.HIGH)
        await c.service("low", policies["tom"].id, UrgencyRule.LOW)
        await c.service("ines-first", policies["ines"].id, UrgencyRule.HIGH)
        t0 = utc_now() + timedelta(days=1)
        await test_rules(c, t0)
        await test_superseded(c, t0)
        await test_quiet_hours(c, t0)
        await test_defaults_and_refusals(c, t0, unverified)
        await test_replies(c, t0)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
