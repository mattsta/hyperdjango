"""
Comprehensive tests for client.py - Job client library.
Using LIVE database operations with NO MOCKS for maximum correctness guarantees!
"""

from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.jobs import lifecycle
from hyperdjango.jobs.client import (
    ENQUEUE_PARAM_NAMES,
    JobClient,
    JobView,
)
from hyperdjango.jobs.operating import JobNotFound

from pyjobby_tests.conftest import unique_name


class TestJobViewDataclass:
    """Test JobView dataclass - covers lines 77-85."""

    def test_job_info_creation(self):
        """Test JobView creation."""
        now = datetime.now(UTC)
        info = JobView(
            id=123,
            job_name="TestJob",
            queue="default",
            priority=100,
            state="queued",
            created_at=now,
            kwargs={},
            run_at=now,
            updated_at=now,
            attempts=0,
            error_count=0,
        )
        assert info.id == 123
        assert info.job_name == "TestJob"
        assert info.state == "queued"


class TestJobClientBasics:
    """Test JobClient basic functionality."""

    @pytest.mark.asyncio
    async def test_client_init(self, db_pool):
        """Test client initialization - covers lines 108-118."""
        client = JobClient(db_pool)
        assert client.db is db_pool
        assert client._closed is False

    @pytest.mark.asyncio
    async def test_client_close(self, db_pool):
        """Test client close - covers lines 196-200.

        A client built on a Database it was handed does not own it (only
        ``JobClient.create`` does): close() is idempotent and leaves that
        Database connected for its owner."""
        client = JobClient(db_pool)

        assert client._closed is False
        await client.close()
        assert client._closed is True

        # Close again should be safe (idempotent)
        await client.close()
        assert client._closed is True

        # The caller's Database is still the caller's, still connected.
        assert await db_pool.query_val("SELECT 1") == 1

    @pytest.mark.asyncio
    async def test_client_context_manager(self, db_pool):
        """Test context manager - covers lines 202-208."""
        async with JobClient(db_pool) as client:
            assert isinstance(client, JobClient)
            # Don't actually close since we're using shared pool


