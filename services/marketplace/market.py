"""The marketplace's verbs — publish, close, route, quote.

Everything that writes an offer, a card or the routing index goes through the
functions here, and each does its writes in one transaction with the index row
rebuilt inside it (the architecture's "publish offer = write offer + rebuild
index row"). The HTTP handlers and the seed call the same verbs, so a seeded
offer is exactly an offer a provider could have published.

The pieces are the platform's:

* the offer's span and the one-offer-per-key rule are
  :class:`~hyperdjango.intervals.IntervalLedgerMixin` — the key lock orders
  publishers, the database's exclusion constraint holds the rule for every
  writer;
* the time-of-week card choice is :class:`~hyperdjango.windows.WindowedChoice`
  over :class:`~hyperdjango.windows.WeeklyWindow` — the wall clock of the
  window's zone decides, DST included;
* every metric a card sells is a metric of the platform's metric catalog
  (:mod:`hyperdjango.metrics_catalog`) and a dimension of one usage meter
  (:data:`USAGE_METER`) — input and output tokens are ordinary metrics, not
  a pair every card must price — and a card is a uniform list of per-metric
  prices, each in any registered unit of the metric's dimension
  (:mod:`hyperdjango.units`) with an optional billing granularity; a quote
  is a :class:`~hyperdjango.pricing.PriceList` over a
  :class:`~hyperdjango.pricing.RateCard` of metric-bound entries built from
  the stored card, so an amount is exact ``Decimal`` from the stored price
  to the reported cost;
* which offer applies, who may buy it and which price row applies are one
  predicate matcher (:mod:`services.marketplace.policy`).

**Built once.** Cards, prices, windows and predicates are append-only and
written in the transaction that creates them, so the objects built from them
— the ``WeeklyWindow`` of a window, the compiled predicate, an offer's loaded
cards with their price lists and their ``WindowedChoice`` — are a pure
function of an immutable id. They are built on first use and kept for the
process in :class:`~hyperdjango.buildonce.BuildOnceCache` maps — on the
shelf of the database the rows were read from (``cache.on(db)``: two
databases' offer N are two built values) — sized for the
live set: an offer that has ended is kept only in a small evicting LRU of its
own (:data:`ENDED_CARDS`), never on the pinned shelf, and a store past the
bound is served uncached, never evicted. A quote over a
hundred live offers reads them without building or validating anything.
Nothing invalidates them because nothing they were built from can change. The
mutable rows — the offer index, access rules, listing and provider state —
are read from the database on every request.

Usage:
    offer = await publish_offer(provider, spec, by=user_id, db=db)
    live = await live_offers(model, mode, tier, at)
    quote = await quote_offers(model, mode, tier, at, tokens_in=1000,
                               tokens_out=200, customer_org_id=org_id,
                               currency="USD")
"""

import sys
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from hyperdjango.boundedmap import Eviction, LockedBoundedMap, ThreadBoundedMap
from hyperdjango.buildonce import BuildOnceCache, BuildOnceStats
from hyperdjango.civil import Weekday, local_reading, zone_info
from hyperdjango.clock import utc_now
from hyperdjango.database import CacheSource, Database, get_db
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.immortal import immortal, is_immortal, pin_class, pin_frozen_value
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import (
    METRICS,
    MeasuredBy,
    metric_of,
    normalise_usage,
)
from hyperdjango.pricing import (
    PRICING_CONTEXT,
    CostSummary,
    Price,
    PriceList,
    RateCardEntry,
    quantity,
    quantize_for_ledger,
)
from hyperdjango.pricing import RateCard as PricingRateCard
from hyperdjango.query import QuerySet
from hyperdjango.ranges import TsTzRange
from hyperdjango.types import JSONValue
from hyperdjango.units import (
    Granularity,
    GranularityScope,
    Rounding,
    UnitError,
    decimal_of_fraction,
    unit_of,
)
from hyperdjango.windows import (
    MINUTES_PER_DAY,
    WINDOW_MAX_EXCEPTIONS,
    DaySpan,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowException,
    WindowMatch,
)
from hyperdjango.write_authority import authority_objects
from services.marketplace.attribute_bits import (
    NO_ATTRIBUTES,
    OfferAttributes,
    deployment_attributes,
    encode_mask,
    registry_covering,
    row_mask,
)
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.models import (
    AccessEffect,
    AccessRule,
    CatalogModel,
    DayKind,
    Deployment,
    FulfillmentMode,
    Listing,
    ListingReview,
    ListingState,
    MetricDefinition,
    MetricDirection,
    MetricKind,
    Offer,
    OfferIndex,
    Predicate,
    PredicatePhase,
    PriceParty,
    PricingWindow,
    Provider,
    ProviderState,
    RateCard,
    RateCardPrice,
    ReviewAction,
    ServiceTier,
    WindowDay,
    WindowSpan,
)
from services.marketplace.observability import LISTING_REVIEWS
from services.marketplace.policy import (
    ANY,
    NO_DATED,
    REQUESTS,
    TOKENS_IN,
    TOKENS_OUT,
    AccessVerdict,
    CompiledPredicate,
    CompiledRule,
    PolicyRefused,
    RequestFacts,
    compile_predicate,
    decide_access,
    ensure_any_predicate,
    load_metrics,
    may_disclose,
)
from services.marketplace.spot_ask import (
    NO_STATES,
    SpotAsk,
    SpotPrices,
    SpotState,
    fresh_states,
    spot_states,
)
from services.marketplace.window_days import (
    DAY_KINDS,
    days_on,
    has_begun,
    local_date_of,
    platform_exception,
    stored_minutes,
    with_day,
)

USAGE_METER = "marketplace_usage"
"""The one meter every metric a card sells is priced and recorded on. Its
dimensions are metric codes, each recording the metric's CANONICAL quantity
(:meth:`~hyperdjango.metrics_catalog.MetricAdapter.dimension_spec`: seconds,
tokens, characters …), added the first time a code is recorded
(``MeterEngine.add_dimensions``): the catalog grows by a row (and, for a
metric the platform does not know, an adapter), never by a migration or a
new meter. Input and output tokens are dimensions like every other."""

PER_MILLION = Decimal(1_000_000)
"""The ``per`` of a price written per million of its unit."""

_NO_QUANTITIES: Mapping[str, int] = immortal({})
"""The empty default of every declared-quantities argument: one object the
quote path passes on every call from every thread, so pinned (no shared
reference count)."""

CAPACITY_METER = "marketplace_capacity"
"""The meter reserved concurrency is priced on — a card line of its own,
never a surcharge on usage."""

SEAT_HOURS = "seat_hours"
"""Its one dimension: one seat of a deployment held for one hour. A card of
an offer in a mode that sells reserved capacity prices it; the rater bills a
reservation ``seats × hours`` of it (:mod:`services.marketplace.capacity`).

Bound to NO metric, by decision: a seat-hour is a reservation's term, bought
and billed whole at purchase — never usage a report states, normalises or a
meter records — so it is a plain price in hours (:data:`SEAT_HOUR_UNIT`, a
registered unit: an hour of one seat held) that rates the reservation's
seat-hours as written."""

SEAT_HOUR_UNIT = "h"
"""The unit a seat-hour price is written in."""

PER_SEAT_HOUR = Decimal(1)

PRICED_CURRENCIES: frozenset[str] = frozenset({"USD", "EUR", "GBP", "JPY"})
"""The currencies a card may be priced in — this marketplace's choice. How
each is shown (its minor units) is the currency authority's
(:mod:`hyperdjango.currency`), not the marketplace's."""

DEFAULT_CURRENCY = "USD"
"""The billing currency of a request that names none."""

OFFER_SPAN = TsTzRange("valid_from", "valid_until")
"""The span of an offer-index row — the same columns as the offer's own."""

INDEX_HISTORY = timedelta(hours=1)
"""How long after an offer ends it stays in the routing index. A rebuild drops
only offers that ended at least this long before it, and the index answers
only instants within this long of now — so the index is never asked about an
instant it has dropped an offer of (:func:`live_offers`)."""

SELECTIONS_PER_CARD = 64
"""How many override selections one loaded card keeps (one per set of
overrides that matched together — a handful on any real card)."""

OFFER_CARDS_CAPACITY = 8192
"""Offers whose built cards the process keeps. A slot is never freed (a
pinned value cannot be), so the bound is sized for the LIVE set, not for
history: only an offer on sale or yet to be when it is loaded is kept
(:func:`load_offer_cards` keeps a closed one in the evicting
:data:`ENDED_CARDS_CAPACITY` LRU instead — a rating of a request sold on it,
an ``at`` read of the past). The live set is
one offer per listing × mode × tier × input predicate; 4,096 live offers at
once (hundreds of providers, a few listings each, a few mode/tier keys) plus
as many again that end while one process serves — an offer replaced after it
was kept keeps its slot until the next deploy restarts the process — is this
bound. A store past it is served uncached and counted in
``hyperdjango_buildonce_overflowed{cache="marketplace.offer_cards"}``, which
``hyper doctor`` (``perf/buildonce``) names: a sizing defect, never a wrong
answer."""

WINDOWS_CAPACITY = 4096
"""Weekly windows the process keeps built. A window is append-only and named
per provider (peak, off-peak, a region's night): a handful per provider, and
every one stays live for as long as any card or predicate may name it, so the
bound is the table's size at the scale above with room to spare."""

PREDICATES_CAPACITY = 8192
"""Predicates the process keeps compiled. Append-only and reused across
offers (``any`` and ``content_filter`` are on nearly every card); each live
offer adds at most its own input predicate and its cards' override
predicates, so the live set is at most a small multiple of the provider count
and fits well inside the offer bound."""

_WEEKDAYS: frozendict[str, Weekday] = frozendict(
    {day.name[:3].lower(): day for day in Weekday}
)

_SELECTIONS_LOCK = threading.Lock()
"""Orders the stores of :meth:`LoadedCard.select` — the build path only;
reads of a kept selection take no lock."""

_THIS = sys.modules[__name__]
"""This module, as the write authority of offers, access rules, the routing
index, a listing's state and a provider's state."""

# Built once per immutable id, kept for the process (module docstring).
_OFFER_CARDS: BuildOnceCache[int, OfferCards] = immortal(
    BuildOnceCache("marketplace.offer_cards", OFFER_CARDS_CAPACITY)
)
_WINDOWS: BuildOnceCache[int, WeeklyWindow] = immortal(
    BuildOnceCache("marketplace.windows", WINDOWS_CAPACITY)
)
_PREDICATES: BuildOnceCache[int, CompiledPredicate] = immortal(
    BuildOnceCache("marketplace.predicates", PREDICATES_CAPACITY)
)


ENDED_CARDS_CAPACITY = 256
"""Ended offers whose built cards the process keeps, most recently used
first. An ended offer never goes back on sale, but the requests sold under it
are still rated, re-rated and remapped for weeks (a republish ends the old
offer with its in-flight sales), so rebuilding its cards per rating (five
reads and a full build) is paid again and again. They are kept apart from the
live offers — evicted, never pinned — so history never takes a live offer's
slot."""


#: The built cards of ended offers, by the database they were read from and the
#: offer id: a small LRU the process shares. A store or a hit takes its lock
#: (ratings and request reads of ended offers, not the quote path).
ENDED_CARDS: LockedBoundedMap[tuple[CacheSource, int], OfferCards] = LockedBoundedMap(
    ENDED_CARDS_CAPACITY, eviction=Eviction.LRU
)


def built_object_stats() -> tuple[BuildOnceStats, ...]:
    """How full each built-object cache is — for an operator or a test."""
    return (_OFFER_CARDS.stats(), _WINDOWS.stats(), _PREDICATES.stats())


# ── Refusals ─────────────────────────────────────────────────────────────────


class PublishRefused(ValueError):
    """What was asked to be published cannot be sold as stated."""


class NotAProvider(PermissionError):
    """The acting organization sells nothing on this marketplace."""


class MarketNotFound(LookupError):
    """A catalog entry, listing, offer or window the request named does not
    exist — or is another organization's, which is told the same thing in the
    same words (an organization sees its own listings, offers, deployments
    and sales only)."""


class CurrencyRefused(ValueError):
    """A billing currency the marketplace does not price in."""


# Each message is written for the caller and names only what the caller sent.
register_exception_status(CurrencyRefused, 400, safe_detail=True)
register_exception_status(PublishRefused, 400, safe_detail=True)
register_exception_status(NotAProvider, 403, safe_detail=True)
register_exception_status(MarketNotFound, 404, safe_detail=True)


# ── Inputs ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SpanSpec:
    """One span of a window as written: ``start → end`` on each of ``days``, or
    ``start_day start → end_day end``."""

    start: str
    end: str
    days: tuple[str, ...] = ()
    start_day: str = ""
    end_day: str = ""


@dataclass(frozen=True, slots=True)
class MetricPrice:
    """One metric a card sells: ``amount`` per ``per`` ``unit`` of it for the
    customer, and — when the card states the provider's own list for it —
    ``provider_amount`` per the same.

    ``metric`` is a billable quantity of the catalog: input tokens, cached
    input tokens, content or reasoning output tokens, characters, seconds of
    audio, the router's measured request time, images, calls — no metric is
    special. ``unit`` is any registered unit of the metric's dimension
    (``M_tokens``, ``min``, ``K_characters``; empty is the metric's canonical
    unit), and ``granularity`` how a request's measured quantity becomes a
    billable one before it is priced (per started second, per 1K characters
    rounded up, a minimum per request) — per use: each request is rounded on
    its own. The provider's price shares the unit, ``per`` and granularity,
    so both sides bill the same quantity. A zero amount is the metric sold
    FREE, stated; a metric the card does not name is not sold on it (usage
    of it is recorded, listed as unpriced and rated at nothing)."""

    metric: str
    amount: Decimal
    per: Decimal = Decimal(1)
    unit: str = ""
    granularity: Granularity | None = None
    provider_amount: Decimal | None = None


@dataclass(frozen=True, slots=True)
class OverrideSpec:
    """A price row under a predicate other than ``any``: where the predicate
    matches it replaces the card's base price for ``metric`` and ``party`` —
    ``amount`` per ``per`` of the base price's unit, with its granularity
    (``per`` ``None`` is the base price's own). ``metric`` is any metric the
    card prices for that party."""

    predicate_id: int
    metric: str
    amount: Decimal
    party: PriceParty = PriceParty.CUSTOMER
    per: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CardSpec:
    """One card of an offer: its per-metric ``prices`` (at least one; each
    the customer's and optionally the provider's own), its window, its
    overrides, and — on an offer in a mode that sells reserved capacity,
    refused on any other — ``seat_hour``, the price of one seat of the
    offer's deployment held for one hour, with the provider's own beside it
    (``provider_seat_hour``) under spread pricing."""

    name: str
    currency: str
    prices: tuple[MetricPrice, ...]
    window_id: int | None = None
    overrides: tuple[OverrideSpec, ...] = ()
    seat_hour: Decimal | None = None
    provider_seat_hour: Decimal | None = None


@dataclass(frozen=True, slots=True)
class OfferSpec:
    """An offer as a provider asks for it. ``predicate_id`` ``None`` is the
    ``any`` predicate: the offer serves every request for its key."""

    listing_id: int
    mode: str
    tier: str
    cards: tuple[CardSpec, ...]
    deployment_id: int | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    predicate_id: int | None = None


# ── Windows ──────────────────────────────────────────────────────────────────


def billing_currency(raw: str) -> str:
    """``raw`` as a currency the marketplace prices in — a buyer's billing
    currency, which a quote and an accept price in and compare within."""
    if raw not in PRICED_CURRENCIES:
        raise CurrencyRefused(
            f"currency {raw!r} is not one this marketplace prices in "
            f"({', '.join(sorted(PRICED_CURRENCIES))})"
        )
    return raw


