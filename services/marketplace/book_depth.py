"""The bid side of the order book, pure: banded depth and the cross prefilter.

**Banded depth** (the design's §8). Nobody but a bid's owner and the
operator sees a bid. Everyone else sees bid depth only as coarse PRICE BANDS
(``band_ticks`` of the instrument's grid, fixed at its creation), each
band's quantity as a DECADE band, a band shown only where at least ``k``
organizations other than the viewer rest there
(:meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`),
and only as it stood at the last completed minute — never per event, so no
two readings a viewer can take differ by one organization's bid:

* :func:`bands_of` — the raw depth at a cadence point: per kind, metric and
  band, each organization's quantity (open bids only: a suspended bid does
  not rest; RATE bids count one standing request each, CAPACITY bids their
  seats). Stored raw on the snapshot, rendered per viewer.
* :func:`render_bands` — what one viewer is shown: per kind and metric the
  published bands, highest first, and ``best`` (the highest one published —
  L1). A band not published is not listed at all.

A RATE bid rests on the metrics it caps per unit (``max_price.per_metric``,
on the grid); one that states only a per-request cap rests on no metric —
it is judged and announced like any other, and shown in no depth.

**The prefilter** (§6, rev 3). An ask change re-judges only the bids it
could change: every bid that crossed the changed offer, and every bid that
COULD cross it — its per-unit caps against the offer's LIST ask, exactly
(stage 7 judges per-unit caps on the list customer price: ``ceil(ask) ≤ cap
⇔ ask ≤ cap`` for a cap on the grid, so no widening), and its per-request
cap against a lower bound of the offer's net for the bid's shape: the list
worst case bounded below (each priced input/output token metric at a tick
under its displayed ask, other metrics at nothing) and widened DOWNWARD by
the organization's largest discount (``discount_bps``: the sum of every
percent discount that may apply to it; ``None`` — a fixed discount or
funding may, and the bound is nothing: every per-request bid is re-judged).
Pure and exact in integers and fractions (:func:`rejudged`).

Usage:
    raw = bands_of(rows.bids.values(), band_ticks, minute)
    doc = render_bands(BidBands.from_json(raw), info, viewer_org_id, k)
    ids = rejudged(rows.bids.values(), crossed, changed, tick, discounts)
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from hyperdjango.immortal import immortal, pin_class
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.book_rows import (
    AskRow,
    BidRow,
    InstrumentInfo,
    MalformedBookRow,
    price_of,
)
from services.marketplace.candidates import SP_MIN_OUTPUT_TOKENS
from services.marketplace.models import BidKind, BidState

BPS = 10_000

TOKENS_IN = "tokens_in"
TOKENS_OUT = "tokens_out"


# ── Banded depth ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BandLevel:
    """One price band of one metric of one kind, at a cadence point: each
    organization's quantity resting there (raw — never shown as it is)."""

    kind: BidKind
    metric: str
    band: int
    quantities: Mapping[int, int]
    counted: frozenset[int]
    """The organizations there that count toward ``k`` — standing in the
    market and resting there a full cadence interval (:func:`bands_of`); a
    sybil organization minted for free never does."""


@dataclass(frozen=True, slots=True)
class BidBands:
    """An instrument's raw bid depth at the cadence point ``at`` (``None``:
    never computed), and the organizations that hold bids in it."""

    at: datetime | None
    levels: tuple[BandLevel, ...]
    orgs: frozenset[int]

    @classmethod
    def from_json(cls, doc: Mapping[str, JSONValue]) -> BidBands:
        raw_at = doc.get("at")
        levels: list[BandLevel] = []
        orgs: set[int] = set()
        raw_levels = doc.get("levels", [])
        if not isinstance(raw_levels, list):
            raise MalformedBookRow(f"bid bands: expected a list, got {raw_levels!r}")
        for item in raw_levels:
            if not isinstance(item, dict):
                raise MalformedBookRow(f"a bid band: expected an object, got {item!r}")
            kind = item["kind"]
            metric = item["metric"]
            band = item["band"]
            pairs = item["orgs"]
            counted = item["counted"]
            if (
                not isinstance(kind, str)
                or not isinstance(metric, str)
                or not isinstance(band, int)
                or not isinstance(pairs, list)
                or not isinstance(counted, list)
                or not all(isinstance(org, int) for org in counted)
            ):
                raise MalformedBookRow(f"a bid band: {item!r}")
            quantities: dict[int, int] = {}
            for pair in pairs:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise MalformedBookRow(f"a bid band's organization: {pair!r}")
                org, quantity = pair
                if not isinstance(org, int) or not isinstance(quantity, int):
                    raise MalformedBookRow(f"a bid band's organization: {pair!r}")
                quantities[org] = quantity
                orgs.add(org)
            levels.append(
                BandLevel(
                    BidKind(kind),
                    metric,
                    band,
                    quantities,
                    frozenset(org for org in counted if isinstance(org, int)),
                )
            )
        return cls(
            None if not isinstance(raw_at, str) else parse_datetime(raw_at),
            tuple(levels),
            frozenset(orgs),
        )


