"""Traffic: what a sale is made of, and the usage a request reports.

Following the architecture's service boundaries:

* the pieces accept is made of (:mod:`services.marketplace.accept` routes
  through the customer's policy and freezes the chosen offer): the
  :class:`Buyer` a sale is made to, :func:`nothing_on_sale` (a 403 carrying
  the access reason codes of the offers the customer may know of — an offer
  it may not, :func:`~services.marketplace.policy.may_disclose`, is for it
  not on sale — else a 409), :func:`contract_for_sale` (the contract in
  force, :func:`~services.marketplace.contracts.contract_in_force`; none is
  a 409) and :func:`frozen_snapshot` (the offer, listing, deployment,
  provider, mode, tier, the rate card in force at the accept instant, the
  contract and the declared input facts — nothing that happens to the offer
  or the contracts afterwards reaches it). They are the batch submission's
  too (:mod:`services.marketplace.batch`). Accept lives apart so the money
  path, which reads this module for usage, never reaches the routing
  policy.

* :func:`ingest_usage` — under the request's lock, write one usage record,
  its metric rows and its output facts, idempotent by the record's natural
  key (``{uid}:trailer``,
  ``{uid}:estimate``), and enqueue the rater in the SAME transaction on the
  job queue: the job row commits with the usage or not at all.
  Rating never runs inside ingest — ingest stays cheap and idempotent, and a
  replay of a report already taken writes nothing and enqueues nothing. An
  estimate is taken the same way, but the rater only HOLDS it (never a
  ledger line): the trailer is the first billable rating, and it completes
  the request. A batch item whose window closed with no usage is refused
  (:class:`BatchItemExpired`, 409): it expired, billed nothing; so is a
  request past its answer deadline (:class:`RequestTimedOut`, 409).

* :func:`fail_timed_out` — the scheduled job for requests answered in the
  call that the router never reported: at their ``timeout_at`` (accept + the
  mode's ``default_sla``) each is failed under its lock, billed nothing, its
  hold released and its place in flight freed.

Metric codes are resolved against the metric catalog
(:func:`~services.marketplace.policy.resolve_report`): known quantities are
normalised by the platform (each in its metric's reporting unit or the unit
the report names, stored as its exact canonical quantity, the platform's
sums checked) and become usage metrics, known output facts the record's
facts, and a code the catalog does not know is quarantined as an
:class:`~services.marketplace.models.UnmappedMetric` row with the record —
never dropped, and the known metrics of the same report still rate. A
report that states a sum without the parts the request's frozen card prices
(``tokens_out`` alone, to a card pricing content and reasoning apart) is
refused by name (:class:`UsageRefused`, 400): the split is stated, never
guessed. The report as SENT is kept on the record (``reported``,
``units``), what a replay is compared with.

Usage:
    taken = await ingest_usage(uid, report, enqueue_rating=rate_task, db=db)
"""

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.immortal import immortal
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.native import token_hex
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE, PRICING_CONTEXT
from hyperdjango.query import QuerySet
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.attribute_bits import encode_mask
from services.marketplace.contracts import contract_in_force
from services.marketplace.market import (
    MarketNotFound,
    OfferRefusal,
    Quote,
    QuoteLine,
    card_points,
    declared_usage,
    load_card,
    spread_shortfalls,
    unresolved_prices,
    usage_rows,
)
from services.marketplace.models import (
    PENDING_STATES,
    BidEnforcement,
    Contract,
    ErrorClass,
    FulfillmentMode,
    InferenceRequest,
    LatencyClass,
    Provider,
    RequestSnapshot,
    RequestState,
    UnmappedMetric,
    UsageMetric,
    UsageRecord,
    UsageSource,
)
from services.marketplace.notifications import announce_if_settled
from services.marketplace.observability import (
    ACCESS_REFUSALS,
    BATCH_ITEMS,
    REQUESTS_CANCELLED,
    REQUESTS_FAILED,
    REQUESTS_TIMED_OUT,
    TIMEOUT_FAILURES,
    UNMAPPED_CODES,
    BatchItemOutcome,
)
from services.marketplace.policy import (
    TOKENS_IN,
    Reporter,
    ResolvedReport,
    report_catalog,
    resolve_report,
)
from services.marketplace.rating import current_usage, release_hold
from services.marketplace.spot_ask import spot_spread_shortfalls

REQUEST_UID_PREFIX = "req_"

PERM_ACCEPT = "inference.accept"
"""The organization permission to buy: to send an inference request the
organization pays for — and to leave one resting in the order book
(:mod:`services.marketplace.book_bids`, a standing request). Carried by the
``buyer`` role; a key acts with its creator's authority."""

INGESTIBLE_SOURCES: frozenset[UsageSource] = frozenset(
    {UsageSource.ROUTER_ESTIMATE, UsageSource.STREAM_TRAILER}
)
"""What the router reports. A provider's own report has its own ingest, with
its supersede and deadline rules (:mod:`services.marketplace.reports`)."""

USAGE_CLOCK_SKEW = timedelta(minutes=5)
"""How far past this server's now a report's ``occurred_at`` may be — the
reporter's clock is not this one."""

