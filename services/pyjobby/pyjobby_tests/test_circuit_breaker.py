"""The per-job-class circuit breaker: `jorb_circuit` and `jorb_queue.circuit_*`.

A job class whose dependency is down fails every attempt; without a breaker
the fleet keeps spending workers and retries on it, and each failure is a
retry storm against the thing that is already down. With
`circuit_failure_threshold` set on its queue, that many failed attempts in a
row of one (queue, job_name) -- or, with `circuit_failure_window_seconds`,
that many inside the rolling window whatever succeeded between them (the
`jorb_circuit_failure` ring; TestRollingWindow) -- OPEN its circuit, a row
every process reads:

* the claim skips the class's jobs while the circuit is open inside
  `circuit_recovery_seconds` -- they are HELD, still queued, never refused and
  never dead-lettered;
* after the window exactly one claim across the fleet takes the half-open
  probe, as a LEASE on the circuit row (`probe_job_id`, `probe_expires_at`) written
  inside the same jorb_claim call that claims the job;
* the probe's success closes the circuit (the held jobs run), its dead letter
  re-opens it, its retry or cancel hands the probe back, and a probe never
  heard from releases when its lease lapses -- at the next claim, and in the
  row itself at the monitor's next sweep.

Outcomes are counted by the `jorb_circuit_outcome` trigger, so every writer
that ends an attempt (worker, monitor) is covered. The claim and the trigger
both stand down on a queue without a breaker: its claim never reads
`jorb_circuit` (proved below from the transaction's own scan counters) and its
jobs never fire the trigger (`jorb.circuit_guarded` stays false).

The outcomes here are written with the worker's own statements (pj.STMTS), so
what the trigger sees is exactly what a worker writes.

Measured peak RSS: 238 MB (one Database, a handful of rows per test).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs.admin_api import AdminAPI, CircuitNotFound
from hyperdjango.jobs.bench import run_concurrent_flows
from hyperdjango.jobs.monitor import sweep_lapsed_probes
from hyperdjango.jobs.pj import STMTS
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.testkit import event_wait_ceiling
from hyperdjango.threadstart import ContextIsolatingExecutor

from .utils.claims import claim_once
from .utils.cli import run_cli
from .utils.faults import wait_until_blocked_on_a_transaction
from .utils.sessions import held_transaction, on_own_thread

pytestmark = pytest.mark.asyncio

FLAKY = "pyjobby_tests.dxe_jobs.FailJob"
STEADY = "pyjobby_tests.dxe_jobs.OkJob"

#: Claimers racing for one probe in the swarm test.
PROBE_RACERS = 8

#: Every scan this transaction started on jorb_circuit: the table's own
#: (sequential) and each of its indexes' -- pg_stat_get_xact_numscans counts
#: sequential scans for a table and index scans for an index.
CIRCUIT_SCANS_SQL = """
    SELECT pg_stat_get_xact_numscans('jorb_circuit'::regclass)
         + COALESCE(sum(pg_stat_get_xact_numscans(i.indexrelid)), 0)
      FROM pg_index i
     WHERE i.indrelid = 'jorb_circuit'::regclass
"""


async def breaker(
    database: Database,
    queue: str,
    threshold: int | None,
    recovery: float = 3600.0,
    lease: float = 300.0,
) -> None:
    await AdminAPI(database).set_queue_control(
        queue,
        circuit_failure_threshold=threshold,
        circuit_recovery_seconds=recovery,
        circuit_probe_lease_seconds=lease,
    )


async def enqueue(
    database: Database, queue: str, job_name: str, count: int = 1
) -> list[int]:
    """`count` claimable jobs of `job_name`, in claim order."""
    rows = await database.query(
        """INSERT INTO jorb (job_name, kwargs, queue, priority, capability, state)
           SELECT $2, '{}'::jsonb, $1, 100, 'test', 'queued'
             FROM generate_series(1, $3)
           RETURNING id""",
        queue,
        job_name,
        count,
    )
    return [r["id"] for r in rows]


async def run(database: Database, job: dict[str, Any]) -> int:
    """claimed -> running, as the worker starts it; the attempt's epoch."""
    epoch: int = job["run_epoch"]
    assert await database.query_one(STMTS["run"], job["id"], epoch, None)
    return epoch