def parse_amount(label: str, raw: str) -> Decimal:
    """A price as the exact decimal it was written as — never through a float."""
    try:
        amount = Decimal(raw.strip())
    except InvalidOperation:
        raise PublishRefused(f"{label} {raw!r} is not a decimal amount") from None
    if not amount.is_finite() or amount < 0:
        raise PublishRefused(f"{label} must be a non-negative amount")
    return amount


def weekday(label: str) -> Weekday:
    """``mon`` … ``sun`` (any case, or the full name) as a :class:`Weekday`."""
    found = _WEEKDAYS.get(label.strip().lower()[:3])
    if found is None:
        raise PublishRefused(f"{label!r} is not a day of the week")
    return found


def wall_time(label: str) -> time:
    """``HH:MM`` as a wall-clock :class:`~datetime.time`."""
    try:
        parsed = time.fromisoformat(label.strip())
    except ValueError:
        raise PublishRefused(f"{label!r} is not a time of day (HH:MM)") from None
    return parsed


END_OF_DAY = "24:00"
"""How a dated span that runs to the midnight ending its date is written."""


def day_span(start: str, end: str) -> DaySpan:
    """A written ``start → end`` of one local date as the platform's
    :class:`~hyperdjango.windows.DaySpan` (``24:00`` or ``00:00`` as the end
    is the midnight that ends the date), refused by name."""
    closing = time(0) if end.strip() == END_OF_DAY else wall_time(end)
    try:
        return DaySpan(wall_time(start), closing)
    except (TypeError, ValueError) as exc:
        raise PublishRefused(str(exc)) from None


def spans_from_spec(spec: SpanSpec) -> tuple[WeeklySpan, ...]:
    """A written span as the platform's :class:`WeeklySpan` values, refused by name.

    With ``days`` the same ``start → end`` is repeated on each day (an end at or
    before the start ends the next day); otherwise it is the one span
    ``start_day start → end_day end``.
    """
    start, end = wall_time(spec.start), wall_time(spec.end)
    days = tuple(weekday(day) for day in spec.days)
    if not days and not (spec.start_day and spec.end_day):
        raise PublishRefused("a span names either its days or its start and end day")
    first = None if days else weekday(spec.start_day)
    last = None if days else weekday(spec.end_day)
    try:
        if first is None or last is None:
            return WeeklySpan.every(days, start, end)
        return (WeeklySpan(first, start, last, end),)
    except (TypeError, ValueError) as exc:
        raise PublishRefused(str(exc)) from None


