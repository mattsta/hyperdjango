"""Live-database tests for every branch of the ``jobs`` doctor category.

The checks are the platform doctor's (:mod:`hyperdjango.jobs.doctor`, reached by
``hyper doctor --category jobs`` through the ``hyperdjango.doctor`` entry
point), and ``hyper jobs doctor`` is that run with the deployment's config,
database and thresholds. They are the 3am command: an operator runs them when
something is wrong, so every FAIL/WARN/SKIP branch is exercised against a real
database, and the EXIT CODE has to be right (0 = healthy, warnings or skips
only, 1 = at least one FAIL).

Branches that need a damaged schema (no schema at all, missing NOTIFY
triggers, dropped objects) run against throwaway pyjobby installs -- a
SCHEMA each in the file's database (``ScratchSchemas``), dropped in the
fixture teardown; the rest run against the file's own schema, which the
autouse ``ensure_clean_database`` fixture empties before every test so the
checks' global (un-filtered) queries are deterministic.

Assertions read the platform's JSON report (``doctor_findings``); the
terminal and CI formats carry the same findings (``TestDoctorFormats``), so
there is one enumeration of the checks, not three.
"""

# hyper-test-timeout: 420
# (69 tests, each a whole doctor survey against a live schema, several
# against scratch installs: measured 50-74 s alone; the survey's statements
# scale with the database's load, and at a 1-minute load average near 30 the
# file needed past the default 180 s)

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from hyperdjango.doctor import (
    PLATFORM_CHECK_MODULES,
    CheckResult,
    CheckStatus,
    DoctorContext,
    run_doctor,
)
from hyperdjango.immortal import immortal
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs import doctor, schema
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.procs import REPO_ROOT, SCRIPTS_DIR, write_config_toml
from hyperdjango.testkit import CommandRun, event_wait_ceiling

from pyjobby_tests.conftest import reserved_unused_port, wait_for_job_state
from pyjobby_tests.schema_fixtures import ScratchSchemas
from pyjobby_tests.utils.cli import (
    Finding,
    doctor_findings,
    jobs_cli,
    parse_checks,
    run_cli,
    url_variant,
)
from pyjobby_tests.utils.cli import (
    run_doctor as run_admin_doctor,
)

pytestmark = pytest.mark.asyncio

ScratchFactory = Callable[..., Awaitable[str]]

#: Every check of the category, in the order the report runs them.
CHECK_NAMES = (
    "database",
    "config",
    "schema",
    "triggers",
    "notify_queue",
    "workers",
    "job_threads",
    "queues",
    "lane_limits",
    "backfill",
    "unclaimable",
    "blocked_waiters",
    "dag_runs",
    "parked_waits",
    "sla_misses",
    "run_deadlines",
    "asset_freshness",
    "asset_checks",
    "asset_automation",
    "mailbox",
    "dead_letters",
    "schedules",
    "circuits",
    "housekeeping",
)

#: What a check whose query addresses a missing object answers.
SCHEMA_SKIP = "not checked: the schema is missing what this check reads"


@pytest_asyncio.fixture
async def scratch_db(database_url: str) -> AsyncIterator[ScratchFactory]:
    """Factory for throwaway installs (a schema each); every one is dropped
    at teardown. Answers the install's URL.

    Damaging a schema (dropping triggers, skipping the install) cannot be
    done to the file's shared schema, so these branches get their own.
    """
    async with ScratchSchemas(database_url, prefix="pj_doctor") as factory:

        async def _make(*, schema: bool = True) -> str:
            return (await factory.create(install=schema)).url

        yield _make


async def findings_for(database_url: str, *args: str) -> dict[str, Finding]:
    """``hyper jobs doctor --json`` against ``database_url``, read."""
    return doctor_findings((await run_admin_doctor(database_url, *args)).stdout)


async def run_check(
    check: Callable[[DoctorContext], list[CheckResult]], ctx: DoctorContext
) -> CheckResult:
    """One check function, called the way the platform runner calls it (off
    the test's event loop: a check runs its own)."""
    (result,) = await asyncio.to_thread(check, ctx)
    return result


