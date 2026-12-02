"""The helpdesk's daily plan-billing sweep reports what it could not bill.

What was wrong: ``bill_current_month`` returned the number of lines written
and dropped the sweep's failures, so the scheduled task recorded a success
even when every organization's close raised; and it only ever closed the
current month, so a change on a month's last day whose own close failed was
never billed.

What this proves, against the seeded helpdesk (Acme on Professional, Globex
on Enterprise, both holding from the seed onward):

- the months a sweep closes: the current one, and for the first three days
  of a month the one before as well;
- a sweep in which one organization's close is refused (Globex's June was
  already billed on another tiling, so the calendar month would overlap it)
  still bills every other organization, then raises ``PlanBillingFailed``
  naming Globex and how many lines it did write — the scheduler records the
  task as failed;
- a sweep with no failure returns what it wrote, and a second one at the
  same instant writes nothing.

Peak RSS: 412 MB measured (the helpdesk app imported, set up and seeded;
the test itself writes a handful of ledger rows).

Run: uv run hyper-test hyperticket_plan_billing

# hyper-test: db_isolated
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from hyperdjango.accrual import FixedDays, Instrument, Schedule
from hyperdjango.billing import RECURRING_METER, close_recurring
from hyperdjango.database import Database, set_db
from hyperdjango.metering import org_account
from hyperdjango.orgs import Organization, billable_holdings_source
from hyperdjango.pricing import ChargeRecord
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperticket.billing import (
    PREVIOUS_MONTH_GRACE,
    PlanBillingFailed,
    SweepResult,
    months_to_close,
    sweep_plan_billing,
)
from services.hyperticket.plans import ENTERPRISE, PROFESSIONAL

DB_URL = isolated_database_url()

JUNE = datetime(2031, 6, 10, tzinfo=UTC)
JUNE_START = datetime(2031, 6, 1, tzinfo=UTC)
AUGUST = datetime(2031, 8, 10, tzinfo=UTC)


def test_months_to_close() -> None:
    print("\n── the months a sweep closes ──")
    check(
        "mid-month: the current month only",
        months_to_close(JUNE) == (JUNE,),
        months_to_close(JUNE),
    )
    early = JUNE_START + PREVIOUS_MONTH_GRACE - timedelta(microseconds=1)
    check(
        "inside the grace: the month before, then the current one",
        months_to_close(early) == (JUNE_START - timedelta(microseconds=1), early),
        months_to_close(early),
    )
    late = JUNE_START + PREVIOUS_MONTH_GRACE
    check(
        "at the end of the grace: the current month only",
        months_to_close(late) == (late,),
        months_to_close(late),
    )


async def june_lines(account: str) -> list[ChargeRecord]:
    return (
        await ChargeRecord.objects.filter(
            account_id=account,
            meter=RECURRING_METER,
            period_start__gte=JUNE_START,
            period_start__lt=datetime(2031, 7, 1, tzinfo=UTC),
        )
        .order_by("id")
        .all()
    )


async def test_a_failed_close_fails_the_sweep(
    acme: Organization, globex: Organization
) -> None:
    print("\n── one organization refused: the rest are billed, the sweep fails ──")
    # Globex's June billed on a 30-day tiling from the 2nd: the calendar month
    # the sweep closes overlaps it, so Globex's close is refused by name.
    other_tiling = Schedule(
        "USD",
        (
            Instrument(
                ENTERPRISE,
                Decimal("149.00"),
                FixedDays(days=30, epoch=date(2031, 6, 2)),
            ),
        ),
    )
    await close_recurring(
        org_account(globex.id),
        billable_holdings_source(globex.id),
        other_tiling,
        period_start=JUNE,
    )
    raised: PlanBillingFailed | None = None
    try:
        await sweep_plan_billing(JUNE)
    except PlanBillingFailed as exc:
        raised = exc
    check(
        "the sweep raises, naming only the organization whose close failed",
        raised is not None and set(raised.failures) == {globex.id},
        repr(raised),
    )
    check(
        "and says how many lines it wrote for the others",
        raised is not None and raised.written == 1,
        None if raised is None else raised.written,
    )
    acme_june = await june_lines(org_account(acme.id))
    check(
        "Acme's June is billed although Globex's failed",
        [(line.dimension, line.amount) for line in acme_june]
        == [(PROFESSIONAL, Decimal("49.00"))],
        [(line.dimension, line.amount) for line in acme_june],
    )


async def test_a_clean_sweep_reports_what_it_wrote(
    acme: Organization, globex: Organization
) -> None:
    print("\n── a sweep with no failure ──")
    first = await sweep_plan_billing(AUGUST)
    check(
        "it returns the lines it wrote: one month for each organization",
        first == SweepResult(written=2, months=(AUGUST,)),
        first,
    )
    again = await sweep_plan_billing(AUGUST)
    check(
        "a second sweep at the same instant writes nothing",
        again == SweepResult(written=0, months=(AUGUST,)),
        again,
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        acme = await Organization.objects.filter(slug="acme").first()
        globex = await Organization.objects.filter(slug="globex").first()
        if not check("the seed made Acme and Globex", acme and globex):
            return
        test_months_to_close()
        await test_a_failed_close_fails_the_sweep(acme, globex)
        await test_a_clean_sweep_reports_what_it_wrote(acme, globex)
    finally:
        await db.disconnect()


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
