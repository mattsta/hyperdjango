"""
Comprehensive tests for pj.py Worker (schema v1).

Tests the core job processing machinery: prepared statements, claiming
(priority / capability / epoch bump), execution state transitions, the
terminal 'dead_lettered' dead letters, timeout bookkeeping, rescheduling and retry
backoff, job class loading, and what a lost connection costs (one lost
while idle: nothing, it is replaced before the next statement; one lost
mid-statement: that statement fails, never a re-send; the worker carries on).
"""

import asyncio
import contextlib
import os
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError, OperationalError
from hyperdjango.jobs import db, pj
from hyperdjango.jobs.pj import STMTS, Job, Worker
from hyperdjango.testkit.pgactivity import activity_rows
from hyperdjango.threadstart import ContextIsolatingExecutor

from pyjobby_tests import dxe_jobs

from .conftest import wait_for_job_state
from .utils.faults import backend_pids, kill_backends, new_backends

pytestmark = pytest.mark.asyncio


#: A backend running ``pg_sleep`` waits on its timer (PostgreSQL 14+).
_SLEEPING_SQL = (
    "SELECT pid FROM pg_stat_activity WHERE pid = $1 AND wait_event = 'PgSleep'"
)


async def _kill_once_sleeping(database_url: str, pid: int) -> int:
    """Terminate backend ``pid`` once it is inside ``pg_sleep``, from a
    session of its own; how many died."""
    observer = await db.open_database(database_url, min_size=1, max_size=2)
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if await activity_rows(observer, _SLEEPING_SQL, pid):
                return await kill_backends(observer, [pid])
            await asyncio.sleep(0.02)
        raise AssertionError(f"backend {pid} never reached pg_sleep")
    finally:
        await observer.disconnect()


@contextlib.asynccontextmanager
async def bound_system(database: Database, worker_params):
    """A Worker whose statements run on ``database`` (no claim loop).

    There are no prepared statement objects to build: every statement is
    ``STMTS[name]`` run through the Database, which caches its prepares."""
    yield Worker(database_url=database.url, database=database, **worker_params)


# =============================================================================
# JOB SYSTEM INITIALIZATION TESTS
# =============================================================================


class TestWorkerInitialization:
    """Test Worker initialization and setup."""

    async def test_worker_basic_init(self, database_url, worker_params):
        """Test basic Worker initialization."""
        system = Worker(database_url=database_url, **worker_params)

        assert system.qname == worker_params["qname"]
        assert system.capabilities == worker_params["capabilities"]
        assert system.fleet_index == worker_params["fleet_index"]
        assert system.poll_interval_seconds == worker_params["poll_interval_seconds"]
        assert system.priority_ceiling == worker_params["priority_ceiling"]
        assert system.max_attempts == worker_params["max_attempts"]
        assert (
            system.default_timeout_seconds == worker_params["default_timeout_seconds"]
        )
        # schema-v1 worker: registry heartbeats instead of recovery guessing
        assert system.heartbeat_interval_seconds == 10.0
        # embedded: its own resolver, the process's shared DB executor, the
        # platform's pool size
        assert system.resolver is None and system.db_offloader is None
        assert system.pool_max_size is None

    async def test_worker_statements(self):
        """Every statement the worker runs is named in STMTS (and the removed
        verbs stay gone)."""
        for name in (
            "claim",
            "get-result",
            "run",
            "finished",
            "retry",
            "dead_lettered",
            "cancelled",
            "reschedule",
            "enqueue-next-if-peer-group-is-finished",
            "enqueue-next-self-finished",
            "load-steps",
            "record-step",
            "set-event",
            "send",
            "recv",
        ):
            assert name in STMTS

        # machinery removed must stay gone: schema v1's verbs, the dead
        # "get" probe nothing executed, and "set-timeout" (the deadline
        # rides in the "run" statement itself now)
        for gone in (
            "create-retry",
            "recover-abandoned",
            "cancel",
            "crash",
            "get",
            "set-timeout",
        ):
            assert gone not in STMTS


# =============================================================================
# JOB CLAIMING TESTS
# =============================================================================


