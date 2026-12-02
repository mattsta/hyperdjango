"""Spot schedule and formula modes, subscriptions, suspension and the daily
summaries, against a real database (SP1-5, SP1-6).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server) — the jobs run at instants the test states
(``run_spot_jobs(db, at=…)``, the verb's own path under each offer's spot
lock, the instant being the one thing the platform clock would otherwise
decide):

  - **formula** on acme's llama offer (tokens_out 1.00 per million, floor
    0.20, ceiling 5.00, step 20 %, target 0.70, k 1.5, smoothing 0.5, 300 s
    periods, 1 request/s declared): the policy posts its base at once; with
    390 requests in the deployment's market minute cells over the next
    period (u = 1.3) the job posts 1.20 (raw 1.90, capped by the step) and
    keeps û = 1.3 on the tick; a period with none posts 0.96 (û = 0.65, raw
    0.925, capped); a rerun in a period already posted posts nothing; the
    rollup behind by more than two periods (an attempt fact left unfolded a
    day) posts nothing and tells acme ``spot.tick_refused`` (index_stale) — once;
  - **schedule** on globex's llama-405b offer (a UTC window open until four
    minutes from now; open 0.0010, closed 0.0009 per second): the policy
    posts the open price at once; the job posts nothing until the boundary
    is within its lookahead, then the closed tick effective AT the boundary
    (announced, pending), once — a rerun at the same instant posts nothing;
    globex's mistral offer (window closing two minutes from now) calls for
    its boundary tick ten seconds after its first post — refused as too
    soon, and ``spot.tick_refused`` goes to globex's endpoint once; a later
    run, past the boundary, posts the closed price at once (the missed
    boundary recovered); a schedule whose window is not the provider's, or
    whose open or closed stretch is shorter than ``min_interval`` and the
    job's minute (five minutes against five is refused), or whose
    two prices are further apart than the step is refused by name;
  - **subscriptions**: initech's "llama-405b request_duration below 0.00095
    per second" hears the closed tick exactly once (none for the open one),
    and a rerun adds nothing; "mistral tokens_out above 20 per million"
    from initech and umbrella — a tick on globex's PRIVATE umbrella-only
    offer is announced to umbrella and not to initech — by the fold after
    the tick commits (the post writes no event; a second fold, nothing);
    the organization's 51st subscription is 409, and a model filled to
    ``SPOT_SUBSCRIPTIONS_PER_MODEL`` refuses the next from anyone;
  - **on sale**: a paused listing's ask leaves the public and the internal
    pages and its moves are announced to nobody (back when it resumes);
  - **suspension**: the operator suspends the llama-405b offer's spot price
    (audited): no ask is in force and the offer is not sold at all (its
    ``on_stale`` was base), a post
    and a new policy are refused as suspended, the job leaves it alone; the
    suspension lifted, the offer has no spot policy;
  - **daily summaries**: two days on, the compaction writes one row per
    offer and UTC day with an ask, each equal to the summary of that day's
    ticks, and a rerun writes nothing;
  - **signals**: the manipulation read runs over the ticks and sales and
    names what it read; it reads the window's ticks and one before it per
    offer (the asks in force equal the ones the whole history gives), and
    past its bound it is refused by name and the doctor WARNs.

Run:  uv run hyper-test marketplace_spot_modes

Measured peak RSS: about 450 MB in the run JSON (one ``hyper setup``
subprocess, then small pools in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from hyperdjango.civil import TruncUnit, utc_truncate

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

# Imported for what it installs: the service's webhooks, events and folds.
import services.marketplace.app  # noqa: E402, F401
from hyperdjango.civil import Weekday  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.webhooks import create_endpoint, registered_event_types  # noqa: E402
from hyperdjango.windows import WeeklySpan  # noqa: E402
from hyperdjango.write_authority import authority_objects  # noqa: E402
from services.marketplace import rollups, spot_notify  # noqa: E402
from services.marketplace.market import create_window, set_listing_state  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    SPOT_SUBSCRIPTIONS_PER_MODEL,
    SPOT_SUBSCRIPTIONS_PER_ORG,
    AttemptOutcome,
    AttemptTiming,
    CatalogModel,
    FulfillmentMode,
    Grain,
    Listing,
    ListingState,
    Offer,
    OnStale,
    PerfRollup,
    PricingWindow,
    Provider,
    RollupBucket,
    ServiceTier,
    SpotMode,
    SpotPolicy,
    SpotSubscription,
    SpotTick,
    SpotTickDaily,
    ThresholdKind,
)
from services.marketplace.notifications import (  # noqa: E402
    SPOT_PRICE_MOVED,
    SPOT_TICK_REFUSED,
    org_owner,
)
from services.marketplace.rollups import run_rollup  # noqa: E402
from services.marketplace.routing import per_unit_price  # noqa: E402
from services.marketplace.routing_checks import read_spot_signals  # noqa: E402
from services.marketplace.spot import (  # noqa: E402
    POLICY_MIN_INTERVAL,
    SPOT_NS,
    SpotPolicySpec,
    SpotRefused,
    SpotSuspended,
    end_spot_policy,
    lift_spot_suspension,
    post_tick_held,
    set_spot_policy,
    spot_now,
    suspend_spot,
)
from services.marketplace.spot_ask import fresh_states  # noqa: E402
from services.marketplace.spot_jobs import SpotJobRun, run_spot_jobs  # noqa: E402
from services.marketplace.spot_market import (  # noqa: E402
    SIGNAL_WINDOW,
    SignalsTooLarge,
    compact_days,
    current_asks,
    daily_summary,
    policies_for,
    read_signals,
    segments,
    ticks_for,
    window_ticks,
)
from services.marketplace.spot_modes import (  # noqa: E402
    FormulaSpec,
    ScheduleSpec,
    formula_of,
    period_index,
)
from services.marketplace.spot_notify import (  # noqa: E402
    PriceMove,
    SubscriptionsFull,
    announce_price_moved,
    announce_ticks,
    subscribe,
    unsubscribe,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

HEAVY = "meta-llama/llama-3.1-405b"
LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
DURATION = "request_duration"
MINUTE = timedelta(minutes=1)
PERIOD = timedelta(seconds=300)
RECEIVER = "http://127.0.0.1:9/hook"
"""An endpoint nothing listens on: the deliveries are counted, never sent
(this process starts no delivery queue)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def _spec(
    metrics: tuple[str, ...],
    floor: str,
    ceiling: str,
    *,
    mode: SpotMode,
    schedule: ScheduleSpec | None = None,
    formula: FormulaSpec | None = None,
    step: int = 2000,
    on_stale: OnStale = OnStale.BASE,
) -> SpotPolicySpec:
    return SpotPolicySpec(
        metrics=metrics,
        floor={m: Decimal(floor) for m in metrics},
        ceiling={m: Decimal(ceiling) for m in metrics},
        max_step_bps=step,
        min_interval=MINUTE,
        default_ttl=timedelta(hours=1),
        lock_ttl=timedelta(seconds=60),
        on_stale=on_stale,
        mode=mode,
        schedule=schedule,
        formula=formula,
    )


