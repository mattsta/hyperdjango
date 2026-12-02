"""FIRM bids in the order book against a real database (OB4).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server). The book job runs at instants the test states, always
forward (``run_book(db, at=…)``); the bid verbs at the database's clock at the
instrument's lock.

A FIRM bid buys reserved seats: it stands behind a credit hold of the most
its fill can bill (``seats × term × seat_hour_limit``), taken with the bid and
ended exactly once.

  - **entry** — a FIRM bid of an organization with no credit line is 409
    ``credit_not_managed`` and nothing rests; one past the limit is 409
    ``credit_exceeded``; within it the bid rests and its hold is open for
    exactly ``seats × term × limit``;
  - **cancel** — the organization's cancel releases the hold (reason
    ``cancelled``), in the cancel's transaction;
  - **amend** — a FIRM bid replaced by another under a limit that holds
    only one of them: the old hold is released before the new one is taken;
  - **the platform** — a bid cancelled by the platform (its key revoked)
    gives its credit back;
  - **fills** — the book job fills a crossing FIRM bid: its seats reserved
    at the card's exact seat-hour price, the bid ``filled`` with the seats
    and reservations named, its hold consumed, the seats it took recorded
    as a size event in the fill's own step; ``min_fill`` all or nothing
    (a bid that cannot get it rests, and nothing is bought); a smaller
    ``min_fill`` takes what the book holds; price then time priority — a
    higher limit placed later fills first, and at one limit the older;
  - **a line the fill cannot buy** — an offer whose seats cannot be sold
    under the terms in force (patched: spread pricing, no provider seat
    price) is not a cross: the FIRM bid rests uncrossed and buys nothing;
  - **credit at the fill** — a limit lowered under a resting bid's hold:
    the fill is refused by the credit authority, every reservation of it
    rolled back, the bid cancelled (``credit_exceeded``) and its hold
    released;
  - **one organization's two bids** — the first fill passing a lowered
    limit is cancelled (``credit_exceeded``) and its credit given back at
    once, so the organization's second bid fills;
  - **no credit line at the fill** — the line ended under a resting FIRM
    bid: its fill is refused and the bid cancelled (``credit_not_managed``),
    nothing bought, its hold released;
  - **a refused fill's seats** — the first bid's fill refused (patched: its
    price moved), the seats it was planned onto go to the next bid in the
    same step; the refusal counted on the bid by name, the doctor naming
    the bid at its threshold;
  - **the last seats** — a manual reservation holding the deployment's
    lock takes the seats the book offered while the job's step waits on
    that lock; the fill then finds them gone, buys nothing and the bid
    rests; the deployment is never oversold;
  - **two books, one deployment** — the 1-hour and the 24-hour books sell
    the same deployment's seats under one priority: a 24-hour bid at a higher
    limit, opened first, fills every seat though the 1-hour book (the lower
    id) is stepped first in a pass; the 1-hour bid rests;
  - **replay** — the book, rebuilt from its log with its fills, equals its
    snapshot, its bids' states and fills agree with their events (a
    tampered filled count caught), and no event is read under the
    instrument's lock;
  - **expiry** (last: the book is stepped at a stated instant past the
    bid's end) — a bid past its ``valid_until`` leaves the book with no
    event, and the book job's first step after it releases its hold (reason
    ``expired``);
  - **the doctor** — every open hold is in the credit journal and under a
    line; ``book_firm_holds`` passes while every FIRM bid's hold is open
    exactly while it rests, and names a resting bid whose hold was ended
    outside the book; that bid's cancel still succeeds (the hold's end is
    the state asked for), and a crossing bid whose hold is gone is
    cancelled at its fill (``hold_missing``) with nothing bought;
    ``book_bid_churn`` names an organization that cancels its own bids out
    of proportion to its trades.

Run:  uv run hyper-test marketplace_book_firm

Measured peak RSS: about 450 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_race import Writer, start_behind  # noqa: E402
from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.auth.user import User  # noqa: E402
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
from hyperdjango.where import BindValue  # noqa: E402

# The service's app installs what the book writes through (its outbox).
from services.marketplace.app import BUYER_ROLE  # noqa: E402
from services.marketplace.book import (  # noqa: E402
    PLATFORM_ACTOR,
    firm_hold_ref,
    load_catalog,
    run_book,
    step_instrument,
    verify_replay,
)
from services.marketplace.book_bids import (  # noqa: E402
    MIN_SECONDS as BID_MIN_SECONDS,
)
from services.marketplace.book_bids import (  # noqa: E402
    BidConflict,
    BidPrincipal,
    BidSpec,
    cancel_bid,
    cancel_by_platform,
    open_bid,
)
from services.marketplace.book_checks import (  # noqa: E402
    CHURN_MIN_CANCELS,
    CHURN_RATIO,
    FILL_REFUSED_WARN,
    read_bid_churn,
    read_fill_refused,
    read_firm_holds,
)
from services.marketplace.book_inputs import BOOK_INPUTS_CHANNEL  # noqa: E402
from services.marketplace.book_rows import AskRow, BookRows  # noqa: E402
from services.marketplace.book_terms import member_authority  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    CAPACITY_LOCK,
    PriceMoved,
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.credit import (  # noqa: E402
    CreditExceeded,
    CreditNotManaged,
    exposure,
    hold_findings,
    release,
    set_credit_limit,
)
from services.marketplace.models import (  # noqa: E402
    BidKind,
    BidStanding,
    BidState,
    BookEvent,
    BookEventCause,
    BookEventKind,
    BookSnapshot,
    CatalogModel,
    CreditHold,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Reservation,
    RestingBid,
    ServiceTier,
)
from services.marketplace.seed import RESERVED_SEATS  # noqa: E402
from services.marketplace.traffic import UnratableSale  # noqa: E402

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
USD = "USD"
MICRO = timedelta(microseconds=1)
# timing-window: the longest the race waits for the job's step to show behind
# the manual reservation's lock; a bound on a harness defect only.
LOCK_WAIT_SECONDS = 30.0
LIMIT = Decimal("0.6")
"""The seat-hour limit every FIRM bid here states (the reserved card is 0.50)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


