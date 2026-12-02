"""The spot market as a market: its numbers, its history, and its manipulation
signals — the read side of SP1-6, and the one writer of the daily summaries.

**Market numbers** (:func:`market_fold`), per model over a window, from the
analytics' rollup rows only (never the facts):

* clearing price per metric — the list amount of the sales priced at a spot
  ask over their billed quantity (Σ ask·qty / Σ qty, ``market`` grain,
  exact, per canonical unit);
* best ask per metric — the lowest ask in force now among the model's spot
  offers (:func:`current_asks`), per canonical unit;
* bid distribution — the per-request bids and the per-unit bids per metric
  the model's route decisions stated (``demand`` grain sketches; nanos);
* spread per metric — the median per-unit bid less the best ask;
* fill rate — routed / (routed + refused on price);
* unfilled demand — how many accepts their price caps refused and the sum
  and distribution of the least each would have cost.

The operator reads them exact (:mod:`services.marketplace.spot_market_api`,
``analytics.inspect``); the public reads asks and their history (posted
prices: no k-anonymity applies) and the demand side only through the
disclosure authority (:meth:`~services.marketplace.analytics_disclosure.
KAnonymity.publishes_demand`: at least ``k`` organizations and the floor of
decisions, over completed hours; percentiles, rates and bands, never an
exact count) — and only offers on sale (an active listing, the offer's span:
:func:`~services.marketplace.market.offers_on_sale`, the one authority an
ask is disclosed by — the operator's view too) that an anonymous viewer may
be shown (no allow rule,
:func:`~services.marketplace.policy.may_disclose_anonymously`).

**Daily summaries** (:class:`~services.marketplace.models.SpotTickDaily`):
:func:`daily_summary` is a pure function of an offer's ticks and a day — the
tick rule (in force at t: the highest seq taken effect by t, unexpired,
under the policy in force) evaluated between every instant it can change
— and :func:`compact_days` the job that writes one row per (offer, UTC day)
once the day has ended, from the ticks still kept (90 days after expiry;
the job runs every minute and reads the last :data:`COMPACT_DAYS` days, so
a day is summarised long before its ticks are swept). A row is written once
(``ON CONFLICT DO NOTHING``): a rerun writes nothing twice.

**Manipulation signals** (spec §10), internal only, never an automated
action — the operator decides (:func:`~services.marketplace.spot.
suspend_spot`):

* bait (:func:`bait_of`): per offer over the last hour, the mean ask its
  accepted requests were sold at against the time-weighted average ask it
  posted — an offer that posts low while idle and high as buyers arrive
  sells above its own average (``bait_bps``); and asks withdrawn before any
  fill (a tick replaced by a higher one within :data:`WITHDRAWN_WITHIN`
  that sold nothing) — named only as a habit, at least
  :data:`WITHDRAWN_MIN` and :data:`WITHDRAWN_SHARE` of its rises;
* collusion (:func:`collusion_pairs`): per model, pairs of distinct
  providers whose asks moved in the same direction in the same minute in at
  least :data:`COLLUSION_MIN_CO_MOVES` minutes and for at least
  :data:`COLLUSION_SHARE` of the rarer mover's moves.

Only the provider's own moves are read (``push`` ticks): a schedule's or a
formula's tick is the platform's decision — two formula offers on one
demand index move together by construction, and a formula prices high
exactly when sales happen. The thresholds are a first reading, not tuned
on recorded traffic: they name offers for the operator to look at, never
act. Both feed the operator's spot view and the doctor's ``marketplace.
spot_signals`` (a WARN naming what it found).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.immortal import pin_class
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.pricing import LEDGER_SCALE, PRICING_CONTEXT
from hyperdjango.sketch import COST_NANO, ExpHistogram
from hyperdjango.telemetry.metrics import Counter
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import (
    WITHHELD,
    KAnonymity,
    count_band,
    disclosed_rate,
)
from services.marketplace.analytics_read import (
    Window,
    covering,
    quantiles_json,
    ratio_text,
    window_json,
)
from services.marketplace.market import (
    MarketNotFound,
    canonical_per,
    load_offer_cards,
    offers_on_sale,
    rules_in_force,
)
from services.marketplace.models import (
    SPOT_MAX_TTL,
    CatalogModel,
    Grain,
    Listing,
    Offer,
    PerfRollup,
    PriceParty,
    Provider,
    RequestSnapshot,
    SpotCurrent,
    SpotMode,
    SpotPolicy,
    SpotTick,
    SpotTickDaily,
)
from services.marketplace.policy import may_disclose_anonymously
from services.marketplace.rollups import decode_sketches
from services.marketplace.spot_ask import decimal_pairs

DAY = timedelta(days=1)

COMPACT_DAYS = 7
"""How many ended days back the compaction job looks for days not yet
summarised."""

COMPACT_PER_RUN = 500
"""The most (offer, day) summaries one run writes."""

HISTORY_DAYS = 30
"""How many days of daily summaries the public page shows."""

SIGNAL_WINDOW = timedelta(hours=1)
"""The window the manipulation signals read."""

SIGNAL_MAX_TICKS = 200_000
"""The most ticks one signals read loads (refused past it, never cut)."""

BAIT_BPS = 1000
"""A bait score (accepted asks above the time-weighted average) at or past
this many basis points is named."""

BAIT_MIN_SALES = 5
"""The fewest spot sales of an offer in the window its bait score needs."""

WITHDRAWN_WITHIN = timedelta(minutes=10)
"""A tick replaced by a higher one within this, having sold nothing, is an
ask withdrawn before any fill."""

WITHDRAWN_MIN = 3
"""The fewest asks withdrawn before a fill in the window that name an offer —
one rise on a rising cost index is a provider re-pricing, not a pattern."""

WITHDRAWN_SHARE = Fraction(1, 3)
"""The least share of an offer's rises in the window its withdrawn asks must
be to name it."""

COLLUSION_MIN_CO_MOVES = 5
COLLUSION_SHARE = Fraction(4, 5)
SHOWN = 20

NANO = Decimal(1_000_000_000)
MAX_MARKET_ROWS = 200_000
"""The most rollup rows one market read loads per grain and covering part."""

DAILY_WRITTEN = Counter(
    "hyperdjango_marketplace_spot_daily_written_total",
    "Daily spot summaries (one per offer and UTC day) written by the compaction job",
)


class SignalsTooLarge(ValueError):
    """A signals read that would load more than :data:`SIGNAL_MAX_TICKS`
    ticks — refused, never cut (503 where it reaches a response; the
    operator's view answers the model's numbers beside it, the doctor warns)."""


register_exception_status(SignalsTooLarge, 503, safe_detail=True)


# ── The tick rule over a span ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TickRow:
    """What the tick rule reads of one tick — and who posted it (``source``:
    the provider's ``push``, or the platform's ``schedule`` / ``formula``,
    which the manipulation signals never read as the provider's move)."""

    id: int
    seq: int
    policy_id: int
    effective_at: datetime
    expires_at: datetime
    prices: tuple[tuple[str, Decimal], ...]
    source: SpotMode = SpotMode.PUSH


@dataclass(frozen=True, slots=True)
class PolicySpan:
    """When one spot policy (by id) held, and whether it was suspended (no
    tick is in force under a suspended policy)."""

    id: int
    valid_from: datetime
    valid_until: datetime | None
    suspended: bool = False

    def holds_at(self, at: datetime) -> bool:
        return self.valid_from <= at and (
            self.valid_until is None or at < self.valid_until
        )


def in_force(
    ticks: Sequence[TickRow], policies: Sequence[PolicySpan], at: datetime
) -> TickRow | None:
    """The tick in force at ``at``: the highest seq taken effect by then,
    unless it expired or was posted under another policy than the one in
    force (or under a suspended one)."""
    top: TickRow | None = None
    for tick in ticks:
        if tick.effective_at <= at and (top is None or tick.seq > top.seq):
            top = tick
    if top is None or at >= top.expires_at:
        return None
    for policy in policies:
        if policy.holds_at(at):
            if policy.id == top.policy_id and not policy.suspended:
                return top
            return None
    return None


@dataclass(frozen=True, slots=True)
class Segment:
    """A stretch ``[start, end)`` over which one tick is in force."""

    start: datetime
    end: datetime
    tick: TickRow


def segments(
    ticks: Sequence[TickRow],
    policies: Sequence[PolicySpan],
    start: datetime,
    end: datetime,
) -> list[Segment]:
    """The stretches of ``[start, end)`` an ask was in force, each with its
    tick — the rule evaluated at every instant it can change (a tick taking
    effect or expiring, a policy starting or ending), constant between."""
    cuts = {start, end}
    for tick in ticks:
        cuts.add(tick.effective_at)
        cuts.add(tick.expires_at)
    for policy in policies:
        cuts.add(policy.valid_from)
        if policy.valid_until is not None:
            cuts.add(policy.valid_until)
    points = sorted(c for c in cuts if start <= c <= end)
    out: list[Segment] = []
    for a, b in zip(points, points[1:], strict=False):
        tick = in_force(ticks, policies, a)
        if tick is None:
            continue
        if out and out[-1].tick.id == tick.id and out[-1].end == a:
            out[-1] = Segment(out[-1].start, b, tick)
        else:
            out.append(Segment(a, b, tick))
    return out


def seconds_of(delta: timedelta) -> Fraction:
    """``delta`` in seconds, exactly."""
    return Fraction(delta.days * 86_400 + delta.seconds) + Fraction(
        delta.microseconds, 1_000_000
    )


def amount_text(value: Fraction | Decimal) -> str:
    """An amount as a plain decimal string at the ledger's scale — a ratio
    (an average, a price per canonical unit) rounded there once, half-even,
    in the pricing context."""
    amount = (
        PRICING_CONTEXT.divide(Decimal(value.numerator), Decimal(value.denominator))
        if isinstance(value, Fraction)
        else value
    )
    quantized = amount.quantize(
        Decimal(1).scaleb(-LEDGER_SCALE), context=PRICING_CONTEXT
    )
    return format(quantized.normalize(PRICING_CONTEXT), "f")


@dataclass(frozen=True, slots=True)
class MetricDay:
    """One metric's asks over a span: open, high, low, close and the
    time-weighted average (exact decimal strings)."""

    open: str
    high: str
    low: str
    close: str
    twap: str

    def to_json(self) -> dict[str, str]:
        return {
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "twap": self.twap,
        }


@dataclass(frozen=True, slots=True)
class SpanSummary:
    """What :func:`daily_summary` found: the ticks that took effect in the
    span, the whole seconds any ask was in force, and each metric's day."""

    ticks: int
    covered_seconds: int
    metrics: Mapping[str, MetricDay]


def daily_summary(
    ticks: Sequence[TickRow],
    policies: Sequence[PolicySpan],
    start: datetime,
    end: datetime,
) -> SpanSummary:
    """The asks of ``[start, end)`` summarised (module docstring). Pure.
    ``ticks`` must hold every tick that may be in force in the span — those
    taken effect since ``2 × SPOT_MAX_TTL`` before it (an earlier one has
    expired before it begins, whatever its seq)."""
    parts = segments(ticks, policies, start, end)
    taken = sum(1 for t in ticks if start <= t.effective_at < end)
    covered = sum((seconds_of(p.end - p.start) for p in parts), Fraction(0))
    metrics: dict[str, MetricDay] = {}
    codes = sorted({code for p in parts for code, _a in p.tick.prices})
    for code in codes:
        seen = [(p, amount) for p in parts for c, amount in p.tick.prices if c == code]
        weight = sum((seconds_of(p.end - p.start) for p, _a in seen), Fraction(0))
        weighted = sum(
            (Fraction(a) * seconds_of(p.end - p.start) for p, a in seen), Fraction(0)
        )
        amounts = [a for _p, a in seen]
        metrics[code] = MetricDay(
            amount_text(seen[0][1]),
            amount_text(max(amounts)),
            amount_text(min(amounts)),
            amount_text(seen[-1][1]),
            amount_text(weighted / weight),
        )
    return SpanSummary(taken, math.floor(covered), metrics)


def tick_row(tick: SpotTick) -> TickRow:
    return TickRow(
        tick.id,
        tick.seq,
        tick.policy_id,
        tick.effective_at,
        tick.expires_at,
        decimal_pairs(tick.prices),
        tick.source,
    )


def policy_span(policy: SpotPolicy) -> PolicySpan:
    return PolicySpan(
        policy.id, policy.valid_from, policy.valid_until, policy.suspended
    )


# ── Compaction ───────────────────────────────────────────────────────────────


async def ticks_for(
    offer_ids: Sequence[int], start: datetime, end: datetime, db: Database
) -> dict[int, list[TickRow]]:
    """Every tick of ``offer_ids`` that may be in force in ``[start, end)``."""
    rows = (
        await SpotTick.objects.using(db)
        .filter(
            offer_id__in=sorted(set(offer_ids)),
            effective_at__gte=start - 2 * SPOT_MAX_TTL,
            effective_at__lt=end,
        )
        .order_by("offer_id", "seq")
        .all()
    )
    out: dict[int, list[TickRow]] = {}
    for tick in rows:
        out.setdefault(tick.offer_id, []).append(tick_row(tick))
    return out


async def policies_for(
    offer_ids: Sequence[int], start: datetime, end: datetime, db: Database
) -> dict[int, list[PolicySpan]]:
    """The spot policies of ``offer_ids`` that held at some instant a tick
    in force in ``[start, end)`` could have been posted under."""
    rows = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id__in=sorted(set(offer_ids)), valid_from__lt=end)
        .filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=start - 2 * SPOT_MAX_TTL)
        )
        .order_by("offer_id", "valid_from")
        .all()
    )
    out: dict[int, list[PolicySpan]] = {}
    for policy in rows:
        out.setdefault(policy.offer_id, []).append(policy_span(policy))
    return out


