"""Incident analytics (plan row E7, R_metrics.md).

    GET /api/analytics/incidents?days=30&group_by=service|team|urgency   → MTTA, MTTR, noise and flapping per group
    GET /api/analytics/load?days=30                                      → Pages and night pages per person, with Jain's and Gini's fairness (row E5)
    GET /analytics                                                       → Both, as a page

All three need the organization's plan to include ``analytics``
(``entitlements``): another plan meets the 403 that names it.

MTTA is from an incident's trigger to its first acknowledgement; MTTR from
its trigger to its resolution. Durations are heavy-tailed and some incidents
are still open when the window ends, so a mean would mislead. Each cell
reports:

* ``count``, and ``open`` — incidents not yet acknowledged / resolved
  (censored: their time is "at least this long");
* the ``median`` of the observed times with a 95% percentile-bootstrap
  interval (``BOOTSTRAP_RESAMPLES`` resamples from a generator seeded by the
  cell's own data, so one input gives one interval on every host), and the
  90th percentile;
* the Kaplan–Meier median (``km_median``) when anything is censored — the
  estimate that counts the open incidents instead of dropping them.

Below ``MIN_COUNT`` observed times a cell reports its counts and no
interval: a handful of incidents is not a distribution.

Noise: incidents their source resolved (``resolved_by`` empty — no person)
within ``SELF_HEALED`` with no acknowledgement (nobody needed to act); flapping: alert keys whose alerts
triggered ``FLAP_COUNT`` or more times in the window.
"""

import random
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.civil import zone_clock
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.immortal import pin_class
from hyperdjango.response import Response
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.entitlements import ANALYTICS
from services.hyperpager.incidents_api import SCOPE_INCIDENTS_READ
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation_runs import Page
from services.hyperpager.models.events import Alert
from services.hyperpager.models.incidents import Incident
from services.hyperpager.models.paging import QuietHours
from services.hyperpager.models.teams import Team

NIGHT_END_HOUR = 6
"""A page before 06:00 local is a night page."""
MIN_COUNT = 20
"""The fewest observed times a cell gives an interval for."""
BOOTSTRAP_RESAMPLES = 2000
SELF_HEALED = timedelta(minutes=5)
FLAP_COUNT = 3
MAX_DAYS = 365
INCIDENTS_MAX = 50_000
"""The most incidents one report reads (the newest)."""


@dataclass(frozen=True, slots=True)
class Durations:
    """One cell's times, in seconds."""

    count: int
    open: int
    median: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    p90: float | None = None
    km_median: float | None = None


def km_median(times: Sequence[tuple[float, bool]]) -> float | None:
    """The Kaplan–Meier median of ``(time, observed)`` pairs — ``observed``
    False for a censored time ("at least this long"): the smallest time at
    which the survival estimate falls to one half or below; None when it
    never does."""
    ordered = sorted(times)
    at_risk = len(ordered)
    survival = 1.0
    i = 0
    while i < len(ordered):
        t = ordered[i][0]
        events = 0
        leaving = 0
        while i < len(ordered) and ordered[i][0] == t:
            events += ordered[i][1]
            leaving += 1
            i += 1
        if events:
            survival *= 1 - events / at_risk
            if survival <= 0.5:
                return t
        at_risk -= leaving
    return None


def bootstrap_median(
    values: Sequence[float], *, resamples: int, seed: int
) -> tuple[float, float]:
    """The 95% percentile-bootstrap interval of the median of ``values``."""
    draw = random.Random(seed)
    n = len(values)
    medians = sorted(
        statistics.median(draw.choices(values, k=n)) for _ in range(resamples)
    )
    return medians[int(0.025 * resamples)], medians[int(0.975 * resamples) - 1]


