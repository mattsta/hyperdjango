"""``hyper jobs worker`` runs its workers as threads of one process.

The fleet (``hyperdjango/jobs/fleet.py``) is driven IN-PROCESS here, through the same
command an operator types, so the stop signal, the exit code and what each
worker is built with are observed on the real objects:

- a stop that lands while the fleet is still starting starts no further
  worker and stops every one already started, and the fleet exits 0;
- a worker whose loop crashes makes the exit code 1, is named, and is
  counted (``hyperdjango_jobs_fleet_worker_deaths_total``);
- the fleet's plan reaches every worker: the priority ceiling, ONE shared
  job-class resolver, DB threads per worker, one pool size for all;
- ``Worker.request_stop`` from another thread wakes a parked worker, which
  a stop that only set the flag would leave asleep until its next poll;
- ``--reload`` re-imports a changed job module once however many worker
  threads see the change.

Fleet runs are synchronous tests: ``Fleet.run`` installs the process's
signal handlers, which only the main thread may do.
"""

from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
import tomllib
from pathlib import Path

import pytest
from hyperdjango import telemetry
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.config import DEFAULT_WORKERS
from hyperdjango.jobs.enqueue_rules import check_priority_range, validate_priority
from hyperdjango.jobs.fleet import (
    DB_THREADS_PER_WORKER,
    RESTART_BACKOFF_MAX,
    Fleet,
    MemberSpec,
    MemberSpecError,
    ProcessExit,
    ProcessFleet,
    ProcessFleetOutcome,
    WorkerPlan,
    fleet_pool_size,
    restart_delay,
)
from hyperdjango.jobs.metrics import FLEET_DIED_THREAD, FLEET_WORKER_DEATHS
from hyperdjango.jobs.pj import JobClassResolver, Worker
from hyperdjango.jobs.procs import write_config_toml
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.testkit import event_wait_ceiling
from hyperdjango.threadstart import platform_thread

from pyjobby_tests.utils.cli import jobs_cli
from pyjobby_tests.utils.logs import captured_log


@pytest.fixture
def launch(database_url: str, tmp_path: Path, unique_queue: str) -> list[str]:
    """``hyper jobs worker`` arguments for this file's database and a
    queue of this test's own."""
    config = write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))
    return [
        "worker",
        "--config",
        str(config),
        "--database",
        database_url,
        "--queue",
        unique_queue,
    ]


def registry(database_url: str, queue: str) -> list[dict[str, object]]:
    """The queue's jorb_worker rows, read on a session of their own."""

    async def read() -> list[dict[str, object]]:
        database = await pjdb.open_database(database_url, min_size=1, max_size=2)
        try:
            return await database.query(
                "SELECT id, pid, shutdown_at FROM jorb_worker WHERE queue = $1",
                queue,
            )
        finally:
            await database.disconnect()

    return asyncio.run(read())


