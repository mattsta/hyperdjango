"""
Tests for Admin API

Tests all administrative operations for job, queue, and worker management.
"""

from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs.admin_api import (
    AdminAPI,
    validate_job_name,
)
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.operating import JobNotFound, OperatingRefused
from hyperdjango.jobs.schedule_spec import ScheduleSpec
from hyperdjango.testkit import override_setting


@pytest.fixture
async def admin_api(db_connection):
    """Create AdminAPI instance with test database"""
    return AdminAPI(db_connection)


async def create_test_job(conn, **kwargs):
    """Helper to create a test job"""
    defaults = {
        "job_name": "job.test.TestJob",
        # jsonb params take dicts directly (orjson codec); kwargs/admin_data
        # are NOT NULL DEFAULT '{}' in schema v1
        "kwargs": {},
        "queue": "default",
        "state": "queued",
        "priority": 100,
    }
    defaults.update(kwargs)

    return await conn.query_val(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, priority, uid,
                          error_count, error_message)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        RETURNING id
    """,
        defaults["job_name"],
        defaults["kwargs"],
        defaults["queue"],
        defaults["state"],
        defaults["priority"],
        defaults.get("uid"),
        defaults.get("error_count", 0),
        defaults.get("error_message"),
    )


class TestJobManagement:
    """Tests for job management API"""

    async def test_list_jobs_no_filter(self, admin_api, db_connection):
        """Test listing all jobs"""
        # Create test jobs
        job1_id = await create_test_job(db_connection, job_name="job.test.Job1")
        job2_id = await create_test_job(db_connection, job_name="job.test.Job2")

        # List jobs
        jobs = await admin_api.list_jobs(limit=10)

        assert len(jobs) >= 2
        job_ids = [j["id"] for j in jobs]
        assert job1_id in job_ids
        assert job2_id in job_ids

    async def test_list_jobs_filter_by_queue(self, admin_api, db_connection):
        """Test filtering jobs by queue"""
        job1_id = await create_test_job(db_connection, queue="default")
        job2_id = await create_test_job(db_connection, queue="priority")

        # Filter by queue
        jobs = await admin_api.list_jobs(queue="priority")

        assert len(jobs) == 1
        assert jobs[0]["id"] == job2_id
        assert jobs[0]["queue"] == "priority"

    async def test_list_jobs_filter_by_state(self, admin_api, db_connection):
        """Test filtering jobs by state"""
        job1_id = await create_test_job(db_connection, state="queued")
        job2_id = await create_test_job(db_connection, state="dead_lettered")

        # Filter by state
        jobs = await admin_api.list_jobs(state="dead_lettered")

        assert len(jobs) == 1
        assert jobs[0]["id"] == job2_id
        assert jobs[0]["state"] == "dead_lettered"

    async def test_list_jobs_filter_by_uid(self, admin_api, db_connection):
        """Test filtering jobs by user ID"""
        job1_id = await create_test_job(db_connection, uid=123)
        job2_id = await create_test_job(db_connection, uid=456)

        # Filter by uid
        jobs = await admin_api.list_jobs(uid=123)

        assert len(jobs) == 1
        assert jobs[0]["id"] == job1_id
        assert jobs[0]["uid"] == 123

    async def test_list_jobs_pagination(self, admin_api, db_connection):
        """Test job list pagination"""
        # Create 5 jobs
        job_ids = []
        for i in range(5):
            job_id = await create_test_job(db_connection, job_name=f"job.test.Job{i}")
            job_ids.append(job_id)

        # Get first 2
        page1 = await admin_api.list_jobs(
            limit=2, offset=0, order_by="id", ascending=True
        )
        assert len(page1) >= 2

        # Get next 2
        page2 = await admin_api.list_jobs(
            limit=2, offset=2, order_by="id", ascending=True
        )
        assert len(page2) >= 2

        # Pages should be different
        assert page1[0]["id"] != page2[0]["id"]

    async def test_get_job(self, admin_api, db_connection):
        """Test getting single job details"""
        job_id = await create_test_job(
            db_connection,
            job_name="job.test.TestJob",
            queue="test-queue",
            priority=50,
            uid=999,
        )

        # Get job
        job = await admin_api.get_job(job_id)

        assert job is not None
        assert job["id"] == job_id
        assert job["job_name"] == "job.test.TestJob"
        assert job["queue"] == "test-queue"
        assert job["priority"] == 50
        assert job["uid"] == 999

    async def test_get_job_not_found(self, admin_api):
        """Test getting non-existent job"""
        job = await admin_api.get_job(999999)
        assert job is None

    async def test_retry_job_crashed(self, admin_api, db_connection):
        """Test retrying a dead-lettered job requeues the SAME row"""
        # Create dead-lettered job
        job_id = await create_test_job(
            db_connection,
            state="dead_lettered",
            error_count=3,
            error_message="boom",
            job_name="job.test.FailJob",
        )

        # Retry job
        result = await admin_api.retry_job(job_id, actor=SYSTEM_ACTOR)

        assert result.to_json() == {"job_id": job_id, "state": "queued", "fresh": False}

        # The same row is requeued with its error budget reset
        job = await admin_api.get_job(job_id)
        assert job["state"] == "queued"
        assert job["job_name"] == "job.test.FailJob"
        assert job["error_count"] == 0
        assert job["error_message"] is None

    async def test_retry_job_not_retriable(self, admin_api, db_connection):
        """A job in a state the retry will not touch is refused by name"""
        # Create running job
        job_id = await create_test_job(db_connection, state="running")

        with pytest.raises(OperatingRefused, match=f"Job {job_id} is running"):
            await admin_api.retry_job(job_id, actor=SYSTEM_ACTOR)
        # ...and the job is untouched
        job = await admin_api.get_job(job_id)
        assert job["state"] == "running"

    async def test_retry_job_not_found(self, admin_api):
        """A missing job is JobNotFound (the 404), not a refusal status."""
        with pytest.raises(JobNotFound):
            await admin_api.retry_job(999999, actor=SYSTEM_ACTOR)

    async def test_retry_jobs_bulk(self, admin_api, db_connection):
        """Test bulk retry of multiple jobs"""
        # Create 3 dead-lettered jobs
        job_ids = []
        for i in range(3):
            job_id = await create_test_job(db_connection, state="dead_lettered")
            job_ids.append(job_id)

        # Bulk retry
        results = await admin_api.retry_jobs(job_ids, actor=SYSTEM_ACTOR)

        assert [o.job_id for o in results.outcomes] == job_ids
        assert all(o.state.value == "queued" for o in results.outcomes)
        assert results.refused == ()

    async def test_cancel_job(self, admin_api, db_connection):
        """Test cancelling a queued job"""
        # Create queued job
        job_id = await create_test_job(db_connection, state="queued")

        # Cancel job
        result = await admin_api.cancel_job(job_id, actor=SYSTEM_ACTOR)

        assert result.job_id == job_id
        assert (result.state.value, result.cancel_requested) == ("cancelled", False)

        # Verify job is cancelled
        job = await admin_api.get_job(job_id)
        assert job["state"] == "cancelled"

    async def test_cancel_waiting_job(self, admin_api, db_connection):
        """Test cancelling a waiting job"""
        # Create waiting job
        job_id = await create_test_job(db_connection, state="waiting")

        # Cancel job
        result = await admin_api.cancel_job(job_id, actor=SYSTEM_ACTOR)

        assert result.state.value == "cancelled"

    async def test_cancel_running_job_requests_cancellation(
        self, admin_api, db_connection
    ):
        """Running jobs ARE cancellable now: a cancel request is delivered"""
        # Create running job
        job_id = await create_test_job(db_connection, state="running")

        result = await admin_api.cancel_job(job_id, actor=SYSTEM_ACTOR)

        assert result.to_json() == {
            "job_id": job_id,
            "state": "running",
            "cancel_requested": True,
        }

        # The row stays running with cancel_requested set for its worker
        job = await admin_api.get_job(job_id)
        assert job["state"] == "running"
        assert job["cancel_requested"] is True

    async def test_cancel_job_terminal_is_not_cancellable(
        self, admin_api, db_connection
    ):
        """A terminal job's cancel is refused by name, naming its state"""
        job_id = await create_test_job(db_connection, state="finished")

        with pytest.raises(OperatingRefused, match=f"Job {job_id} is finished"):
            await admin_api.cancel_job(job_id, actor=SYSTEM_ACTOR)
        job = await admin_api.get_job(job_id)
        assert job["state"] == "finished"

    async def test_cancel_job_not_found(self, admin_api):
        """A missing job is JobNotFound (the 404), not a refusal."""
        with pytest.raises(JobNotFound):
            await admin_api.cancel_job(999999, actor=SYSTEM_ACTOR)

    async def test_cancel_jobs_bulk(self, admin_api, db_connection):
        """Test bulk cancellation"""
        # Create jobs in various states
        queued_id = await create_test_job(db_connection, state="queued")
        waiting_id = await create_test_job(db_connection, state="waiting")
        running_id = await create_test_job(db_connection, state="running")
        finished_id = await create_test_job(db_connection, state="finished")

        # Bulk cancel
        results = await admin_api.cancel_jobs(
            [queued_id, waiting_id, running_id, finished_id], actor=SYSTEM_ACTOR
        )

        # Queued/waiting are cancelled immediately; running gets a
        # cancellation request delivered to its worker
        assert [(o.job_id, o.cancel_requested) for o in results.outcomes] == [
            (queued_id, False),
            (waiting_id, False),
            (running_id, True),
        ]

        # A terminal job is refused, named, and does not stop the rest
        assert [job_id for job_id, _ in results.refused] == [finished_id]

    async def test_delete_job(self, admin_api, db_connection):
        """Test deleting a job"""
        # Create job
        job_id = await create_test_job(db_connection)

        # Delete job
        deleted = await admin_api.delete_job(job_id)

        assert deleted.job_id == job_id

        # Verify job is gone
        job = await admin_api.get_job(job_id)
        assert job is None

    async def test_delete_jobs_bulk(self, admin_api, db_connection):
        """Test bulk delete by criteria"""
        # Create jobs in test queue
        for i in range(5):
            await create_test_job(db_connection, queue="test-delete", state="finished")

        # Delete all finished jobs in test queue
        count = await admin_api.delete_jobs(queue="test-delete", state="finished")

        assert count == 5

        # Verify jobs are gone
        jobs = await admin_api.list_jobs(queue="test-delete")
        assert len(jobs) == 0

    async def test_delete_jobs_older_than(self, admin_api, db_connection):
        """Test deleting jobs older than N days"""
        # Create old job (manually set updated_at timestamp)
        job_id = await create_test_job(db_connection, state="finished")
        await db_connection.execute(
            """
            UPDATE jorb
            SET updated_at = updated_at - interval '31 days'
            WHERE id = $1
        """,
            job_id,
        )

        # Delete jobs older than 30 days
        count = await admin_api.delete_jobs(state="finished", not_updated_for_days=30)

        assert count >= 1


