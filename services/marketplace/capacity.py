"""Reserved concurrency: a deployment's declared capacity sold as inventory.

A provider declares how many requests a deployment serves at once
(:func:`declare_capacity`); that many :class:`~services.marketplace.models.CapacitySeat`
rows exist, and the declaration only grows. A customer RESERVES seats of it on
an offer in a mode that sells reserved capacity (``requires_reservation``) for
a term of whole hours (:func:`reserve`): one transaction, under the
deployment's lock, that

* finds that many seats no reservation holds for any instant of the term —
  refused (:class:`CapacityExhausted`, 409) when fewer are free;
* opens the :class:`~services.marketplace.models.Reservation` (a frozen
  interval ledger keyed by itself: an organization may hold several on one
  offer, their seats summed) and one
  :class:`~services.marketplace.models.ReservedSeat` interval per seat — the
  database holds each seat to one reservation at an instant (the exclusion
  constraint), so the seats reserved at any instant can never exceed the
  seats the deployment declared, whoever writes the table;
* bills it: the card in force on the offer prices ``seat_hours`` (a rate card
  line — a price the provider published, never a surcharge on tokens), and
  the rater writes the three-party lines of seats × hours under the contract
  in force, balanced (:func:`services.marketplace.rating.rate_reservation`).

The reservation IS the organization's quota grant on that offer: its seats
are how many of its requests may be in flight there
(:mod:`services.marketplace.quotas`), and a request in a reserved mode is
routed only to an offer the organization holds a reservation on
(:class:`~services.marketplace.traffic.NotReserved`, 403, otherwise).

Health samples (in-flight, queue depth, latency per deployment) are not read
here: the inventory is what the provider DECLARED and sold, and a sale must not
move with a sampled load. They belong to the router's choice between
deployments, which this service does not make yet.

Usage:
    await declare_capacity(provider, deployment_id, 8, db=db)
    view = await reserve(ReservationOrder(model, "standard", offer_id, 2, 24),
                         org_id=org_id, user_id=uid, db=db)
"""

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.accrual import Window
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Count
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.native import token_hex
from hyperdjango.pricing import quantity
from hyperdjango.types import JSONValue
from hyperdjango.units import InexactQuantity, decimal_of_fraction, unit_of
from hyperdjango.write_authority import authority_objects
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.contracts import NoContract
from services.marketplace.credit import CreditExceeded, require_within_limit
from services.marketplace.market import (
    SEAT_HOUR_UNIT,
    SEAT_HOURS,
    MarketNotFound,
    QuoteLine,
    billing_currency,
    catalog_model,
    fulfillment_mode,
    quote_offers,
    service_tier,
)
from services.marketplace.models import (
    CapacitySeat,
    CatalogModel,
    Contract,
    Deployment,
    FulfillmentMode,
    LedgerAccount,
    LedgerSide,
    Listing,
    PriceParty,
    Provider,
    RateCardPrice,
    Reservation,
    ReservationEntry,
    ReservedSeat,
    ServiceTier,
)
from services.marketplace.observability import (
    RESERVATIONS,
    ReservationResult,
)
from services.marketplace.rating import (
    rate_reservation,
    reservation_net,
    reverse_reservation,
)
from services.marketplace.traffic import (
    OfferAccessDenied,
    UnratableSale,
    buyer_for,
    contract_for_sale,
    nothing_on_sale,
)

CAPACITY_LOCK = "mkt_capacity"
"""The name a deployment's capacity is locked under — every declaration and
every reservation of it takes the same one."""

MAX_SEATS = 1024
"""The most seats one deployment declares, and one reservation holds."""

MAX_TERM_HOURS = 24 * 366
"""The longest term one reservation is bought for."""

RESERVATION_UID_PREFIX = "rsv_"

_THIS = sys.modules[__name__]
"""This module, as the writer of seats, reservations and reserved seats."""


class CapacityRefused(ValueError):
    """A declaration or a reservation that cannot be made as stated."""


class CapacityExhausted(LookupError):
    """Fewer seats of the deployment are free for the whole term than asked:
    reservations never oversubscribe what a deployment declared."""


class PriceMoved(ValueError):
    """The seat-hour price in force when the reservation starts is not the
    one the caller asserted: nothing is bought at a price nobody agreed to."""


