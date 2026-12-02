#!/usr/bin/env python3
# hyper-test: db_isolated
"""Heartbeat monitors (plan row C10), through the real verbs and the
platform's deadline ledger, every instant named (D21) — nothing sleeps:

* a heartbeat (5 min, 1 min grace) is due 6 min after its creation; a sweep
  before then fires nothing;
* a ping moves it: due 6 min after the ping, the earlier deadline cancelled
  — a sweep past the first instant but before the second fires nothing;
* past it, the miss: the heartbeat is down and its alert
  ``heartbeat.<id>`` triggered (an event of the service itself, no key) —
  critical, named for the heartbeat — with an incident;
* the next ping recovers it: up, the alert resolved and the incident with
  it;
* a heartbeat that never pings is missed from its creation;
* paused, it misses nothing however long; unpaused, it is due from then;
* paused while down, a ping (paused or after unpausing — down again
  meanwhile) resolves its alert (row C25);
* a new interval while up is due from the change;
* refused by name: an interval out of range, a name the service has, a
  service the organization lacks; a ping of a name the service has not is
  404.

Peak RSS: 454 MB measured (the application; a few rows).
"""

import asyncio
from datetime import timedelta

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
from services.hyperpager import heartbeats
from services.hyperpager.app import app
from services.hyperpager.heartbeats import HeartbeatNotFound, HeartbeatRefused
from services.hyperpager.models import (
    Alert,
    AlertState,
    HeartbeatState,
    Incident,
    IncidentState,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()


async def _alert(db, dedup: str) -> Alert | None:
    return await Alert.objects.using(db).filter(dedup_key=dedup).order_by("-id").first()


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        assert acme is not None
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            nightly = await heartbeats.create(
                service.id,
                name="nightly-backup",
                interval_seconds=300,
                grace_seconds=60,
                at=t0,
                db=db,
            )
            dedup = heartbeats.dedup_key_of(nightly)
            await run_due(at=t0 + 6 * minute - timedelta(seconds=1), db=db)
            early = await heartbeats.get(nightly.id, db)
            check(
                "due 6 minutes after its creation; a sweep before then fires nothing",
                nightly.state is HeartbeatState.NEW
                and nightly.expected_by == t0 + 6 * minute
                and early.state is HeartbeatState.NEW
                and await _alert(db, dedup) is None,
                repr((nightly.expected_by, early.state)),
            )

            pinged = await heartbeats.ping(
                service.id, "nightly-backup", at=t0 + 2 * minute, db=db
            )
            await heartbeats.ping(
                service.id, "nightly-backup", at=t0 + 2 * minute, db=db
            )
            misses = [
                (d.state, d.due_at)
                for d in await Deadline.objects.using(db)
                .filter(kind=heartbeats.MISS_KIND, subject_id=nightly.id)
                .all()
            ]
            await run_due(at=t0 + 7 * minute, db=db)
            still = await heartbeats.get(nightly.id, db)
            check(
                "a ping moves it 6 minutes on — its one deadline moved in place, "
                "no cancelled row per ping",
                misses == [(DeadlineState.QUEUED, t0 + 8 * minute)]
                and pinged.state is HeartbeatState.UP
                and pinged.expected_by == t0 + 8 * minute
                and pinged.last_ping_at == t0 + 2 * minute
                and still.state is HeartbeatState.UP
                and await _alert(db, dedup) is None,
                repr((misses, pinged.expected_by, still.state)),
            )

            await run_due(at=t0 + 8 * minute + timedelta(seconds=1), db=db)
            down = await heartbeats.get(nightly.id, db)
            alert = await _alert(db, dedup)
            check(
                "past it: down, its alert triggered (critical, named for it), with an incident",
                down.state is HeartbeatState.DOWN
                and alert is not None
                and alert.state is AlertState.TRIGGERED
                and alert.severity is Severity.CRITICAL
                and "nightly-backup" in alert.summary
                and alert.incident_id is not None,
                repr((down.state, alert)),
            )
            assert alert is not None and alert.incident_id is not None

            await heartbeats.ping(
                service.id, "nightly-backup", at=t0 + 10 * minute, db=db
            )
            back = await heartbeats.get(nightly.id, db)
            closed = await _alert(db, dedup)
            incident = (
                await Incident.objects.using(db).filter(id=alert.incident_id).first()
            )
            check(
                "the next ping recovers it: up, the alert resolved, the incident with it",
                back.state is HeartbeatState.UP
                and closed is not None
                and closed.state is AlertState.RESOLVED
                and incident is not None
                and incident.state is IncidentState.RESOLVED,
                repr((back.state, closed, incident)),
            )

            silent = await heartbeats.create(
                service.id, name="never-started", interval_seconds=300, at=t0, db=db
            )
            paused = await heartbeats.create(
                service.id, name="paused-job", interval_seconds=300, at=t0, db=db
            )
            await heartbeats.update(paused.id, paused=True, at=t0 + minute, db=db)
            await run_due(at=t0 + 30 * minute, db=db)
            silent_now = await heartbeats.get(silent.id, db)
            paused_now = await heartbeats.get(paused.id, db)
            check(
                "never pinged: missed from its creation; paused: misses nothing",
                silent_now.state is HeartbeatState.DOWN
                and paused_now.state is HeartbeatState.PAUSED
                and paused_now.expected_by is None
                and await _alert(db, heartbeats.dedup_key_of(paused)) is None,
                repr((silent_now.state, paused_now.state)),
            )
            resumed = await heartbeats.update(
                paused.id, paused=False, at=t0 + 31 * minute, db=db
            )
            widened = await heartbeats.update(
                nightly.id, interval_seconds=900, at=t0 + 11 * minute, db=db
            )
            check(
                "unpaused: due from then; a new interval while up: due from the change",
                resumed.state is HeartbeatState.NEW
                and resumed.expected_by == t0 + 36 * minute
                and widened.expected_by == t0 + 11 * minute + timedelta(seconds=960),
                repr((resumed.state, resumed.expected_by, widened.expected_by)),
            )

            # Paused while down (row C25): a ping while paused recovers it; so
            # does a ping after unpausing, which is down again meanwhile.
            await heartbeats.update(silent.id, paused=True, at=t0 + 32 * minute, db=db)
            await heartbeats.ping(
                service.id, "never-started", at=t0 + 33 * minute, db=db
            )
            pinged_paused = await _alert(db, heartbeats.dedup_key_of(silent))
            again = await heartbeats.create(
                service.id,
                name="paused-down",
                interval_seconds=300,
                at=t0 + 40 * minute,
                db=db,
            )
            await run_due(at=t0 + 50 * minute, db=db)
            await heartbeats.update(again.id, paused=True, at=t0 + 51 * minute, db=db)
            unpaused = await heartbeats.update(
                again.id, paused=False, at=t0 + 52 * minute, db=db
            )
            await heartbeats.ping(service.id, "paused-down", at=t0 + 53 * minute, db=db)
            recovered = await _alert(db, heartbeats.dedup_key_of(again))
            check(
                "paused while down: a ping while paused resolves its alert; unpaused, "
                "it is down again, and the next ping resolves it",
                pinged_paused is not None
                and pinged_paused.state is AlertState.RESOLVED
                and unpaused.state is HeartbeatState.DOWN
                and recovered is not None
                and recovered.state is AlertState.RESOLVED,
                repr((pinged_paused, unpaused.state, recovered)),
            )

            refused: list[str] = []
            for attempt in (
                heartbeats.create(service.id, name="x", interval_seconds=30, db=db),
                heartbeats.create(
                    service.id, name="nightly-backup", interval_seconds=300, db=db
                ),
                heartbeats.create(999999, name="y", interval_seconds=300, db=db),
                heartbeats.ping(service.id, "no-such-job", db=db),
            ):
                try:
                    await attempt
                except (HeartbeatRefused, HeartbeatNotFound) as exc:
                    refused.append(type(exc).__name__)
            check(
                "refused by name: interval, duplicate name, unknown service, unknown ping",
                refused
                == [
                    "HeartbeatRefused",
                    "HeartbeatRefused",
                    "HeartbeatNotFound",
                    "HeartbeatNotFound",
                ],
                repr(refused),
            )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
