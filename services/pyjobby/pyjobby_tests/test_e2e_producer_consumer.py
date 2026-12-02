"""
E2E Producer/Consumer Tests

Complete workflows with LIVE workers processing jobs from the database:
the producer side uses the real JobClient, the consumer side is the real
Worker loop (started via the conftest `live_worker` fixture)
executing the shared job classes in tests/dxe_jobs.py.

Scenarios tested:
1. Basic producer/consumer workflow (single worker, batches)
2. Job state transitions (queued -> claimed -> running -> finished),
   verified via the trigger-recorded jorb_history trail
3. Error handling: same-row retry with backoff, then terminal 'dead_lettered'
   (the dead letters) once retries are exhausted
4. DAG structures with dependencies (jorb_dependency / waitfor_job)
5. Result passing between pipeline stages
"""

import asyncio
import time
from typing import Any

import pytest
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dags import DAGBuilder
from hyperdjango.jobs.pj import Job

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.utils.factories import get_job


class EchoKwargsJob(Job):
    """Returns every kwarg it ran with (verifies run-time result passing)."""

    async def task(self, **kwargs: Any) -> dict[str, Any]:
        return {"kwargs": kwargs}


@pytest.mark.slow
@pytest.mark.e2e
class TestBasicProducerConsumer:
    """Basic producer/consumer workflow with a live worker."""

    @pytest.mark.asyncio
    async def test_single_job_execution(self, db_pool, live_worker, unique_queue):
        """Producer enqueues a job and the live worker executes it."""
        await live_worker()
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=21
        )
        assert job_id is not None

        row = await wait_for_job_state(db_pool, job_id, ("finished",))

        assert row["state"] == "finished"
        assert row["result"] == {"doubled": 42}
        assert row["attempts"] == 1
        assert row["worker_host"] is not None
        assert row["worker_id"] is not None  # jorb_worker registry id
        assert row["started_at"] is not None
        assert row["finished_at"] is not None

    @pytest.mark.asyncio
    async def test_batch_job_execution(self, db_pool, live_worker, unique_queue):
        """Producer enqueues a batch; the worker drains all of it."""
        await live_worker()
        client = JobClient(db_pool)

        job_ids = []
        for i in range(10):
            job_id = await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=i
            )
            job_ids.append(job_id)

        for i, job_id in enumerate(job_ids):
            row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
            assert row["result"] == {"doubled": i * 2}

        # Nothing left claimable in this queue
        remaining = await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE queue = $1 AND state != 'finished'",
            unique_queue,
        )
        assert remaining == 0


@pytest.mark.slow
@pytest.mark.e2e
class TestJobStateTransitions:
    """Job state transitions during real execution."""

    @pytest.mark.asyncio
    async def test_job_lifecycle_states(self, db_pool, live_worker, unique_queue):
        """queued -> claimed -> running -> finished, with history recorded."""
        await live_worker()
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.SlowJob", queue=unique_queue, seconds=1.5
        )

        # Initial state (may already be claimed by the time we look, but
        # never terminal yet)
        job = await get_job(db_pool, job_id)
        assert job["state"] in ("queued", "claimed", "running")

        # Observe it actually running
        row = await wait_for_job_state(db_pool, job_id, ("running",))
        assert row["started_at"] is not None
        assert row["attempts"] == 1
        assert row["run_epoch"] == 1  # bumped once, at claim time
        assert row["worker_pid"] is not None

        # And finishing
        row = await wait_for_job_state(db_pool, job_id, ("finished",))
        assert row["result"] == "done"
        assert row["finished_at"] is not None

        # The trigger-recorded history holds the full per-attempt trail
        events = [
            r["event"]
            for r in await db_pool.query(
                "SELECT event FROM jorb_history WHERE job_id = $1 ORDER BY id",
                job_id,
            )
        ]
        assert events == ["enqueued", "claimed", "running", "finished"]


@pytest.mark.slow
@pytest.mark.e2e
class TestErrorHandlingAndRetry:
    """Error handling and retry behavior with a live worker."""

    @pytest.mark.asyncio
    async def test_job_retry_on_failure(self, db_pool, live_worker, unique_queue):
        """A failing job is requeued (SAME row) with backoff after failure."""
        await live_worker()
        client = JobClient(db_pool)

        # Long retry delay: after the first failure the job sits 'queued'
        # with run_at in the future, where we can observe it.
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.FailJob",
            queue=unique_queue,
            max_attempts=5,
            retry_strategy="fixed",
            retry_delay_seconds=60,
        )

        deadline = time.monotonic() + 15
        job = None
        while time.monotonic() < deadline:
            job = await get_job(db_pool, job_id)
            if job["error_count"] >= 1 and job["state"] == "queued":
                break
            await asyncio.sleep(0.1)

        assert job is not None
        assert job["state"] == "queued"  # retrying: same row, same id
        assert job["error_count"] == 1
        assert "intentional failure" in job["error_message"]
        # Backoff: scheduled in the future relative to its update time
        assert job["run_at"] > job["updated_at"]

    @pytest.mark.asyncio
    async def test_max_retries_exceeded(self, db_pool, live_worker, unique_queue):
        """Retries exhausted -> terminal 'dead_lettered' (the dead letters)."""
        await live_worker()
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.FailJob",
            queue=unique_queue,
            max_attempts=1,  # first failure is terminal
        )

        row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=15)

        assert row["state"] == "dead_lettered"
        assert row["error_count"] == 1
        assert "intentional failure" in row["error_message"]

        # 'dead_lettered' IS where the dead letters are
        dead_letters_ids = [
            r["id"]
            for r in await db_pool.query(
                "SELECT id FROM jorb WHERE state = 'dead_lettered'"
            )
        ]
        assert job_id in dead_letters_ids


