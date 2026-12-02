"""The engine's in-process counters move on their events.

Three families (hyperdjango/jobs/metrics.py):

- ``hyperdjango_jobs_claimed_total{how}`` -- ``fresh`` for each job a worker's
  claim returns, ``reclaimed`` for each in-flight job the monitor takes back
  from a lost worker (a stale heartbeat, a claim stranded in 'claimed'),
  requeued or -- running and not idempotent -- dead-lettered; ``released``
  for each claim a live worker puts back because its answer was lost with
  the database connection (no worker was lost: not counted as reclaimed);
- ``hyperdjango_jobs_attempts_total{outcome}`` -- finished / retried / dead_lettered /
  cancelled, counted where the outcome was recorded (the worker, and the
  monitor's timeout and lost-worker sweeps), and only when it landed;
- ``hyperdjango_jobs_attempts_superseded_total`` -- an attempt whose outcome the
  epoch fence refused because the job was taken from its worker mid-run.

Each test reads the counter before and after the one event it drives, so the
process-wide counters other files bump do not matter. Telemetry is enabled
for the file (the counters are no-ops while it is off, by design).

Measured peak RSS: 200 MB (one Database, a handful of rows per test).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from hyperdjango import telemetry
from hyperdjango.database import Database
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.metrics import (
    ATTEMPT_CANCELLED,
    ATTEMPT_DEAD_LETTERED,
    ATTEMPT_FINISHED,
    ATTEMPT_RETRIED,
    ATTEMPTS_SUPERSEDED,
    CLAIM_FRESH,
    CLAIM_RECLAIMED,
    CLAIM_RELEASED,
    JOB_ATTEMPTS,
    JOBS_CLAIMED,
)
from hyperdjango.jobs.monitor import (
    sweep_dead_workers,
    sweep_stuck_claims,
    sweep_timed_out_jobs,
)
from hyperdjango.jobs.pj import Worker

from pyjobby_tests.test_monitor import get_job, insert_job, insert_worker

from .utils.claims import claim_once

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"
FAIL = "pyjobby_tests.dxe_jobs.FailJob"


@pytest.fixture(autouse=True)
def telemetry_on() -> Iterator[None]:
    was_enabled = telemetry.is_enabled()
    telemetry.enable()
    try:
        yield
    finally:
        if not was_enabled:
            telemetry.disable()


def claimed(how: tuple[str, ...]) -> int:
    return JOBS_CLAIMED.value(how) or 0


def attempts(outcome: tuple[str, ...]) -> int:
    return JOB_ATTEMPTS.value(outcome) or 0


@pytest.fixture
def worker(
    database: Database, installed_schema: str, worker_params: dict[str, Any]
) -> Iterator[Worker]:
    system = Worker(database_url=installed_schema, database=database, **worker_params)
    try:
        yield system
    finally:
        system.stop = True
        if system._threads is not None:
            system._threads.shutdown(wait=True)


class TestClaims:
    async def test_a_workers_claim_counts_fresh(
        self, worker: Worker, client: JobClient, unique_queue: str
    ):
        await client.enqueue(OK, queue=unique_queue)
        before = claimed(CLAIM_FRESH)
        reclaimed_before = claimed(CLAIM_RECLAIMED)
        ran = await worker._poll_once()
        assert ran is False, "the worker claimed nothing"
        assert claimed(CLAIM_FRESH) == before + 1
        assert claimed(CLAIM_RECLAIMED) == reclaimed_before

    async def test_an_empty_poll_counts_nothing(self, worker: Worker):
        before = claimed(CLAIM_FRESH)
        assert await worker._poll_once() is True
        assert claimed(CLAIM_FRESH) == before

    async def test_a_dead_workers_jobs_count_reclaimed(
        self, db_pool: Database, unique_queue: str
    ):
        dead = await insert_worker(db_pool, unique_queue, last_seen_age_seconds=300)
        await insert_job(db_pool, unique_queue, state="claimed", worker_id=dead)
        await insert_job(
            db_pool,
            unique_queue,
            state="running",
            worker_id=dead,
            timeout_at_offset_seconds=3600,
        )
        before = claimed(CLAIM_RECLAIMED)
        assert await sweep_dead_workers(db_pool, liveness_grace_seconds=60) == 2
        assert claimed(CLAIM_RECLAIMED) == before + 2

    async def test_a_lost_non_idempotent_run_counts_reclaimed_and_dead(
        self, db_pool: Database, unique_queue: str
    ):
        dead = await insert_worker(db_pool, unique_queue, last_seen_age_seconds=300)
        job_id = await insert_job(
            db_pool, unique_queue, state="running", worker_id=dead
        )
        await db_pool.execute(
            "UPDATE jorb SET idempotent = FALSE WHERE id = $1", job_id
        )
        reclaimed_before = claimed(CLAIM_RECLAIMED)
        dead_before = attempts(ATTEMPT_DEAD_LETTERED)
        assert await sweep_dead_workers(db_pool, liveness_grace_seconds=60) == 1
        assert (await get_job(db_pool, job_id))["state"] == "dead_lettered"
        assert claimed(CLAIM_RECLAIMED) == reclaimed_before + 1
        assert attempts(ATTEMPT_DEAD_LETTERED) == dead_before + 1

    async def test_a_live_workers_jobs_count_nothing(
        self, db_pool: Database, unique_queue: str
    ):
        live = await insert_worker(db_pool, unique_queue, last_seen_age_seconds=1)
        await insert_job(db_pool, unique_queue, state="claimed", worker_id=live)
        before = claimed(CLAIM_RECLAIMED)
        assert await sweep_dead_workers(db_pool, liveness_grace_seconds=60) == 0
        assert claimed(CLAIM_RECLAIMED) == before

    async def test_a_stranded_claim_counts_reclaimed(
        self, db_pool: Database, unique_queue: str
    ):
        job_id = await insert_job(db_pool, unique_queue, state="claimed")
        await db_pool.execute(
            "UPDATE jorb SET updated_at = now() - interval '1 hour' WHERE id = $1",
            job_id,
        )
        before = claimed(CLAIM_RECLAIMED)
        assert await sweep_stuck_claims(db_pool, claimed_grace_seconds=60) == 1
        assert claimed(CLAIM_RECLAIMED) == before + 1

    async def test_a_live_workers_lost_claim_counts_released_not_reclaimed(
        self, worker: Worker, db_pool: Database, unique_queue: str
    ):
        """A claim whose answer was lost with the connection is put back by
        the live worker that holds it: ``released``. ``reclaimed`` stays the
        monitor's word for a lost worker's job, so an alert on it does not
        fire on every database restart."""
        worker.worker_id = await insert_worker(
            db_pool, unique_queue, last_seen_age_seconds=1
        )
        job_id = await insert_job(
            db_pool, unique_queue, state="claimed", worker_id=worker.worker_id
        )
        released_before = claimed(CLAIM_RELEASED)
        reclaimed_before = claimed(CLAIM_RECLAIMED)
        await worker._release_lost_claims(db_pool)
        assert (await get_job(db_pool, job_id))["state"] == "queued"
        assert claimed(CLAIM_RELEASED) == released_before + 1
        assert claimed(CLAIM_RECLAIMED) == reclaimed_before


class TestAttemptOutcomes:
    async def drive(
        self, worker: Worker, client: JobClient, queue: str, job_name: str
    ) -> int:
        job_id = await client.enqueue(job_name, queue=queue, max_attempts=2)
        row = await claim_once(client.db, queue)
        assert row is not None and row["id"] == job_id
        await worker._process(dict(row))
        return job_id

    async def test_success(self, worker: Worker, client: JobClient, unique_queue: str):
        before = attempts(ATTEMPT_FINISHED)
        await self.drive(worker, client, unique_queue, OK)
        assert attempts(ATTEMPT_FINISHED) == before + 1

    async def test_retry_then_dead(
        self, worker: Worker, client: JobClient, unique_queue: str
    ):
        retry_before = attempts(ATTEMPT_RETRIED)
        dead_before = attempts(ATTEMPT_DEAD_LETTERED)
        job_id = await self.drive(worker, client, unique_queue, FAIL)
        assert attempts(ATTEMPT_RETRIED) == retry_before + 1
        assert attempts(ATTEMPT_DEAD_LETTERED) == dead_before
        await client.db.execute("UPDATE jorb SET run_at = now() WHERE id = $1", job_id)
        row = await claim_once(client.db, unique_queue)
        assert row is not None
        await worker._process(dict(row))
        assert attempts(ATTEMPT_DEAD_LETTERED) == dead_before + 1
        assert attempts(ATTEMPT_RETRIED) == retry_before + 1

    async def test_cancelled(
        self, worker: Worker, client: JobClient, unique_queue: str
    ):
        job_id = await client.enqueue(OK, queue=unique_queue)
        row = await claim_once(client.db, unique_queue)
        assert row is not None
        await client.db.execute(
            "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
        )
        before = attempts(ATTEMPT_CANCELLED)
        await worker._process(dict(row))
        assert attempts(ATTEMPT_CANCELLED) == before + 1

    async def test_the_monitors_timeout_retry_and_dead_letter(
        self, db_pool: Database, unique_queue: str
    ):
        await insert_job(
            db_pool,
            unique_queue,
            state="running",
            on_timeout="retry",
            max_attempts=5,
            timeout_at_offset_seconds=-10,
        )
        await insert_job(
            db_pool,
            unique_queue,
            state="running",
            on_timeout="fail",
            timeout_at_offset_seconds=-10,
        )
        retry_before = attempts(ATTEMPT_RETRIED)
        dead_before = attempts(ATTEMPT_DEAD_LETTERED)
        assert await sweep_timed_out_jobs(db_pool) == 2
        assert attempts(ATTEMPT_RETRIED) == retry_before + 1
        assert attempts(ATTEMPT_DEAD_LETTERED) == dead_before + 1


class TestSuperseded:
    async def test_an_attempt_whose_job_was_taken_counts_superseded_not_an_outcome(
        self, worker: Worker, client: JobClient, unique_queue: str
    ):
        job_id = await client.enqueue(OK, queue=unique_queue)
        row = await claim_once(client.db, unique_queue)
        assert row is not None
        # the monitor (or an operator) took the job: the epoch moved on
        await client.db.execute(
            "UPDATE jorb SET run_epoch = run_epoch + 1 WHERE id = $1", job_id
        )
        before = ATTEMPTS_SUPERSEDED.value()
        success_before = attempts(ATTEMPT_FINISHED)
        await worker._process(dict(row))
        assert ATTEMPTS_SUPERSEDED.value() == before + 1
        assert attempts(ATTEMPT_FINISHED) == success_before

    async def test_a_recorded_outcome_is_not_superseded(
        self, worker: Worker, client: JobClient, unique_queue: str
    ):
        await client.enqueue(OK, queue=unique_queue)
        row = await claim_once(client.db, unique_queue)
        assert row is not None
        before = ATTEMPTS_SUPERSEDED.value()
        await worker._process(dict(row))
        assert ATTEMPTS_SUPERSEDED.value() == before
