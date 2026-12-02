"""
Concurrency and race condition tests (schema v1).

Tests concurrent access patterns, race conditions, and database
locking behavior under high contention scenarios. Every simulated worker is
a concurrent flow of its own on the test's Database, on a multiplexing loop:
each statement runs off the loop on a connection of its own (outside any
transaction), so SKIP LOCKED and epoch fencing are exercised exactly as
production sees them.
"""

import asyncio
from datetime import timedelta

import pytest
import pytest_asyncio
from hyperdjango.database import mark_loop_multiplexing
from hyperdjango.jobs import db
from hyperdjango.jobs.pj import STMTS

from pyjobby_tests.utils.factories import create_job, create_job_batch, get_job

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def multiplexed_loop() -> None:
    """The simulated workers below race each other, so the loop multiplexes:
    each one's statements run off the loop, really concurrently, instead of
    one after another on the loop thread."""
    mark_loop_multiplexing(asyncio.get_running_loop())


async def claim(
    conn,
    queue,
    *,
    pid=1,
    host="worker",
    caps=("test",),
    priority_ceiling=1000,
    app_version: str | None = None,
):
    """Claim the next job on `queue` (schema v1 seven-argument claim)."""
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


async def count_state(conn, queue: str, state: str) -> int:
    return await conn.query_val(
        "SELECT count(*) FROM jorb WHERE queue = $1 AND state = $2", queue, state
    )


class TestConcurrentJobClaiming:
    """Test concurrent job claiming scenarios."""

    async def test_multiple_workers_claim_different_jobs(self, db_pool, unique_queue):
        """Test that multiple workers can claim different jobs without conflicts."""
        conn = db_pool
        job_ids = await create_job_batch(
            conn, count=20, queue=unique_queue, state="queued"
        )

        # Simulate 5 workers claiming jobs concurrently
        async def worker_claim(worker_id: int) -> list[int]:
            """Worker claims jobs until none are available."""
            conn = db_pool
            claimed = []

            for _attempt in range(10):  # Try to claim up to 10 jobs
                result = await claim(
                    conn,
                    unique_queue,
                    pid=worker_id,
                    host=f"worker-{worker_id}",
                )
                if result:
                    claimed.append(result["id"])
                else:
                    break  # No more jobs available

                # Small delay to simulate processing
                await asyncio.sleep(0.001)

            return claimed

        # Run 5 workers concurrently
        results = await asyncio.gather(*[worker_claim(i) for i in range(5)])

        # Verify results
        all_claimed = []
        for worker_claims in results:
            all_claimed.extend(worker_claims)

        # Should have claimed all 20 jobs
        assert len(all_claimed) == 20

        # Each job should only be claimed once (no duplicates)
        assert len(set(all_claimed)) == 20

        # All claimed IDs should be from our original batch
        assert set(all_claimed) == set(job_ids)

    async def test_skip_locked_prevents_double_claims(self, db_pool, unique_queue):
        """Test that FOR UPDATE SKIP LOCKED prevents double claims."""
        conn = db_pool
        await create_job(conn, queue=unique_queue, state="queued")

        async def attempt_claim(worker_id: int):
            """Try to claim the same job."""
            conn = db_pool
            return await claim(
                conn, unique_queue, pid=worker_id, host=f"worker-{worker_id}"
            )

        # 10 workers try to claim the same job simultaneously
        results = await asyncio.gather(*[attempt_claim(i) for i in range(10)])

        # Only one should succeed
        successful_claims = [r for r in results if r is not None]
        assert len(successful_claims) == 1
        assert successful_claims[0]["run_epoch"] == 1

        # The rest should be None
        failed_claims = [r for r in results if r is None]
        assert len(failed_claims) == 9

    async def test_concurrent_claims_different_queues(self, db_pool, unique_queue):
        """Test concurrent claims from different queues don't interfere."""
        queue_a = f"{unique_queue}_a"
        queue_b = f"{unique_queue}_b"
        conn = db_pool

        # Create jobs in different queues
        queue_a_jobs = []
        queue_b_jobs = []

        for _ in range(10):
            queue_a_jobs.append(await create_job(conn, queue=queue_a, state="queued"))
            queue_b_jobs.append(await create_job(conn, queue=queue_b, state="queued"))

        async def claim_from_queue(queue_name: str, worker_id: int):
            """Claim all jobs from a specific queue."""
            conn = db_pool
            claimed = []

            while True:
                result = await claim(
                    conn,
                    queue_name,
                    pid=worker_id,
                    host=f"worker-{queue_name}-{worker_id}",
                )
                if result:
                    claimed.append(result["id"])
                else:
                    break
                await asyncio.sleep(0.001)

            return claimed

        # Workers claim from both queues concurrently
        queue_a_results, queue_b_results = await asyncio.gather(
            claim_from_queue(queue_a, 1), claim_from_queue(queue_b, 2)
        )

        # Each queue should have all its jobs claimed
        assert set(queue_a_results) == set(queue_a_jobs)
        assert set(queue_b_results) == set(queue_b_jobs)

        # No overlap
        assert not set(queue_a_results).intersection(set(queue_b_results))


