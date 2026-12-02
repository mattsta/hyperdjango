"""The spot job: the ticks the platform posts for schedule and formula offers.

Every minute, a schedule on the service's sweep queue (a row in
``jorb_schedule``, fired once per tick across every process),
:func:`run_spot_jobs` walks the spot
policies in force whose mode is ``schedule`` or ``formula`` and posts, per
offer, what :mod:`services.marketplace.spot_modes` decides — through the one
verb, :func:`services.marketplace.spot.post_tick_held`, with ``source`` the
policy's mode, one transaction per offer under its spot lock (a refusal of
one offer never stops another's). The decision is made under the lock from
what is stored then, so a job that runs twice, or one restarted mid-run,
decides the same and posts each tick once: its idempotency key is a function
of the policy and the instant or period it is for, and a retried key is
answered by the stored tick.

**The formula's index** is read once per run for every formula offer: the
``market`` minute cells of each offer's deployment over the longest period
any of them uses (one query), and how far the rollup job has folded the
attempt facts (the timing watermark's oldest unfolded row). A policy whose
period the rollup is more than :data:`~services.marketplace.spot_modes.
FORMULA_STALE_PERIODS` behind posts nothing that period.

**A refusal is announced, never silent** (spec §7): when the verb refuses a
tick the job decided (a floor, a step, a contract that cannot rate it, a
post too soon) or a formula's index is stale, the offer's provider
organization's endpoints hear ``spot.tick_refused`` — once per tick the job
meant to post (the event id names the offer and the tick's key) — with the
reason; the ask in force then expires as it would and ``on_stale`` applies.
Counted in ``hyperdjango_marketplace_spot_job_ticks_total{mode, result}``.

Usage:
    run = await run_spot_jobs(db)                 # the scheduled job
    run = await run_spot_jobs(db, at=instant)     # a test stating the instant
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.pricing import quantize_for_ledger
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.watermarks import oldest_unfolded
from hyperdjango.webhooks import emit
from services.marketplace.market import MarketNotFound, offers_on_sale
from services.marketplace.models import (
    AttemptTiming,
    Grain,
    Listing,
    Offer,
    PerfRollup,
    Provider,
    RollupBucket,
    SpotCurrent,
    SpotMode,
    SpotPolicy,
    SpotTick,
)
from services.marketplace.notifications import SPOT_TICK_REFUSED, org_owner
from services.marketplace.rollups import TIMING_WATERMARK
from services.marketplace.spot import (
    SPOT_NS,
    SpotConflict,
    SpotRefused,
    SpotTooSoon,
    post_tick_held,
    schedule_window,
    spot_now,
)
from services.marketplace.spot_ask import SpotAsk, current_ask, pending_asks
from services.marketplace.spot_modes import (
    FormulaSpec,
    folded_end,
    formula_key,
    formula_of,
    formula_tick,
    formula_ttl,
    index_stale,
    period_index,
    schedule_of,
    schedule_post,
)

JOB_TICKS = CounterVec(
    "hyperdjango_marketplace_spot_job_ticks_total",
    "Spot ticks the schedule and formula job decided, by mode and result "
    "(posted, replayed, refused, stale).",
    ("mode", "result"),
)

JOB_MODES: tuple[SpotMode, ...] = (SpotMode.SCHEDULE, SpotMode.FORMULA)
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class OfferFacts:
    """What the job needs of an offer beyond its policy: its deployment
    (a formula's index) and its provider's organization (who hears a
    refusal)."""

    offer_id: int
    deployment_id: int | None
    provider_org_id: int


@dataclass(frozen=True, slots=True)
class Refusal:
    """A tick the job decided and could not post: the offer, the key it
    was for, why (``reason``: ``refused``, ``too_soon``, ``conflict``,
    ``index_stale``) and the verb's words."""

    offer_id: int
    mode: SpotMode
    key: str
    reason: str
    detail: str


@dataclass(slots=True)
class SpotJobRun:
    """What one run did: ticks posted and replayed, refusals, offers whose
    index was stale."""

    posted: int = 0
    replayed: int = 0
    refusals: list[Refusal] = field(default_factory=list)


# ── Reading ──────────────────────────────────────────────────────────────────


async def _job_policies(now: datetime, db: Database) -> list[SpotPolicy]:
    return (
        await SpotPolicy.objects.using(db)
        .filter(mode__in=list(JOB_MODES), suspended=False)
        .current(now)
        .order_by("offer_id")
        .all()
    )


async def _offer_facts(offer_ids: Sequence[int], db: Database) -> dict[int, OfferFacts]:
    offers = await Offer.objects.using(db).filter(id__in=list(offer_ids)).all()
    listings = {
        row.id: row
        for row in await Listing.objects.using(db)
        .filter(id__in=sorted({o.listing_id for o in offers}))
        .all()
    }
    providers = {
        row.id: row
        for row in await Provider.objects.using(db)
        .filter(id__in=sorted({row.provider_id for row in listings.values()}))
        .all()
    }
    return {
        offer.id: OfferFacts(
            offer.id,
            offer.deployment_id,
            providers[listings[offer.listing_id].provider_id].org_id,
        )
        for offer in offers
    }


@dataclass(frozen=True, slots=True)
class DemandCells:
    """The market minute cells' requests per deployment and minute, over
    the window a run reads."""

    requests: Mapping[tuple[int, datetime], int]

    def over(self, deployment_id: int, start: datetime, end: datetime) -> int:
        """The requests of ``deployment_id`` in the minutes starting in
        ``[start, end)``."""
        return sum(
            n
            for (dep, minute), n in self.requests.items()
            if dep == deployment_id and start <= minute < end
        )


async def read_demand(
    deployment_ids: Sequence[int], since: datetime, db: Database
) -> DemandCells:
    """The requests of each deployment's market minute cells starting at or
    after ``since`` — one query for every formula offer of a run. A
    provider's own requests to its own offers are not demand (SP1-c: they
    would let it raise its formula price with its own traffic): each cell's
    ``own_requests`` is taken away, and the platform's synthetic probes'
    cells are never read."""
    if not deployment_ids:
        return DemandCells({})
    rows = (
        await PerfRollup.objects.using(db)
        .filter(
            grain=Grain.MARKET,
            bucket=RollupBucket.MINUTE,
            deployment_id__in=sorted(set(deployment_ids)),
            bucket_start__gte=since,
            probe=False,
        )
        .values("deployment_id", "bucket_start", "requests", "own_requests")
        .all()
    )
    found: dict[tuple[int, datetime], int] = {}
    for row in rows:
        key = (row["deployment_id"], row["bucket_start"])
        found[key] = found.get(key, 0) + row["requests"] - row["own_requests"]
    return DemandCells(found)


def _asks(
    row: SpotCurrent | None, pending: Sequence[SpotAsk], now: datetime
) -> tuple[SpotAsk | None, SpotAsk | None]:
    """The ask in force at ``now`` (the current tick, or the last announced
    one taken effect by then, unexpired) and the last posted."""
    if row is None:
        return None, None
    chosen = current_ask(row)
    for ask in pending:
        if ask.prices.effective_at <= now:
            chosen = ask
    in_force = chosen if chosen.expires_at > now else None
    latest = pending[-1] if pending else current_ask(row)
    return in_force, latest


# ── One offer ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Decided:
    """What the job decided for one offer under its lock: nothing (``key``
    empty), or a tick to post."""

    key: str = ""
    prices: Mapping[str, Decimal] | None = None
    ttl: timedelta | None = None
    effective_at: datetime | None = None
    index_ewma: Decimal | None = None
    stale: bool = False


async def _decide_schedule(
    policy: SpotPolicy,
    in_force: SpotAsk | None,
    latest: SpotAsk | None,
    now: datetime,
    db: Database,
) -> Decided:
    if policy.schedule_window_id is None or policy.schedule_prices is None:
        return Decided()
    window = await schedule_window(policy.schedule_window_id, now, db)
    post = schedule_post(
        window,
        schedule_of(policy.schedule_window_id, policy.schedule_prices),
        policy.id,
        in_force,
        latest,
        now,
        policy.increase_notice,
    )
    if post is None:
        return Decided()
    return Decided(
        post.key,
        post.prices,
        post.expires_at - post.effective_at,
        post.effective_at if post.effective_at > now else None,
    )


async def _decide_formula(
    policy: SpotPolicy,
    spec: FormulaSpec,
    facts: OfferFacts,
    latest: SpotAsk | None,
    now: datetime,
    demand: DemandCells,
    unfolded_since: datetime | None,
    db: Database,
) -> Decided:
    # The demand read ends where every minute cell is complete: at the
    # oldest attempt the rollup has not folded, never at the wall clock (a
    # minute still being folded would read low).
    end = folded_end(now, unfolded_since)
    key = formula_key(policy.id, period_index(now, spec.period))
    done = (
        await SpotTick.objects.using(db)
        .filter(idempotency_key=f"{policy.offer_id}:{key}")
        .first()
    )
    if done is not None or facts.deployment_id is None:
        return Decided()
    if index_stale(unfolded_since, now, spec.period):
        return Decided(key, stale=True)
    # The step is measured from the latest ask still in force, whatever
    # policy posted it (the verb's I3); the smoothed index carries over only
    # from this policy's own ticks.
    previous = (
        latest
        if latest is not None
        and (latest.expires_at > now or latest.prices.effective_at > now)
        else None
    )
    previous_ewma: Decimal | None = None
    if latest is not None and latest.policy_id == policy.id:
        tick = (
            await SpotTick.objects.using(db)
            .filter(id=latest.prices.tick_id)
            .values("index_ewma")
            .first()
        )
        previous_ewma = None if tick is None else tick["index_ewma"]
    requests = demand.over(facts.deployment_id, end - spec.period, end)
    computed = formula_tick(
        spec,
        {m: Decimal(v) for m, v in policy.floor.items()},
        {m: Decimal(v) for m, v in policy.ceiling.items()},
        policy.max_step_bps,
        previous,
        previous_ewma,
        requests,
    )
    return Decided(
        key,
        computed.prices,
        formula_ttl(spec, policy.default_ttl),
        None,
        quantize_for_ledger(computed.smoothed),
    )


async def _tick_offer(
    policy_id: int,
    offer_id: int,
    facts: OfferFacts,
    demand: DemandCells,
    unfolded_since: datetime | None,
    at: datetime | None,
    db: Database,
) -> tuple[SpotMode | None, Decided, bool]:
    """Decide and post one offer's tick under its lock; (the mode, what was
    decided, whether the post was a replay). Raises the verb's refusals."""
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer_id)
        now = at if at is not None else await spot_now(offer_id, db)
        policy = (
            await SpotPolicy.objects.using(db)
            .filter(offer_id=offer_id)
            .current(now)
            .first()
        )
        # Re-read under the lock: replaced, ended or suspended since the run
        # listed it means the job has nothing to post for it.
        if policy is None or policy.id != policy_id or policy.suspended:
            return None, Decided(), False
        row = await SpotCurrent.objects.using(db).filter(offer_id=offer_id).first()
        pending = (
            () if row is None else (await pending_asks([row], db)).get(offer_id, ())
        )
        in_force, latest = _asks(row, pending, now)
        if policy.mode is SpotMode.SCHEDULE:
            decided = await _decide_schedule(policy, in_force, latest, now, db)
        elif policy.mode is SpotMode.FORMULA and policy.formula is not None:
            decided = await _decide_formula(
                policy,
                formula_of(policy.formula),
                facts,
                latest,
                now,
                demand,
                unfolded_since,
                db,
            )
        else:
            return None, Decided(), False
        if not decided.key or decided.stale or decided.prices is None:
            return policy.mode, decided, False
        posted = await post_tick_held(
            offer_id,
            decided.prices,
            provider_prices=None,
            ttl=decided.ttl,
            source=policy.mode,
            key=decided.key,
            by=None,
            now=now,
            db=db,
            effective_at=decided.effective_at,
            index_ewma=decided.index_ewma,
        )
        return policy.mode, decided, posted.replayed


