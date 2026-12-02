"""The order book's job: the one writer of every book (asks, and bids).

**What an instrument's book is.** For ``(model, mode, tier, currency)`` an
instrument of class RATE lists every offer on sale at its exact customer
price per metric (the spot ask in force, or the card in force at the
instant); a CAPACITY instrument (a mode that sells reserved seats, and a
term from :data:`BOOK_TERM_HOURS`) lists each offer's ``seat_hours`` price
and, once per DEPLOYMENT, the seats free for the whole term. Rows are
:mod:`services.marketplace.book_rows`; who may be shown what is
:mod:`services.marketplace.book_read`.

**Recompute and diff, never fold deltas.** Ending an interval is an UPDATE
of its row (an offer closed early, a reservation cancelled, a spot policy
ended) and the offer index is rebuilt in place, so no id watermark can see
what moved an ask. Every writer that can move one raises its model's key of
``mkt-book-inputs`` as the last statement of its transaction
(:mod:`services.marketplace.book_inputs`; a gate checks every writer). The
job reads the keys raised since the counter value it has folded to
(:class:`~services.marketplace.models.BookFeed`, persisted — a restart
resumes; with none, a COLD start recomputes every instrument), derives the
instruments of those models from the offer index (creating any missing,
tick fixed at creation), and per instrument recomputes the ask side at the
platform's clock (the step's ``market_at``, below) WITH THE QUOTE PATH'S OWN
READERS —
:func:`~services.marketplace.market.market_view` (spot states read fresh
from the tables, never a board a recheck behind) and
:func:`~services.marketplace.market.offer_price_in_view` (the one rule a
quote line is priced by), the card's list rows with the ask laid over them
(:meth:`~services.marketplace.market.LoadedCard.list_selection`), and
:func:`~services.marketplace.capacity.free_seats` — then diffs it against
the stored snapshot. Each changed row is one
:class:`~services.marketplace.models.BookEvent` with the exact values it
moved to.

**One transaction per instrument, under its lock.** ``locked_key(BOOK_NS,
instrument)`` is taken first; events get the next ``seq`` values (gapless —
only this job writes them, and only under the lock), the snapshot is
upserted with the public rendering built from its rows, and — last, when
anything changed — the instrument's key of ``mkt-book`` is raised, which
every reader's board compares
(:data:`~services.marketplace.book_read.BOOK_WATCH`). A step never takes a
second instrument's lock; OB2's bid verbs take the same lock, and a step
that must touch several instruments takes them in ascending id, then any
deployment ``CAPACITY_LOCK`` ascending (``reserve`` takes only the latter —
no cycle).

**Two instants per step, one per clock** (stored on the snapshot,
:class:`~services.marketplace.models.BookSnapshot`). ``at`` is the
DATABASE's clock at the lock: the step's order, its events' instant, the
input stand-down proof (both of its instants are read by the database),
halts and suspensions, credit and the bids — every one of them written and
judged on that clock. ``market_at`` is the PLATFORM's clock the market
inputs are judged at — offers, access rules, cards and their windows,
promotions, contracts, reserved seats, spot: written on ``utc_now()`` and
judged there by every quote and accept — read under the lock and never
before the book's previous one (:func:`book_market_now`), so a host whose
clock is behind judges where the book already stands.

**The clock.** Asks change with no write: a pending spot increase takes
effect, a tick expires, a card's time-of-week window turns, an offer's or a
policy's span ends or begins, an access rule or a predicate's window turns
(dated exceptions included — :meth:`~hyperdjango.windows.WeeklyWindow.next_change`
over each window built with today's and every upcoming exception), a
promotion's span starts or ends, a reservation's term ends and its seats go
free. Each recompute stores the earliest of those instants after its own on
the snapshot (``next_change_at``, indexed: the heap is the table, so it
survives a restart and every process sees it) — on the platform's clock,
with the instants of the lock's clock (a bid's expiry, bid depth's next
minute, a watch's held notice) carried over by their distance from ``at``
(:func:`on_market_clock`); a run steps every instrument whose instant has
come on its host's ``utc_now()`` (``cause = clock``) and sleeps until the
earliest one, on the same clock. The next UTC midnight of both clocks is
always among them, so every instrument is stepped at least daily and its
daily checkpoint
(:class:`~services.marketplace.models.BookCheckpoint`, the state the day
began in — where a replay starts) is always written.

**Several processes.** Every serving process runs the job (it is woken by
``LISTEN`` on :data:`~services.marketplace.book_inputs.BOOK_INPUTS_CHANNEL`,
with a poll every :data:`BOOK_POLL_SECONDS` as the backstop). Two that step
one instrument serialize on its lock, and the second stands down on what
the first already did: an input step whose snapshot was computed after the
change was read, a clock step whose instant has been moved on.

**Bids** (:mod:`services.marketplace.book_bids` places and cancels them,
through :func:`record_bid_verb` under the same lock). Each step, after the
asks, judges the step's resting bids with the accept's own stages
(:mod:`services.marketplace.book_judge`) — every bid when an ask-side clock
instant came, on a cold start, or when the promotions and contracts in force
on the book moved (:class:`Eligibility`); otherwise the bids never judged,
those of the organizations whose routing generation moved (a ``routing``
step: their caps are folded again — suspended, or resumed) and those the
prefilter picks from the ask changes
(:func:`~services.marketplace.book_depth.rejudged`). What a verdict moves is
a ``bid_*`` event (:func:`moves_of`), the bid's state and an own-order
notice to its organization through the platform outbox, in the step's
transaction (:func:`write_bid_moves`). A bid expired is derived from its
``valid_until`` and leaves the book with no event. Bid depth is banded and
cadenced: computed at the first step of each minute
(:func:`~services.marketplace.book_depth.bands_of`) and never per event.

**FIRM fills** (:mod:`services.marketplace.book_fill`). A FIRM bid (CAPACITY
only) that the judgement leaves open and crossing is filled in the same
step: price–time priority, all-or-nothing ``min_fill``, every lock taken in
the one global order before the step's first write (the instrument's, then
each deployment's ascending, then each organization's credit lock
ascending), each fill in a savepoint — its reservations through
``reserve`` at the exact seat-hour price it cleared at, then its credit hold
consumed; ``bid_filled`` names the seats and the reservations. A FIRM bid
leaving the book unfilled (cancelled, replaced, expired) releases its hold
(:func:`release_firm_holds`).

**Market watches** (:mod:`services.marketplace.book_watch`). After the bids,
each step judges the instrument's live watches on the move it made — the
old rows against the new, per group of watches sharing an organization, a
``what`` and a metric — and notifies the ones that fired through the
platform outbox in the step's transaction. A notice a watch's interval
holds back makes its due instant one of the book's clock instants, so the
step that sends it comes with no write.

**Staleness, stated.** Commit → event = the job's wake (LISTEN: at once; a
lost notification: the poll) + the instrument's recompute; event → every
process's read ≤ :data:`~services.marketplace.book_read.BOOK_RECHECK_SECONDS`.
Measured by ``hyperdjango_marketplace_book_snapshot_age_seconds`` and the
doctor's ``book_fold_lag`` / ``book_snapshot_age``, never claimed.

Usage:
    run = await run_book(db)                        # one pass (the job loop)
    check = await verify_replay(instrument_id, db)  # events ≡ snapshot
"""

import sys
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from fractions import Fraction
from time import monotonic

from hyperdjango import HyperApp
from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.expressions import F, Q
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, sha256_hex_truncated
from hyperdjango.periodic import PeriodicPass
from hyperdjango.pricing import LEDGER_SCALE, round_for_display
from hyperdjango.telemetry.metrics import (
    Counter,
    CounterVec,
    Gauge,
    GaugeVec,
    Histogram,
    register_sampler,
)
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import WebhookEvent
from hyperdjango.windows import WeeklyWindow, WindowException
from hyperdjango.write_authority import authority_objects
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.book_controls import halt_in_force
from services.marketplace.book_depth import BPS, BidBands, bands_of, rejudged
from services.marketplace.book_fill import (
    FillResult,
    FirmBid,
    fill,
    firm_bid,
    lock_for_fills,
    plan_fills,
    priority,
)
from services.marketplace.book_inputs import (
    BOOK_INPUTS,
    BOOK_INPUTS_CHANNEL,
    EVERY_MODEL,
    book_inputs_moved,
)
from services.marketplace.book_judge import Catalog as JudgeCatalog
from services.marketplace.book_judge import CrossLine, Verdict, judge, lines_json
from services.marketplace.book_read import BOOK_WATCH, render_public
from services.marketplace.book_rows import (
    BOOK_NS,
    EMPTY_ROWS,
    AskRow,
    BidRow,
    BookChange,
    BookRows,
    InstrumentInfo,
    MetricAsk,
    RuleRef,
    SizeRow,
    ask_ticks,
    change_of,
    diff_rows,
    levels_of,
    metrics_of,
    replay,
)
from services.marketplace.book_watch import (
    NoticeLedger,
    forward_own_order,
    judge_watches,
)
from services.marketplace.capacity import capacity_views, free_seats, per_seat_hour
from services.marketplace.credit import HoldNotFound, market_standing, release
from services.marketplace.market import (
    SEAT_HOUR_UNIT,
    SEAT_HOURS,
    USAGE_METER,
    MarketView,
    QuoteDrop,
    built_windows,
    canonical_per,
    load_offer_cards,
    market_view,
    offer_price_in_view,
    upcoming_days,
)
from services.marketplace.models import (
    BID_LEAVING_KINDS,
    CAPACITY_BAND_TICKS,
    CAPACITY_TICK,
    RATE_BAND_TICKS,
    RATE_TICK,
    RESTING_BID_STATES,
    AccessRule,
    BidKind,
    BidStanding,
    BidState,
    BookCheckpoint,
    BookEvent,
    BookEventCause,
    BookEventKind,
    BookFeed,
    BookSnapshot,
    CatalogModel,
    Contract,
    ContractKind,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Modifier,
    ModifierKind,
    OfferIndex,
    PriceParty,
    Provider,
    Reservation,
    ReservedSeat,
    RestingBid,
    ServiceTier,
)
from services.marketplace.notifications import BOOK_OWN_ORDER, org_owner
from services.marketplace.policy import may_disclose_anonymously
from services.marketplace.routing import ROUTING_WATCH
from services.marketplace.window_days import days_on, local_date_of, platform_exception

_THIS = sys.modules[__name__]
"""This module, as the one writer of the book's tables."""

FEED_NAME = "mkt-book-inputs"
"""The :class:`~services.marketplace.models.BookFeed` row of the inputs
generation this job folds."""

_FEED_LOCK = "feed"

ROUTING_FEED_NAME = "mkt-routing"
"""The :class:`~services.marketplace.models.BookFeed` row of the routing
generation the job folds: an organization whose policies or spend ceilings
moved past it has its bids folded again."""

PLATFORM_ACTOR = "platform"
"""Who cancelled a bid the platform cancelled (its principal no longer
stands behind it)."""

NOTICE_LINES_MAX = 20
"""The most crossing offers one own-order notice lists (best first)."""