class TestStop:
    def test_a_stop_mid_launch_stops_every_started_worker_and_no_more(
        self, launch, monkeypatch, database_url, unique_queue
    ):
        """The SIGTERM handler is the fleet's from before the first worker:
        delivered after the second one started (at the launch stagger), it
        starts no third, stops both -- real workers, parked on a 1-hour poll,
        so only the stop's wakeup can end them -- and the fleet exits 0."""
        staggers = 0
        real_sleep = time.sleep

        def stagger(seconds: float) -> None:
            nonlocal staggers
            staggers += 1
            if staggers == 2:
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler), "the fleet's handler must be installed"
                handler(signal.SIGTERM, None)
            real_sleep(seconds)

        monkeypatch.setattr("hyperdjango.jobs.fleet.time.sleep", stagger)
        original = signal.getsignal(signal.SIGTERM)
        with captured_log("INFO") as logged:
            result = jobs_cli(
                [*launch, "--workers", "6", "--poll-interval-seconds", "3600"]
            )
        assert signal.getsignal(signal.SIGTERM) == original, (
            "the fleet restores the handlers it replaced"
        )

        assert result.exit_code == 0, (result.stderr, logged)
        assert any("starting no more" in line for line in logged), logged
        rows = registry(database_url, unique_queue)
        # a worker stopped before it registered leaves no row; every row
        # there is has deregistered
        assert len(rows) <= 2, rows
        assert all(r["shutdown_at"] is not None for r in rows), rows

    def test_a_crashed_worker_makes_the_exit_code_1_and_is_named(
        self, launch, monkeypatch
    ):
        async def run(system: Worker) -> None:
            if system.fleet_index == 1:
                raise RuntimeError("boom")

        monkeypatch.setattr(Worker, "run", run)
        was_enabled = telemetry.is_enabled()
        telemetry.enable()
        try:
            deaths_before = FLEET_WORKER_DEATHS.value(FLEET_DIED_THREAD) or 0
            with captured_log("INFO") as logged:
                result = jobs_cli([*launch, "--workers", "3"])
            deaths = (FLEET_WORKER_DEATHS.value(FLEET_DIED_THREAD) or 0) - deaths_before
        finally:
            if not was_enabled:
                telemetry.disable()

        assert result.exit_code == 1, logged
        failed = [line for line in logged if "worker(s) failed" in line]
        assert len(failed) == 1, logged
        assert "1 of 3 worker(s) failed: worker 1 on queue" in failed[0], failed
        assert "RuntimeError('boom')" in failed[0], failed
        # a worker death is a series an alert reads, not only a log line
        assert deaths == 1

    def test_workers_that_end_cleanly_exit_0(self, launch, monkeypatch):
        async def run(system: Worker) -> None:
            return None

        monkeypatch.setattr(Worker, "run", run)
        assert jobs_cli([*launch, "--workers", "2"]).exit_code == 0

    def test_run_refuses_any_thread_but_the_main_one(self, database_url):
        fleet = Fleet(plan=_plan(database_url), queues=("q",), workers_per_queue=1)
        raised: list[BaseException] = []

        def off_main() -> None:
            try:
                fleet.run()
            except RuntimeError as e:
                raised.append(e)

        thread = platform_thread(off_main, name="off-main")
        thread.start()
        thread.join()
        assert raised and "main thread" in str(raised[0])
        assert fleet.members == []


class TestPlanReachesEveryWorker:
    def _built(self, launch, monkeypatch, *args: str) -> list[Worker]:
        built: list[Worker] = []
        lock = threading.Lock()

        async def run(system: Worker) -> None:
            with lock:
                built.append(system)

        monkeypatch.setattr(Worker, "run", run)
        result = jobs_cli([*launch, *args])
        assert result.exit_code == 0, result.stderr
        return sorted(built, key=lambda s: s.fleet_index)

    def test_one_resolver_one_pool_size_an_executor_each(self, launch, monkeypatch):
        systems = self._built(launch, monkeypatch, "--workers", "3")

        assert [s.fleet_index for s in systems] == [0, 1, 2]
        assert len({id(s.resolver) for s in systems}) == 1
        assert systems[0].resolver is not None
        assert len({id(s.db_offloader) for s in systems}) == 3
        assert all(s.db_offloader is not None for s in systems)
        assert {s.pool_max_size for s in systems} == {fleet_pool_size(3)}

    def test_workers_are_per_queue(self, launch, monkeypatch):
        systems = self._built(launch, monkeypatch, "--queue", "other", "--workers", "2")
        assert sorted(s.qname for s in systems).count("other") == 2
        assert len(systems) == 4
        assert {s.pool_max_size for s in systems} == {fleet_pool_size(4)}

    def test_the_ceiling_flag_reaches_every_worker(self, launch, monkeypatch):
        systems = self._built(
            launch, monkeypatch, "--workers", "2", "--priority-ceiling", "250"
        )
        assert [s.priority_ceiling for s in systems] == [250, 250]

    def test_a_configured_ceiling_of_zero_reaches_every_worker(
        self, database_url, tmp_path, unique_queue, monkeypatch
    ):
        """`priority_ceiling = 0` is the one value that reads as "unset" to `or`."""
        config = write_config_toml(
            tmp_path / "zero.toml", priority_ceiling=0, job_packages=("pyjobby_tests",)
        )
        launch = [
            "worker",
            "--config",
            str(config),
            "--database",
            database_url,
            "--queue",
            unique_queue,
        ]
        systems = self._built(launch, monkeypatch, "--workers", "2")
        assert [s.priority_ceiling for s in systems] == [0, 0]


