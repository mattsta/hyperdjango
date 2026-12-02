"""A jobs database apart from the application's.

``hyperdjango.jobs.db.jobs_database_url`` is the one answer to "where are the
job tables": a command's ``--database``, else the platform setting
``JOB_ENGINE_DATABASE_URL`` (``HYPER_JOB_ENGINE_DATABASE_URL``), else the platform's own
database. No config file names it -- an application's queues never read one.
Every ``hyper jobs`` command resolves through it, and so do
``JobClient.create()`` / ``.from_config()``, an embedded ``JobQueue`` (handed
the application's database), ``EmbeddedWorkers``, the front (its job reads;
its accounts stay on the application's database) and the platform doctor's
``jobs`` checks (``hyper doctor --category jobs``, unless the run names a
database).

Each command test points the PLATFORM's database somewhere nothing listens,
so a command that succeeds proves it ran on the jobs database.

Measured peak RSS: 210 MB (one Database per command, a row per test).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import pytest
from hyperdjango.conf import (
    clear_settings_cache,
    resolve_database_url,
)
from hyperdjango.database import Database, get_db
from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorReport,
    run_doctor,
)
from hyperdjango.jobs import db, schema
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.commandline import JobsOptions
from hyperdjango.jobs.config import ConfigError, WorkerSettings, load_jobs_config
from hyperdjango.jobs.doctor import run_database_url
from hyperdjango.jobs.embed import EmbeddedWorkers
from hyperdjango.jobs.front import FrontPart, FrontSettings
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.servers import build_server
from hyperdjango.testing import TestClient
from hyperdjango.testkit import override_setting

from .conftest import reserved_unused_port, wait_for_job_state
from .utils.cli import run_cli

OK = "pyjobby_tests.dxe_jobs.OkJob"


def nowhere(port: int) -> str:
    return f"postgresql://nobody@127.0.0.1:{port}/none"


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "jobs.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


class TestResolution:
    def test_an_explicit_url_wins(self):
        with override_setting("JOB_ENGINE_DATABASE_URL", "postgresql://h/setting"):
            assert db.jobs_database_url("postgresql://h/flag") == "postgresql://h/flag"

    def test_the_setting_wins_over_the_platforms_database(self):
        with override_setting("JOB_ENGINE_DATABASE_URL", "postgresql://h/setting"):
            assert db.jobs_database_url() == "postgresql://h/setting"

    def test_unset_it_is_the_platforms_database(self):
        with override_setting("JOB_ENGINE_DATABASE_URL", ""):
            assert db.jobs_database_url() == resolve_database_url()

    def test_the_options_read_the_setting_and_the_flag(self, tmp_path: Path):
        path = write(tmp_path, "priority_ceiling = 900\n")
        with override_setting("JOB_ENGINE_DATABASE_URL", "postgresql://h/setting"):
            options = JobsOptions(config=path)
            assert options.jobs_database_url() == "postgresql://h/setting"
            flagged = JobsOptions(config=path, database="postgresql://h/flag")
            assert flagged.jobs_database_url() == "postgresql://h/flag"

    def test_a_config_file_cannot_name_the_database(self, tmp_path: Path):
        path = write(tmp_path, 'database_url = "postgresql://h/file"\n')
        with pytest.raises(ConfigError, match="database_url"):
            JobsOptions(config=path).jobs_database_url()


class TestOneDatabaseFromOneEnvironment:
    """The split this guards against: a variable that moved the ``hyper
    jobs`` commands (they read a config file and its environment overrides)
    but not an application's ``JobQueue`` (it reads only the platform
    setting) ran one deployment's two halves on two databases. Every
    surface reads ``JOB_ENGINE_DATABASE_URL`` through ``get_setting``, so one
    environment gives one answer.

    One namespace per thing: a platform setting's environment variable is
    ``HYPER_<NAME>`` (``HYPER_JOB_ENGINE_DATABASE_URL``), and ``JOBS_*`` is
    jobs.toml's overrides alone -- no setting is named ``JOBS_...``, so the
    two can never be confused for each other."""

    @pytest.fixture
    def environment(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.chdir(tmp_path)  # no ./jobs.toml
        yield monkeypatch
        clear_settings_cache()

    def test_the_command_and_the_queue_agree(self, environment: pytest.MonkeyPatch):
        environment.setenv(
            "HYPER_JOB_ENGINE_DATABASE_URL", "postgresql://h/jobs-from-the-environment"
        )
        clear_settings_cache()
        app_db = Database(resolve_database_url())
        command = JobsOptions().jobs_database_url()
        queue = JobQueue(app_db, name="jobsdb.agree").db.url
        doctor = run_database_url(
            DoctorContext(database_url=app_db.url, database_url_explicit=False)
        )
        assert command == queue == doctor == "postgresql://h/jobs-from-the-environment"

    @pytest.mark.parametrize(
        "setting",
        [
            "JOB_ENGINE_DATABASE_URL",
            "JOB_ENGINE_LOG_LEVEL",
            "JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS",
        ],
    )
    def test_a_jobs_variable_is_never_a_platform_setting(
        self, environment: pytest.MonkeyPatch, setting: str
    ):
        """``JOBS_*`` is jobs.toml's namespace alone: the setting's name moved
        to the JOBS_ prefix (``JOBS_DATABASE_URL``) is no key of the file, so
        every surface that reads the deployment refuses it -- naming the
        platform setting's spelling -- and nothing reads it as the setting."""
        variable = "JOBS_" + setting.removeprefix("JOB_ENGINE_")
        environment.setenv(variable, "3")
        clear_settings_cache()
        app_db = Database(resolve_database_url())
        refused = f"{variable} is set .* names no jobs.toml key.*HYPER_JOB_ENGINE_"
        # a command reads its deployment first: the file's loader refuses it
        with pytest.raises(ConfigError, match=refused):
            JobsOptions().jobs_database_url()
        with pytest.raises(ConfigError, match=refused):
            load_jobs_config(None)
        # an application's queue reads the deployment's configuration for its
        # count and housekeeping (./jobs.toml under the JOBS_* environment)
        with pytest.raises(ConfigError, match=refused):
            JobQueue(app_db, name="jobsdb.bare")
        # the jobs database is the setting's alone: the variable moves nothing
        assert db.jobs_database_url() == resolve_database_url()
        assert (
            run_database_url(
                DoctorContext(database_url=app_db.url, database_url_explicit=False)
            )
            == resolve_database_url()
        )

    def test_a_jobs_variable_that_names_no_key_is_refused(
        self, environment: pytest.MonkeyPatch
    ):
        environment.setenv("JOBS_PRIORITY_CEILNG", "900")  # a typo
        with pytest.raises(
            ConfigError, match="JOBS_PRIORITY_CEILNG.*names no jobs.toml key"
        ):
            load_jobs_config(None)
        environment.delenv("JOBS_PRIORITY_CEILNG")
        environment.setenv("JOBS_PRIORITY_CEILING", "900")  # a key's override
        assert load_jobs_config(None).priority_ceiling == 900
        environment.setenv("JOBS_WORKER_POLL_INTERVAL_SECONDS", "2.5")  # [worker]
        assert load_jobs_config(None).worker.poll_interval_seconds == 2.5