def _minute_time(minute_of_day: int) -> time:
    return time(minute_of_day // 60, minute_of_day % 60)


def _span_from_minutes(start: int, end: int) -> WeeklySpan:
    return WeeklySpan(
        Weekday(start // MINUTES_PER_DAY),
        _minute_time(start % MINUTES_PER_DAY),
        Weekday(end // MINUTES_PER_DAY),
        _minute_time(end % MINUTES_PER_DAY),
    )


def weekly_window(window: PricingWindow, spans: Sequence[WindowSpan]) -> WeeklyWindow:
    """A stored window as the platform's :class:`WeeklyWindow` — built with
    all of its construction proofs. :func:`built_windows` builds each stored
    window once."""
    return WeeklyWindow(
        window.name,
        window.zone,
        tuple(_span_from_minutes(s.start_minute, s.end_minute) for s in spans),
    )


CATALOG_LOCK = "mkt_provider_catalog"
"""The name a provider's catalog is locked under while a listing, a
deployment, a window or a predicate of its is added: the count against its
cap and the insert are one decision."""

MAX_LISTINGS_PER_PROVIDER = 256
MAX_DEPLOYMENTS_PER_PROVIDER = 512
MAX_WINDOWS_PER_PROVIDER = 64
MAX_PREDICATES_PER_PROVIDER = 512
"""What one provider may hold of each. Every read of a provider's catalog
(``GET /api/provider``, its portal pages) returns all of it, so these caps are
what bound those reads; a provider past one is refused 409 by name."""


class CatalogFull(ValueError):
    """A provider already holds as many of a kind as it may."""


register_exception_status(CatalogFull, 409, safe_detail=True)


async def catalog_room(
    provider_id: int, what: str, held: QuerySet, cap: int, db
) -> None:
    """In the caller's transaction: take the provider's catalog lock and
    refuse (:class:`CatalogFull`, 409) when ``held`` — the provider's rows of
    one kind — already counts ``cap``. Held to COMMIT, so two concurrent adds
    cannot both see room for the last one."""
    await locked_key(db, CATALOG_LOCK, provider_id)
    if await held.using(db).count() >= cap:
        raise CatalogFull(
            f"this provider holds {cap} {what}, as many as one provider may; "
            "retire one first"
        )


async def create_window(
    provider: Provider, name: str, zone: str, spans: Sequence[WeeklySpan], *, db
) -> tuple[PricingWindow, WeeklyWindow]:
    """Store a named weekly window for ``provider``.

    The window is built as a :class:`WeeklyWindow` first, so a zone that does
    not exist, an empty window or two spans sharing a minute are refused
    before anything is written. Its spans are written in the window's own
    transaction and never again, so the window is immutable once visible.
    """
    try:
        built = WeeklyWindow(name, zone, tuple(spans))
    except (TypeError, ValueError) as exc:
        raise PublishRefused(str(exc)) from None
    if (
        await PricingWindow.objects.using(db)
        .filter(provider_id=provider.id, name=name)
        .first()
        is not None
    ):
        raise PublishRefused(f"a window named {name!r} already exists")
    async with db.transaction():
        await catalog_room(
            provider.id,
            "pricing windows",
            PricingWindow.objects.filter(provider_id=provider.id),
            MAX_WINDOWS_PER_PROVIDER,
            db,
        )
        window = PricingWindow(provider_id=provider.id, name=name, zone=zone)
        await window.save(db=db)
        await WindowSpan.objects.using(db).bulk_create(
            [
                WindowSpan(
                    window_id=window.id,
                    start_minute=span.start_minute,
                    end_minute=span.end_minute,
                )
                for span in built.spans
            ]
        )
    return window, built


async def built_windows(
    window_ids: set[int], db: Database | None = None
) -> dict[int, WeeklyWindow]:
    """The stored windows named by ``window_ids``, built, by id — each built
    once for the process and read back by identity afterwards."""
    shelf = _WINDOWS.on(db)
    found: dict[int, WeeklyWindow] = {}
    missing: list[int] = []
    for window_id in sorted(window_ids):
        built = shelf.get(window_id)
        if built is None:
            missing.append(window_id)
        else:
            found[window_id] = built
    if not missing:
        return found
    windows_qs = PricingWindow.objects.filter(id__in=missing)
    spans_qs = WindowSpan.objects.filter(window_id__in=missing)
    if db is not None:
        windows_qs = windows_qs.using(db)
        spans_qs = spans_qs.using(db)
    windows = await windows_qs.all()
    spans = await spans_qs.order_by("id").all()
    by_window: dict[int, list[WindowSpan]] = {}
    for span in spans:
        by_window.setdefault(span.window_id, []).append(span)
    for window in windows:
        found[window.id] = shelf.put(
            window.id, weekly_window(window, by_window.get(window.id, []))
        )
    return found


# ── Dated window exceptions ──────────────────────────────────────────────────


async def dated_windows(
    window_ids: Iterable[int], at: datetime, db: Database | None = None
) -> Mapping[int, WeeklyWindow]:
    """The windows of ``window_ids`` that have a dated exception on the date
    ``at`` falls on in their zone, each built WITH it — read fresh (one
    query, none when no window is named); the rest read their cached weekly
    pattern. What a quote, an accept and a rating put on the sale's facts
    (:attr:`~services.marketplace.policy.RequestFacts.dated`) and choose a
    card by (:meth:`OfferCards.card_at`)."""
    ids = set(window_ids)
    if not ids:
        return NO_DATED
    built = await built_windows(ids, db)
    rows = await days_on(
        {wid: local_date_of(window.zone, at) for wid, window in built.items()}, db
    )
    if not rows:
        return NO_DATED
    return {
        wid: with_day(built[wid], platform_exception(row)) for wid, row in rows.items()
    }


@dataclass(frozen=True, slots=True)
class DaySpec:
    """One window's exception on a date, as its provider states it."""

    window_id: int
    kind: DayKind
    spans: tuple[DaySpan, ...] = ()


async def upcoming_days(
    zones: Mapping[int, str], db: Database | None = None
) -> dict[int, list[WindowDay]]:
    """Every exception in force now of the windows of ``zones`` (window id →
    its zone) whose date has not begun in that zone, by window, in date
    order — what a card sells under on those dates, and what its provider
    may still end."""
    if not zones:
        return {}
    qs = (
        WindowDay.objects.filter(window_id__in=sorted(zones))
        .current()
        .order_by("local_date", "id")
    )
    rows = await (qs if db is None else qs.using(db)).all()
    found: dict[int, list[WindowDay]] = {}
    for row in rows:
        if not has_begun(zones[row.window_id], row.local_date):
            found.setdefault(row.window_id, []).append(row)
    return found


async def _upcoming_days(
    window_ids: set[int], windows: Mapping[int, WeeklyWindow], db
) -> dict[int, tuple[WindowException, ...]]:
    """:func:`upcoming_days` as the platform's exceptions."""
    rows = await upcoming_days({wid: windows[wid].zone for wid in window_ids}, db)
    return {
        wid: tuple(platform_exception(row) for row in held)
        for wid, held in rows.items()
    }


def _with_days(
    windows: Mapping[int, WeeklyWindow],
    days: Mapping[int, tuple[WindowException, ...]],
) -> dict[int, WeeklyWindow]:
    """``windows`` each built with its ``days`` (its weekly pattern alone
    when it has none) — refused by name when an exception cannot stand on
    it."""
    try:
        return {
            wid: window
            if not days.get(wid)
            else WeeklyWindow(window.name, window.zone, window.spans, days[wid])
            for wid, window in windows.items()
        }
    except (TypeError, ValueError) as exc:
        raise PublishRefused(str(exc)) from None


def _check_offer_windows(
    offer_id: int, card_windows: Sequence[int], windows: Mapping[int, WeeklyWindow]
) -> None:
    """An offer's windowed cards, their windows as they would stand, still
    choose exactly one card at every instant — refused by name when two
    would share a minute or a date would be left unpriced."""
    try:
        choice = WindowedChoice(
            tuple(WindowChoice(windows[wid], wid) for wid in card_windows)
        )
    except ValueError as exc:
        raise PublishRefused(f"offer {offer_id}: {exc}") from None
    if not choice.covers_week:
        raise PublishRefused(
            f"offer {offer_id}: its cards' windows would leave part of a date "
            "unpriced; set the other windows' exceptions for that date with it"
        )


async def _lock_catalog_routes(provider: Provider, db) -> None:
    """In the caller's transaction: every listing of ``provider`` locked, in
    id order (the lock every publish and rebuild takes) — a publish on any
    of them waits for this decision or has committed before it, so an
    exception is checked against every offer its windows price."""
    listings = (
        await Listing.objects.using(db)
        .filter(provider_id=provider.id)
        .order_by("id")
        .values_list("id", flat=True)
        .all()
    )
    for listing_id in listings:
        await lock_listing(listing_id, db)


async def _check_day(
    provider: Provider,
    local_date: date,
    candidate: Mapping[int, WindowException | None],
    db,
) -> None:
    """Every offer of ``provider`` still on sale (or scheduled) whose cards
    price by a window of ``candidate`` would still choose exactly one card at
    every instant of ``local_date`` with ``candidate`` in force (a window
    mapped to ``None`` keeps no exception on the date)."""
    cards = (
        await RateCard.objects.using(db)
        .filter(window_id__in=sorted(candidate))
        .values("offer_id")
        .all()
    )
    offer_ids = sorted({row["offer_id"] for row in cards})
    if not offer_ids:
        return
    open_offers = set(
        await Offer.objects.using(db)
        .filter(id__in=offer_ids)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=utc_now()))
        .values_list("id", flat=True)
        .all()
    )
    every = (
        await RateCard.objects.using(db)
        .filter(offer_id__in=sorted(open_offers), window_id__isnull=False)
        .order_by("id")
        .all()
        if open_offers
        else []
    )
    by_offer: dict[int, list[int]] = {}
    for card in every:
        if card.window_id is not None:
            by_offer.setdefault(card.offer_id, []).append(card.window_id)
    others = {wid for wids in by_offer.values() for wid in wids} - set(candidate)
    built = await built_windows(set(candidate) | others, db)
    held = await days_on({wid: local_date for wid in others}, db)
    days: dict[int, tuple[WindowException, ...]] = {
        wid: () if exception is None else (exception,)
        for wid, exception in candidate.items()
    }
    days.update({wid: (platform_exception(row),) for wid, row in held.items()})
    standing = _with_days(built, days)
    for offer_id, card_windows in sorted(by_offer.items()):
        _check_offer_windows(offer_id, card_windows, standing)


async def _owned_windows(
    provider: Provider, window_ids: Sequence[int], local_date: date, db
) -> dict[int, PricingWindow]:
    """``window_ids`` when every one is ``provider``'s (else the 404 of a
    window that does not exist) and ``local_date`` has not begun in its
    zone (else 400: what a window said for an instant that has passed never
    changes)."""
    rows = {
        w.id: w
        for w in await PricingWindow.objects.using(db)
        .filter(id__in=sorted(set(window_ids)), provider_id=provider.id)
        .all()
    }
    for window_id in window_ids:
        window = rows.get(window_id)
        if window is None:
            raise MarketNotFound(f"window {window_id} does not exist")
        if has_begun(window.zone, local_date):
            raise PublishRefused(
                f"{local_date.isoformat()} has begun in {window.zone}: a date's "
                "exceptions are set and ended before it begins"
            )
    return rows


async def set_window_days(
    provider: Provider,
    local_date: date,
    specs: Sequence[DaySpec],
    *,
    by: int | None,
    db,
) -> list[WindowDay]:
    """Put dated exceptions in force on ``local_date`` for one or more of
    ``provider``'s windows, together — a holiday on a peak / off-peak pair
    closes one window and opens the other all day in the same decision.

    Refused before anything is written: a window that is not the provider's
    (404), a date that has begun in a window's zone, an exception the
    platform refuses (an extra span sharing a minute with the weekly
    pattern, a closed date with spans …), a window holding
    :data:`~hyperdjango.windows.WINDOW_MAX_EXCEPTIONS` upcoming ones, and a
    set that would leave an offer's cards overlapping or a minute of the
    date unpriced (400, naming the offer); a window that already has one on
    the date is 409 (end it first). Under every one of the provider's
    listing locks, so no publish interleaves."""
    if not specs:
        raise PublishRefused("name at least one window's exception")
    ids = [spec.window_id for spec in specs]
    if len(set(ids)) != len(ids):
        raise PublishRefused("a window is named twice")
    exceptions: dict[int, WindowException] = {}
    for spec in specs:
        try:
            exceptions[spec.window_id] = WindowException(
                local_date, DAY_KINDS[spec.kind], spec.spans
            )
        except (TypeError, ValueError) as exc:
            raise PublishRefused(f"window {spec.window_id}: {exc}") from None
    async with db.transaction():
        await _lock_catalog_routes(provider, db)
        await _owned_windows(provider, ids, local_date, db)
        built = await built_windows(set(ids), db)
        upcoming = await _upcoming_days(set(ids), built, db)
        for wid in ids:
            if len(upcoming.get(wid, ())) >= WINDOW_MAX_EXCEPTIONS:
                raise PublishRefused(
                    f"window {wid} holds {WINDOW_MAX_EXCEPTIONS} upcoming "
                    "exceptions, as many as a window may"
                )
        # Each exception stands on its window (an extra span must not share
        # a minute with the weekly pattern) — whether or not a card uses it.
        _with_days(built, {wid: (e,) for wid, e in exceptions.items()})
        await _check_day(provider, local_date, exceptions, db)
        written = [
            await WindowDay.open(
                {"window_id": wid, "local_date": local_date},
                valid_until=None,
                db=db,
                kind=next(s.kind for s in specs if s.window_id == wid),
                minutes=stored_minutes(exceptions[wid]),
                created_by=by,
            )
            for wid in ids
        ]
        await book_inputs_moved(db, providers=(provider.id,))
    return written


async def end_window_days(
    provider: Provider,
    local_date: date,
    window_ids: Sequence[int],
    *,
    by: int | None,
    reason: str,
    db,
) -> list[WindowDay]:
    """End the exceptions of ``provider``'s ``window_ids`` on ``local_date``,
    together, before the date begins — the windows read their weekly pattern
    on it again. Refused as :func:`set_window_days` refuses (404 a window not
    the provider's, 400 a date that has begun, 400 an end that would leave an
    offer's cards overlapping or the date unpriced — end a pair together),
    and 400 for a window with no exception on the date."""
    if not window_ids:
        raise PublishRefused("name at least one window")
    if len(set(window_ids)) != len(window_ids):
        raise PublishRefused("a window is named twice")
    async with db.transaction():
        await _lock_catalog_routes(provider, db)
        await _owned_windows(provider, window_ids, local_date, db)
        held = await days_on({wid: local_date for wid in window_ids}, db)
        for wid in window_ids:
            if wid not in held:
                raise PublishRefused(
                    f"window {wid} has no exception on {local_date.isoformat()}"
                )
        await _check_day(provider, local_date, {wid: None for wid in window_ids}, db)
        ended: list[WindowDay] = []
        for wid in window_ids:
            closed = await WindowDay.close(
                {"window_id": wid, "local_date": local_date},
                by=by,
                reason=reason,
                db=db,
            )
            if closed is None:
                raise PublishRefused(
                    f"window {wid} has no exception on {local_date.isoformat()}"
                )
            ended.append(closed)
        await book_inputs_moved(db, providers=(provider.id,))
    return ended


async def compiled_predicates(
    predicate_ids: set[int], db: Database | None = None
) -> dict[int, CompiledPredicate]:
    """The stored predicates named by ``predicate_ids``, compiled, by id — each
    compiled once for the process (predicates are append-only)."""
    shelf = _PREDICATES.on(db)
    found: dict[int, CompiledPredicate] = {}
    missing: list[int] = []
    for predicate_id in sorted(predicate_ids):
        compiled = shelf.get(predicate_id)
        if compiled is None:
            missing.append(predicate_id)
        else:
            found[predicate_id] = compiled
    if not missing:
        return found
    qs = Predicate.objects.filter(id__in=missing)
    rows = await (qs if db is None else qs.using(db)).all()
    windows = await built_windows(
        {row.window_id for row in rows if row.window_id is not None}, db
    )
    # A predicate naming offer attributes compiles them against the
    # registry (its bits never change, so the compiled masks are kept).
    offer_codes = {
        code for row in rows for code in (*row.offer_require, *row.offer_forbid)
    }
    registry = (
        await registry_covering(offer_codes, db if db is not None else get_db())
        if offer_codes
        else None
    )
    for row in rows:
        window = None if row.window_id is None else windows[row.window_id]
        found[row.id] = shelf.put(row.id, compile_predicate(row, window, registry))
    return found


# ── Metrics and their sums ───────────────────────────────────────────────────


def metric_parts(code: str) -> frozenset[str]:
    """Every metric ``code`` is the sum of, transitively — ``tokens_out`` is
    ``content_tokens_out`` + ``reasoning_tokens``; ``tokens`` is those and
    ``tokens_in`` — from the platform's metric catalog. Empty for a metric
    no sum relates."""
    adapter = METRICS.get(code)
    if adapter is None or not adapter.parts:
        return frozenset()
    found: set[str] = set()
    for part in adapter.parts:
        found.add(part)
        found |= metric_parts(part)
    return frozenset(found)


def metric_totals(code: str) -> frozenset[str]:
    """Every sum ``code`` is a part of, transitively."""
    return frozenset(total for total in METRICS.names() if code in metric_parts(total))


def double_billed(metrics: Iterable[str]) -> list[str]:
    """Why pricing ``metrics`` together would bill a quantity twice: a sum
    priced beside a metric it sums (``tokens_out`` is content plus reasoning,
    so a card pricing ``tokens_out`` and ``reasoning_tokens`` bills every
    reasoning token twice). Empty when no priced metric is part of another.
    Price the parts (``content_tokens_out`` and ``reasoning_tokens``, each at
    its own price) or the total alone."""
    priced = set(metrics)
    found: list[str] = []
    for code in sorted(priced):
        inside = sorted(metric_parts(code) & priced)
        if inside:
            found.append(
                f"{code} is the sum of {' + '.join(metric_of(code).parts)}, and "
                f"pricing it beside {', '.join(inside)} bills "
                f"{'it' if len(inside) == 1 else 'them'} twice — price the parts, "
                f"or {code} alone"
            )
    return found


def _split_by_remainder(total: str, usage: Mapping[str, Decimal]) -> bool:
    """Whether ``usage`` states how ``total`` splits because its remainder is
    known: every part the report leaves unstated counts none of it
    (``tokens_in`` with ``cached_tokens_in`` unstated is all uncached)."""
    return any(
        part in usage and metric_of(part).remainder for part in metric_of(total).parts
    )


def unresolved_prices(priced: Iterable[str], usage: Mapping[str, Decimal]) -> list[str]:
    """The metrics a card prices that ``usage`` (every quantity a report
    states or implies, canonical) leaves unknown although it states a sum
    they are part of — a report of ``tokens_out`` alone to a request whose
    card prices ``content_tokens_out`` and ``reasoning_tokens`` says how much
    output there was and not what it cost. Refused where usage is taken:
    naming the parts, not guessing a split."""
    found: list[str] = []
    for code in sorted(set(priced) - set(usage)):
        stated = metric_totals(code) & set(usage)
        if any(_split_by_remainder(total, usage) for total in stated):
            continue
        if stated:
            # The narrowest sum stated: the one the metric is most directly
            # a part of (tokens_out, not tokens).
            total = min(stated, key=lambda sum_: (len(metric_parts(sum_)), sum_))
            found.append(
                f"the request's card prices {code}, and the usage states "
                f"{total} without its parts "
                f"({' + '.join(metric_of(total).parts)}); state them (0 when "
                "there are none)"
            )
    return found


def quantity_unit(code: str) -> str:
    """The unit a line's quantity of ``code`` is stated in: the metric's
    canonical unit (seconds, tokens, characters …), hours for a seat-hour,
    empty for a line that is no metric's (a credit)."""
    if code == SEAT_HOURS:
        return SEAT_HOUR_UNIT
    adapter = METRICS.get(code)
    return "" if adapter is None else adapter.canonical_unit


def usage_rows(quantities: Mapping[str, Decimal]) -> list[tuple[str, str, Decimal]]:
    """Canonical quantities by metric code as the ``(meter, dimension,
    quantity)`` rows a card's price lists cost, in code order. A metric the
    card does not price costs nothing and is left out of the cost
    (:meth:`~hyperdjango.pricing.PriceList.cost`)."""
    return [(USAGE_METER, code, q) for code, q in sorted(quantities.items())]


def declared_usage(
    tokens_in: int,
    tokens_out: int | None,
    quantities: Mapping[str, int] = _NO_QUANTITIES,
) -> dict[str, Decimal]:
    """What a declaration states before the call, as canonical quantities:
    the one request, the input tokens, the most output tokens it may produce
    (``tokens_out`` — a bound, not a measurement; ``None`` leaves the output
    out, as the authorized input lines do), every declared input quantity in
    its metric's reporting unit, and the sums they imply (``tokens``).
    Refused (:class:`~services.marketplace.policy.PolicyRefused`) for
    declared parts that exceed their declared sum."""
    declared: dict[str, int] = {REQUESTS: 1, TOKENS_IN: tokens_in}
    if tokens_out is not None:
        declared[TOKENS_OUT] = tokens_out
    declared.update(quantities)
    try:
        return dict(normalise_usage(declared).quantities)
    except UnitError as exc:
        raise PolicyRefused(f"the declaration: {exc}") from None


# ── Cards ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PricedRow:
    """A stored price row and the compiled predicate it is priced under.

    ``key`` (the row's party and dimension, :func:`price_key`) and
    ``row_id`` are the row's columns :meth:`LoadedCard.select` reads per
    call, held on this frozen value: a card kept for the process is pinned
    with its frozen graph, and the model row itself is not
    (``hyperdjango.immortal.pin_frozen_value``), so every thread reading them
    off the row contended on its count. The key is one string, whose hash is
    cached on it — a ``(PriceParty, str)`` tuple re-hashes the enum member
    through ``Enum.__hash__`` (an attribute read of the shared member) on
    every lookup."""

    row: RateCardPrice
    predicate: CompiledPredicate
    key: str
    row_id: int


def price_key(party: PriceParty, dimension: str) -> str:
    """The one-string key of a ``(party, dimension)`` a card prices."""
    return f"{party.value}:{dimension}"


def row_granularity(row: RateCardPrice) -> Granularity | None:
    """How a stored price turns a request's measured quantity into a
    billable one, or ``None`` when it prices the quantity as measured. Per
    use: every price rates one request's usage."""
    if row.increment is None:
        return None
    return Granularity(
        row.increment,
        row.increment_unit,
        row.minimum,
        row.rounding,
        GranularityScope.USE,
    )


def row_entry(row: RateCardPrice) -> RateCardEntry:
    """A stored price row as the platform's rate-card entry: bound to its
    metric (the canonical quantity converted into the row's unit exactly,
    after its granularity), or — a seat-hour — a plain price in hours."""
    price = Price(
        amount=row.amount, per=row.per, unit=row.unit, granularity=row_granularity(row)
    )
    if row.meter == CAPACITY_METER:
        return RateCardEntry(row.meter, row.dimension, price)
    return RateCardEntry.for_metric(row.meter, row.dimension, price)


def canonical_per(per: Decimal, unit: str) -> Decimal:
    """``per`` units of ``unit`` in the canonical unit of its dimension — how
    many canonical units one price covers, exactly."""
    return decimal_of_fraction(Fraction(per) * unit_of(unit).factor, "per")


@dataclass(frozen=True, slots=True)
class PriceSelection:
    """The price rows in force for one sale on one card: one row per
    ``(party, dimension)`` the card prices, as price lists per party.

    ``priced`` — the metrics the customer's side prices: a declaration's
    rows are cut to them, so a quote line costs only what the card sells.

    ``stand_ins`` — for every REPORTED sum the customer's side does not
    price and some of whose parts it does (``tokens_out`` on a card pricing
    ``content_tokens_out`` and ``reasoning_tokens``): the sum, those priced
    parts, and every part it sums. A quote that declares the sum (the most
    output tokens) prices it at the dearest of those parts, the bound of
    what the call may cost. A derived sum (``tokens``) never stands in: a
    declaration states it only through its parts, which price it."""

    customer: PriceList
    provider: PriceList | None
    rows: tuple[RateCardPrice, ...]
    priced: frozenset[str] = frozenset()
    stand_ins: tuple[tuple[str, tuple[str, ...], frozenset[str]], ...] = ()

    def row(self, party: PriceParty, dimension: str) -> RateCardPrice | None:
        """The row pricing ``dimension`` for ``party`` in this selection."""
        for row in self.rows:
            if row.party is party and row.dimension == dimension:
                return row
        return None

    def declared_rows(
        self,
        declared: Mapping[str, Decimal],
        rows: list[tuple[str, str, Decimal]],
    ) -> list[tuple[str, str, Decimal]]:
        """``rows`` (:func:`usage_rows` of ``declared``) cut to the metrics
        this selection prices, and each declared sum it prices only by its
        parts priced at the dearest of them — when none of its parts is
        declared itself."""
        priced = self.priced
        kept = [row for row in rows if row[1] in priced]
        for total, parts, sums in self.stand_ins:
            q = declared.get(total)
            if q is None or not q or not sums.isdisjoint(declared):
                continue
            dearest = ""
            most = Decimal(-1)
            for part in parts:
                entry = self.customer.card.entry_for(USAGE_METER, part)
                if entry is None:
                    continue
                amount = entry.amount_for(q)
                if amount > most:
                    dearest, most = part, amount
            if dearest:
                kept.append((USAGE_METER, dearest, q))
        return kept


def price_list(card: RateCard, prices: Sequence[RateCardPrice]) -> PriceList:
    """Price rows of one party of a stored card as a pricing
    :class:`PriceList` of metric-bound entries (:func:`row_entry`)."""
    return PriceList(
        PricingRateCard(
            entries=tuple(row_entry(p) for p in prices),
            currency=card.currency,
        ),
    )


def _stand_ins(
    priced: frozenset[str],
) -> tuple[tuple[str, tuple[str, ...], frozenset[str]], ...]:
    """Every reported sum ``priced`` does not contain whose parts it prices
    some of: ``(sum, the priced parts, every part it sums)``."""
    found: list[tuple[str, tuple[str, ...], frozenset[str]]] = []
    for total in sorted(METRICS.names()):
        if total in priced or metric_of(total).measured_by is MeasuredBy.DERIVED:
            continue
        sums = metric_parts(total)
        parts = tuple(sorted(sums & priced))
        if parts:
            found.append((total, parts, sums))
    return tuple(found)


def price_selection(card: RateCard, rows: Sequence[RateCardPrice]) -> PriceSelection:
    """One row per ``(party, dimension)`` as a :class:`PriceSelection`."""
    customer = [row for row in rows if row.party is PriceParty.CUSTOMER]
    provider = [row for row in rows if row.party is PriceParty.PROVIDER]
    priced = frozenset(row.dimension for row in customer if row.meter == USAGE_METER)
    return PriceSelection(
        price_list(card, customer),
        price_list(card, provider) if provider else None,
        tuple(rows),
        priced,
        _stand_ins(priced),
    )


def _row_json(priced: PricedRow) -> dict[str, JSONValue]:
    row = priced.row
    grain = row_granularity(row)
    return {
        "meter": row.meter,
        "dimension": row.dimension,
        "amount": str(quantity(row.amount)),
        "per": str(quantity(row.per)),
        "unit": row.unit,
        "granularity": None if grain is None else grain.describe(),
        "party": row.party.value,
        "predicate": priced.predicate.code,
        "phase": priced.predicate.phase.value,
    }


@dataclass(frozen=True, slots=True)
class LoadedCard:
    """A stored card, ready to quote and rate.

    ``base`` is the selection under the ``any`` predicate (what a quote uses
    when no override applies), built once. ``overrides`` are the rows under
    other predicates; ``input_overrides`` the ones that can apply before the
    output is known. :meth:`select` asks the one matcher which of them hold.
    """

    card: RateCard
    rows: tuple[PricedRow, ...]
    window: WeeklyWindow | None
    base: PriceSelection
    overrides: tuple[PricedRow, ...]
    input_overrides: tuple[PricedRow, ...]
    priced: frozenset[str] = frozenset()
    """The metrics this card sells the customer — its base rows (a zero
    included). A billable metric outside it that no priced metric sums or
    is a part of is not sold on this card: recorded, listed as unpriced,
    rated at nothing (:meth:`covers`)."""
    selections: dict[tuple[int, ...], PriceSelection] = field(
        default_factory=dict, compare=False, repr=False
    )
    """The selections :meth:`select` has built, by the override rows they
    chose (their ids, sorted). A card's rows never change (append-only), so a
    selection is a pure function of that set; bounded by
    :data:`SELECTIONS_PER_CARD` (past it a selection is built and not kept).
    Keyed by a sorted tuple, not a frozenset: comparing a lookup's key with
    a stored frozenset takes the stored set's per-object lock on a
    free-threaded build, so every thread reading one card's selection
    queued on it; a tuple compares without one."""

    def window_ids(self) -> set[int]:
        """The windows this card's override predicates match on — what a
        rating of a sale on it reads dated exceptions for."""
        return {
            priced.predicate.window_id
            for priced in self.overrides
            if priced.predicate.window_id is not None
        }

    def covers(self, code: str) -> bool:
        """Whether usage of ``code`` is billed on this card: it prices the
        metric, a sum it is a part of, or parts it sums (``tokens_out`` is
        covered by a card pricing content and reasoning tokens, and they by
        one pricing ``tokens_out``)."""
        if code in self.priced:
            return True
        return bool((metric_parts(code) | metric_totals(code)) & self.priced)

    def select(
        self,
        facts: RequestFacts,
        listing_id: int,
        offer_mask: int,
        spot: SpotPrices | None = None,
    ) -> PriceSelection:
        """The rows in force for ``facts`` on ``listing_id``, sold on an offer
        whose deployment's attribute mask is ``offer_mask``: each base row,
        replaced by the highest-ranked override whose predicate matches (an
        output-phase override only when ``facts.settled``). Built once per set
        of chosen overrides and read back after, so a quote line or a rating
        whose override matches builds no price lists.

        ``spot`` is the ask overlay: the spot prices of one tick, which
        replace the amounts of the base rows of the metrics they price — same
        unit, ``per`` and granularity (:func:`spot_selection`)."""
        chosen = self._chosen(facts, listing_id, offer_mask)
        return chosen if spot is None else spot_selection(self, chosen, spot)

    def list_selection(self, spot: SpotPrices | None = None) -> PriceSelection:
        """What the offer is LISTED at: the base rows (the ``any``
        predicate's — before any request's overrides) with ``spot``'s
        amounts laid over them, as :meth:`select` lays them. Pure; built per
        call (the order book's job reads it once per offer per recompute)."""
        return (
            self.base if spot is None else build_spot_selection(self, self.base, spot)
        )

    def _chosen(
        self, facts: RequestFacts, listing_id: int, offer_mask: int
    ) -> PriceSelection:
        """:meth:`select` with no overlay."""
        overrides = self.overrides if facts.settled else self.input_overrides
        if not overrides:
            return self.base
        chosen: dict[str, PricedRow] = {}
        for priced in overrides:
            if not priced.predicate.matches(facts, listing_id, offer_mask):
                continue
            held = chosen.get(priced.key)
            if held is None or priced.predicate.rank > held.predicate.rank:
                chosen[priced.key] = priced
        if not chosen:
            return self.base
        rows = tuple(sorted(priced.row_id for priced in chosen.values()))
        known = self.selections.get(rows)
        if known is not None:
            return known
        in_force: list[RateCardPrice] = []
        for row in self.base.rows:
            override = chosen.get(price_key(row.party, row.dimension))
            in_force.append(row if override is None else override.row)
        built = price_selection(self.card, in_force)
        # The store is the rare path (once per set of overrides per card), so
        # it takes the one lock: the first build stored wins and every caller
        # after reads that one object. A card the offer-card cache keeps is
        # pinned and lives for the process, and what it keeps does too, so it
        # is pinned with its frozen graph before it is stored (rule 3 of
        # hyperdjango.immortal: a value written into a pinned container later
        # is ordinary, and every thread reading it contends on its count). A
        # card of an ended offer (the evicting LRU) or one served uncached is
        # garbage once evicted or after the call — nothing it keeps may be
        # pinned.
        with _SELECTIONS_LOCK:
            known = self.selections.get(rows)
            if known is not None:
                return known
            if len(self.selections) < SELECTIONS_PER_CARD:
                if is_immortal(self):
                    pin_frozen_value(rows)
                    pin_frozen_value(built)
                self.selections[rows] = built
        return built

    def to_json(self) -> dict[str, JSONValue]:
        """The card as stored — every price as its exact decimal string in its
        unit, with its granularity, each under the code of its predicate."""
        return {
            "id": self.card.id,
            "name": self.card.name,
            "currency": self.card.currency,
            "window": None if self.window is None else self.window.name,
            "window_id": self.card.window_id,
            "prices": [_row_json(priced) for priced in self.rows],
        }


def loaded_card(
    card: RateCard,
    rows: Sequence[RateCardPrice],
    window: WeeklyWindow | None,
    predicates: Mapping[int, CompiledPredicate],
) -> LoadedCard:
    """A stored card, its rows and their compiled predicates as a
    :class:`LoadedCard`, with its base selection built."""
    priced = tuple(
        PricedRow(
            row,
            predicates[row.predicate_id],
            price_key(row.party, row.dimension),
            row.id,
        )
        for row in rows
    )
    base = [p.row for p in priced if p.predicate.code == ANY]
    overrides = tuple(p for p in priced if p.predicate.code != ANY)
    return LoadedCard(
        card,
        priced,
        window,
        price_selection(card, base),
        overrides,
        tuple(p for p in overrides if p.predicate.phase is not PredicatePhase.OUTPUT),
        frozenset(
            row.dimension
            for row in base
            if row.party is PriceParty.CUSTOMER and row.meter == USAGE_METER
        ),
    )


# ── Spot overlay: a tick's amounts on a card's rows ──────────────────────────

SPOT_OVERLAYS_PER_THREAD = 4096
"""Overlaid selections one thread keeps (by card, tick and chosen rows).
Past it the selection kept longest gives way (a tick churns every few
minutes, so the oldest is the one a quote is least likely to ask for); these
are never pinned and never shared."""

_OVERLAYS = ThreadBoundedMap[
    tuple[int, int, tuple[int, ...]], tuple[LoadedCard, PriceSelection]
]("marketplace.spot_overlays", SPOT_OVERLAYS_PER_THREAD)


def _with_amount(row: RateCardPrice, amount: Decimal) -> RateCardPrice:
    """``row`` with another amount and everything else its own — the unit,
    ``per``, granularity, party, predicate and id (the ledger line of a spot
    sale names the card's row, and the snapshot names the tick)."""
    return RateCardPrice(
        id=row.id,
        rate_card_id=row.rate_card_id,
        meter=row.meter,
        dimension=row.dimension,
        amount=amount,
        per=row.per,
        unit=row.unit,
        party=row.party,
        predicate_id=row.predicate_id,
        increment=row.increment,
        increment_unit=row.increment_unit,
        minimum=row.minimum,
        rounding=row.rounding,
    )


def _spot_amount(spot: SpotPrices, party: PriceParty, dimension: str) -> Decimal | None:
    if party is PriceParty.CUSTOMER:
        return spot.customer(dimension)
    return spot.provider(dimension)


def build_spot_selection(
    card: LoadedCard, chosen: PriceSelection, spot: SpotPrices
) -> PriceSelection:
    """``chosen`` (the rows :meth:`LoadedCard.select` chose) with the tick's
    amounts in place of the card's — pure.

    A BASE row of a metric the tick prices takes the tick's amount for its
    party (the customer's ask; the provider's own under a spread contract).
    An input-phase override keeps its amount: it applies on top of the ask
    as it applies on top of the card. An output-phase override is capped at
    the ask — where it would charge more per canonical unit than the spot
    base does, the base row at the tick's amount is in force instead — so a
    settled condition (a filtered completion at zero) never costs more than
    the ask. The unit, ``per``, granularity and currency are the card's:
    a tick moves amounts, never the structure they are priced in."""
    base_ids = {row.id for row in card.base.rows}
    phases = {priced.row_id: priced.predicate.phase for priced in card.overrides}
    base_by_key = {price_key(row.party, row.dimension): row for row in card.base.rows}
    rows: list[RateCardPrice] = []
    for row in chosen.rows:
        amount = _spot_amount(spot, row.party, row.dimension)
        if amount is None:
            rows.append(row)
        elif row.id in base_ids:
            rows.append(_with_amount(row, amount))
        elif phases.get(row.id) is PredicatePhase.OUTPUT:
            base = base_by_key[price_key(row.party, row.dimension)]
            capped = Fraction(row.amount) / Fraction(canonical_per(row.per, row.unit))
            ask = Fraction(amount) / Fraction(canonical_per(base.per, base.unit))
            rows.append(row if capped <= ask else _with_amount(base, amount))
        else:
            rows.append(row)
    return price_selection(card.card, rows)


def spot_selection(
    card: LoadedCard, chosen: PriceSelection, spot: SpotPrices
) -> PriceSelection:
    """:func:`build_spot_selection`, kept per thread by the card, the tick and
    the chosen rows: a tick is immutable, so a selection built for it is
    exact for as long as it is kept. The entry holds the card, so the card's
    identity in the key names no other card while the entry lives."""
    cache = _OVERLAYS.mine()
    rows: tuple[int, ...] = (
        () if chosen is card.base else tuple(row.id for row in chosen.rows)
    )
    key = (id(card), spot.tick_id, rows)
    held = cache.get(key)
    if held is not None and held[0] is card:
        return held[1]
    built = build_spot_selection(card, chosen, spot)
    cache[key] = (card, built)
    return built


# ── Spread pricing: which cards can be rated with no take ────────────────────


@dataclass(frozen=True, slots=True)
class PricePoint:
    """One price a card states for one party and metric, and the override
    predicate it is under (``None`` is the card's base price). ``per`` is in
    the metric's CANONICAL unit (a price per million tokens is per 1,000,000;
    one per minute is per 60 seconds), so two prices of one metric written
    in different units compare exactly."""

    party: PriceParty
    dimension: str
    amount: Decimal
    per: Decimal
    predicate: CompiledPredicate | None

    @property
    def label(self) -> str:
        return "base" if self.predicate is None else self.predicate.code


def card_points(card: LoadedCard) -> list[PricePoint]:
    """A stored card's usage prices as :class:`PricePoint` values — every
    row but the seat-hour (a reservation's price, billed at purchase and
    checked there, never part of a request's sale)."""
    return [
        PricePoint(
            priced.row.party,
            priced.row.dimension,
            priced.row.amount,
            canonical_per(priced.row.per, priced.row.unit),
            None if priced.predicate.code == ANY else priced.predicate,
        )
        for priced in card.rows
        if priced.row.meter == USAGE_METER
    ]


def _price_unit(price: MetricPrice) -> str:
    """The unit ``price`` is written in: its own, or its metric's canonical
    unit."""
    return price.unit or metric_of(price.metric).canonical_unit


def spec_base_points(card: CardSpec) -> list[PricePoint]:
    """A card's base prices as a publisher states them (under ``any``): each
    metric's customer price and — when stated — the provider's."""
    points: list[PricePoint] = []
    for price in card.prices:
        per = canonical_per(price.per, _price_unit(price))
        points.append(
            PricePoint(PriceParty.CUSTOMER, price.metric, price.amount, per, None)
        )
        if price.provider_amount is not None:
            points.append(
                PricePoint(
                    PriceParty.PROVIDER, price.metric, price.provider_amount, per, None
                )
            )
    return points


def _base_price(card: CardSpec, metric: str) -> MetricPrice | None:
    """The base price ``card`` states for ``metric``."""
    for price in card.prices:
        if price.metric == metric:
            return price
    return None


def _override_point(
    card: CardSpec, override: OverrideSpec, predicate: CompiledPredicate
) -> PricePoint:
    """An override as a :class:`PricePoint`: in its base price's unit, per
    the base price's ``per`` unless it states its own."""
    base = _base_price(card, override.metric)
    if base is None:
        raise PublishRefused(
            f"card {card.name!r}: {override.metric!r} is not a metric this card prices"
        )
    per = base.per if override.per is None else override.per
    return PricePoint(
        override.party,
        override.metric,
        override.amount,
        canonical_per(per, _price_unit(base)),
        predicate,
    )


def spec_points(
    card: CardSpec, predicates: Mapping[int, CompiledPredicate]
) -> list[PricePoint]:
    """A card as a publisher states it, as :class:`PricePoint` values: its
    base prices and its overrides."""
    return spec_base_points(card) + [
        _override_point(card, o, predicates[o.predicate_id]) for o in card.overrides
    ]


def _unit_above(a: PricePoint, b: PricePoint) -> bool:
    """Whether ``a`` prices a unit above ``b`` — exact, cross-multiplied."""
    return PRICING_CONTEXT.multiply(a.amount, b.per) > PRICING_CONTEXT.multiply(
        b.amount, a.per
    )


def _chosen_when(
    choice: PricePoint, party: Sequence[PricePoint]
) -> tuple[set[int], set[int]]:
    """For ``choice`` to be the row :meth:`LoadedCard.select` picks for its
    party and dimension: the override predicates that must match (its own),
    and the ones that must not (every override of the same party and
    dimension that outranks it — for the base row, every override)."""
    must = set() if choice.predicate is None else {choice.predicate.id}
    must_not = {
        other.predicate.id
        for other in party
        if other.predicate is not None
        and (choice.predicate is None or other.predicate.rank > choice.predicate.rank)
    }
    return must, must_not


def spread_shortfalls(points: Sequence[PricePoint]) -> list[str]:
    """Why a card can never be rated under spread pricing (a contract with no
    take): the provider is owed its own rows there and the platform keeps
    ``c − p``, so a card with no provider prices says nothing about what the
    provider is owed, and any sale in which the provider's row for a
    metric prices a unit above the customer's leaves a negative spread no
    account absorbs. Empty when every sale balances.

    Which rows a sale selects is the one matcher's: per party and metric
    the highest-ranked matching override, else the base row. A (customer row,
    provider row) pair can be selected together exactly when no predicate
    must both match and not match for it — each override predicate is taken
    as able to match or not independently, so a customer-only override with
    no provider counterpart under the same predicate (the provider's base
    still owed while the customer pays the override) is found, and an
    override priced on both sides under one predicate is not.

    PER METRIC: every metric the card sells the customer is judged on its
    own, and one the customer pays for with no provider row at all is found
    too: the rater would have nothing to say the provider is owed for it.
    Both sides of one metric share its unit and granularity, so they bill
    the same quantity and comparing their unit prices is the whole test.
    """
    if not any(p.party is PriceParty.PROVIDER for p in points):
        return [
            "the card has no provider prices: nothing says what the provider is owed"
        ]
    found: list[str] = []
    dimensions = sorted({p.dimension for p in points if p.party is PriceParty.CUSTOMER})
    for dimension in dimensions:
        customer = [
            p
            for p in points
            if p.party is PriceParty.CUSTOMER and p.dimension == dimension
        ]
        provider = [
            p
            for p in points
            if p.party is PriceParty.PROVIDER and p.dimension == dimension
        ]
        if not provider:
            found.append(
                f"{dimension}: the customer pays for it and the card states no "
                "provider price for it — nothing says what the provider is owed"
            )
            continue
        unit = metric_of(dimension).canonical_unit
        for c in customer:
            c_must, c_not = _chosen_when(c, customer)
            for p in provider:
                if not _unit_above(p, c):
                    continue
                p_must, p_not = _chosen_when(p, provider)
                if (c_must | p_must) & (c_not | p_not):
                    continue
                found.append(
                    f"{dimension}: the provider is owed {quantity(p.amount)} per "
                    f"{quantity(p.per)} {unit} ({p.label}) where the customer pays "
                    f"{quantity(c.amount)} per {quantity(c.per)} {unit} ({c.label})"
                )
    return found


@dataclass(frozen=True, slots=True)
class OfferCards:
    """Every card of one offer, and how an instant chooses between them —
    ``choice`` is built once, with its overlap proof, when the cards are."""

    offer_id: int
    cards: tuple[LoadedCard, ...]
    choice: WindowedChoice[LoadedCard] | None

    def card_at(
        self, at: datetime, dated: Mapping[int, WeeklyWindow] = NO_DATED
    ) -> LoadedCard | None:
        """The card in force at ``at``: the unwindowed card, or the one whose
        window's wall clock contains ``at`` — each window as it stands on
        that date (``dated``: the windows with a dated exception then, built
        with it; the cached weekly pattern otherwise). ``None`` only for an
        offer whose windows leave a gap, which publishing and the exception
        verbs refuse."""
        if self.choice is None:
            return self.cards[0] if self.cards else None
        match = self._choice_on(self.choice, dated).pick(at)
        return match.value if isinstance(match, WindowMatch) else None

    def next_change(
        self, at: datetime, dated: Mapping[int, WeeklyWindow] = NO_DATED
    ) -> datetime | None:
        """The first instant after ``at`` at which the card in force may
        change — ``None`` for an unwindowed offer: the choice's next window
        flip, and no later than the next local midnight of its zone (a dated
        exception holds for a whole local date, so the next date may choose
        otherwise)."""
        if self.choice is None:
            return None
        flip = self._choice_on(self.choice, dated).next_change(at)
        zone = zone_info(self.choice.zone)
        local = local_reading(at, zone)
        midnight = datetime.combine(
            local.date() + timedelta(days=1), time(0), tzinfo=zone
        ).astimezone(UTC)
        return midnight if flip is None else min(flip, midnight)

    @staticmethod
    def _choice_on(
        choice: WindowedChoice[LoadedCard], dated: Mapping[int, WeeklyWindow]
    ) -> WindowedChoice[LoadedCard]:
        if dated and any(c.value.card.window_id in dated for c in choice.choices):
            # A date with an exception: the choice built for it, proofs and
            # all (a handful of windows; the weekly one stays cached).
            return WindowedChoice(
                tuple(
                    WindowChoice(dated.get(c.value.card.window_id, c.window), c.value)
                    for c in choice.choices
                )
            )
        return choice

    def window_ids(self) -> set[int]:
        """Every window this offer's cards are chosen or priced by: the
        cards' own and their override predicates'."""
        found = {c.card.window_id for c in self.cards if c.card.window_id is not None}
        for card in self.cards:
            found |= card.window_ids()
        return found

    def card(self, rate_card_id: int) -> LoadedCard | None:
        """The card whose id is ``rate_card_id``, if it is one of these."""
        for loaded in self.cards:
            if loaded.card.id == rate_card_id:
                return loaded
        return None


def assemble_offer_cards(
    offer_id: int,
    cards: Sequence[RateCard],
    prices_by_card: Mapping[int, Sequence[RateCardPrice]],
    windows: Mapping[int, WeeklyWindow],
    predicates: Mapping[int, CompiledPredicate],
) -> OfferCards:
    """One offer's stored cards as :class:`OfferCards` — pure; what
    :func:`load_offer_cards` builds once per offer."""
    loaded = tuple(
        loaded_card(
            card,
            prices_by_card.get(card.id, ()),
            None if card.window_id is None else windows[card.window_id],
            predicates,
        )
        for card in cards
    )
    windowed = tuple(
        WindowChoice(card.window, card) for card in loaded if card.window is not None
    )
    return OfferCards(offer_id, loaded, WindowedChoice(windowed) if windowed else None)


async def load_offer_cards(
    offer_ids: Sequence[int], db: Database | None = None
) -> dict[int, OfferCards]:
    """The cards of each offer, with their prices, predicates and windows.

    An offer seen before is read back built, by identity, with no query; the
    rest are read in one batch (cards, prices, then any window or predicate
    not yet built) and built once. Only an offer still on sale (or yet to be)
    is kept on the pinned shelf: one whose span has ended goes to the small
    evicting LRU of ended offers (:data:`ENDED_CARDS_CAPACITY`) instead, so
    it never holds a slot a live offer needs (:data:`OFFER_CARDS_CAPACITY`).
    """
    shelf = _OFFER_CARDS.on(db)
    found: dict[int, OfferCards] = {}
    missing: list[int] = []
    for offer_id in sorted(set(offer_ids)):
        cached = shelf.get(offer_id)
        if cached is None:
            cached = ENDED_CARDS.get((shelf.source, offer_id))
        if cached is None:
            missing.append(offer_id)
        else:
            found[offer_id] = cached
    if not missing:
        return found
    cards_qs = RateCard.objects.filter(offer_id__in=missing)
    if db is not None:
        cards_qs = cards_qs.using(db)
    cards = await cards_qs.order_by("id").all()
    if not cards:
        return found
    prices_qs = RateCardPrice.objects.filter(rate_card_id__in=[c.id for c in cards])
    if db is not None:
        prices_qs = prices_qs.using(db)
    prices = await prices_qs.order_by("id").all()
    unregistered = {
        p.dimension
        for p in prices
        if p.meter == USAGE_METER and METRICS.get(p.dimension) is None
    }
    if unregistered:
        # A metric the operator defined in another process: its adapter is
        # registered from its catalog row before a card binds a price to it.
        await load_metrics(unregistered, db)
    windows = await built_windows(
        {c.window_id for c in cards if c.window_id is not None}, db
    )
    predicates = await compiled_predicates({p.predicate_id for p in prices}, db)
    prices_by_card: dict[int, list[RateCardPrice]] = {}
    for price in prices:
        prices_by_card.setdefault(price.rate_card_id, []).append(price)
    grouped: dict[int, list[RateCard]] = {}
    for card in cards:
        grouped.setdefault(card.offer_id, []).append(card)
    ended = await _ended_offers(list(grouped), db)
    for offer_id, offer_cards in grouped.items():
        built = assemble_offer_cards(
            offer_id, offer_cards, prices_by_card, windows, predicates
        )
        if offer_id in ended:
            ENDED_CARDS.put((shelf.source, offer_id), built)
            found[offer_id] = built
        else:
            found[offer_id] = shelf.put(offer_id, built)
    return found


async def _ended_offers(offer_ids: Sequence[int], db: Database | None) -> set[int]:
    """Which of ``offer_ids`` are off sale for good: their span ended at or
    before now. An offer only ever ends earlier (the ledger is frozen: a
    close cuts the span short, never re-opens it), so an ended offer is never
    live again and its built cards are never worth a slot."""
    qs = Offer.objects.filter(
        id__in=sorted(offer_ids), valid_until__isnull=False, valid_until__lte=utc_now()
    )
    rows = await (qs if db is None else qs.using(db)).values("id").all()
    return {row["id"] for row in rows}


async def load_card(rate_card_id: int, db: Database | None = None) -> LoadedCard:
    """One stored card by id, with its prices, predicates and window — what a
    request's snapshot froze. Cards and prices are append-only, so the card
    loaded now is the card that was quoted at accept (and, once its offer has
    been loaded, the same object)."""
    cards_qs = RateCard.objects.filter(id=rate_card_id)
    if db is not None:
        cards_qs = cards_qs.using(db)
    card = await cards_qs.first()
    if card is None:
        raise MarketNotFound(f"rate card {rate_card_id} does not exist")
    loaded = (await load_offer_cards([card.offer_id], db))[card.offer_id]
    found = loaded.card(rate_card_id)
    if found is None:
        raise MarketNotFound(f"rate card {rate_card_id} does not exist")
    return found


MAX_CARD_METRICS = 32
"""Metrics one card may price — more than the catalog's billable quantities
today, and a bound on what one publish writes."""


def _check_cards(
    cards: Sequence[CardSpec],
    windows: Mapping[int, WeeklyWindow],
    predicates: Mapping[int, CompiledPredicate],
    provider: Provider,
    reserved: bool = False,
    catalog: Mapping[str, MetricDefinition] | None = None,
) -> None:
    """Refuse a set of cards that would leave an instant with no price or two,
    a metric a card cannot sell, a price that would bill a quantity twice, or
    an override that cannot apply.

    One card with no window prices every instant. Otherwise every card names a
    window, the windows share a zone and no minute (the platform's
    :class:`WindowedChoice` refuses the rest by name), and together they cover
    the whole week — an offer on sale at an instant no card prices would be
    an offer with no price. A card prices at least one metric, each a
    billable quantity of the catalog (``catalog`` — the metric catalog's rows
    for the codes the cards name) that a caller is billed for (not internal
    processing), named once, in a unit of its dimension, never beside a sum
    it is part of (:func:`_check_metric_prices`). An override names a
    predicate the provider may use (its own or the platform's), a metric and
    a party the card has a base price for, at most once per predicate,
    metric and party. ``reserved`` — the offer is in a mode that sells
    reserved capacity: every card prices a seat-hour (a reservation bought
    at any instant has a price), and a card of any other offer prices none.
    """
    if not cards:
        raise PublishRefused("an offer needs at least one rate card")
    names = [card.name for card in cards]
    if len(set(names)) != len(names):
        raise PublishRefused("two rate cards of one offer share a name")
    for card in cards:
        _check_seat_prices(card, reserved)
        if card.currency not in PRICED_CURRENCIES:
            raise PublishRefused(
                f"currency {card.currency!r} is not one this marketplace prices in "
                f"({', '.join(sorted(PRICED_CURRENCIES))})"
            )
        _check_metric_prices(card, {} if catalog is None else catalog)
        _check_overrides(card, predicates, provider)
        if any(price.provider_amount is not None for price in card.prices):
            # Provider prices are what the provider is owed under a spread
            # contract (a take contract never reads them); a set of them that
            # some sale would owe above what the customer pays can never be
            # rated, so it is refused here rather than at every accept.
            shortfalls = spread_shortfalls(spec_points(card, predicates))
            if shortfalls:
                raise PublishRefused(
                    f"card {card.name!r}: its provider prices would be owed above "
                    f"what the customer pays — {'; '.join(shortfalls)}"
                )
    check_card_windows(cards, windows)


def check_card_windows(
    cards: Sequence[CardSpec], windows: Mapping[int, WeeklyWindow]
) -> None:
    """One card with no window prices every instant; otherwise every card
    names a window, the windows share a zone and no minute, and together they
    cover the whole week and every dated exception's date (``windows`` are
    built with their upcoming exceptions) — refused by name otherwise."""
    windowed = [card for card in cards if card.window_id is not None]
    if not windowed:
        if len(cards) > 1:
            raise PublishRefused(
                "several rate cards on one offer must each name a window; "
                "an offer without windows has exactly one card"
            )
        return
    if len(windowed) != len(cards):
        raise PublishRefused(
            "an offer's cards are all windowed or it has one unwindowed card"
        )
    try:
        choice = WindowedChoice(
            tuple(
                WindowChoice(windows[card.window_id], card.name)
                for card in windowed
                if card.window_id is not None
            )
        )
    except ValueError as exc:
        raise PublishRefused(str(exc)) from None
    if not choice.covers_week:
        raise PublishRefused(
            "the cards' windows leave part of the week unpriced; together they "
            "must cover every minute of it"
        )


def _check_seat_prices(card: CardSpec, reserved: bool) -> None:
    """A card's seat-hour prices: present exactly on an offer that sells
    reserved capacity, non-negative, and — when the provider states its own —
    never above the customer's, so a spread contract can always rate it."""
    provider_seat = card.provider_seat_hour
    if not reserved:
        if card.seat_hour is not None or provider_seat is not None:
            raise PublishRefused(
                f"card {card.name!r}: a seat-hour price is for an offer in a mode "
                "that sells reserved capacity"
            )
        return
    if card.seat_hour is None:
        raise PublishRefused(
            f"card {card.name!r}: an offer that sells reserved capacity prices a "
            "seat-hour on every card"
        )
    for label, amount in (
        ("seat_hour", card.seat_hour),
        ("provider seat_hour", provider_seat),
    ):
        if amount is not None and (not amount.is_finite() or amount < 0):
            raise PublishRefused(
                f"card {card.name!r}: {label} must be a non-negative amount"
            )
    if provider_seat is not None and provider_seat > card.seat_hour:
        raise PublishRefused(
            f"card {card.name!r}: the provider's seat-hour price {provider_seat} is "
            f"above the customer's {card.seat_hour}"
        )


PER_BILLION = Decimal(1_000_000_000)
"""The most units one price may be stated per."""


def _check_per(card: CardSpec, label: str, per: Decimal) -> None:
    """A price's unit count: a whole number of its unit, 1 to a billion — 1
    for an image, a call or a minute, a thousand for characters, a million
    for tokens."""
    if not per.is_finite() or per <= 0 or per != per.to_integral_value():
        raise PublishRefused(
            f"card {card.name!r}: {label} per must be a whole number of units above 0"
        )
    if per > PER_BILLION:
        raise PublishRefused(
            f"card {card.name!r}: {label} per is at most {PER_BILLION} units"
        )


def _check_amount(card: CardSpec, label: str, amount: Decimal | None) -> None:
    """An amount a price row stores: non-negative, finite, and exact at the
    ledger's scale (a column rounds nothing a publisher wrote)."""
    if amount is None:
        return
    if not amount.is_finite() or amount < 0:
        raise PublishRefused(
            f"card {card.name!r}: {label} must be a non-negative amount"
        )
    if quantize_for_ledger(amount) != amount:
        raise PublishRefused(
            f"card {card.name!r}: {label} {amount} has more decimal places than "
            "a price row holds"
        )


def _check_metric_prices(
    card: CardSpec, catalog: Mapping[str, MetricDefinition]
) -> None:
    """A card's prices: at least one; each a billable QUANTITY of the metric
    catalog that a customer is billed for — not the seat-hour (a
    reservation's, priced by the card's own field), not an internal meter
    (the router's own processing) — named once, priced at a non-negative
    amount (zero is free, stated) per a whole number of a unit of the
    metric's dimension, with a granularity the platform can apply; never
    beside a sum it is part of or a part of a sum it prices (double billing,
    :func:`double_billed`). Every price is built as the platform's rate-card
    entry here, so a unit of another dimension, an unknown unit or a
    granularity that does not convert is refused by name before anything is
    written."""
    if not card.prices:
        raise PublishRefused(f"card {card.name!r} prices no metric")
    if len(card.prices) > MAX_CARD_METRICS:
        raise PublishRefused(
            f"card {card.name!r}: at most {MAX_CARD_METRICS} metrics a card"
        )
    seen: set[str] = set()
    for price in card.prices:
        label = f"metric {price.metric}"
        if price.metric == SEAT_HOURS:
            raise PublishRefused(
                f"card {card.name!r}: {SEAT_HOURS} is priced by the card's "
                "seat_hour, not as a metric"
            )
        if price.metric in seen:
            raise PublishRefused(f"card {card.name!r}: {label} is priced twice")
        seen.add(price.metric)
        definition = catalog.get(price.metric)
        if definition is None:
            raise PublishRefused(
                f"card {card.name!r}: {price.metric!r} is not a metric in the catalog"
            )
        if definition.kind is not MetricKind.QUANTITY:
            raise PublishRefused(
                f"card {card.name!r}: {price.metric} is a {definition.kind.value} "
                "fact, not a quantity a price can multiply"
            )
        if not definition.billable:
            raise PublishRefused(
                f"card {card.name!r}: {price.metric} is not billable in the catalog"
            )
        if definition.direction is MetricDirection.INTERNAL:
            raise PublishRefused(
                f"card {card.name!r}: {price.metric} is the platform's internal "
                "processing, not something a provider sells"
            )
        _check_amount(card, f"{label} amount", price.amount)
        _check_amount(card, f"{label} provider amount", price.provider_amount)
        _check_per(card, label, price.per)
        grain = price.granularity
        if grain is not None:
            if grain.scope is not GranularityScope.USE:
                raise PublishRefused(
                    f"card {card.name!r}: {label} granularity applies to each "
                    "request's usage (scope use); a card rates requests"
                )
            _check_amount(card, f"{label} granularity increment", grain.increment)
            _check_amount(card, f"{label} granularity minimum", grain.minimum)
        try:
            RateCardEntry.for_metric(
                USAGE_METER,
                price.metric,
                Price(price.amount, price.per, _price_unit(price), grain),
            )
        except UnitError as exc:
            raise PublishRefused(f"card {card.name!r}: {label}: {exc}") from None
    doubled = double_billed(seen)
    if doubled:
        raise PublishRefused(
            f"card {card.name!r} would bill a quantity twice: {'; '.join(doubled)}"
        )


def _check_overrides(
    card: CardSpec, predicates: Mapping[int, CompiledPredicate], provider: Provider
) -> None:
    seen: set[tuple[int, str, PriceParty]] = set()
    base_points = spec_base_points(card)
    for override in card.overrides:
        predicate = predicates.get(override.predicate_id)
        if predicate is None or predicate.owner_provider_id not in (None, provider.id):
            raise PublishRefused(
                f"card {card.name!r}: predicate {override.predicate_id} is not one "
                "this provider may price under"
            )
        if predicate.code == ANY:
            raise PublishRefused(
                f"card {card.name!r}: an override names a predicate other than any"
            )
        if override.per is not None:
            _check_per(card, f"override {override.metric}", override.per)
        _check_amount(card, f"override {override.metric} amount", override.amount)
        base = next(
            (
                point
                for point in base_points
                if point.dimension == override.metric and point.party is override.party
            ),
            None,
        )
        if base is None:
            raise PublishRefused(
                f"card {card.name!r}: {override.metric!r} is not a metric this card "
                f"prices for the {override.party.value}"
            )
        stated = _override_point(card, override, predicate)
        if (
            override.party is PriceParty.CUSTOMER
            and predicate.phase is PredicatePhase.OUTPUT
            and _unit_above(stated, base)
        ):
            # A quote shows the input phase only; an output-phase customer
            # price above the base would bill more than any quote said.
            unit = metric_of(override.metric).canonical_unit
            raise PublishRefused(
                f"card {card.name!r}: an output-phase override "
                f"({predicate.code}) may lower the customer's {override.metric} "
                f"price, never raise it above the base {quantity(base.amount)} per "
                f"{quantity(base.per)} {unit} — a quote never shows it"
            )
        key = (override.predicate_id, override.metric, override.party)
        if key in seen:
            raise PublishRefused(
                f"card {card.name!r}: predicate {predicate.code} prices "
                f"{override.metric} for the {override.party.value} twice"
            )
        seen.add(key)


# ── Publishing ───────────────────────────────────────────────────────────────


async def provider_for_org(
    org_id: int, db: Database | None = None, *, selling: bool = True
) -> Provider:
    """The provider the acting organization is, or :class:`NotAProvider`.

    ``selling`` — the caller is about to put something on sale or change
    who may buy it (publish, close, access, listings, windows, predicates),
    which only an ACTIVE provider may. Settling what was already sold
    (reporting a request's usage, reading what it is owed) runs on the
    settlement clock, not the catalog's, so a paused or suspended provider
    still does it: ``selling=False``."""
    qs = Provider.objects.filter(org_id=org_id)
    if db is not None:
        qs = qs.using(db)
    provider = await qs.first()
    if provider is None:
        raise NotAProvider("this organization is not a provider on the marketplace")
    if selling and provider.state is not ProviderState.ACTIVE:
        raise NotAProvider(f"this provider is {provider.state.value}")
    return provider


async def owned_listing(provider: Provider, listing_id: int, db) -> Listing:
    """``listing_id``, when it is one of ``provider``'s listings — otherwise
    the 404 of a listing that does not exist, whether it does not or is
    another provider's: listing ids are sequential, and an answer that told
    the two apart would let any provider enumerate its competitors' listings
    (the one disclosure rule, :func:`disclosed_to`)."""
    listing = await Listing.objects.using(db).filter(id=listing_id).first()
    if listing is None or listing.provider_id != provider.id:
        raise MarketNotFound(f"listing {listing_id} does not exist")
    return listing


async def owned_offer(provider: Provider, offer_id: int, db) -> Offer:
    """``offer_id``, when it is an offer of one of ``provider``'s listings —
    otherwise the 404 of an offer that does not exist (never naming the
    listing another provider's offer is on)."""
    offer = await Offer.objects.using(db).filter(id=offer_id).first()
    listing = (
        None
        if offer is None
        else await Listing.objects.using(db).filter(id=offer.listing_id).first()
    )
    if offer is None or listing is None or listing.provider_id != provider.id:
        raise MarketNotFound(f"offer {offer_id} does not exist")
    return offer


async def catalog_model(slug: str, db: Database | None = None) -> CatalogModel:
    """The catalog model named ``slug``."""
    qs = CatalogModel.objects.filter(slug=slug)
    row = await (qs if db is None else qs.using(db)).first()
    if row is None:
        raise MarketNotFound(f"no model {slug!r} in the catalog")
    return row


async def fulfillment_mode(code: str, db: Database | None = None) -> FulfillmentMode:
    """The fulfillment mode whose code is ``code``."""
    qs = FulfillmentMode.objects.filter(code=code)
    row = await (qs if db is None else qs.using(db)).first()
    if row is None:
        raise MarketNotFound(f"no fulfillment mode {code!r} in the catalog")
    return row


async def service_tier(code: str, db: Database | None = None) -> ServiceTier:
    """The service tier whose code is ``code``."""
    qs = ServiceTier.objects.filter(code=code)
    row = await (qs if db is None else qs.using(db)).first()
    if row is None:
        raise MarketNotFound(f"no service tier {code!r} in the catalog")
    return row


async def lock_listing(listing_id: int, db) -> Listing:
    """``listing_id``'s row, locked until the caller's transaction ends.

    The first statement of every transaction that rebuilds a listing's
    routing rows (publish, close, a state change): the rebuild deletes the
    listing's index rows and inserts them again, and two of those
    interleaving under READ COMMITTED each re-insert the other's committed
    rows into ``offer_id``'s unique key. Under this lock they run one after
    the other, and whatever the caller decides from the listing's state it
    decides from the state no one else can change until it commits.
    """
    listing = (
        await Listing.objects.using(db)
        .filter(id=listing_id)
        .select_for_update()
        .first()
    )
    if listing is None:
        raise MarketNotFound(f"listing {listing_id} does not exist")
    return listing


async def rebuild_index(listing_id: int, db) -> int:
    """Rewrite ``listing_id``'s routing rows from its offers; the row count.

    Called inside the transaction of every write that changes what the listing
    routes, after :func:`lock_listing`: while the listing and its provider are
    active its rows are its offers that are on sale now or will be, and those
    that ended within :data:`INDEX_HISTORY` — an offer that ended before that
    is history, read by :func:`live_offers` from the offers themselves, so the
    index grows with what is routable, not with every offer ever made. None
    while either is not active.
    """
    await (
        authority_objects(OfferIndex, _THIS)
        .using(db)
        .filter(listing_id=listing_id)
        .delete()
    )
    listing = await Listing.objects.using(db).filter(id=listing_id).first()
    if listing is None or listing.state is not ListingState.ACTIVE:
        return 0
    provider = await Provider.objects.using(db).filter(id=listing.provider_id).first()
    if provider is None or provider.state is not ProviderState.ACTIVE:
        return 0
    now = utc_now()
    offers = (
        await Offer.objects.using(db)
        .filter(listing_id=listing_id)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now - INDEX_HISTORY))
        .all()
    )
    if offers:
        # What each offer's deployment promises from now on: the latest
        # policy interval (one declared in this very transaction included).
        attributes = await deployment_attributes(
            {o.deployment_id for o in offers if o.deployment_id is not None},
            now,
            db,
            latest=True,
        )
        await (
            authority_objects(OfferIndex, _THIS)
            .using(db)
            .bulk_create(
                [
                    index_row(
                        offer,
                        provider.id,
                        listing.model_id,
                        NO_ATTRIBUTES
                        if offer.deployment_id is None
                        else attributes[offer.deployment_id],
                    )
                    for offer in offers
                ]
            )
        )
    return len(offers)