def summarize(observed: Sequence[float], censored: Sequence[float]) -> Durations:
    """A cell: the observed times and the censored ones (still open)."""
    count = len(observed) + len(censored)
    if len(observed) < MIN_COUNT:
        return Durations(count, len(censored))
    ordered = sorted(observed)
    # The cell's own data seeds its resamples. A tuple of floats hashes the
    # same in every process (hash randomisation covers str and bytes only),
    # so one input gives one interval everywhere.
    seed = hash(tuple(round(v, 3) for v in ordered))
    low, high = bootstrap_median(ordered, resamples=BOOTSTRAP_RESAMPLES, seed=seed)
    return Durations(
        count,
        len(censored),
        median=statistics.median(ordered),
        ci_low=low,
        ci_high=high,
        p90=ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))],
        km_median=km_median(
            [(v, True) for v in ordered] + [(v, False) for v in censored]
        )
        if censored
        else None,
    )


def _durations_json(d: Durations) -> JSONObject:
    return {
        "count": d.count,
        "open": d.open,
        "median_seconds": d.median,
        "ci95_seconds": None if d.ci_low is None else [d.ci_low, d.ci_high],
        "p90_seconds": d.p90,
        "km_median_seconds": d.km_median,
    }


async def report(
    db: Database, *, days: int, group_by: str, at: datetime | None = None
) -> JSONObject:
    """MTTA, MTTR, noise and flapping per group over the last ``days``."""
    now = at if at is not None else utc_now()
    since = now - timedelta(days=days)
    incidents = (
        await Incident.objects.using(db)
        .filter(triggered_at__gte=since, triggered_at__lte=now)
        .order_by("-id")
        .limit(INCIDENTS_MAX)
        .all()
    )
    services = {s.id: s for s in await PagerService.objects.using(db).all()}
    teams = {
        t.id: t.name for t in await Team.objects.using(db).only("id", "name").all()
    }

    def group_of(incident: Incident) -> str:
        service = services.get(incident.service_id)
        if group_by == "urgency":
            return incident.urgency.value
        if group_by == "team":
            if service is None or service.team_id is None:
                return "no team"
            return teams.get(service.team_id, f"team {service.team_id}")
        return service.name if service is not None else f"service {incident.service_id}"

    cells: dict[str, list[Incident]] = {}
    for incident in incidents:
        cells.setdefault(group_of(incident), []).append(incident)
    rows: list[JSONValue] = []
    for name in sorted(cells):
        found = cells[name]
        ack_seen = [
            (i.acknowledged_at - i.triggered_at).total_seconds()
            for i in found
            if i.acknowledged_at is not None
        ]
        ack_open = [
            ((i.resolved_at or now) - i.triggered_at).total_seconds()
            for i in found
            if i.acknowledged_at is None
        ]
        resolve_seen = [
            (i.resolved_at - i.triggered_at).total_seconds()
            for i in found
            if i.resolved_at is not None
        ]
        resolve_open = [
            (now - i.triggered_at).total_seconds()
            for i in found
            if i.resolved_at is None
        ]
        healed = sum(
            1
            for i in found
            if i.acknowledged_at is None
            and i.resolved_at is not None
            and i.resolved_by is None
            and i.resolved_at - i.triggered_at <= SELF_HEALED
        )
        rows.append(
            {
                "group": name,
                "incidents": len(found),
                "mtta": _durations_json(summarize(ack_seen, ack_open)),
                "mttr": _durations_json(summarize(resolve_seen, resolve_open)),
                "self_healed": healed,
                "alerts_per_incident": round(
                    sum(i.alert_count for i in found) / len(found), 2
                ),
            }
        )
    alerts = (
        await Alert.objects.using(db)
        .filter(valid_from__gte=since, valid_from__lte=now)
        .only("service_id", "dedup_key")
        .all()
    )
    lifetimes: dict[tuple[int, str], int] = {}
    for alert in alerts:
        key = (alert.service_id, alert.dedup_key)
        lifetimes[key] = lifetimes.get(key, 0) + 1
    flapping: list[JSONValue] = [
        {
            "service": services[s].name if s in services else f"service {s}",
            "dedup_key": key,
            "triggers": n,
        }
        for (s, key), n in sorted(lifetimes.items(), key=_by_triggers)
        if n >= FLAP_COUNT
    ]
    return {
        "since": format_datetime(since),
        "until": format_datetime(now),
        "group_by": group_by,
        "groups": rows,
        "flapping": flapping,
    }


def _by_triggers(item: tuple[tuple[int, str], int]) -> tuple[int, int, str]:
    (service, key), n = item
    return -n, service, key