_KEY_SUFFIX: frozendict[UsageSource, str] = frozendict(
    {
        UsageSource.ROUTER_ESTIMATE: "estimate",
        UsageSource.STREAM_TRAILER: "trailer",
    }
)

TIMEOUT = "timeout"
"""The ``error_code`` of a request failed because it was not reported by its
answer deadline."""

TIMEOUT_BATCH = 500
"""How many timed-out requests the timeout job reads at a time."""

TIMEOUT_BUDGET = timedelta(seconds=10)
"""How long one timeout run keeps reading. It runs on the finalize tick beside
the batch expiry, and both leave the finalize job its own budget in the
minute."""

_PENDING: tuple[RequestState, ...] = tuple(
    sorted(PENDING_STATES, key=lambda state: state.value)
)

_NO_QUANTITIES: Mapping[str, int] = immortal({})

MAX_TOKENS_OUT = "max_tokens_out"
"""The snapshot's ``declared`` key of the most output the request declared
(:func:`frozen_snapshot` writes it; the fallback reads it back)."""

_LEDGER_QUANTUM = Decimal(1).scaleb(-LEDGER_SCALE)
_LEDGER_MOST = PRICING_CONTEXT.subtract(
    Decimal(10).scaleb(LEDGER_DIGITS - LEDGER_SCALE - 1), _LEDGER_QUANTUM
)


def ledger_bid(bid: Decimal) -> Decimal:
    """A per-request bid as a snapshot freezes it, at ledger scale: rounded
    DOWN (a charge capped at the frozen bid is never above the bid stated),
    and no more than the largest amount a ledger line holds — a bid above
    every storable charge can never bind one, so that amount is the same
    bid."""
    floored = bid.quantize(
        _LEDGER_QUANTUM, rounding=ROUND_FLOOR, context=PRICING_CONTEXT
    )
    return min(floored, _LEDGER_MOST)


_THIS = sys.modules[__name__]
"""This module, as a writer of a request's state (a usage report completes
it; the timeout fails it)."""


# ── Refusals ─────────────────────────────────────────────────────────────────


class NoLiveOffer(LookupError):
    """No offer the caller may be routed to is on sale for what it asked."""


class OfferAccessDenied(PermissionError):
    """Offers are on sale for what the caller asked, and the access rules of
    every one of them refuse this customer. ``reasons`` are the reason codes,
    carried in the error body's ``errors.access``."""

    def __init__(self, message: str, reasons: list[str]) -> None:
        PermissionError.__init__(self, message)
        self.reasons = reasons


class UnratableSale(LookupError):
    """The offer a request would be routed to cannot be rated under the
    contract in force: a spread contract (no take) over a card whose provider
    prices do not say, for every sale, an amount at or below the customer's.
    Nothing is sold that the rater would have to refuse."""


class UsageRefused(ValueError):
    """A usage report that cannot be taken as stated."""


class UsageConflict(ValueError):
    """A replay of a usage report that says something different."""


class RequestClosed(ValueError):
    """Usage for a request that ended with none, billed nothing."""


class BatchItemExpired(RequestClosed):
    """Usage for a batch item whose window closed with none: the item expired
    (or expires at the job's next run), billed nothing."""


class RequestTimedOut(RequestClosed):
    """Usage for a request answered in the call that was not reported by its
    answer deadline: it failed as timed out (or fails at the timeout job's
    next run), billed nothing, and its place in flight was freed."""


class NotReserved(PermissionError):
    """A request in a mode that sells reserved capacity, from an organization
    that holds no reservation on any offer it could be routed to."""


def _access_errors(exc: BaseException) -> dict[str, list[str]]:
    return {"access": exc.reasons} if isinstance(exc, OfferAccessDenied) else {}


register_exception_status(NoLiveOffer, 409, safe_detail=True)
register_exception_status(
    OfferAccessDenied, 403, safe_detail=True, errors=_access_errors
)
register_exception_status(UnratableSale, 409, safe_detail=True)
register_exception_status(UsageRefused, 400, safe_detail=True)
register_exception_status(UsageConflict, 409, safe_detail=True)
register_exception_status(RequestClosed, 409, safe_detail=True)
register_exception_status(NotReserved, 403, safe_detail=True)


# ── Accept ───────────────────────────────────────────────────────────────────


def new_request_uid() -> str:
    """An opaque request id: 128 random bits, never a row number."""
    return REQUEST_UID_PREFIX + token_hex(16)


def access_denied(
    refused: Sequence[OfferRefusal], who: str, what: str
) -> OfferAccessDenied:
    """The 403 for offers every one of which access refused, its reason codes
    counted."""
    reasons = sorted({r.verdict.reason.value for r in refused})
    for reason in reasons:
        ACCESS_REFUSALS.inc_tuple((reason,))
    return OfferAccessDenied(
        f"every offer{who} on sale for {what} refuses this organization "
        f"({', '.join(reasons)})",
        reasons,
    )


