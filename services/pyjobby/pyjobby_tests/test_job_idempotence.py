"""``Job.idempotent`` and ``Job.retry_on``: the retries a job's class refuses.

pyjobby is at-least-once by default: a job whose worker was lost mid-run is
requeued, a timed-out attempt retried. A class declaring ``idempotent =
False`` says a second run is NOT harmless, so

- the worker stamps that on the row's ``idempotent`` column as the job
  starts running (the monitor is SQL and never sees the class);
- the monitor's dead-worker sweep dead-letters such a RUNNING row instead of
  requeueing it, naming why -- and still requeues a CLAIMED one, which never
  ran job code;
- a timeout is not retried when the attempt may still be running: a sync
  job's thread on the worker, any attempt the monitor finds past its
  deadline.

``retry_on`` dead-letters a failure whose exception is outside the filter at
once, its reason in the row's error.
"""

from __future__ import annotations

import datetime
import time

from hyperdjango.jobs import Job
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.monitor import sweep_dead_workers, sweep_timed_out_jobs

from pyjobby_tests.utils.claims import CLAIM_HOST

from .conftest import wait_for_job_state

HERE = "pyjobby_tests.test_job_idempotence"


class FailsOnValue(Job):
    retry_on = (KeyError,)

    def task(self, raise_key: bool) -> None:
        raise KeyError("transient") if raise_key else ValueError("a bug")


class SlowAndNotIdempotent(Job):
    idempotent = False
    timeout_seconds = 1

    def task(self) -> None:
        time.sleep(3)


class SlowAndIdempotent(Job):
    timeout_seconds = 1

    def task(self) -> None:
        time.sleep(3)


class NotIdempotent(Job):
    idempotent = False

    def task(self) -> str:
        return "done"


async def test_a_failure_outside_retry_on_dead_letters_at_once(
    client, live_worker, unique_queue
):
    await live_worker()
    job_id = await client.enqueue(
        f"{HERE}.FailsOnValue", queue=unique_queue, raise_key=False, max_attempts=5
    )
    row = await wait_for_job_state(client.db, job_id, ("dead_lettered",), timeout=20)
    assert row["error_count"] == 1
    assert "ValueError is not in retry_on (KeyError)" in row["error_message"]


async def test_a_failure_inside_retry_on_is_retried(client, live_worker, unique_queue):
    await live_worker()
    job_id = await client.enqueue(
        f"{HERE}.FailsOnValue",
        queue=unique_queue,
        raise_key=True,
        max_attempts=2,
        retry_delay_seconds=0,
    )
    row = await wait_for_job_state(client.db, job_id, ("dead_lettered",), timeout=30)
    assert row["error_count"] == 2, "retried up to its budget, then dead-lettered"
    assert "retry_on" not in row["error_message"]


async def test_a_non_idempotent_sync_timeout_is_not_retried(
    client, live_worker, unique_queue
):
    await live_worker()
    job_id = await client.enqueue(
        f"{HERE}.SlowAndNotIdempotent", queue=unique_queue, max_attempts=5
    )
    row = await wait_for_job_state(client.db, job_id, ("dead_lettered",), timeout=30)
    assert row["error_count"] == 1
    assert "not idempotent" in row["error_message"]


async def test_an_idempotent_sync_timeout_is_retried(client, live_worker, unique_queue):
    await live_worker()
    job_id = await client.enqueue(
        f"{HERE}.SlowAndIdempotent",
        queue=unique_queue,
        max_attempts=2,
        retry_delay_seconds=0,
    )
    row = await wait_for_job_state(client.db, job_id, ("dead_lettered",), timeout=40)
    assert row["error_count"] == 2
    assert "not idempotent" not in row["error_message"]


async def test_a_running_non_idempotent_job_is_stamped(
    client, live_worker, unique_queue
):
    await live_worker()
    stamped = await client.enqueue(f"{HERE}.NotIdempotent", queue=unique_queue)
    plain = await client.enqueue("pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue)
    for job_id in (stamped, plain):
        await wait_for_job_state(client.db, job_id, ("finished",))
    rows = {
        r["id"]: r
        for r in await client.db.query(
            "SELECT id, idempotent, admin_data FROM jorb WHERE id = ANY($1::bigint[])",
            [stamped, plain],
        )
    }
    assert rows[stamped]["idempotent"] is False
    assert rows[plain]["idempotent"] is True
    # the stamp is a column; the caller's annotations are untouched
    assert rows[stamped]["admin_data"] == {}


async def _orphan(db, job_ids: list[int], state: str, queue: str) -> None:
    """Hand the jobs to a worker whose heartbeat is an hour stale."""
    worker_id = await db.query_val(
        """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
           VALUES ($1, 1, $2, now() - interval '1 hour') RETURNING id""",
        CLAIM_HOST,
        queue,
    )
    await db.execute(
        """UPDATE jorb SET state = $3, worker_id = $2, claimed_at = now()
            WHERE id = ANY($1::bigint[])""",
        job_ids,
        worker_id,
        state,
    )


async def test_the_dead_worker_sweep_dead_letters_a_lost_non_idempotent_run(
    db_pool, unique_queue
):
    client = JobClient(db_pool)
    lost = await client.enqueue(f"{HERE}.NotIdempotent", queue=unique_queue)
    # An annotation spelled like the old stamp is the caller's, not the
    # engine's: the sweep reads the column, so this row is requeued.
    redo = await client.enqueue(
        f"{HERE}.NotIdempotent",
        queue=unique_queue,
        admin_data={"idempotent": False},
    )
    claimed_only = await client.enqueue(f"{HERE}.NotIdempotent", queue=unique_queue)
    await db_pool.execute(
        "UPDATE jorb SET idempotent = FALSE WHERE id = ANY($1::bigint[])",
        [lost, claimed_only],
    )
    await _orphan(db_pool, [lost, redo], "running", unique_queue)
    await _orphan(db_pool, [claimed_only], "claimed", unique_queue)

    handled = await sweep_dead_workers(db_pool, liveness_grace_seconds=1)

    states = {
        r["id"]: r
        for r in await db_pool.query(
            "SELECT id, state, error_message FROM jorb WHERE id = ANY($1::bigint[])",
            [lost, redo, claimed_only],
        )
    }
    assert handled == 3
    assert states[lost]["state"] == "dead_lettered"
    assert "not idempotent" in states[lost]["error_message"]
    assert states[redo]["state"] == "queued", "no stamp: requeued as always"
    assert states[claimed_only]["state"] == "queued", "never ran: requeued"


async def test_the_timeout_sweep_dead_letters_a_non_idempotent_job(
    db_pool, unique_queue
):
    client = JobClient(db_pool)
    stamped = await client.enqueue(f"{HERE}.NotIdempotent", queue=unique_queue)
    plain = await client.enqueue(f"{HERE}.NotIdempotent", queue=unique_queue)
    await db_pool.execute(
        "UPDATE jorb SET idempotent = FALSE WHERE id = $1",
        stamped,
    )
    await db_pool.execute(
        """UPDATE jorb SET state = 'running', timeout_at = now() - $2::interval
            WHERE id = ANY($1::bigint[])""",
        [stamped, plain],
        datetime.timedelta(minutes=1),
    )

    await sweep_timed_out_jobs(db_pool)

    states = {
        r["id"]: r
        for r in await db_pool.query(
            "SELECT id, state, error_message FROM jorb WHERE id = ANY($1::bigint[])",
            [stamped, plain],
        )
    }
    assert states[stamped]["state"] == "dead_lettered"
    assert "not idempotent" in states[stamped]["error_message"]
    assert states[plain]["state"] == "queued"