class TestJobClientEnqueue:
    """Test JobClient.enqueue method - covers lines 214-388."""

    @pytest.mark.asyncio
    async def test_enqueue_simple_job(self, db_pool):
        """Test simple job enqueueing."""
        client = JobClient(db_pool)

        job_id = await client.enqueue("TestJob", arg1="value1", arg2=42)

        assert job_id is not None
        assert isinstance(job_id, int)

        # Verify job was created
        conn = db_pool
        row = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert row["job_name"] == "TestJob"
        assert row["state"] == "queued"
        assert row["kwargs"]["arg1"] == "value1"

    @pytest.mark.asyncio
    async def test_enqueue_with_queue(self, db_pool):
        """Test enqueueing to specific queue."""
        client = JobClient(db_pool)
        queue_name = unique_name("test_queue")

        job_id = await client.enqueue("QueuedJob", queue=queue_name)

        conn = db_pool
        row = await conn.query_one("SELECT queue FROM jorb WHERE id = $1", job_id)
        assert row["queue"] == queue_name

    @pytest.mark.asyncio
    async def test_enqueue_with_priority(self, db_pool):
        """Test enqueueing with priority."""
        client = JobClient(db_pool)

        job_id = await client.enqueue("PriorityJob", priority=500)

        conn = db_pool
        row = await conn.query_one("SELECT priority FROM jorb WHERE id = $1", job_id)
        assert row["priority"] == 500

    @pytest.mark.asyncio
    async def test_enqueue_with_run_at(self, db_pool):
        """Test enqueueing with scheduled time."""
        client = JobClient(db_pool)
        future_time = datetime.now(UTC) + timedelta(hours=1)

        job_id = await client.enqueue("ScheduledJob", run_at=future_time)

        conn = db_pool
        row = await conn.query_one("SELECT run_at FROM jorb WHERE id = $1", job_id)
        assert row["run_at"] is not None

    @pytest.mark.asyncio
    async def test_enqueue_with_waitfor_job(self, db_pool):
        """Test enqueueing with job dependency - covers lines 337-340."""
        client = JobClient(db_pool)

        # Create first job
        job1_id = await client.enqueue("Job1")

        # Create dependent job
        job2_id = await client.enqueue("Job2", waitfor_job=job1_id)

        conn = db_pool
        row = await conn.query_one(
            "SELECT state, waitfor_job FROM jorb WHERE id = $1", job2_id
        )
        assert row["state"] == "waiting"
        assert row["waitfor_job"] == job1_id

    @pytest.mark.asyncio
    async def test_enqueue_both_waitfor_raises(self, db_pool):
        """Test that both waitfor_job and waitfor_group raises - covers lines 319-320."""
        client = JobClient(db_pool)

        with pytest.raises(ValueError) as excinfo:
            await client.enqueue("BothWaitJob", waitfor_job=1, waitfor_group=2)
        assert "Cannot specify both" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_enqueue_with_retry_strategy(self, db_pool):
        """The retry options are written to the job's retry columns."""
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "RetryJob", retry_strategy="linear", max_attempts=5, retry_delay_seconds=10
        )

        row = await db_pool.query_one(
            "SELECT retry_strategy, max_attempts, retry_delay_seconds, admin_data"
            " FROM jorb WHERE id = $1",
            job_id,
        )
        assert row["retry_strategy"] == "linear"
        assert row["max_attempts"] == 5
        assert row["retry_delay_seconds"] == 10
        assert row["admin_data"] == {}

    @pytest.mark.asyncio
    async def test_enqueue_with_timeout(self, db_pool):
        """The timeout options are written to the job's timeout columns."""
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "TimeoutJob", timeout_seconds=30, on_timeout="fail"
        )

        row = await db_pool.query_one(
            "SELECT timeout_seconds, on_timeout, admin_data FROM jorb WHERE id = $1",
            job_id,
        )
        assert row["timeout_seconds"] == 30
        assert row["on_timeout"] == "fail"
        assert row["admin_data"] == {}

    @staticmethod
    def row_for(**options):
        """The row the enqueue INSERT would be given, by column, without a
        database: build_enqueue_row returns ENQUEUE_SQL's parameter row in
        ENQUEUE_PARAM_NAMES order, then the job's tags (not a column)."""
        *columns, tags = JobClient.build_enqueue_row("J", **options)
        return {**dict(zip(ENQUEUE_PARAM_NAMES, columns, strict=True)), "tags": tags}

    def test_on_timeout_is_recorded_without_a_deadline_argument(self):
        """The row shape, without a database: the policy is stored whether or
        not THIS call supplied the deadline it governs. The job class's
        `timeout` and the worker's --default-timeout-seconds are deadlines too, and
        neither is visible from here — storing the policy only alongside
        `timeout_seconds=` silently turned `fail` back into `retry`."""
        row = self.row_for(on_timeout="fail")

        assert row["on_timeout"] == "fail"
        assert row["timeout_seconds"] is None  # no deadline invented either

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_a_timeout_is_seconds_above_zero(self, bad):
        """No limit is None, platform-wide: a deadline of 0 is not a second
        spelling of it. Refused by name, before anything is written."""
        with pytest.raises(ValueError, match="timeout_seconds"):
            self.row_for(timeout_seconds=bad)

    def test_a_timeout_is_stored_as_given(self):
        assert self.row_for(timeout_seconds=30)["timeout_seconds"] == 30

    def test_admin_data_is_opaque_to_the_policy(self):
        """admin_data is the caller's annotations and nothing else: keys
        named like a policy are stored as given and change no column."""
        annotations = {"on_timeout": "typo", "max_attempts": 99, "tenant": "x"}
        row = self.row_for(admin_data=annotations)

        assert row["admin_data"] == annotations
        assert row["on_timeout"] == "retry"
        # not named by the enqueue: NULL, for the worker to resolve
        assert row["max_attempts"] is None
        assert row["tenant_kind"] is None

    @pytest.mark.parametrize("policy", ["ignore", "Fail", "", "crash"])
    def test_an_unknown_on_timeout_policy_is_refused(self, policy):
        """The worker reads anything that is not 'retry' as terminal, so an
        unrecognized value does not degrade — it dead-letters."""
        with pytest.raises(ValueError, match="on_timeout must be one of"):
            self.row_for(on_timeout=policy)


