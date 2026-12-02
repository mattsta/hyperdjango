"""One schedule, as every surface declares it: :class:`ScheduleSpec`.

A schedule was declared four ways with four subsets of its options: code
(``JobQueue.schedule``) could not set a priority or a capability, the front's
form could not set arguments, a capability, a timezone or a DAG target, the
CLI (``hyper jobs schedules add``) could not set a tenant or positional
arguments, and ``AdminAPI.create_schedule`` took the union as loose keywords.
Every surface now builds a :class:`ScheduleSpec` -- the whole of what a
schedule row says about what it fires, when, and how -- and
``AdminAPI.create_schedule(spec, created_by=)`` takes it.

What a tick fires is a job (``job_name``, called with ``kwargs``) or a
declared DAG (``dag_name``, each run started with ``params`` -- the name every
other way of starting a run uses: ``@dag(params=)``, ``trigger_dag(params=)``,
a backfill, ``dags trigger --params``). A spec carries the one its target
takes and refuses the other by name. The row keeps either in its ``kwargs``
column (the arguments of what it fires).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango.tenantref import TenantColumns, TenantRef
from hyperdjango.types import JSONValue

from .enqueue_rules import DEFAULT_PRIORITY
from .timing import EPOCH_ANCHOR, ScheduleTiming

#: One owned column's value as a row stores it.
type ColumnValue = JSONValue | datetime

#: A schedule's default timezone (a cron expression's wall clock).
DEFAULT_TIMEZONE = "UTC"


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    """One schedule: its name, what it fires, when, and how.

    Exactly one target: ``job_name`` (each tick enqueues it, called with
    ``kwargs``) or ``dag_name`` (each tick starts one run of the declared DAG
    for the tick, with ``params``). Exactly one timing: ``cron`` (in
    ``timezone``; five fields, or six with seconds) or ``every_seconds`` (any
    positive number, ticking at ``anchor + k * every_seconds``, ``anchor``
    the Unix epoch by default). Every other field is the row's column of the
    same name. Refused by name when constructed: two targets or none, two
    timings or none, an anchor on a cron schedule, a timezone on an interval
    one, ``params`` for a job or ``kwargs`` for a DAG."""

    name: str
    job_name: str | None = None
    dag_name: str | None = None
    cron: str | None = None
    every_seconds: float | None = None
    anchor: datetime | None = None
    timezone: str = DEFAULT_TIMEZONE
    queue: str = "default"
    #: A job target's arguments, by name.
    kwargs: Mapping[str, JSONValue] = field(default_factory=dict)
    #: A DAG target's run params.
    params: Mapping[str, JSONValue] = field(default_factory=dict)
    priority: int = DEFAULT_PRIORITY
    #: The worker capability every fired job needs (None: any worker).
    capability: str | None = None
    #: The tenant every fired job runs inside (unscoped by default).
    tenant: TenantRef | None = None
    enabled: bool = True
    max_active_runs: int = 1
    jitter_seconds: int = 0
    backfill_limit: int = 0
    #: None: no backpressure check.
    backpressure_threshold: int | None = 1000
    disable_after_failures: int = 5
    description: str | None = None

    def __post_init__(self) -> None:
        if (self.job_name is None) == (self.dag_name is None):
            raise ValueError(
                "a schedule fires a job or a DAG: give exactly one of job_name "
                "and dag_name"
            )
        if self.dag_name is not None and self.kwargs:
            raise ValueError(
                "a DAG schedule's runs take params by name: give params=, not kwargs="
            )
        if self.job_name is not None and self.params:
            raise ValueError(
                "params= are a DAG run's; a job schedule's arguments are kwargs="
            )
        if self.cron is not None and self.anchor is not None:
            raise ValueError("anchor= counts every_seconds' ticks; a cron has none")
        if self.every_seconds is not None and self.timezone != DEFAULT_TIMEZONE:
            raise ValueError(
                "every_seconds ticks are instants counted from anchor; a timezone "
                "says nothing about them (give the anchor the phase you mean)"
            )
        # The timing is checked where it is declared, by name.
        _timing(self)

    @property
    def timing(self) -> ScheduleTiming:
        """The timing, validated (a malformed cron or zone, a non-positive
        interval, both forms or neither, refused by name)."""
        return _timing(self)

    @property
    def arguments(self) -> dict[str, JSONValue]:
        """What the row's ``kwargs`` column holds: the job's arguments, or
        the DAG run's params."""
        return dict(self.params if self.dag_name is not None else self.kwargs)

    def fields(self) -> dict[str, ColumnValue]:
        """The fields a declaration in code OWNS, as the row stores them --
        everything but whether it is enabled (operational state: an operator
        disabling it, the engine disabling it, which a sync never undoes)."""
        timing = self.timing
        kind, tenant_id, hierarchy, slug = TenantColumns.of(self.tenant).as_params()
        return {
            "job_name": self.job_name,
            "dag_name": self.dag_name,
            "kwargs": self.arguments,
            "queue": self.queue,
            "priority": self.priority,
            "capability": self.capability,
            "cron": timing.cron,
            "every_seconds": timing.every_seconds,
            "anchor": timing.anchor,
            "timezone": timing.timezone,
            "tenant_kind": kind,
            "tenant_id": tenant_id,
            "tenant_hierarchy": list(hierarchy),
            "tenant_slug": slug,
            "max_active_runs": self.max_active_runs,
            "jitter_seconds": self.jitter_seconds,
            "backfill_limit": self.backfill_limit,
            "backpressure_threshold": self.backpressure_threshold,
            "disable_after_failures": self.disable_after_failures,
            "description": self.description,
        }


def _timing(spec: ScheduleSpec) -> ScheduleTiming:
    if (spec.cron is None) == (spec.every_seconds is None):
        raise ValueError(
            "a schedule fires on a cron expression or an interval: give exactly "
            "one of cron and every_seconds"
        )
    if spec.cron is not None:
        return ScheduleTiming.from_cron(spec.cron, spec.timezone)
    return ScheduleTiming.from_every(
        float(spec.every_seconds or 0),
        EPOCH_ANCHOR if spec.anchor is None else spec.anchor,
    )


__all__ = ["DEFAULT_TIMEZONE", "ColumnValue", "ScheduleSpec"]