async def _offer(
    db: Database, slug: str, provider: Provider, tier: str = "standard"
) -> Offer:
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    level = await ServiceTier.objects.using(db).filter(code=tier).first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=provider.id)
        .first()
    )
    return (
        await Offer.objects.using(db)
        .filter(
            listing_id=listing.id,
            mode_id=mode.id,
            tier_id=level.id,
            valid_until__isnull=True,
        )
        .order_by("id")
        .first()
    )


async def _refused[E: Exception, T](kind: type[E], attempt: Awaitable[T]) -> E | None:
    try:
        await attempt
    except kind as exc:
        return exc
    return None


def _minute(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def _span(start: datetime, end: datetime) -> WeeklySpan:
    return WeeklySpan(
        Weekday(start.weekday()),
        time(start.hour, start.minute),
        Weekday(end.weekday()),
        time(end.hour, end.minute),
    )


async def _window(
    db: Database, provider: Provider, name: str, start: datetime, end: datetime
) -> PricingWindow:
    window, _built = await create_window(
        provider, name, "UTC", (_span(start, end),), db=db
    )
    return window


async def _ticks(db: Database, offer_id: int) -> list[SpotTick]:
    return (
        await SpotTick.objects.using(db).filter(offer_id=offer_id).order_by("seq").all()
    )


async def _deliveries(db: Database, endpoint_id: int, event: str) -> int:
    return int(
        await db.query_val(
            "SELECT count(*) FROM hyper_webhook_deliveries "
            "WHERE endpoint_id = $1 AND event_type = $2",
            endpoint_id,
            event,
        )
    )


async def _endpoint(db: Database, org_id: int, event: str) -> int:
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", True),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
    ):
        created = await create_endpoint(
            org_owner(org_id), RECEIVER, event_types=[event], db=db
        )
    return created.endpoint.id


def _job(run: SpotJobRun) -> str:
    return (
        f"posted={run.posted} replayed={run.replayed} "
        f"refusals={[(r.offer_id, r.reason) for r in run.refusals]}"
    )


# ── Formula ──────────────────────────────────────────────────────────────────


