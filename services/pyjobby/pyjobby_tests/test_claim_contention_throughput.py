"""Throughput measurements split out of ``test_claim_contention.py``: configuration
comparisons, not correctness, so they run only when named (the
``performance`` marker the suite's addopts deselect), alone on the host.

    uv run hyper-test pytest:pyjobby:test_claim_contention_throughput
"""

# hyper-test-opt-in: performance
# hyper-test-concurrency: exclusive

from __future__ import annotations

import asyncio
import statistics
import threading
import time
from dataclasses import dataclass, field

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs.bench import FlowRun, flow_executor, timed_flows
from hyperdjango.threadstart import ContextIsolatingExecutor

from pyjobby_tests.test_claim_contention import (
    TRYLOCK_CONDITION,
    cap_queue,
    claim_lock_timeout,
    enqueue_many,
    lock_timeout_seconds,
    reseed,
)
from pyjobby_tests.utils.claims import claim_once


@pytest.mark.performance
async def test_the_trylock_parks_the_workers_the_wait_serves(
    live_worker, db_pool, unique_queue
):
    """The same drain under the old try-lock and under the shipped wait:
    how many workers each got to work, and how long it took. A COMPARISON
    — on a host busy enough that the drain outlasts ``poll_interval_seconds`` the
    parked workers wake and claim anyway — so it is a measurement, not an
    invariant (the invariant is the test above)."""
    workers, jobs = 4, 40
    shipped = await db_pool.query_val(
        "SELECT pg_get_functiondef('jorb_claim_queue_lock(text)'::regprocedure)"
    )
    await cap_queue(db_pool, unique_queue, jobs + 1000)  # can never bind
    for _ in range(workers):
        await live_worker(poll_interval_seconds=2.0)

    async def drain_once(lock_sql: str) -> tuple[int, float]:
        await db_pool.execute(lock_sql)
        await db_pool.execute("DELETE FROM jorb WHERE queue = $1", unique_queue)
        await enqueue_many(db_pool, unique_queue, jobs)
        started = time.perf_counter()
        while time.perf_counter() - started < 30:
            if (
                await db_pool.query_val(
                    "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'finished'",
                    unique_queue,
                )
                == jobs
            ):
                break
            await asyncio.sleep(0.05)
        elapsed = time.perf_counter() - started
        used: int = await db_pool.query_val(
            "SELECT count(DISTINCT worker_id) FROM jorb "
            "WHERE queue = $1 AND worker_id IS NOT NULL",
            unique_queue,
        )
        finished = await db_pool.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'finished'",
            unique_queue,
        )
        assert finished == jobs, (
            f"the capped queue drained only {finished} of {jobs} in {elapsed:.1f}s"
        )
        return used, elapsed

    try:
        trylock_used, trylock_seconds = await drain_once(TRYLOCK_CONDITION)
        wait_used, wait_seconds = await drain_once(shipped)
    finally:
        await db_pool.execute(shipped)

    print(
        f"\n{workers} workers, {jobs} jobs, cap that never binds:\n"
        f"  try-lock:    {trylock_used} of {workers} workers ever claimed "
        f"({trylock_seconds:.2f}s)\n"
        f"  50ms wait:   {wait_used} of {workers} workers ever claimed "
        f"({wait_seconds:.2f}s)"
    )

    assert wait_used > trylock_used, (
        f"waiting for the lock got {wait_used} of {workers} workers into the "
        f"queue against the try-lock's {trylock_used}: workers are still "
        f"losing the claim lock and parking instead of waiting for it"
    )
    assert trylock_used < workers, (
        "the try-lock also managed to use every worker, so this test no "
        "longer demonstrates anything -- retune it or delete it"
    )


# ============================================================================
# 6. what the bounded wait is worth (-m performance -s)
# ============================================================================
# CONFIGURATION COMPARISONS, not correctness. Everything below is excluded
# from the default suite by `addopts` and therefore never runs in CI, so no
# invariant may live here: exactly-once is pinned in section 3, at CI scale,
# where a regression can actually fail a build.

#: Conditions are measured round-robin and reduced by median: a single ordered
#: pass would report accumulating dead tuples, an autovacuum waking up or a
#: checkpoint as if it were a result.
PERF_ROUNDS = 3
PERF_CLAIMERS = 8
PERF_JOBS = 2000


