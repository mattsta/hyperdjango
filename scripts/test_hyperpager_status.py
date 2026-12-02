#!/usr/bin/env python3
# hyper-test: db_isolated
"""Status pages (plan row C19), through the real intake, every instant
named (D21):

* a new component's status is read again after its page commits (row C29);
* a page of two services starts both operational (a change each, at its
  making);
* a high-urgency incident makes its component a major outage, a
  low-urgency one degraded, at the instant of the move; resolving the first
  makes it operational again; a service no page shows costs no change;
* the public reading: each component's status and since when, the page's
  worst, the recent changes newest first — and nothing of any incident (its
  summary, its source, its id) in the answer or the feed;
* a maintenance window of an operational component answers ``maintenance``;
* two components swapping names keep their history;
* refused by name: a slug that is not one, a slug taken by another page, a
  service twice; a disabled page and an unknown slug are not found.

Peak RSS: 460 MB measured (the application; a few rows).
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
from services.hyperpager import catalog, maintenance_windows, status
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.incidents import acknowledge, reassign
from services.hyperpager.models import (
    Alert,
    ComponentStatus,
    EventAction,
    IntegrationKey,
    RuleScope,
    Severity,
    StatusChange,
)
from services.hyperpager.rules.store import ScopeKey, publish, save_draft
from services.hyperpager.status import (
    ComponentSpec,
    StatusFeed,
    StatusNotFound,
    StatusRefused,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

SECRET_SUMMARY = "customer 4242 card data in the error text"
RETRIGGER_RULES = """
on incident:
  again_high: when incident.triggers >= 2 then set urgency high
