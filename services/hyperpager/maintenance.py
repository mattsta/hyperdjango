"""HyperPager's recurring work, declared on its maintenance job queue.

Today one schedule: the platform's retention sweep (``hyperdjango.retention``),
which deletes every table's rows past its ``Meta.retention`` — the raw events
once they have settled (``PagerEvent.settles_at``, row B2r) — in bounded
batches, hourly. A schedule is a row in ``jorb_schedule``, fired once per
tick however many server processes run the queue, each firing a durable job.
Later recurring jobs are declared here.
"""

from hyperdjango.jobs.queue import JobQueue
from hyperdjango.retention import add_retention_sweep


def declare_schedules(queue: JobQueue) -> tuple[str, ...]:
    """Declare the service's schedules on ``queue``; their names. Written to
    ``jorb_schedule`` when the queue starts with the app."""
    return (add_retention_sweep(queue),)


__all__ = ["declare_schedules"]
