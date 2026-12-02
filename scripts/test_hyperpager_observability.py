#!/usr/bin/env python3
# hyper-test: db_isolated
"""HyperPager watching itself (plan row C15), through the real intake,
escalation and messaging, every instant named (D21):

* I10: an intake that pages is counted within its budget and observed once;
  under a 1 ms budget the next one is counted over; an intake that pages
  nobody (a service with no policy) and an intake that is refused count
  nothing;
* escalation steps that fire late observe their lag (due at +30 and +31
  minutes, fired at +32: 120 + 60 seconds); an attempt that rolls back
  observes none, and its retry measures from when the step was first due
  (row C37);
* the open-work gauges are the database's counts (a refresh within
  ``GAUGE_REFRESH`` does not count again); a count the database fails keeps
  the gauges and is not marked counted (row C43);
* the doctor: the SLO reading is what the paging intakes of the hour
  measured (``Page.intake_us``, the histogram's own numbers, row C38) and
  judges the burn — PASS with none over, WARN at a burn of 1, FAIL at the
  fast burn, PASS with no intake, no verdict below the minimum sample;
  a page message the provider refuses for good is an undelivered page
  (FAIL, naming the channel), and every send on the channel is timed
  (``hyperdjango_message_send_duration_seconds``); ingest requests refused on ``/v2/`` are a
  WARN naming where, a refusal elsewhere is not.

Peak RSS: 460 MB measured (the application; a few rows).
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import Deadline, DeadlineState, run_due
from hyperdjango.doctor import CheckStatus
from hyperdjango.messaging import (
    MessageDelivery,
    add_contact,
    confirm_verification,
    register_channel,
    start_verification,
    unregister_channel,
)
from hyperdjango.orgs import Organization, org_context
from hyperdjango.security import SecurityEvent, SecurityLog
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.fake_channel import FakeChannel
from services.hyperpager import escalation, escalation_runs, observability
from services.hyperpager.app import app, orgs
from services.hyperpager.checks import (
    FAST_BURN,
    PAGE_PURPOSE,
    SHOWN,
    ingest_payload_refusals_reading,
    ingest_rejections_reading,
    ingest_to_page_seconds,
    rule_channels_reading,
    slo_finding,
    stuck_pages_reading,
    undelivered_pages_reading,
)
from services.hyperpager.escalation_runs import STEP_KIND
from services.hyperpager.events import (
    INGEST_SCOPE,
    EventPayload,
    EventRefused,
    record_event,
)
from services.hyperpager.models import (
    EventAction,
    Incident,
    IncidentState,
    IntegrationKey,
    PagerService,
    Severity,
    TargetKind,
    Urgency,
    UrgencyRule,
)
from services.hyperpager.paging import RuleSpec, set_rules
from services.hyperpager.reachability import Target

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

FAKE = FakeChannel(name="fake")
WAIT = 30.0


def _scraped(name: str) -> float:
    """A bare series' value in the exposition (0 when absent)."""
    for line in _tel_metrics.collect_prometheus_text().decode("utf-8").splitlines():
        head, _, value = line.rpartition(" ")
        if head == name:
            return float(value)
    return 0.0


def _intakes(result: str) -> int:
    return observability._i10_intakes.value((result,)) or 0


class _RolledBack(Exception):
    """Raised inside a transaction so it rolls back."""


