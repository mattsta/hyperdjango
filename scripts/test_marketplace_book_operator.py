"""The operator's verbs over the order book against a real database (OB5).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server); the book job runs at the database's clock:

  - **halt** — a halted book refuses a new bid (409 ``book_halted``) and its
    step neither judges nor fills the bid resting on it (a FIRM bid placed
    before the halt stays unjudged and unfilled); halting again answers the
    halt in force; the operator's list shows it halted, by whom and why;
  - **resume** — the halt ends (who, why) and the next step judges and fills
    the resting FIRM bid; resuming again is 409;
  - **cancel any** — an audit write that fails rolls the operator's cancel
    back (the bid still rests); the operator cancels another organization's
    bid (actor
    ``operator:<id>``, its reason), FIRM hold released; the operator's bid
    read narrows by organization and state;
  - **suspend** — ``bids``: every resting bid of the organization cancelled,
    a new one refused (403 ``book_suspended``), lifted: bids open again;
    ``watches``: its live watch ended by the operator, a new one refused;
    lifting what is not suspended is 409;
  - **a suspension the sweep missed** — with the operator's sweep patched
    out (the process died after the suspension committed), the book's next
    step cancels the suspended organization's FIRM bid itself
    (``book_suspended``, by the platform), releases its hold and fills
    nothing;
  - **the layering signal** — globex's three bids left to expire without
    trading are pulled bids, the operator's three cancels of its bids are not
    globex's: the doctor names it with exactly three;
  - **verify and re-fold** — the replay of the book equals its snapshot;
    a re-fold raises the organization's routing generation;
  - **a judgement that raises** — one organization's fold raising a
    platform fault (patched in) skips that group only: the step commits,
    another organization's bid is judged and crossing, the failing one is
    left unjudged with no move and the doctor's ``book_bids_unjudged``
    counts it; the fault gone, the book wakes itself (JUDGE_RETRY) and
    judges it;
  - **every verb has its twin** — each book verb of the API has its portal
    twin or admin action (the routes and the admin's actions read);
  - **audit** — every verb is recorded as activity ``book.<verb>`` with the
    operator as its actor, in the mutation's own transaction; a suspension's
    ends are recorded per instrument (``book.suspend_end``) in each
    instrument's transaction.

Run:  uv run hyper-test marketplace_book_operator

Measured peak RSS: about 450 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable
from datetime import datetime, timedelta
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

from hyperdjango.audit import ActivityEvent  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

# The service's app installs what the book writes through (its outbox).
from services.marketplace.app import (  # noqa: E402
    BUYER_ROLE,
    PUBLISHER_ROLE,
    REPORTER_ROLE,
    app,
    orgs,
)
from services.marketplace.book import (  # noqa: E402
    JUDGE_RETRY,
    firm_hold_ref,
    run_book,
)
from services.marketplace.book_admin import BOOK_ADMIN_ACTIONS  # noqa: E402
from services.marketplace.book_bids import (  # noqa: E402
    BidPrincipal,
    BidSpec,
    cancel_bid,
    open_bid,
)
from services.marketplace.book_checks import (  # noqa: E402
    CHURN_MIN_CANCELS,
    CHURN_RATIO,
    read_bid_churn,
    read_bids_unjudged,
)
from services.marketplace.book_controls import BookHalted, BookSuspended  # noqa: E402
from services.marketplace.book_operator import (  # noqa: E402
    OperatorConflict,
    cancel_any,
    halt,
    instruments,
    lift_org_suspension,
    operator_actor,
    operator_bids,
    refold_org,
    resume,
    suspend_org,
    verify,
)
from services.marketplace.book_terms import (  # noqa: E402
    Principal,
    fold_bid,
    member_authority,
)
from services.marketplace.book_watch import (  # noqa: E402
    WatchSpec,
    open_watch,
    parse_what,
)
from services.marketplace.credit import set_credit_limit  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    BidKind,
    BidStanding,
    BidState,
    BookSuspensionScope,
    CatalogModel,
    CreditHold,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    MarketWatch,
    RestingBid,
    ServiceTier,
    WatchChannel,
)
from services.marketplace.routing import (  # noqa: E402
    ROUTING_WATCH,
    MaskBeyondRegistry,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
USD = "USD"
LIMIT = Decimal("0.6")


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


async def _pass(db: Database) -> None:
    await run_book(db, at=await _now(db))


async def _org(db: Database, slug: str) -> Organization:
    return await Organization.objects.using(db).filter(slug=slug).first()


async def _user(db: Database, username: str) -> User:
    return await User.objects.using(db).filter(username=username).first()


async def _principal(db: Database, org: Organization, username: str) -> BidPrincipal:
    user = await _user(db, username)
    authority = await member_authority(org.id, user.id, db)
    return BidPrincipal(org.id, user.id, None, authority.roles)


async def _capacity(db: Database) -> Instrument:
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
            term_hours=1,
        )
        .first()
    )


def _firm(book: Instrument, until: datetime, seats: int = 1) -> BidSpec:
    return BidSpec(
        instrument_id=book.id,
        valid_until=until,
        kind=BidKind.FIRM,
        seats=seats,
        seat_hour_limit=LIMIT,
    )


def _indicative(book: Instrument, until: datetime) -> BidSpec:
    return BidSpec(
        instrument_id=book.id, valid_until=until, seats=1, seat_hour_limit=LIMIT
    )


async def _state(db: Database, bid: RestingBid) -> BidStanding:
    return await BidStanding.objects.using(db).filter(bid_id=bid.id).first()


async def _raises[E: Exception](kind: type[E], call: Awaitable[object]) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def _verbs(db: Database, operator: int) -> list[str]:
    return [
        e.verb
        for e in await ActivityEvent.objects.using(db)
        .filter(actor_id=operator)
        .order_by("id")
        .all()
        if e.verb.startswith("book.")
    ]


async def run_checks(db: Database) -> None:
    await _pass(db)
    book = await _capacity(db)
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")
    cara = await _principal(db, initech, "cara")
    uma = await _principal(db, umbrella, "uma")
    check("cara buys for initech (the buyer role)", BUYER_ROLE in cara.roles)
    operator = (await _user(db, "admin")).id
    await set_credit_limit(initech.id, USD, Decimal(100), by=None, reason="t", db=db)
    later = (await _now(db)) + timedelta(hours=6)

    print("\n== halt ==")
    waiting, _ = await open_bid(_firm(book, later), cara, db)
    held = await halt(book.id, "maintenance", by=operator, db=db)
    again = await halt(book.id, "twice", by=operator, db=db)
    refused = await _raises(BookHalted, open_bid(_indicative(book, later), cara, db))
    await _pass(db)
    unjudged = await _state(db, waiting)
    listed = {v.instrument.id: v for v in await instruments(db)}
    check(
        "a halted book refuses a new bid (409 book_halted), its step neither "
        "judges nor fills the FIRM bid resting on it, halting again answers "
        "the halt in force, and the operator's list shows who halted it and why",
        refused is not None
        and refused.status_code == 409
        # The operator's reason stays on the ledger: a bidder is not told it.
        and "maintenance" not in str(refused.detail)
        and again.id == held.id
        and unjudged.state is BidState.OPEN
        and unjudged.judged_at is None
        and unjudged.filled == 0
        and listed[book.id].halt is not None
        and listed[book.id].halt.set_by == operator
        and listed[book.id].halt.set_reason == "maintenance",
        f"{refused!r} {unjudged.state} {unjudged.judged_at}",
    )

    print("\n== resume ==")
    ended = await resume(book.id, "done", by=operator, db=db)
    await _pass(db)
    filled = await _state(db, waiting)
    twice = await _raises(
        OperatorConflict, resume(book.id, "again", by=operator, db=db)
    )
    check(
        "resumed (who, why), the next step judges and fills the resting FIRM "
        "bid; resuming again is 409",
        ended.ended_by == operator
        and ended.reason == "done"
        and filled.state is BidState.FILLED
        and twice is not None,
        f"{filled.state} {twice!r}",
    )

    print("\n== cancel any ==")
    theirs, _ = await open_bid(_indicative(book, later), cara, db)

    async def unrecorded(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the activity log refused the write")

    with patch("services.marketplace.book_operator.record_activity", unrecorded):
        unaudited = await _raises(
            RuntimeError, cancel_any(theirs.uid, "abusive", by=operator, db=db)
        )
    still = await BidStanding.objects.using(db).filter(bid_id=theirs.id).first()
    check(
        "an operator's cancel whose audit write fails is rolled back with it: "
        "the bid still rests (never cancelled unaudited)",
        unaudited is not None and still.state is BidState.OPEN,
        f"{unaudited!r} {still.state}",
    )
    cancelled = await cancel_any(theirs.uid, "abusive", by=operator, db=db)
    read = await operator_bids(db, org_id=initech.id, state=BidState.CANCELLED)
    check(
        "the operator cancels initech's bid (actor operator:<id>, its reason); "
        "its bid read narrows by organization and state",
        cancelled.state is BidState.CANCELLED
        and cancelled.actor == operator_actor(operator)
        and cancelled.reason == "abusive"
        and theirs.uid in [r["id"] for r in read]
        and all(r["org_id"] == initech.id for r in read),
        f"{cancelled.state} {cancelled.actor}",
    )

    print("\n== suspend bids ==")
    resting, _ = await open_bid(_indicative(book, later), uma, db)
    done = await suspend_org(
        umbrella.id, BookSuspensionScope.BIDS, "layering", by=operator, db=db
    )
    swept = await _state(db, resting)
    blocked = await _raises(BookSuspended, open_bid(_indicative(book, later), uma, db))
    await lift_org_suspension(
        umbrella.id, BookSuspensionScope.BIDS, "reviewed", by=operator, db=db
    )
    reopened, _ = await open_bid(_indicative(book, later), uma, db)
    check(
        "suspended from bids: umbrella's resting bid cancelled by the operator, "
        "a new one 403 book_suspended; lifted, a bid opens again",
        done.ended == 1
        and swept.state is BidState.CANCELLED
        and swept.actor == operator_actor(operator)
        and blocked is not None
        and blocked.status_code == 403
        and (await _state(db, reopened)).state is BidState.OPEN,
        f"{done.ended} {swept.state} {blocked!r}",
    )

    print("\n== a suspension the sweep missed ==")
    await set_credit_limit(umbrella.id, USD, Decimal(100), by=None, reason="t", db=db)
    missed, _ = await open_bid(_firm(book, later), uma, db)

    async def no_sweep(bids, reasons, db_, *, actor, audit):
        # The process died between the suspension's commit and its sweep.
        return 0

    with patch("services.marketplace.book_operator.cancel_by_platform", no_sweep):
        await suspend_org(
            umbrella.id, BookSuspensionScope.BIDS, "sweep lost", by=operator, db=db
        )
    still = await _state(db, missed)
    await _pass(db)
    stopped = await _state(db, missed)
    hold = (
        await CreditHold.objects.using(db)
        .filter(ref=firm_hold_ref(missed.uid))
        .order_by("-id")
        .first()
    )
    check(
        "a suspension whose sweep never ran: the book's next step cancels the "
        "suspended organization's FIRM bid itself (book_suspended, by the "
        "platform), gives its credit back and fills nothing",
        still.state is BidState.OPEN
        and stopped.state is BidState.CANCELLED
        and stopped.reason == "book_suspended"
        and stopped.actor == "platform"
        and stopped.filled == 0
        and hold is not None
        and hold.valid_until is not None,
        f"{still.state} → {stopped.state} {stopped.reason} {stopped.actor}",
    )
    await lift_org_suspension(
        umbrella.id, BookSuspensionScope.BIDS, "reviewed", by=operator, db=db
    )

    print("\n== suspend watches ==")
    who = Principal(umbrella.id, uma.user_id, None)
    watch_spec = WatchSpec(
        instrument_id=book.id,
        metric="seat_hours",
        when={"ask_moved": {"bps": 1}},
        what=parse_what({"only": ["globex"]}),
        channel=WatchChannel.SSE,
    )
    watch, _ = await open_watch(watch_spec, who, db)
    stopped = await suspend_org(
        umbrella.id, BookSuspensionScope.WATCHES, "stream abuse", by=operator, db=db
    )
    gone = await MarketWatch.objects.using(db).filter(id=watch.id).first()
    no_watch = await _raises(BookSuspended, open_watch(watch_spec, who, db))
    lifted = await lift_org_suspension(
        umbrella.id, BookSuspensionScope.WATCHES, "ok", by=operator, db=db
    )
    not_held = await _raises(
        OperatorConflict,
        lift_org_suspension(
            umbrella.id, BookSuspensionScope.WATCHES, "again", by=operator, db=db
        ),
    )
    check(
        "suspended from watches: umbrella's live watch ended by the operator, a "
        "new one refused; lifted (who, why); lifting again is 409",
        stopped.ended == 1
        and gone.ended_at is not None
        and gone.ended_by == operator_actor(operator)
        and no_watch is not None
        and lifted.ended_by == operator
        and not_held is not None,
        f"{stopped.ended} {gone.ended_by} {no_watch!r}",
    )

    print("\n== the layering signal ==")
    globex = await _org(db, "globex-gpu")
    gil = await _user(db, "gil")
    await orgs.set_roles(
        gil, globex, gil, ("owner", PUBLISHER_ROLE, REPORTER_ROLE, BUYER_ROLE)
    )
    gil_bids = await _principal(db, globex, "gil")
    quiet = BidSpec(
        instrument_id=book.id,
        valid_until=later,
        seats=1,
        seat_hour_limit=Decimal("0.4"),
    )
    expired = [(await open_bid(quiet, gil_bids, db))[0] for _ in range(3)]
    swept = [(await open_bid(quiet, gil_bids, db))[0] for _ in range(3)]
    # Left to expire: their end is behind the database's clock (no wait —
    # the state an hour of real time would leave).
    await db.execute(
        f"UPDATE {BidStanding._meta.table} SET valid_until = "
        "clock_timestamp() - interval '1 minute' WHERE bid_id = ANY($1::bigint[])",
        [bid.id for bid in expired],
    )
    for bid in swept:
        await cancel_any(bid.uid, "cleanup", by=operator, db=db)
    with override_setting(CHURN_MIN_CANCELS, 3), override_setting(CHURN_RATIO, 1):
        churn = await read_bid_churn(db)
    check(
        "layering by expiry is seen: globex's three bids left to expire without "
        "trading are pulled bids, and the operator's three cancels of its bids "
        "are not globex's (named with exactly three)",
        churn.status is CheckStatus.WARN
        and f"org {globex.id}: 3 cancelled, 0 crossed or filled" in churn.detail,
        f"{churn.status} {churn.detail}",
    )

    print("\n== verify and re-fold ==")
    await _pass(db)
    replayed = await verify(book.id, by=operator, db=db)
    before = await ROUTING_WATCH.current(db, umbrella.id)
    await refold_org(umbrella.id, by=operator, db=db)
    after = await ROUTING_WATCH.current(db, umbrella.id)
    check(
        "the replay of the book equals its snapshot; a re-fold raises the "
        "organization's routing generation",
        replayed.gapless and replayed.equal and after > before,
        f"{replayed} {before} {after}",
    )

    print("\n== a judgement that raises ==")
    theirs, _ = await open_bid(_indicative(book, later), uma, db)
    ours, _ = await open_bid(_indicative(book, later), cara, db)

    async def failing(bid, currency, roles, db_):
        # One organization's fold raising a platform fault (the index mask
        # past the registry), every other organization's folding as it does.
        if bid.org_id == umbrella.id:
            raise MaskBeyondRegistry("an index mask past the registry")
        return await fold_bid(bid, currency, roles, db_)

    with patch("services.marketplace.book_judge.fold_bid", failing):
        await _pass(db)
    their_state, our_state = await _state(db, theirs), await _state(db, ours)
    unjudged = await read_bids_unjudged(db)
    check(
        "one organization's judgement raising skips its group only: the step "
        "commits, initech's bid is judged and crossing, umbrella's is left "
        "unjudged (no move) and the doctor counts it",
        our_state.judged_at is not None
        and our_state.crossing
        and their_state.judged_at is None
        and their_state.state is BidState.OPEN
        and "1 resting bid(s) not yet judged" in unjudged.message,
        f"{our_state.judged_at} {our_state.crossing} {their_state.judged_at} "
        f"{unjudged.message}",
    )
    # The skipping step woke the book JUDGE_RETRY later: the book steps then
    # with nothing else moved.
    await run_book(db, at=(await _now(db)) + JUDGE_RETRY + timedelta(seconds=1))
    check(
        "the fault gone, the book wakes itself and judges it",
        (await _state(db, theirs)).judged_at is not None,
    )
    await cancel_bid(umbrella.id, theirs.uid, db, actor="t")
    await cancel_bid(initech.id, ours.uid, db, actor="t")

    print("\n== every verb has its twin ==")
    routes = {(r.method, r.pattern) for r in app.router.routes()}
    twins = {
        # API verb → its portal twin (a member's) or admin action (an operator's)
        ("POST", "/api/v1/book/bids"): ("portal", ("POST", "/portal/bids")),
        ("DELETE", "/api/v1/book/bids/{uid}"): (
            "portal",
            ("POST", "/portal/bids/{uid}/cancel"),
        ),
        ("POST", "/api/v1/market-watches"): ("portal", ("POST", "/portal/watches")),
        ("GET", "/api/v1/credit"): ("portal", ("GET", "/portal/credit")),
        ("POST", "/api/operator/book/{instrument_id:int}/halt"): ("admin", "halt"),
        ("POST", "/api/operator/book/{instrument_id:int}/resume"): ("admin", "resume"),
        ("POST", "/api/operator/book/{instrument_id:int}/verify"): ("admin", "verify"),
        ("POST", "/api/operator/book/bids/{uid}/cancel"): ("admin", "cancel"),
        ("POST", "/api/operator/book/orgs/{org_id:int}/cancel"): (
            "admin",
            "cancel_org",
        ),
        ("POST", "/api/operator/book/orgs/{org_id:int}/suspend"): (
            "admin",
            "suspend_bids",
        ),
        ("POST", "/api/operator/book/orgs/{org_id:int}/lift"): ("admin", "lift"),
        ("POST", "/api/operator/book/orgs/{org_id:int}/refold"): ("admin", "refold"),
    }
    actions = {a.name for held in BOOK_ADMIN_ACTIONS.values() for a in held}
    missing = [
        (verb, twin)
        for verb, (where, twin) in twins.items()
        if verb not in routes
        or (where == "portal" and twin not in routes)
        or (where == "admin" and twin not in actions)
    ]
    check(
        "every book verb of the API has its portal twin (a member's) or admin "
        "action (an operator's), and the watches' suspension its admin action",
        not missing and "suspend_watches" in actions,
        repr(missing),
    )

    print("\n== audit ==")
    verbs = await _verbs(db, operator)
    check(
        "every verb is recorded with the operator as its actor; a suspension "
        "that ended bids or watches records its share on the one instrument "
        "(suspend_end), the one whose sweep was lost records none",
        verbs
        == [
            "book.halt",
            "book.resume",
            "book.cancel",
            "book.suspend",
            "book.suspend_end",
            "book.lift",
            "book.suspend",
            "book.lift",
            "book.suspend",
            "book.suspend_end",
            "book.lift",
            "book.cancel",
            "book.cancel",
            "book.cancel",
            "book.verify",
            "book.refold",
        ],
        repr(verbs),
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