class TestJobClientEnqueueBatch:
    """Test JobClient.enqueue_batch method - covers lines 390-477."""

    @pytest.mark.asyncio
    async def test_enqueue_batch_empty(self, db_pool):
        """Test batch enqueueing empty list - covers lines 426-427."""
        client = JobClient(db_pool)

        job_ids = await client.enqueue_batch([])

        assert job_ids == []

    @pytest.mark.asyncio
    async def test_enqueue_batch_multiple(self, db_pool):
        """Test batch enqueueing multiple jobs."""
        client = JobClient(db_pool)

        jobs = [
            ("BatchJob1", {"index": 0}),
            ("BatchJob2", {"index": 1}),
            ("BatchJob3", {"index": 2}),
        ]

        job_ids = await client.enqueue_batch(jobs)

        assert len(job_ids) == 3
        for jid in job_ids:
            assert isinstance(jid, int)

    @pytest.mark.asyncio
    async def test_enqueue_batch_with_queue(self, db_pool):
        """Test batch enqueueing to specific queue."""
        client = JobClient(db_pool)
        queue_name = unique_name("batch_queue")

        jobs = [("BatchJob", {"i": i}) for i in range(3)]
        job_ids = await client.enqueue_batch(jobs, queue=queue_name)

        conn = db_pool
        for jid in job_ids:
            row = await conn.query_one("SELECT queue FROM jorb WHERE id = $1", jid)
            assert row["queue"] == queue_name

    @pytest.mark.asyncio
    async def test_enqueue_batch_reserved_key_is_a_named_error(self, db_pool):
        """A reserved key (job_name/job_kwargs/priority_ceiling) in the shared
        options or a per-job dict is a clear ValueError, not the bare
        'multiple values for keyword argument' TypeError from deep inside
        the row builder."""
        client = JobClient(db_pool)

        with pytest.raises(ValueError, match="shared options may not set"):
            await client.enqueue_batch([("BatchJob", {"i": 0})], job_kwargs={"x": 1})

        with pytest.raises(ValueError, match="job 0's per-job options"):
            await client.enqueue_batch(
                [("BatchJob", {"i": 0}, {"priority_ceiling": 5})]
            )


class TestJobClientJobManagement:
    """Test job inspection and management methods."""

    @pytest.mark.asyncio
    async def test_get_job(self, db_pool):
        """Test get_job - covers lines 483-508."""
        client = JobClient(db_pool)

        # Create job
        job_id = await client.enqueue("GetTestJob")

        # Get job
        job_info = await client.get_job(job_id)

        assert job_info is not None
        assert job_info.id == job_id
        assert job_info.job_name == "GetTestJob"
        assert job_info.state == "queued"

    @pytest.mark.asyncio
    async def test_get_job_not_found(self, db_pool):
        """Test get_job with non-existent ID - covers lines 505-506."""
        client = JobClient(db_pool)

        job_info = await client.get_job(-99999)

        assert job_info is None

    @pytest.mark.asyncio
    async def test_cancel_job(self, db_pool):
        """Test cancel_job - covers lines 510-532."""
        client = JobClient(db_pool)

        # Create job
        job_id = await client.enqueue("CancelTestJob")

        # Cancel: queued jobs are cancelled immediately
        result = await client.cancel_job(job_id)

        assert (result.job_id, result.state.value) == (job_id, "cancelled")

        conn = db_pool
        row = await conn.query_one("SELECT state FROM jorb WHERE id = $1", job_id)
        assert row["state"] == "cancelled"

    @pytest.mark.asyncio
    async def test_cancel_job_not_found(self, db_pool):
        """A job that does not exist is refused by name (JobNotFound), the
        answer every surface of the verb gives."""
        client = JobClient(db_pool)

        with pytest.raises(JobNotFound, match="Job -99999 not found"):
            await client.cancel_job(-99999)

    @pytest.mark.asyncio
    async def test_retry_job(self, db_pool):
        """Test retry_job - covers lines 534-567."""
        client = JobClient(db_pool)

        # Create and crash a job
        job_id = await client.enqueue("RetryTestJob")
        conn = db_pool
        await conn.execute(
            "UPDATE jorb SET state = 'dead_lettered', error_count = 3, "
            "error_message = 'boom' WHERE id = $1",
            job_id,
        )

        # Retry requeues the SAME row: job identity is stable across retries
        result = await client.retry_job(job_id)

        assert (result.job_id, result.state.value) == (job_id, "queued")

        conn = db_pool
        row = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert row["state"] == "queued"
        assert row["error_count"] == 0
        assert row["error_message"] is None


