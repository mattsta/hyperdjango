"""The retention sweep, as a job on the application's job queue.

Its own module so importing :mod:`hyperdjango.retention` (every model module
does, to declare a ``Meta.retention``) does not load the job engine;
:func:`~hyperdjango.retention.add_retention_sweep` resolves the class
(registering it) when it declares the schedule.
"""

from hyperdjango.jobs.pj import Job
from hyperdjango.logging import logger
from hyperdjango.retention import sweep_retention


class RetentionSweep(Job):
    """One pass over every declared table (:func:`~hyperdjango.retention.sweep_retention`),
    at most ``max_batches`` batches per table. Idempotent (the default): a
    batched delete of what is past its window is the same done twice, so a
    run retried or overlapping the next tick does no harm. Returns the rows
    removed, by table."""

    async def task(self, max_batches: int) -> dict[str, int]:
        result = await sweep_retention(max_batches=max_batches)
        if result.total:
            logger.info(
                "retention sweep removed {n} rows: {detail}",
                n=result.total,
                detail=result.deleted,
            )
        return dict(result.deleted)


__all__ = ["RetentionSweep"]
