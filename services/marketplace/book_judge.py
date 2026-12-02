"""Whether a resting bid crosses: the accept's own stages, batched per
organization (the design's §6).

**A bid crosses iff the accept's stages 1–7 keep a line for it** —
:func:`~services.marketplace.accept.screen_orders`, the one pipeline accept,
quote, explain, fallback and batch run, called with the request the bid
stands for (:func:`~services.marketplace.book_terms.bid_order`) for its
organization, principal (key, app, roles) and policy body. So everything a
live request is judged by judges the bid: modifiers and promotions (the
net), contracts (a capped bid only on terms that honour one), access rules
and private offers (an offer the organization may not buy is never a line
— ``market_view`` for the customer, ``quote_in_view``'s refusals),
predicate-keyed offers (the request shape picks the offer of a listing),
the policy's masks and the per-unit and per-request caps (stage 7, with the
accept's own :class:`~services.marketplace.accept.RequestBids`, built inside
``screen_orders``). Nothing here re-implements a stage. After them:

* **self-match** — a line of the bidder's own organization's offer is never
  a cross (a provider never buys from itself);
* **disclosure at judgement** — a line is kept only for an offer the
  organization may be shown (:func:`~services.marketplace.market.disclosed_to`
  over the rules the view read), so an announcement never names one;
* **CAPACITY** — what a capacity bid buys is seats for the instrument's
  term: a line is kept only where the card's seat-hour price (exact) is
  within the bid's ``seat_hour_limit`` and its deployment has a seat free
  for the whole term (the book's own size row); the bid crosses only when
  the lines' distinct deployments hold at least its ``min_fill`` seats
  between them — the all-or-nothing a FIRM fill is judged by
  (:mod:`services.marketplace.book_fill`). A capacity line is kept only
  where the seats can be SOLD to the organization under the terms in force
  (:func:`~services.marketplace.capacity.seat_sale_terms`, the
  reservation's own test): a crossing FIRM bid is one its fill can buy.
  Each line carries its deployment and its exact seat-hour price, what a
  fill reserves at.

**Batched per organization**: the bids of one organization under one key
and app are one ``screen_orders`` call — one market view, one discount
read, one quote per shape. The spot asks are read from the tables
(``fresh_spot``), never a board a recheck behind the book the step just
recomputed.

**Folded first.** Every bid judged is folded again through
:func:`~services.marketplace.book_terms.fold_bid` (the organization's
policies and binding ceilings in force now); a fold refused suspends the
bid (``bid_above_ceiling``, or the refusal's name) and a fold allowed
resumes a suspended one. Before that, its principal's standing
(:func:`~services.marketplace.book_terms.standing`): one that may no longer
stand behind it cancels it.

Pure of writes: :func:`judge` answers :class:`Verdict` values and the book
job (:mod:`services.marketplace.book`) writes what they change.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.pricing import LEDGER_SCALE, quantity, round_for_display
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from services.marketplace.accept import RequestOrder, screen_orders
from services.marketplace.book_rows import BookRows, InstrumentInfo
from services.marketplace.book_terms import Standings, bid_order, fold_bid, standing
from services.marketplace.capacity import seat_sale_terms
from services.marketplace.contracts import NoContract
from services.marketplace.market import (
    SEAT_HOURS,
    QuoteLine,
    disclosed_to,
    viewer_provider_id,
)
from services.marketplace.models import (
    BidState,
    CatalogModel,
    FulfillmentMode,
    InstrumentClass,
    PriceParty,
    Provider,
    RestingBid,
    ServiceTier,
)
from services.marketplace.routing import RoutingPolicyRefused
from services.marketplace.traffic import UnratableSale

REASON_MAX = 200


@dataclass(frozen=True, slots=True)
class CrossLine:
    """One offer a bid crosses, as its organization is told of it: the
    offer, its listing and provider, and the price the bid would pay there
    (the net for its stated request on RATE, the seat-hour price on
    CAPACITY)."""

    offer_id: int
    listing_id: int
    provider: str
    price: Decimal
    deployment_id: int | None = None
    seat_hour: Fraction | None = None
    """CAPACITY: the deployment the seats are on and the exact seat-hour
    price (``price`` is it at the ledger's scale) — what a fill reserves
    at. Never announced."""

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "offer_id": self.offer_id,
            "listing_id": self.listing_id,
            "provider": self.provider,
            "price": str(quantity(self.price)),
        }


@dataclass(frozen=True, slots=True)
class Verdict:
    """What one judgement made of one bid: its state (``cancelled`` with
    the reason its principal no longer stands, ``suspended`` with the
    refusal of its fold, else ``open``), and — open — whether it crosses,
    every line kept in the order the pipeline gave (best first), the best
    offer and price."""

    bid_id: int
    state: BidState
    reason: str
    lines: tuple[CrossLine, ...]

    @property
    def crossing(self) -> bool:
        return bool(self.lines)

    @property
    def best(self) -> CrossLine | None:
        return self.lines[0] if self.lines else None


def _refusal_reason(exc: RoutingPolicyRefused) -> str:
    """A fold's refusal as a suspension's reason: its error names, the
    ``bid_above_ceiling`` sources after the name."""
    parts: list[str] = []
    for name in sorted(exc.errors):
        values = exc.errors[name]
        parts.append(f"{name}:{','.join(values)}" if values else name)
    text = ";".join(parts) or "policy_refused"
    return text[:REASON_MAX]


def _seat_hour_price(line: QuoteLine) -> Fraction | None:
    row = line.selection.row(PriceParty.CUSTOMER, SEAT_HOURS)
    if row is None:
        return None
    return Fraction(row.amount) / Fraction(row.per)


@dataclass(frozen=True, slots=True)
class Catalog:
    """The catalog rows of the instrument judged."""

    model: CatalogModel
    mode: FulfillmentMode
    tier: ServiceTier


async def judge(
    info: InstrumentInfo,
    catalog: Catalog,
    rows: BookRows,
    bid_ids: Collection[int],
    at: datetime,
    db: Database,
    *,
    market_at: datetime,
) -> list[Verdict]:
    """Judge ``bid_ids`` of the book ``rows`` (module docstring): standing,
    fold, then stages 1–7 per organization, principal and app. One verdict
    per bid, in bid id order.

    Two instants, the book step's (:class:`~services.marketplace.models.BookSnapshot`):
    a principal's standing — the operator's suspensions, its key — at ``at``,
    the database's clock at the instrument's lock; the market the stages
    read — offers, rules, cards, promotions, contracts, spot, reserved
    seats, every one written on the platform's clock — at ``market_at``, the
    instant a live accept would judge them at."""
    if not bid_ids:
        return []
    bids = (
        await RestingBid.objects.using(db)
        .filter(id__in=sorted(set(bid_ids)))
        .order_by("id")
        .all()
    )
    standings = await standing(bids, at, db)
    verdicts: dict[int, Verdict] = {}
    groups: dict[tuple[int, int | None, int | None], list[RestingBid]] = {}
    for bid in bids:
        reason = standings.reasons.get(bid.id)
        if reason is not None:
            verdicts[bid.id] = Verdict(bid.id, BidState.CANCELLED, reason, ())
            continue
        groups.setdefault((bid.org_id, bid.app_id, bid.key_id), []).append(bid)
    for (org_id, app_id, key_id), held in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0, kv[0][2] or 0)
    ):
        try:
            # One savepoint per group: a statement its fold or screen fails
            # aborts only it, never the step's transaction.
            async with db.transaction():
                verdicts.update(
                    await _judge_group(
                        info,
                        catalog,
                        rows,
                        held,
                        standings,
                        org_id,
                        app_id,
                        key_id,
                        market_at,
                        db,
                    )
                )
        # blind-except: one organization's judgement failing (a policy mask
        # past the registry, a defect in its terms) must not roll back the
        # book's step for every other organization, the asks, the watches and
        # the expired holds; the group is skipped this step — no verdict, no
        # move — counted by exception class and logged, and the doctor's
        # book_bids_unjudged names bids left unjudged.
        except Exception as exc:
            _skipped(exc, held)
    return [verdicts[bid.id] for bid in bids if bid.id in verdicts]


async def _judge_group(
    info: InstrumentInfo,
    catalog: Catalog,
    rows: BookRows,
    held: Sequence[RestingBid],
    standings: Standings,
    org_id: int,
    app_id: int | None,
    key_id: int | None,
    market_at: datetime,
    db: Database,
) -> dict[int, Verdict]:
    """Each bid folded again, then stages 1–7 for the ones its fold allows —
    one organization's bids under one app and key (module docstring): their
    verdicts, by bid id."""
    judged: dict[int, Verdict] = {}
    sellable: dict[int, bool] = {}
    allowed: list[RestingBid] = []
    for bid in held:
        try:
            await fold_bid(bid, info.currency, standings.roles_of(bid), db)
        except RoutingPolicyRefused as exc:
            judged[bid.id] = Verdict(
                bid.id, BidState.SUSPENDED, _refusal_reason(exc), ()
            )
            continue
        allowed.append(bid)
    held = allowed
    if not held:
        return judged
    orders: list[RequestOrder] = [
        bid_order(bid, info, standings.roles_of(bid)) for bid in held
    ]
    screened = await screen_orders(
        orders,
        catalog.model,
        catalog.mode,
        catalog.tier,
        market_at,
        org_id=org_id,
        app_id=app_id,
        key_id=key_id,
        db=db,
        fresh_spot=True,
    )
    viewer = await viewer_provider_id(org_id, db)
    slugs = await _slugs({line.provider_id for s in screened for line in s.lines}, db)
    for bid, found in zip(held, screened, strict=True):
        kept: list[tuple[Fraction, int, CrossLine]] = []
        capacity_free: dict[int, int] = {}
        for line in found.lines:
            if line.provider_id == viewer:
                continue
            if not disclosed_to(
                found.view.rules.get(line.offer_id, []),
                org_id,
                line.provider_id,
                viewer,
            ):
                continue
            price: Fraction = Fraction(line.price)
            shown = line.price
            exact: Fraction | None = None
            if info.kind is InstrumentClass.CAPACITY:
                per_hour = _seat_hour_price(line)
                size = (
                    None
                    if line.deployment_id is None
                    else rows.sizes.get(line.deployment_id)
                )
                if (
                    per_hour is None
                    or bid.seat_hour_limit is None
                    or per_hour > Fraction(bid.seat_hour_limit)
                    or size is None
                    or size.free < 1
                    or not await _sellable(line, org_id, market_at, db, sellable)
                ):
                    continue
                capacity_free[size.deployment_id] = size.free
                price = per_hour
                exact = per_hour
                # Announced at the ledger's scale; the comparison above
                # was exact.
                shown = round_for_display(per_hour, LEDGER_SCALE)
            kept.append(
                (
                    price,
                    line.offer_id,
                    CrossLine(
                        line.offer_id,
                        line.listing_id,
                        slugs.get(line.provider_id, ""),
                        shown,
                        line.deployment_id if exact is not None else None,
                        exact,
                    ),
                )
            )
        if info.kind is InstrumentClass.CAPACITY and sum(capacity_free.values()) < (
            bid.min_fill or 1
        ):
            kept = []
        kept.sort(key=lambda item: (item[0], item[1]))
        judged[bid.id] = Verdict(
            bid.id, BidState.OPEN, "", tuple(item[2] for item in kept)
        )
    return judged


async def _sellable(
    line: QuoteLine, org_id: int, at: datetime, db: Database, seen: dict[int, bool]
) -> bool:
    """Whether seats on ``line`` can be sold to ``org_id`` under the terms in
    force — the reservation's own test
    (:func:`~services.marketplace.capacity.seat_sale_terms`), once per offer
    per group."""
    known = seen.get(line.offer_id)
    if known is not None:
        return known
    try:
        await seat_sale_terms(line, org_id, at, f"offer {line.offer_id}", db)
        seen[line.offer_id] = True
    except NoContract, UnratableSale:
        seen[line.offer_id] = False
    return seen[line.offer_id]


BOOK_JUDGE_SKIPPED = CounterVec(
    "hyperdjango_marketplace_book_judge_skipped_total",
    "Bid groups (or single bids at their fold) the book step could not judge "
    "and skipped this step — no verdict, no move — by exception class",
    ["reason"],
)


def _skipped(exc: Exception, held: Sequence[RestingBid]) -> None:
    BOOK_JUDGE_SKIPPED.inc_tuple((type(exc).__name__,))
    logger.warning(
        "marketplace: book judgement of {n} bid(s) of organization {org} "
        "skipped this step: {kind}: {error}",
        n=len(held),
        org=held[0].org_id if held else 0,
        kind=type(exc).__name__,
        error=str(exc)[:REASON_MAX],
    )


async def _slugs(provider_ids: Collection[int], db: Database) -> Mapping[int, str]:
    if not provider_ids:
        return {}
    return {
        p.id: p.slug
        for p in await Provider.objects.using(db)
        .filter(id__in=sorted(provider_ids))
        .all()
    }


def lines_json(lines: Sequence[CrossLine]) -> list[JSONValue]:
    return [line.to_json() for line in lines]


for _cls in (CrossLine, Verdict, Catalog):
    pin_class(_cls)
