"""The order book's rows, and everything about them that is pure.

What one instrument's book holds (:class:`BookRows`): per offer on sale its
ask (:class:`AskRow` — the exact card or spot prices per metric, each also
as a whole number of the instrument's ticks, rounded UP), for a CAPACITY
instrument per deployment the seats free for the whole term
(:class:`SizeRow` — the size belongs to the deployment, listed once, never
per offer: offers sharing a deployment share its seats), and per resting
bid what depth, the cross prefilter and replay read of it (:class:`BidRow`
— its levels on the grid, its per-request cap, its quantity, its state
and its last judgement).

Bids are not diffed: their events are written as they happen (the bid
verbs, the job's judgement), each carrying the bid's row as it now stands,
and :func:`replay` folds them like any other; a bid's expiry is derived from
its ``valid_until`` (:meth:`BookRows.live_at`).

How the book moves: :func:`diff_rows` turns the book before and after a
recompute into :class:`BookChange` values (each becomes one
:class:`~services.marketplace.models.BookEvent` carrying the whole row as it
now stands, exact), and :func:`replay` folds changes over a starting book —
so the event log alone rebuilds any snapshot.

**The tick grid.** An instrument's tick is fixed at its creation. An ask is
displayed as ``ceil(ask / tick)`` ticks; a bid (OB2) must be a whole number
of ticks, refused by name otherwise (:func:`bid_ticks`). Then
``ask_ticks ≤ bid_ticks ⇔ ask ≤ bid`` (:func:`crosses`): for a whole ``b``,
``ceil(x) ≤ b ⇔ x ≤ b`` — the integer comparison decides exactly what the
exact one would. Display only: whatever moves money reads the exact ask
(:attr:`MetricAsk.amount`).

A leaf: the models and the platform's types only, no database.
"""

import math
from bisect import insort
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from hyperdjango.immortal import immortal, pin_class
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime
from services.marketplace.models import (
    BID_EVENT_KINDS,
    BID_LEAVING_KINDS,
    BidKind,
    BidState,
    BookEventKind,
    InstrumentClass,
)

BOOK_NS = "mkt_book"
"""The lock namespace: ``locked_key(db, BOOK_NS, instrument_id)`` orders every
writer of one instrument's book (the book job, the bid verbs, the watch
verbs). Here, in the leaf, so each writer names the one namespace."""


class OffGrid(ValueError):
    """A price that is not a whole number of the instrument's ticks."""


def ask_ticks(price: Fraction, tick: Decimal) -> int:
    """``price`` (per canonical unit, or per seat-hour) on the grid of
    ``tick``, rounded UP — the displayed ask."""
    if price < 0:
        raise ValueError(f"an ask is not negative, got {price}")
    return math.ceil(price / Fraction(tick))


def bid_ticks(price: Fraction, tick: Decimal) -> int:
    """``price`` as a whole number of ticks — refused by name when it is not
    on the grid (a bid is stated on the grid, never rounded)."""
    ticks = price / Fraction(tick)
    if ticks.denominator != 1 or ticks < 0:
        raise OffGrid(f"{price} is not a whole number of ticks of {tick}")
    return ticks.numerator


def crosses(ask: int, bid: int) -> bool:
    """Whether a displayed ask (ticks, rounded up) is at or under a bid
    (ticks, on the grid) — exactly when the exact ask is at or under the
    bid (module docstring)."""
    return ask <= bid


def price_of(ticks: int, tick: Decimal) -> Decimal:
    """A number of ticks as the price it displays — exact."""
    return tick * ticks


# ── Rows ─────────────────────────────────────────────────────────────────────


def _text(amount: Decimal) -> str:
    """``amount`` as the text ``Decimal`` reads back as the same decimal —
    its digits AND its exponent (``format(…, "f")`` wrote ``1E+30`` as
    thirty-one digits, which read back with another exponent)."""
    return str(amount)


