"""The order book on two clocks: a host whose clock is a day behind, then a
day ahead of the database's, steps the book with the job's own path
(``run_book(db)``, no stated instant).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server), the platform's clock moved with ``shifted_wall_clock``
(the database's never moves). acme publishes a new llama offer in the flex
tier — a new instrument, cold started at the first pass that sees it — and the
platform funds a ten-minute promotion on it, once per skew:

  - **inputs at the platform instant** — each step's ``market_at`` is the
    platform's clock (``utc_now()`` when the step ran), its ``at`` the
    database's (a day the other way); the promotions and contracts the bids
    are judged under (the snapshot's ``eligibility``) are those in force at
    ``market_at`` — the promotion is in force on the book from the moment it
    is published and gone once its window ends, where judged at the lock's
    database clock it would be a day late or a day early;
  - **the job's clock** — the book's ``next_change_at`` is the promotion's end
    on the platform's clock (never a day off it), the job's sleep after the
    pass (``BookRun.wake_in``) lands at or before that end, and a pass once
    the clock has moved past it steps the book for the clock with no write;
    the doctor finds no clock transition overdue;
  - **order and stand-down** — the lock instants only move forward and the
    platform instants never go back; an input step whose inputs were read at
    or before the snapshot's lock instant stands down, as does a clock step
    whose instant has moved on; every book replays from its log.

Run:  uv run hyper-test marketplace_book_clock

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process), as ``test_marketplace_book``.
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock  # noqa: E402
from services.marketplace.book import (  # noqa: E402
    Eligibility,
    eligibility_of,
    load_catalog,
    run_book,
    step_instrument,
    verify_replay,
)
from services.marketplace.book_checks import read_snapshot_age  # noqa: E402
from services.marketplace.book_rows import BookRows  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    PER_MILLION,
    CardSpec,
    MetricPrice,
    OfferSpec,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    BookEventCause,
    BookSnapshot,
    CatalogModel,
    FulfillmentMode,
    Instrument,
    InstrumentClass,
    Listing,
    Modifier,
    ModifierKind,
    Offer,
    Provider,
    ServiceTier,
)
from services.marketplace.promotions import (  # noqa: E402
    ModifierSpec,
    fund_platform_promotion,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

LLAMA = "meta-llama/llama-3.1-70b"
DAY = timedelta(days=1)
WINDOW = timedelta(minutes=10)
MICRO = timedelta(microseconds=1)


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _db_now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _flex_offer(db: Database) -> Offer:
    """acme's llama offer in the flex tier — published now, so its
    instrument is new and cold started by the next pass."""
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    model = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=acme.id)
        .first()
    )
    return await publish_offer(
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


async def _flex_instrument(db: Database) -> Instrument:
    model = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    tier = await ServiceTier.objects.using(db).filter(code="flex").first()
    found = (
        await Instrument.objects.using(db)
        .filter(
            model_id=model.id,
            mode_id=mode.id,
            tier_id=tier.id,
            currency="USD",
            kind=InstrumentClass.RATE,
        )
        .first()
    )
    if found is None:
        raise AssertionError("no instrument for acme's flex llama offer")
    return found


async def _snapshot(db: Database, instrument: Instrument) -> BookSnapshot:
    found = (
        await BookSnapshot.objects.using(db).filter(instrument_id=instrument.id).first()
    )
    if found is None:
        raise AssertionError(f"instrument {instrument.id} has no snapshot")
    return found


async def _promote(db: Database, offer: Offer, code: str) -> Modifier:
    """A ten-minute promotion on ``offer``, from now on the platform's clock."""
    return await fund_platform_promotion(
        ModifierSpec(
            code=code,
            kind=ModifierKind.PERCENT,
            percent_bps=1000,
            offer_id=offer.id,
            valid_until=utc_now() + WINDOW,
        ),
        by=None,
        db=db,
    )


async def _judged_at(db: Database, snap: BookSnapshot, at: datetime) -> Eligibility:
    """What the book's bids would be judged under at ``at``."""
    return await eligibility_of(BookRows.from_json(snap.rows), (), at, db)


