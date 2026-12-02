"""An application runs a job engine fleet in its own process (``hyperdjango.jobs.embed``).

``EmbeddedWorkers`` is the command's :class:`~hyperdjango.jobs.fleet.Fleet`, started
without the stop signals (the application owns those): it runs jobs,
``is_running`` is a readiness check that goes false when its workers die,
``stop`` ends it, it starts again, ``install`` wires all three into a
``HyperApp`` and the application's one shutdown sequence stops it. The
settings an embedded fleet cannot honour are refused, not ignored.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time

import pytest
from hyperdjango import HyperApp
from hyperdjango.jobs.config import WorkerSettings
from hyperdjango.jobs.db import (
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_SCHEDULER_INTERVAL_SECONDS,
)
from hyperdjango.jobs.embed import EmbeddedWorkers, EmbeddingRefused
from hyperdjango.jobs.idle import IdleJobs
from hyperdjango.jobs.monitor import MonitorPolicy
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.testing import TestClient
from hyperdjango.testkit import override_setting

from .conftest import wait_for_job_state

OK = "pyjobby_tests.dxe_jobs.OkJob"
#: Where this file mounts the readiness route the embedded check reports on.
READINESS = "/embedded-ready"


def _settings(queue: str, **overrides) -> WorkerSettings:
    params = {
        "queue": (queue,),
        "workers": 2,
        "jobs": ("pyjobby_tests",),
        "poll_interval_seconds": 0.2,
        **overrides,
    }
    return WorkerSettings(**params)


async def _until(predicate, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} within {timeout}s")
        await asyncio.sleep(0.05)


async def test_an_embedded_fleet_runs_jobs_and_stops(
    client, installed_schema, unique_queue
):
    embedded = EmbeddedWorkers(_settings(unique_queue), database_url=installed_schema)
    assert not embedded.is_running()
    embedded.start()
    try:
        assert embedded.is_running()
        embedded.start()  # a no-op while running
        job_id = await client.enqueue(OK, queue=unique_queue)
        await wait_for_job_state(client.db, job_id, ("finished",))
    finally:
        await asyncio.to_thread(embedded.stop, 10)
    assert not embedded.is_running()

    embedded.start()  # a new fleet after a stop
    try:
        job_id = await client.enqueue(OK, queue=unique_queue)
        await wait_for_job_state(client.db, job_id, ("finished",))
    finally:
        await asyncio.to_thread(embedded.stop, 10)


async def test_stop_is_bounded_by_the_jobs_setting_not_the_task_queues(
    client, installed_schema, unique_queue
):
    """An embedded fleet's stop waits by JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS. It
    used to wait by the task queue's TASK_SHUTDOWN_TIMEOUT_SECONDS (5 s), a
    setting of another subsystem and shorter than most jobs: here that one is
    1 s and the job runs 2.5 s, so a stop it bounded would return with the job
    still running."""
    embedded = EmbeddedWorkers(
        _settings(unique_queue, workers=1), database_url=installed_schema
    )
    embedded.start()
    try:
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.SlowJob", seconds=2.5, queue=unique_queue
        )
        await wait_for_job_state(client.db, job_id, ("running",))
        with (
            override_setting("TASK_SHUTDOWN_TIMEOUT_SECONDS", 1),
            override_setting("JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS", 60.0),
        ):
            await asyncio.to_thread(embedded.stop)
        state = await client.db.query_val(
            "SELECT state FROM jorb WHERE id = $1", job_id
        )
        assert state == "finished", state
    finally:
        await asyncio.to_thread(embedded.stop, 10)


async def test_readiness_goes_false_when_the_workers_die(unique_queue):
    """Workers that cannot reach their database end; the probe says so."""
    embedded = EmbeddedWorkers(
        _settings(unique_queue, workers=1),
        database_url="postgresql://127.0.0.1:1/no_such_database",
    )
    embedded.start()
    try:
        await _until(
            lambda: not embedded.is_running(), "the dead fleet reads not running"
        )
    finally:
        await asyncio.to_thread(embedded.stop, 10)


async def test_install_wires_startup_readiness_and_shutdown(
    installed_schema, unique_queue
):
    app = HyperApp()
    app.mount_health(readiness_path=READINESS)
    embedded = EmbeddedWorkers(_settings(unique_queue), database_url=installed_schema)
    embedded.install(app)
    async with app.lifespan():
        assert embedded.is_running(), "the application's startup started it"

        def probe_readiness():
            return TestClient(app).get(READINESS)

        ready = await asyncio.to_thread(probe_readiness)
        checks = ready.json()["checks"]
        # The platform's rule: the queue's own name and its two halves.
        assert {
            unique_queue: "ok",
            f"{unique_queue}.workers": "ok",
            f"{unique_queue}.housekeeping": "ok",
        }.items() <= checks.items(), checks
    assert not embedded.is_running(), "the application's shutdown stopped it"


def test_a_command_only_setting_is_refused():
    with pytest.raises(EmbeddingRefused, match="WorkerSettings.sys_path"):
        EmbeddedWorkers(_settings("q", sys_path=("/srv/jobs",)))
    with pytest.raises(ValueError):
        EmbeddedWorkers(_settings("q", priority_ceiling=2**40))


def test_a_process_fleet_is_refused_by_name():
    """The application server owns its process: an embedded fleet (and so a
    JobQueue's) is threads, and asking for processes says where to get them."""
    with pytest.raises(
        EmbeddingRefused, match=r"WorkerSettings.isolation='processes'.*--isolation"
    ):
        EmbeddedWorkers(_settings("q", isolation="processes"))
    assert EmbeddedWorkers(_settings("q", isolation="threads")).settings.isolation == (
        "threads"
    )


async def test_an_idle_job_runs_on_an_idle_fleet_and_survives_its_failure(
    client, installed_schema, unique_queue
):
    ran: list[str] = []

    async def sweep() -> None:
        ran.append("sweep")

    async def broken() -> None:
        ran.append("broken")
        raise RuntimeError("housekeeping failed")

    embedded = EmbeddedWorkers(
        _settings(unique_queue, poll_interval_seconds=0.1),
        database_url=installed_schema,
    )
    embedded.on_idle("test.sweep", sweep, every_seconds=0.1)
    embedded.on_idle("test.broken", broken, every_seconds=0.1)
    embedded.start()
    try:
        await _until(lambda: ran.count("broken") >= 2, "the failing job ran twice")
        await _until(lambda: "sweep" in ran, "the sweep ran")
        assert embedded.is_running(), "a failing idle job stops no worker"
        job_id = await client.enqueue(OK, queue=unique_queue)
        await wait_for_job_state(client.db, job_id, ("finished",))
    finally:
        await asyncio.to_thread(embedded.stop, 10)


async def test_one_due_interval_runs_once_however_many_workers_ask():
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)
        await asyncio.sleep(0)

    idle = IdleJobs()
    idle.register("once", job, every_seconds=3600)
    idle._jobs["once"].due.next_monotonic = 0.0  # due now
    ran = await asyncio.gather(*(idle.run_due(f"w{i}") for i in range(16)))
    assert sum(ran) == 1 and calls == [1]


