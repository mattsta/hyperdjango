"""A reservation's terms: when it starts, at what price, and what a cancel keeps (CR1a).

Against one database the runner provisions and ``hyper setup`` seeds, in
this process (no server), on globex's reserved mistral offer:

  - **the start is the database's clock at the lock** — a reservation that
    waits behind a transaction holding the deployment's capacity lock (seen
    behind it in the lock manager) starts after the last instant that holder
    read, never at a clock read before it waited;
  - **an asserted price** — asserting the seat-hour price in force buys;
    asserting any other is 409 ``PriceMoved`` and nothing is bought (no
    reservation, no seat, no line);
  - **the first hour is kept** — a ten-hour reservation cancelled at once is
    billed exactly a tenth of its bill (the reversal gives back the nine
    hours after the first); a one-hour reservation cancelled at once gives
    back nothing and writes no reversal;
  - **the kept hours are the purchase's terms** (A8-M4) — bought with none
    kept, a cancel gives back all but the instant it ran; bought with an
    hour kept, the hour stays kept after the setting changes;
  - **an asserted price, exactly** (A8-M3) — a card priced per three hours
    prices a seat-hour at 1/3, stated as that fraction; a bill above seats ×
    hours × the asserted price is past what the buyer agreed to;
  - **several on one offer** (CR1b) — an organization holds two
    reservations on one offer at once; what it holds there is their seats
    summed, and that is the admission's in-flight limit on the offer;
    cancelling one leaves the other's seats.

Run:  uv run hyper-test marketplace_reservation_terms

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then one small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_race import Writer, start_behind  # noqa: E402
from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import pricing_context, total  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from services.marketplace.capacity import (  # noqa: E402
    CAPACITY_LOCK,
    NONREFUNDABLE_HOURS,
    PriceMoved,
    ReservationOrder,
    ReservationView,
    billed_within,
    cancel_reservation,
    per_seat_hour,
    price_text,
    reserve,
)
from services.marketplace.models import (  # noqa: E402
    FulfillmentMode,
    LedgerAccount,
    LedgerSide,
    Offer,
    Reservation,
    ReservationEntry,
    ReservedSeat,
)
from services.marketplace.observability import QuotaLimit  # noqa: E402
from services.marketplace.quotas import (  # noqa: E402
    BucketSource,
    Sale,
    buckets_for,
    pool_of,
    reservations_in_force,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"

LOCK_WAIT_SECONDS = 30.0
"""How long the race waits for the reservation to show behind the holder —
a bound on a harness defect only (the race is proven by the lock manager)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP,
            seed=SEED,
            drop=True,
            env={**os.environ, "HYPER_DATABASE_URL": DB_URL},
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def _receivable(rows: list[ReservationEntry], org_id: int) -> Decimal:
    """What ``rows`` leave on ``org_id``'s receivable (debits less credits)."""
    return total(
        row.amount
        if row.side is LedgerSide.DEBIT
        else pricing_context().minus(row.amount)
        for row in rows
        if row.account is LedgerAccount.CUSTOMER_RECEIVABLE
        and row.party_org_id == org_id
    )


async def _lines(db: Database, view: ReservationView) -> list[ReservationEntry]:
    return (
        await ReservationEntry.objects.using(db)
        .filter(reservation_id=view.reservation.id)
        .all()
    )