BOOK_POLL_SECONDS = 1.0
JUDGE_RETRY = timedelta(seconds=10)
"""How soon a step that skipped a bid's judgement (its group raised) wakes
the book again to retry it — nothing else need move for it to be judged."""
"""The backstop: a job not woken by a notification asks which models' inputs
moved at least this often."""

BOOK_TERM_HOURS = "MARKETPLACE_BOOK_TERM_HOURS"
"""The setting: the terms (whole hours) a CAPACITY instrument is listed for —
one instrument per term, per reserved mode, tier and currency."""

_MAX_TERM_HOURS = 24 * 366


def _check_terms(value: object) -> None:
    if not isinstance(value, list) or not value:
        raise ValueError("the book's capacity terms are a non-empty list of hours")
    for term in value:
        if isinstance(term, bool) or not isinstance(term, int):
            raise ValueError(f"a capacity term is a whole number of hours: {term!r}")
        if not 1 <= term <= _MAX_TERM_HOURS:
            raise ValueError(f"a capacity term is 1 to {_MAX_TERM_HOURS} hours")


register_setting(
    SettingDefinition(
        name=BOOK_TERM_HOURS,
        type=list,
        default=[1, 24, 168],
        validator=_check_terms,
        description="the terms (hours) the order book lists reserved capacity for",
    )
)


def term_hours() -> tuple[int, ...]:
    """The capacity terms in force, ascending, each once."""
    value = get_setting(BOOK_TERM_HOURS)
    _check_terms(value)
    return tuple(sorted({int(term) for term in value}))


# ── Metrics ──────────────────────────────────────────────────────────────────

BOOK_STEPS = CounterVec(
    "hyperdjango_marketplace_book_steps_total",
    "Order-book instrument steps, by result (changed / unchanged / skipped: "
    "another process had already done it)",
    ["result"],
)
BOOK_EVENTS = CounterVec(
    "hyperdjango_marketplace_book_events_total",
    "Order-book events written, by why the instrument was recomputed",
    ["cause"],
)
BOOK_CLOCK_TRANSITIONS = Counter(
    "hyperdjango_marketplace_book_clock_transitions_total",
    "Instruments stepped because an instant with no write came (a tick's "
    "expiry, a window, an offer's end, a term's end …)",
)
BOOK_LEVELS = GaugeVec(
    "hyperdjango_marketplace_book_levels",
    "Price levels of the books this process last computed, by side",
    ["side"],
)
BOOK_SNAPSHOT_AGE = Gauge(
    "hyperdjango_marketplace_book_snapshot_age_seconds",
    "Seconds since this process's book job last completed a pass",
)
BOOK_RUN_FAILURES = Counter(
    "hyperdjango_marketplace_book_run_failures_total",
    "Order-book job passes that raised (logged; the next pass retries)",
)
BOOK_OPEN_BIDS = GaugeVec(
    "hyperdjango_marketplace_book_open_bids",
    "Open resting bids in the books this process last computed, by kind",
    ["kind"],
)
BOOK_CROSSES = CounterVec(
    "hyperdjango_marketplace_book_crosses_total",
    "Resting bids announced as crossing (a cross, a better one, or a bid "
    "resumed crossing), by kind",
    ["kind"],
)
BOOK_BID_EVENTS = CounterVec(
    "hyperdjango_marketplace_book_bid_events_total",
    "Bid lifecycle events the book job wrote from its judgements, by why the "
    "instrument was stepped",
    ["cause"],
)
BOOK_INPUT_LAG = Histogram(
    "hyperdjango_marketplace_book_input_lag_seconds",
    "From the earliest book input a pass of the job picked up (its raise's "
    "write) to the pass's end, every step committed — how long a write takes "
    "to reach the books",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0),
)
BOOK_REJUDGED = Counter(
    "hyperdjango_marketplace_book_rejudged_bids_total",
    "Resting bids the book job judged (after the prefilter)",
)

_LEVELS_LOCK = threading.Lock()
_LEVELS: dict[int, int] = {}
"""Levels per instrument this process last computed — what the gauge sums."""
_OPEN_BIDS: dict[int, dict[BidKind, int]] = {}
"""Open bids per instrument and kind this process last computed."""


@dataclass(slots=True, eq=False)
class _LastRun:
    """When this process's job last completed a pass (monotonic)."""

    finished: float | None = None


_LAST_RUN = _LastRun()


def _sample_age() -> None:
    finished = _LAST_RUN.finished
    BOOK_SNAPSHOT_AGE.set(0 if finished is None else int(monotonic() - finished))


register_sampler(_sample_age)


# ── Instruments ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class InstrumentKey:
    """What makes an instrument: model, mode, tier, currency, class and term."""

    model_id: int
    mode_id: int
    tier_id: int
    currency: str
    kind: InstrumentClass
    term_hours: int


def _key_of(instrument: Instrument) -> InstrumentKey:
    return InstrumentKey(
        instrument.model_id,
        instrument.mode_id,
        instrument.tier_id,
        instrument.currency,
        instrument.kind,
        instrument.term_hours,
    )


async def derive_instruments(
    model_ids: Collection[int], db: Database
) -> list[Instrument]:
    """Every instrument of ``model_ids``: those the offer index calls for
    now (created when missing, the tick of their class fixed for good) and
    every one created before — an instrument whose offers have all gone
    still steps, so their asks leave its book. Ascending id."""
    if not model_ids:
        return []
    models = sorted(set(model_ids))
    rows = await OfferIndex.objects.using(db).filter(model_id__in=models).all()
    cards = await load_offer_cards([row.offer_id for row in rows], db)
    modes = {
        m.id: m
        for m in await FulfillmentMode.objects.using(db)
        .filter(id__in=sorted({row.mode_id for row in rows}))
        .all()
    }
    terms = term_hours()
    wanted: set[InstrumentKey] = set()
    for row in rows:
        offer_cards = cards.get(row.offer_id)
        if offer_cards is None:
            continue
        mode = modes.get(row.mode_id)
        for loaded in offer_cards.cards:
            currency = loaded.card.currency
            wanted.add(
                InstrumentKey(
                    row.model_id,
                    row.mode_id,
                    row.tier_id,
                    currency,
                    InstrumentClass.RATE,
                    0,
                )
            )
            if (
                mode is not None
                and mode.requires_reservation
                and row.deployment_id is not None
                and loaded.base.row(PriceParty.CUSTOMER, SEAT_HOURS) is not None
            ):
                wanted.update(
                    InstrumentKey(
                        row.model_id,
                        row.mode_id,
                        row.tier_id,
                        currency,
                        InstrumentClass.CAPACITY,
                        term,
                    )
                    for term in terms
                )
    held = await Instrument.objects.using(db).filter(model_id__in=models).all()
    missing = wanted - {_key_of(i) for i in held}
    if missing:
        await (
            authority_objects(Instrument, _THIS)
            .using(db)
            .bulk_create(
                [
                    Instrument(
                        model_id=key.model_id,
                        mode_id=key.mode_id,
                        tier_id=key.tier_id,
                        currency=key.currency,
                        kind=key.kind,
                        term_hours=key.term_hours,
                        tick=RATE_TICK
                        if key.kind is InstrumentClass.RATE
                        else CAPACITY_TICK,
                        band_ticks=RATE_BAND_TICKS
                        if key.kind is InstrumentClass.RATE
                        else CAPACITY_BAND_TICKS,
                    )
                    for key in sorted(
                        missing,
                        key=lambda k: (
                            k.model_id,
                            k.mode_id,
                            k.tier_id,
                            k.currency,
                            k.kind.value,
                            k.term_hours,
                        ),
                    )
                ],
                ignore_conflicts=True,
            )
        )
        held = await Instrument.objects.using(db).filter(model_id__in=models).all()
    return sorted(held, key=lambda i: i.id)


@dataclass(frozen=True, slots=True)
class Catalog:
    """The catalog rows a pass reads its instruments' names and views by."""

    models: Mapping[int, CatalogModel]
    modes: Mapping[int, FulfillmentMode]
    tiers: Mapping[int, ServiceTier]

    def info(self, instrument: Instrument) -> InstrumentInfo:
        return InstrumentInfo(
            instrument.id,
            self.models[instrument.model_id].slug,
            self.modes[instrument.mode_id].code,
            self.tiers[instrument.tier_id].code,
            instrument.currency,
            instrument.kind,
            instrument.term_hours,
            instrument.tick,
            instrument.band_ticks,
        )

    def judged(self, instrument: Instrument) -> JudgeCatalog:
        """The catalog rows a judgement of ``instrument``'s bids reads."""
        return JudgeCatalog(
            self.models[instrument.model_id],
            self.modes[instrument.mode_id],
            self.tiers[instrument.tier_id],
        )


async def load_catalog(instruments: Sequence[Instrument], db: Database) -> Catalog:
    return Catalog(
        {
            m.id: m
            for m in await CatalogModel.objects.using(db)
            .filter(id__in=sorted({i.model_id for i in instruments}))
            .all()
        },
        {
            m.id: m
            for m in await FulfillmentMode.objects.using(db)
            .filter(id__in=sorted({i.mode_id for i in instruments}))
            .all()
        },
        {
            t.id: t
            for t in await ServiceTier.objects.using(db)
            .filter(id__in=sorted({i.tier_id for i in instruments}))
            .all()
        },
    )


# ── Recompute ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Computed:
    """One instrument's book recomputed at one instant, and the next instant
    it changes with no write."""

    rows: BookRows
    next_change_at: datetime | None


def offer_ask(
    instrument: Instrument,
    view: MarketView,
    offer_id: int,
) -> tuple[MetricAsk, ...] | None:
    """The ask of one offer of ``view`` in ``instrument``: every metric its
    list rows price the customer (RATE) or its ``seat_hours`` (CAPACITY),
    exact and on the grid — ``None`` when the quote rule prices it at
    nothing (no card, another currency, unsold while stale)."""
    priced = offer_price_in_view(view, offer_id)
    if isinstance(priced, QuoteDrop):
        return None
    selection = priced.card.list_selection(
        None if priced.ask is None else priced.ask.prices
    )
    found: list[MetricAsk] = []
    if instrument.kind is InstrumentClass.CAPACITY:
        row = selection.row(PriceParty.CUSTOMER, SEAT_HOURS)
        if row is None or row.unit != SEAT_HOUR_UNIT:
            return None
        per_hour = Fraction(row.amount) / Fraction(row.per)
        found.append(
            MetricAsk(
                SEAT_HOURS,
                row.amount,
                row.per,
                row.unit,
                ask_ticks(per_hour, instrument.tick),
            )
        )
    else:
        for row in selection.rows:
            if row.party is not PriceParty.CUSTOMER or row.meter != USAGE_METER:
                continue
            per_unit = Fraction(row.amount) / Fraction(canonical_per(row.per, row.unit))
            found.append(
                MetricAsk(
                    row.dimension,
                    row.amount,
                    row.per,
                    row.unit,
                    ask_ticks(per_unit, instrument.tick),
                )
            )
    if not found:
        return None
    return tuple(sorted(found, key=lambda ask: ask.metric))