@dataclass(frozen=True, slots=True)
class Buyer:
    """Who a sale is made to and which providers it will take: the paying
    organization, the providers the caller allows (empty = any), and the
    providers the quotes named, loaded once."""

    org_id: int
    allow_providers: frozenset[str]
    providers: Mapping[int, Provider]

    def wanted(self, provider_id: int) -> bool:
        """Whether the caller will be routed to ``provider_id``."""
        provider = self.providers.get(provider_id)
        return provider is not None and (
            not self.allow_providers or provider.slug in self.allow_providers
        )

    def eligible(self, quote: Quote) -> list[QuoteLine]:
        """The quote's lines from providers the caller allows, cheapest first."""
        return [line for line in quote.lines if self.wanted(line.provider_id)]

    @property
    def who(self) -> str:
        allowed = sorted(self.allow_providers)
        return f" from {', '.join(allowed)}" if allowed else ""


async def buyer_for(
    org_id: int, allow_providers: Sequence[str], quotes: Sequence[Quote], db: Database
) -> Buyer:
    """The :class:`Buyer` for ``quotes``: every provider they name, read once."""
    provider_ids = {line.provider_id for q in quotes for line in q.lines} | {
        r.provider_id for q in quotes for r in q.refused
    }
    providers: dict[int, Provider] = {}
    if provider_ids:
        rows = (
            await Provider.objects.using(db).filter(id__in=sorted(provider_ids)).all()
        )
        providers = {p.id: p for p in rows}
    return Buyer(org_id, frozenset(allow_providers), providers)


async def nothing_on_sale(
    buyer: Buyer, quote: Quote, what: str, db: Database
) -> OfferAccessDenied | NoLiveOffer:
    """Why ``quote`` sells the buyer nothing: a 403 naming the reason codes of
    the refused offers it may know of, else a 409 — an offer it may not know
    of is, for it, not on sale (the one disclosure rule)."""
    viewer = await Provider.objects.using(db).filter(org_id=buyer.org_id).first()
    viewer_id = None if viewer is None else viewer.id
    refused = [
        r
        for r in quote.refused
        if buyer.wanted(r.provider_id) and r.visible_to(viewer_id)
    ]
    if refused:
        return access_denied(refused, buyer.who, what)
    return NoLiveOffer(f"no offer{buyer.who} is on sale for {what} now")


async def contract_for_sale(
    line: QuoteLine, org_id: int, at: datetime, what: str, db: Database
) -> Contract:
    """The contract a sale on ``line`` is made under at ``at``, refused when
    it could not rate the card (:class:`UnratableSale`, 409) — raises
    :class:`~services.marketplace.contracts.NoContract` (409) when none holds.
    Called inside the accepting transaction."""
    contract = await contract_in_force(
        provider_id=line.provider_id,
        listing_id=line.listing_id,
        customer_org_id=org_id,
        at=at,
        db=db,
    )
    if contract.take_bps is None:
        shortfalls = spread_shortfalls(card_points(line.card))
        if line.ask is not None:
            shortfalls.extend(spot_spread_shortfalls(line.ask.prices))
        if shortfalls:
            raise UnratableSale(
                f"the offer on sale for {what} cannot be rated under the terms "
                f"in force (spread pricing): {shortfalls[0]}"
            )
    return contract


def quoted_input(
    line: QuoteLine,
    tokens_in: int,
    quantities: Mapping[str, int] = _NO_QUANTITIES,
) -> dict[str, str]:
    """The authorized input lines of a sale on ``line``: the one request, the
    declared input tokens and every declared input quantity the card sells,
    priced by the selection chosen for them, never output."""
    declared = declared_usage(tokens_in, None, quantities)
    cost = line.selection.customer.cost(
        line.selection.declared_rows(declared, usage_rows(declared))
    )
    quoted = {cost_line.dimension: str(cost_line.amount) for cost_line in cost.lines}
    quoted["total"] = str(cost.amount)
    return quoted


@dataclass(frozen=True, slots=True)
class SaleTerms:
    """Everything a snapshot freezes that is the same for every request of
    one sale (one accept, or every item of one batch job)."""

    org_id: int
    user_id: int | None
    key_id: int | None
    model_id: int
    mode_id: int
    tier_id: int
    provider_org_id: int
    contract: Contract
    priced_at: datetime
    attributes: Mapping[str, str]
    modifier_ids: tuple[int, ...] = ()
    client_app_id: int | None = None


