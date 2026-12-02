#!/usr/bin/env python3
# hyper-test: db_isolated
"""HyperPager's doctor: no incident silently stuck (``pager.stuck_escalations``,
claim I5, audit row B19).

The finding ``stuck_escalations_reading`` makes, over a real database:

* the seeded service, and a live incident whose escalation has its next step
  pending: PASS;
* that run with its step deadline gone (it will never page again): FAIL,
  naming the run;
* a pager deadline that spent its attempts (FAILED): FAIL, naming it and its
  error.

The instants lie a day ahead of the real clock, so the application's own
sweeper never fires them.

Peak RSS: 430 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.deadlines import cancel
from hyperdjango.doctor import CheckStatus
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager.app import app
from services.hyperpager.checks import stuck_escalations_reading
from services.hyperpager.escalation_runs import RUN_SUBJECT, STEP_KIND
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.models import (
    EscalationRun,
    EventAction,
    IntegrationKey,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        clean = await stuck_escalations_reading(db)
        check("a seeded service: PASS", clean.status is CheckStatus.PASS, clean.message)

        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None and service.escalation_policy_id is not None
            minted = await IntegrationKey.mint(
                by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
            )
            at = utc_now() + timedelta(days=1)
            await record_event(
                minted.instance.id,
                EventAction.TRIGGER,
                dedup_key="doctor",
                payload=EventPayload(
                    summary="doctor",
                    source="probe",
                    severity=Severity.ERROR,
                    timestamp=at,
                ),
                timestamp=at,
                at=at,
                db=db,
            )
            run = await EscalationRun.objects.using(db).order_by("-id").first()
        assert run is not None
        live = await stuck_escalations_reading(db)
        check(
            "a live incident with its next step pending: PASS",
            live.status is CheckStatus.PASS,
            live.message,
        )

        await cancel(STEP_KIND, EntityRef(RUN_SUBJECT, run.id), db=db)
        stalled = await stuck_escalations_reading(db)
        check(
            "the run with no step queued: FAIL, naming it",
            stalled.status is CheckStatus.FAIL and str(run.id) in stalled.message,
            stalled.message,
        )

        await db.execute(
            "UPDATE hyper_deadlines SET state = 'dead_lettered', last_error = $2 "
            "WHERE kind = $1 AND subject_id = $3",
            STEP_KIND,
            "RuntimeError: the policy table is gone",
            run.id,
        )
        failed = await stuck_escalations_reading(db)
        check(
            "a dead-lettered pager deadline: FAIL, naming its kind and error",
            failed.status is CheckStatus.FAIL
            and "dead-lettered" in failed.message
            and "policy table is gone" in failed.message,
            failed.message,
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