async def _one_skew(
    db: Database,
    clock: ShiftedClock,
    offer: Offer,
    code: str,
    ahead: bool,
    last: BookSnapshot | None,
) -> BookSnapshot:
    """One host's skew: a promotion published on it, a pass, then a pass
    once the clock has moved past the promotion's end."""
    side = "ahead of" if ahead else "behind"
    print(f"\n== the platform's clock a day {side} the database's ==")
    promotion = await _promote(db, offer, code)
    before, db_before = utc_now(), await _db_now(db)
    run = await run_book(db)
    db_after = await _db_now(db)
    wake_from = utc_now()
    wake = run.wake_in()
    after = utc_now()
    instrument = await _flex_instrument(db)
    snap = await _snapshot(db, instrument)
    check(
        f"{side}: the step ran at two instants -- market_at on the platform's "
        "clock, at on the database's, a day apart",
        before <= snap.market_at <= after
        and db_before <= snap.at <= db_after
        and abs(snap.at - snap.market_at) > DAY - timedelta(hours=1),
        f"market_at {snap.market_at} at {snap.at}",
    )
    check(
        f"{side}: never behind what the book had (lock instants forward, "
        "platform instants never back)",
        last is None or (snap.at > last.at and snap.market_at >= last.market_at),
        f"{last and (last.at, last.market_at)} -> {(snap.at, snap.market_at)}",
    )
    held = await _judged_at(db, snap, snap.market_at)
    locked = await _judged_at(db, snap, snap.at)
    check(
        f"{side}: the promotion is in force on the book from the moment it is "
        "published -- the bids are judged under the inputs at market_at, not "
        "at the lock's database clock",
        snap.eligibility == held.digest
        and snap.eligibility != locked.digest
        and promotion.valid_from <= snap.market_at < promotion.valid_until,
        f"{snap.eligibility} held {held.digest} locked {locked.digest}",
    )
    check(
        f"{side}: the book's next change is the promotion's end on the "
        "platform's clock, and the job sleeps until it at the latest",
        snap.next_change_at is not None
        and snap.market_at < snap.next_change_at <= promotion.valid_until
        and wake is not None
        and 0 < wake <= (promotion.valid_until - wake_from).total_seconds(),
        f"next {snap.next_change_at} end {promotion.valid_until} wake {wake}",
    )
    age = await read_snapshot_age(db)
    check(
        f"{side}: the doctor finds no clock transition overdue",
        age.status is CheckStatus.PASS,
        age.message,
    )

    catalog = await load_catalog([instrument], db)
    stood = await step_instrument(
        instrument, catalog, BookEventCause.INPUT, snap.at, db
    )
    early = await step_instrument(instrument, catalog, BookEventCause.CLOCK, None, db)
    unchanged = await _snapshot(db, instrument)
    check(
        f"{side}: an input step whose inputs were read at the snapshot's lock "
        "instant stands down, and so does a clock step before the next change",
        stood.events == -1
        and early.events == -1
        and unchanged.seq == snap.seq
        and unchanged.at == snap.at,
        f"{stood} {early}",
    )

    clock.advance_past(promotion.valid_until)
    ended_at = utc_now()
    await run_book(db)
    moved = await _snapshot(db, instrument)
    check(
        f"{side}: past the promotion's end on the platform's clock, the next "
        "pass steps the book for the clock and the promotion is gone from it",
        moved.at > snap.at
        and ended_at <= moved.market_at
        and moved.eligibility != snap.eligibility
        and moved.eligibility == (await _judged_at(db, moved, moved.market_at)).digest,
        f"{moved.at} {moved.market_at} {moved.eligibility}",
    )
    return moved


async def tour(db: Database) -> None:
    with shifted_wall_clock() as clock:
        clock.step_back(DAY)
        offer = await _flex_offer(db)
        behind = await _one_skew(db, clock, offer, "clock-behind", False, None)
        clock.advance(2 * DAY)
        await _one_skew(db, clock, offer, "clock-ahead", True, behind)
        print("\n== replay ==")
        instrument = await _flex_instrument(db)
        replayed = await verify_replay(instrument.id, db, whole=True)
        check(
            "the book stepped on both skews replays from its log",
            replayed.consistent,
            str(replayed),
        )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(tour(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