@dataclass(slots=True)
class Clock:
    """The instants the test states, always forward."""

    at: datetime

    def past(self, at: datetime) -> datetime:
        self.at = max(at, self.at + MICRO)
        return self.at


async def _pass(db: Database, clock: Clock, at: datetime | None = None) -> None:
    await run_book(db, at=clock.past(await _now(db) if at is None else at))


async def _org(db: Database, slug: str) -> Organization:
    return await Organization.objects.using(db).filter(slug=slug).first()


async def _principal(db: Database, org: Organization, username: str) -> BidPrincipal:
    user = await User.objects.using(db).filter(username=username).first()
    authority = await member_authority(org.id, user.id, db)
    return BidPrincipal(org.id, user.id, None, authority.roles)


async def _capacities(db: Database) -> list[Instrument]:
    """Every mistral reserved/standard capacity book, one per term."""
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="reserved").first()
    tier = await ServiceTier.objects.using(db).filter(code="standard").first()
    return (
        await Instrument.objects.using(db)
        .filter(
            model_id=model.id,
            mode_id=mode.id,
            tier_id=tier.id,
            currency=USD,
            kind=InstrumentClass.CAPACITY,
        )
        .order_by("id")
        .all()
    )


async def _step(db: Database, instrument: Instrument) -> None:
    catalog = await load_catalog([instrument], db)
    await step_instrument(instrument, catalog, BookEventCause.INPUT, None, db)


async def _capacity(db: Database) -> Instrument:
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="reserved").first()
    tier = await ServiceTier.objects.using(db).filter(code="standard").first()
    found = (
        await Instrument.objects.using(db)
        .filter(
            model_id=model.id,
            mode_id=mode.id,
            tier_id=tier.id,
            currency=USD,
            kind=InstrumentClass.CAPACITY,
        )
        .order_by("id")
        .first()
    )
    if found is None:
        raise AssertionError("the book job made no mistral reserved capacity book")
    return found


def _firm(
    instrument: Instrument,
    until: datetime,
    seats: int,
    *,
    replaces: str | None = None,
    limit: Decimal = LIMIT,
    min_fill: int | None = None,
) -> BidSpec:
    return BidSpec(
        instrument_id=instrument.id,
        valid_until=until,
        kind=BidKind.FIRM,
        seats=seats,
        min_fill=min_fill,
        seat_hour_limit=limit,
        replaces=replaces,
    )


async def _state(db: Database, bid: RestingBid) -> BidStanding:
    return await BidStanding.objects.using(db).filter(bid_id=bid.id).first()


