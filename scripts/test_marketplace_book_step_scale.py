"""A book step's statements do not grow with the bids it judges (A9-12).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server): the capacity book is given one resting bid per
organization, then ``LARGE`` across the same three organizations, each set judged once, then every bid's
judgement cleared (the operator's resume, :func:`rejudge_all`) and the job's
pass that judges them all again observed statement by statement:

  - **statements** — the pass that judges ``LARGE`` bids sends exactly as
    many statements as the pass that judges three (one per organization —
    what is read per organization is the same in both): each verdict's state is
    written by one set-based statement for all of them, never one per bid,
    and each organization's terms are read once, never per bid;
  - **a size change judges the bids it can move** — a seat taken on the
    deployment judges again the bid crossing an offer there, not the bid
    crossing nothing; a seat freed judges every bid;
  - **the measure** — each pass's time and its time per bid are printed, and
    a third ``LARGE`` pass is profiled into ``logs/profile_book_step.txt``
    (the before/after of a change to the step is read here; nothing is
    asserted on a clock).

Run:  uv run hyper-test marketplace_book_step_scale

Measured peak RSS: about 500 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import cProfile
import io
import os
import pstats
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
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
from services.marketplace.app import (  # noqa: E402
    BUYER_ROLE,
    PUBLISHER_ROLE,
    REPORTER_ROLE,
    orgs,
)
from services.marketplace.book import BOOK_NS, rejudge_all, run_book  # noqa: E402
from services.marketplace.book_bids import (  # noqa: E402
    OPEN_PER_INSTRUMENT,
    OPEN_PER_ORG,
    VERBS_PER_MINUTE,
    BidPrincipal,
    BidSpec,
    open_bid,
)
from services.marketplace.book_operator import cancel_org_bids  # noqa: E402
from services.marketplace.book_rows import BookRows  # noqa: E402
from services.marketplace.book_terms import member_authority  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.models import (  # noqa: E402
    BidStanding,
    BookSnapshot,
    CatalogModel,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    RestingBid,
    ServiceTier,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
USD = "USD"
LARGE = 200
"""The bids the large pass judges (spread over three organizations)."""
PROFILE_OUT = Path(__file__).resolve().parent.parent / "logs" / "profile_book_step.txt"
"""Where a third, profiled pass of ``LARGE`` bids writes its top functions."""
PROFILE_TOP = 30
GENERATIONS_TABLE = "hyper_auth_generations"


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


async def _principal(db: Database, slug: str, username: str) -> BidPrincipal:
    org = await Organization.objects.using(db).filter(slug=slug).first()
    user = await User.objects.using(db).filter(username=username).first()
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


@dataclass(frozen=True, slots=True)
class Measured:
    """One re-judging pass: the bids it judged, its statements, its time."""

    bids: int
    statements: Counter[str]
    seconds: float

    @property
    def sent(self) -> int:
        return self.statements.total()


async def _rejudge_pass(
    db: Database,
    book: Instrument,
    principals: Sequence[BidPrincipal],
    count: int,
    profiler: cProfile.Profile | None = None,
) -> Measured:
    until = (await _now(db)) + timedelta(hours=6)
    for n in range(count):
        spec = BidSpec(
            instrument_id=book.id,
            valid_until=until,
            seats=1,
            # Each organization bids its own limit in both passes, so what a
            # pass reads per organization and offer is the same in both.
            seat_hour_limit=Decimal("0.40") + Decimal(n % len(principals)) / 10,
        )
        await open_bid(spec, principals[n % len(principals)], db)
    await run_book(db, at=await _now(db))
    async with db.transaction():
        await locked_key(db, BOOK_NS, book.id)
        await rejudge_all(book.id, db)
    sent: list[str] = []

    def observe[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        # A generation recheck is paced by the clock (its board's interval),
        # never by the work: a longer pass may make one more.
        if GENERATIONS_TABLE not in sql:
            sent.append(sql)
        return execute(sql, params)

    at = await _now(db)
    start = perf_counter()
    with db.execute_wrapper(observe):
        if profiler is not None:
            profiler.enable()
        await run_book(db, at=at)
        if profiler is not None:
            profiler.disable()
    seconds = perf_counter() - start
    unjudged = await (
        BidStanding.objects.using(db)
        .filter(instrument_id=book.id, judged_at__isnull=True)
        .count()
    )
    if unjudged:
        raise AssertionError(f"{unjudged} bids left unjudged by the measured pass")
    for principal in principals:
        await cancel_org_bids(principal.org_id, "measured", by=1, db=db)
    return Measured(count, Counter(sent), seconds)


async def run_checks(db: Database) -> None:
    await run_book(db, at=await _now(db))
    book = await _capacity(db)
    globex = await Organization.objects.using(db).filter(slug="globex-gpu").first()
    gil = await User.objects.using(db).filter(username="gil").first()
    await orgs.set_roles(
        gil, globex, gil, ("owner", PUBLISHER_ROLE, REPORTER_ROLE, BUYER_ROLE)
    )
    principals = [
        await _principal(db, "initech", "cara"),
        await _principal(db, "umbrella", "uma"),
        await _principal(db, "globex-gpu", "gil"),
    ]
    with (
        override_setting(OPEN_PER_ORG, 10_000),
        override_setting(OPEN_PER_INSTRUMENT, 10_000),
        override_setting(VERBS_PER_MINUTE, 100_000),
    ):
        # One bid per organization, then LARGE across the same organizations:
        # what is read per organization is the same in both passes.
        one = await _rejudge_pass(db, book, principals, len(principals))
        many = await _rejudge_pass(db, book, principals, LARGE)
        profiler = cProfile.Profile()
        await _rejudge_pass(db, book, principals, LARGE, profiler)
        await sizes_narrow(db, book, principals)
    text = io.StringIO()
    pstats.Stats(profiler, stream=text).sort_stats("tottime").print_stats(PROFILE_TOP)
    PROFILE_OUT.write_text(text.getvalue())
    print(f"  profile of a {LARGE}-bid pass: {PROFILE_OUT}")
    for m in (one, many):
        print(
            f"  measure: {m.bids} bid(s) judged — {m.sent} statements, "
            f"{m.seconds * 1e3:.1f} ms ({m.seconds * 1e6 / m.bids:.0f} µs per bid)"
        )
    check(
        f"a pass judging {LARGE} bids sends as many statements as one judging "
        "one bid per organization (each verdict's state written set-based, "
        "each organization's terms read once)",
        many.sent == one.sent,
        f"{one.bids} bids: {one.sent}, {LARGE} bids: {many.sent}; grew: "
        + "; ".join(
            f"{many.statements[sql] - one.statements[sql]}× {sql[:160]}"
            for sql in sorted(many.statements, key=lambda q: -many.statements[q])
            if many.statements[sql] > one.statements[sql]
        ),
    )


async def _judged_at(db: Database, bid: RestingBid) -> datetime | None:
    state = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    return state.judged_at


async def sizes_narrow(
    db: Database, book: Instrument, principals: Sequence[BidPrincipal]
) -> None:
    print("\n== a size change judges the bids it can move ==")
    cara, uma, gil = principals
    until = (await _now(db)) + timedelta(hours=6)
    crossing, _ = await open_bid(
        BidSpec(
            instrument_id=book.id,
            valid_until=until,
            seats=1,
            seat_hour_limit=Decimal("0.9"),
        ),
        cara,
        db,
    )
    below, _ = await open_bid(
        BidSpec(
            instrument_id=book.id,
            valid_until=until,
            seats=1,
            seat_hour_limit=Decimal("0.01"),
        ),
        uma,
        db,
    )
    await run_book(db, at=await _now(db))
    snapshot = (
        await BookSnapshot.objects.using(db).filter(instrument_id=book.id).first()
    )
    rows = BookRows.from_json(snapshot.rows)
    ((deployment, size),) = rows.sizes.items()
    offer_id = next(
        a.offer_id for a in rows.asks.values() if a.deployment_id == deployment
    )
    crossed_at, below_at = await _judged_at(db, crossing), await _judged_at(db, below)
    taken = await reserve(
        ReservationOrder(MISTRAL, "standard", offer_id, 1, 1),
        org_id=gil.org_id,
        user_id=None,
        db=db,
    )
    await run_book(db, at=await _now(db))
    after_take = (
        await BookSnapshot.objects.using(db).filter(instrument_id=book.id).first()
    )
    check(
        "a seat taken on the deployment: the bid crossing an offer there is "
        "judged again, the bid crossing nothing is not (it stands as judged)",
        BookRows.from_json(after_take.rows).sizes[deployment].free == size.free - 1
        and (await _judged_at(db, crossing)) != crossed_at
        and (await _judged_at(db, below)) == below_at,
        f"free {size.free} → {BookRows.from_json(after_take.rows).sizes[deployment].free}",
    )
    below_at = await _judged_at(db, below)
    await cancel_reservation(
        taken.reservation.uid, org_id=gil.org_id, by=None, reason="measured", db=db
    )
    await run_book(db, at=await _now(db))
    check(
        "the seat freed: every bid is judged again (any may cross now)",
        (await _judged_at(db, below)) != below_at,
    )
    for principal in principals:
        await cancel_org_bids(principal.org_id, "measured", by=1, db=db)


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
