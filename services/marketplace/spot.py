"""Spot prices — the one writer of spot policies and ticks.

A provider may sell an offer at a price that moves: re-posted on a schedule,
or floating with demand ("we re-push prices every five minutes"). The price
is a series of posted asks (:class:`~services.marketplace.models.SpotTick`),
bounded by a policy (:class:`~services.marketplace.models.SpotPolicy`) the
provider sets on the offer; the offer's cards stay what they are — the unit,
``per``, granularity and currency of each metric's price — and a tick moves
only the amounts (:func:`services.marketplace.market.spot_selection`). What a
sale is priced at is decided by the read side
(:mod:`services.marketplace.spot_ask`) and frozen on its snapshot.

Every mode posts through ONE verb, :func:`post_tick`, in one transaction
under the offer's spot lock (``locked_key(SPOT_NS, offer)``):

* I1 — ``seq`` counts the offer's ticks from 1 with no gap (the next number
  is ``SpotCurrent.last_seq + 1``, read and written under the lock; unique
  per offer in the table);
* I2 — every ask within the policy's ``[floor, ceiling]``;
* I3 — no metric moves more than ``max_step_bps`` from the latest ask
  (refused, never clamped);
* I4 — two posts of one offer at least ``min_interval`` apart (429 with
  ``Retry-After``);
* I5 — an increase takes effect ``increase_notice`` after it is published, a
  decrease at once (and supersedes every increase still announced);
* I6 — under a spread contract (no take) a tick states the provider's price
  of every metric, never above the customer's;
* I7 — a tick expires at most :data:`~services.marketplace.models.SPOT_MAX_TTL`
  after it takes effect (a database CHECK).

**A policy change keeps the promises of the one it replaces.** Replacing or
ending a policy in a way that could sell a metric above what the offer sells
it at now (:func:`change_could_raise`) takes effect only after the increase
notice in force (the held policy's, or one ended within its own notice): the
held policy's end is set in advance and its successor begins then. The step
(I3) is measured from the latest ask still in force whatever policy posted
it, and an increase owes the longest notice of the policy in force and the
one it replaced while that one's runs. One change at a time per offer, and
at most one per :data:`POLICY_MIN_INTERVAL` (429).

Every instant is the platform's clock read once the offer's spot lock is held
(never the provider's): :func:`spot_now`, ``max(utc_now(), the offer's latest
recorded instant)`` -- the clock a quote judges the ask at
(:mod:`~services.marketplace.spot_ask`), and per offer never going back, so a
host whose clock is behind posts after the offer's last post rather than
"before" it (refused as too soon) or opening a policy inside one a faster
host set. The same idempotency key with the same prices answers the stored
tick (a retry); with other prices, 409. Each write raises its model's book
inputs (:func:`~services.marketplace.book_inputs.book_inputs_moved`) and then the
offer's generation (:data:`~services.marketplace.spot_ask.SPOT_WATCH`) as the
last two statements of its transaction, always in that order (each watch's
counter row is market-wide and locked to COMMIT), so every process's quote
path sees it within a recheck and the order book recomputes it; the
subscriptions it crosses hear ``spot.price_moved`` after it commits, from
the tick table (:func:`services.marketplace.spot_notify.announce_ticks` —
never in the post's transaction).

**Modes.** ``push`` — the provider posts. ``schedule`` and ``formula`` — the
platform does, from a window and two price sets or from the deployment's
demand (:mod:`services.marketplace.spot_modes` decides,
:mod:`services.marketplace.spot_jobs` posts through :func:`post_tick_held`
with ``source`` the mode); the policy that sets one posts its first ask in
its own transaction, and what a mode states is checked when it is set (a
schedule's prices within the floor, ceiling and step of each other, its
window the provider's with no stretch shorter than ``min_interval`` and a
minute; a formula's base, a period at least ``min_interval`` and a minute —
the job's cadence, :data:`SPOT_JOB_CADENCE`, so its own ticks are never
refused as too soon — and a deployment to measure).

**Suspension.** :func:`suspend_spot` (the operator's, audited) replaces the
policy in force by a suspended copy: no tick is in force under it or may be
posted, the offer is not routed at all (``unroutable``, whatever its
``on_stale`` was), and the provider may neither set nor end a policy until
:func:`lift_spot_suspension`.

Usage:
    policy = await set_spot_policy(provider, offer_id, spec, by=user_id, db=db)
    posted = await post_tick(offer_id, {"tokens_out": Decimal("0.0000032")},
                             provider_prices=None, ttl=None,
                             source=SpotMode.PUSH, key="2026-09-27T12:05Z",
                             by=user_id, db=db)
"""

import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from hyperdjango import HTTPException
from hyperdjango.audit import Actor, ActorVia, EntityRef, record_activity
from hyperdjango.civil import MINUTES_PER_WEEK
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.keybuilder import injective_join
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import METRICS
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE, quantize_for_ledger
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import QuotaPolicy, ServiceLimit, refusal_headers
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue
from hyperdjango.windows import WeeklyWindow
from hyperdjango.write_authority import authority_objects
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.contracts import contracts_for_sales
from services.marketplace.market import (
    LoadedCard,
    MarketNotFound,
    built_windows,
    load_offer_cards,
    owned_offer,
)
from services.marketplace.models import (
    SPOT_MAX_LOCK_TTL,
    SPOT_MAX_METRICS,
    SPOT_MAX_STEP_BPS,
    SPOT_MAX_TTL,
    SPOT_MIN_INTERVAL,
    Listing,
    ListingState,
    Offer,
    OnStale,
    PriceParty,
    PricingWindow,
    Provider,
    SpotCurrent,
    SpotMode,
    SpotPolicy,
    SpotTick,
    WindowDay,
)
from services.marketplace.spot_ask import (
    SPOT_WATCH,
    SpotAsk,
    SpotPrices,
    current_ask,
    decimal_pairs,
    note_posted,
    pending_asks,
    spot_spread_shortfalls,
    tick_ask,
)
from services.marketplace.spot_modes import (
    Bounds,
    FormulaSpec,
    ScheduleSpec,
    clamp,
    formula_key,
    formula_ttl,
    period_index,
    schedule_post,
)
from services.marketplace.window_days import local_date_of, platform_exception

SPOT_NS = "mkt_spot"
"""The lock namespace one offer's spot writes are serialized under."""

SUSPEND_REASON_MAX = 500

SPOT_PUSH_RPM = 600
"""Push calls one provider organization may make per minute (single or
batch), on top of each offer's ``min_interval`` (I4)."""

SPOT_BATCH_MAX = 500
"""Offers one batch push may name — a fleet re-pushed every few minutes."""

SPOT_KEY_MAX = 120
"""The longest idempotency key a poster may send."""

SPOT_JOB_CADENCE = timedelta(minutes=1)
"""How often the schedule and formula job runs: a tick it decides lands up to
this long after the instant it could first be posted, so two ticks meant to
be a span apart may land this much closer (what a span or a period must
leave over ``min_interval``, I4)."""

POLICY_MIN_INTERVAL = "MARKETPLACE_SPOT_POLICY_MIN_INTERVAL"
"""The setting: the fewest seconds between two policy changes (a set or an
end) of one offer — every change is an interval row, a generation raise and
a reload of the offer on every request thread, so churn is bounded per
offer; ``0`` leaves the verbs unthrottled (a test's setting)."""

register_setting(
    SettingDefinition(
        name=POLICY_MIN_INTERVAL,
        type=int,
        default=300,
        min_value=0,
        max_value=86_400,
        description="seconds between two spot policy changes (set or end) of "
        "one offer; 0: not limited",
    )
)

SCHEDULED = "scheduled: "
"""The reason prefix of a policy whose end is set in advance — a change that
takes effect after the policy's increase notice (its successor, if any, is
already on the ledger from that instant)."""

BPS = 10_000

_THIS = sys.modules[__name__]