async def _free(db: Database, book: Instrument) -> dict[int, int]:
    snapshot = (
        await BookSnapshot.objects.using(db).filter(instrument_id=book.id).first()
    )
    return {d: size.free for d, size in BookRows.from_json(snapshot.rows).sizes.items()}


async def _asks(db: Database, book: Instrument) -> list[AskRow]:
    snapshot = (
        await BookSnapshot.objects.using(db).filter(instrument_id=book.id).first()
    )
    return sorted(
        BookRows.from_json(snapshot.rows).asks.values(), key=lambda a: a.offer_id
    )


async def _in_force(db: Database, org_id: int) -> list[Reservation]:
    return (
        await Reservation.objects.using(db)
        .filter(org_id=org_id)
        .current(await _now(db))
        .order_by("id")
        .all()
    )


async def _cancel_all(db: Database, org_id: int) -> None:
    for held in await _in_force(db, org_id):
        await cancel_reservation(held.uid, org_id=org_id, by=None, reason="t", db=db)


async def _held_seats(db: Database, deployment_id: int) -> int:
    now = await _now(db)
    return sum(
        r.seats
        for r in await Reservation.objects.using(db)
        .filter(deployment_id=deployment_id)
        .current(now)
        .all()
    )


def _held(instrument: Instrument, seats: int) -> Decimal:
    return LIMIT * seats * instrument.term_hours


async def _hold(db: Database, bid: RestingBid) -> CreditHold | None:
    return (
        await CreditHold.objects.using(db)
        .filter(ref=firm_hold_ref(bid.uid))
        .order_by("-id")
        .first()
    )


async def _open_holds(db: Database, org_id: int) -> list[CreditHold]:
    return (
        await CreditHold.objects.using(db)
        .filter(org_id=org_id)
        .current(await _now(db))
        .order_by("id")
        .all()
    )


async def _raises[E: Exception](kind: type[E], call: Awaitable[object]) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def _limit(db: Database, org: Organization, room: Decimal) -> None:
    """A limit leaving ``room`` above what the organization is exposed to
    now (the seed's usage is on its receivable), with no hold open."""
    await set_credit_limit(org.id, USD, Decimal(0), by=None, reason="test", db=db)
    now = await exposure(org.id, USD, await _now(db), db)
    await set_credit_limit(org.id, USD, now.total + room, by=None, reason="test", db=db)


