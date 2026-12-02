#!/usr/bin/env python3
# hyper-test: db_isolated
"""People correcting grouping (plan row C20): merge, move, split — and the
corrections as the labels a history becomes a corpus by. Every instant
named (D21):

* merge: three incidents of one alert each, two merged into the first —
  it holds the three alerts, the two are resolved with cause ``merged``
  (a transition each, their escalation stopped), two corrections of kind
  ``merge`` name where each alert came from;
* refused by name: into itself and an empty merge (400), incidents of two
  services (400), a resolved incident (409), one the organization lacks
  (404);
* move: an alert into another open incident (``move``) leaves its incident
  open while it holds another; the last one moved out resolves it
  (``merged``); a move to where it is is a 400;
* split: an open alert out into an incident of its own (``split``) that is
  triggered and escalating; splitting a resolved alert is a 409;
* an incident a move leaves holding only resolved alerts resolves by its own
  rule (row C27);
* the history: every alert as the line of its opening event, its truth
  the incident it is in NOW and ``corrected`` for the moved ones; the
  lines read back as a corpus replay to exactly the preview's numbers; the
  preview counts the corrected alerts.

Peak RSS: 457 MB measured (the application; a few rows).
"""

import asyncio
from datetime import datetime, timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager import catalog, grouping_eval
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.grouping import GroupingConfig
from services.hyperpager.incidents import (
    IncidentNotFound,
    IncidentRefused,
    RegroupRefused,
    merge,
    move_alert,
    resolve,
)
from services.hyperpager.models import (
    Alert,
    CorrectionKind,
    EscalationRun,
    EventAction,
    Grouping,
    GroupingCorrection,
    Incident,
    IncidentState,
    IncidentTransition,
    IntegrationKey,
    PagerService,
    RunState,
    Severity,
    TransitionCause,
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
        lead = Actor(maya.id, ActorVia.SESSION)
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None and service.escalation_policy_id is not None
            await catalog.set_grouping(
                service.id,
                mode=Grouping.PER_ALERT,
                window_seconds=0,
                fields=[],
                similarity_percent=60,
                db=db,
            )
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            other = await catalog.create_service("regroup-other", db=db)
            other_key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=other.id, db=db
                )
            ).instance.id
            clock = [t0]

            async def send(dedup: str, *, on: int = key, action=EventAction.TRIGGER):
                clock[0] += minute
                await record_event(
                    on,
                    action,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=f"{dedup} trouble",
                        source="probe",
                        severity=Severity.ERROR,
                    )
                    if action is EventAction.TRIGGER
                    else None,
                    timestamp=clock[0],
                    at=clock[0],
                    db=db,
                )

            async def alert(dedup: str) -> Alert:
                found = await Alert.objects.using(db).filter(dedup_key=dedup).first()
                assert found is not None
                return found

            async def incident(incident_id: int) -> Incident:
                found = await Incident.objects.using(db).filter(id=incident_id).first()
                assert found is not None
                return found

            def step() -> datetime:
                clock[0] += minute
                return clock[0]

            for dedup in ("m1", "m2", "m3"):
                await send(dedup)
            a, b, c = [(await alert(d)).incident_id for d in ("m1", "m2", "m3")]
            assert a and b and c and len({a, b, c}) == 3
            merged = await merge(a, [b, c], by=lead, at=step(), db=db)
            causes = [
                t.cause
                for t in await IncidentTransition.objects.using(db)
                .filter(incident_id__in=[b, c], to_state=IncidentState.RESOLVED)
                .all()
            ]
            runs = {
                r.incident_id: r.state
                for r in await EscalationRun.objects.using(db)
                .filter(incident_id__in=[b, c])
                .all()
            }
            labels = (
                await GroupingCorrection.objects.using(db)
                .filter(to_incident_id=a)
                .order_by("alert_id")
                .all()
            )
            check(
                "merge: the target holds the three alerts; the two resolved, cause "
                "merged, escalation stopped; a merge correction per moved alert",
                merged.alert_count == 3
                and [(await alert(d)).incident_id for d in ("m1", "m2", "m3")]
                == [a] * 3
                and (await incident(b)).state is IncidentState.RESOLVED
                and (await incident(c)).alert_count == 0
                and causes == [TransitionCause.MERGED] * 2
                and runs == {b: RunState.RESOLVED, c: RunState.RESOLVED}
                and [(lab.kind, lab.from_incident_id) for lab in labels]
                == [(CorrectionKind.MERGE, b), (CorrectionKind.MERGE, c)],
                repr((merged.alert_count, causes, runs)),
            )

            await send("x1", on=other_key)
            foreign = (await alert("x1")).incident_id
            assert foreign is not None
            refused: list[str] = []
            for attempt in (
                merge(a, [a], by=lead, db=db),
                merge(a, [], by=lead, db=db),
                merge(a, [foreign], by=lead, db=db),
                merge(a, [b], by=lead, db=db),
                merge(a, [999999], by=lead, db=db),
            ):
                try:
                    await attempt
                except (RegroupRefused, IncidentRefused, IncidentNotFound) as exc:
                    refused.append(type(exc).__name__)
            check(
                "merge refused by name: itself, nothing, two services, a resolved "
                "one, a missing one",
                refused
                == [
                    "RegroupRefused",
                    "RegroupRefused",
                    "RegroupRefused",
                    "IncidentRefused",
                    "IncidentNotFound",
                ],
                repr(refused),
            )

            await send("d1")
            d = (await alert("d1")).incident_id
            assert d is not None
            await move_alert((await alert("m3")).id, d, by=lead, at=step(), db=db)
            await move_alert((await alert("d1")).id, a, by=lead, at=step(), db=db)
            still = await incident(d)
            await move_alert((await alert("m3")).id, a, by=lead, at=step(), db=db)
            emptied = await incident(d)
            same = ""
            try:
                await move_alert((await alert("m3")).id, a, by=lead, db=db)
            except RegroupRefused as exc:
                same = str(exc)
            check(
                "move: the incident holding another alert stays open; the last one "
                "moved out resolves it (merged); a move to where it is is a 400",
                still.state is IncidentState.TRIGGERED
                and still.alert_count == 1
                and emptied.state is IncidentState.RESOLVED
                and emptied.alert_count == 0
                and "already" in same,
                repr((still.state, emptied.state, same)),
            )

            split = await move_alert(
                (await alert("m2")).id, None, by=lead, at=step(), db=db
            )
            run = (
                await EscalationRun.objects.using(db)
                .filter(incident_id=split.id)
                .first()
            )
            await send("m1", action=EventAction.RESOLVE)
            resolved_split = ""
            try:
                await move_alert((await alert("m1")).id, None, by=lead, db=db)
            except IncidentRefused as exc:
                resolved_split = str(exc)
            kinds = [
                lab.kind
                for lab in await GroupingCorrection.objects.using(db)
                .filter(service_id=service.id)
                .order_by("id")
                .all()
            ]
            check(
                "split: an open alert into an incident of its own, triggered and "
                "escalating; a resolved alert is refused",
                split.id not in (a, b, c, d)
                and split.state is IncidentState.TRIGGERED
                and split.alert_count == 1
                and run is not None
                and run.state is RunState.RUNNING
                and "resolved" in resolved_split
                and kinds[-1] is CorrectionKind.SPLIT,
                repr((split.state, None if run is None else run.state, kinds)),
            )

            found = await grouping_eval.history(
                service.id, at=t0 + timedelta(days=1), db=db
            )
            assert found is not None
            by_key = {line["dedup_key"]: line for line in found.lines}
            text = [fast_json_dumps(line).decode("utf-8") for line in found.lines]
            corpus = grouping_eval.load_corpus(text)
            candidate = GroupingConfig(Grouping.WINDOW, 3600)
            preview = await grouping_eval.preview(
                service.id, candidate, at=t0 + timedelta(days=1), db=db
            )
            assert preview is not None
            truth = [x.truth for x in corpus]
            check(
                "history: each alert as its opening event's line, its truth the "
                "incident it is in now, the moved ones corrected; read back it "
                "replays to the preview's numbers, which count the corrected",
                by_key["m3"]["incident"] == str(a)
                and by_key["m3"]["corrected"] is True
                and by_key["m2"]["incident"] == str(split.id)
                and by_key["m1"]["corrected"] is False
                and grouping_eval.score(grouping_eval.replay(corpus, candidate), truth)
                == preview.candidate
                and preview.corrected_alerts == 3
                and preview.alerts == len(found.lines),
                repr(
                    (
                        {k: (v["incident"], v["corrected"]) for k, v in by_key.items()},
                        preview,
                    )
                ),
            )
            await resolve(split.id, by=lead, db=db)

            # An incident left holding only resolved alerts resolves by its own
            # rule (row C27): e1 + e2 merged into E, e1 resolved (E stays, e2
            # open), e2 moved away — E resolves, every remaining alert resolved.
            await send("e1")
            await send("e2")
            e = (await alert("e1")).incident_id
            e2_incident = (await alert("e2")).incident_id
            assert e is not None and e2_incident is not None
            await merge(e, [e2_incident], by=lead, at=step(), db=db)
            await send("e1", action=EventAction.RESOLVE)
            held = await incident(e)
            await move_alert((await alert("e2")).id, a, by=lead, at=step(), db=db)
            left = await incident(e)
            moves = [
                t.cause
                for t in await IncidentTransition.objects.using(db)
                .filter(incident_id=e, to_state=IncidentState.RESOLVED)
                .all()
            ]
            check(
                "an incident left holding only resolved alerts resolves by its own "
                "rule (all alerts resolved), not only when it is empty",
                held.state is IncidentState.TRIGGERED
                and left.state is IncidentState.RESOLVED
                and moves == [TransitionCause.ALERTS_RESOLVED],
                repr((held.state, left.state, moves)),
            )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
