"""The rater: a request's billable usage, priced on its frozen card and split
three ways by its frozen contract, as balanced ledger lines.

The rater is a function of the request's snapshot and its current usage, and
nothing else that can change: the card and the contract are the ones the
snapshot froze at accept (cards and prices are append-only; a contract is a
version that is replaced, never edited), never the card an offer or a window
would choose today nor the contract in force today.

**Billable usage** is the best record the request has that is neither
superseded nor disputed — an accepted issue's adjustment, then a provider
report, then the stream trailer; the latest of
a source when it has several. A report that arrives after the deadline is
disputed (an open issue holds it) and never priced as it stands; which
records are superseded is decided by :mod:`services.marketplace.reports`,
never here. The router's estimate is never
billable: while it is the only usage a request has, the rater prices it on the
customer's side of the frozen card and holds that amount as a
:class:`~services.marketplace.models.UsageHold` (an interval, open) and writes
no ledger line. The first billable rating closes the hold.

**Every metric alike.** The usage priced is every quantity the record
states — canonical (seconds, tokens, characters …), as ingest normalised it
— and everything those imply (the platform's sums solved: ``tokens_out``
from its content and reasoning parts and back; the one request), so a card
pricing content and reasoning tokens apart and one pricing ``tokens_out``
both find their metric. Each price converts the canonical quantity into its
own unit exactly and applies its granularity to this one request's usage
first (per started second, per 1K characters rounded up); a line states the
BILLED quantity, canonical, and its unit price per canonical unit.

**Three parties on every dollar.** For each priced metric with a quantity,
with ``L`` the customer's LIST amount — the customer's price row times the
quantity, the same exact amount a quote gives, brought to ledger scale once
(:func:`~hyperdjango.pricing.quantize_for_ledger`) — and ``d₁ … dₙ`` the
discounts the sale's frozen terms give on it
(:func:`~services.marketplace.promotions.discounts_for`: the contract's
funded shares, then its promotions, never more than ``L`` in all):

* the customer's receivable is debited ``c = L − Σd``;
* each discount is debited to the party that funds it: a platform-funded one
  to ``promo_expense`` (the platform's book), a provider-funded one to the
  provider's payable (it is owed that much less), naming the promotion;
* under a contract with a take rate, the platform's revenue is credited
  ``t = quantize(base × take_bps / 10000)`` — ``base`` is ``L`` or ``c`` as
  the contract's ``take_base`` says — and the provider's payable ``L − t``;
  a difference of amounts already at ledger scale, so it is exact and the
  lines balance to the last digit by construction (the take is rounded once,
  half-even, and the provider takes the remainder; splitting into
  independently rounded shares could leave a digit on neither side);
* under a contract with no take rate (spread pricing), the provider's payable
  is credited its own price row times the quantity (``p``) and the platform's
  revenue the spread ``L − p``, when there is one.

Debits ``c + Σd = L``; credits ``(L − t) + t = L`` or ``p + (L − p) = L``:
the set balances whatever the discounts, so a customer paying less than the
provider is owed is expressible — as a funded discount, and only so. A
NEGATIVE list spread (a card whose provider price is above its customer
price, ``L < p``) has no account that may absorb it: covering it is a
funding decision the terms must state, not something the rater invents, so
that set does not balance and the rater refuses it (and publish, sign and
accept refuse it first: :func:`~services.marketplace.market.spread_shortfalls`).

**A capped bid** (SP1-3): a request accepted under a per-request bid with
``enforcement = cap`` froze the bid on its snapshot (``bid_request``, at
ledger scale, rounded down). When the charge lines add up to more, the
excess is taken off them (:func:`allocate_cap`: the largest first) and the
cap is a discount the sale's parties fund, like any funded one: the take is
a share of what is COLLECTED on a capped line (never of money nobody paid),
the provider — whose terms honour capped bids, the only candidates — funds
the excess as ``bid_cap`` lines on its payable up to what the sale leaves it
owed (its payable over the sale never goes below zero), and any rest is the platform's,
a ``bid_cap`` line on ``promo_expense``. Debits ``(c − x) + Σd + x = L``,
credits ``(L − t) + t = L``: the set balances by construction.
A routing-only bid (``route``) bills as measured; a charge over it is counted
``over_bid`` (``hyperdjango_marketplace_bid_caps_total``).

**Which price rows apply** is the predicate matcher's
(:meth:`~services.marketplace.market.LoadedCard.select`), asked with the
input facts frozen on the snapshot plus the output facts the usage record
carries (:func:`snapshot_facts`): an output-phase override (``finish_reason =
content_filter`` → completion at zero) applies here and never in a quote,
and an input-phase choice reads the frozen input facts with the MEASURED input
size in place of the declared one — the declaration chose the offer, the
measurement prices it (:func:`snapshot_facts`; a measurement outside the band
the offer was chosen for, or past the context limit the deployment promised at
accept, is reported, :func:`declaration_mismatch`). A line
names the exact price row it was priced by, so a zero line under an override
says which rule zeroed it. An estimate is held at the input-phase selection.

**Balance is checked where it is written.** After a rating's lines are
inserted, the request's whole ledger (every rating, reversals included) is
read back inside the same transaction and its debits must equal its credits
exactly; otherwise :class:`UnbalancedLedger` is raised and nothing commits.
A price set that cannot balance fails the rater, never a report query later.

Writing is one transaction, one request at a time (the request row is locked
FOR UPDATE):

1. the billable usage record already has a rating → nothing to do (the rater
   is idempotent: a task retried, or enqueued twice, writes once);
2. otherwise a :class:`~services.marketplace.models.Rating` row is written,
   naming the rating it replaces;
3. every line of the replaced rating that was not itself a reversal gets a
   line on the other side of the same account, for the same amount
   (``reverses_id``) — the reversal bundle;
4. then the new lines; then the open hold, if any, is closed; then the
   balance check.

**Reserved capacity is rated the same way** (:func:`rate_reservation`): a
reservation's seat-hours at its frozen card's ``seat_hours`` price, split by
its frozen contract with the same rounding (:func:`split_capacity`), written
as :class:`~services.marketplace.models.ReservationEntry` lines grouped by the
reservation and read back balanced in the transaction that buys it.

Usage:
    outcome = await rate_request(request_id, db=db)
    owed = await statement(provider_org_id, LedgerAccount.PROVIDER_PAYABLE, db=db)
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.accrual import fraction_to_decimal
from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.database import Database
from hyperdjango.expressions import Exists, Min, OuterRef, Sum
from hyperdjango.immortal import immortal
from hyperdjango.journal import UnbalancedJournalError
from hyperdjango.keyset import decode_boundary, encode_cursor
from hyperdjango.ledger import insert_new_rows
from hyperdjango.metrics_catalog import UsageRefused
from hyperdjango.pricing import (
    PRICING_CONTEXT,
    CostLine,
    PriceList,
    quantity,
    quantize_for_ledger,
    total,
)
from hyperdjango.query import QuerySet
from hyperdjango.types import JSONValue
from hyperdjango.windows import WeeklyWindow
from hyperdjango.write_authority import authority_objects
from services.marketplace.attribute_bits import decode_mask
from services.marketplace.contracts import BPS_PER_WHOLE
from services.marketplace.market import (
    CAPACITY_METER,
    SEAT_HOURS,
    LoadedCard,
    PriceSelection,
    compiled_predicates,
    dated_windows,
    load_card,
    usage_rows,
)
from services.marketplace.models import (
    PENDING_STATES,
    BidEnforcement,
    Contract,
    DeploymentPolicy,
    FundedBy,
    InferenceRequest,
    IssueState,
    IssueStateInterval,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
    Offer,
    PriceParty,
    Rating,
    RequestSnapshot,
    Reservation,
    ReservationEntry,
    TakeBase,
    UsageFinality,
    UsageHold,
    UsageIssue,
    UsageMetric,
    UsageRecord,
    UsageSource,
)
from services.marketplace.observability import (
    BID_CAPS,
    DISCOUNTS,
    RATINGS,
    UNPRICED_BILLABLE,
    BidCapResult,
    RatingResult,
)
from services.marketplace.periods import posting_period
from services.marketplace.policy import (
    NO_DATED,
    TOKENS_IN,
    TOKENS_OUT,
    RequestFacts,
    canonical_quantities,
    load_metrics,
)
from services.marketplace.promotions import (
    NO_DISCOUNTS,
    CompiledModifier,
    Discount,
    DiscountTerms,
    ListLine,
    compiled_modifiers,
    discounts_for,
)
from services.marketplace.spot_ask import snapshot_prices

SOURCE_RANK: frozendict[UsageSource, int] = frozendict(
    {
        UsageSource.ADJUSTMENT: 0,
        UsageSource.PROVIDER_REPORT: 1,
        UsageSource.STREAM_TRAILER: 2,
    }
)
"""The billable sources, and which wins when a request has several: lower is
better. An accepted issue's adjustment corrects final usage, so it outranks
every report. The router's estimate is absent on purpose — it is never
billable."""

UNBILLED: frozenset[UsageFinality] = frozenset(
    {UsageFinality.SUPERSEDED, UsageFinality.DISPUTED}
)
"""Finalities the rater never prices: a record replaced, and a late report an
open issue holds until the operator decides it."""

CONTEXT_LIMITS_CAPACITY = 4_096
"""How many deployment policies' context limits a process keeps (the
policies frozen on the requests it rates — a few per live deployment)."""

_NO_CONTEXT_LIMIT = 0
"""A policy that declared no context limit, as the cache holds it (a
declared limit is at least 1 — the model's check)."""

# A deployment policy is a frozen interval (LedgerConfig.frozen): a changed
# promise is a new row, so a policy id's context_limit never changes and is
# cached for the process — the rating path asks for it on every rating.
_CONTEXT_LIMITS: BuildOnceCache[int, int] = immortal(
    BuildOnceCache("marketplace.policy_context_limits", CONTEXT_LIMITS_CAPACITY)
)


async def frozen_context_limit(policy_id: int, db: Database) -> int | None:
    """The context limit deployment policy ``policy_id`` promised
    (``None``: none, or no such policy) — read once per process."""
    shelf = _CONTEXT_LIMITS.on(db)
    held = shelf.get(policy_id)
    if held is None:
        policy = await DeploymentPolicy.objects.using(db).filter(id=policy_id).first()
        if policy is None:
            return None
        held = shelf.put(
            policy_id,
            _NO_CONTEXT_LIMIT if policy.context_limit is None else policy.context_limit,
        )
    return None if held == _NO_CONTEXT_LIMIT else held


_OPPOSITE: frozendict[LedgerSide, LedgerSide] = frozendict(
    {
        LedgerSide.DEBIT: LedgerSide.CREDIT,
        LedgerSide.CREDIT: LedgerSide.DEBIT,
    }
)

_BPS = Decimal(BPS_PER_WHOLE)

_THIS = sys.modules[__name__]
"""This module, as the ledger's and the ratings' write authority."""

STATEMENT_PAGE = 100
STATEMENT_PAGE_MAX = 500
"""Requests on one statement page by default, and at most."""

# The side each account's balance grows on: what a party's net is read as.
_NORMAL_SIDE: frozendict[LedgerAccount, LedgerSide] = frozendict(
    {
        LedgerAccount.CUSTOMER_RECEIVABLE: LedgerSide.DEBIT,
        LedgerAccount.PROVIDER_PAYABLE: LedgerSide.CREDIT,
        LedgerAccount.PLATFORM_REVENUE: LedgerSide.CREDIT,
        LedgerAccount.PROMO_EXPENSE: LedgerSide.DEBIT,
        LedgerAccount.DISPUTE_RESERVE: LedgerSide.CREDIT,
    }
)

# The debit that names who funds a discount line.
_FUNDER: frozendict[LedgerAccount, FundedBy] = frozendict(
    {
        LedgerAccount.PROMO_EXPENSE: FundedBy.PLATFORM,
        LedgerAccount.PROVIDER_PAYABLE: FundedBy.PROVIDER,
    }
)


# ── Refusals ─────────────────────────────────────────────────────────────────


class RatingRefused(ValueError):
    """A request whose frozen terms cannot price its usage."""


class UnbalancedLedger(RuntimeError):
    """A rating whose lines would leave the request's debits unequal to its
    credits. Raised inside the rater's transaction, so nothing commits."""


# ── Lines ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Parties:
    """Who the lines of one request are owed by and to."""

    customer_org_id: int
    provider_org_id: int


@dataclass(frozen=True, slots=True)
class SplitLine:
    """One ledger line of a rating, before it is stored. ``party_org_id`` is
    ``None`` exactly on the platform's revenue."""

    metric_code: str
    rate_card_price_id: int
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    account: LedgerAccount
    side: LedgerSide
    party_org_id: int | None
    role: LineRole
    modifier_id: int | None = None


@dataclass(frozen=True, slots=True)
class RatingOutcome:
    """What one run of the rater did.

    ``rating_id`` is the rating now in force (``None`` when the request has no
    billable usage yet); ``written`` is False when the billable usage was
    already rated; ``reversed_lines`` and ``new_lines`` count the lines this
    run appended; ``hold_id`` is the hold this run opened for an estimate.
    ``mismatch`` says, when the rated usage's input tokens fall outside the
    band the frozen offer was chosen for or its context passed the frozen
    deployment policy's limit, what was declared and measured; empty
    otherwise.
    """

    request_id: int
    rating_id: int | None
    written: bool
    reversed_lines: int
    new_lines: int
    hold_id: int | None = None
    mismatch: str = ""


def snapshot_facts(
    snapshot: RequestSnapshot,
    output: Mapping[str, str] | None,
    measured_tokens_in: Decimal | None = None,
    dated: Mapping[int, WeeklyWindow] = NO_DATED,
) -> RequestFacts:
    """What the predicate matcher is told about a request when it is rated:
    the input facts frozen at accept — the instant, the customer, the catalog
    key and the declared attributes — the input size the usage MEASURED
    (``measured_tokens_in``, a canonical token count; the declared size when
    the usage states none), and, when ``output`` is given, the output facts
    the usage reported (``settled``).

    The declared size chose the offer at accept, and an offer is never
    changed after accept; but a declaration is not a measurement, so every
    price the card chooses by input size is chosen again from what was
    measured. A customer who declares 10 tokens and sends 200,000 is priced
    at the card's rules for 200,000."""
    attributes: dict[str, str] = dict(snapshot.attributes)
    if output is not None:
        attributes.update(output)
    return RequestFacts(
        snapshot.priced_at,
        snapshot.org_id,
        snapshot.model_id,
        snapshot.mode_id,
        snapshot.tier_id,
        snapshot.declared.get(TOKENS_IN, 0)
        if measured_tokens_in is None
        else int(measured_tokens_in),
        attributes,
        settled=output is not None,
        dated=dated,
    )


async def dated_for_rating(
    card: LoadedCard,
    modifiers: Sequence[CompiledModifier],
    snapshot: RequestSnapshot,
    db: Database,
) -> Mapping[int, WeeklyWindow]:
    """The windows a rating of ``snapshot`` on ``card`` asks about — its
    override predicates' and its frozen promotions' — with their dated
    exception on the date the request was priced at (none read when no
    predicate names a window). That date began long ago or is today, so the
    exception read now is the one that held then."""
    windows = card.window_ids() | {
        m.predicate.window_id
        for m in modifiers
        if m.predicate is not None and m.predicate.window_id is not None
    }
    return await dated_windows(windows, snapshot.priced_at, db)


async def declaration_mismatch(
    snapshot: RequestSnapshot, metrics: Mapping[str, Decimal], db: Database
) -> str:
    """How the measured usage broke what the sale was made on — empty when
    it did not (or was not measured); both findings, joined, when both:

    * the measured input tokens fell outside the band the frozen offer's
      predicate was chosen for (:func:`band_mismatch`);
    * the measured input plus output tokens passed the context limit the
      deployment promised at accept — the policy frozen on the snapshot
      (:func:`context_mismatch`): impossible if both sides were honest, so
      the provider served beyond its promise or the router mis-declared.

    The offer is not changed (the architecture's rule: changing the offer
    after accept loses the audit); the price follows the measurement
    (:func:`snapshot_facts`) and the operator is told."""
    findings = [
        found
        for found in (
            await band_mismatch(snapshot, metrics, db),
            await context_mismatch(snapshot, metrics, db),
        )
        if found
    ]
    return "; ".join(findings)


async def band_mismatch(
    snapshot: RequestSnapshot, metrics: Mapping[str, Decimal], db: Database
) -> str:
    """How the measured input tokens broke the band the frozen offer's
    predicate was chosen for — empty when they did not (or were not
    measured)."""
    found = metrics.get(TOKENS_IN)
    if found is None:
        return ""
    measured = int(found)
    offer = await Offer.objects.using(db).filter(id=snapshot.offer_id).first()
    if offer is None:
        return ""
    predicate = (await compiled_predicates({offer.predicate_id}, db))[
        offer.predicate_id
    ]
    low, high = predicate.tokens_in_from, predicate.tokens_in_until
    if (low is None or measured >= low) and (high is None or measured < high):
        return ""
    band = f"[{'' if low is None else low}, {'' if high is None else high})"
    return (
        f"declared {snapshot.declared.get(TOKENS_IN, 0)} input tokens and "
        f"measured {measured}; offer {offer.id} was chosen under predicate "
        f"{predicate.code} for input tokens in {band}"
    )


async def context_mismatch(
    snapshot: RequestSnapshot, metrics: Mapping[str, Decimal], db: Database
) -> str:
    """How the measured context — input plus output tokens — passed the
    context limit of the deployment policy frozen on ``snapshot`` — empty
    when it did not, the policy declared no limit, or the request froze no
    policy. What was measured is what counts: a part not measured is
    zero."""
    policy_id = snapshot.deployment_policy_id
    if policy_id is None:
        return ""
    tokens_in = metrics.get(TOKENS_IN)
    tokens_out = metrics.get(TOKENS_OUT)
    if tokens_in is None and tokens_out is None:
        return ""
    limit = await frozen_context_limit(policy_id, db)
    if limit is None:
        return ""
    measured = int(tokens_in or 0) + int(tokens_out or 0)
    if measured <= limit:
        return ""
    return (
        f"measured {measured} tokens of context (input {int(tokens_in or 0)}, "
        f"output {int(tokens_out or 0)}); deployment {snapshot.deployment_id} "
        f"promised at most {limit} (deployment policy "
        f"{policy_id}, frozen at accept)"
    )


async def unpriced_billable(
    codes: set[str], card: LoadedCard, db: Database
) -> list[str]:
    """The codes among ``codes`` (the metrics a usage states) the metric
    catalog calls billable that ``card`` — the request's frozen card — does
    not sell: recorded and rated at nothing, because the sale was made on a
    card that did not price them (a card is never re-read as another).
    Listed on the request and counted, never silent. A metric the card sells
    at zero is priced (free, stated), and one billed through a sum it is
    part of or through its parts is covered (:meth:`LoadedCard.covers`):
    neither is listed here."""
    candidates = {code for code in codes if not card.covers(code)}
    if not candidates:
        return []
    catalog = await load_metrics(candidates, db)
    return sorted(code for code, metric in catalog.items() if metric.billable)


def current_usage(records: Sequence[UsageRecord]) -> UsageRecord | None:
    """The record a request is billed on: the best billable source that is
    neither superseded nor disputed, the latest of that source. Never an
    estimate."""
    live = [
        r for r in records if r.finality not in UNBILLED and r.source in SOURCE_RANK
    ]
    if not live:
        return None
    return min(live, key=lambda r: (SOURCE_RANK[r.source], -r.id))


def output_facts(records: Sequence[UsageRecord], usage: UsageRecord) -> dict[str, str]:
    """The output facts ``usage`` is priced with: what the router's stream
    trailer observed, overlaid by what ``usage`` itself records. A provider's
    report cannot record a fact only the router may assert (it is quarantined
    at ingest, ``MetricDefinition.asserted_by``), so when a report or an
    adjustment copied from one is the request's usage, a router-asserted fact
    such as ``finish_reason`` still comes from the router — a provider cannot
    report ``stop`` over the router's ``content_filter`` and remove the price
    the customer was entitled to."""
    trailers = [r for r in records if r.source is UsageSource.STREAM_TRAILER]
    observed = dict(max(trailers, key=lambda r: r.id).facts) if trailers else {}
    return observed | dict(usage.facts)


def current_estimate(records: Sequence[UsageRecord]) -> UsageRecord | None:
    """The latest estimate a request has that is not superseded."""
    estimates = [
        r
        for r in records
        if r.source is UsageSource.ROUTER_ESTIMATE and r.finality not in UNBILLED
    ]
    return max(estimates, key=lambda r: r.id) if estimates else None


def _cost_lines(
    prices: PriceList, metrics: Mapping[str, Decimal]
) -> dict[str, CostLine]:
    """What ``metrics`` (canonical quantities, every one a usage states or
    implies — :func:`~services.marketplace.policy.canonical_usage`) cost
    under ``prices``, by metric — each metric the card sells, in its unit,
    after its granularity; the same call a quote makes, so a rated amount
    equals the quote for the same quantities. A metric the card does not
    sell has no line."""
    return {line.dimension: line for line in prices.cost(usage_rows(metrics)).lines}


def customer_amount(
    selection: PriceSelection, metrics: Mapping[str, Decimal]
) -> Decimal:
    """What ``metrics`` cost the customer under ``selection``, at ledger
    scale — the amount an estimate holds."""
    return total(
        quantize_for_ledger(line.amount)
        for line in _cost_lines(selection.customer, metrics).values()
    )


async def usage_quantities(
    record: UsageRecord, db: Database
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """``record``'s quantities: what it states (its usage metric rows,
    canonical) and everything they imply
    (:func:`~services.marketplace.policy.canonical_quantities` — the sums
    solved, the one request). A usage no ingest would have taken is refused
    as :class:`RatingRefused`."""
    rows = await UsageMetric.objects.using(db).filter(usage_record_id=record.id).all()
    stated = {m.metric_code: m.quantity for m in rows}
    try:
        return stated, await canonical_quantities(stated, db)
    except UsageRefused as exc:
        raise RatingRefused(f"usage record {record.id}: {exc}") from None


def _row_id(
    card: LoadedCard, selection: PriceSelection, party: PriceParty, dimension: str
) -> int:
    row = selection.row(party, dimension)
    if row is None:
        raise RatingRefused(
            f"card {card.card.id} has no {party.value} price for {dimension}"
        )
    return row.id


@dataclass(frozen=True, slots=True)
class SplitTerms:
    """What splits a rated line three ways: the contract's take
    (``take_bps``, ``None`` = spread pricing) and what it is a share of
    (``take_base``), and every discount the sale carries (the contract's
    funded shares and its frozen promotions)."""

    take_bps: int | None
    take_base: TakeBase = TakeBase.DISCOUNTED
    discounts: DiscountTerms = NO_DISCOUNTS


def contract_terms(
    contract: Contract,
    modifiers: tuple[CompiledModifier, ...] = (),
    facts: RequestFacts | None = None,
    listing_id: int = 0,
    offer_mask: int = 0,
) -> SplitTerms:
    """``contract``'s split terms, with the sale's frozen promotions (decided
    on the sale's frozen facts and its offer's frozen attribute mask)."""
    return SplitTerms(
        contract.take_bps,
        contract.take_base,
        DiscountTerms(
            contract.provider_funding_bps,
            contract.platform_funding_bps,
            modifiers,
            facts,
            listing_id,
            offer_mask,
        ),
    )


def split_usage(
    card: LoadedCard,
    terms: SplitTerms,
    metrics: Mapping[str, Decimal],
    parties: Parties,
    selection: PriceSelection | None = None,
    *,
    cap: Decimal | None = None,
) -> list[SplitLine]:
    """The lines ``metrics`` rate to under ``card`` and ``terms`` — held to
    ``cap``, a capped per-request bid, when one binds. Pure; see the module
    docstring for the split, its rounding and the capped-bid rule.

    A metric with no quantity writes nothing; a metric the customer's side of
    the card does not price costs nothing (an unpriced meter is free, not an
    error). Derived lines with a zero amount are left out. ``selection`` is
    the card's price rows in force for the sale (:meth:`LoadedCard.select`,
    the one predicate matcher); ``None`` is the card's base rows.
    """
    chosen = card.base if selection is None else selection
    customer = _cost_lines(chosen.customer, metrics)
    provider: dict[str, CostLine] = {}
    if terms.take_bps is None:
        provider = _cost_lines(_provider_prices(card, chosen), metrics)
    return _split(card, chosen, terms, customer, provider, parties, cap)


def _provider_prices(card: LoadedCard, chosen: PriceSelection) -> PriceList:
    """The provider's own prices — what it is owed under spread pricing."""
    if chosen.provider is None:
        raise RatingRefused(
            f"card {card.card.id} has no provider prices and the contract "
            "sets no take: nothing says what the provider is owed"
        )
    return chosen.provider


def split_capacity(
    card: LoadedCard, terms: SplitTerms, seat_hours: int, parties: Parties
) -> list[SplitLine]:
    """The lines ``seat_hours`` of reserved capacity rate to under ``card``'s
    seat-hour price and ``terms`` — the same three-party split, rounding,
    funded discounts and refusals as :func:`split_usage`, over the capacity
    meter's one dimension. Pure."""
    triples = [(CAPACITY_METER, SEAT_HOURS, quantity(seat_hours))]
    chosen = card.base
    customer = {line.dimension: line for line in chosen.customer.cost(triples).lines}
    if SEAT_HOURS not in customer:
        raise RatingRefused(f"card {card.card.id} prices no {SEAT_HOURS}")
    provider: dict[str, CostLine] = {}
    if terms.take_bps is None:
        provider = {
            line.dimension: line
            for line in _provider_prices(card, chosen).cost(triples).lines
        }
    return _split(card, chosen, terms, customer, provider, parties)


def _per_unit(amount: Decimal, units: Decimal) -> Decimal:
    """An amount per unit at ledger scale — what a derived line states as its
    unit price (the amount itself is exact; this is its description)."""
    return quantize_for_ledger(PRICING_CONTEXT.divide(amount, units))


@dataclass(frozen=True, slots=True)
class _Charged:
    """One customer cost line before the split: its price row, billed
    quantity, list amount and unit price at ledger scale, the discounts the
    sale's terms give on it and what the customer is charged after them
    (``charged``, per unit ``charged_unit``)."""

    dimension: str
    price_id: int
    quantity: Decimal
    units: Decimal
    unit: Decimal
    listed: Decimal
    found: tuple[Discount, ...]
    charged: Decimal
    charged_unit: Decimal


def allocate_cap(
    charges: Sequence[tuple[str, Decimal]], bid: Decimal
) -> dict[str, Decimal]:
    """How much of each charge a capped bid takes off (metric → amount): the
    excess of the charges over ``bid``, from the largest charge first (then
    by metric code), each by at most its own amount; empty at or under the
    bid. Pure."""
    excess = PRICING_CONTEXT.subtract(total(amount for _code, amount in charges), bid)
    taken: dict[str, Decimal] = {}
    for code, amount in sorted(charges, key=lambda pair: (-pair[1], pair[0])):
        if excess <= 0:
            break
        take = min(excess, amount)
        if take > 0:
            taken[code] = take
            excess = PRICING_CONTEXT.subtract(excess, take)
    return taken


def _split(
    card: LoadedCard,
    chosen: PriceSelection,
    terms: SplitTerms,
    customer: Mapping[str, CostLine],
    provider: Mapping[str, CostLine],
    parties: Parties,
    cap: Decimal | None = None,
) -> list[SplitLine]:
    """Every customer cost line split three ways (module docstring) —
    under a capped bid ``cap``, the charges held to it (:func:`allocate_cap`)
    and the excess funded as the module docstring's capped-bid rule says."""
    priced: list[_Charged] = []
    for dimension, cost in customer.items():
        if cost.quantity == 0:
            continue
        listed = quantize_for_ledger(cost.amount)
        unit = quantize_for_ledger(cost.unit_price)
        found = tuple(
            discounts_for(ListLine(dimension, cost.quantity, listed), terms.discounts)
        )
        c, c_unit = listed, unit
        if found:
            c = PRICING_CONTEXT.subtract(listed, total(d.amount for d in found))
            c_unit = _per_unit(c, cost.quantity)
        priced.append(
            _Charged(
                dimension,
                _row_id(card, chosen, PriceParty.CUSTOMER, dimension),
                cost.quantity,
                quantize_for_ledger(cost.quantity),
                unit,
                listed,
                found,
                c,
                c_unit,
            )
        )
    taken = (
        {}
        if cap is None
        else allocate_cap([(p.dimension, p.charged) for p in priced], cap)
    )
    owed = [
        _owed(card, chosen, terms, provider, line, taken.get(line.dimension, _ZERO))
        for line in priced
    ]
    by_provider = _provider_funding(priced, owed, taken)
    lines: list[SplitLine] = []
    for line, split in zip(priced, owed, strict=True):
        lines.extend(
            _emit(
                line,
                split,
                parties,
                taken.get(line.dimension, _ZERO),
                by_provider.get(line.dimension, _ZERO),
            )
        )
    return lines


_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class _Owed:
    """One line's split before it is written: what the customer is charged
    (after any cap), what the provider is owed and what the platform keeps —
    each with its unit price and the price row it names."""

    charged: Decimal
    charged_unit: Decimal
    payable: Decimal
    payable_unit: Decimal
    payable_id: int
    revenue: Decimal
    revenue_unit: Decimal
    revenue_id: int


def _owed(
    card: LoadedCard,
    chosen: PriceSelection,
    terms: SplitTerms,
    provider: Mapping[str, CostLine],
    line: _Charged,
    excess: Decimal,
) -> _Owed:
    listed, unit = line.listed, line.unit
    c, c_unit = line.charged, line.charged_unit
    if excess:
        # What a capped bid collects on this line: the take (below) is a
        # share of it — the cap is a discount the sale's parties fund, never
        # money the platform takes a share of without collecting it.
        c = PRICING_CONTEXT.subtract(c, excess)
        c_unit = _per_unit(c, line.quantity)
    if terms.take_bps is not None:
        share = PRICING_CONTEXT.divide(Decimal(terms.take_bps), _BPS)
        base, base_unit = (
            (listed, unit)
            if terms.take_base is TakeBase.LIST and not excess
            else (c, c_unit)
        )
        take = quantize_for_ledger(PRICING_CONTEXT.multiply(base, share))
        take_unit = quantize_for_ledger(PRICING_CONTEXT.multiply(base_unit, share))
        # The provider is owed the LIST amount less the take; a discount it
        # funds is its own debit line, never folded in here.
        return _Owed(
            c,
            c_unit,
            PRICING_CONTEXT.subtract(listed, take),
            PRICING_CONTEXT.subtract(unit, take_unit),
            line.price_id,
            take,
            take_unit,
            line.price_id,
        )
    row = provider.get(line.dimension)
    if row is None:
        raise RatingRefused(
            f"card {card.card.id} has no provider price for {line.dimension}"
        )
    payable = quantize_for_ledger(row.amount)
    payable_unit = quantize_for_ledger(row.unit_price)
    # The spread is between the two LIST prices: what the customer is let
    # off is funded by the party the discount names.
    return _Owed(
        c,
        c_unit,
        payable,
        payable_unit,
        _row_id(card, chosen, PriceParty.PROVIDER, line.dimension),
        PRICING_CONTEXT.subtract(listed, payable),
        PRICING_CONTEXT.subtract(unit, payable_unit),
        line.price_id,
    )


def _provider_funding(
    priced: Sequence[_Charged], owed: Sequence[_Owed], taken: Mapping[str, Decimal]
) -> dict[str, Decimal]:
    """How much of each line's cap excess the provider funds: at most what
    the sale leaves it owed (its payable credits less the discounts it
    funds, across the sale — never below zero), taken line by line in the
    order the excess was, the platform funding the rest. Pure."""
    if not taken:
        return {}
    room = max(
        _ZERO,
        PRICING_CONTEXT.subtract(
            total(max(split.payable, _ZERO) for split in owed),
            total(
                d.amount
                for line in priced
                for d in line.found
                if d.funded_by is FundedBy.PROVIDER
            ),
        ),
    )
    funding: dict[str, Decimal] = {}
    for code, excess in sorted(
        taken.items(),
        key=lambda pair: (
            -next(p.charged for p in priced if p.dimension == pair[0]),
            pair[0],
        ),
    ):
        share = min(excess, room)
        funding[code] = share
        room = PRICING_CONTEXT.subtract(room, share)
    return funding


def _emit(
    line: _Charged,
    split: _Owed,
    parties: Parties,
    excess: Decimal,
    by_provider: Decimal,
) -> list[SplitLine]:
    """One line's split as ledger lines (module docstring): the charge, the
    provider's payable, the discounts by who funds them, a capped bid's
    excess by who funds it, and the platform's revenue."""
    dimension, price_id, units = line.dimension, line.price_id, line.units
    out = [
        SplitLine(
            dimension,
            price_id,
            units,
            split.charged_unit,
            split.charged,
            LedgerAccount.CUSTOMER_RECEIVABLE,
            LedgerSide.DEBIT,
            parties.customer_org_id,
            LineRole.CHARGE,
        )
    ]
    if split.payable > 0:
        out.append(
            SplitLine(
                dimension,
                split.payable_id,
                units,
                split.payable_unit,
                split.payable,
                LedgerAccount.PROVIDER_PAYABLE,
                LedgerSide.CREDIT,
                parties.provider_org_id,
                LineRole.PAYABLE,
            )
        )
    for discount in line.found:
        funded_by_provider = discount.funded_by is FundedBy.PROVIDER
        out.append(
            SplitLine(
                dimension,
                price_id,
                units,
                _per_unit(discount.amount, line.quantity),
                discount.amount,
                LedgerAccount.PROVIDER_PAYABLE
                if funded_by_provider
                else LedgerAccount.PROMO_EXPENSE,
                LedgerSide.DEBIT,
                parties.provider_org_id if funded_by_provider else None,
                LineRole.DISCOUNT,
                discount.modifier_id,
            )
        )
    by_platform = PRICING_CONTEXT.subtract(excess, by_provider)
    for amount, account, party in (
        (by_provider, LedgerAccount.PROVIDER_PAYABLE, parties.provider_org_id),
        (by_platform, LedgerAccount.PROMO_EXPENSE, None),
    ):
        if amount > 0:
            out.append(
                SplitLine(
                    dimension,
                    price_id,
                    units,
                    _per_unit(amount, line.quantity),
                    amount,
                    account,
                    LedgerSide.DEBIT,
                    party,
                    LineRole.BID_CAP,
                )
            )
    # A negative spread is left unbooked on purpose (module docstring): the
    # balance check then refuses the whole set.
    if split.revenue > 0:
        out.append(
            SplitLine(
                dimension,
                split.revenue_id,
                units,
                split.revenue_unit,
                split.revenue,
                LedgerAccount.PLATFORM_REVENUE,
                LedgerSide.CREDIT,
                None,
                LineRole.REVENUE,
            )
        )
    return out


def bid_result(
    lines: Sequence[SplitLine], bid: Decimal, enforcement: BidEnforcement
) -> BidCapResult:
    """How a rating under a per-request bid came out: within it, over it and
    capped, or over it and billed as measured (a routing-only bid) — judged
    on what the usage cost before any cap (the charges and what a cap took
    off them)."""
    charged = total(
        line.amount
        for line in lines
        if line.role is LineRole.CHARGE or line.role is LineRole.BID_CAP
    )
    if charged <= bid:
        return BidCapResult.WITHIN
    if enforcement is BidEnforcement.CAP:
        return BidCapResult.CAPPED
    return BidCapResult.OVER_BID


@dataclass(frozen=True, slots=True)
class Balance:
    """A set of lines' debits and credits, exactly."""

    debits: Decimal
    credits: Decimal

    @property
    def balanced(self) -> bool:
        return self.debits == self.credits


def balance(
    entries: Sequence[LedgerEntry] | Sequence[ReservationEntry] | Sequence[SplitLine],
) -> Balance:
    """Debits and credits of ``entries``, summed exactly."""
    return Balance(
        total(e.amount for e in entries if e.side is LedgerSide.DEBIT),
        total(e.amount for e in entries if e.side is LedgerSide.CREDIT),
    )


def account_net(entries: Sequence[LedgerEntry], account: LedgerAccount) -> Decimal:
    """``account``'s net over ``entries`` on its normal side: what the
    customer owes on its receivable, what the provider is owed on its payable,
    what the platform kept on its revenue."""
    normal = _NORMAL_SIDE[account]
    grows = total(
        e.amount for e in entries if e.account is account and e.side is normal
    )
    shrinks = total(
        e.amount for e in entries if e.account is account and e.side is not normal
    )
    return PRICING_CONTEXT.subtract(grows, shrinks)


def net_receivable(entries: Sequence[LedgerEntry]) -> Decimal:
    """Debits minus credits on the customer receivable, exactly."""
    return account_net(entries, LedgerAccount.CUSTOMER_RECEIVABLE)


# ── Reserved capacity ────────────────────────────────────────────────────────


def reservation_net(entries: Sequence[ReservationEntry]) -> Decimal:
    """A reservation's lines on the customer's receivable, net, exactly."""
    return PRICING_CONTEXT.subtract(
        total(
            e.amount
            for e in entries
            if e.account is LedgerAccount.CUSTOMER_RECEIVABLE
            and e.side is LedgerSide.DEBIT
        ),
        total(
            e.amount
            for e in entries
            if e.account is LedgerAccount.CUSTOMER_RECEIVABLE
            and e.side is LedgerSide.CREDIT
        ),
    )


def reservation_seat_hours(reservation: Reservation) -> int:
    """What a reservation is billed for: its seats times the whole hours of
    its term."""
    if reservation.valid_until is None:
        raise RatingRefused(f"reservation {reservation.uid} has no end to bill to")
    seconds = int((reservation.valid_until - reservation.valid_from).total_seconds())
    return reservation.seats * (seconds // 3600)


async def rate_reservation(
    reservation: Reservation, card: LoadedCard, contract: Contract, db: Database
) -> list[ReservationEntry]:
    """Bill ``reservation`` on its frozen ``card`` and ``contract``: its
    seat-hours at the card's seat-hour price, split three ways exactly as a
    request's usage is (:func:`split_capacity`), written as
    :class:`~services.marketplace.models.ReservationEntry` lines and read back
    balanced inside the caller's transaction (the database checks the same
    at COMMIT). The reservation is bought and billed in one transaction, so a
    reservation exists exactly when its lines do.

    **The billing rule: prepaid, whole term, at purchase.** Every seat-hour
    of the term is billed once, when it is bought, in the settlement period
    open then — a term that runs into later periods is not accrued across
    them. The seats are the customer's for the whole term the moment it
    buys them (they are taken out of the deployment's inventory for every
    instant of it), so the sale is complete at purchase, as a prepaid
    invoice is; its later periods state nothing for it. Proration belongs
    with a cancellation, which gives back the unused share of the term and
    posts its reversal in the period it happens in
    (:func:`reverse_reservation`)."""
    lines = split_capacity(
        card,
        contract_terms(contract, listing_id=reservation.listing_id),
        reservation_seat_hours(reservation),
        Parties(reservation.org_id, reservation.provider_org_id),
    )
    period = await posting_period(reservation.currency, db)
    entries = [
        ReservationEntry(
            reservation_id=reservation.id,
            rate_card_price_id=line.rate_card_price_id,
            contract_id=contract.id,
            metric_code=line.metric_code,
            quantity=line.quantity,
            unit_price=line.unit_price,
            amount=line.amount,
            currency=reservation.currency,
            account=line.account,
            side=line.side,
            role=line.role,
            party_org_id=line.party_org_id,
            customer_org_id=reservation.org_id,
            provider_org_id=reservation.provider_org_id,
            period_start=period,
        )
        for line in lines
    ]
    await authority_objects(ReservationEntry, _THIS).using(db).bulk_create(entries)
    stored = (
        await ReservationEntry.objects.using(db)
        .filter(reservation_id=reservation.id)
        .order_by("id")
        .all()
    )
    books = balance(stored)
    if not books.balanced:
        raise UnbalancedLedger(
            f"reservation {reservation.uid}: debits {books.debits} != credits "
            f"{books.credits} on card {card.card.id} under contract {contract.id}"
        )
    return stored


@dataclass(frozen=True, slots=True)
class BillLine:
    """One line of a bill, as a prorated reversal reads it: its side, amount
    and quantity."""

    side: LedgerSide
    amount: Decimal
    quantity: Decimal


def prorated_reversal(
    lines: Sequence[BillLine], share: Fraction
) -> tuple[tuple[Decimal, Decimal], ...]:
    """The reversal of ``share`` (a fraction in ``[0, 1]``) of a balanced
    bill, line by line: each ``(amount, quantity)`` its exact share at ledger
    scale — and the sides kept balanced. Every amount is quantized once,
    half-even; what the quantization leaves between the debits and the
    credits (a few units of the ledger's last place at most) is taken on the
    largest line of the smaller side, so the reversal balances exactly as the
    bill did, no amount is negative, and a whole share reverses every line to
    the digit. Pure and exact (:class:`~fractions.Fraction` for the share,
    the pricing context for the sums)."""
    if not 0 <= share <= 1:
        raise ValueError(f"a reversal is a share in [0, 1] of the bill, got {share}")
    amounts = [
        quantize_for_ledger(fraction_to_decimal(Fraction(line.amount) * share))
        for line in lines
    ]
    quantities = [
        quantize_for_ledger(fraction_to_decimal(Fraction(line.quantity) * share))
        for line in lines
    ]
    debits = total(
        a
        for a, line in zip(amounts, lines, strict=True)
        if line.side is LedgerSide.DEBIT
    )
    credits = total(
        a
        for a, line in zip(amounts, lines, strict=True)
        if line.side is LedgerSide.CREDIT
    )
    short = LedgerSide.CREDIT if debits > credits else LedgerSide.DEBIT
    gap = PRICING_CONTEXT.subtract(max(debits, credits), min(debits, credits))
    if gap:
        largest = max(
            (i for i, line in enumerate(lines) if line.side is short),
            key=lambda i: (amounts[i], -i),
        )
        amounts[largest] = PRICING_CONTEXT.add(amounts[largest], gap)
    return tuple(zip(amounts, quantities, strict=True))


async def reverse_reservation(
    reservation: Reservation, share: Fraction, db: Database
) -> list[ReservationEntry]:
    """Give back ``share`` of ``reservation``'s bill — the unused part of its
    term, when it is cancelled: every line of the bill reversed on the
    opposite side (``reverses_id``) at its exact share
    (:func:`prorated_reversal`), posted in the settlement period open now, in
    the caller's transaction, and the reservation's lines read back balanced
    (the database checks the same at COMMIT). A line reversed once is never
    reversed again. The reservation's lines after it."""
    bill = (
        await ReservationEntry.objects.using(db)
        .filter(reservation_id=reservation.id, reverses_id__isnull=True)
        .order_by("id")
        .all()
    )
    reversed_already = (
        await ReservationEntry.objects.using(db)
        .filter(reservation_id=reservation.id, reverses_id__isnull=False)
        .first()
    )
    if reversed_already is not None:
        raise RatingRefused(f"reservation {reservation.uid} was reversed already")
    period = await posting_period(reservation.currency, db)
    shares = prorated_reversal(
        [BillLine(e.side, e.amount, e.quantity) for e in bill], share
    )
    entries = [
        ReservationEntry(
            reservation_id=reservation.id,
            reverses_id=e.id,
            rate_card_price_id=e.rate_card_price_id,
            contract_id=e.contract_id,
            metric_code=e.metric_code,
            quantity=units,
            unit_price=e.unit_price,
            amount=amount,
            currency=e.currency,
            account=e.account,
            side=LedgerSide.CREDIT if e.side is LedgerSide.DEBIT else LedgerSide.DEBIT,
            role=e.role,
            party_org_id=e.party_org_id,
            customer_org_id=e.customer_org_id,
            provider_org_id=e.provider_org_id,
            period_start=period,
        )
        for e, (amount, units) in zip(bill, shares, strict=True)
        if amount > 0
    ]
    if entries:
        await authority_objects(ReservationEntry, _THIS).using(db).bulk_create(entries)
    stored = (
        await ReservationEntry.objects.using(db)
        .filter(reservation_id=reservation.id)
        .order_by("id")
        .all()
    )
    books = balance(stored)
    if not books.balanced:
        raise UnbalancedLedger(
            f"reservation {reservation.uid}: debits {books.debits} != credits "
            f"{books.credits} after its reversal"
        )
    return stored


# ── The rater ────────────────────────────────────────────────────────────────


async def _hold_estimate(
    request: InferenceRequest,
    snapshot: RequestSnapshot,
    estimate: UsageRecord,
    db: Database,
) -> UsageHold | None:
    """Hold what ``estimate`` would cost the customer — no ledger line. None
    when the request already holds (the estimate was held before), or when
    it is no longer in flight (cancelled, timed out, expired while the rating
    task waited on the queue): a finished call reserves nothing, and the
    verb that finished it released what was held."""
    if request.state not in PENDING_STATES:
        return None
    held = await UsageHold.objects.using(db).filter(request_id=request.id).first()
    if held is not None:
        return None
    _, estimated = await usage_quantities(estimate, db)
    card = await load_card(snapshot.rate_card_id, db)
    selection = card.select(
        snapshot_facts(
            snapshot,
            None,
            estimated.get(TOKENS_IN),
            await dated_for_rating(card, (), snapshot, db),
        ),
        snapshot.listing_id,
        decode_mask(snapshot.attr_mask),
        snapshot_prices(snapshot),
    )
    amount = customer_amount(selection, estimated)
    return await UsageHold.open(
        {"request_id": request.id},
        valid_until=None,
        db=db,
        org_id=snapshot.org_id,
        usage_record_id=estimate.id,
        rate_card_id=snapshot.rate_card_id,
        amount=amount,
        currency=snapshot.currency,
    )


async def release_hold(request_id: int, *, reason: str, db: Database) -> None:
    """Close ``request_id``'s open hold, if any, with no rating — the request
    ended with no billable usage (a batch item that expired): what an
    estimate reserved is released, and nothing is billed. In the caller's
    transaction, under the request's lock."""
    await UsageHold.close({"request_id": request_id}, reason=reason, db=db)


async def stale_holds(now: datetime, grace: timedelta, db: Database) -> list[int]:
    """The requests (by row id) holding an estimate open for longer than
    ``grace`` although they are finished — no longer pending — and nothing
    about them waits for a decision: a hold closes at the first billable
    rating, at a timeout or expiry, or when an unratable issue is rejected, so
    one still open is held against its customer for nothing. The doctor's
    finding (``marketplace.open_issues``)."""
    open_holds = (
        await UsageHold.objects.using(db)
        .filter(valid_from__lt=now - grace)
        .current(now)
        .values_list("request_id", flat=True)
        .all()
    )
    if not open_holds:
        return []
    finished = (
        await InferenceRequest.objects.using(db)
        .filter(id__in=list(open_holds))
        .exclude(state__in=sorted(PENDING_STATES, key=lambda s: s.value))
        .values_list("id", flat=True)
        .all()
    )
    if not finished:
        return []
    waiting = set(
        await UsageIssue.objects.using(db)
        .filter(
            Exists(
                IssueStateInterval.objects.filter(
                    issue_id=OuterRef("id"),
                    valid_until__isnull=True,
                    state__in=[
                        IssueState.OPEN,
                        IssueState.ANSWERED,
                        IssueState.ESCALATED,
                    ],
                )
            ),
            request_id__in=list(finished),
        )
        .values_list("request_id", flat=True)
        .all()
    )
    return sorted(r for r in finished if r not in waiting)


async def _first_period(request_id: int, db: Database) -> date | None:
    """The earliest settlement period any line of ``request_id`` was posted
    in, if it has lines."""
    rows = (
        await LedgerEntry.objects.using(db)
        .filter(request_id=request_id)
        .aggregate(first=Min("period_start"))
    )
    first = rows["first"]
    return first if isinstance(first, date) else None


async def rate_request(request_id: int, *, db: Database) -> RatingOutcome:
    """Rate ``request_id``'s billable usage against its frozen card and
    contract, or hold its estimate (see the module docstring). Safe to run
    any number of times. Every run is counted by what it did.

    Raises:
        RatingRefused: the frozen card cannot price the usage under the
            frozen contract (a spread contract on a card with no provider
            prices).
        UnbalancedLedger: the lines would not balance; nothing is written —
            found by the rater's own sum before COMMIT, or by the database's
            ``balanced_by`` check AT COMMIT (SQLSTATE 23H04,
            :class:`~hyperdjango.journal.UnbalancedJournalError`): both are
            the same answer on every run, never a transient error to retry.
    """
    try:
        outcome = await _rate(request_id, db)
    except RatingRefused:
        RATINGS.inc_tuple((RatingResult.REFUSED.value,))
        raise
    except UnbalancedLedger:
        RATINGS.inc_tuple((RatingResult.UNBALANCED.value,))
        raise
    except UnbalancedJournalError as exc:
        RATINGS.inc_tuple((RatingResult.UNBALANCED.value,))
        raise UnbalancedLedger(
            f"request {request_id}: the database refused the rating's lines at "
            f"COMMIT as unbalanced: {exc}"
        ) from exc
    if outcome.written:
        result = RatingResult.WRITTEN
    elif outcome.hold_id is not None:
        result = RatingResult.HELD
    else:
        result = RatingResult.NOOP
    RATINGS.inc_tuple((result.value,))
    return outcome


async def _rate(request_id: int, db: Database) -> RatingOutcome:
    async with db.transaction():
        request = (
            await InferenceRequest.objects.using(db)
            .filter(id=request_id)
            .select_for_update()
            .first()
        )
        if request is None:
            return RatingOutcome(request_id, None, False, 0, 0)
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request_id)
            .first()
        )
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request_id).all()
        )
        usage = current_usage(records)
        previous = (
            await Rating.objects.using(db)
            .filter(request_id=request_id)
            .order_by("-id")
            .first()
        )
        previous_id = None if previous is None else previous.id
        if snapshot is None:
            return RatingOutcome(request_id, previous_id, False, 0, 0)
        if usage is None:
            estimate = current_estimate(records)
            hold = (
                None
                if estimate is None
                else await _hold_estimate(request, snapshot, estimate, db)
            )
            return RatingOutcome(
                request_id, previous_id, False, 0, 0, None if hold is None else hold.id
            )
        if previous is not None and previous.usage_record_id == usage.id:
            return RatingOutcome(request_id, previous.id, False, 0, 0)
        already = (
            await Rating.objects.using(db).filter(usage_record_id=usage.id).first()
        )
        if already is not None:
            # A record that was rated and then replaced is never rated again.
            return RatingOutcome(request_id, previous_id, False, 0, 0)

        stated, metrics = await usage_quantities(usage, db)
        card = await load_card(snapshot.rate_card_id, db)
        contract = (
            await Contract.objects.using(db).filter(id=snapshot.contract_id).first()
        )
        if contract is None:
            raise RatingRefused(f"request {request.uid}: its frozen contract is gone")
        modifiers = await compiled_modifiers(snapshot.modifier_ids, db)
        facts = snapshot_facts(
            snapshot,
            output_facts(records, usage),
            metrics.get(TOKENS_IN),
            await dated_for_rating(card, modifiers, snapshot, db),
        )
        # The offer as it was sold: the attribute mask frozen at accept.
        offer_mask = decode_mask(snapshot.attr_mask)
        parties = Parties(snapshot.org_id, snapshot.provider_org_id)
        # The per-request bid frozen at accept: a capped one never lets the
        # charge pass it (the excess is funded, the take a share of what is
        # collected); a routing-only one is counted over the bid when the
        # usage cost more.
        bid = snapshot.bid_request
        enforcement = snapshot.bid_enforcement
        lines = split_usage(
            card,
            contract_terms(contract, modifiers, facts, snapshot.listing_id, offer_mask),
            metrics,
            parties,
            # The spot ask frozen on the snapshot, never a tick read now (I8).
            card.select(
                facts, snapshot.listing_id, offer_mask, snapshot_prices(snapshot)
            ),
            cap=bid if enforcement is BidEnforcement.CAP else None,
        )
        result = (
            None
            if bid is None or enforcement is None
            else bid_result(lines, bid, enforcement)
        )
        mismatch = await declaration_mismatch(snapshot, metrics, db)
        unpriced = await unpriced_billable(
            {code for code, n in stated.items() if n > 0}, card, db
        )

        written = await insert_new_rows(
            Rating,
            [
                Rating(
                    request_id=request_id,
                    usage_record_id=usage.id,
                    rate_card_id=snapshot.rate_card_id,
                    replaces_id=previous_id,
                )
            ],
            conflict=("usage_record_id",),
            db=db,
        )
        if not written:
            return RatingOutcome(request_id, None, False, 0, 0)
        rating = written[0]
        if unpriced:
            UNPRICED_BILLABLE.inc(len(unpriced))
        if result is not None:
            BID_CAPS.inc_tuple((result.value,))
        for line in lines:
            if (
                line.role is LineRole.DISCOUNT
                and line.side is LedgerSide.DEBIT
                and line.account in _FUNDER
            ):
                DISCOUNTS.inc_tuple((_FUNDER[line.account].value,))

        # The settlement period these lines are posted in (the book's key is
        # held shared to COMMIT, so no close judges the period meanwhile) and
        # whether an earlier period already stated this request — then the
        # whole bundle is an adjustment of it.
        period = await posting_period(snapshot.currency, db)
        first = await _first_period(request_id, db)
        adjustment = first is not None and first < period
        reversals: list[LedgerEntry] = []
        if previous is not None:
            replaced = (
                await LedgerEntry.objects.using(db)
                .filter(rating_id=previous.id, reverses_id=None)
                .order_by("id")
                .all()
            )
            reversals = [
                LedgerEntry(
                    request_id=request_id,
                    rating_id=rating.id,
                    usage_record_id=line.usage_record_id,
                    rate_card_price_id=line.rate_card_price_id,
                    contract_id=line.contract_id,
                    modifier_id=line.modifier_id,
                    reverses_id=line.id,
                    metric_code=line.metric_code,
                    quantity=line.quantity,
                    unit_price=line.unit_price,
                    amount=line.amount,
                    currency=line.currency,
                    account=line.account,
                    side=_OPPOSITE[line.side],
                    role=line.role,
                    party_org_id=line.party_org_id,
                    customer_org_id=line.customer_org_id,
                    provider_org_id=line.provider_org_id,
                    period_start=period,
                    adjustment=adjustment,
                )
                for line in replaced
            ]
        fresh = [
            LedgerEntry(
                request_id=request_id,
                rating_id=rating.id,
                usage_record_id=usage.id,
                rate_card_price_id=line.rate_card_price_id,
                contract_id=contract.id,
                modifier_id=line.modifier_id,
                reverses_id=None,
                metric_code=line.metric_code,
                quantity=line.quantity,
                unit_price=line.unit_price,
                amount=line.amount,
                currency=snapshot.currency,
                account=line.account,
                side=line.side,
                role=line.role,
                party_org_id=line.party_org_id,
                customer_org_id=snapshot.org_id,
                provider_org_id=snapshot.provider_org_id,
                period_start=period,
                adjustment=adjustment,
            )
            for line in lines
        ]
        # One INSERT for the whole bundle (reversals, then the new lines),
        # through the ledger's write authority.
        await (
            authority_objects(LedgerEntry, _THIS)
            .using(db)
            .bulk_create([*reversals, *fresh])
        )
        await UsageHold.close({"request_id": request_id}, reason="rated", db=db)

        stored = await LedgerEntry.objects.using(db).filter(request_id=request_id).all()
        books = balance(stored)
        if not books.balanced:
            raise UnbalancedLedger(
                f"request {request.uid}: debits {books.debits} != credits "
                f"{books.credits} after rating usage {usage.id} on card "
                f"{snapshot.rate_card_id} under contract {contract.id}"
            )
        return RatingOutcome(
            request_id,
            rating.id,
            True,
            len(reversals),
            len(fresh),
            mismatch=mismatch,
        )