async def fail(database: Database, job: dict[str, Any], *, retry: bool) -> None:
    """End a claimed attempt in error: retried (back to queued, due now) or
    dead-lettered, with the worker's own statements."""
    epoch = await run(database, job)
    if retry:
        written = await database.query_one(
            STMTS["retry"], job["id"], timedelta(0), "down", "tb", epoch
        )
    else:
        written = await database.query_one(
            STMTS["dead_lettered"], job["id"], "down", "tb", epoch
        )
    assert written is not None


async def succeed(database: Database, job: dict[str, Any]) -> None:
    epoch = await run(database, job)
    assert await database.query_one(STMTS["finished"], job["id"], None, epoch)


async def circuit(
    database: Database, queue: str, job_name: str
) -> dict[str, Any] | None:
    return await database.query_one(
        "SELECT * FROM jorb_circuit WHERE queue = $1 AND job_name = $2",
        queue,
        job_name,
    )


async def open_circuit(database: Database, queue: str, threshold: int = 2) -> None:
    """Fail `threshold` FLAKY jobs on `queue` to its dead letter: the circuit
    opens."""
    for job_id in await enqueue(database, queue, FLAKY, threshold):
        job = await claim_once(database, queue)
        assert job is not None and job["id"] == job_id
        await fail(database, job, retry=False)


async def recover(database: Database, queue: str, job_name: str = FLAKY) -> None:
    """Move the circuit's opening back past any recovery window."""
    await database.execute(
        "UPDATE jorb_circuit SET opened_at = now() - interval '2 days' "
        "WHERE queue = $1 AND job_name = $2",
        queue,
        job_name,
    )


class TestOpening:
    async def test_the_threshold_opens_it_and_held_jobs_wait(
        self, db_pool, unique_queue
    ):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert row is not None
        assert (row["state"], row["failure_count"]) == ("open", 2)
        assert row["opened_at"] is not None and row["probe_job_id"] is None

        held = await enqueue(db_pool, unique_queue, FLAKY, 3)
        (steady,) = await enqueue(db_pool, unique_queue, STEADY)
        claimed = await claim_once(db_pool, unique_queue)
        assert claimed is not None and claimed["id"] == steady, (
            "the claim took a held job, or skipped the healthy class"
        )
        assert await claim_once(db_pool, unique_queue) is None

        states = await db_pool.query(
            "SELECT state, error_count FROM jorb WHERE id = ANY($1::bigint[])", held
        )
        assert [(r["state"], r["error_count"]) for r in states] == [
            ("queued", 0)
        ] * 3, "a held job was refused, dead-lettered or touched"

    async def test_retried_attempts_count_toward_it(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 3)
        (job_id,) = await enqueue(db_pool, unique_queue, FLAKY)
        for attempt in range(1, 4):
            job = await claim_once(db_pool, unique_queue)
            assert job is not None and job["id"] == job_id
            await fail(db_pool, job, retry=True)
            row = await circuit(db_pool, unique_queue, FLAKY)
            assert row["failure_count"] == attempt
        assert row["state"] == "open"
        assert await claim_once(db_pool, unique_queue) is None, (
            "the retried job itself is held once its circuit opens"
        )

    async def test_a_success_resets_the_count(self, db_pool, unique_queue):
        """Consecutive failures: a success in between starts again."""
        await breaker(db_pool, unique_queue, 2)
        await enqueue(db_pool, unique_queue, FLAKY, 3)
        await fail(db_pool, await claim_once(db_pool, unique_queue), retry=False)
        await succeed(db_pool, await claim_once(db_pool, unique_queue))
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"]) == ("closed", 0)
        await fail(db_pool, await claim_once(db_pool, unique_queue), retry=False)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"]) == ("closed", 1)

    async def test_a_cancel_is_not_a_failure(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 1)
        (job_id,) = await enqueue(db_pool, unique_queue, FLAKY)
        job = await claim_once(db_pool, unique_queue)
        epoch = await run(db_pool, job)
        await db_pool.execute(
            "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
        )
        assert await db_pool.query_one(STMTS["cancelled"], job_id, epoch)
        assert await circuit(db_pool, unique_queue, FLAKY) is None