register_exception_status(CapacityRefused, 400, safe_detail=True)
register_exception_status(CapacityExhausted, 409, safe_detail=True)
register_exception_status(PriceMoved, 409, safe_detail=True)

NONREFUNDABLE_HOURS = "MARKETPLACE_RESERVATION_NONREFUNDABLE_HOURS"
"""The setting: how many hours at the start of a reservation are kept
whatever happens after — a cancel gives back only the unused share of the
term after them (the fill-and-cancel defence: seats held briefly are paid
for). Read at PURCHASE and stored on the reservation
(``non_refundable_until``), so a reservation keeps the terms it was bought
under."""

register_setting(
    SettingDefinition(
        name=NONREFUNDABLE_HOURS,
        type=int,
        default=1,
        min_value=0,
        max_value=MAX_TERM_HOURS,
        description="hours at the start of a reservation a cancel does not "
        "give back (stored on each reservation at purchase)",
    )
)


def price_text(value: Fraction) -> str:
    """A price as the one exact text it has: its decimal when it
    terminates, else ``numerator/denominator`` (a seat-hour of a card priced
    per three hours, say)."""
    try:
        return str(decimal_of_fraction(value, "price"))
    except InexactQuantity:
        return f"{value.numerator}/{value.denominator}"


def receivable_of(lines: Sequence[ReservationEntry]) -> Fraction:
    """What a reservation's bill (``lines``) leaves on the customer's
    receivable, exact."""
    return sum(
        (
            Fraction(e.amount) if e.side is LedgerSide.DEBIT else -Fraction(e.amount)
            for e in lines
            if e.account is LedgerAccount.CUSTOMER_RECEIVABLE
        ),
        Fraction(0),
    )


def billed_within(billed: Fraction, seats: int, hours: int, price: Fraction) -> bool:
    """Whether ``billed`` (a bill's receivable) is at most ``seats × hours ×
    price`` — the most a buyer who asserted ``price`` per seat-hour pays,
    whatever granularity or minimum the card applies."""
    return billed <= seats * hours * price


def per_seat_hour(amount: Decimal, per: Decimal, unit: str) -> Fraction:
    """``amount`` per ``per`` of ``unit`` as the price of one seat held one
    hour, exact — a repeating fraction when the card's ``per`` makes one."""
    hours = Fraction(per) * unit_of(unit).factor / unit_of(SEAT_HOUR_UNIT).factor
    return Fraction(amount) / hours


def seat_hour_price(row: RateCardPrice) -> Fraction:
    """A ``seat_hours`` row's price for one seat held one hour, exact."""
    return per_seat_hour(row.amount, row.per, row.unit)


# ── The provider's declaration ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CapacityView:
    """A deployment's inventory at an instant: seats declared, and how many a
    reservation holds then."""

    deployment_id: int
    seats: int
    reserved: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "deployment_id": self.deployment_id,
            "seats": self.seats,
            "reserved": self.reserved,
            "free": self.seats - self.reserved,
        }


async def owned_deployment(
    provider: Provider, deployment_id: int, db: Database
) -> Deployment:
    """``deployment_id``, when it runs one of ``provider``'s listings —
    otherwise the 404 of a deployment that does not exist, whether it does
    not or runs another provider's listing (deployment ids are sequential;
    telling the two apart would enumerate competitors' capacity)."""
    deployment = await Deployment.objects.using(db).filter(id=deployment_id).first()
    listing = (
        None
        if deployment is None
        else await Listing.objects.using(db).filter(id=deployment.listing_id).first()
    )
    if deployment is None or listing is None or listing.provider_id != provider.id:
        raise MarketNotFound(f"deployment {deployment_id} does not exist")
    return deployment


async def capacity_view(deployment_id: int, at: datetime, db: Database) -> CapacityView:
    seats = (
        await CapacitySeat.objects.using(db).filter(deployment_id=deployment_id).count()
    )
    reserved = (
        await ReservedSeat.objects.using(db)
        .filter(deployment_id=deployment_id)
        .current(at)
        .count()
    )
    return CapacityView(deployment_id, seats, reserved)