_POSTS = _tel_metrics.CounterVec(
    "hyperdjango_marketplace_spot_posts_total",
    "Spot tick posts by result",
    ["result"],
)
_SUSPENSIONS = _tel_metrics.CounterVec(
    "hyperdjango_marketplace_spot_suspensions_total",
    "Operator suspensions of an offer's spot price, and their lifting",
    ["action"],
)


# ── Refusals ─────────────────────────────────────────────────────────────────


class SpotRefused(ValueError):
    """A spot policy or tick the verbs cannot accept as stated (400)."""


class SpotConflict(ValueError):
    """A post the offer's state refuses (409): no policy in force, the offer
    not on sale, an idempotency key already used for other prices."""


register_exception_status(SpotRefused, 400, safe_detail=True)
register_exception_status(SpotConflict, 409, safe_detail=True)


class SpotTooSoon(HTTPException):
    """A post sooner than the policy's ``min_interval`` after the offer's
    last (I4), or past the organization's push rate: 429 with
    ``Retry-After`` and the IETF limit headers naming the limit; ``retry``
    the seconds to wait (what a batch push answers per offer)."""

    retry: int

    def __init__(self, reason: str, detail: str, window: int, retry: int) -> None:
        headers = refusal_headers(
            QuotaPolicy(name=reason, quota=1, window_seconds=window),
            ServiceLimit(policy_name=reason, remaining=0, reset=retry),
            retry,
        )
        # The base is named rather than reached through super(): see
        # HTTPException.
        HTTPException.__init__(self, 429, detail, headers, {"spot": [reason]})
        self.retry = retry


# ── Policies ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SpotPolicySpec:
    """A spot policy as a provider states it (the model's columns, parsed):
    ``schedule`` for mode ``schedule``, ``formula`` for mode ``formula``
    (:mod:`services.marketplace.spot_modes`), neither for ``push``."""

    metrics: tuple[str, ...]
    floor: Mapping[str, Decimal]
    ceiling: Mapping[str, Decimal]
    max_step_bps: int
    min_interval: timedelta
    default_ttl: timedelta
    lock_ttl: timedelta
    increase_notice: timedelta = timedelta(0)
    on_stale: OnStale = OnStale.BASE
    mode: SpotMode = SpotMode.PUSH
    schedule: ScheduleSpec | None = None
    formula: FormulaSpec | None = None


def check_amount(label: str, amount: Decimal) -> Decimal:
    """``amount`` as a price a tick or bound may state: finite, non-negative
    and exact at the ledger's scale and digits — refused by name, never
    rounded."""
    if not amount.is_finite() or amount < 0:
        raise SpotRefused(f"{label} must be a non-negative amount")
    if amount.adjusted() >= LEDGER_DIGITS - LEDGER_SCALE:
        raise SpotRefused(f"{label} {amount} is above what a price holds")
    if quantize_for_ledger(amount) != amount:
        raise SpotRefused(
            f"{label} {amount} has more than {LEDGER_SCALE} decimal places"
        )
    return amount


def _card_row_unit(card: LoadedCard, party: PriceParty, metric: str) -> str | None:
    """How ``card``'s base row prices ``metric`` for ``party``: its unit and
    ``per`` (``None``: the card does not price it for that party)."""
    row = card.base.row(party, metric)
    return None if row is None else f"{row.per} {row.unit}"


def _check_cards(cards: Sequence[LoadedCard], metrics: Sequence[str]) -> str:
    """The one currency every card of the offer prices in, each spot metric
    priced for the customer on every card in one unit and ``per`` — so a
    tick's amount means one thing whichever card is in force."""
    if not cards:
        raise SpotRefused("the offer has no card to price a spot ask on")
    currencies = {card.card.currency for card in cards}
    if len(currencies) != 1:
        raise SpotRefused(
            "a spot policy prices one currency; the offer's cards are priced "
            f"in {', '.join(sorted(currencies))}"
        )
    for metric in metrics:
        units = {_card_row_unit(card, PriceParty.CUSTOMER, metric) for card in cards}
        if None in units:
            raise SpotRefused(
                f"metric {metric!r} is not priced for the customer on every card "
                "of the offer"
            )
        if len(units) != 1:
            raise SpotRefused(
                f"metric {metric!r} is priced in different units on the offer's "
                "cards; a tick's amount would mean different prices"
            )
    return next(iter(currencies))


def _check_step_between(
    spec: SpotPolicySpec, before: Mapping[str, Decimal], after: Mapping[str, Decimal]
) -> None:
    """The move from ``before`` to ``after`` within the policy's step (I3)."""
    for metric in spec.metrics:
        was, now = before[metric], after[metric]
        if was == 0 and now != 0:
            raise SpotRefused(
                f"the schedule moves {metric} from 0; a step is measured from "
                "the previous ask"
            )
        if was != 0 and abs(now - was) * BPS > spec.max_step_bps * was:
            raise SpotRefused(
                f"the schedule moves {metric} from {was} to {now}, more than "
                f"max_step_bps {spec.max_step_bps}: every boundary tick would be "
                "refused"
            )


def _check_prices_in(
    spec: SpotPolicySpec, label: str, prices: Mapping[str, Decimal]
) -> None:
    """A mode's stated prices: every metric of the policy, exact, within the
    floor and ceiling (I2)."""
    if set(prices) != set(spec.metrics):
        raise SpotRefused(
            f"{label} prices every metric of the policy: {', '.join(spec.metrics)}"
        )
    for metric in spec.metrics:
        amount = check_amount(f"{label} of {metric}", prices[metric])
        if not spec.floor[metric] <= amount <= spec.ceiling[metric]:
            raise SpotRefused(
                f"{label} of {metric} {amount} is outside the policy's floor "
                f"{spec.floor[metric]} and ceiling {spec.ceiling[metric]}"
            )


def _check_mode(spec: SpotPolicySpec) -> None:
    """The mode's own statement: a schedule's two price sets (and the move
    between them), a formula's base and period — each refused by name."""
    schedule, formula = spec.schedule, spec.formula
    match spec.mode:
        case SpotMode.PUSH:
            if schedule is not None or formula is not None:
                raise SpotRefused("a push policy states no schedule and no formula")
        case SpotMode.SCHEDULE:
            if schedule is None or formula is not None:
                raise SpotRefused(
                    "a schedule policy states a schedule (its window and the "
                    "open and closed prices) and no formula"
                )
            _check_prices_in(spec, "schedule.open", schedule.open)
            _check_prices_in(spec, "schedule.closed", schedule.closed)
            _check_step_between(spec, schedule.open, schedule.closed)
            _check_step_between(spec, schedule.closed, schedule.open)
        case SpotMode.FORMULA:
            if formula is None or schedule is not None:
                raise SpotRefused("a formula policy states a formula and no schedule")
            if set(formula.base) != set(spec.metrics):
                raise SpotRefused(
                    "formula.base prices every metric of the policy: "
                    + ", ".join(spec.metrics)
                )
            for metric in spec.metrics:
                check_amount(f"formula.base of {metric}", formula.base[metric])
            if formula.period < spec.min_interval + SPOT_JOB_CADENCE:
                raise SpotRefused(
                    "formula.period_seconds is at least the policy's min_interval "
                    f"plus {int(SPOT_JOB_CADENCE.total_seconds())} s: the job posts "
                    "each period's tick up to a minute into it, so two ticks a "
                    "period apart may land that much closer"
                )