def hyper_doctor(*args: str) -> subprocess.CompletedProcess[str]:
    """The installed ``hyper`` command, as an operator runs it."""
    return subprocess.run(
        [str(SCRIPTS_DIR / "hyper"), "doctor", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


# ============================================================================
# The category: registration, entry point, the shape of a run
# ============================================================================


class TestDoctorCategory:
    async def test_the_platform_names_the_checks_module(self):
        """`hyper doctor` reaches these checks because the platform names the
        module among its own (no entry point: the platform's checks do not
        depend on distribution metadata); a module not named there is a
        category nobody runs."""
        assert PLATFORM_CHECK_MODULES["jobs"].module == "hyperdjango.jobs.doctor"

    async def test_every_check_runs_in_order_and_skips_without_a_database(self):
        """A run told to skip the database answers every check that reads one
        with SKIP, by name -- never a verdict about a database it did not
        read -- and the configuration, which it can read, still PASSes."""
        report = await asyncio.to_thread(
            run_doctor, skip_db=True, output_format="json", category_filter="jobs"
        )
        (category,) = report.categories
        assert tuple(c.name for c in category.checks) == CHECK_NAMES
        for result in category.checks:
            if result.name == "config":
                assert result.status is CheckStatus.PASS
            else:
                assert (result.status, result.message) == (
                    CheckStatus.SKIP,
                    "database checks skipped (--no-db)",
                ), result.name

    async def test_a_run_with_no_database_skips_by_name(self):
        result = await run_check(doctor.check_dead_letters, DoctorContext())
        assert (result.status, result.message) == (
            CheckStatus.SKIP,
            "no database for this run",
        )

    async def test_an_unscoped_run_skips_a_database_that_is_not_a_job_database(
        self, scratch_db: ScratchFactory
    ):
        """`hyper doctor` with no category runs every installed category
        against whatever database it is pointed at, most of which are not job
        databases: no PyJobby table at all is a SKIP there, and a FAIL when
        the run asked about PyJobby."""
        empty = await scratch_db(schema=False)

        unscoped = await run_check(
            doctor.check_schema, DoctorContext(database_url=empty)
        )
        scoped = await run_check(
            doctor.check_schema,
            DoctorContext(database_url=empty, category_filter="jobs"),
        )

        assert (unscoped.status, unscoped.message) == (
            CheckStatus.SKIP,
            "no jobs schema in this database",
        )
        assert "hyper doctor --category jobs" in unscoped.detail
        assert (scoped.status, scoped.message) == (
            CheckStatus.FAIL,
            "schema not installed",
        )
        assert scoped.hint == schema.SETUP_REMEDY


class TestHyperDoctor:
    """`hyper doctor --category jobs` is the same run `hyper jobs doctor` is."""

    async def test_the_platform_command_reports_the_same_findings(
        self, database_url, db_pool, unique_queue
    ):
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, error_message)
               VALUES ('pyjobby_tests.dxe_jobs.FailJob', $1, 'dead_lettered', 'boom')""",
            unique_queue,
        )

        platform = await asyncio.to_thread(
            hyper_doctor, "--category", "jobs", "--json", "--database", database_url
        )
        admin = await findings_for(database_url)

        # hyper doctor's own exit rule: non-zero only under --ci.
        assert platform.returncode == 0, platform.stdout + platform.stderr
        found = doctor_findings(platform.stdout)
        assert tuple(found) == CHECK_NAMES
        assert {n: f.pair for n, f in found.items()} == {
            n: f.pair for n, f in admin.items()
        }
        assert found["dead_letters"].status == "WARN"

    async def test_the_platform_ci_gate_fails_on_a_pyjobby_fail(
        self, scratch_db: ScratchFactory
    ):
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP TRIGGER jorb_done_notify ON jorb")
        finally:
            await conn.disconnect()

        result = await asyncio.to_thread(
            hyper_doctor, "--category", "jobs", "--ci", "--database", damaged
        )

        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            "FAIL  jobs/triggers: triggers not as declared: jorb_done_notify "
            "on jorb: missing" in result.stdout
        )


# ============================================================================
# Database reachability, configuration
# ============================================================================


class TestDoctorDatabaseReachability:
    CONNECT_FAILURE = "Failed to connect to the database at "

    async def test_closed_port_fails_and_every_database_check_skips(self, database_url):
        # held for the whole check: a port merely sampled and released can be
        # taken by another xdist worker before doctor dials it
        with reserved_unused_port() as port:
            bad = url_variant(database_url, host="127.0.0.1", port=port)

            result = await run_admin_doctor(bad)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)
        assert found["database"].pair == ("FAIL", "database unreachable")
        assert found["database"].detail.startswith(self.CONNECT_FAILURE)
        assert found["config"].status == "PASS"
        # nothing else is checkable without a connection, and each says so
        for name in set(CHECK_NAMES) - {"database", "config"}:
            assert found[name].pair == (
                "SKIP",
                "not checked: the database is unreachable (see jobs/database)",
            ), name

    async def test_nonexistent_database_fails(self, database_url):
        missing = f"pj_absent_{uuid.uuid4().hex[:8]}"

        result = await run_admin_doctor(url_variant(database_url, database=missing))

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)["database"]
        assert found.pair == ("FAIL", "database unreachable")
        assert f'database "{missing}" does not exist' in found.detail

    async def test_reachable_database_passes(self, database_url):
        found = await findings_for(database_url)

        assert found["database"].pair == ("PASS", "database connected")

    async def test_a_retired_config_fails_with_the_config_reason(
        self, tmp_path, database_url
    ):
        """A config problem is reported AS a config problem.

        Blaming the database for a bad config file sends the operator to
        debug the wrong system, so the finding is config's and the reason
        names the file and the ``[db_params]`` key the driver cannot honour --
        even with a database URL that works, because a file that looks like it
        configures the connection and does not is the deployment lying about
        itself. The
        checks that judge liveness by the configuration SKIP; the database
        itself is fine and says so.
        """
        conf = tmp_path / "jobs.toml"
        conf.write_text("[db_params]\nstatement_cache_size = 100\n")

        def _invoke() -> CommandRun:
            return jobs_cli(
                [
                    "--config",
                    str(conf),
                    "--database",
                    database_url,
                    "doctor",
                    "--json",
                ],
            )

        result = await asyncio.to_thread(_invoke)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)
        config = found["config"]
        assert config.status == "FAIL"
        assert config.message.startswith(
            f"configuration unusable: Cannot use config file {conf}"
        )
        assert "'statement_cache_size' is not a connection parameter" in config.message
        assert found["database"].pair == ("PASS", "database connected")
        for name in ("workers", "job_threads", "unclaimable"):
            assert found[name].pair == (
                "SKIP",
                "not checked: the configuration is unusable (see jobs/config)",
            ), name

    async def test_no_database_configured_is_refused_before_any_check(
        self, tmp_path, monkeypatch
    ):
        """Nothing resolves a database (no --database, no platform
        locator in the environment, no .env where doctor runs). A run would
        SKIP every check and exit 0 -- a green report with no job database --
        so hyper jobs refuses it, as every hyper jobs verb does, with the
        configuration's reason and exit 1."""
        for name in ("HYPER_DATABASE_URL", "DATABASE_URL", "PGDATABASE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(tmp_path)

        def _invoke() -> CommandRun:
            return jobs_cli(["doctor"])

        result = await asyncio.to_thread(_invoke)

        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert "Error: No database configured" in result.stderr
        assert "Failed to connect" not in result.stderr


class TestDoctorHonorsTheConfiguredLivenessGrace:
    """Doctor judges liveness by the DEPLOYMENT's threshold, not a constant.

    hyper jobs monitor is the process that ACTS on this number -- it requeues a silent
    worker's in-flight jobs -- and doctor only reports on it. When the number
    was a constant with a flag on the monitor alone, a deployment running
    `liveness_grace_seconds = 300` had a doctor that called workers dead five
    minutes before anything requeued their jobs, and a "no live workers"
    verdict over a fleet that was fine. Both halves read the config file now,
    so they cannot disagree.
    """

    @staticmethod
    def _config(tmp_path: Path, grace: int) -> str:
        return str(
            write_config_toml(
                tmp_path / "jobs.toml",
                liveness_grace_seconds=grace,
                job_packages=("pyjobby_tests",),
            )
        )

    @staticmethod
    async def _doctor(config: str, database_url: str) -> CommandRun:
        def _invoke() -> CommandRun:
            return jobs_cli(
                ["-c", config, "--database", database_url, "doctor", "--json"]
            )

        return await asyncio.to_thread(_invoke)

    async def test_a_worker_stale_by_the_default_is_live_under_a_raised_grace(
        self, database_url, db_pool, unique_queue, tmp_path
    ):
        """The worker the default calls dead and a 3600s grace calls alive --
        and the message quotes the threshold it actually used, or the operator
        cannot tell which number produced the verdict."""
        await insert_worker(db_pool, unique_queue, last_seen_age=timedelta(minutes=5))

        result = await self._doctor(self._config(tmp_path, 3600), database_url)

        found = doctor_findings(result.stdout)
        assert found["workers"].pair == ("PASS", "1 live worker(s) seen in last 3600s")
        assert found["config"].message == (
            f"configuration usable (liveness grace 3600s, priority ceiling "
            f"{DEFAULT_PRIORITY_CEILING})"
        )
        assert result.exit_code == 0, result.output

    async def test_a_fresh_worker_is_dead_under_a_tightened_grace(
        self, database_url, db_pool, unique_queue, tmp_path
    ):
        """The other direction, so the test cannot pass by ignoring the key:
        live at the default, dead under a 20-second grace (the tightest the
        default 10 s heartbeat allows: a grace must span two beats)."""
        await insert_worker(db_pool, unique_queue, last_seen_age=timedelta(seconds=30))

        result = await self._doctor(self._config(tmp_path, 20), database_url)

        assert doctor_findings(result.stdout)["workers"].pair == (
            "WARN",
            "no live workers seen in last 20s",
        )


# ============================================================================
# Schema
# ============================================================================


class TestDoctorSchema:
    async def test_empty_database_fails_and_the_rest_skip_naming_the_schema(
        self, scratch_db: ScratchFactory
    ):
        """Every check whose query reads a PyJobby object SKIPs naming the
        schema, instead of the report ending in a traceback. The two that do
        not need the schema -- the server's NOTIFY queue, the configuration --
        still answer."""
        empty = await scratch_db(schema=False)

        result = await run_admin_doctor(empty)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)
        assert found["database"].pair == ("PASS", "database connected")
        assert found["schema"].pair == ("FAIL", "schema not installed")
        assert found["schema"].hint == schema.SETUP_REMEDY
        assert found["triggers"].pair == (
            "SKIP",
            "triggers not checked: no jobs schema in this database",
        )
        assert found["notify_queue"].status == "PASS"
        assert found["config"].status == "PASS"
        for name in set(CHECK_NAMES) - {
            "database",
            "config",
            "schema",
            "triggers",
            "notify_queue",
        }:
            assert found[name].pair == (
                "SKIP",
                f"{SCHEMA_SKIP} (see jobs/schema)",
            ), name
            assert found[name].hint == schema.SETUP_REMEDY

    async def test_fresh_install_passes(self, scratch_db: ScratchFactory):
        fresh = await scratch_db()

        result = await run_admin_doctor(fresh)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)
        assert found["schema"].pair == (
            "PASS",
            f"schema installed as the models declare it ({len(schema.TABLES)} tables)",
        )
        assert found["triggers"].pair == (
            "PASS",
            f"all schema triggers present ({len(schema.TRIGGERS)})",
        )

    async def test_drifted_database_fails_and_names_the_differences(
        self, scratch_db: ScratchFactory
    ):
        """THE regression this whole check exists for.

        A database at a different shape still has `jorb`, so a presence-only
        check ("is jorb there") reported PASS schema -- and the very next
        check died on the missing column. The check is the SHAPE: it FAILs,
        names what differs, and prescribes the setup that brings it back. A
        check that reads a dropped object SKIPs naming it; none crashes.
        """
        drifted = await scratch_db()
        conn = await pjdb.open_database(drifted)
        try:
            await conn.execute("ALTER TABLE jorb DROP COLUMN admin_data")
            await conn.execute("ALTER TABLE jorb_worker DROP COLUMN job_threads")
            await conn.execute("DROP FUNCTION jorb_claim")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(drifted)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)
        status, message = found["schema"].pair
        assert status == "FAIL"
        assert "difference(s) from the models" in message
        # jorb is the first table the models declare after jorb_dag, so its
        # difference is among the first named.
        assert "table jorb: missing columns admin_data" in message
        assert found["schema"].hint == schema.SETUP_REMEDY
        job_threads = found["job_threads"]
        assert job_threads.pair == (
            "SKIP",
            f"{SCHEMA_SKIP} (see jobs/schema)",
        )
        assert "job_threads" in job_threads.detail
        assert not [
            n for n, f in found.items() if f.message.startswith("Check crashed")
        ]
        assert "Traceback" not in result.output

    async def test_an_empty_database_passes_once_installed(
        self, scratch_db: ScratchFactory
    ):
        """The other half of the contract: FAIL has to be actionable, and the
        action is one documented command."""
        empty = await scratch_db(schema=False)
        conn = await pjdb.open_database(empty)
        try:
            await schema.install(conn)
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(empty)

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["schema"].status == "PASS"

    async def test_a_single_dropped_index_is_enough_to_fail(
        self, scratch_db: ScratchFactory
    ):
        """The shape check is a statement about every object the models
        declare, so one of them going missing is a FAIL -- and one the setup
        repairs, so the hint names the setup."""
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP INDEX jorb_dag_retention_idx")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)["schema"]
        assert found.status == "FAIL"
        assert "jorb_dag_retention_idx" in found.message
        assert found.hint == schema.SETUP_REMEDY

    async def test_a_refused_difference_names_the_operator_not_the_setup(
        self, scratch_db: ScratchFactory
    ):
        """A difference the setup would refuse (a NOT NULL column with no
        default, on a table holding rows) must not send the operator to a
        command that refuses."""
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute(
                "INSERT INTO jorb_dag_definition (name, queue, spec_hash) "
                "VALUES ('nightly', 'default', 'x')"
            )
            await conn.execute("ALTER TABLE jorb_dag_definition DROP COLUMN spec_hash")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)["schema"]
        assert found.status == "FAIL"
        assert "spec_hash" in found.message
        assert found.hint == schema.REFUSED_REMEDY

    async def test_an_added_check_rows_will_violate_is_refused_by_name(
        self, scratch_db: ScratchFactory
    ):
        """A CHECK over a column the setup adds back, which the rows will
        violate once it is there: the doctor names the CHECK as refused (the
        planner counts the rows as the setup leaves them), never "run the
        setup", which would refuse it."""
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute(
                "ALTER TABLE jorb_schedule DROP CONSTRAINT jorb_schedule_tenant_pair"
            )
            await conn.execute("ALTER TABLE jorb_schedule DROP COLUMN tenant_id")
            await conn.execute(
                "INSERT INTO jorb_schedule (name, job_name, cron, tenant_kind, "
                "next_run_at) VALUES ('half-a-tenant', 'x.Y', '0 3 * * *', 'org', now())"
            )
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)["schema"]
        assert found.status == "FAIL"
        assert "jorb_schedule_tenant_pair" in found.message + found.detail
        assert found.hint == schema.REFUSED_REMEDY


