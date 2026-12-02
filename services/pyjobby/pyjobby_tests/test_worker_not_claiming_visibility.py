"""A worker that stops claiming must stop looking healthy.

``tests/test_job_timeout_escapes.py`` pins the *behaviour*: a worker whose
job-thread pool is full of threads abandoned by timed-out synchronous jobs
refuses to claim, and says so at ERROR. That log line was the only place the
condition existed. The worker kept heartbeating, so ``jorb_worker`` showed it
alive, ``hyper jobs doctor`` reported a healthy fleet, ``/metrics`` counted it
as capacity, and the dashboard agreed — an operator saw a healthy worker
silently doing no work, and the only way to find out otherwise was to read
that one worker's log.

This file pins the *visibility*. Every test drives the real condition with a
real worker and real jobs that block past their deadline, because a test that
writes ``jorb_worker`` by hand proves the reporting and nothing about the
detection — and detection is the half that was missing.

The two counts (``job_threads``, ``job_threads_abandoned``) are asserted as
exact values throughout: a worker at 7 of 8 and a worker at 0 of 8 are
different situations, and "not None" cannot tell them apart.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.doctor import DOCTOR_THREADS_REMEDY
from hyperdjango.jobs.pj import WORKER_HEARTBEAT_SQL, Job, Worker

from .conftest import wait_for_job_state
from .utils.cli import doctor_findings, run_doctor
from .utils.counting import QueryCounter
from .utils.factories import enqueue
from .utils.metrics import jobs_samples, parse_samples

pytestmark = pytest.mark.asyncio

#: The job that blocks past its deadline for a fixed time, in a thread nothing
#: can interrupt. Imported rather than re-declared: it is the same escape.
#: Used only where the test watches it START and FINISH (the healthy worker);
#: a test that asserts the refusing state uses ``HELD`` instead, because a
#: fixed duration is a window the assertion can fall outside of.
BLOCKER = "pyjobby_tests.test_job_timeout_escapes.BlocksLongPastItsDeadlineJob"
PROMPT = "pyjobby_tests.test_job_timeout_escapes.PromptJob"
HELD = "pyjobby_tests.test_worker_not_claiming_visibility.HeldUntilReleasedJob"

#: ``gate -> Event`` the test holds. A held job's thread waits on its gate, so
#: the refusing state lasts exactly as long as the test keeps the gate closed
#: -- not for a duration a slow ``hyper jobs doctor`` subprocess may outlive.
GATES: dict[str, threading.Event] = {}

#: The bound on a held job's wait: a test that dies without opening its gate
#: still gets its worker's threads back. Far past any test's own runtime.
GATE_CEILING_SECONDS = 300.0

#: Fast enough that the registry reflects a change within a poll or two.
FAST_HEARTBEAT = 0.25


class HeldUntilReleasedJob(Job):
    """Synchronous and uninterruptible, like the blocker -- but it ends when
    the test opens its gate, not when a clock says so."""

    def task(self, gate: str) -> str:
        released = GATES[gate].wait(GATE_CEILING_SECONDS)
        return "released" if released else "ceiling"


@contextlib.asynccontextmanager
async def refusing_worker(
    live_worker: Any, db_pool: Any, queue: str, *, job_threads: int
) -> AsyncIterator[Worker]:
    """Drive a real worker into the refusing state and hold it there.

    ``job_threads`` synchronous jobs each wait on this queue's gate under a
    1s deadline, so each is recorded as timed out while its thread keeps its
    pool slot. A worker runs one job at a time, so once the last one has
    crashed the worker is holding exactly ``job_threads`` threads it is not
    waiting for: the pool is full of abandoned work and it will claim
    nothing -- until the gate opens on the way out of this block.
    """
    gate = threading.Event()
    GATES[queue] = gate
    try:
        worker = await live_worker(
            job_threads=job_threads, heartbeat_interval_seconds=FAST_HEARTBEAT
        )
        blockers = [
            await enqueue(
                db_pool,
                queue,
                HELD,
                {"gate": queue},
                {"timeout_seconds": 1, "on_timeout": "fail", "max_attempts": 5},
            )
            for _ in range(job_threads)
        ]
        for job_id in blockers:
            row = await wait_for_job_state(
                db_pool, job_id, ("dead_lettered",), timeout=30
            )
            assert row["error_message"] == "Job timed out after 1s"

        assert worker._abandoned_job_threads() == job_threads
        yield worker
        # the gate is still closed, so the state the caller asserted on is
        # the state the worker is still in
        assert worker._abandoned_job_threads() == job_threads
    finally:
        gate.set()
        GATES.pop(queue, None)


async def registry_row(db_pool: Any, worker: Worker) -> Any:
    """The worker's own ``jorb_worker`` row."""
    return await db_pool.query_one(
        "SELECT * FROM jorb_worker WHERE id = $1", worker.worker_id
    )