@pytest.mark.slow
@pytest.mark.e2e
class TestDAGExecution:
    """DAG execution with dependencies driven by a live worker."""

    @pytest.mark.asyncio
    async def test_linear_dag_execution(self, db_pool, live_worker, unique_queue):
        """Linear DAG Job1 -> Job2 -> Job3 runs to completion in order."""
        await live_worker()

        dag_id = await db_pool.query_val(
            "INSERT INTO jorb_dag (name) VALUES ($1) RETURNING id",
            "E2E Linear Pipeline",
        )

        # Job1 (no dependencies)
        job1_id = await db_pool.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state, dag_id)
            VALUES ($1, $2, $3, 'queued', $4)
            RETURNING id
            """,
            "pyjobby_tests.dxe_jobs.OkJob",
            {"x": 1},
            unique_queue,
            dag_id,
        )

        # Job2 waits on Job1; Job3 waits on Job2
        job2_id = await db_pool.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state, dag_id, waitfor_job)
            VALUES ($1, $2, $3, 'waiting', $4, $5)
            RETURNING id
            """,
            "pyjobby_tests.dxe_jobs.OkJob",
            {"x": 2},
            unique_queue,
            dag_id,
            job1_id,
        )
        job3_id = await db_pool.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state, dag_id, waitfor_job)
            VALUES ($1, $2, $3, 'waiting', $4, $5)
            RETURNING id
            """,
            "pyjobby_tests.dxe_jobs.OkJob",
            {"x": 3},
            unique_queue,
            dag_id,
            job2_id,
        )

        # The worker finishes Job1, which wakes Job2, then Job3
        row1 = await wait_for_job_state(db_pool, job1_id, ("finished",), timeout=20)
        row2 = await wait_for_job_state(db_pool, job2_id, ("finished",), timeout=20)
        row3 = await wait_for_job_state(db_pool, job3_id, ("finished",), timeout=20)

        assert row1["result"] == {"doubled": 2}
        assert row2["result"] == {"doubled": 4}
        assert row3["result"] == {"doubled": 6}
        # Dependency order was respected
        assert row1["finished_at"] <= row2["started_at"]
        assert row2["finished_at"] <= row3["started_at"]

        # DAG status view reflects completion
        status = await db_pool.query_one(
            "SELECT * FROM jorb_dag_status WHERE dag_id = $1", dag_id
        )
        assert status["total_jobs"] == 3
        assert status["finished_jobs"] == 3
        assert status["pending_jobs"] == 0

    @pytest.mark.asyncio
    async def test_parallel_dag_execution(self, db_pool, live_worker, unique_queue):
        """Parallel branches run; the merge job is released by the run's gate
        only once both have finished, and runs too."""
        await live_worker()

        builder = DAGBuilder(name="E2E Parallel Pipeline", queue=unique_queue)
        first = builder.add("pyjobby_tests.dxe_jobs.OkJob", {"x": 10})
        second = builder.add("pyjobby_tests.dxe_jobs.OkJob", {"x": 20})
        merge = builder.add(
            "pyjobby_tests.dxe_jobs.OkJob", {"x": 30}, depends_on=[first, second]
        )
        client = JobClient(db_pool)
        ids = await builder.execute(client)

        rows = {
            node: await wait_for_job_state(
                db_pool, ids[node], ("finished",), timeout=20
            )
            for node in (first, second, merge)
        }
        # the merge started only after both of its upstreams had finished
        assert rows[merge]["started_at"] >= max(
            rows[first]["finished_at"], rows[second]["finished_at"]
        )
        deps = await db_pool.query(
            "SELECT depends_on FROM jorb_dependency WHERE job_id = $1", ids[merge]
        )
        assert {d["depends_on"] for d in deps} == {ids[first], ids[second]}
        assert await client.wait_for_dag(builder.dag_id, timeout=10) is True


@pytest.mark.slow
@pytest.mark.e2e
class TestResultPassing:
    """Result passing through a job pipeline (use_result_from)."""

    @pytest.mark.asyncio
    async def test_result_passed_to_downstream_job(
        self, db_pool, live_worker, unique_queue
    ):
        """The worker injects the upstream result as 'upstream_result'."""
        await live_worker()
        client = JobClient(db_pool)

        job1_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=5
        )
        # Job2 waits for Job1 and receives its stored result at run time
        # (the worker injects it into kwargs as 'upstream_result').
        job2_id = await client.enqueue(
            "pyjobby_tests.test_e2e_producer_consumer.EchoKwargsJob",
            queue=unique_queue,
            waitfor_job=job1_id,
            use_result_from=job1_id,
            tag="downstream",
        )

        row1 = await wait_for_job_state(db_pool, job1_id, ("finished",), timeout=20)
        assert row1["result"] == {"doubled": 10}

        row2 = await wait_for_job_state(db_pool, job2_id, ("finished",), timeout=20)
        echoed = row2["result"]["kwargs"]
        assert echoed["tag"] == "downstream"
        assert echoed["upstream_result"] == {"doubled": 10}