async def windowed(
    database: Database, queue: str, threshold: int, window: int | None
) -> None:
    """The breaker on, counting `threshold` failures inside `window` seconds
    (None: consecutively)."""
    await AdminAPI(database).set_queue_control(
        queue,
        circuit_failure_threshold=threshold,
        circuit_failure_window_seconds=window,
        circuit_recovery_seconds=3600.0,
    )


async def age_failures(
    database: Database, queue: str, seconds: float, job_name: str = FLAKY
) -> None:
    """Move every failure time the circuit's window ring holds `seconds` into
    the past: the failures happened that much earlier."""
    await database.execute(
        "UPDATE jorb_circuit_failure "
        "SET failed_at = failed_at - make_interval(secs => $3) "
        "WHERE queue = $1 AND job_name = $2",
        queue,
        job_name,
        seconds,
    )


async def fail_next(database: Database, queue: str) -> None:
    """Claim the queue's next job and dead-letter it."""
    job = await claim_once(database, queue)
    assert job is not None
    await fail(database, job, retry=False)


async def succeed_next(database: Database, queue: str) -> None:
    job = await claim_once(database, queue)
    assert job is not None
    await succeed(database, job)


class TestRollingWindow:
    """`circuit_failure_window_seconds`: the threshold counted in a rolling
    window instead of in a row. The window is moved by ageing the ring's
    recorded failure times, never by waiting for it to pass."""

    async def test_failures_spread_beyond_the_window_do_not_open_it(
        self, db_pool, unique_queue
    ):
        await windowed(db_pool, unique_queue, 2, 60)
        await enqueue(db_pool, unique_queue, FLAKY, 3)
        await fail_next(db_pool, unique_queue)
        await age_failures(db_pool, unique_queue, 120)
        await fail_next(db_pool, unique_queue)
        row = await circuit(db_pool, unique_queue, FLAKY)
        # Two in a row -- consecutive counting would have opened it.
        assert (row["state"], row["failure_count"]) == ("closed", 2), (
            "a failure outside the window counted toward opening the circuit"
        )

        # ...and the window still counts: the second and a third, both
        # inside it, open it.
        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "open"

    async def test_threshold_failures_inside_it_open_it_through_successes(
        self, db_pool, unique_queue
    ):
        await windowed(db_pool, unique_queue, 3, 3600)
        await enqueue(db_pool, unique_queue, FLAKY, 5)
        await fail_next(db_pool, unique_queue)
        await succeed_next(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)
        await succeed_next(db_pool, unique_queue)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"]) == ("closed", 0)

        await fail_next(db_pool, unique_queue)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"]) == ("open", 1), (
            "three failures inside the window did not open it because "
            "successes came between them"
        )
        assert row["opened_at"] is not None
        (held,) = await enqueue(db_pool, unique_queue, FLAKY)
        assert await claim_once(db_pool, unique_queue) is None
        assert await db_pool.query_val(
            "SELECT state FROM jorb WHERE id = $1", held
        ) == ("queued")

    async def test_retried_attempts_count_inside_the_window(
        self, db_pool, unique_queue
    ):
        await windowed(db_pool, unique_queue, 2, 3600)
        (job_id,) = await enqueue(db_pool, unique_queue, FLAKY)
        for _ in range(2):
            job = await claim_once(db_pool, unique_queue)
            assert job is not None and job["id"] == job_id
            await fail(db_pool, job, retry=True)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "open"

    async def test_the_ring_holds_at_most_threshold_failures(
        self, db_pool, unique_queue
    ):
        """However many failures the class has, its ring is `threshold` rows:
        each overwrites the slot of the one `threshold` before it."""
        await windowed(db_pool, unique_queue, 3, 60)
        await enqueue(db_pool, unique_queue, FLAKY, 10)
        for _ in range(10):
            await fail_next(db_pool, unique_queue)
            await age_failures(db_pool, unique_queue, 120)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_seq"]) == ("closed", 10)
        ring = await db_pool.query(
            "SELECT slot, seq FROM jorb_circuit_failure "
            "WHERE queue = $1 AND job_name = $2 ORDER BY slot",
            unique_queue,
            FLAKY,
        )
        assert [(r["slot"], r["seq"]) for r in ring] == [(0, 9), (1, 10), (2, 8)]

    async def test_a_closed_circuit_forgets_the_failures_that_opened_it(
        self, db_pool, unique_queue
    ):
        """The probe's success answers the failures that opened the circuit:
        inside the same window they never count toward re-opening it."""
        await windowed(db_pool, unique_queue, 2, 3600)
        await enqueue(db_pool, unique_queue, FLAKY, 5)
        await fail_next(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "open"

        await recover(db_pool, unique_queue)
        await succeed_next(db_pool, unique_queue)  # the probe
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "closed"

        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "closed", (
            "one failure re-opened it: the failures that opened it counted twice"
        )
        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "open"

    async def test_a_reset_forgets_earlier_failures(self, db_pool, unique_queue):
        await windowed(db_pool, unique_queue, 2, 3600)
        await enqueue(db_pool, unique_queue, FLAKY, 3)
        await fail_next(db_pool, unique_queue)
        await AdminAPI(db_pool).reset_circuit(unique_queue, FLAKY)
        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "closed"
        await fail_next(db_pool, unique_queue)
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "open"

    async def test_a_half_open_probes_dead_letter_reopens_it(
        self, db_pool, unique_queue
    ):
        await windowed(db_pool, unique_queue, 2, 3600)
        await enqueue(db_pool, unique_queue, FLAKY, 3)
        await fail_next(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)
        await recover(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)  # the probe
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["probe_job_id"]) == ("open", None)
        assert await db_pool.query_val(
            "SELECT opened_at > now() - interval '1 minute' FROM jorb_circuit "
            "WHERE queue = $1 AND job_name = $2",
            unique_queue,
            FLAKY,
        ), "re-opening did not restart the recovery window"

    async def test_without_a_window_the_ring_is_never_written(
        self, db_pool, unique_queue
    ):
        """Consecutive counting (NULL window) keeps the statement it always
        ran: no ring rows, no failure numbering."""
        await windowed(db_pool, unique_queue, 3, None)
        await enqueue(db_pool, unique_queue, FLAKY, 2)
        await fail_next(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["failure_count"], row["failure_seq"]) == (2, 0)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_circuit_failure WHERE queue = $1",
                unique_queue,
            )
            == 0
        )

    async def test_jobs_why_names_the_window(self, db_pool, unique_queue):
        await db_pool.execute(
            """INSERT INTO jorb_worker (host, pid, queue, capabilities, priority_ceiling)
               VALUES ('h', 1, $1, $2, 1000)""",
            unique_queue,
            ["test"],
        )
        await windowed(db_pool, unique_queue, 2, 900)
        await enqueue(db_pool, unique_queue, FLAKY, 3)
        await fail_next(db_pool, unique_queue)
        await succeed_next(db_pool, unique_queue)
        await fail_next(db_pool, unique_queue)
        (held,) = await enqueue(db_pool, unique_queue, FLAKY)
        answer = await AdminAPI(db_pool).explain_job(held)
        assert answer["reason"] == "circuit_open", answer
        assert answer["details"]["failure_window_seconds"] == 900
        assert "2 time(s) within 900s" in answer["summary"], answer["summary"]