def test_an_idle_name_holds_one_job():
    async def a() -> None: ...

    async def b() -> None: ...

    idle = IdleJobs()
    idle.register("x", a, every_seconds=1)
    idle.register("x", a, every_seconds=1)  # the same job again: a no-op
    with pytest.raises(ValueError, match="already registered"):
        idle.register("x", b, every_seconds=1)
    with pytest.raises(ValueError):
        idle.register("y", a, every_seconds=0)


async def test_the_embedded_fleet_recovers_a_dead_workers_job(
    client, installed_schema, unique_queue
):
    """No monitor process: the fleet's idle workers run its sweeps, so a job
    a dead worker held is requeued and run here."""
    job_id = await client.enqueue(OK, queue=unique_queue)
    dead = await client.db.query_val(
        """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
           VALUES ('gone', 1, $1, now() - interval '1 hour') RETURNING id""",
        unique_queue,
    )
    await client.db.execute(
        """UPDATE jorb SET state = 'running', worker_id = $2, claimed_at = now()
            WHERE id = $1""",
        job_id,
        dead,
    )
    embedded = EmbeddedWorkers(
        _settings(unique_queue, poll_interval_seconds=0.1),
        database_url=installed_schema,
        monitor_interval_seconds=0.2,
    )
    embedded.start()
    try:
        await wait_for_job_state(client.db, job_id, ("finished",), timeout=30)
    finally:
        await asyncio.to_thread(embedded.stop, 10)


