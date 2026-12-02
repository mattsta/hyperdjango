"""Regression tests for multi-job orchestration correctness.

Each test here pins a property that a graph builder got wrong: a dependent
that could be released before its dependencies finished, a graph written to
the database piecemeal, dependency edges that were never recorded, and a
"success" verdict for a DAG that never ran to completion.

The pipeline and fan-out builders live here too, next to DAGBuilder: they
are the linear and the flat graph, they owe the same all-or-nothing property
for the same reason, and the reason is worth stating once.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from hyperdjango.database import mark_loop_multiplexing
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dags import DAGBuilder

from .utils.faults import wait_until_blocked_on_a_transaction

pytestmark = pytest.mark.asyncio


def _dag_name() -> str:
    return f"correctness-{uuid.uuid4().hex[:8]}"


async def _jobs(db_pool, job_ids):
    rows = await db_pool.query(
        """
        SELECT id, job_name, state, run_group, waitfor_group, waitfor_job, dag_id
        FROM jorb WHERE id = ANY($1)
        """,
        list(job_ids),
    )
    return {r["id"]: dict(r) for r in rows}


async def _queue_count(db_pool, queue) -> int:
    count: int = await db_pool.query_val(
        "SELECT count(*) FROM jorb WHERE queue = $1", queue
    )
    return count


async def _finish(db_pool, *job_ids: int) -> None:
    for job_id in job_ids:
        await db_pool.execute(
            "UPDATE jorb SET state = 'finished' WHERE id = $1", job_id
        )


async def _state(db_pool, job_id: int) -> str:
    return await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)


class TestFanIn:
    """A fan-in job waits on exactly its own upstream edges (jorb_dependency):
    no shared group, so no job waits for more than it depends on and no
    acyclic graph is refused."""

    async def test_two_fan_ins_sharing_a_dependency_each_wait_on_their_own(
        self, db_pool, client, unique_queue
    ):
        """C <- {A, B} and D <- {B, E}. One shared run_group column made C
        wait for E too (or, written the other way, released C before B);
        edges release each when its own upstreams finish."""
        dag = DAGBuilder(name=_dag_name(), queue=unique_queue)
        a = dag.add("A")
        b = dag.add("B")
        e = dag.add("E")
        c = dag.add("C", depends_on=[a, b])
        d = dag.add("D", depends_on=[b, e])

        mapping = await dag.execute(client)
        jobs = await _jobs(db_pool, mapping.values())
        assert {jobs[mapping[n]]["state"] for n in (a, b, e)} == {"queued"}
        assert {jobs[mapping[n]]["state"] for n in (c, d)} == {"waiting"}
        assert all(row["waitfor_group"] is None for row in jobs.values())

        await _finish(db_pool, mapping[a])
        assert await _state(db_pool, mapping[c]) == "waiting"
        await _finish(db_pool, mapping[b])
        assert await _state(db_pool, mapping[c]) == "queued"
        assert await _state(db_pool, mapping[d]) == "waiting"
        await _finish(db_pool, mapping[e])
        assert await _state(db_pool, mapping[d]) == "queued"

    async def test_a_fan_in_downstream_of_another_is_accepted_and_runs(
        self, db_pool, client, unique_queue
    ):
        """C <- {A, B} and X <- {B, C}: the old union group would have held C
        inside X's group while C waited on that same group, so it was refused.
        It is an ordinary acyclic graph."""
        dag = DAGBuilder(name=_dag_name(), queue=unique_queue)
        a = dag.add("A")
        b = dag.add("B")
        c = dag.add("C", depends_on=[a, b])
        x = dag.add("X", depends_on=[b, c])

        mapping = await dag.execute(client)
        await _finish(db_pool, mapping[a], mapping[b])
        assert await _state(db_pool, mapping[c]) == "queued"
        assert await _state(db_pool, mapping[x]) == "waiting"
        await _finish(db_pool, mapping[c])
        assert await _state(db_pool, mapping[x]) == "queued"

    async def test_duplicate_dependency_is_one_edge(
        self, client, db_pool, unique_queue
    ):
        """The same upstream listed twice is one dependency, not a cycle.

        topological_sort() counted both, then could only ever decrement once,
        and reported the DAG as cyclic.
        """
        dag = DAGBuilder(name=_dag_name(), queue=unique_queue)
        a = dag.add("A")
        b = dag.add("B", depends_on=[a, a])

        assert b.depends_on == [a]
        assert dag.topological_sort() == [[a], [b]]

        mapping = await dag.execute(client)
        edges = await db_pool.query(
            "SELECT depends_on FROM jorb_dependency WHERE job_id = $1", mapping[b]
        )
        assert [r["depends_on"] for r in edges] == [mapping[a]]
        jobs = await _jobs(db_pool, mapping.values())
        assert jobs[mapping[b]]["waitfor_job"] is None


class TestDAGCreationIsAtomic:
    async def test_failure_midway_leaves_no_partial_dag(
        self, db_pool, client, unique_queue, monkeypatch
    ):
        """A DAG is created in one transaction or not at all.

        Jobs used to be inserted one statement at a time, each immediately
        visible to workers. A level-0 job that finished before its dependents
        existed left them 'waiting' forever (the wake-up is issued by the
        worker finishing the upstream job, not by a trigger), and any error
        partway through left an orphan jorb_dag row plus a half graph.
        """
        name = _dag_name()
        dag = DAGBuilder(name=name, queue=unique_queue)
        first = dag.add("First")
        second = dag.add("Second", depends_on=[first])
        dag.add("Third", depends_on=[second])

        real_build = JobClient.build_enqueue_row
        calls = {"n": 0}

        def explode(job_name, **options):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("enqueue exploded")
            return real_build(job_name, **options)

        monkeypatch.setattr(JobClient, "build_enqueue_row", staticmethod(explode))

        with pytest.raises(RuntimeError, match="exploded"):
            await dag.execute(client)

        assert calls["n"] == 3, "test did not reach the failing enqueue"
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
            )
            == 0
        )
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_dag WHERE name = $1", name
            )
            == 0
        )

    async def test_dependency_edges_are_recorded(self, db_pool, client, unique_queue):
        """jorb_dependency is the platform's dependency record: the run's
        gate releases a job from it, and `hyper jobs dags visualize` draws it.
        """
        dag = DAGBuilder(name=_dag_name(), queue=unique_queue)
        a = dag.add("A")
        b = dag.add("B")
        c = dag.add("C", depends_on=[a, b])

        mapping = await dag.execute(client)

        edges = await db_pool.query(
            "SELECT job_id, depends_on FROM jorb_dependency WHERE job_id = $1",
            mapping[c],
        )
        assert {r["depends_on"] for r in edges} == {mapping[a], mapping[b]}


class TestChainCreationIsAtomic:
    """create_pipeline / create_pipeline_with_results / create_fan_out owe
    the property TestDAGCreationIsAtomic pins for DAGBuilder.

    They are the linear and the flat graph builders, and they used to write
    one job per pool connection: stage 0 committed on its own, immediately
    claimable, while the stages that depend on it were still being written.
    A failure after that left a head with no tail — and a fan-out left a
    run_group whose waiter can never be satisfied, because the members that
    would have completed it do not exist.
    """

    async def test_pipeline_failure_midway_leaves_no_jobs(
        self, db_pool, client, unique_queue
    ):
        """The second stage is refused by validation; the first must not
        survive it.

        No monkeypatching: `on_timeout` is a real enqueue option, and a bad
        one is refused by build_enqueue_row — after stage 0's INSERT has
        already run inside the transaction, which is exactly the window the
        transaction exists to close.
        """
        with pytest.raises(ValueError, match="on_timeout"):
            await client.create_pipeline(
                [
                    ("chain.First", {}),
                    ("chain.Second", {"on_timeout": "explode"}),
                    ("chain.Third", {}),
                ],
                queue=unique_queue,
            )

        assert await _queue_count(db_pool, unique_queue) == 0

    async def test_pipeline_with_results_failure_midway_leaves_no_jobs(
        self, db_pool, client, unique_queue, monkeypatch
    ):
        """Same property for the result-passing verb, failing the way the DAG
        test does: the third row builder raises, so two jobs are already
        written when it happens."""
        real_build = JobClient.build_enqueue_row
        calls = {"n": 0}

        def explode(job_name, **options):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("enqueue exploded")
            return real_build(job_name, **options)

        monkeypatch.setattr(JobClient, "build_enqueue_row", staticmethod(explode))

        with pytest.raises(RuntimeError, match="exploded"):
            await client.create_pipeline_with_results(
                [
                    ("chain.Fetch", {}, True),
                    ("chain.Process", {}, True),
                    ("chain.Store", {}, False),
                ],
                queue=unique_queue,
            )

        assert calls["n"] == 3, "test did not reach the failing stage"
        assert await _queue_count(db_pool, unique_queue) == 0

    async def test_fan_out_failure_midway_leaves_no_group(
        self, db_pool, client, unique_queue, monkeypatch
    ):
        """A half-written group is worse than none: `waitfor_group` is
        satisfied by the members that exist, so a waiter on a truncated group
        runs early rather than never."""
        real_build = JobClient.build_enqueue_row
        calls = {"n": 0}

        def explode(job_name, **options):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("fan-out exploded")
            return real_build(job_name, **options)

        monkeypatch.setattr(JobClient, "build_enqueue_row", staticmethod(explode))

        with pytest.raises(RuntimeError, match="exploded"):
            await client.create_fan_out(
                "chain.Item",
                [{"item": 1}, {"item": 2}, {"item": 3}],
                queue=unique_queue,
            )

        assert await _queue_count(db_pool, unique_queue) == 0

    async def test_pipeline_still_links_every_stage_to_the_previous(
        self, db_pool, client, unique_queue
    ):
        """The happy path is unchanged by the transaction: stage 0 queued,
        every later stage waiting on the one before it."""
        job_ids = await client.create_pipeline(
            [("chain.A", {}), ("chain.B", {}), ("chain.C", {})],
            queue=unique_queue,
            priority=42,
        )

        rows = await _jobs(db_pool, job_ids)
        assert len(job_ids) == 3
        assert rows[job_ids[0]]["waitfor_job"] is None
        assert rows[job_ids[0]]["state"] == "queued"
        assert rows[job_ids[1]]["waitfor_job"] == job_ids[0]
        assert rows[job_ids[2]]["waitfor_job"] == job_ids[1]
        assert rows[job_ids[1]]["state"] == "waiting"
        assert rows[job_ids[2]]["state"] == "waiting"

        priorities = await db_pool.query(
            "SELECT priority FROM jorb WHERE id = ANY($1)", job_ids
        )
        assert {r["priority"] for r in priorities} == {42}

    async def test_pipeline_with_results_threads_use_result_from(
        self, db_pool, client, unique_queue
    ):
        """Result passing survives the move into one transaction: each stage
        reads the previous stage's result exactly when that stage saved it."""
        job_ids = await client.create_pipeline_with_results(
            [
                ("chain.Fetch", {}, True),
                ("chain.Process", {}, False),
                ("chain.Store", {}, True),
            ],
            queue=unique_queue,
        )

        rows = {
            r["id"]: r
            for r in await db_pool.query(
                "SELECT id, use_result_from, save_result FROM jorb WHERE id = ANY($1)",
                job_ids,
            )
        }
        # stage 0 saves and has no upstream; stage 1 reads stage 0's result;
        # stage 2 has an upstream that did NOT save, so it reads nothing.
        assert rows[job_ids[0]]["use_result_from"] is None
        assert rows[job_ids[1]]["use_result_from"] == job_ids[0]
        assert rows[job_ids[2]]["use_result_from"] is None
        assert rows[job_ids[1]]["save_result"] is False

    async def test_fan_out_members_share_one_group(self, db_pool, client, unique_queue):
        """The happy path still returns (ids, group) with every member in it."""
        job_ids, run_group = await client.create_fan_out(
            "chain.Item",
            [{"item": 1}, {"item": 2}, {"item": 3}],
            queue=unique_queue,
        )

        rows = await _jobs(db_pool, job_ids)
        assert len(job_ids) == 3
        assert {r["run_group"] for r in rows.values()} == {run_group}