async def _cells(
    db: Database, deployment_id: int, minute: datetime, n: int, own: int = 0
) -> None:
    """One market minute cell of the deployment holding ``n`` requests, ``own``
    of them the provider's own (what the rollup job would have written)."""
    await (
        authority_objects(PerfRollup, rollups)
        .using(db)
        .bulk_create(
            [
                PerfRollup(
                    grain=Grain.MARKET,
                    bucket=RollupBucket.MINUTE,
                    bucket_start=minute,
                    cell=f"spot-modes-test|d={deployment_id}|{minute.isoformat()}",
                    deployment_id=deployment_id,
                    currency="USD",
                    requests=n,
                    own_requests=own,
                    attempts=n,
                )
            ]
        )
    )


async def _unfolded_fact(db: Database, offer: Offer) -> None:
    """One attempt fact of ``offer`` the rollup job has not folded yet."""
    listing = await Listing.objects.using(db).filter(id=offer.listing_id).first()
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    now = utc_now()
    await AttemptTiming(
        idempotency_key="spot-modes-test:stale",
        request_id=1,
        attempt_no=1,
        observed_at=now,
        priced_at=now,
        org_id=initech.id,
        model_id=listing.model_id,
        listing_id=listing.id,
        provider_id=listing.provider_id,
        deployment_id=offer.deployment_id,
        provider_org_id=(
            await Provider.objects.using(db).filter(id=listing.provider_id).first()
        ).org_id,
        offer_id=offer.id,
        mode_id=offer.mode_id,
        tier_id=offer.tier_id,
        currency="USD",
        outcome=AttemptOutcome.SUCCEEDED,
        queue_us=1,
        route_us=1,
    ).save(db=db)


async def formula_tour(db: Database, acme: Provider, globex: Provider) -> None:
    print("\n== formula: demand-indexed ticks ==")
    await run_rollup(db)
    offer = await _offer(db, LLAMA, acme)
    formula = formula_of(
        {
            "base": {"tokens_out": "1.00"},
            "target": "0.70",
            "k": "1.5",
            "smoothing": "0.5",
            "period_seconds": 300,
            "declared_rps": "1",
        }
    )
    no_deployment = await _refused(
        SpotRefused,
        set_spot_policy(
            globex,
            (await _offer(db, MISTRAL, globex, "priority")).id,
            _spec(
                ("tokens_out",), "0.20", "5.00", mode=SpotMode.FORMULA, formula=formula
            ),
            by=None,
            db=db,
        ),
    )
    check(
        "a formula on an offer with no deployment is refused by name",
        no_deployment is not None and "deployment" in str(no_deployment),
        str(no_deployment),
    )
    tight = await _refused(
        SpotRefused,
        set_spot_policy(
            acme,
            offer.id,
            _spec(
                ("tokens_out",),
                "0.20",
                "5.00",
                mode=SpotMode.FORMULA,
                formula=formula_of({**formula.stored(), "period_seconds": 60}),
            ),
            by=None,
            db=db,
        ),
    )
    check(
        "a formula whose period equals min_interval is refused by name: the job "
        "posts each period's tick up to a minute into it, and two a period "
        "apart would be refused as too soon",
        tight is not None and "min_interval" in str(tight),
        str(tight),
    )
    policy = await set_spot_policy(
        acme,
        offer.id,
        _spec(("tokens_out",), "0.20", "5.00", mode=SpotMode.FORMULA, formula=formula),
        by=None,
        db=db,
    )
    first = await _ticks(db, offer.id)
    check(
        "the policy posts its base at once (1.00, no index yet)",
        [t.prices for t in first] == [{"tokens_out": "1"}]
        and first[0].source is SpotMode.FORMULA
        and first[0].index_ewma is None,
        str([t.prices for t in first]),
    )
    t0 = first[0].published_at
    # One second into a period by construction, at least min_interval after
    # the first tick (t0 is the platform clock at setup: t0 + PERIOD alone
    # sits anywhere in its period, and a rerun 30 s on crosses into the next
    # one whenever t0 lies within 30 s of a boundary).
    seconds = int(PERIOD.total_seconds())
    at1 = datetime.fromtimestamp(
        period_index(t0 + PERIOD + MINUTE, PERIOD) * seconds, tz=UTC
    ) + timedelta(seconds=1)
    await _cells(db, offer.deployment_id, _minute(at1) - 2 * MINUTE, 390)
    run = await run_spot_jobs(db, at=at1)
    ticks = await _ticks(db, offer.id)
    check(
        "390 requests over the period (u = 1.3): 1.20 — raw 1.90 capped by the "
        "20 % step — and û = 1.3 kept on the tick",
        run.posted >= 1
        and ticks[-1].prices == {"tokens_out": "1.2"}
        and ticks[-1].index_ewma == Decimal("1.3"),
        f"{_job(run)} {[(t.prices, t.index_ewma) for t in ticks]}",
    )
    again = await run_spot_jobs(db, at=at1 + timedelta(seconds=30))
    check(
        "a rerun inside a period already posted posts nothing (the same "
        "period by construction: no tick, no replay, no refusal)",
        len(await _ticks(db, offer.id)) == len(ticks)
        and period_index(at1 + timedelta(seconds=30), PERIOD)
        == period_index(at1, PERIOD)
        and at1 - t0 >= MINUTE
        and again.posted == 0
        and again.replayed == 0
        and not again.refusals,
        _job(again),
    )
    # 500 requests in the next period — every one acme's own organization's
    # to its own offer: not demand, so the period reads as empty.
    await _cells(
        db, offer.deployment_id, _minute(at1 + PERIOD) - 2 * MINUTE, 500, own=500
    )
    await run_spot_jobs(db, at=at1 + PERIOD)
    ticks = await _ticks(db, offer.id)
    check(
        "a period whose only requests are the provider's own reads as no "
        "demand: û = 0.65, raw 0.925, the step floor 0.96",
        ticks[-1].prices == {"tokens_out": "0.96"}
        and ticks[-1].index_ewma == Decimal("0.65"),
        str([(t.prices, t.index_ewma) for t in ticks]),
    )
    endpoint = await _endpoint(db, acme.org_id, SPOT_TICK_REFUSED)
    # An attempt fact the rollup has not folded, written now: a day later
    # the analytics are far more than two periods behind.
    await _unfolded_fact(db, offer)
    # Both runs inside ONE period, by construction: anchored to the start of
    # the period a day on (t0 is the platform clock at setup, so "a day on"
    # plus 20 s alone crosses a period boundary whenever t0 sat within 20 s of
    # one — a second period, a second refusal, correctly announced).
    day_on = at1 + timedelta(days=1)
    period_start = datetime.fromtimestamp(
        period_index(day_on, PERIOD) * seconds, tz=UTC
    )
    stale_at = period_start + timedelta(seconds=1)
    stale = await run_spot_jobs(db, at=stale_at)
    await run_spot_jobs(db, at=stale_at + timedelta(seconds=20))
    check(
        "the rollup more than two periods behind: nothing posted, acme told "
        "spot.tick_refused (index_stale) once for the period",
        len(await _ticks(db, offer.id)) == len(ticks)
        and [r.reason for r in stale.refusals] == ["index_stale"]
        and await _deliveries(db, endpoint, SPOT_TICK_REFUSED) == 1,
        _job(stale),
    )
    await run_rollup(db)
    before = utc_now()
    ended = await end_spot_policy(acme, offer.id, by=None, reason="test over", db=db)
    # "Now" for the offer is never before its latest recorded instant
    # (spot_now): the job runs above were stated a day ahead of the clock.
    latest = max(t.published_at for t in await _ticks(db, offer.id))
    now = max(utc_now(), latest)
    check(
        "the formula policy ends now -- the offer's now, never before its "
        "latest tick: the interval ended is the policy set, and no policy "
        "holds the offer after it",
        ended is not None
        and ended.id == policy.id
        and ended.valid_until is not None
        and before <= ended.valid_until <= now
        and ended.valid_until >= latest
        and await SpotPolicy.objects.using(db)
        .filter(offer_id=offer.id)
        .current(now)
        .first()
        is None,
        repr(ended)[:200],
    )