async def compute_book(
    instrument: Instrument, catalog: Catalog, at: datetime, db: Database
) -> Computed:
    """``instrument``'s book at ``at`` from the tables (module docstring) —
    a platform instant, the clock its market inputs are written on (a
    step's ``market_at``)."""
    view = await market_view(
        catalog.models[instrument.model_id],
        catalog.modes[instrument.mode_id],
        catalog.tiers[instrument.tier_id],
        at,
        customer_org_id=0,
        currency=instrument.currency,
        db=db,
        fresh_spot=True,
    )
    slugs = {
        p.id: p.slug
        for p in await Provider.objects.using(db)
        .filter(id__in=sorted({row.provider_id for row in view.rows}))
        .all()
    }
    asks: dict[int, AskRow] = {}
    for row in view.rows:
        if instrument.kind is InstrumentClass.CAPACITY and row.deployment_id is None:
            continue
        prices = offer_ask(instrument, view, row.offer_id)
        if prices is None:
            continue
        rules = view.rules.get(row.offer_id, [])
        asks[row.offer_id] = AskRow(
            row.offer_id,
            row.listing_id,
            row.provider_id,
            slugs.get(row.provider_id, ""),
            row.deployment_id,
            view.predicates[row.predicate_id].code,
            prices,
            tuple(RuleRef(rule.effect.value, rule.predicate.id) for rule in rules),
            may_disclose_anonymously(rules),
            view.spot.get(row.offer_id) is not None
            and view.spot[row.offer_id].ask_at(at) is not None,
        )
    sizes: dict[int, SizeRow] = {}
    if instrument.kind is InstrumentClass.CAPACITY:
        sizes = await sizes_of(
            instrument,
            {
                row.deployment_id: row.provider_id
                for row in asks.values()
                if row.deployment_id is not None
            },
            at,
            db,
        )
    rows = BookRows(asks, sizes)
    return Computed(rows, await next_change(instrument, view, at, db))


async def sizes_of(
    instrument: Instrument, providers: Mapping[int, int], at: datetime, db: Database
) -> dict[int, SizeRow]:
    """Each deployment's size row in ``instrument``'s book at ``at`` (its
    provider by deployment in ``providers``): declared seats, and those free
    for the whole term from ``at``."""
    declared = await capacity_views(sorted(providers), at, db)
    end = at + timedelta(hours=instrument.term_hours)
    return {
        deployment_id: SizeRow(
            deployment_id,
            providers[deployment_id],
            declared[deployment_id].seats,
            len(await free_seats(deployment_id, at, end, db)),
        )
        for deployment_id in sorted(providers)
    }


def size_rejudged(
    changes: Sequence[BookChange],
    old: BookRows,
    new: BookRows,
    live: Mapping[int, BidRow],
    states: Mapping[int, BidStanding],
) -> set[int]:
    """The resting bids a step's size changes can move. Seats freed on any
    deployment (or a deployment new to the book) may give any bid a line it
    did not have: every bid. Seats only taken can move only a bid holding a
    line on one of those deployments (its line may no longer have the seats
    it needs); a bid crossing elsewhere, or not at all, stands as it was
    judged."""
    shrunk: set[int] = set()
    for change in changes:
        if change.deployment_id is None:
            continue
        before = old.sizes.get(change.deployment_id)
        was = 0 if before is None else before.free
        now = change.row.free if isinstance(change.row, SizeRow) else 0
        if before is None or now > was:
            return set(live)
        if now < was:
            shrunk.add(change.deployment_id)
    if not shrunk:
        return set()
    on = {
        ask.offer_id
        for rows in (old, new)
        for ask in rows.asks.values()
        if ask.deployment_id in shrunk
    }
    return {
        bid_id
        for bid_id in live
        if bid_id in states and not on.isdisjoint(states[bid_id].cross_offers)
    }


async def _write_changes(
    instrument_id: int,
    start: int,
    changes: Sequence[BookChange],
    cause: BookEventCause,
    at: datetime,
    db: Database,
) -> int:
    """``changes`` as the book's events from ``start + 1``; the seq after them."""
    if changes:
        await (
            authority_objects(BookEvent, _THIS)
            .using(db)
            .bulk_create(
                [
                    BookEvent(
                        instrument_id=instrument_id,
                        seq=start + n,
                        kind=change.kind,
                        cause=cause,
                        at=at,
                        offer_id=change.offer_id,
                        deployment_id=change.deployment_id,
                        row=change.row_json(),
                    )
                    for n, change in enumerate(changes, 1)
                ]
            )
        )
    return start + len(changes)


def _after(at: datetime, instants: Iterable[datetime | None]) -> datetime | None:
    later = [t for t in instants if t is not None and t > at]
    return min(later) if later else None


def book_market_now(snapshot: BookSnapshot | None) -> datetime:
    """The platform instant a step judges its instrument's market inputs at:
    ``utc_now()``, never before the instant the book last judged them at
    (``snapshot.market_at``). Read once the instrument's lock is held.

    The market inputs — offers, access rules, cards and their windows,
    promotions, contracts, reserved seats, spot — are written on the
    platform's clock and every other reader (a quote, an accept) judges
    them there; judged at the lock's database clock they were off by the
    host's skew (a promotion a day early or late). Several app hosts step
    one book, each on its own clock: clamped to the book's last instant, a
    lagging host judges where the book already stands — its instants follow
    the order the lock gives the steps — instead of computing the book for
    an instant it has passed."""
    now = utc_now()
    if snapshot is not None and snapshot.market_at > now:
        return snapshot.market_at
    return now


def on_market_clock(
    instants: Iterable[datetime | None], at: datetime, market_at: datetime
) -> list[datetime | None]:
    """``instants`` on the database's clock (the step's lock instant ``at``'s)
    carried onto the platform's — the one ``next_change_at`` is on — each
    by its distance from ``at``: what a step reads as "in ten minutes" on
    the lock's clock wakes the job ten minutes after ``market_at``."""
    return [None if t is None else market_at + (t - at) for t in instants]


def next_midnight(at: datetime) -> datetime:
    """The next UTC midnight after ``at`` — a book is stepped at least daily
    (its checkpoint)."""
    day = utc_truncate(at, TruncUnit.DAY)
    return day + timedelta(days=1)


async def windows_with_days(
    window_ids: Collection[int], at: datetime, db: Database
) -> dict[int, WeeklyWindow]:
    """Each window with every dated exception it has from the date ``at``
    falls on (today's in force and every upcoming one) — what its next
    change is read from. A window whose exceptions cannot stand together is
    read by its weekly pattern (and a new exception raises the book's
    inputs, so the next recompute reads it again)."""
    if not window_ids:
        return {}
    built = await built_windows(set(window_ids), db)
    today = await days_on(
        {wid: local_date_of(window.zone, at) for wid, window in built.items()}, db
    )
    upcoming = await upcoming_days(
        {wid: window.zone for wid, window in built.items()}, db
    )
    found: dict[int, WeeklyWindow] = {}
    for wid, window in built.items():
        exceptions: dict[date, WindowException] = {}
        held = today.get(wid)
        if held is not None:
            exceptions[held.local_date] = platform_exception(held)
        for row in upcoming.get(wid, []):
            exceptions.setdefault(row.local_date, platform_exception(row))
        if not exceptions:
            found[wid] = window
            continue
        try:
            found[wid] = WeeklyWindow(
                window.name,
                window.zone,
                window.spans,
                tuple(exceptions[d] for d in sorted(exceptions)),
            )
        except TypeError, ValueError:
            found[wid] = window
    return found


async def next_change(
    instrument: Instrument, view: MarketView, at: datetime, db: Database
) -> datetime:
    """The first instant after ``at`` at which ``instrument``'s book may
    change with no write (module docstring) — never later than the next UTC
    midnight."""
    offer_ids = [row.offer_id for row in view.rows]
    listing_ids = sorted({row.listing_id for row in view.rows})
    candidates: list[datetime | None] = [next_midnight(at)]
    candidates.extend(row.valid_until for row in view.rows)
    later = (
        await OfferIndex.objects.using(db)
        .filter(
            model_id=instrument.model_id,
            mode_id=instrument.mode_id,
            tier_id=instrument.tier_id,
            valid_from__gt=at,
        )
        .order_by("valid_from")
        .first()
    )
    candidates.append(None if later is None else later.valid_from)
    for state in view.spot.values():
        for terms in state.policies:
            candidates.extend((terms.valid_from, terms.valid_until))
        if state.current is not None:
            candidates.extend(
                (state.current.prices.effective_at, state.current.expires_at)
            )
        for pending in state.pending:
            candidates.extend((pending.prices.effective_at, pending.expires_at))
    windows: set[int] = set()
    for offer_cards in view.cards.values():
        windows |= offer_cards.window_ids()
    for predicate in view.predicates.values():
        if predicate.window_id is not None:
            windows.add(predicate.window_id)
    for held in view.rules.values():
        for rule in held:
            if rule.predicate.window_id is not None:
                windows.add(rule.predicate.window_id)
    for window in (await windows_with_days(windows, at, db)).values():
        candidates.append(window.next_change(at))
    if offer_ids:
        rules = (
            await AccessRule.objects.using(db)
            .filter(offer_id__in=offer_ids)
            .filter(Q(valid_from__gt=at) | Q(valid_until__gt=at))
            .all()
        )
        candidates.extend(t for r in rules for t in (r.valid_from, r.valid_until))
        promotions = (
            await Modifier.objects.using(db)
            .filter(
                Q(offer_id__in=offer_ids)
                | Q(listing_id__in=listing_ids)
                | (Q(offer_id__isnull=True) & Q(listing_id__isnull=True))
            )
            .filter(Q(valid_from__gt=at) | Q(valid_until__gt=at))
            .all()
        )
        candidates.extend(t for m in promotions for t in (m.valid_from, m.valid_until))
    if instrument.kind is InstrumentClass.CAPACITY:
        deployments = sorted(
            {row.deployment_id for row in view.rows if row.deployment_id is not None}
        )
        if deployments:
            seats = (
                await ReservedSeat.objects.using(db)
                .filter(deployment_id__in=deployments)
                .filter(Q(valid_from__gt=at) | Q(valid_until__gt=at))
                .all()
            )
            candidates.extend(t for s in seats for t in (s.valid_from, s.valid_until))
    found = _after(at, candidates)
    return next_midnight(at) if found is None else found


# ── One step of one instrument ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StepResult:
    """What one step of one instrument did: how many events it wrote (``-1``:
    stood down — another process had done it; bid events included), the seq
    the book now stands at, and its next instant with no write."""

    instrument_id: int
    events: int
    seq: int
    next_change_at: datetime | None


def rows_json(info: InstrumentInfo, rows: BookRows) -> dict[str, JSONValue]:
    """A book's rows as the snapshot stores them, with what it is a book of."""
    doc = rows.to_json()
    doc["instrument"] = info.to_json()
    return doc


async def _checkpoint(
    instrument_id: int, at: datetime, seq: int, rows: BookRows, db: Database
) -> None:
    """The day's checkpoint of ``instrument_id``, when it has none yet: the
    book as the day began (``rows`` at ``seq``, before this step's events)."""
    day = utc_truncate(at, TruncUnit.DAY)
    last = (
        await BookCheckpoint.objects.using(db)
        .filter(instrument_id=instrument_id)
        .order_by("-day_start")
        .first()
    )
    if last is not None and last.day_start >= day:
        return
    await (
        authority_objects(BookCheckpoint, _THIS)
        .using(db)
        .bulk_create(
            [
                BookCheckpoint(
                    instrument_id=instrument_id,
                    day_start=day,
                    seq=seq,
                    rows=rows.to_json(),
                    events_before=seq - (0 if last is None else last.seq),
                )
            ],
            ignore_conflicts=True,
        )
    )


