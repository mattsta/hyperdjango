"""Promotions and funded discounts: who pays for a lower price, stated as terms.

A discount lowers what the CUSTOMER pays below the list amount its frozen
card prices. Someone funds the difference, and the ledger says who:

* the **platform** — a ``promo_expense`` line on the platform's own book;
* the **provider** — a debit on its payable: it is owed that much less.

Two things give a sale a discount, both frozen at accept:

* its **contract's terms** (:class:`~services.marketplace.models.Contract`
  ``provider_funding_bps`` / ``platform_funding_bps`` — a customer rider is
  the usual carrier, a customer-specific term);
* its **promotions** (:class:`~services.marketplace.models.Modifier`) — a
  percent or a fixed amount per unit of one dimension, scoped to an offer, a
  listing and/or a customer, for a span of time, published by the operator
  (platform-funded) or by a provider on its own listings (provider-funded).
  :func:`promotions_for_sale` names the ones in scope at the accept instant
  and the snapshot keeps their ids; one that starts later never reaches the
  request, one that ends before its usage arrives still does.

**The stacking rule** (:func:`discounts_for`, pure). Per priced dimension of
a rated line, with ``L`` its list amount at ledger scale:

1. the contract's funded discount — the provider's share, then the
   platform's — each ``bps × L``;
2. the promotions that apply (their dimension, and their predicate asked by
   the one matcher with the rated facts): every stackable one, highest
   ``priority`` first then the lower id; or, when any applying one is
   ``exclusive``, only the highest-ranked exclusive one. Exclusivity is among
   promotions: it never removes the contract's own terms;
3. each is computed on ``L`` (discounts add, never compound) and quantized
   once, half-even; each is taken in that order up to what is left of ``L``,
   so the customer pays ``L − Σ discounts ≥ 0`` and is never credited.

**Which metrics a promotion reaches.** One that names no ``dimension``
discounts every line the frozen card prices for the customer — every metric
the card sells alike (input tokens, reasoning tokens, cached input tokens,
seconds of audio …), each line on its own list amount, so a card that sells
more metrics is discounted on each of them. One that names a dimension
discounts that metric only, on whichever card sells it: a card that does not
sell it has no list amount to take it from. A fixed promotion always names
its metric: an amount per ``per`` of any unit of the metric's dimension
("0.07 per million tokens", "0.01 per minute"), applied to the line's
billed canonical quantity. The contract's funded shares follow the same rule
as a promotion naming none.

How the rest of the line splits (the take on the list or the discounted
amount, the provider's payable, the balance) is the rater's
(:mod:`services.marketplace.rating`).

Usage:
    promo = await fund_platform_promotion(spec, by=uid, db=db)
    ids = await promotions_for_sale(offer_id=o, listing_id=l,
                                    customer_org_id=c, at=now, db=db)
    found = discounts_for(ListLine(dimension, quantity, listed), terms)
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.immortal_compat import immortal
from hyperdjango.metrics_catalog import METRICS, metric_of
from hyperdjango.orgs import Organization
from hyperdjango.pricing import PRICING_CONTEXT, quantity, quantize_for_ledger
from hyperdjango.types import JSONValue
from hyperdjango.units import UnitError, unit_of
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.contracts import BPS_PER_WHOLE
from services.marketplace.market import (
    SEAT_HOURS,
    MarketNotFound,
    canonical_per,
    compiled_predicates,
    owned_listing,
    owned_offer,
)
from services.marketplace.models import (
    Contract,
    FundedBy,
    Listing,
    MetricDirection,
    MetricKind,
    Modifier,
    ModifierKind,
    Offer,
    Predicate,
    Provider,
    RequestSnapshot,
    Reservation,
)
from services.marketplace.policy import CompiledPredicate, RequestFacts, load_metrics

PLATFORM_OWNER = "platform"
"""The owner of every platform-funded promotion."""

MAX_PRIORITY = 1000
"""Priorities a promotion may carry: ``[-MAX_PRIORITY, MAX_PRIORITY]``."""

_CODE = immortal(re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z"))

_BPS = Decimal(BPS_PER_WHOLE)


class PromotionRefused(ValueError):
    """A promotion that cannot be published as stated."""


register_exception_status(PromotionRefused, 400, safe_detail=True)


# ── The stacking rule (pure) ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CompiledModifier:
    """A stored promotion's terms, ready to apply: what the rater needs of a
    :class:`~services.marketplace.models.Modifier` and nothing it may not
    change (its span is not here: the snapshot already decided it was in
    force at accept)."""

    id: int
    code: str
    kind: ModifierKind
    percent_bps: int | None
    amount: Decimal | None
    per: Decimal | None
    """A fixed promotion's ``per`` in its metric's CANONICAL unit (a
    promotion written per million tokens is per 1,000,000; per minute of
    audio, per 60 seconds) — what a rated line's billed quantity is in."""
    dimension: str | None
    funded_by: FundedBy
    exclusive: bool
    priority: int
    predicate: CompiledPredicate | None

    @property
    def rank(self) -> tuple[int, int]:
        """Stacking order, ascending: higher priority first, then the lower
        id."""
        return (-self.priority, self.id)

    def applies(
        self,
        dimension: str,
        facts: RequestFacts | None,
        listing_id: int,
        offer_mask: int,
    ) -> bool:
        """Whether this promotion lowers ``dimension`` of a sale described by
        ``facts`` on ``listing_id``, on an offer whose attribute mask is
        ``offer_mask``: its dimension (any when it names none) and its
        predicate (none, or one the matcher says holds — never when the
        sale's facts are not known)."""
        if self.dimension is not None and self.dimension != dimension:
            return False
        if self.predicate is None:
            return True
        return facts is not None and self.predicate.matches(
            facts, listing_id, offer_mask
        )

    def discount_on(self, listed: Decimal, units: Decimal) -> Decimal:
        """What this promotion takes off a line of ``units`` listed at
        ``listed``, before the cap, at ledger scale."""
        if self.kind is ModifierKind.PERCENT:
            if self.percent_bps is None:
                raise PromotionRefused(f"promotion {self.code} states no percent")
            return quantize_for_ledger(
                PRICING_CONTEXT.multiply(
                    listed, PRICING_CONTEXT.divide(Decimal(self.percent_bps), _BPS)
                )
            )
        if self.amount is None or self.per is None:
            raise PromotionRefused(f"promotion {self.code} states no fixed amount")
        return quantize_for_ledger(
            PRICING_CONTEXT.divide(
                PRICING_CONTEXT.multiply(self.amount, units), self.per
            )
        )


