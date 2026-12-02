#!/usr/bin/env python3
# hyper-test: db_isolated
"""The operator's verbs (plan row C16, ``services.hyperpager.commands``),
run as ``hyper`` runs them (``hyperdjango.commands.run_command``):

* ``pager-oncall``: a service answers who its policy's first level pages
  (the HTTP surface's own answer); a schedule answers who is on call; both
  or neither named is refused;
* ``pager-page``: an incident opened by hand, triggered, as HyperPager's own
  source;
* ``pager-ack`` / ``pager-resolve`` as a member: the incident moves, its
  transition says ``cli`` and names the member; a name that is not an
  active member is refused and moves nothing;
* ``pager-schedule-check``: the coverage report, and its exit is the gaps'
  (a schedule with a gap fails, one without passes);
* ``pager-replay``: ``--preview`` prints an Alertmanager fixture's mapped
  events and records nothing; an Events v2 fixture is recorded at its
  start plus each body's ``after_seconds`` — trigger, then resolve: the
  alert is resolved; a source that is not one is refused.

Peak RSS: 460 MB measured (the application; a few rows).
"""

import asyncio
import contextlib
import io
import json
from datetime import timedelta
from pathlib import Path

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.commands import run_command
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager import commands  # noqa: F401 — registers the verbs
from services.hyperpager.app import app
from services.hyperpager.models import (
    Alert,
    AlertState,
    Incident,
    IncidentState,
    IncidentTransition,
    PagerEvent,
    PagerService,
    Schedule,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

FILES = Path(__file__).resolve().parent.parent / "logs" / "test_hyperpager_commands"


async def _run(name: str, *args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = await run_command(name, list(args))
    return code, out.getvalue(), err.getvalue()


async def run_tests() -> None:
    FILES.mkdir(parents=True, exist_ok=True)
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        with org_context(acme.id):
            service = await (
                PagerService.objects.using(db)
                .filter(escalation_policy_id__isnull=False)
                .order_by("id")
                .first()
            )
            schedule = await Schedule.objects.using(db).order_by("id").first()
        assert service is not None and schedule is not None
        sid, sched = str(service.id), str(schedule.id)

        code, out, _ = await _run("pager-oncall", "--org", "acme", "--service", sid)
        answer = json.loads(out) if code == 0 else {}
        code2, out2, _ = await _run(
            "pager-oncall", "--org", "acme", "--schedule", sched
        )
        on_schedule = json.loads(out2) if code2 == 0 else {}
        both, _, both_err = await _run(
            "pager-oncall", "--org", "acme", "--service", sid, "--schedule", sched
        )
        check(
            "oncall: a service's first-level people, a schedule's on call; both or "
            "neither named is refused",
            answer.get("service_id") == service.id
            and answer.get("level") == 1
            and isinstance(answer.get("paged"), list)
            and len(answer["paged"]) >= 1
            and on_schedule.get("schedule_id") == schedule.id
            and "on_call" in on_schedule
            and both == 1
            and "--service or --schedule" in both_err,
            repr((answer, on_schedule, both_err)),
        )

        code, out, err = await _run(
            "pager-page", "--org", "acme", "--service", sid, "--summary", "cli page"
        )
        paged = json.loads(out) if code == 0 else {}
        with org_context(acme.id):
            incident = (
                await Incident.objects.using(db)
                .filter(id=paged.get("incident_id") or 0)
                .first()
            )
            event = (
                await PagerEvent.objects.using(db)
                .filter(id=paged.get("event_id") or 0)
                .first()
            )
        check(
            "page: an incident opened by hand, triggered, HyperPager's own source",
            incident is not None
            and incident.state is IncidentState.TRIGGERED
            and event is not None
            and event.integration_key_id is None
            and event.source == "hyper pager-page",
            out + err,
        )
        assert incident is not None
        iid = str(incident.id)
        refused, _, refused_err = await _run(
            "pager-ack", "--org", "acme", "--incident", iid, "--user", "nobody-here"
        )
        acked, out, _ = await _run(
            "pager-ack", "--org", "acme", "--incident", iid, "--user", "maya"
        )
        resolved, out2, _ = await _run(
            "pager-resolve", "--org", "acme", "--incident", iid, "--user", "maya"
        )
        with org_context(acme.id):
            moves = [
                (t.to_state, t.actor_via, t.actor_id)
                for t in await IncidentTransition.objects.using(db)
                .filter(incident_id=incident.id)
                .order_by("seq")
                .all()
            ]
        check(
            "ack / resolve as a member: the incident moves, said as a command of "
            "the member; a name that is no member is refused and moves nothing",
            refused == 1
            and "not an active member" in refused_err
            and acked == 0
            and json.loads(out)["state"] == "acknowledged"
            and resolved == 0
            and json.loads(out2)["state"] == "resolved"
            and moves[1:]
            == [
                (IncidentState.ACKNOWLEDGED, "cli", maya.id),
                (IncidentState.RESOLVED, "cli", maya.id),
            ],
            repr((moves, refused_err)),
        )

        code, out, err = await _run(
            "pager-schedule-check", "--org", "acme", "--schedule", sched, "--days", "7"
        )
        report = json.loads(out) if out.strip() else {}
        check(
            "schedule-check: the coverage report, its exit the gaps'",
            "gaps" in report
            and "thin" in report
            and code == (1 if report["gaps"] else 0)
            and (not report["gaps"] or "gap(s)" in err),
            out[:500] + err,
        )

        start = utc_now() + timedelta(days=1)
        alertmanager = FILES / "am.json"
        alertmanager.write_text(
            json.dumps(
                {
                    "source": "alertmanager",
                    "events": [
                        {
                            "after_seconds": 0,
                            "body": {
                                "version": "4",
                                "groupKey": '{}:{alertname="X"}',
                                "status": "firing",
                                "receiver": "pager",
                                "groupLabels": {"alertname": "X"},
                                "commonLabels": {},
                                "commonAnnotations": {},
                                "externalURL": "http://am.example",
                                "alerts": [
                                    {
                                        "status": "firing",
                                        "labels": {
                                            "alertname": "X",
                                            "severity": "critical",
                                        },
                                        "annotations": {"summary": "X is failing"},
                                        "startsAt": "2026-01-01T00:00:00Z",
                                        "endsAt": "0001-01-01T00:00:00Z",
                                        "fingerprint": "abc123",
                                    }
                                ],
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with org_context(acme.id):
            before = await Alert.objects.using(db).count()
        code, out, err = await _run(
            "pager-replay",
            "--org",
            "acme",
            "--service",
            sid,
            "--file",
            str(alertmanager),
            "--preview",
        )
        previewed = json.loads(out) if code == 0 else []
        with org_context(acme.id):
            after_preview = await Alert.objects.using(db).count()
        v2 = FILES / "v2.json"
        v2.write_text(
            json.dumps(
                {
                    "source": "events_v2",
                    "events": [
                        {
                            "after_seconds": 0,
                            "body": {
                                "event_action": "trigger",
                                "dedup_key": "replayed-1",
                                "payload": {
                                    "summary": "replayed",
                                    "source": "fixture",
                                    "severity": "error",
                                },
                            },
                        },
                        {
                            "after_seconds": 60,
                            "body": {
                                "event_action": "resolve",
                                "dedup_key": "replayed-1",
                            },
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        replayed, out2, err2 = await _run(
            "pager-replay",
            "--org",
            "acme",
            "--service",
            sid,
            "--file",
            str(v2),
            "--start",
            format_datetime(start),
        )
        bad = FILES / "bad.json"
        bad.write_text(
            json.dumps({"source": "nonesuch", "events": []}), encoding="utf-8"
        )
        refused_source, _, refused_err = await _run(
            "pager-replay", "--org", "acme", "--service", sid, "--file", str(bad)
        )
        with org_context(acme.id):
            alert = await Alert.objects.using(db).filter(dedup_key="replayed-1").first()
            received = [
                e.received_at
                for e in await PagerEvent.objects.using(db)
                .filter(dedup_key="replayed-1")
                .order_by("id")
                .all()
            ]
        check(
            "replay: a preview prints the mapped events and records nothing; a "
            "fixture is recorded at its start plus each offset (trigger, then "
            "resolve); a source that is not one is refused",
            len(previewed) == 1
            and previewed[0]["action"] == "trigger"
            and before == after_preview
            and replayed == 0
            and json.loads(out2)["events"] == 2
            and alert is not None
            and alert.state is AlertState.RESOLVED
            and received == [start, start + timedelta(seconds=60)]
            and refused_source == 1
            and "alertmanager or one of" in refused_err,
            repr((previewed, out2[:300], err2, received)),
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