class TestJobClaiming:
    """Test job claiming logic and SQL prepared statements."""

    async def test_claim_queued_job(self, db_pool, worker_params, unique_queue):
        """Test claiming a queued job."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority,
                                 capability, run_at)
               VALUES ($1, $2, $3, $4, $5, $6, now() - INTERVAL '1 second')
               RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "queued",
            100,
            "test",
        )

        async with bound_system(db_pool, worker_params) as system:
            claimed = await system.database.query(
                STMTS["claim"],
                system.pid,
                system.node,
                unique_queue,
                ("test",),
                1000,
                None,  # not registered in jorb_worker for this unit test
                None,  # app_version (this worker advertises none)
            )

            assert len(claimed) == 1
            assert claimed[0]["id"] == job_id
            assert claimed[0]["state"] == "claimed"
            assert claimed[0]["queue"] == unique_queue
            assert claimed[0]["worker_pid"] == system.pid
            assert claimed[0]["worker_host"] == system.node
            assert claimed[0]["run_epoch"] == 1

    async def test_claim_respects_priority(self, db_pool, worker_params, unique_queue):
        """Test job claiming respects priority order."""
        await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority, run_at)
               VALUES ($1, $2, $3, $4, $5, now() - INTERVAL '1 second')
               RETURNING id""",
            "test.LowPrio",
            {},
            unique_queue,
            "queued",
            200,
        )
        high_prio_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority, run_at)
               VALUES ($1, $2, $3, $4, $5, now() - INTERVAL '1 second')
               RETURNING id""",
            "test.HighPrio",
            {},
            unique_queue,
            "queued",
            10,
        )

        async with bound_system(db_pool, worker_params) as system:
            # Claim should get most urgent job first (lower number)
            claimed = await system.database.query(
                STMTS["claim"],
                system.pid,
                system.node,
                unique_queue,
                (),
                1000,
                None,
                None,
            )

            assert len(claimed) == 1
            assert claimed[0]["id"] == high_prio_id
            assert claimed[0]["priority"] == 10

    async def test_claim_respects_capability_filter(
        self, db_pool, worker_params, unique_queue
    ):
        """Test job claiming respects capability filtering."""
        no_cap_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority, run_at)
               VALUES ($1, $2, $3, $4, $5, now() - INTERVAL '1 second')
               RETURNING id""",
            "test.NoCapability",
            {},
            unique_queue,
            "queued",
            100,
        )
        special_cap_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority,
                                 capability, run_at)
               VALUES ($1, $2, $3, $4, $5, $6, now() - INTERVAL '1 second')
               RETURNING id""",
            "test.SpecialJob",
            {},
            unique_queue,
            "queued",
            100,
            "special",
        )

        # Worker WITHOUT the special capability
        basic_worker_params = {**worker_params, "capabilities": ()}
        async with bound_system(db_pool, basic_worker_params) as system:
            claimed = await system.database.query(
                STMTS["claim"],
                system.pid,
                system.node,
                unique_queue,
                (),
                1000,
                None,
                None,
            )

            # gets the capability-free job, never the special one
            assert [r["id"] for r in claimed] == [no_cap_id]

            # nothing else claimable for this worker
            again = await system.database.query(
                STMTS["claim"],
                system.pid,
                system.node,
                unique_queue,
                (),
                1000,
                None,
                None,
            )
            assert again == []

            special = await system.database.query_one(
                "SELECT state FROM jorb WHERE id = $1", special_cap_id
            )
            assert special["state"] == "queued"


# =============================================================================
# JOB EXECUTION TESTS
# =============================================================================


class TestJobExecution:
    """Test job execution and state transitions."""

    async def test_mark_job_running(self, db_pool, worker_params, unique_queue):
        """Test marking a claimed job as running."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "claimed",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            # 'run' is epoch-fenced: this directly inserted row is at epoch 0
            await system.database.query(STMTS["run"], job_id, 0, None)

            job = await system.database.query_one(
                "SELECT state, started_at FROM jorb WHERE id = $1", job_id
            )
            assert job["state"] == "running"
            assert job["started_at"] is not None

    async def test_mark_job_success(self, db_pool, worker_params, unique_queue):
        """Test marking a job as successfully finished."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority, started_at)
               VALUES ($1, $2, $3, $4, $5, now()) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "running",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            result_data = {"output": "success", "count": 42}
            await system.database.query(STMTS["finished"], job_id, result_data, 0)

            job = await system.database.query_one(
                "SELECT state, finished_at, result FROM jorb WHERE id = $1", job_id
            )
            assert job["state"] == "finished"
            assert job["finished_at"] is not None
            assert job["result"] == result_data

    async def test_mark_job_crashed(self, db_pool, worker_params, unique_queue):
        """Test dead-lettering a job with error details."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority,
                                 started_at, error_count)
               VALUES ($1, $2, $3, $4, $5, now(), 0) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "running",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            error_msg = "Division by zero"
            error_trace = "Traceback (most recent call last):\n  File..."
            await system.database.query(
                STMTS["dead_lettered"], job_id, error_msg, error_trace, 0
            )

            job = await system.database.query_one(
                """SELECT state, error_message, error_backtrace, error_count
                   FROM jorb WHERE id = $1""",
                job_id,
            )
            assert job["state"] == "dead_lettered"
            assert job["error_message"] == error_msg
            assert job["error_backtrace"] == error_trace
            assert job["error_count"] == 1


