"""Every daemon command must start as a real process and do its job.

These tests exist because coverage cannot see wiring: this platform once
shipped `scheduler.py` at 97% coverage with no entry point at all (cron
never fired) and `timeout_monitor.py` at 99% while being a complete no-op.
Each test here launches the real `hyper jobs` command in its own process
group and asserts an OBSERVABLE EFFECT in the database or over the network
— never just that `--help` parses.
"""

from __future__ import annotations

import asyncio
import re
import signal
import subprocess
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hyperdjango.immortal import immortal
from hyperdjango.jobs import schema
from hyperdjango.jobs.procs import (
    REPO_ROOT,
    STOP_GRACE_S,
    command_argv,
    wait_for_line,
    wait_until,
    write_config_toml,
)
from hyperdjango.procsignal import signal_owned_group, stop_owned_group

from pyjobby_tests.schema_fixtures import ScratchSchemas

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def spawn(name: str, *args: str, capture: bool = False) -> subprocess.Popen[bytes]:
    """Start ``hyper jobs <name>`` in its own process group
    (``command_argv``: the installed ``hyper`` in the environment's ``bin``)."""
    pipe = subprocess.PIPE if capture else subprocess.DEVNULL
    return subprocess.Popen(
        command_argv(name, *args),
        stdout=pipe,
        stderr=pipe,
        cwd=REPO_ROOT,
        start_new_session=True,  # own process group -> group kill reaps children
    )


@asynccontextmanager
async def daemon(
    name: str, *args: str, capture: bool = False, startup: float = 0.6
) -> AsyncIterator[subprocess.Popen[bytes]]:
    """Run daemon ``name`` for the duration of the block, then reap its group.

    Fails the test if the process dies during startup -- a daemon that exits
    immediately (bad flag, unreadable config, import error) would otherwise
    look identical to one that is running quietly.
    """
    proc = spawn(name, *args, capture=capture)
    try:
        await asyncio.sleep(startup)
        if proc.poll() is not None:
            out, err = proc.communicate() if capture else (b"", b"")
            raise AssertionError(
                f"{name} exited during startup with code {proc.returncode}\n"
                f"stdout: {out.decode(errors='replace')}\n"
                f"stderr: {err.decode(errors='replace')}"
            )
        yield proc
    finally:
        stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)


# ============================================================================
# hyper jobs worker — the worker fleet launcher
# ============================================================================


class TestWorkerEntryPoint:
    async def test_pj_executes_a_job_end_to_end(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """`hyper jobs worker` launches workers that claim and finish real jobs."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, $2) RETURNING id""",
            {"x": 4},
            unique_queue,
        )

        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--workers",
            "1",
            "--poll-interval-seconds",
            "1",
        ):
            row = await wait_until(
                lambda: db_pool.query_one(
                    "SELECT state, result FROM jorb WHERE id = $1 AND state = 'finished'",
                    job_id,
                ),
                what="job finished by a `hyper jobs worker` worker",
            )
        assert row["result"] == {"doubled": 8}

    async def test_pj_registers_workers_in_the_registry(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """Launched workers appear in jorb_worker and deregister on shutdown."""
        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--workers",
            "2",
            "--poll-interval-seconds",
            "1",
        ):
            workers = await wait_until(
                lambda: db_pool.query(
                    """SELECT * FROM jorb_worker
                       WHERE queue = $1 AND shutdown_at IS NULL""",
                    unique_queue,
                ),
                what="two workers registered",
            )
            assert len(workers) >= 1
            assert all(w["pid"] for w in workers)

        # after the group is reaped, the monitor would retire them; the
        # graceful path marks shutdown_at itself
        await wait_until(
            lambda: db_pool.query_val(
                """SELECT count(*) = 0 FROM jorb_worker
                   WHERE queue = $1 AND shutdown_at IS NULL""",
                unique_queue,
            ),
            timeout=20,
            what="workers deregistered after shutdown",
        )


