"""
Performance & scalability measurements.

Throughput, latency, scalability and resource usage, measured and PRINTED:
an opt-in file whose numbers are the result (``hyper-test`` keeps a passing
test's output for it). What is asserted is what each measured operation must
have done -- every job written, every read answering its own row, a chain
linked, a pool's connections shared -- never how fast this host did it: a
floor such as "at least 50 jobs/sec" or "average under 20 ms" is a claim about
the machine, and a loaded runner fails it with the code correct
(``scripts/check_timing_assertions.py``). A throughput regression is judged by
a scaling workload against the machine's own control (``benchmarks/scaling``).

Test categories:
1. Throughput - jobs/second for enqueue and processing
2. Latency - time from enqueue to completion
3. Scalability - performance with increasing load
4. Large DAGs - handling complex dependency graphs
5. Connection pooling - database connection efficiency
6. Concurrent workers - multi-worker scalability
"""

# hyper-test-opt-in: performance
# hyper-test-concurrency: exclusive

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dags import DAGBuilder

from pyjobby_tests.utils.factories import get_job

_COUNT_IN_QUEUE = (
    "SELECT count(*) FROM jorb WHERE id = ANY($1::bigint[]) AND queue = $2"
)


async def _assert_all_written(db_pool, job_ids: list[int], queue: str) -> None:
    """Every enqueue returned its own id, and every one is a row on ``queue``."""
    assert len(set(job_ids)) == len(job_ids), "an id was returned twice"
    written = await db_pool.query_val(_COUNT_IN_QUEUE, job_ids, queue)
    assert written == len(job_ids), f"{written} of {len(job_ids)} jobs written"


@dataclass(frozen=True, slots=True)
class _DagShape:
    """A DAG's jobs, how many wait for none (a chain's head) and how many are
    queued to run."""

    jobs: int
    heads: int
    queued: int


async def _dag_shape(db_pool, dag_id: int) -> _DagShape:
    row = await db_pool.query_one(
        "SELECT count(*) AS jobs, "
        "count(*) FILTER (WHERE waitfor_job IS NULL) AS heads, "
        "count(*) FILTER (WHERE state = 'queued') AS queued "
        "FROM jorb WHERE dag_id = $1",
        dag_id,
    )
    return _DagShape(jobs=row["jobs"], heads=row["heads"], queued=row["queued"])