# =============================================================================
# TIMEOUT HANDLING TESTS
# =============================================================================


class TestTimeoutHandling:
    """Test job timeout bookkeeping."""

    async def test_timeout_at_calculation(self, db_pool, worker_params, unique_queue):
        """Test timeout_at is correctly set (and epoch-fenced)."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "claimed",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            # the deadline rides in the claimed -> running write itself
            await system.database.query(
                STMTS["run"],
                job_id,
                0,
                timedelta(seconds=system.default_timeout_seconds),
            )

            job = await system.database.query_one(
                "SELECT timeout_at, started_at FROM jorb WHERE id = $1", job_id
            )
            assert job["timeout_at"] is not None
            assert job["timeout_at"] > job["started_at"]

            # a stale epoch cannot start the job again or move the deadline
            stale = await system.database.query(
                STMTS["run"], job_id, 42, timedelta(hours=99)
            )
            assert stale == []
            unchanged = await system.database.query_one(
                "SELECT timeout_at FROM jorb WHERE id = $1", job_id
            )
            assert unchanged["timeout_at"] == job["timeout_at"]


# =============================================================================
# RETRY LOGIC TESTS
# =============================================================================


class TestRetryLogic:
    """Test job retry mechanisms and error counting."""

    async def test_error_count_increments(self, db_pool, worker_params, unique_queue):
        """Test error_count increments in place on each failure."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority,
                                 started_at, error_count)
               VALUES ($1, $2, $3, $4, $5, now(), 2) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "running",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            await system.database.query(
                STMTS["dead_lettered"], job_id, "Test error", "Traceback...", 0
            )

            job = await system.database.query_one(
                "SELECT error_count FROM jorb WHERE id = $1", job_id
            )
            assert job["error_count"] == 3

    async def test_retry_requeues_same_row_with_backoff(
        self, db_pool, worker_params, unique_queue
    ):
        """A retryable failure requeues the SAME row with a delay."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority, started_at)
               VALUES ($1, $2, $3, $4, $5, now()) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "running",
            100,
        )

        async with bound_system(db_pool, worker_params) as system:
            retried = await system.database.query(
                STMTS["retry"],
                job_id,
                timedelta(seconds=30),
                "flaky",
                "Traceback...",
                0,
            )
            assert [r["id"] for r in retried] == [job_id]
            # the statement returns only the id (a retry's full row — result,
            # backtrace — was round-tripped and discarded); read the state
            # it produced from the row itself
            row = await system.database.query_one(
                "SELECT state, error_count, run_at FROM jorb WHERE id = $1",
                job_id,
            )
            assert row["state"] == "queued"
            assert row["error_count"] == 1
            assert row["run_at"] > datetime.now(UTC)

            # no copy rows were created
            rows = await system.database.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
            )
            assert rows == 1

    async def test_max_retries_dead_letters(self, db_pool, worker_params, unique_queue):
        """Test jobs exceeding max_attempts enter dead letters (stay dead-lettered)."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, priority,
                                 started_at, error_count)
               VALUES ($1, $2, $3, $4, $5, now(), $6) RETURNING id""",
            "test.Job",
            {},
            unique_queue,
            "running",
            100,
            worker_params["max_attempts"],
        )

        async with bound_system(db_pool, worker_params) as system:
            await system.database.query(
                STMTS["dead_lettered"], job_id, "Fatal error", "Traceback...", 0
            )

            job = await system.database.query_one(
                "SELECT state, error_count FROM jorb WHERE id = $1", job_id
            )
            # Terminal: 'dead_lettered' IS where the dead letters are
            assert job["state"] == "dead_lettered"
            assert job["error_count"] == worker_params["max_attempts"] + 1


# =============================================================================
# JOB CLASS LOADING TESTS
# =============================================================================


class TestJobClassLoading:
    """Test dynamic job class loading."""

    async def test_class_for_klass_from_name(self, worker_params, database_url):
        """Test loading and instantiating a job class from its dotted path."""
        system = Worker(database_url=database_url, **worker_params)

        instance = system.classForKlassFromName(
            "pyjobby_tests.dxe_jobs.OkJob", job={"kwargs": {"x": 3}}
        )
        # module is reloaded on each lookup, so compare by class name
        assert type(instance).__name__ == dxe_jobs.OkJob.__name__
        assert instance.s is system
        assert instance.job == {"kwargs": {"x": 3}}


# =============================================================================
# Job Rescheduling and Retry Strategy Tests
# =============================================================================


class TestJobRescheduling:
    """Tests for job rescheduling and retry backoff strategies."""

    async def test_reschedule_seconds(self, db_pool, worker_params, unique_queue):
        """Test reschedule() with seconds interval."""
        async with bound_system(db_pool, worker_params) as system:
            job_id = await db_pool.query_val(
                """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
                   VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                "test.Job",
                {},
                unique_queue,
                # a task can only reschedule ITSELF, so the row is running:
                # reschedule is fenced to the live attempt
                "running",
                100,
            )
            job = await db_pool.query_one("SELECT * FROM jorb WHERE id = $1", job_id)

            instance = Job(s=system, job=dict(job))

            # Reschedule 300 seconds in the future
            interval = await instance.reschedule(300, "seconds")
            assert interval == timedelta(seconds=300)

            # Verify job was pushed into the future in the database
            updated_job = await db_pool.query_one(
                "SELECT * FROM jorb WHERE id = $1", job_id
            )
            assert updated_job["state"] == "queued"
            assert updated_job["run_at"] > datetime.now(UTC) + timedelta(minutes=4)

    async def test_reschedule_with_custom_deltas(
        self, db_pool, worker_params, unique_queue
    ):
        """Test reschedule() with custom delta dict."""
        async with bound_system(db_pool, worker_params) as system:
            job_id = await db_pool.query_val(
                """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
                   VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                "test.Job",
                {},
                unique_queue,
                # a task can only reschedule ITSELF, so the row is running:
                # reschedule is fenced to the live attempt
                "running",
                100,
            )
            job = await db_pool.query_one("SELECT * FROM jorb WHERE id = $1", job_id)

            instance = Job(s=system, job=dict(job))

            # Reschedule with complex delta: 1 day + 2 hours + 30 minutes
            interval = await instance.reschedule(
                0,  # relative is ignored when deltas provided
                deltas={"days": 1, "hours": 2, "minutes": 30},
            )
            assert interval == timedelta(days=1, hours=2, minutes=30)

    async def test_reschedule_backoff_with_retry_strategy(self):
        """Test rescheduleBackoff() uses the configured retry strategy."""
        job = {
            "error_count": 3,
            "retry_strategy": "exponential",
            "retry_delay_seconds": 2,
        }
        instance = Job(s=None, job=job)

        # Formula: initial_delay * (2 ^ (attempt - 1)) = 2 * (2 ^ 2) = 8 s
        # Retry strategies add jitter (0-10% of delay) against thundering herd
        interval = await instance.rescheduleBackoff(attempt=3)
        assert timedelta(seconds=8) <= interval <= timedelta(seconds=9)

    async def test_reschedule_backoff_uses_error_count(self):
        """Test rescheduleBackoff() defaults to the job's error_count."""
        job = {
            "error_count": 5,
            "retry_strategy": "linear",
            "retry_delay_seconds": 10,
        }
        instance = Job(s=None, job=job)

        # Linear formula: initial_delay * error_count = 10 * 5 = 50 seconds
        interval = await instance.rescheduleBackoff()
        assert timedelta(seconds=50) <= interval <= timedelta(seconds=55)


# =============================================================================
# JobClass Execution Tests
# =============================================================================


class TestJobClassExecution:
    """Tests for Job.perform()."""

    async def test_job_class_run_calls_task(self, database_url, worker_params):
        """Test Job.perform() calls task() with kwargs from the job row."""
        system = Worker(database_url=database_url, **worker_params)

        class TestJob(Job):
            def task(self, **kwargs):
                # Return kwargs to verify they were passed
                return kwargs

        instance = TestJob(s=system, job={"kwargs": {"arg1": "value1", "arg2": 42}})
        assert instance.perform() == {"arg1": "value1", "arg2": 42}

    async def test_job_class_run_with_empty_kwargs(self, database_url, worker_params):
        """Test Job.perform() with empty kwargs."""
        system = Worker(database_url=database_url, **worker_params)

        class TestJob(Job):
            def task(self, **kwargs):
                return "executed"

        instance = TestJob(s=system, job={"kwargs": {}})
        assert instance.perform() == "executed"


# =============================================================================
# Error Handling and Edge Cases Tests
# =============================================================================


class TestWorkerErrorHandling:
    """Tests for error handling and edge cases in Worker."""

    async def test_request_stop_before_run_sets_the_flag(
        self, database_url, worker_params
    ):
        """Before run() has a loop there is nothing to wake: the flag is the
        whole stop, and run() checks it before every claim."""
        system = Worker(database_url=database_url, **worker_params)
        assert system.stop is False
        system.request_stop()
        assert system.stop is True

    async def test_class_not_found_error(self, database_url, worker_params):
        """classForKlassFromName() raises FileNotFoundError for missing class."""
        system = Worker(database_url=database_url, **worker_params)

        # the module exists (inside the job packages), the class doesn't
        with pytest.raises(FileNotFoundError) as exc_info:
            system.classForKlassFromName("pyjobby_tests.dxe_jobs.NonExistentJobClass")

        assert "Job class not found" in str(exc_info.value)
        assert "pyjobby_tests.dxe_jobs.NonExistentJobClass" in str(exc_info.value)

    async def test_a_connection_terminated_while_idle_is_replaced_before_the_next_statement(
        self, database_url, worker_params, unique_queue
    ):
        """A failover or an operator's ``pg_terminate_backend`` while the
        worker's connection sits idle: the server's FATAL is waiting on the
        socket, so the connection is found dead before the next statement is
        written and replaced -- no statement fails, and the worker's own
        Database heals by itself with no reconnect code in the worker."""
        database = await db.open_database(database_url, min_size=1, max_size=1)
        try:
            async with bound_system(database, worker_params) as system:
                job_id = await database.query_val(
                    """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
                       VALUES ($1, $2, $3, 'queued', 100) RETURNING id""",
                    "test.Job",
                    {},
                    unique_queue,
                )
                own = await database.query_val("SELECT pg_backend_pid()")
                observer = await db.open_database(database_url, min_size=1, max_size=2)
                try:
                    assert own in await backend_pids(observer)
                    assert await kill_backends(observer, [own]) == 1
                finally:
                    await observer.disconnect()

                result = await system.database.query(STMTS["get-result"], job_id)
                assert [r["state"] for r in result] == ["queued"]
                assert await database.query_val("SELECT pg_backend_pid()") != own
        finally:
            await database.disconnect()

    async def test_a_connection_lost_mid_statement_fails_that_statement_once(
        self, database_url, worker_params
    ):
        """What replaced the reconnect-and-replay loop: a statement whose
        connection dies while it runs raises OperationalError to its caller,
        exactly once and never re-sent (a re-sent ``pg_sleep(30)`` would not
        raise), and the NEXT statement on the same Database runs on a
        replacement connection."""
        database = await db.open_database(database_url, min_size=1, max_size=1)
        try:
            async with bound_system(database, worker_params) as system:
                own = await database.query_val("SELECT pg_backend_pid()")
                # A thread of its own, started before the statement: the
                # statement may run inline on this loop's thread and hold it
                # until the kill lands.
                killer = ContextIsolatingExecutor(
                    max_workers=1, thread_name_prefix="killer"
                )
                try:
                    killed = killer.submit(
                        asyncio.run, _kill_once_sleeping(database_url, own)
                    )
                    with pytest.raises(OperationalError):
                        await system.database.query("SELECT pg_sleep(30)")
                    assert killed.result(20.0) == 1
                finally:
                    killer.shutdown()

                assert await system.database.query_val("SELECT 41 + 1") == 42
                assert await database.query_val("SELECT pg_backend_pid()") != own
        finally:
            await database.disconnect()

    async def test_the_worker_survives_its_connections_being_killed(
        self, live_worker, unique_queue, db_pool
    ):
        """A failover under a running worker: every backend it holds is
        terminated server-side while it is parked. Its connections are found
        dead and replaced as its loops next use them (a statement caught in
        flight fails with OperationalError, which the run loop logs and polls
        past) -- the worker does not die, and the next job it is given
        finishes."""
        async with new_backends(db_pool) as born:
            worker = await live_worker()
        assert born, "the worker opened no connection of its own"
        await kill_backends(db_pool, born)

        job_id = await db_pool.query_val(
            "INSERT INTO jorb (job_name, kwargs, queue) VALUES ($1, $2, $3) "
            "RETURNING id",
            "pyjobby_tests.dxe_jobs.OkJob",
            {"x": 4},
            unique_queue,
        )
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
        assert row["result"] == {"doubled": 8}
        assert not worker.stop

    async def test_heartbeat_loop_registers_an_unregistered_worker(
        self, db_pool, worker_params
    ):
        """Registration failure at startup is a DEGRADED mode (claims carry
        no owner, enqueue wakeups are off) — it must be retried from the
        heartbeat loop, not accepted forever."""
        async with bound_system(db_pool, worker_params) as system:
            system.worker_id = None  # as after a failed startup registration
            system.heartbeat_interval_seconds = 0.05

            task = asyncio.create_task(system._heartbeat_loop())
            try:
                deadline = asyncio.get_running_loop().time() + 5.0
                while system.worker_id is None:
                    assert asyncio.get_running_loop().time() < deadline, (
                        "heartbeat loop never registered the worker"
                    )
                    await asyncio.sleep(0.05)
            finally:
                system.stop = True
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            registered = await system.database.query_one(
                "SELECT queue FROM jorb_worker WHERE id = $1", system.worker_id
            )
            assert registered["queue"] == system.qname

    async def test_client_side_misuse_raises_and_the_database_stays_usable(
        self, db_pool, worker_params
    ):
        """A wrong-arity call is a bug in the caller: it raises loudly, once
        (nothing retries it), and the Database is still usable afterwards
        (which is what the 'run' statement growing a third parameter while
        one caller kept passing two needs)."""
        async with bound_system(db_pool, worker_params) as system:
            with pytest.raises(DatabaseError):
                # missing the deadline argument
                await system.database.query(STMTS["run"], 1, 0)
            assert await system.database.query_val("SELECT 1") == 1


class TestJobClassResolution:
    """Job classes are resolved once and cached; reload is opt-in.

    Importing is a filesystem stat + compile + module execution. Doing that
    per job costs throughput and re-runs arbitrary module-level code every
    time (which is how a module containing test decorators could break a
    test run mid-flight)."""

    async def test_class_is_cached_between_lookups(self, db_pool, worker_params):
        async with bound_system(db_pool, worker_params) as system:
            first = system.resolve_job_class("pyjobby_tests.dxe_jobs.OkJob")
            second = system.resolve_job_class("pyjobby_tests.dxe_jobs.OkJob")

            # same object: the module was not re-imported
            assert first is second
            assert system._resolver.cache["pyjobby_tests.dxe_jobs.OkJob"] is first

    async def test_default_worker_does_not_reload_modules(self, db_pool, worker_params):
        async with bound_system(db_pool, worker_params) as system:
            assert system.reload_jobs is False
            before = system.resolve_job_class("pyjobby_tests.dxe_jobs.OkJob")
            # a second resolution must not produce a NEW class object, which
            # is what importlib.reload() would do
            assert system.resolve_job_class("pyjobby_tests.dxe_jobs.OkJob") is before

    async def test_unknown_class_raises_file_not_found(self, db_pool, worker_params):
        async with bound_system(db_pool, worker_params) as system:
            with pytest.raises(FileNotFoundError, match="pyjobby_tests.nope.NotAJob"):
                system.resolve_job_class("pyjobby_tests.nope.NotAJob")

    async def test_non_job_class_is_rejected(self, db_pool, worker_params):
        """A dotted path that resolves to something other than a Job is a
        configuration error, not something to instantiate blindly."""
        params = {**worker_params, "job_packages": ("json",)}
        async with bound_system(db_pool, params) as system:
            with pytest.raises(TypeError, match="not a Job subclass"):
                system.resolve_job_class("json.JSONDecoder")

    async def test_reload_flag_reimports_only_on_source_change(
        self, db_pool, worker_params, tmp_path, monkeypatch
    ):
        """With --reload, an edited module is re-imported on next lookup."""

        module_dir = tmp_path
        module_file = module_dir / "reloadable_jobs.py"
        module_file.write_text(
            "from hyperdjango.jobs.pj import Job\n\n\n"
            "class Reloadable(Job):\n"
            "    marker = 'first'\n\n"
            "    def task(self):\n"
            "        return self.marker\n"
        )
        monkeypatch.syspath_prepend(str(module_dir))
        sys.modules.pop("reloadable_jobs", None)

        async with bound_system(
            db_pool,
            {
                **worker_params,
                "reload_jobs": True,
                "job_packages": ("reloadable_jobs",),
            },
        ) as system:
            first = system.resolve_job_class("reloadable_jobs.Reloadable")
            assert first.marker == "first"

            # unchanged source: no re-import, same class object
            assert system.resolve_job_class("reloadable_jobs.Reloadable") is first

            # edit it (bump mtime explicitly; filesystem resolution varies)
            module_file.write_text(
                "from hyperdjango.jobs.pj import Job\n\n\n"
                "class Reloadable(Job):\n"
                "    marker = 'second'\n\n"
                "    def task(self):\n"
                "        return self.marker\n"
            )
            os.utime(module_file, (time.time() + 10, time.time() + 10))

            reloaded = system.resolve_job_class("reloadable_jobs.Reloadable")
            assert reloaded.marker == "second"
            assert reloaded is not first

        sys.modules.pop("reloadable_jobs", None)


class _AsyncTask(Job):
    async def task(self) -> int:
        return 1


class _AsyncGenTask(Job):
    async def task(self):  # noqa: ANN201 -- an async generator
        yield 1


class _SyncTask(Job):
    def task(self) -> int:
        return 1


class _AsyncRun(_SyncTask):
    async def perform(self) -> int:
        return 2


class _SyncRunOverAsyncTask(_AsyncTask):
    def perform(self) -> int:
        return 3


async def test_only_a_run_that_creates_a_coroutine_stays_on_the_loop():
    """An async task (or async perform) is called on the worker's loop -- calling
    it runs no job code -- and anything synchronous goes to a job thread,
    where blocking cannot stall the loop or its deadline timer."""
    assert pj._runs_on_the_loop(_AsyncTask)
    assert pj._runs_on_the_loop(_AsyncGenTask)
    assert pj._runs_on_the_loop(_AsyncRun)
    assert not pj._runs_on_the_loop(_SyncTask)
    assert not pj._runs_on_the_loop(_SyncRunOverAsyncTask)
