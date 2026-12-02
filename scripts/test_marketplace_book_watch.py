"""Market watches against a real database (OB3a).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server). The book job runs at instants the test states, always
forward; globex's llama-405b realtime/standard offer is put under a spot
policy and its ask moved by posting ticks, so every threshold below is read
from the book's own grid, never guessed:

  - **placement** — a line off the instrument's grid, a ``what`` stating
    ``sort``, a metric the marketplace does not know, an interval of 0 and an
    instrument that does not exist are each refused by name; a watch placed
    records the best ask now as its baseline and sends nothing for it;
  - **a crossing** — the ask moves under a ``below`` line: that watch and an
    ``ask_moved`` watch past its basis points are each notified once, under
    ``watch:<uid>:<watch_seq>``, with the book's seq, ``fired`` and the best
    ask exact on the grid; an ``above`` watch and a watch whose ``what``
    ignores globex are not;
  - **under the line already** — a further move down re-fires no ``below``
    watch (a stream of asks under the line is one notice);
  - **the interval** — the ``ask_moved`` watch fires again inside its
    interval: held (``pending``), nothing sent, and the book's next clock
    instant is no later than the interval's end; stepped there with no write,
    the held notice is sent with the latest state, ``fired`` true;
  - **a clock crossing** — a spot increase announced for later crosses an
    ``above`` line exactly at its effective instant, notified by the clock
    step;
  - **ending** — an ended watch is never notified again; ending it twice is
    409; another organization ending it is 404;
  - **limits** — past ``MARKETPLACE_BOOK_WATCHES_PER_ORG`` a placement is
    409 ``watches_per_org``, past ``MARKETPLACE_BOOK_WATCHES_PER_INSTRUMENT``
    409 ``watches_per_instrument``;
  - **the bid side** (k = 1) — initech's own resting bid moves neither its
    spread nor its depth watch; umbrella's bid moves nothing inside the
    minute; at the next minute both fire, carrying the best band and the
    depth exactly as a depth read shows them;
  - **the stream** — an ``own_order`` watch on webhooks is refused by name;
    a stream opened fresh says ``hello``; an ``sse`` watch's notice is a
    ledger row read as ``book.watch`` with its ledger position, never a webhook;
    resumed with ``Last-Event-ID`` the next notice arrives, none lost; the
    older stream of the organization is ``superseded``; an id naming no
    notice of the organization is told ``resync``; past capacity 503 with
    ``Retry-After``; every stream closed — started or not — gives its slot
    back; an ``own_order`` watch carries every move of the organization's
    bids there as ``book.own_order``;
  - **a backlog past one page** — a resume more than a page behind reads
    the next page as soon as the first is sent, not a heartbeat later;
  - **the ledger's order** — a transaction holding an organization's ledger
    head makes a second writer of it wait (seen behind it in the lock
    manager) and take the next position at its COMMIT; heads are taken in
    ascending organization order; a stream resumed before both reads them in
    that order, each event id its position;
  - **the principal** — a watch placed with a key is ended by the platform
    when the key is revoked (``platform:key_revoked``); bea's watch stands
    when she loses the buyer role (a watch is a read); umbrella taken out of
    service ends every watch of it (``platform:org_out_of_service``);
  - **the doctor** — no held notice overdue, the ledger within retention,
    every principal standing; a revocation whose signal never ran is named
    (WARN, 1), and the next book step that would notify that watch ends it
    instead (the backstop) and sends nothing;
  - **terms that no longer resolve** — a watch whose ``what`` names a
    provider since renamed is ended by the platform (``terms_unresolvable``)
    at the next step that judges it, and so is one whose stored ``when`` no
    longer reads; the step commits and the other watches it fired are
    notified;
  - **a transition the rows do not carry** — a zdr watch placed under its
    line holds and sends nothing; the offer's claims lapse (no ask of it
    moves for that) and it no longer holds; attested again with the ask
    still under the line, it fires, ``fired`` and ``holds`` true;
  - **the ledger's budget** — past its minute's budget an organization's
    ledger takes one ``backlog`` notice in place of the rest, nothing more
    that minute, the next minute's budget again, positions unbroken; the
    doctor names the organization;
  - **the organization's limit, under its lock** — a placement waits behind
    a holder of the organization's watch lock (seen in the lock manager);
  - **held, then ended or come back** — a watch ended while its notice was
    held sends nothing at its due step; one whose ask came back to what it
    last notified while held still sends at the interval's end, fired, the
    ask it came back to;
  - **an index mask past the registry** — judging the watches refuses
    nothing (nothing judged, the watch stands), the doctor fails naming the
    row;
  - **statements per step, not per watch** — ten more webhook watches
    firing on one move add ten notices and no statement to the judgement
    and the ledger's write;
  - **replay** — watches write no book event: every book still rebuilds from
    its events to its snapshot.

Run:  uv run hyper-test marketplace_book_watch

Measured peak RSS: about 450 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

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
from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.generations import database_tag  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.native import fast_json_loads  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.orgs.keys import ORG_API_KEY_TABLE  # noqa: E402
from hyperdjango.retention import purge  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.types import JSONValue  # noqa: E402
from hyperdjango.webhooks import create_endpoint  # noqa: E402
from hyperdjango.where import BindValue  # noqa: E402
from services.marketplace.analytics_customer import ANALYST_ROLE  # noqa: E402
from services.marketplace.analytics_disclosure import PUBLIC_K  # noqa: E402
from services.marketplace.app import app, orgs  # noqa: E402
from services.marketplace.attribute_bits import (  # noqa: E402
    committed_registry,
    decode_mask,
    encode_mask,
)
from services.marketplace.book import minute_of, run_book, verify_replay  # noqa: E402
from services.marketplace.book_bids import BidPrincipal, BidSpec, open_bid  # noqa: E402
from services.marketplace.book_checks import (  # noqa: E402
    read_watch_held_overdue,
    read_watch_ledger,
    read_watch_principal,
)
from services.marketplace.book_rows import (  # noqa: E402
    BookRows,
    InstrumentInfo,
    price_of,
)
from services.marketplace.book_stream import (  # noqa: E402
    HEARTBEAT_SECONDS,
    HUB,
    MAX_CONNECTIONS,
    PAGE,
    PER_ORG,
    StreamsFull,
    StreamsPerOrg,
    open_stream,
)
from services.marketplace.book_terms import Principal, member_authority  # noqa: E402
from services.marketplace.book_watch import (  # noqa: E402
    STREAM_BACKLOG,
    TERMS_UNRESOLVABLE,
    WATCH_NOTICES_PER_MINUTE,
    WATCH_ORG_NS,
    WATCH_STREAM_CHANNEL,
    WATCHES_PER_INSTRUMENT,
    WATCHES_PER_ORG,
    NoticeLedger,
    WatchConflict,
    WatchNotFound,
    WatchRefused,
    WatchRun,
    WatchSpec,
    compile_what,
    deliver,
    end_watch,
    judge_watches,
    open_watch,
    own_order_body,
    parse_what,
    watches_json,
)
from services.marketplace.credit import set_credit_limit  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    BookSnapshot,
    CatalogModel,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Listing,
    MarketWatch,
    Offer,
    OfferIndex,
    OnStale,
    Provider,
    ServiceTier,
    SpotMode,
    WatchChannel,
    WatchLedgerHead,
    WatchNotice,
    WatchState,
)
from services.marketplace.notifications import (  # noqa: E402
    BOOK_OWN_ORDER,
    BOOK_WATCH,
    org_owner,
)
from services.marketplace.routing import MaxPrice, PolicyBodyRefused  # noqa: E402
from services.marketplace.routing_checks import read_index_masks  # noqa: E402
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

HEAVY = "meta-llama/llama-3.1-405b"
DURATION = "request_duration"
MICRO = timedelta(microseconds=1)
MINUTE = timedelta(minutes=1)
NOTICE = timedelta(minutes=5)
HELD_INTERVAL = 300
"""The ``ask_moved`` watch's interval: long enough that the next tick lands
inside it."""

RECEIVER = "http://127.0.0.1:9/hook"
"""An endpoint nothing listens on: the deliveries are counted, never sent
(this process starts no delivery queue)."""

ONLY_GLOBEX = {"only": ["globex"]}


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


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
        return self.to(max(at, self.at + MICRO))


async def _clock(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _instrument(db: Database) -> Instrument:
    catalog = await CatalogModel.objects.using(db).filter(slug=HEAVY).first()
    fmode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    ftier = await ServiceTier.objects.using(db).filter(code="standard").first()
    found = (
        await Instrument.objects.using(db)
        .filter(
            model_id=catalog.id,
            mode_id=fmode.id,
            tier_id=ftier.id,
            currency="USD",
            kind=InstrumentClass.RATE,
        )
        .first()
    )
    if found is None:
        raise AssertionError(f"no instrument for {HEAVY} realtime/standard")
    return found


async def _offer(db: Database, provider: Provider) -> Offer:
    catalog = await CatalogModel.objects.using(db).filter(slug=HEAVY).first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=catalog.id, provider_id=provider.id)
        .first()
    )
    fmode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    ftier = await ServiceTier.objects.using(db).filter(code="standard").first()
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


async def _snapshot(db: Database, instrument: Instrument) -> BookSnapshot:
    return (
        await BookSnapshot.objects.using(db).filter(instrument_id=instrument.id).first()
    )


async def _ticks(db: Database, instrument: Instrument, offer_id: int) -> int:
    rows = BookRows.from_json((await _snapshot(db, instrument)).rows)
    ask = rows.asks[offer_id].price(DURATION)
    if ask is None:
        raise AssertionError(f"offer {offer_id} has no {DURATION} ask")
    return ask.ticks


async def _notices(db: Database, uid: str) -> list[dict[str, JSONValue]]:
    rows = await db.query(
        "SELECT event_id, body FROM hyper_webhook_deliveries "
        "WHERE event_type = $1 AND event_id LIKE $2 ORDER BY id",
        BOOK_WATCH,
        f"watch:{uid}:%",
    )
    found: list[dict[str, JSONValue]] = []
    for row in rows:
        envelope = fast_json_loads(str(row["body"]))
        data = envelope["data"] if isinstance(envelope, dict) else None
        if not isinstance(data, dict):
            raise AssertionError(f"a delivery with no data: {envelope!r}")
        found.append({"event_id": str(row["event_id"]), **data})
    return found


async def _state(db: Database, watch: MarketWatch) -> WatchState:
    return await WatchState.objects.using(db).filter(watch_id=watch.id).first()


async def _endpoint(db: Database, org_id: int) -> None:
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", True),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
    ):
        await create_endpoint(
            org_owner(org_id), RECEIVER, event_types=[BOOK_WATCH], db=db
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


async def _raises[E: Exception](kind: type[E], call: Awaitable[object]) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


def tick_band(instrument: Instrument) -> int:
    """The instrument's bid band width, in ticks."""
    return instrument.band_ticks