@dataclass(frozen=True, slots=True)
class DiscountTerms:
    """Everything that may discount one sale: its contract's funded shares,
    its frozen promotions, and what the matcher is told about the sale
    (``facts`` — ``None`` when there are none to ask, as for a reservation,
    so a promotion with a predicate never applies)."""

    provider_funding_bps: int = 0
    platform_funding_bps: int = 0
    modifiers: tuple[CompiledModifier, ...] = ()
    facts: RequestFacts | None = None
    listing_id: int = 0
    offer_mask: int = 0
    """The attribute mask of the offer the sale is on (the index row's at
    accept, the snapshot's frozen one at rating) — what a promotion's
    predicate decides offer attributes on."""


NO_DISCOUNTS = DiscountTerms()
"""A sale nothing discounts."""


@dataclass(frozen=True, slots=True)
class ListLine:
    """One priced dimension of a rated line, at list: ``listed`` is the
    customer's list amount at ledger scale, ``units`` the quantity."""

    dimension: str
    units: Decimal
    listed: Decimal


@dataclass(frozen=True, slots=True)
class Discount:
    """One discount taken off one line: who funds it, the promotion it came
    from (``None`` for the contract's own terms), and the amount."""

    funded_by: FundedBy
    modifier_id: int | None
    amount: Decimal


def chosen_modifiers(
    dimension: str, terms: DiscountTerms
) -> tuple[CompiledModifier, ...]:
    """The promotions that discount ``dimension`` of the sale, in the order
    they are taken (module docstring, rule 2)."""
    applying = [
        m
        for m in terms.modifiers
        if m.applies(dimension, terms.facts, terms.listing_id, terms.offer_mask)
    ]
    exclusive = [m for m in applying if m.exclusive]
    if exclusive:
        return (min(exclusive, key=lambda m: m.rank),)
    return tuple(sorted(applying, key=lambda m: m.rank))