@dataclass(frozen=True, slots=True)
class OfferPlace:
    """Where an offer sits in the market (what a summary is filed under)."""

    offer_id: int
    listing_id: int
    provider_id: int
    model_id: int


async def offer_places(offer_ids: Sequence[int], db: Database) -> dict[int, OfferPlace]:
    offers = await Offer.objects.using(db).filter(id__in=sorted(set(offer_ids))).all()
    listings = {
        row.id: row
        for row in await Listing.objects.using(db)
        .filter(id__in=sorted({o.listing_id for o in offers}))
        .all()
    }
    return {
        o.id: OfferPlace(
            o.id,
            o.listing_id,
            listings[o.listing_id].provider_id,
            listings[o.listing_id].model_id,
        )
        for o in offers
        if o.listing_id in listings
    }


@dataclass(frozen=True, slots=True)
class CompactionRun:
    """What one compaction run wrote, and the days it wrote for."""

    written: int
    days: tuple[datetime, ...]


async def compact_days(db: Database, now: datetime | None = None) -> CompactionRun:
    """Summarise every (offer, UTC day) of the last :data:`COMPACT_DAYS`
    ended days that had an ask and has no summary yet — at most
    :data:`COMPACT_PER_RUN` a run (the next run continues). ``now`` states
    the instant (a test's); else the platform's, the clock spot ticks are
    written on."""
    at = now if now is not None else utc_now()
    today = utc_truncate(at, TruncUnit.DAY)
    written = 0
    days: list[datetime] = []
    for back in range(COMPACT_DAYS, 0, -1):
        start = today - back * DAY
        end = start + DAY
        budget = COMPACT_PER_RUN - written
        if budget <= 0:
            break
        candidates = await db.query(
            "SELECT DISTINCT t.offer_id FROM mkt_spot_ticks t "
            "WHERE t.effective_at < $2 AND t.expires_at > $1 "
            "AND NOT EXISTS (SELECT 1 FROM mkt_spot_daily d "
            "WHERE d.offer_id = t.offer_id AND d.day_start = $1) "
            "ORDER BY t.offer_id LIMIT $3",
            start,
            end,
            budget,
        )
        offer_ids = [int(row["offer_id"]) for row in candidates]
        if not offer_ids:
            continue
        places = await offer_places(offer_ids, db)
        ticks = await ticks_for(offer_ids, start, end, db)
        policies = await policies_for(offer_ids, start, end, db)
        currencies = {
            p.id: p.currency
            for p in await SpotPolicy.objects.using(db)
            .filter(offer_id__in=offer_ids)
            .all()
        }
        rows: list[SpotTickDaily] = []
        for offer_id in offer_ids:
            place = places.get(offer_id)
            held = ticks.get(offer_id, [])
            if place is None or not held:
                continue
            summary = daily_summary(held, policies.get(offer_id, []), start, end)
            rows.append(
                SpotTickDaily(
                    offer_id=offer_id,
                    listing_id=place.listing_id,
                    provider_id=place.provider_id,
                    model_id=place.model_id,
                    day_start=start,
                    currency=currencies.get(held[-1].policy_id, ""),
                    ticks=summary.ticks,
                    covered_seconds=summary.covered_seconds,
                    ohlc={code: day.to_json() for code, day in summary.metrics.items()},
                )
            )
        inserted = await insert_new_rows(
            SpotTickDaily, rows, conflict=("offer_id", "day_start"), db=db
        )
        written += len(inserted)
        if inserted:
            DAILY_WRITTEN.inc(len(inserted))
        days.append(start)
    if written:
        logger.info("spot daily: {n} summaries written", n=written)
    return CompactionRun(written, tuple(days))