# ── Schedule, subscriptions, suspension ──────────────────────────────────────


async def schedule_tour(db: Database, globex: Provider, acme: Provider) -> datetime:
    print("\n== schedule: boundary ticks posted by the job ==")
    heavy = await _offer(db, HEAVY, globex)
    mistral = await _offer(db, MISTRAL, globex)
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    now = utc_now()
    base = _minute(now)
    boundary_a = base + 4 * MINUTE
    boundary_b = base + 2 * MINUTE
    window_a = await _window(db, globex, "heavy-open", base - 60 * MINUTE, boundary_a)
    window_b = await _window(db, globex, "mistral-open", base - 60 * MINUTE, boundary_b)
    acme_window = (
        await PricingWindow.objects.using(db).filter(provider_id=acme.id).first()
    )
    duration = ScheduleSpec(
        window_a.id, {DURATION: Decimal("0.0010")}, {DURATION: Decimal("0.0009")}
    )
    refusals = {
        "another provider's window": _spec(
            (DURATION,),
            "0.0005",
            "0.0030",
            mode=SpotMode.SCHEDULE,
            schedule=ScheduleSpec(acme_window.id, duration.open, duration.closed),
        ),
        "a move past the step": _spec(
            (DURATION,),
            "0.0005",
            "0.0030",
            mode=SpotMode.SCHEDULE,
            schedule=ScheduleSpec(
                window_a.id,
                {DURATION: Decimal("0.0010")},
                {DURATION: Decimal("0.0005")},
            ),
            step=1000,
        ),
        "no schedule stated": _spec(
            (DURATION,), "0.0005", "0.0030", mode=SpotMode.SCHEDULE
        ),
    }
    short = await _window(
        db, globex, "too-short", base + 60 * MINUTE, base + 61 * MINUTE
    )
    refusals["an open stretch shorter than min_interval"] = SpotPolicySpec(
        metrics=(DURATION,),
        floor={DURATION: Decimal("0.0005")},
        ceiling={DURATION: Decimal("0.0030")},
        max_step_bps=5000,
        min_interval=timedelta(minutes=5),
        default_ttl=timedelta(hours=1),
        lock_ttl=timedelta(seconds=60),
        mode=SpotMode.SCHEDULE,
        schedule=ScheduleSpec(short.id, duration.open, duration.closed),
    )
    exact = await _window(
        db, globex, "exactly-min-interval", base + 90 * MINUTE, base + 95 * MINUTE
    )
    # Five minutes open against a five-minute min_interval: the job posts a
    # boundary tick up to a minute late, so the next may land four minutes on.
    refusals["an open stretch of exactly min_interval (no minute for the job)"] = (
        SpotPolicySpec(
            metrics=(DURATION,),
            floor={DURATION: Decimal("0.0005")},
            ceiling={DURATION: Decimal("0.0030")},
            max_step_bps=5000,
            min_interval=timedelta(minutes=5),
            default_ttl=timedelta(hours=1),
            lock_ttl=timedelta(seconds=60),
            mode=SpotMode.SCHEDULE,
            schedule=ScheduleSpec(exact.id, duration.open, duration.closed),
        )
    )
    named: dict[str, str] = {}
    for label, spec in refusals.items():
        exc = await _refused(
            SpotRefused, set_spot_policy(globex, heavy.id, spec, by=None, db=db)
        )
        named[label] = "" if exc is None else str(exc)
    check("each malformed schedule is refused by name", all(named.values()), str(named))

    below = per_unit_price("value", DURATION, Decimal("0.00095"), "s")
    heavy_listing = await Listing.objects.using(db).filter(id=heavy.listing_id).first()
    sub = await subscribe(
        initech.id,
        heavy_listing.model_id,
        DURATION,
        ThresholdKind.BELOW,
        below,
        by=None,
        db=db,
    )
    initech_endpoint = await _endpoint(db, initech.id, SPOT_PRICE_MOVED)
    globex_endpoint = await _endpoint(db, globex.org_id, SPOT_TICK_REFUSED)
    await set_spot_policy(
        globex,
        heavy.id,
        _spec(
            (DURATION,),
            "0.0005",
            "0.0030",
            mode=SpotMode.SCHEDULE,
            schedule=duration,
            step=5000,
        ),
        by=None,
        db=db,
    )
    await set_spot_policy(
        globex,
        mistral.id,
        _spec(
            ("tokens_in", "tokens_out"),
            "0.10",
            "30.00",
            mode=SpotMode.SCHEDULE,
            schedule=ScheduleSpec(
                window_b.id,
                {"tokens_in": Decimal("3.00"), "tokens_out": Decimal("15.00")},
                {"tokens_in": Decimal("2.70"), "tokens_out": Decimal("14.00")},
            ),
            step=5000,
        ),
        by=None,
        db=db,
    )
    heavy_first = await _ticks(db, heavy.id)
    check(
        "the schedule policy posts the open price at once",
        [t.prices for t in heavy_first] == [{DURATION: "0.0010"}]
        and heavy_first[0].source is SpotMode.SCHEDULE,
        str([t.prices for t in heavy_first]),
    )
    await announce_ticks(db)
    check(
        "the open ask does not cross initech's 'below 0.00095 per second'",
        await _deliveries(db, initech_endpoint, SPOT_PRICE_MOVED) == 0,
    )
    t0 = heavy_first[0].published_at
    early = await run_spot_jobs(db, at=t0 + timedelta(seconds=10))
    # Only this section's offers: the formula section's policy ends at its
    # latest tick, posted for a coming period boundary, so depending on where
    # in the 300 s period the run falls the job may still refuse that offer
    # too ('posted less than 60 s ago') -- correct, and not this check's claim.
    ours = [
        (r.offer_id, r.reason)
        for r in early.refusals
        if r.offer_id in (heavy.id, mistral.id)
    ]
    check(
        "ten seconds on: nothing due for the heavy offer (its boundary is past "
        "the lookahead); mistral's boundary tick is refused as too soon",
        len(await _ticks(db, heavy.id)) == 1 and ours == [(mistral.id, "too_soon")],
        _job(early),
    )
    await run_spot_jobs(db, at=t0 + timedelta(seconds=15))
    check(
        "globex hears spot.tick_refused once for that tick (a rerun is the same event)",
        await _deliveries(db, globex_endpoint, SPOT_TICK_REFUSED) == 1,
    )
    due = boundary_a - timedelta(seconds=90)
    run = await run_spot_jobs(db, at=due)
    ticks = await _ticks(db, heavy.id)
    mistral_ticks = await _ticks(db, mistral.id)
    check(
        "ninety seconds before the heavy boundary its closed tick is posted, "
        "effective AT the boundary",
        len(ticks) == 2
        and ticks[-1].effective_at == boundary_a
        and ticks[-1].published_at == due
        and ticks[-1].prices == {DURATION: "0.0009"},
        f"{_job(run)} {[(t.effective_at, t.prices) for t in ticks]}",
    )
    check(
        "mistral's missed boundary is recovered: its closed prices at once",
        mistral_ticks[-1].prices == {"tokens_in": "2.70", "tokens_out": "14.00"}
        and mistral_ticks[-1].effective_at == due,
        str([(t.effective_at, t.prices) for t in mistral_ticks]),
    )
    rerun = await run_spot_jobs(db, at=due)
    later = await run_spot_jobs(db, at=boundary_a + timedelta(seconds=30))
    check(
        "a rerun at the same instant, or after the boundary, posts nothing",
        len(await _ticks(db, heavy.id)) == 2
        and len(await _ticks(db, mistral.id)) == len(mistral_ticks)
        and rerun.posted == 0
        and later.posted == 0,
        f"{_job(rerun)} / {_job(later)}",
    )
    await announce_ticks(db)
    folded_again = await announce_ticks(db)
    check(
        "initech hears the closed ask cross below its line, once (the fold "
        "after the ticks committed; a second run folds nothing)",
        await _deliveries(db, initech_endpoint, SPOT_PRICE_MOVED) == 1
        and folded_again.ticks == 0,
        str(folded_again),
    )
    await unsubscribe(initech.id, sub.id, db)
    return boundary_a