# ============================================================================
# hyper jobs worker — which queues the fleet actually lands on
#
# `--workers N` used to be a TOTAL, with the queue list padded out to it
# using the literal "default": `hyper jobs worker --queue emails --workers 4` started one
# worker on `emails` and three on a queue the operator never named. These
# tests drive the real launcher and read jorb_worker, because the registry is
# the only place that answers "where did those processes actually go".
# ============================================================================


async def registered_fleet(db_pool, marker: str, at_least: int = 1):
    """Live registry rows for the workers tagged with this test's marker.

    A `--capabilities` unique to one launch is what makes the assertion exact under
    xdist: every other test's workers are invisible to it, including any on
    the shared `default` queue.
    """
    rows = await db_pool.query(
        """SELECT id, queue, pid FROM jorb_worker
           WHERE $1 = ANY(capabilities) AND shutdown_at IS NULL""",
        marker,
    )
    return rows if len(rows) >= at_least else None


#: The line a thread fleet logs as it starts each of its workers
#: (``hyperdjango.jobs.fleet``), naming the worker's queue.
_STARTED_ON_QUEUE = immortal(re.compile(r"\[worker \d+\] Started on queue (\S+)"))


def started_workers(proc: subprocess.Popen[bytes]) -> Counter[str]:
    """Stop the fleet and read back, from its own log, the queue of every
    worker it started.

    The launcher logs each worker as it starts it, so the log of a process
    that has exited is the complete list: a worker started anywhere -- a
    fifth one, one on a queue nobody named -- is in it. Nothing is left to
    land late, so there is no window to wait out for one."""
    # reap the whole group first: the workers share the launcher's stderr
    # pipe, so communicate() only returns once they are gone
    stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)
    _, err = proc.communicate()
    return Counter(_STARTED_ON_QUEUE.findall(err.decode(errors="replace")))


class TestWorkerFleetPlacement:
    async def test_workers_flag_puts_every_worker_on_the_named_queue(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """One `--queue`, `--workers 4`: four workers, all on that queue."""
        marker = f"fleet:{uuid.uuid4().hex}"
        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--capabilities",
            marker,
            "--workers",
            "4",
            "--poll-interval-seconds",
            "1",
            capture=True,
        ) as proc:
            rows = await wait_until(
                lambda: registered_fleet(db_pool, marker, 4),
                what="four workers registered",
            )
            # the fleet's own record of every worker it started: a fifth
            # landing anywhere would be counted here
            started = started_workers(proc)

        assert started == {unique_queue: 4}
        assert Counter(r["queue"] for r in rows) == {unique_queue: 4}
        # four workers, one process: the fleet's workers are its threads
        assert len({r["id"] for r in rows}) == 4
        assert len({r["pid"] for r in rows}) == 1

    async def test_workers_flag_is_per_queue_for_several_queues(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """Two `--queue`s and `--workers 2` is two workers on EACH: the flag
        is per queue, so naming another queue never changes the capacity of
        the queues already named."""
        marker = f"fleet:{uuid.uuid4().hex}"
        other_queue = f"{unique_queue}_b"
        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--queue",
            other_queue,
            "--capabilities",
            marker,
            "--workers",
            "2",
            "--poll-interval-seconds",
            "1",
            capture=True,
        ) as proc:
            rows = await wait_until(
                lambda: registered_fleet(db_pool, marker, 4),
                what="two workers on each of two queues",
            )
            started = started_workers(proc)

        assert started == {unique_queue: 2, other_queue: 2}
        assert Counter(r["queue"] for r in rows) == {unique_queue: 2, other_queue: 2}

    async def test_repeating_a_queue_name_asks_for_nothing_extra(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """`--queue Q --queue Q --workers 2` is two workers, not four.

        This is exactly the invocation `hyper jobs bench e2e` builds (it repeats
        `--queue` once per worker to work around the old padding), so the
        de-duplication is what keeps the benchmark measuring the fleet size
        it asked for."""
        marker = f"fleet:{uuid.uuid4().hex}"
        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--queue",
            unique_queue,
            "--capabilities",
            marker,
            "--workers",
            "2",
            "--poll-interval-seconds",
            "1",
            capture=True,
        ) as proc:
            rows = await wait_until(
                lambda: registered_fleet(db_pool, marker, 2),
                what="two workers registered",
            )
            started = started_workers(proc)

        assert started == {unique_queue: 2}
        assert Counter(r["queue"] for r in rows) == {unique_queue: 2}


