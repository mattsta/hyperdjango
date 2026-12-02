"""Price subscriptions: telling a customer an ask moved (``spot.price_moved``).

An organization subscribes to a model's asks per metric
(:class:`~services.marketplace.models.SpotSubscription`, at most
:data:`~services.marketplace.models.SPOT_SUBSCRIPTIONS_PER_ORG` per
organization and :data:`~services.marketplace.models.SPOT_SUBSCRIPTIONS_PER_MODEL`
per model — what one tick can fan out to is bounded): below a
price, above a price, or a move of at least so many basis points. Prices are
per the metric's CANONICAL unit (per token, per second — the unit a bid is
stated in, U1): offers of one model may price a metric per million tokens or
per token on their cards, and one threshold means the same money on every
one of them.

**Judged after the tick commits.** The tick table is the log: a fold
(:func:`announce_ticks`) reads the ticks committed since its watermark
(:mod:`hyperdjango.watermarks` — once each, in id order, a hole waited for,
the cursor moved in the transaction of the events it emits) and, per tick,
calls :func:`announce_price_moved`: the subscriptions of the offer's model
(one indexed read; none — the common case — ends there), each judged on the
move from the ask the offer had posted before this tick (the tick of the
previous seq) to this one — never in the post's transaction, so no
subscriber, however many, holds a provider's post or the market-wide spot
watch. The fold runs on an idle worker of the webhook queue every
:data:`MOVES_EVERY_SECONDS` in every process (:func:`install_price_moves`;
concurrent folds stand down on the cursor) and on the minute scheduler as a
backstop; a tick folded more than :data:`MOVE_MAX_AGE` after it was posted
is passed unannounced (an alert that late is noise):

* ``below`` — the new ask is under ``value`` and the previous was not (a
  crossing: a stream of ticks under the line is one event, not one per
  tick);
* ``above`` — the new ask is over ``value`` and the previous was not;
* ``change_bps`` — the ask moved by at least ``value`` basis points of the
  previous one.

A first ask (none before it) crosses whichever line it is past. An event
goes only for an offer on sale when the tick was posted
(:func:`~services.marketplace.market.offers_on_sale`: a draft or in-review
listing posting ahead of launch, a paused or retired one, is named to
nobody) and only to an organization the offer may be shown to
(:func:`~services.marketplace.market.disclosed_to` — the one disclosure
rule: an offer whose allow rules do not take the organization in is never
named to it). Each event is emitted through the platform's outbox under the
id ``spot-moved:<tick>:<subscription>`` — exactly once per subscription per
tick, whatever retries — and its deliveries commit or roll back with the
fold's move past the tick. Counted in ``hyperdjango_marketplace_spot_price_moved_total``.

The payload: the offer (id, listing, provider slug, model slug), the metric,
the old and new ask per canonical unit and as posted (card unit), the tick's
seq and effective instant, and the subscription.

Usage:
    sub = await subscribe(org_id, model_id, "tokens_out", ThresholdKind.BELOW,
                          Decimal("0.000002"), by=user_id, db=db)
    run = await announce_ticks(db)            # the fold (idle worker, scheduler)
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.locks import locked_key
from hyperdjango.metrics_catalog import METRICS
from hyperdjango.pricing import PRICING_CONTEXT, quantize_for_ledger
from hyperdjango.telemetry.metrics import Counter
from hyperdjango.types import JSONValue
from hyperdjango.units import decimal_of_fraction
from hyperdjango.watermarks import commit_batch, next_batch
from hyperdjango.webhooks import emit
from hyperdjango.write_authority import authority_objects
from services.marketplace.market import (
    MarketNotFound,
    canonical_per,
    disclosed_to,
    load_offer_cards,
    offers_on_sale,
    rules_in_force,
)
from services.marketplace.models import (
    SPOT_SUBSCRIPTIONS_PER_MODEL,
    SPOT_SUBSCRIPTIONS_PER_ORG,
    CatalogModel,
    Listing,
    Offer,
    PriceParty,
    Provider,
    SpotSubscription,
    SpotTick,
    ThresholdKind,
)
from services.marketplace.notifications import SPOT_PRICE_MOVED, org_owner

_THIS = sys.modules[__name__]

SUBSCRIPTION_LOCK = "mkt_spot_subscriptions"
"""An organization's subscriptions are counted and added under this key."""

