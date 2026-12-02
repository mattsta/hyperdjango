#!/usr/bin/env python3
# hyper-test: db_isolated
"""Alert lifetimes are the fold of their events, in the database (row B2).

Through the event intake (``services.hyperpager.events.record_event``) and the
tables ``hyper setup`` creates:

* a trigger opens an alert, an acknowledge marks it, a resolve closes it, and
  the next trigger opens a new lifetime of the same key beside it;
* a resolve that arrives before its trigger (by the source's own clock — an
  event's ``timestamp``) still closes it — one resolved alert holding both;
* I14 through the writer: for streams of events with source timestamps,
  ingesting them in two different arrival orders leaves the same stored
  lifetimes — bounds, state, acknowledgement, summary, how many events and
  which events each holds (a trigger identical to another at the same
  instant is counted on whichever of the two arrived first, so the events
  are compared as what the stream states, each stored row with its counted
  repeats) — and both equal the pure fold over the stored events (so the
  in-order fast path and the refold agree);
* I4 under concurrency: triggers of one key sent at once from eight threads
  (eight connections) leave exactly one open alert holding all eight;
* every event points at the lifetime it belongs to.

Peak RSS: 535 MB measured (the service app imported, set up and seeded).
"""

import asyncio
import threading
from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
    run_property,
)
from hyperdjango.threadstart import platform_thread
from services.hyperpager.alert_fold import fold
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

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_EXAMPLES = 30
_MAX_EVENTS = 8
_THREADS = 8
T, A, R = EventAction.TRIGGER, EventAction.ACKNOWLEDGE, EventAction.RESOLVE


def _payload(summary: str, at) -> EventPayload:
    return EventPayload(
        summary=summary, source="src", severity=Severity.ERROR, timestamp=at
    )


class Ctx:
    def __init__(self, db: Database, acme_id: int, key_id: int) -> None:
        self.db = db
        self.acme_id = acme_id
        self.key_id = key_id
        self.serial = 0

    def fresh_key(self) -> str:
        self.serial += 1
        return f"k{self.serial}"

    async def send(self, action: EventAction, dedup: str, at, summary: str = "s"):
        """One event whose source says it happened at ``at``."""
        with org_context(self.acme_id):
            return await record_event(
                self.key_id,
                action,
                dedup_key=dedup,
                payload=_payload(summary, at) if action is T else None,
                timestamp=at,
                db=self.db,
            )

    async def stored(self, dedup: str) -> list[Alert]:
        with org_context(self.acme_id):
            return (
                await Alert.objects.using(self.db)
                .filter(dedup_key=dedup)
                .order_by("valid_from")
                .all()
            )

    async def events(self, dedup: str) -> list[PagerEvent]:
        with org_context(self.acme_id):
            return await PagerEvent.objects.using(self.db).filter(dedup_key=dedup).all()


async def test_lifecycle(c: Ctx) -> None:
    print("\n── Trigger, acknowledge, resolve, and a new lifetime ──")
    dedup = c.fresh_key()
    now = utc_now()
    await c.send(T, dedup, now)
    first = await c.stored(dedup)
    check(
        "a trigger opens one alert",
        len(first) == 1
        and first[0].state is AlertState.TRIGGERED
        and first[0].valid_until is None,
        repr(first),
    )
    await c.send(A, dedup, now + timedelta(seconds=1))
    await c.send(R, dedup, now + timedelta(seconds=2))
    closed = await c.stored(dedup)
    check(
        "…an acknowledge marks it, a resolve closes it",
        len(closed) == 1
        and closed[0].state is AlertState.RESOLVED
        and closed[0].acknowledged_at is not None
        and closed[0].valid_until is not None,
        repr(closed),
    )
    await c.send(T, dedup, now + timedelta(seconds=3))
    both = await c.stored(dedup)
    check(
        "the next trigger opens a new lifetime beside it",
        len(both) == 2
        and both[0].valid_until is not None
        and both[0].valid_until <= both[1].valid_from
        and both[1].state is AlertState.TRIGGERED,
        repr(both),
    )


async def test_overtaken(c: Ctx) -> None:
    print("\n── A resolve that overtook its trigger ──")
    dedup = c.fresh_key()
    now = utc_now()
    await c.send(R, dedup, now + timedelta(seconds=2))
    await c.send(T, dedup, now + timedelta(seconds=1))
    alerts = await c.stored(dedup)
    events = await c.events(dedup)
    check(
        "one resolved alert holding both events",
        len(alerts) == 1
        and alerts[0].state is AlertState.RESOLVED
        and {e.alert_id for e in events} == {alerts[0].id},
        repr(alerts),
    )


