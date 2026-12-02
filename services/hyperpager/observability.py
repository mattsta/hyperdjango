"""HyperPager watching itself (plan row C15, §9).

* **I10, the latency SLO** — ingest → first page enqueued within
  ``i10_budget_ms``. :func:`intake` wraps one event intake; the paging step
  calls :func:`paged` when it enqueues a page; when the intake COMMITS, the
  time from its start to the first page is observed
  (``hyperdjango_pager_ingest_to_page_seconds``) and counted within or over budget
  (``hyperdjango_pager_i10_intakes_total{result}``) — a rolled-back intake paged
  nobody and counts nothing. Burn rate in Prometheus:
  ``rate(…{result="over"}) / rate(…) / (1 − objective)``; the doctor reads
  the same from the database (``checks.ingest_to_page_slo``).
* **Escalation lag** — how late each level's step fired after it was due
  (``hyperdjango_pager_escalation_step_lag_seconds``).
* **Open work** — incidents open by state and urgency, alerts open,
  escalations running (gauges), counted across organizations when
  ``/metrics`` is scraped, at most every :data:`GAUGE_REFRESH` — the counts
  are the database's, so every process answers the same.
* **Spans** — ``pager.ingest`` (one event's intake), ``pager.escalation.step``
  (a level firing), children of the request's span when there is one.
* **/metrics** — the platform's Prometheus exposition behind the platform's
  scrape-token gate (``app.mount_metrics``, the platform's one
  ``/metrics``): served to a scrape presenting ``Authorization: Scrape <token>`` with
  the ``TELEMETRY_SCRAPE_TOKEN`` setting's token (Prometheus:
  ``authorization: {type: Scrape, credentials_file: …}``) — the same
  setting ``hyper doctor``'s probe presents; without a configured token it is
  served only in DEBUG (fail closed).

Delivery outcomes and provider latency by channel are the platform's
(``hyperdjango_message_attempts_total``,
``hyperdjango_message_send_duration_seconds``), as are outbound-call
outcomes and deadline lag.
"""

import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.expressions import Count
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.telemetry import Tracer
from hyperdjango.telemetry import metrics as _tel_metrics
from services.hyperpager.models.escalation_runs import EscalationRun, RunState
from services.hyperpager.models.events import Alert, AlertState
from services.hyperpager.models.incidents import Incident, IncidentState, Urgency

TRACER = Tracer("hyperpager")

GAUGE_REFRESH = timedelta(seconds=15)
"""The longest a scrape's open-work counts may be old."""