def _bid(instrument: Instrument, price: Decimal, until: datetime) -> BidSpec:
    """A resting bid of one standing request capping the watched metric per
    unit at ``price`` (on the grid, at the start of its band)."""
    return BidSpec(
        instrument_id=instrument.id,
        valid_until=until,
        tokens_in=1000,
        max_tokens_out=1000,
        max_price=MaxPrice(((DURATION, price),), None, None, None),
    )


async def _bidder(db: Database, org: Organization, user: User) -> BidPrincipal:
    authority = await member_authority(org.id, user.id, db)
    return BidPrincipal(org.id, user.id, None, authority.roles)


def _line(direction: str, ticks: int, tick: Decimal) -> dict[str, JSONValue]:
    return {
        "ask_crosses": {
            "direction": direction,
            "price": format(price_of(ticks, tick), "f"),
        }
    }


class _RolledBack(Exception):
    """Raised inside a probe's transaction so it is always rolled back."""


TESTER = "user:test"
"""The principal the in-process streams open as (a stream is keyed per
member or key)."""

LEDGER_WAIT_SECONDS = 30.0
"""How long the ledger race waits for its writer to show behind the holder —
a bound on a harness defect only (the race is proven by the lock manager)."""


async def _ledger_write(
    db: Database, watch: MarketWatch, seq: int, *others: MarketWatch
) -> list[WatchNotice]:
    """One transaction writing ``watch``'s notice (and ``others``', in that
    order) through a :class:`NoticeLedger`; the notices, positioned."""
    async with db.transaction():
        ledger = NoticeLedger()
        for each in (watch, *others):
            ledger.add(each, BOOK_WATCH, {"probe": seq}, seq)
        notices = list(ledger.notices)
        await ledger.write(db, datetime.now(UTC))
    return notices