def _shape(
    alerts: list[Alert],
    events: list[PagerEvent],
    index: dict[int, tuple[EventAction, int, str]],
):
    """A key's stored state with each event replaced by what the stream
    states for it — once for the row and once per repeat counted on it
    (identical same-instant triggers are interchangeable)."""
    by_alert: dict[int, list[tuple[str, int, str]]] = {}
    for event in events:
        if event.alert_id is not None:
            action, offset, summary = index[event.id]
            by_alert.setdefault(event.alert_id, []).extend(
                [(action.value, offset, summary)] * (1 + event.repeats)
            )
    return [
        (
            a.valid_from,
            a.valid_until,
            a.state,
            a.acknowledged_at,
            a.summary,
            a.event_count,
            tuple(sorted(by_alert.get(a.id, []))),
        )
        for a in alerts
    ]


def prop_arrival_order(c: Ctx, loop: asyncio.AbstractEventLoop):
    @settings(max_examples=_EXAMPLES, deadline=None)
    @given(
        stream=st.lists(
            st.tuples(
                st.sampled_from((T, T, A, R)),
                st.integers(-60, 60),
                st.sampled_from(("disk", "cpu")),
            ),
            min_size=1,
            max_size=_MAX_EVENTS,
        ),
        data=st.data(),
    )
    def prop(stream, data) -> None:
        order = data.draw(st.permutations(list(range(len(stream)))))
        base = utc_now()

        async def ingest(
            dedup: str, positions
        ) -> dict[int, tuple[EventAction, int, str]]:
            index: dict[int, tuple[EventAction, int, str]] = {}
            for position in positions:
                action, offset, summary = stream[position]
                row = await c.send(
                    action, dedup, base + timedelta(seconds=offset), summary
                )
                if row.id is not None:  # None: counted on its twin
                    index[row.id] = stream[position]
            return index

        async def run():
            first, second = c.fresh_key(), c.fresh_key()
            index_a = await ingest(first, range(len(stream)))
            index_b = await ingest(second, order)
            alerts_a, events_a = await c.stored(first), await c.events(first)
            alerts_b, events_b = await c.stored(second), await c.events(second)
            return (
                _shape(alerts_a, events_a, index_a),
                _shape(alerts_b, events_b, index_b),
                [life.start for life in fold(_fold_event(e) for e in events_a)],
                [a.valid_from for a in alerts_a],
            )

        shape_a, shape_b, folded, stored = loop.run_until_complete(run())
        assert shape_a == shape_b, (stream, order, shape_a, shape_b)
        assert folded == stored, (folded, stored)

    return prop


async def test_concurrent_triggers(c: Ctx) -> None:
    print("\n── Concurrent triggers of one key: one alert (I4) ──")
    dedup = c.fresh_key()
    start = threading.Barrier(_THREADS)
    failures: list[BaseException] = []
    at = utc_now()

    async def one() -> None:
        start.wait()
        await c.send(T, dedup, at)

    def run_one() -> None:
        try:
            asyncio.run(one())
        except BaseException as exc:  # noqa: BLE001 — recorded, checked below
            failures.append(exc)

    threads = [
        platform_thread(run_one, name=f"hyperpager-trigger-{n}")
        for n in range(_THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        await asyncio.to_thread(thread.join)
    alerts = await c.stored(dedup)
    events = await c.events(dedup)
    check("no writer failed", failures == [], repr(failures))
    check(
        f"{_THREADS} triggers at once: exactly one open alert holding all of them",
        len(alerts) == 1
        and alerts[0].valid_until is None
        and alerts[0].event_count == _THREADS
        and {e.alert_id for e in events} == {alerts[0].id},
        repr(alerts),
    )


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
        await test_lifecycle(c)
        await test_overtaken(c)
        await test_concurrent_triggers(c)
        loop = asyncio.get_running_loop()
        await asyncio.to_thread(_property_on_its_own_loop, c, loop)


def _property_on_its_own_loop(c: Ctx, _loop) -> None:
    """Hypothesis drives synchronously; the property runs its writes on a
    loop of this thread's own (its own connection, never nested in the
    test's)."""
    loop = asyncio.new_event_loop()
    try:
        run_property(prop_arrival_order(c, loop))
    finally:
        loop.close()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
