#!/usr/bin/env python3
# hyper-test: db_isolated
"""Incident analytics (plan row E7), the statistics and the report.

What this proves:

* the Kaplan–Meier median equals the hand-worked one: with a censored time
  at 2, the survival estimate falls to 0.375 at 3 (the median); with every
  time observed it is the sample's lower median;
* the bootstrap interval of the median covers the true median at about its
  stated rate: over 200 samples of 60 from an exponential distribution (true
  median 60·ln 2), at least 90% of the 95% intervals cover it; and one input
  gives one interval;
* a cell with fewer than 20 observed times reports counts and no interval;
* the report, over incidents made through the real intake and verbs at
  chosen instants: MTTA's median is the median of the chosen
  acknowledgement delays and its interval contains it; the incidents left
  open are counted open and the Kaplan–Meier median is reported; MTTR's
  median is the chosen resolution delays'; an incident its source resolved
  within five minutes, unacknowledged, is self-healed, and one a PERSON
  resolved is not; an alert key triggered three times is flapping;
* fairness (row E5): Jain and Gini on hand-worked vectors, and the load
  report's pages per person are the page rows counted.

Peak RSS: 480 MB measured (the application; a few dozen incidents).
"""

import asyncio
import math
import random
import statistics
from collections import Counter
from datetime import timedelta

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
from services.hyperpager import incidents
from services.hyperpager.analytics import (
    MIN_COUNT,
    bootstrap_median,
    gini,
    jain,
    km_median,
    load_report,
    report,
    summarize,
)
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.models import (
    EventAction,
    Incident,
    IntegrationKey,
    Page,
    PagerService,
    Severity,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()


def test_statistics() -> None:
    print("\n── The statistics ──")
    check(
        "Kaplan–Meier: a censored time at 2 leaves the survival at 0.375 by 3 — "
        "the median; all observed, the lower median",
        km_median([(1, True), (2, False), (3, True), (4, True)]) == 3
        and km_median([(1, True), (2, True), (3, True), (4, True)]) == 2,
    )
    true_median = 60 * math.log(2)
    covered = 0
    for trial in range(200):
        draw = random.Random(trial)
        sample = [draw.expovariate(1 / 60) for _ in range(60)]
        low, high = bootstrap_median(sample, resamples=500, seed=trial)
        covered += low <= true_median <= high
    check(
        "the 95% bootstrap interval covers the true median in at least 90% of "
        "200 samples",
        covered >= 180,
        f"{covered}/200",
    )
    sample = [float(v) for v in range(1, 41)]
    check(
        "one input, one interval",
        bootstrap_median(sample, resamples=500, seed=7)
        == bootstrap_median(sample, resamples=500, seed=7),
    )
    check(
        "fairness: equal shares are Jain 1 and Gini 0; one carrying everything "
        "of four is Jain 0.25 and Gini 0.75; nobody paged is even",
        jain([1, 1, 1, 1]) == 1.0
        and gini([1, 1, 1, 1]) == 0.0
        and jain([4, 0, 0, 0]) == 0.25
        and gini([4, 0, 0, 0]) == 0.75
        and jain([0, 0]) == 1.0
        and gini([0, 0]) == 0.0,
    )
    few = summarize([1.0] * (MIN_COUNT - 1), [5.0])
    check(
        "fewer than 20 observed: counts and no interval",
        few.count == MIN_COUNT and few.open == 1 and few.median is None,
        repr(few),
    )


async def test_report() -> None:
    print("\n── The report, over real incidents ──")
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        lead = Actor(maya.id, ActorVia.SESSION)
        # Future instants: an intake stamps its trigger at the later of the
        # lock clock and its ``at`` (the past would read as now).
        base = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id

            async def trigger(dedup: str, at) -> int:
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=dedup, source="probe", severity=Severity.ERROR
                    ),
                    timestamp=at,
                    at=at,
                    db=db,
                )
                found = (
                    await Incident.objects.using(db)
                    .filter(title=dedup)
                    .order_by("-id")
                    .first()
                )
                assert found is not None
                return found.id

            ack_delays: list[float] = []
            resolve_delays: list[float] = []
            for i in range(25):
                at = base + i * 10 * minute
                incident = await trigger(f"an-{i}", at)
                ack = (i + 1) * 30
                ack_delays.append(float(ack))
                await incidents.acknowledge(
                    incident, by=lead, at=at + timedelta(seconds=ack), db=db
                )
                done = ack + 120
                resolve_delays.append(float(done))
                await incidents.resolve(
                    incident, by=lead, at=at + timedelta(seconds=done), db=db
                )
            for i in range(3):
                await trigger(f"open-{i}", base + timedelta(hours=6, minutes=i))
            healed_at = base + timedelta(hours=7)
            await trigger("healed", healed_at)
            await record_event(
                key,
                EventAction.RESOLVE,
                dedup_key="healed",
                payload=None,
                timestamp=healed_at + 2 * minute,
                at=healed_at + 2 * minute,
                db=db,
            )
            by_hand = await trigger("by-hand", healed_at + timedelta(hours=1))
            await incidents.resolve(
                by_hand, by=lead, at=healed_at + timedelta(hours=1, minutes=1), db=db
            )
            for n in range(3):
                flap_at = base + timedelta(hours=9, minutes=10 * n)
                await trigger("flappy", flap_at)
                await record_event(
                    key,
                    EventAction.RESOLVE,
                    dedup_key="flappy",
                    payload=None,
                    timestamp=flap_at + minute,
                    at=flap_at + minute,
                    db=db,
                )
            found = await report(
                db, days=30, group_by="service", at=base + timedelta(days=1)
            )
            load = await load_report(db, days=30, at=base + timedelta(days=1))
            counted = Counter(
                page.user_id
                for page in await Page.objects.using(db).only("user_id").all()
            )
    groups = found["groups"]
    assert isinstance(groups, list) and groups
    row = groups[0]
    assert isinstance(row, dict)
    mtta = row["mtta"]
    mttr = row["mttr"]
    assert isinstance(mtta, dict) and isinstance(mttr, dict)
    interval = mtta["ci95_seconds"]
    check(
        "MTTA: the median of the chosen acknowledgement delays, inside its "
        "interval; the open incidents counted open, the Kaplan–Meier median given",
        mtta["median_seconds"] == statistics.median(ack_delays)
        and isinstance(interval, list)
        and interval[0] <= mtta["median_seconds"] <= interval[1]
        and mtta["open"] >= 3
        and mtta["km_median_seconds"] is not None,
        repr(mtta),
    )
    # Resolved: the 25 (acknowledged, then resolved), the self-healed one
    # (2 minutes), the one a person resolved (1 minute), three flaps (1 each).
    expected_mttr = statistics.median([*resolve_delays, 120.0, 60.0, 60.0, 60.0, 60.0])
    check(
        "MTTR: the median of every resolved incident's chosen delay; the three "
        "left open counted open",
        mttr["median_seconds"] == expected_mttr and mttr["open"] == 3,
        repr((mttr, expected_mttr)),
    )
    _load_checks(load, counted)
    flapping = found["flapping"]
    assert isinstance(flapping, list)
    check(
        "self-healed counts the four its source resolved within five minutes "
        "(the healed one, the three flaps), not the one a person resolved; the "
        "key triggered three times is flapping",
        row["self_healed"] == 4
        and any(
            isinstance(f, dict) and f["dedup_key"] == "flappy" and f["triggers"] >= 3
            for f in flapping
        ),
        repr((row["self_healed"], flapping)),
    )


def _load_checks(load, counted) -> None:
    people = load["people"]
    assert isinstance(people, list)
    reported = {p["user_id"]: p["pages"] for p in people if isinstance(p, dict)}
    check(
        "the load report's pages per person are the page rows counted, with "
        "the fairness indices of those counts",
        reported == dict(counted)
        and load["jain_pages"] == round(jain([float(v) for v in counted.values()]), 4),
        repr((reported, dict(counted))),
    )


def main() -> bool:
    test_statistics()
    hyper_setup(APP, seed=SEED)
    asyncio.run(test_report())
    return finish()


if __name__ == "__main__":
    run_main(main)