def frozen_snapshot(
    request: InferenceRequest,
    terms: SaleTerms,
    line: QuoteLine,
    *,
    tokens_in: int,
    max_tokens_out: int,
    report_due_at: datetime,
    quantities: Mapping[str, int] = _NO_QUANTITIES,
    bid_request: Decimal | None = None,
    bid_cap: bool = False,
) -> RequestSnapshot:
    """The snapshot of one request sold on ``line`` under ``terms`` — the
    offer, listing, deployment, provider and the organization it was, card,
    contract, declared input (the token pair and any declared input
    quantities) and its quoted lines — the spot ask it was priced at, and
    the per-request bid it was routed under (``bid_request``, ``None``: none)
    with how it is enforced (``bid_cap``: the charge is capped at it)."""
    spot = None if line.ask is None else line.ask.prices
    return RequestSnapshot(
        request_id=request.id,
        org_id=terms.org_id,
        key_id=terms.key_id,
        user_id=terms.user_id,
        model_id=terms.model_id,
        mode_id=terms.mode_id,
        tier_id=terms.tier_id,
        listing_id=line.listing_id,
        offer_id=line.offer_id,
        # The index row the quote read carries the offer's deployment.
        deployment_id=line.deployment_id,
        provider_id=line.provider_id,
        provider_org_id=terms.provider_org_id,
        rate_card_id=line.card.card.id,
        contract_id=terms.contract.id,
        currency=line.card.card.currency,
        priced_at=terms.priced_at,
        report_due_at=report_due_at,
        declared={
            **dict(sorted(quantities.items())),
            TOKENS_IN: tokens_in,
            MAX_TOKENS_OUT: max_tokens_out,
        },
        quoted=quoted_input(line, tokens_in, quantities),
        attributes=dict(terms.attributes),
        quota_tokens=tokens_in + max_tokens_out,
        modifier_ids=list(terms.modifier_ids),
        client_app_id=terms.client_app_id,
        # What the deployment promised on the index row the sale was routed
        # from, and the attribute mask the matcher decided on — frozen.
        deployment_policy_id=line.deployment_policy_id,
        attr_mask=encode_mask(line.attr_mask),
        # The spot ask the line was priced at, its prices themselves (I8).
        spot_tick_id=None if spot is None else spot.tick_id,
        spot_seq=None if spot is None else spot.seq,
        spot_effective_at=None if spot is None else spot.effective_at,
        spot_prices={} if spot is None else spot.prices_json(),
        spot_provider_prices={} if spot is None else spot.provider_prices_json(),
        bid_request=None if bid_request is None else ledger_bid(bid_request),
        bid_enforcement=None
        if bid_request is None
        else BidEnforcement.CAP
        if bid_cap
        else BidEnforcement.ROUTE,
    )


def answer_deadline(mode: FulfillmentMode, at: datetime) -> datetime | None:
    """When a request accepted at ``at`` in ``mode`` must have been answered:
    ``at`` plus the mode's ``default_sla`` for a mode answered in the call,
    ``None`` for a batch mode (its items have a window instead) or a mode with
    no deadline."""
    if mode.latency_class is LatencyClass.ASYNC or mode.default_sla is None:
        return None
    return at + mode.default_sla


# ── Usage ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class UsageReport:
    """One usage report as the router sends it: quantities by metric code —
    each in the metric's reporting unit, or in the unit ``units`` names for
    it (``{"audio_out_duration": "ms"}``) — and output facts
    (``finish_reason`` …) by metric code."""

    source: UsageSource
    metrics: dict[str, int]
    facts: dict[str, str] = field(default_factory=dict)
    occurred_at: datetime | None = None
    units: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Ingested:
    """What an ingest did: the record (new or the one already taken), whether
    this call wrote it, the codes quarantined with it, the request's snapshot
    and every quantity the report stated or implied (canonical) — what the
    attempt's timing row copies (:mod:`services.marketplace.analytics`)."""

    record: UsageRecord
    request: InferenceRequest
    created: bool
    unmapped: tuple[str, ...] = ()
    snapshot: RequestSnapshot | None = None
    usage: dict[str, Decimal] = field(default_factory=dict)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "request_id": self.request.uid,
            "usage_record_id": self.record.id,
            "idempotency_key": self.record.idempotency_key,
            "source": self.record.source.value,
            "finality": self.record.finality.value,
            "facts": dict(self.record.facts),
            "unmapped": list(self.unmapped),
            "duplicate": not self.created,
        }


def usage_instant(occurred_at: datetime | None, snapshot: RequestSnapshot) -> datetime:
    """When a report says the usage happened — now when it says nothing —
    refused (:class:`UsageRefused`, 400) outside ``[accepted, now + skew]``.

    The instant is what the usage page buckets the request's final usage by,
    so a reporter free to choose it could move a customer's usage into a
    period years away, or one already billed. Usage happens after the request
    was accepted and before the report of it arrives (give or take
    :data:`USAGE_CLOCK_SKEW` between the reporter's clock and this one)."""
    now = utc_now()
    if occurred_at is None:
        return now
    if occurred_at < snapshot.priced_at or occurred_at > now + USAGE_CLOCK_SKEW:
        raise UsageRefused(
            f"occurred_at {occurred_at.isoformat()} is outside the request's "
            f"life: after {snapshot.priced_at.isoformat()} (accept) and not "
            f"after now by more than {int(USAGE_CLOCK_SKEW.total_seconds())} s"
        )
    return occurred_at


def usage_key(uid: str, source: UsageSource) -> str:
    """The natural key of the one report ``source`` makes for request ``uid``."""
    return f"{uid}:{_KEY_SUFFIX[source]}"


def _check_source(report: UsageReport) -> None:
    if report.source not in INGESTIBLE_SOURCES:
        raise UsageRefused(
            f"source {report.source.value!r} is not taken here "
            f"(only {', '.join(sorted(s.value for s in INGESTIBLE_SOURCES))})"
        )
    if not report.metrics and not report.facts:
        raise UsageRefused("a usage report names at least one metric")


