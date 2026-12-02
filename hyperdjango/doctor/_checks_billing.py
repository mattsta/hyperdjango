"""Doctor checks: does the recurring price list price every plan?

A plan the price list does not name is billed as FREE by the recurring close —
the same rule that makes a meter no rate card prices free — and no close says
so: it simply writes no line. That is the right behaviour for a close (adding a
plan must never break billing for everyone else) and the wrong thing to find
out from a customer. This check compares the two declarations the process has
bound — the plan registry (``bind_plan_registry``, done by
``install_organizations``) and the price list (:func:`hyperdjango.billing.bind_price_list`)
— and names every registered plan with no price in force now.

It reads no database: both halves are code. With either half unbound it reports
SKIP with the reason, so `hyper doctor` on an application without recurring
billing stays quiet.
"""

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.billing import bound_price_list
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.orgs.plans import bound_plan_registry

CATEGORY = "billing"


def _result(
    status: CheckStatus, message: str, *, detail: str = "", hint: str = ""
) -> CheckResult:
    return CheckResult(
        name="plan_prices",
        category=CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
    )


@doctor_check(CATEGORY, "plan_prices", order=10)
def check_plan_prices(ctx: DoctorContext) -> list[CheckResult]:
    """Every registered plan has a recurring price in force now."""
    registry = bound_plan_registry()
    prices = bound_price_list()
    if registry is None or prices is None:
        missing = [
            name
            for name, bound in (
                ("plan registry", registry),
                ("price list", prices),
            )
            if bound is None
        ]
        return [
            _result(
                CheckStatus.SKIP,
                f"No {' or '.join(missing)} is bound in this process — nothing "
                "to compare",
                hint="hyper doctor does not load the application. Run it with the "
                "application's settings module importing its PlanRegistry and "
                "calling hyperdjango.billing.bind_price_list(<its Schedule>).",
            )
        ]
    now = utc_now()
    priced = {
        instrument.name for instrument in prices.instruments if instrument.in_force(now)
    }
    unpriced = sorted(plan.name for plan in registry if plan.name not in priced)
    if not unpriced:
        return [
            _result(
                CheckStatus.PASS,
                f"{len(priced)} plan price(s) in force; every one of the "
                f"registry's plans is priced",
            )
        ]
    return [
        _result(
            CheckStatus.FAIL,
            f"{len(unpriced)} registered plan(s) have no recurring price in force "
            "and are billed as free",
            detail="unpriced: " + ", ".join(unpriced),
            hint="Add an Instrument for each to the price list (Decimal('0.00') "
            "for a plan that is free on purpose), or give it a version in "
            "force now.",
        )
    ]
