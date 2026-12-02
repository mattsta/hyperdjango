#!/usr/bin/env python3
# hyper-test: db_isolated
"""Alert grouping through the real intake (plan row C12), every instant
named (D21):

* content on ``event.component`` (10-minute window): a second alert of the
  component joins the first's incident, another component's opens its own,
  one 14 minutes after the first joins (the window rolled from the second),
  one 16 minutes after the last opens a new one; the incident keeps its key;
* the same stream on a ``window`` service: the 14-minute alert opens a new
  incident (the window is fixed from the opening);
* ``similar`` at 60 %: ``disk 91% full on db-1`` then ``disk 93% …`` are
  one incident, ``replication lag …`` on db-1 another;
* a rule decides it: on a per-alert service, an organization rule ``when
  event.class == "Batch" then set grouping window, set grouping_window
  30m`` puts two Batch alerts 20 minutes apart in one incident (the events
  record it), two others stay apart;
* WHAT IS MEASURED IS WHAT RUNS: 60 alerts of the synthetic corpus sent to
  three services (content, similar, window) — the preview replaying each
  service's own setting over what it stored agrees with its incidents
  exactly (B-cubed precision = recall = 1), and a per-alert candidate is
  60 incidents, no reduction;
* ``set_grouping`` refuses a setting by name and answers None for a service
  the organization lacks.

Peak RSS: 456 MB measured (the application; a few hundred rows).
"""

import asyncio
from datetime import timedelta
from fractions import Fraction

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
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
from services.hyperpager.grouping import GroupingConfig, GroupingRefused
from services.hyperpager.models import (
    Alert,
    EventAction,
    Grouping,
    Incident,
    IntegrationKey,
    PagerEvent,
    RuleScope,
    Severity,
)
from services.hyperpager.rules.store import ScopeKey, publish, save_draft

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