def test_an_embedded_fleet_sweeps_by_the_configured_liveness_grace(monkeypatch):
    """The embedded monitor acts on the deployment's liveness threshold
    (JOBS_LIVENESS_GRACE_SECONDS), the one `hyper jobs monitor`, the doctor
    and every reporting surface judge by -- not the default beside it."""
    monkeypatch.setenv("JOBS_LIVENESS_GRACE_SECONDS", "27")
    fleet = EmbeddedWorkers(WorkerSettings(queue="q"))
    assert fleet.monitor is not None
    assert fleet.monitor.liveness_grace_seconds == 27
    monkeypatch.delenv("JOBS_LIVENESS_GRACE_SECONDS")
    assert (
        EmbeddedWorkers(WorkerSettings(queue="q")).monitor.liveness_grace_seconds == 60
    )


def test_the_embedded_intervals_are_the_deployments(monkeypatch):
    """[monitor] monitor_interval_seconds and [scheduler]
    scheduler_interval_seconds say they set the embedded monitor's and
    scheduler's cadence too; an embedded fleet and a JobQueue read them
    (the variables here, as `hyper jobs monitor` / `scheduler` do), and a
    constructor argument still wins."""
    monkeypatch.setenv("JOBS_MONITOR_MONITOR_INTERVAL_SECONDS", "7.5")
    monkeypatch.setenv("JOBS_SCHEDULER_SCHEDULER_INTERVAL_SECONDS", "3.5")
    fleet = EmbeddedWorkers(WorkerSettings(queue="q"))
    assert fleet.monitor_interval_seconds == 7.5
    assert fleet.scheduler_interval_seconds == 3.5
    queue_fields = {f.name: f for f in dataclasses.fields(JobQueue)}
    assert queue_fields["monitor_interval_seconds"].default_factory() == 7.5
    assert queue_fields["scheduler_interval_seconds"].default_factory() == 3.5
    # The worker count is the deployment's [worker] workers too.
    monkeypatch.setenv("JOBS_WORKER_WORKERS", "3")
    assert queue_fields["workers"].default_factory() == 3
    monkeypatch.delenv("JOBS_WORKER_WORKERS")
    given = EmbeddedWorkers(
        WorkerSettings(queue="q"),
        monitor_interval_seconds=2.0,
        scheduler_interval_seconds=None,
    )
    assert (given.monitor_interval_seconds, given.scheduler_interval_seconds) == (
        2.0,
        None,
    )
    monkeypatch.delenv("JOBS_MONITOR_MONITOR_INTERVAL_SECONDS")
    monkeypatch.delenv("JOBS_SCHEDULER_SCHEDULER_INTERVAL_SECONDS")
    fleet = EmbeddedWorkers(WorkerSettings(queue="q"))
    assert (fleet.monitor_interval_seconds, fleet.scheduler_interval_seconds) == (
        DEFAULT_MONITOR_INTERVAL_SECONDS,
        DEFAULT_SCHEDULER_INTERVAL_SECONDS,
    )


def test_a_grace_the_heartbeat_cannot_cover_is_refused():
    """A 90 s heartbeat judged by a 60 s grace makes the fleet's own
    in-process monitor read its live workers as dead between beats and take
    their running jobs: refused where both numbers are known."""
    with pytest.raises(EmbeddingRefused, match="heartbeat_interval_seconds"):
        EmbeddedWorkers(
            WorkerSettings(queue=("q",), heartbeat_interval_seconds=90.0),
            monitor=MonitorPolicy(liveness_grace_seconds=60.0),
        )
    # exactly two beats is enough; no in-process monitor, nothing to judge
    EmbeddedWorkers(
        WorkerSettings(queue=("q",), heartbeat_interval_seconds=30.0),
        monitor=MonitorPolicy(liveness_grace_seconds=60.0),
    )
    EmbeddedWorkers(
        WorkerSettings(queue=("q",), heartbeat_interval_seconds=90.0), monitor=None
    )
