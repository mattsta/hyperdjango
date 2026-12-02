"""The helpdesk's recurring sweeps, declared on its maintenance job queue.

Four jobs concern every organization and run on a clock rather than on a
request: the SLA breach scan (every minute), closing tickets resolved long ago
(daily, 02:00), pruning each organization's activity trail to its plan's
retention (weekly, Sunday 03:00), and billing each organization's current
month of its plan (daily, 00:05 — the 1st posts the new month, every other
day finds it posted and writes nothing). Each is declared here once, by a name
that is the same in every server process, and :func:`declare_schedules` puts
all of them — with the platform's one retention sweep, for every table that
declares ``Meta.retention`` — on the queue as schedules: rows in
``jorb_schedule``, each fired once per tick however many processes serve the
helpdesk, each firing a durable job.

Every sweep runs with no tenant active and walks the organizations itself
(``for_each_tenant``), so a scheduled run is exactly the unscoped call the
sweeps are written for.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.jobs.queue import JobQueue
from hyperdjango.retention import add_retention_sweep

from ..billing import bill_current_month
from .maintenance import auto_close_resolved, cleanup_old_activity
from .sla import check_sla_breaches


@dataclass(frozen=True, slots=True)
class Sweep:
    """One recurring job: its schedule name, its work, and its cron timing."""

    name: str
    work: Callable[[], Awaitable[int]]
    cron: str


#: The helpdesk's sweeps. The names are each schedule's identity in
#: ``jorb_schedule``, so they must be the same in every process — hence
#: literal, never derived.
SWEEPS: tuple[Sweep, ...] = (
    Sweep("hyperticket.sla_breaches", check_sla_breaches, "* * * * *"),
    Sweep("hyperticket.auto_close_resolved", auto_close_resolved, "0 2 * * *"),
    Sweep("hyperticket.cleanup_old_activity", cleanup_old_activity, "0 3 * * 0"),
    Sweep("hyperticket.plan_billing", bill_current_month, "5 0 * * *"),
)


def declare_schedules(
    queue: JobQueue, sweeps: tuple[Sweep, ...] = SWEEPS
) -> tuple[str, ...]:
    """Declare ``sweeps`` and the platform's retention sweep on ``queue``;
    their names. Written to ``jorb_schedule`` when the queue starts."""
    names = [queue.schedule(s.work, cron=s.cron, name=s.name) for s in sweeps]
    # Every Meta.retention the helpdesk's tables declare (notifications among
    # them), in bounded batches, hourly.
    names.append(add_retention_sweep(queue))
    return tuple(names)


__all__ = ["SWEEPS", "Sweep", "declare_schedules"]