async def ledger_order(
    db: Database, streamed: MarketWatch, orders: MarketWatch
) -> None:
    """The ledger's positions follow COMMIT order (A7 #1): a transaction
    holding an organization's head makes every other writer of that
    organization wait for its COMMIT, so a stream that read up to a position
    never has a lower one appear after it; heads are taken in ascending
    organization order whatever order the notices came in."""
    print("\n== the ledger's order ==")
    locker = Database(DB_URL, max_size=2)
    await locker.connect()
    locks: list[tuple[str, list[int]]] = []

    def watch_heads[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        if "mkt_watch_ledger_heads" in sql and "FOR UPDATE" in sql:
            bound: list[int] = []
            for value in params:
                if isinstance(value, int):
                    bound.append(value)
                elif isinstance(value, list):
                    bound.extend(v for v in value if isinstance(v, int))
            locks.append((sql, bound))
        return execute(sql, params)

    later, earlier = sorted((streamed, orders), key=lambda w: -w.org_id)
    try:
        async with locker.transaction():
            holder = await locker.query_val("SELECT pg_backend_pid()")
            with locker.execute_wrapper(watch_heads):
                held = await _ledger_write(locker, later, 900_001, earlier)
            writer = Writer(
                lambda: _ledger_write(db, streamed, 900_002), db, "second writer"
            )
            overlap = await start_behind(
                locker, holder, [writer], timeout_s=LEDGER_WAIT_SECONDS
            )
        await writer.joined()
    finally:
        await locker.disconnect()
    check(
        "the heads are locked by ONE read in ascending organization order, "
        "whatever order the transaction's notices came in",
        len(locks) == 1
        and '"org_id"' in locks[0][0].split("ORDER BY", 1)[-1]
        and set(locks[0][1]) >= {streamed.org_id, orders.org_id},
        f"{locks} for orgs {later.org_id}, {earlier.org_id}",
    )
    check(
        "a second writer of the organization waits behind the transaction "
        "holding its head (seen in the lock manager)",
        overlap.overlapped,
        overlap.diagnosis,
    )
    mine = next(n for n in held if n.org_id == streamed.org_id)
    second = writer.result
    check(
        "…and takes the next position once that transaction commits: position "
        "order is commit order",
        writer.error is None
        and second is not None
        and [n.position for n in second] == [mine.position + 1],
        f"{writer.error!r} {mine.position} {second!r}",
    )
    stream = open_stream(streamed.org_id, TESTER, mine.position - 1, db)
    try:
        read = [await anext(stream), await anext(stream)]
    finally:
        await stream.aclose()
    check(
        "a stream resumed before them reads both, in that order, the event id "
        "the position",
        [int(str(e.get("id"))) for e in read] == [mine.position, mine.position + 1],
        repr(read),
    )


async def one_seq_twice(
    db: Database, placed: tuple[MarketWatch, WatchState], seq: int, cara: User
) -> None:
    """Two notices of one watch at one book seq (a bid depth recomputed on
    its minute moves no seq, and can fire a watch twice there) are two
    webhooks, each under its own ``watch_seq`` (A7 #3) — the outbox keeps
    the first of an event id, so ids by book seq dropped the second."""
    twice, _ = placed
    async with db.transaction():
        ledger = NoticeLedger()
        for watch_seq in (1, 2):
            payload: dict[str, JSONValue] = {
                "watch": twice.uid,
                "ask_seq": seq,
                "watch_seq": watch_seq,
            }
            deliver(twice, payload, seq, watch_seq, ledger)
        await ledger.write(db, datetime.now(UTC))
    await end_watch(twice.org_id, twice.uid, db, actor=f"user:{cara.id}")
    sent = await _notices(db, twice.uid)
    check(
        "two notices of one watch at one book seq are both sent, each under "
        "watch:<uid>:<watch_seq>",
        [n["event_id"] for n in sent]
        == [f"watch:{twice.uid}:1", f"watch:{twice.uid}:2"],
        repr(sent),
    )


_INDEX_MASKS = (
    "UPDATE mkt_offer_index SET attr_mask = $2, attr_mask_lapsed = $3, "
    "attested_until = $4 WHERE offer_id = $1"
)


async def lapse_and_return(
    db: Database, clock: Clock, instrument: Instrument, offer: Offer, who: Principal
) -> None:
    """A transition no book row carries (A7 #5): the offer's verified claims
    lapse (its index mask narrows at an instant; no ask moves for it), then
    it is attested again. A zdr watch judged against what it last held —
    not a "before" recomputed under today's masks — fires when the offer
    comes back under its line."""
    print("\n== a transition the rows do not carry ==")
    what = parse_what({"zdr": True, **ONLY_GLOBEX})
    required = (await compile_what(what, db)).require_all
    index = await OfferIndex.objects.using(db).filter(offer_id=offer.id).first()
    kept = (index.attr_mask, index.attr_mask_lapsed, index.attested_until)
    full = decode_mask(index.attr_mask) | required
    bare = full & ~required
    await db.execute(_INDEX_MASKS, offer.id, encode_mask(full), encode_mask(bare), None)
    line = await _ticks(db, instrument, offer.id)
    zdr, state = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when=_line("below", line, instrument.tick),
            what=what,
            min_interval_seconds=1,
        ),
        who,
        db,
    )
    check(
        "placed under its line with the offer in view: it holds, and sends "
        "nothing for it",
        state.holds and not await _notices(db, zdr.uid),
        repr(state),
    )
    try:
        await db.execute(
            _INDEX_MASKS, offer.id, encode_mask(full), encode_mask(bare), clock.at
        )
        t_lapsed = clock.to(clock.at + MINUTE)
        await _post(db, offer.id, t_lapsed, "0.00070", "watch-lapse")
        await run_book(db, at=clock.past(t_lapsed))
        check(
            "the claims lapse: the offer leaves the watch's view — no longer "
            "holds, nothing sent",
            not (await _state(db, zdr)).holds and not await _notices(db, zdr.uid),
        )
        await db.execute(
            _INDEX_MASKS, offer.id, encode_mask(full), encode_mask(bare), None
        )
        t_back = clock.to(clock.at + MINUTE)
        await _post(db, offer.id, t_back, "0.00065", "watch-return")
        await run_book(db, at=clock.past(t_back))
    finally:
        await db.execute(_INDEX_MASKS, offer.id, *kept)
    sent = await _notices(db, zdr.uid)
    check(
        "attested again, the ask still under the line: it fires — the entry a "
        "recomputed before-and-after (both under the line) would never see — "
        "fired and holding",
        len(sent) == 1
        and sent[0].get("fired") is True
        and sent[0].get("holds") is True,
        repr(sent),
    )
    await end_watch(zdr.org_id, zdr.uid, db, actor="user:test")


async def full_page(db: Database, streamed: MarketWatch) -> None:
    """A resume more than one page behind reads the next page as soon as the
    first is sent (A7 #7) — never a heartbeat later: with the heartbeat at
    five minutes, every one of PAGE + 1 notices arrives within the harness
    bound."""
    print("\n== a backlog past one page ==")
    fresh = open_stream(streamed.org_id, TESTER, None, db)
    try:
        hello = await anext(fresh)
    finally:
        await fresh.aclose()
    start = int(str(hello.get("data")))
    async with db.transaction():
        ledger = NoticeLedger()
        for n in range(PAGE + 1):
            ledger.add(streamed, BOOK_WATCH, {"probe": n}, n)
        await ledger.write(db, datetime.now(UTC))
    got: list[dict[str, JSONValue]] = []
    with override_setting(HEARTBEAT_SECONDS, 300):
        stream = open_stream(streamed.org_id, TESTER, start, db)
        try:
            for _ in range(PAGE + 1):
                got.append(
                    await asyncio.wait_for(anext(stream), timeout=LEDGER_WAIT_SECONDS)
                )
        except TimeoutError:
            pass
        finally:
            await stream.aclose()
    check(
        "a resume past one page reads the next at once: every notice, in "
        "order, none waiting for a heartbeat",
        [int(str(e.get("id"))) for e in got]
        == list(range(start + 1, start + PAGE + 2)),
        f"{len(got)} of {PAGE + 1} from {start}",
    )


async def _write_notices(
    db: Database, watch: MarketWatch, count: int, at: datetime
) -> int:
    async with db.transaction():
        ledger = NoticeLedger()
        for n in range(count):
            ledger.add(watch, BOOK_WATCH, {"probe": n}, n)
        return await ledger.write(db, at)


async def notice_budget(db: Database, streamed: MarketWatch) -> None:
    """An organization's ledger takes at most its budget a minute (A7 #10):
    the first write past it adds ONE backlog notice in place of the rest,
    later writes that minute add nothing, the next minute takes its budget
    again — and the doctor names the organization."""
    print("\n== the ledger's budget ==")
    head = (
        await WatchLedgerHead.objects.using(db).filter(org_id=streamed.org_id).first()
    )
    before = 0 if head is None else head.position
    # A minute of its own: no earlier write of this run shares its count.
    minute = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(days=1)
    with override_setting(WATCH_NOTICES_PER_MINUTE, 3):
        first = await _write_notices(db, streamed, 5, minute)
        again = await _write_notices(db, streamed, 2, minute + timedelta(seconds=10))
        later = await _write_notices(db, streamed, 2, minute + MINUTE)
        # A step whose instant is the earlier minute commits after the later
        # one: it counts into the later window, never resets to its own.
        behind = await _write_notices(db, streamed, 2, minute)
        # Exactly the budget in a fresh minute, then one more: the marker
        # comes with the write that first goes past it.
        exact = await _write_notices(db, streamed, 3, minute + 2 * MINUTE)
        past = await _write_notices(db, streamed, 1, minute + 2 * MINUTE)
        doctor = await read_watch_ledger(db)
    rows = (
        await WatchNotice.objects.using(db)
        .filter(org_id=streamed.org_id, position__gt=before)
        .order_by("position")
        .all()
    )
    wanted = (
        [BOOK_WATCH] * 3
        + [STREAM_BACKLOG]
        + [BOOK_WATCH] * 2
        + [BOOK_WATCH, STREAM_BACKLOG]
        + [BOOK_WATCH] * 3
        + [STREAM_BACKLOG]
    )
    check(
        "past the budget: three notices and one backlog, then nothing more "
        "that minute; the next minute's two; a late step of the earlier minute "
        "counted into the later window (one kept, the marker); exactly the "
        "budget, then the marker with the one past it — positions unbroken",
        (first, again, later, behind, exact, past) == (4, 0, 2, 2, 3, 1)
        and [r.event for r in rows] == wanted
        and [r.position for r in rows]
        == list(range(before + 1, before + len(wanted) + 1)),
        f"{(first, again, later, behind, exact, past)} "
        f"{[(r.position, r.event) for r in rows]}",
    )
    check(
        "the doctor names the organization that ran past its budget",
        doctor.status is CheckStatus.WARN and doctor.metric_value == "1",
        f"{doctor.status} {doctor.metric_value} {doctor.message}",
    )


