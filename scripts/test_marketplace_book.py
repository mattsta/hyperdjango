"""The order book's ask side against a real database (OB1).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server). Every pass of the job is run at an instant the test
states (``run_book(db, at=…)`` — the job's own path, the instant being the
one thing the database's clock would otherwise decide), always forward:

  - **cold start** — a pass computes every book (the seed's lifespan may
    have run the job already) and an instrument the index calls for later
    is created and cold started at the pass that first sees it:
    RATE and CAPACITY instruments are derived from the offer index (globex's
    reserved mistral offer gives one CAPACITY instrument per term), every
    event is ``cold`` at the pass's instant, globex's mistral input ask is
    exactly 3 per million = 3 000 000 ticks of 1e-12, and recomputing each
    book from the tables at the snapshot's instant gives the snapshot;
  - **disclosure** — globex's private mistral priority offer (allow rule:
    umbrella only) is in the raw rows, never in the public rendering or
    initech's, and in umbrella's and globex's; the reserved deployment's
    seats are withheld from the public and from initech (one provider, fewer
    than k), exact to globex (its own) and to the operator;
  - **a reservation, then its cancellation** — initech reserves 2 seats for
    an hour: every CAPACITY book of the deployment shows 2 free
    (``input``); cancelled, 4 again;
  - **a reservation's term ends** — initech reserves 1 seat for an hour:
    3 free; at 1 µs before the term's end still 3; at its end 4, a
    ``clock`` event at exactly that instant, with no write;
  - **a listing paused** — every ask of globex's mistral listing leaves
    every book of the model (and the reserved deployment's size); resumed,
    they come back;
  - **an offer closed early** — globex's batch mistral offer closed now is
    gone at the next pass (``input``); acme's reasoner offer closed at a
    later instant stays until 1 µs before it and is gone at it (``clock``);
  - **a pending spot increase** — globex's llama-405b offer posts 0.0011 per
    second, then an increase to 0.0012 announced for five minutes later:
    the book shows 0.0011 up to 1 µs before, and 0.0012 from the announced
    instant — a ``clock`` event there, with no write;
  - **a dated window exception** — acme sets its peak window closed and its
    off-peak window open all day on a weekday: at 09:00 New York time that
    day the llama ask stays off-peak (0.45), while the next weekday at 09:00
    it turns peak (0.90) with a ``clock`` event at exactly that instant;
  - **the doctor** — after a pass every raise is folded and no clock
    transition is overdue; a listing paused with no pass since is named by
    the fold-lag check as an unfolded raise, and the next pass folds it;
  - **replay** — every book, rebuilt from its first checkpoint and its
    events, equals its stored snapshot, and every instrument's events are
    numbered 1…n with no gap.

Run:  uv run hyper-test marketplace_book

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.reads import JSONObject, field, obj, objs  # noqa: E402
from hyperdjango.windows import DaySpan  # noqa: E402
from services.marketplace.analytics_disclosure import KAnonymity  # noqa: E402
from services.marketplace.book import (  # noqa: E402
    FEED_NAME,
    compute_book,
    load_catalog,
    run_book,
    verify_replay,
)
from services.marketplace.book_checks import (  # noqa: E402
    read_fold_lag,
    read_snapshot_age,
)
from services.marketplace.book_read import (  # noqa: E402
    held_book,
    operator_depth,
    org_depth,
    render_public,
)
from services.marketplace.book_rows import BookRows  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.market import (  # noqa: E402
    PER_MILLION,
    CardSpec,
    DaySpec,
    MetricPrice,
    OfferSpec,
    canonical_per,
    close_offer,
    publish_offer,
    set_listing_state,
    set_window_days,
)
from services.marketplace.models import (  # noqa: E402
    BookEvent,
    BookEventCause,
    BookEventKind,
    BookFeed,
    BookSnapshot,
    CatalogModel,
    DayKind,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Listing,
    ListingState,
    Offer,
    OnStale,
    PricingWindow,
    Provider,
    ServiceTier,
    SpotMode,
)
from services.marketplace.spot import (  # noqa: E402
    POLICY_MIN_INTERVAL,
    SPOT_NS,
    SpotPolicySpec,
    post_tick_held,
    set_spot_policy,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
REASONER = "deepseek/deepseek-r1"
HEAVY = "meta-llama/llama-3.1-405b"
DURATION = "request_duration"
NEW_YORK = ZoneInfo("America/New_York")
MICRO = timedelta(microseconds=1)
MINUTE = timedelta(minutes=1)
NOTICE = timedelta(minutes=5)


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


# ── Reads ────────────────────────────────────────────────────────────────────


async def _instrument(
    db: Database,
    model: str,
    mode: str,
    tier: str,
    kind: InstrumentClass = InstrumentClass.RATE,
    term: int = 0,
) -> Instrument:
    catalog = await CatalogModel.objects.using(db).filter(slug=model).first()
    fmode = await FulfillmentMode.objects.using(db).filter(code=mode).first()
    ftier = await ServiceTier.objects.using(db).filter(code=tier).first()
    found = (
        await Instrument.objects.using(db)
        .filter(
            model_id=catalog.id,
            mode_id=fmode.id,
            tier_id=ftier.id,
            currency="USD",
            kind=kind,
            term_hours=term,
        )
        .first()
    )
    if found is None:
        raise AssertionError(f"no instrument {model} {mode}/{tier} {kind.value} {term}")
    return found


async def _snapshot(db: Database, instrument: Instrument) -> BookSnapshot:
    found = (
        await BookSnapshot.objects.using(db).filter(instrument_id=instrument.id).first()
    )
    if found is None:
        raise AssertionError(f"instrument {instrument.id} has no snapshot")
    return found


async def _rows(db: Database, instrument: Instrument) -> BookRows:
    return BookRows.from_json((await _snapshot(db, instrument)).rows)


async def _events(db: Database, instrument: Instrument) -> list[BookEvent]:
    return (
        await BookEvent.objects.using(db)
        .filter(instrument_id=instrument.id)
        .order_by("seq")
        .all()
    )


async def _events_after(
    db: Database, instrument: Instrument, seq: int
) -> list[BookEvent]:
    return [e for e in await _events(db, instrument) if e.seq > seq]


async def _clock(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _provider(db: Database, slug: str) -> Provider:
    return await Provider.objects.using(db).filter(slug=slug).first()


async def _org(db: Database, slug: str) -> int:
    return (await Organization.objects.using(db).filter(slug=slug).first()).id


async def _listing(db: Database, model: str, provider: Provider) -> Listing:
    catalog = await CatalogModel.objects.using(db).filter(slug=model).first()
    return (
        await Listing.objects.using(db)
        .filter(model_id=catalog.id, provider_id=provider.id)
        .first()
    )


async def _offer(
    db: Database, model: str, provider: Provider, mode: str, tier: str
) -> Offer:
    listing = await _listing(db, model, provider)
    fmode = await FulfillmentMode.objects.using(db).filter(code=mode).first()
    ftier = await ServiceTier.objects.using(db).filter(code=tier).first()
    return (
        await Offer.objects.using(db)
        .filter(
            listing_id=listing.id,
            mode_id=fmode.id,
            tier_id=ftier.id,
            valid_until__isnull=True,
        )
        .first()
    )


def _ask(rows: BookRows, offer_id: int, metric: str) -> Decimal | None:
    row = rows.asks.get(offer_id)
    if row is None:
        return None
    ask = row.price(metric)
    return None if ask is None else ask.amount


class Clock:
    """The instants the test states, always forward."""

    def __init__(self, start: datetime) -> None:
        self.at = start

    def to(self, at: datetime) -> datetime:
        if at < self.at:
            raise AssertionError(f"the test's clock never goes back: {at} < {self.at}")
        self.at = at
        return at

    def past(self, at: datetime) -> datetime:
        """``at``, or a microsecond past the latest instant stated."""
        return self.to(max(at, self.at + MICRO))


# ── Tours ────────────────────────────────────────────────────────────────────


async def cold_start(db: Database, clock: Clock) -> None:
    print("\n== cold start ==")
    # The seed runs inside the application's lifespan, whose startup starts
    # the job: the feed may already be there. Either way this pass leaves
    # every instrument computed, and every book's first events are its cold
    # start's.
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    feed = await BookFeed.objects.using(db).filter(name=FEED_NAME).first()
    check("the job's feed is written", feed is not None)
    instruments = await Instrument.objects.using(db).order_by("id").all()
    kinds = {i.kind for i in instruments}
    check("RATE and CAPACITY instruments are derived", kinds == set(InstrumentClass))
    capacity = [i for i in instruments if i.kind is InstrumentClass.CAPACITY]
    check(
        "one CAPACITY instrument per term (1, 24, 168 h)",
        sorted(i.term_hours for i in capacity) == [1, 24, 168],
    )
    for instrument in instruments:
        events = await _events(db, instrument)
        first = [e for e in events if e.at == events[0].at] if events else []
        check(
            f"instrument {instrument.id}: its first events are its cold start's",
            bool(first) and all(e.cause is BookEventCause.COLD for e in first),
        )

    # An instrument the offer index calls for from now on is created and cold
    # started at the pass that first sees it: acme's llama in the flex tier.
    acme = await _provider(db, "acme")
    listing = await _listing(db, LLAMA, acme)
    flex = await publish_offer(
        acme,
        OfferSpec(
            listing_id=listing.id,
            mode="realtime",
            tier="flex",
            cards=(
                CardSpec(
                    "flex",
                    "USD",
                    (
                        MetricPrice(
                            "tokens_in", Decimal("0.30"), PER_MILLION, "tokens"
                        ),
                        MetricPrice(
                            "tokens_out", Decimal("0.40"), PER_MILLION, "tokens"
                        ),
                    ),
                ),
            ),
        ),
        by=None,
        db=db,
    )
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    book = await _instrument(db, LLAMA, "realtime", "flex")
    events = await _events(db, book)
    check(
        "a new instrument: created, one cold ask event at the pass's instant",
        [(e.kind, e.cause, e.at, e.offer_id) for e in events]
        == [(BookEventKind.ASK, BookEventCause.COLD, at, flex.id)],
    )
    rate = await _instrument(db, MISTRAL, "realtime", "standard")
    globex = await _provider(db, "globex")
    offer = await _offer(db, MISTRAL, globex, "realtime", "standard")
    rows = await _rows(db, rate)
    ask = rows.asks[offer.id].price("tokens_in")
    check(
        "globex's mistral input ask is 3 per million, exactly",
        ask is not None
        and Fraction(ask.amount) / Fraction(canonical_per(ask.per, ask.unit))
        == Fraction(3, 1_000_000),
    )
    check(
        "…on the grid: 3 000 000 ticks of 1e-12",
        ask is not None and ask.ticks == 3_000_000,
    )
    reserved = await _instrument(
        db, MISTRAL, "reserved", "standard", InstrumentClass.CAPACITY, 1
    )
    seat = await _rows(db, reserved)
    seat_offer = await _offer(db, MISTRAL, globex, "reserved", "standard")
    seat_ask = seat.asks[seat_offer.id].price("seat_hours")
    check(
        "the reserved offer's seat-hour ask is 0.50 = 5000 ticks of 0.0001",
        seat_ask is not None
        and seat_ask.amount == Decimal("0.5")
        and seat_ask.ticks == 5000,
    )
    check(
        "the deployment's 4 seats are listed once, all free",
        [(s.seats, s.free) for s in seat.sizes.values()] == [(4, 4)],
    )
    catalog = await load_catalog(instruments, db)
    for instrument in instruments:
        snapshot = await _snapshot(db, instrument)
        recomputed = await compute_book(instrument, catalog, snapshot.market_at, db)
        check(
            f"instrument {instrument.id}: computed afresh, the book is its snapshot",
            recomputed.rows == BookRows.from_json(snapshot.rows),
        )


async def disclosure(db: Database) -> None:
    print("\n== disclosure ==")
    k = KAnonymity.from_settings()
    globex = await _provider(db, "globex")
    private = await _offer(db, MISTRAL, globex, "realtime", "priority")
    book = await _instrument(db, MISTRAL, "realtime", "priority")
    held = await held_book(book.id, db)
    check("the reader holds the book the job wrote", held is not None)
    if held is None:
        return
    check("the private offer is in the raw rows", private.id in held.rows.asks)
    check(
        "…marked as not shown to an anonymous viewer",
        not held.rows.asks[private.id].anonymous,
    )

    def offers(doc: JSONObject) -> set[int]:
        levels = obj(doc, "levels")
        return {
            field(offer, "offer_id", int)
            for metric in levels
            for level in objs(levels, metric)
            for offer in objs(level, "offers")
        }

    public = render_public(held.info, held.seq, held.rows, k)
    check("the public never sees it", private.id not in offers(public))
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")
    initech_doc = await org_depth(held, initech, None, db, k)
    umbrella_doc = await org_depth(held, umbrella, None, db, k)
    globex_doc = await org_depth(held, globex.org_id, globex.id, db, k)
    check("initech never sees it", private.id not in offers(initech_doc))
    check(
        "umbrella (the allow rule's customer) sees it",
        private.id in offers(umbrella_doc),
    )
    check("globex (its provider) sees it", private.id in offers(globex_doc))

    reserved = await _instrument(
        db, MISTRAL, "reserved", "standard", InstrumentClass.CAPACITY, 1
    )
    held = await held_book(reserved.id, db)
    if held is None:
        check("the capacity book is held", False)
        return

    def seats(doc: JSONObject) -> JSONObject:
        return objs(obj(doc, "levels"), "seat_hours")[0]

    level = seats(render_public(held.info, held.seq, held.rows, k))
    check(
        "the public is not shown one provider's seats (fewer than k)",
        field(level, "size.published", bool) is False and "own_size" not in level,
    )
    level = seats(await org_depth(held, initech, None, db, k))
    check(
        "…nor initech",
        field(level, "size.published", bool) is False and "own_size" not in level,
    )
    level = seats(await org_depth(held, globex.org_id, globex.id, db, k))
    check("globex sees its own seats exactly", field(level, "own_size", int) == 4)
    level = seats(operator_depth(held, k))
    check("the operator sees them exactly", field(level, "size", int) == 4)


async def reservations(db: Database, clock: Clock) -> None:
    print("\n== a reservation, its cancellation, its term's end ==")
    globex = await _provider(db, "globex")
    initech = await _org(db, "initech")
    offer = await _offer(db, MISTRAL, globex, "reserved", "standard")
    books = [
        await _instrument(
            db, MISTRAL, "reserved", "standard", InstrumentClass.CAPACITY, t
        )
        for t in (1, 24, 168)
    ]
    order = ReservationOrder(MISTRAL, "standard", offer.id, 2, 1)
    view = await reserve(order, org_id=initech, user_id=None, db=db)
    at = clock.past(await _clock(db))
    before = {b.id: (await _snapshot(db, b)).seq for b in books}
    await run_book(db, at=at)
    for book in books:
        sizes = (await _rows(db, book)).sizes
        check(
            f"{book.term_hours} h book: 2 of 4 free after the reservation",
            [s.free for s in sizes.values()] == [2],
        )
        events = await _events_after(db, book, before[book.id])
        check(
            f"{book.term_hours} h book: one size event, input, at the pass",
            [(e.kind, e.cause, e.at) for e in events]
            == [(BookEventKind.SIZE, BookEventCause.INPUT, at)],
        )
    await cancel_reservation(
        view.reservation.uid, org_id=initech, by=None, reason="test", db=db
    )
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    for book in books:
        sizes = (await _rows(db, book)).sizes
        check(
            f"{book.term_hours} h book: 4 free once it is cancelled",
            [s.free for s in sizes.values()] == [4],
        )

    held = await reserve(
        ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
        org_id=initech,
        user_id=None,
        db=db,
    )
    ends = held.reservation.valid_until
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    hour = books[0]
    snapshot = await _snapshot(db, hour)
    check(
        "1 h book: 3 free, and its next change is no later than the term's end",
        [s.free for s in (await _rows(db, hour)).sizes.values()] == [3]
        and snapshot.next_change_at is not None
        and ends is not None
        and snapshot.next_change_at <= ends,
    )
    if ends is None:
        return
    await run_book(db, at=clock.to(ends - MICRO))
    check(
        "1 µs before the term ends: still 3 free",
        [s.free for s in (await _rows(db, hour)).sizes.values()] == [3],
    )
    seq = (await _snapshot(db, hour)).seq
    await run_book(db, at=clock.to(ends))
    events = await _events_after(db, hour, seq)
    check(
        "at the term's end: 4 free, a clock event at exactly that instant",
        [(e.kind, e.cause, e.at, e.row.get("free")) for e in events]
        == [(BookEventKind.SIZE, BookEventCause.CLOCK, ends, 4)],
    )


async def listing_paused(db: Database, clock: Clock) -> None:
    print("\n== a listing paused, then resumed ==")
    globex = await _provider(db, "globex")
    listing = await _listing(db, MISTRAL, globex)
    offers = {
        o.id
        for o in await Offer.objects.using(db)
        .filter(listing_id=listing.id, valid_until__isnull=True)
        .all()
    }
    catalog = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    books = await Instrument.objects.using(db).filter(model_id=catalog.id).all()
    await set_listing_state(globex, listing.id, ListingState.PAUSED, db=db)
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    shown = set()
    for book in books:
        rows = await _rows(db, book)
        shown |= set(rows.asks) & offers
        if book.kind is InstrumentClass.CAPACITY:
            check(
                f"{book.term_hours} h book: the paused deployment's size is gone",
                not rows.sizes,
            )
    check("no ask of the paused listing is in any book of the model", not shown)
    gone = [
        e
        for book in books
        for e in await _events(db, book)
        if e.kind is BookEventKind.ASK_GONE and e.offer_id in offers
    ]
    check(
        "each left with an input event at the pass",
        gone and all(e.cause is BookEventCause.INPUT and e.at == at for e in gone),
    )
    await set_listing_state(globex, listing.id, ListingState.ACTIVE, db=db)
    await run_book(db, at=clock.past(await _clock(db)))
    back = set()
    for book in books:
        back |= set((await _rows(db, book)).asks) & offers
    check("resumed, every one of its offers is back", back == offers)


async def offers_closed(db: Database, clock: Clock) -> None:
    print("\n== an offer closed early ==")
    globex = await _provider(db, "globex")
    batch = await _offer(db, MISTRAL, globex, "batch", "standard")
    book = await _instrument(db, MISTRAL, "batch", "standard")
    seq = (await _snapshot(db, book)).seq
    await close_offer(globex, batch.id, at=None, by=None, reason="test", db=db)
    at = clock.past(await _clock(db))
    await run_book(db, at=at)
    events = await _events_after(db, book, seq)
    check(
        "closed now: gone at the next pass (input)",
        [(e.kind, e.cause, e.offer_id) for e in events]
        == [(BookEventKind.ASK_GONE, BookEventCause.INPUT, batch.id)]
        and batch.id not in (await _rows(db, book)).asks,
    )

    acme = await _provider(db, "acme")
    reasoner = await _offer(db, REASONER, acme, "realtime", "standard")
    book = await _instrument(db, REASONER, "realtime", "standard")
    ends = clock.at + timedelta(minutes=20)
    await close_offer(acme, reasoner.id, at=ends, by=None, reason="test", db=db)
    await run_book(db, at=clock.past(await _clock(db)))
    snapshot = await _snapshot(db, book)
    check(
        "closed for later: still in the book, its next change no later than its end",
        reasoner.id in (await _rows(db, book)).asks
        and snapshot.next_change_at is not None
        and snapshot.next_change_at <= ends,
    )
    await run_book(db, at=clock.to(ends - MICRO))
    check(
        "1 µs before its end: still in the book",
        reasoner.id in (await _rows(db, book)).asks,
    )
    seq = (await _snapshot(db, book)).seq
    await run_book(db, at=clock.to(ends))
    events = await _events_after(db, book, seq)
    check(
        "at its end: gone, a clock event at exactly that instant",
        [(e.kind, e.cause, e.at, e.offer_id) for e in events]
        == [(BookEventKind.ASK_GONE, BookEventCause.CLOCK, ends, reasoner.id)],
    )


def _spot_policy() -> SpotPolicySpec:
    return SpotPolicySpec(
        metrics=(DURATION,),
        floor={DURATION: Decimal("0.0005")},
        ceiling={DURATION: Decimal("0.0020")},
        max_step_bps=2000,
        min_interval=MINUTE,
        default_ttl=timedelta(hours=6),
        lock_ttl=timedelta(seconds=60),
        increase_notice=NOTICE,
        on_stale=OnStale.BASE,
        mode=SpotMode.PUSH,
    )


async def _post(
    db: Database, offer_id: int, at: datetime, price: str, key: str
) -> None:
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer_id)
        await post_tick_held(
            offer_id,
            {DURATION: Decimal(price)},
            provider_prices=None,
            ttl=None,
            source=SpotMode.PUSH,
            key=key,
            by=None,
            now=at,
            db=db,
        )


async def pending_increase(db: Database, clock: Clock) -> None:
    print("\n== a pending spot increase takes effect with no write ==")
    globex = await _provider(db, "globex")
    offer = await _offer(db, HEAVY, globex, "realtime", "standard")
    book = await _instrument(db, HEAVY, "realtime", "standard")
    await set_spot_policy(globex, offer.id, _spot_policy(), by=None, db=db)
    first = clock.past(await _clock(db))
    await _post(db, offer.id, first, "0.0011", "book-first")
    raised = clock.to(first + MINUTE)
    await _post(db, offer.id, raised, "0.0012", "book-raise")
    effective = raised + NOTICE
    await run_book(db, at=clock.past(raised))
    rows = await _rows(db, book)
    snapshot = await _snapshot(db, book)
    check(
        "the book shows the ask in force (0.0011), its next change no later "
        "than the increase",
        _ask(rows, offer.id, DURATION) == Decimal("0.0011")
        and rows.asks[offer.id].spot
        and snapshot.next_change_at is not None
        and snapshot.next_change_at <= effective,
    )
    await run_book(db, at=clock.to(effective - MICRO))
    check(
        "1 µs before the increase: still 0.0011",
        _ask(await _rows(db, book), offer.id, DURATION) == Decimal("0.0011"),
    )
    seq = (await _snapshot(db, book)).seq
    await run_book(db, at=clock.to(effective))
    events = await _events_after(db, book, seq)
    check(
        "at the announced instant: 0.0012, a clock event exactly then",
        [(e.kind, e.cause, e.at) for e in events]
        == [(BookEventKind.ASK, BookEventCause.CLOCK, effective)]
        and _ask(await _rows(db, book), offer.id, DURATION) == Decimal("0.0012"),
    )


def _weekdays_after(day: date) -> tuple[date, date]:
    """The first Monday–Thursday strictly after ``day``, and the day after
    it (both weekdays)."""
    found = day + timedelta(days=1)
    while found.weekday() > 3:
        found += timedelta(days=1)
    return found, found + timedelta(days=1)


async def dated_exception(db: Database, clock: Clock) -> None:
    print("\n== a dated window exception ==")
    acme = await _provider(db, "acme")
    offer = await _offer(db, LLAMA, acme, "realtime", "standard")
    book = await _instrument(db, LLAMA, "realtime", "standard")
    peak = await PricingWindow.objects.using(db).filter(name="ny-peak").first()
    off_peak = await PricingWindow.objects.using(db).filter(name="ny-off-peak").first()
    local_today = clock.at.astimezone(NEW_YORK).date()
    holiday, next_day = _weekdays_after(local_today + timedelta(days=1))
    await set_window_days(
        acme,
        holiday,
        [
            DaySpec(peak.id, DayKind.CLOSED),
            DaySpec(off_peak.id, DayKind.REPLACE, (DaySpan(time(0), time(0)),)),
        ],
        by=None,
        db=db,
    )
    await run_book(db, at=clock.past(await _clock(db)))

    def nine(day: date) -> datetime:
        return datetime.combine(day, time(9), NEW_YORK).astimezone(UTC)

    await run_book(db, at=clock.to(nine(holiday)))
    check(
        "at 09:00 New York on the holiday the ask stays off-peak (0.45)",
        _ask(await _rows(db, book), offer.id, "tokens_in") == Decimal("0.45"),
    )
    await run_book(db, at=clock.to(nine(next_day) - MICRO))
    check(
        "1 µs before 09:00 the next weekday: off-peak",
        _ask(await _rows(db, book), offer.id, "tokens_in") == Decimal("0.45"),
    )
    seq = (await _snapshot(db, book)).seq
    await run_book(db, at=clock.to(nine(next_day)))
    events = await _events_after(db, book, seq)
    check(
        "at 09:00 the next weekday: peak (0.90), a clock event exactly then",
        [(e.kind, e.cause, e.at, e.offer_id) for e in events]
        == [(BookEventKind.ASK, BookEventCause.CLOCK, nine(next_day), offer.id)]
        and _ask(await _rows(db, book), offer.id, "tokens_in") == Decimal("0.9"),
    )


async def doctor(db: Database, clock: Clock) -> None:
    print("\n== the doctor ==")
    await run_book(db, at=clock.past(await _clock(db)))
    lag = await read_fold_lag(db)
    age = await read_snapshot_age(db)
    check(
        "after a pass: every raise folded, no clock transition overdue",
        lag.status is CheckStatus.PASS
        and "folded" in lag.message
        and age.status is CheckStatus.PASS,
        f"{lag.message} / {age.message}",
    )
    acme = await _provider(db, "acme")
    await set_listing_state(
        acme, (await _listing(db, LLAMA, acme)).id, ListingState.PAUSED, db=db
    )
    lag = await read_fold_lag(db)
    check(
        "a raise no pass has folded is named by the fold-lag check",
        "unfolded" in lag.message,
        lag.message,
    )
    await run_book(db, at=clock.past(await _clock(db)))
    check(
        "folded by the next pass",
        "folded" in (await read_fold_lag(db)).message,
    )


async def replay_all(db: Database) -> None:
    print("\n== replay ==")
    for instrument in await Instrument.objects.using(db).order_by("id").all():
        events = await _events(db, instrument)
        check(
            f"instrument {instrument.id}: events numbered 1…{len(events)}",
            [e.seq for e in events] == list(range(1, len(events) + 1)),
        )
        latest = await verify_replay(instrument.id, db)
        check(
            f"instrument {instrument.id}: from its latest checkpoint, the log "
            "rebuilds the snapshot",
            latest.gapless and latest.equal,
            str(latest),
        )
        whole = await verify_replay(instrument.id, db, whole=True)
        check(
            f"instrument {instrument.id}: from its first checkpoint too",
            whole.gapless and whole.equal and whole.folded == len(events),
            str(whole),
        )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        with override_setting(POLICY_MIN_INTERVAL, 0):
            clock = Clock(datetime(2000, 1, 1, tzinfo=UTC))
            loop.run_until_complete(cold_start(db, clock))
            loop.run_until_complete(disclosure(db))
            loop.run_until_complete(reservations(db, clock))
            loop.run_until_complete(listing_paused(db, clock))
            loop.run_until_complete(offers_closed(db, clock))
            loop.run_until_complete(pending_increase(db, clock))
            loop.run_until_complete(dated_exception(db, clock))
            loop.run_until_complete(doctor(db, clock))
            loop.run_until_complete(replay_all(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
