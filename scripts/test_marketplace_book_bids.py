"""Resting bids in the order book against a real database (OB2).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server). Every pass of the book job is run at the database's
clock as the test reads it (``run_book(db, at=…)`` — always forward), and the
bid verbs run at the database's clock at the instrument's lock:

  - **entry** — a bid above initech's buyer ceiling (20 per million output
    tokens) is 403 ``bid_above_ceiling``, the refusal a request gets; a price
    off the instrument's grid and a FIRM bid on a rate book are refused by name;
  - **time priority** — cara's bid then bea's on globex's mistral
    realtime/standard book: each one's priority is the seq of its opening
    event, the second's after the first's, and the organization's L3 lists
    them in that order;
  - **crossing** — both cross globex's mistral offer (15 ≤ 16 per million
    output), each announced once to initech's webhook endpoint under
    ``book-order:<bid>:<seq>``;
  - **self-match** — globex's own bid, far above its own ask, never crosses:
    the only offer is its own;
  - **a cancel past the verb budget** — with the organization's verb budget
    spent (patched), an opening is 429 and its cancel still goes through;
  - **no bid event per event** — umbrella opening and cancelling a bid (two
    steps inside one minute) leaves the stored public rendering identical,
    its ``ask_seq`` unmoved (the book's own seq moved) and the reader key
    ``mkt-book`` unraised;
  - **a ceiling lowered, then raised** — to 10: both bids are SUSPENDED at
    the job's next pass (``cause = routing``), and never cross while
    suspended; back to 20: RESUMED, crossing again;
  - **a promotion crosses with no ask change** — umbrella's bid caps the
    request at 0.017 (list worst case 0.018): no cross; globex funds 20 %
    off its offer: the next pass announces the cross, and writes no ask event;
  - **a private offer** — globex's mistral priority offer is umbrella's only:
    umbrella's bid on that book crosses, initech's never does and no notice
    of initech's names it;
  - **cancel before a cross** — with the instrument's lock held (as the job
    holds it for a step), bea's cancel waits on it; once it commits, its
    event is ordered before anything the job writes after, and the bid never
    moves again; a second cancel is 409;
  - **the principal** — a bid placed with cara's key is cancelled by the
    platform when the key is revoked (``key_revoked``); bea's when she loses
    the buyer role (``buying_permission_lost``); umbrella's every bid when the
    organization is taken out of service (``org_out_of_service``);
  - **the doctor** — no bid event after a bid's valid_until; resting bids
    counted, suspended apart;
  - **banded depth** — at the next minute (k = 1): the public sees the bid
    side as bands, initech's view leaves out initech's own bids and globex's
    leaves out globex's;
  - **replay** — every book, rebuilt from its checkpoint and its events (bid
    events included), equals its snapshot, gapless.

Run:  uv run hyper-test marketplace_book_bids

Measured peak RSS: about 450 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
import threading
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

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
from hyperdjango.testkit.determinism import await_until  # noqa: E402
from hyperdjango.webhooks import create_endpoint  # noqa: E402
from services.marketplace.analytics_customer import ANALYST_ROLE  # noqa: E402
from services.marketplace.analytics_disclosure import (  # noqa: E402
    PUBLIC_K,
    KAnonymity,
)
from services.marketplace.app import (  # noqa: E402
    BUYER_ROLE,
    PUBLISHER_ROLE,
    REPORTER_ROLE,
    orgs,
)
from services.marketplace.bids import CeilingScopeRef, set_ceiling  # noqa: E402
from services.marketplace.book import (  # noqa: E402
    BOOK_NS,
    PLATFORM_ACTOR,
    minute_of,
    run_book,
    verify_replay,
)
from services.marketplace.book_bids import (  # noqa: E402
    BidConflict,
    BidPrincipal,
    BidRefused,
    BidSpec,
    BidVerbsTooFast,
    bids_of,
    cancel_bid,
    open_bid,
)
from services.marketplace.book_checks import (  # noqa: E402
    read_bid_expiry,
    read_bids_resting,
)
from services.marketplace.book_read import (  # noqa: E402
    BOOK_WATCH,
    held_book,
    org_depth,
    public_body,
)
from services.marketplace.book_terms import member_authority  # noqa: E402
from services.marketplace.credit import set_credit_limit  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    BidKind,
    BidStanding,
    BidState,
    BookEvent,
    BookEventCause,
    BookEventKind,
    BookSnapshot,
    CatalogModel,
    CeilingScope,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Listing,
    ModifierKind,
    Offer,
    Provider,
    RestingBid,
    ServiceTier,
)
from services.marketplace.notifications import BOOK_OWN_ORDER, org_owner  # noqa: E402
from services.marketplace.promotions import (  # noqa: E402
    ModifierSpec,
    fund_provider_promotion,
)
from services.marketplace.routing import (  # noqa: E402
    MaxPrice,
    PolicyNarrowingRefused,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
MICRO = timedelta(microseconds=1)
PER_TOKEN = Decimal("0.000001")
"""One unit per million tokens, per token."""

RECEIVER = "http://127.0.0.1:9/hook"
"""An endpoint nothing listens on: the deliveries are counted, never sent
(this process starts no delivery queue)."""

# timing-window: the longest the test waits for a cancel to be seen waiting on
# the instrument's lock another transaction holds; the wait ends as soon as the
# database shows it waiting.
LOCK_WAIT_SECONDS = 20.0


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


async def _clock(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


@dataclass(slots=True)
class Clock:
    """The instants the test states, always forward."""

    at: datetime

    def past(self, at: datetime) -> datetime:
        self.at = max(at, self.at + MICRO)
        return self.at


async def _pass(db: Database, clock: Clock) -> None:
    await run_book(db, at=clock.past(await _clock(db)))


async def _org(db: Database, slug: str) -> Organization:
    return await Organization.objects.using(db).filter(slug=slug).first()


async def _user(db: Database, username: str) -> User:
    return await User.objects.using(db).filter(username=username).first()


async def _principal(
    db: Database, org: Organization, user: User, key_id: int | None = None
) -> BidPrincipal:
    authority = await member_authority(org.id, user.id, db)
    return BidPrincipal(org.id, user.id, key_id, authority.roles)


async def _instrument(db: Database, mode: str, tier: str) -> Instrument:
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    fmode = await FulfillmentMode.objects.using(db).filter(code=mode).first()
    ftier = await ServiceTier.objects.using(db).filter(code=tier).first()
    return (
        await Instrument.objects.using(db)
        .filter(
            model_id=model.id,
            mode_id=fmode.id,
            tier_id=ftier.id,
            currency="USD",
            kind=InstrumentClass.RATE,
        )
        .first()
    )


async def _offer(db: Database, mode: str, tier: str) -> Offer:
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=globex.id)
        .first()
    )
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


async def _state(db: Database, bid: RestingBid) -> BidStanding:
    return await BidStanding.objects.using(db).filter(bid_id=bid.id).first()


async def _events(db: Database, bid: RestingBid) -> list[BookEvent]:
    return await BookEvent.objects.using(db).filter(bid_id=bid.id).order_by("seq").all()


async def _kinds(db: Database, bid: RestingBid) -> list[BookEventKind]:
    return [e.kind for e in await _events(db, bid)]


async def _deliveries(db: Database, event_id: str) -> int:
    return int(
        await db.query_val(
            "SELECT count(*) FROM hyper_webhook_deliveries WHERE event_id = $1",
            event_id,
        )
    )


async def _bodies(db: Database, endpoint_id: int) -> list[str]:
    rows = await db.query(
        "SELECT body FROM hyper_webhook_deliveries "
        "WHERE endpoint_id = $1 AND event_type = $2 ORDER BY id",
        endpoint_id,
        BOOK_OWN_ORDER,
    )
    return [str(row["body"]) for row in rows]


async def _endpoint(db: Database, org_id: int) -> int:
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", True),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
    ):
        created = await create_endpoint(
            org_owner(org_id), RECEIVER, event_types=[BOOK_OWN_ORDER], db=db
        )
    return created.endpoint.id


def _rate(
    instrument: Instrument,
    until: datetime,
    *,
    out: str | None = None,
    request: str | None = None,
    tokens_in: int = 1000,
    tokens_out: int | None = 1000,
) -> BidSpec:
    per_unit = () if out is None else (("tokens_out", Decimal(out) * PER_TOKEN),)
    return BidSpec(
        instrument_id=instrument.id,
        valid_until=until,
        tokens_in=tokens_in,
        max_tokens_out=tokens_out,
        max_price=MaxPrice(
            per_unit, None if request is None else Decimal(request), None, None
        ),
    )


async def _raises[E: Exception](
    kind: type[E],
    call: Awaitable[tuple[RestingBid, BidStanding]] | Awaitable[BidStanding],
) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


# ── The tour ─────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class World:
    """What the steps of the tour hand each other: the bids placed and the
    webhook endpoints registered, by name."""

    bids: dict[str, RestingBid] = field(default_factory=dict)
    endpoints: dict[str, int] = field(default_factory=dict)


async def entry_and_priority(db: Database, clock: Clock, w: World) -> None:
    print("\n== entry, time priority, crossing, self-match ==")
    await _pass(db, clock)
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")
    globex = await _org(db, "globex-gpu")
    cara = await _user(db, "cara")
    bea = await _user(db, "bea")
    gil = await _user(db, "gil")
    w.endpoints["initech"] = await _endpoint(db, initech.id)
    w.endpoints["umbrella"] = await _endpoint(db, umbrella.id)
    std = await _instrument(db, "realtime", "standard")
    until = await _clock(db) + timedelta(days=1)
    await set_ceiling(
        initech.id,
        CeilingScopeRef(CeilingScope.ROLE, BUYER_ROLE),
        MaxPrice((("tokens_out", Decimal(20) * PER_TOKEN),)),
        currency="USD",
        by=cara.id,
        db=db,
    )
    as_cara = await _principal(db, initech, cara)
    above = await _raises(
        PolicyNarrowingRefused, open_bid(_rate(std, until, out="25"), as_cara, db)
    )
    check(
        "a bid above the buyer role's ceiling is 403 bid_above_ceiling — the "
        "refusal a request gets",
        above is not None and "bid_above_ceiling" in above.errors,
        str(above),
    )
    off = await _raises(
        BidRefused,
        open_bid(_rate(std, until, out="15.0000000001"), as_cara, db),
    )
    check(
        "a per-unit cap off the instrument's grid is refused by name, never rounded",
        off is not None and "off_grid" in off.errors,
        str(off),
    )
    firm = await _raises(
        BidRefused,
        open_bid(
            BidSpec(
                instrument_id=std.id,
                valid_until=until,
                kind=BidKind.FIRM,
                max_price=MaxPrice((("tokens_out", Decimal(16) * PER_TOKEN),)),
            ),
            as_cara,
            db,
        ),
    )
    check(
        "a FIRM bid on a rate instrument is refused by name (firm_on_rate)",
        firm is not None and "firm_on_rate" in firm.errors,
        str(firm),
    )
    a, a_state = await open_bid(_rate(std, until, out="16"), as_cara, db)
    b, b_state = await open_bid(
        _rate(std, until, out="16"), await _principal(db, initech, bea), db
    )
    w.bids.update(a=a, b=b)
    a_open = (await _events(db, a))[0]
    b_open = (await _events(db, b))[0]
    check(
        "time priority is the seq of the opening event, in commit order",
        a_open.kind is BookEventKind.BID_OPENED
        and a_open.cause is BookEventCause.BID
        and a_state.opened_seq == a_open.seq
        and b_state.opened_seq == b_open.seq
        and a_open.seq < b_open.seq,
        f"{a_state.opened_seq} {b_state.opened_seq}",
    )
    mine = await bids_of(initech.id, db, instrument_id=std.id, resting_only=True)
    check(
        "the organization's L3 lists its resting bids in time priority",
        [bid["id"] for bid in mine] == [a.uid, b.uid],
        str([bid["id"] for bid in mine]),
    )
    await _pass(db, clock)
    a_events = await _events(db, a)
    crossed = [e for e in a_events if e.kind is BookEventKind.BID_CROSSED]
    check(
        "both bids cross globex's offer (15 ≤ 16 per million output)",
        len(crossed) == 1
        and BookEventKind.BID_CROSSED in await _kinds(db, b)
        and (await _state(db, a)).crossing,
        str([e.kind for e in a_events]),
    )
    check(
        "the cross is announced once to initech's endpoint as a state snapshot",
        # The event id is the bid's own event count (opened 1, crossed 2),
        # never the book's seq.
        await _deliveries(db, f"book-order:{a.uid}:2") == 1,
    )
    # Globex buys too (the buyer role beside its own), and bids far above its
    # own offer: the only offer on that book is its own.
    await orgs.set_roles(
        gil, globex, gil, ("owner", PUBLISHER_ROLE, REPORTER_ROLE, BUYER_ROLE)
    )
    g, _ = await open_bid(
        _rate(std, until, out="100"), await _principal(db, globex, gil), db
    )
    w.bids["g"] = g
    await _pass(db, clock)
    g_state = await _state(db, g)
    check(
        "self-match: globex's bid never crosses its own offer",
        g_state.judged_at is not None
        and not g_state.crossing
        and g_state.cross_offers == []
        and BookEventKind.BID_CROSSED not in await _kinds(db, g),
        str(g_state.cross_offers),
    )


async def cancel_past_the_budget(db: Database, clock: Clock) -> None:
    """A9-8: a cancel is never refused by the verb budget."""
    print("\n== a cancel past the verb budget ==")
    std = await _instrument(db, "realtime", "standard")
    umbrella = await _org(db, "umbrella")
    uma = await _principal(db, umbrella, await _user(db, "uma"))
    until = (await _clock(db)) + timedelta(hours=2)
    resting, _ = await open_bid(_rate(std, until, out="1"), uma, db)

    async def spent(org_id: int) -> None:
        # The organization's minute of bid verbs is spent.
        raise BidVerbsTooFast(60, 30)

    with patch("services.marketplace.book_bids.admit_bid_verb", spent):
        refused = await _raises(
            BidVerbsTooFast, open_bid(_rate(std, until, out="1"), uma, db)
        )
        cancelled = await cancel_bid(umbrella.id, resting.uid, db, actor="t")
    check(
        "with the organization's verb budget spent an opening is 429, and its "
        "cancel of a resting bid still goes through",
        refused is not None and cancelled.state is BidState.CANCELLED,
        f"{refused!r} {cancelled.state}",
    )


async def no_bid_event_per_event(db: Database, clock: Clock) -> None:
    """A9-1: a reader who owns no bid is never shown a bid event per event."""
    print("\n== no bid event is shown per event ==")
    std = await _instrument(db, "realtime", "standard")
    umbrella = await _org(db, "umbrella")
    uma = await _principal(db, umbrella, await _user(db, "uma"))
    # Both steps inside one minute: the cadenced bid depth cannot move.
    now = clock.past(await _clock(db))
    base = now if now.second < 50 else minute_of(now) + timedelta(minutes=1)
    await run_book(db, at=clock.past(base))
    before = await BookSnapshot.objects.using(db).filter(instrument_id=std.id).first()
    watched = await BOOK_WATCH.current(db, std.id)
    until = (await _clock(db)) + timedelta(hours=2)
    quiet, _ = await open_bid(_rate(std, until, out="1"), uma, db)
    await run_book(db, at=clock.past(base + timedelta(seconds=1)))
    await cancel_bid(umbrella.id, quiet.uid, db, actor="t")
    await run_book(db, at=clock.past(base + timedelta(seconds=2)))
    after = await BookSnapshot.objects.using(db).filter(instrument_id=std.id).first()
    check(
        "another organization opening and cancelling a bid leaves the public "
        "rendering byte-identical and its ask_seq where it was (the book's "
        "own seq moved), and raises no key a reader re-reads the book on",
        after.seq > before.seq
        and after.ask_seq == before.ask_seq
        and after.public == before.public
        and await BOOK_WATCH.current(db, std.id) == watched,
        f"seq {before.seq}→{after.seq} ask_seq {before.ask_seq}→{after.ask_seq}",
    )


async def ceiling_moves(db: Database, clock: Clock, w: World) -> None:
    print("\n== a ceiling lowered, then raised ==")
    initech = await _org(db, "initech")
    cara = await _user(db, "cara")
    where = CeilingScopeRef(CeilingScope.ROLE, BUYER_ROLE)
    await set_ceiling(
        initech.id,
        where,
        MaxPrice((("tokens_out", Decimal(10) * PER_TOKEN),)),
        currency="USD",
        by=cara.id,
        db=db,
    )
    await _pass(db, clock)
    a = w.bids["a"]
    events = await _events(db, a)
    last = events[-1]
    a_state = await _state(db, a)
    check(
        "lowered under the bids: each is SUSPENDED at the next pass (routing)",
        last.kind is BookEventKind.BID_SUSPENDED
        and last.cause is BookEventCause.ROUTING
        and a_state.state is BidState.SUSPENDED
        and a_state.reason.startswith("bid_above_ceiling")
        and not a_state.crossing
        and (await _state(db, w.bids["b"])).state is BidState.SUSPENDED,
        f"{last.kind} {last.cause} {a_state.state} {a_state.reason}",
    )
    seq = last.seq
    await _pass(db, clock)
    check(
        "a suspended bid never crosses (nothing moves it while suspended)",
        [e.seq for e in await _events(db, a)][-1] == seq,
    )
    await set_ceiling(
        initech.id,
        where,
        MaxPrice((("tokens_out", Decimal(20) * PER_TOKEN),)),
        currency="USD",
        by=cara.id,
        db=db,
    )
    await _pass(db, clock)
    last = (await _events(db, a))[-1]
    check(
        "raised again: RESUMED, crossing again",
        last.kind is BookEventKind.BID_RESUMED
        and last.row["crossing"] is True
        and (await _state(db, a)).state is BidState.OPEN
        and (await _state(db, a)).crossing,
        f"{last.kind} {last.row}",
    )


async def promotion_cross(db: Database, clock: Clock, w: World) -> None:
    print("\n== a promotion crosses with no ask change ==")
    umbrella = await _org(db, "umbrella")
    uma = await _user(db, "uma")
    std = await _instrument(db, "realtime", "standard")
    until = await _clock(db) + timedelta(days=1)
    u, _ = await open_bid(
        _rate(std, until, request="0.017"), await _principal(db, umbrella, uma), db
    )
    w.bids["u"] = u
    await _pass(db, clock)
    check(
        "a request cap of 0.017 under the list worst case (0.018): no cross",
        (await _state(db, u)).judged_at is not None
        and not (await _state(db, u)).crossing,
    )
    before = int(
        await db.query_val(
            "SELECT max(seq) FROM mkt_book_events WHERE instrument_id = $1", std.id
        )
    )
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    offer = await _offer(db, "realtime", "standard")
    await fund_provider_promotion(
        globex,
        ModifierSpec(
            code="book-promo",
            kind=ModifierKind.PERCENT,
            percent_bps=2_000,
            offer_id=offer.id,
        ),
        by=None,
        db=db,
    )
    await _pass(db, clock)
    after = (
        await BookEvent.objects.using(db)
        .filter(instrument_id=std.id, seq__gt=before)
        .order_by("seq")
        .all()
    )
    check(
        "20 % off: the next pass announces umbrella's cross — and writes no "
        "ask event (the ask did not move; the net did)",
        any(e.kind is BookEventKind.BID_CROSSED and e.bid_id == u.id for e in after)
        and all(e.bid_id is not None for e in after)
        and (await _state(db, u)).crossing,
        str([(e.kind.value, e.bid_id) for e in after]),
    )
    best = (await _state(db, u)).best_price
    check(
        "its best price is the promoted net: 0.018 less 20 % = 0.0144",
        best is not None and best == Decimal("0.0144"),
        str(best),
    )


async def private_offer(db: Database, clock: Clock, w: World) -> None:
    print("\n== a private offer ==")
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")
    prio = await _instrument(db, "realtime", "priority")
    until = await _clock(db) + timedelta(days=1)
    p, _ = await open_bid(
        _rate(prio, until, out="18"),
        await _principal(db, initech, await _user(db, "cara")),
        db,
    )
    q, _ = await open_bid(
        _rate(prio, until, out="100"),
        await _principal(db, umbrella, await _user(db, "uma")),
        db,
    )
    w.bids.update(p=p, q=q)
    await _pass(db, clock)
    private = await _offer(db, "realtime", "priority")
    p_state = await _state(db, p)
    q_state = await _state(db, q)
    check(
        "umbrella's bid crosses the offer only umbrella may buy",
        q_state.crossing and q_state.cross_offers == [private.id],
        str(q_state.cross_offers),
    )
    check(
        "initech's never does — the access rule decides, as at accept",
        p_state.judged_at is not None
        and not p_state.crossing
        and p_state.cross_offers == []
        and BookEventKind.BID_CROSSED not in await _kinds(db, p),
    )
    bodies = await _bodies(db, w.endpoints["initech"])
    check(
        "no notice to initech names the private offer",
        bool(bodies) and all(f'"offer_id":{private.id}' not in body for body in bodies),
    )


def _cancel_elsewhere(org_id: int, uid: str, done: list[BidStanding]) -> None:
    """Cancel ``uid`` from a session of its own (its thread, its loop, its
    pool); what it answered goes in ``done``."""
    loop = asyncio.new_event_loop()
    other = Database(DB_URL, max_size=2)

    async def run() -> None:
        await other.connect()
        try:
            done.append(await cancel_bid(org_id, uid, other, actor="user:bea"))
        finally:
            await other.disconnect()

    try:
        loop.run_until_complete(run())
    finally:
        loop.close()


async def cancel_before_cross(db: Database, clock: Clock, w: World) -> None:
    print("\n== cancel ordered before any later cross ==")
    initech = await _org(db, "initech")
    b = w.bids["b"]
    std = await _instrument(db, "realtime", "standard")
    done: list[BidStanding] = []
    # The cancel runs on a thread and a pool of its own — another session of
    # the database, as another request would be — while this one holds the
    # instrument's lock as the job holds it for a step.
    worker = threading.Thread(
        target=_cancel_elsewhere,
        args=(initech.id, b.uid, done),
        name="test.book_cancel",
    )

    async def waiting() -> bool:
        found = await db.query_val(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d "
            "ON d.oid = l.database WHERE l.locktype = 'advisory' "
            "AND NOT l.granted AND d.datname = current_database()"
        )
        return int(found) > 0

    async with db.transaction():
        await locked_key(db, BOOK_NS, std.id)
        worker.start()
        await await_until(
            waiting, LOCK_WAIT_SECONDS, desc="the cancel waits on the instrument's lock"
        )
        waited = worker.is_alive() and not done
    await asyncio.get_running_loop().run_in_executor(None, worker.join)
    check("with the instrument's lock held, the cancel waits for it", waited)
    check("the cancel completes once the lock is released", len(done) == 1)
    state = done[0]
    cancelled = (await _events(db, b))[-1]
    check(
        "once it commits the bid is cancelled, its event the book's",
        state.state is BidState.CANCELLED
        and cancelled.kind is BookEventKind.BID_CANCELLED
        and cancelled.row["actor"] == "user:bea",
        f"{state.state} {cancelled.kind}",
    )
    await _pass(db, clock)
    check(
        "nothing the job writes after it moves the bid",
        (await _events(db, b))[-1].seq == cancelled.seq,
    )
    again = await _raises(
        BidConflict, cancel_bid(initech.id, b.uid, db, actor="user:bea")
    )
    check("a second cancel is 409", again is not None, str(again))


async def principals(db: Database, clock: Clock, w: World) -> None:
    print("\n== the principal ==")
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")
    cara = await _user(db, "cara")
    bea = await _user(db, "bea")
    uma = await _user(db, "uma")
    std = await _instrument(db, "realtime", "standard")
    until = await _clock(db) + timedelta(days=1)
    key, _raw = await orgs.create_api_key(cara, initech, name="bidder")
    k, _ = await open_bid(
        _rate(std, until, out="16"), await _principal(db, initech, cara, key.id), db
    )
    await orgs.revoke_api_key(cara, initech, key.id)
    k_state = await _state(db, k)
    check(
        "a key revoked: its bid is cancelled by the platform (key_revoked)",
        k_state.state is BidState.CANCELLED
        and k_state.actor == PLATFORM_ACTOR
        and k_state.reason == "key_revoked",
        f"{k_state.state} {k_state.actor} {k_state.reason}",
    )
    b2, _ = await open_bid(
        _rate(std, until, out="16"), await _principal(db, initech, bea), db
    )
    await orgs.set_roles(cara, initech, bea, (ANALYST_ROLE,))
    b2_state = await _state(db, b2)
    check(
        "bea loses the buyer role: her bid is cancelled (buying_permission_lost)",
        b2_state.state is BidState.CANCELLED
        and b2_state.reason == "buying_permission_lost",
        f"{b2_state.state} {b2_state.reason}",
    )
    check(
        "cara's bids, whose principal stands, still rest",
        (await _state(db, w.bids["a"])).state is BidState.OPEN,
    )
    await orgs.set_org_active(uma, umbrella, False, reason="test")
    ended = [await _state(db, w.bids[name]) for name in ("u", "q")]
    check(
        "umbrella taken out of service: every bid of it is cancelled",
        all(
            s.state is BidState.CANCELLED and s.reason == "org_out_of_service"
            for s in ended
        ),
        str([(s.state, s.reason) for s in ended]),
    )
    await _pass(db, clock)


async def doctor(db: Database) -> None:
    print("\n== the doctor ==")
    expiry = await read_bid_expiry(db)
    resting = await read_bids_resting(db)
    check(
        "no bid event after a bid's valid_until; resting bids counted",
        expiry.status is CheckStatus.PASS
        and resting.status is CheckStatus.PASS
        and "open" in resting.message,
        f"{expiry.message} / {resting.message}",
    )


async def banded_depth(db: Database, clock: Clock) -> None:
    print("\n== banded depth (k = 1) ==")
    initech = await _org(db, "initech")
    globex = await _org(db, "globex-gpu")
    std = await _instrument(db, "realtime", "standard")
    globex_provider = await Provider.objects.using(db).filter(slug="globex").first()
    # Globex stands in the market (the operator vouched for it: a credit
    # line), so its bid counts toward k (A9-10: a free organization's never).
    await set_credit_limit(
        globex.id, "USD", Decimal(100), by=None, reason="standing", db=db
    )
    with override_setting(PUBLIC_K, 1):
        k = KAnonymity.from_settings()
        # Two cadence points on: every bid has rested a full interval, and
        # bid depth is shown as the last completed minute left it.
        await run_book(
            db, at=clock.past(minute_of(await _clock(db)) + timedelta(minutes=2))
        )
        held = await held_book(std.id, db)
        public = public_body(held, k).decode()
        own = await org_depth(held, initech.id, None, db, k)
        provider = await org_depth(held, globex.id, globex_provider.id, db, k)
    check(
        "the public sees the bid side as price bands with decade-banded "
        "quantities, never a bid",
        '"tokens_out"' in public and "bid_" not in public,
        public[:400],
    )
    own_bands = own["bids"]["levels"]["indicative"]["tokens_out"]
    provider_bands = provider["bids"]["levels"]["indicative"]["tokens_out"]
    # initech's A (16 per million) and globex's G (100 per million) rest.
    check(
        "initech's view leaves out initech's own bids (only globex's band), "
        "globex's leaves out globex's (only initech's)",
        [band["band"] for band in own_bands] == [1000]
        and [band["band"] for band in provider_bands] == [160],
        f"{own_bands} / {provider_bands}",
    )


async def replay_all(db: Database) -> None:
    print("\n== replay ==")
    for instrument in await Instrument.objects.using(db).order_by("id").all():
        found = await verify_replay(instrument.id, db, whole=True)
        check(
            f"instrument {instrument.id}: its log rebuilds its snapshot, bid "
            "events included",
            found.gapless and found.equal,
            str(found),
        )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        clock = Clock(datetime(2000, 1, 1, tzinfo=UTC))
        w = World()
        loop.run_until_complete(entry_and_priority(db, clock, w))
        loop.run_until_complete(no_bid_event_per_event(db, clock))
        loop.run_until_complete(ceiling_moves(db, clock, w))
        loop.run_until_complete(promotion_cross(db, clock, w))
        loop.run_until_complete(private_offer(db, clock, w))
        loop.run_until_complete(cancel_before_cross(db, clock, w))
        loop.run_until_complete(principals(db, clock, w))
        loop.run_until_complete(doctor(db))
        loop.run_until_complete(banded_depth(db, clock))
        loop.run_until_complete(cancel_past_the_budget(db, clock))
        loop.run_until_complete(replay_all(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