def index_row(
    offer: Offer, provider_id: int, model_id: int, attributes: OfferAttributes
) -> OfferIndex:
    """The routing row of ``offer`` (of ``provider_id``'s listing of
    ``model_id``), with what its deployment promises."""
    return OfferIndex(
        offer_id=offer.id,
        listing_id=offer.listing_id,
        provider_id=provider_id,
        model_id=model_id,
        mode_id=offer.mode_id,
        tier_id=offer.tier_id,
        predicate_id=offer.predicate_id,
        deployment_id=offer.deployment_id,
        valid_from=offer.valid_from,
        valid_until=offer.valid_until,
        deployment_policy_id=attributes.deployment_policy_id,
        region_id=attributes.region_id,
        attr_mask=encode_mask(attributes.attr_mask),
        context_limit=attributes.context_limit,
        attested_until=attributes.attested_until,
        attr_mask_lapsed=encode_mask(attributes.lapsed_mask),
    )


async def publish_offer(
    provider: Provider, spec: OfferSpec, *, by: int | None, db
) -> Offer:
    """Put ``spec`` on sale for ``provider``: the offer, its cards, its index row.

    Refused before anything is written when the listing is not the provider's,
    the mode, tier or deployment is unknown, the offer's predicate is not an
    input-phase one the provider may use, an override cannot apply, or the
    cards leave an instant unpriced. Refused by the interval ledger —
    :class:`IntervalConflictError`, a 409 — when another offer of the same
    listing, mode, tier and predicate shares an instant with the span asked
    for.
    """
    listing = await owned_listing(provider, spec.listing_id, db)
    mode = await fulfillment_mode(spec.mode, db)
    tier = await service_tier(spec.tier, db)
    if spec.deployment_id is not None:
        deployment = (
            await Deployment.objects.using(db).filter(id=spec.deployment_id).first()
        )
        if deployment is None or deployment.listing_id != listing.id:
            raise PublishRefused(
                f"deployment {spec.deployment_id} is not a deployment of listing "
                f"{listing.id}"
            )
    window_ids = {c.window_id for c in spec.cards if c.window_id is not None}
    owned = (
        await PricingWindow.objects.using(db)
        .filter(id__in=sorted(window_ids), provider_id=provider.id)
        .all()
        if window_ids
        else []
    )
    for window_id in window_ids - {w.id for w in owned}:
        raise PublishRefused(f"window {window_id} is not one of this provider's")
    weekly = await built_windows(window_ids, db)
    # The cards must choose exactly one price on every date they will sell
    # on — the upcoming dated exceptions of their windows included.
    windows = _with_days(weekly, await _upcoming_days(window_ids, weekly, db))
    any_predicate = await ensure_any_predicate(db)
    offer_predicate_id = (
        any_predicate.id if spec.predicate_id is None else spec.predicate_id
    )
    predicates = await compiled_predicates(
        {offer_predicate_id}
        | {o.predicate_id for card in spec.cards for o in card.overrides},
        db,
    )
    offer_predicate = predicates.get(offer_predicate_id)
    if offer_predicate is None or offer_predicate.owner_provider_id not in (
        None,
        provider.id,
    ):
        raise PublishRefused(
            f"predicate {offer_predicate_id} is not one this provider may sell under"
        )
    if offer_predicate.phase is PredicatePhase.OUTPUT:
        raise PublishRefused(
            f"predicate {offer_predicate.code} is decided by the output; an offer "
            "is chosen before there is any"
        )
    catalog = await load_metrics(
        {price.metric for card in spec.cards for price in card.prices},
        db,
    )
    _check_cards(
        spec.cards,
        windows,
        predicates,
        provider,
        mode.requires_reservation,
        catalog,
    )
    if mode.requires_reservation and spec.deployment_id is None:
        raise PublishRefused(
            f"an offer in mode {mode.code} sells a deployment's reserved capacity "
            "and names that deployment"
        )
    starts = spec.valid_from if spec.valid_from is not None else utc_now()
    if spec.valid_until is not None and spec.valid_until <= starts:
        raise PublishRefused(
            "valid_until must be after valid_from (now, when valid_from is not given)"
        )

    async with db.transaction():
        locked = await lock_listing(listing.id, db)
        if locked.state is ListingState.RETIRED:
            raise PublishRefused(f"listing {listing.id} is retired")
        if window_ids:
            # Under the listing's lock, which the exception verbs take for
            # every listing of the provider: the dated exceptions read here
            # are the ones in force when this offer is visible.
            check_card_windows(
                spec.cards,
                _with_days(weekly, await _upcoming_days(window_ids, weekly, db)),
            )
        offer = await Offer.open(
            {
                "listing_id": listing.id,
                "mode_id": mode.id,
                "tier_id": tier.id,
                "predicate_id": offer_predicate_id,
            },
            valid_from=spec.valid_from,
            valid_until=spec.valid_until,
            db=db,
            deployment_id=spec.deployment_id,
            published_by=by,
        )
        for card_spec in spec.cards:
            card = RateCard(
                offer_id=offer.id,
                name=card_spec.name,
                currency=card_spec.currency,
                window_id=card_spec.window_id,
            )
            await card.save(db=db)
            await RateCardPrice.objects.using(db).bulk_create(
                _price_rows(card.id, card_spec, any_predicate.id)
            )
        await rebuild_index(listing.id, db)
        await book_inputs_moved(db, listings=(listing.id,))
    return offer


