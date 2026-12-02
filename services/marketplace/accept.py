"""Accept: route a request through the customer's policy and freeze it on a snapshot.

:func:`accept_request` is the router's one verb. It reads the market once
(:func:`~services.marketplace.market.market_view`), resolves the routing
policy the request is under once (the organization's, its client app's, its
key's and the request's own ``provider`` object —
:func:`~services.marketplace.routing.routing_policy_for`), and runs the
candidate pipeline (:mod:`services.marketplace.candidates`): the policy's
integer stages on the index rows, the quote over what they leave (the
provider's predicates and access rules, the buyer's currency, the net price
— :mod:`services.marketplace.ranking`), the policy's price caps, the
reservations a reserved mode sells, and the sort over the perf board. Then,
in ONE transaction: the contract and the quota admission of the first
candidate — and when an offer- or listing-scoped bucket is full, of the next
(:data:`ROUTE_QUOTA_RETRIES` more at most, none when the policy says
``allow_fallbacks: false``), each attempt in a savepoint; a full bucket of the
customer's own (organization, key, pool) is the same for every candidate and
refuses at once — and the request, its snapshot and its dispatched attempt.
A spot candidate is priced, in its admission's savepoint, at the ask the
tables hold in force now (:class:`SpotRecheck`) — the
quote read a per-thread board that may be a second stale across processes;
a moved ask re-prices the line and re-judges it against the bids, and one
out of reach moves on to the next candidate (409 :class:`SpotAskMoved` when
it was the last).

Every stage before admission is :func:`route_order` — pure of writes, so
explain (:mod:`services.marketplace.route_explain`) runs exactly what accept
runs, from the same seed, and the fallback verb
(:mod:`services.marketplace.fallback`) admits through the same
:func:`admit_first` and :func:`open_request`.

Every accept, routed or refused, leaves a
:class:`~services.marketplace.models.RouteDecision` (appended to a
background writer, :mod:`services.marketplace.route_decisions` — never in the
accept's transaction): the ranked candidates, the exclusions by reason, the
sort and its seed, the request's own policy, the outcome. That row is
telemetry and may be late or dropped; what the fallback verb routes on — the
ranked candidates, the request's own policy and its declared parameters — is
frozen on the snapshot, in the accept's transaction (:func:`open_request`).

Refusals, each the unified error body:

* 409 :class:`NoOfferMatchesPolicy` — offers are on sale that this customer
  could know of, and its policy excluded every one (``errors.
  no_offer_matches_policy`` names the policy fields responsible,
  ``errors.excluded`` the reason codes). An offer it may not know of is, for
  it, not on sale: when only such offers were excluded the answer is the
  409 of nothing on sale.
* 409 :class:`PolicyExcludesReservations` — a reserved mode, a reservation
  held, and the policy excludes every held offer (``errors.
  policy_excludes_reservations`` names the fields): capacity the customer
  bought, it must learn why it cannot use it.
* the traffic module's: 403 access denied, 409 nothing on sale, 403 not
  reserved, 409 no contract / unratable, 429 quota.

Both policy refusals carry explain's summary in their ``errors`` map
(:func:`~services.marketplace.candidates.refusal_summary`):
``excluded_offers`` — every exclusion the customer may know of, as
``offer:stage:reason``. An offer the customer may not know of is neither
named nor counted.

This module is not on the money path (the rater reads the snapshot; the
gate ``tests/test_money_path_does_not_import_analytics.py`` keeps it off).

Usage:
    accepted = await accept_request(order, org_id=org_id, user_id=uid, key_id=kid, db=db)
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.pricing import quantity
from hyperdjango.types import JSONValue
from services.marketplace.attribute_bits import attribute_registry, union_mask
from services.marketplace.candidates import (
    Exclusion,
    Ranked,
    Stage,
    disclose,
    excluded_by_stage,
    excluded_counts,
    price_screen,
    quote_exclusions,
    rank,
    refusal_summary,
    responsible_fields,
    screen,
    seed_of,
    unfilled_worst,
)
from services.marketplace.client_app_attribution import (
    app_table,
    count_attribution,
    resolve_client_app,
)
from services.marketplace.contracts import NoContract
from services.marketplace.federation.peer_credit import blocked_providers
from services.marketplace.market import (
    DEFAULT_CURRENCY,
    NO_LOCKS,
    LoadedCard,
    MarketView,
    Quote,
    QuoteLine,
    billing_currency,
    catalog_model,
    declared_usage,
    fulfillment_mode,
    market_view,
    quote_in_view,
    service_tier,
    usage_rows,
    viewer_provider_id,
)
from services.marketplace.models import (
    ROUTE_EXCLUDED_KEEP,
    Attempt,
    AttemptOutcome,
    BidEnforcement,
    CatalogModel,
    Contract,
    FulfillmentMode,
    InferenceRequest,
    OfferIndex,
    Provider,
    ProviderKind,
    RequestSnapshot,
    RequestState,
    RouteOutcome,
    ServiceTier,
)
from services.marketplace.observability import ACCEPTS, AcceptResult
from services.marketplace.perf_board import perf_front
from services.marketplace.policy import (
    RequestFacts,
    check_declared,
    check_declared_quantities,
)
from services.marketplace.price_locks import (
    PriceLock,
    PriceLockInvalid,
    honoured,
    lock_id,
    locked_ask,
    offer_refused,
)
from services.marketplace.promotions import promotions_for_sale
from services.marketplace.quotas import (
    Holding,
    QuotaExhausted,
    Sale,
    admit,
    pool_of,
    reservations_in_force,
)
from services.marketplace.ranking import DiscountBook, discount_book, line_net, ranked
from services.marketplace.route_decisions import DecisionFact, record_decision
from services.marketplace.routing import (
    CompiledRoutingPolicy,
    ExclusionReason,
    MaxPrice,
    ProviderPolicyBody,
    ResolvedRouting,
    RoutingPolicyRefused,
    routing_policy_for,
)
from services.marketplace.spot_ask import (
    FreshStates,
    SpotAsk,
    fresh_states,
    same_ask,
    spot_json,
)
from services.marketplace.traffic import (
    MAX_TOKENS_OUT,
    Buyer,
    NotReserved,
    OfferAccessDenied,
    SaleTerms,
    UnratableSale,
    answer_deadline,
    buyer_for,
    contract_for_sale,
    frozen_snapshot,
    new_request_uid,
    nothing_on_sale,
)

ROUTE_QUOTA_RETRIES = 3
"""How many more candidates an accept tries when an offer- or listing-scoped
quota bucket refuses the one before."""


# ── Refusals ─────────────────────────────────────────────────────────────────


class NoOfferMatchesPolicy(RoutingPolicyRefused):
    """Offers the customer could know of are on sale, and its routing policy
    excluded every one (409; ``errors.no_offer_matches_policy`` the fields
    responsible, ``errors.excluded`` the reason codes)."""


class PolicyExcludesReservations(RoutingPolicyRefused):
    """A reserved mode in which the customer holds reservations, and its
    routing policy excludes every held offer (409; ``errors.
    policy_excludes_reservations`` the fields responsible)."""


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, RoutingPolicyRefused) else {}


register_exception_status(NoOfferMatchesPolicy, 409, safe_detail=True, errors=_errors)
register_exception_status(
    PolicyExcludesReservations, 409, safe_detail=True, errors=_errors
)


class OfferRefInvalid(ValueError):
    """The one offer a caller pinned (``pinned_offer``, a peer router's
    ``IRX-Offer-Ref``) is not routable to it now (409; ``errors.
    offer_ref_invalid``)."""


class PeerCreditReached(ValueError):
    """Every offer that could serve the request is a peer router's whose
    outbound credit line here is reached (409; ``errors.peer_credit``)."""


def _peer_credit_errors(exc: BaseException) -> dict[str, list[str]]:
    return {"peer_credit": ["reached"]}


register_exception_status(
    PeerCreditReached, 409, safe_detail=True, errors=_peer_credit_errors
)


def _offer_ref_errors(exc: BaseException) -> dict[str, list[str]]:
    return {"offer_ref_invalid": ["offer"]}


register_exception_status(
    OfferRefInvalid, 409, safe_detail=True, errors=_offer_ref_errors
)


# ── What a caller asks for ───────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RequestOrder:
    """What a caller asks for: a catalog model in a mode and tier, the input it
    declares (token count and input facts), the providers it will accept
    (empty = any), the currency it is billed in (only offers priced in it
    are candidates), its own routing policy (``provider``, the language of
    :mod:`services.marketplace.routing`, folded onto the organization's —
    narrowing only) and the parameters its body uses (what
    ``require_parameters`` checks)."""

    model: str
    mode: str
    tier: str
    tokens_in: int
    max_tokens_out: int
    allow_providers: tuple[str, ...] = ()
    attributes: dict[str, str] = field(default_factory=dict)
    currency: str = DEFAULT_CURRENCY
    # Declared input quantities beyond the token pair (``image_input`` …):
    # priced by the quote when the card sells them, frozen as declared.
    quantities: dict[str, int] = field(default_factory=dict)
    # What the call said about the application that sent it — the
    # ``X-Client-App`` header and the Referer, as sent (hostile; resolved by
    # services.marketplace.client_app_attribution, never stored).
    client_app: str = ""
    referer: str = ""
    provider: ProviderPolicyBody | None = None
    used_parameters: tuple[str, ...] = ()
    # Whether the caller stated ``max_tokens_out`` (else it is 0 and a
    # per-request bid derives, per candidate, the most output tokens it pays
    # for — services.marketplace.candidates.budget_tokens).
    max_tokens_stated: bool = True
    # The acting principal's organization roles: the spend ceilings of those
    # roles bind its bid (services.marketplace.routing, LayerScope.CEILING).
    roles: frozenset[str] = frozenset()
    # A price lock a quote returned (services.marketplace.price_locks), as
    # sent: the accept prices its offer at the locked tick. Empty: none.
    price_lock: str = ""
    # The one offer the caller will be routed to (a peer router's
    # ``IRX-Offer-Ref``, services.marketplace.federation.forwarding): only
    # its line is routed, refused ``offer_ref_invalid`` when the pipeline
    # left it none. None: any.
    pinned_offer: int | None = None
    # Serve here only (a peer's request with no hop left): offers of peer
    # providers are not routed. False: any.
    local_only: bool = False


MAX_BUDGET_TOKENS = 10_000_000
"""The most output tokens a budget-derived ``max_tokens`` may reach where
the deployment declares no context limit — the bound on a declared
``max_tokens_out``."""


@dataclass(frozen=True, slots=True)
class RequestBids:
    """Stage 7's view of one request (a
    :class:`~services.marketplace.candidates.BidBook`): what the customer
    would pay on a line for its declared input and ``tokens_out`` output
    tokens — the line's frozen selection (the spot or locked ask included)
    priced by the quote's own arithmetic and netted by the discounts the
    sale would carry (the rater's) — how far a derived budget may reach
    (the deployment's context limit less the input), and whether the terms
    a line would be sold under honour a capped bid."""

    book: DiscountBook
    facts: RequestFacts | None
    tokens_in: int
    quantities: Mapping[str, int]
    context_limits: Mapping[int, int | None]
    tokens_stated: bool

    def worst_case(self, line: QuoteLine, tokens_out: int) -> Decimal:
        declared = declared_usage(self.tokens_in, tokens_out, self.quantities)
        selection = line.selection
        cost = selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        )
        return line_net(replace(line, cost=cost), self.book.terms(line, self.facts))

    def most_tokens(self, line: QuoteLine) -> int:
        limit = self.context_limits.get(line.offer_id)
        if limit is None:
            return MAX_BUDGET_TOKENS
        return max(0, min(MAX_BUDGET_TOKENS, limit - self.tokens_in))

    def honours_cap(self, line: QuoteLine) -> bool:
        contract = self.book.contracts.get((line.provider_id, line.listing_id))
        return contract is not None and contract.honours_bid_cap


def sale_tokens_out(order: RequestOrder, line: QuoteLine) -> int:
    """The most output tokens a sale on ``line`` reserves: the declared
    ``max_tokens_out``, or the budget the per-request bid derived on the line
    when the request stated none."""
    if line.budget_tokens_out is not None:
        return line.budget_tokens_out
    return order.max_tokens_out


def frozen_policy(
    order: RequestOrder, compiled: CompiledRoutingPolicy
) -> dict[str, JSONValue]:
    """The request's own policy as its snapshot freezes it (what a fallback
    routes on): its ``provider`` object with its bid lowered to the one in
    force — every cap of every source (the spend ceilings of the member's
    roles included, which a fallback, sent by the router, could not
    resolve) — so the next candidate is held to the same bid. Only ever
    narrower than what the request stated."""
    held = MaxPrice(
        compiled.max_unit,
        compiled.max_request,
        BidEnforcement.CAP if compiled.bid_cap else None,
    )
    body = order.provider
    if not held.per_unit and held.request is None and held.enforcement is None:
        return {} if body is None else body.to_json()
    if body is None:
        return ProviderPolicyBody(max_price=held).to_json()
    stated = body.max_price
    return replace(
        body, max_price=held if stated is None else stated.lowered(held)
    ).to_json()


@dataclass(frozen=True, slots=True)
class Accepted:
    """A request that was accepted: its row, its frozen snapshot, the card
    and quote line it was priced from, the slug of the client application
    it was attributed to (``None``: unattributed) and the route it was
    admitted from (what ``X-Route-Explain`` reports)."""

    request: InferenceRequest
    snapshot: RequestSnapshot
    provider: Provider
    card: LoadedCard
    line: QuoteLine
    client_app: str | None
    routed: Routed

    def to_json(self) -> dict[str, JSONValue]:
        """The acceptance as the caller sees it."""
        snap = self.snapshot
        return {
            "id": self.request.uid,
            "state": self.request.state.value,
            "provider": self.provider.slug,
            "offer_id": snap.offer_id,
            "listing_id": snap.listing_id,
            "deployment_id": snap.deployment_id,
            "deployment_policy_id": snap.deployment_policy_id,
            "predicate": self.line.predicate.code,
            "rate_card": self.card.to_json(),
            "contract_id": snap.contract_id,
            "promotions": list(snap.modifier_ids),
            "currency": snap.currency,
            "priced_at": snap.priced_at.isoformat(),
            "declared": dict(snap.declared),
            "attributes": dict(snap.attributes),
            "quoted": dict(snap.quoted),
            "spot": spot_json(snap),
            "price_lock_id": snap.price_lock_id or None,
            # The most output tokens the sale reserves: the declared ones, or
            # — with no max_tokens_out and a per-request bid — the most the
            # bid pays for on this offer (the router sends it upstream as
            # ``max_tokens``).
            "max_tokens_out": snap.declared.get(MAX_TOKENS_OUT, 0),
            "max_tokens_derived": self.line.budget_tokens_out is not None,
            "bid": bid_json(snap),
            "client_app": self.client_app,
        }


def bid_json(snap: RequestSnapshot) -> dict[str, JSONValue] | None:
    """The per-request bid a snapshot froze, as the request's views show it
    (``None``: none)."""
    if snap.bid_request is None or snap.bid_enforcement is None:
        return None
    return {
        "request": str(quantity(snap.bid_request)),
        "enforcement": snap.bid_enforcement.value,
    }


# ── Stages 0–7 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Screened:
    """What stages 0–7 made of one ask: the view read, the policy resolved,
    the quote over the rows the policy left, the buyer, the lines left in
    net-price order, every exclusion, and the exclusions the customer's
    policy decided (stages 1–3 and 7 — not the ``allow_providers`` list, the
    provider's rules or the currency)."""

    view: MarketView
    resolved: ResolvedRouting
    quote: Quote
    buyer: Buyer
    lines: tuple[QuoteLine, ...]
    excluded: tuple[Exclusion, ...]
    by_policy: tuple[Exclusion, ...]
    priced_out: int
    bids: RequestBids
    """What stage 7 judged the lines by — what admission re-judges a line
    whose spot ask moved by (:class:`SpotRecheck`)."""


async def screen_offers(
    order: RequestOrder,
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    *,
    org_id: int,
    app_id: int | None,
    key_id: int | None,
    db: Database,
    locked: Mapping[int, SpotAsk] = NO_LOCKS,
) -> Screened:
    """Stages 0–7 of the pipeline for ``order`` at ``at``: one view, one
    policy resolution, the policy's index-row stages, one quote over what
    they leave (ranked by net), ``allow_providers``, and the bids.
    ``locked`` — the asks a price lock holds, by offer (priced whatever tick
    is in force)."""
    return (
        await screen_orders(
            (order,),
            model,
            mode,
            tier,
            at,
            org_id=org_id,
            app_id=app_id,
            key_id=key_id,
            db=db,
            locked=locked,
        )
    )[0]


async def screen_orders(
    orders: Sequence[RequestOrder],
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    *,
    org_id: int,
    app_id: int | None,
    key_id: int | None,
    db: Database,
    locked: Mapping[int, SpotAsk] = NO_LOCKS,
    fresh_spot: bool = False,
) -> list[Screened]:
    """Stages 0–7 for every order of ONE ask — orders differing only in the
    input each declares (a batch's items): one view, the policy each routes
    under (its own ``provider`` object and parameters), each one's index-row
    stages over its own context need, one read of the discount terms and one
    of the providers for all their quotes, then ``allow_providers`` and the
    price caps per order. The one pipeline accept, quote, explain, fallback,
    batch submission and the order book's cross judgement
    (:mod:`services.marketplace.book_judge` — one organization's resting
    bids, batched) all run (:func:`screen_offers` is one order).
    ``fresh_spot`` reads the spot asks from the tables now instead of this
    thread's board (:func:`~services.marketplace.market.market_view`) — the
    book's judgement, which must not be a recheck behind the asks it just
    recomputed."""
    first = orders[0]
    if any(
        (o.currency, o.allow_providers) != (first.currency, first.allow_providers)
        for o in orders
    ):
        raise ValueError(
            "screen_orders: the orders of one ask share their currency and "
            "allow_providers"
        )
    view = await market_view(
        model,
        mode,
        tier,
        at,
        customer_org_id=org_id,
        currency=billing_currency(first.currency),
        db=db,
        fresh_spot=fresh_spot,
    )
    if locked:
        view = replace(view, locked=locked)
    covering = union_mask(view.masks.values())
    stages: list[tuple[ResolvedRouting, list[OfferIndex], list[Exclusion], Quote]] = []
    for order in orders:
        resolved = await routing_policy_for(
            org_id,
            app_id,
            key_id,
            order.provider,
            order.used_parameters,
            db,
            currency=view.currency,
            covering=covering,
            roles=order.roles,
        )
        kept, by_policy = screen(
            view.rows,
            view.masks,
            resolved.compiled,
            order.tokens_in + order.max_tokens_out,
        )
        narrowed = (
            view if len(kept) == len(view.rows) else replace(view, rows=tuple(kept))
        )
        quote = quote_in_view(
            narrowed,
            tokens_in=order.tokens_in,
            tokens_out=order.max_tokens_out,
            attributes=order.attributes,
            quantities=order.quantities,
        )
        stages.append((resolved, kept, by_policy, quote))
    # Routed on what the customer would pay, not the list: a promoted offer
    # (or one under a customer rider's funded terms) wins where it is cheaper.
    book = await discount_book(
        (line for *_, quote in stages for line in quote.lines),
        customer_org_id=org_id,
        at=at,
        db=db,
    )
    quotes = [ranked(quote, book) for *_, quote in stages]
    buyer = await buyer_for(org_id, first.allow_providers, quotes, db)
    # The deployments' context limits bound a budget-derived max_tokens: read
    # only when some order derives one (no max_tokens_out, a per-request bid).
    context_limits: Mapping[int, int | None] = (
        {row.offer_id: row.context_limit for row in view.rows}
        if any(
            not order.max_tokens_stated and resolved.compiled.max_request is not None
            for order, (resolved, *_) in zip(orders, stages, strict=True)
        )
        else {}
    )
    screened: list[Screened] = []
    for order, (resolved, kept, by_policy, _), quote in zip(
        orders, stages, quotes, strict=True
    ):
        rows_by_offer: dict[int, OfferIndex] = {row.offer_id: row for row in kept}
        excluded = [*by_policy, *quote_exclusions(quote, rows_by_offer)]
        wanted: list[QuoteLine] = []
        for line in quote.lines:
            if buyer.wanted(line.provider_id):
                wanted.append(line)
            else:
                excluded.append(
                    Exclusion(
                        line.offer_id,
                        line.listing_id,
                        line.provider_id,
                        Stage.PROVIDER,
                        ExclusionReason.PROVIDER_NOT_ALLOWED,
                    )
                )
        bids = RequestBids(
            book,
            quote.facts,
            order.tokens_in,
            order.quantities,
            context_limits,
            order.max_tokens_stated,
        )
        lines, priced_out = price_screen(wanted, resolved.compiled, bids)
        excluded.extend(priced_out)
        screened.append(
            Screened(
                view,
                resolved,
                quote,
                buyer,
                tuple(lines),
                tuple(excluded),
                (*by_policy, *priced_out),
                len(priced_out),
                bids,
            )
        )
    return screened


async def quote_route(
    order: RequestOrder,
    at: datetime,
    *,
    org_id: int,
    key_id: int | None,
    db: Database,
) -> tuple[Screened, Ranked]:
    """What a quote shows: the pipeline for ``order`` at ``at`` and its
    candidates in the order the policy's sort gives — with no seed, so the
    default sort (drawn per request at accept) shows the price order.
    Nothing is recorded."""
    model = await catalog_model(order.model, db)
    mode = await fulfillment_mode(order.mode, db)
    tier = await service_tier(order.tier, db)
    apps = await app_table(org_id, db)
    attribution = resolve_client_app(apps, key_id, order.client_app, order.referer)
    screened = await screen_offers(
        order,
        model,
        mode,
        tier,
        at,
        org_id=org_id,
        app_id=attribution.app_id,
        key_id=key_id,
        db=db,
    )
    return screened, rank(
        screened.lines, screened.resolved.compiled, perf_front(), None, org_id
    )


# ── Stages 8–11: what is routable, or why nothing is ─────────────────────────


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a route has nothing to admit: the error accept raises, the route
    decision's outcome and the accept counter's result."""

    error: Exception
    outcome: RouteOutcome
    result: AcceptResult


@dataclass(frozen=True, slots=True)
class Routed:
    """Stages 0–11 of one ask: what stages 0–7 made of it, the reservations
    the customer holds on its offers (a reserved mode), every exclusion —
    stage 8's included — and what was decided: the candidates in routing
    order (a :class:`~services.marketplace.candidates.Ranked`), or why there
    are none (a :class:`Refusal`). What accept admits from, explain reports
    and a route decision records."""

    screened: Screened
    held: Mapping[int, Holding]
    excluded: tuple[Exclusion, ...]
    decided: Ranked | Refusal


async def disclosed_exclusions(
    screened: Screened, excluded: Sequence[Exclusion], org_id: int, db: Database
) -> tuple[Exclusion, ...]:
    """``excluded`` as ``org_id`` may read them — the one disclosure rule over
    the access rules the view read."""
    return disclose(
        excluded, screened.view.rules, org_id, await viewer_provider_id(org_id, db)
    )


async def _responsible(
    screened: Screened,
    responsible: Sequence[Exclusion],
    excluded: Sequence[Exclusion],
    org_id: int,
    db: Database,
) -> tuple[list[str], dict[str, list[str]]]:
    """The policy fields that excluded ``responsible``, and the summary of
    every exclusion (``excluded``) the customer may know of — what a policy
    refusal names."""
    fields = responsible_fields(
        responsible,
        screened.view.masks,
        screened.resolved.compiled,
        screened.resolved.effective,
        await attribute_registry(db),
    )
    return fields, refusal_summary(
        await disclosed_exclusions(screened, excluded, org_id, db)
    )


async def _no_match(
    screened: Screened,
    responsible: Sequence[Exclusion],
    what: str,
    org_id: int,
    db: Database,
) -> NoOfferMatchesPolicy:
    """The 409 naming the policy fields that excluded ``responsible`` and
    their reason codes, with the exclusion summary."""
    fields, summary = await _responsible(
        screened, responsible, screened.excluded, org_id, db
    )
    return NoOfferMatchesPolicy(
        f"no offer on sale for {what} meets this organization's routing policy "
        f"({', '.join(fields)})",
        {
            "no_offer_matches_policy": fields,
            "excluded": sorted({e.reason.value for e in responsible}),
            **summary,
        },
    )


async def nothing_routable(
    screened: Screened, what: str, org_id: int, db: Database
) -> Refusal:
    """Why stages 0–7 left nothing: the price caps (every offer left was
    above one), the access rules (a 403 naming the reasons the customer may
    know of), the policy (offers it could know of, all excluded), or nothing
    on sale."""
    if screened.priced_out:
        priced = [e for e in screened.by_policy if e.stage is Stage.PRICE]
        return Refusal(
            await _no_match(screened, priced, what, org_id, db),
            RouteOutcome.REFUSED_PRICE,
            AcceptResult.REFUSED_PRICE,
        )
    unsold = await nothing_on_sale(screened.buyer, screened.quote, what, db)
    if isinstance(unsold, OfferAccessDenied):
        return Refusal(unsold, RouteOutcome.ACCESS_DENIED, AcceptResult.ACCESS_DENIED)
    disclosed = await disclosed_exclusions(screened, screened.by_policy, org_id, db)
    if disclosed:
        return Refusal(
            await _no_match(screened, disclosed, what, org_id, db),
            RouteOutcome.REFUSED_POLICY,
            AcceptResult.REFUSED_POLICY,
        )
    return Refusal(unsold, RouteOutcome.NO_OFFER, AcceptResult.NO_OFFER)


async def _nothing_reserved(
    screened: Screened,
    held: Mapping[int, Holding],
    excluded: Sequence[Exclusion],
    what: str,
    org_id: int,
    db: Database,
) -> Refusal:
    """Why a reserved mode has nothing to route to: the policy excluded
    every held offer (409 naming the fields), or none is held (403)."""
    blocked = [e for e in screened.by_policy if e.offer_id in held]
    if blocked:
        fields, summary = await _responsible(screened, blocked, excluded, org_id, db)
        return Refusal(
            PolicyExcludesReservations(
                f"{what} is reserved capacity, and this organization's routing "
                "policy excludes every offer it holds a reservation on "
                f"({', '.join(fields)})",
                {"policy_excludes_reservations": fields, **summary},
            ),
            RouteOutcome.REFUSED_POLICY,
            AcceptResult.REFUSED_POLICY,
        )
    return Refusal(
        NotReserved(
            f"{what} is reserved capacity, and this organization holds no "
            "reservation on an offer it could be routed to"
        ),
        RouteOutcome.NOT_RESERVED,
        AcceptResult.NOT_RESERVED,
    )


async def route_order(
    order: RequestOrder,
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    seed: int | None,
    *,
    org_id: int,
    app_id: int | None,
    key_id: int | None,
    what: str,
    db: Database,
    lock: PriceLock | None = None,
    locked: Mapping[int, SpotAsk] = NO_LOCKS,
) -> Routed:
    """Every stage of the pipeline for ``order`` at ``at`` — nothing admitted,
    nothing recorded: stages 0–7 (:func:`screen_offers`), stage 8 (a
    reserved mode keeps only the offers the customer holds a reservation
    on) and the sort from ``seed`` (``None``: the price order, a quote's).
    Accept admits from it; explain reports it. A policy that cannot be
    resolved is raised (:class:`~services.marketplace.routing.RoutingPolicyRefused`).

    With a price ``lock`` (its tick's ask in ``locked``) the request is for
    the locked offer at the locked price: only its line is routed, and when
    the pipeline left it no line — the offer is no longer live, or no longer
    within the policy and bids — the route is the lock's refusal
    (``price_lock_invalid: offer``), never another offer's price."""
    screened = await screen_offers(
        order,
        model,
        mode,
        tier,
        at,
        org_id=org_id,
        app_id=app_id,
        key_id=key_id,
        db=db,
        locked=locked,
    )
    lines = list(screened.lines)
    if order.local_only and lines:
        peers = {
            p.id
            for p in await Provider.objects.using(db)
            .filter(
                id__in=sorted({line.provider_id for line in lines}),
                kind=ProviderKind.PEER,
            )
            .all()
        }
        lines = [line for line in lines if line.provider_id not in peers]
    if lines:
        blocked = await blocked_providers(
            {line.provider_id for line in lines}, order.currency, at, db
        )
        if blocked:
            kept = [line for line in lines if line.provider_id not in blocked]
            if not kept:
                return Routed(
                    screened,
                    {},
                    screened.excluded,
                    Refusal(
                        PeerCreditReached(
                            "every offer that could serve this request is a peer "
                            "router's, and this router's credit line with it is "
                            "reached"
                        ),
                        RouteOutcome.PEER_CREDIT,
                        AcceptResult.PEER_CREDIT,
                    ),
                )
            lines = kept
    if order.pinned_offer is not None:
        lines = [line for line in lines if line.offer_id == order.pinned_offer]
        if not lines:
            return Routed(
                screened,
                {},
                screened.excluded,
                Refusal(
                    OfferRefInvalid(
                        f"offer {order.pinned_offer} is not on sale here within "
                        "this organization's policy and bids"
                        + (
                            " (a peer's offer, and no hop is left)"
                            if order.local_only
                            else ""
                        )
                    ),
                    RouteOutcome.OFFER_REF_INVALID,
                    AcceptResult.OFFER_REF_INVALID,
                ),
            )
    if lock is not None:
        lines = [line for line in lines if line.offer_id == lock.offer_id]
        if not lines:
            return Routed(
                screened,
                {},
                screened.excluded,
                Refusal(
                    offer_refused(lock),
                    RouteOutcome.PRICE_LOCK_INVALID,
                    AcceptResult.PRICE_LOCK_INVALID,
                ),
            )
    held: dict[int, Holding] = {}
    if mode.requires_reservation and screened.view.rows:
        # Read before "nothing routable": a policy that excluded every held
        # offer is its own refusal (the customer bought that capacity).
        held = await reservations_in_force(
            org_id, [row.offer_id for row in screened.view.rows], at, db
        )
    if not lines and not any(e.offer_id in held for e in screened.by_policy):
        return Routed(
            screened,
            held,
            screened.excluded,
            await nothing_routable(screened, what, org_id, db),
        )
    excluded = list(screened.excluded)
    if mode.requires_reservation:
        reserved: list[QuoteLine] = []
        for line in lines:
            if line.offer_id in held:
                reserved.append(line)
            else:
                excluded.append(
                    Exclusion(
                        line.offer_id,
                        line.listing_id,
                        line.provider_id,
                        Stage.RESERVATION,
                        ExclusionReason.NOT_RESERVED,
                    )
                )
        if not reserved:
            return Routed(
                screened,
                held,
                tuple(excluded),
                await _nothing_reserved(screened, held, excluded, what, org_id, db),
            )
        lines = reserved
    route = rank(lines, screened.resolved.compiled, perf_front(), seed, org_id)
    return Routed(screened, held, tuple(excluded), route)


# ── The decision ─────────────────────────────────────────────────────────────


@dataclass(slots=True, eq=False)
class DecisionTrail:
    """What one accept's decision records, filled in as the pipeline runs;
    :meth:`record` appends it to the decision writer."""

    uid: str
    at: datetime
    org_id: int
    key_id: int | None
    app_id: int | None
    model_id: int
    mode_id: int
    tier_id: int
    currency: str
    seed: int
    request_policy: dict[str, JSONValue]
    used_parameters: list[str]
    policy_key: str = ""
    excluded: Sequence[Exclusion] = ()
    route: Ranked | None = None
    bid_request: Decimal | None = None
    bid_unit: tuple[tuple[str, Decimal], ...] = ()

    def bids(self, compiled: CompiledRoutingPolicy) -> None:
        """The bids ``compiled`` holds, for the market's bid distribution."""
        self.bid_request = compiled.max_request
        self.bid_unit = compiled.max_unit

    async def record(
        self,
        outcome: RouteOutcome,
        *,
        request_id: int | None = None,
        chosen_offer_id: int | None = None,
        fallbacks: int = 0,
    ) -> None:
        route = self.route
        await record_decision(
            DecisionFact(
                self.uid,
                request_id,
                self.at,
                self.org_id,
                self.key_id,
                self.app_id,
                self.model_id,
                self.mode_id,
                self.tier_id,
                self.currency,
                self.policy_key,
                self.seed,
                "default" if route is None else route.sort,
                [] if route is None else route.top(),
                chosen_offer_id,
                excluded_counts(self.excluded),
                {
                    str(e.offer_id): e.reason.value
                    for e in self.excluded[:ROUTE_EXCLUDED_KEEP]
                },
                0 if route is None else route.demoted,
                fallbacks,
                False if route is None else route.stale,
                outcome,
                self.request_policy,
                self.used_parameters,
                self.bid_request,
                {code: str(amount) for code, amount in self.bid_unit},
                unfilled_worst(self.excluded)
                if outcome is RouteOutcome.REFUSED_PRICE
                else None,
            ),
            excluded_by_stage(self.excluded),
        )

    async def refuse(self, outcome: RouteOutcome, result: AcceptResult) -> None:
        """Count and record a refusal (the caller raises it)."""
        ACCEPTS.inc_tuple((result.value,))
        await self.record(outcome)


def trail_for(
    uid: str,
    at: datetime,
    order: RequestOrder,
    *,
    org_id: int,
    key_id: int | None,
    app_id: int | None,
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
) -> DecisionTrail:
    """The decision record of one route of ``order`` — accept's, or a
    fallback's (its uid the new request's)."""
    return DecisionTrail(
        uid,
        at,
        org_id,
        key_id,
        app_id,
        model.id,
        mode.id,
        tier.id,
        order.currency,
        seed_of(uid),
        {} if order.provider is None else order.provider.to_json(),
        list(order.used_parameters),
    )


# ── Admission and the frozen sale ────────────────────────────────────────────


def candidate_scoped(exc: QuotaExhausted) -> bool:
    """Whether the full bucket is the candidate's own — an offer's or a
    listing's (a reservation is one offer's) — so another candidate may have
    room; a bucket of the organization, a key or the pool is the customer's
    own limit, the same for every candidate."""
    scope = exc.reading.bucket.scope
    return scope.offer_id is not None or scope.listing_id is not None


class SpotAskMoved(ValueError):
    """The spot ask a candidate was quoted at moved before its admission and
    the offer is no longer routable within the request's bids at the ask in
    force (409): ``priced_out`` when the new ask is past a bid, else the
    offer is not sold now (its policy leaves a stale offer unsold)."""

    def __init__(self, message: str, *, priced_out: bool) -> None:
        ValueError.__init__(self, message)
        self.priced_out = priced_out


register_exception_status(SpotAskMoved, 409, safe_detail=True)


def spot_refusal(exc: SpotAskMoved) -> tuple[RouteOutcome, AcceptResult]:
    """How an accept records a candidate whose ask moved out of reach."""
    if exc.priced_out:
        return RouteOutcome.REFUSED_PRICE, AcceptResult.REFUSED_PRICE
    return RouteOutcome.NO_OFFER, AcceptResult.NO_OFFER


@dataclass(frozen=True, slots=True)
class SpotRecheck:
    """What admission needs to price a candidate at the ask in force when
    its sale is frozen — the one read that freezes money (I8) is never a
    board's (up to :data:`~services.marketplace.spot_ask.SPOT_RECHECK_SECONDS`
    stale across processes): the stages 0–7 that quoted the line, the order,
    and the price lock the accept honours (``None``: none)."""

    screened: Screened
    order: RequestOrder
    lock: PriceLock | None = None

    async def line(self, line: QuoteLine, db: Database) -> QuoteLine:
        """``line`` as the tables price it now (the platform's clock), in
        the admission's transaction: unchanged when its ask is the one in
        force; re-priced at the new one and re-judged against the bids when
        it moved; :class:`SpotAskMoved` when the offer is not routable at
        it. A locked line keeps its locked ask while the policy it was
        posted under is still in force and not suspended (else the lock is
        refused ``offer``)."""
        return self.judge(line, await fresh_states([line.offer_id], db))

    def judge(self, line: QuoteLine, fresh: FreshStates) -> QuoteLine:
        """:meth:`line` over a read already made (a batch judges every
        item's line on its one offer from one read)."""
        if self.lock is not None and line.offer_id == self.lock.offer_id:
            terms = fresh.terms(line.offer_id)
            if line.ask is None or terms is None or terms.id != line.ask.policy_id:
                raise offer_refused(self.lock)
            return line
        ask = fresh.ask(line.offer_id)
        if same_ask(ask, line.ask):
            return line
        state = fresh.states.get(line.offer_id)
        if ask is None and state is not None and state.unsold_at(fresh.at):
            raise SpotAskMoved(
                f"offer {line.offer_id}'s spot ask ended before admission and "
                "its policy does not sell it at its card",
                priced_out=False,
            )
        if ask is not None and ask.currency != line.card.card.currency:
            raise SpotAskMoved(
                f"offer {line.offer_id}'s spot ask is no longer in the card's currency",
                priced_out=False,
            )
        repriced = reprice(line, ask, self.screened, self.order)
        kept, _excluded = price_screen(
            [repriced], self.screened.resolved.compiled, self.screened.bids
        )
        if not kept:
            raise SpotAskMoved(
                f"offer {line.offer_id}'s spot ask moved before admission, past "
                "this request's bid",
                priced_out=True,
            )
        return kept[0]


def reprice(
    line: QuoteLine, ask: SpotAsk | None, screened: Screened, order: RequestOrder
) -> QuoteLine:
    """``line`` priced at ``ask`` (``None``: its card's own prices) by the
    quote's own arithmetic — the same selection, declaration and discount
    terms, the budget left for the bids to derive again. Pure."""
    facts = screened.quote.facts
    if facts is None:
        raise ValueError(f"line {line.offer_id}: a quote line with no facts")
    selection = line.card.select(
        facts, line.listing_id, line.attr_mask, None if ask is None else ask.prices
    )
    declared = declared_usage(order.tokens_in, order.max_tokens_out, order.quantities)
    listed = replace(
        line,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
        ask=ask,
        net=None,
        budget_tokens_out=None,
    )
    return replace(
        listed, net=line_net(listed, screened.bids.book.terms(listed, facts))
    )


@dataclass(frozen=True, slots=True)
class Admitted:
    """The candidate a contract and every quota bucket admitted, its
    contract, and how many candidates before it a candidate-scoped bucket
    refused."""

    line: QuoteLine
    contract: Contract
    fallbacks: int


async def admit_first(
    lines: Sequence[QuoteLine],
    *,
    org_id: int,
    key_id: int | None,
    pool: FulfillmentMode,
    held: Mapping[int, Holding],
    tokens_in: int,
    max_tokens_out: int,
    at: datetime,
    what: str,
    db: Database,
    recheck: SpotRecheck | None = None,
) -> Admitted:
    """The first of ``lines`` (non-empty) whose sale a contract holds for
    and every quota bucket admits, each tried in a savepoint of the caller's
    transaction — priced first at the spot ask in force then
    (``recheck``: :meth:`SpotRecheck.line`, the tables at the database's
    clock, never a board); a candidate-scoped full bucket, or a candidate
    whose ask moved out of reach, moves on to the next, any other refusal
    (or the last candidate's) is raised. A sale charges its
    tokens quota the declared input plus the most output it may produce —
    the declared ``max_tokens_out``, or the budget a bid derived on the
    line."""

    async def attempt(line: QuoteLine, index: int) -> Admitted:
        async with db.transaction():
            if recheck is not None:
                line = await recheck.line(line, db)
            contract = await contract_for_sale(line, org_id, at, what, db)
            await admit(
                Sale(
                    org_id,
                    key_id,
                    pool,
                    line.listing_id,
                    line.offer_id,
                    held.get(line.offer_id),
                ),
                requests=1,
                tokens=tokens_in
                + (
                    max_tokens_out
                    if line.budget_tokens_out is None
                    else line.budget_tokens_out
                ),
                at=at,
                db=db,
            )
        return Admitted(line, contract, index)

    for index, line in enumerate(lines[:-1]):
        try:
            return await attempt(line, index)
        except QuotaExhausted as exc:
            if not candidate_scoped(exc):
                raise
        except SpotAskMoved:
            continue
    return await attempt(lines[-1], len(lines) - 1)


@dataclass(frozen=True, slots=True)
class Placement:
    """Who a new request is and what it asked for: its uid and instant, the
    order, the catalog rows it names, the quota pool it draws from, the
    organization, member, key and client app it is sent by, the request it
    falls back from (``None``: accepted in its own right) and the ranked
    candidates it is admitted from (frozen on its snapshot for the
    fallback)."""

    uid: str
    at: datetime
    order: RequestOrder
    model: CatalogModel
    mode: FulfillmentMode
    tier: ServiceTier
    pool: FulfillmentMode
    org_id: int
    user_id: int | None
    key_id: int | None
    app_id: int | None
    parent_request_id: int | None = None
    route_candidates: tuple[int, ...] = ()
    # The policy it was routed under: its bid (every source's caps folded)
    # is frozen on the snapshot — the rater's cap and the fallback's bid.
    policy: CompiledRoutingPolicy | None = None
    # The price lock the accept honoured (its id; empty: none).
    price_lock_id: str = ""


async def open_request(
    placement: Placement, admitted: Admitted, provider: Provider, db: Database
) -> tuple[InferenceRequest, RequestSnapshot]:
    """Write the admitted sale — the request, its frozen snapshot (with the
    route it was admitted from: the ranked candidates, the request's own
    policy and its declared parameters — what a fallback routes on) and its
    dispatched attempt — inside the caller's transaction (the one its
    admission ran in)."""
    line = admitted.line
    order = placement.order
    at = placement.at
    request = InferenceRequest(
        uid=placement.uid,
        org_id=placement.org_id,
        pool_mode_id=placement.pool.id,
        key_id=placement.key_id,
        listing_id=line.listing_id,
        offer_id=line.offer_id,
        state=RequestState.RUNNING,
        timeout_at=answer_deadline(placement.mode, at),
        parent_request_id=placement.parent_request_id,
    )
    await request.save(db=db)
    terms = SaleTerms(
        placement.org_id,
        placement.user_id,
        placement.key_id,
        placement.model.id,
        placement.mode.id,
        placement.tier.id,
        provider.org_id,
        admitted.contract,
        at,
        order.attributes,
        await promotions_for_sale(
            offer_id=line.offer_id,
            listing_id=line.listing_id,
            customer_org_id=placement.org_id,
            at=at,
            db=db,
        ),
        placement.app_id,
    )
    policy = placement.policy
    snapshot = frozen_snapshot(
        request,
        terms,
        line,
        tokens_in=order.tokens_in,
        max_tokens_out=sale_tokens_out(order, line),
        report_due_at=at + admitted.contract.report_deadline,
        quantities=order.quantities,
        bid_request=None if policy is None else policy.max_request,
        bid_cap=policy is not None and policy.bid_cap,
    )
    snapshot.route_candidates = list(placement.route_candidates)
    snapshot.request_policy = (
        ({} if order.provider is None else order.provider.to_json())
        if policy is None
        else frozen_policy(order, policy)
    )
    snapshot.used_parameters = list(order.used_parameters)
    snapshot.price_lock_id = placement.price_lock_id
    await snapshot.save(db=db)
    await Attempt(
        request_id=request.id,
        offer_id=line.offer_id,
        outcome=AttemptOutcome.DISPATCHED,
    ).save(db=db)
    return request, snapshot


# ── Accept ───────────────────────────────────────────────────────────────────


async def accept_request(
    order: RequestOrder,
    *,
    org_id: int,
    user_id: int | None,
    key_id: int | None,
    db: Database,
) -> Accepted:
    """Route ``order`` through the candidate pipeline and freeze the first
    candidate a contract and every quota bucket admit on a snapshot (module
    docstring)."""
    await check_declared(order.attributes, db)
    await check_declared_quantities(order.quantities, db)
    model = await catalog_model(order.model, db)
    mode = await fulfillment_mode(order.mode, db)
    tier = await service_tier(order.tier, db)
    pool = await pool_of(mode, db)
    at = utc_now()
    uid = new_request_uid()
    apps = await app_table(org_id, db)
    attribution = resolve_client_app(apps, key_id, order.client_app, order.referer)
    what = f"{model.slug} {mode.code}/{tier.code} in {order.currency}"
    trail = trail_for(
        uid,
        at,
        order,
        org_id=org_id,
        key_id=key_id,
        app_id=attribution.app_id,
        model=model,
        mode=mode,
        tier=tier,
    )
    lock: PriceLock | None = None
    locked: Mapping[int, SpotAsk] = NO_LOCKS
    if order.price_lock:
        try:
            lock, ask = await locked_ask(
                order.price_lock, org_id=org_id, key_id=key_id, db=db
            )
        except PriceLockInvalid:
            await trail.refuse(
                RouteOutcome.PRICE_LOCK_INVALID, AcceptResult.PRICE_LOCK_INVALID
            )
            raise
        locked = {lock.offer_id: ask}
    try:
        routed = await route_order(
            order,
            model,
            mode,
            tier,
            at,
            trail.seed,
            org_id=org_id,
            app_id=attribution.app_id,
            key_id=key_id,
            what=what,
            db=db,
            lock=lock,
            locked=locked,
        )
    except RoutingPolicyRefused:
        await trail.refuse(RouteOutcome.REFUSED_POLICY, AcceptResult.REFUSED_POLICY)
        raise
    compiled = routed.screened.resolved.compiled
    trail.policy_key = compiled.generation_key
    trail.excluded = routed.excluded
    trail.bids(compiled)
    route = routed.decided
    if isinstance(route, Refusal):
        await trail.refuse(route.outcome, route.result)
        raise route.error
    trail.route = route
    tries = 1 + ROUTE_QUOTA_RETRIES if compiled.allow_fallbacks else 1
    placement = Placement(
        uid,
        at,
        order,
        model,
        mode,
        tier,
        pool,
        org_id,
        user_id,
        key_id,
        attribution.app_id,
        route_candidates=tuple(route.top()),
        policy=compiled,
        price_lock_id="" if lock is None else lock_id(lock.token),
    )
    try:
        async with db.transaction():
            admitted = await admit_first(
                [c.line for c in route.candidates[:tries]],
                org_id=org_id,
                key_id=key_id,
                pool=pool,
                held=routed.held,
                tokens_in=order.tokens_in,
                max_tokens_out=order.max_tokens_out,
                at=at,
                what=what,
                db=db,
                recheck=SpotRecheck(routed.screened, order, lock),
            )
            provider = routed.screened.buyer.providers[admitted.line.provider_id]
            request, snapshot = await open_request(placement, admitted, provider, db)
    except SpotAskMoved as exc:
        await trail.refuse(*spot_refusal(exc))
        raise
    except PriceLockInvalid:
        await trail.refuse(
            RouteOutcome.PRICE_LOCK_INVALID, AcceptResult.PRICE_LOCK_INVALID
        )
        raise
    except NoContract:
        await trail.refuse(RouteOutcome.NO_CONTRACT, AcceptResult.NO_CONTRACT)
        raise
    except UnratableSale:
        await trail.refuse(RouteOutcome.UNRATABLE, AcceptResult.UNRATABLE)
        raise
    except QuotaExhausted:
        await trail.refuse(RouteOutcome.QUOTA, AcceptResult.QUOTA_EXHAUSTED)
        raise
    line = admitted.line
    ACCEPTS.inc_tuple((AcceptResult.ACCEPTED.value,))
    if lock is not None:
        honoured(lock)
    count_attribution(attribution)
    await trail.record(
        RouteOutcome.ROUTED,
        request_id=request.id,
        chosen_offer_id=line.offer_id,
        fallbacks=admitted.fallbacks,
    )
    return Accepted(
        request,
        snapshot,
        provider,
        line.card,
        line,
        None if attribution.app_id is None else apps.slugs[attribution.app_id],
        routed,
    )


for _cls in (
    RequestOrder,
    Accepted,
    Screened,
    Refusal,
    Routed,
    DecisionTrail,
    Admitted,
    Placement,
    SpotRecheck,
):
    pin_class(_cls)
