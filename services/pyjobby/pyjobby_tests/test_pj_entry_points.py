"""
Tests for pj.py entry points and `hyper jobs worker` (schema v1).

Tests the worker launcher command (flags, config loading, real subprocess
launches through the installed `hyper`) and the claim statement — with live
database operations. How the fleet stops, exits and builds its workers is
pyjobby_tests/test_fleet.py.
"""

import asyncio
import contextlib
import os
import secrets
import signal
import subprocess
from importlib import metadata
from pathlib import Path

import pytest
import pytest_asyncio
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs import schema
from hyperdjango.jobs.config import JobsConfig, load_jobs_config
from hyperdjango.jobs.pj import STMTS, Worker
from hyperdjango.jobs.procs import write_config_toml
from hyperdjango.procsignal import signal_owned_group

from pyjobby_tests.utils.cli import jobs_cli, url_variant

from .conftest import wait_for_job_state
from .ops.conftest import command_argv
from .schema_fixtures import ScratchSchemas

REPO_ROOT = Path(__file__).resolve().parent.parent


def run_workit_briefly(args: list[str], cwd: Path, timeout: float = 2) -> bool:
    """Launch the `hyper jobs worker` command with <args> in its own process group, kill
    the WHOLE group after `timeout`, and report whether it was still ALIVE
    at the kill — i.e. it started and survived its flags rather than dying
    on argument parsing or config loading. Callers must assert on that:
    a launch test that checks nothing passes identically for a launcher
    that exits instantly on a TypeError.

    subprocess.run(timeout=...) only kills the direct child (the `uv`
    wrapper), and the fleet behind it would keep claiming jobs from later
    tests. A process-group kill reaps every descendant."""
    proc = subprocess.Popen(
        command_argv("worker", *args),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        proc.wait(timeout=timeout)
        alive_at_kill = False  # it exited on its own — startup failed
    except subprocess.TimeoutExpired:
        alive_at_kill = True  # still running when we came to kill it
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            signal_owned_group(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
    return alive_at_kill


def run_workit(args: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    """Run the `hyper jobs worker` command with <args> TO COMPLETION and return it.

    For the launches that are supposed to END on their own — a preflight
    refusal, a fleet that died. Its own process group is killed if it does
    not, so a launcher that hangs fails the test instead of leaking workers
    into the next one.
    """
    proc = subprocess.Popen(
        command_argv("worker", *args),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=REPO_ROOT,
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            signal_owned_group(proc, signal.SIGKILL)
        output, _ = proc.communicate(timeout=10)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, output, "")


@pytest.fixture
def live_launch(database_url, tmp_path) -> list[str]:
    """The launch arguments for THIS file's database: a config file (which
    names no database) and ``--database``.

    Every launch that has to get PAST the startup preflight needs them: the
    repo's own jobs.toml is the sample operators copy, not a live
    deployment, and the database is the one the runner leased this file.
    """
    config = write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))
    return ["--config", str(config), "--database", database_url]


@pytest_asyncio.fixture
async def scratch(database_url):
    """Throwaway schemas in this file's database, all dropped when the test
    ends."""
    async with ScratchSchemas(database_url) as factory:
        yield factory


# ============================================================================
# Test the startup preflight
# ============================================================================


class TestWorkitPreflight:
    """`hyper jobs worker` answers "can I use this database?" ONCE, itself, before forking.

    Without it, an unreachable database or a missing schema became N child
    processes logging from inside a retry loop while the launcher sat there
    looking healthy and — when the workers died outright — exited 0.
    """

    def test_an_unreachable_database_exits_2_naming_the_target(self, tmp_path):
        config = write_config_toml(
            tmp_path / "jobs.toml", job_packages=("pyjobby_tests",)
        )
        # port 1 is privileged and unbound: connection refused, now
        unreachable = (
            "postgresql://nobody:hunter2-must-not-be-logged@127.0.0.1:1/pyjobby"
        )

        result = run_workit(
            [
                "--config",
                str(config),
                "--database",
                unreachable,
                "--workers",
                "1",
            ]
        )

        assert result.returncode == 2, result.stdout
        assert "127.0.0.1:1/pyjobby" in result.stdout
        assert "hunter2" not in result.stdout, "the password reached the log"

    @pytest.mark.asyncio
    async def test_a_database_without_the_schema_exits_2_naming_the_remedy(
        self, scratch, tmp_path
    ):
        """Reachable, empty, and therefore useless: every worker would have
        died on its first prepared statement."""
        empty = await scratch.create(install=False)
        config = write_config_toml(
            tmp_path / "jobs.toml", job_packages=("pyjobby_tests",)
        )

        result = run_workit(
            ["--config", str(config), "--database", empty.url, "--workers", "1"]
        )

        assert result.returncode == 2, result.stdout
        assert empty.schema in result.stdout
        assert schema.SETUP_REMEDY in result.stdout

    def test_a_fleet_that_all_died_exits_non_zero(self, database_url, tmp_path):
        """The database is fine; the workers are not.

        `hyper jobs worker` used to swallow every worker exception ("what went wrong now?")
        and then exit 0 unconditionally, so a fleet in which every process
        died at startup was reported as a success — to systemd, to the deploy
        script, to everything that reads an exit code. The crash here is a
        real misconfiguration: the fleet's database role can read the schema
        (so the startup preflight passes) but was never granted INSERT on the
        worker registry, so every worker fails registering itself."""
        config = write_config_toml(
            tmp_path / "jobs.toml", job_packages=("pyjobby_tests",)
        )
        role = f"pj_noreg_{secrets.token_hex(4)}"

        async def as_superuser(*statements: str) -> None:
            database = await pjdb.open_database(database_url, min_size=1, max_size=2)
            try:
                schema_name = await database.query_val("SELECT current_schema()")
                await database.execute_script(
                    [s.format(role=role, schema=schema_name) for s in statements]
                )
            finally:
                await database.disconnect()

        asyncio.run(
            as_superuser(
                'CREATE ROLE "{role}" LOGIN',
                'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
                'GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"',
                'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{schema}" TO "{role}"',
            )
        )
        try:
            result = run_workit(
                [
                    "--config",
                    str(config),
                    "--database",
                    url_variant(database_url, user=role),
                    "--workers",
                    "2",
                ]
            )
        finally:
            asyncio.run(as_superuser('DROP OWNED BY "{role}"', 'DROP ROLE "{role}"'))

        assert result.returncode == 1, result.stdout
        assert "[worker 0 on queue default] crashed" in result.stdout
        assert "2 of 2 worker(s) failed" in result.stdout


# ============================================================================
# Test CLI Entry Point
# ============================================================================


class TestWorkitCLI:
    """Test the workit CLI command."""

    def test_workit_version_flag(self):
        """`hyper jobs version` prints the platform's version: the engine is
        part of the platform and has none of its own."""
        result = jobs_cli(["version"])

        assert result.exit_code == 0
        assert result.stdout.strip() == f"hyperdjango {metadata.version('hyperdjango')}"

    def test_workit_config_not_found(self):
        """A file named with -c that is not there is a startup precondition
        (exit 2) naming the file, and starts nothing."""
        result = jobs_cli(["worker", "--config", "/nonexistent/path/config.py"])

        assert result.exit_code == 2
        assert "/nonexistent/path/config.py" in result.output

    def test_workit_help(self):
        """Test --help shows current usage information."""
        result = jobs_cli(["worker", "--help"])

        assert result.exit_code == 0
        assert "--queue" in result.output
        assert "--workers" in result.output
        assert "--max-attempts" in result.output
        assert "--default-timeout-seconds" in result.output
        assert "--poll-interval-seconds" in result.output
        # recovery flags are gone: dead-worker recovery lives in the
        # monitor via the jorb_worker registry, not in the worker CLI
        assert "--recovery-timeout" not in result.output
        assert "--no-recovery" not in result.output

    def test_workit_removed_recovery_flags_rejected(self):
        """The old recovery flags are no longer accepted."""
        for flag in (["--no-recovery"], ["--recovery-timeout", "300"]):
            result = jobs_cli(["worker", *flag, "--config", "/nonexistent"])
            assert result.exit_code == 2, f"{flag} should be a usage error"
            assert "unknown argument" in result.output.lower()

    def test_workit_default_options(self):
        """Test default option values are set correctly."""
        # Run with a non-existent config to trigger early exit
        # This still validates the option parsing
        result = jobs_cli(["worker", "--config", "/nonexistent/nonexistent_jobs.toml"])

        # the options parse; the missing file is the startup precondition
        assert result.exit_code == 2
        assert "does not exist" in result.output

    def test_workit_custom_max_retries(self):
        """Test --max-attempts option parsing."""
        result = jobs_cli(
            ["worker", "--max-attempts", "20", "--config", "/nonexistent"]
        )

        # the option parses; the missing file is the startup precondition
        assert result.exit_code == 2
        assert "does not exist" in result.output


# ============================================================================
# Test the claim statement
# ============================================================================


class TestClaimStatement:
    """The claim runs as one statement on the worker's Database."""

    @pytest.mark.asyncio
    async def test_claim_returns_a_list_empty_when_nothing_is_claimable(
        self, db_pool, unique_queue
    ):
        """The claim answers a list of rows (empty when nothing is claimable)."""
        system = Worker(
            database_url=db_pool.url,
            qname=unique_queue,
            capabilities=("test",),
            fleet_index=555,
            poll_interval_seconds=0.1,
            database=db_pool,
            job_packages=("pyjobby_tests",),
        )

        # schema v1 claim: 7 parameters, last is the advertised app version
        result = await system.database.query(
            STMTS["claim"],
            os.getpid(),
            "testhost",
            unique_queue,
            ["test"],
            1000,
            None,
            None,
        )
        assert isinstance(result, list)
        assert result == []


# ============================================================================
# Test Job Processing Counters
# ============================================================================


class TestJobProcessingCounters:
    """Test job processing counters in run loop."""

    @pytest.mark.asyncio
    async def test_processed_counter_increments(
        self, live_worker, unique_queue, db_pool
    ):
        """Test that the processed counter increments for each job."""
        system = await live_worker()

        job_ids = [
            await db_pool.query_val(
                """INSERT INTO jorb (job_name, kwargs, queue)
                   VALUES ($1, $2, $3) RETURNING id""",
                "pyjobby_tests.dxe_jobs.OkJob",
                {"x": i},
                unique_queue,
            )
            for i in range(3)
        ]

        for job_id in job_ids:
            await wait_for_job_state(db_pool, job_id, ("finished",))

        finished = await db_pool.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'finished'",
            unique_queue,
        )
        assert finished == 3
        assert system.processed == 3
        assert system.errors == 0