class TestWaitForDAG:
    async def test_cancelled_job_is_not_success(self, db_pool, client, unique_queue):
        """A DAG containing a cancelled job did not complete successfully."""
        dag = DAGBuilder(name=_dag_name(), queue=unique_queue)
        done = dag.add("Done")
        gone = dag.add("Gone")

        mapping = await dag.execute(client)
        dag_id = await db_pool.query_val(
            "SELECT dag_id FROM jorb WHERE id = $1", mapping[done]
        )

        await db_pool.execute(
            "UPDATE jorb SET state = 'finished' WHERE id = $1", mapping[done]
        )
        await db_pool.execute(
            "UPDATE jorb SET state = 'cancelled' WHERE id = $1", mapping[gone]
        )

        assert await client.wait_for_dag(dag_id, timeout=1) is False
        assert (
            await db_pool.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)
            == "cancelled"
        )


class TestDAGCompletionStamp:
    """`jorb_dag.state` (and its `finished_at`) is what an operator reads to
    know a DAG is done,
    so it has to be right under concurrency and it has to stay right.

    Both properties are the trigger's (`hyperdjango/jobs/models.py JORB_COMPLETE_DAG`): no
    writer of `jorb` knows about DAGs, which is the point of recording it
    there.
    """

    async def _dag_with_members(self, db_pool, n: int) -> tuple[int, list[int]]:
        dag_id = await db_pool.query_val(
            "INSERT INTO jorb_dag (name) VALUES ($1) RETURNING id", _dag_name()
        )
        members = [
            await db_pool.query_val(
                "INSERT INTO jorb (job_name, state, dag_id) "
                "VALUES ('M', 'running', $1) RETURNING id",
                dag_id,
            )
            for _ in range(n)
        ]
        return dag_id, members

    async def test_two_concurrent_last_finishers_stamp_it_exactly_once(self, db_pool):
        """The write skew, interleaved on purpose.

        Two READ COMMITTED transactions each finish one of the DAG's last two
        jobs, and neither commits until both have written. Counting unfinished
        members against each transaction's own snapshot, each one saw the
        OTHER still running -- so neither stamped, both committed, and the DAG
        sat at finished_at = NULL forever with every member terminal.

        The two sessions are two concurrent flows, each in its own
        transaction on the test's Database. The loop multiplexes them, so a
        statement blocked on the other's lock waits off the loop and the
        holder can still commit.
        """
        mark_loop_multiplexing(asyncio.get_running_loop())
        dag_id, (a, b) = await self._dag_with_members(db_pool, 2)

        both_open = asyncio.Barrier(2)
        first_wrote = asyncio.Event()
        commit_first = asyncio.Event()

        async def first() -> None:
            async with db_pool.transaction():
                await both_open.wait()
                await db_pool.execute("UPDATE jorb SET state='finished' WHERE id=$1", a)
                first_wrote.set()
                await commit_first.wait()

        async def second() -> None:
            async with db_pool.transaction():
                await both_open.wait()
                await first_wrote.wait()
                await db_pool.execute("UPDATE jorb SET state='finished' WHERE id=$1", b)

        t1 = asyncio.create_task(first())
        t2 = asyncio.create_task(second())
        try:
            # The two finish DIFFERENT jorb rows, so nothing about the jobs
            # themselves orders them. What orders them is the DAG row the
            # first one's trigger is holding, and this is where it shows: the
            # second finisher waits for it rather than deciding, alone and
            # against a stale snapshot, that the DAG is not done.
            await first_wrote.wait()
            await wait_until_blocked_on_a_transaction(db_pool)
            assert not t2.done(), (
                "the second finisher did not serialise against the first: "
                "each will count the other as still running"
            )
        finally:
            commit_first.set()
            await asyncio.gather(t1, t2)

        row = await db_pool.query_one(
            "SELECT d.finished_at, d.state, s.pending_jobs FROM jorb_dag d "
            "JOIN jorb_dag_status s ON s.dag_id = d.id WHERE d.id = $1",
            dag_id,
        )
        assert row["pending_jobs"] == 0
        assert row["state"] == "finished"
        assert row["finished_at"] is not None, (
            "every member is terminal and the DAG was never stamped complete: "
            "the two finishers each decided the other was still running"
        )

    async def test_a_serial_finish_still_stamps_it(self, db_pool):
        """The control: nothing about the locking changed the ordinary path."""
        dag_id, members = await self._dag_with_members(db_pool, 2)
        for job_id in members:
            await db_pool.execute(
                "UPDATE jorb SET state='finished' WHERE id=$1", job_id
            )
        assert (
            await db_pool.query_val(
                "SELECT finished_at FROM jorb_dag WHERE id=$1", dag_id
            )
            is not None
        )

    async def test_requeueing_a_member_unstamps_the_dag(self, db_pool):
        """A DAG with work pending again is not a completed DAG.

        `finished_at` was write-once, so a retried member left the row saying
        the DAG finished while `jorb_dag_status` reported pending_jobs > 0 --
        and nothing ever corrected it, because the member's eventual second
        completion only re-stamps a row that is already stamped.
        """
        dag_id, members = await self._dag_with_members(db_pool, 2)
        for job_id in members:
            await db_pool.execute(
                "UPDATE jorb SET state='finished' WHERE id=$1", job_id
            )
        assert await db_pool.query_val(
            "SELECT finished_at FROM jorb_dag WHERE id=$1", dag_id
        )

        await db_pool.execute(
            "UPDATE jorb SET state='queued', run_epoch = run_epoch + 1 WHERE id=$1",
            members[-1],
        )

        row = await db_pool.query_one(
            "SELECT d.finished_at, d.state, s.pending_jobs FROM jorb_dag d "
            "JOIN jorb_dag_status s ON s.dag_id = d.id WHERE d.id = $1",
            dag_id,
        )
        assert row["pending_jobs"] == 1
        assert row["state"] == "running"
        assert row["finished_at"] is None, (
            "the DAG reports completed with a member back in the queue"
        )

        # ...and it is stamped again, with a NEW timestamp, when that member
        # finishes for the second time
        await db_pool.execute(
            "UPDATE jorb SET state='finished' WHERE id=$1", members[-1]
        )
        assert await db_pool.query_val(
            "SELECT finished_at FROM jorb_dag WHERE id=$1", dag_id
        )