@dataclass
class _Budget:
    """The claims a drain has left to make, shared by its claimer flows (one
    thread each), so taken and zeroed under a lock."""

    left: int
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def take(self) -> None:
        with self._lock:
            self.left -= 1

    def drained(self) -> None:
        with self._lock:
            self.left = 0


async def _concurrent_drain(
    pool: Database,
    executor: ContextIsolatingExecutor,
    queue: str,
    claimers: int,
    budget: int,
) -> tuple[dict[str, int], float]:
    """Drain `queue` with `claimers` claimers that really run at once.

    Each claimer is a flow on a thread of its own, holding a connection of
    its own, started from one start line (``hyper jobs bench``'s
    ``timed_flows``, the harness ``hyper jobs bench claim`` measures with).
    Coroutines gathered on one event loop would not do: the driver's calls
    block the thread making them, so they would claim strictly in turn, no
    claimer would ever find the lock held, and a try-lock would never lose
    -- which is how this file once measured "0 wasted round trips" for both
    conditions and failed on 0 < 0.

    Returns the claims, the empty-handed returns taken while claimable work
    was still queued (the only empties that mean anything), and the seconds
    from the start line to the last claimer's finish.
    """
    left = _Budget(budget)
    deadline = time.monotonic() + 120.0

    async def one(worker_id: int) -> dict[str, int]:
        counts = {"claims": 0, "empty_with_work": 0}
        while left.left > 0 and time.monotonic() < deadline:
            row = await claim_once(pool, queue, pid=worker_id)
            if row is not None:
                counts["claims"] += 1
                left.take()
                continue
            if await pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'queued'",
                queue,
            ):
                counts["empty_with_work"] += 1
            else:
                left.drained()
        return counts

    run: FlowRun[dict[str, int]] = await timed_flows(pool, executor, claimers, one)
    totals = {
        "claims": sum(r["claims"] for r in run.results),
        "empty_with_work": sum(r["empty_with_work"] for r in run.results),
    }
    return totals, run.seconds


def _contention_occurred(empties: list[int], condition: str) -> None:
    """The precondition every waste comparison below stands on.

    With a cap the drain can never reach, a claim that comes back empty while
    work is still queued has exactly one cause: the claimer did not get the
    queue's claim lock in time -- another claimer held it. Under the near-
    instant give-up that count is lost-lock contention, counted exactly. If a
    round of it lost nothing, the claimers did not contend for the lock in
    that round and there is no waste to compare against: the comparison would
    be 0 against 0, which proves nothing either way.
    """
    assert all(empties), (
        f"the {condition} condition lost the claim lock in only "
        f"{sum(1 for e in empties if e)} of {len(empties)} rounds "
        f"(empty returns per round: {empties}): the claimers did not contend, "
        f"so there is no waste for the bounded wait to be compared against"
    )


#: How long a claimer is allowed to wait is the one tunable this change has,
#: so it is swept rather than asserted about. 1 ms stands in for the try-lock
#: that used to be here (give up essentially immediately).
TIMEOUT_SWEEP = ("1ms", "5ms", "20ms", "50ms", "200ms")