class TestTheProbe:
    async def test_after_recovery_one_claim_takes_the_probe_as_a_lease(
        self, db_pool, unique_queue
    ):
        await breaker(db_pool, unique_queue, 2, lease=600.0)
        await open_circuit(db_pool, unique_queue)
        held = await enqueue(db_pool, unique_queue, FLAKY, 3)
        assert await claim_once(db_pool, unique_queue) is None

        await recover(db_pool, unique_queue)
        probe = await claim_once(db_pool, unique_queue)
        assert probe is not None and probe["id"] == held[0]
        assert probe["circuit_guarded"]
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["probe_job_id"], row["probes_taken"]) == (
            "half_open",
            held[0],
            1,
        )
        assert row["probe_expires_at"] is not None
        assert await claim_once(db_pool, unique_queue) is None, (
            "a second claim got past a live probe lease"
        )

    async def test_two_racing_claimers_take_exactly_one_probe(
        self, db_pool, unique_queue
    ):
        """Pinned, not raced: the first claimer's probe lease is uncommitted
        when the second claimer reaches the circuit row, so the second
        provably WAITS on it, then re-checks the lease on the committed row
        and claims nothing -- not a second probe."""
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        held = await enqueue(db_pool, unique_queue, FLAKY, 2)
        await recover(db_pool, unique_queue)

        async def first() -> dict[str, Any] | None:
            return await claim_once(db_pool, unique_queue, pid=1)

        executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="second")
        try:
            async with held_transaction(db_pool, first) as holder:
                assert holder.value is not None and holder.value["id"] == held[0]

                async def second() -> dict[str, Any] | None:
                    return await claim_once(db_pool, unique_queue, pid=2)

                waiting = on_own_thread(executor, second)
                await wait_until_blocked_on_a_transaction(db_pool)
                await holder.commit()
            assert await waiting is None
        finally:
            executor.shutdown()
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["probe_job_id"], row["probes_taken"]) == (held[0], 1)

    async def test_a_swarm_of_claimers_takes_one_probe(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        await enqueue(db_pool, unique_queue, FLAKY, PROBE_RACERS * 2)
        await recover(db_pool, unique_queue)
        executor = ContextIsolatingExecutor(
            max_workers=PROBE_RACERS, thread_name_prefix="probe-race"
        )

        async def claimer(index: int) -> int | None:
            job = await claim_once(db_pool, unique_queue, pid=index)
            return None if job is None else job["id"]

        try:
            claimed = await asyncio.wait_for(
                run_concurrent_flows(executor, PROBE_RACERS, claimer),
                timeout=event_wait_ceiling(share=0.9),
            )
        finally:
            executor.shutdown()
        taken = [job_id for job_id in claimed if job_id is not None]
        assert len(taken) == 1, f"{len(taken)} probes taken at once: {taken}"
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["probe_job_id"], row["probes_taken"]) == (taken[0], 1)

    async def test_the_probes_success_closes_it_and_the_held_jobs_run(
        self, db_pool, unique_queue
    ):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        held = await enqueue(db_pool, unique_queue, FLAKY, 3)
        await recover(db_pool, unique_queue)

        probe = await claim_once(db_pool, unique_queue)
        await succeed(db_pool, probe)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"], row["probe_job_id"]) == (
            "closed",
            0,
            None,
        )
        rest = [await claim_once(db_pool, unique_queue) for _ in held[1:]]
        assert [job["id"] for job in rest] == held[1:]

    async def test_the_probes_dead_letter_reopens_it(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        await enqueue(db_pool, unique_queue, FLAKY, 2)
        await recover(db_pool, unique_queue)

        probe = await claim_once(db_pool, unique_queue)
        await fail(db_pool, probe, retry=False)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["failure_count"], row["probe_job_id"]) == (
            "open",
            3,
            None,
        )
        assert await db_pool.query_val(
            "SELECT opened_at > now() - interval '1 minute' FROM jorb_circuit "
            "WHERE queue = $1 AND job_name = $2",
            unique_queue,
            FLAKY,
        ), "re-opening did not restart the recovery window"
        assert await claim_once(db_pool, unique_queue) is None

    async def test_a_lost_probes_lease_lapses_and_another_is_taken(
        self, db_pool, unique_queue
    ):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        held = await enqueue(db_pool, unique_queue, FLAKY, 2)
        await recover(db_pool, unique_queue)

        lost = await claim_once(db_pool, unique_queue)
        assert lost["id"] == held[0]
        # Its worker is gone: nothing will ever settle it, and its lease ends.
        await db_pool.execute(
            "UPDATE jorb_circuit SET probe_expires_at = now() - interval '1 second' "
            "WHERE queue = $1",
            unique_queue,
        )
        second = await claim_once(db_pool, unique_queue)
        assert second is not None and second["id"] == held[1]
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["probe_job_id"], row["probes_taken"]) == (held[1], 2)

    async def test_the_monitor_releases_a_lapsed_lease(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        await enqueue(db_pool, unique_queue, FLAKY)
        await recover(db_pool, unique_queue)
        assert await claim_once(db_pool, unique_queue) is not None
        assert await sweep_lapsed_probes(db_pool) == 0, "a live lease was released"

        await db_pool.execute(
            "UPDATE jorb_circuit SET probe_expires_at = now() - interval '1 second' "
            "WHERE queue = $1",
            unique_queue,
        )
        assert await sweep_lapsed_probes(db_pool) == 1
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["probe_job_id"], row["probe_expires_at"]) == (
            "half_open",
            None,
            None,
        )

    async def test_a_retried_probe_hands_the_probe_back(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        (job_id,) = await enqueue(db_pool, unique_queue, FLAKY)
        await recover(db_pool, unique_queue)

        probe = await claim_once(db_pool, unique_queue)
        await fail(db_pool, probe, retry=True)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["probe_job_id"], row["failure_count"]) == (
            "half_open",
            None,
            2,
        ), "a retrying probe decided the circuit, or kept its lease"

        again = await claim_once(db_pool, unique_queue)
        assert again is not None and again["id"] == job_id
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["probe_job_id"], row["probes_taken"]) == (job_id, 2)

    async def test_a_cancelled_probe_hands_the_probe_back(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        (job_id,) = await enqueue(db_pool, unique_queue, FLAKY)
        await recover(db_pool, unique_queue)
        probe = await claim_once(db_pool, unique_queue)
        epoch = await run(db_pool, probe)
        await db_pool.execute(
            "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
        )
        assert await db_pool.query_one(STMTS["cancelled"], job_id, epoch)
        row = await circuit(db_pool, unique_queue, FLAKY)
        assert (row["state"], row["probe_job_id"]) == ("half_open", None)


class TestScope:
    async def test_queues_and_classes_are_independent(self, db_pool, unique_queue):
        other = f"{unique_queue}_b"
        await breaker(db_pool, unique_queue, 1)
        await breaker(db_pool, other, 1)
        await open_circuit(db_pool, unique_queue, threshold=1)

        (steady,) = await enqueue(db_pool, unique_queue, STEADY)
        (elsewhere,) = await enqueue(db_pool, other, FLAKY)
        await enqueue(db_pool, unique_queue, FLAKY)
        assert (await claim_once(db_pool, unique_queue))["id"] == steady
        assert await claim_once(db_pool, unique_queue) is None
        assert (await claim_once(db_pool, other))["id"] == elsewhere

    async def test_breaker_off_has_no_effect(self, db_pool, unique_queue):
        for job_id in await enqueue(db_pool, unique_queue, FLAKY, 4):
            job = await claim_once(db_pool, unique_queue)
            assert job["id"] == job_id and not job["circuit_guarded"]
            await fail(db_pool, job, retry=False)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_circuit WHERE queue = $1", unique_queue
            )
            == 0
        )
        (next_job,) = await enqueue(db_pool, unique_queue, FLAKY)
        assert (await claim_once(db_pool, unique_queue))["id"] == next_job

    async def test_turning_it_off_releases_held_jobs(self, db_pool, unique_queue):
        await breaker(db_pool, unique_queue, 1)
        await open_circuit(db_pool, unique_queue, threshold=1)
        (held,) = await enqueue(db_pool, unique_queue, FLAKY)
        assert await claim_once(db_pool, unique_queue) is None
        await breaker(db_pool, unique_queue, None)
        assert (await claim_once(db_pool, unique_queue))["id"] == held

    async def test_the_breaker_free_claim_never_reads_the_circuit_table(
        self, db_pool, unique_queue
    ):
        """The cost model, proved from the transaction's own scan counters
        rather than a timer: claims on a queue without a breaker do not scan
        jorb_circuit at all; with one, they do."""
        await enqueue(db_pool, unique_queue, STEADY, 4)

        async def circuit_scans(claims: int) -> int:
            async with db_pool.transaction():
                for _ in range(claims):
                    assert await claim_once(db_pool, unique_queue) is not None
                scans: int = await db_pool.query_val(CIRCUIT_SCANS_SQL)
            return scans

        assert await circuit_scans(2) == 0
        await breaker(db_pool, unique_queue, 3)
        assert await circuit_scans(2) > 0