async def capacity_views(
    deployment_ids: Sequence[int], at: datetime, db: Database
) -> dict[int, CapacityView]:
    """Every deployment's inventory at ``at`` in two grouped reads (seats
    declared, seats reserved then), whatever the number of deployments — a
    provider's page reads them all at once, never one query each."""
    if not deployment_ids:
        return {}
    ids = sorted(set(deployment_ids))
    seats = {
        row["deployment_id"]: int(row["n"])
        for row in await CapacitySeat.objects.using(db)
        .filter(deployment_id__in=ids)
        .values("deployment_id")
        .annotate(n=Count("id"))
        .all()
    }
    reserved = {
        row["deployment_id"]: int(row["n"])
        for row in await ReservedSeat.objects.using(db)
        .filter(deployment_id__in=ids)
        .current(at)
        .values("deployment_id")
        .annotate(n=Count("id"))
        .all()
    }
    return {d: CapacityView(d, seats.get(d, 0), reserved.get(d, 0)) for d in ids}


async def declare_capacity(
    provider: Provider, deployment_id: int, seats: int, *, db: Database
) -> CapacityView:
    """Declare that ``deployment_id`` serves ``seats`` requests at once — the
    provider's verb. The inventory only grows (a seat sold is never taken
    back from under its reservation): a smaller number than declared is
    refused (400), the same number does nothing."""
    if not 0 < seats <= MAX_SEATS:
        raise CapacityRefused(f"a deployment declares 1 to {MAX_SEATS} seats")
    deployment = await owned_deployment(provider, deployment_id, db)
    async with db.transaction():
        await locked_key(db, CAPACITY_LOCK, deployment.id)
        held = (
            await CapacitySeat.objects.using(db)
            .filter(deployment_id=deployment.id)
            .count()
        )
        if seats < held:
            raise CapacityRefused(
                f"deployment {deployment.id} declared {held} seats; capacity only "
                "grows (a smaller deployment is a new deployment)"
            )
        if seats > held:
            await (
                authority_objects(CapacitySeat, _THIS)
                .using(db)
                .bulk_create(
                    [
                        CapacitySeat(deployment_id=deployment.id, seat_no=n)
                        for n in range(held, seats)
                    ]
                )
            )
            await book_inputs_moved(db, deployments=(deployment.id,))
    logger.info(
        "marketplace: deployment {deployment} of provider {provider} declares {seats} "
        "seats",
        deployment=deployment.id,
        provider=provider.slug,
        seats=seats,
    )
    return await capacity_view(deployment.id, utc_now(), db)


# ── The customer's reservation ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ReservationOrder:
    """A reservation as the customer asks for it: the offer it reserves on
    (found in the catalog key the offer is sold under), how many seats, for
    how many whole hours from now, billed in ``currency``."""

    model: str
    tier: str
    offer_id: int
    seats: int
    hours: int
    mode: str = "reserved"
    currency: str = "USD"
    seat_hour_price: Fraction | None = None
    """The customer's price for one seat-hour the caller asserts (``None``:
    the price in force), exact: compared with the card in force when the
    reservation starts — a fill of a bid asserts the price it cleared at,
    which a card priced per three hours makes a repeating fraction."""


@dataclass(frozen=True, slots=True)
class ReservationView:
    """A reservation, its seats and its lines on the customer's receivable."""

    reservation: Reservation
    lines: tuple[ReservationEntry, ...]

    def to_json(self) -> dict[str, JSONValue]:
        r = self.reservation
        return {
            "id": r.uid,
            "offer_id": r.offer_id,
            "deployment_id": r.deployment_id,
            "seats": r.seats,
            "valid_from": r.valid_from.isoformat(),
            "valid_until": None if r.valid_until is None else r.valid_until.isoformat(),
            # Set when it was cancelled: its term was cut short at
            # valid_until, and the unused share of its bill reversed.
            "ended_at": None if r.ended_at is None else r.ended_at.isoformat(),
            "reason": r.reason,
            "rate_card_id": r.rate_card_id,
            "contract_id": r.contract_id,
            "currency": r.currency,
            "lines": [
                {
                    "metric_code": e.metric_code,
                    "quantity": str(quantity(e.quantity)),
                    "unit_price": str(quantity(e.unit_price)),
                    "amount": str(quantity(e.amount)),
                    "account": e.account.value,
                    "side": e.side.value,
                }
                for e in self.lines
            ],
            "billed": str(quantity(reservation_net(self.lines))),
        }


