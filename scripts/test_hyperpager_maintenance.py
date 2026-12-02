#!/usr/bin/env python3
# hyper-test: db_isolated
"""Maintenance windows (plan row C11), through the real intake and the
platform's deadline ledger, every instant named (D21):

* inside a window (critical passes): an error event is recorded and folded,
  its alert open, no incident, the event naming the window; a critical one
  opens an incident — and an organization rule on ``service.in_maintenance``
  makes that incident's urgency low;
* an alert the window held that resolved inside it opens nothing at the end;
* the end re-evaluates: the alert still open is triggered again through the
  intake and gets its incident; the window is released; an event after the
  window pages as ever;
* ended early, a window releases at its new end, and its old end deadline
  does nothing; extended, it holds events past its first end;
* the intake's own check under the window's lock (row C24): a released
  window holds nothing, an open one holds; each held alert was released by
  a deadline of its own (row C23);
* refused by name: an end before the start, past 30 days, in the past, a
  severity that is not one, a service the organization lacks.

Peak RSS: 455 MB measured (the application; a few rows).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.deadlines import Deadline, run_due
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager import maintenance_windows
from services.hyperpager.app import app
from services.hyperpager.events import (
    INGEST_SCOPE,
    EventPayload,
    _window_holds,
    record_event,
)
from services.hyperpager.maintenance_windows import (
    MaintenanceNotFound,
    MaintenanceRefused,
)
from services.hyperpager.models import (
    Alert,
    AlertState,
    EventAction,
    Incident,
    IntegrationKey,
    PagerService,
    RuleScope,
    Severity,
    Urgency,
)
from services.hyperpager.rules.store import ScopeKey, publish, save_draft

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

RULES = """
on incident:
  quiet_during_work: when service.in_maintenance == true then set urgency low