class TestJobClientQueueOperations:
    """Test queue operation methods."""

    @pytest.mark.asyncio
    async def test_queue_depth(self, db_pool):
        """Test queue_depth - covers lines 573-593."""
        client = JobClient(db_pool)
        queue_name = unique_name("depth_queue")

        # Create some jobs
        for _ in range(5):
            await client.enqueue("DepthJob", queue=queue_name)

        depth = await client.queue_depth(queue_name)

        assert depth == 5

    @pytest.mark.asyncio
    async def test_queue_depth_counts_only_runnable_jobs(self, db_pool):
        """A job parked in the future is not waiting for a worker, so it is
        not depth — counting it makes a healthy install look stuck."""
        client = JobClient(db_pool)
        queue_name = unique_name("runnable_depth")

        await client.enqueue("NowJob", queue=queue_name)
        await client.enqueue(
            "LaterJob",
            queue=queue_name,
            run_at=datetime.now(UTC) + timedelta(days=1),
        )

        assert await client.queue_depth(queue_name) == 1

    @pytest.mark.asyncio
    async def test_queue_stats(self, db_pool):
        """Test queue_stats - covers lines 595-623."""
        client = JobClient(db_pool)
        queue_name = unique_name("stats_queue")

        # Create jobs in different states
        job_id = await client.enqueue("StatsJob", queue=queue_name)
        await client.enqueue("StatsJob2", queue=queue_name)

        stats = await client.queue_stats(queue_name)

        assert isinstance(stats, dict)
        assert "queued" in stats
        assert stats["queued"] >= 2
        # Every lifecycle state plus the deferred split, zero-filled.
        assert set(stats) == {*lifecycle.JOB_STATES, "scheduled"}
        assert stats["scheduled"] == 0

    @pytest.mark.asyncio
    async def test_queue_stats_reports_deferred_jobs_as_scheduled(self, db_pool):
        """A future run_at is a deliberate deferral, not backlog: it must
        show up under 'scheduled' and leave 'queued' (the number an operator
        pages on) alone."""
        client = JobClient(db_pool)
        queue_name = unique_name("deferred_stats")

        await client.enqueue("NowJob", queue=queue_name)
        await client.enqueue(
            "LaterJob",
            queue=queue_name,
            run_at=datetime.now(UTC) + timedelta(days=1),
        )

        stats = await client.queue_stats(queue_name)

        assert stats["queued"] == 1
        assert stats["scheduled"] == 1

    @pytest.mark.asyncio
    async def test_queue_stats_with_no_queue_aggregates_every_queue(self, db_pool):
        """queue_stats() without a queue sums the whole install, so two
        queues' backlogs both land in the one number."""
        client = JobClient(db_pool)
        first = unique_name("agg_a")
        second = unique_name("agg_b")

        await client.enqueue("StatsJob", queue=first)
        for _ in range(2):
            await client.enqueue("StatsJob", queue=second)

        everything = await client.queue_stats()
        just_first = await client.queue_stats(first)
        just_second = await client.queue_stats(second)

        assert just_first["queued"] == 1
        assert just_second["queued"] == 2
        assert everything["queued"] >= 3
        assert everything["queued"] >= just_first["queued"] + just_second["queued"]

    @pytest.mark.asyncio
    async def test_queue_stats_counts_only_the_named_queue(self, db_pool):
        """queue_stats filters to the one queue in SQL, so another queue's
        backlog never inflates its count (nor costs a scan of every queue)."""
        client = JobClient(db_pool)
        mine = unique_name("mine")
        other = unique_name("other")

        await client.enqueue("StatsJob", queue=mine)
        for _ in range(3):
            await client.enqueue("StatsJob", queue=other)

        stats = await client.queue_stats(mine)

        assert stats["queued"] == 1

    @pytest.mark.asyncio
    async def test_list_queues(self, db_pool):
        """Test list_queues - covers lines 625-654."""
        client = JobClient(db_pool)

        queues = await client.list_queues()

        assert isinstance(queues, list)
        # Should have at least the default queue
        for q in queues:
            assert "queue" in q
            assert "total" in q

    @pytest.mark.asyncio
    async def test_purge_queue(self, db_pool):
        """Test purge_queue - covers lines 656-685."""
        client = JobClient(db_pool)
        queue_name = unique_name("purge_queue")

        # Create jobs
        for _ in range(3):
            await client.enqueue("PurgeJob", queue=queue_name)

        # Purge
        deleted = await client.purge_queue(queue_name)

        assert deleted == 3

        # Verify queue is empty
        depth = await client.queue_depth(queue_name)
        assert depth == 0