def _metric_row(
    rate_card_id: int,
    price: MetricPrice,
    party: PriceParty,
    amount: Decimal,
    per: Decimal,
    predicate_id: int,
) -> RateCardPrice:
    """One stored price of ``price``'s metric, in its unit and granularity."""
    grain = price.granularity
    return RateCardPrice(
        rate_card_id=rate_card_id,
        meter=USAGE_METER,
        dimension=price.metric,
        amount=amount,
        per=per,
        unit=_price_unit(price),
        party=party,
        predicate_id=predicate_id,
        increment=None if grain is None else grain.increment,
        increment_unit="" if grain is None else grain.unit,
        minimum=Decimal(0) if grain is None else grain.minimum,
        rounding=Rounding.UP if grain is None else grain.rounding,
    )


def _price_rows(
    rate_card_id: int, spec: CardSpec, any_predicate_id: int
) -> list[RateCardPrice]:
    """A card's rows: each metric's base prices under ``any`` (the customer's,
    then the provider's when stated), then its overrides — each in its base
    price's unit and granularity — then a seat-hour."""
    rows: list[RateCardPrice] = []
    for price in spec.prices:
        rows.append(
            _metric_row(
                rate_card_id,
                price,
                PriceParty.CUSTOMER,
                price.amount,
                price.per,
                any_predicate_id,
            )
        )
        if price.provider_amount is not None:
            rows.append(
                _metric_row(
                    rate_card_id,
                    price,
                    PriceParty.PROVIDER,
                    price.provider_amount,
                    price.per,
                    any_predicate_id,
                )
            )
    for override in spec.overrides:
        base = _base_price(spec, override.metric)
        if base is None:
            raise PublishRefused(
                f"card {spec.name!r}: {override.metric!r} is not a metric this "
                "card prices"
            )
        rows.append(
            _metric_row(
                rate_card_id,
                base,
                override.party,
                override.amount,
                base.per if override.per is None else override.per,
                override.predicate_id,
            )
        )
    seats = [
        (PriceParty.CUSTOMER, spec.seat_hour),
        (PriceParty.PROVIDER, spec.provider_seat_hour),
    ]
    return rows + [
        RateCardPrice(
            rate_card_id=rate_card_id,
            meter=CAPACITY_METER,
            dimension=SEAT_HOURS,
            amount=amount,
            per=PER_SEAT_HOUR,
            unit=SEAT_HOUR_UNIT,
            party=party,
            predicate_id=any_predicate_id,
        )
        for party, amount in seats
        if amount is not None
    ]