@pytest.mark.slow
@pytest.mark.performance
class TestThroughputBenchmarks:
    """Benchmark throughput (jobs/second) for various operations."""

    @pytest.mark.asyncio
    async def test_enqueue_throughput_single_jobs(self, db_pool):
        """Benchmark: Enqueue single jobs one at a time."""
        client = JobClient(db_pool)

        num_jobs = 100
        start_time = time.time()

        job_ids = []
        for i in range(num_jobs):
            job_id = await client.enqueue(
                "test.BenchmarkJob", kwargs={"index": i}, queue="benchmark"
            )
            job_ids.append(job_id)

        elapsed = time.time() - start_time
        throughput = num_jobs / elapsed

        print(
            f"\n📊 Enqueue throughput (single): {throughput:.1f} jobs/sec ({num_jobs} jobs in {elapsed:.2f}s)"
        )
        await _assert_all_written(db_pool, job_ids, "benchmark")

        # Cleanup
        for job_id in job_ids:
            await db_pool.execute("DELETE FROM jorb WHERE id = $1", job_id)

    @pytest.mark.asyncio
    async def test_enqueue_throughput_batch(self, db_pool):
        """Benchmark: Batch enqueue performance."""
        client = JobClient(db_pool)

        num_jobs = 1000
        batch_size = 100

        start_time = time.time()

        job_ids = []
        for batch_start in range(0, num_jobs, batch_size):
            batch_jobs = []
            for i in range(batch_start, min(batch_start + batch_size, num_jobs)):
                job_id = await client.enqueue(
                    "test.BenchmarkJob", kwargs={"batch": i}, queue="benchmark"
                )
                batch_jobs.append(job_id)
            job_ids.extend(batch_jobs)

        elapsed = time.time() - start_time
        throughput = num_jobs / elapsed

        print(
            f"\n📊 Enqueue throughput (batch): {throughput:.1f} jobs/sec ({num_jobs} jobs in {elapsed:.2f}s)"
        )
        await _assert_all_written(db_pool, job_ids, "benchmark")

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE id = ANY($1::bigint[])", job_ids)

    @pytest.mark.asyncio
    async def test_query_throughput(self, db_pool):
        """Benchmark: Job query throughput."""
        # Create test jobs
        job_ids = []
        for i in range(100):
            job_id = await db_pool.query_val(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state)
                VALUES ($1, $2, $3, $4)
                RETURNING id
            """,
                "test.Job",
                {"i": i},
                "benchmark",
                "queued",
            )
            job_ids.append(job_id)

        # Benchmark queries
        num_queries = 1000
        start_time = time.time()

        misread = 0
        for n in range(num_queries):
            job_id = job_ids[n % len(job_ids)]
            job = await get_job(db_pool, job_id)
            misread += job is None or job["id"] != job_id

        elapsed = time.time() - start_time
        throughput = num_queries / elapsed

        print(
            f"\n📊 Query throughput: {throughput:.1f} queries/sec ({num_queries} queries in {elapsed:.2f}s)"
        )

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE id = ANY($1::bigint[])", job_ids)

        assert misread == 0, f"{misread} of {num_queries} reads missed their own row"


@pytest.mark.slow
@pytest.mark.performance
class TestLatencyBenchmarks:
    """Benchmark latency for job lifecycle operations."""

    @pytest.mark.asyncio
    async def test_enqueue_latency(self, db_pool):
        """Benchmark: Latency for single job enqueue operation."""
        client = JobClient(db_pool)

        num_samples = 100
        latencies = []

        for i in range(num_samples):
            start = time.time()

            job_id = await client.enqueue(
                "test.Job", kwargs={"sample": i}, queue="latency_test"
            )

            latency = (time.time() - start) * 1000  # Convert to ms
            latencies.append(latency)
            await _assert_all_written(db_pool, [job_id], "latency_test")

            # Cleanup
            await db_pool.execute("DELETE FROM jorb WHERE id = $1", job_id)

        # Calculate statistics
        avg_latency = sum(latencies) / len(latencies)
        p50_latency = sorted(latencies)[len(latencies) // 2]
        p95_latency = sorted(latencies)[int(len(latencies) * 0.95)]
        p99_latency = sorted(latencies)[int(len(latencies) * 0.99)]

        print(f"\n📊 Enqueue latency (ms):")
        print(f"   Average: {avg_latency:.2f}ms")
        print(f"   P50: {p50_latency:.2f}ms")
        print(f"   P95: {p95_latency:.2f}ms")
        print(f"   P99: {p99_latency:.2f}ms")
        assert len(latencies) == num_samples

    @pytest.mark.asyncio
    async def test_state_update_latency(self, db_pool):
        """Benchmark: Latency for job state updates."""
        # Create test job
        job_id = await db_pool.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state)
            VALUES ($1, $2, $3, $4)
            RETURNING id
        """,
            "test.Job",
            {},
            "latency_test",
            "queued",
        )

        num_samples = 100
        latencies = []

        states = ["queued", "claimed", "running", "finished"]

        for i in range(num_samples):
            state = states[i % len(states)]

            start = time.time()

            await db_pool.execute(
                """
                UPDATE jorb
                SET state = $2, updated_at = $3
                WHERE id = $1
            """,
                job_id,
                state,
                datetime.now(UTC),
            )

            latency = (time.time() - start) * 1000
            latencies.append(latency)

        # Calculate statistics
        avg_latency = sum(latencies) / len(latencies)
        p95_latency = sorted(latencies)[int(len(latencies) * 0.95)]

        print(
            f"\n📊 State update latency: avg={avg_latency:.2f}ms, p95={p95_latency:.2f}ms"
        )

        # Every update landed: the row holds the last state written.
        final = await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE id = $1", job_id)

        assert final == states[(num_samples - 1) % len(states)], final