MODEL_SUBSCRIPTION_LOCK = "mkt_spot_model_subscriptions"
"""A model's subscriptions are counted and added under this key (taken after
the organization's, always in that order)."""

BPS = Decimal(10_000)

PRICE_MOVED = Counter(
    "hyperdjango_marketplace_spot_price_moved_total",
    "spot.price_moved events emitted (one per subscription per tick it crossed)",
)


class SubscriptionRefused(ValueError):
    """A subscription the verbs cannot accept as stated (400)."""


class SubscriptionsFull(ValueError):
    """The organization, or the model, already holds as many subscriptions
    as it may (409)."""


register_exception_status(SubscriptionRefused, 400, safe_detail=True)
register_exception_status(SubscriptionsFull, 409, safe_detail=True)


# ── The verbs ────────────────────────────────────────────────────────────────


async def subscribe(
    org_id: int,
    model_id: int,
    metric: str,
    kind: ThresholdKind,
    value: Decimal,
    *,
    by: int | None,
    db: Database,
) -> SpotSubscription:
    """Add a subscription for ``org_id``: 400 for a metric not in the
    catalog or a value that is not an exact non-negative amount (a whole
    number of basis points for ``change_bps``, above zero); 409 past
    :data:`SPOT_SUBSCRIPTIONS_PER_ORG` for the organization or
    :data:`SPOT_SUBSCRIPTIONS_PER_MODEL` for the model."""
    if METRICS.get(metric) is None:
        raise SubscriptionRefused(f"{metric!r} is not a metric of the catalog")
    if not value.is_finite() or value < 0 or quantize_for_ledger(value) != value:
        raise SubscriptionRefused(
            "value is an exact non-negative amount at the ledger's scale"
        )
    if kind is ThresholdKind.CHANGE_BPS and (value != value.to_integral() or value < 1):
        raise SubscriptionRefused(
            "a change_bps value is a whole number of basis points"
        )
    async with db.transaction():
        await locked_key(db, SUBSCRIPTION_LOCK, org_id)
        held = await SpotSubscription.objects.using(db).filter(org_id=org_id).count()
        if held >= SPOT_SUBSCRIPTIONS_PER_ORG:
            raise SubscriptionsFull(
                f"an organization holds at most {SPOT_SUBSCRIPTIONS_PER_ORG} price "
                "subscriptions; remove one first"
            )
        await locked_key(db, MODEL_SUBSCRIPTION_LOCK, model_id)
        on_model = (
            await SpotSubscription.objects.using(db).filter(model_id=model_id).count()
        )
        if on_model >= SPOT_SUBSCRIPTIONS_PER_MODEL:
            raise SubscriptionsFull(
                f"model {model_id} has {SPOT_SUBSCRIPTIONS_PER_MODEL} price "
                "subscriptions, the most one model carries"
            )
        row = SpotSubscription(
            org_id=org_id,
            model_id=model_id,
            metric=metric,
            threshold_kind=kind,
            value=value,
            created_by=by,
        )
        await authority_objects(SpotSubscription, _THIS).using(db).bulk_create([row])
        return row


async def unsubscribe(org_id: int, subscription_id: int, db: Database) -> None:
    """Remove one of ``org_id``'s subscriptions (404 for another's, as for
    one that does not exist)."""
    removed = (
        await authority_objects(SpotSubscription, _THIS)
        .using(db)
        .filter(id=subscription_id, org_id=org_id)
        .delete()
    )
    if not removed:
        raise MarketNotFound(f"subscription {subscription_id} does not exist")


async def subscriptions_of(org_id: int, db: Database) -> list[SpotSubscription]:
    return (
        await SpotSubscription.objects.using(db)
        .filter(org_id=org_id)
        .order_by("id")
        .all()
    )


def subscription_json(
    row: SpotSubscription, model_slug: str | None = None
) -> dict[str, JSONValue]:
    return {
        "id": row.id,
        "model_id": row.model_id,
        "model": model_slug,
        "metric": row.metric,
        "threshold": row.threshold_kind.value,
        "value": format(row.value.normalize(PRICING_CONTEXT), "f"),
        "created_at": row.created_at.isoformat(),
    }


