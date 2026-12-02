"""
Hypothesis Property Tests for Live Producer-Consumer Workflows

These tests run ACTUAL pyjobby workers against live PostgreSQL to verify
real-world producer-consumer scenarios under property-based testing.

This is advanced integration testing that:
1. Spawns real worker processes
2. Generates random job creation patterns
3. Verifies all jobs are processed correctly
4. Tests concurrent producers and consumers
5. Validates system stability under various loads

WARNING: These tests are SLOW (spawn real processes, wait for processing)
"""

import asyncio
import multiprocessing
import signal
import threading
import time

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import __version__
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.monitor import sweep_dead_workers
from hyperdjango.jobs.pj import STMTS, WORKER_REGISTER_SQL, Worker
from hyperdjango.jobs.procs import wait_until
from hypothesis import HealthCheck, Phase, assume, given, settings
from hypothesis import strategies as st

from pyjobby_tests.utils.factories import create_job

pytestmark = [pytest.mark.asyncio, pytest.mark.hypothesis, pytest.mark.slow]


# ============================================================================
# Test Job Implementations
# ============================================================================


class SuccessJob:
    """Simple job that always succeeds for testing."""

    def __init__(self, s, job):
        self.s = s
        self.job = job

    def task(self, **kwargs):
        """Record that this job ran."""
        return {"status": "success", "job_id": self.job["id"], "timestamp": time.time()}


class CountingJob:
    """Job that increments a counter in worker cache."""

    def __init__(self, s, job):
        self.s = s
        self.job = job

    def task(self, **kwargs):
        """Increment counter."""
        count = self.s.cache.get("job_count", 0)
        self.s.cache["job_count"] = count + 1
        return {"count": count + 1, "job_id": self.job["id"]}


class SlowJob:
    """Job that takes time to complete."""

    def __init__(self, s, job):
        self.s = s
        self.job = job

    async def task(self, sleep_time: float = 0.1, **kwargs):
        """Sleep for specified time."""
        await asyncio.sleep(sleep_time)
        return {"slept": sleep_time, "job_id": self.job["id"]}


# ============================================================================
# Helper Functions
# ============================================================================


def run_worker_process(
    worker_id: int,
    queue: str,
    database_url: str,
    duration_seconds: int = 10,
    job_sleep_seconds: float = 0,
):
    """Run a single worker process for specified duration.

    A simplified worker loop matching the schema v1 statements: it registers
    in jorb_worker (so the monitor's dead-worker sweep can reclaim its jobs
    if it dies), claims with its registry id, and drives the epoch-fenced
    run/finished/dead-lettered statements.

    ``job_sleep_seconds`` holds each job in 'running' for that long, so a
    test can kill the process while it demonstrably owns work.

    SIGTERM/SIGINT stop the loop after the job in hand, the way a real
    worker drains: ``terminate()`` then ends the process at once instead of
    leaving the caller's ``join(timeout=2)`` to run out before a SIGKILL."""
    stopping = threading.Event()

    def signal_handler(signum, frame):
        """Handle shutdown signal: finish the current job, then stop."""
        stopping.set()

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    async def run_worker():
        """Run worker async."""
        # The process's own Database (a worker process opens its own pool).
        database = await pjdb.open_database(database_url, min_size=1, max_size=2)
        worker = Worker(
            database_url=database_url,
            qname=queue,
            capabilities=("test",),
            fleet_index=worker_id,
            poll_interval_seconds=1,  # Check frequently for tests
            database=database,
            job_packages=("pyjobby_tests",),
        )

        # Register in the worker registry (as the real worker loop does)
        registry_id = await database.query_val(
            WORKER_REGISTER_SQL,
            worker.node,
            worker.pid,
            queue,
            list(worker.capabilities),
            worker.priority_ceiling,
            worker.app_version,
            __version__,
            worker.job_threads,
        )

        # Run for specified duration
        start_time = time.time()
        while time.time() - start_time < duration_seconds and not stopping.is_set():
            # Poll for job
            jobs = await database.query(
                STMTS["claim"],
                worker.pid,
                worker.node,
                worker.qname,
                list(worker.capabilities),
                worker.priority_ceiling,
                registry_id,
                None,
            )

            if jobs:
                job = jobs[0]
                epoch = job["run_epoch"]
                try:
                    # Mark as running (no deadline for these driver loops)
                    await database.query(STMTS["run"], job["id"], epoch, None)

                    # Execute job (simplified - no class loading for speed)
                    if job_sleep_seconds:
                        await asyncio.sleep(job_sleep_seconds)
                    result = {"status": "success", "job_id": job["id"]}

                    # Mark as finished
                    await database.query(STMTS["finished"], job["id"], result, epoch)

                except Exception as e:  # blind-except: the simulated worker records any failure as the job's crash
                    # Mark as dead-lettered (terminal: a dead letter)
                    await database.query(
                        STMTS["dead_lettered"], job["id"], str(e), "", epoch
                    )
            else:
                # Sleep if no jobs
                await asyncio.sleep(0.1)

        await database.disconnect()

    # Run the worker
    asyncio.run(run_worker())