async def ingest_usage(
    uid: str,
    report: UsageReport,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    db: Database,
) -> Ingested:
    """Take one usage report for request ``uid``; enqueue its rating.

    Idempotent by the report's natural key: the same report again writes
    nothing, enqueues nothing and answers with the record already taken; a
    report under a key already taken that says something DIFFERENT is refused
    as :class:`UsageConflict` (409) — a correction is a new fact from a later
    source, never a rewrite of this one. Codes the metric catalog does not
    know are quarantined with the record, never refused.
    """
    _check_source(report)
    catalog = await report_catalog({*report.metrics, *report.facts}, db)
    resolved = resolve_report(
        catalog.metrics,
        report.metrics,
        report.facts,
        Reporter.ROUTER,
        catalog.aliases,
        report.units,
    )
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    if request is None:
        raise MarketNotFound(f"request {uid} does not exist")
    snapshot = (
        await RequestSnapshot.objects.using(db).filter(request_id=request.id).first()
    )
    if snapshot is None:
        raise MarketNotFound(f"request {uid} was never accepted")
    unresolved = unresolved_prices(
        (await load_card(snapshot.rate_card_id, db)).priced, resolved.usage
    )
    if unresolved:
        raise UsageRefused("; ".join(unresolved))
    key = usage_key(uid, report.source)
    occurred = usage_instant(report.occurred_at, snapshot)
    unmapped = tuple(resolved.unmapped_codes)

    async with db.transaction():
        # The request's lock first — the one the batch expiry takes — so a
        # batch item is completed by this usage or expired, never both.
        request = await locked_request(request.id, db)
        refuse_closed(request, utc_now())
        await _refuse_estimate_after_cancel(request, report.source, key, db)
        taken = await insert_new_rows(
            UsageRecord,
            [
                UsageRecord(
                    idempotency_key=key,
                    request_id=request.id,
                    offer_id=snapshot.offer_id,
                    source=report.source,
                    occurred_at=occurred,
                    report_due_at=snapshot.report_due_at,
                    facts=dict(resolved.facts),
                    reported=dict(report.metrics),
                    units=dict(report.units),
                )
            ],
            conflict=("idempotency_key",),
            db=db,
        )
        if taken:
            record = taken[0]
            await write_usage_rows(record, resolved, db)
            if report.source is UsageSource.STREAM_TRAILER:
                await complete_request(request, db)
            await enqueue_rating(request.id)
            return Ingested(record, request, True, unmapped, snapshot, resolved.usage)

    existing = await taken_before(key, report.metrics, report.units, report.facts, db)
    return Ingested(existing, request, False, unmapped, snapshot, resolved.usage)


async def locked_request(request_id: int, db: Database) -> InferenceRequest:
    """The request row, locked until the caller's transaction ends — the lock
    every verb that decides a request's usage or state takes (ingest, a
    provider report, the rater, the finalize and expiry jobs, an issue
    decision), so none of them interleave on one request."""
    request = (
        await InferenceRequest.objects.using(db)
        .filter(id=request_id)
        .select_for_update()
        .first()
    )
    if request is None:
        raise MarketNotFound(f"request {request_id} does not exist")
    return request


def item_closed(request: InferenceRequest, now: datetime) -> bool:
    """Whether ``request`` is a batch item whose window closed with no usage:
    it expired, or it is still pending at or past its ``due_by`` (the expiry
    job's next run expires it). An item that completed inside its window is
    not closed."""
    return request.state is RequestState.EXPIRED or (
        request.due_by is not None
        and request.state in PENDING_STATES
        and now >= request.due_by
    )


def timed_out(request: InferenceRequest, now: datetime) -> bool:
    """Whether ``request`` — one answered in the call — ran past its answer
    deadline with no usage: it failed as timed out, or it is still pending at
    or past its ``timeout_at`` (the timeout job's next run fails it)."""
    return (request.state is RequestState.FAILED and request.error_code == TIMEOUT) or (
        request.timeout_at is not None
        and request.state in PENDING_STATES
        and now >= request.timeout_at
    )


def request_closed(request: InferenceRequest, now: datetime) -> bool:
    """Whether ``request`` ended with no usage and billed nothing: a batch
    item past its window, or a request past its answer deadline."""
    return item_closed(request, now) or timed_out(request, now)


def refuse_closed(request: InferenceRequest, now: datetime) -> None:
    """Refuse the router's usage for a request that ended with none
    (:func:`request_closed`): a batch item whose window closed
    (:class:`BatchItemExpired`, 409) or a request past its answer deadline
    (:class:`RequestTimedOut`, 409). Read under the request's lock, so its
    fate is decided once. A request that completed in time still takes a
    replay of its report."""
    if item_closed(request, now):
        due = "" if request.due_by is None else f" at {request.due_by.isoformat()}"
        raise BatchItemExpired(
            f"request {request.uid} is a batch item whose window closed{due}: "
            "it expired with no usage and is billed nothing"
        )
    if timed_out(request, now):
        due = (
            ""
            if request.timeout_at is None
            else f" at {request.timeout_at.isoformat()}"
        )
        raise RequestTimedOut(
            f"request {request.uid} was not reported by its answer deadline{due}: "
            "it failed as timed out and is billed nothing"
        )