def new_reservation_uid() -> str:
    return RESERVATION_UID_PREFIX + token_hex(16)


async def free_seats(
    deployment_id: int, start: datetime, end: datetime, db: Database
) -> list[CapacitySeat]:
    """The deployment's seats no reservation holds for any instant of
    ``[start, end)``, lowest number first."""
    seats = (
        await CapacitySeat.objects.using(db)
        .filter(deployment_id=deployment_id)
        .order_by("seat_no")
        .all()
    )
    if not seats:
        return []
    taken = {
        row["seat_id"]
        for row in await ReservedSeat.objects.using(db)
        .filter(deployment_id=deployment_id)
        .overlapping(start, end)
        .values("seat_id")
        .all()
    }
    return [seat for seat in seats if seat.id not in taken]


async def _offer_line(
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    offer_id: int,
    org_id: int,
    currency: str,
    at: datetime,
    what: str,
    db: Database,
) -> QuoteLine:
    """``offer_id``'s line in the quote ``org_id`` would get at ``at`` — or
    the accept's own refusal (409 not on sale, 403 access with reasons)."""
    quote = await quote_offers(
        model,
        mode,
        tier,
        at,
        tokens_in=0,
        tokens_out=0,
        customer_org_id=org_id,
        currency=currency,
        attributes={},
        db=db,
    )
    line = next((ln for ln in quote.lines if ln.offer_id == offer_id), None)
    if line is None:
        buyer = await buyer_for(org_id, (), (quote,), db)
        refusal = await nothing_on_sale(buyer, quote, what, db)
        _counted(
            ReservationResult.ACCESS_DENIED
            if isinstance(refusal, OfferAccessDenied)
            else ReservationResult.NO_OFFER
        )
        raise refusal
    return line


async def seat_sale_terms(
    line: QuoteLine, org_id: int, at: datetime, what: str, db: Database
) -> Contract:
    """The contract seats on ``line`` are sold to ``org_id`` under at ``at``
    — the one test of whether a reservation there can be rated, which
    :func:`reserve` applies and the book's judge applies to every capacity
    line it keeps (a crossing FIRM bid is one its fill can buy). Refused as
    the sale would be: :class:`~services.marketplace.contracts.NoContract`
    with no contract in force, :class:`UnratableSale` when the contract
    cannot rate the card, or spread pricing meets a card with no provider
    seat price."""
    contract = await contract_for_sale(line, org_id, at, what, db)
    if (
        contract.take_bps is None
        and line.card.base.row(PriceParty.PROVIDER, SEAT_HOURS) is None
    ):
        raise UnratableSale(
            f"{what} cannot be rated under the terms in force (spread "
            f"pricing): its card states no provider price for {SEAT_HOURS}"
        )
    return contract


def _counted(result: ReservationResult) -> None:
    RESERVATIONS.inc_tuple((result.value,))