async def org_limit_lock(db: Database, instrument: Instrument, who: Principal) -> None:
    """The per-organization watch limit is counted under the organization's
    own lock (A7 #12): placements on two instruments hold different book
    locks, so a placement waits behind a holder of the organization's."""
    print("\n== the organization's limit, under its lock ==")
    locker = Database(DB_URL, max_size=2)
    await locker.connect()
    try:
        async with locker.transaction():
            holder = await locker.query_val("SELECT pg_backend_pid()")
            await locked_key(locker, WATCH_ORG_NS, who.org_id)
            writer = Writer(
                lambda: open_watch(
                    WatchSpec(
                        instrument_id=instrument.id,
                        metric=DURATION,
                        when={"ask_moved": {"bps": 1}},
                        what=parse_what(ONLY_GLOBEX),
                    ),
                    who,
                    db,
                ),
                db,
                "placement",
            )
            overlap = await start_behind(
                locker, holder, [writer], timeout_s=LEDGER_WAIT_SECONDS
            )
        await writer.joined()
    finally:
        await locker.disconnect()
    check(
        "a placement counts the organization's watches behind its lock (seen "
        "waiting in the lock manager), then places",
        overlap.overlapped and writer.error is None and writer.result is not None,
        f"{overlap.diagnosis} {writer.error!r}",
    )
    if writer.result is not None:
        placed, _ = writer.result
        await end_watch(placed.org_id, placed.uid, db, actor="user:test")


async def held_then(
    db: Database, clock: Clock, instrument: Instrument, offer: Offer, who: Principal
) -> None:
    """Two held notices at their due step: a watch ended while its notice
    was held sends nothing; one whose ask came back to what it last notified
    while held still sends at the interval's end — the latest state, as
    held notices always are — fired, its best the ask it came back to."""
    print("\n== held, then ended or come back ==")

    async def hourly() -> MarketWatch:
        placed, _ = await open_watch(
            WatchSpec(
                instrument_id=instrument.id,
                metric=DURATION,
                when={"ask_moved": {"bps": 1}},
                what=parse_what(ONLY_GLOBEX),
                min_interval_seconds=3600,
            ),
            who,
            db,
        )
        return placed

    ended, back = await hourly(), await hourly()
    for price, key in (("0.00064", "held-1"), ("0.00063", "held-2")):
        at = clock.to(clock.at + MINUTE)
        await _post(db, offer.id, at, price, key)
        await run_book(db, at=clock.past(at))
    first = await _state(db, back)
    check(
        "both notified at the first move, then held at the second",
        first.pending
        and (await _state(db, ended)).pending
        and len(await _notices(db, back.uid)) == 1
        and len(await _notices(db, ended.uid)) == 1,
        repr(first),
    )
    await end_watch(ended.org_id, ended.uid, db, actor="user:test")
    check(
        "ending a watch drops its held notice: its state is no longer pending",
        not (await _state(db, ended)).pending,
    )
    returned = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, returned, "0.00064", "held-3")
    await run_book(db, at=clock.past(returned))
    if first.next_allowed_at is None:
        check("a held watch has its interval's end", False, repr(first))
        return
    await run_book(db, at=clock.to(first.next_allowed_at))
    sent = await _notices(db, back.uid)
    last = sent[-1] if sent else {}
    best = last.get("best")
    check(
        "the watch ended while held sends nothing at its due step",
        len(await _notices(db, ended.uid)) == 1,
    )
    check(
        "the watch whose ask came back while held sends at the interval's end: "
        "fired, its best the ask it came back to (holds null for ask_moved)",
        len(sent) == 2
        and last.get("fired") is True
        and last.get("holds") is None
        and isinstance(best, dict)
        and best.get("ticks") == first.ref_ticks,
        repr(last),
    )
    await end_watch(back.org_id, back.uid, db, actor="user:test")


async def quiet_resume(db: Database, streamed: MarketWatch) -> None:
    """A-b3/bL1: an event that carries no notice carries the cursor as its
    SSE ``id``, so a client that saw only ``hello`` resumes from it; and a
    resume from the committed head is never told to resync, even when the
    retention sweep has taken the notice there — the next notice arrives."""
    print("\n== resuming from the head ==")
    fresh = open_stream(streamed.org_id, TESTER, None, db)
    try:
        hello = await anext(fresh)
    finally:
        await fresh.aclose()
    check(
        "hello carries the cursor as its SSE id",
        hello.get("event") == "hello"
        and hello.get("id") is not None
        and hello.get("id") == hello.get("data"),
        repr(hello),
    )
    head = int(str(hello.get("id")))
    # The retention sweep takes the notice at the head (its own delete, the
    # one authority over this append-only table).
    await purge(
        WatchNotice,
        before=datetime.now(UTC) + timedelta(days=1),
        where=Q(org_id=streamed.org_id, position=head),
        db=db,
    )
    resumed = open_stream(streamed.org_id, TESTER, head, db)
    try:
        await _write_notices(db, streamed, 1, datetime.now(UTC))
        after = await asyncio.wait_for(anext(resumed), timeout=LEDGER_WAIT_SECONDS)
    finally:
        await resumed.aclose()
    check(
        "resumed from the head the sweep emptied: no resync, the next notice",
        after.get("event") == BOOK_WATCH and after.get("id") == str(head + 1),
        repr(after),
    )