async def wait_for_jobs_completion(
    conn: Database,
    job_ids: list[int],
    timeout_seconds: int = 30,
    poll_interval_seconds: float = 0.5,
) -> bool:
    """
    Wait for all jobs to reach terminal state (finished/dead-lettered/cancelled).

    Returns True if all completed, False if timeout.
    """
    start_time = time.time()

    while time.time() - start_time < timeout_seconds:
        # Check if all jobs are in terminal states
        result = await conn.query_val(
            """SELECT COUNT(*) FROM jorb
               WHERE id = ANY($1::bigint[])
                 AND state IN ('finished', 'dead_lettered', 'cancelled')""",
            job_ids,
        )

        if result == len(job_ids):
            return True

        await asyncio.sleep(poll_interval_seconds)

    return False


async def get_job_states(conn: Database, job_ids: list[int]) -> dict[str, int]:
    """Get count of jobs in each state."""
    results = await conn.query(
        """SELECT state, COUNT(*) as count FROM jorb
           WHERE id = ANY($1::bigint[])
           GROUP BY state""",
        job_ids,
    )

    return {row["state"]: row["count"] for row in results}


# ============================================================================
# Property Tests: Live Worker Integration
# ============================================================================


@pytest.mark.hypothesis
class TestLiveProducerConsumerWorkflows:
    """Property tests with real workers processing real jobs."""

    @settings(
        max_examples=10,  # Fewer examples because these are slow
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.too_slow,
        ],
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
    )
    @given(
        job_count=st.integers(min_value=1, max_value=20),
        worker_count=st.integers(min_value=1, max_value=3),
    )
    async def test_all_jobs_eventually_processed(
        self, database_url, db_connection, job_count: int, worker_count: int
    ):
        """
        Property: Given N jobs and M workers, all N jobs should eventually be processed.

        This is the CORE producer-consumer invariant.
        """
        assume(job_count >= worker_count)  # Ensure enough work

        conn = db_connection

        try:
            # Create jobs
            job_ids = []
            for i in range(job_count):
                job_id = await create_job(
                    conn,
                    state="queued",
                    queue="test",
                    admin_data={"test_job_number": i},
                )
                job_ids.append(job_id)

            # Start workers
            workers = []
            for i in range(worker_count):
                p = multiprocessing.Process(
                    daemon=True,
                    target=run_worker_process,
                    args=(i, "test", database_url, 15),  # Run for 15 seconds
                )
                p.start()
                workers.append(p)

            # Wait for jobs to complete
            completed = await wait_for_jobs_completion(
                conn, job_ids, timeout_seconds=20
            )

            # Stop workers
            for p in workers:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
                    if p.is_alive():
                        p.kill()
                        p.join()

            # Verify completion
            assert completed, f"Not all jobs completed within timeout"

            # Get final states
            states = await get_job_states(conn, job_ids)

            # INVARIANT: All jobs should be finished (or dead-lettered, but should be finished)
            finished_count = states.get("finished", 0)
            dead_lettered_count = states.get("dead_lettered", 0)

            # At least 90% should have finished successfully
            success_rate = finished_count / job_count
            assert success_rate >= 0.9, (
                f"Success rate too low: {success_rate:.1%} ({finished_count}/{job_count} finished, {dead_lettered_count} dead-lettered)"
            )

            # INVARIANT: No jobs should remain in claimed/running state
            assert states.get("claimed", 0) == 0, "Jobs stuck in claimed state"
            assert states.get("running", 0) == 0, "Jobs stuck in running state"

        finally:
            # Cleanup
            await conn.execute("DELETE FROM jorb")

    @settings(
        max_examples=10,
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.too_slow,
        ],
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
    )
    @given(
        job_count=st.integers(min_value=5, max_value=15),
    )
    async def test_no_duplicate_processing(
        self, database_url, db_connection, job_count: int
    ):
        """
        Property: Each job should be processed exactly once (no duplicates).

        This tests the SKIP LOCKED mechanism.
        """
        conn = db_connection

        try:
            # Create jobs with unique markers
            job_ids = []
            for i in range(job_count):
                job_id = await create_job(
                    conn,
                    state="queued",
                    queue="test",
                    admin_data={"unique_id": f"job-{i}"},
                )
                job_ids.append(job_id)

            # Start multiple workers (high concurrency to stress test)
            worker_count = 3
            workers = []
            for i in range(worker_count):
                p = multiprocessing.Process(
                    daemon=True,
                    target=run_worker_process,
                    args=(i, "test", database_url, 10),
                )
                p.start()
                workers.append(p)

            # Wait for completion
            await wait_for_jobs_completion(conn, job_ids, timeout_seconds=15)

            # Stop workers
            for p in workers:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
                    if p.is_alive():
                        p.kill()
                        p.join()

            # INVARIANT: Each job should have attempts = 1 (processed exactly once)
            results = await conn.query(
                """SELECT id, attempts FROM jorb WHERE id = ANY($1::bigint[])""",
                job_ids,
            )

            for row in results:
                assert row["attempts"] == 1, (
                    f"Job {row['id']} was processed {row['attempts']} times (expected 1)"
                )

        finally:
            await conn.execute("DELETE FROM jorb")

    @settings(
        max_examples=5,  # Very slow test
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.too_slow,
        ],
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
    )
    @given(
        job_batches=st.lists(
            st.integers(min_value=1, max_value=5), min_size=2, max_size=4
        ),
    )
    async def test_continuous_producer_consumer(
        self, database_url, db_connection, job_batches: list[int]
    ):
        """
        Property: Continuous producers adding jobs should all be consumed.

        Tests producer-consumer pattern with jobs arriving over time.
        """
        conn = db_connection

        try:
            # Start workers first
            worker_count = 2
            workers = []
            for i in range(worker_count):
                p = multiprocessing.Process(
                    daemon=True,
                    target=run_worker_process,
                    args=(i, "test", database_url, 20),  # Run longer
                )
                p.start()
                workers.append(p)

            # Produce jobs in batches over time
            all_job_ids = []
            for batch_idx, batch_size in enumerate(job_batches):
                # Create batch of jobs
                batch_ids = []
                for i in range(batch_size):
                    job_id = await create_job(
                        conn,
                        state="queued",
                        queue="test",
                        admin_data={"batch": batch_idx, "job_in_batch": i},
                    )
                    batch_ids.append(job_id)
                    all_job_ids.append(job_id)

                # Wait a bit before next batch (simulate real-world job arrival)
                await asyncio.sleep(1)

            # Wait for all jobs to complete
            completed = await wait_for_jobs_completion(
                conn, all_job_ids, timeout_seconds=25
            )

            # Stop workers
            for p in workers:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
                    if p.is_alive():
                        p.kill()
                        p.join()

            # INVARIANT: All jobs across all batches should be processed
            assert completed, "Not all jobs completed"

            states = await get_job_states(conn, all_job_ids)
            finished_count = states.get("finished", 0)

            success_rate = finished_count / len(all_job_ids)
            assert success_rate >= 0.9, (
                f"Success rate: {success_rate:.1%} ({finished_count}/{len(all_job_ids)})"
            )

        finally:
            await conn.execute("DELETE FROM jorb")

    @settings(
        max_examples=5,
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.too_slow,
        ],
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
    )
    @given(
        job_count=st.integers(min_value=5, max_value=10),
    )
    async def test_worker_crash_and_recovery(
        self, database_url, db_connection, job_count: int
    ):
        """
        Property: If a worker crashes, its in-flight jobs are reclaimed and
        finished by another worker.

        Schema v1 moved recovery out of the worker: a killed worker never
        deregisters, so its ``jorb_worker.last_seen_at`` goes stale and the
        monitor's dead-worker sweep requeues everything it was holding.
        """
        conn = db_connection

        try:
            # Create jobs
            job_ids = []
            for i in range(job_count):
                job_id = await create_job(
                    conn, state="queued", queue="test", admin_data={"job_number": i}
                )
                job_ids.append(job_id)

            # Start a worker that holds each job long enough to still own one
            # when we kill it
            worker1 = multiprocessing.Process(
                daemon=True,
                target=run_worker_process,
                args=(1, "test", database_url, 30, 10),
            )
            worker1.start()

            # Until it owns a job: the process start (spawn, imports, connect)
            # has no fixed length, so the kill waits for the claim it needs,
            # not for a guess at how long the start takes.
            await wait_until(
                lambda: conn.query_val(
                    """SELECT count(*) FROM jorb
                       WHERE id = ANY($1::bigint[])
                         AND state IN ('claimed', 'running')""",
                    job_ids,
                ),
                timeout=60,
                what="the worker owns a job",
            )

            # KILL the worker (simulate crash) — no graceful deregistration
            if worker1.is_alive():
                worker1.kill()
                worker1.join()

            # Until its heartbeat is older than the grace the sweep uses below.
            await wait_until(
                lambda: conn.query_val(
                    """SELECT bool_and(last_seen_at < now() - interval '1 second')
                       FROM jorb_worker WHERE shutdown_at IS NULL"""
                ),
                timeout=30,
                what="the dead worker's heartbeat aged past the grace",
            )

            in_flight = await conn.query_val(
                """SELECT count(*) FROM jorb
                   WHERE id = ANY($1::bigint[])
                     AND state IN ('claimed', 'running')""",
                job_ids,
            )
            assert in_flight >= 1, "worker died without owning any job"

            # The monitor sweep reclaims exactly the orphaned in-flight jobs
            requeued = await sweep_dead_workers(conn, liveness_grace_seconds=1)
            assert requeued == in_flight, (
                f"sweep requeued {requeued} jobs, {in_flight} were orphaned"
            )

            still_stuck = await conn.query_val(
                """SELECT count(*) FROM jorb
                   WHERE id = ANY($1::bigint[])
                     AND state IN ('claimed', 'running')""",
                job_ids,
            )
            assert still_stuck == 0, "orphaned jobs left in claimed/running"

            # The crashed worker is retired from the registry
            workers_live = await conn.query_val(
                "SELECT count(*) FROM jorb_worker WHERE shutdown_at IS NULL"
            )
            assert workers_live == 0

            # A fresh worker picks the requeued jobs back up
            worker2 = multiprocessing.Process(
                daemon=True,
                target=run_worker_process,
                args=(2, "test", database_url, 15),
            )
            worker2.start()

            # Wait for all jobs to complete
            completed = await wait_for_jobs_completion(
                conn, job_ids, timeout_seconds=20
            )

            # Stop worker
            if worker2.is_alive():
                worker2.terminate()
                worker2.join(timeout=2)
                if worker2.is_alive():
                    worker2.kill()
                    worker2.join()

            # INVARIANT: All jobs should eventually be processed despite crash
            assert completed, "Not all jobs completed after crash recovery"

            states = await get_job_states(conn, job_ids)
            assert states.get("finished", 0) == job_count, (
                f"expected every job finished after recovery, got {states}"
            )

        finally:
            await conn.execute("DELETE FROM jorb")
            await conn.execute("DELETE FROM jorb_worker")