async def close_offer(
    provider: Provider,
    offer_id: int,
    *,
    at: datetime | None,
    by: int | None,
    reason: str,
    db,
) -> Offer:
    """Take ``offer_id`` off sale from ``at`` (now); the offer as it now stands.

    The end is the interval ledger's ``close``: the key's interval containing
    ``at`` ends there. When that is not ``offer_id`` — the offer is not on sale
    at ``at`` — nothing is written and the refusal says so.
    """
    offer = await owned_offer(provider, offer_id, db)
    key = {
        "listing_id": offer.listing_id,
        "mode_id": offer.mode_id,
        "tier_id": offer.tier_id,
        "predicate_id": offer.predicate_id,
    }
    async with db.transaction():
        await lock_listing(offer.listing_id, db)
        holding = await Offer.objects.using(db).filter(**key).current(at).first()
        if holding is None or holding.id != offer.id:
            raise PublishRefused(f"offer {offer_id} is not on sale at that instant")
        closed = await Offer.close(key, at=at, by=by, reason=reason, db=db)
        if closed is None:
            raise PublishRefused(f"offer {offer_id} is not on sale at that instant")
        await rebuild_index(offer.listing_id, db)
        await book_inputs_moved(db, listings=(offer.listing_id,))
    return closed


async def grant_access(
    provider: Provider,
    offer_id: int,
    predicate_id: int,
    effect: AccessEffect,
    *,
    by: int | None,
    db,
) -> AccessRule:
    """Put an access rule on one of ``provider``'s offers, from now.

    The predicate must be one the provider may use and decidable at accept
    (an output-phase predicate cannot gate a request that has not run).
    Refused as :class:`IntervalConflictError` (409) when the same predicate
    already guards the offer.
    """
    offer = await owned_offer(provider, offer_id, db)
    predicate = (await compiled_predicates({predicate_id}, db)).get(predicate_id)
    if predicate is None or predicate.owner_provider_id not in (None, provider.id):
        raise PublishRefused(
            f"predicate {predicate_id} is not one this provider may use"
        )
    if predicate.phase is PredicatePhase.OUTPUT:
        raise PublishRefused(
            f"predicate {predicate.code} is decided by the output; access is "
            "decided before there is any"
        )
    async with db.transaction():
        rule = await AccessRule.open(
            {"offer_id": offer.id, "predicate_id": predicate.id},
            valid_until=None,
            db=db,
            effect=effect,
            created_by=by,
        )
        await book_inputs_moved(db, offers=(offer.id,))
    return rule


