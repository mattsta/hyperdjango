"""A windowed override at RATING time, on a date its window's exception
changed.

A card's override row under a predicate that names a window applies only
while that window is open. A provider's dated exception (``WindowDay``)
changes what its window does on one date — a holiday closes the peak. The
quote honours it (the operations e2e); this proves the RATER does: the
windows a rating asks about are read with their dated exception on the date
the request was priced at (``rating.dated_for_rating``).

Against one database the runner provisions and ``hyper setup`` seeds, in
this process (no server), with the platform's wall clock moved:

  - acme publishes a priority llama offer: one card at 0.10 / 0.20 per
    million in / out, and an override pricing output at 0.05 under a
    predicate that names its ``ny-peak`` window (weekdays 09:00–17:00 New
    York);
  - acme closes ``ny-peak`` on a weekday three days ahead and opens
    ``ny-off-peak`` all that day (the pair together, as the seed's
    peak / off-peak offer requires);
  - at that holiday's noon initech buys a million in and out, the trailer
    is taken and the request rated: the override does NOT apply — output at
    0.20, 0.30 owed in all, every line priced by the card's base rows;
  - at the next weekday's noon the same sale is rated with the override:
    output at 0.05, 0.15 owed, the output line priced by the override row.

Run:  uv run hyper-test marketplace_window_day_rating

Measured peak RSS: about 420 MB in the run JSON (one ``hyper setup``
subprocess, then one small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import total  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock  # noqa: E402
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from services.marketplace.accept import RequestOrder, accept_request  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    DaySpec,
    OfferSpec,
    OverrideSpec,
    day_span,
    publish_offer,
    set_window_days,
)
from services.marketplace.models import (  # noqa: E402
    DayKind,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    Listing,
    PricingWindow,
    Provider,
    RateCardPrice,
    UsageSource,
)
from services.marketplace.policy import PredicateSpec, create_predicate  # noqa: E402
from services.marketplace.rating import rate_request  # noqa: E402
from services.marketplace.seed import LLAMA, NEW_YORK, token_prices  # noqa: E402
from services.marketplace.traffic import UsageReport, ingest_usage  # noqa: E402
from services.marketplace.window_days import local_date_of  # noqa: E402

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# The verbs run in this process announce through the webhook outbox; the
# delivery queue is never started — nothing here reads a receiver.
install_webhooks(
    JobQueue(Database(DB_URL), name="marketplace.webhooks.window_day_rating")
)

MILLION = 1_000_000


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


def _weekday_ahead(today: date, days_ahead: int) -> date:
    """The first Monday–Friday at least ``days_ahead`` days after ``today``."""
    day = today + timedelta(days=days_ahead)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _noon(day: date) -> datetime:
    return datetime.combine(day, time(12), tzinfo=ZoneInfo(NEW_YORK))


async def _no_enqueue(_request_id: int) -> None:
    """The rating is run here, by the test, not enqueued."""


async def _sale(db: Database, clock: ShiftedClock, at: datetime, org_id: int) -> int:
    """Initech's priority llama sale at ``at``: accepted, its trailer taken
    (a million in and out) and rated. Its request id."""
    clock.advance_past(at)
    accepted = await accept_request(
        RequestOrder(LLAMA, "realtime", "priority", MILLION, MILLION, ("acme",)),
        org_id=org_id,
        user_id=None,
        key_id=None,
        db=db,
    )
    await ingest_usage(
        accepted.request.uid,
        UsageReport(
            UsageSource.STREAM_TRAILER, {"tokens_in": MILLION, "tokens_out": MILLION}
        ),
        enqueue_rating=_no_enqueue,
        db=db,
    )
    await rate_request(accepted.request.id, db=db)
    return accepted.request.id


async def _owed(db: Database, request_id: int) -> tuple[Decimal, set[int]]:
    """What the customer owes for ``request_id`` and the price rows its lines
    were priced by."""
    lines = (
        await LedgerEntry.objects.using(db)
        .filter(request_id=request_id, account=LedgerAccount.CUSTOMER_RECEIVABLE)
        .all()
    )
    owed = total(
        line.amount for line in lines if line.side is LedgerSide.DEBIT
    ) - total(line.amount for line in lines if line.side is LedgerSide.CREDIT)
    return owed, {line.rate_card_price_id for line in lines}


async def run_checks() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        windows = {
            w.name: w
            for w in await PricingWindow.objects.using(db)
            .filter(provider_id=acme.id)
            .all()
        }
        peak, off = windows["ny-peak"], windows["ny-off-peak"]
        listing = (
            await Listing.objects.using(db)
            .filter(provider_id=acme.id)
            .order_by("id")
            .first()
        )

        print("\n== an offer whose output is cheaper while the peak window is open ==")
        predicate = await create_predicate(
            PredicateSpec(code="acme-peak-hours", window_id=peak.id),
            owner_provider_id=acme.id,
            window_owner_id=acme.id,
            db=db,
        )
        offer = await publish_offer(
            acme,
            OfferSpec(
                listing_id=listing.id,
                mode="realtime",
                tier="priority",
                cards=(
                    CardSpec(
                        "base",
                        "USD",
                        token_prices("0.10", "0.20"),
                        overrides=(
                            OverrideSpec(predicate.id, "tokens_out", Decimal("0.05")),
                        ),
                    ),
                ),
            ),
            by=None,
            db=db,
        )
        override_rows = {
            row.id
            for row in await RateCardPrice.objects.using(db)
            .filter(predicate_id=predicate.id)
            .all()
        }
        check(
            "the offer is published with its one override row",
            offer.id > 0 and len(override_rows) == 1,
            f"{offer} {override_rows}",
        )

        today = local_date_of(NEW_YORK, utc_now())
        holiday = _weekday_ahead(today, 3)
        after = _weekday_ahead(holiday, 1)
        await set_window_days(
            acme,
            holiday,
            (
                DaySpec(peak.id, DayKind.CLOSED),
                DaySpec(off.id, DayKind.REPLACE, (day_span("00:00", "24:00"),)),
            ),
            by=None,
            db=db,
        )

        with shifted_wall_clock() as clock:
            print(f"\n== the holiday ({holiday}): the peak is closed ==")
            closed_day = await _sale(db, clock, _noon(holiday), initech.id)
            owed, rows = await _owed(db, closed_day)
            check(
                "rated at the holiday's noon, the override does not apply: 0.10 "
                "in + 0.20 out owed, no line priced by the override row",
                owed == Decimal("0.30") and not rows & override_rows,
                f"owed {owed} rows {rows}",
            )
            print(f"\n== the next weekday ({after}): the peak is open ==")
            open_day = await _sale(db, clock, _noon(after), initech.id)
            owed, rows = await _owed(db, open_day)
            check(
                "rated at the next weekday's noon, the override applies: 0.10 in "
                "+ 0.05 out owed, the output line priced by the override row",
                owed == Decimal("0.15") and bool(rows & override_rows),
                f"owed {owed} rows {rows}",
            )
    finally:
        await db.disconnect()


def main() -> bool:
    check("the database is set up and seeded", _seed())
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