async def complete_request(request: InferenceRequest, db: Database) -> None:
    """Mark a pending ``request`` succeeded — its usage arrived — under the
    lock the caller holds; a request already past pending is left as it is.
    A batch item completing is counted."""
    if request.state not in PENDING_STATES:
        return
    finished = utc_now()
    await (
        authority_objects(InferenceRequest, _THIS)
        .using(db)
        .filter(id=request.id)
        .update(state=RequestState.SUCCEEDED, finished_at=finished)
    )
    request.record_authority_write(state=RequestState.SUCCEEDED, finished_at=finished)
    if request.due_by is not None:
        BATCH_ITEMS.inc_tuple((BatchItemOutcome.COMPLETED.value,))
        # The job's last pending item settling here announces the job, in
        # this transaction (services.marketplace.notifications).
        await announce_if_settled(request, db=db)


# ── The router's cancel ──────────────────────────────────────────────────────


class CancelOutcome(Enum):
    """What one router-reported cancel did: moved the request to
    ``cancelled``, or found it cancelled already (a replay)."""

    CANCELLED = "cancelled"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class Cancelled:
    """A request the router reported cancelled, its snapshot (what an
    attempt's timing row copies) and what the verb did."""

    request: InferenceRequest
    snapshot: RequestSnapshot
    outcome: CancelOutcome

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.request.uid,
            "state": self.request.state.value,
            "finished_at": None
            if self.request.finished_at is None
            else self.request.finished_at.isoformat(),
            "duplicate": self.outcome is CancelOutcome.DUPLICATE,
        }


async def cancel_request(uid: str, *, db: Database) -> Cancelled:
    """The router's report that request ``uid`` was cancelled — the client
    went away, or the router gave the call up — under the request's lock.

    A pending request becomes ``cancelled``, finished now: it no longer holds
    a place in flight in any quota, and what an estimate held is released.
    Nothing is charged for the cancel itself: a request is billed only what
    its usage measured — a trailer the router sends for the part that ran is
    still taken and rated (the state stays ``cancelled``), an estimate is
    not (:func:`ingest_usage`), and with no usage it is billed nothing. A
    request cancelled already answers as it stands (a replay). Refused 409
    for one that ended otherwise (succeeded, failed, expired, or past its
    answer deadline) and for a batch item (the router answers calls; a batch
    is the customer's job); 404 for one that does not exist."""
    found = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    snapshot = (
        None
        if found is None
        else await RequestSnapshot.objects.using(db).filter(request_id=found.id).first()
    )
    if found is None or snapshot is None:
        raise MarketNotFound(f"request {uid} does not exist")
    async with db.transaction():
        request = await locked_request(found.id, db)
        if request.state is RequestState.CANCELLED:
            return Cancelled(request, snapshot, CancelOutcome.DUPLICATE)
        if request.due_by is not None:
            raise RequestClosed(
                f"request {uid} is a batch item: the router cancels a call it "
                "answers, not an item of a customer's job"
            )
        now = utc_now()
        refuse_closed(request, now)
        if request.state not in PENDING_STATES:
            raise RequestClosed(
                f"request {uid} already {request.state.value}: only a request "
                "in flight is cancelled"
            )
        REQUESTS_CANCELLED.inc()
        await (
            authority_objects(InferenceRequest, _THIS)
            .using(db)
            .filter(id=request.id)
            .update(state=RequestState.CANCELLED, finished_at=now)
        )
        request.record_authority_write(state=RequestState.CANCELLED, finished_at=now)
        await release_hold(request.id, reason="cancelled", db=db)
    return Cancelled(request, snapshot, CancelOutcome.CANCELLED)


FALLBACK = "fallback"
"""The ``error_code`` of a request its fallback closed."""


async def fail_for_fallback(
    request: InferenceRequest, now: datetime, db: Database
) -> None:
    """Close ``request`` — pending, locked by the caller — as ``failed``
    with ``error_code = "fallback"``: its attempt failed and the router is
    falling back to a NEW request
    (:func:`services.marketplace.fallback.fall_back`). Finished now; nothing
    is charged for the failure — what an estimate held is released — and,
    no longer pending, it no longer holds a place in flight in any quota:
    the new request's admission, in the same transaction, does not count
    it. As for a cancel, it is billed only what its usage measured: a
    trailer for a part that ran is still taken and rated, a new estimate is
    not (:func:`_refuse_estimate_after_cancel`)."""
    await (
        authority_objects(InferenceRequest, _THIS)
        .using(db)
        .filter(id=request.id)
        .update(state=RequestState.FAILED, finished_at=now, error_code=FALLBACK)
    )
    request.record_authority_write(
        state=RequestState.FAILED, finished_at=now, error_code=FALLBACK
    )
    await release_hold(request.id, reason="fell back", db=db)


@dataclass(frozen=True, slots=True)
class Failed:
    """A request the router reported failed in flight, its snapshot (what an
    attempt's timing row copies) and whether this call failed it or found it
    failed so already (a replay)."""

    request: InferenceRequest
    snapshot: RequestSnapshot
    duplicate: bool

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.request.uid,
            "state": self.request.state.value,
            "error_code": self.request.error_code,
            "duplicate": self.duplicate,
        }