async def reserve(
    order: ReservationOrder,
    *,
    org_id: int,
    user_id: int | None,
    db: Database,
    check_credit: bool = True,
    raise_inputs: bool = True,
    kept_hours: int | None = None,
) -> ReservationView:
    """Reserve ``order.seats`` of the offer's deployment for
    ``order.hours`` from now, billed on the offer's card (module docstring).

    Refused as :class:`CapacityRefused` (400) for a mode that sells no
    reserved capacity, a count or term out of bounds, an offer with no
    deployment or no seat price; as the accept refuses (409 not on sale, 403
    access with reason codes) for an offer this organization may not buy;
    409 with no contract or one that cannot rate the seats; and
    :class:`CapacityExhausted` (409) when the deployment has too few seats
    free for the whole term. An organization may hold several reservations
    on one offer at once (their seats summed)."""
    if not 0 < order.seats <= MAX_SEATS:
        raise CapacityRefused(f"a reservation holds 1 to {MAX_SEATS} seats")
    if not 0 < order.hours <= MAX_TERM_HOURS:
        raise CapacityRefused(f"a reservation's term is 1 to {MAX_TERM_HOURS} hours")
    model = await catalog_model(order.model, db)
    mode = await fulfillment_mode(order.mode, db)
    tier = await service_tier(order.tier, db)
    if not mode.requires_reservation:
        raise CapacityRefused(f"mode {mode.code} sells no reserved capacity")
    currency = billing_currency(order.currency)
    what = f"offer {order.offer_id} ({model.slug} {mode.code}/{tier.code})"
    # Where the offer stands now — which deployment to lock. The sale itself
    # is quoted again under that lock, at the instant it was granted.
    located = await _offer_line(
        model, mode, tier, order.offer_id, org_id, currency, utc_now(), what, db
    )
    if located.deployment_id is None:
        _counted(ReservationResult.REFUSED)
        raise CapacityRefused(f"{what} names no deployment to reserve on")

    async with db.transaction():
        # The term starts at the platform's clock read once this reservation
        # holds the deployment: the clock a reservation is judged by (an
        # accept reads the reservations in force at its utc_now(), a
        # deployment's page the seats reserved at utc_now()).
        await locked_key(db, CAPACITY_LOCK, located.deployment_id)
        at = utc_now()
        end = at + timedelta(hours=order.hours)
        line = await _offer_line(
            model, mode, tier, order.offer_id, org_id, currency, at, what, db
        )
        if line.deployment_id != located.deployment_id:
            _counted(ReservationResult.REFUSED)
            raise CapacityRefused(
                f"{what} moved to another deployment while it was being reserved"
            )
        customer_seat = line.card.base.row(PriceParty.CUSTOMER, SEAT_HOURS)
        if customer_seat is None:
            _counted(ReservationResult.REFUSED)
            raise CapacityRefused(f"{what}: its card prices no {SEAT_HOURS}")
        if order.seat_hour_price is not None:
            in_force = seat_hour_price(customer_seat)
            if in_force != order.seat_hour_price:
                _counted(ReservationResult.PRICE_MOVED)
                raise PriceMoved(
                    f"{what}: a seat-hour is {price_text(in_force)} "
                    f"{line.card.card.currency} now, not the "
                    f"{price_text(order.seat_hour_price)} asserted"
                )
        provider_org = (
            await Provider.objects.using(db)
            .filter(id=line.provider_id)
            .values_list("org_id", flat=True)
            .first()
        )
        try:
            contract = await seat_sale_terms(line, org_id, at, what, db)
        except NoContract, UnratableSale:
            _counted(ReservationResult.UNRATABLE)
            raise
        free = await free_seats(line.deployment_id, at, end, db)
        if len(free) < order.seats:
            _counted(ReservationResult.CAPACITY_EXHAUSTED)
            raise CapacityExhausted(
                f"deployment {line.deployment_id} has {len(free)} seat(s) free for "
                f"[{at.isoformat()}, {end.isoformat()}); {order.seats} asked"
            )
        # The hours kept whatever happens after: the caller's terms (a FIRM
        # fill's own setting), else the reservations' setting.
        if kept_hours is None:
            kept_hours = int(get_setting(NONREFUNDABLE_HOURS))
        reservation = await Reservation.open(
            {"uid": new_reservation_uid()},
            valid_from=at,
            valid_until=end,
            db=db,
            org_id=org_id,
            offer_id=line.offer_id,
            non_refundable_until=min(end, at + timedelta(hours=kept_hours)),
            deployment_id=line.deployment_id,
            listing_id=line.listing_id,
            provider_id=line.provider_id,
            provider_org_id=provider_org,
            seats=order.seats,
            rate_card_id=line.card.card.id,
            contract_id=contract.id,
            currency=line.card.card.currency,
            bought_by=user_id,
        )
        await (
            authority_objects(ReservedSeat, _THIS)
            .using(db)
            .bulk_create(
                [
                    ReservedSeat(
                        seat_id=seat.id,
                        deployment_id=line.deployment_id,
                        reservation_id=reservation.id,
                        valid_from=at,
                        valid_until=end,
                    )
                    for seat in free[: order.seats]
                ]
            )
        )
        lines = await rate_reservation(reservation, line.card, contract, db)
        if order.seat_hour_price is not None and not billed_within(
            receivable_of(lines), order.seats, order.hours, order.seat_hour_price
        ):
            # The card's granularity or minimum bills more than the price
            # asserted: the buyer never pays more than it agreed to.
            _counted(ReservationResult.PRICE_MOVED)
            raise PriceMoved(
                f"{what}: billed more than {order.seats} × {order.hours} h × the "
                f"{price_text(order.seat_hour_price)} asserted"
            )
        # The bill is on the receivable now: a credit-managed organization
        # past its limit with it is refused, the whole purchase rolled back.
        # The credit lock is the LAST lock (credit's module docstring): a
        # purchase making several reservations defers the check and makes it
        # once after every capacity lock (check_credit=False).
        if check_credit:
            try:
                await require_within_limit(org_id, reservation.currency, db, what=what)
            except CreditExceeded:
                _counted(ReservationResult.CREDIT_EXCEEDED)
                raise
        # The raise is the transaction's last statement (the counter row is
        # market-wide). A caller that reserves inside a longer transaction —
        # the book's fill — passes raise_inputs=False and raises once itself,
        # after its own last write (the gate holds it to that).
        if raise_inputs:
            await book_inputs_moved(db, deployments=(line.deployment_id,))
    _counted(ReservationResult.RESERVED)
    logger.info(
        "marketplace: organization {org} reserved {seats} seat(s) of deployment "
        "{deployment} on offer {offer} for {hours} h ({uid})",
        org=org_id,
        seats=order.seats,
        deployment=line.deployment_id,
        offer=line.offer_id,
        hours=order.hours,
        uid=reservation.uid,
    )
    return ReservationView(reservation, tuple(lines))