def discounts_for(line: ListLine, terms: DiscountTerms) -> tuple[Discount, ...]:
    """The discounts on ``line`` under ``terms`` — the stacking rule of the
    module docstring. Every amount is at ledger scale and their sum never
    passes ``line.listed``. Pure."""
    if line.listed <= 0:
        return ()
    wanted: list[tuple[FundedBy, int | None, Decimal]] = []
    for funder, bps in (
        (FundedBy.PROVIDER, terms.provider_funding_bps),
        (FundedBy.PLATFORM, terms.platform_funding_bps),
    ):
        if bps > 0:
            wanted.append(
                (
                    funder,
                    None,
                    quantize_for_ledger(
                        PRICING_CONTEXT.multiply(
                            line.listed,
                            PRICING_CONTEXT.divide(Decimal(bps), _BPS),
                        )
                    ),
                )
            )
    for modifier in chosen_modifiers(line.dimension, terms):
        wanted.append(
            (
                modifier.funded_by,
                modifier.id,
                modifier.discount_on(line.listed, line.units),
            )
        )
    left = line.listed
    taken: list[Discount] = []
    for funder, modifier_id, amount in wanted:
        if left <= 0:
            break
        amount = min(amount, left)
        if amount <= 0:
            continue
        taken.append(Discount(funder, modifier_id, amount))
        left = PRICING_CONTEXT.subtract(left, amount)
    return tuple(taken)


# ── Reading them ─────────────────────────────────────────────────────────────


def compile_modifier(
    row: Modifier, predicate: CompiledPredicate | None
) -> CompiledModifier:
    """A stored promotion as a :class:`CompiledModifier`: a fixed one's
    ``per`` converted from its unit into its metric's canonical unit."""
    per = row.per
    if per is not None and row.dimension is not None:
        per = canonical_per(per, row.unit or metric_of(row.dimension).canonical_unit)
    return CompiledModifier(
        row.id,
        row.code,
        row.kind,
        row.percent_bps,
        row.amount,
        per,
        row.dimension,
        row.funded_by,
        row.exclusive,
        row.priority,
        predicate,
    )


async def compiled_modifiers(
    modifier_ids: Sequence[int], db: Database
) -> tuple[CompiledModifier, ...]:
    """The promotions a snapshot froze, compiled, in id order. Their terms are
    fixed at insert (the ledger is frozen), so what is read now is what was
    in force at accept."""
    if not modifier_ids:
        return ()
    rows = (
        await Modifier.objects.using(db)
        .filter(id__in=sorted(set(modifier_ids)))
        .order_by("id")
        .all()
    )
    predicates = await compiled_predicates(
        {r.predicate_id for r in rows if r.predicate_id is not None}, db
    )
    unregistered = {
        r.dimension
        for r in rows
        if r.per is not None
        and r.dimension is not None
        and METRICS.get(r.dimension) is None
    }
    if unregistered:
        # A metric the operator defined in another process.
        await load_metrics(unregistered, db)
    return tuple(
        compile_modifier(
            row, None if row.predicate_id is None else predicates[row.predicate_id]
        )
        for row in rows
    )


async def promotions_for_sale(
    *,
    offer_id: int,
    listing_id: int,
    customer_org_id: int,
    at: datetime,
    db: Database,
) -> tuple[int, ...]:
    """The ids of the promotions in scope for a sale on ``offer_id`` of
    ``listing_id`` to ``customer_org_id`` at ``at`` — what the snapshot
    freezes. In scope: in force at ``at``, and every scope column it sets
    equals the sale's. A predicate or a dimension is decided later, when the
    usage is rated."""
    found = await promotions_for_sales(
        [(offer_id, listing_id)], customer_org_id=customer_org_id, at=at, db=db
    )
    return found.get(offer_id, ())


async def promotions_for_sales(
    sales: Sequence[tuple[int, int]],
    *,
    customer_org_id: int,
    at: datetime,
    db: Database,
) -> dict[int, tuple[int, ...]]:
    """:func:`promotions_for_sale` for every ``(offer_id, listing_id)`` sale
    to ``customer_org_id`` at ``at``, in one read — by offer id, each in id
    order (an offer with none is left out)."""
    if not sales:
        return {}
    offers = sorted({offer for offer, _ in sales})
    listings = sorted({listing for _, listing in sales})
    rows = (
        await Modifier.objects.using(db)
        .current(at)
        .filter(
            (Q(offer_id__isnull=True) | Q(offer_id__in=offers))
            & (Q(listing_id__isnull=True) | Q(listing_id__in=listings))
            & (Q(customer_org_id__isnull=True) | Q(customer_org_id=customer_org_id))
        )
        .values("id", "offer_id", "listing_id")
        .all()
    )
    found: dict[int, tuple[int, ...]] = {}
    for offer_id, listing_id in sales:
        ids = sorted(
            row["id"]
            for row in rows
            if row["offer_id"] in (None, offer_id)
            and row["listing_id"] in (None, listing_id)
        )
        if ids:
            found[offer_id] = tuple(ids)
    return found


