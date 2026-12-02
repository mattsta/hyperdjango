"""A settlement period whose books hold a cancelled reservation's reversal.

``capacity.cancel_reservation`` gives back the unused share of a
reservation's term after its first hour: every line of its bill reversed
at that share, posted in
the period open at the cancel (``ReservationEntry.reverses_id`` naming the
line each one reverses). The close issues every party's statement from the
period's lines — so a reversal must reach the customer's invoice, the
provider's settlement and the platform's book exactly as the lines say.

Against one database the runner provisions and ``hyper setup`` seeds, in
this process (no server):

  - umbrella reserves 2 seats × 10 hours on globex's reserved mistral offer
    and cancels it at once; initech reserves 1 seat × 2 hours and keeps it;
  - the cancelled reservation's reversal is in the period: one reversing
    line per line of its bill, each naming the line it reverses, the sides
    of its bill equal, and it is billed its first hour (kept whatever
    happens) — a tenth of the ten-hour bill, exactly;
  - past the period's end and every report deadline (the platform's wall
    clock moved in this process), the usage is made final and the period
    closes;
  - the close reconciles (``settlement.reconcile``: the statements are the
    lines recomputed, the parties sum to zero);
  - umbrella's invoice states its reservation at the reservation's net
    receivable — the bill less the reversal — and counts one reservation;
    initech's states its whole bill; globex's settlement states both
    reservations' net payable; the platform's book their net take.

Run:  uv run hyper-test marketplace_reservation_close

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then one small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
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
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import pricing_context, total  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.models import (  # noqa: E402
    FulfillmentMode,
    LedgerAccount,
    LedgerSide,
    Offer,
    Provider,
    RequestSnapshot,
    ReservationEntry,
    SettlementPeriod,
    Statement,
    StatementLine,
    StatementSource,
    StatementView,
)
from services.marketplace.periods import period_end, period_of  # noqa: E402
from services.marketplace.reports import finalize_due_usage  # noqa: E402
from services.marketplace.settlement import close_period, reconcile  # noqa: E402

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
USD = "USD"

# The close announces every statement to its party (`statement.issued`); the
# verbs run in this process, so the webhooks are installed here.
install_webhooks(
    JobQueue(Database(DB_URL), name="marketplace.webhooks.reservation_close")
)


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


def _net(
    rows: list[ReservationEntry], account: LedgerAccount, party: int | None
) -> Decimal:
    """What ``rows`` leave on ``account`` for ``party``, in the direction the
    account grows (a receivable by its debits, the rest by their credits)."""
    debit_normal = account is LedgerAccount.CUSTOMER_RECEIVABLE
    return total(
        row.amount
        if (row.side is LedgerSide.DEBIT) == debit_normal
        else pricing_context().minus(row.amount)
        for row in rows
        if row.account is account and row.party_org_id == party
    )


def _stated(lines: list[StatementLine]) -> Decimal:
    """A statement's reservation lines, memos aside."""
    return total(
        line.amount
        for line in lines
        if line.source is StatementSource.RESERVATION and not line.memo
    )


async def _statement(
    db: Database, period_id: int, view: StatementView, party: int | None
) -> tuple[Statement | None, list[StatementLine]]:
    found = (
        await Statement.objects.using(db)
        .filter(period_id=period_id, view=view, party_org_id=party)
        .first()
    )
    if found is None:
        return None, []
    lines = await StatementLine.objects.using(db).filter(statement_id=found.id).all()
    return found, lines