async def close_access(
    provider: Provider,
    offer_id: int,
    rule_id: int,
    *,
    at: datetime | None,
    by: int | None,
    reason: str,
    db,
) -> AccessRule:
    """End access rule ``rule_id`` of one of ``provider``'s offers at ``at``
    (now); the rule as it now stands.

    The end is the interval ledger's ``close`` of the rule's key (offer,
    predicate): what the rule decided before ``at`` stays on the ledger, so
    a request accepted under it keeps what it was sold. A rule that is not
    the offer's is the 404 of one that does not exist; one that is not in
    force at ``at`` (ended already, or starting later) is refused 400 and
    nothing is written."""
    offer = await owned_offer(provider, offer_id, db)
    rule = await AccessRule.objects.using(db).filter(id=rule_id).first()
    if rule is None or rule.offer_id != offer.id:
        raise MarketNotFound(f"access rule {rule_id} does not exist")
    key = {"offer_id": rule.offer_id, "predicate_id": rule.predicate_id}
    async with db.transaction():
        holding = await AccessRule.objects.using(db).filter(**key).current(at).first()
        if holding is None or holding.id != rule.id:
            raise PublishRefused(
                f"access rule {rule_id} is not in force at that instant"
            )
        closed = await AccessRule.close(key, at=at, by=by, reason=reason, db=db)
        if closed is None:
            raise PublishRefused(
                f"access rule {rule_id} is not in force at that instant"
            )
        await book_inputs_moved(db, offers=(offer.id,))
    return closed


async def access_rules_of(
    offer_ids: Sequence[int], at: datetime, db: Database | None = None
) -> dict[int, list[AccessRule]]:
    """The access rules of each offer that hold at ``at`` or start after it —
    what its provider may still close — in id order."""
    if not offer_ids:
        return {}
    qs = AccessRule.objects.filter(offer_id__in=sorted(set(offer_ids))).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=at)
    )
    rules = await (qs if db is None else qs.using(db)).order_by("id").all()
    grouped: dict[int, list[AccessRule]] = {}
    for rule in rules:
        grouped.setdefault(rule.offer_id, []).append(rule)
    return grouped


PROVIDER_MOVES: Mapping[ListingState, frozenset[ListingState]] = frozendict(
    immortal(
        {
            ListingState.DRAFT: frozenset(
                {ListingState.IN_REVIEW, ListingState.RETIRED}
            ),
            ListingState.IN_REVIEW: frozenset(
                {ListingState.DRAFT, ListingState.RETIRED}
            ),
            ListingState.ACTIVE: frozenset({ListingState.PAUSED, ListingState.RETIRED}),
            ListingState.PAUSED: frozenset({ListingState.ACTIVE, ListingState.RETIRED}),
            ListingState.RETIRED: frozenset(),
        }
    )
)
"""The moves a provider makes of its own listing, from each state. Every
other move is refused: a draft goes on sale only through the operator's
review (:func:`review_listing`), and retired is final. A move to the state
the listing already has is no move and is taken as it stands."""

_REVIEW_OF_MOVE: Mapping[tuple[ListingState, ListingState], ReviewAction] = frozendict(
    immortal(
        {
            (ListingState.DRAFT, ListingState.IN_REVIEW): ReviewAction.SUBMITTED,
            (ListingState.IN_REVIEW, ListingState.DRAFT): ReviewAction.WITHDRAWN,
        }
    )
)
"""The provider's moves that are a step of the listing's review, recorded."""


class ReviewRefused(ValueError):
    """A listing review decision that cannot be taken as stated."""


register_exception_status(ReviewRefused, 400, safe_detail=True)


async def _move_listing(
    listing: Listing, state: ListingState, review: ListingReview | None, db
) -> None:
    """In the caller's transaction, under the listing's lock: write the new
    state, the review step it is (if any), and re-route the listing."""
    await (
        authority_objects(Listing, _THIS)
        .using(db)
        .filter(id=listing.id)
        .update(state=state)
    )
    if review is not None:
        await authority_objects(ListingReview, _THIS).using(db).bulk_create([review])
    await rebuild_index(listing.id, db)
    await book_inputs_moved(db, listings=(listing.id,))


async def set_listing_state(
    provider: Provider,
    listing_id: int,
    state: ListingState,
    *,
    by: int | None = None,
    reason: str = "",
    db,
) -> Listing:
    """Move one of ``provider``'s listings to ``state`` and re-route it —
    one of :data:`PROVIDER_MOVES`.

    A draft is submitted for review (``in_review``) and may be withdrawn to
    a draft again; only the operator's review puts it on sale. An approved
    listing is paused and resumed by its provider. ``retired`` is final: a
    retired listing's history stays on the ledger and a new listing is what
    goes back on sale. Every guard is read under the listing's lock, so a
    move racing a retirement or a review decision never undoes it.
    """
    await owned_listing(provider, listing_id, db)
    async with db.transaction():
        listing = await lock_listing(listing_id, db)
        if listing.state is state:
            return listing
        if state not in PROVIDER_MOVES[listing.state]:
            if listing.state is ListingState.RETIRED:
                raise PublishRefused(f"listing {listing_id} is retired")
            if state is ListingState.ACTIVE:
                raise PublishRefused(
                    f"listing {listing_id} is {listing.state.value}: a listing "
                    "goes on sale when the operator approves it — submit it for "
                    "review (in_review)"
                )
            raise PublishRefused(
                f"listing {listing_id} is {listing.state.value}; a provider "
                f"moves it to {', '.join(sorted(s.value for s in PROVIDER_MOVES[listing.state]))}"
            )
        action = _REVIEW_OF_MOVE.get((listing.state, state))
        await _move_listing(
            listing,
            state,
            None
            if action is None
            else ListingReview(
                listing_id=listing.id, action=action, reason=reason, by=by
            ),
            db,
        )
    if action is not None:
        LISTING_REVIEWS.inc_tuple((action.value,))
    listing.state = state
    return listing


async def review_listing(
    listing_id: int, *, approve: bool, reason: str, by: int | None, db
) -> Listing:
    """The operator's decision on a listing in review: approved, it goes on
    sale (``active``, re-routed); rejected, it goes back to its provider as a
    draft, with the reason it reads back. Under the listing's lock, so a
    decision never races the provider's withdrawal. 404 for a listing that
    does not exist; 400 for one not in review, or a rejection without a
    reason."""
    if not approve and not reason.strip():
        raise ReviewRefused("a rejection says why: reason is required")
    async with db.transaction():
        listing = await lock_listing(listing_id, db)
        if listing.state is not ListingState.IN_REVIEW:
            raise ReviewRefused(
                f"listing {listing_id} is {listing.state.value}, not in review"
            )
        action = ReviewAction.APPROVED if approve else ReviewAction.REJECTED
        state = ListingState.ACTIVE if approve else ListingState.DRAFT
        await _move_listing(
            listing,
            state,
            ListingReview(listing_id=listing.id, action=action, reason=reason, by=by),
            db,
        )
    LISTING_REVIEWS.inc_tuple((action.value,))
    logger.info(
        "marketplace: listing {listing} {action} (by {by}) {reason}",
        listing=listing_id,
        action=action.value,
        by=by,
        reason=reason,
    )
    listing.state = state
    return listing


async def latest_reviews(
    listing_ids: Sequence[int], db: Database | None = None
) -> dict[int, ListingReview]:
    """The latest review step of each listing that has one."""
    if not listing_ids:
        return {}
    qs = ListingReview.objects.filter(listing_id__in=sorted(set(listing_ids)))
    rows = await (qs if db is None else qs.using(db)).order_by("id").all()
    return {row.listing_id: row for row in rows}


async def set_provider_state(provider_id: int, state: ProviderState, *, db) -> Provider:
    """Move provider ``provider_id`` to ``state`` and re-route its listings —
    the operator's verb (the catalog is the operator's; no provider pauses or
    reinstates itself).

    One transaction: the provider's row is locked first, then each of its
    listings in id order, the lock every other rebuild takes
    (:func:`lock_listing`), so a publish racing a pause either commits first
    and is de-routed by the rebuild here, or reads the new state in its own
    rebuild. A paused or suspended provider's offers leave the index; its
    requests already sold still settle (:func:`provider_for_org`,
    ``selling=False``).
    """
    async with db.transaction():
        provider = (
            await Provider.objects.using(db)
            .filter(id=provider_id)
            .select_for_update()
            .first()
        )
        if provider is None:
            raise MarketNotFound(f"provider {provider_id} does not exist")
        await (
            authority_objects(Provider, _THIS)
            .using(db)
            .filter(id=provider.id)
            .update(state=state)
        )
        listings = (
            await Listing.objects.using(db)
            .filter(provider_id=provider.id)
            .order_by("id")
            .all()
        )
        for listing in listings:
            await lock_listing(listing.id, db)
            await rebuild_index(listing.id, db)
        await book_inputs_moved(db, providers=(provider.id,))
    provider.state = state
    return provider


# ── Routing and quoting ──────────────────────────────────────────────────────


async def live_offers(
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    db: Database | None = None,
) -> list[OfferIndex]:
    """The routable offers for ``(model, mode, tier)`` on sale at ``at``.

    From :data:`INDEX_HISTORY` ago on, one read of the flattened index by its
    key and the instant — the router's step 1. Offers of paused or retired
    listings and of inactive providers have no row; offers not on sale at
    ``at`` do not contain it.

    The index drops an offer only at a rebuild at least ``INDEX_HISTORY``
    after the offer ended, so no offer on sale at an instant within that
    history is missing from it; an older instant is read from the offers
    themselves, joined to the listings and providers that are routable — the
    same rows the index would have held, as unsaved ``OfferIndex`` values.
    """
    if at >= utc_now() - INDEX_HISTORY:
        qs = OfferIndex.objects.filter(
            model_id=model.id, mode_id=mode.id, tier_id=tier.id
        ).filter(OFFER_SPAN.contains(at))
        if db is not None:
            qs = qs.using(db)
        return await qs.order_by("offer_id").all()
    return await _offers_at(model, mode, tier, at, db)


async def _offers_at(
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    db: Database | None,
) -> list[OfferIndex]:
    """The index rows :func:`live_offers` answers for a past instant, built
    from the offers of the model's routable listings whose span contains it."""
    listings_qs = Listing.objects.filter(model_id=model.id, state=ListingState.ACTIVE)
    listings = await (listings_qs if db is None else listings_qs.using(db)).all()
    if not listings:
        return []
    providers_qs = Provider.objects.filter(
        id__in=sorted({x.provider_id for x in listings}),
        state=ProviderState.ACTIVE,
    )
    active = {
        p.id
        for p in await (providers_qs if db is None else providers_qs.using(db)).all()
    }
    routable = {x.id: x for x in listings if x.provider_id in active}
    if not routable:
        return []
    offers_qs = (
        Offer.objects.filter(
            listing_id__in=sorted(routable), mode_id=mode.id, tier_id=tier.id
        )
        .current(at)
        .order_by("id")
    )
    offers = await (offers_qs if db is None else offers_qs.using(db)).all()
    # What each deployment promised AT that instant — the policy interval
    # containing it.
    attributes = await deployment_attributes(
        {o.deployment_id for o in offers if o.deployment_id is not None},
        at,
        db if db is not None else get_db(),
        latest=False,
    )
    return [
        index_row(
            offer,
            routable[offer.listing_id].provider_id,
            model.id,
            NO_ATTRIBUTES
            if offer.deployment_id is None
            else attributes[offer.deployment_id],
        )
        for offer in offers
    ]


async def offers_on_sale(
    offer_ids: Collection[int],
    start: datetime,
    end: datetime | None,
    db: Database,
) -> frozenset[int]:
    """Of ``offer_ids``, those on sale at ``start`` — or, with ``end``, at
    some instant of ``[start, end)``: the offer's own span holds, its
    listing is ``active`` and its provider active (the rule the routing
    index is built by, :func:`live_offers`). The one authority a spot ask is
    disclosed by: an ask of a draft, in-review, paused or retired listing,
    or of an offer no longer on sale, is shown to nobody."""
    if not offer_ids:
        return frozenset()
    offers_qs = Offer.objects.using(db).filter(id__in=sorted(set(offer_ids)))
    offers = await (
        offers_qs.current(start) if end is None else offers_qs.overlapping(start, end)
    ).all()
    listings = {
        row.id: row
        for row in await Listing.objects.using(db)
        .filter(
            id__in=sorted({o.listing_id for o in offers}),
            state=ListingState.ACTIVE,
        )
        .all()
    }
    active = {
        p.id
        for p in await Provider.objects.using(db)
        .filter(
            id__in=sorted({x.provider_id for x in listings.values()}),
            state=ProviderState.ACTIVE,
        )
        .all()
    }
    return frozenset(
        o.id
        for o in offers
        if o.listing_id in listings and listings[o.listing_id].provider_id in active
    )


async def rules_in_force(
    offer_ids: Sequence[int], at: datetime, db: Database | None = None
) -> dict[int, list[CompiledRule]]:
    """The access rules holding at ``at`` for each offer, compiled — read on
    every call (rules are opened and closed over time)."""
    if not offer_ids:
        return {}
    qs = AccessRule.objects.filter(offer_id__in=sorted(set(offer_ids))).current(at)
    rules = await (qs if db is None else qs.using(db)).order_by("id").all()
    if not rules:
        return {}
    predicates = await compiled_predicates({r.predicate_id for r in rules}, db)
    grouped: dict[int, list[CompiledRule]] = {}
    for rule in rules:
        grouped.setdefault(rule.offer_id, []).append(
            CompiledRule(rule.effect, predicates[rule.predicate_id])
        )
    return grouped