# ── What a judgement is made under ───────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Eligibility:
    """What the bids of a book are judged under beside its asks: the
    promotions and contracts in force on its offers (``digest`` — a step
    that finds it moved re-judges every bid: a discount can create a cross
    with no ask change), and per organization with bids the most its
    discounts can take off a list price (``discounts``, basis points;
    ``None`` — a fixed discount may apply, unbounded) — the prefilter's
    per-request bound (:mod:`services.marketplace.book_depth`)."""

    digest: str
    discounts: Mapping[int, int | None]


async def eligibility_of(
    rows: BookRows, org_ids: Collection[int], at: datetime, db: Database
) -> Eligibility:
    """The :class:`Eligibility` of ``rows``' offers at ``at`` for the
    organizations ``org_ids`` — two indexed reads."""
    offers = sorted(rows.asks)
    if not offers:
        return Eligibility("", {})
    listings = sorted({row.listing_id for row in rows.asks.values()})
    providers = sorted({row.provider_id for row in rows.asks.values()})
    modifiers = (
        await Modifier.objects.using(db)
        .filter(
            Q(offer_id__in=offers)
            | Q(listing_id__in=listings)
            | (Q(offer_id__isnull=True) & Q(listing_id__isnull=True))
        )
        .current(at)
        .order_by("id")
        .all()
    )
    contracts = (
        await Contract.objects.using(db)
        .filter(
            Q(listing_id__in=listings)
            | Q(provider_id__in=providers)
            | Q(kind=ContractKind.PLATFORM_DEFAULT)
        )
        .current(at)
        .order_by("id")
        .all()
    )
    text = "m:" + ",".join(str(m.id) for m in modifiers)
    text += "|c:" + ",".join(str(c.id) for c in contracts)
    funded = sum(c.provider_funding_bps + c.platform_funding_bps for c in contracts)
    discounts: dict[int, int | None] = {}
    for org_id in sorted(set(org_ids)):
        total = funded
        fixed = False
        for modifier in modifiers:
            if modifier.customer_org_id not in (None, org_id):
                continue
            if modifier.kind is ModifierKind.PERCENT:
                total += modifier.percent_bps or 0
            else:
                fixed = True
        discounts[org_id] = None if fixed else min(total, BPS)
    return Eligibility(sha256_hex_truncated(text.encode(), 32), discounts)


# ── Bid moves ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BidMove:
    """One bid event to write: its kind, the bid's row as it now stands (a
    cancellation: as it stood), the state and reason (and, cancelled, who
    by) its state takes, the lines a cross keeps (announced, best first)."""

    kind: BookEventKind
    row: BidRow
    state: BidState
    reason: str = ""
    actor: str = ""
    lines: tuple[CrossLine, ...] = ()
    filled: int = 0
    reservations: tuple[str, ...] = ()


def moves_of(
    verdicts: Sequence[Verdict],
    live: Mapping[int, BidRow],
    states: Mapping[int, BidStanding],
) -> list[BidMove]:
    """The events ``verdicts`` call for (module docstring of
    :mod:`services.marketplace.book_judge`): a principal that no longer
    stands cancels (actor ``platform``); a fold refused suspends an open
    bid; an allowed fold resumes a suspended one; an open bid that now
    crosses — having not, or better than last announced — is ``crossed``;
    one that no longer does is ``uncrossed``. Anything else moves only the
    bid's state (its kept offers), never the book. Pure."""
    moves: list[BidMove] = []
    for verdict in verdicts:
        row = live[verdict.bid_id]
        state = states.get(verdict.bid_id)
        announced = None if state is None else state.announced_price
        match verdict.state:
            case BidState.CANCELLED:
                moves.append(
                    BidMove(
                        BookEventKind.BID_CANCELLED,
                        row,
                        BidState.CANCELLED,
                        verdict.reason,
                        PLATFORM_ACTOR,
                    )
                )
            case BidState.SUSPENDED:
                if row.state is BidState.OPEN:
                    moves.append(
                        BidMove(
                            BookEventKind.BID_SUSPENDED,
                            row.moved(BidState.SUSPENDED, False),
                            BidState.SUSPENDED,
                            verdict.reason,
                        )
                    )
            case BidState.OPEN:
                best = verdict.best
                if row.state is BidState.SUSPENDED:
                    moves.append(
                        BidMove(
                            BookEventKind.BID_RESUMED,
                            row.moved(BidState.OPEN, verdict.crossing),
                            BidState.OPEN,
                            lines=verdict.lines,
                        )
                    )
                elif best is not None and (
                    not row.crossing or announced is None or best.price < announced
                ):
                    moves.append(
                        BidMove(
                            BookEventKind.BID_CROSSED,
                            row.moved(BidState.OPEN, True),
                            BidState.OPEN,
                            lines=verdict.lines,
                        )
                    )
                elif row.crossing and best is None:
                    moves.append(
                        BidMove(
                            BookEventKind.BID_UNCROSSED,
                            row.moved(BidState.OPEN, False),
                            BidState.OPEN,
                        )
                    )
    return moves


def notice_of(
    info: InstrumentInfo, move: BidMove, bid_seq: int, at: datetime
) -> dict[str, JSONValue]:
    """An own-order notice: the bid's state as its ``bid_seq``-th event left
    it — a snapshot, not a delta (apply iff ``bid_seq`` is past the last one
    applied for the bid), naming only offers the organization may be shown.
    ``bid_seq`` counts this bid's events only: the book's own seq counts every
    organization's, and two notices of one bid would tell by it how many
    events other organizations' bids had in between."""
    best = move.lines[0] if move.lines else None
    return {
        "bid": move.row.uid,
        "instrument": info.to_json(),
        "bid_seq": bid_seq,
        "event": move.kind.value,
        "state": move.state.value,
        "reason": move.reason,
        "actor": move.actor,
        "crossing": move.row.crossing and move.state is BidState.OPEN,
        "best": None if best is None else best.to_json(),
        "lines": lines_json(move.lines[:NOTICE_LINES_MAX]),
        "valid_until": move.row.valid_until.isoformat(),
        "filled": move.filled,
        "reservations": list(move.reservations),
        "at": at.isoformat(),
    }


def notice_event_id(uid: str, bid_seq: int) -> str:
    """The one event id an own-order notice is emitted under: once per bid
    per event of it, whatever retries."""
    return f"book-order:{uid}:{bid_seq}"


async def write_bid_moves(
    info: InstrumentInfo,
    start: int,
    moves: Sequence[BidMove],
    cause: BookEventCause,
    at: datetime,
    db: Database,
    ledger: NoticeLedger,
) -> int:
    """Append ``moves`` as the instrument's next events after ``start``, in
    the caller's transaction under the instrument's lock: each event, its
    bid's state and its own-order notice to the bid's organization (the
    platform outbox — at-least-once, idempotent by event id, rolled back with
    the event). The seq the book stands at after them."""
    if not moves:
        return start
    await (
        authority_objects(BookEvent, _THIS)
        .using(db)
        .bulk_create(
            [
                BookEvent(
                    instrument_id=info.id,
                    seq=start + n,
                    kind=move.kind,
                    cause=cause,
                    at=at,
                    bid_id=move.row.bid_id,
                    row=BookChange(
                        move.kind,
                        None,
                        None,
                        move.row,
                        move.row.bid_id,
                        _note(move),
                    ).row_json(),
                )
                for n, move in enumerate(moves, 1)
            ]
        )
    )
    for n, move in enumerate(moves, 1):
        seq = start + n
        crossing = move.state is BidState.OPEN and move.row.crossing
        best = move.lines[0] if move.lines else None
        state = (
            authority_objects(BidStanding, _THIS)
            .using(db)
            .filter(bid_id=move.row.bid_id)
        )
        if move.kind in BID_LEAVING_KINDS:
            updated = await state.update(
                state=move.state,
                last_seq=seq,
                moves=F("moves") + 1,
                crossing=False,
                announced_price=None,
                reason=move.reason,
                actor=move.actor,
                closed_at=at,
                filled=move.filled,
                reservations=list(move.reservations),
                returning=["moves"],
            )
        else:
            updated = await state.update(
                state=move.state,
                last_seq=seq,
                moves=F("moves") + 1,
                crossing=crossing,
                announced_price=None if best is None or not crossing else best.price,
                reason=move.reason,
                returning=["moves"],
            )
        if not updated:
            raise RuntimeError(f"bid {move.row.uid} has no state to move")
        bid_seq = int(updated[0]["moves"])
        notice = notice_of(info, move, bid_seq, at)
        ledger.add_webhook(
            WebhookEvent(
                org_owner(move.row.org_id),
                BOOK_OWN_ORDER,
                notice,
                notice_event_id(move.row.uid, bid_seq),
            )
        )
        # And to the organization's own-order stream watches on this book.
        await forward_own_order(info.id, move.row.org_id, notice, seq, db, ledger)
        if move.kind is BookEventKind.BID_CROSSED or (
            move.kind is BookEventKind.BID_RESUMED and crossing
        ):
            BOOK_CROSSES.inc_tuple((move.row.kind.value,))
    return start + len(moves)


async def record_bid_verb(
    snapshot: BookSnapshot, moves: Sequence[BidMove], at: datetime, db: Database
) -> int:
    """What a bid verb (:mod:`services.marketplace.book_bids`) writes to the
    book, in its transaction under the instrument's lock (taken first, by
    the verb): ``moves`` as the instrument's next events (``cause = bid``)
    with their states and notices, the snapshot's bid rows and seq moved
    with them — its asks, its instant and its cadenced depth untouched —
    and its clock set to now, so the job's next pass judges a bid just
    opened (woken at COMMIT by a notification on the book's channel). Last,
    the instrument's ``mkt-book`` key is raised. The seq the book stands
    at."""
    rows = BookRows.from_json(snapshot.rows)
    info_doc = snapshot.rows.get("instrument")
    if not isinstance(info_doc, dict):
        raise ValueError(f"book snapshot {snapshot.instrument_id} names no instrument")
    info = InstrumentInfo.from_json(info_doc)
    ledger = NoticeLedger()
    seq = await write_bid_moves(
        info, snapshot.seq, moves, BookEventCause.BID, at, db, ledger
    )
    moved = rows.with_bids(bids_after(rows.bids, moves))
    wake = _wake_now(snapshot.next_change_at)
    # The snapshot's rows and seq move; its public rendering and the book's
    # `mkt-book` key do NOT: a reader who is not the bid's owner is shown bid
    # activity only as banded depth at the cadence point, never per event
    # (a rendering or an ETag that moved with each bid verb would tell when
    # another organization opened or cancelled a bid).
    await (
        authority_objects(BookSnapshot, _THIS)
        .using(db)
        .filter(instrument_id=snapshot.instrument_id)
        .update(seq=seq, rows=rows_json(info, moved), next_change_at=wake)
    )
    await db.execute("SELECT pg_notify($1, $2)", BOOK_INPUTS_CHANNEL, "")
    await ledger.write(db, at)
    return seq