@dataclass(frozen=True, slots=True)
class MetricAsk:
    """One metric's ask on one offer: ``amount`` per ``per`` ``unit`` as the
    card (or the spot tick laid over it) states it — exact — and the same
    on the instrument's grid (``ticks``, rounded up)."""

    metric: str
    amount: Decimal
    per: Decimal
    unit: str
    ticks: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "metric": self.metric,
            "amount": _text(self.amount),
            "per": _text(self.per),
            "unit": self.unit,
            "ticks": self.ticks,
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> MetricAsk:
        return cls(
            _str(doc["metric"]),
            Decimal(_str(doc["amount"])),
            Decimal(_str(doc["per"])),
            _str(doc["unit"]),
            _int(doc["ticks"]),
        )


@dataclass(frozen=True, slots=True)
class RuleRef:
    """An access rule in force on an offer when the book was computed: its
    effect and its predicate — what a reader decides who may be shown the
    offer by (:func:`~services.marketplace.market.disclosed_to`)."""

    effect: str
    predicate_id: int


@dataclass(frozen=True, slots=True)
class AskRow:
    """One offer's ask in an instrument (module docstring). ``predicate`` is
    the offer's input predicate (``any``, or the request shape it is sold
    to — a tagged row, judged per request); ``anonymous`` whether an
    anonymous viewer may be shown it (no allow rule); ``spot`` whether a
    spot tick priced it (else its card)."""

    offer_id: int
    listing_id: int
    provider_id: int
    provider: str
    deployment_id: int | None
    predicate: str
    prices: tuple[MetricAsk, ...]
    rules: tuple[RuleRef, ...]
    anonymous: bool
    spot: bool

    def price(self, metric: str) -> MetricAsk | None:
        for ask in self.prices:
            if ask.metric == metric:
                return ask
        return None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "offer_id": self.offer_id,
            "listing_id": self.listing_id,
            "provider_id": self.provider_id,
            "provider": self.provider,
            "deployment_id": self.deployment_id,
            "predicate": self.predicate,
            "prices": [ask.to_json() for ask in self.prices],
            "rules": [[rule.effect, rule.predicate_id] for rule in self.rules],
            "anonymous": self.anonymous,
            "spot": self.spot,
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> AskRow:
        deployment = doc["deployment_id"]
        return cls(
            _int(doc["offer_id"]),
            _int(doc["listing_id"]),
            _int(doc["provider_id"]),
            _str(doc["provider"]),
            None if deployment is None else _int(deployment),
            _str(doc["predicate"]),
            tuple(MetricAsk.from_json(_obj(item)) for item in _list(doc["prices"])),
            tuple(
                RuleRef(_str(pair[0]), _int(pair[1]))
                for pair in (_list(item) for item in _list(doc["rules"]))
            ),
            _bool(doc["anonymous"]),
            _bool(doc["spot"]),
        )


@dataclass(frozen=True, slots=True)
class SizeRow:
    """One deployment's seats in a CAPACITY instrument: declared, and free
    for the whole term from the instant the book was computed."""

    deployment_id: int
    provider_id: int
    seats: int
    free: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "deployment_id": self.deployment_id,
            "provider_id": self.provider_id,
            "seats": self.seats,
            "free": self.free,
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> SizeRow:
        return cls(
            _int(doc["deployment_id"]),
            _int(doc["provider_id"]),
            _int(doc["seats"]),
            _int(doc["free"]),
        )


