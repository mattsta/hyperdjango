"""Throughput measurements split out of ``test_job_tags.py``: configuration
comparisons, not correctness, so they run only when named (the
``performance`` marker the suite's addopts deselect), alone on the host.

    uv run hyper-test pytest:pyjobby:test_job_tags_throughput
"""

# hyper-test-opt-in: performance
# hyper-test-concurrency: exclusive

from __future__ import annotations

import pytest
from hyperdjango.jobs.bench import flow_executor, timed_flows
from hyperdjango.jobs.client import JobClient, enqueue_statement
from hyperdjango.threadstart import ContextIsolatingExecutor


@pytest.mark.performance
class TestTagWriteCost:
    """What tag rows cost the write path, measured rather than assumed.

    The write path is the scarcest resource in this system (docs/SCALE.md
    rejected a rollup table for exactly this reason), so tags as rows only
    earn their place if:

    * an UNTAGGED enqueue is unaffected -- enqueue_statement keeps it the
      bare INSERT, so it never touches jorb_tag at all; and
    * a TAGGED enqueue (the CTE writing its jorb_tag rows in the same
      statement) costs a few percent, not a multiple.

    Both arms run interleaved in one process against the same database, so
    a busy machine slows both equally instead of manufacturing a finding.
    Asserted against a deliberately loose bound (tagged enqueue within 2x of
    untagged) because a tight one on a shared box is a flake, not a gate;
    the numbers themselves are printed for the operator reading the log.
    """

    # Bounded by the test pool (max_size 10): a held connection per flow plus
    # the one the test's own thread keeps. The concurrency is what makes the
    # measurement mean anything -- a single connection never exposes what
    # concurrent commits cost each other -- but the arms only have to be
    # comparable to each other, so the exact width is not the point.
    CONCURRENCY = 8
    PER_CONNECTION = 250
    ROUNDS = 7

    async def test_tagged_enqueue_does_not_cost_a_multiple(self, db_pool, unique_queue):
        arms: dict[str, list[float]] = {"untagged": [], "shared": [], "unique": []}
        executor = flow_executor(self.CONCURRENCY)
        try:
            # Warm up every arm first: the first round pays for connection
            # setup, statement preparation and an unwritten relation, and
            # whichever arm went first would otherwise wear all of it.
            for name in arms:
                await self._round(db_pool, executor, unique_queue, name)
            for _ in range(self.ROUNDS):
                # Round-robin, not "all of A then all of B": a machine that
                # gets busy halfway through would otherwise hand back a
                # clean-looking regression that is entirely someone else's
                # load.
                for name, samples in arms.items():
                    samples.append(
                        await self._round(db_pool, executor, unique_queue, name)
                    )
        finally:
            executor.shutdown(wait=True)

        rates = {name: median(samples) for name, samples in arms.items()}
        baseline = rates["untagged"]
        print(
            f"\nenqueue {self.CONCURRENCY}x{self.PER_CONNECTION}, one txn per "
            f"job, median of {self.ROUNDS}:\n"
            + "\n".join(
                f"  {name:<9} {rate:>9,.0f} jobs/s  ({rate / baseline:.2f}x)"
                for name, rate in rates.items()
            )
        )

        for name, rate in rates.items():
            assert rate * 2 > baseline, (
                f"{name} enqueue at {rate:,.0f} jobs/s against untagged "
                f"{baseline:,.0f}: tag rows are not paying for themselves"
            )

    #: What each arm is FOR. "unique" spreads the lookup index's inserts
    #: across its key space on purpose, so a benchmark that writes the same tag
    #: every time does not measure only the friendly (one hot leaf) case.
    ARMS = {
        "untagged": "no tags at all -- must never touch the index",
        "shared": "one tag every job shares (a customer, a region)",
        "unique": "a distinct tag value per job -- inserts spread over the index",
    }

    async def _round(
        self, pool, executor: ContextIsolatingExecutor, queue: str, arm: str
    ) -> float:
        """Jobs per second for one round of concurrent single-job commits.

        One transaction per job on several connections at once, because that
        is what a real enqueue path does and the only shape that exposes the
        commit-time costs -- a bulk insert amortises them away (see
        hyperdjango/jobs/bench.py). The writers are flows on threads of their
        own, each holding a connection, timed from one start line
        (``timed_flows``): coroutines gathered on this loop would commit one
        after another, because the driver's calls block the thread making
        them, and no commit would ever wait on another.
        """
        await pool.execute("DELETE FROM jorb WHERE queue = $1", queue)

        async def worker(n: int) -> None:
            conn = pool
            for i in range(self.PER_CONNECTION):
                if arm == "untagged":
                    tags: dict[str, str] = {}
                elif arm == "shared":
                    tags = {"customer": "acme"}
                else:
                    tags = {"customer": f"acme-{n}-{i}"}
                sql, params = enqueue_statement(
                    JobClient.build_enqueue_row("tags.Job", queue=queue, tags=tags)
                )
                await conn.execute(sql, *params)

        run = await timed_flows(pool, executor, self.CONCURRENCY, worker)
        return (self.CONCURRENCY * self.PER_CONNECTION) / run.seconds


def median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]