# ============================================================================
# Triggers
# ============================================================================

#: Which table each declared trigger lives on, so a test can drop them all.
TRIGGER_TABLES = frozendict(
    {
        "jorb_enqueued_notify": "jorb",
        "jorb_done_notify": "jorb",
        "jorb_cancel_notify": "jorb",
        "jorb_history_record": "jorb",
        "jorb_dag_complete": "jorb",
        "jorb_circuit_outcome": "jorb",
        "jorb_schedule_job_outcome": "jorb",
        "jorb_event_notify": "jorb_event",
        "jorb_stream_notify": "jorb_stream",
        "jorb_schedule_executed_notify": "jorb_schedule_log",
        "jorb_dag_run_ended": "jorb_dag",
        "jorb_dag_done_notify": "jorb_dag",
        "jorb_dag_schedule_outcome": "jorb_dag",
        "jorb_dag_child_moved": "jorb_dag",
        "jorb_wake_parked_on_job": "jorb",
        "jorb_event_wake_parked": "jorb_event",
        "jorb_mailbox_wake_parked": "jorb_mailbox",
        "jorb_dag_wake_parked": "jorb_dag",
        "jorb_asset_event_recorded": "jorb_asset_event",
        "jorb_waiter_born_ready": "jorb",
    }
)


class TestDoctorTriggers:
    async def test_every_required_trigger_is_covered_by_this_file(self):
        """The drop-them-all test below is only exhaustive if this mapping is:
        a trigger added to a model without a table here would silently stop
        being exercised."""
        assert set(TRIGGER_TABLES) == set(schema.TRIGGERS)

    async def test_one_missing_trigger_fails_by_name(self, scratch_db: ScratchFactory):
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP TRIGGER jorb_enqueued_notify ON jorb")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1, result.output
        found = doctor_findings(result.stdout)
        # the schema finding is about everything BUT the triggers
        assert found["schema"].status == "PASS"
        assert found["triggers"].pair == (
            "FAIL",
            "triggers not as declared: jorb_enqueued_notify on jorb: missing",
        )
        assert found["triggers"].hint == schema.SETUP_REMEDY
        # a trigger FAIL does not stop the remaining checks
        assert found["workers"].status == "WARN"
        assert found["dead_letters"].pair == ("PASS", "no dead-lettered jobs")

    async def test_all_missing_triggers_are_named(self, scratch_db: ScratchFactory):
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            for trigger, table in TRIGGER_TABLES.items():
                await conn.execute(f"DROP TRIGGER {trigger} ON {table}")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1, result.output
        assert doctor_findings(result.stdout)["triggers"].pair == (
            "FAIL",
            "triggers not as declared: "
            # reported in declaration order
            + ", ".join(
                f"{name} on {TRIGGER_TABLES[name]}: missing" for name in schema.TRIGGERS
            ),
        )

    async def test_a_trigger_not_as_declared_is_named(self, scratch_db: ScratchFactory):
        """Present is not enough: a trigger whose condition was edited
        notifies on the wrong edge, and nothing raises."""
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP TRIGGER jorb_history_record ON jorb")
            await conn.execute(
                "CREATE TRIGGER jorb_history_record AFTER INSERT ON jorb "
                "FOR EACH ROW EXECUTE FUNCTION jorb_record_history()"
            )
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert doctor_findings(result.stdout)["triggers"].pair == (
            "FAIL",
            "triggers not as declared: jorb_history_record on jorb: not as declared",
        )


