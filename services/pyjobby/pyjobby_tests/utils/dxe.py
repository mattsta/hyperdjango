"""A real `Job` object driven directly, without a live worker.

Most DXE behaviour is worth testing through a running worker, because that is
what exercises claiming, binding and the retry path together. A few
properties are not: they are decisions the `Job` object makes in process --
whether a sequence has caught up to the recorded log, what the replay
decision is for a given checkpoint, where a ``StateMachineJob`` resumes --
and driving a whole worker to reach them buries the property under timing.

This gives those tests a `Job` bound to a real ``Worker`` on a real
Database, with no claim loop running. It is deliberately NOT a mock: the
statements are the real ones from ``STMTS``, the rows come back from a real
database, and the only thing missing is the worker loop around it. Every
primitive reaches its database through ``Worker._db()``, so a
``transaction()`` (and every primitive built on it -- ``send()``, the
checkpoint write) runs in the flow's transaction on that Database exactly as
it does under a worker. There is no longer a pool-bound and a
connection-bound variant: the platform Database is both.
"""

from __future__ import annotations

from typing import Any

from hyperdjango.database import Database
from hyperdjango.jobs.pj import STMTS, Job, Worker


async def bound_job[J: Job](
    database: Database,
    job_row: dict[str, Any],
    epoch: int | None = None,
    cls: type[J] = Job,  # type: ignore[assignment]
) -> J:
    """A `Job` for ``job_row`` on ``database``, bound to its recorded
    checkpoints and epoch -- the state a resume would put it in.

    Checkpoints are loaded through the same statement the worker uses.
    ``epoch`` overrides the row's ``run_epoch`` (a zombie's stale epoch).
    ``cls`` builds a SUBCLASS instead, which is what lets a test drive a real
    ``StateMachineJob.task()`` at a chosen resume point.
    """
    system = Worker(
        database_url=database.url,
        qname=job_row["queue"],
        capabilities=("test",),
        fleet_index=0,
        database=database,
        job_packages=("pyjobby_tests",),
    )
    job = cls(s=system, job=dict(job_row))
    resolved = job_row["run_epoch"] if epoch is None else epoch
    checkpoints = await database.query(STMTS["load-steps"], job_row["id"])
    job._dxe_bind(checkpoints, resolved)
    return job