async def private_tour(db: Database, globex: Provider) -> None:
    print("\n== subscriptions and a private offer ==")
    private = await _offer(db, MISTRAL, globex, "priority")
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    line = per_unit_price("value", "tokens_out", Decimal(20), "M_tokens")
    for org in (initech, umbrella):
        await subscribe(
            org.id, model.id, "tokens_out", ThresholdKind.ABOVE, line, by=None, db=db
        )
    initech_endpoint = await _endpoint(db, initech.id, SPOT_PRICE_MOVED)
    umbrella_endpoint = await _endpoint(db, umbrella.id, SPOT_PRICE_MOVED)
    before = await _deliveries(db, initech_endpoint, SPOT_PRICE_MOVED)
    await set_spot_policy(
        globex,
        private.id,
        _spec(("tokens_in", "tokens_out"), "0.10", "30.00", mode=SpotMode.PUSH),
        by=None,
        db=db,
    )
    async with db.transaction():
        await locked_key(db, SPOT_NS, private.id)
        now = await spot_now(private.id, db)
        await post_tick_held(
            private.id,
            {"tokens_in": Decimal("2.50"), "tokens_out": Decimal("21.00")},
            provider_prices=None,
            ttl=None,
            source=SpotMode.PUSH,
            key="p1",
            by=None,
            now=now,
            db=db,
        )
    in_post = await _deliveries(db, umbrella_endpoint, SPOT_PRICE_MOVED)
    await announce_ticks(db)
    check(
        "the post itself announces nothing (its transaction holds no fan-out); "
        "the fold after it announces the tick on the umbrella-only offer to "
        "umbrella and never to initech",
        in_post == 0
        and await _deliveries(db, umbrella_endpoint, SPOT_PRICE_MOVED) == 1
        and await _deliveries(db, initech_endpoint, SPOT_PRICE_MOVED) == before,
    )
    for n in range(SPOT_SUBSCRIPTIONS_PER_ORG - 1):
        await subscribe(
            initech.id,
            model.id,
            "tokens_in",
            ThresholdKind.CHANGE_BPS,
            Decimal(100 + n),
            by=None,
            db=db,
        )
    full = await _refused(
        SubscriptionsFull,
        subscribe(
            initech.id, model.id, "tokens_in", ThresholdKind.BELOW, line, by=None, db=db
        ),
    )
    check("the organization's 51st subscription is refused (409)", full is not None)
    # The model's bound: filled to it (written as the verb's rows would be,
    # a line no ask reaches), one more from any organization is refused.
    held = await SpotSubscription.objects.using(db).filter(model_id=model.id).count()
    await (
        authority_objects(SpotSubscription, spot_notify)
        .using(db)
        .bulk_create(
            [
                SpotSubscription(
                    org_id=umbrella.id,
                    model_id=model.id,
                    metric="tokens_out",
                    threshold_kind=ThresholdKind.ABOVE,
                    value=Decimal(999),
                )
                for _ in range(SPOT_SUBSCRIPTIONS_PER_MODEL - held)
            ]
        )
    )
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    model_full = await _refused(
        SubscriptionsFull,
        subscribe(
            acme.org_id,
            model.id,
            "tokens_in",
            ThresholdKind.BELOW,
            line,
            by=None,
            db=db,
        ),
    )
    check(
        f"a model carries at most {SPOT_SUBSCRIPTIONS_PER_MODEL} subscriptions "
        "across organizations (what one tick fans out to is bounded): the next "
        "is 409 naming the model",
        model_full is not None and "model" in str(model_full),
        str(model_full),
    )
    await (
        authority_objects(SpotSubscription, spot_notify)
        .using(db)
        .filter(model_id=model.id, org_id=umbrella.id, value=Decimal(999))
        .delete()
    )