class TestJobClientBulkOperations:
    """Test bulk operation methods."""

    @pytest.mark.asyncio
    async def test_cancel_jobs_empty(self, db_pool):
        """cancel_jobs over no ids answers nothing."""
        client = JobClient(db_pool)

        result = await client.cancel_jobs([])

        assert (result.outcomes, result.refused) == ((), ())

    @pytest.mark.asyncio
    async def test_cancel_jobs_multiple(self, db_pool):
        """cancel_jobs over several ids answers each outcome."""
        client = JobClient(db_pool)

        # Create jobs
        job_ids = []
        for _ in range(3):
            jid = await client.enqueue("BulkCancelJob")
            job_ids.append(jid)

        # Bulk cancel
        cancelled = await client.cancel_jobs(job_ids)

        assert [o.job_id for o in cancelled.outcomes] == job_ids

    @pytest.mark.asyncio
    async def test_retry_jobs_empty(self, db_pool):
        """retry_jobs over no ids answers nothing."""
        client = JobClient(db_pool)

        result = await client.retry_jobs([])

        assert (result.outcomes, result.refused) == ((), ())

    @pytest.mark.asyncio
    async def test_bulk_delete_empty(self, db_pool):
        """An empty bulk delete deletes nothing and refuses nothing."""
        client = JobClient(db_pool)

        result = await client.bulk_delete([])

        assert (result.outcomes, result.refused) == ((), ())

    @pytest.mark.asyncio
    async def test_bulk_delete_multiple(self, db_pool):
        """A bulk delete answers one DeleteOutcome per deleted job."""
        client = JobClient(db_pool)

        # Create jobs
        job_ids = []
        for _ in range(3):
            jid = await client.enqueue("BulkDeleteJob")
            job_ids.append(jid)

        # Bulk delete
        deleted = await client.bulk_delete(job_ids)

        assert [o.job_id for o in deleted.outcomes] == job_ids
        assert deleted.refused == ()
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE id = ANY($1::bigint[])", job_ids
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_bulk_update_priority_empty(self, db_pool):
        """An empty bulk re-prioritise edits nothing and refuses nothing."""
        client = JobClient(db_pool)

        result = await client.bulk_update_priority([], 500)

        assert (result.outcomes, result.refused) == ((), ())