# ============================================================================
# Live workers
# ============================================================================


async def insert_worker(
    pool,
    queue: str,
    *,
    last_seen_age: timedelta = timedelta(0),
    shutdown: bool = False,
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
    capabilities: tuple[str, ...] = (),
    app_version: str | None = None,
) -> int:
    """Register a worker row directly, as pj.py's WORKER_REGISTER_SQL does.

    `priority_ceiling`, `capabilities` and `app_version` are the whole of what a worker
    will accept, so they are what the `unclaimable` check reads; starting a real
    worker to publish three columns it writes once at registration buys nothing
    and costs a process per case.
    """
    return await pool.query_val(
        """INSERT INTO jorb_worker
               (host, pid, queue, last_seen_at, shutdown_at, priority_ceiling, capabilities,
                app_version)
           VALUES ('doctor-test', 4242, $1, now() - $2::interval,
                   CASE WHEN $3 THEN now() ELSE NULL END, $4, $5, $6)
           RETURNING id""",
        queue,
        last_seen_age,
        shutdown,
        priority_ceiling,
        list(capabilities),
        app_version,
    )


class TestDoctorWorkers:
    async def test_no_workers_warns_and_exit_stays_zero(self, database_url, db_pool):
        assert await db_pool.query_val("SELECT COUNT(*) FROM jorb_worker") == 0

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)
        assert found["workers"].pair == ("WARN", "no live workers seen in last 60s")
        assert not [n for n, f in found.items() if f.status == "FAIL"]

    async def test_fresh_heartbeat_passes(self, database_url, db_pool, unique_queue):
        await insert_worker(db_pool, unique_queue)

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["workers"].pair == (
            "PASS",
            "1 live worker(s) seen in last 60s",
        )

    async def test_heartbeat_older_than_60s_still_warns(
        self, database_url, db_pool, unique_queue
    ):
        await insert_worker(db_pool, unique_queue, last_seen_age=timedelta(minutes=5))

        result = await run_admin_doctor(database_url)

        assert doctor_findings(result.stdout)["workers"].pair == (
            "WARN",
            "no live workers seen in last 60s",
        )
        assert result.exit_code == 0, result.output

    async def test_shut_down_worker_does_not_count_as_live(
        self, database_url, db_pool, unique_queue
    ):
        await insert_worker(db_pool, unique_queue, shutdown=True)

        found = await findings_for(database_url)

        assert found["workers"].pair == ("WARN", "no live workers seen in last 60s")

    async def test_real_live_worker_passes(self, database_url, live_worker, db_pool):
        """The registry row a REAL worker writes satisfies the check."""
        await live_worker()
        assert await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb_worker WHERE shutdown_at IS NULL"
        )

        result = await asyncio.wait_for(
            run_admin_doctor(database_url), timeout=event_wait_ceiling()
        )

        assert result.exit_code == 0, result.output
        status, message = doctor_findings(result.stdout)["workers"].pair
        assert status == "PASS"
        assert message.endswith("live worker(s) seen in last 60s")


# ============================================================================
# Queue backlogs (depth / age thresholds)
# ============================================================================

#: A backlog age in a doctor summary: whole seconds, read at the doctor's
#: clock -- so a second can pass between seeding a row and reading it.
_AGE = immortal(re.compile(r"oldest runnable (\d+)s"))


def ages_within(text: str, low: int, high: int) -> str:
    """``text`` with every backlog age replaced by ``<age>``, once each is
    checked to lie in ``[low, high]`` seconds."""
    for seconds in _AGE.findall(text):
        assert low <= int(seconds) <= high, text
    return _AGE.sub("oldest runnable <age>", text)


async def insert_queued(
    pool,
    queue: str,
    count: int = 1,
    *,
    run_at_age: timedelta = timedelta(0),
    priority: int = 100,
    capability: str | None = None,
    app_version: str | None = None,
) -> list[int]:
    """Insert `count` queued jobs; returns their ids in insertion order."""
    return [
        await pool.query_val(
            """INSERT INTO jorb (job_name, queue, state, run_at, priority,
                                 capability, app_version)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'queued', now() - $2::interval,
                       $3, $4, $5)
               RETURNING id""",
            queue,
            run_at_age,
            priority,
            capability,
            app_version,
        )
        for _ in range(count)
    ]