# ============================================================================
# Test workit CLI with Valid Config (real subprocess launches)
# ============================================================================


class TestWorkitCLIWithConfig:
    """Test workit CLI with valid configuration.

    The config is written from THIS session's connection parameters rather
    than read from the repo's `jobs.toml`: that file is the sample an
    operator copies (its password is a `${ENV_VAR}` reference to a database
    that need not exist here), and a launch test pointed at it proves
    nothing about the flags it is passing — the launcher now refuses at the
    preflight before it ever parses them.
    """

    def test_workit_loads_config_and_exits_quickly(self, live_launch):
        """Test workit loads config and launches successfully."""
        # Run workit with a very short timeout to just test startup
        # Use --workers=1 for minimal spawning
        assert run_workit_briefly(
            [*live_launch, "--workers", "1"],
            cwd=REPO_ROOT,
        )

        # Process group is killed by the helper, which is expected
        # We just want to verify it starts correctly

    def test_workit_with_multiple_queues(self, live_launch):
        """Two queues at --workers 3 is six workers, three per queue —
        the flag is PER QUEUE (behavior proven with registry assertions in
        test_entry_points; this only checks the launcher survives the
        invocation)."""
        assert run_workit_briefly(
            [
                *live_launch,
                "--queue",
                "high",
                "--queue",
                "low",
                "--workers",
                "3",
            ],
            cwd=REPO_ROOT,
        )

    def test_workit_with_capabilities(self, live_launch):
        """Test workit with capability options."""
        assert run_workit_briefly(
            [
                *live_launch,
                "--capabilities",
                "gpu",
                "--capabilities",
                "memory-16g",
                "--workers",
                "1",
            ],
            cwd=REPO_ROOT,
        )

    def test_workit_with_sys_path_option(self, live_launch):
        """Test workit with extra sys.path entries."""
        assert run_workit_briefly(
            [
                *live_launch,
                "--sys-path",
                "/tmp",
                "--sys-path",
                "/var",
                "--workers",
                "1",
            ],
            cwd=REPO_ROOT,
        )


# ============================================================================
# Test the configuration workit reads
# ============================================================================


class TestConfigIntegration:
    """The configuration workit reads, from the file the harness writes."""

    def test_the_written_config_loads(self, tmp_path):
        """workit's keys come back from a file that declares them (the
        database is not one of them: it is the platform's)."""
        config_path = write_config_toml(
            tmp_path / "jobs.toml",
            priority_ceiling=5,
            job_packages=("pyjobby_tests",),
        )

        config = load_jobs_config(str(config_path))

        assert config.priority_ceiling == 5
        assert config.declared_app_version is None
        assert config.liveness_grace_seconds == JobsConfig().liveness_grace_seconds