async def run_checks() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        globex = await Provider.objects.using(db).filter(slug="globex").first()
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
            None not in (umbrella, initech, globex, offer),
        )
        period = period_of(utc_now())

        print("\n== a reservation cancelled at once, another kept ==")
        cancelled = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, seats=2, hours=10),
            org_id=umbrella.id,
            user_id=None,
            db=db,
        )
        kept = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, seats=1, hours=2),
            org_id=initech.id,
            user_id=None,
            db=db,
        )
        await cancel_reservation(
            cancelled.reservation.uid,
            org_id=umbrella.id,
            by=None,
            reason="project paused",
            db=db,
        )
        cancelled_rows = (
            await ReservationEntry.objects.using(db)
            .filter(reservation_id=cancelled.reservation.id)
            .all()
        )
        kept_rows = (
            await ReservationEntry.objects.using(db)
            .filter(reservation_id=kept.reservation.id)
            .all()
        )
        bill = [r for r in cancelled_rows if r.reverses_id is None]
        reversal = [r for r in cancelled_rows if r.reverses_id is not None]
        debits = total(r.amount for r in cancelled_rows if r.side is LedgerSide.DEBIT)
        credits = total(r.amount for r in cancelled_rows if r.side is LedgerSide.CREDIT)
        billed = _net(cancelled_rows, LedgerAccount.CUSTOMER_RECEIVABLE, umbrella.id)
        check(
            "the reversal is in the period: one reversing line per line of the "
            "bill, each naming the line it reverses, the bill's sides equal, "
            "and umbrella is billed its first hour (kept whatever happens): a "
            "tenth of the ten-hour bill, exactly",
            len(reversal) == len(bill) > 0
            and {r.reverses_id for r in reversal} == {r.id for r in bill}
            and all(r.period_start == period for r in cancelled_rows)
            and debits == credits
            and billed * 10
            == _net(bill, LedgerAccount.CUSTOMER_RECEIVABLE, umbrella.id),
            f"bill {len(bill)} reversal {len(reversal)} debits {debits} "
            f"credits {credits} billed {billed}",
        )

        print("\n== the period closes past its end and every deadline ==")
        last_due = (
            await RequestSnapshot.objects.using(db).order_by("-report_due_at").first()
        )
        target = max(
            period_end(period),
            utc_now() if last_due is None else last_due.report_due_at,
        )
        with shifted_wall_clock() as clock:
            clock.advance_past(target)
            await finalize_due_usage(engine=MeterEngine(db), db=db)
            closed = await close_period(USD, period, by=None, db=db)
        row = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=period)
            .first()
        )
        findings = [] if row is None else await reconcile(row, db)
        check(
            "the period closes and reconciles: its statements are its lines, "
            "the parties sum to zero",
            row is not None and findings == [],
            f"{closed} {findings}",
        )
        if row is None:
            return

        statement, lines = await _statement(
            db, row.id, StatementView.CUSTOMER_INVOICE, umbrella.id
        )
        check(
            "umbrella's invoice states its reservation at the bill less the "
            "reversal, and counts one reservation",
            statement is not None
            and statement.reservations == 1
            and _stated(lines) == billed,
            f"stated {_stated(lines)} billed {billed}",
        )
        kept_billed = _net(kept_rows, LedgerAccount.CUSTOMER_RECEIVABLE, initech.id)
        statement, lines = await _statement(
            db, row.id, StatementView.CUSTOMER_INVOICE, initech.id
        )
        check(
            "initech's invoice states its whole reservation (1 seat × 2 h × 0.50)",
            statement is not None and _stated(lines) == kept_billed == Decimal("1.00"),
            f"stated {_stated(lines)} billed {kept_billed}",
        )
        both = [*cancelled_rows, *kept_rows]
        owed = _net(both, LedgerAccount.PROVIDER_PAYABLE, globex.org_id)
        statement, lines = await _statement(
            db, row.id, StatementView.PROVIDER_SETTLEMENT, globex.org_id
        )
        check(
            "globex's settlement states both reservations' net payable (the "
            "cancelled one's reversal included)",
            statement is not None and _stated(lines) == owed and owed > 0,
            f"stated {_stated(lines)} owed {owed}",
        )
        take = _net(both, LedgerAccount.PLATFORM_REVENUE, None)
        statement, lines = await _statement(
            db, row.id, StatementView.PLATFORM_BOOK, None
        )
        check(
            "the platform's book states their net take",
            statement is not None and _stated(lines) == take and take > 0,
            f"stated {_stated(lines)} take {take}",
        )
    finally:
        await db.disconnect()


def main() -> bool:
    check("the database is set up and seeded", _seed())
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