class TestDoctorQueueBacklog:
    """One finding for every queue: the message names the queues over a
    threshold, the detail lists every queue with queued work."""

    async def test_no_queued_jobs_passes(self, database_url, db_pool, unique_queue):
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'finished')""",
            unique_queue,
        )

        found = await findings_for(database_url)

        assert found["queues"].pair == ("PASS", "no queued jobs")

    async def test_depth_threshold_is_exclusive_on_both_sides(
        self, database_url, db_pool, unique_queue
    ):
        await insert_queued(db_pool, unique_queue, count=3)
        summary = f"queue {unique_queue}: depth 3, oldest runnable <age>"

        at_threshold = await run_admin_doctor(database_url, "--max-depth", "3")
        assert at_threshold.exit_code == 0, at_threshold.output
        queues = doctor_findings(at_threshold.stdout)["queues"]
        assert queues.pair == (
            "PASS",
            "1 queue(s) within the backlog thresholds (thresholds: depth 3, age 3600s)",
        )
        assert ages_within(queues.detail, 0, 59) == summary

        over_threshold = await run_admin_doctor(database_url, "--max-depth", "2")
        assert over_threshold.exit_code == 0, over_threshold.output
        found = doctor_findings(over_threshold.stdout)
        status, message = found["queues"].pair
        assert (status, ages_within(message, 0, 59)) == (
            "WARN",
            "1 of 1 queue(s) over the backlog thresholds (thresholds: depth 2, "
            f"age 3600s): {summary}",
        )
        # a backlog is a warning, never a failure
        assert not [n for n, f in found.items() if f.status == "FAIL"]

        # The thresholds are the platform's declared doctor options, so plain
        # `hyper doctor --opt` sets the same number `hyper jobs doctor` does.
        platform = await asyncio.to_thread(
            hyper_doctor,
            "--category",
            "jobs",
            "--json",
            "--database",
            database_url,
            "--opt",
            "jobs.max_depth=2",
        )
        assert platform.returncode == 0, platform.stdout + platform.stderr
        status, message = doctor_findings(platform.stdout)["queues"].pair
        assert (status, ages_within(message, 0, 59)) == (
            "WARN",
            "1 of 1 queue(s) over the backlog thresholds (thresholds: depth 2, "
            f"age 3600s): {summary}",
        )

    async def test_age_threshold_is_respected_on_both_sides(
        self, database_url, db_pool, unique_queue
    ):
        await insert_queued(db_pool, unique_queue, run_at_age=timedelta(minutes=90))
        summary = f"queue {unique_queue}: depth 1, oldest runnable <age>"

        under = await run_admin_doctor(database_url, "--max-age-seconds", "5460")
        assert under.exit_code == 0, under.output
        queues = doctor_findings(under.stdout)["queues"]
        assert queues.status == "PASS"
        assert ages_within(queues.detail, 5400, 5459) == summary

        over = await run_admin_doctor(database_url, "--max-age-seconds", "5340")
        assert over.exit_code == 0, over.output
        status, message = doctor_findings(over.stdout)["queues"].pair
        assert (status, ages_within(message, 5400, 5459)) == (
            "WARN",
            "1 of 1 queue(s) over the backlog thresholds (thresholds: depth 10000, "
            f"age 5340s): {summary}",
        )

    async def test_deferred_work_is_information_not_backlog(
        self, database_url, db_pool, unique_queue
    ):
        """A job whose run_at is in the future is deliberately deferred
        (retry backoff, a scheduled batch) -- counting it as backlog tripped
        the WARN operators alert on while nothing was wrong, and its future
        run_at dragged the age negative. It is reported, separately, and
        alarms nothing."""
        await insert_queued(db_pool, unique_queue, run_at_age=timedelta(minutes=-10))

        result = await run_admin_doctor(
            database_url, "--max-depth", "0", "--max-age-seconds", "60"
        )

        assert result.exit_code == 0, result.output
        queues = doctor_findings(result.stdout)["queues"]
        assert queues.status == "PASS"
        assert queues.detail == (
            f"queue {unique_queue}: depth 0, oldest runnable 0s, "
            "1 deferred to the future"
        )

    async def test_a_retry_backoff_storm_does_not_trip_the_backlog_warn(
        self, database_url, db_pool, unique_queue
    ):
        """Many jobs parked on retry backoff must read as deferred, not as a
        depth alarm."""
        await insert_queued(
            db_pool, unique_queue, count=50, run_at_age=timedelta(minutes=-5)
        )

        result = await run_admin_doctor(database_url, "--max-depth", "10")

        assert result.exit_code == 0, result.output
        queues = doctor_findings(result.stdout)["queues"]
        assert queues.status == "PASS"
        assert "50 deferred to the future" in queues.detail

    async def test_each_queue_is_named_by_its_own_numbers(
        self, database_url, db_pool, unique_queue
    ):
        """The queue over a threshold is named in the message; every queue,
        over or not, is in the detail."""
        other = f"{unique_queue}_b"
        await insert_queued(db_pool, unique_queue, count=2)
        await insert_queued(db_pool, other, count=1)

        queues = (await findings_for(database_url, "--max-depth", "1"))["queues"]

        assert queues.status == "WARN"
        assert queues.message.startswith("1 of 2 queue(s) over the backlog thresholds")
        message = ages_within(queues.message, 0, 59)
        assert f"queue {unique_queue}: depth 2, oldest runnable <age>" in message
        assert f"queue {other}:" not in message
        assert ages_within(queues.detail, 0, 59) == (
            f"queue {unique_queue}: depth 2, oldest runnable <age>; "
            f"queue {other}: depth 1, oldest runnable <age>"
        )


# ============================================================================
# Queue controls that promise something they cannot deliver
# ============================================================================


class TestDoctorLaneLimits:
    """`lane_limits` is the one queue-control setting that does nothing
    on its own.

    It does not CAP anything -- it re-scopes the caps, counting
    `max_active_jobs` and `rate_limit` per distinct `lane` instead of
    per queue. With neither set there is nothing to re-scope, so the flag is
    on, `queues show` prints `Lane Limits: yes` (truthfully, about the
    column), the operator believes their tenants are isolated, and every lane
    is unlimited. Nothing else in the platform says so.
    """

    async def _queue(self, pool, name: str, **control) -> None:
        await pool.execute(
            """INSERT INTO jorb_queue
                   (name, lane_limits, max_active_jobs, rate_limit)
               VALUES ($1, TRUE, $2, $3)""",
            name,
            control.get("max_active_jobs"),
            control.get("rate_limit"),
        )

    async def test_a_queue_with_no_limit_to_scope_warns(
        self, database_url, db_pool, unique_queue
    ):
        await self._queue(db_pool, unique_queue)

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output  # a config problem, not a FAIL
        found = doctor_findings(result.stdout)["lane_limits"]
        assert found.status == "WARN"
        assert unique_queue in found.message
        assert "nothing to re-scope" in found.message
        assert "--max-active-jobs" in found.hint

    @pytest.mark.parametrize(
        "control",
        [{"max_active_jobs": 4}, {"rate_limit": 10}],
        ids=["max-active-jobs", "rate-limit"],
    )
    async def test_either_limit_is_enough_to_scope(
        self, database_url, db_pool, unique_queue, control
    ):
        """Both limits are re-scoped by the flag, so either one on its own
        gives it something to do."""
        await self._queue(db_pool, unique_queue, **control)

        found = await findings_for(database_url)

        assert found["lane_limits"].pair == (
            "PASS",
            "every queue with lane_limits has a limit to scope",
        )

    async def test_a_limited_queue_without_the_flag_is_not_this_checks_business(
        self, database_url, db_pool, unique_queue
    ):
        """The inverse is a perfectly ordinary queue-wide cap, which is the
        default and the common case."""
        await db_pool.execute(
            """INSERT INTO jorb_queue (name, lane_limits, max_active_jobs)
               VALUES ($1, FALSE, 4)""",
            unique_queue,
        )

        found = await findings_for(database_url)

        assert found["lane_limits"].status == "PASS"


class TestDoctorBackfill:
    """A schedule's own concurrency cap silently swallowing its backfill.

    `backfill_limit` and `max_active_runs` interact invisibly: a
    backfilled tick fires through the SAME path an on-time one does, so the
    cap refuses it identically, and the currently-due tick has already taken
    a slot -- landing N backfilled ticks needs `max_active_runs` of N + 1.
    At the default cap of 1, ANY `backfill_limit` catches up on nothing and
    the feature is a no-op nobody is told about.

    `hyper jobs schedules add` warns at creation, but it is the only door that
    does: the web admin form, `AdminAPI.create_schedule` and
    `Scheduler.create_schedule` all reach the same table without passing that
    code, so for those schedules this check is the ONLY warning there is.
    """

    async def _schedule(
        self,
        pool,
        name: str,
        *,
        backfill_limit: int,
        max_active_runs: int,
        enabled: bool = True,
    ) -> None:
        await pool.execute(
            """INSERT INTO jorb_schedule
                   (name, job_name, cron, next_run_at, enabled,
                    backfill_limit, max_active_runs)
               VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', '*/5 * * * *',
                       now() + interval '1 hour', $2, $3, $4)""",
            name,
            enabled,
            backfill_limit,
            max_active_runs,
        )

    async def test_the_default_cap_makes_any_backfill_inert(
        self, database_url, db_pool, test_id
    ):
        """The demonstrated no-op: max_active_runs 1 is the default, so a
        schedule asking for backfill out of the box catches up on nothing."""
        await self._schedule(db_pool, test_id, backfill_limit=3, max_active_runs=1)

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output  # a config problem, not a FAIL
        found = doctor_findings(result.stdout)["backfill"]
        assert found.pair == (
            "WARN",
            f"1 enabled schedule(s) whose backfill cannot land in full: "
            f"{test_id} (backfill_limit 3 needs max_active_runs 4, has 1: "
            f"0 tick(s) can fire)",
        )
        # the arithmetic, and both ways out
        assert "the currently-due tick already occupies one slot" in found.hint
        assert "Raise max_active_runs to backfill_limit + 1" in found.hint

    async def test_a_cap_that_lands_only_part_of_the_backfill_still_warns(
        self, database_url, db_pool, test_id
    ):
        """Partly inert is still inert: the operator asked for 3 and gets 1,
        and the message says which number is real."""
        await self._schedule(db_pool, test_id, backfill_limit=3, max_active_runs=2)

        found = (await findings_for(database_url))["backfill"]

        assert found.status == "WARN"
        assert "backfill_limit 3 needs max_active_runs 4, has 2: 1 tick(s)" in (
            found.message
        )
        # what survives the cap is the freshest, so the operator knows what was lost
        assert "Fires go newest-first, so the ticks lost are the oldest" in found.hint

    async def test_a_cap_with_room_for_the_whole_backfill_passes(
        self, database_url, db_pool, test_id
    ):
        """backfill_limit + 1 is the exact requirement, not a margin: 3 + the
        currently-due tick is 4, and 4 is enough."""
        await self._schedule(db_pool, test_id, backfill_limit=3, max_active_runs=4)

        found = await findings_for(database_url)

        assert found["backfill"].pair == (
            "PASS",
            "every enabled schedule's backfill_limit fits its max_active_runs",
        )

    async def test_a_schedule_that_never_backfills_is_not_this_checks_business(
        self, database_url, db_pool, test_id
    ):
        """backfill_limit 0 is the default and means "skip what you missed".
        Nothing is inert, because nothing was asked for."""
        await self._schedule(db_pool, test_id, backfill_limit=0, max_active_runs=1)

        assert (await findings_for(database_url))["backfill"].status == "PASS"

    async def test_a_disabled_schedule_is_ignored(self, database_url, db_pool, test_id):
        """A schedule that is not firing is not misconfigured yet -- the same
        rule the overdue-schedules check applies."""
        await self._schedule(
            db_pool,
            test_id,
            backfill_limit=5,
            max_active_runs=1,
            enabled=False,
        )

        assert (await findings_for(database_url))["backfill"].status == "PASS"


# ============================================================================
# Work no live worker can claim
# ============================================================================
# The proactive half of `hyper jobs jobs why ID`. Both ways into the condition
# need a worker whose registry row says what it will accept (priority_ceiling,
# capabilities), which is why they are built with insert_worker rather than a
# real worker: those two columns are written once at registration and never
# again, so a live process publishes nothing a row cannot.


class TestDoctorUnclaimable:
    async def test_a_job_above_every_live_ceiling_warns(
        self, database_url, db_pool, unique_queue
    ):
        """The silent failure: healthy row, healthy fleet, nobody can see it.
        It never fails and never reaches the dead letters, so this finding is the only
        warning there is."""
        await insert_worker(db_pool, unique_queue, priority_ceiling=10)
        (job,) = await insert_queued(db_pool, unique_queue, priority=900)

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output  # a workload problem, not a FAIL
        found = doctor_findings(result.stdout)["unclaimable"]
        assert found.pair == (
            "WARN",
            "1 claimable job(s) that no live worker can claim: 1 on "
            f"{unique_queue!r} above every live worker's ceiling (priority 900; "
            "the highest --priority-ceiling among 1 live worker(s) is 10; "
            f"e.g. jobs {job})",
        )
        # the remedy, and where the per-job detail lives
        assert found.hint == doctor.DOCTOR_UNCLAIMABLE_REMEDY
        assert "hyper jobs worker --priority-ceiling N" in found.hint
        assert "hyper jobs jobs set-priority ID N" in found.hint
        assert "`hyper jobs jobs why ID`" in found.hint

    async def test_a_capability_no_live_worker_advertises_warns(
        self, database_url, db_pool, unique_queue
    ):
        await insert_worker(db_pool, unique_queue, capabilities=("cpu",))
        (job,) = await insert_queued(db_pool, unique_queue, capability="gpu")

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)["unclaimable"]
        assert found.pair == (
            "WARN",
            "1 claimable job(s) that no live worker can claim: 1 on "
            f"{unique_queue!r} needing capability 'gpu', which none of the 1 "
            "live worker(s) advertises (they advertise: cpu; "
            f"e.g. jobs {job})",
        )
        assert "hyper jobs worker --queue Q --capabilities C" in found.hint

    async def test_an_app_version_no_live_worker_runs_warns(
        self, database_url, db_pool, unique_queue
    ):
        """The deploy-shaped silence: the pin was correct when the job was
        enqueued and the fleet rolled past it."""
        await insert_worker(db_pool, unique_queue, app_version="v3")
        (job,) = await insert_queued(db_pool, unique_queue, app_version="v2")

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)["unclaimable"]
        assert found.pair == (
            "WARN",
            "1 claimable job(s) that no live worker can claim: 1 on "
            f"{unique_queue!r} needing app version 'v2', which none of the 1 "
            "live worker(s) advertises (they advertise: v3; "
            f"e.g. jobs {job})",
        )
        # both remedies, named
        assert "hyper jobs worker --queue Q --app-version V" in found.hint
        assert "hyper jobs jobs set-app-version ID [V|--clear]" in found.hint

    async def test_unpinned_work_beside_a_versioned_fleet_does_not_warn(
        self, database_url, db_pool, unique_queue
    ):
        """A versioned worker is not a narrower worker: it claims unpinned work
        like any other, so a deploy must not make this check fire across the
        whole install."""
        await insert_worker(db_pool, unique_queue, app_version="v3")
        await insert_queued(db_pool, unique_queue)

        found = await findings_for(database_url)

        assert found["unclaimable"].pair == (
            "PASS",
            "no queued job is invisible to its queue's live workers",
        )

    async def test_claimable_work_does_not_warn(
        self, database_url, db_pool, unique_queue
    ):
        await insert_worker(
            db_pool, unique_queue, priority_ceiling=500, capabilities=("gpu",)
        )
        await insert_queued(db_pool, unique_queue, priority=500, capability="gpu")

        found = await findings_for(database_url)

        assert found["unclaimable"].pair == (
            "PASS",
            "no queued job is invisible to its queue's live workers",
        )

    async def test_an_idle_database_passes(self, database_url, db_pool):
        assert await db_pool.query_val("SELECT COUNT(*) FROM jorb") == 0

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["unclaimable"].pair == (
            "PASS",
            "no queued job is invisible to its queue's live workers",
        )

    async def test_a_queue_with_no_live_workers_is_left_to_the_workers_check(
        self, database_url, db_pool, unique_queue
    ):
        """The deliberate exclusion. "Nothing is running" and "the workers
        running are blind to this work" are different remedies, and the first
        is already reported by the `workers` check (and by `jobs why` as
        no_live_workers). Reporting it here too would fire on every idle queue
        in the install and bury the condition this check exists to find."""
        await insert_queued(db_pool, unique_queue, priority=900, capability="gpu")

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)
        assert found["unclaimable"].status == "PASS"
        assert found["workers"].pair == ("WARN", "no live workers seen in last 60s")

    async def test_every_cause_and_both_queues_are_named(
        self, database_url, db_pool, unique_queue
    ):
        other = f"{unique_queue}_b"
        await insert_worker(
            db_pool,
            unique_queue,
            priority_ceiling=10,
            capabilities=("cpu",),
            app_version="v3",
        )
        await insert_worker(db_pool, other, priority_ceiling=10)
        await insert_queued(db_pool, unique_queue, count=2, priority=900)
        # under the ceiling, so this one is blocked by its capability alone:
        # the causes are disjoint, and a job that is both is counted as
        # above_worker_ceiling (the cause `jobs why` headlines)
        await insert_queued(db_pool, unique_queue, priority=5, capability="gpu")
        # under the ceiling and wanting nothing special, so this one is blocked
        # by its pin alone -- the third cause, disjoint from the first two
        await insert_queued(db_pool, unique_queue, priority=5, app_version="v2")
        await insert_queued(db_pool, other, priority=900)

        found = (await findings_for(database_url))["unclaimable"]

        assert found.status == "WARN"
        message = found.message
        assert message.startswith("5 claimable job(s) that no live worker can claim:")
        assert f"2 on {unique_queue!r} above every live worker's ceiling" in message
        assert f"1 on {unique_queue!r} needing capability 'gpu'" in message
        assert f"1 on {unique_queue!r} needing app version 'v2'" in message
        # DOCTOR_UNCLAIMABLE_NAMED is 3, so the fourth group is summarised
        # rather than spelled out -- the finding has to stay one line
        assert message.endswith("; and 1 more")


class TestDoctorBlockedWaiters:
    async def test_a_waiter_on_a_crashed_upstream_warns(
        self, database_url, db_pool, unique_queue
    ):
        """The monitor deliberately leaves these parked (the upstream is
        retryable); doctor is the ONLY place the condition is visible."""
        upstream = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'dead_lettered') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, waitfor_job)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'waiting', $2)""",
            unique_queue,
            upstream,
        )

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)["blocked_waiters"]
        assert found.pair == (
            "WARN",
            "1 waiting job(s) blocked on a dead-lettered/cancelled upstream",
        )
        assert "hyper jobs dead-letters retry" in found.hint
        assert "hyper jobs jobs cancel" in found.hint

    async def test_a_group_waiter_with_a_crashed_member_warns(
        self, database_url, db_pool, unique_queue
    ):
        """A group whose members all exist never trips the unsatisfiable
        sweep, and never gets woken while one member is dead-lettered -- so a group
        waiter is stranded just like a job waiter, and doctor must surface it
        the same way."""
        leader = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'dead_lettered') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute("UPDATE jorb SET run_group = $1 WHERE id = $1", leader)
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, waitfor_group)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'waiting', $2)""",
            unique_queue,
            leader,
        )

        found = (await findings_for(database_url))["blocked_waiters"]

        assert found.status == "WARN"
        assert "blocked on a dead-lettered/cancelled upstream" in found.message

    async def test_ordinary_waiters_do_not_warn(
        self, database_url, db_pool, unique_queue
    ):
        upstream = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'running') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, waitfor_job)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'waiting', $2)""",
            unique_queue,
            upstream,
        )

        found = await findings_for(database_url)

        assert found["blocked_waiters"].pair == (
            "PASS",
            "no waiting jobs blocked on failed upstreams",
        )


