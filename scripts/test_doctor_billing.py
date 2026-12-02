"""`hyper doctor`'s billing check names every registered plan with no price.

What was missing: a plan registered in the ``PlanRegistry`` but absent from
the recurring price list is billed as free by the recurring close — the
close writes no line for it and says nothing — and no doctor category looked
at billing at all.

What this proves, with no database (both halves are code):

- with no plan registry or no price list bound, the check SKIPs and says
  which half is missing;
- with a registered plan the bound price list does not price, it FAILs and
  names the plan;
- a plan priced only by a version that is no longer in force counts as
  unpriced; once every plan has a price in force it PASSes;
- the check is registered under the ``billing`` category.

Peak RSS: 138 MB measured (the doctor package imported; no database).

Run: uv run hyper-test doctor_billing

# hyper-test: unit
"""

from datetime import UTC, datetime
from decimal import Decimal

from hyperdjango.accrual import CalendarMonth, Instrument, Schedule
from hyperdjango.billing import bind_price_list
from hyperdjango.doctor._checks_billing import check_plan_prices
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    get_checks,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, bind_plan_registry
from hyperdjango.testkit import check, finish, run_main

PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
PLANS.register(Plan(name="team", seats=0, entitlements=frozenset()))
PLANS.register(Plan(name="scale", seats=0, entitlements=frozenset()))

LAST_YEAR = datetime(2020, 1, 1, tzinfo=UTC)


def run_check() -> CheckResult:
    (result,) = check_plan_prices(DoctorContext())
    return result


def main() -> bool:
    print("\n── billing/plan_prices ──")
    check(
        "the check is registered in the billing category",
        [spec.name for spec in get_checks("billing")] == ["plan_prices"],
    )
    skipped = run_check()
    check(
        "with nothing bound it SKIPs, naming both halves",
        skipped.status is CheckStatus.SKIP
        and "plan registry" in skipped.message
        and "price list" in skipped.message,
        skipped.message,
    )

    bind_plan_registry(PLANS)
    bind_price_list(
        Schedule(
            "USD",
            (
                Instrument("free", Decimal("0.00"), CalendarMonth()),
                Instrument("team", Decimal("20.00"), CalendarMonth()),
                Instrument(
                    "scale",
                    Decimal("90.00"),
                    CalendarMonth(),
                    effective_until=LAST_YEAR,
                ),
            ),
        )
    )
    failed = run_check()
    check(
        "a plan whose only price is no longer in force FAILs, named",
        failed.status is CheckStatus.FAIL and failed.detail == "unpriced: scale",
        (failed.status, failed.detail),
    )

    bind_price_list(
        Schedule(
            "USD",
            (
                Instrument("free", Decimal("0.00"), CalendarMonth()),
                Instrument("team", Decimal("20.00"), CalendarMonth()),
            ),
        )
    )
    missing = run_check()
    check(
        "a registered plan the list does not name FAILs, named",
        missing.status is CheckStatus.FAIL and missing.detail == "unpriced: scale",
        (missing.status, missing.detail),
    )

    bind_price_list(
        Schedule(
            "USD",
            (
                Instrument("free", Decimal("0.00"), CalendarMonth()),
                Instrument("team", Decimal("20.00"), CalendarMonth()),
                Instrument(
                    "scale",
                    Decimal("90.00"),
                    CalendarMonth(),
                    effective_until=LAST_YEAR,
                ),
                Instrument(
                    "scale",
                    Decimal("99.00"),
                    CalendarMonth(),
                    effective_from=LAST_YEAR,
                ),
            ),
        )
    )
    passed = run_check()
    check(
        "every plan with a price in force PASSes",
        passed.status is CheckStatus.PASS,
        (passed.status, passed.message),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
