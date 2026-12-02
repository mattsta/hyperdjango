"""
Comprehensive integration tests for pj.py Worker (schema v1).

Tests the core worker machinery with LIVE database operations.
NO MOCKS - real job execution, real database, the real claim/finish/crash
statements from hyperdjango.jobs.pj.STMTS.
"""

import asyncio
import re

import pytest
from hyperdjango.database import jsonb_param
from hyperdjango.jobs import db
from hyperdjango.jobs.pj import STMTS, Job, Worker

from pyjobby_tests.utils.factories import enqueue

pytestmark = pytest.mark.asyncio


# ============================================================================
# Test Job Classes for Worker Integration Testing
# ============================================================================


class SimpleTestJob(Job):
    """Simple synchronous test job."""

    def task(self, value: str):
        """Simple task that returns the value."""
        return f"processed: {value}"


class AsyncTestJob(Job):
    """Async test job."""

    async def task(self, delay: float = 0.1):
        """Async task with optional delay."""
        await asyncio.sleep(delay)
        return "async_complete"


class FailingJob(Job):
    """Job that always fails."""

    def task(self):
        raise ValueError("Intentional test failure")


class TimeoutJob(Job):
    """Job that times out."""

    timeout_seconds = 1  # 1 second timeout

    async def task(self):
        await asyncio.sleep(10)  # Sleep longer than timeout
        return "should_not_reach"


async def claim(
    conn,
    queue,
    *,
    pid=12345,
    host="test-node",
    caps=(),
    priority_ceiling=1000,
    app_version: str | None = None,
):
    """Claim the next job on `queue` via the REAL claim statement."""
    return await conn.query_one(
        STMTS["claim"],
        pid,
        host,
        queue,
        list(caps),
        priority_ceiling,
        None,
        app_version,
    )


# ============================================================================
# Test Worker Connection and Initialization
# ============================================================================


class TestWorkerInitialization:
    """Test Worker initialization with live database."""

    async def test_worker_database_connection(self, database_url, worker_params):
        """Worker opens its one Database at its URL (the path run() takes),
        and jsonb comes back as Python values with no codec registered."""
        system = Worker(database_url=database_url, **worker_params)

        await system._open_database()
        try:
            assert system.database is not None
            assert system._owns_database
            row = await system.database.query_val("SELECT '{\"a\": 1}'::jsonb")
            assert row == {"a": 1}
        finally:
            assert system.database is not None
            await system.database.disconnect()

    async def test_every_worker_statement_prepares_against_the_schema(self, db_pool):
        """Every statement in STMTS parses and type-checks against the
        installed schema: each is PREPAREd server-side (what a client-side
        prepare asked the server to do) and deallocated again. pg.zig caches
        prepared statements itself, so there are no statement objects to hold."""
        assert STMTS
        for name, statement in STMTS.items():
            handle = "pj_check_" + re.sub(r"\W", "_", name)
            await db_pool.execute(f"PREPARE {handle} AS {statement}")
            await db_pool.execute(f"DEALLOCATE {handle}")


# ============================================================================
# Test Job Polling and Claiming
# ============================================================================


class TestJobPollingAndClaiming:
    """Test worker job claiming with the real claim statement."""

    async def test_worker_claims_job(self, db_pool, unique_queue):
        """Test worker can claim a job from the queue."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {"value": "test"},
            unique_queue,
        )

        claimed = await claim(conn, unique_queue, pid=4242)

        assert claimed is not None
        assert claimed["id"] == job_id
        assert claimed["state"] == "claimed"
        assert claimed["worker_pid"] == 4242
        assert claimed["worker_host"] == "test-node"
        assert claimed["run_epoch"] == 1  # bumped on claim

    async def test_worker_skips_jobs_not_in_queue(self, db_pool, unique_queue):
        """Test worker doesn't claim jobs from other queues."""
        other_queue = f"{unique_queue}_high"
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            other_queue,
        )

        # Claim from unique_queue only — must not see the other queue
        claimed = await claim(conn, unique_queue)
        assert claimed is None

        # Verify job still queued
        state = await conn.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        assert state == "queued"


# ============================================================================
# Test Job Execution
# ============================================================================