async def on_sale_tour(db: Database, globex: Provider, at: datetime) -> None:
    print("\n== asks are disclosed only while the offer is on sale ==")
    mistral = await _offer(db, MISTRAL, globex)
    listing = await Listing.objects.using(db).filter(id=mistral.listing_id).first()
    tick = (
        await SpotTick.objects.using(db)
        .filter(offer_id=mistral.id)
        .order_by("-seq")
        .first()
    )
    move = PriceMove(
        mistral.id,
        listing.id,
        listing.provider_id,
        listing.model_id,
        tick,
        {code: Decimal("1.00") for code in tick.prices},
    )

    async def shown() -> tuple[bool, bool, int]:
        # At an instant the schedule tour's last ask is in force.
        public = await current_asks(listing.model_id, at, db, public=True)
        internal = await current_asks(listing.model_id, at, db, public=False)
        return (
            any(a.place.offer_id == mistral.id for a in public),
            any(a.place.offer_id == mistral.id for a in internal),
            await announce_price_moved(move, db),
        )

    selling = await shown()
    await set_listing_state(globex, listing.id, ListingState.PAUSED, db=db)
    paused = await shown()
    await set_listing_state(globex, listing.id, ListingState.ACTIVE, db=db)
    check(
        "a paused listing's ask is on no page (public or internal) and its "
        "moves are announced to nobody; on sale again, both are back",
        selling[0] and selling[1] and selling[2] > 0 and paused == (False, False, 0),
        f"on sale {selling} / paused {paused}",
    )


