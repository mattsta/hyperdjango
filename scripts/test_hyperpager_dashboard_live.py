#!/usr/bin/env python3
# hyper-test: db_isolated
"""The dashboard's live hints (plan row D1), in process, through the real
intake and verbs:

* an incident move publishes ``{"incident_id", "kind", "seq"}`` on its
  organization's channel (``dashboard.live_channel``) once it commits;
* a move inside a transaction that rolls back publishes nothing;
* another organization's channel hears none of it;
* an open stream's follow takes the channel's hints, and a channel that
  closes under it ends it with an ``ended`` event (reason ``channel``, the
  browser's retry) rather than a silent close; a failed re-check ends it
  with its reason.

Peak RSS: 470 MB measured (the application; a few rows).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.channels import ChannelBridge, Message, Overflow, get_channel_layer
from hyperdjango.clock import utc_now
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
from services.hyperpager import incidents
from services.hyperpager.app import app, orgs
from services.hyperpager.dashboard import (
    CHANNEL,
    CHANNEL_RETRY_MS,
    LiveFollow,
    ended_event,
    live_channel,
)
from services.hyperpager.events import (
    INGEST_SCOPE,
    EventPayload,
    record_event,
)
from services.hyperpager.models import (
    EventAction,
    Incident,
    IntegrationKey,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()
WAIT = 15.0


class _RolledBack(Exception):
    """Raised inside a transaction so it rolls back."""


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        other = await orgs.create_org(maya, "elsewhere-live", "Elsewhere")
        lead = Actor(maya.id, ActorVia.SESSION)
        heard: list[Message] = []
        elsewhere: list[Message] = []
        layer = get_channel_layer()
        layer.channel(live_channel(acme.id)).subscribe(heard.append)
        layer.channel(live_channel(other.id)).subscribe(elsewhere.append)

        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            now = utc_now()
            await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="live-1",
                payload=EventPayload(
                    summary="live hint", source="probe", severity=Severity.CRITICAL
                ),
                timestamp=now,
                at=now,
                db=db,
            )
            incident = (
                await Incident.objects.using(db)
                .filter(title="live hint")
                .order_by("-id")
                .first()
            )
            assert incident is not None
            await await_until(
                lambda: any(
                    m.data.get("incident_id") == incident.id
                    and m.data.get("kind") == "triggered"
                    for m in heard
                ),
                WAIT,
                desc="the triggered hint",
            )
            before = len(heard)
            try:
                async with db.transaction():
                    await incidents.acknowledge(incident.id, by=lead, db=db)
                    raise _RolledBack
            except _RolledBack:
                pass
            rolled_back = len(heard) == before
            await incidents.acknowledge(
                incident.id, by=lead, at=now + timedelta(seconds=5), db=db
            )

        def acknowledged() -> bool:
            return any(
                m.data.get("incident_id") == incident.id
                and m.data.get("kind") == "acknowledged"
                for m in heard
            )

        await await_until(acknowledged, WAIT, desc="the acknowledged hint")
        check(
            "a move publishes its hint on the organization's channel once it "
            "commits (triggered, then acknowledged, with its seq)",
            acknowledged() and all(isinstance(m.data.get("seq"), int) for m in heard),
            repr([m.data for m in heard]),
        )
        check(
            "a move inside a transaction that rolls back publishes nothing",
            rolled_back,
            repr([m.data for m in heard]),
        )
        check(
            "another organization's channel hears none of it",
            elsewhere == [],
            repr([m.data for m in elsewhere]),
        )
        await stream_endings(acme.id)


async def stream_endings(org_id: int) -> None:
    """An open stream's follow (``dashboard.LiveFollow``): a hint on the live
    channel is its next step; a re-check that names a reason ends it with that
    reason; a bridge that closes under it ends it with reason ``channel`` —
    an event that tells the browser to come back after
    ``CHANNEL_RETRY_MS`` — never a silent close. The ``ended`` event of a
    membership names the organization."""

    async def still_allowed() -> str | None:
        return None

    async def signed_out() -> str | None:
        return "session"

    channel = get_channel_layer().channel(live_channel(org_id))
    async with ChannelBridge(max_queue=4, overflow=Overflow.DROP_NEWEST) as bridge:
        bridge.subscribe(channel)
        follow = LiveFollow(bridge, 3600.0, still_allowed)
        await channel.publish({"incident_id": 1, "kind": "probe", "seq": 1})
        hint = await asyncio.wait_for(follow.next(), WAIT)
        bridge.close()
        closed = await asyncio.wait_for(follow.next(), WAIT)
    check(
        "a stream follows the hints on its live channel, and ends with reason "
        "channel when the channel closes under it",
        isinstance(hint, Message)
        and hint.data == {"incident_id": 1, "kind": "probe", "seq": 1}
        and closed == CHANNEL,
        f"{hint!r} {closed!r}",
    )
    channel_end = ended_event(CHANNEL, "")
    check(
        "the channel ending is an ended event naming the reason, with the "
        "retry the browser reconnects after",
        channel_end
        == {
            "event": "ended",
            "data": '{"reason":"channel"}',
            "retry": CHANNEL_RETRY_MS,
        },
        repr(channel_end),
    )
    membership_end = ended_event("membership", "Acme")
    check(
        "a membership ending names the organization and carries no retry (the "
        "page does not come back)",
        membership_end
        == {"event": "ended", "data": '{"reason":"membership","org":"Acme"}'},
        repr(membership_end),
    )
    async with ChannelBridge(max_queue=4, overflow=Overflow.DROP_NEWEST) as bridge:
        bridge.subscribe(channel)
        rechecked = await asyncio.wait_for(
            LiveFollow(bridge, 0.05, signed_out).next(), WAIT
        )
    check(
        "a re-check that names a reason ends the stream with it",
        rechecked == "session",
        repr(rechecked),
    )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