@pytest.mark.slow
@pytest.mark.performance
class TestClaimLockTimeout:
    """Why 50 ms, measured: where does waiting stop buying anything?

    The timeout is the maximum a claimer stalls behind a held-open claim, so
    it trades claim latency against wasted round trips. Too small and the
    stampede comes back; too large and a stuck transaction stalls claimers
    for longer than it has to. The knee is an empirical question about how
    long the serialised critical section actually takes on this hardware.

    A COMPARISON BETWEEN CONFIGURATIONS, and nothing more. That claims stay
    exactly-once under contention is not asserted here -- it is
    ``TestClaimExclusivityUnderContention`` in section 3, which runs in the
    default suite. This class only runs when someone asks for it, so an
    invariant asserted here would be an invariant nobody checks.
    """

    async def test_sweep_the_claim_lock_timeout(self, db_pool, unique_queue):
        installed = await lock_timeout_seconds(db_pool)
        pool = db_pool
        executor = flow_executor(PERF_CLAIMERS)
        rates: dict[str, list[float]] = {t: [] for t in TIMEOUT_SWEEP}
        empties: dict[str, list[int]] = {t: [] for t in TIMEOUT_SWEEP}
        await cap_queue(db_pool, unique_queue, PERF_JOBS + 1000)
        try:
            for round_no in range(PERF_ROUNDS + 1):
                for timeout in TIMEOUT_SWEEP:
                    # Persistent catalog state, scoped to one measured drain
                    # and restored on the way out of every exit -- see
                    # claim_lock_timeout().
                    async with claim_lock_timeout(db_pool, timeout):
                        await reseed(db_pool, unique_queue, PERF_JOBS)
                        counts, elapsed = await _concurrent_drain(
                            pool, executor, unique_queue, PERF_CLAIMERS, PERF_JOBS
                        )
                    # A measurement precondition, not the exclusivity
                    # invariant: it says the interval just timed covers a
                    # WHOLE drain, so claims/s below is a rate for the same
                    # work under every swept timeout. (It would be satisfied
                    # by a drain that claimed a job twice; what may not be
                    # satisfied is comparing 2,000 claims against 400.)
                    assert counts["claims"] == PERF_JOBS, (
                        f"the drain at {timeout} ended after "
                        f"{counts['claims']} of {PERF_JOBS} claims, so this "
                        f"round measured less work than the others"
                    )
                    if round_no:  # round 0 is warmup
                        rates[timeout].append(counts["claims"] / elapsed)
                        empties[timeout].append(counts["empty_with_work"])
        finally:
            executor.shutdown(wait=True)

        lines = "\n".join(
            f"  {timeout:>6}: {statistics.median(rates[timeout]):>9,.0f} claims/s, "
            f"{statistics.median(empties[timeout]):>7,.0f} empty returns per "
            f"{PERF_JOBS:,} claims"
            for timeout in TIMEOUT_SWEEP
        )
        print(
            f"\nCLAIM LOCK TIMEOUT sweep, {PERF_CLAIMERS} claimers x "
            f"{PERF_JOBS:,} jobs on a cap that never binds, median of "
            f"{PERF_ROUNDS}:\n{lines}\n"
            f"  installed: {installed * 1000:.0f}ms"
        )

        # Gate on the waste, never on the rate. Claim rate across the sweep is
        # noise on a shared machine -- the same five conditions measured 627 /
        # 839 / 766 / 830 / 862 claims/s on a quiet box and 219 / 616 / 691 /
        # 618 / 239 on a loaded one -- while the empty-return counts stay a
        # clean step function in both. A claimer the timeout fails is an
        # empty return, so "the installed timeout is too short" is a count,
        # and it is asserted as one; the rates are printed for the reader.
        key = f"{installed * 1000:.0f}ms"
        instant, chosen = TIMEOUT_SWEEP[0], key
        assert chosen in rates, f"{key} is not in the sweep; retune TIMEOUT_SWEEP"
        _contention_occurred(empties[instant], f"{instant} give-up")
        waste = {t: statistics.median(empties[t]) for t in TIMEOUT_SWEEP}

        assert waste[chosen] <= waste[instant] * 0.05, (
            f"{waste[chosen]:,.0f} wasted round trips at the installed "
            f"{key} against {waste[instant]:,.0f} at {instant} (the try-lock's "
            f"regime): the timeout is too short for this critical section"
        )