# ── Judging a move ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PriceMove:
    """A tick the post verb wrote: its offer, the offer's listing, provider
    and model, the tick, and the offer's previous ask (metric → amount per
    the card's unit; ``None``: the offer's first)."""

    offer_id: int
    listing_id: int
    provider_id: int
    model_id: int
    tick: SpotTick
    previous: Mapping[str, Decimal] | None


def crossed(
    kind: ThresholdKind, value: Decimal, before: Decimal | None, after: Decimal
) -> bool:
    """Whether a move from ``before`` to ``after`` (per canonical unit)
    meets a subscription (module docstring). Pure."""
    match kind:
        case ThresholdKind.BELOW:
            return after < value and (before is None or before >= value)
        case ThresholdKind.ABOVE:
            return after > value and (before is None or before <= value)
        case ThresholdKind.CHANGE_BPS:
            if before is None or before == after:
                return False
            if before == 0:
                return True
            moved = PRICING_CONTEXT.divide(
                PRICING_CONTEXT.multiply(abs(after - before), BPS), before
            )
            return moved >= value
    return False


def _per_canonical(amount: Decimal, per: Decimal) -> Decimal:
    return decimal_of_fraction(Fraction(amount) / Fraction(per), "price")


def _text(amount: Decimal | None) -> str | None:
    return None if amount is None else format(amount.normalize(PRICING_CONTEXT), "f")


async def announce_price_moved(move: PriceMove, db: Database) -> int:
    """Emit ``spot.price_moved`` for every subscription ``move`` meets, in
    the caller's transaction (module docstring); how many were emitted."""
    metrics = sorted(move.tick.prices)
    subs = (
        await SpotSubscription.objects.using(db)
        .filter(model_id=move.model_id, metric__in=metrics)
        .order_by("id")
        .all()
    )
    if not subs:
        return 0
    # An offer not on sale (a draft or in-review listing posting ahead of
    # launch, a paused or retired one) is named to nobody.
    if move.offer_id not in await offers_on_sale(
        [move.offer_id], move.tick.published_at, None, db
    ):
        return 0
    cards = (await load_offer_cards([move.offer_id], db)).get(move.offer_id)
    if cards is None or not cards.cards:
        return 0
    # One unit per metric across the offer's cards (checked when its spot
    # policy was set): the first card says it for all.
    card = cards.cards[0]
    per: dict[str, Decimal] = {}
    unit: dict[str, str] = {}
    for metric in metrics:
        row = card.base.row(PriceParty.CUSTOMER, metric)
        if row is not None:
            per[metric] = canonical_per(row.per, row.unit)
            unit[metric] = f"{row.per} {row.unit}"
    rules = await rules_in_force([move.offer_id], move.tick.published_at, db)
    offer_rules = rules.get(move.offer_id, [])
    provider = await Provider.objects.using(db).filter(id=move.provider_id).first()
    model = await CatalogModel.objects.using(db).filter(id=move.model_id).first()
    emitted = 0
    for sub in subs:
        if sub.metric not in per:
            continue
        viewer = (
            move.provider_id
            if provider is not None and provider.org_id == sub.org_id
            else None
        )
        if not disclosed_to(offer_rules, sub.org_id, move.provider_id, viewer):
            continue
        after_card = Decimal(move.tick.prices[sub.metric])
        before_card = None if move.previous is None else move.previous.get(sub.metric)
        after = _per_canonical(after_card, per[sub.metric])
        before = (
            None
            if before_card is None
            else _per_canonical(before_card, per[sub.metric])
        )
        if not crossed(sub.threshold_kind, sub.value, before, after):
            continue
        await emit(
            org_owner(sub.org_id),
            SPOT_PRICE_MOVED,
            {
                "subscription_id": sub.id,
                "threshold": sub.threshold_kind.value,
                "value": _text(sub.value),
                "offer_id": move.offer_id,
                "listing_id": move.listing_id,
                "provider": None if provider is None else provider.slug,
                "model": None if model is None else model.slug,
                "metric": sub.metric,
                "old_ask": _text(before),
                "new_ask": _text(after),
                "old_ask_card": _text(before_card),
                "new_ask_card": _text(after_card),
                "card_unit": unit[sub.metric],
                "seq": move.tick.seq,
                "effective_at": move.tick.effective_at.isoformat(),
            },
            event_id=f"spot-moved:{move.tick.id}:{sub.id}",
            db=db,
        )
        emitted += 1
        PRICE_MOVED.inc()
    return emitted