# ── Statements ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SpotMark:
    """Which spot tick a statement line was priced at: ``spot tick #seq at
    effective_at`` beside the line (the snapshot's frozen copy, which the
    tick table's retention never reaches)."""

    tick_id: int
    seq: int
    effective_at: datetime

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "tick_id": self.tick_id,
            "seq": self.seq,
            "effective_at": self.effective_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class BidMark:
    """The per-request bid a statement's request was sold under, as its
    snapshot froze it — beside its lines with whether its charge went over
    it (``over_bid``: a routing-only bid the usage passed; a capped one
    never is)."""

    request: Decimal
    enforcement: BidEnforcement

    def to_json(self, net: Decimal) -> dict[str, JSONValue]:
        return {
            "request": str(quantity(self.request)),
            "enforcement": self.enforcement.value,
            "over_bid": net > self.request,
        }


@dataclass(frozen=True, slots=True)
class SaleMarks:
    """What a statement shows beside each request's lines, by request id:
    the spot tick it was priced at, the bid it was sold under."""

    spot: dict[int, SpotMark]
    bids: dict[int, BidMark]


async def sale_marks(request_ids: Sequence[int], db: Database) -> SaleMarks:
    """The spot tick and the per-request bid each of ``request_ids`` was
    sold at, by request id — one read of their snapshots; a request sold at
    its card, or with no bid, is left out of that map."""
    if not request_ids:
        return SaleMarks({}, {})
    rows = (
        await RequestSnapshot.objects.using(db)
        .filter(request_id__in=list(request_ids))
        .values(
            "request_id",
            "spot_tick_id",
            "spot_seq",
            "spot_effective_at",
            "bid_request",
            "bid_enforcement",
        )
        .all()
    )
    spot: dict[int, SpotMark] = {}
    bids: dict[int, BidMark] = {}
    for row in rows:
        if row["spot_tick_id"] is not None:
            spot[row["request_id"]] = SpotMark(
                row["spot_tick_id"], row["spot_seq"], row["spot_effective_at"]
            )
        if row["bid_request"] is not None and row["bid_enforcement"] is not None:
            bids[row["request_id"]] = BidMark(
                row["bid_request"], BidEnforcement(row["bid_enforcement"])
            )
    return SaleMarks(spot, bids)