def daily_json(row: SpotTickDaily) -> dict[str, JSONValue]:
    return {
        "offer_id": row.offer_id,
        "day": row.day_start.date().isoformat(),
        "currency": row.currency,
        "ticks": row.ticks,
        "covered_seconds": row.covered_seconds,
        "metrics": {code: dict(day) for code, day in row.ohlc.items()},
    }


# ── Asks now ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OfferAsk:
    """One offer's ask in force now: its prices as posted (per the card's
    unit, ``units``) and per canonical unit of each metric."""

    place: OfferPlace
    seq: int
    effective_at: datetime
    expires_at: datetime
    currency: str
    posted: tuple[tuple[str, Decimal], ...]
    per_canonical: tuple[tuple[str, Fraction], ...]
    units: tuple[tuple[str, str], ...]

    def to_json(self, provider_slug: str) -> dict[str, JSONValue]:
        canonical = dict(self.per_canonical)
        units = dict(self.units)
        return {
            "offer_id": self.place.offer_id,
            "listing_id": self.place.listing_id,
            "provider": provider_slug,
            "seq": self.seq,
            "effective_at": self.effective_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "currency": self.currency,
            "metrics": {
                code: {
                    "ask": amount_text(amount),
                    "per": units.get(code, ""),
                    "per_canonical_unit": amount_text(canonical[code])
                    if code in canonical
                    else None,
                }
                for code, amount in self.posted
            },
        }