@pytest.mark.slow
@pytest.mark.performance
class TestScalabilityBenchmarks:
    """Benchmark scalability with increasing load."""

    @pytest.mark.asyncio
    async def test_scaling_job_count(self, db_pool):
        """Benchmark: Performance with increasing number of jobs."""
        client = JobClient(db_pool)

        test_sizes = [10, 50, 100, 500, 1000]
        results = []

        for size in test_sizes:
            start_time = time.time()

            # Enqueue jobs
            job_ids = []
            for i in range(size):
                job_id = await client.enqueue(
                    "test.Job", kwargs={"index": i}, queue="scaling_test"
                )
                job_ids.append(job_id)

            elapsed = time.time() - start_time
            throughput = size / elapsed

            results.append((size, throughput, elapsed))

            print(f"\n📊 {size:4d} jobs: {throughput:6.1f} jobs/sec ({elapsed:.2f}s)")
            await _assert_all_written(db_pool, job_ids, "scaling_test")

            # Cleanup
            await db_pool.execute(
                "DELETE FROM jorb WHERE id = ANY($1::bigint[])", job_ids
            )

        # How throughput held from the smallest batch to the largest: printed,
        # a reading of this host (two readings of a shared host race each other).
        first_throughput = results[0][1]
        last_throughput = results[-1][1]
        change = (first_throughput - last_throughput) / first_throughput
        print(
            f"\n📊 Throughput change, {test_sizes[0]} -> {test_sizes[-1]}: {-change:+.1%}"
        )
        assert [size for size, _, _ in results] == test_sizes

    @pytest.mark.asyncio
    async def test_scaling_concurrent_queries(self, db_pool):
        """Benchmark: Concurrent query performance."""
        # Create test jobs
        job_ids = []
        for i in range(10):
            job_id = await db_pool.query_val(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state)
                VALUES ($1, $2, $3, $4)
                RETURNING id
            """,
                "test.Job",
                {"i": i},
                "concurrent_test",
                "queued",
            )
            job_ids.append(job_id)

        async def query_job(job_id):
            """Query a single job."""
            return await get_job(db_pool, job_id)

        # Test with increasing concurrency
        concurrency_levels = [1, 10, 50, 100]

        for concurrency in concurrency_levels:
            # Create concurrent queries
            queries = []
            for i in range(concurrency):
                job_id = job_ids[i % len(job_ids)]
                queries.append(query_job(job_id))

            start_time = time.time()
            await asyncio.gather(*queries)
            elapsed = time.time() - start_time

            throughput = concurrency / elapsed

            print(
                f"\n📊 Concurrency {concurrency:3d}: {throughput:6.1f} queries/sec ({elapsed:.3f}s)"
            )

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE id = ANY($1::bigint[])", job_ids)


@pytest.mark.slow
@pytest.mark.performance
class TestLargeDAGBenchmarks:
    """Benchmark performance with large DAG structures."""

    @pytest.mark.asyncio
    async def test_large_linear_dag_creation(self, db_pool):
        """Benchmark: Create large linear DAG (100 jobs)."""
        # Create DAG
        dag_id = await db_pool.query_val(
            """
            INSERT INTO jorb_dag (name, created_at)
            VALUES ($1, $2)
            RETURNING id
        """,
            "Large Linear DAG",
            datetime.now(UTC),
        )

        num_jobs = 100

        start_time = time.time()

        # Create linear chain
        prev_job_id = None
        job_ids = []

        for i in range(num_jobs):
            job_id = await db_pool.query_val(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state, dag_id, waitfor_job)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id
            """,
                "test.Job",
                {"step": i},
                "dag_test",
                "queued" if i == 0 else "waiting",
                dag_id,
                prev_job_id,
            )

            job_ids.append(job_id)
            prev_job_id = job_id

        elapsed = time.time() - start_time
        throughput = num_jobs / elapsed

        print(
            f"\n📊 Large linear DAG creation: {throughput:.1f} jobs/sec ({num_jobs} jobs in {elapsed:.2f}s)"
        )
        shape = await _dag_shape(db_pool, dag_id)

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE dag_id = $1", dag_id)
        await db_pool.execute("DELETE FROM jorb_dag WHERE id = $1", dag_id)

        # One chain: every job but the head waits for the one before it.
        assert shape == _DagShape(jobs=num_jobs, heads=1, queued=1), shape

    @pytest.mark.asyncio
    async def test_large_parallel_dag_creation(self, db_pool):
        """Benchmark: Create large parallel DAG (10 branches x 10 jobs)."""
        # Create DAG
        dag_id = await db_pool.query_val(
            """
            INSERT INTO jorb_dag (name, created_at)
            VALUES ($1, $2)
            RETURNING id
        """,
            "Large Parallel DAG",
            datetime.now(UTC),
        )

        num_branches = 10
        jobs_per_branch = 10
        total_jobs = num_branches * jobs_per_branch

        start_time = time.time()

        job_ids = []

        # Create parallel branches
        for branch in range(num_branches):
            prev_job_id = None

            for step in range(jobs_per_branch):
                job_id = await db_pool.query_val(
                    """
                    INSERT INTO jorb (job_name, kwargs, queue, state, dag_id, waitfor_job)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    RETURNING id
                """,
                    "test.Job",
                    {"branch": branch, "step": step},
                    "dag_test",
                    "queued" if step == 0 else "waiting",
                    dag_id,
                    prev_job_id,
                )

                job_ids.append(job_id)
                prev_job_id = job_id

        elapsed = time.time() - start_time
        throughput = total_jobs / elapsed

        print(
            f"\n📊 Large parallel DAG creation: {throughput:.1f} jobs/sec ({total_jobs} jobs in {elapsed:.2f}s)"
        )
        shape = await _dag_shape(db_pool, dag_id)

        # Cleanup
        await db_pool.execute("DELETE FROM jorb WHERE dag_id = $1", dag_id)
        await db_pool.execute("DELETE FROM jorb_dag WHERE id = $1", dag_id)

        # One chain per branch: a queued head each, the rest waiting.
        assert shape == _DagShape(
            jobs=total_jobs, heads=num_branches, queued=num_branches
        ), shape

    def test_dag_validation_performance(self):
        """Benchmark: DAG cycle validation on large DAG.

        Schema v1 has no ``validate_dag_acyclic()`` SQL function: cycle
        detection is pre-flight, client side, in ``DAGBuilder.validate()``
        (plus ``topological_sort()``), so that is what gets benchmarked.
        """
        num_jobs = 50

        # Linear chain (no cycles)
        dag = DAGBuilder(name="Validation Test DAG", queue="dag_test")
        prev = None
        for i in range(num_jobs):
            prev = dag.add("test.Job", {"i": i}, depends_on=[prev] if prev else None)

        assert len(dag.nodes) == num_jobs

        # Benchmark validation
        num_validations = 10
        start_time = time.time()

        for _ in range(num_validations):
            dag.validate()  # raises ValueError on a cycle
            levels = dag.topological_sort()
            assert len(levels) == num_jobs  # strictly linear: one node per level

        elapsed = time.time() - start_time
        avg_validation = (elapsed / num_validations) * 1000  # ms

        print(f"\n📊 DAG validation ({num_jobs} jobs): {avg_validation:.2f}ms average")

        # A real cycle is still detected (validation is not a no-op)
        cyclic = DAGBuilder(name="Cyclic DAG")
        a = cyclic.add("test.A")
        b = cyclic.add("test.B", depends_on=[a])
        a.depends_on.append(b)
        with pytest.raises(ValueError, match="cycle"):
            cyclic.validate()