def _check_policy(spec: SpotPolicySpec) -> None:
    metrics = spec.metrics
    if not metrics or len(metrics) > SPOT_MAX_METRICS:
        raise SpotRefused(f"a spot policy prices 1 to {SPOT_MAX_METRICS} metrics")
    if len(set(metrics)) != len(metrics):
        raise SpotRefused("a spot policy names each metric once")
    for metric in metrics:
        if metric not in METRICS.names():
            raise SpotRefused(f"{metric!r} is not a metric of the catalog")
    if set(spec.floor) != set(metrics) or set(spec.ceiling) != set(metrics):
        raise SpotRefused("floor and ceiling state one amount for every metric")
    for metric in metrics:
        low = check_amount(f"floor of {metric}", spec.floor[metric])
        high = check_amount(f"ceiling of {metric}", spec.ceiling[metric])
        if low > high:
            raise SpotRefused(f"the floor of {metric} is above its ceiling")
    if not 1 <= spec.max_step_bps <= SPOT_MAX_STEP_BPS:
        raise SpotRefused(f"max_step_bps is 1 to {SPOT_MAX_STEP_BPS}")
    if spec.min_interval < SPOT_MIN_INTERVAL:
        raise SpotRefused(
            f"min_interval is at least {int(SPOT_MIN_INTERVAL.total_seconds())} s"
        )
    if not timedelta(0) < spec.default_ttl <= SPOT_MAX_TTL:
        raise SpotRefused(
            f"default_ttl is above 0 and at most {int(SPOT_MAX_TTL.total_seconds())} s"
        )
    if not timedelta(0) < spec.lock_ttl <= SPOT_MAX_LOCK_TTL:
        raise SpotRefused(
            "lock_ttl is above 0 and at most "
            f"{int(SPOT_MAX_LOCK_TTL.total_seconds())} s"
        )
    if not timedelta(0) <= spec.increase_notice <= SPOT_MAX_TTL:
        raise SpotRefused(
            f"increase_notice is 0 to {int(SPOT_MAX_TTL.total_seconds())} s"
        )
    _check_mode(spec)


# ── A schedule's window ──────────────────────────────────────────────────────

SCHEDULE_DAYS_BEFORE = 1
SCHEDULE_DAYS_AFTER = 2
"""The local dates around an instant whose dated exceptions a schedule
window is built with: the day before and the two after cover every instant
within :data:`~services.marketplace.models.SPOT_MAX_TTL` of it in any zone —
all a tick can live."""


async def schedule_window(window_id: int, at: datetime, db: Database) -> WeeklyWindow:
    """Window ``window_id`` as a schedule decides on it at ``at``: its weekly
    pattern (built once per process) with the dated exceptions in force on
    the local dates around ``at`` (read fresh — one query)."""
    built = (await built_windows({window_id}, db))[window_id]
    today = local_date_of(built.zone, at)
    rows = (
        await WindowDay.objects.using(db)
        .filter(
            window_id=window_id,
            local_date__gte=today - timedelta(days=SCHEDULE_DAYS_BEFORE),
            local_date__lte=today + timedelta(days=SCHEDULE_DAYS_AFTER),
        )
        .current()
        .order_by("local_date")
        .all()
    )
    if not rows:
        return built
    return WeeklyWindow(
        built.name,
        built.zone,
        built.spans,
        tuple(platform_exception(row) for row in rows),
    )


async def _check_window(provider: Provider, spec: SpotPolicySpec, db: Database) -> None:
    """A schedule's window is the provider's own, and none of its weekly
    spans (open or closed) is shorter than the policy's ``min_interval``
    and a minute (the job's cadence: a boundary tick lands up to a minute
    after the job could first post it, so two a span apart may land that
    much closer) — else a boundary tick would be refused as too soon."""
    schedule = spec.schedule
    if schedule is None:
        return
    window = (
        await PricingWindow.objects.using(db)
        .filter(id=schedule.window_id, provider_id=provider.id)
        .first()
    )
    if window is None:
        raise SpotRefused(f"window {schedule.window_id} is not one of this provider's")
    built = (await built_windows({window.id}, db))[window.id]
    minutes = math.ceil((spec.min_interval + SPOT_JOB_CADENCE).total_seconds() / 60)
    ranges = list(built.weekly_minutes)
    if len(ranges) > 1 and ranges[0][0] == 0 and ranges[-1][1] == MINUTES_PER_WEEK:
        # A span across the week's wrap is one span.
        first = ranges.pop(0)
        last = ranges.pop()
        ranges.append((last[0], first[1] + MINUTES_PER_WEEK))
    if not ranges or ranges == [(0, MINUTES_PER_WEEK)]:
        return
    for index, (start, end) in enumerate(ranges):
        gap = (ranges[(index + 1) % len(ranges)][0] - end) % MINUTES_PER_WEEK
        if end - start < minutes or gap < minutes:
            raise SpotRefused(
                f"window {window.name!r} opens or closes for less than the "
                f"policy's min_interval and a minute ({minutes} min): its "
                "boundary ticks would be refused as too soon"
            )


async def spot_now(offer_id: int, db: Database) -> datetime:
    """The instant a write under ``offer_id``'s spot lock records as "now".

    The platform's clock -- the one every reader of a spot policy or tick
    judges at: a quote's instant, an accept's, a price lock's -- read once
    the lock is held, and never before the offer's latest recorded instant:
    its policy ledger's latest write
    (:meth:`~hyperdjango.intervals.IntervalLedgerMixin.held_now`) or its
    latest tick's ``published_at``. The lock orders the offer's writes; this
    makes their instants follow that order across app hosts whose clocks
    differ. Two indexed reads, in the lock's transaction."""
    now = await SpotPolicy.held_now({"offer_id": offer_id}, db=db)
    last = (
        await SpotTick.objects.using(db)
        .filter(offer_id=offer_id)
        .order_by("-seq")
        .values("published_at")
        .first()
    )
    if last is not None and last["published_at"] > now:
        return last["published_at"]
    return now


def _offer_ended(offer: Offer, now: datetime) -> bool:
    return offer.ended_at is not None or (
        offer.valid_until is not None and offer.valid_until <= now
    )


def ask_in_force(
    row: SpotCurrent | None, pending: Sequence[SpotAsk], now: datetime
) -> SpotAsk | None:
    """The offer's latest ask taken effect by ``now`` and not expired, under
    whatever policy it was posted — the ask a price change is measured from
    (the step across a policy change, and what a change could raise)."""
    if row is None:
        return None
    chosen = current_ask(row)
    for noticed in pending:
        if noticed.prices.effective_at <= now:
            chosen = noticed
    if chosen.prices.effective_at > now or chosen.expires_at <= now:
        return None
    return chosen


@dataclass(frozen=True, slots=True)
class SoldAt:
    """What an offer sells its spot metrics at now: ``ask`` (the ask in
    force under the policy in force; ``None``: none), whether with no ask it
    is not sold at all (``unsold``: its policy's ``on_stale`` is
    ``unroutable``) and the metrics its policy (or the one it replaced,
    still under notice) prices."""

    ask: SpotAsk | None
    unsold: bool
    metrics: tuple[str, ...]


def change_could_raise(
    now: SoldAt, cards: Sequence[LoadedCard], after: SpotPolicySpec | None
) -> bool:
    """Whether putting ``after`` in place of the policy the offer is sold
    under ``now`` — ``None``: ending it — could raise what the offer sells a
    metric at. Pure.

    Before the change a metric sells at the ask in force or, with none, at
    the cheapest of the offer's cards (not at all when the policy leaves a
    stale offer unsold). Right after it, at most: the new policy's ceiling
    when the platform posts its asks (``schedule``, ``formula`` — the first
    tick is its to choose), nothing when a ``push`` policy leaves a stale
    offer unsold, else the dearest of the cards. A change that could raise
    any metric waits for the increase notice in force (I5 is the policy's
    promise, not the tick's)."""
    metrics = set(now.metrics) | (set() if after is None else set(after.metrics))
    for metric in sorted(metrics):
        amounts = [
            row.amount
            for card in cards
            if (row := card.base.row(PriceParty.CUSTOMER, metric)) is not None
        ]
        before = None if now.ask is None else now.ask.prices.customer(metric)
        if before is None:
            if now.unsold and metric in now.metrics:
                continue
            before = min(amounts) if amounts else None
        if after is not None and metric in after.metrics:
            if after.mode is not SpotMode.PUSH:
                most: Decimal | None = after.ceiling[metric]
            elif after.on_stale is OnStale.UNROUTABLE:
                most = None
            else:
                most = max(amounts) if amounts else None
        else:
            most = max(amounts) if amounts else None
        if before is not None and most is not None and most > before:
            return True
    return False