class TestConcurrentStateTransitions:
    """Test concurrent state transitions and updates."""

    async def test_concurrent_finish_operations(self, db_pool, unique_queue):
        """Test multiple jobs finishing concurrently (epoch-fenced)."""
        conn = db_pool

        # Create and claim multiple jobs (claiming sets run_epoch = 1)
        job_ids = []
        for _ in range(10):
            await create_job(conn, queue=unique_queue, state="queued")
        for _ in range(10):
            claimed = await claim(conn, unique_queue)
            job_ids.append(claimed["id"])

        async def finish_job(job_id: int):
            """Mark a job as finished."""
            conn = db_pool
            result = await conn.query_one(
                STMTS["finished"],
                job_id,
                {"status": "success", "result": f"job-{job_id}"},
                1,  # the epoch our claim owns
            )
            return result["id"]

        # Finish all jobs concurrently
        finished_ids = await asyncio.gather(*[finish_job(jid) for jid in job_ids])

        # All should finish successfully
        assert set(finished_ids) == set(job_ids)

        # Verify all are finished
        conn = db_pool
        finished_count = await count_state(conn, unique_queue, "finished")

        assert finished_count == 10

    async def test_concurrent_crashed_operations(self, db_pool, unique_queue):
        """Test multiple jobs dead-lettering concurrently."""
        conn = db_pool

        job_ids = []
        for _ in range(10):
            await create_job(conn, queue=unique_queue, state="queued")
        for _ in range(10):
            claimed = await claim(conn, unique_queue)
            job_ids.append(claimed["id"])

        async def crash_job(job_id: int, error_num: int):
            """Mark a job as terminally dead-lettered."""
            conn = db_pool
            await conn.execute(
                STMTS["dead_lettered"],
                job_id,
                f"Error {error_num}",
                f"Traceback for error {error_num}",
                1,
            )
            return job_id

        # Crash all jobs concurrently
        crashed_ids = await asyncio.gather(
            *[crash_job(jid, i) for i, jid in enumerate(job_ids)]
        )

        assert len(crashed_ids) == 10

        # Verify all dead-lettered (the dead letters is WHERE state = 'dead_lettered')
        conn = db_pool
        dead_lettered_count = await count_state(conn, unique_queue, "dead_lettered")

        assert dead_lettered_count == 10


class TestConcurrentRetries:
    """Test concurrent same-row retry requeues."""

    async def test_concurrent_retry_requeues(self, db_pool, unique_queue):
        """Retrying many claimed jobs concurrently requeues each SAME row."""
        conn = db_pool

        job_ids = []
        for _ in range(10):
            await create_job(conn, queue=unique_queue, state="queued")
        for _ in range(10):
            claimed = await claim(conn, unique_queue)
            job_ids.append(claimed["id"])

        async def retry_job(job_id: int, delay_minutes: int):
            """Requeue the same row with backoff."""
            conn = db_pool
            result = await conn.query_one(
                STMTS["retry"],
                job_id,
                timedelta(minutes=delay_minutes),
                "transient",
                "trace",
                1,
            )
            return result["id"]

        # Retry concurrently
        retried_ids = await asyncio.gather(
            *[retry_job(jid, i + 1) for i, jid in enumerate(job_ids)]
        )

        # Same rows came back — no copies were created
        assert set(retried_ids) == set(job_ids)

        conn = db_pool
        total = await conn.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
        )
        assert total == 10
        for job_id in job_ids:
            job = await get_job(conn, job_id)
            assert job["state"] == "queued"
            assert job["error_count"] == 1


