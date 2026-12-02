"""``hyper jobs worker --isolation processes``: a worker per OS process.

The thread fleet's one trade (docs/SCALE.md "Sizing"): a job that ends its
interpreter takes the whole fleet down, and module state is every worker's.
The process fleet keeps the boundary, and each test here holds it to what
deployment-guide.md and OPERATIONS.md promise, on real processes:

- a job that calls ``os._exit`` kills only its own worker process; the
  supervisor reports it and restarts the worker, the monitor recovers the
  job (requeued and retried when idempotent, dead-lettered when not), and
  the fleet keeps serving;
- a module global one job sets is not seen by a job in another worker
  process (and, the control, IS seen across a thread fleet's workers);
- SIGTERM to the supervisor drains every worker process -- each finishes
  its current job, claims nothing more, retires its registry row -- and the
  fleet exits 0;
- a supervisor killed outright takes its workers with it: each sees its
  channel close and stops, rather than polling on unsupervised.

Peak RSS: 719 MB measured (the pytest process, a supervisor, two worker
processes and a monitor at most at once).
"""

from __future__ import annotations

import signal

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs.client import JobClient

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.ops.conftest import registered_workers, wait_until
from pyjobby_tests.process_jobs import EXIT_STATUS

pytestmark = [pytest.mark.ops, pytest.mark.slow, pytest.mark.e2e]

PROCESSES = ("--isolation", "processes")


async def live_pids(db_pool: Database, queue: str) -> list[int]:
    return [int(r["pid"]) for r in await registered_workers(db_pool, queue)]


async def until_live(db_pool: Database, queue: str, count: int) -> list[int]:
    """The pids of ``queue``'s live workers once there are ``count``."""

    async def counted() -> tuple[list[int]] | None:
        pids = await live_pids(db_pool, queue)
        # wrapped: an empty list is a count of 0 reached, not a falsy "not yet"
        return (pids,) if len(pids) == count else None

    found = await wait_until(
        counted, describe=f"{count} live worker(s) on {queue}", timeout=60
    )
    assert isinstance(found, tuple)
    return found[0]


class TestACrashTakesOnlyItsWorker:
    async def test_an_exiting_job_kills_one_worker_and_is_retried(
        self, fleet, db_pool, unique_queue
    ):
        fleet.monitor(liveness_grace_seconds=3.0, monitor_interval_seconds=0.5)
        supervisor = fleet.worker(unique_queue, *PROCESSES, workers=2)
        before = await until_live(db_pool, unique_queue, 2)
        assert len(set(before)) == 2 and supervisor.pid not in before, (
            "each worker is a process of its own, not the supervisor"
        )

        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.process_jobs.ExitOnFirstRunJob", queue=unique_queue
        )
        # the first run ends its process; the monitor requeues the job when
        # that worker's heartbeat goes stale, and a worker runs it again
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=90)
        assert row["attempts"] == 2, row
        assert supervisor.alive(), supervisor.log_text()

        # exactly one worker process died: the other kept its row and pid
        after = await until_live(db_pool, unique_queue, 2)
        survivors = set(before) & set(after)
        assert len(survivors) == 1, (before, after)
        log = supervisor.log_text()
        assert f"died (exit {EXIT_STATUS})" in log, log
        assert "Restarted as process" in log, log

        # and the fleet keeps serving, on both workers
        ok_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=4
        )
        done = await wait_for_job_state(db_pool, ok_id, ("finished",), timeout=60)
        assert done["result"] == {"doubled": 8}

        supervisor.signal_launcher(signal.SIGTERM)
        assert await supervisor.exited() == 0, supervisor.log_text()

    async def test_an_exiting_job_that_is_not_idempotent_is_dead_lettered(
        self, fleet, db_pool, unique_queue
    ):
        fleet.monitor(liveness_grace_seconds=3.0, monitor_interval_seconds=0.5)
        supervisor = fleet.worker(unique_queue, *PROCESSES, workers=1)
        await until_live(db_pool, unique_queue, 1)

        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.process_jobs.ExitNotIdempotentJob", queue=unique_queue
        )
        row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=90)
        assert row["attempts"] == 1, "a job that may not run twice ran twice"

        # the restarted worker serves the queue
        ok_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )
        await wait_for_job_state(db_pool, ok_id, ("finished",), timeout=60)
        supervisor.signal_launcher(signal.SIGTERM)
        assert await supervisor.exited() == 0, supervisor.log_text()


class TestModuleState:
    @pytest.mark.parametrize(
        ("isolation", "shared"), [("processes", False), ("threads", True)]
    )
    async def test_a_module_global_reaches_another_worker_only_in_a_thread_fleet(
        self, fleet, db_pool, unique_queue, isolation, shared
    ):
        """One worker on each of two queues: the job that sets the global
        runs on the first, the one that reads it on the second."""
        other = f"{unique_queue}_b"
        supervisor = fleet.worker(
            unique_queue, "--queue", other, "--isolation", isolation, workers=1
        )
        await until_live(db_pool, unique_queue, 1)
        await until_live(db_pool, other, 1)
        client = JobClient(db_pool)

        set_id = await client.enqueue(
            "pyjobby_tests.process_jobs.SetStateJob", queue=unique_queue, value="v1"
        )
        wrote = await wait_for_job_state(db_pool, set_id, ("finished",), timeout=60)
        read_id = await client.enqueue(
            "pyjobby_tests.process_jobs.ReadStateJob", queue=other
        )
        read = await wait_for_job_state(db_pool, read_id, ("finished",), timeout=60)

        if shared:
            assert read["result"] == {"pid": wrote["result"]["pid"], "value": "v1"}
        else:
            assert read["result"]["value"] is None, read["result"]
            assert read["result"]["pid"] != wrote["result"]["pid"]
        supervisor.signal_launcher(signal.SIGTERM)
        assert await supervisor.exited() == 0, supervisor.log_text()


class TestStop:
    async def test_sigterm_drains_every_worker_process_and_exits_0(
        self, fleet, db_pool, unique_queue
    ):
        supervisor = fleet.worker(unique_queue, *PROCESSES, workers=2)
        await until_live(db_pool, unique_queue, 2)
        client = JobClient(db_pool)
        running = [
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.SlowJob", queue=unique_queue, seconds=3
            )
            for _ in range(2)
        ]
        for job_id in running:
            await wait_for_job_state(db_pool, job_id, ("running",), timeout=60)
        # every worker is busy: this one can only be claimed by a worker
        # that ignored the stop
        parked = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        supervisor.signal_launcher(signal.SIGTERM)
        assert await supervisor.exited() == 0, supervisor.log_text()
        for job_id in running:
            row = await db_pool.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
            assert (row["state"], row["result"]) == ("finished", "done"), row
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", parked)
            == "queued"
        )
        assert await registered_workers(db_pool, unique_queue, live=True) == []

    async def test_workers_stop_when_their_supervisor_is_killed(
        self, fleet, db_pool, unique_queue
    ):
        """SIGKILL to the supervisor alone (not its group): nothing forwards a
        stop, and each worker still stops, because its channel closed."""
        supervisor = fleet.worker(unique_queue, *PROCESSES, workers=2)
        await until_live(db_pool, unique_queue, 2)

        supervisor.signal_launcher(signal.SIGKILL)
        await until_live(db_pool, unique_queue, 0)
        retired = await registered_workers(db_pool, unique_queue, live=False)
        assert len(retired) == 2, "each worker retires its own row as it stops"