class TestPriorityRange:
    """A priority and a ceiling are PostgreSQL integers (jorb.priority,
    jorb_claim's p_priority_ceiling): one outside the range is refused where it is
    written, not by the database later."""

    def test_an_out_of_range_ceiling_flag_starts_no_worker(self, launch, monkeypatch):
        started: list[int] = []

        async def run(system: Worker) -> None:
            started.append(system.fleet_index)

        monkeypatch.setattr(Worker, "run", run)
        with captured_log("INFO") as logged:
            result = jobs_cli([*launch, "--priority-ceiling", str(2**31)])
        assert result.exit_code == 2, logged
        assert started == []
        assert any(
            "--priority-ceiling 2147483648 is outside" in line for line in logged
        ), logged

    @pytest.mark.parametrize("value", [2**31, -(2**31) - 1])
    def test_priorities_and_client_ceilings_share_the_rule(self, value):
        with pytest.raises(ValueError, match="outside the range a priority may take"):
            check_priority_range(value, "priority")
        with pytest.raises(ValueError, match="outside the range"):
            validate_priority(value, ceiling=2**31 - 1)
        assert check_priority_range(2**31 - 1, "priority") == 2**31 - 1


class TestWorkerSettingsFromTheFile:
    """The worker's settings are jobs.toml's [worker] table
    (WorkerSettings), the JOBS_WORKER_* variables and the flags."""

    def _built(self, config: Path, database_url: str, monkeypatch, *args: str):
        built: list[Worker] = []
        lock = threading.Lock()

        async def run(system: Worker) -> None:
            with lock:
                built.append(system)

        monkeypatch.setattr(Worker, "run", run)
        result = jobs_cli(
            ["-c", str(config), "--database", database_url, "worker", *args]
        )
        assert result.exit_code == 0, result.output
        return sorted(built, key=lambda s: s.fleet_index)

    def test_the_worker_table_reaches_every_worker(
        self, tmp_path, database_url, unique_queue, monkeypatch
    ):
        config = tmp_path / "jobs.toml"
        config.write_text(
            f'[worker]\nqueue = ["{unique_queue}"]\nworkers = 3\n'
            "poll_interval_seconds = 0.75\njob_threads = 2\n"
        )
        systems = self._built(config, database_url, monkeypatch)
        assert [s.qname for s in systems] == [unique_queue] * 3
        assert {s.poll_interval_seconds for s in systems} == {0.75}
        assert {s.job_threads for s in systems} == {2}

    def test_a_flag_overrides_the_table(
        self, tmp_path, database_url, unique_queue, monkeypatch
    ):
        config = tmp_path / "jobs.toml"
        config.write_text(f'[worker]\nqueue = ["{unique_queue}"]\nworkers = 3\n')
        systems = self._built(config, database_url, monkeypatch, "--workers", "1")
        assert len(systems) == 1

    def test_the_count_has_no_second_deployment_wide_spelling(
        self, tmp_path, monkeypatch
    ):
        """[worker] workers (JOBS_WORKER_WORKERS, --workers) is the count; the
        platform setting JOBS_WORKERS that also set it is gone, so its bare
        variable names no jobs.toml key and is refused by name."""
        config = tmp_path / "jobs.toml"
        config.write_text("[worker]\n")
        monkeypatch.setenv("JOBS_WORKERS", "3")
        result = jobs_cli(["-c", str(config), "worker", "--print-config"])
        assert result.exit_code == 2
        assert "JOBS_WORKERS" in result.output

    def test_print_config_shows_what_a_run_would_use(self, tmp_path):
        config = tmp_path / "jobs.toml"
        config.write_text("[worker]\nworkers = 6\n")
        result = jobs_cli(
            [
                "-c",
                str(config),
                "worker",
                "--poll-interval-seconds",
                "2",
                "--print-config",
            ]
        )
        assert result.exit_code == 0, result.output
        printed = tomllib.loads(result.stdout)["worker"]
        assert printed["workers"] == 6 and printed["poll_interval_seconds"] == 2.0

    def test_print_config_names_each_source_and_what_unset_keys_resolve_to(
        self, tmp_path, monkeypatch
    ):
        """It used to print ``# workers is unset``, ``# priority_ceiling is unset``
        and ``# app_version is unset`` for a run that would use its defaults,
        the deployment's priority_ceiling and its app_version -- and no
        top-level key, no database, no source. A key that stays unset (``app``:
        no application, so no resources) says why."""
        config = tmp_path / "jobs.toml"
        config.write_text(
            'priority_ceiling = 700\napp_version = "v9"\n[worker]\njob_threads = 3\n'
        )
        monkeypatch.setenv("JOBS_WORKER_POLL_INTERVAL_SECONDS", "1.5")
        result = jobs_cli(
            [
                "-c",
                str(config),
                "worker",
                "--heartbeat-interval-seconds",
                "7",
                "--print-config",
            ]
        )
        assert result.exit_code == 0, result.output
        out = result.stdout
        printed = tomllib.loads(out)
        assert (printed["priority_ceiling"], printed["app_version"]) == (700, "v9")
        worker = printed["worker"]
        assert worker["workers"] == DEFAULT_WORKERS
        assert f"workers = {DEFAULT_WORKERS}  # default" in out
        assert (worker["priority_ceiling"], worker["app_version"]) == (700, "v9")
        assert f"priority_ceiling = 700  # {config}" in out
        assert "liveness_grace_seconds = 60.0  # default" in out
        assert f"job_threads = 3  # {config} [worker]" in out
        assert "poll_interval_seconds = 1.5  # JOBS_WORKER_POLL_INTERVAL_SECONDS" in out
        assert "heartbeat_interval_seconds = 7.0  # --heartbeat-interval-seconds" in out
        assert "# unset: the deployment's priority_ceiling" in out
        unset = [line for line in out.splitlines() if " is unset" in line]
        assert unset == [
            "# app is unset: no application: these workers provide no resources, "
            "and a job whose task needs one is dead-lettered at claim, naming it"
        ], unset
        assert "# jobs database: " in out

    def test_print_config_is_listed_in_the_help(self):
        result = jobs_cli(["worker", "--help"])
        assert result.exit_code == 0 and "  --print-config  " in result.stdout

    def test_job_packages_come_from_file_env_and_flags(self, tmp_path, monkeypatch):
        """The packages job classes may be imported from: [worker] jobs, then
        JOBS_WORKER_JOBS, then a repeated --jobs."""
        config = tmp_path / "jobs.toml"
        config.write_text('[worker]\njobs = ["from_file"]\n')

        def printed(*extra: str) -> list[str]:
            result = jobs_cli(["-c", str(config), "worker", *extra, "--print-config"])
            assert result.exit_code == 0, result.output
            return tomllib.loads(result.stdout)["worker"]["jobs"]

        assert printed() == ["from_file"]
        monkeypatch.setenv("JOBS_WORKER_JOBS", '["from_env"]')
        assert printed() == ["from_env"]
        assert printed("--jobs", "a", "--jobs", "b.c") == ["a", "b.c"]

    def test_a_typo_in_the_table_is_refused_by_name(self, tmp_path):
        config = tmp_path / "jobs.toml"
        config.write_text("[worker]\nworkerz = 6\n")
        result = jobs_cli(["-c", str(config), "worker"])
        assert result.exit_code == 2
        assert "workerz" in result.output