async def announce_refusal(
    refusal: Refusal, provider_org_id: int, at: datetime, db: Database
) -> None:
    """``spot.tick_refused`` to the provider organization's endpoints, once
    per offer and tick key."""
    data: dict[str, JSONValue] = {
        "offer_id": refusal.offer_id,
        "mode": refusal.mode.value,
        "tick_key": refusal.key,
        "reason": refusal.reason,
        "detail": refusal.detail,
        "at": at.isoformat(),
    }
    await emit(
        org_owner(provider_org_id),
        SPOT_TICK_REFUSED,
        data,
        event_id=f"spot-refused:{refusal.offer_id}:{refusal.key}",
        db=db,
    )


# ── The run ──────────────────────────────────────────────────────────────────


async def run_spot_jobs(db: Database, at: datetime | None = None) -> SpotJobRun:
    """Post every schedule and formula tick due now (module docstring).
    ``at`` states the instant instead of the platform's clock at each lock
    (:func:`~services.marketplace.spot.spot_now`; a test's — the job never
    passes one)."""
    listed_at = at if at is not None else utc_now()
    policies = await _job_policies(listed_at, db)
    run = SpotJobRun()
    if not policies:
        return run
    # Only offers on sale are priced: a paused or retired listing's, or an
    # ended offer's, would only be refused (and the refusal announced) every
    # period.
    selling = await offers_on_sale([p.offer_id for p in policies], listed_at, None, db)
    policies = [p for p in policies if p.offer_id in selling]
    if not policies:
        return run
    facts = await _offer_facts([p.offer_id for p in policies], db)
    formulas = {
        p.offer_id: formula_of(p.formula)
        for p in policies
        if p.mode is SpotMode.FORMULA and p.formula is not None
    }
    demand = DemandCells({})
    unfolded_since: datetime | None = None
    if formulas:
        longest = max(spec.period for spec in formulas.values())
        unfolded_since = await oldest_unfolded(TIMING_WATERMARK, AttemptTiming, db)
        demand = await read_demand(
            [d for oid in formulas if (d := facts[oid].deployment_id) is not None],
            folded_end(listed_at, unfolded_since) - longest - MINUTE,
            db,
        )
    for policy in policies:
        offer = facts.get(policy.offer_id)
        if offer is None:
            continue
        refusal: Refusal | None = None
        mode: SpotMode | None = None
        decided = Decided()
        replayed = False
        try:
            mode, decided, replayed = await _tick_offer(
                policy.id, policy.offer_id, offer, demand, unfolded_since, at, db
            )
        except SpotTooSoon as exc:
            refusal = Refusal(
                policy.offer_id, policy.mode, "", "too_soon", str(exc.detail)
            )
        except (SpotRefused, SpotConflict, MarketNotFound) as exc:
            refusal = Refusal(
                policy.offer_id,
                policy.mode,
                "",
                "conflict" if isinstance(exc, SpotConflict) else "refused",
                str(exc),
            )
        if refusal is not None:
            # The key is the one the job meant to post (the decision is
            # replayed: the same instant decides the same).
            key = await _meant_key(policy, at, db)
            refusal = Refusal(
                refusal.offer_id, refusal.mode, key, refusal.reason, refusal.detail
            )
        elif mode is not None and decided.stale:
            refusal = Refusal(
                policy.offer_id,
                mode,
                decided.key,
                "index_stale",
                "the analytics the formula reads are more than "
                "two periods behind; no tick is posted this period",
            )
        if refusal is not None:
            run.refusals.append(refusal)
            JOB_TICKS.inc_tuple((refusal.mode.value, refusal.reason))
            await announce_refusal(refusal, offer.provider_org_id, listed_at, db)
            logger.warning(
                "spot job: offer {offer} ({mode}) tick {key} not posted: {why}",
                offer=refusal.offer_id,
                mode=refusal.mode.value,
                key=refusal.key,
                why=refusal.detail,
            )
            continue
        if mode is None or not decided.key:
            continue
        if replayed:
            run.replayed += 1
            JOB_TICKS.inc_tuple((mode.value, "replayed"))
        else:
            run.posted += 1
            JOB_TICKS.inc_tuple((mode.value, "posted"))
    return run


async def _meant_key(policy: SpotPolicy, at: datetime | None, db: Database) -> str:
    """The key of the tick the job meant to post for ``policy`` when the
    verb refused it — decided again, outside the rolled-back transaction
    (a key names a refusal once per tick meant)."""
    now = at if at is not None else utc_now()
    if policy.mode is SpotMode.FORMULA and policy.formula is not None:
        return formula_key(
            policy.id, period_index(now, formula_of(policy.formula).period)
        )
    minute = utc_truncate(now, TruncUnit.MINUTE)
    if policy.schedule_window_id is not None and policy.schedule_prices is not None:
        row = (
            await SpotCurrent.objects.using(db).filter(offer_id=policy.offer_id).first()
        )
        pending = (
            ()
            if row is None
            else (await pending_asks([row], db)).get(policy.offer_id, ())
        )
        in_force, latest = _asks(row, pending, now)
        decided = await _decide_schedule(policy, in_force, latest, now, db)
        if decided.key:
            return decided.key
    return f"sched:{policy.id}:{math.floor(minute.timestamp())}"


for _cls in (OfferFacts, Refusal, SpotJobRun, DemandCells, Decided):
    pin_class(_cls)