async def suspension_tour(db: Database, globex: Provider, at: datetime) -> None:
    print("\n== the operator's suspension ==")
    heavy = await _offer(db, HEAVY, globex)
    done = await suspend_spot(heavy.id, "bait signals under review", by=None, db=db)
    # The instant the suspension was recorded: never before the offer's
    # latest recorded instant (spot_now), which the tours before this one
    # stated ahead of the clock.
    now = utc_now() if done.suspended is None else done.suspended.valid_from
    held = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=heavy.id)
        .current(now)
        .first()
    )
    check(
        "the offer's policy is ended and a suspended copy is in force; the "
        "offer is unroutable while suspended though its on_stale was base (no "
        "ask, and no sale at its card)",
        done.ended is not None
        and done.ended.on_stale is OnStale.BASE
        and done.suspended is not None
        and held is not None
        and held.suspended
        and done.falls_back_to is OnStale.UNROUTABLE
        and (await fresh_states([heavy.id], db)).states[heavy.id].unsold_at(now),
        repr(done)[:300],
    )
    audited = int(
        await db.query_val(
            "SELECT count(*) FROM hyper_activity_events WHERE verb = 'spot.suspend' "
            "AND target_id = $1",
            str(heavy.id),
        )
    )
    check("the suspension is audited", audited == 1)

    async def post() -> None:
        async with db.transaction():
            await locked_key(db, SPOT_NS, heavy.id)
            now = await spot_now(heavy.id, db)
            await post_tick_held(
                heavy.id,
                {DURATION: Decimal("0.0010")},
                provider_prices=None,
                ttl=None,
                source=SpotMode.SCHEDULE,
                key="after-suspension",
                by=None,
                now=now,
                db=db,
            )

    posted = await _refused(SpotSuspended, post())
    replaced = await _refused(
        SpotSuspended,
        set_spot_policy(
            globex,
            heavy.id,
            _spec((DURATION,), "0.0005", "0.0030", mode=SpotMode.PUSH),
            by=None,
            db=db,
        ),
    )
    count = len(await _ticks(db, heavy.id))
    await run_spot_jobs(db, at=at + timedelta(minutes=10))
    check(
        "under suspension a post and a new policy are refused, and the job "
        "leaves the offer alone",
        posted is not None
        and replaced is not None
        and len(await _ticks(db, heavy.id)) == count,
    )
    lifted = await lift_spot_suspension(heavy.id, by=None, db=db)
    now = (
        utc_now()
        if lifted is None or lifted.valid_until is None
        else lifted.valid_until
    )
    check(
        "lifted, the offer has no spot policy (its cards)",
        lifted is not None
        and await SpotPolicy.objects.using(db)
        .filter(offer_id=heavy.id)
        .current(now)
        .first()
        is None,
    )


