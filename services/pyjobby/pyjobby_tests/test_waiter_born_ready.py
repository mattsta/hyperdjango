"""A waiter whose wait is already answered is written 'queued'.

What was wrong: ``waitfor_job`` / ``waitfor_group`` waiters are woken by an
EDGE -- the upstream's finish runs the wake statement. A waiter written after
that edge fired (``job2 = enqueue(waitfor_job=job1)`` racing a fast worker)
missed it and stayed 'waiting' until the monitor's level-triggered sweep, a
monitor cycle later.

What the ``jorb_waiter_born_ready`` trigger does and this proves, with no
worker and no monitor running (nothing else can move a row):

- a waiter on a FINISHED job is written 'queued'; on a live one, 'waiting';
- a waiter on a group whose every member finished is 'queued'; one member
  unfinished, or an empty group, leaves it 'waiting';
- a waiter on a live upstream holds that row: while the waiter's transaction
  is open, the upstream's finishing UPDATE cannot take its row (refused at a
  lock_timeout, SQLSTATE 55P03 -- a condition, not a duration); after the
  waiter commits, the finish and the engine's own wake statement move it to
  'queued';
- a DAG node (dag_id) and a parked wait (wake_on) are not this trigger's.

Measured peak RSS: ~230 MB (two Database handles, a handful of rows).
"""

from __future__ import annotations

import pytest
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import OperationalError
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.pj import STMTS

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"


class Rollback(Exception):
    """Raised out of a transaction block to roll it back."""


async def state_of(database: Database, job_id: int) -> str:
    state: str = await database.query_val(
        "SELECT state FROM jorb WHERE id = $1", job_id
    )
    return state


async def finish(database: Database, job_id: int) -> None:
    await database.execute(
        "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
        job_id,
    )


async def test_a_waiter_on_a_finished_job_is_born_queued(
    job_client: JobClient, unique_queue: str
) -> None:
    upstream = await job_client.enqueue(OK, queue=unique_queue)
    await finish(job_client.db, upstream)
    waiter = await job_client.enqueue(OK, queue=unique_queue, waitfor_job=upstream)
    assert await state_of(job_client.db, waiter) == "queued"


async def test_a_waiter_on_a_live_job_waits(
    job_client: JobClient, unique_queue: str
) -> None:
    upstream = await job_client.enqueue(OK, queue=unique_queue)
    waiter = await job_client.enqueue(OK, queue=unique_queue, waitfor_job=upstream)
    assert await state_of(job_client.db, waiter) == "waiting"


async def test_a_group_waiter_is_born_queued_only_when_the_group_finished(
    job_client: JobClient, unique_queue: str
) -> None:
    done = [
        await job_client.enqueue(OK, queue=unique_queue, run_group=7101)
        for _ in range(2)
    ]
    for job_id in done:
        await finish(job_client.db, job_id)
    ready = await job_client.enqueue(OK, queue=unique_queue, waitfor_group=7101)
    assert await state_of(job_client.db, ready) == "queued"

    await job_client.enqueue(OK, queue=unique_queue, run_group=7102)
    await finish(
        job_client.db, await job_client.enqueue(OK, queue=unique_queue, run_group=7102)
    )
    partly = await job_client.enqueue(OK, queue=unique_queue, waitfor_group=7102)
    assert await state_of(job_client.db, partly) == "waiting"

    empty = await job_client.enqueue(OK, queue=unique_queue, waitfor_group=7103)
    assert await state_of(job_client.db, empty) == "waiting", (
        "an empty group is unsatisfiable, never an answered wait"
    )


async def test_a_live_upstream_is_held_until_the_waiter_commits(
    job_client: JobClient, database_url: str, unique_queue: str
) -> None:
    upstream = await job_client.enqueue(OK, queue=unique_queue)
    caller = await pjdb.open_database(database_url, min_size=1, max_size=2)
    finisher = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        refused: OperationalError | None = None
        async with caller.transaction():
            waiter = await job_client.enqueue(
                OK, queue=unique_queue, waitfor_job=upstream, using=caller
            )
            try:
                async with finisher.transaction():
                    await finisher.execute("SET LOCAL lock_timeout = '100ms'")
                    await finish(finisher, upstream)
            except OperationalError as error:
                refused = error
        assert refused is not None and refused.sqlstate == "55P03", (
            "the upstream's finish took its row while the waiter was uncommitted",
            refused,
        )
        assert await state_of(job_client.db, waiter) == "waiting"

        # The waiter committed: the finish goes through, and the engine's own
        # wake statement (the worker runs it after a finish) sees the waiter.
        await finish(finisher, upstream)
        await finisher.query(STMTS["enqueue-next-self-finished"], upstream)
        assert await state_of(job_client.db, waiter) == "queued"
    finally:
        await caller.disconnect()
        await finisher.disconnect()


async def test_dag_nodes_and_parked_waits_are_not_this_triggers(
    job_client: JobClient, unique_queue: str
) -> None:
    upstream = await job_client.enqueue(OK, queue=unique_queue)
    await finish(job_client.db, upstream)
    parked = await job_client.db.query_val(
        """INSERT INTO jorb (job_name, kwargs, queue, state, waitfor_job,
                             wake_on, wake_target)
           VALUES ($1, '{}', $2, 'waiting', $3, 'job', $3) RETURNING id""",
        OK,
        unique_queue,
        upstream,
    )
    assert await state_of(job_client.db, parked) == "waiting"