@pytest.mark.slow
@pytest.mark.performance
class TestCappedClaimThroughput:
    """What the bounded wait buys, against the try-lock, in the same run.

    Same measurement ``hyper jobs bench claim`` makes -- 8 claimers draining a capped
    queue whose cap is far above the job count, so it never binds and every
    empty return is contention -- with the try-lock reinstated as a third
    condition and all three interleaved round-robin.

    WHAT THIS MEASURES, and what it does not. Removing ~98% of the wasted
    round trips does not reliably move capped claims/second -- 0.96x on an
    idle box, 2.1x on a saturated one -- and the reason is structural: a
    claimer that loses the try-lock holds no lock, so its retry never delayed
    the winner. Capped throughput is 1 / (serialised critical section) and
    always was; the round trips were being wasted BESIDE the bottleneck, not
    inside it, which is why taking them away helps exactly as much as the
    CPU they were stealing and no more.

    So the capped/uncapped ratio is not a contention number to be tuned away.
    Only two things can raise it: making the critical section cheaper, or
    doing more than one claim per acquisition -- BATCHING. Batching is the
    real answer for throughput and it is a pj.py change (the worker's
    one-job-at-a-time model), not a schema one. This test therefore asserts
    what the lock change is actually responsible for -- the wasted round
    trips are gone, once the try-lock condition has shown the claimers
    contending at all -- and prints the rates and the ratio for the reader:
    a claimer the bounded wait fails comes back empty, so a timeout too short
    for the critical section is waste, a count, while the rates are the host.
    The win that made the change worth shipping is not here: it is
    ``test_every_worker_on_a_capped_queue_gets_to_work``, which is the same
    contention priced the way a real worker pays for it.

    Nor is the correctness of any of these three conditions here. That every
    job is claimed exactly once -- capped (lock held) and uncapped (no lock at
    all), the two conditions this benchmark contrasts -- is asserted by
    ``TestClaimExclusivityUnderContention`` in section 3, which runs in the
    default suite and in CI.
    """

    async def test_the_bounded_wait_stops_the_stampede(self, db_pool, unique_queue):
        shipped = await db_pool.query_val(
            "SELECT pg_get_functiondef('jorb_claim_queue_lock(text)'::regprocedure)"
        )
        pool = db_pool
        executor = flow_executor(PERF_CLAIMERS)
        conditions = ("uncapped", "capped_trylock", "capped_wait")
        rates: dict[str, list[float]] = {c: [] for c in conditions}
        misses: dict[str, list[int]] = {c: [] for c in conditions}
        try:
            for round_no in range(PERF_ROUNDS + 1):
                for condition in conditions:
                    await db_pool.execute(
                        "DELETE FROM jorb_queue WHERE name = $1", unique_queue
                    )
                    if condition != "uncapped":
                        # Far above the job count: the cap can never bind, so
                        # every empty return is contention and nothing else.
                        await cap_queue(db_pool, unique_queue, PERF_JOBS + 1000)
                    await db_pool.execute(
                        TRYLOCK_CONDITION if condition == "capped_trylock" else shipped
                    )
                    await reseed(db_pool, unique_queue, PERF_JOBS)

                    counts, elapsed = await _concurrent_drain(
                        pool, executor, unique_queue, PERF_CLAIMERS, PERF_JOBS
                    )
                    # As in the sweep: a measurement precondition (the timed
                    # interval covers a whole drain, so the three conditions
                    # are rates for the same work), not the exactly-once
                    # invariant, which is section 3's and runs in CI.
                    assert counts["claims"] == PERF_JOBS, (
                        f"the {condition} drain ended after {counts['claims']} "
                        f"of {PERF_JOBS} claims, so this condition measured "
                        f"less work than the others"
                    )
                    if round_no:  # round 0 is warmup: connections, plans, cache
                        rates[condition].append(counts["claims"] / elapsed)
                        misses[condition].append(counts["empty_with_work"])
        finally:
            executor.shutdown(wait=True)
            await db_pool.execute(shipped)

        rate = {c: statistics.median(rates[c]) for c in conditions}
        empty = {c: statistics.median(misses[c]) for c in conditions}
        print(
            f"\nCLAIM, {PERF_CLAIMERS} claimers x {PERF_JOBS:,} jobs, "
            f"median of {PERF_ROUNDS}:\n"
            f"  uncapped       (no lock taken):  {rate['uncapped']:>9,.0f} "
            f"claims/s\n"
            f"  capped, trylock (as it was):     "
            f"{rate['capped_trylock']:>9,.0f} claims/s  "
            f"{rate['capped_trylock'] / rate['uncapped']:.2f}x uncapped, "
            f"{empty['capped_trylock']:,.0f} wasted round trips\n"
            f"  capped, 50ms wait (as shipped):  "
            f"{rate['capped_wait']:>9,.0f} claims/s  "
            f"{rate['capped_wait'] / rate['uncapped']:.2f}x uncapped, "
            f"{empty['capped_wait']:,.0f} wasted round trips\n"
            f"  round trips saved: "
            f"{1 - empty['capped_wait'] / max(empty['capped_trylock'], 1):.1%}, "
            f"claim rate: "
            f"{rate['capped_wait'] / rate['capped_trylock']:.2f}x"
        )

        # The rates are printed, not asserted: they move with the host (0.96x
        # to 2.1x for the same schema, see the class docstring). What the
        # bounded wait is responsible for is a count -- a claimer that the
        # wait fails comes back empty, so "the timeout is too short" shows
        # here as waste, and the comparison means something only once the
        # try-lock condition has shown the claimers contending.
        _contention_occurred(misses["capped_trylock"], "try-lock")
        assert empty["capped_wait"] < empty["capped_trylock"] * 0.1, (
            f"the bounded wait still wastes {empty['capped_wait']:,.0f} round "
            f"trips per {PERF_JOBS:,} claims against the try-lock's "
            f"{empty['capped_trylock']:,.0f}; claimers are losing the lock "
            f"rather than waiting for it"
        )