class TestQueueManagement:
    """Tests for queue management API"""

    async def test_list_queues(self, admin_api, db_connection):
        """Test listing all queues"""
        # Create jobs in different queues
        await create_test_job(db_connection, queue="default")
        await create_test_job(db_connection, queue="priority")
        await create_test_job(db_connection, queue="batch")

        # List queues: rows carry the jorb_queue control fields alongside
        queues = await admin_api.list_queues()

        names = [q["name"] for q in queues]
        assert "default" in names
        assert "priority" in names
        assert "batch" in names
        # No control rows exist, so every queue shows unpaused defaults
        for q in queues:
            assert q["paused"] is False
            assert q["max_active_jobs"] is None
            assert q["rate_limit"] is None

    async def test_queue_stats_all(self, admin_api, db_connection):
        """Test getting stats for all queues"""
        # Create jobs in different states
        await create_test_job(db_connection, queue="test", state="queued")
        await create_test_job(db_connection, queue="test", state="queued")
        await create_test_job(db_connection, queue="test", state="running")
        await create_test_job(db_connection, queue="test", state="finished")

        # Get stats
        stats = await admin_api.queue_stats()

        # Find test queue stats
        test_stats = next(s for s in stats if s["queue"] == "test")

        assert test_stats["queued"] == 2
        assert test_stats["running"] == 1
        assert test_stats["finished"] == 1
        assert test_stats["total"] == 4

    async def test_queue_stats_specific(self, admin_api, db_connection):
        """Test getting stats for specific queue"""
        # Create jobs
        await create_test_job(db_connection, queue="myqueue", state="queued")
        await create_test_job(db_connection, queue="myqueue", state="dead_lettered")
        await create_test_job(db_connection, queue="otherqueue", state="queued")

        # Get stats for specific queue
        stats = await admin_api.queue_stats(queue="myqueue")

        assert len(stats) == 1
        assert stats[0]["queue"] == "myqueue"
        assert stats[0]["queued"] == 1
        assert stats[0]["dead_lettered"] == 1
        assert stats[0]["total"] == 2

    async def test_queue_stats_oldest_age(self, admin_api, db_connection):
        """The age reported is the OLDEST claimable job's wait, measured from
        run_at.

        Seeded at a known age rather than asserted `>= 0`: the number an
        operator pages on is "how far behind is this queue", so it has to be
        the oldest row's wait and not the newest one's (nor any other
        non-negative number).
        """
        # 90 seconds behind. now() is the transaction's timestamp, and the
        # read below runs in the SAME transaction, so this age is exact.
        await db_connection.execute(
            """INSERT INTO jorb (job_name, kwargs, queue, state, run_at)
               VALUES ('job.test.TestJob', '{}', 'test', 'queued',
                       now() - interval '90 seconds')"""
        )
        # ...and a fresh one, which must NOT be the answer
        await create_test_job(db_connection, queue="test", state="queued")

        stats = await admin_api.queue_stats(queue="test")

        assert len(stats) == 1
        age = stats[0]["backlog_oldest_age_seconds"]
        assert age is not None
        assert 89 <= age <= 95, age

    async def test_purge_queue(self, admin_api, db_connection):
        """Test clearing queue: unstarted work by default"""
        # Create jobs in queue
        for i in range(5):
            await create_test_job(db_connection, queue="clear-test", state="queued")

        # Clear queue
        count = await admin_api.purge_queue(queue="clear-test")

        assert count == 5

        # Verify queue is empty
        jobs = await admin_api.list_jobs(queue="clear-test")
        assert len(jobs) == 0

    async def test_purge_queue_leaves_live_and_terminal_work_alone(
        self, admin_api, db_connection
    ):
        """The default is queued/waiting: a claimed or running job belongs to
        a worker that is executing it, and deleting the row strands the run
        rather than stopping it."""
        for state in ("claimed", "running", "finished"):
            await create_test_job(db_connection, queue="clear-live", state=state)

        assert await admin_api.purge_queue(queue="clear-live") == 0
        assert len(await admin_api.list_jobs(queue="clear-live")) == 3

    async def test_purge_queue_by_state(self, admin_api, db_connection):
        """Test clearing queue filtered by state"""
        # Create jobs in different states
        await create_test_job(db_connection, queue="test", state="finished")
        await create_test_job(db_connection, queue="test", state="dead_lettered")

        # Clear only finished jobs
        count = await admin_api.purge_queue(queue="test", states=["finished"])

        assert count == 1

        # Dead-lettered job should still exist
        jobs = await admin_api.list_jobs(queue="test", state="dead_lettered")
        assert len(jobs) == 1