@dataclass(frozen=True, slots=True)
class InstrumentInfo:
    """What a reader shows of the instrument a book is of — stored on the
    snapshot, so a read needs no join."""

    id: int
    model: str
    mode: str
    tier: str
    currency: str
    kind: InstrumentClass
    term_hours: int
    tick: Decimal
    band_ticks: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.id,
            "model": self.model,
            "mode": self.mode,
            "tier": self.tier,
            "currency": self.currency,
            "class": self.kind.value,
            "term_hours": self.term_hours,
            "tick": _text(self.tick),
            "band_ticks": self.band_ticks,
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> InstrumentInfo:
        return cls(
            _int(doc["id"]),
            _str(doc["model"]),
            _str(doc["mode"]),
            _str(doc["tier"]),
            _str(doc["currency"]),
            InstrumentClass(_str(doc["class"])),
            _int(doc["term_hours"]),
            Decimal(_str(doc["tick"])),
            _int(doc["band_ticks"]),
        )


@dataclass(frozen=True, slots=True)
class BidLevel:
    """Where a bid rests on one metric: its per-unit cap there, a whole
    number of the instrument's ticks (RATE), or its seat-hour limit
    (CAPACITY, metric ``seat_hours``)."""

    metric: str
    ticks: int


@dataclass(frozen=True, slots=True)
class BidRow:
    """One resting bid as the book holds it — what depth, the prefilter and
    replay read (its full terms are the
    :class:`~services.marketplace.models.RestingBid` row): its id and uid,
    the organization, kind and state, the seq of its opening event (time
    priority), its ``valid_until``, its levels (:class:`BidLevel`), its
    per-request cap (``request``, exact; ``None``: none), the request shape
    the prefilter bounds a worst case by (``tokens_in``, ``tokens_out`` —
    ``None``: derived per offer), its ``quantity`` (1 standing request on
    RATE, its seats on CAPACITY), and whether its last announced judgement
    was a cross (``crossing``). Every field moves only by an event — the
    offers a judgement kept and their prices are the bid's
    :class:`~services.marketplace.models.BidStanding`, which moves with every
    judgement."""

    bid_id: int
    uid: str
    org_id: int
    kind: BidKind
    state: BidState
    opened_seq: int
    valid_until: datetime
    levels: tuple[BidLevel, ...]
    request: Decimal | None
    tokens_in: int
    tokens_out: int | None
    quantity: int
    crossing: bool

    def level(self, metric: str) -> int | None:
        for held in self.levels:
            if held.metric == metric:
                return held.ticks
        return None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "bid_id": self.bid_id,
            "uid": self.uid,
            "org_id": self.org_id,
            "kind": self.kind.value,
            "state": self.state.value,
            "opened_seq": self.opened_seq,
            "valid_until": format_datetime(self.valid_until),
            "levels": [[level.metric, level.ticks] for level in self.levels],
            "request": None if self.request is None else _text(self.request),
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "quantity": self.quantity,
            "crossing": self.crossing,
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> BidRow:
        request = doc["request"]
        tokens_out = doc["tokens_out"]
        return cls(
            _int(doc["bid_id"]),
            _str(doc["uid"]),
            _int(doc["org_id"]),
            BidKind(_str(doc["kind"])),
            BidState(_str(doc["state"])),
            _int(doc["opened_seq"]),
            parse_datetime(_str(doc["valid_until"])),
            tuple(
                BidLevel(_str(pair[0]), _int(pair[1]))
                for pair in (_list(item) for item in _list(doc["levels"]))
            ),
            None if request is None else Decimal(_str(request)),
            _int(doc["tokens_in"]),
            None if tokens_out is None else _int(tokens_out),
            _int(doc["quantity"]),
            _bool(doc["crossing"]),
        )

    def moved(self, state: BidState, crossing: bool) -> BidRow:
        """This bid with its state and crossing as a new event states
        them (every other field is its immutable terms)."""
        return BidRow(
            self.bid_id,
            self.uid,
            self.org_id,
            self.kind,
            state,
            self.opened_seq,
            self.valid_until,
            self.levels,
            self.request,
            self.tokens_in,
            self.tokens_out,
            self.quantity,
            crossing,
        )