NO_BANDS = immortal(BidBands(None, (), immortal(frozenset())))
"""The depth of a book whose bids were never banded."""


def band_of(ticks: int, band_ticks: int) -> int:
    """The price band a level of ``ticks`` falls in: ``[band × band_ticks,
    (band + 1) × band_ticks)``."""
    return ticks // band_ticks


def bands_of(
    bids: Iterable[BidRow],
    band_ticks: int,
    at: datetime,
    counts: frozenset[int] | None = None,
) -> dict[str, JSONValue]:
    """The raw bid depth of ``bids`` at the cadence point ``at`` (module
    docstring) — what the snapshot stores: per band each organization's
    quantity, and the organizations that count toward ``k`` there — those
    with a bid in ``counts`` (by bid id: the step names the bids of
    organizations standing in the market that rested a full cadence
    interval; ``None``: every bid counts). Pure; the same bids always give
    the same document."""
    held: dict[tuple[str, str, int], dict[int, int]] = {}
    counted: dict[tuple[str, str, int], set[int]] = {}
    for bid in bids:
        if bid.state is not BidState.OPEN or bid.valid_until <= at:
            continue
        for level in bid.levels:
            key = (bid.kind.value, level.metric, band_of(level.ticks, band_ticks))
            orgs = held.setdefault(key, {})
            orgs[bid.org_id] = orgs.get(bid.org_id, 0) + bid.quantity
            if counts is None or bid.bid_id in counts:
                counted.setdefault(key, set()).add(bid.org_id)
    levels: list[JSONValue] = []
    for kind, metric, band in sorted(held):
        orgs = held[(kind, metric, band)]
        levels.append(
            {
                "kind": kind,
                "metric": metric,
                "band": band,
                "orgs": [[org, orgs[org]] for org in sorted(orgs)],
                "counted": sorted(counted.get((kind, metric, band), ())),
            }
        )
    return {"at": format_datetime(at), "levels": levels}


def render_bands(
    bands: BidBands,
    info: InstrumentInfo,
    viewer_org_id: int | None,
    k: KAnonymity,
) -> dict[str, JSONValue]:
    """The bid depth ``viewer_org_id`` (``None``: the public) may be shown
    (module docstring): per kind and metric the published bands, highest
    first, each with the prices it spans and its quantity as a decade band,
    and ``best`` — the highest band published. Pure."""
    by_kind: dict[str, dict[str, list[JSONValue]]] = {}
    best: dict[str, dict[str, JSONValue]] = {}
    for level in sorted(
        bands.levels, key=lambda lv: (lv.kind.value, lv.metric, -lv.band)
    ):
        shown = k.book_band(level.quantities, viewer_org_id, level.counted)
        if shown is None:
            continue
        low = level.band * info.band_ticks
        entry: dict[str, JSONValue] = {
            "band": level.band,
            "from": format(price_of(low, info.tick), "f"),
            "below": format(price_of(low + info.band_ticks, info.tick), "f"),
            **shown,
        }
        metrics = by_kind.setdefault(level.kind.value, {})
        found = metrics.setdefault(level.metric, [])
        found.append(entry)
        kind_best = best.setdefault(level.kind.value, {})
        if level.metric not in kind_best:
            kind_best[level.metric] = entry
    return {
        "as_of": None if bands.at is None else bands.at.isoformat(),
        "band_ticks": info.band_ticks,
        "levels": {kind: dict(metrics) for kind, metrics in by_kind.items()},
        "best": {kind: dict(metrics) for kind, metrics in best.items()},
    }


# ── The prefilter ────────────────────────────────────────────────────────────


def _above_unit_caps(row: AskRow, bid: BidRow) -> bool:
    """Whether some per-unit cap of ``bid`` is under ``row``'s list ask for
    that metric — exact on the grid (module docstring)."""
    for level in bid.levels:
        ask = row.price(level.metric)
        if ask is not None and ask.ticks > level.ticks:
            return True
    return False


def _net_floor(
    row: AskRow, bid: BidRow, tick: Decimal, discount_bps: int | None
) -> Fraction:
    """A lower bound of what ``bid``'s request would cost on ``row``'s offer
    net of every discount that may apply (module docstring)."""
    if discount_bps is None or discount_bps >= BPS:
        return Fraction(0)
    tokens_out = SP_MIN_OUTPUT_TOKENS if bid.tokens_out is None else bid.tokens_out
    ticks = 0
    for ask in row.prices:
        if ask.metric == TOKENS_IN:
            ticks += max(ask.ticks - 1, 0) * bid.tokens_in
        elif ask.metric == TOKENS_OUT:
            ticks += max(ask.ticks - 1, 0) * tokens_out
    return Fraction(ticks) * Fraction(tick) * Fraction(BPS - discount_bps, BPS)


def may_cross(
    row: AskRow, bid: BidRow, tick: Decimal, discount_bps: int | None
) -> bool:
    """Whether ``bid`` could cross ``row``'s offer as it now stands: within
    every per-unit cap at the list ask, and a per-request cap no lower than
    the offer's net floor for its shape. ``False`` is exact (the accept's
    stage 7 would refuse the offer); ``True`` asks for the judgement."""
    if _above_unit_caps(row, bid):
        return False
    if bid.request is not None:
        return _net_floor(row, bid, tick, discount_bps) <= Fraction(bid.request)
    return True