def jain(values: Sequence[float]) -> float:
    """Jain's fairness index: 1 when every share is equal, 1/n when one
    carries all; 1 when nobody carries anything."""
    total = sum(values)
    squares = sum(v * v for v in values)
    if not values or squares == 0:
        return 1.0
    return total * total / (len(values) * squares)


def gini(values: Sequence[float]) -> float:
    """The Gini coefficient: 0 when every share is equal, toward 1 as one
    carries all; 0 when nobody carries anything."""
    n = len(values)
    mean = sum(values) / n if n else 0.0
    if mean == 0:
        return 0.0
    return sum(abs(a - b) for a in values for b in values) / (2 * n * n * mean)


async def load_report(
    db: Database, *, days: int, at: datetime | None = None
) -> JSONObject:
    """Each person's pages over the last ``days`` and how many came at night
    (00:00–06:00 in their own quiet-hours zone, else UTC), with the fairness
    of both (Jain, Gini) across the people paged (row E5, R_fairness.md)."""
    now = at if at is not None else utc_now()
    since = now - timedelta(days=days)
    pages = (
        await Page.objects.using(db)
        .filter(at__gte=since, at__lte=now)
        .only("user_id", "at")
        .limit(INCIDENTS_MAX)
        .all()
    )
    zones = {q.user_id: q.zone for q in await QuietHours.objects.using(db).all()}
    counts: dict[int, list[int]] = {}
    for page in pages:
        tally = counts.setdefault(page.user_id, [0, 0])
        tally[0] += 1
        local = zone_clock(zones.get(page.user_id, "UTC")).wall(page.at)
        if local.hour < NIGHT_END_HOUR:
            tally[1] += 1
    names = {
        u.id: u.username
        for u in await User.objects.using(db)
        .filter(id__in=sorted(counts))
        .only("id", "username")
        .all()
    }
    people: list[JSONValue] = [
        {
            "user_id": user_id,
            "username": names.get(user_id, f"user {user_id}"),
            "pages": pages_n,
            "night_pages": nights,
        }
        for user_id, (pages_n, nights) in sorted(counts.items())
    ]
    totals = [float(v[0]) for v in counts.values()]
    nights_ = [float(v[1]) for v in counts.values()]
    return {
        "since": format_datetime(since),
        "until": format_datetime(now),
        "people": people,
        "jain_pages": round(jain(totals), 4),
        "gini_pages": round(gini(totals), 4),
        "jain_night_pages": round(jain(nights_), 4),
        "gini_night_pages": round(gini(nights_), 4),
    }


class AnalyticsQuery(QueryParams):
    """The window and the grouping."""

    days: int = VField(default=30, ge=1, le=MAX_DAYS)
    group_by: str = VField(default="service", pattern=r"^(service|team|urgency)\Z")


def install_analytics_routes(app: HyperApp, render: Callable[..., Response]) -> None:
    """Register the analytics API and page."""
    readers = (
        Require.org_member(),
        Require.org_scope(SCOPE_INCIDENTS_READ),
        Require.entitlement(ANALYTICS),
    )

    @app.get("/api/analytics/incidents")
    @guard(*readers)
    async def api_incident_analytics(request, query: AnalyticsQuery):
        """MTTA, MTTR, noise and flapping per group."""
        return Response.json(
            await report(get_db(), days=query.days, group_by=query.group_by)
        )

    @app.get("/api/analytics/load")
    @guard(*readers)
    async def api_load(request, query: AnalyticsQuery):
        """Pages and night pages per person, and how fairly they fall."""
        return Response.json(await load_report(get_db(), days=query.days))

    @app.get("/analytics")
    @guard(
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
        Require.entitlement(ANALYTICS),
    )
    async def analytics_page(request, query: AnalyticsQuery):
        """The same, as a page."""
        context = await report(get_db(), days=query.days, group_by=query.group_by)
        context["load"] = await load_report(get_db(), days=query.days)
        return render(request, "analytics.html", context)


pin_class(Durations)

__all__ = [
    "Durations",
    "bootstrap_median",
    "gini",
    "jain",
    "load_report",
    "install_analytics_routes",
    "km_median",
    "report",
    "summarize",
]