@dataclass(frozen=True, slots=True)
class BookRows:
    """One instrument's book: every ask row by offer id, every size row by
    deployment id, every resting bid by bid id."""

    asks: Mapping[int, AskRow]
    sizes: Mapping[int, SizeRow]
    bids: Mapping[int, BidRow] = field(default_factory=dict)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "asks": [self.asks[k].to_json() for k in sorted(self.asks)],
            "sizes": [self.sizes[k].to_json() for k in sorted(self.sizes)],
            "bids": [self.bids[k].to_json() for k in sorted(self.bids)],
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> BookRows:
        asks = [AskRow.from_json(_obj(item)) for item in _list(doc.get("asks", []))]
        sizes = [SizeRow.from_json(_obj(item)) for item in _list(doc.get("sizes", []))]
        bids = [BidRow.from_json(_obj(item)) for item in _list(doc.get("bids", []))]
        return cls(
            {row.offer_id: row for row in asks},
            {row.deployment_id: row for row in sizes},
            {row.bid_id: row for row in bids},
        )

    def live_at(self, at: datetime) -> BookRows:
        """This book with every bid expired at ``at`` gone — a bid's expiry
        is derived from its ``valid_until``, never an event."""
        if all(row.valid_until > at for row in self.bids.values()):
            return self
        return BookRows(
            self.asks,
            self.sizes,
            {k: row for k, row in self.bids.items() if row.valid_until > at},
        )

    def with_bids(self, bids: Mapping[int, BidRow]) -> BookRows:
        return BookRows(self.asks, self.sizes, bids)


EMPTY_ROWS = immortal(BookRows(immortal({}), immortal({}), immortal({})))
"""A book with nothing in it — an instrument never computed."""


# ── Change ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BookChange:
    """One change of a book: the row as it now stands (``ask`` / ``size`` /
    every ``bid_*`` but a cancellation) or the subject gone (``ask_gone`` /
    ``size_gone`` / ``bid_cancelled``: ``row`` is None — a cancellation's
    stored row still carries the bid as it stood, with who cancelled it and
    why, in ``note``)."""

    kind: BookEventKind
    offer_id: int | None
    deployment_id: int | None
    row: AskRow | SizeRow | BidRow | None
    bid_id: int | None = None
    note: Mapping[str, str] = field(default_factory=dict)

    def row_json(self) -> dict[str, JSONValue]:
        doc: dict[str, JSONValue] = {} if self.row is None else self.row.to_json()
        for key in sorted(self.note):
            doc[key] = self.note[key]
        return doc


def diff_rows(old: BookRows, new: BookRows) -> list[BookChange]:
    """The changes that turn ``old`` into ``new``: asks by offer id, then
    sizes by deployment id — each an ask or size set (new or different) or
    gone. Pure; the same two books always give the same list."""
    changes: list[BookChange] = []
    for offer_id in sorted(set(old.asks) | set(new.asks)):
        before = old.asks.get(offer_id)
        after = new.asks.get(offer_id)
        if after is None:
            changes.append(BookChange(BookEventKind.ASK_GONE, offer_id, None, None))
        elif before != after:
            changes.append(BookChange(BookEventKind.ASK, offer_id, None, after))
    for deployment_id in sorted(set(old.sizes) | set(new.sizes)):
        was = old.sizes.get(deployment_id)
        now = new.sizes.get(deployment_id)
        if now is None:
            changes.append(
                BookChange(BookEventKind.SIZE_GONE, None, deployment_id, None)
            )
        elif was != now:
            changes.append(BookChange(BookEventKind.SIZE, None, deployment_id, now))
    return changes


def change_of(
    kind: BookEventKind,
    offer_id: int | None,
    deployment_id: int | None,
    row: Mapping[str, JSONValue],
    bid_id: int | None = None,
) -> BookChange:
    """A stored event as the change it recorded."""
    match kind:
        case BookEventKind.ASK:
            return BookChange(kind, offer_id, None, AskRow.from_json(row))
        case BookEventKind.SIZE:
            return BookChange(kind, None, deployment_id, SizeRow.from_json(row))
    if kind in BID_LEAVING_KINDS:
        return BookChange(kind, None, None, None, bid_id)
    if kind in BID_EVENT_KINDS:
        return BookChange(kind, None, None, BidRow.from_json(row), bid_id)
    return BookChange(kind, offer_id, deployment_id, None)