def _wake_now(next_change_at: datetime | None) -> datetime:
    """A book's ``next_change_at`` moved to now at the latest — a step the
    job owes at once (a bid verb, a resume). Now on the platform's clock,
    the one ``next_change_at`` and every run's due query are on: this
    host's ``utc_now()``. Every serving process runs the job and the write
    notifies them all; the host that wrote it finds it due on its own clock
    at once, and a host whose clock is ahead of it too."""
    now = utc_now()
    return now if next_change_at is None else min(next_change_at, now)


def _note(move: BidMove) -> dict[str, str]:
    note: dict[str, str] = {}
    if move.reason:
        note["reason"] = move.reason
    if move.actor:
        note["actor"] = move.actor
    if move.filled:
        note["filled"] = str(move.filled)
        note["reservations"] = ",".join(move.reservations)
    return note


# ── FIRM bids' credit holds ──────────────────────────────────────────────────

FIRM_HOLD_PREFIX = "bid:"


def firm_hold_ref(uid: str) -> str:
    """The credit hold a FIRM bid stands behind (:mod:`services.marketplace.credit`):
    one per bid, taken when it opens, ended once — released when the bid
    leaves the book unfilled, consumed by its fill."""
    return FIRM_HOLD_PREFIX + uid


@dataclass(frozen=True, slots=True)
class FirmEnd:
    """A FIRM bid leaving the book unfilled, and why (its hold is released)."""

    org_id: int
    bid_id: int
    uid: str
    reason: str


def firm_ends(
    moves: Sequence[BidMove], expired: Iterable[BidRow] = ()
) -> list[FirmEnd]:
    """The FIRM bids ``moves`` cancel and those ``expired`` (a bid's expiry is
    derived from its ``valid_until``: the step that first sees it gone
    releases its hold). Pure."""
    ends = [
        FirmEnd(m.row.org_id, m.row.bid_id, m.row.uid, m.reason or "cancelled")
        for m in moves
        if m.kind is BookEventKind.BID_CANCELLED and m.row.kind is BidKind.FIRM
    ]
    ends.extend(
        FirmEnd(row.org_id, row.bid_id, row.uid, "expired")
        for row in expired
        if row.kind is BidKind.FIRM
    )
    return ends


BOOK_FIRM_HOLDS_MISSING = Counter(
    "hyperdjango_marketplace_book_firm_holds_missing_total",
    "FIRM bids that left the book (or came to fill) with no open credit hold "
    "— ended outside the book; the doctor's book_firm_holds names them",
)


async def release_firm_holds(ends: Sequence[FirmEnd], db: Database) -> None:
    """Release the holds of ``ends``, in the caller's transaction, their
    organizations' credit locks taken in ascending organization order —
    the one order every writer that takes several takes them in, after the
    instrument's and any deployment's lock. A hold already gone (ended
    outside the book) is the end state asked for: counted and logged, never
    a failure that would stop the instrument's step."""
    for end in sorted(ends, key=lambda e: (e.org_id, e.bid_id)):
        try:
            await release(firm_hold_ref(end.uid), db, consumed=False, reason=end.reason)
        except HoldNotFound:
            BOOK_FIRM_HOLDS_MISSING.inc()
            logger.warning(
                "marketplace: FIRM bid {uid} left the book ({why}) with no open "
                "credit hold",
                uid=end.uid,
                why=end.reason,
            )


async def rejudge_all(instrument_id: int, db: Database) -> None:
    """Have the book job judge every resting bid of ``instrument_id`` at its
    next step (a book the operator resumed), in the caller's transaction
    under the instrument's lock: their judgement cleared, the book's clock
    set to now at the latest (:func:`_wake_now`), and the job woken at
    COMMIT."""
    at = utc_now()
    await (
        authority_objects(BidStanding, _THIS)
        .using(db)
        .filter(
            instrument_id=instrument_id,
            state__in=sorted(s.value for s in RESTING_BID_STATES),
        )
        .update(judged_at=None)
    )
    await (
        authority_objects(BookSnapshot, _THIS)
        .using(db)
        .filter(
            Q(next_change_at__isnull=True) | Q(next_change_at__gt=at),
            instrument_id=instrument_id,
        )
        .update(next_change_at=at)
    )
    await db.execute("SELECT pg_notify($1, $2)", BOOK_INPUTS_CHANNEL, "")


@dataclass(frozen=True, slots=True)
class SiblingFirm:
    """The crossing FIRM bids resting on an instrument's sibling capacity
    books (the same model, mode, tier and currency, another term), as the
    step's plan reads them, and whether one of them is not yet judged."""

    bids: tuple[FirmBid, ...]
    lines: Mapping[int, tuple[CrossLine, ...]]
    unjudged: bool


async def _sibling_firm(
    instrument: Instrument, rows: BookRows, at: datetime, db: Database
) -> SiblingFirm:
    """The competing FIRM bids of ``instrument``'s sibling capacity books:
    each crossing one with its crossed offers as lines on this book's asks
    (the same offers, the same seat-hour prices), cheapest first."""
    siblings = await (
        Instrument.objects.using(db)
        .filter(
            model_id=instrument.model_id,
            mode_id=instrument.mode_id,
            tier_id=instrument.tier_id,
            currency=instrument.currency,
            kind=InstrumentClass.CAPACITY,
        )
        .exclude(id=instrument.id)
        .values_list("id", flat=True)
        .all()
    )
    if not siblings:
        return SiblingFirm((), {}, False)
    states = (
        await BidStanding.objects.using(db)
        .filter(
            instrument_id__in=sorted(siblings),
            state=BidState.OPEN,
            valid_until__gt=at,
        )
        .all()
    )
    if not states:
        return SiblingFirm((), {}, False)
    firm = {
        bid.id: bid
        for bid in await RestingBid.objects.using(db)
        .filter(id__in=sorted(s.bid_id for s in states), kind=BidKind.FIRM)
        .all()
    }
    bids: list[FirmBid] = []
    lines: dict[int, tuple[CrossLine, ...]] = {}
    unjudged = False
    for state in states:
        bid = firm.get(state.bid_id)
        if bid is None:
            continue
        if state.judged_at is None:
            unjudged = True
            continue
        if not state.crossing:
            continue
        found: list[tuple[Fraction, int, CrossLine]] = []
        for offer_id in state.cross_offers:
            ask = rows.asks.get(offer_id)
            price = None if ask is None else ask.price(SEAT_HOURS)
            if ask is None or price is None or ask.deployment_id is None:
                continue
            exact = per_seat_hour(price.amount, price.per, price.unit)
            found.append(
                (
                    exact,
                    offer_id,
                    CrossLine(
                        offer_id,
                        ask.listing_id,
                        ask.provider,
                        round_for_display(exact, LEDGER_SCALE),
                        ask.deployment_id,
                        exact,
                    ),
                )
            )
        if found:
            found.sort(key=lambda item: (item[0], item[1]))
            bids.append(firm_bid(bid, sibling=True))
            lines[bid.id] = tuple(item[2] for item in found)
    return SiblingFirm(tuple(bids), lines, unjudged)


BAND_REST = timedelta(minutes=1)
"""How long a bid rests before it counts toward ``k`` in the bid depth: one
full cadence interval (bands are computed each minute)."""


async def _counted_bids(
    bids: Mapping[int, BidRow], minute: datetime, at: datetime, db: Database
) -> frozenset[int]:
    """The bids that count toward ``k`` in the depth at the cadence point
    ``minute``: resting since a full cadence interval before it, of an
    organization that stands in the market
    (:func:`~services.marketplace.credit.market_standing`) — a free sybil
    organization's indicative bids never make a band publish (A9-10)."""
    if not bids:
        return frozenset()
    rested = await (
        RestingBid.objects.using(db)
        .filter(id__in=sorted(bids), valid_from__lte=minute - BAND_REST)
        .values("id", "org_id")
        .all()
    )
    standing = await market_standing({int(r["org_id"]) for r in rested}, at, db)
    return frozenset(int(r["id"]) for r in rested if int(r["org_id"]) in standing)


async def _firm_crossing(
    verdicts: Sequence[Verdict], live: Mapping[int, BidRow], db: Database
) -> dict[int, RestingBid]:
    """The FIRM bids ``verdicts`` leave open and crossing, by id."""
    ids = sorted(
        v.bid_id
        for v in verdicts
        if v.state is BidState.OPEN
        and v.crossing
        and live[v.bid_id].kind is BidKind.FIRM
    )
    if not ids:
        return {}
    return {
        bid.id: bid
        for bid in await RestingBid.objects.using(db).filter(id__in=ids).all()
    }


async def _fill_all(
    firm_bids: Sequence[FirmBid],
    lines: Mapping[int, Sequence[CrossLine]],
    free: Mapping[int, int],
    firm: Mapping[int, RestingBid],
    rows: Mapping[int, BidRow],
    info: InstrumentInfo,
    db: Database,
) -> tuple[list[BidMove], frozenset[int]]:
    """Fill the crossing FIRM bids in priority order (their locks taken),
    planning the bids behind each fill again from the seats actually left: a
    refused fill's seats and a cancelled bid's go to the next. The moves they
    make — ``bid_filled`` with the seats and reservations bought, or, the
    credit authority refusing, ``bid_cancelled`` (``credit_exceeded``, by the
    platform, its credit given back at once so the organization's next bid
    is checked without it); a plan the book moved under leaves its bid
    resting — and the deployments reserved on (the step raises the book's
    inputs for them)."""
    moves: list[BidMove] = []
    reserved_on: set[int] = set()
    left = dict(free)
    queue = priority(firm_bids)
    while queue:
        plans = plan_fills(queue, lines, left)
        if not plans:
            break
        plan = plans[0]
        # The bids ahead of it could not fill from these seats; fewer seats
        # are left after it, so they cannot later in this step either.
        at = next(n for n, b in enumerate(queue) if b.bid_id == plan.bid_id)
        ahead = queue[at]
        queue = queue[at + 1 :]
        if ahead.sibling:
            # A sibling book's bid ahead in priority: its seats are taken in
            # the plan, and its own book's step fills it.
            for allocation in plan.allocations:
                left[allocation.deployment_id] -= allocation.seats
            continue
        bid = firm[plan.bid_id]
        row = rows[plan.bid_id]
        outcome = await fill(plan, bid, firm_hold_ref(bid.uid), info, db)
        match outcome.result:
            case FillResult.FILLED:
                for allocation in plan.allocations:
                    left[allocation.deployment_id] -= allocation.seats
                reserved_on.update(a.deployment_id for a in plan.allocations)
                moves.append(
                    BidMove(
                        BookEventKind.BID_FILLED,
                        row.moved(BidState.FILLED, False),
                        BidState.FILLED,
                        filled=plan.seats,
                        reservations=outcome.reservations,
                    )
                )
            case (
                FillResult.CREDIT_EXCEEDED
                | FillResult.HOLD_MISSING
                | FillResult.NOT_MANAGED
            ):
                cancelled = BidMove(
                    BookEventKind.BID_CANCELLED,
                    row,
                    BidState.CANCELLED,
                    outcome.reason,
                    PLATFORM_ACTOR,
                )
                moves.append(cancelled)
                # Its credit back now (its credit lock is held): the next
                # bid of its organization is checked without this hold.
                await release_firm_holds(firm_ends([cancelled]), db)
            case FillResult.REFUSED:
                # Counted on the bid: a plan refused step after step is the
                # doctor's (book_fill_refused), never only a log line.
                await (
                    authority_objects(BidStanding, _THIS)
                    .using(db)
                    .filter(bid_id=bid.id)
                    .update(
                        fill_refusals=F("fill_refusals") + 1,
                        fill_refused=outcome.refusal,
                    )
                )
                logger.info(
                    "marketplace: FIRM bid {uid} not filled, the book moved: {why}",
                    uid=bid.uid,
                    why=outcome.reason,
                )
    return moves, frozenset(reserved_on)