class TestJobExecution:
    """Test actual job execution with live database and worker."""

    async def test_execute_simple_sync_job(
        self, db_pool, database_url, worker_params, unique_queue
    ):
        """Test executing a simple synchronous job."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {"value": "test123"},
            unique_queue,
        )
        claimed = await claim(conn, unique_queue)
        assert claimed["id"] == job_id
        epoch = claimed["run_epoch"]

        system = Worker(database_url=database_url, **worker_params)

        # Instantiate job class with the claimed row
        job_instance = SimpleTestJob(s=system, job=dict(claimed))
        result = job_instance.perform()

        assert result == "processed: test123"

        # Mark as finished via the real (epoch-fenced) statement
        await conn.execute(STMTS["finished"], job_id, jsonb_param(result), epoch)

        final_job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert final_job["state"] == "finished"
        assert final_job["result"] == "processed: test123"

    async def test_execute_async_job(
        self, db_pool, database_url, worker_params, unique_queue
    ):
        """Test executing an async job."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.AsyncTestJob",
            {"delay": 0.1},
            unique_queue,
        )
        claimed = await claim(conn, unique_queue)
        epoch = claimed["run_epoch"]

        system = Worker(database_url=database_url, **worker_params)

        # Execute async job
        job_instance = AsyncTestJob(s=system, job=dict(claimed))
        resultStageA = job_instance.perform()

        assert asyncio.iscoroutine(resultStageA)
        result = await resultStageA

        assert result == "async_complete"

        await conn.execute(STMTS["finished"], job_id, jsonb_param(result), epoch)

        final_job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert final_job["state"] == "finished"


# ============================================================================
# Test Error Handling and Retries
# ============================================================================


class TestJobErrorHandling:
    """Test job error handling and retry logic."""

    async def test_job_failure_marks_crashed(
        self, db_pool, database_url, worker_params, unique_queue
    ):
        """Test that failing jobs can be dead-lettered (state 'dead_lettered')."""
        conn = db_pool
        job_id = await enqueue(
            conn,
            unique_queue,
            "pyjobby_tests.test_pj_worker_integration.FailingJob",
            {},
            {"max_attempts": 3},
        )
        claimed = await claim(conn, unique_queue)
        epoch = claimed["run_epoch"]

        system = Worker(database_url=database_url, **worker_params)

        # Try to execute failing job
        job_instance = FailingJob(s=system, job=dict(claimed))
        error_message = None
        try:
            job_instance.perform()
        except ValueError as e:
            error_message = str(e)

        assert error_message == "Intentional test failure"

        # Dead-letter via the real statement (increments error_count)
        await conn.execute(
            STMTS["dead_lettered"], job_id, error_message, "Traceback...", epoch
        )

        final_job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert final_job["state"] == "dead_lettered"
        assert final_job["error_count"] == 1
        assert "Intentional test failure" in final_job["error_message"]

    async def test_job_retry_on_failure(self, db_pool, unique_queue):
        """A failed attempt requeues the SAME row with backoff."""
        from datetime import timedelta

        conn = db_pool
        job_id = await enqueue(
            conn,
            unique_queue,
            "pyjobby_tests.test_pj_worker_integration.FailingJob",
            {},
            {"max_attempts": 5},
        )
        claimed = await claim(conn, unique_queue)

        # Same-row retry with a 1-second backoff
        await conn.execute(
            STMTS["retry"],
            job_id,
            timedelta(seconds=1),
            "Intentional test failure",
            "Traceback...",
            claimed["run_epoch"],
        )

        job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert job["state"] == "queued"
        assert job["error_count"] == 1
        assert job["run_at"] is not None

        # one row only — retries never create copies
        total = await conn.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
        )
        assert total == 1


# ============================================================================
# Test Timeout Handling
# ============================================================================


class TestJobTimeoutHandling:
    """Test job timeout enforcement."""

    async def test_timeout_enforcement(
        self, db_pool, database_url, worker_params, unique_queue
    ):
        """Test that jobs respect timeout settings."""
        conn = db_pool
        job_id = await enqueue(
            conn,
            unique_queue,
            "pyjobby_tests.test_pj_worker_integration.TimeoutJob",
            {},
            {"timeout_seconds": 1},
        )
        claimed = await claim(conn, unique_queue)

        # Arm the (epoch-fenced) timeout deadline like the worker does:
        # it rides in the claimed -> running write itself
        from datetime import timedelta

        await conn.execute(
            STMTS["run"],
            job_id,
            claimed["run_epoch"],
            timedelta(seconds=1),
        )
        timeout_at = await conn.query_val(
            "SELECT timeout_at FROM jorb WHERE id = $1", job_id
        )
        assert timeout_at is not None

        system = Worker(database_url=database_url, **worker_params)

        # Execute with timeout
        job_instance = TimeoutJob(s=system, job=dict(claimed))
        resultStageA = job_instance.perform()

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(resultStageA, timeout=1.0)


