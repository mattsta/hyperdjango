"""The helpdesk's subscription bill: each plan's exact share of each month.

HyperTicket bills its plans monthly, in advance: the month an organization is
in is posted to the charge ledger on the subscription as it stands, and a plan
change inside the month is settled by the platform's recurring close
(``hyperdjango.billing.close_recurring``) — the plan left gets an ADJUSTMENT
credit for the days it no longer holds and the plan taken its PERIOD line for
the days it does, each its price accrued over exactly that part of the month.
Nothing here computes a share: the prices are :data:`~.plans.PLAN_PRICES`, the
periods are the organization's subscription ledger, which the close reads
itself (``billable_holdings_source``) once it holds the organization's billing
lock, and the arithmetic is the platform's.

Two triggers, both idempotent, and serialized per organization by the close's
lock — whichever runs second rates what the first one's commit left, so a
sweep that started before a plan change can never write the old plan back
over the change's own close:

- **A plan change.** :func:`bill_on_plan_change` receives
  ``subscription_changed`` after the change commits and re-closes the month it
  happened in — so the customer who upgrades on the 16th sees the prorated
  lines on the next read of their bill. The change is NOT undone when its
  close fails: it committed before the receiver ran, and it is what the
  organization is entitled to; the bill is derived from it and reconciled by
  the next sweep. The failure is counted
  (``hyperdjango_billing_closes_total{result="refused"|"error"}`` and
  ``hyperdjango_org_subscription_receiver_failures_total``) and logged at error
  with its traceback.
- **The clock.** :func:`bill_current_month` runs daily from the scheduler and
  closes every organization's current month; on the 1st it posts the new
  month, every other day it finds the lines in place and writes nothing. For
  the first :data:`PREVIOUS_MONTH_GRACE` of a month it re-closes the month
  before too, so a change on a month's last day whose own close failed, or a
  sweep that failed on the last day, is still billed. When any organization's
  close fails the sweep raises :class:`PlanBillingFailed` after every other
  organization was billed, so the scheduled task is recorded as failed rather
  than as a success that billed nobody.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.billing import PeriodClose, close_recurring, recurring_extent
from hyperdjango.clock import utc_now
from hyperdjango.metering import get_meter_engine
from hyperdjango.orgs import (
    ORG_TENANT_TYPE,
    SubscriptionPeriod,
    billable_holdings_source,
    org_account,
    subscription_changed,
)
from hyperdjango.tenancy import TenantRef, for_each_tenant

from .plans import PLAN_PRICES

#: How long into a month the daily sweep also re-closes the month before. A
#: close is idempotent, so the cost is one read per organization for three
#: days; what it buys is that a last-day change is billed even when the close
#: its change triggered failed.
PREVIOUS_MONTH_GRACE = timedelta(days=3)


class PlanBillingFailed(RuntimeError):
    """A billing sweep in which at least one organization's close raised.

    Raised after every other organization was billed. ``failures`` maps each
    organization id to what its close raised; ``written`` is how many ledger
    lines the sweep did write.
    """

    def __init__(self, failures: dict[int, Exception], written: int) -> None:
        names = ", ".join(
            f"{org_id}: {type(exc).__name__}"
            for org_id, exc in sorted(failures.items())
        )
        super().__init__(
            f"plan billing failed for {len(failures)} organization(s) ({names}); "
            f"{written} line(s) written for the rest"
        )
        self.failures = failures
        self.written = written


@dataclass(frozen=True, slots=True)
class SweepResult:
    """What one billing sweep wrote: lines, and the months it closed."""

    written: int
    months: tuple[datetime, ...]


async def close_plan_month(org_id: int, at: datetime) -> PeriodClose:
    """Bill ``org_id``'s plans for the month containing ``at``.

    The close reads the organization's periods over the whole month itself,
    under its lock, since a month is billed whole whatever instant inside it
    names it. The process's meter engine, when there is one, hears the close
    through its hooks, as it hears every usage close.
    """
    return await close_recurring(
        org_account(org_id),
        billable_holdings_source(org_id),
        PLAN_PRICES,
        period_start=at,
        engine=get_meter_engine(),
    )


async def bill_on_plan_change(
    sender: int, *, subscription: SubscriptionPeriod, **kwargs
) -> None:
    """Re-close the month a subscription change happened in.

    ``sender`` is the organization. The change's instant is where the new
    period starts, or where a canceled one ended.
    """
    at = (
        subscription.valid_until
        if subscription.ended_at is not None and subscription.valid_until is not None
        else subscription.valid_from
    )
    await close_plan_month(sender, at)


subscription_changed.connect(bill_on_plan_change, dispatch_uid="hyperticket.billing")


def months_to_close(now: datetime) -> tuple[datetime, ...]:
    """The instants naming the months a sweep at ``now`` closes.

    The current month, and within :data:`PREVIOUS_MONTH_GRACE` of its start the
    month before as well — oldest first.
    """
    current = recurring_extent(PLAN_PRICES, now)
    if current is None:
        return ()
    if now - current.start < PREVIOUS_MONTH_GRACE:
        return (current.start - timedelta(microseconds=1), now)
    return (now,)


async def bill_current_month() -> int:
    """Close every organization's current month; the number of lines written.

    An organization out of service is billed too — what it owes is what its
    subscription periods say, and a suspension is not a cancellation.

    Raises:
        PlanBillingFailed: At least one organization's close raised; the rest
            were billed.
    """
    result = await sweep_plan_billing(utc_now())
    return result.written


async def sweep_plan_billing(now: datetime) -> SweepResult:
    """:func:`bill_current_month` at ``now``; the lines written and months closed."""
    months = months_to_close(now)

    async def bill(org: TenantRef) -> int:
        written = 0
        for at in months:
            written += (await close_plan_month(org.tenant_id, at)).written
        return written

    sweep = await for_each_tenant(
        bill, kind=ORG_TENANT_TYPE, include_out_of_service=True
    )
    written = sum(sweep.results.values())
    if sweep.failures:
        raise PlanBillingFailed(dict(sweep.failures), written)
    return SweepResult(written=written, months=months)