@dataclass(frozen=True, slots=True)
class StatementRequest:
    """One request on a party's statement: its lines on the party's account,
    the currency they are in (a request is priced in its card's one
    currency), and their net on that account's normal side."""

    request_uid: str
    currency: str
    lines: tuple[LedgerEntry, ...]
    net: Decimal
    spot: SpotMark | None = None
    """The spot tick the request's sale was priced at, as its snapshot froze
    it (``None``: the card's own prices)."""
    bid: BidMark | None = None
    """The per-request bid it was sold under (``None``: none)."""

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "request_id": self.request_uid,
            "currency": self.currency,
            "net": str(quantity(self.net)),
            "spot": None if self.spot is None else self.spot.to_json(),
            "bid": None if self.bid is None else self.bid.to_json(self.net),
            "lines": [
                {
                    "id": e.id,
                    "rating_id": e.rating_id,
                    "metric_code": e.metric_code,
                    "quantity": str(quantity(e.quantity)),
                    "unit_price": str(quantity(e.unit_price)),
                    "amount": str(quantity(e.amount)),
                    "side": e.side.value,
                    "reverses": e.reverses_id,
                }
                for e in self.lines
            ],
        }


@dataclass(frozen=True, slots=True)
class Statement:
    """A party's lines on one account, request by request, and the total in
    each currency.

    The customer's statement is its receivable (what it owes), the provider's
    its payable (what it is owed): the SAME rated lines of the same requests,
    grouped by the party each line names. Amounts in different currencies are
    never added together: ``totals`` has one total per currency. A page of
    the requests is a listing: they are under ``results`` and
    ``next_cursor`` continues it (None on the last page).
    """

    party_org_id: int
    account: LedgerAccount
    requests: tuple[StatementRequest, ...]
    totals: dict[str, Decimal]
    next_cursor: str | None = None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "account": self.account.value,
            "totals": {
                currency: str(quantity(amount))
                for currency, amount in sorted(self.totals.items())
            },
            "results": [r.to_json() for r in self.requests],
            "next_cursor": self.next_cursor,
        }


