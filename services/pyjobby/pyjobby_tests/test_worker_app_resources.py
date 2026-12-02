"""``hyper jobs worker --app``: a standalone fleet injects the application's
providers.

What was missing: the resources a task's parameters are injected from were
declared on an embedded ``JobQueue`` (``queue.provide``) or the application
(``app.provide``), and only an embedded queue's workers had them -- the
``hyper jobs worker`` fleet had none, so a job needing a resource could run
only inside the application that declared it.

What this proves:

- ``JobQueue.install`` records what the queue declared with the application's
  providers (``DeclaredResources``), so a worker reads it from the app;
- ``hyper jobs worker --app module:variable`` builds the providers of the
  installed queue it serves once, before any job runs: a job whose task takes
  the resource returns what the factory built, and the factory's teardown ran
  by the time the command returned;
- two served queues providing one type two ways are refused by name
  (``ResourceConflict``), one provider shared is not;
- the plan carries ``app`` to a process-isolated worker (``MemberSpec`` round
  trip), which builds its own.

Fleet runs are synchronous tests: ``Fleet.run`` installs the process's signal
handlers, which only the main thread may do.

Measured peak RSS: ~240 MB (one fleet of one worker, a handful of rows).
"""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path

import pytest
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.fleet import MemberSpec, WorkerPlan, fleet_pool_size
from hyperdjango.jobs.procs import write_config_toml
from hyperdjango.jobs.resources import (
    JobResources,
    ResourceConflict,
    declared_resources,
)
from hyperdjango.procsignal import signal_this_process
from hyperdjango.threadstart import platform_thread

from pyjobby_tests import worker_app_resources as fixture
from pyjobby_tests.utils.cli import jobs_cli

APP = "pyjobby_tests.worker_app_resources:app"


def test_install_records_what_the_queue_declared() -> None:
    declared = declared_resources(fixture.app).by_queue
    assert fixture.QUEUE in declared
    assert declared[fixture.QUEUE].provided() == (fixture.Counter,)


def test_two_queues_providing_a_type_two_ways_are_refused_by_name() -> None:
    one, other, same = JobResources(), JobResources(), JobResources()
    one.provide(fixture.Counter, fixture.counter)
    other.provide(fixture.Counter, fixture.Counter(1))
    same.provide(fixture.Counter, fixture.counter)
    with pytest.raises(ResourceConflict, match="'q1'.*'q2'"):
        JobResources.combined({"q1": one, "q2": other}, None)
    shared = JobResources.combined({"q1": one, "q3": same}, None)
    assert shared.provided() == (fixture.Counter,)


def test_the_plan_carries_the_app_to_a_worker_process() -> None:
    plan = WorkerPlan(
        database_url="postgresql://x/y",
        capabilities=(),
        priority_ceiling=1000,
        app_version=None,
        max_attempts=3,
        default_timeout_seconds=60,
        poll_interval_seconds=1.0,
        heartbeat_interval_seconds=1.0,
        job_threads=2,
        reload_jobs=False,
        job_packages=("pyjobby_tests",),
        pool_max_size=fleet_pool_size(1),
        app=APP,
    )
    spec = MemberSpec(plan=plan, queue=fixture.QUEUE, index=0, sys_path=("/x",))
    frame = spec.encode()
    assert MemberSpec.decode(frame[4:]) == spec
    assert MemberSpec.decode(frame[4:]).plan.app == APP


def _job_state(database_url: str, job_id: int) -> tuple[str, int | None]:
    async def read() -> tuple[str, int | None]:
        database = await pjdb.open_database(database_url, min_size=1, max_size=2)
        try:
            row = await database.query_one(
                "SELECT state, result FROM jorb WHERE id = $1", job_id
            )
            return row["state"], row["result"]
        finally:
            await database.disconnect()

    return asyncio.run(read())


def _enqueue(database_url: str) -> int:
    async def write() -> int:
        database = await pjdb.open_database(database_url, min_size=1, max_size=2)
        try:
            job_id: int = await database.query_val(
                "INSERT INTO jorb (job_name, kwargs, queue) "
                "VALUES ('wr_count', '{\"step\": 1}', $1) RETURNING id",
                fixture.QUEUE,
            )
            return job_id
        finally:
            await database.disconnect()

    return asyncio.run(write())


def test_the_worker_injects_the_apps_providers(
    database_url: str, tmp_path: Path
) -> None:
    fixture.LIFECYCLE.events.clear()
    job_id = _enqueue(database_url)
    config = write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))
    terminal = ("finished", "failed", "dead_lettered", "cancelled")

    async def watch() -> None:
        database = await pjdb.open_database(database_url, min_size=1, max_size=1)
        try:
            while (
                await database.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
                not in terminal
            ):
                await asyncio.sleep(0.05)
        finally:
            await database.disconnect()

    def stop_when_done() -> None:
        # The fleet's own SIGTERM handler ends the run once the job is
        # terminal; the state is read, never waited on a clock.
        asyncio.run(watch())
        signal_this_process(signal.SIGTERM)

    watcher = platform_thread(stop_when_done, name="wr-stop", daemon=True)
    watcher.start()
    result = jobs_cli(
        [
            "worker",
            "--config",
            str(config),
            "--database",
            database_url,
            "--queue",
            fixture.QUEUE,
            "--app",
            APP,
            "--poll-interval-seconds",
            "0.1",
        ]
    )
    watcher.join()
    assert result.exit_code == 0, result.stderr
    state, value = _job_state(database_url, job_id)
    assert (state, value) == ("finished", 42), (state, value)
    assert fixture.LIFECYCLE.events == ["built", "closed"], fixture.LIFECYCLE.events


def test_an_app_that_is_not_one_is_refused_before_any_worker(
    database_url: str, tmp_path: Path
) -> None:
    config = write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))
    for app in (
        "pyjobby_tests.worker_app_resources:QUEUE",
        "pyjobby_tests.no_such_module:app",
    ):
        result = jobs_cli(
            [
                "worker",
                "--config",
                str(config),
                "--database",
                database_url,
                "--queue",
                fixture.QUEUE,
                "--app",
                app,
            ]
        )
        assert result.exit_code == 2, (app, result.exit_code, result.stderr)