class TestCommands:
    async def test_the_setting_moves_every_command_off_the_platforms_database(
        self, database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)  # no ./jobs.toml
        with (
            reserved_unused_port() as port,
            override_setting("DATABASE_URL", nowhere(port)),
            override_setting("JOB_ENGINE_DATABASE_URL", database_url),
        ):
            result = await run_cli("jobs", "list")
        assert result.exit_code == 0, result.output

    async def test_the_flag_wins_before_or_after_the_words(
        self, database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)
        with (
            reserved_unused_port() as port,
            override_setting("DATABASE_URL", nowhere(port)),
            override_setting("JOB_ENGINE_DATABASE_URL", nowhere(port)),
        ):
            before = await run_cli("--database", database_url, "jobs", "list")
            after = await run_cli("jobs", "list", "--database", database_url)
        assert before.exit_code == 0, before.output
        assert after.exit_code == 0, after.output

    async def test_one_spelling_of_the_flag(self):
        result = await run_cli("jobs", "list", "--help")
        assert "--database <str>" in result.output
        assert "--dsn" not in result.output
        assert "--database-url" not in result.output


class TestEmbedded:
    async def test_a_client_without_a_url_opens_the_jobs_database(
        self, database_url: str, unique_queue: str
    ):
        with (
            reserved_unused_port() as port,
            override_setting("DATABASE_URL", nowhere(port)),
            override_setting("JOB_ENGINE_DATABASE_URL", database_url),
        ):
            async with await JobClient.create(min_size=1, max_size=2) as client:
                assert client.db.url == database_url
                job_id = await client.enqueue(OK, queue=unique_queue)
                assert job_id > 0

    def test_a_queue_on_the_applications_database_moves_to_the_jobs_database(
        self, database_url: str
    ):
        with override_setting("JOB_ENGINE_DATABASE_URL", database_url):
            app_db = Database(resolve_database_url())
            first = JobQueue(app_db, name="jobsdb.first")
            second = JobQueue(app_db, name="jobsdb.second")
        assert first.db.url == database_url
        assert first.db is second.db, "the queues of a process share one handle"
        assert first.client.db is first.db

    def test_a_queue_on_another_database_keeps_it(self, database_url: str):
        chosen = Database("postgresql://h/chosen-by-the-caller")
        with override_setting("JOB_ENGINE_DATABASE_URL", database_url):
            queue = JobQueue(chosen, name="jobsdb.chosen")
        assert queue.db is chosen

    def test_unset_a_queue_keeps_the_applications_database(self):
        app_db = Database(resolve_database_url())
        with override_setting("JOB_ENGINE_DATABASE_URL", ""):
            queue = JobQueue(app_db, name="jobsdb.unset")
        assert queue.db is app_db

    async def test_embedded_workers_without_a_url_run_on_the_jobs_database(
        self, database_url: str, client: JobClient, unique_queue: str
    ):
        workers = EmbeddedWorkers(
            WorkerSettings(
                queue=(unique_queue,),
                workers=1,
                jobs=("pyjobby_tests",),
                poll_interval_seconds=0.2,
            )
        )
        with (
            reserved_unused_port() as port,
            override_setting("DATABASE_URL", nowhere(port)),
            override_setting("JOB_ENGINE_DATABASE_URL", database_url),
        ):
            workers.start()
        try:
            job_id = await client.enqueue(OK, queue=unique_queue)
            await wait_for_job_state(client.db, job_id, ("finished",))
        finally:
            await asyncio.to_thread(workers.stop, 10)