# ============================================================================
# Property Tests: Priority and Capability Routing (Live)
# ============================================================================


@pytest.mark.hypothesis
class TestLivePriorityAndCapability:
    """Property tests for priority and capability with real workers."""

    @settings(
        max_examples=5,
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.too_slow,
        ],
    )
    @given(
        high_prio_count=st.integers(min_value=1, max_value=5),
        low_prio_count=st.integers(min_value=1, max_value=5),
    )
    async def test_priority_ordering_in_practice(
        self, database_url, db_connection, high_prio_count: int, low_prio_count: int
    ):
        """
        Property: High priority jobs should be processed before low priority jobs.
        """
        conn = db_connection

        try:
            # Create high priority jobs
            high_prio_ids = []
            for i in range(high_prio_count):
                job_id = await create_job(
                    conn,
                    state="queued",
                    queue="test",
                    priority=10,
                    admin_data={"priority": "high", "order": i},
                )
                high_prio_ids.append(job_id)

            # Create low priority jobs
            low_prio_ids = []
            for i in range(low_prio_count):
                job_id = await create_job(
                    conn,
                    state="queued",
                    queue="test",
                    priority=1000,
                    admin_data={"priority": "low", "order": i},
                )
                low_prio_ids.append(job_id)

            # Start ONE worker (to enforce ordering)
            worker = multiprocessing.Process(
                daemon=True,
                target=run_worker_process,
                args=(1, "test", database_url, 15),
            )
            worker.start()

            # Wait for all to complete
            all_ids = high_prio_ids + low_prio_ids
            await wait_for_jobs_completion(conn, all_ids, timeout_seconds=20)

            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=2)
                if worker.is_alive():
                    worker.kill()
                    worker.join()

            # Check completion timestamps
            high_prio_times = await conn.query(
                """SELECT id, updated_at FROM jorb
                   WHERE id = ANY($1::bigint[]) AND state = 'finished'
                   ORDER BY updated_at""",
                high_prio_ids,
            )

            low_prio_times = await conn.query(
                """SELECT id, updated_at FROM jorb
                   WHERE id = ANY($1::bigint[]) AND state = 'finished'
                   ORDER BY updated_at""",
                low_prio_ids,
            )

            # INVARIANT: Last high priority job should finish before first low priority job
            if high_prio_times and low_prio_times:
                last_high_prio = high_prio_times[-1]["updated_at"]
                first_low_prio = low_prio_times[0]["updated_at"]

                assert last_high_prio <= first_low_prio, (
                    "Low priority job finished before all high priority jobs"
                )

        finally:
            await conn.execute("DELETE FROM jorb")
