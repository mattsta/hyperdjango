"""HyperNews's recurring jobs, declared on its maintenance job queue.

Ranking, analytics and housekeeping run on a clock rather than on a request:
the hot/controversy/velocity refresh (every minute), the voting-ring scan and
the forum-counter reconciliation (every ten minutes), and the vote-graph
analytics (daily). Vote events expire by their model's ``Meta.retention``,
swept by the platform's one retention job added beside these. Each is
declared here once, by a name that is the same in every server process, and
:func:`declare_schedules` puts all of them on the queue as schedules: rows in
``jorb_schedule``, each fired once per tick however many processes serve the
site, each firing a durable job on the queue's workers — no thread or event
loop of the service's own. A pass that runs long (the daily graph analytics
on a large vote history) is not fired again beside itself: a schedule runs at
most one job at a time.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.counters import reconcile_counters
from hyperdjango.database import get_db
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.retention import add_retention_sweep
from hyperdjango.types import JSONValue

from .models import Forum
from .voting import (
    refresh_hot_scores,
    run_graph_analytics,
    run_ring_detection,
)


async def reconcile_forum_counts() -> dict[str, int]:
    """Put every forum counter a write went around back to its rows.

    The counters are kept by the database with each write
    (``Meta.counters``); this is the platform's repair verb for one written
    some other way. Returns how many forums each counter was fixed on.
    """
    fixed = await reconcile_counters(Forum)
    return {
        "subscribers_fixed": sum(1 for d in fixed if d.column == "subscriber_count"),
        "posts_fixed": sum(1 for d in fixed if d.column == "post_count"),
    }


async def refresh_rankings() -> None:
    """Recompute hot score, controversy and velocity for recent posts."""
    await refresh_hot_scores(get_db())


async def detect_rings() -> None:
    """Scan the vote graph for reciprocal voting rings."""
    await run_ring_detection(get_db())


async def refresh_vote_graph() -> None:
    """Affinity, centrality and community detection over the vote graph."""
    await run_graph_analytics(get_db())


@dataclass(frozen=True, slots=True)
class Recurring:
    """One recurring job: its schedule name, its work, and its period."""

    name: str
    work: Callable[[], Awaitable[JSONValue]]
    every_seconds: int


#: The site's jobs. The names are each schedule's identity in
#: ``jorb_schedule``, so they must be the same in every process — hence
#: literal, never derived.
JOBS: tuple[Recurring, ...] = (
    Recurring("hypernews.refresh_rankings", refresh_rankings, 60),
    Recurring("hypernews.detect_rings", detect_rings, 600),
    Recurring("hypernews.reconcile_forum_counts", reconcile_forum_counts, 600),
    Recurring("hypernews.refresh_vote_graph", refresh_vote_graph, 86400),
)


def declare_schedules(
    queue: JobQueue, jobs: tuple[Recurring, ...] = JOBS
) -> tuple[str, ...]:
    """Declare ``jobs`` and the platform's retention sweep on ``queue``;
    their names. Written to ``jorb_schedule`` when the queue starts."""
    names = [
        queue.schedule(job.work, every_seconds=job.every_seconds, name=job.name)
        for job in jobs
    ]
    # Every Meta.retention the site declares (vote events), in bounded
    # batches, hourly.
    names.append(add_retention_sweep(queue))
    return tuple(names)


__all__ = ["JOBS", "Recurring", "declare_schedules", "reconcile_forum_counts"]