class ReservationClosed(ValueError):
    """A reservation that is not in force to cancel: its term ended, or it
    was cancelled already."""


register_exception_status(ReservationClosed, 409, safe_detail=True)


def unused_share(reservation: Reservation, at: datetime) -> Fraction:
    """The share of ``reservation``'s term not yet run at ``at`` — exact, by
    the platform's accrual window (the term's microseconds, accrued
    continuously): ``1`` before it starts, ``0`` once it has ended."""
    if reservation.valid_until is None:
        raise CapacityRefused(f"reservation {reservation.uid} has no end to prorate by")
    term = Window(reservation.valid_from, reservation.valid_until)
    return 1 - term.progress(at)


async def cancel_reservation(
    uid: str, *, org_id: int, by: int | None, reason: str, db: Database
) -> ReservationView:
    """Cancel ``org_id``'s reservation ``uid`` now: its seats go back to the
    deployment's inventory from now, the reservation (the organization's
    paid concurrency on the offer) ends now, and the unused share of its term
    is given back — every line of its bill reversed at that exact share
    (:func:`services.marketplace.rating.reverse_reservation`, the platform's
    accrual window for the share), balanced, posted in the period open now.
    What ran is kept: the customer paid for the seats it held.

    One transaction under the deployment's capacity lock (the lock every
    reservation of it takes). 404 for a reservation that is not the
    organization's; 409 for one whose term has ended or that was cancelled
    already."""
    found = await Reservation.objects.using(db).filter(uid=uid, org_id=org_id).first()
    if found is None:
        raise MarketNotFound(f"reservation {uid} does not exist")
    async with db.transaction():
        await locked_key(db, CAPACITY_LOCK, found.deployment_id)
        now = utc_now()
        reservation = await Reservation.objects.using(db).filter(id=found.id).first()
        if reservation is None or reservation.ended_at is not None:
            raise ReservationClosed(f"reservation {uid} was cancelled already")
        if reservation.valid_until is not None and reservation.valid_until <= now:
            raise ReservationClosed(f"reservation {uid}'s term has ended")
        # The hours kept at purchase stay kept: only the term after them,
        # and after now, is given back.
        kept = reservation.non_refundable_until or reservation.valid_from
        share = unused_share(reservation, max(now, kept))
        at = max(now, reservation.valid_from)
        seats = (
            await ReservedSeat.objects.using(db)
            .filter(reservation_id=reservation.id)
            .values_list("seat_id", flat=True)
            .all()
        )
        for seat_id in seats:
            await ReservedSeat.close(
                {"seat_id": seat_id}, at=at, by=by, reason=reason, db=db
            )
        ended = await Reservation.close(
            {"uid": reservation.uid},
            at=at,
            by=by,
            reason=reason,
            db=db,
        )
        if ended is None:
            raise ReservationClosed(f"reservation {uid} is not in force")
        if share > 0:
            await reverse_reservation(ended, share, db)
        await book_inputs_moved(db, deployments=(reservation.deployment_id,))
    _counted(ReservationResult.CANCELLED)
    logger.info(
        "marketplace: organization {org} cancelled reservation {uid}: {share} of "
        "its term given back ({reason})",
        org=org_id,
        uid=uid,
        share=str(share),
        reason=reason,
    )
    return (await reservation_views([ended], db, org_id))[0]