class TestSurfaces:
    async def test_admin_api_lists_and_resets_circuits(self, db_pool, unique_queue):
        api = AdminAPI(db_pool)
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        (held,) = await enqueue(db_pool, unique_queue, FLAKY)

        (listed,) = await api.list_circuits(unique_queue)
        assert (listed["job_name"], listed["state"], listed["holding"]) == (
            FLAKY,
            "open",
            True,
        )
        assert listed["queued_jobs"] == 1 and listed["recovers_at"] is not None
        assert await api.list_circuits(unique_queue, include_closed=False)

        reset = await api.reset_circuit(unique_queue, FLAKY)
        assert (reset.queue, reset.job_name) == (unique_queue, FLAKY)
        with pytest.raises(CircuitNotFound, match="no circuit for no.such.Job"):
            await api.reset_circuit(unique_queue, "no.such.Job")
        assert await api.list_circuits(unique_queue, include_closed=False) == []
        assert (await claim_once(db_pool, unique_queue))["id"] == held

    async def test_settings_are_validated_and_zero_turns_it_off(
        self, db_pool, unique_queue
    ):
        api = AdminAPI(db_pool)
        control = await api.set_queue_control(
            unique_queue,
            circuit_failure_threshold=4,
            circuit_recovery_seconds=30.0,
            circuit_probe_lease_seconds=90.0,
        )
        assert (
            control.circuit_failure_threshold,
            control.circuit_recovery_seconds,
            control.circuit_probe_lease_seconds,
        ) == (4, 30.0, 90.0)
        control = await api.set_queue_control(
            unique_queue, circuit_failure_threshold=None
        )
        assert control.circuit_failure_threshold is None
        # None is the one spelling of "off": 0 is refused, not read as it
        for bad in (0, -1):
            with pytest.raises(ValueError, match="circuit_failure_threshold"):
                await api.set_queue_control(unique_queue, circuit_failure_threshold=bad)
        with pytest.raises(ValueError, match="circuit_probe_lease_seconds"):
            await api.set_queue_control(unique_queue, circuit_probe_lease_seconds=0)

        control = await api.set_queue_control(
            unique_queue, circuit_failure_window_seconds=300
        )
        assert control.circuit_failure_window_seconds == 300
        # left out, it is left alone; None returns to consecutive counting
        control = await api.set_queue_control(unique_queue, circuit_failure_threshold=2)
        assert control.circuit_failure_window_seconds == 300
        control = await api.set_queue_control(
            unique_queue, circuit_failure_window_seconds=None
        )
        assert control.circuit_failure_window_seconds is None
        for bad in (0, -5):
            with pytest.raises(ValueError, match="circuit_failure_window_seconds"):
                await api.set_queue_control(
                    unique_queue, circuit_failure_window_seconds=bad
                )

    async def test_jobs_why_names_the_open_circuit(self, db_pool, unique_queue):
        await db_pool.execute(
            """INSERT INTO jorb_worker (host, pid, queue, capabilities, priority_ceiling)
               VALUES ('h', 1, $1, $2, 1000)""",
            unique_queue,
            ["test"],
        )
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)
        (held,) = await enqueue(db_pool, unique_queue, FLAKY)
        answer = await AdminAPI(db_pool).explain_job(held)
        assert answer["reason"] == "circuit_open", answer
        assert answer["details"]["job_name"] == FLAKY
        assert answer["details"]["circuit_state"] == "open"

    async def test_job_queue_declares_the_breaker(self, db_pool, unique_queue):
        queue = JobQueue(
            db_pool,
            name=unique_queue,
            workers=1,
            circuit_failure_threshold=3,
            circuit_failure_window_seconds=120,
            circuit_recovery_seconds=10.0,
        )
        control = await queue.sync_controls()
        assert control is not None
        assert control.circuit_failure_window_seconds == 120
        assert (
            control.circuit_failure_threshold,
            control.circuit_recovery_seconds,
            control.circuit_probe_lease_seconds,
        ) == (3, 10.0, 300.0)

    async def test_the_cli_sets_lists_and_resets(
        self, db_pool, database_url, unique_queue
    ):
        set_it = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-failure-threshold",
            "2",
            "--circuit-recovery-seconds",
            "3600",
        )
        assert set_it.exit_code == 0, set_it.output
        assert "opens after 2 consecutive failure(s)" in set_it.output
        await open_circuit(db_pool, unique_queue)

        listed = await run_cli(
            "--database", database_url, "circuits", "list", unique_queue, "--open"
        )
        assert listed.exit_code == 0, listed.output
        assert FLAKY in listed.output and "open" in listed.output

        reset = await run_cli(
            "--database",
            database_url,
            "circuits",
            "reset",
            unique_queue,
            FLAKY,
        )
        assert reset.exit_code == 0, reset.output
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "closed"

        windowed_cli = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-failure-window-seconds",
            "600",
        )
        assert windowed_cli.exit_code == 0, windowed_cli.output
        assert "opens after 2 failure(s) within 600s" in windowed_cli.output
        cleared = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-failure-window-seconds",
            "none",
        )
        assert "opens after 2 consecutive failure(s)" in cleared.output
        refused = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-failure-window-seconds",
            "0",
        )
        assert refused.exit_code == 2, refused.output
        # `none` is the one spelling of "off": a threshold of 0 is refused
        zero = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-failure-threshold",
            "0",
        )
        assert zero.exit_code == 2, zero.output
        assert "circuit_failure_threshold must be a positive" in zero.output
        unitless = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--circuit-recovery",
            "60",
        )
        assert unitless.exit_code == 2, "a duration flag names its unit"

        missing = await run_cli(
            "--database",
            database_url,
            "circuits",
            "reset",
            unique_queue,
            "no.such.Job",
        )
        assert missing.exit_code != 0