class TestDoctorMailbox:
    async def test_stale_unread_mail_warns(self, database_url, db_pool, unique_queue):
        """The platform never deletes unconsumed mail of a live job (durable
        delivery is the contract), so aging unread mail is the one signal
        that a sender is using a topic nothing recv()s."""
        dest = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'running') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute(
            """INSERT INTO jorb_mailbox (dest_job_id, topic, message, created_at)
               VALUES ($1, 'nobody-reads-this', '{}', now() - interval '2 days')""",
            dest,
        )

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)["mailbox"]
        assert found.pair == ("WARN", "1 unread mailbox message(s) older than a day")
        assert "durable delivery is the contract" in found.hint

    async def test_fresh_unread_mail_passes(self, database_url, db_pool, unique_queue):
        dest = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'running') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute(
            """INSERT INTO jorb_mailbox (dest_job_id, topic, message)
               VALUES ($1, 'about-to-be-read', '{}')""",
            dest,
        )

        found = await findings_for(database_url)

        assert found["mailbox"].pair == ("PASS", "no unread mail older than a day")


# ============================================================================
# Dead letters
# ============================================================================


class TestDoctorDLQ:
    async def test_crashed_job_warns(self, database_url, db_pool, unique_queue):
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, error_message, error_count)
               VALUES ('pyjobby_tests.dxe_jobs.FailJob', $1, 'dead_lettered', 'boom', 3)""",
            unique_queue,
        )

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        found = doctor_findings(result.stdout)
        assert found["dead_letters"].pair == (
            "WARN",
            "1 dead-lettered job(s) (inspect: hyper jobs dead-letters list)",
        )
        assert not [n for n, f in found.items() if f.status == "FAIL"]

    async def test_empty_dead_letters_passes(self, database_url, db_pool, unique_queue):
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1, 'finished')""",
            unique_queue,
        )

        found = await findings_for(database_url)

        assert found["dead_letters"].pair == ("PASS", "no dead-lettered jobs")

    async def test_dead_letters_count_from_a_real_crashed_job(
        self, database_url, db_pool, live_worker, unique_queue
    ):
        """A job the REAL worker dead-letters is what doctor counts."""

        await live_worker(max_attempts=0)
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, kwargs, max_attempts)
               VALUES ('pyjobby_tests.dxe_jobs.FailJob', $1, '{}', 0)
               RETURNING id""",
            unique_queue,
        )
        await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=20)

        result = await asyncio.wait_for(
            run_admin_doctor(database_url), timeout=event_wait_ceiling()
        )

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["dead_letters"].pair == (
            "WARN",
            "1 dead-lettered job(s) (inspect: hyper jobs dead-letters list)",
        )


# ============================================================================
# Overdue schedules
# ============================================================================


async def insert_schedule(
    pool, name: str, *, next_run_at_age: timedelta, enabled: bool = True
) -> int:
    return await pool.query_val(
        """INSERT INTO jorb_schedule
               (name, job_name, cron, enabled, next_run_at)
           VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', '*/5 * * * *', $2,
                   now() - $3::interval)
           RETURNING id""",
        name,
        enabled,
        next_run_at_age,
    )


class TestDoctorSchedules:
    async def test_overdue_enabled_schedule_warns(self, database_url, db_pool, test_id):
        await insert_schedule(db_pool, test_id, next_run_at_age=timedelta(minutes=10))

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["schedules"].pair == (
            "WARN",
            "1 enabled schedule(s) overdue by >5m (is a scheduler running: `hyper jobs scheduler`, or an application's <queue>.housekeeping?)",
        )

    async def test_disabled_overdue_schedule_is_ignored(
        self, database_url, db_pool, test_id
    ):
        await insert_schedule(
            db_pool, test_id, next_run_at_age=timedelta(days=1), enabled=False
        )

        result = await run_admin_doctor(database_url)

        assert result.exit_code == 0, result.output
        assert doctor_findings(result.stdout)["schedules"].pair == (
            "PASS",
            "no overdue schedules",
        )

    async def test_within_five_minute_grace_period_passes(
        self, database_url, db_pool, test_id
    ):
        await insert_schedule(db_pool, test_id, next_run_at_age=timedelta(minutes=1))

        found = await findings_for(database_url)

        assert found["schedules"].pair == ("PASS", "no overdue schedules")

    async def test_overdue_schedules_are_counted(self, database_url, db_pool, test_id):
        await insert_schedule(
            db_pool, f"{test_id}_a", next_run_at_age=timedelta(hours=1)
        )
        await insert_schedule(
            db_pool, f"{test_id}_b", next_run_at_age=timedelta(hours=2)
        )
        await insert_schedule(
            db_pool, f"{test_id}_c", next_run_at_age=timedelta(hours=3), enabled=False
        )

        found = await findings_for(database_url)

        assert found["schedules"].pair == (
            "WARN",
            "2 enabled schedule(s) overdue by >5m (is a scheduler running: `hyper jobs scheduler`, or an application's <queue>.housekeeping?)",
        )

    async def test_a_schedule_the_engine_disabled_is_named_with_its_reason(
        self, database_url, db_pool, test_id
    ):
        """A schedule the engine switched off (disable_after_failures, a
        refused firing, an unevaluatable timing) fires nothing and nothing
        else says so; an operator's own pause (no disabled_reason) is not
        reported."""
        engine = await insert_schedule(
            db_pool, f"{test_id}_engine", next_run_at_age=timedelta(0), enabled=False
        )
        await db_pool.execute(
            "UPDATE jorb_schedule SET disabled_reason = $2 WHERE id = $1",
            engine,
            "Disabled after 5 of its jobs dead-lettered in a row (threshold: 5)",
        )
        await insert_schedule(
            db_pool, f"{test_id}_paused", next_run_at_age=timedelta(0), enabled=False
        )

        found = await findings_for(database_url)

        assert found["schedules"].status == "WARN"
        assert found["schedules"].message == (
            f"1 schedule(s) disabled by the engine -- {test_id}_engine: Disabled "
            "after 5 of its jobs dead-lettered in a row (threshold: 5)"
        )
        assert "schedules enable" in found["schedules"].hint


# ============================================================================
# Exit code composition
# ============================================================================


class TestDoctorExitCode:
    async def test_many_warnings_still_exit_zero(
        self, database_url, db_pool, unique_queue
    ):
        await insert_queued(db_pool, unique_queue, count=2)
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, error_message)
               VALUES ('pyjobby_tests.dxe_jobs.FailJob', $1, 'dead_lettered', 'boom')""",
            unique_queue,
        )
        await insert_schedule(db_pool, unique_queue, next_run_at_age=timedelta(hours=1))

        result = await run_admin_doctor(database_url, "--max-depth", "1")

        statuses = {n: f.status for n, f in doctor_findings(result.stdout).items()}
        assert statuses["queues"] == "WARN"
        assert statuses["dead_letters"] == "WARN"
        assert statuses["schedules"] == "WARN"
        assert statuses["workers"] == "WARN"
        assert "FAIL" not in statuses.values()
        assert result.exit_code == 0, result.output

    async def test_one_fail_beats_all_passes_and_warns(
        self, scratch_db: ScratchFactory
    ):
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP TRIGGER jorb_done_notify ON jorb")
            await conn.execute(
                """INSERT INTO jorb (job_name, queue, state, error_message)
                   VALUES ('pyjobby_tests.dxe_jobs.FailJob', 'default', 'dead_lettered', 'boom')"""
            )
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        found = doctor_findings(result.stdout)
        assert found["database"].pair == ("PASS", "database connected")
        assert found["triggers"].pair == (
            "FAIL",
            "triggers not as declared: jorb_done_notify on jorb: missing",
        )
        assert found["dead_letters"].status == "WARN"
        assert result.exit_code == 1, result.output