@pytest.mark.slow
@pytest.mark.performance
class TestConnectionPoolingBenchmarks:
    """Benchmark database connection pool performance."""

    @pytest.mark.asyncio
    async def test_connection_pool_under_load(self, db_pool):
        """Benchmark: Connection pool handling concurrent queries."""

        async def query():
            """Execute a query using the pool."""
            conn = db_pool
            return await conn.query_val("SELECT COUNT(*) FROM jorb")

        # Test with increasing concurrent load
        load_levels = [10, 50, 100]

        for load in load_levels:
            start_time = time.time()

            # Execute concurrent queries
            results = await asyncio.gather(*[query() for _ in range(load)])

            elapsed = time.time() - start_time
            throughput = load / elapsed

            print(
                f"\n📊 Connection pool (load={load}): {throughput:.1f} queries/sec ({elapsed:.3f}s)"
            )

            # Every acquired connection answered with a real row count
            assert len(results) == load
            assert all(isinstance(r, int) and r >= 0 for r in results)

    @pytest.mark.asyncio
    async def test_connection_pool_saturation(self, db_pool):
        """Benchmark: three times the pool's connections in operations at once.

        Each operation holds its connection for 100 ms SERVER-side
        (``pg_sleep`` in the statement) and answers its backend's pid. It
        once slept client-side BEFORE taking a connection, so the operations
        never contended for the pool at all, and its "took at least 0.27 s"
        failed on every host (0.11 s). What saturation must do is asserted:
        every operation answered, on at most the pool's connections."""
        pool_size = db_pool.max_size
        num_operations = pool_size * 3

        async def long_query() -> int:
            return await db_pool.query_val("SELECT pg_backend_pid() FROM pg_sleep(0.1)")

        start_time = time.time()

        pids = await asyncio.gather(*[long_query() for _ in range(num_operations)])

        elapsed = time.time() - start_time
        backends = len(set(pids))

        print(
            f"\n📊 Pool saturation ({num_operations} ops, {pool_size} connections, "
            f"{backends} used): {elapsed:.2f}s"
        )

        assert len(pids) == num_operations
        assert 1 <= backends <= pool_size, (
            f"{num_operations} operations ran on {backends} connections; "
            f"the pool holds {pool_size}"
        )


@pytest.mark.slow
@pytest.mark.performance
class TestMemoryUsageBenchmarks:
    """Benchmark memory usage for various operations."""

    @pytest.mark.asyncio
    async def test_large_result_storage(self, db_pool):
        """Benchmark: Storing large results."""
        # Test result sizes
        result_sizes = [1, 10, 100, 1000, 10000]  # Number of items

        for size in result_sizes:
            # Create large result
            result = {"data": list(range(size))}

            start_time = time.time()

            # Store in database
            job_id = await db_pool.query_val(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state, result)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
            """,
                "test.Job",
                {},
                "memory_test",
                "finished",
                result,
            )

            # Retrieve from database
            retrieved_job = await get_job(db_pool, job_id)

            elapsed = (time.time() - start_time) * 1000  # ms

            print(f"\n📊 Result size {size:5d} items: {elapsed:.2f}ms round-trip")

            # Verify data integrity
            assert retrieved_job["result"]["data"] == list(range(size))

            # Cleanup
            await db_pool.execute("DELETE FROM jorb WHERE id = $1", job_id)

        # Larger results should still complete in reasonable time
        # 10k items should complete in < 100ms
        # (actual measurement will vary)