class TestIsolation:
    """``[worker] isolation``: threads (the default) or a process per worker.
    The real processes are driven in ops/test_process_isolation.py; here,
    what selects it, what the command builds from it, and the supervisor's
    readiness and stop on real worker processes."""

    def _printed(self, config: Path, *extra: str) -> str:
        result = jobs_cli(["-c", str(config), "worker", *extra, "--print-config"])
        assert result.exit_code == 0, result.output
        return tomllib.loads(result.stdout)["worker"]["isolation"]

    def test_file_env_and_flag_select_it_threads_by_default(
        self, tmp_path, monkeypatch
    ):
        config = tmp_path / "jobs.toml"
        config.write_text("[worker]\njob_threads = 1\n")
        assert self._printed(config) == "threads"
        config.write_text('[worker]\nisolation = "processes"\n')
        assert self._printed(config) == "processes"
        assert self._printed(config, "--isolation", "threads") == "threads"
        monkeypatch.setenv("JOBS_WORKER_ISOLATION", "threads")
        assert self._printed(config) == "threads"
        assert self._printed(config, "--isolation", "processes") == "processes"

    @pytest.mark.parametrize(
        ("table", "env", "flag", "named"),
        [
            ('isolation = "fork"', None, (), "`isolation` is one of"),
            ("", "fork", (), "JOBS_WORKER_ISOLATION is one of"),
            ("", None, ("--isolation", "fork"), "--isolation"),
        ],
    )
    def test_anything_else_is_refused_by_name(
        self, tmp_path, monkeypatch, table, env, flag, named
    ):
        config = tmp_path / "jobs.toml"
        config.write_text(f"[worker]\n{table}\n")
        if env is not None:
            monkeypatch.setenv("JOBS_WORKER_ISOLATION", env)
        result = jobs_cli(["-c", str(config), "worker", *flag, "--print-config"])
        assert result.exit_code == 2, result.output
        assert named in result.output and "fork" in result.output, result.output

    def test_the_command_runs_a_process_fleet_each_with_a_pool_of_one(
        self, launch, monkeypatch
    ):
        ran: list[ProcessFleet] = []

        def run(fleet: ProcessFleet) -> ProcessFleetOutcome:
            ran.append(fleet)
            return ProcessFleetOutcome(
                planned=fleet.planned, started=0, deaths=(), failed=()
            )

        monkeypatch.setattr(ProcessFleet, "run", run)
        result = jobs_cli([*launch, "--queue", "other", "--workers", "3", *PROCESSES])
        assert result.exit_code == 0, result.output
        [fleet] = ran
        assert fleet.planned == 6
        assert fleet.plan.pool_max_size == fleet_pool_size(1)

    def test_a_failed_last_exit_is_exit_code_1_a_restarted_death_is_not(self):
        died = ProcessExit(index=0, queue="q", pid=1, returncode=13)
        stopped = ProcessExit(index=0, queue="q", pid=2, returncode=-signal.SIGTERM)
        assert stopped.clean and not died.clean
        assert died.describe == "exit 13" and stopped.describe == "signal SIGTERM"
        outcome = ProcessFleetOutcome(planned=1, started=1, deaths=(died,), failed=())
        assert outcome.exit_code == 0
        failed = ProcessFleetOutcome(
            planned=1, started=1, deaths=(died,), failed=(died,)
        )
        assert failed.exit_code == 1

    def test_restarts_back_off_doubling_to_the_cap(self):
        assert [restart_delay(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]
        assert restart_delay(10_000) == RESTART_BACKOFF_MAX

    def test_the_member_spec_round_trips_exactly(self, database_url):
        spec = MemberSpec(
            plan=_plan(database_url), queue="q", index=7, sys_path=("/a", "b")
        )
        frame = spec.encode()
        assert MemberSpec.decode(frame[4:]) == spec
        # a value of another type than the plan declares is refused, not cast
        doc = fast_json_loads(frame[4:].decode())
        assert doc["plan"]["priority_ceiling"] == 1000
        doc["plan"]["priority_ceiling"] = "1000"
        tampered = fast_json_dumps(doc)
        with pytest.raises(MemberSpecError, match="priority_ceiling"):
            MemberSpec.decode(tampered)

    def test_a_running_fleet_is_ready_and_stops_on_request(
        self, database_url, unique_queue
    ):
        """Real worker processes: readiness while every one lives, each
        registered under its own pid, and a request_stop from another thread
        drains them; the fleet then exits 0 and is no longer ready."""
        fleet = ProcessFleet(
            plan=_plan(database_url), queues=(unique_queue,), workers_per_queue=2
        )
        seen: list[list[dict[str, object]]] = []

        def stop_when_ready() -> None:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                rows = [
                    r
                    for r in registry(database_url, unique_queue)
                    if r["shutdown_at"] is None
                ]
                if fleet.is_running() and len(rows) == 2:
                    seen.append(rows)
                    break
                time.sleep(0.1)
            fleet.request_stop()

        stopper = platform_thread(stop_when_ready, name="stopper")
        stopper.start()
        outcome = fleet.run()
        stopper.join()

        assert seen, "the fleet never became ready with two registered workers"
        pids = {r["pid"] for r in seen[0]}
        assert len(pids) == 2 and os.getpid() not in pids, pids
        assert outcome.exit_code == 0 and outcome.deaths == ()
        assert not fleet.is_running()
        rows = registry(database_url, unique_queue)
        assert rows and all(r["shutdown_at"] is not None for r in rows), rows


PROCESSES = ("--isolation", "processes")


def test_fleet_pool_size_covers_every_workers_threads_and_caps():
    assert fleet_pool_size(1) == DB_THREADS_PER_WORKER + 8
    assert fleet_pool_size(24) == 24 * DB_THREADS_PER_WORKER + 8
    assert fleet_pool_size(10_000) == 1024


async def test_request_stop_from_another_thread_wakes_a_parked_worker(
    database_url, worker_params
):
    """Parked on a one-hour poll, the worker can only end because the stop
    woke it; the timeout is a backstop for the failure, not a measurement."""
    system = Worker(
        database_url=database_url, **{**worker_params, "poll_interval_seconds": 3600}
    )
    task = asyncio.create_task(system.run())
    while not system._idle:  # parked: registered, nothing to claim
        await asyncio.sleep(0.02)
    stopper = platform_thread(system.request_stop, name="stopper")
    stopper.start()
    stopper.join()
    await asyncio.wait_for(task, timeout=event_wait_ceiling(share=0.5))
    assert system.stop is True


def test_reload_reimports_a_changed_module_once_across_threads(tmp_path, monkeypatch):
    """Eight worker threads see one edit: the shared resolver re-imports the
    module once, and every thread gets the class from the new module."""
    module = tmp_path / "p4_reload_mod.py"
    module.write_text(
        "from hyperdjango.jobs.pj import Job\n\nclass J(Job):\n    VERSION = 1\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    resolver = JobClassResolver(reload_jobs=True, packages=("p4_reload_mod",))
    assert resolver.resolve("p4_reload_mod.J").VERSION == 1

    module.write_text(
        "from hyperdjango.jobs.pj import Job\n\nclass J(Job):\n    VERSION = 2\n"
    )
    stamp = resolver.mtimes["p4_reload_mod.J"] + 10
    os.utime(module, (stamp, stamp))
    seen: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def resolve() -> None:
        start.wait()
        version = resolver.resolve("p4_reload_mod.J").VERSION
        with lock:
            seen.append(version)

    with captured_log("INFO") as logged:
        threads = [platform_thread(resolve, name=f"resolve-{i}") for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert seen == [2] * 8
    reloads = [line for line in logged if "Reloading changed job module" in line]
    assert len(reloads) == 1, reloads


def _plan(database_url: str) -> WorkerPlan:
    return WorkerPlan(
        database_url=database_url,
        capabilities=("test",),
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
    )