RULES = """
on event:
  batch: when event.class == "Batch" then set grouping window, set grouping_window 30m
"""
PARITY_ALERTS = 60


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        with org_context(acme.id):

            async def service(name: str, mode: Grouping, window: int, **kw) -> int:
                created = await catalog.create_service(name, db=db)
                await catalog.set_grouping(
                    created.id,
                    mode=mode,
                    window_seconds=window,
                    fields=kw.get("fields", []),
                    similarity_percent=kw.get("percent", 60),
                    db=db,
                )
                return (
                    await IntegrationKey.mint(
                        by=maya.id, scopes=INGEST_SCOPE, service_id=created.id, db=db
                    )
                ).instance.id

            async def send(key: int, dedup: str, when, summary: str, **kw) -> None:
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=summary,
                        source=kw.get("source", "probe"),
                        severity=Severity(kw.get("severity", "error")),
                        component=kw.get("component", ""),
                        event_class=kw.get("event_class", ""),
                        custom_details=kw.get("details"),
                    ),
                    timestamp=when,
                    at=when,
                    db=db,
                )

            async def incident_of(dedup: str) -> int:
                found = await Alert.objects.using(db).filter(dedup_key=dedup).first()
                assert found is not None and found.incident_id is not None, dedup
                return found.incident_id

            content = await service(
                "grp-content", Grouping.CONTENT, 600, fields=["event.component"]
            )
            window = await service("grp-window", Grouping.WINDOW, 600)
            for key, prefix in ((content, "c"), (window, "w")):
                for dedup, offset, component in (
                    ("1", 0, "db-1"),
                    ("2", 5, "db-1"),
                    ("3", 6, "api-1"),
                    ("4", 14, "db-1"),
                    ("5", 30, "db-1"),
                ):
                    await send(
                        key,
                        f"{prefix}{dedup}",
                        t0 + offset * minute,
                        f"{component} trouble",
                        component=component,
                    )
            c = [await incident_of(f"c{i}") for i in range(1, 6)]
            w = [await incident_of(f"w{i}") for i in range(1, 6)]
            rolled = await Incident.objects.using(db).filter(id=c[0]).first()
            assert rolled is not None
            check(
                "content: the component's alerts join, another's opens its own, "
                "the window rolls from the last grouped alert, then ends",
                c[0] == c[1] == c[3]
                and c[2] != c[0]
                and c[4] not in (c[0], c[2])
                and rolled.alert_count == 3
                and len(rolled.grouping_key) == 64
                and rolled.grouped_at == t0 + 14 * minute,
                repr((c, rolled.grouped_at)),
            )
            check(
                "window: the same stream's 14-minute alert opens a new incident "
                "(fixed from the opening)",
                w[0] == w[1] == w[2] and w[3] != w[0],
                repr(w),
            )

            similar = await service("grp-similar", Grouping.SIMILAR, 600, percent=60)
            await send(similar, "s1", t0, "disk 91% full on db-1")
            await send(similar, "s2", t0 + minute, "disk 93% full on db-1")
            await send(similar, "s3", t0 + 2 * minute, "replication lag 4s on db-1")
            s = [await incident_of(f"s{i}") for i in range(1, 4)]
            check(
                "similar: the same message with other numbers joins; another "
                "message on the host does not",
                s[0] == s[1] and s[2] != s[0],
                repr(s),
            )

            org = ScopeKey(RuleScope.ORGANIZATION, 0)
            lead = Actor(maya.id, ActorVia.SESSION)
            await save_draft(org, RULES, by=lead, db=db)
            await publish(org, by=lead, base_version=0, db=db)
            ruled = await service("grp-ruled", Grouping.PER_ALERT, 0)
            await send(ruled, "b1", t0, "nightly batch late", event_class="Batch")
            await send(ruled, "b2", t0 + 20 * minute, "batch slow", event_class="Batch")
            await send(ruled, "o1", t0, "other one")
            await send(ruled, "o2", t0 + minute, "other two")
            opener = await PagerEvent.objects.using(db).filter(dedup_key="b2").first()
            assert opener is not None
            check(
                "a rule decides grouping: two Batch alerts 20 minutes apart are one "
                "incident on a per-alert service, recorded on the event; others apart",
                await incident_of("b1") == await incident_of("b2")
                and await incident_of("o1") != await incident_of("o2")
                and opener.grouping is Grouping.WINDOW
                and opener.grouping_window_seconds == 1800,
                repr((opener.grouping, opener.grouping_window_seconds)),
            )

            corpus = grouping_eval.synthetic_corpus(7)[:PARITY_ALERTS]
            start = corpus[0].at
            settings = (
                ("par-content", Grouping.CONTENT, {"fields": ["event.component"]}),
                ("par-similar", Grouping.SIMILAR, {"percent": 40}),
                ("par-window", Grouping.WINDOW, {}),
            )
            agreements: list[tuple[str, grouping_eval.Score]] = []
            per_alert = None
            for name, mode, kw in settings:
                key = await service(name, mode, 1800, **kw)
                for n, alert in enumerate(corpus):
                    facts = alert.facts
                    await send(
                        key,
                        f"{name}-{n}",
                        t0 + 2 * timedelta(hours=1) + (alert.at - start),
                        str(facts["event.summary"]),
                        source=str(facts["event.source"]),
                        component=str(facts["event.component"]),
                        event_class=str(facts["event.class"]),
                        severity=str(facts["event.severity"]),
                        details={"cluster": str(facts["labels.cluster"])},
                    )
                found = await IntegrationKey.objects.using(db).filter(id=key).first()
                assert found is not None
                svc = found.service_id
                own = await grouping_eval.preview(
                    svc,
                    GroupingConfig(
                        mode, 1800, tuple(kw.get("fields", [])), kw.get("percent", 60)
                    ),
                    at=t0 + timedelta(days=2),
                    db=db,
                )
                assert own is not None
                agreements.append((name, own.current))
                if per_alert is None:
                    per_alert = await grouping_eval.preview(
                        svc,
                        GroupingConfig(Grouping.PER_ALERT, 0),
                        at=t0 + timedelta(days=2),
                        db=db,
                    )
            assert per_alert is not None
            check(
                "what is measured is what runs: each service's setting replayed "
                "over what it stored agrees with its incidents exactly",
                all(
                    s.alerts == PARITY_ALERTS
                    and s.precision == Fraction(1)
                    and s.recall == Fraction(1)
                    for _, s in agreements
                )
                and per_alert.candidate.incidents == PARITY_ALERTS
                and per_alert.candidate.reduction == 0,
                repr([(n, grouping_eval.score_json(s)) for n, s in agreements]),
            )

            refused = ""
            try:
                await catalog.set_grouping(
                    1,
                    mode=Grouping.CONTENT,
                    window_seconds=600,
                    fields=[],
                    similarity_percent=60,
                    db=db,
                )
            except GroupingRefused as exc:
                refused = str(exc)
            missing = await catalog.set_grouping(
                999999,
                mode=Grouping.WINDOW,
                window_seconds=600,
                fields=[],
                similarity_percent=60,
                db=db,
            )
            check(
                "set_grouping: a setting that is not one refused by name; a "
                "service the organization lacks is None",
                "content grouping compares" in refused and missing is None,
                refused,
            )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