class TestJobClientAdvancedFeatures:
    """Test advanced features."""

    @pytest.mark.asyncio
    async def test_create_pipeline(self, db_pool):
        """Test create_pipeline - covers lines 1149-1194."""
        client = JobClient(db_pool)

        steps = [
            ("PipelineStep1", {"data": "a"}),
            ("PipelineStep2", {"data": "b"}),
            ("PipelineStep3", {"data": "c"}),
        ]

        job_ids = await client.create_pipeline(steps)

        assert len(job_ids) == 3

        # Verify dependencies
        conn = db_pool
        row2 = await conn.query_one(
            "SELECT waitfor_job FROM jorb WHERE id = $1", job_ids[1]
        )
        assert row2["waitfor_job"] == job_ids[0]

        row3 = await conn.query_one(
            "SELECT waitfor_job FROM jorb WHERE id = $1", job_ids[2]
        )
        assert row3["waitfor_job"] == job_ids[1]

    @pytest.mark.asyncio
    async def test_create_pipeline_passes_enqueue_options_through(self, db_pool):
        """A stage's kwargs are enqueue options, including the result ones.

        create_pipeline does not name save_result/use_result_from -- threading
        results is create_pipeline_with_results' job -- so a stage may pass
        them itself. Naming them unconditionally in the shared chain builder
        turned that into "multiple values for keyword argument"."""
        client = JobClient(db_pool)

        job_ids = await client.create_pipeline(
            [
                ("PipeA", {"save_result": False, "data": "a"}),
                ("PipeB", {"data": "b"}),
            ]
        )

        assert len(job_ids) == 2
        conn = db_pool
        row = await conn.query_one(
            "SELECT save_result, kwargs FROM jorb WHERE id = $1", job_ids[0]
        )
        # the opt-out reached its column, and did not leak into job kwargs
        assert row["save_result"] is False
        assert row["kwargs"] == {"data": "a"}

    @pytest.mark.asyncio
    async def test_create_pipeline_with_results_threads_the_upstream(self, db_pool):
        """The other verb DOES own those options: each stage after a saving
        one is wired to receive its result."""
        client = JobClient(db_pool)

        job_ids = await client.create_pipeline_with_results(
            [
                ("FetchIt", {"url": "x"}, True),
                ("UseIt", {}, False),
                ("AfterUnsaved", {}, True),
            ]
        )

        conn = db_pool
        rows = {
            r["id"]: r
            for r in await conn.query(
                "SELECT id, use_result_from, save_result FROM jorb"
                " WHERE id = ANY($1::bigint[])",
                job_ids,
            )
        }

        # stage 2 follows a SAVING stage: it receives that result
        assert rows[job_ids[1]]["use_result_from"] == job_ids[0]
        assert rows[job_ids[1]]["save_result"] is False
        # stage 3 follows a NON-saving stage: there is nothing to receive
        assert rows[job_ids[2]]["use_result_from"] is None

    @pytest.mark.asyncio
    async def test_create_pipeline_empty(self, db_pool):
        """Test create_pipeline with empty list - covers lines 1177-1178."""
        client = JobClient(db_pool)

        job_ids = await client.create_pipeline([])

        assert job_ids == []

    @pytest.mark.asyncio
    async def test_create_fan_out(self, db_pool):
        """Test create_fan_out - covers lines 1196-1245."""
        client = JobClient(db_pool)

        items = [{"item_id": i} for i in range(5)]

        job_ids, run_group = await client.create_fan_out("FanOutJob", items)

        assert len(job_ids) == 5
        assert run_group is not None

        # Verify all jobs are in same run_group
        conn = db_pool
        for jid in job_ids:
            row = await conn.query_one("SELECT run_group FROM jorb WHERE id = $1", jid)
            assert row["run_group"] == run_group

    @pytest.mark.asyncio
    async def test_health_check(self, db_pool):
        """Test health_check - covers lines 1247-1263."""
        client = JobClient(db_pool)

        result = await client.health_check()

        assert result is True

    @pytest.mark.asyncio
    async def test_dag_builder(self, db_pool):
        """Test dag method - covers lines 1269-1302."""
        client = JobClient(db_pool)

        dag = client.dag(name="TestDAG", queue="dag_queue")

        from hyperdjango.jobs.dags import DAGBuilder

        assert isinstance(dag, DAGBuilder)
        assert dag.name == "TestDAG"
        assert dag.common_options.get("queue") == "dag_queue"


