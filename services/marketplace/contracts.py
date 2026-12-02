"""Contracts: the take the platform keeps, and the discounts the terms fund, per scope, versioned in time.

A contract binds one scope — the platform's default, a provider (every one of
its listings), one listing, or one customer on one listing — to a take rate
for a span of time. It is an :class:`~hyperdjango.intervals.IntervalLedgerMixin`
row keyed by its ``scope`` text, so the database holds one contract at a time
per scope whoever writes the table, and new terms are a new version from an
instant (the ledger's ``replace``: the current version ends where the next
begins), never an edit. A version is never back-dated: a request accepted
under the old terms keeps them, and the history says which held when.

Which contract a request is sold under is decided once, at accept, by
:func:`contract_in_force` — the most specific scope holding at that instant:
customer rider, then listing, then provider, then the platform default — and
frozen on the request's snapshot. The rater reads the frozen contract, never
the one in force when it runs.

Usage:
    contract = await sign_contract(ContractSpec(ContractKind.PROVIDER, 550,
                                                provider_id=p.id), by=uid, db=db)
    held = await contract_in_force(provider_id=p.id, listing_id=l.id,
                                   customer_org_id=org_id, at=now, db=db)
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.orgs import Organization
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.market import (
    MarketNotFound,
    card_points,
    load_offer_cards,
    spread_shortfalls,
)
from services.marketplace.models import (
    DEFAULT_REPORT_DEADLINE,
    Contract,
    ContractKind,
    Listing,
    Offer,
    Provider,
    SpotCurrent,
    TakeBase,
)
from services.marketplace.spot_ask import (
    current_ask,
    pending_asks,
    spot_spread_shortfalls,
)

BPS_PER_WHOLE = 10_000
"""Basis points in 100 %."""

MIN_REPORT_DEADLINE = timedelta(minutes=1)
MAX_REPORT_DEADLINE = timedelta(days=90)
"""The report deadlines a contract may set: long enough for a provider's
billing system to answer, short enough that a request's usage is final within
a settlement period."""

PRECEDENCE: tuple[ContractKind, ...] = (
    ContractKind.CUSTOMER_RIDER,
    ContractKind.LISTING,
    ContractKind.PROVIDER,
    ContractKind.PLATFORM_DEFAULT,
)
"""Most specific first: the first kind with a contract in force wins."""


class ContractRefused(ValueError):
    """A contract that cannot be signed as stated."""


class NoContract(LookupError):
    """No contract holds for a request at the instant it would be accepted."""


register_exception_status(ContractRefused, 400, safe_detail=True)
register_exception_status(NoContract, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class ContractSpec:
    """Terms as the operator states them. ``take_bps`` ``None`` = spread
    pricing (the provider is owed its own price rows). ``valid_from`` ``None``
    = now; it may not be in the past. ``report_deadline`` — how long after
    accept a provider report still supersedes provisional usage, between
    :data:`MIN_REPORT_DEADLINE` and :data:`MAX_REPORT_DEADLINE`.
    ``take_base`` — whether the take is a share of the list amount or of the
    discounted one. ``provider_funding_bps`` / ``platform_funding_bps`` — a
    discount the terms give the customer, in basis points of the list amount,
    each funded by its party (together at most 10000); a customer rider
    carrying one is a customer-specific price
    (:mod:`services.marketplace.promotions`). ``reserve_bps`` — the dispute
    reserve: that share of what the provider is owed under these terms in a
    settlement period is held back at the period's close
    (:mod:`services.marketplace.settlement`)."""

    kind: ContractKind
    take_bps: int | None
    provider_id: int | None = None
    listing_id: int | None = None
    customer_org_id: int | None = None
    valid_from: datetime | None = None
    report_deadline: timedelta = DEFAULT_REPORT_DEADLINE
    take_base: TakeBase = TakeBase.DISCOUNTED
    provider_funding_bps: int = 0
    platform_funding_bps: int = 0
    reserve_bps: int = 0
    # Whether the provider honours capped bids under these terms: the excess
    # of a capped request over its bid is a bid_cap line it funds (up to what
    # it is owed on the sale; the take is a share of what is collected).
    honours_bid_cap: bool = False


def contract_scope(
    kind: ContractKind,
    *,
    provider_id: int | None = None,
    listing_id: int | None = None,
    customer_org_id: int | None = None,
) -> str:
    """The one text key a contract of ``kind`` is held under.

    Each kind names exactly the parties it needs and no other, refused by
    name otherwise: the platform default names none, a provider contract its
    provider, a listing contract its listing, a customer rider its customer
    organization and the listing.
    """
    named = {
        "provider_id": provider_id,
        "listing_id": listing_id,
        "customer_org_id": customer_org_id,
    }
    needs: dict[ContractKind, tuple[str, ...]] = {
        ContractKind.PLATFORM_DEFAULT: (),
        ContractKind.PROVIDER: ("provider_id",),
        ContractKind.LISTING: ("listing_id",),
        ContractKind.CUSTOMER_RIDER: ("customer_org_id", "listing_id"),
    }
    wanted = needs[kind]
    missing = [name for name in wanted if named[name] is None]
    extra = [
        name
        for name, value in named.items()
        if value is not None and name not in wanted
    ]
    if missing or extra:
        raise ContractRefused(
            f"a {kind.value} contract names {', '.join(wanted) or 'no party'}"
            f"{'; missing ' + ', '.join(missing) if missing else ''}"
            f"{'; not expected ' + ', '.join(extra) if extra else ''}"
        )
    match kind:
        case ContractKind.PLATFORM_DEFAULT:
            return "platform"
        case ContractKind.PROVIDER:
            return f"provider:{provider_id}"
        case ContractKind.LISTING:
            return f"listing:{listing_id}"
        case ContractKind.CUSTOMER_RIDER:
            return f"customer:{customer_org_id}:listing:{listing_id}"


def _scopes(
    provider_id: int, listing_id: int, customer_org_id: int
) -> dict[str, ContractKind]:
    """Every scope that could bind this sale, with its kind."""
    return {
        contract_scope(
            ContractKind.CUSTOMER_RIDER,
            customer_org_id=customer_org_id,
            listing_id=listing_id,
        ): ContractKind.CUSTOMER_RIDER,
        contract_scope(
            ContractKind.LISTING, listing_id=listing_id
        ): ContractKind.LISTING,
        contract_scope(
            ContractKind.PROVIDER, provider_id=provider_id
        ): ContractKind.PROVIDER,
        contract_scope(ContractKind.PLATFORM_DEFAULT): ContractKind.PLATFORM_DEFAULT,
    }


async def contract_in_force(
    *,
    provider_id: int,
    listing_id: int,
    customer_org_id: int,
    at: datetime,
    db: Database,
) -> Contract:
    """The contract a sale at ``at`` is made under: the most specific scope
    with a contract holding at that instant. :class:`NoContract` (409) when
    none does — a sale with no terms is not a sale the ledger can split."""
    held = await contracts_for_sales(
        [(provider_id, listing_id)], customer_org_id=customer_org_id, at=at, db=db
    )
    found = held.get((provider_id, listing_id))
    if found is None:
        raise NoContract(
            f"no contract holds for listing {listing_id} at {at.isoformat()}"
        )
    return found


async def contracts_for_sales(
    sales: Sequence[tuple[int, int]],
    *,
    customer_org_id: int,
    at: datetime,
    db: Database,
) -> dict[tuple[int, int], Contract]:
    """The contract each ``(provider_id, listing_id)`` sale to
    ``customer_org_id`` at ``at`` would be made under — the most specific
    scope holding then (:data:`PRECEDENCE`) — in one read for every sale; a
    sale none holds for is left out."""
    wanted = {sale: _scopes(sale[0], sale[1], customer_org_id) for sale in sales}
    every = sorted({scope for scopes in wanted.values() for scope in scopes})
    if not every:
        return {}
    held = {
        c.scope: c
        for c in await Contract.objects.using(db)
        .filter(scope__in=every)
        .current(at)
        .all()
    }
    found: dict[tuple[int, int], Contract] = {}
    for sale, scopes in wanted.items():
        by_kind = {kind: held[scope] for scope, kind in scopes.items() if scope in held}
        for kind in PRECEDENCE:
            contract = by_kind.get(kind)
            if contract is not None:
                found[sale] = contract
                break
    return found


@dataclass(frozen=True, slots=True)
class ProviderTerms:
    """The contracts a provider settles under, as it reads them: every
    version in force at ``at`` or signed to start later whose scope reaches
    its sales (the platform's default, its own, one of its listings', a
    customer rider on one of its listings), and — per listing — the one an
    ordinary sale (no rider) is made under at ``at``."""

    at: datetime
    contracts: tuple[Contract, ...]
    governing: Mapping[int, int]
    """Listing id → the id of the contract an ordinary sale on it is made
    under at ``at`` (a listing none holds for is left out)."""


async def provider_terms(
    provider_id: int, listing_ids: Sequence[int], at: datetime, db: Database
) -> ProviderTerms:
    """The :class:`ProviderTerms` of provider ``provider_id`` and its
    ``listing_ids`` at ``at`` — a read; no provider signs its own terms."""
    reach = Q(kind=ContractKind.PLATFORM_DEFAULT) | Q(provider_id=provider_id)
    if listing_ids:
        reach = reach | Q(listing_id__in=sorted(set(listing_ids)))
    rows = tuple(
        await Contract.objects.using(db)
        .filter(reach)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
        .order_by("id")
        .all()
    )
    in_force = [
        c
        for c in rows
        if c.valid_from <= at and (c.valid_until is None or c.valid_until > at)
    ]
    governing: dict[int, int] = {}
    for listing_id in listing_ids:
        by_kind: dict[ContractKind, Contract] = {}
        for c in in_force:
            if (
                c.kind is ContractKind.PLATFORM_DEFAULT
                or (c.kind is ContractKind.PROVIDER and c.provider_id == provider_id)
                or c.kind is ContractKind.LISTING
                and c.listing_id == listing_id
            ):
                by_kind[c.kind] = c
        for kind in PRECEDENCE:
            found = by_kind.get(kind)
            if found is not None:
                governing[listing_id] = found.id
                break
    return ProviderTerms(at, rows, governing)


async def _governed_listings(
    spec: ContractSpec, starts: datetime, db: Database
) -> list[int]:
    """The listings a contract of ``spec``'s scope would govern from
    ``starts``: those of its scope that no more specific listing or provider
    contract already holds then. A customer rider governs its listing for its
    one customer, so it is checked against the listing; the riders of other
    customers never take a listing out of a broader scope."""
    match spec.kind:
        case ContractKind.LISTING | ContractKind.CUSTOMER_RIDER:
            return [] if spec.listing_id is None else [spec.listing_id]
        case ContractKind.PROVIDER:
            listings = (
                await Listing.objects.using(db)
                .filter(provider_id=spec.provider_id)
                .all()
            )
        case ContractKind.PLATFORM_DEFAULT:
            listings = await Listing.objects.using(db).all()
    held = (
        await Contract.objects.using(db)
        .filter(kind__in=[ContractKind.LISTING, ContractKind.PROVIDER])
        .current(starts)
        .all()
    )
    listed = {c.listing_id for c in held if c.kind is ContractKind.LISTING}
    provided = {c.provider_id for c in held if c.kind is ContractKind.PROVIDER}
    return [
        listing.id
        for listing in listings
        if listing.id not in listed
        and (spec.kind is ContractKind.PROVIDER or listing.provider_id not in provided)
    ]


async def unratable_under_spread(
    spec: ContractSpec, starts: datetime, db: Database
) -> list[str]:
    """What a spread contract (no take) of ``spec``'s scope could not rate:
    each offer it would govern from ``starts`` (on sale then or later) with a
    card :func:`~services.marketplace.market.spread_shortfalls` finds a sale
    of that cannot balance — empty when every one can be rated."""
    listing_ids = await _governed_listings(spec, starts, db)
    if not listing_ids:
        return []
    offers = (
        await Offer.objects.using(db)
        .filter(listing_id__in=sorted(listing_ids))
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=starts))
        .order_by("id")
        .all()
    )
    loaded = await load_offer_cards([o.id for o in offers], db)
    found: list[str] = []
    for offer in offers:
        cards = loaded.get(offer.id)
        for card in () if cards is None else cards.cards:
            shortfalls = spread_shortfalls(card_points(card))
            if shortfalls:
                found.append(
                    f"offer {offer.id} card {card.card.name!r}: {shortfalls[0]}"
                )
    # A spot offer's latest ask (and an announced one) must be ratable under
    # the new terms too (I6): a tick posted with no provider prices under a
    # take contract cannot be rated once the take goes.
    currents = (
        await SpotCurrent.objects.using(db)
        .filter(offer_id__in=[o.id for o in offers])
        .order_by("offer_id")
        .all()
    )
    pending = await pending_asks(currents, db)
    for current in currents:
        for ask in (current_ask(current), *pending.get(current.offer_id, ())):
            if ask.expires_at <= starts:
                continue
            shortfalls = spot_spread_shortfalls(ask.prices)
            if shortfalls:
                found.append(f"offer {current.offer_id}: {shortfalls[0]}")
    return found


async def sign_contract(
    spec: ContractSpec, *, by: int | None, db: Database
) -> Contract:
    """Put ``spec`` in force for its scope from ``valid_from`` (now).

    The scope's current version, if any, ends at that instant and the new one
    begins there, under the scope's lock, in one transaction. Refused as
    :class:`ContractRefused` (400) for a take outside 0–10000 basis points, a
    party that does not exist, or a start in the past; as
    :class:`~hyperdjango.intervals.IntervalConflictError` (409) when a later
    version of the scope is already signed.
    """
    scope = contract_scope(
        spec.kind,
        provider_id=spec.provider_id,
        listing_id=spec.listing_id,
        customer_org_id=spec.customer_org_id,
    )
    if spec.take_bps is not None and not 0 <= spec.take_bps <= BPS_PER_WHOLE:
        raise ContractRefused(
            f"take_bps must be between 0 and {BPS_PER_WHOLE} basis points"
        )
    funding = (spec.provider_funding_bps, spec.platform_funding_bps)
    if min(funding) < 0 or sum(funding) > BPS_PER_WHOLE:
        raise ContractRefused(
            "the funded discount is 0 to 10000 basis points of the list amount, "
            "the provider's and the platform's shares together"
        )
    if not 0 <= spec.reserve_bps <= BPS_PER_WHOLE:
        raise ContractRefused(
            f"reserve_bps is 0 to {BPS_PER_WHOLE} basis points of what the "
            "provider is owed in a period"
        )
    if not MIN_REPORT_DEADLINE <= spec.report_deadline <= MAX_REPORT_DEADLINE:
        raise ContractRefused(
            f"report_deadline must be between {MIN_REPORT_DEADLINE} and "
            f"{MAX_REPORT_DEADLINE}"
        )
    now = utc_now()
    if spec.valid_from is not None and spec.valid_from < now:
        raise ContractRefused(
            "a contract version starts now or later; requests accepted under "
            "the terms in force keep them"
        )
    if (
        spec.provider_id is not None
        and await Provider.objects.using(db).filter(id=spec.provider_id).first() is None
    ):
        raise MarketNotFound(f"provider {spec.provider_id} does not exist")
    if (
        spec.listing_id is not None
        and await Listing.objects.using(db).filter(id=spec.listing_id).first() is None
    ):
        raise MarketNotFound(f"listing {spec.listing_id} does not exist")
    if (
        spec.customer_org_id is not None
        and await Organization.objects.using(db).filter(id=spec.customer_org_id).first()
        is None
    ):
        raise MarketNotFound(f"organization {spec.customer_org_id} does not exist")
    if spec.take_bps is None:
        unratable = await unratable_under_spread(
            spec, spec.valid_from if spec.valid_from is not None else now, db
        )
        if unratable:
            raise ContractRefused(
                "a spread contract (no take) would govern offers its terms cannot "
                "rate: " + "; ".join(unratable)
            )
    async with db.transaction():
        contract = await Contract.replace(
            {"scope": scope},
            valid_until=None,
            at=spec.valid_from,
            by=by,
            reason="superseded",
            db=db,
            kind=spec.kind,
            provider_id=spec.provider_id,
            listing_id=spec.listing_id,
            customer_org_id=spec.customer_org_id,
            take_bps=spec.take_bps,
            report_deadline=spec.report_deadline,
            take_base=spec.take_base,
            provider_funding_bps=spec.provider_funding_bps,
            platform_funding_bps=spec.platform_funding_bps,
            reserve_bps=spec.reserve_bps,
            honours_bid_cap=spec.honours_bid_cap,
            signed_by=by,
        )
        # Who a sale may be made to, and on what terms, moved: the listing's
        # book, the provider's, or every book (the platform default).
        await book_inputs_moved(
            db,
            listings=() if spec.listing_id is None else (spec.listing_id,),
            providers=() if spec.provider_id is None else (spec.provider_id,),
            every_model=spec.kind is ContractKind.PLATFORM_DEFAULT,
        )
    return contract