async def lingering_policy(
    offer_id: int, now: datetime, db: Database
) -> SpotPolicy | None:
    """The last policy of ``offer_id`` (not an operator's suspension) that
    ended by ``now`` less than its own ``increase_notice`` ago: a customer
    was promised that notice of an increase, and ending or replacing the
    policy does not take the promise back before it runs out."""
    last = (
        await SpotPolicy.objects.using(db)
        .filter(
            offer_id=offer_id,
            suspended=False,
            valid_until__lte=now,
            valid_until__gt=now - SPOT_MAX_TTL,
        )
        .order_by("-valid_until")
        .first()
    )
    if last is None or last.valid_until is None:
        return None
    return last if last.valid_until + last.increase_notice > now else None


@dataclass(frozen=True, slots=True)
class Notice:
    """What binds an offer's increases at an instant: the policy a change is
    judged against (the one in force, else one ended within its notice —
    ``None``: neither) and the notice an increase owes (the longest of the
    two policies')."""

    policy: SpotPolicy | None
    notice: timedelta


async def notice_in_force(offer_id: int, now: datetime, db: Database) -> Notice:
    held = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=offer_id)
        .current(now)
        .first()
    )
    if held is not None and held.suspended:
        held = None
    lingering = await lingering_policy(offer_id, now, db)
    notice = max(
        timedelta(0) if held is None else held.increase_notice,
        timedelta(0) if lingering is None else lingering.increase_notice,
    )
    return Notice(held if held is not None else lingering, notice)


def _refuse_scheduled(policy: SpotPolicy | None, offer_id: int) -> None:
    """A policy change of the offer is already set to take effect later: one
    change at a time (the next is stated once it has)."""
    if policy is not None and policy.reason.startswith(SCHEDULED):
        until = "" if policy.valid_until is None else policy.valid_until.isoformat()
        raise SpotConflict(
            f"offer {offer_id}'s spot policy is already changing at {until} (its "
            "increase notice); change it again once that has taken effect"
        )


async def admit_policy_change(offer_id: int) -> None:
    """Count one policy change (a set or an end) of ``offer_id`` against
    :data:`POLICY_MIN_INTERVAL` — 429 with ``Retry-After`` sooner."""
    seconds = int(get_setting(POLICY_MIN_INTERVAL))
    if not seconds:
        return
    admission = await admit(
        injective_join(["mkt-spot-policy", str(offer_id)]), 1, seconds
    )
    if not admission.allowed:
        _POSTS.inc_tuple(("policy_rate_limited",))
        raise SpotTooSoon(
            "spot_policy_rate",
            f"offer {offer_id}'s spot policy was changed less than {seconds} s ago",
            seconds,
            max(1, admission.reset),
        )


@dataclass(frozen=True, slots=True)
class PolicyChange:
    """When a policy change takes effect: ``at`` (``now`` when nothing it
    could raise is under notice, else ``now`` plus the notice of the policy
    that binds the offer), and the ask in force it was judged against."""

    at: datetime
    ask: SpotAsk | None


async def _change_at(
    offer: Offer,
    cards: Sequence[LoadedCard],
    after: SpotPolicySpec | None,
    now: datetime,
    db: Database,
) -> PolicyChange:
    row = await SpotCurrent.objects.using(db).filter(offer_id=offer.id).first()
    pending = () if row is None else (await pending_asks([row], db)).get(offer.id, ())
    ask = ask_in_force(row, pending, now)
    bound = await notice_in_force(offer.id, now, db)
    noticed = bound.policy
    if noticed is None or not bound.notice:
        return PolicyChange(now, ask)
    held = noticed.valid_from <= now and (
        noticed.valid_until is None or now < noticed.valid_until
    )
    # Sold at the ask only under the policy in force (a quote never lays an
    # ask over another policy's offer); an ended policy leaves the cards.
    sold = SoldAt(
        ask if held and ask is not None and ask.policy_id == noticed.id else None,
        held and noticed.on_stale is OnStale.UNROUTABLE,
        tuple(noticed.metrics),
    )
    if not change_could_raise(sold, cards, after):
        return PolicyChange(now, ask)
    return PolicyChange(now + bound.notice, ask)


async def _end_held(
    held: SpotPolicy,
    at: datetime,
    now: datetime,
    by: int | None,
    reason: str,
    db: Database,
) -> SpotPolicy | None:
    """End ``held`` at ``at``: closed now when ``at`` is now; else its end
    set in advance (``valid_until`` cut to ``at``, the reason marked
    :data:`SCHEDULED`, not sealed — an operator's suspension may still cut
    it shorter)."""
    key = {"offer_id": held.offer_id}
    if at <= now:
        return await SpotPolicy.close(key, at=now, by=by, reason=reason, db=db)
    return await (
        authority_objects(SpotPolicy, _THIS)
        .using(db)
        .filter(pk=held.id)
        .transition(
            expect={"valid_until": held.valid_until, "ended_at": None},
            set={
                "valid_until": at,
                "ended_by": by,
                "reason": f"{SCHEDULED}{reason}",
            },
        )
    )


async def set_spot_policy(
    provider: Provider,
    offer_id: int,
    spec: SpotPolicySpec,
    *,
    by: int | None,
    db: Database,
) -> SpotPolicy:
    """Put ``spec`` in force on ``provider``'s offer for the rest of the
    offer's span — a new interval, the previous policy ending where it
    begins (frozen: a rule is never edited). It begins now, unless it could
    raise what the offer sells at (:func:`change_could_raise`) while an
    increase notice binds the offer: then it begins that notice from now,
    the policy in force keeping the offer until then (I5 is the policy's
    promise). 404 for an offer that is not the provider's; 400 for a rule
    the offer's cards cannot carry; 409 for an offer off sale, a suspended
    one, or a change already set to take effect; 429 sooner than
    :data:`POLICY_MIN_INTERVAL` after the offer's last change."""
    _check_policy(spec)
    offer = await owned_offer(provider, offer_id, db)
    loaded = await load_offer_cards([offer.id], db)
    offer_cards = loaded.get(offer.id)
    cards = () if offer_cards is None else offer_cards.cards
    currency = _check_cards(cards, spec.metrics)
    await _check_window(provider, spec, db)
    if spec.formula is not None and offer.deployment_id is None:
        raise SpotRefused(
            "a formula prices from its deployment's demand; offer "
            f"{offer.id} names no deployment"
        )
    key = {"offer_id": offer.id}
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer.id)
        now = await spot_now(offer.id, db)
        if _offer_ended(offer, now):
            raise SpotConflict(f"offer {offer.id} is no longer on sale")
        held = await SpotPolicy.objects.using(db).filter(**key).current(now).first()
        _refuse_suspended(held, offer.id)
        _refuse_scheduled(held, offer.id)
        change = await _change_at(offer, cards, spec, now, db)
        if offer.valid_until is not None and offer.valid_until <= change.at:
            raise SpotConflict(
                f"offer {offer.id} leaves sale at {offer.valid_until.isoformat()}, "
                f"before this policy could take effect at {change.at.isoformat()} "
                "(the increase notice in force)"
            )
        await admit_policy_change(offer.id)
        if held is not None:
            # The policy in force ends where the new one begins.
            await _end_held(held, change.at, now, by, "replaced", db)
        policy = await SpotPolicy.open(
            key,
            valid_until=offer.valid_until,
            valid_from=change.at,
            db=db,
            mode=spec.mode,
            currency=currency,
            metrics=list(spec.metrics),
            floor={m: str(spec.floor[m]) for m in spec.metrics},
            ceiling={m: str(spec.ceiling[m]) for m in spec.metrics},
            max_step_bps=spec.max_step_bps,
            min_interval=spec.min_interval,
            default_ttl=spec.default_ttl,
            increase_notice=spec.increase_notice,
            lock_ttl=spec.lock_ttl,
            on_stale=spec.on_stale,
            formula=None if spec.formula is None else spec.formula.stored(),
            schedule_window_id=None
            if spec.schedule is None
            else spec.schedule.window_id,
            schedule_prices=None if spec.schedule is None else spec.schedule.stored(),
            set_by=by,
        )
        if change.at <= now:
            # A schedule or a formula prices the offer from the moment it is
            # set (a later one from its first job run in force); the job
            # keeps it priced from then on.
            await _first_tick(policy, spec, change.ask, now, db)
        await note_posted(db, offer.id)
        # Last before COMMIT: the market-wide counter row is locked until
        # then (A5-8).
        await book_inputs_moved(db, offers=(offer.id,))
        await SPOT_WATCH.raise_in(db, offer.id, adopt=False)
    logger.info(
        "spot policy {policy} on offer {offer} from {at}: {metrics}",
        policy=policy.id,
        offer=offer.id,
        at=change.at.isoformat(),
        metrics=",".join(spec.metrics),
    )
    return policy