# ── The fold: ticks committed since the watermark ───────────────────────────

MOVES_CURSOR = "marketplace.spot_moves"
"""The watermark the price-moved fold keeps over the tick table."""

MOVES_BATCH = 200
"""Ticks one step of the fold reads."""

MOVES_STEPS = 10
"""Steps one run of the fold takes at most (the next run continues)."""

MOVE_MAX_AGE = timedelta(hours=1)
"""A tick folded later than this after it was posted is passed unannounced."""

MOVES_EVERY_SECONDS = 2.0
"""How often an idle webhook worker runs the fold, per process."""


@dataclass(frozen=True, slots=True)
class MovesRun:
    """What one run of the fold did: ticks folded, events emitted, ticks
    passed too late to announce, and whether it stopped at a hole (a tick
    whose transaction has not committed yet — the next run folds it)."""

    ticks: int
    emitted: int
    stale: int
    blocked: bool


async def _moves(ticks: Sequence[SpotTick], db: Database) -> list[PriceMove]:
    """Each tick as the move it made: its offer's listing, provider and
    model, and the ask the offer had posted just before it (the previous
    seq's; ``None``: its first, or one swept long ago)."""
    offers = {
        o.id: o
        for o in await Offer.objects.using(db)
        .filter(id__in=sorted({t.offer_id for t in ticks}))
        .all()
    }
    listings = {
        row.id: row
        for row in await Listing.objects.using(db)
        .filter(id__in=sorted({o.listing_id for o in offers.values()}))
        .all()
    }
    before = {
        (int(row["offer_id"]), int(row["seq"])): {
            code: Decimal(text) for code, text in row["prices"].items()
        }
        for row in await db.query(
            "SELECT t.offer_id, t.seq, t.prices FROM mkt_spot_ticks t "
            "JOIN unnest($1::int[], $2::bigint[]) AS p(offer_id, seq) "
            "ON t.offer_id = p.offer_id AND t.seq = p.seq",
            [t.offer_id for t in ticks],
            [t.seq - 1 for t in ticks],
        )
    }
    moves: list[PriceMove] = []
    for tick in ticks:
        offer = offers.get(tick.offer_id)
        listing = None if offer is None else listings.get(offer.listing_id)
        if listing is None:
            continue
        moves.append(
            PriceMove(
                tick.offer_id,
                listing.id,
                listing.provider_id,
                listing.model_id,
                tick,
                before.get((tick.offer_id, tick.seq - 1)),
            )
        )
    return moves


async def announce_ticks(db: Database, *, limit: int = MOVES_BATCH) -> MovesRun:
    """Fold the ticks committed since the watermark into ``spot.price_moved``
    events (module docstring) — at most :data:`MOVES_STEPS` steps of
    ``limit`` ticks, each step one transaction holding the cursor (a
    concurrent run stands down)."""
    folded = emitted = stale = 0
    blocked = False
    for _step in range(MOVES_STEPS):
        async with db.transaction():
            batch = await next_batch(MOVES_CURSOR, SpotTick, db=db, limit=limit)
            if batch is None:
                break
            for move in await _moves(batch.rows, db):
                if batch.snapshot.at - move.tick.published_at > MOVE_MAX_AGE:
                    stale += 1
                    continue
                emitted += await announce_price_moved(move, db)
            await commit_batch(batch, db)
        folded += len(batch.rows)
        blocked = batch.blocked
        if blocked or batch.read < limit:
            break
    return MovesRun(folded, emitted, stale, blocked)


def install_price_moves(queue: JobQueue) -> None:
    """Run the fold on ``queue``'s idle workers every
    :data:`MOVES_EVERY_SECONDS` (the webhook queue: its events are
    deliveries on it)."""
    db = queue.db

    async def fold() -> None:
        await announce_ticks(db)

    queue.on_idle(
        "marketplace.spot_price_moves", fold, every_seconds=MOVES_EVERY_SECONDS
    )


for _cls in (PriceMove, MovesRun):
    pin_class(_cls)