class TestWorkerPriorityCeiling:
    async def test_max_prio_claims_what_a_default_worker_will_not(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """`--priority-ceiling` reaches the worker; without it, nothing does.

        The launcher once dropped the ceiling entirely, so every `hyper jobs worker`-launched
        worker ran at the dataclass default and a job above it was
        unclaimable by any process an operator could start.
        """
        config = str(write_config(tmp_path))
        low_urgency = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, $2, 5000) RETURNING id""",
            {"x": 1},
            unique_queue,
        )
        normal = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, $2, 100) RETURNING id""",
            {"x": 2},
            unique_queue,
        )

        async with daemon(
            "worker",
            "--config",
            config,
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--workers",
            "1",
            "--poll-interval-seconds",
            "1",
        ):
            await wait_until(
                lambda: db_pool.query_one(
                    "SELECT id FROM jorb WHERE id = $1 AND state = 'finished'",
                    normal,
                ),
                what="the default-ceiling worker ran the priority-100 job",
            )
            assert (
                await db_pool.query_val(
                    "SELECT state FROM jorb WHERE id = $1", low_urgency
                )
                == "queued"
            )

        async with daemon(
            "worker",
            "--config",
            config,
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--workers",
            "1",
            "--priority-ceiling",
            "5000",
            "--poll-interval-seconds",
            "1",
        ):
            row = await wait_until(
                lambda: db_pool.query_one(
                    "SELECT state, result FROM jorb WHERE id = $1 "
                    "AND state = 'finished'",
                    low_urgency,
                ),
                what="the raised-ceiling worker ran the priority-5000 job",
            )
        assert row["result"] == {"doubled": 2}

    async def test_an_idle_worker_reports_work_above_its_ceiling(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """The other half of the black hole: jobs that got in anyway.

        The client refuses to enqueue above its declared ceiling, but raw
        SQL, another tool or a schedule can still create one. An idle worker
        says so rather than sitting quietly next to work it will never take.
        """
        await db_pool.execute(
            """INSERT INTO jorb (job_name, kwargs, queue, priority)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, $2, 4200)""",
            {"x": 3},
            unique_queue,
        )

        async with daemon(
            "worker",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--queue",
            unique_queue,
            "--workers",
            "1",
            "--poll-interval-seconds",
            "1",
            capture=True,
        ) as proc:
            # the report is logged when the worker first finds nothing it
            # may claim: wait for that line, not for a guess at when it comes
            line = await wait_for_line(
                proc, "ABOVE this worker's priority ceiling of 1000"
            )
            # reap the whole group first: the workers share the launcher's
            # stderr pipe, so communicate() only returns once they are gone;
            # then drain and close the pipes the line was read from
            stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)
            proc.communicate()

        assert "the lowest blocked one is 4200" in line


# ============================================================================
# hyper jobs scheduler — the cron executor (this is the subsystem that had no runtime)
# ============================================================================