# ============================================================================
# The platform's formats
# ============================================================================

#: One line of the platform's CI report for this category.
_CI_LINE = immortal(re.compile(r"^(PASS|WARN|FAIL|SKIP)  jobs/(\w+): (.*)\Z"))


class TestDoctorFormats:
    """--json, --ci and the terminal report are the SAME findings.

    A CI job scrapes the JSON or the CI lines, a person reads the terminal:
    every format must carry every check, in the same order, with the same
    message -- and the exit code must not change with the format.
    """

    async def _crashed(self, db_pool) -> None:
        await db_pool.execute(
            """INSERT INTO jorb (job_name, queue, state, error_message)
               VALUES ('pyjobby_tests.dxe_jobs.FailJob', 'default', 'dead_lettered', 'boom')"""
        )

    async def test_ci_lines_match_the_json_check_for_check(self, database_url, db_pool):
        await self._crashed(db_pool)

        payload = await run_admin_doctor(database_url)
        ci = await run_cli("--database", database_url, "doctor", "--ci")

        assert ci.exit_code == payload.exit_code == 0
        lines = [m.groups() for m in map(_CI_LINE.match, ci.stdout.splitlines()) if m]
        assert [(name, status, message) for status, name, message in lines] == [
            (name, *pair) for name, pair in parse_checks(payload.stdout).items()
        ]
        assert (
            "WARN",
            "dead_letters",
            "1 dead-lettered job(s) (inspect: hyper jobs dead-letters list)",
        ) in (lines)

    async def test_the_terminal_report_carries_every_message_and_warn_hint(
        self, database_url, db_pool, unique_queue
    ):
        await insert_worker(db_pool, unique_queue, capabilities=("cpu",))
        await insert_queued(db_pool, unique_queue, capability="gpu")

        payload = await run_admin_doctor(database_url)
        text = await run_cli("--database", database_url, "doctor")

        assert text.exit_code == payload.exit_code
        found = doctor_findings(payload.stdout)
        for name, finding in found.items():
            assert finding.message in text.stdout, name
        assert found["unclaimable"].status == "WARN"
        assert doctor.DOCTOR_UNCLAIMABLE_REMEDY in text.stdout

    async def test_a_failing_report_is_still_json_and_still_exits_one(
        self, scratch_db: ScratchFactory
    ):
        damaged = await scratch_db()
        conn = await pjdb.open_database(damaged)
        try:
            await conn.execute("DROP TRIGGER jorb_done_notify ON jorb")
        finally:
            await conn.disconnect()

        result = await run_admin_doctor(damaged)

        assert result.exit_code == 1
        triggers = doctor_findings(result.stdout)["triggers"]
        assert triggers.status == "FAIL"
        assert "jorb_done_notify" in triggers.message

    async def test_an_unreachable_database_still_reports_json(self, database_url):
        with reserved_unused_port() as port:
            result = await run_admin_doctor(
                url_variant(database_url, host="127.0.0.1", port=port)
            )

        assert result.exit_code == 1
        report = json.loads(result.stdout)
        assert report["summary"]["failed"] == 1
        assert doctor_findings(result.stdout)["database"].pair == (
            "FAIL",
            "database unreachable",
        )