async def _probe(
    db: Database, clock: Clock, instrument: Instrument, offer: Offer
) -> tuple[WatchRun, int]:
    """Judge the instrument's watches on its book with globex's ask a tenth
    lower and write what they send, in a transaction always rolled back; the
    run and how many statements the judgement and the ledger put on the
    wire."""
    snap = await _snapshot(db, instrument)
    rows = BookRows.from_json(snap.rows)
    info_doc = snap.rows.get("instrument")
    info = InstrumentInfo.from_json(info_doc if isinstance(info_doc, dict) else {})
    ask = rows.asks[offer.id]
    lower = replace(
        ask,
        prices=tuple(
            replace(p, ticks=p.ticks - max(1, p.ticks // 10)) for p in ask.prices
        ),
    )
    moved = BookRows(
        asks={**rows.asks, offer.id: lower}, sizes=rows.sizes, bids=rows.bids
    )
    sent: list[str] = []

    def count[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        sent.append(sql)
        return execute(sql, params)

    run: WatchRun | None = None
    try:
        async with db.transaction():
            ledger = NoticeLedger()
            with db.execute_wrapper(count):
                run = await judge_watches(
                    info,
                    rows,
                    moved,
                    snap.seq,
                    clock.at,
                    db,
                    ask_seq=snap.ask_seq,
                    ledger=ledger,
                    asks_moved=True,
                )
                await ledger.write(db, clock.at)
            raise _RolledBack
    except _RolledBack:
        pass
    if run is None:
        raise AssertionError("the probe judged nothing")
    return run, len(sent)


async def statements_per_step(
    db: Database, clock: Clock, instrument: Instrument, offer: Offer, who: Principal
) -> None:
    """A step's watch writes cost statements per STEP, never per watch
    (A7-b4): ten more webhook watches that fire on the same move add no
    statement (their states are read in one, flipped in two and written in
    one; their notices go out in one emit_many with one enqueue)."""
    print("\n== statements per step, not per watch ==")

    async def firing() -> MarketWatch:
        placed, _ = await open_watch(
            WatchSpec(
                instrument_id=instrument.id,
                metric=DURATION,
                when={"ask_moved": {"bps": 1}},
                what=parse_what(ONLY_GLOBEX),
                min_interval_seconds=1,
            ),
            who,
            db,
        )
        return placed

    placed = [await firing()]
    one, one_count = await _probe(db, clock, instrument, offer)
    placed.extend([await firing() for _ in range(10)])
    eleven, eleven_count = await _probe(db, clock, instrument, offer)
    for watch in placed:
        await end_watch(watch.org_id, watch.uid, db, actor="user:test")
    check(
        "ten more watches firing on one move: ten more notices, not one more statement",
        one.sent >= 1 and eleven.sent == one.sent + 10 and eleven_count == one_count,
        f"sent {one.sent}->{eleven.sent}, statements {one_count}->{eleven_count}",
    )


async def tour(db: Database, clock: Clock) -> None:
    await run_book(db, at=clock.past(await _clock(db)))
    instrument = await _instrument(db)
    tick = instrument.tick
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    offer = await _offer(db, globex)
    await set_spot_policy(globex, offer.id, _spot_policy(), by=None, db=db)
    t1 = clock.past(await _clock(db))
    await _post(db, offer.id, t1, "0.0011", "watch-1")
    await run_book(db, at=clock.past(t1))
    t0 = await _ticks(db, instrument, offer.id)

    initech = await Organization.objects.using(db).filter(slug="initech").first()
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    cara = await User.objects.using(db).filter(username="cara").first()
    cara_stream = f"user:{cara.id}"
    await _endpoint(db, initech.id)
    who = Principal(initech.id, cara.id, None)

    async def place(
        when: dict[str, JSONValue],
        *,
        what: JSONValue = ONLY_GLOBEX,
        metric: str = DURATION,
        interval: int = 60,
    ) -> tuple[MarketWatch, WatchState]:
        """A watch placed as the API does: ``what`` read, then the verb —
        both inside the awaited call, so a refusal of either is caught."""
        return await open_watch(
            WatchSpec(
                instrument_id=instrument.id,
                metric=metric,
                when=when,
                what=parse_what(what),
                min_interval_seconds=interval,
            ),
            who,
            db,
        )

    print("\n== placement ==")
    off = await _raises(
        WatchRefused,
        place(
            {
                "ask_crosses": {
                    "direction": "below",
                    "price": format(price_of(t0, tick) + tick / 2, "f"),
                }
            }
        ),
    )
    check(
        "a line off the grid is refused by name",
        off is not None and "off_grid" in off.errors,
        repr(off),
    )
    sort = await _raises(
        WatchRefused,
        place(_line("below", t0, tick), what={"sort": "price"}),
    )
    check(
        "a what stating sort is refused naming it",
        sort is not None and sort.errors.get("watch") == ["what.sort"],
        repr(sort),
    )
    metric = await _raises(
        WatchRefused,
        place(_line("below", t0, tick), metric="no_such_metric"),
    )
    check(
        "an unknown metric is refused by name",
        metric is not None and metric.errors.get("watch") == ["metric"],
        repr(metric),
    )
    interval = await _raises(WatchRefused, place(_line("below", t0, tick), interval=0))
    check(
        "an interval of 0 is refused by name",
        interval is not None
        and interval.errors.get("watch") == ["min_interval_seconds"],
        repr(interval),
    )
    missing = await _raises(
        WatchNotFound,
        open_watch(
            WatchSpec(
                instrument_id=2_000_000_000,
                metric=DURATION,
                when=_line("below", t0, tick),
            ),
            who,
            db,
        ),
    )
    check("an instrument that does not exist is 404", missing is not None)
    unknown = await _raises(
        PolicyBodyRefused,
        place(_line("below", t0, tick), what={"only": 7}),
    )
    check("a what the routing language refuses is its 400", unknown is not None)

    below, _ = await place(_line("below", t0 - 1, tick))
    above, _ = await place(_line("above", t0 + 1, tick))
    moved, _ = await place({"ask_moved": {"bps": 500}}, interval=HELD_INTERVAL)
    blind, _ = await place(_line("below", t0 - 1, tick), what={"ignore": ["globex"]})
    base = await _state(db, below)
    check(
        "a watch records the best ask now as its baseline, and sends nothing",
        base.ref_ticks == t0
        and base.ref_offer_id == offer.id
        and base.notices == 0
        and not await _notices(db, below.uid),
        repr((base.ref_ticks, t0)),
    )

    print("\n== a crossing ==")
    t2 = clock.to(t1 + MINUTE)
    await _post(db, offer.id, t2, "0.0010", "watch-2")
    await run_book(db, at=clock.past(t2))
    snap = await _snapshot(db, instrument)
    t_1 = await _ticks(db, instrument, offer.id)
    sent = await _notices(db, below.uid)
    check(
        "the below watch is notified once, under watch:<uid>:<watch_seq>",
        len(sent) == 1 and sent[0]["event_id"] == f"watch:{below.uid}:1",
        repr(sent),
    )
    first = sent[0] if sent else {}
    best = first.get("best")
    check(
        "…carrying the book's ask_seq (never its seq), fired, and the best ask exact on the grid",
        first.get("ask_seq") == snap.ask_seq
        and first.get("fired") is True
        and first.get("watch_seq") == 1
        and isinstance(best, dict)
        and best.get("offer_id") == offer.id
        and best.get("ticks") == t_1
        and best.get("provider") == "globex"
        and best.get("price") == format(price_of(t_1, tick), "f"),
        repr(first),
    )
    check(
        "the ask_moved watch past its basis points is notified",
        len(await _notices(db, moved.uid)) == 1,
    )
    check("the above watch is not", not await _notices(db, above.uid))
    check(
        "the watch whose what ignores globex is not", not await _notices(db, blind.uid)
    )
    await one_seq_twice(db, await place({"ask_moved": {"bps": 1}}), snap.seq, cara)
    (listed,) = await watches_json([below], db)
    listed_state = listed.get("state")
    listed_best = listed_state.get("best") if isinstance(listed_state, dict) else None
    check(
        "the watch as its organization reads it: the best it was notified, "
        "naming the provider stored at that notice (no re-read), holding",
        isinstance(listed_best, dict)
        and listed_best.get("provider") == "globex"
        and listed_best.get("ticks") == t_1
        and isinstance(listed_state, dict)
        and listed_state.get("holds") is True,
        repr(listed),
    )
    after = await _state(db, below)
    check(
        "its state: one notice, its reference the ask it named, the next "
        "allowed an interval on",
        after.notices == 1
        and after.ref_ticks == t_1
        and after.last_book_seq == snap.seq
        and after.next_allowed_at
        == clock.at + timedelta(seconds=below.min_interval_seconds),
        repr((after.notices, after.ref_ticks, after.next_allowed_at)),
    )

    print("\n== under the line already, and the interval ==")
    t3 = clock.to(t2 + MINUTE)
    await _post(db, offer.id, t3, "0.00094", "watch-3")
    await run_book(db, at=clock.past(t3))
    check(
        "a further move under the line re-fires no below watch",
        len(await _notices(db, below.uid)) == 1,
    )
    held = await _state(db, moved)
    snap = await _snapshot(db, instrument)
    check(
        "the ask_moved watch fired inside its interval: held, nothing sent",
        held.pending and len(await _notices(db, moved.uid)) == 1,
        repr((held.pending, held.next_allowed_at)),
    )
    check(
        "…and the book's next clock instant is no later than the interval's end",
        snap.next_change_at is not None
        and held.next_allowed_at is not None
        and snap.next_change_at <= held.next_allowed_at,
        repr((snap.next_change_at, held.next_allowed_at)),
    )
    t_2 = await _ticks(db, instrument, offer.id)
    await run_book(db, at=clock.to(held.next_allowed_at))
    sent = await _notices(db, moved.uid)
    last = sent[-1] if sent else {}
    last_best = last.get("best")
    check(
        "stepped at the interval's end with no write: the held notice is sent "
        "with the latest state, fired",
        len(sent) == 2
        and last.get("fired") is True
        and last.get("watch_seq") == 2
        and isinstance(last_best, dict)
        and last_best.get("ticks") == t_2,
        repr(last),
    )
    check("…and is no longer held", not (await _state(db, moved)).pending)

    print("\n== a clock crossing ==")
    rise, _ = await place(_line("above", t_1 + 1, tick))
    t4 = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, t4, "0.0011", "watch-4")
    effective = t4 + NOTICE
    await run_book(db, at=clock.past(t4))
    check(
        "an increase announced for later crosses nothing yet",
        not await _notices(db, rise.uid),
    )
    await run_book(db, at=clock.to(effective))
    crossed = await _notices(db, rise.uid)
    snap = await _snapshot(db, instrument)
    check(
        "at its effective instant the above line is crossed, by the clock step",
        len(crossed) == 1
        and crossed[0].get("ask_seq") == snap.ask_seq
        and snap.at == effective,
        repr(crossed),
    )

    print("\n== ending ==")
    ended = await end_watch(initech.id, below.uid, db, actor=f"user:{cara.id}")
    check(
        "an ended watch records who ended it",
        ended.ended_at is not None and ended.ended_by == f"user:{cara.id}",
    )
    twice = await _raises(
        WatchConflict, end_watch(initech.id, below.uid, db, actor="x")
    )
    check("ending it twice is 409", twice is not None)
    other = await _raises(
        WatchNotFound, end_watch(umbrella.id, above.uid, db, actor="x")
    )
    check("another organization ending it is 404", other is not None)
    t5 = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, t5, "0.00095", "watch-5")
    await run_book(db, at=clock.past(t5))
    check(
        "an ended watch is never notified again",
        len(await _notices(db, below.uid)) == 1,
    )

    print("\n== limits ==")
    live = (
        await MarketWatch.objects.using(db)
        .filter(org_id=initech.id, ended_at__isnull=True)
        .count()
    )
    with override_setting(WATCHES_PER_ORG, live):
        full = await _raises(WatchConflict, place(_line("below", 1, tick)))
    check(
        "past the per-organization limit: 409 watches_per_org",
        full is not None and full.errors.get("watch") == ["watches_per_org"],
        repr(full),
    )
    on_book = (
        await MarketWatch.objects.using(db)
        .filter(instrument_id=instrument.id, ended_at__isnull=True)
        .count()
    )
    with override_setting(WATCHES_PER_INSTRUMENT, on_book):
        crowded = await _raises(WatchConflict, place(_line("below", 1, tick)))
    check(
        "past the per-instrument limit: 409 watches_per_instrument",
        crowded is not None
        and crowded.errors.get("watch") == ["watches_per_instrument"],
        repr(crowded),
    )

    print("\n== the bid side (k = 1) ==")
    uma = await User.objects.using(db).filter(username="uma").first()
    # Umbrella stands in the market (a credit line), so its bid counts
    # toward k in the depth (A9-10: a free organization's never does).
    await set_credit_limit(
        umbrella.id, "USD", Decimal(100), by=None, reason="standing", db=db
    )
    ask_now = await _ticks(db, instrument, offer.id)
    bid_price = price_of(
        (ask_now * 9 // 10) // tick_band(instrument) * tick_band(instrument), tick
    )
    with override_setting(PUBLIC_K, 1):
        spread, _ = await place({"spread": {"kind": "indicative", "bps": 2000}})
        depth, _ = await place(
            {
                "bid_depth": {
                    "kind": "indicative",
                    "from": format(price_of(ask_now // 2, tick), "f"),
                    "quantity": 1,
                }
            }
        )
        # initech's own bid: never part of what initech's watches see.
        await open_bid(
            _bid(instrument, bid_price, clock.at + timedelta(days=1)),
            await _bidder(db, initech, cara),
            db,
        )
        await run_book(db, at=clock.to(minute_of(clock.at) + MINUTE))
        check(
            "the organization's own bid moves neither its spread nor its depth "
            "watch (its own bids never count toward what it is shown)",
            not await _notices(db, spread.uid) and not await _notices(db, depth.uid),
        )
        await open_bid(
            _bid(instrument, bid_price, clock.at + timedelta(days=1)),
            await _bidder(db, umbrella, uma),
            db,
        )
        await run_book(db, at=clock.past(clock.at))
        check(
            "another organization's bid inside the minute moves nothing yet "
            "(the bid side moves on its cadence)",
            not await _notices(db, spread.uid) and not await _notices(db, depth.uid),
        )
        # The first cadence point a full interval after the bid rested: it
        # counts toward k there (A9-10).
        await run_book(db, at=clock.to(minute_of(clock.at) + 2 * MINUTE))
    spread_sent = await _notices(db, spread.uid)
    depth_sent = await _notices(db, depth.uid)
    band = (spread_sent[0].get("bids") if spread_sent else None) or {}
    best_band = band.get("best_band") if isinstance(band, dict) else None
    check(
        "at the cadence point after it rested the spread comes within 20 %: "
        "notified, with the "
        "best band as a depth read shows it",
        len(spread_sent) == 1
        and isinstance(best_band, dict)
        and best_band.get("from") == format(bid_price, "f"),
        repr(spread_sent),
    )
    depth_bids = (depth_sent[0].get("bids") if depth_sent else None) or {}
    check(
        "…and the published depth from half the ask reaches 1: notified",
        len(depth_sent) == 1
        and isinstance(depth_bids, dict)
        and depth_bids.get("depth") == 1,
        repr(depth_sent),
    )

    print("\n== the stream ==")
    own_hook = await _raises(
        WatchRefused,
        open_watch(
            WatchSpec(
                instrument_id=instrument.id, metric=DURATION, when=own_order_body()
            ),
            who,
            db,
        ),
    )
    check(
        "an own_order watch on webhooks is refused by name (book.own_order "
        "reaches them already)",
        own_hook is not None and own_hook.errors.get("watch") == ["when.own_order"],
        repr(own_hook),
    )
    streamed, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 100}},
            what=parse_what(ONLY_GLOBEX),
            min_interval_seconds=1,
            channel=WatchChannel.SSE,
        ),
        who,
        db,
    )
    umbrella_who = Principal(umbrella.id, uma.id, None)
    orders, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when=own_order_body(),
            channel=WatchChannel.SSE,
        ),
        umbrella_who,
        db,
    )
    serving_before = HUB.serving
    with override_setting(HEARTBEAT_SECONDS, 1):
        first = open_stream(initech.id, cara_stream, None, db)
        hello = await anext(first)
        check(
            "a stream opened with no Last-Event-ID starts at the ledger's head: hello",
            hello.get("event") == "hello",
            repr(hello),
        )
        t6 = clock.to(clock.at + MINUTE)
        await _post(db, offer.id, t6, "0.00090", "watch-6")
        await run_book(db, at=clock.past(t6))
        HUB.on_notify(WATCH_STREAM_CHANNEL, str(initech.id))
        one = await anext(first)
        data = one.get("data")
        check(
            "the notice arrives as book.watch, its id the ledger's, carrying the "
            "watch and the book's ask_seq",
            one.get("event") == BOOK_WATCH
            and isinstance(data, dict)
            and data.get("watch") == streamed.uid
            and data.get("ask_seq") == (await _snapshot(db, instrument)).ask_seq,
            repr(one),
        )
        check(
            "…and never on the webhook outbox (its channel is the stream)",
            not await _notices(db, streamed.uid),
        )
        t7 = clock.to(clock.at + MINUTE)
        await _post(db, offer.id, t7, "0.00085", "watch-7")
        await run_book(db, at=clock.past(t7))
        again = open_stream(initech.id, cara_stream, int(str(one["id"])), db)
        resumed = await anext(again)
        check(
            "resumed with Last-Event-ID: the notice after it, none lost",
            resumed.get("event") == BOOK_WATCH
            and int(str(resumed.get("id"))) > int(str(one["id"])),
            repr(resumed),
        )
        superseded = await anext(first)
        check(
            "the same member's older stream is superseded",
            superseded.get("event") == "superseded",
            repr(superseded),
        )
        bystander = open_stream(initech.id, "key:bystander", None, db)
        try:
            await anext(bystander)
            beat = await anext(again)
        finally:
            await bystander.aclose()
        check(
            "another member's or key's stream of the organization supersedes "
            "nothing: the member's stream keeps its heartbeat",
            beat.get("event") == "heartbeat",
            repr(beat),
        )
        stale = open_stream(initech.id, cara_stream, 2**40, db)
        told = await anext(stale)
        check(
            "a Last-Event-ID naming no notice of the organization is told to resync",
            told.get("event") == "resync",
            repr(told),
        )
        with override_setting(MAX_CONNECTIONS, HUB.serving):
            full = None
            try:
                open_stream(umbrella.id, TESTER, None, db)
            except StreamsFull as exc:
                full = exc
        check(
            "past this process's stream capacity: 503 with Retry-After",
            full is not None
            and full.status_code == 503
            and full.headers.get("retry-after") == "1",
            repr(full),
        )
        with override_setting(
            PER_ORG, HUB.per_org.get((database_tag(db), initech.id), 0)
        ):
            capped = None
            try:
                open_stream(initech.id, "key:999999", None, db)
            except StreamsPerOrg as exc:
                capped = exc
            other = open_stream(umbrella.id, TESTER, None, db)
            await other.aclose()
        check(
            "an organization holding its share of this process's streams: a new "
            "member's or key's is 429 (book_stream_org_cap); another "
            "organization's is admitted",
            capped is not None
            and capped.status_code == 429
            and "book_stream_org_cap" in (capped.errors or {}).get("stream", []),
            repr(capped),
        )
        for stream in (first, again, stale):
            await stream.aclose()
        check(
            "every stream closed gives its slot back",
            HUB.serving == serving_before,
            f"{HUB.serving} vs {serving_before}",
        )
        await open_bid(
            _bid(instrument, bid_price, clock.at + timedelta(days=1)),
            await _bidder(db, umbrella, uma),
            db,
        )
        own = (
            await WatchNotice.objects.using(db)
            .filter(org_id=umbrella.id, watch_id=orders.id)
            .all()
        )
        check(
            "an own_order watch: every move of the organization's bids there is a "
            "book.own_order notice on its stream — the earlier bid crossing as the "
            "ask fell under it, and the new bid opening",
            {n.event for n in own} == {BOOK_OWN_ORDER}
            and {n.payload.get("event") for n in own} == {"bid_crossed", "bid_opened"},
            repr([(n.event, n.payload.get("event")) for n in own]),
        )
        never = open_stream(umbrella.id, TESTER, None, db)
        await never.aclose()
        check(
            "a stream closed before it ever started still gives its slot back",
            HUB.serving == serving_before,
        )

    await ledger_order(db, streamed, orders)
    await full_page(db, streamed)
    await quiet_resume(db, streamed)

    print("\n== the routes ==")
    client = TestClient(app)
    for method, path in (
        ("POST", "/api/v1/market-watches"),
        ("GET", "/api/v1/market-watches"),
        ("GET", f"/api/v1/market-watches/{above.uid}"),
        ("DELETE", f"/api/v1/market-watches/{above.uid}"),
    ):
        answer = client.request(method, path, json={} if method == "POST" else None)
        # A write reaches CSRF (403) before authentication; a read is 401.
        refused = 403 if method in ("POST", "DELETE") else 401
        check(
            f"{method} {path.replace(above.uid, '<uid>')} is served, and refuses "
            f"an anonymous caller ({refused})",
            answer.status == refused,
            f"{answer.status} {answer.body[:120]!r}",
        )

    print("\n== the principal ==")
    bea = await User.objects.using(db).filter(username="bea").first()
    key, _raw = await orgs.create_api_key(cara, initech, name="watcher")
    keyed, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 100}},
        ),
        Principal(initech.id, cara.id, key.id),
        db,
    )
    beas, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 100}},
        ),
        Principal(initech.id, bea.id, None),
        db,
    )
    await orgs.revoke_api_key(cara, initech, key.id)
    after_revoke = await MarketWatch.objects.using(db).filter(id=keyed.id).first()
    check(
        "a key revoked: the watch it placed is ended by the platform (key_revoked)",
        after_revoke.ended_at is not None
        and after_revoke.ended_by == "platform:key_revoked",
        f"{after_revoke.ended_at} {after_revoke.ended_by}",
    )
    await orgs.set_roles(cara, initech, bea, (ANALYST_ROLE,))
    still = await MarketWatch.objects.using(db).filter(id=beas.id).first()
    check(
        "bea loses the buyer role: her watch stands (a watch is a read, no "
        "buying permission asked)",
        still.ended_at is None,
        f"{still.ended_by}",
    )
    await orgs.set_org_active(uma, umbrella, False, reason="test")
    umbrellas = await MarketWatch.objects.using(db).filter(org_id=umbrella.id).all()
    check(
        "umbrella taken out of service: every watch of it is ended "
        "(org_out_of_service)",
        umbrellas
        and all(w.ended_by == "platform:org_out_of_service" for w in umbrellas),
        str([(w.uid, w.ended_by) for w in umbrellas]),
    )

    print("\n== the doctor ==")
    held = await read_watch_held_overdue(db)
    ledger = await read_watch_ledger(db)
    principal = await read_watch_principal(db)
    check(
        "no held notice overdue, the ledger within its retention, every live "
        "watch's principal standing",
        held.status is CheckStatus.PASS
        and ledger.status is CheckStatus.PASS
        and principal.status is CheckStatus.PASS,
        f"{held.status} {ledger.status} {principal.status}: {principal.message}",
    )
    missed, _raw = await orgs.create_api_key(cara, initech, name="missed")
    lost, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 1}},
            what=parse_what(ONLY_GLOBEX),
        ),
        Principal(initech.id, cara.id, missed.id),
        db,
    )
    # A revocation whose signal never ran: the key's row changed, nothing
    # settled the watch.
    await db.execute(
        f"UPDATE {ORG_API_KEY_TABLE} SET is_active = false WHERE id = $1", missed.id
    )
    warned = await read_watch_principal(db)
    check(
        "a missed signal: the doctor names the live watch whose principal no "
        "longer stands",
        warned.status is CheckStatus.WARN and warned.metric_value == "1",
        f"{warned.status} {warned.metric_value} {warned.message}",
    )
    t8 = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, t8, "0.00080", "watch-8")
    await run_book(db, at=clock.past(t8))
    backstopped = await MarketWatch.objects.using(db).filter(id=lost.id).first()
    check(
        "the book step, about to notify it, ends it instead (the backstop) — "
        "and sends nothing",
        backstopped.ended_by == "platform:key_revoked"
        and not await _notices(db, lost.uid),
        f"{backstopped.ended_by}",
    )

    print("\n== terms that no longer resolve ==")
    who = Principal(initech.id, cara.id, None)
    doomed, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 1}},
            what=parse_what({"ignore": ["acme"]}),
        ),
        who,
        db,
    )
    sibling, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 1}},
            what=parse_what(ONLY_GLOBEX),
        ),
        who,
        db,
    )
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    await Provider.objects.using(db).filter(id=acme.id).update(slug="acme-renamed")
    before = (await _snapshot(db, instrument)).seq
    t9 = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, t9, "0.00075", "watch-9")
    try:
        await run_book(db, at=clock.past(t9))
    finally:
        await Provider.objects.using(db).filter(id=acme.id).update(slug="acme")
    gone = await MarketWatch.objects.using(db).filter(id=doomed.id).first()
    check(
        "a watch whose what names a provider since renamed is ended by the "
        "platform (terms_unresolvable), notified nothing",
        gone.ended_by == f"platform:{TERMS_UNRESOLVABLE}"
        and not await _notices(db, doomed.uid),
        f"{gone.ended_by}",
    )
    check(
        "…and the step committed: the book moved and every other watch it "
        "fired was notified",
        (await _snapshot(db, instrument)).seq > before
        and len(await _notices(db, sibling.uid)) == 1,
        f"{before} {await _notices(db, sibling.uid)}",
    )
    # A stored when that no longer reads (a grammar or grid change after it
    # was placed): the parse path, not the compile.
    garbled, _ = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 1}},
            what=parse_what(ONLY_GLOBEX),
        ),
        who,
        db,
    )
    await db.execute(
        "UPDATE mkt_market_watches SET when_body = $2 WHERE id = $1",
        garbled.id,
        {"nonsense": {}},
    )
    t10 = clock.to(clock.at + MINUTE)
    await _post(db, offer.id, t10, "0.00074", "watch-10")
    await run_book(db, at=clock.past(t10))
    unread = await MarketWatch.objects.using(db).filter(id=garbled.id).first()
    check(
        "a watch whose stored when no longer reads is ended the same way "
        "(terms_unresolvable), the step committed",
        unread.ended_by == f"platform:{TERMS_UNRESOLVABLE}"
        and not await _notices(db, garbled.uid),
        f"{unread.ended_by}",
    )

    print("\n== an index mask past the registry ==")
    skipped = await open_watch(
        WatchSpec(
            instrument_id=instrument.id,
            metric=DURATION,
            when={"ask_moved": {"bps": 1}},
            what=parse_what(ONLY_GLOBEX),
        ),
        who,
        db,
    )
    kept_index = await OfferIndex.objects.using(db).filter(offer_id=offer.id).first()
    registry = await committed_registry(db)
    beyond = encode_mask(
        decode_mask(kept_index.attr_mask) | (1 << (registry.width + 8))
    )
    await db.execute(
        "UPDATE mkt_offer_index SET attr_mask = $2 WHERE offer_id = $1",
        offer.id,
        beyond,
    )
    try:
        snap = await _snapshot(db, instrument)
        rows = BookRows.from_json(snap.rows)
        info_doc = snap.rows.get("instrument")
        info = InstrumentInfo.from_json(info_doc if isinstance(info_doc, dict) else {})
        # The book as it would move with globex's ask a tick lower: its
        # metric moved, so the watch's group is judged — over globex's index
        # row, which the registry cannot read. (With bids resting, routing
        # refuses the whole step first; the watches must not be what refuses
        # a bid-less one.) Judged in a transaction that is always rolled
        # back: the probe leaves nothing behind.
        ask = rows.asks[offer.id]
        lower = replace(
            ask, prices=tuple(replace(p, ticks=p.ticks - 1) for p in ask.prices)
        )
        moved = BookRows(
            asks={**rows.asks, offer.id: lower}, sizes=rows.sizes, bids=rows.bids
        )
        judged: WatchRun | None = None
        try:
            async with db.transaction():
                judged = await judge_watches(
                    info,
                    rows,
                    moved,
                    snap.seq,
                    clock.at,
                    db,
                    ask_seq=snap.ask_seq,
                    ledger=NoticeLedger(),
                    asks_moved=True,
                )
                raise _RolledBack
        except _RolledBack:
            pass
        doctor_masks = await read_index_masks(db)
    finally:
        await db.execute(
            "UPDATE mkt_offer_index SET attr_mask = $2 WHERE offer_id = $1",
            offer.id,
            kept_index.attr_mask,
        )
    standing = await MarketWatch.objects.using(db).filter(id=skipped[0].id).first()
    check(
        "the index and the registry disagree: judging the watches does not "
        "refuse the step — nothing judged, nothing sent, the watch stands (the "
        "platform's fault, not its)",
        judged is not None
        and judged.sent == 0
        and judged.held == 0
        and standing.ended_at is None
        and not await _notices(db, skipped[0].uid),
        f"{judged} {standing.ended_by}",
    )
    check(
        "…and the doctor fails naming the index rows past the registry",
        doctor_masks.status is CheckStatus.FAIL and doctor_masks.metric_value == "1",
        f"{doctor_masks.status} {doctor_masks.metric_value} {doctor_masks.message}",
    )
    await end_watch(skipped[0].org_id, skipped[0].uid, db, actor="user:test")
    await statements_per_step(db, clock, instrument, offer, who)

    await lapse_and_return(db, clock, instrument, offer, who)
    await notice_budget(db, streamed)
    await org_limit_lock(db, instrument, who)
    await held_then(db, clock, instrument, offer, who)

    print("\n== replay ==")
    for book in await Instrument.objects.using(db).order_by("id").all():
        replay = await verify_replay(book.id, db)
        if not (replay.equal and replay.gapless):
            check(f"book {book.id} rebuilds from its events", False, repr(replay))
            return
    check("watches write no book event: every book rebuilds from its events", True)


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        with override_setting(POLICY_MIN_INTERVAL, 0):
            loop.run_until_complete(tour(db, Clock(datetime(2000, 1, 1, tzinfo=UTC))))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