_NOT_A_FAILURE = frozenset({ErrorClass.NONE, ErrorClass.CLIENT_CANCEL})


async def fail_request(uid: str, error: ErrorClass, *, db: Database) -> Failed:
    """The router's report that request ``uid`` failed in flight and will not
    be fallen back from — its stream broke after the first byte (a new
    generation would be a new request, never a retry of this one), or every
    candidate after it was refused — under the request's lock.

    A pending request becomes ``failed`` with ``error_code`` the attempt's
    error class, finished now: its place in flight in every quota freed and
    an estimate's hold released. As for a cancel, it is billed only what its
    usage measured: a trailer for the part that ran is still taken and
    rated, a new estimate is not. The same failure again answers as it
    stands (a replay). Refused for a success or a cancel (those are the
    trailer's and :func:`cancel_request`'s — ``ValueError``), 409 for a
    request that ended otherwise or a batch item, 404 for one that does not
    exist."""
    if error in _NOT_A_FAILURE:
        raise ValueError(
            f"error class {error.value} is not a failure: a success is reported "
            "with its trailer, a cancel with cancel_request"
        )
    code = error.value
    found = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    snapshot = (
        None
        if found is None
        else await RequestSnapshot.objects.using(db).filter(request_id=found.id).first()
    )
    if found is None or snapshot is None:
        raise MarketNotFound(f"request {uid} does not exist")
    async with db.transaction():
        request = await locked_request(found.id, db)
        if request.state is RequestState.FAILED and request.error_code == code:
            return Failed(request, snapshot, True)
        if request.due_by is not None:
            raise RequestClosed(
                f"request {uid} is a batch item: the router fails a call it "
                "answers, not an item of a customer's job"
            )
        now = utc_now()
        refuse_closed(request, now)
        if request.state not in PENDING_STATES:
            raise RequestClosed(
                f"request {uid} already {request.state.value}: only a request "
                "in flight is failed"
            )
        REQUESTS_FAILED.inc_tuple((code,))
        await (
            authority_objects(InferenceRequest, _THIS)
            .using(db)
            .filter(id=request.id)
            .update(state=RequestState.FAILED, finished_at=now, error_code=code)
        )
        request.record_authority_write(
            state=RequestState.FAILED, finished_at=now, error_code=code
        )
        await release_hold(request.id, reason=f"failed: {code}", db=db)
    return Failed(request, snapshot, False)


async def _refuse_estimate_after_cancel(
    request: InferenceRequest, source: UsageSource, key: str, db: Database
) -> None:
    """Refuse a NEW estimate for a cancelled request, or one the router
    failed in flight or its fallback closed (409): an estimate is sent before
    the call and only reserves, and a call no longer in flight reserves
    nothing — while a replay of an estimate taken before still answers as
    the record it is. The trailer of the part that ran is taken. (A request
    failed as timed out never gets here: :func:`refuse_closed` refuses
    every report for it first.)"""
    failed = request.state is RequestState.FAILED
    if (
        request.state is not RequestState.CANCELLED and not failed
    ) or source is not UsageSource.ROUTER_ESTIMATE:
        return
    taken = await UsageRecord.objects.using(db).filter(idempotency_key=key).first()
    if taken is None:
        if not failed:
            why = "was cancelled"
        elif request.error_code == FALLBACK:
            why = "fell back to another request"
        else:
            why = f"failed in flight ({request.error_code})"
        raise RequestClosed(
            f"request {request.uid} {why}: an estimate reserves for a call in "
            "flight, and this one is not"
        )


# ── Requests that never report ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TimeoutRun:
    """One run of the timeout job: the instant it judged at, the requests it
    failed and the ones it found billable and completed (by row id), the ones
    it could not settle, and whether it stopped with more due."""

    at: datetime
    failed: tuple[int, ...]
    completed: tuple[int, ...]
    unsettled: tuple[int, ...]
    more: bool


def _timed_out(when: datetime, db: Database) -> QuerySet:
    """Requests answered in the call still pending at or past their deadline."""
    return InferenceRequest.objects.using(db).filter(
        state__in=list(_PENDING), timeout_at__lte=when
    )