async def reservation_views(
    reservations: Sequence[Reservation], db: Database, org_id: int
) -> list[ReservationView]:
    """``reservations`` with their lines on ``org_id``'s receivable."""
    if not reservations:
        return []
    entries = (
        await ReservationEntry.objects.using(db)
        .filter(
            reservation_id__in=[r.id for r in reservations],
            account=LedgerAccount.CUSTOMER_RECEIVABLE,
            party_org_id=org_id,
        )
        .order_by("id")
        .all()
    )
    by: dict[int, list[ReservationEntry]] = {}
    for entry in entries:
        by.setdefault(entry.reservation_id, []).append(entry)
    return [ReservationView(r, tuple(by.get(r.id, ()))) for r in reservations]


async def org_reservations(org_id: int, db: Database) -> list[ReservationView]:
    """Organization ``org_id``'s reservations, newest first."""
    rows = (
        await Reservation.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(50)
        .all()
    )
    return await reservation_views(rows, db, org_id)


# ── The inventory's invariant, read back ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class InventoryFinding:
    """A breach of the inventory's invariant: what, and where."""

    what: str


async def inventory_findings(at: datetime, db: Database) -> list[InventoryFinding]:
    """Every way the reserved seats in force or to come fail the inventory
    rule — a seat held twice at one instant, a seat of another deployment
    than its reservation's, a reservation holding another number of seats
    than it bought. The database refuses the first two whoever writes (the
    exclusion constraint, the verb's lock); the doctor asserts they never
    happened."""
    held = (
        await ReservedSeat.objects.using(db)
        .overlapping(at, None)
        .order_by("seat_id", "valid_from")
        .all()
    )
    findings: list[InventoryFinding] = []
    by_seat: dict[int, list[ReservedSeat]] = {}
    for row in held:
        by_seat.setdefault(row.seat_id, []).append(row)
    for seat_id, rows in by_seat.items():
        for earlier, later in zip(rows, rows[1:], strict=False):
            if earlier.valid_until is None or earlier.valid_until > later.valid_from:
                findings.append(
                    InventoryFinding(
                        f"seat {seat_id} is held by reservations "
                        f"{earlier.reservation_id} and {later.reservation_id} at once"
                    )
                )
    if not held:
        return findings
    seats = {
        s.id: s
        for s in await CapacitySeat.objects.using(db)
        .filter(id__in=sorted(by_seat))
        .all()
    }
    reservation_ids = sorted({row.reservation_id for row in held})
    reservations = {
        r.id: r
        for r in await Reservation.objects.using(db)
        .filter(id__in=reservation_ids)
        .all()
    }
    counts: dict[int, int] = {}
    for row in held:
        counts[row.reservation_id] = counts.get(row.reservation_id, 0) + 1
        seat = seats.get(row.seat_id)
        reservation = reservations.get(row.reservation_id)
        if seat is None or reservation is None:
            continue
        if seat.deployment_id != reservation.deployment_id or (
            row.deployment_id != reservation.deployment_id
        ):
            findings.append(
                InventoryFinding(
                    f"reservation {reservation.uid} holds seat {seat.id} of "
                    f"deployment {seat.deployment_id}, not its own "
                    f"{reservation.deployment_id}"
                )
            )
    for reservation_id, count in counts.items():
        reservation = reservations.get(reservation_id)
        if reservation is not None and count != reservation.seats:
            findings.append(
                InventoryFinding(
                    f"reservation {reservation.uid} bought {reservation.seats} "
                    f"seat(s) and holds {count}"
                )
            )
    return findings