async def _first_tick(
    policy: SpotPolicy,
    spec: SpotPolicySpec,
    previous: SpotAsk | None,
    now: datetime,
    db: Database,
) -> None:
    """The first ask of a schedule or formula policy, posted in the
    transaction that set it (the offer's spot lock held): the prices the
    window calls for now, or the formula's base within the bounds — and
    within the step of ``previous``, the ask in force it replaces. A first
    ask the verb refuses (a schedule's price past the step of that ask, a
    post too soon after it) is left to the job, which retries it every
    minute and announces the refusal; the policy is set either way."""
    try:
        async with db.transaction():
            await _post_first(policy, spec, previous, now, db)
    except (SpotRefused, SpotTooSoon) as exc:
        detail = exc.detail if isinstance(exc, SpotTooSoon) else str(exc)
        logger.info(
            "spot policy {policy}: first tick left to the job: {why}",
            policy=policy.id,
            why=detail,
        )


async def _post_first(
    policy: SpotPolicy,
    spec: SpotPolicySpec,
    previous: SpotAsk | None,
    now: datetime,
    db: Database,
) -> None:
    if spec.schedule is not None:
        window = await schedule_window(spec.schedule.window_id, now, db)
        post = schedule_post(
            window, spec.schedule, policy.id, None, None, now, spec.increase_notice
        )
        if post is None:
            return
        await post_tick_held(
            policy.offer_id,
            post.prices,
            provider_prices=None,
            ttl=post.expires_at - post.effective_at,
            source=SpotMode.SCHEDULE,
            key=post.key,
            by=None,
            now=now,
            db=db,
        )
    elif spec.formula is not None:
        formula = spec.formula
        await post_tick_held(
            policy.offer_id,
            {
                m: clamp(
                    formula.base[m],
                    Bounds(
                        spec.floor[m],
                        spec.ceiling[m],
                        None if previous is None else previous.prices.customer(m),
                        spec.max_step_bps,
                    ),
                )
                for m in spec.metrics
            },
            provider_prices=None,
            ttl=formula_ttl(formula, spec.default_ttl),
            source=SpotMode.FORMULA,
            key=formula_key(policy.id, period_index(now, formula.period)),
            by=None,
            now=now,
            db=db,
        )


async def end_spot_policy(
    provider: Provider,
    offer_id: int,
    *,
    by: int | None,
    reason: str,
    db: Database,
) -> SpotPolicy | None:
    """End the spot policy in force on ``provider``'s offer: from then the
    offer sells at its cards. Now — unless its cards could sell above the
    ask in force while the policy's increase notice binds the offer
    (:func:`change_could_raise`): then that notice from now (its end is set
    in advance). ``None`` when none was in force. 409 for a suspended offer
    or a change already set to take effect; 429 sooner than
    :data:`POLICY_MIN_INTERVAL` after the offer's last change."""
    offer = await owned_offer(provider, offer_id, db)
    loaded = await load_offer_cards([offer.id], db)
    offer_cards = loaded.get(offer.id)
    cards = () if offer_cards is None else offer_cards.cards
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer.id)
        now = await spot_now(offer.id, db)
        held = (
            await SpotPolicy.objects.using(db)
            .filter(offer_id=offer.id)
            .current(now)
            .first()
        )
        _refuse_suspended(held, offer.id)
        _refuse_scheduled(held, offer.id)
        if held is None:
            return None
        change = await _change_at(offer, cards, None, now, db)
        await admit_policy_change(offer.id)
        ended = await _end_held(held, change.at, now, by, reason, db)
        if ended is not None:
            await note_posted(db, offer.id)
            await book_inputs_moved(db, offers=(offer.id,))
            await SPOT_WATCH.raise_in(db, offer.id, adopt=False)
    return ended


SUSPENDED = "suspended"
"""The reason prefix an operator's suspension closes a policy with."""


class SpotSuspended(SpotConflict):
    """The offer's spot price is suspended by the operator: nothing is
    posted, and its provider may neither set nor end its policy, until the
    operator lifts it (409)."""


def _refuse_suspended(policy: SpotPolicy | None, offer_id: int) -> None:
    if policy is not None and policy.suspended:
        raise SpotSuspended(
            f"offer {offer_id}'s spot price is suspended by the operator"
        )


@dataclass(frozen=True, slots=True)
class Suspension:
    """What :func:`suspend_spot` did: the policy it ended and the suspended
    one now in force (``None`` / ``None``: no spot policy was in force —
    nothing to suspend), and what the offer sells at from now: nothing — a
    suspended offer is unroutable, whatever its provider chose for a stale
    ask."""

    offer_id: int
    ended: SpotPolicy | None
    suspended: SpotPolicy | None

    @property
    def falls_back_to(self) -> OnStale | None:
        return None if self.suspended is None else self.suspended.on_stale


async def _audit(
    verb: str, offer_id: int, by: int | None, detail: dict[str, JSONValue]
) -> None:
    await record_activity(
        verb,
        EntityRef("offer", offer_id),
        actor=Actor(id=by, via=ActorVia.SYSTEM if by is None else ActorVia.SESSION),
        detail=detail,
    )


async def _cancel_scheduled(
    offer_id: int, now: datetime, by: int | None, db: Database
) -> None:
    """End every policy of ``offer_id`` set to begin after ``now`` where it
    begins (an empty interval, kept on the ledger as the record)."""
    for later in (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=offer_id, valid_from__gt=now, ended_at__isnull=True)
        .all()
    ):
        await (
            authority_objects(SpotPolicy, _THIS)
            .using(db)
            .filter(pk=later.id)
            .transition(
                expect={"valid_until": later.valid_until, "ended_at": None},
                set={
                    "valid_until": later.valid_from,
                    "ended_at": now,
                    "ended_by": by,
                    "reason": f"cancelled: {SUSPENDED}",
                },
            )
        )