# ── Publishing them ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ModifierSpec:
    """A promotion as its publisher states it. ``percent_bps`` for a percent
    promotion; ``amount`` per ``per`` ``unit`` of the metric ``dimension``
    for a fixed one (``unit`` any registered unit of the metric's dimension —
    ``M_tokens``, ``min`` — or empty for its canonical unit). At least one of
    ``offer_id``, ``listing_id`` and ``customer_org_id`` scopes it.
    ``valid_from`` ``None`` = now (never in the past); ``valid_until``
    ``None`` = until ended."""

    code: str
    kind: ModifierKind
    percent_bps: int | None = None
    amount: Decimal | None = None
    per: Decimal = Decimal(1)
    dimension: str | None = None
    unit: str = ""
    offer_id: int | None = None
    listing_id: int | None = None
    customer_org_id: int | None = None
    predicate_id: int | None = None
    exclusive: bool = False
    priority: int = 0
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    description: str = ""


def provider_owner(provider_id: int) -> str:
    """The owner text of ``provider_id``'s promotions."""
    return f"provider:{provider_id}"


def _check_terms(spec: ModifierSpec) -> None:
    if not _CODE.match(spec.code):
        raise PromotionRefused(
            "a promotion's code is 1 to 64 lowercase letters, digits and . _ -"
        )
    match spec.kind:
        case ModifierKind.PERCENT:
            if spec.percent_bps is None or not 0 < spec.percent_bps <= BPS_PER_WHOLE:
                raise PromotionRefused(
                    f"a percent promotion takes 1 to {BPS_PER_WHOLE} basis points"
                )
            if spec.amount is not None:
                raise PromotionRefused("a percent promotion states no amount")
        case ModifierKind.FIXED:
            if spec.percent_bps is not None:
                raise PromotionRefused("a fixed promotion states no percent")
            if spec.amount is None or not spec.amount.is_finite() or spec.amount <= 0:
                raise PromotionRefused("a fixed promotion takes a positive amount")
            if not spec.per.is_finite() or spec.per <= 0:
                raise PromotionRefused("a fixed promotion's per is positive")
            if (
                quantize_for_ledger(spec.amount) != spec.amount
                or quantize_for_ledger(spec.per) != spec.per
            ):
                raise PromotionRefused(
                    "a fixed promotion's amount and per are held at ledger scale"
                )
            if spec.dimension is None:
                raise PromotionRefused(
                    "a fixed promotion names the dimension it is an amount of"
                )
    if (
        spec.offer_id is None
        and spec.listing_id is None
        and spec.customer_org_id is None
    ):
        raise PromotionRefused(
            "a promotion is scoped to an offer, a listing or a customer"
        )
    if not -MAX_PRIORITY <= spec.priority <= MAX_PRIORITY:
        raise PromotionRefused(
            f"a promotion's priority is between {-MAX_PRIORITY} and {MAX_PRIORITY}"
        )
    if len(spec.description) > 300:
        raise PromotionRefused("a promotion's description is at most 300 characters")
    now = utc_now()
    if spec.valid_from is not None and spec.valid_from < now:
        raise PromotionRefused(
            "a promotion starts now or later; a request already accepted keeps "
            "the terms it was sold under"
        )
    starts = spec.valid_from if spec.valid_from is not None else now
    if spec.valid_until is not None and spec.valid_until <= starts:
        raise PromotionRefused("a promotion ends after it starts")


async def _scope_listing(
    spec: ModifierSpec, provider: Provider | None, db: Database
) -> Listing | None:
    """The listing ``spec`` reaches (through its offer when it names one),
    checked to be ``provider``'s own when a provider publishes it."""
    offer: Offer | None = None
    if spec.offer_id is not None:
        if provider is None:
            offer = await Offer.objects.using(db).filter(id=spec.offer_id).first()
            if offer is None:
                raise MarketNotFound(f"offer {spec.offer_id} does not exist")
        else:
            offer = await owned_offer(provider, spec.offer_id, db)
    listing_id = spec.listing_id if offer is None else offer.listing_id
    if offer is not None and spec.listing_id not in (None, offer.listing_id):
        raise PromotionRefused(f"offer {offer.id} is not on listing {spec.listing_id}")
    if listing_id is None:
        return None
    if provider is not None:
        return await owned_listing(provider, listing_id, db)
    listing = await Listing.objects.using(db).filter(id=listing_id).first()
    if listing is None:
        raise MarketNotFound(f"listing {listing_id} does not exist")
    return listing