@dataclass(frozen=True, slots=True)
class ChangedAsk:
    """One changed offer's ask as the prefilter reads it: its displayed
    ticks per metric, and the ticks one unit of input and of output are at
    least (a tick under the displayed ask — the floor of the exact one)."""

    ticks: Mapping[str, int]
    floor_in: int
    floor_out: int


@dataclass(frozen=True, slots=True)
class ChangedAsks:
    """An ask change, read once per step (:func:`changed_asks`): the offers
    that changed (``ids``, gone ones included), those that still have an
    ask, and per metric every one of them prices the least ask there
    (``least``: a cap under it is under every one's — a bid skipped in one
    comparison)."""

    ids: frozenset[int]
    asks: tuple[ChangedAsk, ...]
    least: Mapping[str, int]


def changed_asks(changed: Mapping[int, AskRow | None]) -> ChangedAsks:
    """``changed`` (offer id → its ask as it now stands, ``None`` when gone)
    as the prefilter reads it."""
    asks: list[ChangedAsk] = []
    for row in changed.values():
        if row is None:
            continue
        ticks = {ask.metric: ask.ticks for ask in row.prices}
        asks.append(
            ChangedAsk(
                ticks,
                max(ticks.get(TOKENS_IN, 0) - 1, 0),
                max(ticks.get(TOKENS_OUT, 0) - 1, 0),
            )
        )
    shared = set(asks[0].ticks) if asks else set()
    for ask in asks[1:]:
        shared &= set(ask.ticks)
    least = {metric: min(ask.ticks[metric] for ask in asks) for metric in shared}
    return ChangedAsks(frozenset(changed), tuple(asks), least)


def _may_cross_one(
    ask: ChangedAsk,
    bid: BidRow,
    tokens_out: int,
    bound: tuple[int, int] | None,
) -> bool:
    """:func:`may_cross` over a :class:`ChangedAsk`, in integers: within
    every per-unit cap, and — with a per-request cap (``bound``: the floor's
    multiplier and the cap it may reach, both scaled to integers) — a net
    floor no higher than the cap."""
    for level in bid.levels:
        held = ask.ticks.get(level.metric)
        if held is not None and held > level.ticks:
            return False
    if bound is None:
        return True
    scale, limit = bound
    floor = ask.floor_in * bid.tokens_in + ask.floor_out * tokens_out
    return floor * scale <= limit


def _request_bound(
    bid: BidRow, tick: Decimal, discount_bps: int | None
) -> tuple[int, int] | None:
    """A per-request cap as the integer comparison
    ``floor_ticks × scale ≤ limit`` (:func:`_net_floor` cross-multiplied);
    ``None`` when the bid has none, ``(0, 0)`` — always within — when a
    fixed discount may apply."""
    if bid.request is None:
        return None
    if discount_bps is None or discount_bps >= BPS:
        return (0, 0)
    tick_n, tick_d = tick.as_integer_ratio()
    cap_n, cap_d = bid.request.as_integer_ratio()
    return (tick_n * (BPS - discount_bps) * cap_d, cap_n * tick_d * BPS)


def rejudged(
    bids: Iterable[BidRow],
    crossed: Mapping[int, frozenset[int]],
    changed: Mapping[int, AskRow | None],
    tick: Decimal,
    discounts: Mapping[int, int | None],
) -> frozenset[int]:
    """The open bids an ask change must re-judge: those whose last
    judgement kept a changed offer (``crossed``: bid id → the offers it
    kept; ``changed``: offer id → its ask as it now stands, ``None`` when
    gone), and those that may cross one now (:func:`may_cross`, with their
    organization's discount bound from ``discounts`` — an organization
    absent is unbounded). Pure; exactly :func:`may_cross` over every changed
    offer, in integers, with one comparison per cap skipping a bid under
    every changed ask of a metric they all price."""
    moved = changed_asks(changed)
    ids = moved.ids
    asks = moved.asks
    least = moved.least
    found: list[int] = []
    for bid in bids:
        if bid.state is not BidState.OPEN:
            continue
        kept = crossed.get(bid.bid_id)
        if kept is not None and not kept.isdisjoint(ids):
            found.append(bid.bid_id)
            continue
        if not asks:
            continue
        under = False
        for level in bid.levels:
            lowest = least.get(level.metric)
            if lowest is not None and lowest > level.ticks:
                under = True
                break
        if under:
            continue
        bound = _request_bound(bid, tick, discounts.get(bid.org_id))
        tokens_out = SP_MIN_OUTPUT_TOKENS if bid.tokens_out is None else bid.tokens_out
        for ask in asks:
            if _may_cross_one(ask, bid, tokens_out, bound):
                found.append(bid.bid_id)
                break
    return frozenset(found)


for _cls in (BandLevel, BidBands, ChangedAsk, ChangedAsks):
    pin_class(_cls)