async def suspend_spot(
    offer_id: int, reason: str, *, by: int | None, db: Database
) -> Suspension:
    """The operator's override (spec §10): end the spot policy in force on
    any offer now, whoever set it, and put in its place the same rule
    SUSPENDED — under it no tick is in force (every earlier tick belongs to
    the ended policy) and none may be posted, and the offer is not routed at
    all (its ``on_stale`` is ``unroutable``, whatever the provider chose: its
    card may be the high price the suspension is about) — and its provider may neither set nor end its policy until the
    operator lifts the suspension (:func:`lift_spot_suspension`). Audited
    (``spot.suspend`` on the offer: the reason, the policies); the ended
    interval carries the reason too. 404 for an offer that does not exist;
    an offer with no spot policy has nothing to suspend (answered, nothing
    written)."""
    reason = reason.strip()
    if not reason or len(reason) > SUSPEND_REASON_MAX:
        raise SpotRefused(
            f"a suspension states its reason (1 to {SUSPEND_REASON_MAX} characters)"
        )
    offer = await Offer.objects.using(db).filter(id=offer_id).first()
    if offer is None:
        raise MarketNotFound(f"offer {offer_id} does not exist")
    key = {"offer_id": offer.id}
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer.id)
        now = await spot_now(offer.id, db)
        held = await SpotPolicy.objects.using(db).filter(**key).current(now).first()
        if held is None or held.suspended:
            return Suspension(offer.id, None, held)
        await SpotPolicy.close(
            key, at=now, by=by, reason=f"{SUSPENDED}: {reason}", db=db
        )
        # A change the provider set to take effect later is cancelled: the
        # suspension holds until the operator lifts it.
        await _cancel_scheduled(offer.id, now, by, db)
        suspended = await SpotPolicy.open(
            key,
            valid_until=offer.valid_until,
            valid_from=now,
            db=db,
            mode=held.mode,
            currency=held.currency,
            metrics=list(held.metrics),
            floor=dict(held.floor),
            ceiling=dict(held.ceiling),
            max_step_bps=held.max_step_bps,
            min_interval=held.min_interval,
            default_ttl=held.default_ttl,
            increase_notice=held.increase_notice,
            lock_ttl=held.lock_ttl,
            # Suspended, the offer is not sold at all — whatever the provider
            # chose for a stale ask: its card may be the high price the
            # suspension is about.
            on_stale=OnStale.UNROUTABLE,
            formula=held.formula,
            schedule_window_id=held.schedule_window_id,
            schedule_prices=held.schedule_prices,
            suspended=True,
            set_by=by,
        )
        await note_posted(db, offer.id)
        await book_inputs_moved(db, offers=(offer.id,))
        await SPOT_WATCH.raise_in(db, offer.id, adopt=False)
    await _audit(
        "spot.suspend",
        offer.id,
        by,
        {
            "reason": reason,
            "ended_policy_id": held.id,
            "suspended_policy_id": suspended.id,
            "on_stale": held.on_stale.value,
            "falls_back_to": OnStale.UNROUTABLE.value,
        },
    )
    _SUSPENSIONS.inc_tuple(("suspended",))
    logger.warning(
        "spot on offer {offer} suspended by {by}: {reason}",
        offer=offer.id,
        by=by,
        reason=reason,
    )
    return Suspension(offer.id, held, suspended)


async def lift_spot_suspension(
    offer_id: int, *, by: int | None, db: Database
) -> SpotPolicy | None:
    """End the operator's suspension of ``offer_id``'s spot price now: the
    offer has no spot policy from then (it sells at its cards) until its
    provider sets one. The suspended interval ended, or ``None`` when the
    offer was not suspended. Audited (``spot.lift``)."""
    offer = await Offer.objects.using(db).filter(id=offer_id).first()
    if offer is None:
        raise MarketNotFound(f"offer {offer_id} does not exist")
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer.id)
        now = await spot_now(offer.id, db)
        held = (
            await SpotPolicy.objects.using(db)
            .filter(offer_id=offer.id)
            .current(now)
            .first()
        )
        if held is None or not held.suspended:
            return None
        ended = await SpotPolicy.close(
            {"offer_id": offer.id}, at=now, by=by, reason="suspension lifted", db=db
        )
        await note_posted(db, offer.id)
        await book_inputs_moved(db, offers=(offer.id,))
        await SPOT_WATCH.raise_in(db, offer.id, adopt=False)
    await _audit("spot.lift", offer.id, by, {"policy_id": held.id})
    _SUSPENSIONS.inc_tuple(("lifted",))
    return ended


# ── Posting a tick ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PostedTick:
    """A post's answer: the tick, and whether it was a retry of one already
    stored under the same key (nothing written)."""

    tick: SpotTick
    replayed: bool

    def to_json(self) -> dict[str, JSONValue]:
        tick = self.tick
        return {
            "id": tick.id,
            "offer_id": tick.offer_id,
            "seq": tick.seq,
            "published_at": tick.published_at.isoformat(),
            "effective_at": tick.effective_at.isoformat(),
            "expires_at": tick.expires_at.isoformat(),
            "prices": dict(tick.prices),
            "provider_prices": dict(tick.provider_prices),
            "replayed": self.replayed,
        }


def _stored(prices: Mapping[str, Decimal]) -> dict[str, str]:
    return {metric: str(prices[metric]) for metric in sorted(prices)}


def _same_prices(stored: Mapping[str, str], asked: Mapping[str, Decimal]) -> bool:
    """Whether a stored tick's prices are the ones asked — compared as exact
    amounts (``0.10`` and ``0.1`` are one price)."""
    if set(stored) != set(asked):
        return False
    return all(Decimal(stored[m]) == asked[m] for m in asked)


def _check_prices(
    policy: SpotPolicy,
    prices: Mapping[str, Decimal],
    provider_prices: Mapping[str, Decimal],
) -> None:
    """I2, and the shape of both price maps."""
    if set(prices) != set(policy.metrics):
        raise SpotRefused(
            "a tick prices every metric of the offer's spot policy: "
            f"{', '.join(policy.metrics)}"
        )
    for metric in policy.metrics:
        amount = check_amount(f"price of {metric}", prices[metric])
        if amount < Decimal(policy.floor[metric]):
            raise SpotRefused(
                f"price of {metric} {amount} is below the policy's floor "
                f"{policy.floor[metric]}"
            )
        if amount > Decimal(policy.ceiling[metric]):
            raise SpotRefused(
                f"price of {metric} {amount} is above the policy's ceiling "
                f"{policy.ceiling[metric]}"
            )
    if provider_prices:
        if set(provider_prices) != set(policy.metrics):
            raise SpotRefused(
                "provider_prices, when given, price every metric of the policy"
            )
        for metric in policy.metrics:
            owed = check_amount(f"provider price of {metric}", provider_prices[metric])
            if owed > prices[metric]:
                raise SpotRefused(
                    f"the provider price of {metric} is above the customer's ask"
                )


def _check_step(
    policy: SpotPolicy, latest: SpotAsk, prices: Mapping[str, Decimal]
) -> None:
    """I3: no metric moves more than ``max_step_bps`` of the latest ask."""
    for metric in policy.metrics:
        before = latest.prices.customer(metric)
        if before is None:
            continue
        after = prices[metric]
        if before == 0:
            if after != 0:
                raise SpotRefused(
                    f"price of {metric} moves from 0; a step is measured from "
                    "the previous ask, so a zero ask moves only by a new policy"
                )
            continue
        if abs(after - before) * BPS > policy.max_step_bps * before:
            raise SpotRefused(
                f"price of {metric} moves more than {policy.max_step_bps} basis "
                f"points from the previous ask {before}"
            )


async def _check_contract(
    offer: Offer, provider_id: int, spot: SpotPrices, at: datetime, db: Database
) -> None:
    """I6 against the listing's terms in force (the ordinary sale's)."""
    found = await contracts_for_sales(
        [(provider_id, offer.listing_id)], customer_org_id=0, at=at, db=db
    )
    contract = found.get((provider_id, offer.listing_id))
    if contract is None or contract.take_bps is not None:
        return
    shortfalls = spot_spread_shortfalls(spot)
    if shortfalls:
        raise SpotRefused(
            "the listing sells under spread pricing (no take): " + shortfalls[0]
        )


async def _check_provider_rows(
    offer: Offer, provider_prices: Mapping[str, Decimal], db: Database
) -> None:
    """A provider price is laid over the card's provider row of its metric,
    so every card must state one."""
    if not provider_prices:
        return
    loaded = await load_offer_cards([offer.id], db)
    offer_cards = loaded.get(offer.id)
    for card in () if offer_cards is None else offer_cards.cards:
        for metric in provider_prices:
            if card.base.row(PriceParty.PROVIDER, metric) is None:
                raise SpotRefused(
                    f"card {card.card.name!r} states no provider price of {metric} "
                    "for a tick's provider price to replace"
                )


async def post_tick(
    offer_id: int,
    prices: Mapping[str, Decimal],
    *,
    provider_prices: Mapping[str, Decimal] | None,
    ttl: timedelta | None,
    source: SpotMode,
    key: str,
    by: int | None,
    db: Database,
) -> PostedTick:
    """Post one ask for ``offer_id`` (module docstring: I1–I7), or answer
    the tick a retry of the same ``key`` stored. The caller has decided the
    poster may post for the offer."""
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer_id)
        now = await spot_now(offer_id, db)
        return await post_tick_held(
            offer_id,
            prices,
            provider_prices=provider_prices,
            ttl=ttl,
            source=source,
            key=key,
            by=by,
            now=now,
            db=db,
        )