async def _check_dimension(spec: ModifierSpec, db: Database) -> None:
    """The metric a promotion is restricted to, when it names one: a billable
    QUANTITY of the metric catalog a customer is billed for (never the
    seat-hour — a reservation takes no promotion — nor internal processing),
    and a fixed promotion's ``unit`` one of that metric's dimension. Which
    card prices it is the sale's: a promotion on a metric the frozen card
    does not sell discounts nothing, since there is no list amount to take
    it from."""
    if spec.unit and spec.dimension is None:
        raise PromotionRefused("a promotion's unit is a unit of the metric it names")
    if spec.dimension is None:
        return
    metric = (
        None
        if spec.dimension == SEAT_HOURS
        else (await load_metrics({spec.dimension}, db)).get(spec.dimension)
    )
    if (
        metric is None
        or metric.kind is not MetricKind.QUANTITY
        or not metric.billable
        or metric.direction is MetricDirection.INTERNAL
    ):
        raise PromotionRefused(
            f"a promotion discounts a billable metric of the catalog (or every "
            f"one); {spec.dimension!r} is not one"
        )
    if spec.unit:
        if spec.kind is not ModifierKind.FIXED:
            raise PromotionRefused(
                "a percent promotion states no unit: it is a share of the line"
            )
        try:
            unit = unit_of(spec.unit)
        except UnitError as exc:
            raise PromotionRefused(str(exc)) from None
        measures = metric_of(spec.dimension).dimension
        if unit.dimension != measures:
            raise PromotionRefused(
                f"{spec.dimension} measures {measures}; {spec.unit!r} measures "
                f"{unit.dimension}"
            )


async def _check_customer(
    spec: ModifierSpec, provider: Provider | None, db: Database
) -> None:
    """The customer a promotion is scoped to, when it names one. The
    operator's (``provider`` None) names any organization that exists. A
    provider names only a customer it already has — one that has bought from
    it (a request or a reservation on its offers) or holds a rider on one of
    its listings: a publish that succeeded for any existing organization
    would tell a provider which organization ids exist. One answer, in one
    text, whether the id names nothing or an organization that is not the
    provider's customer."""
    if spec.customer_org_id is None:
        return
    refused = PromotionRefused("the customer named is not one a promotion can name")
    org_id = spec.customer_org_id
    if provider is None:
        if await Organization.objects.using(db).filter(id=org_id).first() is None:
            raise refused
        return
    if (
        await RequestSnapshot.objects.using(db)
        .filter(org_id=org_id, provider_id=provider.id)
        .first()
        is not None
    ):
        return
    listings = list(
        await Listing.objects.using(db)
        .filter(provider_id=provider.id)
        .values_list("id", flat=True)
        .all()
    )
    offers = (
        list(
            await Offer.objects.using(db)
            .filter(listing_id__in=listings)
            .values_list("id", flat=True)
            .all()
        )
        if listings
        else []
    )
    if offers and (
        await Reservation.objects.using(db)
        .filter(org_id=org_id, offer_id__in=offers)
        .first()
        is not None
    ):
        return
    if listings and (
        await Contract.objects.using(db)
        .filter(customer_org_id=org_id, listing_id__in=listings)
        .first()
        is not None
    ):
        return
    raise refused


async def _check_predicate(
    spec: ModifierSpec, provider: Provider | None, db: Database
) -> None:
    if spec.predicate_id is None:
        return
    row = await Predicate.objects.using(db).filter(id=spec.predicate_id).first()
    allowed = row is not None and (
        row.owner_provider_id is None
        or (provider is not None and row.owner_provider_id == provider.id)
    )
    if not allowed:
        raise PromotionRefused(
            f"predicate {spec.predicate_id} is not one this promotion may use"
        )