async def register_worker(conn, host, pid, queue="default", **kwargs):
    """Insert a jorb_worker registry row (what list_workers reads now)."""
    return await conn.query_val(
        """
        INSERT INTO jorb_worker (host, pid, queue, capabilities, shutdown_at)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        host,
        pid,
        queue,
        list(kwargs.get("capabilities", ["test"])),
        kwargs.get("shutdown_at"),
    )


class TestWorkerManagement:
    """Tests for the registry-based worker management API"""

    async def test_list_workers_excludes_long_gone(
        self, admin_api, db_connection, test_id
    ):
        """Workers shut down beyond the retention window drop off the list.

        (Asserted against THIS test's own hosts: the registry is global, so
        a concurrent test session's workers may also be present.)"""
        await register_worker(
            db_connection,
            f"{test_id}-ancient",
            1,
            shutdown_at=datetime.now(UTC) - timedelta(hours=48),
        )

        workers = await admin_api.list_workers()

        assert [w for w in workers if w["host"].startswith(test_id)] == []

    async def test_list_workers_registered(self, admin_api, db_connection, test_id):
        """Workers come from the jorb_worker registry, with claimed job"""
        host1, host2 = f"{test_id}-worker-1", f"{test_id}-worker-2"
        w1 = await register_worker(db_connection, host1, 12345)
        await register_worker(db_connection, host2, 67890)

        # Give worker-1 a claimed job so its current job shows up
        await db_connection.execute(
            """
            INSERT INTO jorb (job_name, queue, state, worker_id,
                              worker_host, worker_pid)
            VALUES ('job.test.TestJob', 'default', 'running', $1,
                    'worker-1', 12345)
            """,
            w1,
        )

        workers = await admin_api.list_workers()

        mine = [w for w in workers if w["host"].startswith(test_id)]
        assert len(mine) == 2
        by_host = {w["host"]: w for w in mine}
        assert by_host[host1]["pid"] == 12345
        assert by_host[host1]["live"] is True
        assert by_host[host1]["current_job_name"] == "job.test.TestJob"
        assert by_host[host2]["current_job_id"] is None

    async def test_worker_stats(self, admin_api, db_connection, test_id):
        """Registry-based aggregate worker statistics.

        Queue names are test-scoped so the per-queue counts are exact even
        when another session has its own workers registered."""
        alpha, beta = f"{test_id}-alpha", f"{test_id}-beta"
        before = await admin_api.worker_stats()

        await register_worker(db_connection, f"{test_id}-w1", 100, queue=alpha)
        await register_worker(db_connection, f"{test_id}-w2", 200, queue=alpha)
        await register_worker(
            db_connection,
            f"{test_id}-w3",
            300,
            queue=beta,
            shutdown_at=datetime.now(UTC),
        )

        stats = await admin_api.worker_stats()

        # exact for our own queues
        assert stats["per_queue"][alpha] == 2
        assert beta not in stats["per_queue"]  # shut down: not live
        # and our contribution to the global aggregates
        assert stats["workers_live"] == before["workers_live"] + 2
        assert stats["shutdown_workers"] == before["shutdown_workers"] + 1
        assert stats["total_registered"] == before["total_registered"] + 3


class TestMetrics:
    """Tests for metrics API"""

    async def test_get_stats_basic(self, admin_api, db_connection):
        """Test getting basic metrics"""
        # Create jobs
        await create_test_job(db_connection, state="finished")
        await create_test_job(db_connection, state="dead_lettered")

        # Get metrics
        metrics = await admin_api.get_stats()

        assert "period_start" in metrics
        assert "period_end" in metrics
        assert "state_counts" in metrics
        assert "finished_count" in metrics
        assert "dead_lettered_count" in metrics

    async def test_get_stats_filtered_queue(self, admin_api, db_connection):
        """Test metrics filtered by queue"""
        # Create jobs in different queues
        await create_test_job(db_connection, queue="test1", state="finished")
        await create_test_job(db_connection, queue="test2", state="finished")

        # Get metrics for specific queue
        metrics = await admin_api.get_stats(queue="test1")

        assert metrics["queue"] == "test1"

    async def test_get_stats_top_errors(self, admin_api, db_connection):
        """Test top errors in metrics"""
        # Create dead-lettered jobs
        for i in range(3):
            await db_connection.execute(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state, error_count, error_message)
                VALUES ($1, $2, $3, $4, $5, $6)
            """,
                "job.test.FailJob",
                "{}",
                "default",
                "dead_lettered",
                5,
                f"Error {i}",
            )

        # Get metrics
        metrics = await admin_api.get_stats()

        assert "top_errors" in metrics
        assert len(metrics["top_errors"]) > 0


class TestDeadLetters:
    """Tests for the dead letters API"""

    async def test_list_dead_letters(self, admin_api, db_connection):
        """The dead letters is exactly the dead-lettered jobs: no error-count heuristic"""
        crashed_high = await create_test_job(
            db_connection,
            state="dead_lettered",
            error_count=10,
            job_name="job.test.PermanentFail",
        )
        crashed_low = await create_test_job(
            db_connection, state="dead_lettered", error_count=3
        )
        queued_id = await create_test_job(db_connection, state="queued")

        # List dead letters: every dead-lettered job is in it, regardless of error_count
        dead_letters_jobs = [j.to_json() for j in await admin_api.dead_letters.list()]

        dead_letters_ids = {j["id"] for j in dead_letters_jobs}
        assert crashed_high in dead_letters_ids
        assert crashed_low in dead_letters_ids
        assert queued_id not in dead_letters_ids
        assert all(j["state"] == "dead_lettered" for j in dead_letters_jobs)

    async def test_retry_from_dead_letters(self, admin_api, db_connection):
        """Test retrying job from dead letters requeues the same row with errors reset"""
        # Create dead letters job
        job_id = await create_test_job(
            db_connection, state="dead_lettered", error_count=10
        )

        # Retry from dead letters
        result = (
            await admin_api.dead_letters.retry([job_id], actor=SYSTEM_ACTOR)
        ).taken

        assert result == (job_id,)

        # The same row is requeued with a fresh error budget
        job = await admin_api.get_job(job_id)
        assert job["error_count"] == 0
        assert job["error_message"] is None
        assert job["state"] == "queued"


class TestSchedulePriorityCeiling:
    """`jorb_schedule.priority` is copied onto every job the schedule mints, so
    an unclaimable priority here is not one lost job: it is a job lost per
    firing, forever, with nothing in the dead letters and nothing in `doctor`.

    The check is the client's `validate_priority`, imported rather than
    restated, so the schedule door and the enqueue door cannot drift.
    """

    async def _count(self, conn, name: str) -> int:
        return await conn.query_val(
            "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
        )

    async def test_create_above_ceiling_refused_and_no_row_written(
        self, admin_api, db_connection, test_id
    ):
        with pytest.raises(ValueError) as exc:
            await admin_api.create_schedule(
                ScheduleSpec(
                    name=test_id,
                    job_name="pyjobby_tests.dxe_jobs.OkJob",
                    cron="0 2 * * *",
                    priority=DEFAULT_PRIORITY_CEILING + 1,
                ),
                created_by=SYSTEM_ACTOR,
            )

        message = str(exc.value)
        assert (
            f"priority {DEFAULT_PRIORITY_CEILING + 1} is above the worker "
            f"priority ceiling ({DEFAULT_PRIORITY_CEILING})" in message
        )
        assert "LOWER numbers are MORE urgent" in message
        assert await self._count(db_connection, test_id) == 0

    async def test_create_at_ceiling_is_accepted(
        self, admin_api, db_connection, test_id
    ):
        sched = await admin_api.create_schedule(
            ScheduleSpec(
                name=test_id,
                job_name="pyjobby_tests.dxe_jobs.OkJob",
                cron="0 2 * * *",
                priority=DEFAULT_PRIORITY_CEILING,
            ),
            created_by=SYSTEM_ACTOR,
        )

        assert sched["priority"] == DEFAULT_PRIORITY_CEILING
        assert await self._count(db_connection, test_id) == 1

    async def test_declared_ceiling_moves_the_line(self, db_connection, test_id):
        """A fleet running `hyper jobs worker --priority-ceiling 5000` declares it once, here."""
        api = AdminAPI(db_connection, priority_ceiling=5000)

        sched = await api.create_schedule(
            ScheduleSpec(
                name=test_id,
                job_name="pyjobby_tests.dxe_jobs.OkJob",
                cron="0 2 * * *",
                priority=5000,
            ),
            created_by=SYSTEM_ACTOR,
        )
        assert sched["priority"] == 5000

        with pytest.raises(ValueError, match="ceiling \\(5000\\)"):
            await api.create_schedule(
                ScheduleSpec(
                    name=f"{test_id}_2",
                    job_name="pyjobby_tests.dxe_jobs.OkJob",
                    cron="0 2 * * *",
                    priority=5001,
                ),
                created_by=SYSTEM_ACTOR,
            )
        assert await self._count(db_connection, f"{test_id}_2") == 0

    async def test_update_above_ceiling_leaves_the_row_alone(
        self, admin_api, db_connection, test_id
    ):
        """The second door onto the same column: raising an existing
        schedule out of reach mints the same unbounded stream."""
        sched = await admin_api.create_schedule(
            ScheduleSpec(
                name=test_id,
                job_name="pyjobby_tests.dxe_jobs.OkJob",
                cron="0 2 * * *",
                priority=100,
            ),
            created_by=SYSTEM_ACTOR,
        )

        with pytest.raises(ValueError) as exc:
            await admin_api.update_schedule(
                sched["name"], priority=DEFAULT_PRIORITY_CEILING + 1
            )
        assert (
            f"priority {DEFAULT_PRIORITY_CEILING + 1} is above the worker "
            f"priority ceiling ({DEFAULT_PRIORITY_CEILING})" in str(exc.value)
        )
        assert (
            await db_connection.query_val(
                "SELECT priority FROM jorb_schedule WHERE id = $1", sched["id"]
            )
            == 100
        )

        # The mirror: at the ceiling the update goes through.
        updated = await admin_api.update_schedule(
            sched["name"], priority=DEFAULT_PRIORITY_CEILING
        )
        assert updated["priority"] == DEFAULT_PRIORITY_CEILING


class TestJobNameShapeValidation:
    """`job_name` is the input to an import on every worker: the module
    named by everything before the last dot is imported, and its module-level
    code runs before anything checks the result is a Job. Both doors onto the
    column (create and update) shape-check it.

    SHAPE ONLY. The dotted-path resolution is the feature -- there is no
    allowlist of modules, and whoever can write a schedule can still name any
    importable class. That is the documented trust model; this check only
    removes input that was never a job class to begin with.
    """

    BAD = (
        "",
        "nodots",
        "a..b",
        ".leading",
        "trailing.",
        " x.y",
        "x.y ",
        "mod ule.Class",
        "mod-ule.Class",
        "os.path/../etc/passwd",
        "http://evil.example.com/x.py",
        "1mod.Class",
        "a." + "b" * 300,
    )

    def test_misshapen_paths_are_refused(self):
        for job_name in self.BAD:
            with pytest.raises(ValueError, match="job_name"):
                validate_job_name(job_name)

    def test_real_paths_are_accepted(self):
        for job_name in (
            "app.Job",
            "myapp.jobs.SendEmail",
            "a.b.c.d.E",
            "_private.mod._Class",
            "mod2.Class3",
        ):
            assert validate_job_name(job_name) == job_name

    def test_the_message_says_what_a_job_name_looks_like(self):
        with pytest.raises(ValueError) as exc:
            validate_job_name("nodots")
        assert "myapp.jobs.SendEmail" in str(exc.value)

    async def test_create_refuses_and_writes_no_row(
        self, admin_api, db_connection, test_id
    ):
        with pytest.raises(ValueError, match="job_name"):
            await admin_api.create_schedule(
                ScheduleSpec(name=test_id, job_name="nodots", cron="0 2 * * *"),
                created_by=SYSTEM_ACTOR,
            )
        assert (
            await db_connection.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", test_id
            )
            == 0
        )

    async def test_update_refuses_and_leaves_the_row_alone(
        self, admin_api, db_connection, test_id
    ):
        """The second door onto the same column: a schedule REPOINTED at a
        new class is just as imported as one created pointing at it."""
        sched = await admin_api.create_schedule(
            ScheduleSpec(
                name=test_id, job_name="pyjobby_tests.dxe_jobs.OkJob", cron="0 2 * * *"
            ),
            created_by=SYSTEM_ACTOR,
        )

        with pytest.raises(ValueError, match="job_name"):
            await admin_api.update_schedule(sched["name"], job_name="/etc/passwd")

        assert (
            await db_connection.query_val(
                "SELECT job_name FROM jorb_schedule WHERE id = $1", sched["id"]
            )
            == "pyjobby_tests.dxe_jobs.OkJob"
        )

        # The mirror: a well-shaped path goes through.
        updated = await admin_api.update_schedule(
            sched["name"], job_name="pyjobby_tests.dxe_jobs.OtherJob"
        )
        assert updated["job_name"] == "pyjobby_tests.dxe_jobs.OtherJob"


class TestPerJobTrailsArePaged:
    """A parked durable machine writes history rows and step checkpoints
    forever, and its job row never terminates -- so "one job's trail" is not
    a bound. Both readers take a LIMIT, defaulting to the platform's page
    ceiling (REQUEST_MAX_LIMIT).
    """

    async def test_history_respects_the_limit(self, admin_api, db_connection):
        job_id = await create_test_job(db_connection)
        await db_connection.execute(
            """
            INSERT INTO jorb_history (job_id, event, detail)
            SELECT $1, 'queued', '{}'::jsonb FROM generate_series(1, 9)
            """,
            job_id,
        )

        # The INSERT above the generate_series is one trigger-written row.
        assert len(await admin_api.get_job_history(job_id)) == 10
        assert len(await admin_api.get_job_history(job_id, limit=3)) == 3
        assert await admin_api.get_job_history(job_id, limit=0) == []

    async def test_history_pages_from_the_oldest_end(self, admin_api, db_connection):
        """The order is unchanged (oldest first), so a limited read is the
        FIRST n transitions -- the ones that explain how the job started."""
        job_id = await create_test_job(db_connection)
        full = await admin_api.get_job_history(job_id)
        first = await admin_api.get_job_history(job_id, limit=1)
        assert first == full[:1]

    async def test_steps_respect_the_limit(self, admin_api, db_connection):
        job_id = await create_test_job(db_connection)
        await db_connection.execute(
            """
            INSERT INTO jorb_step (job_id, step_seq, name, run_epoch, started_at)
            SELECT $1, g, 'step_' || g, 1, now() FROM generate_series(1, 5) g
            """,
            job_id,
        )

        assert len(await admin_api.get_job_steps(job_id)) == 5
        steps = await admin_api.get_job_steps(job_id, limit=2)
        assert [s["step_seq"] for s in steps] == [1, 2]
        assert await admin_api.get_job_steps(job_id, limit=0) == []

    async def test_the_default_is_the_platform_page_ceiling(
        self, admin_api, db_connection
    ):
        """Unsaid, the page is REQUEST_MAX_LIMIT read at the call: the same
        bound the HTTP route enforces, from the one setting."""
        job_id = await create_test_job(db_connection)
        await db_connection.execute(
            """
            INSERT INTO jorb_history (job_id, event, detail)
            SELECT $1, 'queued', '{}'::jsonb FROM generate_series(1, 9)
            """,
            job_id,
        )
        with override_setting("REQUEST_MAX_LIMIT", 4):
            assert len(await admin_api.get_job_history(job_id)) == 4


class TestJobViewTracksTheSchema:
    """JobView mirrors `SELECT * FROM jorb`, so it must not drift from it.

    from_record() ignores unknown columns, because building it with
    `cls(**dict(record))` meant that adding any column to jorb broke every
    endpoint returning a job -- at runtime, in production, far from the
    change that caused it. That happened twice (claimed_at, awaited).

    Tolerating the drift there would only move the failure: the column would
    silently never be reported. So the tolerance is paired with this test,
    which fails the moment the two disagree -- loudly, in CI, next to the
    schema change that caused it.
    """

    @pytest.mark.asyncio
    async def test_jobinfo_covers_every_jorb_column(self, db_pool):
        from dataclasses import fields

        from hyperdjango.jobs.admin_api import JobView

        columns = {
            r["column_name"]
            for r in await db_pool.query(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_name = 'jorb' AND table_schema = current_schema()"""
            )
        }
        declared = {f.name for f in fields(JobView)}

        assert columns - declared == set(), (
            f"jorb columns missing from JobView: {sorted(columns - declared)} "
            "— add them, or they will never be reported by the API"
        )
        # `tags` is the one field that is not a jorb column: it is the job's
        # jorb_tag rows, read beside the row (tags.SELECT_JOBS_WITH_TAGS).
        assert declared - columns == {"tags"}, (
            f"JobView declares columns jorb does not have: {sorted(declared - columns)}"
        )
