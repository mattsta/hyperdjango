#!/usr/bin/env python3
# hyper-test: db_isolated
"""Raw events are deleted only once nothing refolds them (row B2r, I13, I14).

``PagerEvent.settles_at`` is the instant after which no fold reads an event
again — its lifetime's end, or its own instant when it belongs to none, plus
``SOURCE_SKEW_MAX`` (every later event orders at or after now less that
bound) — None while its alert is open; ``Meta.retention`` deletes it
``EVENT_RETENTION`` after that. Through the intake
(``services.hyperpager.events.record_event``, ``at=`` the receive instant,
D21) and the platform's sweep (``hyperdjango.retention.expire``):

* old events of closed lifetimes and old events of no alert go; an open
  alert's events stay however old, and so do recent ones;
* every event's ``settles_at`` is what its lifetime says;
* the property: for streams received long ago, a sweep, then events arriving
  now (in any order, some refolding an old open lifetime), the stored alerts
  equal the fold over EVERY event — the deleted ones included — so a refold
  after a sweep equals the fold before it.

Peak RSS: 396 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.orgs import Organization, org_context
from hyperdjango.retention import expire
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
    run_property,
)
from services.hyperpager.alert_fold import SOURCE_SKEW_MAX, FoldEvent, fold
from services.hyperpager.app import app
from services.hyperpager.events import (
    INGEST_SCOPE,
    EventPayload,
    _fold_event,
    record_event,
)
from services.hyperpager.models import (
    Alert,
    AlertState,
    EventAction,
    IntegrationKey,
    PagerEvent,
    PagerService,
    Severity,
)
from services.hyperpager.models.events import EVENT_RETENTION

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_EXAMPLES = 20
_MAX_OLD = 6
_MAX_NEW = 4
T, A, R = EventAction.TRIGGER, EventAction.ACKNOWLEDGE, EventAction.RESOLVE
LONG_AGO = EVENT_RETENTION + timedelta(days=5)


class Ctx:
    def __init__(self, db: Database, org_id: int, key_id: int) -> None:
        self.db = db
        self.org_id = org_id
        self.key_id = key_id
        self.serial = 0

    def fresh(self) -> str:
        self.serial += 1
        return f"r{self.serial}"

    async def send(self, action: EventAction, dedup: str, at, stated=None, summary="s"):
        """One event received at ``at`` whose source says ``stated``."""
        when = at if stated is None else stated
        with org_context(self.org_id):
            return await record_event(
                self.key_id,
                action,
                dedup_key=dedup,
                payload=EventPayload(
                    summary=summary,
                    source="src",
                    severity=Severity.ERROR,
                    timestamp=when,
                )
                if action is T
                else None,
                timestamp=when,
                at=at,
                db=self.db,
            )

    async def events(self, dedup: str) -> list[PagerEvent]:
        with org_context(self.org_id):
            return await PagerEvent.objects.using(self.db).filter(dedup_key=dedup).all()

    async def alerts(self, dedup: str) -> list[Alert]:
        with org_context(self.org_id):
            return (
                await Alert.objects.using(self.db)
                .filter(dedup_key=dedup)
                .order_by("valid_from")
                .all()
            )

    async def sweep(self) -> int:
        return await expire(PagerEvent, now=utc_now(), db=self.db)


def _state(life) -> AlertState:
    if life.end is not None:
        return AlertState.RESOLVED
    if life.acknowledged_at is not None:
        return AlertState.ACKNOWLEDGED
    return AlertState.TRIGGERED


def _folded(events: list[FoldEvent]):
    return [
        (life.start, life.end, _state(life), life.acknowledged_at, life.summary)
        for life in fold(events)
    ]


def _stored(alerts: list[Alert]):
    return [
        (a.valid_from, a.valid_until, a.state, a.acknowledged_at, a.summary)
        for a in alerts
    ]


async def test_what_goes(c: Ctx) -> None:
    print("\n── What a sweep deletes, and what it keeps ──")
    old = utc_now() - LONG_AGO
    closed, still_open, orphan, recent = (c.fresh() for _ in range(4))
    await c.send(T, closed, old)
    await c.send(R, closed, old + timedelta(minutes=1))
    await c.send(T, still_open, old)
    await c.send(A, still_open, old + timedelta(minutes=1))
    await c.send(R, orphan, old)
    now = utc_now()
    await c.send(T, recent, now)
    await c.send(R, recent, now + timedelta(seconds=1))
    settled = {e.id: e.settles_at for e in await c.events(closed)}
    check(
        "a closed lifetime's events settle at its end plus the skew bound",
        set(settled.values()) == {old + timedelta(minutes=1) + SOURCE_SKEW_MAX},
        repr(settled),
    )
    check(
        "an open alert's events have not settled",
        all(e.settles_at is None for e in await c.events(still_open)),
    )
    check(
        "an event of no alert settles at its own instant plus the bound",
        [e.settles_at for e in await c.events(orphan)] == [old + SOURCE_SKEW_MAX],
    )
    gone = await c.sweep()
    check(
        "the sweep deletes the old closed lifetime's events and the old orphan",
        gone >= 3 and await c.events(closed) == [] and await c.events(orphan) == [],
        f"{gone}",
    )
    check(
        "…and keeps the open alert's old events and the recent ones",
        len(await c.events(still_open)) == 2 and len(await c.events(recent)) == 2,
    )
    check(
        "…the closed alert itself stays, its history counted",
        [a.event_count for a in await c.alerts(closed)] == [2],
    )


def prop_refold_after_sweep(c: Ctx, loop: asyncio.AbstractEventLoop):
    @settings(max_examples=_EXAMPLES, deadline=None)
    @given(
        old=st.lists(
            st.tuples(st.sampled_from((T, T, A, R)), st.integers(0, 120)),
            min_size=1,
            max_size=_MAX_OLD,
        ),
        new=st.lists(
            st.tuples(
                st.sampled_from((T, A, R)),
                st.integers(0, 30),
                st.integers(-60, 60),
                st.sampled_from(("disk", "cpu")),
            ),
            min_size=1,
            max_size=_MAX_NEW,
        ),
    )
    def prop(old, new) -> None:
        async def run():
            dedup = c.fresh()
            base = utc_now() - LONG_AGO
            for action, minutes in old:
                await c.send(action, dedup, base + timedelta(minutes=minutes))
            before = [_fold_event(e) for e in await c.events(dedup)]
            await c.sweep()
            kept = await c.events(dedup)
            now = utc_now()
            for action, received, stated, summary in new:
                at = now + timedelta(seconds=received)
                await c.send(action, dedup, at, at + timedelta(seconds=stated), summary)
            after = await c.events(dedup)
            known = {e.id for e in before}
            every = before + [_fold_event(e) for e in after if e.id not in known]
            return kept, _folded(every), _stored(await c.alerts(dedup))

        kept, folded, stored = loop.run_until_complete(run())
        assert stored == folded, (old, new, stored, folded)
        cutoff = utc_now() - EVENT_RETENTION
        assert all(e.settles_at is None or e.settles_at >= cutoff for e in kept)

    return prop


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        with org_context(acme.id):
            service = await PagerService.objects.order_by("id").first()
            assert service is not None
            minted = await IntegrationKey.mint(
                by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
            )
        c = Ctx(db, acme.id, minted.instance.id)
        await test_what_goes(c)
        await asyncio.to_thread(_property_on_its_own_loop, c)


def _property_on_its_own_loop(c: Ctx) -> None:
    """Hypothesis drives synchronously; the property runs its writes on a
    loop of this thread's own."""
    loop = asyncio.new_event_loop()
    try:
        run_property(prop_refold_after_sweep(c, loop))
    finally:
        loop.close()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