class TestJobClientGetJobs:
    """Test get_jobs and search_jobs methods."""

    @pytest.mark.asyncio
    async def test_get_jobs_basic(self, db_pool):
        """Test get_jobs - covers lines 798-864."""
        client = JobClient(db_pool)
        queue_name = unique_name("get_jobs_queue")

        # Create some jobs
        for i in range(5):
            await client.enqueue(f"GetJobsTest{i}", queue=queue_name)

        jobs = await client.get_jobs(queue=queue_name, limit=10)

        assert len(jobs) == 5

    @pytest.mark.asyncio
    async def test_get_jobs_with_state(self, db_pool):
        """Test get_jobs with state filter."""
        client = JobClient(db_pool)

        jobs = await client.get_jobs(state="queued", limit=10)

        for job in jobs:
            assert job.state == "queued"

    @pytest.mark.asyncio
    async def test_search_jobs(self, db_pool):
        """Test search_jobs - covers lines 866-959."""
        client = JobClient(db_pool)

        # Create job
        job_id = await client.enqueue("SearchableJob", uid=12345)

        jobs = await client.search_jobs(job_name="SearchableJob", uid=12345)

        assert len(jobs) >= 1
        assert any(j.id == job_id for j in jobs)

    @pytest.mark.asyncio
    async def test_get_failed_jobs(self, db_pool):
        """Test get_failed_jobs - covers lines 961-996."""
        client = JobClient(db_pool)

        jobs = await client.get_failed_jobs(limit=10)

        assert isinstance(jobs, list)
        for job in jobs:
            assert job.state == "dead_lettered"

    @pytest.mark.asyncio
    async def test_get_waiting_jobs(self, db_pool):
        """Test get_waiting_jobs - covers lines 998-1022."""
        client = JobClient(db_pool)

        jobs = await client.get_waiting_jobs(limit=10)

        assert isinstance(jobs, list)
        for job in jobs:
            assert job.state == "waiting"


class TestJobClientFullJob:
    """Test get_job_full and related methods."""

    @pytest.mark.asyncio
    async def test_get_job(self, db_pool):
        """Test get_job_full - covers lines 691-717."""
        client = JobClient(db_pool)

        job_id = await client.enqueue("FullJob", test_arg="test_value")

        job = await client.get_job(job_id)

        assert job is not None
        assert job.id == job_id
        assert job.kwargs["test_arg"] == "test_value"

    @pytest.mark.asyncio
    async def test_get_job_full_not_found(self, db_pool):
        """Test get_job_full with non-existent ID - covers lines 714-715."""
        client = JobClient(db_pool)

        job = await client.get_job(-99999)

        assert job is None

    @pytest.mark.asyncio
    async def test_delete_job(self, db_pool):
        """Test delete_job - covers lines 750-770."""
        client = JobClient(db_pool)

        job_id = await client.enqueue("DeleteJob")

        result = await client.delete_job(job_id)

        assert (result.job_id, result.state.value) == (job_id, "queued")

        # Verify deleted
        job = await client.get_job(job_id)
        assert job is None

    @pytest.mark.asyncio
    async def test_update_job_priority(self, db_pool):
        """Test set_priority - covers lines 772-796."""
        client = JobClient(db_pool)

        job_id = await client.enqueue("PrioUpdateJob", priority=100)

        result = await client.set_priority(job_id, 500)

        assert result.priority == 500

        conn = db_pool
        row = await conn.query_one("SELECT priority FROM jorb WHERE id = $1", job_id)
        assert row["priority"] == 500