async def current_asks(
    model_id: int, now: datetime, db: Database, *, public: bool
) -> list[OfferAsk]:
    """The asks in force at ``now`` of ``model_id``'s spot offers on sale
    (:func:`~services.marketplace.market.offers_on_sale`) — only the offers
    an anonymous viewer may see when ``public`` (no allow rule)."""
    policies = (
        await SpotPolicy.objects.using(db).filter(suspended=False).current(now).all()
    )
    by_offer = {p.offer_id: p for p in policies}
    if not by_offer:
        return []
    places = {
        oid: place
        for oid, place in (await offer_places(sorted(by_offer), db)).items()
        if place.model_id == model_id
    }
    # An ask nobody can buy is shown to nobody: a draft, in-review, paused
    # or retired listing's, or one of an offer no longer on sale.
    selling = await offers_on_sale(sorted(places), now, None, db)
    places = {oid: place for oid, place in places.items() if oid in selling}
    if public and places:
        rules = await rules_in_force(sorted(places), now, db)
        places = {
            oid: place
            for oid, place in places.items()
            if may_disclose_anonymously(rules.get(oid, []))
        }
    if not places:
        return []
    currents = (
        await SpotCurrent.objects.using(db).filter(offer_id__in=sorted(places)).all()
    )
    wanted: set[int] = set()
    for row in currents:
        wanted.add(row.tick_id)
        wanted.update(row.pending_tick_ids)
    ticks_now = {
        tick.id: tick
        for tick in await SpotTick.objects.using(db).filter(id__in=sorted(wanted)).all()
    }
    cards = await load_offer_cards(sorted(places), db)
    out: list[OfferAsk] = []
    for row in currents:
        policy = by_offer[row.offer_id]
        held = [
            tick_row(ticks_now[tid])
            for tid in (row.tick_id, *row.pending_tick_ids)
            if tid in ticks_now
        ]
        tick = in_force(held, [policy_span(policy)], now)
        if tick is None:
            continue
        offer_cards = cards.get(row.offer_id)
        per: dict[str, Fraction] = {}
        units: dict[str, str] = {}
        if offer_cards is not None and offer_cards.cards:
            # One unit per metric on every card of a spot offer (checked when
            # its policy was set): the first card says it for all.
            card = offer_cards.cards[0]
            for code, amount in tick.prices:
                price = card.base.row(PriceParty.CUSTOMER, code)
                if price is not None:
                    per[code] = Fraction(amount) / Fraction(
                        canonical_per(price.per, price.unit)
                    )
                    units[code] = f"{amount_text(price.per)} {price.unit}"
        out.append(
            OfferAsk(
                places[row.offer_id],
                tick.seq,
                tick.effective_at,
                tick.expires_at,
                policy.currency,
                tick.prices,
                tuple(sorted(per.items())),
                tuple(sorted(units.items())),
            )
        )
    return sorted(out, key=lambda a: a.place.offer_id)


@dataclass(frozen=True, slots=True)
class BestAsk:
    """The lowest ask of one metric in one currency, per canonical unit,
    and the offer posting it."""

    amount: Fraction
    offer_id: int
    currency: str

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "per_canonical_unit": amount_text(self.amount),
            "offer_id": self.offer_id,
            "currency": self.currency,
        }