async def daily_tour(db: Database) -> None:
    print("\n== daily summaries ==")
    now = utc_now()
    later = now + timedelta(days=2)
    run = await compact_days(db, now=later)
    rows = await SpotTickDaily.objects.using(db).order_by("day_start", "offer_id").all()
    wrong: list[str] = []
    for row in rows:
        start = row.day_start
        end = start + timedelta(days=1)
        ticks = (await ticks_for([row.offer_id], start, end, db)).get(row.offer_id, [])
        policies = (await policies_for([row.offer_id], start, end, db)).get(
            row.offer_id, []
        )
        summary = daily_summary(ticks, policies, start, end)
        stored = {code: dict(day) for code, day in row.ohlc.items()}
        expect = {code: day.to_json() for code, day in summary.metrics.items()}
        if (row.ticks, row.covered_seconds, stored) != (
            summary.ticks,
            summary.covered_seconds,
            expect,
        ):
            wrong.append(f"{row.offer_id}@{start.date()}")
    offers = {row.offer_id for row in rows}
    check(
        "two days on, every offer with an ask has its day summarised, each row "
        "the summary of that day's ticks",
        run.written == len(rows)
        and len(offers) >= 4
        and not wrong
        and all(
            row.day_start == utc_truncate(row.day_start, TruncUnit.DAY) for row in rows
        ),
        f"written={run.written} rows={len(rows)} offers={sorted(offers)} {wrong}",
    )
    again = await compact_days(db, now=later)
    check("a rerun writes nothing", again.written == 0, str(again))


async def signals_tour(db: Database, at: datetime) -> None:
    print("\n== manipulation signals ==")
    signals = await read_signals(db, now=at)
    doc = signals.to_json()
    check(
        "the signals read the spot offers with an ask in the hour",
        len(signals.bait) >= 2 and "bait" in doc and "collusion" in doc,
        str(doc)[:300],
    )
    start, end = at - SIGNAL_WINDOW, at
    window = await window_ticks(start, end, db)
    everything = await ticks_for(sorted(window), start, end, db)
    policies = await policies_for(sorted(window), start, end, db)
    differs = [
        offer_id
        for offer_id, held in window.items()
        if segments(held, policies.get(offer_id, []), start, end)
        != segments(
            everything.get(offer_id, []), policies.get(offer_id, []), start, end
        )
        or sum(1 for t in held if t.effective_at < start) > 1
    ]
    check(
        "the signals read the window's ticks and one tick before it per offer, "
        "and the asks in force over the hour are the ones the offer's whole "
        "history gives",
        bool(window) and not differs,
        f"offers={sorted(window)} differs={differs}",
    )
    posted = int(
        await db.query_val(
            "SELECT count(*) FROM mkt_spot_ticks WHERE effective_at >= $1 "
            "AND effective_at < $2",
            start,
            end,
        )
    )
    withheld = await _refused(
        SignalsTooLarge, read_signals(db, now=at, limit=posted - 1)
    )
    finding = await read_spot_signals(db, now=at, limit=posted - 1)
    check(
        "past the bound the signals are refused by name (never cut) and the "
        "doctor's finding WARNs naming it",
        withheld is not None
        and finding.status is CheckStatus.WARN
        and "not read" in finding.message,
        f"{withheld} / {finding.status} {finding.message}",
    )


async def _providers(db: Database) -> tuple[Provider, Provider]:
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    return globex, acme


async def _run(db: Database) -> None:
    globex, acme = await _providers(db)
    await formula_tour(db, acme, globex)
    boundary = await schedule_tour(db, globex, acme)
    await private_tour(db, globex)
    await on_sale_tour(db, globex, boundary + timedelta(seconds=30))
    await signals_tour(db, boundary + timedelta(seconds=30))
    await suspension_tour(db, globex, boundary)
    await daily_tour(db)


def main() -> bool:
    check("the database is set up and seeded", _seed())
    # Importing the service installs its webhooks and declares its events.
    declared = {event.name for event in registered_event_types()}
    check(
        "the service declares spot.price_moved and spot.tick_refused",
        {SPOT_PRICE_MOVED, SPOT_TICK_REFUSED} <= declared,
        str(sorted(declared)),
    )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        # The tours replace and end policies within minutes; the policy rate
        # limit is proved in test_marketplace_spot.
        with override_setting(POLICY_MIN_INTERVAL, 0):
            loop.run_until_complete(_run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