class TestSchedulerEntryPoint:
    async def test_pj_scheduler_fires_a_due_schedule(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        """A due schedule produces a job — the whole point of the daemon."""
        schedule_id = await db_pool.query_val(
            """INSERT INTO jorb_schedule
                   (name, job_name, kwargs, queue, cron, next_run_at)
               VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', $2, $3, '* * * * *', $4)
               RETURNING id""",
            f"sched_{unique_queue}",
            {"x": 1},
            unique_queue,
            datetime.now(UTC) - timedelta(minutes=1),
        )

        async with daemon(
            "scheduler",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--scheduler-interval-seconds",
            "1",
        ):
            job = await wait_until(
                lambda: db_pool.query_one(
                    "SELECT * FROM jorb WHERE queue = $1", unique_queue
                ),
                what="scheduler enqueued a job for the due schedule",
            )

        assert job["job_name"] == "pyjobby_tests.dxe_jobs.OkJob"
        assert job["schedule_id"] == schedule_id

        # the schedule's bookkeeping advanced
        sched = await db_pool.query_one(
            "SELECT run_count, last_run_at, next_run_at FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert sched["run_count"] >= 1
        assert sched["last_run_at"] is not None
        assert sched["next_run_at"] > datetime.now(UTC) - timedelta(minutes=1)

    async def test_pj_scheduler_leaves_disabled_schedules_alone(
        self, db_pool, unique_queue, database_url, tmp_path
    ):
        await db_pool.execute(
            """INSERT INTO jorb_schedule
                   (name, job_name, queue, cron, next_run_at, enabled)
               VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', $2, '* * * * *', $3, FALSE)""",
            f"disabled_{unique_queue}",
            unique_queue,
            datetime.now(UTC) - timedelta(minutes=5),
        )

        async with daemon(
            "scheduler",
            "--config",
            str(write_config(tmp_path)),
            "--database",
            database_url,
            "--scheduler-interval-seconds",
            "1",
            startup=2.0,
        ):
            count = await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
            )
        assert count == 0

    async def test_a_database_without_the_schema_exits_2_naming_the_remedy(
        self, database_url, tmp_path
    ):
        """The startup precondition hyper jobs worker and monitor already answered, and
        this daemon did not.

        Pointed at a reachable but schema-less database, hyper jobs scheduler used to
        come up, enter its poll loop and fail every poll forever — while the
        process stayed healthy to systemd and to every liveness check, and no
        schedule fired. Nothing in that picture says "set up the schema". It has to be
        an exit code, which means asking BEFORE the loop.
        """
        factory = ScratchSchemas(database_url)
        try:
            empty = await factory.create(install=False)
            config = write_config(tmp_path)
            proc = await asyncio.to_thread(
                subprocess.run,
                command_argv(
                    "scheduler", "--config", str(config), "--database", empty.url
                ),
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            await factory.close()

        assert proc.returncode == 2, proc.stdout + proc.stderr
        # the target is named: the schema the URL resolves in
        assert empty.schema in proc.stderr
        assert schema.SETUP_REMEDY in proc.stderr


# ============================================================================
# hyper jobs monitor — the reaper (this is the subsystem that was a no-op)
# ============================================================================


class TestDaemonsShutDownCleanly:
    """SIGTERM is how systemd and Docker stop a service; a daemon whose
    default disposition just dies never runs its cleanup — the monitor was
    killed mid-sweep and dropped its pool without closing.
    Exit code 0 under SIGTERM is the observable for 'the finally ran'."""

    async def test_pj_monitor_exits_zero_on_sigterm(self, database_url):
        proc = spawn(
            "monitor",
            "--database",
            database_url,
            "--monitor-interval-seconds",
            "1",
            capture=True,
        )
        try:
            # Into the loop, past startup: "Monitor started" is logged after
            # the SIGTERM handler is installed, so this waits on the state
            # the test needs rather than on a guess at how long imports take.
            await wait_for_line(proc, "Monitor started")
            assert proc.poll() is None
            signal_owned_group(proc, signal.SIGTERM)
            await asyncio.to_thread(proc.wait, 10)
        finally:
            stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)
            # drain and close the captured pipes the line was read from
            proc.communicate(timeout=15)
        assert proc.returncode == 0


class TestMonitorEntryPoint:
    async def test_pj_monitor_reclaims_a_dead_workers_job(
        self, db_pool, unique_queue, database_url
    ):
        """A stale-heartbeat worker's in-flight job is requeued by the daemon."""
        worker_id = await db_pool.query_val(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('gone-host', 999999, $1, $2) RETURNING id""",
            unique_queue,
            datetime.now(UTC) - timedelta(minutes=10),
        )
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state, worker_id, worker_host)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'running', $2, 'gone-host')
               RETURNING id""",
            unique_queue,
            worker_id,
        )

        async with daemon(
            "monitor",
            "--database",
            database_url,
            "--monitor-interval-seconds",
            "1",
            # The deployment's liveness_grace_seconds (default 60s): the
            # worker's last heartbeat is ten minutes old.
        ):
            await wait_until(
                lambda: db_pool.query_val(
                    "SELECT state = 'queued' FROM jorb WHERE id = $1", job_id
                ),
                what="monitor requeued the dead worker's job",
            )
            # and retired the worker so it stops being rescanned
            await wait_until(
                lambda: db_pool.query_val(
                    "SELECT shutdown_at IS NOT NULL FROM jorb_worker WHERE id = $1",
                    worker_id,
                ),
                what="monitor retired the stale worker",
            )

    async def test_pj_monitor_enforces_timeouts(
        self, db_pool, unique_queue, database_url
    ):
        """A running job past its deadline is retried by the daemon."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state, timeout_seconds,
                                 on_timeout, max_attempts, timeout_at)
               VALUES ('pyjobby_tests.dxe_jobs.SlowJob', $1, 'running',
                       1, 'retry', 5, $2)
               RETURNING id""",
            unique_queue,
            datetime.now(UTC) - timedelta(seconds=30),
        )

        async with daemon(
            "monitor", "--database", database_url, "--monitor-interval-seconds", "1"
        ):
            row = await wait_until(
                lambda: db_pool.query_one(
                    """SELECT state, error_count, error_message FROM jorb
                       WHERE id = $1 AND state = 'queued'""",
                    job_id,
                ),
                what="monitor requeued the timed-out job",
            )
        assert row["error_count"] == 1
        assert "Timeout" in row["error_message"]