"""


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        hour = timedelta(hours=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            org = ScopeKey(RuleScope.ORGANIZATION, 0)
            lead = Actor(maya.id, ActorVia.SESSION)
            await save_draft(org, RULES, by=lead, db=db)
            await publish(org, by=lead, base_version=0, db=db)

            async def send(
                dedup: str, when, severity=Severity.ERROR, action=EventAction.TRIGGER
            ):
                return await record_event(
                    key,
                    action,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=dedup, source="probe", severity=severity
                    )
                    if action is EventAction.TRIGGER
                    else None,
                    timestamp=when,
                    at=when,
                    db=db,
                )

            async def alert(dedup: str) -> Alert:
                found = (
                    await Alert.objects.using(db)
                    .filter(dedup_key=dedup)
                    .order_by("-id")
                    .first()
                )
                assert found is not None
                return found

            window = await maintenance_windows.create(
                service.id,
                starts_at=t0,
                ends_at=t0 + hour,
                reason="database upgrade",
                pass_severities=["critical"],
                by=maya.id,
                at=t0 - minute,
                db=db,
            )
            held = await send("mw-held", t0 + 10 * minute)
            passed = await send("mw-pass", t0 + 11 * minute, Severity.CRITICAL)
            await send("mw-gone", t0 + 12 * minute)
            await send("mw-gone", t0 + 20 * minute, action=EventAction.RESOLVE)
            held_alert, passed_alert = await alert("mw-held"), await alert("mw-pass")
            assert passed_alert.incident_id is not None
            passed_incident = (
                await Incident.objects.using(db)
                .filter(id=passed_alert.incident_id)
                .first()
            )
            check(
                "inside the window: an error recorded, its alert open, no incident, "
                "the event naming the window; a critical passes and pages",
                held.suppressed
                and held.maintenance_window_id == window.id
                and held_alert.state is AlertState.TRIGGERED
                and held_alert.incident_id is None
                and not passed.suppressed
                and passed_alert.incident_id is not None,
                repr(
                    (
                        held.suppressed,
                        held.maintenance_window_id,
                        held_alert.incident_id,
                    )
                ),
            )
            check(
                "a rule on service.in_maintenance: the passing incident's urgency is low",
                passed_incident is not None and passed_incident.urgency is Urgency.LOW,
                repr(None if passed_incident is None else passed_incident.urgency),
            )
            await run_due(at=t0 + 30 * minute, db=db)
            still = await alert("mw-held")
            await run_due(at=t0 + hour + timedelta(seconds=1), db=db)
            released = await alert("mw-held")
            gone = await alert("mw-gone")
            after_window = await maintenance_windows.get(window.id, db)
            late = await send("mw-late", t0 + 2 * hour)
            late_alert = await alert("mw-late")
            check(
                "the end re-evaluates: the open alert gets its incident, the resolved "
                "one none; released; an event after the window pages",
                still.incident_id is None
                and released.incident_id is not None
                and gone.state is AlertState.RESOLVED
                and gone.incident_id is None
                and after_window.released_at is not None
                and not late.suppressed
                and late_alert.incident_id is not None,
                repr((still.incident_id, released.incident_id, gone.incident_id)),
            )

            early = await maintenance_windows.create(
                service.id,
                starts_at=t0 + 3 * hour,
                ends_at=t0 + 5 * hour,
                at=t0 + 2 * hour,
                db=db,
            )
            await send("mw-early", t0 + 3 * hour + 10 * minute)
            ended = await maintenance_windows.end(
                early.id, at=t0 + 3 * hour + 20 * minute, db=db
            )
            await run_due(at=t0 + 3 * hour + 21 * minute, db=db)
            early_alert = await alert("mw-early")
            first_incident = early_alert.incident_id
            await run_due(at=t0 + 5 * hour + minute, db=db)
            again = await alert("mw-early")
            extended = await maintenance_windows.create(
                service.id,
                starts_at=t0 + 6 * hour,
                ends_at=t0 + 7 * hour,
                at=t0 + 5 * hour,
                db=db,
            )
            await maintenance_windows.extend(
                extended.id, ends_at=t0 + 8 * hour, at=t0 + 6 * hour, db=db
            )
            past_first_end = await send("mw-extended", t0 + 7 * hour + 30 * minute)
            check(
                "ended early: released at the new end, the old deadline does nothing; "
                "extended: holds events past its first end",
                ended.ends_at == t0 + 3 * hour + 20 * minute
                and first_incident is not None
                and again.incident_id == first_incident
                and past_first_end.suppressed
                and past_first_end.maintenance_window_id == extended.id,
                repr((ended.ends_at, first_incident, again.incident_id)),
            )

            async with db.transaction():
                released_holds = await _window_holds(
                    early.id, t0 + 3 * hour + 10 * minute, db
                )
            async with db.transaction():
                open_holds = await _window_holds(
                    extended.id, t0 + 7 * hour + 31 * minute, db
                )
            releases = (
                await Deadline.objects.using(db)
                .filter(kind=maintenance_windows.RELEASE_KIND)
                .count()
            )
            check(
                "the intake's own check, under the window's lock: a released window "
                "holds nothing (an event decided from an older view pages), an open "
                "one holds; each held alert was released by a deadline of its own",
                not released_holds and open_holds and releases >= 2,
                repr((released_holds, open_holds, releases)),
            )

            refused: list[str] = []
            for attempt in (
                maintenance_windows.create(
                    service.id, starts_at=t0 + hour, ends_at=t0, at=t0, db=db
                ),
                maintenance_windows.create(
                    service.id,
                    starts_at=t0,
                    ends_at=t0 + timedelta(days=31),
                    at=t0,
                    db=db,
                ),
                maintenance_windows.create(
                    service.id, starts_at=t0 - hour, ends_at=t0 - minute, at=t0, db=db
                ),
                maintenance_windows.create(
                    service.id,
                    ends_at=t0 + hour,
                    pass_severities=["urgent"],
                    at=t0,
                    db=db,
                ),
                maintenance_windows.create(999999, ends_at=t0 + hour, at=t0, db=db),
            ):
                try:
                    await attempt
                except (MaintenanceRefused, MaintenanceNotFound) as exc:
                    refused.append(type(exc).__name__)
            check(
                "refused by name: span, length, past, severity, unknown service",
                refused == ["MaintenanceRefused"] * 4 + ["MaintenanceNotFound"],
                repr(refused),
            )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
