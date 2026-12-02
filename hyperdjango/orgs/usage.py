"""An organization's usage for one billing period: the total and each member's share.

The report every organization-billed product shows — "this month, the company
spent this much, and here is who spent it" — read in one call rather than
assembled by hand from :func:`~hyperdjango.orgs.metering.org_usage`,
:func:`~hyperdjango.orgs.metering.member_usage_breakdown`, a month window and
a username lookup.

Three things it gets right that the hand-assembled versions each had to
remember:

- It flushes this process's write-behind buffer first. Usage is recorded
  through the buffer, so a report read straight from the aggregate tables
  omits everything since the last flush — including the very request that
  asked for the report.
- The window is the billing period (:func:`~hyperdjango.metering.period_window`),
  a UTC bucket, so the report covers exactly the rows a quota on the same
  period counts.
- A gauge dimension (``default_agg="avg"``) reports its average; summing
  latencies is meaningless.

The organizations layer does not price anything: the report carries metering
:class:`~hyperdjango.metering.UsageReport` values, which
:meth:`hyperdjango.pricing.PriceList.cost` rates exactly, and
:meth:`OrgUsageReport.to_json` takes that costing as a callable so the
dependency runs pricing → metering and never organizations → pricing.

Usage::

    report = await usage_report(engine, org_id, LLM.name, LLM.dimensions)
    return report.to_json(cost=lambda usage: PRICES.cost(usage).to_json())
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.auth.user import usernames_for
from hyperdjango.metering import (
    AggregateResult,
    AggregationFunc,
    BucketSize,
    DimensionSpec,
    DimensionType,
    MeterEngine,
    PeriodWindow,
    UsageReport,
    period_window,
)
from hyperdjango.orgs.metering import (
    member_account,
    member_usage_breakdown,
    org_account,
    org_usage,
)
from hyperdjango.types import JSONValue

type CostOf = Callable[[UsageReport], JSONValue]
"""Prices one usage report for presentation — a service passes
``lambda usage: PRICES.cost(usage).to_json()``."""


@dataclass(frozen=True, slots=True)
class MemberUsage:
    """One member's share of the organization's usage."""

    user_id: int
    #: The member's username, or the id as text for an account that no
    #: longer exists (its usage was spent and stays counted).
    username: str
    usage: UsageReport


@dataclass(frozen=True, slots=True)
class OrgUsageReport:
    """The organization's usage for one period, total and per member.

    ``total`` is the organization account's whole subtree; ``members`` lists
    the active members in user-id order, each over their own subtree, for the
    dimensions the report split per member.
    """

    org_id: int
    window: PeriodWindow
    dimensions: tuple[DimensionSpec, ...]
    total: UsageReport
    members: tuple[MemberUsage, ...]

    def figure(self, usage: UsageReport, dimension: str) -> float:
        """The number a report shows for ``dimension`` in ``usage``: its
        average for a dimension aggregated by average, its sum otherwise."""
        agg = usage.dimensions[dimension]
        for spec in self.dimensions:
            if spec.name == dimension and spec.default_agg == AggregationFunc.AVG.value:
                return agg.value_avg
        return agg.value_sum

    def figures(self, usage: UsageReport) -> dict[str, JSONValue]:
        """Every dimension ``usage`` holds, as the report shows it."""
        return {name: self.figure(usage, name) for name in usage.dimensions}

    def to_json(self, *, cost: CostOf | None = None) -> dict[str, JSONValue]:
        """The report as an API answers it. ``cost``, when given, prices the
        total and each member's usage under ``"cost"``."""
        members: list[JSONValue] = []
        for member in self.members:
            entry: dict[str, JSONValue] = {
                "user_id": member.user_id,
                "username": member.username,
                "account_id": member.usage.account_id,
                "usage": self.figures(member.usage),
            }
            if cost is not None:
                entry["cost"] = cost(member.usage)
            members.append(entry)
        payload: dict[str, JSONValue] = {
            "org_id": self.org_id,
            "account_id": self.total.account_id,
            "meter": self.total.meter_name,
            "period": self.window.period.value,
            "start": self.window.start.isoformat(),
            "end": self.window.end.isoformat(),
            "usage": self.figures(self.total),
            "members": members,
        }
        if cost is not None:
            payload["cost"] = cost(self.total)
        return payload


async def usage_report(
    engine: MeterEngine,
    org_id: int,
    meter: str,
    dimensions: Sequence[DimensionSpec],
    *,
    member_dimensions: Sequence[str] | None = None,
    period: BucketSize | str = BucketSize.MONTHLY,
    now: datetime | None = None,
) -> OrgUsageReport:
    """The organization's usage over the period ``now`` falls in.

    ``dimensions`` are the meter's declared dimensions the report covers (a
    service passes the tuple it defined the meter with, which also says which
    are averaged). ``member_dimensions`` are the ones split per member; by
    default every counter dimension — a gauge's per-member average is rarely
    what a dashboard wants and costs a query per dimension.

    Cost: one buffer flush, one subtree query per dimension for the total, and
    one per-child breakdown per member dimension, then one username lookup.
    """
    specs = tuple(dimensions)
    split = (
        tuple(member_dimensions)
        if member_dimensions is not None
        else tuple(
            spec.name
            for spec in specs
            if spec.dimension_type == DimensionType.COUNTER.value
        )
    )
    known = {spec.name for spec in specs}
    unknown = [name for name in split if name not in known]
    if unknown:
        raise ValueError(
            f"member dimensions {unknown} are not among the report's dimensions "
            f"{sorted(known)}"
        )

    await engine.flush_buffer()
    window = period_window(period, now)
    bucket = window.period.value

    totals = {
        spec.name: await org_usage(
            engine, org_id, meter, spec.name, bucket, window.start, window.end
        )
        for spec in specs
    }

    per_member: dict[int, dict[str, AggregateResult]] = {}
    for name in split:
        breakdown = await member_usage_breakdown(
            engine, org_id, meter, name, bucket, window.start, window.end
        )
        for user_id, result in breakdown.items():
            per_member.setdefault(user_id, {})[name] = result

    names = await usernames_for(per_member)
    members = tuple(
        MemberUsage(
            user_id=user_id,
            username=names.get(user_id, str(user_id)),
            usage=UsageReport(
                meter_name=meter,
                account_id=member_account(user_id, org_id),
                period=bucket,
                start=window.start,
                end=window.end,
                dimensions={name: results[name] for name in split if name in results},
            ),
        )
        for user_id, results in sorted(per_member.items())
    )
    return OrgUsageReport(
        org_id=org_id,
        window=window,
        dimensions=specs,
        total=UsageReport(
            meter_name=meter,
            account_id=org_account(org_id),
            period=bucket,
            start=window.start,
            end=window.end,
            dimensions=totals,
        ),
        members=members,
    )


__all__ = ["CostOf", "MemberUsage", "OrgUsageReport", "usage_report"]