class TestConcurrentDependencyResolution:
    """Test concurrent dependency resolution."""

    async def test_concurrent_waitfor_job_resolution(self, db_pool, unique_queue):
        """Test resolving multiple waitfor_job dependencies concurrently."""
        conn = db_pool

        # Running parents, each with a waiting child, then every parent
        # finished: the wakes below are what move the children. (A child
        # written after its parent finished is born queued and needs none.)
        parent_ids = []
        for _ in range(5):
            parent_id = await create_job(conn, queue=unique_queue, state="running")
            parent_ids.append(parent_id)

        child_ids = []
        for parent_id in parent_ids:
            child_id = await create_job(
                conn, queue=unique_queue, waitfor_job=parent_id, state="waiting"
            )
            child_ids.append(child_id)
        await conn.execute(
            "UPDATE jorb SET state = 'finished' WHERE id = ANY($1::bigint[])",
            parent_ids,
        )

        async def resolve_dependency(parent_id: int):
            """Trigger dependency resolution for a parent job."""
            conn = db_pool
            results = await conn.query(STMTS["enqueue-next-self-finished"], parent_id)
            return len(results)

        # Resolve all dependencies concurrently
        results = await asyncio.gather(*[resolve_dependency(pid) for pid in parent_ids])

        # Each should have resolved exactly 1 dependency
        assert results == [1] * 5

        # Verify all children are queued
        conn = db_pool
        for child_id in child_ids:
            child = await get_job(conn, child_id)
            assert child["state"] == "queued"

    async def test_concurrent_waitfor_group_resolution(self, db_pool, unique_queue):
        """Test resolving multiple waitfor_group dependencies concurrently."""
        conn = db_pool

        # Create multiple groups
        groups = []
        for group_num in range(3):
            group_id = 10000 + group_num

            # Running members and a waiter, then every member finished: the
            # wakes below are what move the waiters (one written after its
            # group finished is born queued and needs none).
            members = [
                await create_job(
                    conn, queue=unique_queue, run_group=group_id, state="running"
                )
                for _ in range(3)
            ]

            waiter_id = await create_job(
                conn, queue=unique_queue, waitfor_group=group_id, state="waiting"
            )
            await conn.execute(
                "UPDATE jorb SET state = 'finished' WHERE id = ANY($1::bigint[])",
                members,
            )

            groups.append((group_id, waiter_id))

        async def resolve_group(group_id: int):
            """Resolve group dependency."""
            conn = db_pool
            results = await conn.query(
                STMTS["enqueue-next-if-peer-group-is-finished"], group_id
            )
            return len(results)

        # Resolve all groups concurrently: each wakes its one waiter
        assert (
            await asyncio.gather(*[resolve_group(gid) for gid, _ in groups]) == [1] * 3
        )

        # Verify all waiters are queued
        conn = db_pool
        for _group_id, waiter_id in groups:
            waiter = await get_job(conn, waiter_id)
            assert waiter["state"] == "queued"