async def post_tick_held(
    offer_id: int,
    prices: Mapping[str, Decimal],
    *,
    provider_prices: Mapping[str, Decimal] | None,
    ttl: timedelta | None,
    source: SpotMode,
    key: str,
    by: int | None,
    now: datetime,
    db: Database,
    effective_at: datetime | None = None,
    index_ewma: Decimal | None = None,
) -> PostedTick:
    """:func:`post_tick` for a caller whose transaction already holds the
    offer's spot lock and read ``now`` once it was held (:func:`spot_now`) —
    the instant every rule is decided at and every column stamped with. A
    schedule or formula job that posts many offers, and a test that states
    the instant, call this.

    ``effective_at`` (a schedule's boundary, within ``SPOT_MAX_TTL`` of
    ``now``) announces the tick for that instant instead of ``now`` — an
    increase still no sooner than its notice (I5). ``index_ewma`` is the
    smoothed demand index a formula tick was computed from, kept on it for
    the next period. Each is refused from any other source.

    The raise of the offer's generation is the last statement: the watch's
    counter row is market-wide and stays locked until COMMIT. What a tick
    means to subscribers is judged after it commits, from the tick table
    itself (:func:`services.marketplace.spot_notify.announce_ticks`)."""
    if not key or len(key) > SPOT_KEY_MAX:
        raise SpotRefused(f"an idempotency key is 1 to {SPOT_KEY_MAX} characters")
    if effective_at is not None and (
        source is not SpotMode.SCHEDULE or not now <= effective_at <= now + SPOT_MAX_TTL
    ):
        raise SpotRefused(
            "only a schedule announces a tick for a later instant, within "
            f"{int(SPOT_MAX_TTL.total_seconds())} s"
        )
    if index_ewma is not None and source is not SpotMode.FORMULA:
        raise SpotRefused("only a formula tick carries a demand index")
    owed = provider_prices if provider_prices is not None else {}
    idempotency_key = f"{offer_id}:{key}"
    prior = (
        await SpotTick.objects.using(db).filter(idempotency_key=idempotency_key).first()
    )
    if prior is not None:
        if _same_prices(prior.prices, prices) and _same_prices(
            prior.provider_prices, owed
        ):
            _POSTS.inc_tuple(("replayed",))
            return PostedTick(prior, True)
        _POSTS.inc_tuple(("key_reused",))
        raise SpotConflict(
            f"idempotency key {key!r} already posted other prices for offer {offer_id}"
        )
    tick = await _post_locked(
        offer_id,
        prices,
        owed,
        ttl,
        source,
        idempotency_key,
        by,
        now,
        db,
        effective_at,
        index_ewma,
    )
    await note_posted(db, offer_id)
    # Last before COMMIT: the watches' market-wide counter rows stay locked
    # from here to the end of the transaction (what makes changed_since
    # gapless), so nothing slow may follow them. The book's inputs first,
    # the spot generation after it — every spot writer in that order.
    await book_inputs_moved(db, offers=(offer_id,))
    await SPOT_WATCH.raise_in(db, offer_id, adopt=False)
    _POSTS.inc_tuple(("posted",))
    return PostedTick(tick, False)


async def _post_locked(
    offer_id: int,
    prices: Mapping[str, Decimal],
    owed: Mapping[str, Decimal],
    ttl: timedelta | None,
    source: SpotMode,
    idempotency_key: str,
    by: int | None,
    now: datetime,
    db: Database,
    announce_at: datetime | None,
    index_ewma: Decimal | None,
) -> SpotTick:
    offer = await Offer.objects.using(db).filter(id=offer_id).first()
    if offer is None:
        raise MarketNotFound(f"offer {offer_id} does not exist")
    listing = await Listing.objects.using(db).filter(id=offer.listing_id).first()
    if listing is None:
        raise MarketNotFound(f"offer {offer_id} does not exist")
    if _offer_ended(offer, now) or listing.state in (
        ListingState.PAUSED,
        ListingState.RETIRED,
    ):
        raise SpotConflict(f"offer {offer_id} is not on sale")
    policy = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=offer_id)
        .current(now)
        .first()
    )
    if policy is None:
        raise SpotConflict(f"offer {offer_id} has no spot policy in force")
    _refuse_suspended(policy, offer_id)
    if policy.mode is not source:
        raise SpotConflict(
            f"offer {offer_id}'s spot price is posted by {policy.mode.value}, "
            f"not {source.value}"
        )
    _check_prices(policy, prices, owed)
    await _check_provider_rows(offer, owed, db)
    row = await SpotCurrent.objects.using(db).filter(offer_id=offer_id).first()
    current = None if row is None else current_ask(row)
    pending = () if row is None else (await pending_asks([row], db)).get(offer_id, ())
    # The latest ask posted — the last announced increase, else the current
    # tick — is what the next one is measured from.
    latest = pending[-1] if pending else current
    if latest is not None:
        wait = latest.published_at + policy.min_interval - now
        if wait > timedelta(0):
            _POSTS.inc_tuple(("too_soon",))
            raise SpotTooSoon(
                "spot_min_interval",
                f"offer {offer_id} was posted less than "
                f"{int(policy.min_interval.total_seconds())} s ago",
                int(policy.min_interval.total_seconds()),
                max(1, math.ceil(wait.total_seconds())),
            )
    # The step is measured from the latest ask posted while it may still be
    # in force — under whatever policy: replacing the policy does not reset
    # it (I3 across a policy change).
    in_force_prev = (
        latest if latest is not None and (pending or latest.expires_at > now) else None
    )
    if in_force_prev is not None:
        _check_step(policy, in_force_prev, prices)
    increase = latest is not None and any(
        (before := latest.prices.customer(m)) is not None and prices[m] > before
        for m in policy.metrics
    )
    effective_at = now if announce_at is None else announce_at
    if increase:
        # The notice owed is the policy's, or the one it replaced while that
        # one's notice has not run out since it ended (I5 across a change).
        lingering = await lingering_policy(offer_id, now, db)
        notice = max(
            policy.increase_notice,
            timedelta(0) if lingering is None else lingering.increase_notice,
        )
        effective_at = max(effective_at, now + notice)
    lifetime = ttl if ttl is not None else policy.default_ttl
    if not timedelta(0) < lifetime <= SPOT_MAX_TTL:
        raise SpotRefused(
            f"a tick lives above 0 and at most {int(SPOT_MAX_TTL.total_seconds())} s"
        )
    seq = (0 if row is None else row.last_seq) + 1
    spot = SpotPrices(
        0,
        seq,
        effective_at,
        decimal_pairs(_stored(prices)),
        decimal_pairs(_stored(owed)),
    )
    await _check_contract(offer, listing.provider_id, spot, now, db)
    tick = SpotTick(
        offer_id=offer_id,
        policy_id=policy.id,
        seq=seq,
        published_at=now,
        effective_at=effective_at,
        expires_at=effective_at + lifetime,
        prices=_stored(prices),
        provider_prices=_stored(owed),
        source=source,
        published_by=by,
        idempotency_key=idempotency_key,
        index_ewma=index_ewma,
    )
    await tick.save(db=db)
    await _write_current(offer_id, current, pending, tick, now, db)
    logger.info(
        "spot tick {seq} on offer {offer} effective {at}{notice}",
        seq=seq,
        offer=offer_id,
        at=effective_at.isoformat(),
        notice=" (announced)" if effective_at > now else "",
    )
    return tick