def bids_after(
    live: Mapping[int, BidRow], moves: Sequence[BidMove]
) -> dict[int, BidRow]:
    """``live`` with ``moves`` applied — what the snapshot holds after them
    (the same fold :func:`~services.marketplace.book_rows.replay` makes)."""
    bids = dict(live)
    for move in moves:
        if move.kind in BID_LEAVING_KINDS:
            bids.pop(move.row.bid_id, None)
        else:
            bids[move.row.bid_id] = move.row
    return bids


async def _judged(
    verdicts: Sequence[Verdict],
    states: Mapping[int, BidStanding],
    at: datetime,
    db: Database,
) -> None:
    """Each judged bid's state as its verdict left it: when it was judged,
    the offers kept and the best of them — what the prefilter reads next
    (never an event: the book moves only by :func:`moves_of`). One
    statement for every verdict, however many bids the step judged."""
    rows: list[dict[str, JSONValue]] = []
    for verdict in verdicts:
        if verdict.state is BidState.CANCELLED or verdict.bid_id not in states:
            continue
        best = verdict.best
        rows.append(
            {
                "bid_id": verdict.bid_id,
                "cross_offers": sorted(line.offer_id for line in verdict.lines),
                "best_offer_id": None if best is None else best.offer_id,
                # Exact: the decimal's text, never a float.
                "best_price": None if best is None else str(best.price),
            }
        )
    if rows:
        await db.execute(_JUDGED_SQL, at, fast_json_dumps(rows).decode())


_JUDGED_SQL = (
    f'UPDATE "{BidStanding._meta.table}" AS s SET judged_at = $1, '
    "cross_offers = x.cross_offers, best_offer_id = x.best_offer_id, "
    "best_price = x.best_price, updated_at = clock_timestamp() "
    "FROM jsonb_to_recordset($2::jsonb) AS x(bid_id bigint, cross_offers jsonb, "
    "best_offer_id bigint, best_price numeric) WHERE s.bid_id = x.bid_id"
)
"""Every judged bid's state in one statement (:func:`_judged`) — the book
module is the table's write authority; its TimestampMixin column moves with
the write."""


def next_minute(at: datetime) -> datetime:
    """The next whole minute after ``at`` — bid depth's cadence."""
    return minute_of(at) + timedelta(minutes=1)


def minute_of(at: datetime) -> datetime:
    """The minute ``at`` falls in — the cadence point bid depth is shown at."""
    return utc_truncate(at, TruncUnit.MINUTE)


# ── One step of one instrument ───────────────────────────────────────────────


async def step_instrument(
    instrument: Instrument,
    catalog: Catalog,
    cause: BookEventCause,
    read_at: datetime | None,
    db: Database,
    *,
    stated: datetime | None = None,
    refold: Collection[int] = (),
) -> StepResult:
    """Recompute ``instrument``'s book under its lock, judge its bids and
    record what moved (module docstring). ``read_at`` is when the run read
    the inputs that call for an ``input`` step: a book computed after it
    already holds them (another process's step), and the step stands down;
    a ``clock`` step stands down once the instant it was called for has been
    moved on; a ``routing`` step (``refold``: the organizations whose
    policies or ceilings moved, whose bids it folds again) never does.

    Two instants (:class:`~services.marketplace.models.BookSnapshot`): ``at``,
    the database's clock at the lock — the step's order, its events, the
    stand-down proof, halts, suspensions, credit and the bids — and
    ``market_at``, the platform's clock the market inputs are judged at
    (:func:`book_market_now`). ``read_at`` is on the database's clock (the
    run read it with ``clock_timestamp()``); a clock step's instant, like
    every ``next_change_at``, on the platform's.

    ``stated`` computes the book at that instant — on both clocks — instead
    of reading them — for a caller that states the instant (a test stepping
    a book through the transitions it recorded, as the spot tests post at
    the instants they state); it may never go back past either of the
    snapshot's own."""
    async with db.transaction():
        locked_at = await locked_key(db, BOOK_NS, instrument.id)
        snapshot = (
            await BookSnapshot.objects.using(db)
            .filter(instrument_id=instrument.id)
            .first()
        )
        if stated is None:
            at = locked_at
            market_at = book_market_now(snapshot)
        else:
            at = market_at = stated
        if snapshot is not None and (
            at < snapshot.at or market_at < snapshot.market_at
        ):
            raise ValueError(
                f"instrument {instrument.id}'s book stands at "
                f"{snapshot.at.isoformat()} (market "
                f"{snapshot.market_at.isoformat()}); it is never computed for "
                f"an earlier instant ({at.isoformat()}, market "
                f"{market_at.isoformat()})"
            )
        if snapshot is not None:
            done = (
                cause is BookEventCause.INPUT
                and read_at is not None
                and snapshot.at >= read_at
            ) or (
                cause is BookEventCause.CLOCK
                and (
                    snapshot.next_change_at is None
                    or snapshot.next_change_at > market_at
                )
            )
            if done:
                BOOK_STEPS.inc_tuple(("skipped",))
                return StepResult(
                    instrument.id, -1, snapshot.seq, snapshot.next_change_at
                )
        computed = await compute_book(instrument, catalog, market_at, db)
        old = EMPTY_ROWS if snapshot is None else BookRows.from_json(snapshot.rows)
        changes = diff_rows(old, computed.rows)
        recorded = BookEventCause.COLD if snapshot is None else cause
        start = 0 if snapshot is None else snapshot.seq
        await _checkpoint(instrument.id, at, start, old, db)
        seq = await _write_changes(instrument.id, start, changes, recorded, at, db)
        # What a reader who owns no bid is shown moves with the asks and sizes
        # only (the bid side is banded depth at the cadence point).
        ask_seq = (0 if snapshot is None else snapshot.ask_seq) + len(changes)
        info = catalog.info(instrument)
        # The bids: those still in force at this instant (an expired one
        # leaves the book with no event — derived from its valid_until),
        # judged as the step calls for, and moved by the verdicts.
        live = dict(old.live_at(at).bids)
        states = (
            {
                s.bid_id: s
                for s in await BidStanding.objects.using(db)
                .filter(bid_id__in=sorted(live))
                .all()
            }
            if live
            else {}
        )
        eligibility = await eligibility_of(
            computed.rows, {row.org_id for row in live.values()}, market_at, db
        )
        asks_due = (
            snapshot is None
            or snapshot.asks_change_at is None
            or snapshot.asks_change_at <= market_at
        )
        judge_all = (
            snapshot is None
            or recorded is BookEventCause.COLD
            or (cause is BookEventCause.CLOCK and asks_due)
            or eligibility.digest != snapshot.eligibility
        )
        if judge_all:
            wanted = set(live)
        else:
            wanted = {b for b, s in states.items() if s.judged_at is None}
            refolded = set(refold)
            wanted |= {b for b, row in live.items() if row.org_id in refolded}
            changed: dict[int, AskRow | None] = {}
            for change in changes:
                if change.offer_id is not None:
                    changed[change.offer_id] = (
                        change.row if isinstance(change.row, AskRow) else None
                    )
            if changed:
                wanted |= rejudged(
                    live.values(),
                    {b: frozenset(s.cross_offers) for b, s in states.items()},
                    changed,
                    instrument.tick,
                    eligibility.discounts,
                )
        if instrument.kind is InstrumentClass.CAPACITY:
            # Seats freed or taken decide a capacity bid's cross (the judge
            # reads the size rows): the bids a size change can move are
            # judged (size_rejudged), and a fill's price-time priority is
            # fair only over every FIRM bid that may compete for the seats:
            # judging one FIRM bid judges them all.
            wanted |= size_rejudged(changes, old, computed.rows, live, states)
            if any(live[b].kind is BidKind.FIRM for b in wanted):
                wanted |= {b for b, row in live.items() if row.kind is BidKind.FIRM}
        if await halt_in_force(instrument.id, at, db) is not None:
            # Halted by the operator: its bids are neither judged nor
            # filled (they may still be cancelled, and expire) until it is
            # resumed — which has every resting bid judged again.
            wanted = set()
        verdicts = await judge(
            info,
            catalog.judged(instrument),
            computed.rows.with_bids(live),
            wanted,
            at,
            db,
            market_at=market_at,
        )
        BOOK_REJUDGED.inc(len(verdicts))
        skipped = bool(set(wanted) - {v.bid_id for v in verdicts})
        await _judged(verdicts, states, at, db)
        moves = moves_of(verdicts, live, states)
        # FIRM fills (services.marketplace.book_fill): the crossing FIRM bids
        # in price-time priority over the seats this book holds, planned
        # before anything is written; then every lock the step will take, in
        # the one global order, before its first write.
        firm = await _firm_crossing(verdicts, live, db)
        firm_bids = [firm_bid(bid) for bid in firm.values()]
        lines: dict[int, Sequence[CrossLine]] = {
            v.bid_id: v.lines for v in verdicts if v.bid_id in firm
        }
        free = {d: size.free for d, size in computed.rows.sizes.items()}
        fillable = bool(plan_fills(firm_bids, lines, free))
        if fillable:
            # The sibling capacity books' crossing FIRM bids compete for the
            # same deployments' seats (book_fill's module docstring).
            siblings = await _sibling_firm(instrument, computed.rows, at, db)
            if siblings.unjudged:
                fillable = False
                skipped = True
            else:
                firm_bids.extend(siblings.bids)
                lines.update(siblings.lines)
        # FIRM bids leaving the book unfilled — cancelled by the platform, or
        # expired since the last step — give their credit back.
        ends = firm_ends(
            moves, (row for bid_id, row in old.bids.items() if bid_id not in live)
        )
        if fillable:
            await lock_for_fills(
                (
                    line.deployment_id
                    for held in lines.values()
                    for line in held
                    if line.deployment_id is not None
                ),
                [*(e.org_id for e in ends), *(b.org_id for b in firm_bids)],
                info.currency,
                db,
            )
        ledger = NoticeLedger()
        seq = await write_bid_moves(info, seq, moves, recorded, at, db, ledger)
        await release_firm_holds(ends, db)
        reserved_on: frozenset[int] = frozenset()
        if fillable:
            filled, reserved_on = await _fill_all(
                firm_bids, lines, free, firm, bids_after(live, moves), info, db
            )
            seq = await write_bid_moves(info, seq, filled, recorded, at, db, ledger)
            moves = [*moves, *filled]
        book_rows = computed.rows
        if reserved_on:
            # The fills took these deployments' seats (their capacity locks
            # held): their sizes as they now stand, recorded in this step —
            # never shown free until the next pass.
            held = {
                d: s.provider_id for d, s in book_rows.sizes.items() if d in reserved_on
            }
            after = await sizes_of(instrument, held, market_at, db)
            sized = BookRows(book_rows.asks, {**book_rows.sizes, **after})
            refilled = diff_rows(book_rows, sized)
            seq = await _write_changes(instrument.id, seq, refilled, recorded, at, db)
            ask_seq += len(refilled)
            changes = [*changes, *refilled]
            book_rows = sized
        bids = bids_after(live, moves)
        rows = book_rows.with_bids(bids)
        # Bid depth, on its cadence: computed at the first step of each
        # minute, so it describes the book as that minute began and never
        # moves per event.
        minute = minute_of(at)
        held_bands = (
            snapshot.bands
            if snapshot is not None
            and snapshot.bands_at is not None
            and snapshot.bands_at >= minute
            else None
        )
        bands = (
            held_bands
            if held_bands is not None
            else bands_of(
                bids.values(),
                instrument.band_ticks,
                minute,
                await _counted_bids(bids, minute, at, db),
            )
        )
        bands_at = minute if held_bands is None else snapshot.bands_at
        # The market watches: judged on the move this step made, notified in
        # this transaction; a notice an interval held back wakes the book
        # when the interval ends.
        watched = await judge_watches(
            info,
            old,
            rows,
            seq,
            at,
            db,
            ask_seq=ask_seq,
            ledger=ledger,
            asks_moved=bool(changes),
            new_bids=BidBands.from_json(bands),
            bids_moved=held_bands is None,
        )
        # The instants on the lock's clock — a watch's held notice, a bid's
        # expiry, bid depth's next minute, the next database day's
        # checkpoint — wake the job on the platform's clock, the one
        # next_change_at is on: each carried over by its distance from `at`.
        locked: list[datetime | None] = [watched.wake_at, next_midnight(at)]
        locked.extend(row.valid_until for row in bids.values())
        if bids or _has_levels(bands):
            locked.append(next_minute(at))
        wakes: list[datetime | None] = [
            computed.next_change_at,
            *on_market_clock(locked, at, market_at),
        ]
        if skipped:
            wakes.append(market_at + JUDGE_RETRY)
        next_change_at = _after(market_at, wakes)
        k = KAnonymity.from_settings()
        await (
            authority_objects(BookSnapshot, _THIS)
            .using(db)
            .bulk_create(
                [
                    BookSnapshot(
                        instrument_id=instrument.id,
                        seq=seq,
                        ask_seq=ask_seq,
                        at=at,
                        market_at=market_at,
                        rows=rows_json(info, rows),
                        public=render_public(
                            info, ask_seq, rows, k, BidBands.from_json(bands)
                        ),
                        next_change_at=next_change_at,
                        asks_change_at=computed.next_change_at,
                        bands=bands,
                        bands_at=bands_at,
                        eligibility=eligibility.digest,
                    )
                ],
                update_conflicts=True,
                unique_fields=["instrument_id"],
                update_fields=[
                    "seq",
                    "ask_seq",
                    "at",
                    "market_at",
                    "rows",
                    "public",
                    "next_change_at",
                    "asks_change_at",
                    "bands",
                    "bands_at",
                    "eligibility",
                ],
            )
        )
        # The stream notices, their organizations' heads taken in order;
        # then the market-wide counter, last.
        await ledger.write(db, at)
        if reserved_on:
            # The fills' reservations moved these deployments' seats: the
            # book's inputs are raised once, here, after the step's last
            # write and before mkt-book (inputs → mkt-book, always).
            await book_inputs_moved(db, deployments=tuple(sorted(reserved_on)))
        if changes or snapshot is None or held_bands is None:
            # Readers' renderings moved (asks, sizes, or the cadenced bid
            # depth) — never for a bid event alone, which a reader who does
            # not own the bid is not shown per event. Last before COMMIT: the
            # watch's counter row is market-wide and stays locked to the end
            # of the transaction.
            await BOOK_WATCH.raise_in(db, instrument.id, adopt=False)
    events = len(changes) + len(moves)
    if changes:
        BOOK_EVENTS.inc_tuple((recorded.value,), len(changes))
    if moves:
        BOOK_BID_EVENTS.inc_tuple((recorded.value,), len(moves))
    BOOK_STEPS.inc_tuple(("changed" if events else "unchanged",))
    if cause is BookEventCause.CLOCK:
        BOOK_CLOCK_TRANSITIONS.inc()
    _count_levels(instrument.id, rows)
    return StepResult(instrument.id, events, seq, next_change_at)