async def fail_timed_out(
    *,
    db: Database,
    at: datetime | None = None,
    batch: int = TIMEOUT_BATCH,
    budget: timedelta = TIMEOUT_BUDGET,
) -> TimeoutRun:
    """Fail every request answered in the call still pending at or before
    ``at`` (now) past its answer deadline — the router never reported it.

    Keyset-paged by ``(timeout_at, id)`` a batch at a time until a batch
    comes back short or ``budget`` is spent. Each request is decided in its
    own transaction under its lock (the lock usage ingest takes): still
    pending with no billable usage → ``failed`` with ``error_code =
    "timeout"``, finished now, its open hold released, nothing billed — and,
    no longer pending, it no longer holds a place in flight in any quota;
    billable usage already there (a provider's report) → completed. The
    router's usage after the deadline is refused (:class:`RequestTimedOut`);
    a provider's report of it opens an issue for the operator. One request's
    failure is its own: logged, and the run goes on."""
    when = at if at is not None else utc_now()
    started = monotonic()
    failed: list[int] = []
    completed: list[int] = []
    unsettled: list[int] = []
    after: InferenceRequest | None = None
    more = False
    while True:
        qs = _timed_out(when, db)
        if after is not None and after.timeout_at is not None:
            qs = qs.filter(
                Q(timeout_at__gt=after.timeout_at)
                | Q(timeout_at=after.timeout_at, id__gt=after.id)
            )
        due = await qs.order_by("timeout_at", "id").limit(batch).all()
        for request in due:
            try:
                outcome = await _fail_one(request.id, when, db)
            # blind-except: one request's failure is its own (docstring)
            except Exception as exc:
                unsettled.append(request.id)
                TIMEOUT_FAILURES.inc()
                logger.warning(
                    "marketplace: the timeout job could not settle request {id}: "
                    "{error!r}; it stays pending and is tried on the next run",
                    id=request.id,
                    error=exc,
                )
                continue
            if outcome is RequestState.FAILED:
                failed.append(request.id)
            elif outcome is RequestState.SUCCEEDED:
                completed.append(request.id)
        if len(due) < batch:
            break
        after = due[-1]
        if monotonic() - started >= budget.total_seconds():
            more = True
            break
    if failed:
        logger.info(
            "marketplace: {count} request(s) failed as timed out, billed nothing",
            count=len(failed),
        )
    return TimeoutRun(when, tuple(failed), tuple(completed), tuple(unsettled), more)


async def _fail_one(
    request_id: int, when: datetime, db: Database
) -> RequestState | None:
    """Decide one timed-out request in its own transaction; what it became
    here (``None`` when another verb decided it first)."""
    async with db.transaction():
        request = await locked_request(request_id, db)
        if (
            request.state not in PENDING_STATES
            or request.timeout_at is None
            or request.timeout_at > when
        ):
            return None
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request_id).all()
        )
        if current_usage(records) is not None:
            await complete_request(request, db)
            return RequestState.SUCCEEDED
        REQUESTS_TIMED_OUT.inc()
        await (
            authority_objects(InferenceRequest, _THIS)
            .using(db)
            .filter(id=request.id)
            .update(state=RequestState.FAILED, finished_at=when, error_code=TIMEOUT)
        )
        request.record_authority_write(
            state=RequestState.FAILED, finished_at=when, error_code=TIMEOUT
        )
        await release_hold(request.id, reason="timed out", db=db)
        return RequestState.FAILED


async def write_usage_rows(
    record: UsageRecord, resolved: ResolvedReport, db: Database
) -> None:
    """A new record's metric rows and its quarantined codes — written once,
    in the record's own transaction."""
    if resolved.quantities:
        await UsageMetric.objects.using(db).bulk_create(
            [
                UsageMetric(
                    usage_record_id=record.id,
                    metric_code=code,
                    quantity=value,
                    reported_as=resolved.reported_as.get(code, ""),
                )
                for code, value in sorted(resolved.quantities.items())
            ]
        )
    quarantined = [
        UnmappedMetric(
            usage_record_id=record.id,
            request_id=record.request_id,
            metric_code=code,
            quantity=value,
            unit=resolved.unmapped_units.get(code, ""),
            reason=resolved.reasons[code],
        )
        for code, value in sorted(resolved.unmapped_quantities.items())
    ] + [
        UnmappedMetric(
            usage_record_id=record.id,
            request_id=record.request_id,
            metric_code=code,
            value=value,
            reason=resolved.reasons[code],
        )
        for code, value in sorted(resolved.unmapped_facts.items())
    ]
    if quarantined:
        for row in quarantined:
            UNMAPPED_CODES.inc_tuple((row.reason.value,))
        await UnmappedMetric.objects.using(db).bulk_create(quarantined)


async def taken_before(
    key: str,
    quantities: Mapping[str, int],
    units: Mapping[str, str],
    facts: Mapping[str, str],
    db: Database,
) -> UsageRecord:
    """The record already taken under ``key``, when the replay says the same
    thing; :class:`UsageConflict` (409) when it says something different — a
    correction is a later report, never a rewrite of this one.

    "The same thing" is the report as it was SENT — every quantity (in the
    unit it named), and every fact, recorded and quarantined alike — never
    how the metric catalog classifies it now: a code quarantined at first
    ingest and added to the catalog since is still the same report when it
    is replayed."""
    existing = await UsageRecord.objects.using(db).filter(idempotency_key=key).first()
    if existing is None:
        raise UsageConflict(f"usage {key} could not be written or read back")
    held = (
        await UnmappedMetric.objects.using(db).filter(usage_record_id=existing.id).all()
    )
    sent_facts = dict(existing.facts) | {
        u.metric_code: u.value for u in held if u.quantity is None
    }
    same = (
        dict(existing.reported) == dict(quantities)
        and dict(existing.units) == dict(units)
        and sent_facts == dict(facts)
    )
    if not same:
        raise UsageConflict(
            f"usage {key} was already taken with different metrics; a correction "
            "is a later report, never a rewrite of this one"
        )
    return existing