def best_asks(asks: Sequence[OfferAsk]) -> dict[str, BestAsk]:
    """Per metric (``metric@CUR`` for a currency other than USD): the lowest
    ask per canonical unit. Pure."""
    best: dict[str, BestAsk] = {}
    for ask in asks:
        for code, amount in ask.per_canonical:
            key = code if ask.currency == "USD" else f"{code}@{ask.currency}"
            held = best.get(key)
            if held is None or amount < held.amount:
                best[key] = BestAsk(amount, ask.place.offer_id, ask.currency)
    return best


# ── Market numbers from the rollups ──────────────────────────────────────────


@dataclass(slots=True)
class MarketFold:
    """A model's spot numbers over a window, folded from its rollup rows."""

    spot_list: dict[str, Decimal] = field(default_factory=dict)
    spot_qty: dict[str, Decimal] = field(default_factory=dict)
    decisions: int = 0
    routed: int = 0
    refused_price: int = 0
    orgs: set[int] = field(default_factory=set)
    h_bid_request: ExpHistogram = field(default_factory=lambda: ExpHistogram(COST_NANO))
    h_bid_unit: dict[str, ExpHistogram] = field(default_factory=dict)
    unfilled_amount: Decimal = Decimal(0)
    h_unfilled: ExpHistogram = field(default_factory=lambda: ExpHistogram(COST_NANO))

    def clearing(self) -> dict[str, Fraction]:
        """Σ ask·qty / Σ qty per metric, exact (metrics sold a quantity)."""
        return {
            code: Fraction(self.spot_list.get(code, Decimal(0))) / Fraction(qty)
            for code, qty in sorted(self.spot_qty.items())
            if qty > 0
        }

    def median_unit_bid(self, code: str) -> Fraction | None:
        h = self.h_bid_unit.get(code)
        if h is None or not h.count:
            return None
        found = h.quantile(Fraction(1, 2))
        return None if found is None else Fraction(found) / Fraction(NANO)


def _add(target: dict[str, Decimal], stored: Mapping[str, str]) -> None:
    for code, text in stored.items():
        target[code] = PRICING_CONTEXT.add(target.get(code, Decimal(0)), Decimal(text))


_MARKET_COLUMNS = ("spot_list_by_dim", "spot_qty_by_dim")
_DEMAND_COLUMNS = (
    "orgs",
    "decisions",
    "routed",
    "refused_price",
    "h_bid_request",
    "h_bid_unit",
    "unfilled_amount",
    "h_unfilled",
)


async def market_fold(model_id: int, window: Window, db: Database) -> MarketFold:
    """``model_id``'s spot numbers over ``window`` (hour buckets, read at the
    coarsest buckets that tile it) — the market grain's spot sums and the
    demand grain's decisions."""
    fold = MarketFold()
    for part in covering(window):
        base = PerfRollup.objects.using(db).filter(
            bucket=part.bucket,
            model_id=model_id,
            bucket_start__gte=part.start,
            bucket_start__lt=part.end,
        )
        for row in (
            await base.filter(grain=Grain.MARKET, probe=False)
            .only(*_MARKET_COLUMNS)
            .limit(MAX_MARKET_ROWS)
            .all()
        ):
            _add(fold.spot_list, row.spot_list_by_dim)
            _add(fold.spot_qty, row.spot_qty_by_dim)
        for row in (
            await base.filter(grain=Grain.DEMAND)
            .only(*_DEMAND_COLUMNS)
            .limit(MAX_MARKET_ROWS)
            .all()
        ):
            fold.decisions += row.decisions
            fold.routed += row.routed
            fold.refused_price += row.refused_price
            fold.orgs.update(row.orgs)
            if row.h_bid_request is not None:
                fold.h_bid_request.merge(row.h_bid_request)
            for code, h in decode_sketches(row.h_bid_unit).items():
                held = fold.h_bid_unit.get(code)
                if held is None:
                    fold.h_bid_unit[code] = h
                else:
                    held.merge(h)
            fold.unfilled_amount = PRICING_CONTEXT.add(
                fold.unfilled_amount, row.unfilled_amount
            )
            if row.h_unfilled is not None:
                fold.h_unfilled.merge(row.h_unfilled)
    return fold


def nanos_json(h: ExpHistogram) -> dict[str, JSONValue]:
    """A nano sketch's percentiles as amounts (decimal strings), its count
    beside them."""
    out: dict[str, JSONValue] = {}
    for name, value in quantiles_json(h).items():
        if name != "count" and isinstance(value, int):
            out[name] = amount_text(Fraction(value) / Fraction(NANO))
        else:
            out[name] = value
    return out


def spreads(fold: MarketFold, best: Mapping[str, BestAsk]) -> dict[str, str]:
    """Per metric: the median per-unit bid less the best ask (per canonical
    unit, the buyer currency's)."""
    out: dict[str, str] = {}
    for code in sorted(fold.h_bid_unit):
        median = fold.median_unit_bid(code)
        ask = best.get(code)
        if median is not None and ask is not None:
            out[code] = amount_text(median - ask.amount)
    return out


def _bids_json(fold: MarketFold) -> dict[str, JSONValue]:
    return {
        "per_request": nanos_json(fold.h_bid_request),
        "per_unit": {
            code: nanos_json(h) for code, h in sorted(fold.h_bid_unit.items())
        },
    }