async def _write_current(
    offer_id: int,
    current: SpotAsk | None,
    pending: Sequence[SpotAsk],
    tick: SpotTick,
    now: datetime,
    db: Database,
) -> None:
    """Upsert the offer's :class:`SpotCurrent`: the tick in force now (the
    last announced increase that has taken effect, else the current one)
    and the increases still announced — a tick effective now supersedes them
    all, one effective later joins them."""
    in_force = current
    still: list[SpotAsk] = []
    for noticed in pending:
        if noticed.prices.effective_at <= now:
            in_force = noticed
        else:
            still.append(noticed)
    if tick.effective_at <= now:
        in_force = tick_ask(tick)
        still = []
    else:
        still.append(tick_ask(tick))
    if in_force is None:
        raise SpotConflict(
            f"offer {offer_id}: an announced increase with no ask in force before it"
        )
    written = SpotCurrent(
        offer_id=offer_id,
        tick_id=in_force.prices.tick_id,
        policy_id=in_force.policy_id,
        seq=in_force.prices.seq,
        published_at=in_force.published_at,
        effective_at=in_force.prices.effective_at,
        expires_at=in_force.expires_at,
        prices=in_force.prices.prices_json(),
        provider_prices=in_force.prices.provider_prices_json(),
        pending_tick_ids=[ask.prices.tick_id for ask in still],
        last_seq=tick.seq,
    )
    await (
        authority_objects(SpotCurrent, _THIS)
        .using(db)
        .bulk_create(
            [written],
            update_conflicts=True,
            unique_fields=["offer_id"],
            update_fields=[
                "tick_id",
                "policy_id",
                "seq",
                "published_at",
                "effective_at",
                "expires_at",
                "prices",
                "provider_prices",
                "pending_tick_ids",
                "last_seq",
            ],
        )
    )


# ── Pushing: the provider's API ──────────────────────────────────────────────


async def admit_push(provider: Provider) -> None:
    """Count one push call of ``provider``'s organization against
    :data:`SPOT_PUSH_RPM` per minute — 429 past it."""
    admission = await admit(
        injective_join(["mkt-spot-push", str(provider.org_id)]), SPOT_PUSH_RPM, 60
    )
    if not admission.allowed:
        _POSTS.inc_tuple(("rate_limited",))
        raise SpotTooSoon(
            "spot_push_rate",
            f"at most {SPOT_PUSH_RPM} spot pushes a minute per organization",
            60,
            max(1, admission.reset),
        )


@dataclass(frozen=True, slots=True)
class PushSpec:
    """One offer's push as the provider states it."""

    offer_id: int
    prices: Mapping[str, Decimal]
    provider_prices: Mapping[str, Decimal]
    ttl: timedelta | None
    key: str


async def push_tick(
    provider: Provider, push: PushSpec, *, by: int | None, db: Database
) -> PostedTick:
    """A provider's push for one of its own offers (404 for another's — the
    one disclosure answer)."""
    await owned_offer(provider, push.offer_id, db)
    return await post_tick(
        push.offer_id,
        push.prices,
        provider_prices=push.provider_prices,
        ttl=push.ttl,
        source=SpotMode.PUSH,
        key=push.key,
        by=by,
        db=db,
    )


@dataclass(frozen=True, slots=True)
class PushResult:
    """One offer's answer in a batch push: its status and either the tick or
    the refusal's detail (and ``retry_after`` on a 429)."""

    offer_id: int
    status: int
    posted: PostedTick | None = None
    detail: str = ""
    retry_after: int = 0

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "offer_id": self.offer_id,
            "status": self.status,
            "tick": None if self.posted is None else self.posted.to_json(),
            "detail": self.detail,
            "retry_after": self.retry_after,
        }


async def push_ticks(
    provider: Provider, pushes: Sequence[PushSpec], *, by: int | None, db: Database
) -> list[PushResult]:
    """Push each offer in its own transaction; one offer's refusal never
    stops another's post. Answers per offer."""
    if len(pushes) > SPOT_BATCH_MAX:
        raise SpotRefused(f"a batch push names at most {SPOT_BATCH_MAX} offers")
    if len({p.offer_id for p in pushes}) != len(pushes):
        raise SpotRefused("a batch push names each offer once")
    results: list[PushResult] = []
    for push in pushes:
        try:
            posted = await push_tick(provider, push, by=by, db=db)
        except SpotTooSoon as exc:
            results.append(
                PushResult(
                    push.offer_id,
                    429,
                    detail=str(exc.detail),
                    retry_after=exc.retry,
                )
            )
            continue
        except MarketNotFound as exc:
            results.append(PushResult(push.offer_id, 404, detail=str(exc)))
            continue
        except SpotRefused as exc:
            results.append(PushResult(push.offer_id, 400, detail=str(exc)))
            continue
        except SpotConflict as exc:
            results.append(PushResult(push.offer_id, 409, detail=str(exc)))
            continue
        results.append(
            PushResult(push.offer_id, 200 if posted.replayed else 201, posted)
        )
    return results


# ── Reading ──────────────────────────────────────────────────────────────────


def policy_json(policy: SpotPolicy) -> dict[str, JSONValue]:
    return {
        "id": policy.id,
        "offer_id": policy.offer_id,
        "mode": policy.mode.value,
        "currency": policy.currency,
        "metrics": list(policy.metrics),
        "floor": dict(policy.floor),
        "ceiling": dict(policy.ceiling),
        "max_step_bps": policy.max_step_bps,
        "min_interval_seconds": int(policy.min_interval.total_seconds()),
        "default_ttl_seconds": int(policy.default_ttl.total_seconds()),
        "increase_notice_seconds": int(policy.increase_notice.total_seconds()),
        "lock_ttl_seconds": int(policy.lock_ttl.total_seconds()),
        "on_stale": policy.on_stale.value,
        "schedule": None
        if policy.schedule_window_id is None or policy.schedule_prices is None
        else {
            "window_id": policy.schedule_window_id,
            "prices": {
                state: dict(prices) for state, prices in policy.schedule_prices.items()
            },
        },
        "formula": None if policy.formula is None else dict(policy.formula),
        "suspended": policy.suspended,
        "valid_from": policy.valid_from.isoformat(),
        "valid_until": None
        if policy.valid_until is None
        else policy.valid_until.isoformat(),
    }


def _ask_json(ask: SpotAsk) -> dict[str, JSONValue]:
    return {
        "tick_id": ask.prices.tick_id,
        "seq": ask.prices.seq,
        "effective_at": ask.prices.effective_at.isoformat(),
        "expires_at": ask.expires_at.isoformat(),
        "prices": dict(ask.prices.prices_json()),
        "provider_prices": dict(ask.prices.provider_prices_json()),
    }


async def spot_view(
    provider: Provider, offer_id: int, db: Database
) -> dict[str, JSONValue]:
    """``provider``'s offer's spot state as stored: the policy in force, the
    current tick and the announced increases (404 for another's offer)."""
    offer = await owned_offer(provider, offer_id, db)
    now = utc_now()
    policy = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=offer.id)
        .current(now)
        .first()
    )
    row = await SpotCurrent.objects.using(db).filter(offer_id=offer.id).first()
    pending = () if row is None else (await pending_asks([row], db)).get(offer.id, ())
    return {
        "offer_id": offer.id,
        "policy": None if policy is None else policy_json(policy),
        "current": None if row is None else _ask_json(current_ask(row)),
        "pending": [_ask_json(ask) for ask in pending],
        "last_seq": 0 if row is None else row.last_seq,
    }


__all__ = [
    "POLICY_MIN_INTERVAL",
    "SCHEDULED",
    "SPOT_BATCH_MAX",
    "SPOT_NS",
    "SPOT_PUSH_RPM",
    "PostedTick",
    "PushResult",
    "PushSpec",
    "SpotConflict",
    "SpotPolicySpec",
    "SpotRefused",
    "SpotSuspended",
    "SpotTooSoon",
    "Notice",
    "PolicyChange",
    "SoldAt",
    "Suspension",
    "admit_policy_change",
    "admit_push",
    "ask_in_force",
    "change_could_raise",
    "end_spot_policy",
    "lift_spot_suspension",
    "lingering_policy",
    "notice_in_force",
    "post_tick",
    "post_tick_held",
    "push_tick",
    "push_ticks",
    "schedule_window",
    "set_spot_policy",
    "spot_now",
    "spot_view",
    "suspend_spot",
]