"""


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        with org_context(acme.id):

            async def service(name: str) -> tuple[int, int]:
                made = await catalog.create_service(name, db=db)
                key = (
                    await IntegrationKey.mint(
                        by=maya.id, scopes=INGEST_SCOPE, service_id=made.id, db=db
                    )
                ).instance.id
                return made.id, key

            api, api_key = await service("st-api")
            dbs, dbs_key = await service("st-db")
            other, other_key = await service("st-other")

            async def send(
                key: int,
                dedup: str,
                when,
                severity=Severity.CRITICAL,
                action=EventAction.TRIGGER,
            ):
                await record_event(
                    key,
                    action,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=SECRET_SUMMARY,
                        source="db-7.internal",
                        severity=severity,
                    )
                    if action is EventAction.TRIGGER
                    else None,
                    timestamp=when,
                    at=when,
                    db=db,
                )

            page = await status.create_page(
                "acme-status",
                title="Acme",
                components=[ComponentSpec(api, "API"), ComponentSpec(dbs, "Database")],
                at=t0,
                db=db,
            )
            refreshes = (
                await Deadline.objects.using(db)
                .filter(kind=status.REFRESH_KIND)
                .count()
            )
            await run_due(at=t0, db=db)
            first = await StatusChange.objects.using(db).order_by("id").all()
            check(
                "each new component's status is read again once its page commits "
                "(a refresh deadline each), recording nothing that did not change",
                refreshes == 2 and len(first) == 2,
                repr((refreshes, first)),
            )
            check(
                "a new page's components start operational, a change each at its making",
                [(c.status, c.at) for c in first]
                == [(ComponentStatus.OPERATIONAL, t0)] * 2,
                repr(first),
            )

            await send(api_key, "st-1", t0 + minute)
            await send(dbs_key, "st-2", t0 + 2 * minute, severity=Severity.WARNING)
            before_other = await StatusChange.objects.using(db).count()
            await send(other_key, "st-3", t0 + 3 * minute)
            after_other = await StatusChange.objects.using(db).count()
            await send(api_key, "st-1", t0 + 10 * minute, action=EventAction.RESOLVE)
            changes = [
                (c.status, c.at)
                for c in await StatusChange.objects.using(db).order_by("id").all()
            ][2:]
            check(
                "high urgency is a major outage, low urgency degraded, each at its "
                "move; resolved, operational; a service no page shows costs nothing",
                changes
                == [
                    (ComponentStatus.MAJOR_OUTAGE, t0 + minute),
                    (ComponentStatus.DEGRADED, t0 + 2 * minute),
                    (ComponentStatus.OPERATIONAL, t0 + 10 * minute),
                ]
                and before_other == after_other,
                repr(changes),
            )

        found = await status.public_page("acme-status", at=t0 + 11 * minute, db=db)
        answer = str(status.public_json(found))
        feed = StatusFeed(page=found, url="https://status.example/status/acme-status")
        feed_text = " ".join(
            feed.item_title(i) + feed.item_description(i) for i in feed.items()
        )
        check(
            "the public reading: statuses and since when, the worst, the changes "
            "newest first — and nothing of any incident",
            [(c.name, c.status, c.since) for c in found.components]
            == [
                ("API", ComponentStatus.OPERATIONAL, t0 + 10 * minute),
                ("Database", ComponentStatus.DEGRADED, t0 + 2 * minute),
            ]
            and found.status is ComponentStatus.DEGRADED
            and [h.status for h in found.history][:2]
            == [ComponentStatus.OPERATIONAL, ComponentStatus.DEGRADED]
            and feed.item_title(feed.items()[0]) == "API: Operational"
            and SECRET_SUMMARY not in answer + feed_text
            and "db-7" not in answer + feed_text
            and "incident" not in answer.lower(),
            answer[:600],
        )

        with org_context(acme.id):
            await maintenance_windows.create(
                api,
                starts_at=t0 + 20 * minute,
                ends_at=t0 + 80 * minute,
                at=t0 + 15 * minute,
                db=db,
            )
        held = await status.public_page("acme-status", at=t0 + 30 * minute, db=db)
        check(
            "an operational component inside a maintenance window answers maintenance",
            held.components[0].status is ComponentStatus.MAINTENANCE,
            repr(held.components),
        )

        with org_context(acme.id):
            await status.update_page(
                page.id,
                components=[ComponentSpec(api, "Database"), ComponentSpec(dbs, "API")],
                at=t0 + 40 * minute,
                db=db,
            )
            swapped = await status.components_of(page.id, db)
            kept = await StatusChange.objects.using(db).count()
        check(
            "two components swapping names keep their history",
            [(c.service_id, c.name) for c in swapped]
            == [(api, "Database"), (dbs, "API")]
            and kept == 5,
            repr([(c.service_id, c.name) for c in swapped]),
        )

        # A re-trigger publishes the urgency its rules re-decided (row C26):
        # low at open, high once triggered again — the status sink reads high.
        with org_context(acme.id):
            org = ScopeKey(RuleScope.ORGANIZATION, 0)
            lead = Actor(maya.id, ActorVia.SESSION)
            await save_draft(org, RETRIGGER_RULES, by=lead, db=db)
            await publish(org, by=lead, base_version=0, db=db)
            fresh, fresh_key = await service("st-retrigger")
            await status.update_page(
                page.id,
                components=[
                    ComponentSpec(api, "Database"),
                    ComponentSpec(dbs, "API"),
                    ComponentSpec(fresh, "Jobs"),
                ],
                at=t0 + 49 * minute,
                db=db,
            )
            await send(fresh_key, "st-r", t0 + 50 * minute, severity=Severity.WARNING)
            degraded = await StatusChange.objects.using(db).order_by("-id").first()
            alert = await Alert.objects.using(db).filter(dedup_key="st-r").first()
            assert alert is not None and alert.incident_id is not None
            await acknowledge(alert.incident_id, by=lead, at=t0 + 52 * minute, db=db)
            await reassign(
                alert.incident_id, user_id=maya.id, by=lead, at=t0 + 53 * minute, db=db
            )
            latest = await StatusChange.objects.using(db).order_by("-id").first()
        check(
            "a re-trigger publishes the urgency its rules re-decided: the status "
            "sink records the major outage at the move",
            degraded is not None
            and degraded.status is ComponentStatus.DEGRADED
            and latest is not None
            and latest.status is ComponentStatus.MAJOR_OUTAGE
            and latest.at == t0 + 53 * minute,
            repr((degraded, latest)),
        )

        refused: list[str] = []
        with org_context(acme.id):
            for attempt in (
                status.create_page("Bad Slug", title="x", components=[], db=db),
                status.create_page("acme-status", title="x", components=[], db=db),
                status.create_page(
                    "twice",
                    title="x",
                    components=[ComponentSpec(api, "A"), ComponentSpec(api, "B")],
                    db=db,
                ),
            ):
                try:
                    await attempt
                except StatusRefused as exc:
                    refused.append(str(exc))
            await status.update_page(page.id, enabled=False, db=db)
        missing: list[str] = []
        for slug in ("acme-status", "nonesuch"):
            try:
                await status.public_page(slug, db=db)
            except StatusNotFound as exc:
                missing.append(str(exc))
        check(
            "refused by name: a slug that is not one, one taken, a service twice; a "
            "disabled page and an unknown one are not found",
            len(refused) == 3 and "taken" in refused[1] and len(missing) == 2,
            repr((refused, missing)),
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