def market_json_exact(
    fold: MarketFold, best: Mapping[str, BestAsk], window: Window
) -> dict[str, JSONValue]:
    """The operator's numbers: exact."""
    return {
        "window": window_json(window),
        "clearing_price": {code: amount_text(v) for code, v in fold.clearing().items()},
        "best_ask": {key: b.to_json() for key, b in sorted(best.items())},
        "bids": _bids_json(fold),
        "spread": spreads(fold, best),
        "decisions": fold.decisions,
        "routed": fold.routed,
        "fill_rate": ratio_text(fold.routed, fold.routed + fold.refused_price),
        "unfilled": {
            "refused_on_price": fold.refused_price,
            "amount": amount_text(fold.unfilled_amount),
            "bands": nanos_json(fold.h_unfilled),
        },
        "organizations": len(fold.orgs),
    }


def market_json_public(
    fold: MarketFold, best: Mapping[str, BestAsk], k: KAnonymity
) -> dict[str, JSONValue]:
    """The public demand side: withheld unless the demand cells over the
    window pass the disclosure authority; then percentiles, a rate and
    bands — never an exact count."""
    if not k.publishes_demand(fold.orgs, fold.decisions):
        return dict(WITHHELD)
    return {
        "published": True,
        "bids": _bids_json(fold),
        "spread": spreads(fold, best),
        "fill_rate": disclosed_rate(fold.routed, fold.routed + fold.refused_price),
        "unfilled_decisions": count_band(fold.refused_price),
        "decisions": count_band(fold.decisions),
    }


# ── The public page ──────────────────────────────────────────────────────────


async def model_of(slug: str, db: Database) -> CatalogModel:
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    if model is None:
        raise MarketNotFound(f"model {slug} is not in the catalog")
    return model


async def provider_slugs(provider_ids: Sequence[int], db: Database) -> dict[int, str]:
    if not provider_ids:
        return {}
    rows = (
        await Provider.objects.using(db).filter(id__in=sorted(set(provider_ids))).all()
    )
    return {p.id: p.slug for p in rows}


async def public_history(
    model_id: int, now: datetime, db: Database
) -> list[dict[str, JSONValue]]:
    """The last :data:`HISTORY_DAYS` daily summaries of ``model_id``'s
    offers, each shown only when its offer was on sale that day (an active
    listing now, the offer's span meeting the day) and could be shown to an
    anonymous viewer at the end of it (its access rules then)."""
    since = utc_truncate(now, TruncUnit.DAY) - HISTORY_DAYS * DAY
    rows = (
        await SpotTickDaily.objects.using(db)
        .filter(model_id=model_id, day_start__gte=since)
        .order_by("day_start", "offer_id")
        .all()
    )
    by_day: dict[datetime, list[SpotTickDaily]] = {}
    for row in rows:
        by_day.setdefault(row.day_start, []).append(row)
    slugs = await provider_slugs([r.provider_id for r in rows], db)
    shown: list[dict[str, JSONValue]] = []
    for start, day_rows in sorted(by_day.items()):
        rules = await rules_in_force(
            [r.offer_id for r in day_rows], start + DAY - timedelta(microseconds=1), db
        )
        selling = await offers_on_sale(
            [r.offer_id for r in day_rows], start, start + DAY, db
        )
        for row in day_rows:
            if row.offer_id in selling and may_disclose_anonymously(
                rules.get(row.offer_id, [])
            ):
                shown.append(
                    {**daily_json(row), "provider": slugs.get(row.provider_id, "")}
                )
    return shown


async def public_spot(
    slug: str, now: datetime, k: KAnonymity, window: Window, db: Database
) -> dict[str, JSONValue]:
    """``/api/public/models/{slug}/spot``: the asks in force now of the
    model's public spot offers, the best ask per metric, the daily history,
    and the demand side as the disclosure authority allows."""
    model = await model_of(slug, db)
    asks = await current_asks(model.id, now, db, public=True)
    slugs = await provider_slugs([a.place.provider_id for a in asks], db)
    best = best_asks(asks)
    fold = await market_fold(model.id, window, db)
    return {
        "model": {"slug": model.slug, "family": model.family},
        "asks": [a.to_json(slugs.get(a.place.provider_id, "")) for a in asks],
        "best_ask": {key: b.to_json() for key, b in sorted(best.items())},
        "history": await public_history(model.id, now, db),
        "demand": {"window": window_json(window), **market_json_public(fold, best, k)},
        "disclosure": "Asks are the posted prices of publicly offered spot "
        "offers (offers sold to named customers are never shown); the demand "
        f"side is shown only when at least {k.k} organizations and "
        f"{k.min_requests} routing decisions stand behind it over completed "
        "hours, as percentiles, rates and bands.",
    }


# ── Manipulation signals ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BaitSignal:
    """One offer's bait reading over the window: its time-weighted average
    ask and the mean ask its accepted requests paid, per metric, the score
    in basis points (the largest over its metrics; ``None`` when no sale
    measures it or the provider moved no ask in the window — the platform's
    schedule and formula prices are not the provider's bait), its spot
    sales, the rises the provider pushed and the asks among them withdrawn
    before any fill."""

    offer_id: int
    provider_id: int
    model_id: int
    sales: int
    score_bps: int | None
    withdrawn: int
    twap: tuple[tuple[str, str], ...]
    sold_at: tuple[tuple[str, str], ...]
    rises: int = 0

    @property
    def baiting(self) -> bool:
        return (
            self.score_bps is not None
            and self.sales >= BAIT_MIN_SALES
            and self.score_bps >= BAIT_BPS
        )

    @property
    def withdrawing(self) -> bool:
        """Asks withdrawn before a fill as a habit, not once: at least
        :data:`WITHDRAWN_MIN` in the window and at least
        :data:`WITHDRAWN_SHARE` of the provider's rises."""
        return (
            self.withdrawn >= WITHDRAWN_MIN
            and Fraction(self.withdrawn) >= WITHDRAWN_SHARE * self.rises
        )

    @property
    def flagged(self) -> bool:
        return self.baiting or self.withdrawing

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "offer_id": self.offer_id,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "sales": self.sales,
            "bait_bps": self.score_bps,
            "rises": self.rises,
            "withdrawn_before_fill": self.withdrawn,
            "twap": dict(self.twap),
            "sold_at": dict(self.sold_at),
            "flagged": self.flagged,
        }