class TestConcurrentEpochFencing:
    """Epoch fencing under concurrency: exactly one attempt owns the row."""

    async def test_stale_epoch_writers_lose(self, db_pool, unique_queue):
        """After a requeue+reclaim, writers holding the old epoch are no-ops.

        The requeue advances the epoch by itself, so the first attempt is
        already fenced before the second claim even happens.
        """
        conn = db_pool
        job_id = await create_job(conn, queue=unique_queue, state="queued")

        first = await claim(conn, unique_queue)
        assert first["id"] == job_id and first["run_epoch"] == 1

        # the row is requeued (e.g. by the monitor) and claimed again
        await db.requeue_job(
            conn, job_id, allowed_states=("claimed", "running"), reset_errors=False
        )
        second = await claim(conn, unique_queue, pid=2, host="worker-2")
        assert second["run_epoch"] > first["run_epoch"]

        async def finish_with_epoch(epoch: int):
            conn = db_pool
            rows = await conn.query(STMTS["finished"], job_id, {"epoch": epoch}, epoch)
            return len(rows)

        stale, current = await asyncio.gather(
            finish_with_epoch(first["run_epoch"]),
            finish_with_epoch(second["run_epoch"]),
        )
        assert stale == 0  # fenced out
        assert current == 1

        conn = db_pool
        job = await get_job(conn, job_id)
        assert job["state"] == "finished"
        assert job["result"] == {"epoch": second["run_epoch"]}


class TestHighContentionScenarios:
    """Test behavior under high contention."""

    async def test_high_contention_claiming(self, db_pool, unique_queue):
        """Test claiming with many workers competing for few jobs."""
        conn = db_pool

        # Create only 5 jobs
        job_ids = await create_job_batch(
            conn, count=5, queue=unique_queue, state="queued"
        )

        async def aggressive_claimer(worker_id: int):
            """Worker aggressively tries to claim jobs."""
            conn = db_pool
            claimed = []

            # Try 20 times even though only 5 jobs exist
            for _ in range(20):
                result = await claim(
                    conn,
                    unique_queue,
                    pid=worker_id,
                    host=f"worker-{worker_id}",
                )
                if result:
                    claimed.append(result["id"])
                await asyncio.sleep(0.0001)

            return claimed

        # 20 workers compete for 5 jobs
        results = await asyncio.gather(*[aggressive_claimer(i) for i in range(20)])

        # Collect all claims
        all_claimed = []
        for worker_claims in results:
            all_claimed.extend(worker_claims)

        # No duplicates - each job claimed exactly once
        assert len(all_claimed) == len(set(all_claimed))

        # Our 5 jobs should all be claimed
        assert set(all_claimed) == set(job_ids)

    async def test_rapid_state_transitions(self, db_pool, unique_queue):
        """Test rapid state transitions don't cause corruption."""
        conn = db_pool
        job_id = await create_job(conn, queue=unique_queue, state="queued")

        # Multiple operations on same job
        async def claim_and_finish(worker_id: int):
            """Try to claim and finish the job."""
            conn = db_pool
            # Try to claim
            claimed = await claim(
                conn, unique_queue, pid=worker_id, host=f"worker-{worker_id}"
            )

            if claimed:
                # Finish under our claim's epoch
                await conn.query_one(
                    STMTS["finished"],
                    claimed["id"],
                    {"worker": worker_id},
                    claimed["run_epoch"],
                )
                return True
            return False

        # 10 workers race to claim and finish
        results = await asyncio.gather(*[claim_and_finish(i) for i in range(10)])

        # Only one should succeed
        successes = sum(1 for r in results if r)
        assert successes == 1

        # Job should be finished
        conn = db_pool
        job = await get_job(conn, job_id)
        assert job["state"] == "finished"


class TestDeadlockPrevention:
    """Test that our SQL patterns don't cause deadlocks."""

    async def test_concurrent_updates_no_deadlock(self, db_pool, unique_queue):
        """Test that concurrent updates don't cause deadlocks."""
        conn = db_pool

        # Create jobs
        await create_job_batch(conn, count=20, queue=unique_queue, state="queued")

        async def worker_lifecycle(worker_id: int):
            """Complete lifecycle: claim, run, finish."""
            conn = db_pool
            processed = 0

            for _ in range(10):
                # Claim
                claimed = await claim(
                    conn,
                    unique_queue,
                    pid=worker_id,
                    host=f"worker-{worker_id}",
                )

                if not claimed:
                    break

                job_id = claimed["id"]
                epoch = claimed["run_epoch"]

                # Run
                await conn.execute(STMTS["run"], job_id, epoch, None)

                # Small processing delay
                await asyncio.sleep(0.001)

                # Finish
                await conn.query_one(
                    STMTS["finished"], job_id, {"worker": worker_id}, epoch
                )

                processed += 1

            return processed

        # Run 10 workers concurrently
        results = await asyncio.gather(*[worker_lifecycle(i) for i in range(10)])

        # All jobs should be processed
        total_processed = sum(results)
        assert total_processed == 20

        # No jobs should be left in intermediate states
        conn = db_pool
        finished_count = await count_state(conn, unique_queue, "finished")

        assert finished_count == 20