def _has_levels(bands: Mapping[str, JSONValue]) -> bool:
    levels = bands.get("levels")
    return isinstance(levels, list) and bool(levels)


def _count_levels(instrument_id: int, rows: BookRows) -> None:
    asks = list(rows.asks.values())
    levels = sum(len(levels_of(asks, metric).prices) for metric in metrics_of(asks))
    open_bids = {kind: 0 for kind in BidKind}
    for bid in rows.bids.values():
        if bid.state is BidState.OPEN:
            open_bids[bid.kind] += 1
    with _LEVELS_LOCK:
        _LEVELS[instrument_id] = levels
        _OPEN_BIDS[instrument_id] = open_bids
        total = sum(_LEVELS.values())
        by_kind = {
            kind: sum(held[kind] for held in _OPEN_BIDS.values()) for kind in BidKind
        }
    BOOK_LEVELS.set_tuple(("ask",), total)
    for kind, count in by_kind.items():
        BOOK_OPEN_BIDS.set_tuple((kind.value,), count)


# ── A pass ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BookRun:
    """What one pass did: whether it was a cold start, the models whose
    inputs moved, the instruments stepped (and of them how many changed,
    how many stood down, how many for the clock), the events written, the
    inputs counter it folded to and the earliest next instant of any
    book (on the platform's clock)."""

    cold: bool
    models: int
    stepped: int
    changed: int
    skipped: int
    clock: int
    events: int
    seen: int
    next_change_at: datetime | None

    def wake_in(self) -> float | None:
        """Seconds until the earliest book's next change — how long the job
        sleeps after this pass (at most; a notification or the poll wakes it
        sooner). On one clock: ``next_change_at`` is the platform's, read
        against ``utc_now()``. ``None``: no book has one."""
        if self.next_change_at is None:
            return None
        return (self.next_change_at - utc_now()).total_seconds()


async def _all_model_ids(db: Database) -> list[int]:
    return sorted(
        {row.model_id for row in await OfferIndex.objects.using(db).all()}
        | {i.model_id for i in await Instrument.objects.using(db).all()}
    )


async def _advance_feed(seen: int, db: Database, name: str = FEED_NAME) -> None:
    """Move the feed ``name`` to ``seen`` — forward only, under its own
    lock."""
    async with db.transaction():
        await locked_key(db, BOOK_NS, _FEED_LOCK, name)
        row = await BookFeed.objects.using(db).filter(name=name).first()
        if row is None:
            await (
                authority_objects(BookFeed, _THIS)
                .using(db)
                .bulk_create([BookFeed(name=name, seen=seen)])
            )
        elif seen > row.seen:
            await (
                authority_objects(BookFeed, _THIS)
                .using(db)
                .filter(name=name)
                .update(seen=seen)
            )


async def _routing_moved(db: Database) -> tuple[int, dict[int, frozenset[int]]]:
    """The organizations whose routing generation (their policies, their
    spend ceilings) moved past the job's routing feed and that hold resting
    bids: the counter value read, and per instrument those of them with
    bids there. Each such organization's generation is read fresh into this
    thread, so the fold that follows is made under it."""
    feed = await BookFeed.objects.using(db).filter(name=ROUTING_FEED_NAME).first()
    changes = await ROUTING_WATCH.changed_since(db, -1 if feed is None else feed.seen)
    orgs = sorted(changes.values)
    if not orgs:
        return changes.seen, {}
    held = (
        await BidStanding.objects.using(db)
        .filter(org_id__in=orgs, state__in=sorted(s.value for s in RESTING_BID_STATES))
        .values("instrument_id", "org_id")
        .all()
    )
    by_instrument: dict[int, set[int]] = {}
    for row in held:
        by_instrument.setdefault(int(row["instrument_id"]), set()).add(
            int(row["org_id"])
        )
    for org_id in sorted({org for found in by_instrument.values() for org in found}):
        await ROUTING_WATCH.fresh(db, org_id)
    return changes.seen, {k: frozenset(v) for k, v in by_instrument.items()}


async def run_book(db: Database, *, at: datetime | None = None) -> BookRun:
    """One pass of the job: step every instrument whose model's inputs moved
    since the feed, every one whose clock instant has come, and every one
    never computed; then move the feed (module docstring).

    Two clocks, as a step has: the inputs are read at the database's clock
    (``read_at``, what an input step's stand-down compares with the
    snapshot's lock instant), and the books due are those whose
    ``next_change_at`` has come on the platform's (``utc_now()``, the clock
    it is written on and the job sleeps by).

    ``at`` runs the pass as of that instant (every step computed at it, the
    clock read at it, on both clocks) instead of reading them — for a caller
    that states the instant (:func:`step_instrument`); the job never does."""
    feed = await BookFeed.objects.using(db).filter(name=FEED_NAME).first()
    cold = feed is None
    changes = await BOOK_INPUTS.changed_since(db, -1 if cold else feed.seen)
    read_at: datetime = (
        await db.query_val("SELECT clock_timestamp()") if at is None else at
    )
    now = utc_now() if at is None else at
    raised = set(changes.values)
    models = (
        await _all_model_ids(db) if cold or EVERY_MODEL in raised else sorted(raised)
    )
    routing_seen, refold = await _routing_moved(db)
    touched = await derive_instruments(models, db)
    plan: dict[int, BookEventCause] = {i.id: BookEventCause.INPUT for i in touched}
    for instrument_id in refold:
        plan[instrument_id] = BookEventCause.ROUTING
    due = (
        await BookSnapshot.objects.using(db)
        .filter(next_change_at__lte=now)
        .values_list("instrument_id", flat=True)
        .all()
    )
    for instrument_id in due:
        plan.setdefault(instrument_id, BookEventCause.CLOCK)
    snapped = set(
        await BookSnapshot.objects.using(db)
        .values_list("instrument_id", flat=True)
        .all()
    )
    never = await Instrument.objects.using(db).exclude(id__in=sorted(snapped)).all()
    for instrument in never:
        plan.setdefault(instrument.id, BookEventCause.INPUT)
    instruments = {i.id: i for i in touched}
    wanted = sorted(set(plan) - set(instruments))
    if wanted:
        for instrument in (
            await Instrument.objects.using(db).filter(id__in=wanted).all()
        ):
            instruments[instrument.id] = instrument
    ordered = [instruments[i] for i in sorted(plan) if i in instruments]
    catalog = await load_catalog(ordered, db)
    stepped = changed = skipped = clock = events = 0
    for instrument in ordered:
        cause = plan[instrument.id]
        result = await step_instrument(
            instrument,
            catalog,
            cause,
            read_at if cause is BookEventCause.INPUT else None,
            db,
            stated=at,
            refold=refold.get(instrument.id, frozenset()),
        )
        stepped += 1
        if result.events < 0:
            skipped += 1
            continue
        if result.events:
            changed += 1
            events += result.events
        if cause is BookEventCause.CLOCK:
            clock += 1
    await _advance_feed(changes.seen, db)
    await _advance_feed(routing_seen, db, ROUTING_FEED_NAME)
    # The earliest next change is on the platform's clock; the input lag is
    # measured on the database's, the clock the raises were stamped on.
    ended = await db.query_one(
        "SELECT min(next_change_at) AS earliest, clock_timestamp() AS now "
        "FROM mkt_book_snapshots"
    )
    earliest: datetime | None = ended["earliest"]
    if changes.oldest is not None and not cold and at is None:
        BOOK_INPUT_LAG.observe((ended["now"] - changes.oldest).total_seconds())
    _LAST_RUN.finished = monotonic()
    return BookRun(
        cold,
        len(models),
        stepped,
        changed,
        skipped,
        clock,
        events,
        changes.seen,
        earliest,
    )