async def wait_for_abandoned(db_pool: Any, worker: Worker, want: int) -> Any:
    """Poll the registry until the heartbeat has published ``want``."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = await registry_row(db_pool, worker)
        if row["job_threads_abandoned"] == want:
            return row
        await asyncio.sleep(0.1)
    row = await registry_row(db_pool, worker)
    raise AssertionError(
        f"registry never published {want} abandoned job thread(s); "
        f"last row: {row['job_threads_abandoned']}/{row['job_threads']}"
    )


# ============================================================================
# 1. The registry carries the condition
# ============================================================================


class TestRegistry:
    async def test_a_refusing_worker_records_both_counts(
        self, live_worker, unique_queue, db_pool
    ):
        """Two abandoned threads of two, published while it refuses.

        This is the row every other consumer in this file reads, so it is
        asserted as the exact pair rather than as a saturation boolean: the
        pool size is a per-worker choice (``--job-threads``), and 2 abandoned
        threads means "dead worker" here and "plenty of headroom" on a
        default worker of 8.
        """
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            row = await wait_for_abandoned(db_pool, worker, 2)

            assert row["job_threads"] == 2
            assert row["job_threads_abandoned"] == 2
            # ...and it is still, by every older signal, a perfectly live worker
            assert row["shutdown_at"] is None
            assert row["idle"] is False

    async def test_a_healthy_worker_records_zero(
        self, live_worker, unique_queue, db_pool
    ):
        """A worker doing its job reports no abandoned threads at all.

        Including *while a job is running*: every job's ``run()`` goes to a
        thread, so a naive count of live threads would report the running
        job's own thread as abandoned and cry wolf on every sync job. The
        assertion covers both instants — one job in flight, and afterwards.
        """
        worker = await live_worker(
            job_threads=4, heartbeat_interval_seconds=FAST_HEARTBEAT
        )

        job_id = await enqueue(db_pool, unique_queue, BLOCKER, {"block": 1.5})
        await wait_for_job_state(db_pool, job_id, ("running",), timeout=15)
        assert worker._abandoned_job_threads() == 0

        row = await registry_row(db_pool, worker)
        assert row["job_threads"] == 4
        assert row["job_threads_abandoned"] == 0

        finished = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=25)
        assert finished["result"] == "blocked"

        row = await wait_for_abandoned(db_pool, worker, 0)
        assert row["job_threads"] == 4
        assert row["job_threads_abandoned"] == 0

    async def test_registration_publishes_the_pool_size_before_any_heartbeat(
        self, live_worker, db_pool
    ):
        """The pool size is on the row from the moment the worker exists.

        With an hour between heartbeats there is no way this came from one:
        the INSERT that registers the worker carries it, so the counts are
        never briefly uninterpretable during startup.
        """
        worker = await live_worker(job_threads=3, heartbeat_interval_seconds=3600.0)

        # Poll for the row's EXISTENCE only: the fixture returns concurrently
        # with the registration INSERT's commit, and a single read raced it.
        # The hour-long heartbeat still guarantees the VALUES cannot have
        # come from a heartbeat -- which is what this test is about.
        deadline = time.monotonic() + 10
        row = await registry_row(db_pool, worker)
        while row is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            row = await registry_row(db_pool, worker)
        assert row is not None, "worker never registered"

        assert row["job_threads"] == 3
        assert row["job_threads_abandoned"] == 0

    async def test_the_heartbeat_writes_it_with_no_extra_round_trip(
        self, live_worker, db_pool
    ):
        """The counts ride the statement that already ran every cycle.

        The heartbeat runs on the worker's one Database, in its own task, so
        this watches exactly that flow: the worker's heartbeat loop is
        restarted inside a ``Database.execute_wrapper`` block, which counts
        every statement that flow sends and nothing the claim loop sends. Two
        claims, both exact: the only statement it ever issues is
        ``WORKER_HEARTBEAT_SQL`` (identity, not a match — no second statement
        of any kind exists), and it issues no more of them than there were
        heartbeat intervals in the window, so making the condition visible
        fleet-wide cost zero extra round trips per beat.
        """
        worker = await live_worker(
            job_threads=2, heartbeat_interval_seconds=FAST_HEARTBEAT
        )
        assert worker._hb_task is not None and worker.database is not None

        async def restart_heartbeat() -> None:
            assert worker._hb_task is not None
            worker._hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker._hb_task

        await restart_heartbeat()
        logged = QueryCounter()
        with worker.database.execute_wrapper(logged):
            # the task copies this context, wrapper included, at creation
            worker._hb_task = asyncio.create_task(worker._heartbeat_loop())
        try:
            window = 2.0
            await asyncio.sleep(window)
        finally:
            await restart_heartbeat()
            worker._hb_task = asyncio.create_task(worker._heartbeat_loop())

        assert set(logged.statements) == {WORKER_HEARTBEAT_SQL}
        beats = int(window / FAST_HEARTBEAT)
        assert logged.calls <= beats + 1, logged.statements
        assert logged.calls >= beats - 2, logged.statements

        # and the statement really is the one carrying the counts
        assert "job_threads_abandoned = $3" in WORKER_HEARTBEAT_SQL


# ============================================================================
# 2. doctor
# ============================================================================


class TestDoctor:
    async def test_it_warns_and_names_the_worker_and_the_remedy(
        self, live_worker, unique_queue, db_pool, database_url
    ):
        """The 3am command says which worker, how bad, and what to do.

        WARN rather than FAIL, and the exit code is 0: this doctor reserves
        FAIL for "the platform cannot function" (no schema, missing NOTIFY
        triggers) and grades lost capacity as a warning — "no live workers at
        all" is a WARN here, so one worker of one refusing cannot be graver.
        It also self-heals when the abandoned threads finish, and exiting 1 on
        a condition that may already be over is how a pager gets ignored.
        """
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            # the row the doctor reads, read first: published, and -- the gate
            # being closed until this block exits -- still true when the
            # doctor subprocess reads it, however late it starts
            row = await wait_for_abandoned(db_pool, worker, 2)

            result = await run_doctor(database_url)

            checks = doctor_findings(result.stdout)
            assert checks["job_threads"].pair == (
                "WARN",
                "1 of 1 live worker(s) not claiming -- "
                f"worker {row['id']} ({row['host']}:{row['pid']}, "
                f"queue {unique_queue}) 2/2 job threads abandoned",
            )
            # the remedy points at the cause, not at the number
            assert checks["job_threads"].hint == DOCTOR_THREADS_REMEDY
            assert "cannot be interrupted" in DOCTOR_THREADS_REMEDY
            assert "exceeded their deadline" in DOCTOR_THREADS_REMEDY

            # the check it is standing next to still calls this fleet healthy --
            # which is exactly why this check had to exist
            assert checks["workers"].pair == (
                "PASS",
                "1 live worker(s) seen in last 60s",
            )
            assert result.exit_code == 0

    async def test_a_healthy_fleet_passes(
        self, live_worker, unique_queue, db_pool, database_url
    ):
        """A worker that is claiming produces a PASS, not silence."""
        worker = await live_worker(
            job_threads=4, heartbeat_interval_seconds=FAST_HEARTBEAT
        )
        job_id = await enqueue(db_pool, unique_queue, PROMPT, {"x": 21})
        finished = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
        assert finished["result"] == {"doubled": 42}
        await wait_for_abandoned(db_pool, worker, 0)

        result = await run_doctor(database_url)

        checks = doctor_findings(result.stdout)
        assert checks["job_threads"].pair == ("PASS", "1 live worker(s) claiming")
        assert result.exit_code == 0


# ============================================================================
# 3. Metrics
# ============================================================================


class TestMetrics:
    async def test_the_admin_api_reports_the_saturation_exactly(
        self, live_worker, unique_queue, db_pool
    ):
        """``AdminAPI.job_thread_stats`` beside the other saturation stats."""
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            await wait_for_abandoned(db_pool, worker, 2)

            conn = db_pool
            stats = await AdminAPI(conn).job_thread_stats()

            assert stats == {
                "workers": 1,
                "not_claiming": 1,
                "abandoned": 2,
                "max_abandoned": 2,
            }

    async def test_a_healthy_worker_saturates_nothing(
        self, live_worker, unique_queue, db_pool
    ):
        await live_worker(job_threads=8, heartbeat_interval_seconds=FAST_HEARTBEAT)

        conn = db_pool
        stats = await AdminAPI(conn).job_thread_stats()

        assert stats == {
            "workers": 1,
            "not_claiming": 0,
            "abandoned": 0,
            "max_abandoned": 0,
        }

    async def test_the_scrape_exposes_it_as_a_gauge_and_stays_valid(
        self, live_worker, unique_queue, db_pool, web_admin_client
    ):
        """The Prometheus exposition: right names, right type, right values.

        ``hyperdjango_jobs_workers_live`` counts the refusing worker — it is alive,
        that gauge is not wrong — which is precisely why the scrape needs the
        second number next to it. The exposition is re-validated as a whole
        here (every pyjobby sample declares its HELP and TYPE exactly once) because a
        new metric is the way a valid exposition stops being one.
        """
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            await wait_for_abandoned(db_pool, worker, 2)

            resp = web_admin_client.scrape()
            assert resp.status == 200
            body = resp.text()

            samples = jobs_samples(body)
            assert samples["hyperdjango_jobs_workers_live"] == 1.0
            assert samples["hyperdjango_jobs_workers_not_claiming"] == 1.0
            assert samples["hyperdjango_jobs_worker_job_threads_abandoned_max"] == 2.0

            assert "# TYPE hyperdjango_jobs_workers_not_claiming gauge\n" in body
            assert (
                "# TYPE hyperdjango_jobs_worker_job_threads_abandoned_max gauge\n"
                in body
            )

            for name in {sample.split("{", 1)[0] for sample in samples}:
                assert body.count(f"# HELP {name} ") == 1, name
                assert body.count(f"# TYPE {name} ") == 1, name

    async def test_the_gauges_are_zero_for_a_healthy_fleet(
        self, live_worker, unique_queue, db_pool, web_admin_client
    ):
        await live_worker(job_threads=8, heartbeat_interval_seconds=FAST_HEARTBEAT)

        resp = web_admin_client.scrape()
        body = resp.text()

        samples = parse_samples(body)
        assert samples["hyperdjango_jobs_workers_live"] == 1.0
        assert samples["hyperdjango_jobs_workers_not_claiming"] == 0.0
        assert samples["hyperdjango_jobs_worker_job_threads_abandoned_max"] == 0.0


# ============================================================================
# 4. The worker listings
# ============================================================================


class TestWorkerListings:
    async def test_list_workers_marks_it_not_claiming(
        self, live_worker, unique_queue, db_pool
    ):
        """``hyper jobs workers list`` and the dashboard both read this row.

        Without ``not_claiming`` the only honest thing either could print was
        "live", so the listing an operator reaches for after doctor would
        have contradicted doctor.
        """
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            await wait_for_abandoned(db_pool, worker, 2)

            conn = db_pool
            listed = await AdminAPI(conn).list_workers()

            rows = [w for w in listed if w["id"] == worker.worker_id]
            assert len(rows) == 1
            assert rows[0]["live"] is True
            assert rows[0]["not_claiming"] is True
            assert rows[0]["job_threads"] == 2
            assert rows[0]["job_threads_abandoned"] == 2

    async def test_the_html_worker_table_shows_the_condition(
        self, live_worker, unique_queue, db_pool, web_admin_client
    ):
        async with refusing_worker(
            live_worker, db_pool, unique_queue, job_threads=2
        ) as worker:
            await wait_for_abandoned(db_pool, worker, 2)

            resp = web_admin_client.get("/api/workers?format=html")
            assert resp.status == 200
            text = resp.text()

            assert '<span class="badge dead_lettered">not claiming</span>' in text
            assert "2 abandoned / 2" in text
            assert '<span class="badge live">live</span>' not in text