_I10_BUCKETS = (0.002, 0.005, 0.01, 0.015, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
_LAG_BUCKETS = (0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 300.0)

_ingest_to_page = _tel_metrics.Histogram(
    "hyperdjango_pager_ingest_to_page_seconds",
    "I10: from an intake's start to its first page enqueued, for intakes that paged.",
    buckets=_I10_BUCKETS,
)
_i10_intakes = _tel_metrics.CounterVec(
    "hyperdjango_pager_i10_intakes_total",
    "Intakes that paged, within or over the I10 budget.",
    label_names=("result",),
)
_step_lag = _tel_metrics.Histogram(
    "hyperdjango_pager_escalation_step_lag_seconds",
    "How late an escalation level's step fired after it was due.",
    buckets=_LAG_BUCKETS,
)
_open_incidents = _tel_metrics.GaugeVec(
    "hyperdjango_pager_open_incidents",
    "Incidents open, by state and urgency, across organizations.",
    label_names=("state", "urgency"),
)
_open_alerts = _tel_metrics.Gauge(
    "hyperdjango_pager_open_alerts", "Alerts open (triggered or acknowledged)."
)
_running_escalations = _tel_metrics.Gauge(
    "hyperdjango_pager_running_escalations", "Escalation runs still paging."
)

_OPEN = (IncidentState.TRIGGERED, IncidentState.ACKNOWLEDGED)


@dataclass(slots=True)
class _Intake:
    """One event intake being measured: its start, and its first page."""

    started_ns: int
    paged_ns: int | None = None


_INTAKE: ContextVar[_Intake | None] = immortal(
    ContextVar("hyperpager_intake", default=None)
)


@dataclass(frozen=True, slots=True)
class I10Budget:
    """The deployment's I10: the budget and the objective (per mille)."""

    budget_ms: int
    objective_per_mille: int
    min_sample: int = 20
    """The fewest paging intakes in the hour the doctor judges a burn from;
    below it the reading reports them and passes no verdict (one slow intake
    in a quiet hour is not a burn)."""

    def __post_init__(self) -> None:
        if not 1 <= self.budget_ms <= 60_000:
            raise ValueError("i10_budget_ms is 1 to 60000")
        if not 1 <= self.objective_per_mille <= 999:
            raise ValueError("i10_objective_per_mille is 1 to 999")
        if not 1 <= self.min_sample <= 10_000:
            raise ValueError("i10_min_sample is 1 to 10000")


@dataclass(slots=True)
class _State:
    budget: I10Budget = field(default_factory=lambda: I10Budget(100, 990))
    refreshed_ns: int = 0
    counting: threading.Lock = field(default_factory=threading.Lock)
    """Held while one scrape counts: a concurrent scrape serves the last
    counts instead of counting again."""


_state = _State()


def configure(budget: I10Budget) -> None:
    """The deployment's I10 (at boot)."""
    _state.budget = budget


def budget() -> I10Budget:
    return _state.budget


@contextmanager
def intake(db: Database) -> Iterator[None]:
    """Measure one event intake on ``db``: wrap it — the commit inside — and
    the first page it enqueued is observed once that work COMMITS: at the
    intake's own commit, or, inside a caller's transaction, at the caller's
    (``db.on_commit``) — an intake rolled back with its caller paged nobody
    and counts nothing."""
    held = _Intake(time.monotonic_ns())
    token = _INTAKE.set(held)
    try:
        yield
    finally:
        _INTAKE.reset(token)
    if held.paged_ns is None:
        return
    seconds = (held.paged_ns - held.started_ns) / 1e9

    def observe() -> None:
        _ingest_to_page.observe(seconds)
        within = seconds * 1000 <= _state.budget.budget_ms
        _i10_intakes.inc_tuple(("within" if within else "over",))

    db.on_commit(observe)


def paged() -> int | None:
    """Pages are being written: the first of the intake under way, if any,
    is its I10 instant. How long that intake had run when its first page was
    written, in microseconds on the intake's own clock — stored on the pages
    (``Page.intake_us``), so the doctor reads what the intake measured; None
    with no intake under way (a later escalation step's pages)."""
    held = _INTAKE.get()
    if held is None:
        return None
    if held.paged_ns is None:
        held.paged_ns = time.monotonic_ns()
    return (held.paged_ns - held.started_ns) // 1000


def step_fired(late: timedelta) -> None:
    """An escalation step fired ``late`` after it was due."""
    _step_lag.observe(max(late.total_seconds(), 0.0))


async def refresh_gauges(db: Database, *, force: bool = False) -> bool:
    """Count the open work across organizations into the gauges, unless they
    were counted within :data:`GAUGE_REFRESH`; whether they were counted.

    A database error is logged and answered False: the gauges keep their last
    counts and the scrape still serves everything else (row C43); they are
    marked counted only once every count succeeded, so the next scrape tries
    again. One count runs at a time: a scrape arriving while another counts
    serves the last counts (row C54)."""
    now = time.monotonic_ns()
    if not force and now - _state.refreshed_ns < GAUGE_REFRESH.total_seconds() * 1e9:
        return False
    if not _state.counting.acquire(blocking=False):
        return False
    try:
        await _count_open_work(db)
    except DatabaseError as exc:
        logger.error(
            "the open-work gauges were not counted (they keep their last "
            "counts): {error}",
            error=exc,
        )
        return False
    finally:
        _state.counting.release()
    _state.refreshed_ns = now
    return True


async def _count_open_work(db: Database) -> None:
    counted = {
        (row["state"], row["urgency"]): int(row["n"])
        for row in await Incident.objects.unscoped()
        .using(db)
        .filter(state__in=list(_OPEN))
        .values("state", "urgency")
        .annotate(n=Count("id"))
        .all()
    }
    for state in _OPEN:
        for urgency in Urgency:
            _open_incidents.set_tuple(
                (state.value, urgency.value),
                counted.get((state.value, urgency.value), 0),
            )
    _open_alerts.set(
        await Alert.objects.unscoped()
        .using(db)
        .filter(state__in=[AlertState.TRIGGERED, AlertState.ACKNOWLEDGED])
        .count()
    )
    _running_escalations.set(
        await EscalationRun.objects.unscoped()
        .using(db)
        .filter(state=RunState.RUNNING)
        .count()
    )


def metrics_handler(
    handler: Callable[[Request], Awaitable[Response]],
    *,
    db: Callable[[], Database],
) -> Callable[[Request], Awaitable[Response]]:
    """``handler``'s exposition with the open-work gauges refreshed first --
    what the service hands ``app.mount_metrics`` (the platform's one
    ``/metrics``, which admits the scrape before this runs)."""

    async def metrics(request: Request) -> Response:
        await refresh_gauges(db())
        return await handler(request)

    return metrics


for _cls in (I10Budget, _Intake, _State):
    pin_class(_cls)
del _cls

__all__ = [
    "GAUGE_REFRESH",
    "TRACER",
    "I10Budget",
    "budget",
    "configure",
    "intake",
    "metrics_handler",
    "paged",
    "refresh_gauges",
    "step_fired",
]