# ============================================================================
# hyper jobs db setup
# ============================================================================


class TestSetupEntryPoint:
    """`hyper jobs db setup`: a fresh database becomes usable."""

    async def test_setup_makes_a_fresh_database_usable(self, database_url):
        """Install into a brand-new (empty) schema and enqueue against it.

        A fresh install is a SCHEMA in the file's database: every pyjobby
        statement resolves through the connection's search path, so an empty
        schema is exactly what a new deployment's database looks like to
        `db setup`."""
        async with ScratchSchemas(database_url, prefix="pj_fresh") as factory:
            fresh = await factory.create(install=False)

            proc = await run_to_completion("db setup", "--database", fresh.url)
            assert proc.returncode == 0, proc.stderr

            database = await factory.open(fresh)
            # the schema is complete enough to run the platform
            job_id = await database.query_val(
                """INSERT INTO jorb (job_name, queue)
                   VALUES ('pyjobby_tests.dxe_jobs.OkJob', 'default') RETURNING id"""
            )
            assert job_id is not None
            # and the history trigger is installed
            events = await database.query(
                "SELECT event FROM jorb_history WHERE job_id = $1", job_id
            )
            assert [e["event"] for e in events] == ["enqueued"]
            # in the fresh schema, not in the file's
            assert await database.query_val("SELECT current_schema()") == fresh.schema

            status = await run_to_completion("db status", "--database", fresh.url)
            assert status.returncode == 0, status.stdout + status.stderr
            assert "Schema: as the models declare it" in status.stdout


# ============================================================================
# helpers
# ============================================================================


def write_config(tmp_path: Path) -> Path:
    """Write a jobs.toml and return its path. It names no database: every
    daemon is handed the database URL on its command line."""
    return write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))


async def run_to_completion(
    name: str, *args: str, timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    """Run ``hyper jobs <name>`` to completion and return the finished
    process (the synchronous twin of :func:`spawn`, launched the same way)."""

    def _run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command_argv(name, *args),
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            timeout=timeout,
        )

    return await asyncio.to_thread(_run)