@pytest.mark.stress
class TestStressScenarios:
    """Stress tests with high load."""

    async def test_many_workers_many_jobs(self, db_pool, unique_queue):
        """Test system under high load: 50 workers, 100 jobs."""
        conn = db_pool
        await create_job_batch(conn, count=100, queue=unique_queue, state="queued")

        async def worker_process(worker_id: int):
            """Worker claims and processes jobs."""
            conn = db_pool
            processed = 0

            while True:
                claimed = await claim(
                    conn,
                    unique_queue,
                    pid=worker_id,
                    host=f"worker-{worker_id}",
                )

                if not claimed:
                    break

                epoch = claimed["run_epoch"]
                await conn.execute(STMTS["run"], claimed["id"], epoch, None)
                await asyncio.sleep(0.0001)  # Tiny processing time
                await conn.query_one(
                    STMTS["finished"], claimed["id"], {"worker": worker_id}, epoch
                )

                processed += 1

            return processed

        # 50 workers
        results = await asyncio.gather(*[worker_process(i) for i in range(50)])

        # Verify all jobs processed
        total_processed = sum(results)
        assert total_processed == 100

        # Under that contention every job ran exactly once, to the end: one
        # claim each (no job taken by two workers), and none left behind in
        # an intermediate state. How long it took is the host's business; a
        # throughput claim belongs to `hyper jobs bench`.
        rows = await conn.query(
            "SELECT state, attempts FROM jorb WHERE queue = $1", unique_queue
        )
        assert [(r["state"], r["attempts"]) for r in rows] == [("finished", 1)] * 100


@pytest.mark.integration
class TestConcurrencyIntegration:
    """Integration tests for concurrent workflows."""

    async def test_concurrent_dependency_workflow(self, db_pool, unique_queue):
        """Test complex workflow with concurrent dependency resolution."""
        conn = db_pool

        # Create fan-out pattern: 1 parent -> 5 children
        parent_id = await create_job(conn, queue=unique_queue, state="queued")

        child_ids = []
        for _ in range(5):
            child_id = await create_job(
                conn, queue=unique_queue, waitfor_job=parent_id, state="waiting"
            )
            child_ids.append(child_id)

        # Process parent
        claimed = await claim(conn, unique_queue)
        epoch = claimed["run_epoch"]
        await conn.execute(STMTS["run"], claimed["id"], epoch, None)
        await conn.query_one(STMTS["finished"], claimed["id"], {}, epoch)

        # Trigger dependency resolution
        await conn.query(STMTS["enqueue-next-self-finished"], parent_id)

        # Process children concurrently
        async def process_child(worker_id: int):
            """Claim and process a child job."""
            conn = db_pool
            claimed = await claim(
                conn, unique_queue, pid=worker_id, host=f"worker-{worker_id}"
            )
            if claimed:
                epoch = claimed["run_epoch"]
                await conn.execute(STMTS["run"], claimed["id"], epoch, None)
                await conn.query_one(STMTS["finished"], claimed["id"], {}, epoch)
                return claimed["id"]
            return None

        # 5 workers process 5 children
        results = await asyncio.gather(*[process_child(i) for i in range(5)])

        # All children should be processed
        processed_ids = [r for r in results if r]
        assert len(processed_ids) == 5
        assert set(processed_ids) == set(child_ids)

        # Verify all finished
        conn = db_pool
        for child_id in child_ids:
            child = await get_job(conn, child_id)
            assert child["state"] == "finished"