async def run_checks() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        reserved = (
            await FulfillmentMode.objects.using(db).filter(code="reserved").first()
        )
        offer = (
            await Offer.objects.using(db)
            .filter(mode_id=reserved.id, deployment_id__isnull=False)
            .first()
        )
        check(
            "the seed's organizations and globex's reserved offer are there",
            None not in (umbrella, initech, offer),
        )

        print("\n== the start is the database's clock at the lock ==")
        locker = Database(DB_URL, max_size=2)
        await locker.connect()
        last_read: datetime | None = None
        try:
            async with locker.transaction():
                holder = await locker.query_val("SELECT pg_backend_pid()")
                await locked_key(locker, CAPACITY_LOCK, offer.deployment_id)
                writer = Writer(
                    lambda: reserve(
                        ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
                        org_id=initech.id,
                        user_id=None,
                        db=db,
                    ),
                    db,
                    "reservation",
                )
                overlap = await start_behind(
                    locker, holder, [writer], timeout_s=LOCK_WAIT_SECONDS
                )
                # The last instant this holder reads before it lets go.
                last_read = await locker.query_val("SELECT clock_timestamp()")
            await writer.joined()
        finally:
            await locker.disconnect()
        waited = writer.result
        check(
            "a reservation waits behind a holder of the deployment's capacity "
            "lock (seen in the lock manager)",
            overlap.overlapped,
            overlap.diagnosis,
        )
        check(
            "…and starts after the last instant that holder read: its term "
            "begins at the lock's grant, on the database's clock",
            writer.error is None
            and waited is not None
            and last_read is not None
            and waited.reservation.valid_from > last_read,
            f"{writer.error!r} {None if waited is None else waited.reservation.valid_from} "
            f"vs {last_read}",
        )
        if waited is None:
            return
        await cancel_reservation(
            waited.reservation.uid, org_id=initech.id, by=None, reason="t", db=db
        )

        print("\n== an asserted price ==")
        waited_lines = await _lines(db, waited)
        bill = [r for r in waited_lines if r.reverses_id is None]
        # One seat for one hour: the seat-hour price is the receivable billed.
        price = _receivable(bill, initech.id)
        before = await Reservation.objects.using(db).count()
        seats_before = await ReservedSeat.objects.using(db).count()
        moved: PriceMoved | None = None
        try:
            await reserve(
                ReservationOrder(
                    MISTRAL,
                    "standard",
                    offer.id,
                    1,
                    1,
                    seat_hour_price=Fraction(price + Decimal("0.01")),
                ),
                org_id=umbrella.id,
                user_id=None,
                db=db,
            )
        except PriceMoved as exc:
            moved = exc
        check(
            "asserting another seat-hour price than the one in force is "
            "PriceMoved (409), and nothing is bought",
            moved is not None
            and await Reservation.objects.using(db).count() == before
            and await ReservedSeat.objects.using(db).count() == seats_before,
            repr(moved),
        )
        bought = await reserve(
            ReservationOrder(
                MISTRAL, "standard", offer.id, 1, 10, seat_hour_price=Fraction(price)
            ),
            org_id=umbrella.id,
            user_id=None,
            db=db,
        )
        check(
            "asserting the price in force buys, at that price",
            _receivable(await _lines(db, bought), umbrella.id) == price * 10,
        )

        print("\n== the first hour is kept ==")
        await cancel_reservation(
            bought.reservation.uid, org_id=umbrella.id, by=None, reason="t", db=db
        )
        rows = await _lines(db, bought)
        billed = _receivable(rows, umbrella.id)
        check(
            "a ten-hour reservation cancelled at once is billed its first hour: "
            "a tenth of its bill, exactly",
            billed == price and len([r for r in rows if r.reverses_id]) > 0,
            f"billed {billed} of {price * 10}",
        )
        short = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
            org_id=umbrella.id,
            user_id=None,
            db=db,
        )
        await cancel_reservation(
            short.reservation.uid, org_id=umbrella.id, by=None, reason="t", db=db
        )
        short_rows = await _lines(db, short)
        check(
            "a one-hour reservation cancelled at once gives nothing back: no "
            "reversal, billed its hour",
            not [r for r in short_rows if r.reverses_id]
            and _receivable(short_rows, umbrella.id) == price,
            f"{[(r.side, r.amount, r.reverses_id) for r in short_rows]}",
        )

        print("\n== the kept hours are the purchase's terms ==")
        with override_setting(NONREFUNDABLE_HOURS, 0):
            none_kept = await reserve(
                ReservationOrder(MISTRAL, "standard", offer.id, 1, 10),
                org_id=umbrella.id,
                user_id=None,
                db=db,
            )
            await cancel_reservation(
                none_kept.reservation.uid,
                org_id=umbrella.id,
                by=None,
                reason="t",
                db=db,
            )
        none_billed = _receivable(await _lines(db, none_kept), umbrella.id)
        check(
            "bought with no hours kept, a cancel at once gives back all but the "
            "instant it ran",
            none_kept.reservation.non_refundable_until
            == none_kept.reservation.valid_from
            and Decimal(0) <= none_billed < price,
            f"billed {none_billed} of {price * 10}",
        )
        kept = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, 1, 10),
            org_id=umbrella.id,
            user_id=None,
            db=db,
        )
        with override_setting(NONREFUNDABLE_HOURS, 0):
            await cancel_reservation(
                kept.reservation.uid, org_id=umbrella.id, by=None, reason="t", db=db
            )
        check(
            "bought with an hour kept and cancelled after the setting changed: "
            "the hour it was bought with is kept",
            _receivable(await _lines(db, kept), umbrella.id) == price,
        )

        print("\n== an asserted price, exactly ==")
        third = per_seat_hour(Decimal(1), Decimal(3), "h")
        check(
            "a card priced 1 per 3 h prices a seat-hour at exactly 1/3 — a price "
            "no decimal asserts, stated as the fraction it is",
            third == Fraction(1, 3) and price_text(third) == "1/3",
        )
        check(
            "a bill above seats × hours × the asserted price (a card's minimum or "
            "increment) is past what the buyer agreed to; at it, within",
            not billed_within(Fraction(3, 2), 1, 1, Fraction(1))
            and billed_within(Fraction(3, 2), 1, 3, Fraction(1, 2)),
        )

        print("\n== several on one offer ==")
        first = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, 1, 2),
            org_id=initech.id,
            user_id=None,
            db=db,
        )
        second = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, 2, 3),
            org_id=initech.id,
            user_id=None,
            db=db,
        )
        now = await db.query_val("SELECT clock_timestamp()")
        holding = (await reservations_in_force(initech.id, [offer.id], now, db)).get(
            offer.id
        )
        pool = await pool_of(reserved, db)
        buckets = await buckets_for(
            Sale(initech.id, None, pool, offer.listing_id, offer.id, holding), now, db
        )
        reservation_bucket = next(
            (b for b in buckets if b.source is BucketSource.RESERVATION), None
        )
        check(
            "an organization holds two reservations on one offer at once — "
            "their seats summed (3), and that is what may be in flight there",
            holding is not None
            and holding.seats == 3
            and holding.reservation_ids == (first.reservation.id, second.reservation.id)
            and reservation_bucket is not None
            and reservation_bucket.limits == ((QuotaLimit.MAX_IN_FLIGHT, 3),),
            f"{holding} {reservation_bucket}",
        )
        await cancel_reservation(
            first.reservation.uid, org_id=initech.id, by=None, reason="t", db=db
        )
        later = await db.query_val("SELECT clock_timestamp()")
        left = (await reservations_in_force(initech.id, [offer.id], later, db)).get(
            offer.id
        )
        check(
            "cancelling one leaves the other: its seats alone",
            left is not None
            and left.seats == 2
            and left.reservation_ids == (second.reservation.id,),
            repr(left),
        )
        await cancel_reservation(
            second.reservation.uid, org_id=initech.id, by=None, reason="t", db=db
        )
    finally:
        await db.disconnect()


def main() -> bool:
    check("the database is set up and seeded", _seed())
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
