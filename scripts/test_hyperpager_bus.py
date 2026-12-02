#!/usr/bin/env python3
# hyper-test: db_isolated
"""The transition bus (plan row C1).

A recording sink takes every transition — after COMMIT only
(``db.defer_effect``), so what it holds is what committed. Through the real
intake and verbs, on the seeded service (which pages a policy):

* a trigger publishes, in order, the alert's ``triggered`` (its sequence is
  the event that moved it), the incident's ``triggered`` (seq 1) and the
  escalation's ``paged`` (step 1); a repeated trigger of the same open alert
  is no alert transition;
* acknowledging publishes the incident's ``acknowledged`` (seq 2) and the
  escalation's ``stopped``; resolving, ``resolved`` (seq 3);
* every id is a pure function of (subject, id, sequence) and unique, every
  envelope is schema 1 with the organization, service, subject and actor;
* every transition is a change record a hub accepts (row C3);
* an event's origin chain is on every transition it makes; at the hop bound
  it is recorded, folded and suppressed and publishes nothing; a malformed
  ``Hyper-Origin`` is refused (row C18);
* a sink with ``deliver_many`` gets an intake.s transitions in one call,
  in publish order, and none one at a time (row G4);
* a sink that raises fails the intake — nothing is stored and nothing is
  published: a sink writes in the transition's transaction.

Peak RSS: 440 MB measured.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.changefeed import InvalidChangeRecord, check_record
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
)
from services.hyperpager import bus, feed
from services.hyperpager.app import app
from services.hyperpager.bus import SCHEMA_VERSION, Sink, Subject, Transition
from services.hyperpager.events import (
    HOPS_MAX,
    INGEST_SCOPE,
    EventPayload,
    EventRefused,
    parse_origin,
    record_event,
)
from services.hyperpager.incidents import acknowledge, resolve
from services.hyperpager.models import (
    Alert,
    EventAction,
    IntegrationKey,
    PagerEvent,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

SEEN: list[Transition] = []


async def _record(transition: Transition, db: Database) -> None:
    await db.defer_effect(lambda: SEEN.append(transition))


BATCHES: list[tuple[str, ...]] = []
SINGLES: list[str] = []


async def _record_one(transition: Transition, db: Database) -> None:
    SINGLES.append(transition.event_id)


async def _record_many(transitions: tuple[Transition, ...], db: Database) -> None:
    BATCHES.append(tuple(t.event_id for t in transitions))


class Refuse(RuntimeError):
    pass


async def _refuse(transition: Transition, db: Database) -> None:
    raise Refuse("this sink refuses")


async def run_tests() -> None:
    bus.register_sink(Sink("test.recorder", _record))
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        by = Actor(maya.id, ActorVia.SESSION)
        at = utc_now() + timedelta(days=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None and service.escalation_policy_id is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            payload = EventPayload(
                summary="bus", source="probe", severity=Severity.CRITICAL
            )
            first = await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="bus-1",
                payload=payload,
                at=at,
                db=db,
            )
            alert = await Alert.objects.using(db).filter(dedup_key="bus-1").first()
            assert alert is not None and alert.incident_id is not None
            check(
                "a trigger: the alert's triggered, the incident's triggered, the escalation's paged",
                [(t.subject, t.kind) for t in SEEN]
                == [
                    (Subject.ALERT, "triggered"),
                    (Subject.INCIDENT, "triggered"),
                    (Subject.ESCALATION, "paged"),
                ]
                and SEEN[0].seq == first.id
                and SEEN[0].subject_id == alert.id
                and SEEN[1].seq == 1
                and SEEN[2].seq == 1,
                repr([(t.subject.value, t.kind, t.seq) for t in SEEN]),
            )
            before = len(SEEN)
            await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="bus-1",
                payload=payload,
                at=at + timedelta(seconds=5),
                db=db,
            )
            check(
                "a repeated trigger of an open alert is no transition",
                len(SEEN) == before,
            )
            await acknowledge(
                alert.incident_id, by=by, at=at + timedelta(minutes=1), db=db
            )
            await resolve(alert.incident_id, by=by, at=at + timedelta(minutes=2), db=db)
            tail = [(t.subject, t.kind, t.seq) for t in SEEN[before:]]
            check(
                "acknowledge: incident acknowledged (seq 2) and the escalation stopped; resolve: resolved (seq 3)",
                (Subject.INCIDENT, "acknowledged", 2) in tail
                and any(s is Subject.ESCALATION and k == "stopped" for s, k, _ in tail)
                and (Subject.INCIDENT, "resolved", 3) in tail,
                repr(tail),
            )
            ids = [t.event_id for t in SEEN]
            envelope = SEEN[1].to_json()
            check(
                "ids are (subject, id, sequence), unique; the envelope is schema 1 with its scope",
                len(set(ids)) == len(ids)
                and SEEN[1].event_id == f"pager.incident.{alert.incident_id}.1"
                and envelope["schema"] == SCHEMA_VERSION
                and envelope["type"] == "pager.incident.triggered"
                and envelope["org_id"] == acme.id
                and envelope["service_id"] == service.id
                and envelope["subject"]
                == {"kind": "incident", "id": alert.incident_id},
                repr(envelope),
            )

            refusals: list[str] = []
            for t in SEEN:
                try:
                    check_record(
                        feed.subject_of(t), t.kind, feed.metadata_of(t), t.event_id
                    )
                except InvalidChangeRecord as exc:
                    refusals.append(str(exc))
            check(
                "every transition is a change record a hub accepts (subject, kind, key, metadata)",
                refusals == []
                and feed.subject_of(SEEN[1])
                == f"pager/{acme.id}/incident/{alert.incident_id}",
                repr(refusals),
            )

            bus.register_sink(Sink("test.refuser", _refuse))
            counted = len(SEEN)
            refused: Refuse | None = None
            try:
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key="bus-2",
                    payload=payload,
                    at=at,
                    db=db,
                )
            except Refuse as exc:
                refused = exc
            finally:
                bus.unregister_sink("test.refuser")
            stored = (
                await PagerEvent.objects.using(db).filter(dedup_key="bus-2").exists()
            )
            check(
                "a sink that raises fails the intake: nothing stored, nothing published",
                refused is not None and not stored and len(SEEN) == counted,
                repr((refused, stored, len(SEEN) - counted)),
            )

            # Row G4: a sink with deliver_many gets an intake's transitions in
            # ONE call (one write for many), in publish order.
            bus.register_sink(
                Sink("test.batcher", _record_one, deliver_many=_record_many)
            )
            before_batch = len(SEEN)
            try:
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key="bus-batch",
                    payload=payload,
                    at=at,
                    db=db,
                )
            finally:
                bus.unregister_sink("test.batcher")
            published = [t.event_id for t in SEEN[before_batch:]]
            check(
                "a batching sink: one call with the intake's transitions, in "
                "publish order, and none one at a time",
                [tuple(published)] == BATCHES and not SINGLES and len(published) == 3,
                repr((BATCHES, SINGLES, published)),
            )

            # Row C18: an event's origin chain rides on what it does, and at
            # the hop bound the event moves nothing anyone hears about.
            before = len(SEEN)
            chained = await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="bus-loop-1",
                payload=payload,
                origin=("ext.automation.1",),
                at=at,
                db=db,
            )
            made = SEEN[before:]
            check(
                "an event's origin chain is on every transition it makes, and in the envelope",
                chained.origin == ["ext.automation.1"]
                and len(made) == 3
                and all(t.origin == ("ext.automation.1",) for t in made)
                and made[1].to_json()["origin"] == ["ext.automation.1"],
                repr([(t.kind, t.origin) for t in made]),
            )
            chain = tuple(f"pager.incident.{n}.1" for n in range(HOPS_MAX))
            before = len(SEEN)
            looped = await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key="bus-loop-2",
                payload=payload,
                origin=chain,
                at=at,
                db=db,
            )
            loop_alert = (
                await Alert.objects.using(db).filter(dedup_key="bus-loop-2").first()
            )
            check(
                "at the hop bound: recorded, folded, suppressed, looped, nothing published",
                looped.looped
                and looped.suppressed
                and looped.origin == list(chain)
                and loop_alert is not None
                and loop_alert.incident_id is None
                and len(SEEN) == before,
                repr((looped.looped, looped.suppressed, len(SEEN) - before)),
            )
            refusals = 0
            for header in (
                "a,,b",
                "bad id!",
                ",".join(f"x.{n}" for n in range(17)),
                "x" * 129,
            ):
                try:
                    parse_origin(header)
                except EventRefused:
                    refusals += 1
            check(
                "a malformed or overlong Hyper-Origin is refused by name; none is no chain",
                refusals == 4
                and parse_origin("") == ()
                and parse_origin(" a.1 , b:2 ") == ("a.1", "b:2"),
                str(refusals),
            )
    bus.unregister_sink("test.recorder")


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
