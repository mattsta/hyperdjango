"""FIRM fills: a crossing FIRM bid buys its seats (the design's §6, OB4).

The book job's step (:func:`~services.marketplace.book.step_instrument`)
fills, under the instrument's lock, the FIRM bids its judgement found
crossing — nothing else writes a fill.

**Price–time priority.** Highest ``seat_hour_limit`` first, then the oldest
(the instant it opened — the database's clock at its instrument's lock,
comparable across books where the book's seq is not), then the bid id:
:func:`priority`.

**One priority across a model's capacity books.** The 1 h, 24 h and 168 h
books of one model, mode, tier and currency sell the same deployments'
seats. A book's step plans its own FIRM bids together with the crossing
FIRM bids resting on its sibling books (:class:`FirmBid` with ``sibling``
set): a sibling bid ahead in priority takes its seats in the plan and is
never filled there — its own book's step fills it — so no book's bids take
seats a higher bid on a sibling book is due. A sibling FIRM bid not yet
judged defers the step's fills to the next pass (its priority is not known
yet).

**Allocation** (:func:`plan_fills`, pure, decided before anything is
written). A bid takes its lines in the judge's order (cheapest seat-hour
first, then offer id), at most one reservation per deployment (its cheapest
offer), each up to the seats free there for the whole term — the step's own
book, less what bids before it took this step — until it has its seats. It
fills only when it gets at least its ``min_fill``: ALL OR NOTHING, so a bid
that cannot is passed and the seats stay for the next.

**Locks** (:func:`lock_for_fills`): the instrument's (held by the step),
then every deployment the plans reserve on, ascending
(:data:`~services.marketplace.capacity.CAPACITY_LOCK`), then every
organization's credit lock the step will take, ascending — the one global
order (:mod:`services.marketplace.credit`: instrument → capacity → credit).
``reserve`` takes only its deployment's lock (held already: re-entrant) and
its organization's credit lock (held already); nothing holds a credit lock
and asks for a capacity or an instrument lock. So a fill never waits in a
cycle with a manual reservation, another instrument's fill on a shared
deployment, or a bid verb.

**A fill** (:func:`fill`), in a savepoint: every allocation through
:func:`~services.marketplace.capacity.reserve` at the EXACT seat-hour price
the bid cleared at (the card in force when the reservation starts is
compared exactly — a price moved since the book was computed refuses, never
re-prices), the credit check deferred; then
:func:`~services.marketplace.credit.require_within_limit` once, consuming
the bid's hold (the bills replace it: never counted twice). A refusal rolls
the savepoint back — every reservation of that bid, nothing half bought:

* the credit authority refusing (the organization past its limit — a limit
  lowered under its hold) CANCELS the bid (``credit_exceeded``; its hold
  released by the step);
* no open hold to consume (ended outside the book — the doctor's
  ``book_firm_holds`` names it first) CANCELS the bid (``hold_missing``):
  nothing stands behind it, and nothing is bought;
* a price moved, seats taken since the book was computed, the offer no
  longer sold to the organization, no contract to rate it — the bid stays
  resting and is judged again (the writer that moved it raised the book's
  inputs).

**Caps.** The bid was folded again through its organization's policies
and binding ceilings by the judgement just before, in the same step
transaction under the instrument's lock
(:mod:`services.marketplace.book_judge`); a ceiling lowered after that fold
committed binds from the next step (it raises the organization's routing
generation, which re-folds its bids).

**Who competes.** On a capacity book a size change judges every bid, and
judging one FIRM bid judges them all (:func:`~services.marketplace.book.step_instrument`),
so priority is always over every FIRM bid that may take the seats.

**Planned again after every fill** (:func:`~services.marketplace.book._fill_all`):
the bids behind a fill are allocated again from the seats actually left —
a refused fill's seats and a cancelled bid's go to the next — and a bid the
credit authority cancels gives its credit back at once, before the next
bid of its organization is checked.

**One fill per bid.** A FIRM bid fills once: ``filled`` with the seats
bought and the reservations named, its hold consumed whole. Seats it asked
for beyond what the book held are not left resting.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class, pin_frozen_value
from hyperdjango.locks import locked_key
from hyperdjango.telemetry.metrics import Counter, CounterVec
from services.marketplace.book_judge import CrossLine
from services.marketplace.book_rows import InstrumentInfo
from services.marketplace.capacity import (
    CAPACITY_LOCK,
    CapacityExhausted,
    CapacityRefused,
    PriceMoved,
    ReservationOrder,
    reserve,
)
from services.marketplace.contracts import NoContract
from services.marketplace.credit import (
    CREDIT_NS,
    CreditExceeded,
    CreditNotManaged,
    HoldNotFound,
    require_within_limit,
)
from services.marketplace.models import RestingBid
from services.marketplace.traffic import NoLiveOffer, OfferAccessDenied, UnratableSale

REFUSALS: tuple[type[Exception], ...] = (
    CapacityRefused,
    CapacityExhausted,
    PriceMoved,
    NoContract,
    UnratableSale,
    OfferAccessDenied,
    NoLiveOffer,
)
"""What ``reserve`` refuses a sale with that leaves the bid resting: the book
moved under it since it was computed."""

_REFUSAL_NAMES: frozendict[type[Exception], str] = frozendict(
    {
        CapacityRefused: "capacity_refused",
        CapacityExhausted: "capacity_exhausted",
        PriceMoved: "price_moved",
        NoContract: "no_contract",
        UnratableSale: "unratable_sale",
        OfferAccessDenied: "offer_access_denied",
        NoLiveOffer: "no_live_offer",
    }
)
"""Each refusal's name — the bounded ``reason`` label and what a bid's state
records (never the exception's text, which names offers and amounts)."""


def refusal_name(exc: Exception) -> str:
    """``exc``'s refusal name (its class, or the nearest refusal it derives
    from)."""
    for kind in type(exc).__mro__:
        name = _REFUSAL_NAMES.get(kind)
        if name is not None:
            return name
    raise TypeError(f"{type(exc).__name__} is not a fill refusal")


CREDIT_EXCEEDED = "credit_exceeded"
"""The reason a bid the credit authority refused is cancelled for."""
HOLD_MISSING = "hold_missing"
"""The reason a bid whose hold was ended outside the book is cancelled for."""

REASON_MAX = 200

FIRM_NONREFUNDABLE_HOURS = "MARKETPLACE_BOOK_FIRM_NONREFUNDABLE_HOURS"
"""The setting: the hours at the start of a FIRM fill's reservation that are
kept whatever happens after (the design's §6: capacity taken and returned
costs its first hour) — never below one, whatever manual reservations keep."""

register_setting(
    SettingDefinition(
        name=FIRM_NONREFUNDABLE_HOURS,
        type=int,
        default=1,
        min_value=1,
        max_value=24 * 366,
        description="hours at the start of a FIRM fill's reservation that a "
        "cancel never gives back",
    )
)


class FillResult(Enum):
    """How one bid's fill went."""

    FILLED = "filled"
    CREDIT_EXCEEDED = "credit_exceeded"
    HOLD_MISSING = "hold_missing"
    NOT_MANAGED = "credit_not_managed"
    REFUSED = "refused"


BOOK_FILLS = CounterVec(
    "hyperdjango_marketplace_book_fills_total",
    "FIRM fills the book job attempted, by result (filled; credit_exceeded, "
    "hold_missing: the bid cancelled; refused: the book moved under it, the "
    "bid rests)",
    ["result"],
)
BOOK_FILL_REFUSED = CounterVec(
    "hyperdjango_marketplace_book_fill_refused_total",
    "FIRM fills refused with the bid left resting (the book moved under the "
    "plan), by the refusal's name",
    ["reason"],
)
BOOK_FILLED_SEATS = Counter(
    "hyperdjango_marketplace_book_filled_seats_total",
    "Seats FIRM fills bought",
)


@dataclass(frozen=True, slots=True)
class FirmBid:
    """What priority and allocation read of one crossing FIRM bid."""

    bid_id: int
    org_id: int
    seats: int
    min_fill: int
    seat_hour_limit: Fraction
    opened_at: datetime
    sibling: bool = False
    """Resting on a sibling capacity book: it takes its seats in the plan
    and is filled by its own book's step, never here."""


@dataclass(frozen=True, slots=True)
class Allocation:
    """Seats of one deployment a bid takes, on one offer, at the exact
    seat-hour price it cleared at."""

    offer_id: int
    deployment_id: int
    seats: int
    seat_hour: Fraction


@dataclass(frozen=True, slots=True)
class FillPlan:
    """What one bid buys this step: its allocations, cheapest first."""

    bid_id: int
    org_id: int
    allocations: tuple[Allocation, ...]

    @property
    def seats(self) -> int:
        return sum(a.seats for a in self.allocations)


@dataclass(frozen=True, slots=True)
class FillOutcome:
    """One plan as it went: the result, the reservations it bought (their
    uids, in allocation order) and — refused — why (``refusal``: its name,
    :func:`refusal_name`)."""

    plan: FillPlan
    result: FillResult
    reservations: tuple[str, ...] = ()
    reason: str = ""
    refusal: str = ""


def firm_bid(bid: RestingBid, *, sibling: bool = False) -> FirmBid:
    """``bid``'s terms as priority and allocation read them."""
    if bid.seats is None or bid.seat_hour_limit is None:
        raise ValueError(f"bid {bid.uid} is not a capacity bid")
    return FirmBid(
        bid.id,
        bid.org_id,
        bid.seats,
        bid.seats if bid.min_fill is None else bid.min_fill,
        Fraction(bid.seat_hour_limit),
        bid.valid_from,
        sibling,
    )


def priority(bids: Iterable[FirmBid]) -> list[FirmBid]:
    """``bids`` in price–time priority: highest limit, then oldest, then id."""
    return sorted(bids, key=lambda b: (-b.seat_hour_limit, b.opened_at, b.bid_id))


def plan_fills(
    bids: Iterable[FirmBid],
    lines: Mapping[int, Sequence[CrossLine]],
    free: Mapping[int, int],
) -> list[FillPlan]:
    """Allocate the seats ``free`` per deployment to ``bids`` in priority
    order over each bid's crossing ``lines`` (module docstring). Pure."""
    left = dict(free)
    plans: list[FillPlan] = []
    for bid in priority(bids):
        wanted = bid.seats
        taken: dict[int, int] = {}
        allocations: list[Allocation] = []
        for line in lines.get(bid.bid_id, ()):
            deployment = line.deployment_id
            if (
                wanted == 0
                or deployment is None
                or line.seat_hour is None
                or deployment in taken
                or line.seat_hour > bid.seat_hour_limit
            ):
                continue
            seats = min(left.get(deployment, 0), wanted)
            if seats <= 0:
                continue
            taken[deployment] = seats
            allocations.append(
                Allocation(line.offer_id, deployment, seats, line.seat_hour)
            )
            wanted -= seats
        if bid.seats - wanted < bid.min_fill:
            continue
        for deployment, seats in taken.items():
            left[deployment] -= seats
        plans.append(FillPlan(bid.bid_id, bid.org_id, tuple(allocations)))
    return plans


async def lock_for_fills(
    deployments: Iterable[int],
    orgs: Iterable[int],
    currency: str,
    db: Database,
) -> None:
    """Take, in the caller's transaction (the instrument's lock held), every
    deployment lock in ``deployments`` — every deployment a crossing FIRM
    bid's lines name, so a plan made again after a refused fill finds its
    seats' locks held — ascending, then the credit lock of every organization
    in ``orgs``, ascending (module docstring)."""
    for deployment in sorted(set(deployments)):
        await locked_key(db, CAPACITY_LOCK, deployment)
    for org in sorted(set(orgs)):
        await locked_key(db, CREDIT_NS, org, currency)


async def fill(
    plan: FillPlan,
    bid: RestingBid,
    hold_ref: str,
    info: InstrumentInfo,
    db: Database,
) -> FillOutcome:
    """Buy ``plan`` for ``bid`` in a savepoint of the step's transaction, its
    locks taken (:func:`lock_for_fills`) — module docstring."""
    what = f"bid {bid.uid}"
    try:
        async with db.transaction():
            bought: list[str] = []
            for allocation in plan.allocations:
                view = await reserve(
                    ReservationOrder(
                        info.model,
                        info.tier,
                        allocation.offer_id,
                        allocation.seats,
                        info.term_hours,
                        mode=info.mode,
                        currency=info.currency,
                        seat_hour_price=allocation.seat_hour,
                    ),
                    org_id=bid.org_id,
                    user_id=bid.user_id,
                    db=db,
                    check_credit=False,
                    # The book step raises the book's inputs once, as its
                    # last statement before mkt-book: a raise here would hold
                    # the market-wide counter row for the rest of the step.
                    raise_inputs=False,
                    kept_hours=int(get_setting(FIRM_NONREFUNDABLE_HOURS)),
                )
                bought.append(view.reservation.uid)
            checked = await require_within_limit(
                bid.org_id, info.currency, db, what=what, consuming=hold_ref
            )
            if checked is None:
                # A FIRM bid needed a credit line to open; its organization
                # has none in force now (the operator ended it): nothing is
                # bought unchecked.
                raise CreditNotManaged(
                    f"{what}: organization {bid.org_id} has no credit line in "
                    f"{info.currency} now"
                )
    except CreditExceeded:
        BOOK_FILLS.inc_tuple((FillResult.CREDIT_EXCEEDED.value,))
        return FillOutcome(plan, FillResult.CREDIT_EXCEEDED, (), CREDIT_EXCEEDED)
    except HoldNotFound:
        BOOK_FILLS.inc_tuple((FillResult.HOLD_MISSING.value,))
        return FillOutcome(plan, FillResult.HOLD_MISSING, (), HOLD_MISSING)
    except CreditNotManaged:
        BOOK_FILLS.inc_tuple((FillResult.NOT_MANAGED.value,))
        return FillOutcome(
            plan, FillResult.NOT_MANAGED, (), FillResult.NOT_MANAGED.value
        )
    except REFUSALS as exc:
        refusal = refusal_name(exc)
        BOOK_FILLS.inc_tuple((FillResult.REFUSED.value,))
        BOOK_FILL_REFUSED.inc_tuple((refusal,))
        return FillOutcome(plan, FillResult.REFUSED, (), str(exc)[:REASON_MAX], refusal)
    BOOK_FILLS.inc_tuple((FillResult.FILLED.value,))
    BOOK_FILLED_SEATS.inc(plan.seats)
    return FillOutcome(plan, FillResult.FILLED, tuple(bought))


for _cls in (FirmBid, Allocation, FillPlan, FillOutcome):
    pin_class(_cls)
for _member in FillResult:
    pin_frozen_value(_member)