async def run_tests() -> None:
    _tel_metrics.enable()
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        tom = await User.objects.filter(username="tom").first()
        assert acme is not None and maya is not None and tom is not None
        lead = Actor(maya.id, ActorVia.SESSION)
        register_channel(FAKE)
        t0 = utc_now() + timedelta(days=1)
        minute = timedelta(minutes=1)
        contact = await add_contact(tom.id, "fake", "+tom-obs", db=db)
        await start_verification(contact.id, db=db)
        await await_until(lambda: FAKE.sent_to("+tom-obs"), WAIT, desc="code sent")
        code = FAKE.sent_to("+tom-obs")[-1].body.split(" is ")[1][:6]
        assert await confirm_verification(contact.id, code, db=db)
        FAKE.script("+tom-obs", "permanent")
        with org_context(acme.id):
            await set_rules(tom.id, Urgency.HIGH, (RuleSpec(contact.id, 0),), db=db)
            policy = await escalation.create_policy(
                escalation.PolicySpec(
                    name="obs tom first",
                    levels=(
                        escalation.LevelSpec(30, (Target(TargetKind.USER, tom.id),)),
                    ),
                    fallback=(Target(TargetKind.USER, maya.id),),
                ),
                orgs=orgs,
                by=lead,
                db=db,
            )

            async def service(name: str, *, paged: bool) -> int:
                created = PagerService(name=name, urgency_rule=UrgencyRule.HIGH)
                await created.save(db=db)
                if paged:
                    await escalation.assign_policy(
                        created.id, policy.id, by=lead, db=db
                    )
                return (
                    await IntegrationKey.mint(
                        by=maya.id, scopes=INGEST_SCOPE, service_id=created.id, db=db
                    )
                ).instance.id

            routed = await service("obs-routed", paged=True)
            unrouted = await service("obs-unrouted", paged=False)

            async def send(key: int, dedup: str, when) -> None:
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key=dedup,
                    payload=EventPayload(
                        summary=dedup, source="probe", severity=Severity.CRITICAL
                    ),
                    timestamp=when,
                    at=when,
                    db=db,
                )

            within, over = _intakes("within"), _intakes("over")
            steps_before = escalation_runs._pages_total.value(("paged",)) or 0
            observed = _scraped("hyperdjango_pager_ingest_to_page_seconds_count")
            observed_sum = _scraped("hyperdjango_pager_ingest_to_page_seconds_sum")
            # Each case's budget is set, so its result follows from the
            # budget, not from how fast this host runs an intake.
            observability.configure(observability.I10Budget(60_000, 990))
            await send(routed, "obs-1", t0)
            after_one = (_intakes("within"), _intakes("over"))
            observability.configure(observability.I10Budget(1, 990))
            await send(routed, "obs-2", t0 + minute)
            observability.configure(observability.I10Budget(60_000, 990))
            after_two = (_intakes("within"), _intakes("over"))
            observed_after_two = _scraped(
                "hyperdjango_pager_ingest_to_page_seconds_sum"
            )
            await send(unrouted, "obs-3", t0 + 2 * minute)
            # Row C46: an intake whose transaction rolls back counted nothing.
            steps_committed = escalation_runs._pages_total.value(("paged",)) or 0
            try:
                async with db.transaction():
                    await send(routed, "obs-rolled-back", t0 + 2 * minute)
                    raise _RolledBack
            except _RolledBack:
                pass
            steps_after = escalation_runs._pages_total.value(("paged",)) or 0
            check(
                "an escalation step that pages is counted when it commits (the two "
                "routed intakes), and one inside a transaction that rolls back is "
                "not (row C46) — nor is its I10 intake (checked below)",
                steps_committed - steps_before == 2 and steps_after == steps_committed,
                repr((steps_before, steps_committed, steps_after)),
            )
            refused = False
            try:
                await record_event(
                    routed,
                    EventAction.TRIGGER,
                    dedup_key="obs-4",
                    payload=None,
                    at=t0 + 3 * minute,
                    db=db,
                )
            except EventRefused:
                refused = True
            check(
                "I10: a paging intake is within its budget and observed once; under "
                "1 ms the next is over; one that pages nobody, or is refused, counts "
                "nothing",
                after_one == (within + 1, over)
                and after_two == (within + 1, over + 1)
                and (_intakes("within"), _intakes("over")) == after_two
                and refused
                and _scraped("hyperdjango_pager_ingest_to_page_seconds_count")
                == observed + 2,
                repr((within, over, after_one, after_two)),
            )

            lag_before = _scraped("hyperdjango_pager_escalation_step_lag_seconds_sum")
            await run_due(at=t0 + 32 * minute, db=db)
            lag = (
                _scraped("hyperdjango_pager_escalation_step_lag_seconds_sum")
                - lag_before
            )
            check(
                "escalation steps fired after they were due observe their lag "
                "(due at +30 and +31 minutes, fired at +32: 120 + 60 seconds)",
                abs(lag - 180) < 1e-6,
                repr(lag),
            )

            # Row C37: an attempt that rolls back observes nothing; the retry
            # that fires measures from when the step was first due. A fresh
            # incident's first level times out at +70 (its runs before this
            # one exhausted at +32).
            await send(routed, "obs-5", t0 + 40 * minute)
            pending = (
                await Deadline.objects.using(db)
                .filter(kind=STEP_KIND, state=DeadlineState.QUEUED)
                .order_by("due_at", "id")
                .first()
            )
            assert pending is not None  # obs-5's level timing out
            first_due = pending.due_at
            real_page = escalation_runs._page
            failed: list[int] = []

            async def page_fails_once(run, incident, at, actor, db):
                if not failed:
                    failed.append(run.id)
                    raise RuntimeError("the first attempt's pages did not commit")
                return await real_page(run, incident, at, actor, db)

            # The step handler reads `_page` from its module at each call; the
            # stand-in fails the first attempt only, so a retry follows.
            escalation_runs._page = page_fails_once
            try:
                count_before = _scraped(
                    "hyperdjango_pager_escalation_step_lag_seconds_count"
                )
                sum_before = _scraped(
                    "hyperdjango_pager_escalation_step_lag_seconds_sum"
                )
                first = await run_due(at=first_due, db=db)
            finally:
                escalation_runs._page = real_page
            counted_first = (
                _scraped("hyperdjango_pager_escalation_step_lag_seconds_count")
                - count_before
            )
            summed_first = (
                _scraped("hyperdjango_pager_escalation_step_lag_seconds_sum")
                - sum_before
            )
            retried = await Deadline.objects.using(db).filter(id=pending.id).first()
            assert retried is not None
            sum_retry = _scraped("hyperdjango_pager_escalation_step_lag_seconds_sum")
            await run_due(at=first_due + 10 * minute, db=db)
            summed_retry = (
                _scraped("hyperdjango_pager_escalation_step_lag_seconds_sum")
                - sum_retry
            )
            check(
                "a step attempt that rolls back observes no lag; its retry fires "
                "and measures from when the step was first due (600 s), not from "
                "the retry's instant",
                first.retried == 1
                and counted_first == first.fired
                and abs(summed_first) < 1e-6
                and retried.first_due_at == first_due
                and retried.due_at > first_due
                and abs(summed_retry - 600) < 1e-6,
                repr(
                    (first, counted_first, summed_first, retried.due_at, summed_retry)
                ),
            )

            counted = await observability.refresh_gauges(db, force=True)
            again = await observability.refresh_gauges(db)
            high = (
                await Incident.objects.unscoped()
                .using(db)
                .filter(state=IncidentState.TRIGGERED, urgency=Urgency.HIGH)
                .count()
            )
            check(
                "the open-work gauges are the database's counts, not counted again "
                "within the refresh",
                counted
                and not again
                and observability._open_incidents.value(("triggered", "high")) == high
                and high >= 3,
                repr(
                    (high, observability._open_incidents.value(("triggered", "high")))
                ),
            )

            # Row C43: a count that fails leaves the gauges as they were, is
            # not marked counted, and the next scrape counts again.
            observability._state.refreshed_ns = 0
            broken = Database(DB_URL, max_size=2, search_path="information_schema")
            await broken.connect()
            try:
                failed = await observability.refresh_gauges(broken)
            finally:
                await broken.disconnect()
            kept = observability._open_incidents.value(("triggered", "high"))
            recounted = await observability.refresh_gauges(db)
            check(
                "a database error while counting is answered False with the "
                "gauges kept, and is not marked counted: the next refresh counts",
                failed is False and kept == high and recounted is True,
                repr((failed, kept, high, recounted)),
            )

            # Row C54: while one scrape counts, another serves the last counts.
            assert observability._state.counting.acquire(blocking=False)
            try:
                concurrent = await observability.refresh_gauges(db, force=True)
            finally:
                observability._state.counting.release()
            after = await observability.refresh_gauges(db, force=True)
            check(
                "a scrape arriving while another counts does not count again; "
                "once that count is done the next one counts",
                concurrent is False and after is True,
                repr((concurrent, after)),
            )

            seconds = await ingest_to_page_seconds(db, at=t0 + 10 * minute)
            # The two intakes the histogram observed (obs-1, obs-2); each row
            # holds whole microseconds of what the intake measured.
            intakes_observed = observed_after_two - observed_sum
            slo = observability.I10Budget(25, 990)
            findings = [
                slo_finding([0.001] * 100, slo).status,
                slo_finding([0.001] * 99 + [0.5], slo).status,
                slo_finding([0.001] * 80 + [0.5] * 20, slo).status,
                slo_finding([], slo).status,
                slo_finding([0.5], slo).status,
                slo_finding([0.5] * 19, slo).status,
                slo_finding([0.5] * 20, slo).status,
            ]
            check(
                "the SLO reading is what the paging intakes of the hour measured "
                "(the histogram's own numbers); burn judged PASS / WARN at 1 / FAIL "
                "at the fast burn / PASS with none; below the 20-intake minimum no "
                "verdict, at it a verdict",
                len(seconds) == 2
                and all(s >= 0 for s in seconds)
                # Each of the two rows floors its intake under one
                # microsecond, so the histogram's sum is the same or above;
                # float addition order moves either side by ~1e-17, so a
                # nanosecond of slack on both.
                and -1e-9 <= intakes_observed - sum(seconds) < 2e-6 + 1e-9
                and findings
                == [
                    CheckStatus.PASS,
                    CheckStatus.WARN,
                    CheckStatus.FAIL,
                    CheckStatus.PASS,
                    CheckStatus.PASS,
                    CheckStatus.PASS,
                    CheckStatus.FAIL,
                ]
                and FAST_BURN == 14.4,
                repr((seconds, intakes_observed, findings)),
            )

        found = None

        async def failing() -> bool:
            nonlocal found
            found = await undelivered_pages_reading(db, at=utc_now())
            return found.status is CheckStatus.FAIL

        await await_until(failing, WAIT, desc="the refused page settled dead")
        assert found is not None
        provider = _scraped(
            'hyperdjango_message_send_duration_seconds_count{channel="fake",provider="fake"}'
        )
        check(
            "a page message refused for good is an undelivered page, naming its "
            "channel; every attempt on the channel is timed (provider latency)",
            "fake" in found.message and found.metric_value != "0" and provider >= 2,
            f"{found.message}; timed {provider}",
        )

        installed = await rule_channels_reading(db)
        unregister_channel("fake")
        try:
            orphaned = await rule_channels_reading(db)
        finally:
            register_channel(FAKE)
        check(
            "a page rule on a channel nobody installed FAILs, naming the channel "
            "and the rule; installed, it passes",
            installed.status is CheckStatus.PASS
            and orphaned.status is CheckStatus.FAIL
            and "fake" in orphaned.message
            and "contact method" in orphaned.detail,
            f"{installed.message} | {orphaned.message} | {orphaned.detail}",
        )

        log = SecurityLog(db)
        now = utc_now()
        before = await ingest_rejections_reading(db, at=now)
        for path in ("/v2/enqueue", "/v2/enqueue", "/api/incidents"):
            await log.log(SecurityEvent.AUTH_REQUIRED, path=path, detail="test")
        warned = await ingest_rejections_reading(db, at=utc_now())
        check(
            "ingest refused on /v2/ is a WARN naming where; elsewhere is not counted",
            before.status is CheckStatus.PASS
            and warned.status is CheckStatus.WARN
            and "/v2/enqueue ×2" in warned.message
            and "/api/incidents" not in warned.message,
            warned.message,
        )

        # Row C40: a page message that waits unsent past MESSAGE_STUCK_SECONDS.
        settled_before = await stuck_pages_reading(db, at=utc_now())
        page_message = (
            await MessageDelivery.objects.using(db)
            .filter(purpose=PAGE_PURPOSE)
            .order_by("-id")
            .first()
        )
        assert page_message is not None
        await db.execute(
            "UPDATE hyper_message_deliveries SET state = 'queued', "
            "updated_at = now() - interval '1 hour' WHERE id = $1",
            page_message.id,
        )
        waiting = await stuck_pages_reading(db, at=utc_now())
        check(
            "no page message waiting: PASS; one queued an hour with no change: "
            "FAIL naming it",
            settled_before.status is CheckStatus.PASS
            and waiting.status is CheckStatus.FAIL
            and waiting.metric_value == "1"
            and f"delivery {page_message.id} " in waiting.message,
            repr((settled_before.message, waiting.message)),
        )

        # Row C59: every refused key counted, not only the ones shown.
        with org_context(acme.id):
            for _ in range(SHOWN + 2):
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=routed, db=db
                )
        await (
            IntegrationKey.objects.unscoped()
            .using(db)
            .update(last_refused_at=utc_now(), last_refusal="probe refusal")
        )
        keys = await IntegrationKey.objects.unscoped().using(db).count()
        refusals = await ingest_payload_refusals_reading(db, at=utc_now())
        check(
            "more refused keys than a page shows: every one counted, the newest named",
            keys > SHOWN
            and refusals.status is CheckStatus.WARN
            and refusals.metric_value == str(keys)
            and "probe refusal" in refusals.message,
            repr((keys, refusals.metric_value, refusals.message)),
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