async def _publish(
    spec: ModifierSpec,
    funded_by: FundedBy,
    provider: Provider | None,
    *,
    by: int | None,
    db: Database,
) -> Modifier:
    _check_terms(spec)
    await _check_dimension(spec, db)
    listing = await _scope_listing(spec, provider, db)
    if funded_by is FundedBy.PROVIDER and listing is None:
        raise PromotionRefused(
            "a provider funds a promotion on its own offer or listing: name one"
        )
    await _check_customer(spec, provider, db)
    await _check_predicate(spec, provider, db)
    owner = PLATFORM_OWNER if provider is None else provider_owner(provider.id)
    async with db.transaction():
        modifier = await Modifier.open(
            {"owner": owner, "code": spec.code},
            valid_from=spec.valid_from,
            valid_until=spec.valid_until,
            db=db,
            kind=spec.kind,
            percent_bps=spec.percent_bps,
            amount=spec.amount,
            per=None if spec.kind is ModifierKind.PERCENT else spec.per,
            unit=spec.unit,
            dimension=spec.dimension,
            funded_by=funded_by,
            provider_id=None if listing is None else listing.provider_id,
            offer_id=spec.offer_id,
            listing_id=None if listing is None else listing.id,
            customer_org_id=spec.customer_org_id,
            predicate_id=spec.predicate_id,
            exclusive=spec.exclusive,
            priority=spec.priority,
            description=spec.description,
            created_by=by,
        )
        # Promotions only lower the net, never the list ask the book shows —
        # but a cross (OB2) is judged on the net: the offer's, the listing's
        # or, for a platform promotion, every book recomputes.
        await book_inputs_moved(
            db,
            offers=() if modifier.offer_id is None else (modifier.offer_id,),
            listings=() if modifier.listing_id is None else (modifier.listing_id,),
            every_model=modifier.offer_id is None and modifier.listing_id is None,
        )
    return modifier


async def fund_platform_promotion(
    spec: ModifierSpec, *, by: int | None, db: Database
) -> Modifier:
    """Publish a promotion the PLATFORM funds — the operator's verb: every
    discount it gives is a ``promo_expense`` line. Refused as
    :class:`PromotionRefused` (400) for terms that are not a promotion,
    :class:`~services.marketplace.market.MarketNotFound` (404) for an offer
    or listing that does not exist, and
    :class:`~hyperdjango.intervals.IntervalConflictError` (409) when the
    code is in force already."""
    return await _publish(spec, FundedBy.PLATFORM, None, by=by, db=db)


async def fund_provider_promotion(
    provider: Provider, spec: ModifierSpec, *, by: int | None, db: Database
) -> Modifier:
    """Publish a promotion ``provider`` funds on one of its own offers or
    listings — the publisher's verb: every discount it gives lowers what the
    provider is owed. Refused as :func:`fund_platform_promotion` is, and as
    the 404 of one that does not exist for another provider's offer or
    listing."""
    return await _publish(spec, FundedBy.PROVIDER, provider, by=by, db=db)


async def end_promotion(
    owner: str, code: str, *, by: int | None, db: Database
) -> Modifier:
    """End ``owner``'s promotion ``code`` now: no sale accepted from now on
    gets it; every request already accepted under it keeps it (its snapshot
    froze it). :class:`~services.marketplace.market.MarketNotFound` (404)
    when no such promotion is in force."""
    async with db.transaction():
        ended = await Modifier.close(
            {"owner": owner, "code": code}, by=by, reason="ended", db=db
        )
        if ended is None:
            raise MarketNotFound(f"promotion {code} is not in force")
        # Promotions only lower the net, never the list ask the book shows —
        # but a cross (OB2) is judged on the net: the offer's, the listing's
        # or, for a platform promotion, every book recomputes.
        await book_inputs_moved(
            db,
            offers=() if ended.offer_id is None else (ended.offer_id,),
            listings=() if ended.listing_id is None else (ended.listing_id,),
            every_model=ended.offer_id is None and ended.listing_id is None,
        )
    return ended


async def promotions_of(owner: str, db: Database) -> list[Modifier]:
    """Every version of ``owner``'s promotions, newest first."""
    return await Modifier.objects.using(db).filter(owner=owner).order_by("-id").all()


def promotion_json(row: Modifier) -> dict[str, JSONValue]:
    """A promotion as its publisher reads it."""
    return {
        "id": row.id,
        "code": row.code,
        "kind": row.kind.value,
        "percent_bps": row.percent_bps,
        "amount": None if row.amount is None else str(quantity(row.amount)),
        "per": None if row.per is None else str(quantity(row.per)),
        "unit": row.unit,
        "dimension": row.dimension,
        "funded_by": row.funded_by.value,
        "offer_id": row.offer_id,
        "listing_id": row.listing_id,
        "customer_org_id": row.customer_org_id,
        "predicate_id": row.predicate_id,
        "exclusive": row.exclusive,
        "priority": row.priority,
        "valid_from": row.valid_from.isoformat(),
        "valid_until": None if row.valid_until is None else row.valid_until.isoformat(),
        "description": row.description,
    }