def replay(start: BookRows, changes: Iterable[BookChange]) -> BookRows:
    """``start`` with ``changes`` applied in order. Pure. A bid past its
    ``valid_until`` is still here: expiry is the reader's
    (:meth:`BookRows.live_at` at the instant the book stands at)."""
    asks = dict(start.asks)
    sizes = dict(start.sizes)
    bids = dict(start.bids)
    for change in changes:
        match change.kind:
            case BookEventKind.ASK:
                if isinstance(change.row, AskRow):
                    asks[change.row.offer_id] = change.row
            case BookEventKind.ASK_GONE:
                if change.offer_id is not None:
                    asks.pop(change.offer_id, None)
            case BookEventKind.SIZE:
                if isinstance(change.row, SizeRow):
                    sizes[change.row.deployment_id] = change.row
            case BookEventKind.SIZE_GONE:
                if change.deployment_id is not None:
                    sizes.pop(change.deployment_id, None)
            case BookEventKind.BID_CANCELLED | BookEventKind.BID_FILLED:
                if change.bid_id is not None:
                    bids.pop(change.bid_id, None)
            case _:
                if isinstance(change.row, BidRow):
                    bids[change.row.bid_id] = change.row
    return BookRows(asks, sizes, bids)


# ── Levels ───────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Levels:
    """One metric's asks by price: the level prices (ticks) ascending and
    the offers at each, in offer id order — built by the one writer, read
    by bisect (``O(log L)``)."""

    prices: list[int]
    at: dict[int, list[AskRow]]


def levels_of(asks: Sequence[AskRow], metric: str) -> Levels:
    """The levels of ``metric`` over ``asks`` (those that price it)."""
    levels = Levels([], {})
    for row in sorted(asks, key=lambda r: r.offer_id):
        ask = row.price(metric)
        if ask is None:
            continue
        held = levels.at.get(ask.ticks)
        if held is None:
            insort(levels.prices, ask.ticks)
            levels.at[ask.ticks] = [row]
        else:
            held.append(row)
    return levels


def metrics_of(asks: Iterable[AskRow]) -> list[str]:
    """Every metric some of ``asks`` price, sorted."""
    return sorted({ask.metric for row in asks for ask in row.prices})


# ── JSON reading, typed ──────────────────────────────────────────────────────


class MalformedBookRow(ValueError):
    """A stored book row whose shape is not the one this module writes."""


def _str(value: JSONValue) -> str:
    if not isinstance(value, str):
        raise MalformedBookRow(f"expected a string, got {value!r}")
    return value


def _int(value: JSONValue) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MalformedBookRow(f"expected an integer, got {value!r}")
    return value


def _bool(value: JSONValue) -> bool:
    if not isinstance(value, bool):
        raise MalformedBookRow(f"expected a boolean, got {value!r}")
    return value


def _list(value: JSONValue) -> list[JSONValue]:
    if not isinstance(value, list):
        raise MalformedBookRow(f"expected a list, got {value!r}")
    return value


def _obj(value: JSONValue) -> dict[str, JSONValue]:
    if not isinstance(value, dict):
        raise MalformedBookRow(f"expected an object, got {value!r}")
    return value


# Read by every book read from every request thread (a thread's held book is
# made of them): pinned, with the enums they carry.
for _cls in (
    MetricAsk,
    RuleRef,
    AskRow,
    SizeRow,
    BidLevel,
    BidRow,
    InstrumentInfo,
    BookRows,
    BookChange,
    Levels,
    InstrumentClass,
    BookEventKind,
    BidKind,
    BidState,
):
    pin_class(_cls)