def statement_cursor_scope(party_org_id: int, account: LedgerAccount) -> str:
    """What a statement page's cursor is signed for: the statement listing,
    the party and the account — another party's or account's cursor is
    refused (:class:`hyperdjango.keyset.CursorRefused`, a 400)."""
    return f"ledger_statement:{party_org_id}:{account.value}"


async def statement(
    party_org_id: int,
    account: LedgerAccount,
    *,
    db: Database,
    cursor: str | None = None,
    limit: int = STATEMENT_PAGE,
) -> Statement:
    """One page of ``party_org_id``'s lines on ``account``, grouped by
    request, keyset-paged by request (``cursor`` — the previous page's
    ``next_cursor`` — and ``limit`` requests a page), with the party's
    totals per currency over EVERY request, summed in the database.

    ``next_cursor`` continues the listing, ``None`` on the last page. It is
    signed for this party and account (:func:`statement_cursor_scope`); one
    that is not this statement's is refused, never read as the first page."""
    lines_of = LedgerEntry.objects.using(db).filter(
        party_org_id=party_org_id, account=account
    )
    scope = statement_cursor_scope(party_org_id, account)
    after_id = decode_boundary(cursor, scope, int) if cursor else None
    page_of = lines_of if after_id is None else lines_of.filter(request_id__gt=after_id)
    page_ids = list(
        await page_of.values_list("request_id", flat=True)
        .distinct()
        .order_by("request_id")
        .limit(limit + 1)
        .all()
    )
    more = len(page_ids) > limit
    page_ids = page_ids[:limit]
    entries = (
        await lines_of.filter(request_id__in=page_ids)
        .order_by("request_id", "id")
        .all()
        if page_ids
        else []
    )
    uids: dict[int, str] = {}
    if page_ids:
        rows = await InferenceRequest.objects.using(db).filter(id__in=page_ids).all()
        uids = {r.id: r.uid for r in rows}
    grouped: dict[int, list[LedgerEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.request_id, []).append(entry)
    marks = await sale_marks(page_ids, db)
    requests = tuple(
        StatementRequest(
            uids[rid],
            lines[0].currency,
            tuple(lines),
            account_net(lines, account),
            marks.spot.get(rid),
            # The bid is the customer's: shown (and judged against the net)
            # on its receivable only.
            marks.bids.get(rid)
            if account is LedgerAccount.CUSTOMER_RECEIVABLE
            else None,
        )
        for rid, lines in grouped.items()
    )
    return Statement(
        party_org_id,
        account,
        requests,
        await _totals(lines_of, account),
        encode_cursor("next", (page_ids[-1],), scope) if more and page_ids else None,
    )


async def _totals(lines_of: QuerySet, account: LedgerAccount) -> dict[str, Decimal]:
    """``account``'s net per currency over every line ``lines_of`` holds, on
    the account's normal side — one grouped sum in the database."""
    sums = (
        await lines_of.values("currency", "side").annotate(summed=Sum("amount")).all()
    )
    normal = _NORMAL_SIDE[account].value
    grows: dict[str, list[Decimal]] = {}
    shrinks: dict[str, list[Decimal]] = {}
    for row in sums:
        into = grows if row["side"] == normal else shrinks
        into.setdefault(row["currency"], []).append(Decimal(row["summed"]))
    return {
        currency: PRICING_CONTEXT.subtract(
            total(grows.get(currency, [])), total(shrinks.get(currency, []))
        )
        for currency in sorted({*grows, *shrinks})
    }