def _higher(before: TickRow, after: TickRow) -> bool:
    """Whether ``after`` asks more than ``before`` for some metric."""
    prior = dict(before.prices)
    return any(
        (was := prior.get(code)) is not None and amount > was
        for code, amount in after.prices
    )


def _pushed(tick: TickRow) -> bool:
    """Whether the provider posted ``tick`` (a move the signals read)."""
    return tick.source is SpotMode.PUSH


def bait_of(
    place: OfferPlace,
    ticks: Sequence[TickRow],
    policies: Sequence[PolicySpan],
    sales: Mapping[int, Sequence[Mapping[str, Decimal]]],
    start: datetime,
    end: datetime,
) -> BaitSignal:
    """One offer's :class:`BaitSignal` from its ticks, its policies and its
    spot sales in ``[start, end)`` (tick id → the ask of each sale). Only
    the provider's own moves count: a score needs a tick it pushed taking
    effect in the window, and a rise (a withdrawal) is one it pushed. Pure."""
    summary = daily_summary(ticks, policies, start, end)
    sold = [ask for tick_sales in sales.values() for ask in tick_sales]
    moved = any(_pushed(t) and start <= t.effective_at < end for t in ticks)
    score: int | None = None
    sold_at: dict[str, str] = {}
    for code, day in summary.metrics.items():
        paid = [Fraction(ask[code]) for ask in sold if code in ask]
        if not paid:
            continue
        mean = sum(paid, Fraction(0)) / len(paid)
        sold_at[code] = amount_text(mean)
        twap = Fraction(Decimal(day.twap))
        if moved and twap > 0:
            bps = math.floor((mean - twap) * 10_000 / twap)
            score = bps if score is None else max(score, bps)
    ordered = sorted(ticks, key=lambda t: t.seq)
    rises = [
        (before, after)
        for before, after in zip(ordered, ordered[1:], strict=False)
        if start <= before.effective_at < end
        and _pushed(after)
        and _higher(before, after)
    ]
    withdrawn = sum(
        1
        for before, after in rises
        if after.effective_at - before.effective_at <= WITHDRAWN_WITHIN
        and not sales.get(before.id)
    )
    return BaitSignal(
        place.offer_id,
        place.provider_id,
        place.model_id,
        len(sold),
        score,
        withdrawn,
        tuple(sorted((c, d.twap) for c, d in summary.metrics.items())),
        tuple(sorted(sold_at.items())),
        len(rises),
    )


@dataclass(frozen=True, slots=True)
class CollusionPair:
    """Two providers of one model whose asks moved together."""

    model_id: int
    provider_a: int
    provider_b: int
    co_moves: int
    moves_a: int
    moves_b: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "model_id": self.model_id,
            "providers": [self.provider_a, self.provider_b],
            "co_moves": self.co_moves,
            "moves": [self.moves_a, self.moves_b],
        }


def moves_by_minute(ticks: Sequence[TickRow], start: datetime) -> dict[datetime, int]:
    """Minute → the direction one offer's ask moved in it (+1 up, −1 down:
    the sign of the sum of its metrics' moves' signs; no move left out),
    for the ticks the provider pushed taking effect from ``start`` (a
    schedule's or a formula's tick is the platform's move: two formula
    offers following one demand index move together by construction).
    Pure."""
    ordered = sorted(ticks, key=lambda t: t.seq)
    out: dict[datetime, int] = {}
    for before, after in zip(ordered, ordered[1:], strict=False):
        if after.effective_at < start or not _pushed(after):
            continue
        prior = dict(before.prices)
        sign = 0
        for code, amount in after.prices:
            was = prior.get(code)
            if was is not None and amount != was:
                sign += 1 if amount > was else -1
        if sign:
            out[utc_truncate(after.effective_at, TruncUnit.MINUTE)] = (
                1 if sign > 0 else -1
            )
    return out


def collusion_pairs(
    moves: Mapping[tuple[int, int], Mapping[datetime, int]],
) -> list[CollusionPair]:
    """``moves`` keyed by (model, provider) — each provider's minutes and
    directions over its offers of the model — as the pairs of distinct
    providers past the thresholds (module docstring). Pure."""
    by_model: dict[int, dict[int, Mapping[datetime, int]]] = {}
    for (model_id, provider_id), minutes in moves.items():
        by_model.setdefault(model_id, {})[provider_id] = minutes
    out: list[CollusionPair] = []
    for model_id, providers in sorted(by_model.items()):
        ids = sorted(providers)
        for i, a in enumerate(ids):
            for b in ids[i + 1 :]:
                ma, mb = providers[a], providers[b]
                together = sum(1 for m, d in ma.items() if mb.get(m) == d)
                rarer = min(len(ma), len(mb))
                if (
                    together >= COLLUSION_MIN_CO_MOVES
                    and rarer
                    and Fraction(together, rarer) >= COLLUSION_SHARE
                ):
                    out.append(
                        CollusionPair(model_id, a, b, together, len(ma), len(mb))
                    )
    return out