def jobs_spelling(url: str) -> str:
    """The same database under another URL: a jobs database "of its own" as
    far as every resolver can tell, without a second server."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query["application_name"] = "pyjobby-jobs"
    # %20, not +: the driver's URL grammar reads + as itself.
    return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))


def doctor_database(report: DoctorReport) -> CheckResult:
    """The ``jobs/database`` finding of a run."""
    (category,) = [c for c in report.categories if c.name == "jobs"]
    (finding,) = [c for c in category.checks if c.name == "database"]
    return finding


class TestPlatformDoctor:
    """``hyper doctor --category jobs`` asks about the jobs database the
    way ``hyper jobs doctor`` does (``doctor.run_database_url``), unless the
    run named a database itself (``hyper doctor --database``)."""

    def test_an_unnamed_run_follows_the_setting(
        self, database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)  # no ./jobs.toml
        with (
            reserved_unused_port() as port,
            override_setting("DATABASE_URL", nowhere(port)),
            override_setting("JOB_ENGINE_DATABASE_URL", database_url),
        ):
            report = run_doctor(
                database_url=resolve_database_url(),
                database_url_explicit=False,
                output_format="json",
                category_filter="jobs",
            )
        finding = doctor_database(report)
        assert finding.status is CheckStatus.PASS, finding

    def test_a_named_database_is_the_one_asked_about(
        self, database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)
        with (
            reserved_unused_port() as port,
            override_setting("JOB_ENGINE_DATABASE_URL", database_url),
        ):
            report = run_doctor(
                database_url=nowhere(port),
                output_format="json",
                category_filter="jobs",
            )
        assert doctor_database(report).status is CheckStatus.FAIL

    def test_the_run_database_url_resolver(self, tmp_path: Path):
        path = write(tmp_path, '[db_params]\nsslmode = "disable"\n')
        with override_setting("JOB_ENGINE_DATABASE_URL", "postgresql://h/setting"):
            named = DoctorContext(database_url="postgresql://h/named")
            assert run_database_url(named) == "postgresql://h/named"
            unnamed = DoctorContext(
                database_url="postgresql://h/platform", database_url_explicit=False
            )
            assert run_database_url(unnamed) == "postgresql://h/setting"
            from_file = DoctorContext(
                database_url="postgresql://h/platform",
                database_url_explicit=False,
                options={"jobs.config": path},
            )
            assert (
                run_database_url(from_file) == "postgresql://h/setting?sslmode=disable"
            )


class TestFront:
    """The front's job reads go to the jobs database every surface resolves;
    its accounts stay on the application's."""

    async def test_the_front_reads_the_jobs_database_the_setting_names(
        self, database_url: str
    ):
        jobs_url = jobs_spelling(database_url)
        with (
            override_setting("DATABASE_URL", database_url),
            override_setting("JOB_ENGINE_DATABASE_URL", jobs_url),
        ):
            server = build_server(frozenset({FrontPart.ADMIN}), FrontSettings())
            async with server.app.lifespan():
                jobs = server.front.jobs.database
                assert jobs.url == jobs_url
                assert get_db().url == database_url
                assert await schema.installed(jobs)
                ready = TestClient(server.app).get("/ready")
                assert ready.status == 200, ready.text()
            await jobs.disconnect()

    async def test_the_front_reads_the_database_its_server_names(
        self, database_url: str
    ):
        jobs_url = jobs_spelling(database_url)
        with (
            override_setting("DATABASE_URL", database_url),
            override_setting("JOB_ENGINE_DATABASE_URL", ""),
        ):
            server = build_server(
                frozenset({FrontPart.ADMIN}), FrontSettings(database_url=jobs_url)
            )
            async with server.app.lifespan():
                jobs = server.front.jobs.database
                assert jobs.url == jobs_url
            await jobs.disconnect()

    async def test_unset_the_front_reads_the_applications_database(
        self, database_url: str
    ):
        with (
            override_setting("DATABASE_URL", database_url),
            override_setting("JOB_ENGINE_DATABASE_URL", ""),
        ):
            server = build_server(frozenset({FrontPart.ADMIN}), FrontSettings())
            async with server.app.lifespan():
                assert server.front.jobs.database is get_db()