# ── Replay ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ReplayCheck:
    """A book rebuilt from its log: from which checkpoint (its seq), how
    many events were folded, whether the log was whole between it and the
    snapshot (``gapless``), whether the rebuilt rows equal the stored
    snapshot's (``equal``), whether every bid whose last event is in the
    window stands as its events say (``bids_equal`` over ``bids_checked``:
    state, last seq, seats filled and reservations), and whether every
    fill in the window bought what its event names (``fills_equal`` over
    ``fills_checked``: each reservation the organization's, their seats the
    seats filled)."""

    instrument_id: int
    checkpoint_seq: int
    folded: int
    snapshot_seq: int
    gapless: bool
    equal: bool
    bids_checked: int = 0
    bids_equal: bool = True
    fills_checked: int = 0
    fills_equal: bool = True

    @property
    def consistent(self) -> bool:
        return self.gapless and self.equal and self.bids_equal and self.fills_equal


REPLAY_PAGE = 5000
"""Events one read of a replay takes (a page by seq)."""

_STATE_AFTER: frozendict[BookEventKind, BidState] = frozendict(
    {
        BookEventKind.BID_OPENED: BidState.OPEN,
        BookEventKind.BID_RESUMED: BidState.OPEN,
        BookEventKind.BID_CROSSED: BidState.OPEN,
        BookEventKind.BID_UNCROSSED: BidState.OPEN,
        BookEventKind.BID_SUSPENDED: BidState.SUSPENDED,
        BookEventKind.BID_CANCELLED: BidState.CANCELLED,
        BookEventKind.BID_FILLED: BidState.FILLED,
    }
)
"""The state a bid stands at after each of its lifecycle events."""


@dataclass(slots=True)
class _BidFold:
    """One bid as its events in a replay's window leave it."""

    state: BidState
    last_seq: int
    filled: int = 0
    reservations: tuple[str, ...] = ()


def _fold_bids(events: Sequence[BookEvent]) -> dict[int, _BidFold]:
    folded: dict[int, _BidFold] = {}
    for event in events:
        state = _STATE_AFTER.get(event.kind)
        if state is None or event.bid_id is None:
            continue
        held = folded.get(event.bid_id)
        if held is None:
            held = folded[event.bid_id] = _BidFold(state, event.seq)
        held.state = state
        held.last_seq = event.seq
        if event.kind is BookEventKind.BID_FILLED:
            filled = event.row.get("filled")
            names = event.row.get("reservations")
            held.filled = int(filled) if isinstance(filled, str) else 0
            held.reservations = (
                tuple(n for n in names.split(",") if n)
                if isinstance(names, str)
                else ()
            )
    return folded


async def _bids_stand(
    folded: Mapping[int, _BidFold], snapshot_seq: int, db: Database
) -> tuple[int, bool]:
    """Each folded bid's state against its fold — those whose state has not
    moved past the snapshot since (a later event is beyond this replay). How
    many were checked, and whether every one stands as its events say."""
    if not folded:
        return 0, True
    states = await (
        BidStanding.objects.using(db)
        .filter(bid_id__in=sorted(folded), last_seq__lte=snapshot_seq)
        .all()
    )
    return len(states), all(
        s.state is folded[s.bid_id].state
        and s.last_seq == folded[s.bid_id].last_seq
        and (
            folded[s.bid_id].state is not BidState.FILLED
            or (
                s.filled == folded[s.bid_id].filled
                and tuple(s.reservations) == folded[s.bid_id].reservations
            )
        )
        for s in states
    )


async def _fills_stand(
    folded: Mapping[int, _BidFold], db: Database
) -> tuple[int, bool]:
    """Every fill in the window against the reservations it names: each
    exists, is its bid's organization's, and their seats are the seats
    filled."""
    fills = {b: f for b, f in folded.items() if f.state is BidState.FILLED}
    if not fills:
        return 0, True
    owners = {
        b.id: b.org_id
        for b in await RestingBid.objects.using(db).filter(id__in=sorted(fills)).all()
    }
    named = sorted({uid for f in fills.values() for uid in f.reservations})
    bought = {
        r.uid: r
        for r in (
            await Reservation.objects.using(db).filter(uid__in=named).all()
            if named
            else []
        )
    }
    return len(fills), all(
        bool(f.reservations)
        and all(
            uid in bought and bought[uid].org_id == owners.get(bid_id)
            for uid in f.reservations
        )
        and sum(bought[uid].seats for uid in f.reservations if uid in bought)
        == f.filled
        for bid_id, f in fills.items()
    )


async def verify_replay(
    instrument_id: int, db: Database, *, whole: bool = False
) -> ReplayCheck:
    """Rebuild ``instrument_id``'s book from a checkpoint and its events and
    compare it with the snapshot — and the bids and fills its events name
    with what the database holds (:class:`ReplayCheck`).

    From the latest checkpoint at or before the snapshot; ``whole``: from
    the oldest one whose events are all still kept (the log's retention,
    ``BOOK_EVENT_KEEP``, sweeps the oldest). The instrument's lock is held
    only to read the snapshot and choose the checkpoint; the events are read
    after COMMIT, a page at a time — below the snapshot's seq the log is
    append-only and gapless, so no writer moves what is read."""
    async with db.transaction():
        await locked_key(db, BOOK_NS, instrument_id)
        snapshot = (
            await BookSnapshot.objects.using(db)
            .filter(instrument_id=instrument_id)
            .first()
        )
        if snapshot is None:
            return ReplayCheck(instrument_id, 0, 0, 0, True, True)
        checkpoints = BookCheckpoint.objects.using(db).filter(
            instrument_id=instrument_id, seq__lte=snapshot.seq
        )
        if whole:
            kept = await db.query_val(
                f"SELECT min(seq) FROM {BookEvent._meta.table} WHERE instrument_id = $1",
                instrument_id,
            )
            checkpoint = (
                await checkpoints.filter(seq__gte=(kept or 1) - 1)
                .order_by("seq", "day_start")
                .first()
            )
        else:
            checkpoint = await checkpoints.order_by("-seq", "-day_start").first()
    start = EMPTY_ROWS if checkpoint is None else BookRows.from_json(checkpoint.rows)
    base = 0 if checkpoint is None else checkpoint.seq
    events: list[BookEvent] = []
    after = base
    while after < snapshot.seq:
        page = (
            await BookEvent.objects.using(db)
            .filter(
                instrument_id=instrument_id,
                seq__gt=after,
                seq__lte=min(snapshot.seq, after + REPLAY_PAGE),
            )
            .order_by("seq")
            .all()
        )
        events.extend(page)
        after = min(snapshot.seq, after + REPLAY_PAGE)
    gapless = [e.seq for e in events] == list(range(base + 1, snapshot.seq + 1))
    rebuilt = replay(
        start,
        [
            change_of(e.kind, e.offer_id, e.deployment_id, e.row, e.bid_id)
            for e in events
        ],
    ).live_at(snapshot.at)
    folded = _fold_bids(events)
    bids_checked, bids_equal = await _bids_stand(folded, snapshot.seq, db)
    fills_checked, fills_equal = await _fills_stand(folded, db)
    return ReplayCheck(
        instrument_id,
        base,
        len(events),
        snapshot.seq,
        gapless,
        rebuilt == BookRows.from_json(snapshot.rows),
        bids_checked,
        bids_equal,
        fills_checked,
        fills_equal,
    )


# ── The job, in every serving process ────────────────────────────────────────

#: The readiness check the book job reports on.
BOOK_JOB_READINESS = "book_job"


@dataclass(slots=True, eq=False)
class BookJob:
    """The job on a thread of its own, in one process -- a
    :class:`~hyperdjango.periodic.PeriodicPass`: a pass, then a wait until the
    earliest next instant of any book, a notification on
    :data:`~services.marketplace.book_inputs.BOOK_INPUTS_CHANNEL`
    (:meth:`wake`) or :data:`BOOK_POLL_SECONDS`, whichever is first. A pass
    that raises is logged and counted (``BOOK_RUN_FAILURES``); the next pass
    retries. Readiness is a recent successful pass: a market whose every pass
    fails reads not ready, not merely a thread that is alive."""

    db: Database
    poll_seconds: float = BOOK_POLL_SECONDS
    _runner: PeriodicPass = field(init=False)

    def __post_init__(self) -> None:
        self._runner = PeriodicPass(
            name="marketplace.book",
            run=self._pass,
            interval_seconds=self.poll_seconds,
            failures=BOOK_RUN_FAILURES,
            readiness=BOOK_JOB_READINESS,
        )

    def install(self, app: HyperApp) -> None:
        """Started with ``app`` (on its shutdown path), reported as
        :data:`BOOK_JOB_READINESS`, woken by ``LISTEN`` on the inputs
        channel."""
        self._runner.install(app)

        @app.on_startup
        async def _listen_book() -> None:
            app.listen(BOOK_INPUTS_CHANNEL, self.wake)

    def wake(self, channel: str, payload: str) -> None:
        """The LISTEN callback: run a pass now."""
        self._runner.wake()

    def is_running(self) -> bool:
        """The readiness check (`install_book`): the job's thread alive and a
        pass succeeded recently -- a dead or failing book job is visible
        instead of a market that silently stops moving."""
        return self._runner.is_running()

    def start(self) -> None:
        self._runner.start()

    def stop(self) -> None:
        self._runner.stop()

    async def _pass(self) -> float | None:
        return (await run_book(self.db)).wake_in()


def install_book(app: HyperApp, db: Database) -> BookJob:
    """Run the book job in THIS process, started with ``app`` (and so on its
    shutdown path), reported as ``book_job``, woken by ``LISTEN`` on the
    inputs channel."""
    job = BookJob(db)
    job.install(app)
    return job


for _cls in (
    InstrumentKey,
    Catalog,
    Computed,
    StepResult,
    BookRun,
    ReplayCheck,
    BookEventCause,
    Eligibility,
    BidMove,
):
    pin_class(_cls)