@dataclass(frozen=True, slots=True)
class Signals:
    """The spot market's manipulation signals over one window."""

    start: datetime
    end: datetime
    bait: tuple[BaitSignal, ...]
    collusion: tuple[CollusionPair, ...]

    @property
    def flagged(self) -> list[BaitSignal]:
        return [b for b in self.bait if b.flagged]

    def to_json(self) -> dict[str, JSONValue]:
        flagged = self.flagged
        return {
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
            "bait": [b.to_json() for b in flagged[:SHOWN]],
            "bait_flagged": len(flagged),
            "offers_read": len(self.bait),
            "collusion": [p.to_json() for p in self.collusion[:SHOWN]],
        }


async def window_ticks(
    start: datetime, end: datetime, db: Database, limit: int = SIGNAL_MAX_TICKS
) -> dict[int, list[TickRow]]:
    """Every tick the tick rule reads over ``[start, end)``, by offer, in seq
    order: the ticks taking effect in the window and, for each offer whose
    spot policy (not suspended) held at ``start``, the one of highest seq
    taken effect before it when still unexpired (the ask in force at
    ``start``, :func:`in_force`) — refused past :data:`SIGNAL_MAX_TICKS`
    rows (``limit``), never cut. Bounded by the window and the offers priced at its
    start, never by a tick's lifetime: an offer re-pushed every few minutes
    contributes the window's ticks and one (read by its ``(offer, seq)``
    index, newest first)."""
    count = await db.query_val(
        "SELECT count(*) FROM mkt_spot_ticks WHERE effective_at >= $1 "
        "AND effective_at < $2",
        start,
        end,
    )
    if int(count) > limit:
        raise SignalsTooLarge(
            f"{count} ticks took effect in the signals window; at most {limit} are read"
        )
    priced = [
        int(row["offer_id"])
        for row in await SpotPolicy.objects.using(db)
        .filter(suspended=False)
        .current(start)
        .values("offer_id")
        .all()
    ]
    if len(priced) > limit:
        raise SignalsTooLarge(
            f"{len(priced)} offers had a spot policy at the start of the "
            f"signals window; at most {limit} are read"
        )
    before = (
        await db.query(
            "SELECT t.id FROM unnest($2::int[]) AS o(offer_id) "
            "CROSS JOIN LATERAL (SELECT id, expires_at FROM mkt_spot_ticks "
            "WHERE offer_id = o.offer_id AND effective_at < $1 "
            "ORDER BY seq DESC LIMIT 1) t WHERE t.expires_at > $1",
            start,
            priced,
        )
        if priced
        else []
    )
    rows = [
        *await SpotTick.objects.using(db)
        .filter(id__in=[int(row["id"]) for row in before])
        .all(),
        *await SpotTick.objects.using(db)
        .filter(effective_at__gte=start, effective_at__lt=end)
        .all(),
    ]
    out: dict[int, list[TickRow]] = {}
    for tick in sorted(rows, key=lambda t: (t.offer_id, t.seq)):
        out.setdefault(tick.offer_id, []).append(tick_row(tick))
    return out


async def read_signals(
    db: Database, now: datetime | None = None, limit: int = SIGNAL_MAX_TICKS
) -> Signals:
    """The manipulation signals over the last :data:`SIGNAL_WINDOW` — every
    spot offer with an ask in force or taking effect in it
    (:func:`window_ticks`: refused past :data:`SIGNAL_MAX_TICKS`, never
    cut)."""
    end = now if now is not None else utc_now()
    start = end - SIGNAL_WINDOW
    ticks = await window_ticks(start, end, db, limit)
    offer_ids = sorted(ticks)
    if not offer_ids:
        return Signals(start, end, (), ())
    places = await offer_places(offer_ids, db)
    policies = await policies_for(offer_ids, start, end, db)
    sold = (
        await RequestSnapshot.objects.using(db)
        .filter(
            offer_id__in=offer_ids,
            priced_at__gte=start,
            priced_at__lt=end,
            spot_tick_id__isnull=False,
        )
        .values("offer_id", "spot_tick_id", "spot_prices")
        .all()
    )
    sales: dict[int, dict[int, list[Mapping[str, Decimal]]]] = {}
    for row in sold:
        sales.setdefault(row["offer_id"], {}).setdefault(
            row["spot_tick_id"], []
        ).append({code: Decimal(text) for code, text in row["spot_prices"].items()})
    bait: list[BaitSignal] = []
    moves: dict[tuple[int, int], dict[datetime, int]] = {}
    for offer_id in offer_ids:
        place = places.get(offer_id)
        held = ticks.get(offer_id, [])
        if place is None or not held:
            continue
        bait.append(
            bait_of(
                place,
                held,
                policies.get(offer_id, []),
                sales.get(offer_id, {}),
                start,
                end,
            )
        )
        merged = moves.setdefault((place.model_id, place.provider_id), {})
        for minute, direction in moves_by_minute(held, start).items():
            merged[minute] = merged.get(minute, 0) + direction
    signed: dict[tuple[int, int], dict[datetime, int]] = {
        key: {m: (1 if d > 0 else -1) for m, d in minutes.items() if d}
        for key, minutes in moves.items()
    }
    ranked = sorted(bait, key=lambda b: -(b.score_bps or 0))
    return Signals(start, end, tuple(ranked), tuple(collusion_pairs(signed)))


for _cls in (
    TickRow,
    PolicySpan,
    Segment,
    MetricDay,
    SpanSummary,
    OfferPlace,
    CompactionRun,
    OfferAsk,
    BestAsk,
    MarketFold,
    BaitSignal,
    CollusionPair,
    Signals,
):
    pin_class(_cls)
