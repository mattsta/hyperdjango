#!/usr/bin/env python3
# hyper-test: db_isolated
"""An alert storm is counted, not dropped, and its history stays bounded
(plan row B14, I13, I14).

Through the intake (``record_event``), with ``alert_history_max`` 400, a storm
of identical triggers on one key — each instant sent three times, an instant
every two seconds for half an hour — is replayed:

* every event answered is accounted for: the open alert's ``event_count`` is
  exactly the number sent;
* a repeat at the SAME instant as a stored identical trigger is counted on
  that row (``repeats``) and the alert (``coalesced_count``), not stored —
  each stored storm row carries its two repeats;
* every other repeat (an instant later) is stored, and compaction bounds the
  history: the stored rows never pass ``ALERT_HISTORY_MAX`` at any intake;
* the alert is the fold over EVERY event sent, the counted and compacted ones
  included, and ``event_count - coalesced_count`` is what it stores;
* a trigger stating something new is stored and becomes the alert's; its
  same-instant repeat is counted, a repeat of it an instant later and an
  identical one out of order are stored;
* a late resolve within the skew bound, before the new content's repeats,
  splits the alert: the second lifetime holds the new content's triggers
  with their counted repeats, and both lifetimes are the fold over every
  event sent — the case counting repeats at "now" got wrong;
* the storm resolves: every event sent is counted on its lifetime;
* a same-instant repeat is stored anyway when storing it moves an incident:
  counted while the alert's incident is open, stored once a person resolved
  it — and it opens the alert a new incident, as any trigger would;
* an out-of-order event in a long-open lifetime of distinct triggers costs
  the events around its own instant, not the lifetime's history: the refold
  folds a handful of events (it used to fold every one of the lifetime's),
  and the stored alerts still equal the fold over every stored event — for a
  late trigger, and for a late resolve that splits the lifetime in two.

Peak RSS: 534 MB measured (the service app imported, set up and seeded).
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import timedelta

# Before the service is imported: its configuration reads the environment.
# env-boundary: this file's own small history bound, read by the service as
# a replica reads it.
os.environ["HYPERPAGER_ALERT_HISTORY_MAX"] = "400"

from hyperdjango.audit import Actor, ActorVia  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.orgs import Organization, org_context  # noqa: E402
from hyperdjango.services_registry import app_path, seed_path  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager import events as events_module  # noqa: E402
from services.hyperpager.alert_fold import FoldEvent, fold  # noqa: E402
from services.hyperpager.app import app  # noqa: E402
from services.hyperpager.events import (  # noqa: E402
    ALERT_HISTORY_MAX,
    INGEST_SCOPE,
    EventPayload,
    _fold_event,
    record_event,
)
from services.hyperpager.incidents import resolve  # noqa: E402
from services.hyperpager.models import (  # noqa: E402
    Alert,
    AlertState,
    EventAction,
    Incident,
    IncidentState,
    IntegrationKey,
    PagerEvent,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

INSTANTS = 900
"""Storm instants, one every ``STEP``: half an hour, three times the ten
minutes an event stays unsettled — so most of the storm settles and is
compacted while it runs."""
STEP = timedelta(seconds=2)
SENDS = 3
"""Each instant sent this many times: one stored, the rest its repeats."""
SKEW = timedelta(minutes=4)
"""A late event states an instant this far before it is received: inside
the five-minute skew bound, so it is believed."""
LONG = 300
"""Distinct triggers of the long-open lifetime (each a new metric value)."""
COUNTED_ID_BASE = 10**12
"""Ids for the fold of the whole stream given to events the intake counted
instead of storing: past every stored id, as a repeat arrives after its
twin."""


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        with org_context(acme.id):
            service = PagerService(name="Stormy")
            await service.save(db=db)
            minted = await IntegrationKey.mint(
                by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
            )
        key = minted.instance.id
        t0 = utc_now() + timedelta(days=1)
        sent: list[FoldEvent] = []

        async def send(
            action, received, stated=None, summary: str = "disk full"
        ) -> PagerEvent:
            at = received if stated is None else stated
            with org_context(acme.id):
                row = await record_event(
                    key,
                    action,
                    dedup_key="storm",
                    payload=EventPayload(
                        summary=summary,
                        source="probe",
                        severity=Severity.CRITICAL,
                        timestamp=at,
                    )
                    if action is EventAction.TRIGGER
                    else None,
                    timestamp=at,
                    at=received,
                    db=db,
                )
            folded = _fold_event(row)
            # A counted repeat has no row: in the whole stream it is an event
            # of its own, with an id past every stored one.
            sent.append(
                folded
                if row.id is not None
                else FoldEvent(
                    COUNTED_ID_BASE + len(sent),
                    folded.action,
                    folded.at,
                    folded.summary,
                    folded.source,
                    folded.severity,
                    folded.detail,
                )
            )
            return row

        async def stored() -> list[PagerEvent]:
            with org_context(acme.id):
                return (
                    await PagerEvent.objects.using(db).filter(dedup_key="storm").all()
                )

        async def alerts() -> list[Alert]:
            with org_context(acme.id):
                return (
                    await Alert.objects.using(db)
                    .filter(dedup_key="storm")
                    .order_by("valid_from")
                    .all()
                )

        async def agrees() -> bool:
            """The stored alerts are the fold over every event sent, and each
            stores exactly what it does not count as coalesced."""
            rows, lives = await alerts(), fold(sent)
            events = await stored()
            return len(rows) == len(lives) and [
                (
                    a.opened_by_event_id,
                    a.valid_from,
                    a.valid_until,
                    a.state,
                    a.event_count,
                    a.summary,
                    a.last_event_at,
                    a.event_count - a.coalesced_count,
                )
                for a in rows
            ] == [
                (
                    life.opened_by,
                    life.start,
                    life.end,
                    events_module._state_of(life),
                    life.events,
                    life.summary,
                    life.last_event_at,
                    sum(1 for e in events if e.alert_id == a.id),
                )
                for life, a in zip(lives, rows, strict=True)
            ]

        print(
            f"\n── {INSTANTS} instants of identical triggers, each sent {SENDS} times ──"
        )
        most = 0
        for n in range(INSTANTS):
            for _ in range(SENDS):
                await send(EventAction.TRIGGER, t0 + n * STEP)
            with org_context(acme.id):
                most = max(
                    most,
                    await PagerEvent.objects.using(db)
                    .filter(dedup_key="storm")
                    .count(),
                )
        (alert,) = await alerts()
        rows = await stored()
        check(
            "every event answered is counted on the open alert",
            alert.event_count == INSTANTS * SENDS and alert.valid_until is None,
            f"{alert.event_count}",
        )
        check(
            f"the stored history never passed {ALERT_HISTORY_MAX} at any intake "
            f"(most {most}, now {len(rows)}): compaction carries the storm",
            most <= ALERT_HISTORY_MAX
            and len(rows) <= ALERT_HISTORY_MAX
            and alert.compacted_before is not None,
            f"{most} {len(rows)} {alert.compacted_before}",
        )
        check(
            "each same-instant repeat is counted on its stored twin, not stored: "
            f"every stored storm row carries {SENDS - 1} repeats, and the alert "
            "counts what it no longer stores",
            all(e.repeats == SENDS - 1 for e in rows)
            and alert.coalesced_count == INSTANTS * SENDS - len(rows),
            f"{sorted({e.repeats for e in rows})} {alert.coalesced_count}",
        )
        check(
            "…and the alert is the fold over every event sent",
            await agrees(),
            repr(alert),
        )

        print("\n── A new content, its repeats, a late resolve ──")
        last = t0 + (INSTANTS - 1) * STEP
        new = "disk full on /var"
        before = len(await stored())
        await send(EventAction.TRIGGER, last + STEP, summary=new)
        await send(EventAction.TRIGGER, last + STEP, summary=new)
        (changed,) = await alerts()
        after_same = len(await stored())
        check(
            "a trigger that states something new is stored and becomes the "
            "alert's; its same-instant repeat is counted",
            after_same == before + 1
            and changed.summary == new
            and changed.coalesced_count == alert.coalesced_count + 1,
            f"{before} {after_same} {changed.summary} {changed.coalesced_count}",
        )
        await send(EventAction.TRIGGER, last + 2 * STEP, summary=new)
        await send(EventAction.TRIGGER, last + 2 * STEP, summary=new)
        await send(
            EventAction.TRIGGER,
            last + 3 * STEP,
            stated=last + STEP + timedelta(milliseconds=500),
            summary=new,
        )
        (repeated,) = await alerts()
        after_later = len(await stored())
        check(
            "a repeat an instant later is stored (and its own same-instant "
            "repeat counted); an identical trigger out of order is stored",
            after_later == after_same + 2
            and repeated.coalesced_count == changed.coalesced_count + 1
            and await agrees(),
            f"{after_later} {repeated.coalesced_count}",
        )
        resolved_at = last + STEP - timedelta(milliseconds=500)
        await send(EventAction.RESOLVE, resolved_at + SKEW, stated=resolved_at)
        split = await alerts()
        check(
            "a late resolve before the new content splits the alert: the "
            "second lifetime holds its triggers with their counted repeats, "
            "and both lifetimes are the fold over every event sent",
            len(split) == 2
            and split[0].id == alert.id
            and split[0].valid_until == resolved_at
            and split[1].summary == new
            and split[1].event_count == 5
            and split[1].coalesced_count == 2
            and await agrees(),
            repr(split),
        )

        print("\n── The storm resolves ──")
        await send(EventAction.RESOLVE, resolved_at + SKEW + STEP)
        closed = await alerts()
        check(
            "the resolve closes it; every event sent is counted on its lifetime",
            [a.state for a in closed] == [AlertState.RESOLVED] * 2
            and sum(a.event_count for a in closed) == len(sent)
            and await agrees(),
            f"{[a.state for a in closed]} {[a.event_count for a in closed]}",
        )
        await test_repeat_that_moves_an_incident(
            db, acme.id, key, Actor(maya.id, ActorVia.SESSION)
        )
        await test_long_lifetime(db, acme.id, key)


async def test_repeat_that_moves_an_incident(db, org_id: int, key: int, person) -> None:
    print("\n── A same-instant repeat that would move an incident ──")
    base = utc_now() + timedelta(days=4)

    async def send(received) -> None:
        with org_context(org_id):
            await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="retry",
                payload=EventPayload(
                    summary="certificate expiring",
                    source="probe",
                    severity=Severity.WARNING,
                    timestamp=base,
                ),
                timestamp=base,
                at=received,
                db=db,
            )

    async def state() -> tuple[Alert, int, Incident]:
        with org_context(org_id):
            alert = await Alert.objects.using(db).filter(dedup_key="retry").first()
            assert alert is not None and alert.incident_id is not None
            stored = (
                await PagerEvent.objects.using(db).filter(dedup_key="retry").count()
            )
            incident = (
                await Incident.objects.using(db).filter(id=alert.incident_id).first()
            )
            assert incident is not None
        return alert, stored, incident

    await send(base)
    await send(base + timedelta(seconds=10))
    counted, stored_counted, first = await state()
    check(
        "a repeat at the same instant while the alert's incident is open is "
        "counted, not stored",
        stored_counted == 1
        and counted.event_count == 2
        and counted.coalesced_count == 1
        and first.state is IncidentState.TRIGGERED,
        f"{stored_counted} {counted.event_count} {counted.coalesced_count}",
    )
    with org_context(org_id):
        await resolve(first.id, by=person, at=base + timedelta(seconds=20), db=db)
    await send(base + timedelta(seconds=30))
    stored_alert, stored_after, second = await state()
    check(
        "once a person resolved its incident the same repeat is stored, and "
        "opens the alert a new incident",
        stored_after == 2
        and stored_alert.event_count == 3
        and stored_alert.coalesced_count == 1
        and second.id != first.id
        and second.state is not IncidentState.RESOLVED,
        f"{stored_after} {stored_alert.event_count} {second.id} {second.state}",
    )


@dataclass(slots=True)
class Folded:
    """How many events the intake turned into fold input while installed."""

    count: int = 0

    def fold_event(self, event: PagerEvent) -> FoldEvent:
        self.count += 1
        return _fold_event(event)


async def folded_during(run) -> int:
    """How many events ``run()`` folded: the intake's one conversion of an
    event for the fold is replaced by a counter for the call (module
    attribute — the intake calls it by name)."""
    folded = Folded()
    events_module._fold_event = folded.fold_event
    try:
        await run()
    finally:
        events_module._fold_event = _fold_event
    return folded.count


async def test_long_lifetime(db, org_id: int, key: int) -> None:
    print("\n── A long-open lifetime of distinct triggers, then events out of order ──")
    base = utc_now() + timedelta(days=2)
    step = timedelta(seconds=10)

    async def send(action, at, stated, value: int = 0):
        with org_context(org_id):
            await record_event(
                key,
                action,
                dedup_key="metric",
                payload=EventPayload(
                    summary="latency high",
                    source="probe",
                    severity=Severity.WARNING,
                    custom_details={"p99_ms": value},
                    timestamp=stated,
                )
                if action is EventAction.TRIGGER
                else None,
                timestamp=stated,
                at=at,
                db=db,
            )

    for n in range(LONG):
        await send(EventAction.TRIGGER, base + n * step, base + n * step, 100 + n)
    last = base + (LONG - 1) * step

    async def agrees() -> bool:
        with org_context(org_id):
            rows = await PagerEvent.objects.using(db).filter(dedup_key="metric").all()
            stored = (
                await Alert.objects.using(db)
                .filter(dedup_key="metric")
                .order_by("valid_from")
                .all()
            )
        lives = fold(_fold_event(e) for e in rows)
        return [
            (
                a.opened_by_event_id,
                a.valid_from,
                a.valid_until,
                a.state,
                a.event_count,
                a.summary,
                a.last_event_at,
            )
            for a in stored
        ] == [
            (
                life.opened_by,
                life.start,
                life.end,
                events_module._state_of(life),
                life.events,
                life.summary,
                life.last_event_at,
            )
            for life in lives
        ] and all(
            e.alert_id
            == next(a.id for a in stored if a.opened_by_event_id == life.opened_by)
            for life in lives
            for e in rows
            if e.id in life.event_ids
        )

    late = await folded_during(
        lambda: send(EventAction.TRIGGER, last + step, last - 3 * step, 9999)
    )
    check(
        f"a trigger three events out of order in a lifetime of {LONG} folds only "
        f"the events at and after its instant ({late}), and the alert is the "
        "fold over every stored event",
        late <= 12 and await agrees(),
        str(late),
    )
    split = await folded_during(
        lambda: send(EventAction.RESOLVE, last + 2 * step, last - 2 * step)
    )
    with org_context(org_id):
        lifetimes = await Alert.objects.using(db).filter(dedup_key="metric").count()
    check(
        f"a late resolve splits it — the triggers after it open a second "
        f"lifetime — folding only the events around it ({split}), and both "
        "stored lifetimes are the fold's",
        split <= 12 and lifetimes == 2 and await agrees(),
        f"{split} {lifetimes}",
    )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