class TestWebAdmin:
    async def test_the_web_admin_shows_and_resets_a_circuit(
        self, db_pool, web_admin_client, unique_queue
    ):
        await breaker(db_pool, unique_queue, 2)
        await open_circuit(db_pool, unique_queue)

        listed = web_admin_client.get(f"/api/circuits?queue={unique_queue}")
        assert listed.status == 200, listed.text()
        (row,) = listed.json()
        assert (row["job_name"], row["state"], row["holding"]) == (FLAKY, "open", True)

        fragment = web_admin_client.get("/api/circuits?format=html")
        assert fragment.status == 200, fragment.text()
        assert FLAKY in fragment.text() and "holding" in fragment.text()

        reset = web_admin_client.post(f"/api/circuits/{unique_queue}/{FLAKY}/reset")
        assert reset.status == 200, reset.text()
        assert (await circuit(db_pool, unique_queue, FLAKY))["state"] == "closed"

        missing = web_admin_client.post(
            f"/api/circuits/{unique_queue}/no.such.Job/reset"
        )
        assert missing.status == 404, missing.text()
        bad = web_admin_client.post(f"/api/circuits/{unique_queue}/not-a-class/reset")
        assert bad.status == 400, bad.text()

    async def test_the_queues_table_shows_the_new_controls(
        self, db_pool, web_admin_client, unique_queue
    ):
        await AdminAPI(db_pool).set_queue_control(
            unique_queue, max_pending_per_owner=7, circuit_failure_threshold=3
        )
        page = web_admin_client.get("/api/queues?format=html")
        assert page.status == 200, page.text()
        assert "after 3 failures" in page.text()