async def run_checks(db: Database) -> None:
    clock = Clock(datetime(2000, 1, 1, tzinfo=UTC))
    await _pass(db, clock)
    book = await _capacity(db)
    initech = await _org(db, "initech")
    cara = await _principal(db, initech, "cara")
    check("cara buys for initech (the buyer role)", BUYER_ROLE in cara.roles)
    later = (await _now(db)) + timedelta(hours=6)

    print("\n== entry ==")
    before = await RestingBid.objects.using(db).filter(org_id=initech.id).count()
    unmanaged = await _raises(
        CreditNotManaged, open_bid(_firm(book, later, 2), cara, db)
    )
    check(
        "a FIRM bid with no credit line in force is 409 credit_not_managed, and "
        "nothing rests",
        unmanaged is not None
        and await RestingBid.objects.using(db).filter(org_id=initech.id).count()
        == before,
        repr(unmanaged),
    )
    await _limit(db, initech, _held(book, 2) - Decimal("0.01"))
    exceeded = await _raises(CreditExceeded, open_bid(_firm(book, later, 2), cara, db))
    check(
        "a FIRM bid whose hold does not fit the limit is 409 credit_exceeded, "
        "and nothing rests",
        exceeded is not None
        and await RestingBid.objects.using(db).filter(org_id=initech.id).count()
        == before,
        repr(exceeded),
    )
    await _limit(db, initech, _held(book, 2))
    bid, _opened = await open_bid(_firm(book, later, 2), cara, db)
    hold = await _hold(db, bid)
    check(
        "within the limit the bid rests, behind an open hold of seats × term × limit",
        hold is not None
        and hold.valid_until is None
        and hold.org_id == initech.id
        and hold.amount == _held(book, 2),
        repr(hold),
    )

    print("\n== cancel ==")
    await cancel_bid(initech.id, bid.uid, db, actor=f"user:{cara.user_id}")
    ended = await _hold(db, bid)
    check(
        "the organization's cancel releases the hold (reason cancelled)",
        ended is not None
        and ended.valid_until is not None
        and ended.reason == "cancelled"
        and await _open_holds(db, initech.id) == [],
        repr(ended),
    )

    print("\n== amend ==")
    first, _ = await open_bid(_firm(book, later, 2), cara, db)
    second, _ = await open_bid(_firm(book, later, 2, replaces=first.uid), cara, db)
    old, new = await _hold(db, first), await _hold(db, second)
    check(
        "a FIRM bid replaced under a limit that holds only one: the old hold is "
        "released (replaced) before the new one is taken",
        old is not None
        and old.valid_until is not None
        and old.reason == "replaced"
        and new is not None
        and new.valid_until is None
        and [h.ref for h in await _open_holds(db, initech.id)]
        == [firm_hold_ref(second.uid)],
        f"{old!r} {new!r}",
    )

    print("\n== the platform ==")
    await cancel_by_platform([second], {second.id: "key_revoked"}, db)
    gone = await _hold(db, second)
    state = await BidStanding.objects.using(db).filter(bid_id=second.id).first()
    check(
        "a bid the platform cancels gives its credit back (the platform's reason)",
        gone is not None
        and gone.valid_until is not None
        and gone.reason == "key_revoked"
        and state.actor == PLATFORM_ACTOR
        and await _open_holds(db, initech.id) == [],
        f"{gone!r} {state.actor}",
    )

    print("\n== fills ==")
    await _limit(db, initech, Decimal(100))
    await _pass(db, clock)
    free = await _free(db, book)
    ((deployment, seats_free),) = free.items()
    check(
        f"the book holds one deployment with its {RESERVED_SEATS} seats free",
        seats_free == RESERVED_SEATS,
        repr(free),
    )
    a, _ = await open_bid(_firm(book, later, 2), cara, db)
    sent: list[tuple[str, tuple[BindValue, ...]]] = []

    def observe[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        sent.append((sql, tuple(params)))
        return execute(sql, params)

    with db.execute_wrapper(observe):
        await _pass(db, clock)
    raised_at = [
        n
        for n, (sql, params) in enumerate(sent)
        if "pg_notify" in sql and params and params[0] == BOOK_INPUTS_CHANNEL
    ]
    snapshot_at = [
        n
        for n, (sql, _p) in enumerate(sent)
        if 'INSERT INTO "mkt_book_snapshots"' in sql
    ]
    check(
        "the fill's step raises the book's inputs exactly once, after its "
        "snapshot is written (the market-wide counter row is held from the "
        "raise to COMMIT — never through the rest of the step)",
        len(raised_at) == 1 and bool(snapshot_at) and raised_at[0] > snapshot_at[-1],
        f"raises at {raised_at}, snapshot writes at {snapshot_at}",
    )
    a_state, a_hold = await _state(db, a), await _hold(db, a)
    bought = await _in_force(db, initech.id)
    filled_events = [
        e
        for e in await BookEvent.objects.using(db).filter(bid_id=a.id).all()
        if e.kind is BookEventKind.BID_FILLED
    ]
    check(
        "a crossing FIRM bid is filled by the job's step: two seats reserved at "
        "the card's exact seat-hour price, the bid filled with them, its hold "
        "consumed, one bid_filled event naming the reservation",
        a_state.state is BidState.FILLED
        and a_state.filled == 2
        and [(r.deployment_id, r.seats) for r in bought] == [(deployment, 2)]
        and a_hold.valid_until is not None
        and len(filled_events) == 1
        and bought[0].uid in str(filled_events[0].row),
        f"{a_state.state} {a_state.filled} {bought} {a_hold!r}",
    )
    (filled_event,) = filled_events
    sized = [
        e
        for e in await BookEvent.objects.using(db)
        .filter(
            instrument_id=book.id, kind=BookEventKind.SIZE, deployment_id=deployment
        )
        .all()
        if e.at == filled_event.at
    ]
    check(
        "the fill's own step records the seats it took: a size event after "
        "bid_filled, in the same step, and the snapshot's free seats are the "
        "database's (never shown free until the next pass)",
        len(sized) == 1
        and sized[0].seq > filled_event.seq
        and (await _free(db, book))[deployment] == seats_free - 2,
        f"{[(e.seq, e.row) for e in sized]} {await _free(db, book)}",
    )
    b, _ = await open_bid(_firm(book, later, 3), cara, db)
    await _pass(db, clock)
    b_state = await _state(db, b)
    check(
        "all or nothing: three seats with two free (min_fill = seats) buys "
        "nothing, and the bid rests behind its open hold",
        b_state.state is BidState.OPEN
        and b_state.filled == 0
        and len(await _in_force(db, initech.id)) == 1
        and (await _hold(db, b)).valid_until is None,
        f"{b_state.state} {b_state.filled}",
    )
    await cancel_bid(initech.id, b.uid, db, actor=f"user:{cara.user_id}")
    c, _ = await open_bid(_firm(book, later, 3, min_fill=1), cara, db)
    await _pass(db, clock)
    c_state = await _state(db, c)
    check(
        "min_fill 1: the bid takes the two seats the book holds, and is filled",
        c_state.state is BidState.FILLED
        and c_state.filled == 2
        and await _held_seats(db, deployment) == RESERVED_SEATS,
        f"{c_state.state} {c_state.filled}",
    )
    refused = await _raises(BidConflict, cancel_bid(initech.id, c.uid, db, actor="t"))
    check(
        "a filled bid no longer rests: cancelling it is 409 naming it filled",
        refused is not None and "filled" in str(refused),
        repr(refused),
    )

    print("\n== priority ==")
    await _cancel_all(db, initech.id)
    await _pass(db, clock)
    x, _ = await open_bid(_firm(book, later, RESERVED_SEATS), cara, db)
    y, _ = await open_bid(
        _firm(book, later, RESERVED_SEATS, limit=Decimal("0.7")), cara, db
    )
    await _pass(db, clock)
    x_state, y_state = await _state(db, x), await _state(db, y)
    check(
        "price first: a higher limit placed later takes every seat; the older, "
        "lower bid rests",
        y_state.state is BidState.FILLED
        and y_state.filled == RESERVED_SEATS
        and x_state.state is BidState.OPEN
        and x_state.filled == 0,
        f"x {x_state.state} y {y_state.state}",
    )
    await _cancel_all(db, initech.id)
    z, _ = await open_bid(_firm(book, later, RESERVED_SEATS), cara, db)
    await _pass(db, clock)
    x_state, z_state = await _state(db, x), await _state(db, z)
    check(
        "then time: at one limit the older bid fills, the newer rests",
        x_state.state is BidState.FILLED
        and z_state.state is BidState.OPEN
        and z_state.filled == 0,
        f"x {x_state.state} z {z_state.state}",
    )
    await cancel_bid(initech.id, z.uid, db, actor="t")
    await _cancel_all(db, initech.id)

    print("\n== a line the fill cannot buy ==")

    async def unratable(line, org_id, at, what, db_):
        # The offer's contract cannot rate its seats (spread pricing, no
        # provider seat price): the reservation would be refused.
        raise UnratableSale(f"{what}: no provider seat price under spread pricing")

    unbuyable, _ = await open_bid(_firm(book, later, 1), cara, db)
    with patch("services.marketplace.book_judge.seat_sale_terms", unratable):
        await _pass(db, clock)
    u_state = await _state(db, unbuyable)
    check(
        "a capacity line whose seats cannot be sold under the terms in force "
        "is not a cross: the FIRM bid rests uncrossed, names no offer, buys "
        "nothing and keeps its hold",
        u_state.state is BidState.OPEN
        and not u_state.crossing
        and u_state.cross_offers == []
        and u_state.filled == 0
        and (await _hold(db, unbuyable)).valid_until is None
        and await _in_force(db, initech.id) == [],
        f"{u_state.state} {u_state.crossing} {u_state.cross_offers}",
    )
    await cancel_bid(initech.id, unbuyable.uid, db, actor="t")

    print("\n== credit at the fill ==")
    w, _ = await open_bid(_firm(book, later, 1), cara, db)
    await set_credit_limit(initech.id, USD, Decimal(0), by=None, reason="t", db=db)
    await _pass(db, clock)
    w_state, w_hold = await _state(db, w), await _hold(db, w)
    check(
        "a limit lowered under a resting bid's hold: the fill is refused, "
        "nothing reserved, the bid cancelled by the platform "
        "(credit_exceeded) and its hold released",
        w_state.state is BidState.CANCELLED
        and w_state.reason == "credit_exceeded"
        and w_state.actor == PLATFORM_ACTOR
        and await _in_force(db, initech.id) == []
        and w_hold.valid_until is not None
        and w_hold.reason == "credit_exceeded",
        f"{w_state.state} {w_state.reason} {w_hold!r}",
    )
    await _limit(db, initech, Decimal(100))

    print("\n== one organization's two bids at the fill ==")
    # Holds 2.1 (3 seats at 0.7) and 0.6 (1 at 0.6); bills 1.5 and 0.5 at the
    # card. With the limit lowered to what the organization owes + 1.0, the
    # first fill (1.5 billed, the second's 0.6 still held) passes it; its
    # hold given back at once, the second (0.5) fits.
    b1, _ = await open_bid(_firm(book, later, 3, limit=Decimal("0.7")), cara, db)
    b2, _ = await open_bid(_firm(book, later, 1), cara, db)
    owed = await exposure(initech.id, USD, await _now(db), db)
    await set_credit_limit(
        initech.id,
        USD,
        owed.total - owed.held + Decimal("1.0"),
        by=None,
        reason="t",
        db=db,
    )
    await _pass(db, clock)
    b1_state, b2_state = await _state(db, b1), await _state(db, b2)
    check(
        "the first bid past the limit is cancelled (credit_exceeded) and its "
        "credit given back at once: the organization's second bid fills",
        b1_state.state is BidState.CANCELLED
        and b1_state.reason == "credit_exceeded"
        and b2_state.state is BidState.FILLED
        and b2_state.filled == 1,
        f"{b1_state.state} {b1_state.reason} / {b2_state.state}",
    )
    await _cancel_all(db, initech.id)
    await _limit(db, initech, Decimal(100))

    print("\n== a fill with no credit line in force ==")
    unlined, _ = await open_bid(_firm(book, later, 1), cara, db)
    await set_credit_limit(initech.id, USD, None, by=None, reason="t", db=db)
    await _pass(db, clock)
    unlined_state, unlined_hold = await _state(db, unlined), await _hold(db, unlined)
    check(
        "the operator ended the organization's credit line under a resting "
        "FIRM bid: its fill is refused and the bid cancelled "
        "(credit_not_managed), nothing bought, its hold released",
        unlined_state.state is BidState.CANCELLED
        and unlined_state.reason == "credit_not_managed"
        and await _in_force(db, initech.id) == []
        and unlined_hold.valid_until is not None,
        f"{unlined_state.state} {unlined_state.reason} {unlined_hold!r}",
    )
    await _limit(db, initech, Decimal(100))

    print("\n== a refused fill's seats go to the next ==")
    umbrella = await _org(db, "umbrella")
    uma = await _principal(db, umbrella, "uma")
    await _limit(db, umbrella, Decimal(100))
    await _pass(db, clock)
    ahead, _ = await open_bid(
        _firm(book, later, RESERVED_SEATS, limit=Decimal("0.7")), cara, db
    )
    behind, _ = await open_bid(_firm(book, later, 2), uma, db)

    async def moved_for_initech(order, *, org_id, **kw):
        if org_id == initech.id:
            raise PriceMoved("the seat-hour price moved (patched)")
        return await reserve(order, org_id=org_id, **kw)

    with patch("services.marketplace.book_fill.reserve", moved_for_initech):
        await _pass(db, clock)
    ahead_state, behind_state = await _state(db, ahead), await _state(db, behind)
    check(
        "the first bid's fill refused (its price moved), the seats it was "
        "planned onto go to the next bid in the same step: umbrella's fills",
        ahead_state.state is BidState.OPEN
        and ahead_state.filled == 0
        and behind_state.state is BidState.FILLED
        and behind_state.filled == 2,
        f"{ahead_state.state} / {behind_state.state} {behind_state.filled}",
    )
    with override_setting(FILL_REFUSED_WARN, 1):
        named = await read_fill_refused(db)
    check(
        "the refusal is counted on the bid by name (price_moved), and the "
        "doctor names the bid at the threshold (patched to one)",
        ahead_state.fill_refusals == 1
        and ahead_state.fill_refused == "price_moved"
        and named.status is CheckStatus.WARN
        and f"bid {ahead.uid}" in named.detail
        and "last price_moved" in named.detail,
        f"{ahead_state.fill_refusals} {ahead_state.fill_refused} {named.detail}",
    )
    await cancel_bid(initech.id, ahead.uid, db, actor="t")
    await _cancel_all(db, umbrella.id)

    print("\n== the last seats ==")
    await _pass(db, clock)
    umbrella = await _org(db, "umbrella")
    offer_id = next(
        a.offer_id for a in await _asks(db, book) if a.deployment_id == deployment
    )
    last, _ = await open_bid(_firm(book, later, RESERVED_SEATS), cara, db)
    stated = clock.past(await _now(db))
    locker = Database(DB_URL, max_size=2)
    await locker.connect()
    try:
        async with locker.transaction():
            holder = await locker.query_val("SELECT pg_backend_pid()")
            await locked_key(locker, CAPACITY_LOCK, deployment)
            await reserve(
                ReservationOrder(MISTRAL, "standard", offer_id, RESERVED_SEATS, 1),
                org_id=umbrella.id,
                user_id=None,
                db=locker,
            )
            writers = [Writer(lambda: run_book(db, at=stated), db, "step")]
            overlap = await start_behind(
                locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
            )
        for writer in writers:
            await writer.joined()
    finally:
        await locker.disconnect()
    last_state = await _state(db, last)
    check(
        "the job's step waits on the deployment's lock a manual reservation "
        "holds; the seats gone, its fill buys nothing and the bid rests "
        "behind its hold; the deployment is never oversold",
        overlap.overlapped
        and writers[0].error is None
        and last_state.state is BidState.OPEN
        and last_state.filled == 0
        and (await _hold(db, last)).valid_until is None
        and await _held_seats(db, deployment) == RESERVED_SEATS
        and await _in_force(db, initech.id) == [],
        f"{overlap.diagnosis} {writers[0].error!r} {last_state.state}",
    )
    await cancel_bid(initech.id, last.uid, db, actor="t")
    await _cancel_all(db, umbrella.id)

    print("\n== two books, one deployment ==")
    await _pass(db, clock)
    day = next(i for i in await _capacities(db) if i.term_hours == 24)
    # The 24-hour bid at the higher limit opens first; the 1-hour bid at a
    # lower one after it. The 1-hour book (the lower id) is stepped first in a
    # pass — without one priority across the books it would take the seats.
    first, _ = await open_bid(
        _firm(day, later, RESERVED_SEATS, limit=Decimal("0.7")), cara, db
    )
    second, _ = await open_bid(_firm(book, later, RESERVED_SEATS), cara, db)
    await _pass(db, clock)
    await _pass(db, clock)
    first_state, second_state = await _state(db, first), await _state(db, second)
    check(
        "one priority across a model's capacity books: the 24-hour bid at the "
        "higher limit fills every seat though the 1-hour book is stepped "
        "first; the 1-hour bid rests, filling nothing",
        first_state.state is BidState.FILLED
        and first_state.filled == RESERVED_SEATS
        and second_state.state is BidState.OPEN
        and second_state.filled == 0
        and await _held_seats(db, deployment) == RESERVED_SEATS,
        f"{first_state.state} {first_state.filled} / {second_state.state}",
    )
    await cancel_bid(initech.id, second.uid, db, actor="t")
    await _cancel_all(db, initech.id)

    print("\n== replay ==")
    await _pass(db, clock)
    statements: list[tuple[str, bool]] = []

    def watch_lock[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        statements.append((sql, db.in_transaction()))
        return execute(sql, params)

    with db.execute_wrapper(watch_lock):
        replayed = await verify_replay(book.id, db, whole=True)
    event_reads = [held for sql, held in statements if '"mkt_book_events"' in sql]
    check(
        "the book, rebuilt from its log with its fills, equals its snapshot; "
        "every bid its events name stands as they say, and every fill bought "
        "the organization's reservations of the seats filled",
        replayed.consistent
        and replayed.bids_checked > 0
        and replayed.fills_checked > 0,
        repr(replayed),
    )
    check(
        "the replay reads the log after COMMIT: the instrument's lock is held "
        "only to read the snapshot and choose the checkpoint",
        bool(event_reads) and not any(event_reads),
        repr(statements),
    )
    tampered = (
        await BidStanding.objects.using(db)
        .filter(instrument_id=book.id, state=BidState.FILLED)
        .order_by("bid_id")
        .first()
    )
    await db.execute(
        f"UPDATE {BidStanding._meta.table} SET filled = filled + 1 WHERE bid_id = $1",
        tampered.bid_id,
    )
    wrong = await verify_replay(book.id, db, whole=True)
    await db.execute(
        f"UPDATE {BidStanding._meta.table} SET filled = filled - 1 WHERE bid_id = $1",
        tampered.bid_id,
    )
    check(
        "a filled bid's state that disagrees with its bid_filled event is "
        "caught: the replay is not consistent (its rows still equal)",
        wrong.equal and not wrong.bids_equal and not wrong.consistent,
        repr(wrong),
    )

    print("\n== the doctor ==")
    found = await hold_findings(db)
    check(
        "every open hold is in the credit journal and under a line",
        found == [],
        repr(found),
    )
    clean = await read_firm_holds(db)
    check(
        "book_firm_holds: every FIRM bid's hold is open exactly while it rests",
        clean.status is CheckStatus.PASS,
        clean.message,
    )
    later = (await _now(db)) + timedelta(hours=6)
    idle, _ = await open_bid(_firm(book, later, 1, limit=Decimal("0.4")), cara, db)
    async with db.transaction():
        await release(firm_hold_ref(idle.uid), db, consumed=False, reason="t")
    orphaned = await read_firm_holds(db)
    check(
        "a resting FIRM bid whose hold was ended outside the book: "
        "book_firm_holds FAILs naming it",
        orphaned.status is CheckStatus.FAIL and idle.uid in orphaned.detail,
        f"{orphaned.status} {orphaned.detail}",
    )
    await cancel_bid(initech.id, idle.uid, db, actor="t")
    after = await read_firm_holds(db)
    check(
        "its cancel still succeeds (the hold's end is the state asked for), and "
        "the doctor passes again",
        (await _state(db, idle)).state is BidState.CANCELLED
        and after.status is CheckStatus.PASS,
        after.message,
    )
    bare, _ = await open_bid(_firm(book, later, 1), cara, db)
    async with db.transaction():
        await release(firm_hold_ref(bare.uid), db, consumed=False, reason="t")
    await _pass(db, clock)
    bare_state = await _state(db, bare)
    check(
        "a crossing FIRM bid whose hold is gone is cancelled at its fill "
        "(hold_missing), and nothing is bought",
        bare_state.state is BidState.CANCELLED
        and bare_state.reason == "hold_missing"
        and await _in_force(db, initech.id) == [],
        f"{bare_state.state} {bare_state.reason}",
    )
    umbrella = await _org(db, "umbrella")
    uma = await _principal(db, umbrella, "uma")
    with (
        override_setting(CHURN_MIN_CANCELS, 3),
        override_setting(CHURN_RATIO, 1),
    ):
        calm = await read_bid_churn(db)
        for _ in range(3):
            placed, _ = await open_bid(
                BidSpec(
                    instrument_id=book.id,
                    valid_until=later,
                    seats=1,
                    seat_hour_limit=Decimal("0.4"),
                ),
                uma,
                db,
            )
            await cancel_bid(umbrella.id, placed.uid, db, actor=f"user:{uma.user_id}")
        churn = await read_bid_churn(db)
    check(
        "book_bid_churn names an organization that cancelled three of its own "
        "bids with none crossed or filled (threshold 3, ratio 1); initech, "
        "which trades, is not named",
        churn.status is CheckStatus.WARN
        and f"org {umbrella.id}:" in churn.detail
        and f"org {initech.id}:" not in churn.detail
        and f"org {umbrella.id}:" not in calm.detail,
        f"{churn.status} {churn.detail} / {calm.detail}",
    )

    print("\n== expiry ==")
    soon = (await _now(db)) + timedelta(seconds=5)
    # Under the card (0.50): it rests, never filled, until it expires.
    # Shorter than the platform's minimum rest (two cadence points): the
    # test lowers it to reach an expiry it does not wait for.
    with override_setting(BID_MIN_SECONDS, 1):
        short, _ = await open_bid(_firm(book, soon, 1, limit=Decimal("0.4")), cara, db)
    await _pass(db, clock)
    still = await _hold(db, short)
    await _pass(db, clock, soon + timedelta(seconds=1))
    expired = await _hold(db, short)
    check(
        "a FIRM bid's hold stays open while it rests, and the book job's first "
        "step past its valid_until releases it (reason expired)",
        still is not None
        and still.valid_until is None
        and expired is not None
        and expired.valid_until is not None
        and expired.reason == "expired"
        and await _open_holds(db, initech.id) == [],
        f"{still!r} {expired!r}",
    )
    await _pass(db, clock, soon + timedelta(seconds=2))
    check(
        "a later step releases nothing again (one end per hold)",
        await CreditHold.objects.using(db).filter(ref=firm_hold_ref(short.uid)).count()
        == 1,
    )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run_checks(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