@dataclass(frozen=True, slots=True)
class QuoteLine:
    """What one live offer charges for the stated usage at the stated instant."""

    offer_id: int
    listing_id: int
    provider_id: int
    deployment_id: int | None
    predicate: CompiledPredicate
    card: LoadedCard
    selection: PriceSelection
    cost: CostSummary
    net: Decimal | None = None
    """What the customer would pay for the declared usage after the
    discounts the sale would carry (its contract's funded terms and the
    promotions in scope) — at ledger scale; ``None`` until the quote is
    ranked (:mod:`services.marketplace.ranking`). ``cost`` is the list."""
    attr_mask: int = 0
    """The offer's deployment's attribute mask, from its index row — what
    the matcher decided the line's predicates on, frozen on the snapshot."""
    deployment_policy_id: int | None = None
    """The deployment policy in force on the index row — frozen on the
    snapshot (``None``: the deployment declared none)."""
    ask: SpotAsk | None = None
    """The spot ask the line is priced at (``selection`` carries its
    amounts) — frozen on the snapshot; ``None``: the card's own prices."""
    budget_tokens_out: int | None = None
    """The most output tokens the customer's per-request bid pays for on
    this line, when the request stated no ``max_tokens_out`` (the budget's
    worst case is within the bid — stage 7): what the sale reserves and the
    router sends upstream as ``max_tokens``. ``None``: the declared ones."""

    @property
    def price(self) -> Decimal:
        """What routing compares: the net once the quote is ranked, the list
        before."""
        return self.cost.amount if self.net is None else self.net

    def to_json(self, provider_slugs: dict[int, str]) -> dict[str, JSONValue]:
        """The line as the quote reports it, the provider named by its slug."""
        return {
            "offer_id": self.offer_id,
            "listing_id": self.listing_id,
            "provider": provider_slugs.get(self.provider_id, ""),
            "predicate": self.predicate.code,
            "card": self.card.to_json(),
            "cost": self.cost.to_json(),
            "net": None if self.net is None else str(quantity(self.net)),
            "spot": None if self.ask is None else self.ask.prices.to_json(),
        }


@dataclass(frozen=True, slots=True)
class OfferRefusal:
    """A live offer the request matched but may not buy, and why.

    ``disclosed`` is whether the customer may know of the offer at all
    (:func:`~services.marketplace.policy.may_disclose`): a refusal of an
    offer the customer may not see is never reported to it — the offer is,
    for that customer, not on sale.
    """

    offer_id: int
    listing_id: int
    provider_id: int
    verdict: AccessVerdict
    disclosed: bool

    def visible_to(self, viewer_provider_id: int | None) -> bool:
        """Whether this refusal may be reported to a caller acting for
        ``viewer_provider_id`` (the provider an organization is, if any)."""
        return self.disclosed or self.provider_id == viewer_provider_id


def disclosed_to(
    rules: Sequence[CompiledRule],
    customer_org_id: int,
    offer_provider_id: int,
    viewer_provider_id: int | None,
) -> bool:
    """The one disclosure rule for an offer: shown to its own provider, and
    to a customer some request of which could buy it
    (:func:`~services.marketplace.policy.may_disclose`)."""
    return offer_provider_id == viewer_provider_id or may_disclose(
        rules, customer_org_id
    )


async def viewer_provider_id(org_id: int, db: Database) -> int | None:
    """The provider organization ``org_id`` is, if any — what
    :func:`disclosed_to` compares an offer's provider with."""
    viewer = await Provider.objects.using(db).filter(org_id=org_id).first()
    return None if viewer is None else viewer.id


class QuoteDrop(Enum):
    """Why a live offer of the view is neither a line nor a refusal of a
    quote: its predicate does not match the declaration (or another offer of
    its listing ranks higher — a listing sells a request one way), it has no
    card in force, or its card is priced in another currency than the
    buyer's."""

    INAPPLICABLE = "inapplicable"
    NO_CARD = "no_card"
    CURRENCY = "currency"
    SPOT_STALE = "spot_stale"
    """A spot offer with no tick in force whose policy does not sell it at
    its card (``on_stale = unroutable``)."""


@dataclass(frozen=True, slots=True)
class Quote:
    """The priced offers, cheapest first, and the offers access refused —
    and what the matcher was told about the sale (``None`` when nothing was
    on sale to ask about). ``dropped`` is every other offer of the view the
    quote read, with why (:class:`QuoteDrop`) — what a router explains an
    offer it did not route to by."""

    lines: tuple[QuoteLine, ...]
    refused: tuple[OfferRefusal, ...]
    facts: RequestFacts | None = None
    dropped: tuple[tuple[int, QuoteDrop], ...] = ()


def _applicable(
    rows: Sequence[OfferIndex],
    predicates: Mapping[int, CompiledPredicate],
    facts: RequestFacts,
    masks: Mapping[int, int],
) -> list[OfferIndex]:
    """The offers whose predicate the request matches on the offer's
    attribute mask (``masks``, by offer id) — per listing, the one whose
    predicate ranks highest (a listing sells a request one way)."""
    best: dict[int, OfferIndex] = {}
    for row in rows:
        predicate = predicates[row.predicate_id]
        if not predicate.matches(facts, row.listing_id, masks[row.offer_id]):
            continue
        held = best.get(row.listing_id)
        if held is None or predicate.rank > predicates[held.predicate_id].rank:
            best[row.listing_id] = row
    return sorted(best.values(), key=lambda row: row.offer_id)


@dataclass(frozen=True, slots=True)
class MarketView:
    """What one customer may be sold for ``(model, mode, tier)`` at ``at`` in
    ``currency``, read once: the live offers, their compiled predicates, the
    access rules in force and each offer's cards. :func:`quote_in_view` prices
    any number of declarations against it without another read — a batch
    job's items are all quoted from one view, so they are decided at one
    instant against one state of the market."""

    at: datetime
    customer_org_id: int
    model_id: int
    mode_id: int
    tier_id: int
    currency: str
    rows: tuple[OfferIndex, ...]
    predicates: Mapping[int, CompiledPredicate]
    rules: Mapping[int, list[CompiledRule]]
    cards: Mapping[int, OfferCards]
    dated: Mapping[int, WeeklyWindow] = field(default_factory=lambda: NO_DATED)
    """The windows the view's cards and predicates read that have a dated
    exception on the date ``at`` falls on, built with it
    (:func:`dated_windows`)."""
    masks: Mapping[int, int] = field(default_factory=dict)
    """Each row's attribute mask, by offer id, decoded once for the view —
    what the matcher and a routing policy read of the offer's deployment."""
    spot: Mapping[int, SpotState] = field(default_factory=lambda: NO_STATES)
    """The spot state of each offer of the view that has one
    (:func:`~services.marketplace.spot_ask.spot_states`) — what a line is
    priced at is decided from it at ``at`` (:meth:`~services.marketplace.spot_ask.SpotState.ask_at`)."""
    locked: Mapping[int, SpotAsk] = field(default_factory=lambda: NO_LOCKS)
    """Asks a price lock holds, by offer id (:mod:`services.marketplace.
    price_locks`): the locked tick prices its offer's line whatever tick is
    in force at ``at`` — or whether any is (the lock is the guarantee)."""


NO_LOCKS: Mapping[int, SpotAsk] = immortal({})
"""No offer priced at a locked ask (every view but a locked accept's)."""


async def market_view(
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    *,
    customer_org_id: int,
    currency: str,
    db: Database | None = None,
    fresh_spot: bool = False,
) -> MarketView:
    """Read the :class:`MarketView` for one customer at ``at``: the offer
    index (the router's step 1), the predicates keying those offers, the
    access rules in force on them and their built cards.

    ``fresh_spot`` reads the offers' spot states from the tables now
    (:func:`~services.marketplace.spot_ask.fresh_states`) instead of this
    thread's board — for a reader that must not be a recheck behind (the
    order book's job, which is woken BY the post it has to see)."""
    rows = tuple(await live_offers(model, mode, tier, at, db))
    if not rows:
        return MarketView(
            at, customer_org_id, model.id, mode.id, tier.id, currency, (), {}, {}, {}
        )
    offer_ids = [row.offer_id for row in rows]
    predicates = await compiled_predicates({row.predicate_id for row in rows}, db)
    rules = await rules_in_force(offer_ids, at, db)
    cards = await load_offer_cards(offer_ids, db)
    windows = {p.window_id for p in predicates.values() if p.window_id is not None}
    windows |= {
        r.predicate.window_id
        for held in rules.values()
        for r in held
        if r.predicate.window_id is not None
    }
    for offer_cards in cards.values():
        windows |= offer_cards.window_ids()
    source = db if db is not None else get_db()
    spot = (
        (await fresh_states(offer_ids, source)).states
        if fresh_spot
        else await spot_states(offer_ids, at, source)
    )
    return MarketView(
        at,
        customer_org_id,
        model.id,
        mode.id,
        tier.id,
        currency,
        rows,
        predicates,
        rules,
        cards,
        await dated_windows(windows, at, db),
        # The mask in force AT ``at``: a verified claim lapsed since the row
        # was built routes as lapsed now (and is frozen as lapsed).
        {row.offer_id: row_mask(row, at) for row in rows},
        spot,
    )


@dataclass(frozen=True, slots=True)
class OfferPrice:
    """What prices one live offer of a view at the view's instant: the card
    in force and the spot ask laid over it (``None``: the card's own
    prices)."""

    card: LoadedCard
    ask: SpotAsk | None


def offer_price_in_view(view: MarketView, offer_id: int) -> OfferPrice | QuoteDrop:
    """The card and the ask ``offer_id`` (a row of ``view``) is priced at
    ``view.at`` — or why it is priced at nothing (:class:`QuoteDrop`): no
    card in force, a card in another currency than the view's, a spot offer
    with no ask in force whose policy does not sell it at its card. The one
    rule a quote line and the order book's ask are priced by."""
    offer_cards = view.cards.get(offer_id)
    card = None if offer_cards is None else offer_cards.card_at(view.at, view.dated)
    if card is None:
        return QuoteDrop.NO_CARD
    if card.card.currency != view.currency:
        return QuoteDrop.CURRENCY
    state = view.spot.get(offer_id)
    ask = view.locked.get(offer_id)
    if ask is None and state is not None:
        ask = state.ask_at(view.at)
    if ask is None:
        if state is not None and state.unsold_at(view.at):
            return QuoteDrop.SPOT_STALE
    elif ask.currency != card.card.currency:
        # A policy is set only over cards of its one currency; an ask is
        # never laid over a card priced in another.
        return QuoteDrop.CURRENCY
    return OfferPrice(card, ask)


def quote_in_view(
    view: MarketView,
    *,
    tokens_in: int,
    tokens_out: int,
    attributes: Mapping[str, str],
    quantities: Mapping[str, int] = _NO_QUANTITIES,
) -> Quote:
    """Price one declaration against ``view``, cheapest first — pure, no read
    (see :func:`quote_offers`). ``quantities`` are the declared input
    quantities beyond the input tokens (``images_in``, ``characters_in`` …),
    each in its metric's reporting unit."""
    if not view.rows:
        return Quote((), ())
    facts = RequestFacts(
        view.at,
        view.customer_org_id,
        view.model_id,
        view.mode_id,
        view.tier_id,
        tokens_in,
        attributes,
        settled=False,
        dated=view.dated,
    )
    applicable = _applicable(view.rows, view.predicates, facts, view.masks)
    dropped: list[tuple[int, QuoteDrop]] = []
    if len(applicable) != len(view.rows):
        kept = {row.offer_id for row in applicable}
        dropped.extend(
            (row.offer_id, QuoteDrop.INAPPLICABLE)
            for row in view.rows
            if row.offer_id not in kept
        )
    refused: list[OfferRefusal] = []
    allowed: list[OfferIndex] = []
    for row in applicable:
        guard = view.rules.get(row.offer_id, ())
        verdict = decide_access(guard, facts, row.listing_id, view.masks[row.offer_id])
        if verdict.allowed:
            allowed.append(row)
        else:
            refused.append(
                OfferRefusal(
                    row.offer_id,
                    row.listing_id,
                    row.provider_id,
                    verdict,
                    may_disclose(guard, view.customer_org_id),
                )
            )
    declared = declared_usage(tokens_in, tokens_out, quantities)
    rows = usage_rows(declared)
    lines: list[QuoteLine] = []
    for row in allowed:
        priced = offer_price_in_view(view, row.offer_id)
        if isinstance(priced, QuoteDrop):
            dropped.append((row.offer_id, priced))
            continue
        card = priced.card
        ask = priced.ask
        mask = view.masks[row.offer_id]
        selection = card.select(
            facts, row.listing_id, mask, None if ask is None else ask.prices
        )
        lines.append(
            QuoteLine(
                offer_id=row.offer_id,
                listing_id=row.listing_id,
                provider_id=row.provider_id,
                deployment_id=row.deployment_id,
                predicate=view.predicates[row.predicate_id],
                card=card,
                selection=selection,
                cost=selection.customer.cost(selection.declared_rows(declared, rows)),
                attr_mask=mask,
                deployment_policy_id=row.deployment_policy_id,
                ask=ask,
            )
        )
    lines.sort(key=lambda line: (line.cost.amount, line.offer_id))
    return Quote(tuple(lines), tuple(refused), facts, tuple(dropped))


async def quote_offers(
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    at: datetime,
    *,
    tokens_in: int,
    tokens_out: int,
    customer_org_id: int,
    currency: str,
    attributes: Mapping[str, str] | None = None,
    quantities: Mapping[str, int] = _NO_QUANTITIES,
    db: Database | None = None,
) -> Quote:
    """Price the usage against every live offer the customer may buy at ``at``
    in ``currency``, cheapest first.

    The priced metrics are what the declaration knows before the call
    (:func:`declared_usage`): the one request, the declared input tokens,
    the most output tokens (``tokens_out``), every declared input quantity
    of the catalog (``quantities`` — ``images_in``, ``characters_in``,
    ``audio_in_duration`` … as ``policy.check_declared_quantities`` admits
    them) and the sums they imply, each priced where the card in force sells
    it. A card that sells the parts of a declared sum and not the sum
    (``content_tokens_out`` and ``reasoning_tokens``, not ``tokens_out``)
    prices the declared sum at the dearest of those parts — the most the
    call may cost (:meth:`PriceSelection.declared_rows`). Any other output
    metric (``tool_calls``, seconds of audio out) is not known until the call
    has run and is never quoted — a card's unit prices for it are in the
    card the quote shows.

    Only a card priced in ``currency`` (the buyer's billing currency) is
    priced: an amount in one currency is never compared with an amount in
    another, so an offer priced in another currency is not one this buyer is
    offered — it is left out, not converted.

    Input phase only: the offers whose predicate the declared facts match,
    the access rules decided by the same matcher, and what the card in force
    at ``at`` — its base prices or an input-phase override — makes of the
    declared token counts. Output-phase overrides never reach a quote. Nothing
    is recorded — there is no request yet. A refused offer is returned with
    whether the customer may know of it (:class:`OfferRefusal`): a caller
    reports only the refusals :meth:`OfferRefusal.visible_to` it.
    """
    view = await market_view(
        model,
        mode,
        tier,
        at,
        customer_org_id=customer_org_id,
        currency=currency,
        db=db,
    )
    return quote_in_view(
        view,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        attributes=attributes if attributes is not None else {},
        quantities=quantities,
    )


# The built cards are read by every quote line and rating from every request
# thread; their classes live for the process: pinned with their MRO and
# descriptors (hyperdjango.immortal rule 5), and the party enum a selection
# keys on.
pin_class(PricedRow)
pin_class(PriceSelection)
pin_class(LoadedCard)
pin_class(OfferCards)
pin_class(OfferPrice)
pin_class(PriceParty)