# ============================================================================
# Test Crash Recovery (monitor-style requeue of a dead worker's job)
# ============================================================================


class TestCrashRecovery:
    """Test requeueing in-flight jobs owned by a dead worker."""

    async def test_requeue_abandoned_running_job(self, db_pool, unique_queue):
        """The monitor's requeue primitive puts an abandoned job back in
        the queue: SAME row, epoch trail preserved in history."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
        )
        claimed = await claim(conn, unique_queue, pid=99999, host="dead-node")
        await conn.execute(STMTS["run"], job_id, claimed["run_epoch"], None)

        # dead-worker recovery is the shared requeue primitive in
        # hyperdjango.jobs.db (driven by hyperdjango.jobs.monitor via the worker registry)
        requeued = await db.requeue_job(
            conn,
            job_id,
            allowed_states=("claimed", "running"),
            reset_errors=False,
        )
        assert requeued == job_id

        job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert job["state"] == "queued"

        # a fresh claim gets a HIGHER epoch, fencing out the dead attempt
        reclaimed = await claim(conn, unique_queue, pid=11111, host="live-node")
        assert reclaimed["id"] == job_id
        # the requeue fenced the abandoned attempt, then the claim
        # advanced the token again -- only the ordering is guaranteed
        assert reclaimed["run_epoch"] > claimed["run_epoch"]

        stale = await conn.query(
            STMTS["finished"], job_id, {"stale": True}, claimed["run_epoch"]
        )
        assert stale == []


# ============================================================================
# Test Job Class Loading
# ============================================================================


class TestJobClassLoading:
    """Test dynamic job class loading."""

    async def test_class_for_klass_from_name(
        self, db_pool, database_url, worker_params, unique_queue
    ):
        """Test loading job class from string name."""
        conn = db_pool
        job = await conn.query_one(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ($1, $2, $3) RETURNING *""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {"value": "test"},
            unique_queue,
        )

        system = Worker(database_url=database_url, **worker_params)

        # the real loader: resolves the dotted path, reloads the module,
        # and instantiates with (s=..., job=...)
        instance = system.classForKlassFromName(job["job_name"], job=dict(job))
        assert type(instance).__name__ == "SimpleTestJob"

        result = instance.perform()
        assert result == "processed: test"


# ============================================================================
# Test Priority and Queue Ordering
# ============================================================================


class TestJobPriorityOrdering:
    """Test that jobs are claimed in correct priority order."""

    async def test_most_urgent_priority_claimed_first(self, db_pool, unique_queue):
        """Lower priority number = more urgent: claimed first."""
        conn = db_pool
        urgent_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ($1, $2, $3, $4) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
            50,
        )
        await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ($1, $2, $3, $4) RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
            200,
        )

        claimed = await claim(conn, unique_queue)
        assert claimed["id"] == urgent_id
        assert claimed["priority"] == 50

    async def test_priority_ceiling_excludes_urgent_enough_jobs(
        self, db_pool, unique_queue
    ):
        """Jobs above the worker's priority ceiling are not claimed."""
        conn = db_pool
        await conn.execute(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ($1, $2, $3, $4)""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
            500,
        )

        assert await claim(conn, unique_queue, priority_ceiling=100) is None
        assert await claim(conn, unique_queue, priority_ceiling=1000) is not None


# ============================================================================
# Test run_at Scheduling
# ============================================================================


class TestRunAfterScheduling:
    """Test run_at delayed execution."""

    async def test_job_not_claimed_before_run_at(self, db_pool, unique_queue):
        """Test that jobs with run_at are not claimed too early."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, run_at)
               VALUES ($1, $2, $3, now() + INTERVAL '1 hour')
               RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
        )

        claimed = await claim(conn, unique_queue)
        assert claimed is None

        # Verify our job is still queued
        state = await conn.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        assert state == "queued"

    async def test_job_claimed_after_run_at_time(self, db_pool, unique_queue):
        """Test that jobs are claimed after run_at time passes."""
        conn = db_pool
        job_id = await conn.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, run_at)
               VALUES ($1, $2, $3, now() - INTERVAL '1 second')
               RETURNING id""",
            "pyjobby_tests.test_pj_worker_integration.SimpleTestJob",
            {},
            unique_queue,
        )

        claimed = await claim(conn, unique_queue)
        assert claimed is not None
        assert claimed["id"] == job_id
