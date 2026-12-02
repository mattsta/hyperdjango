"""Failure-path tests for the `hyper jobs` command groups.

Everything here is a mistake an operator makes under pressure: a config
file that isn't there, a database URL naming the wrong database, a job id
that no longer exists, retrying a job that isn't retriable, a typo'd limit
value. Each test pins the EXIT CODE and the MESSAGE, because "it printed
something red" is not a contract -- scripts and runbooks branch on the
exit status.

Operator-facing failures print their message AND exit non-zero -- every
one of them, so `hyper jobs ... && next-step` is safe to write.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta

import pytest
import pytest_asyncio
from hyperdjango.db import DatabaseError
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs import schema
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.procs import write_config_toml

from pyjobby_tests.conftest import reserved_unused_port
from pyjobby_tests.schema_fixtures import ScratchSchema, ScratchSchemas
from pyjobby_tests.utils.cli import run_cli, url_variant

pytestmark = pytest.mark.asyncio

# No job/DAG row ever reaches this id: the tables are emptied before each
# test and their identity sequences start at 1.
MISSING_ID = 999_999_999

#: A database name nothing creates: the "wrong database" an operator typed.
NO_SUCH_DATABASE = "pj_no_such_db"


async def make_job(pool, queue: str, state: str, **cols) -> int:
    """Insert one job row directly in the given state."""
    return await pool.query_val(
        """INSERT INTO jorb (job_name, queue, state, error_message, error_count)
           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        cols.get("job_name", "pyjobby_tests.dxe_jobs.OkJob"),
        queue,
        state,
        cols.get("error_message"),
        cols.get("error_count", 0),
    )


#: What ``scratch_db(stale=True)`` takes out of a current install: the
#: objects the stale-message tests probe.
STALE_DDL = (
    "DROP TABLE jorb_tag",
    "ALTER TABLE jorb DROP COLUMN claimed_at",
    "ALTER TABLE jorb_worker DROP COLUMN job_threads",
    "DROP FUNCTION jorb_claim",
)


@pytest_asyncio.fixture
async def scratch_db(
    database_url: str,
) -> AsyncIterator[Callable[..., Awaitable[ScratchSchema]]]:
    """Factory for throwaway pyjobby installs (a SCHEMA each, in the file's
    database), dropped at teardown."""
    async with ScratchSchemas(database_url, prefix="pj_err") as factory:

        async def _make(*, schema: bool = False, stale: bool = False) -> ScratchSchema:
            """`stale=True` installs the current schema and then drops the
            objects the stale-message tests probe: an install at a different
            shape than the one this release addresses."""
            scratch = await factory.create(install=schema or stale)
            if stale:
                database = await factory.open(scratch)
                await database.execute_script(list(STALE_DDL))
                await database.disconnect()
            return scratch

        yield _make


# ============================================================================
# --config failures
# ============================================================================


class TestConfigFile:
    """The config file holds deployment facts (the ceiling, the liveness
    grace), never the database. A file the reader cannot use is warned
    about by name when the operator named it -- it is not a database
    failure -- and a file whose ``[db_params]`` the driver cannot honour
    table fails the command by name."""

    async def test_valid_config_file_is_used(self, tmp_path, database_url):
        """Control case: the --config path really works, so the failures below
        are about the failure, not about a broken config loader."""
        conf = write_config_toml(
            tmp_path / "jobs.toml",
            priority_ceiling=DEFAULT_PRIORITY_CEILING,
            job_packages=("pyjobby_tests",),
        )

        result = await run_cli(
            "--config", str(conf), "--database", database_url, "jobs", "list"
        )

        assert result.exit_code == 0, result.output
        assert "No jobs found" in result.output
        assert result.stderr == ""

    async def test_python_config_is_refused_by_name(self, tmp_path, database_url):
        """A .py config is an executable-config format; the loader refuses
        it with the migration hint rather than executing it, and the command
        does not run on defaults the file was meant to override."""
        marker = tmp_path / "executed"
        conf = tmp_path / "pyjobby.conf.py"
        conf.write_text(f"open({str(marker)!r}, 'w').close()\n")

        result = await run_cli(
            "--config", str(conf), "--database", database_url, "jobs", "list"
        )

        assert not marker.exists()
        assert f"Cannot use config file {conf}" in result.stderr
        assert "is a Python file; a jobs config is TOML" in result.stderr
        assert "never executed" in result.stderr
        assert result.exit_code == 1, result.output
        assert "No jobs found" not in result.output

    async def test_missing_named_config_file_is_named_not_blamed_on_the_database(
        self, tmp_path, database_url
    ):
        missing = tmp_path / "absent.toml"

        result = await run_cli(
            "--config", str(missing), "--database", database_url, "jobs", "list"
        )

        # A config problem is reported as a config problem, and refused: the
        # operator is told which file could not be read and why, and the command
        # does not run on defaults instead. It is NOT a database failure.
        assert result.stderr.startswith(f"Error: Cannot use config file {missing}")
        assert f"'{missing}' doesn't exist" in result.stderr
        assert "Failed to connect" not in result.stderr
        assert result.exit_code == 1, result.output
        assert "No jobs found" not in result.output

    async def test_no_database_configured_exits_one(self, tmp_path, monkeypatch):
        """Nothing resolves a database: no --database, none of the
        platform's locators in the environment, no .env in the working
        directory. A config that declares only deployment facts does not
        stand in for one."""
        conf = tmp_path / "nodb.toml"
        conf.write_text("priority_ceiling = 900\n")
        for name in ("HYPER_DATABASE_URL", "DATABASE_URL", "PGDATABASE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(tmp_path)

        result = await run_cli("--config", str(conf), "jobs", "list")

        assert result.exit_code == 1
        assert "Error: No database configured" in result.stderr
        assert f"Error: {pjdb.NO_JOBS_DATABASE_HINT}" in result.stderr
        assert "Failed to connect" not in result.stderr

    async def test_a_db_params_key_the_driver_cannot_honour_is_refused_by_name(
        self, tmp_path, database_url
    ):
        """A ``[db_params]`` key with no connection-parameter equivalent fails
        the command, by name and why, even with a database URL that works: a
        file that LOOKS like it configures the connection, and does not, sends
        an operator to the wrong system."""
        conf = tmp_path / "unhonoured.toml"
        conf.write_text("[db_params]\nstatement_cache_size = 100\n")

        result = await run_cli(
            "--config", str(conf), "--database", database_url, "queues", "list"
        )

        assert result.exit_code == 1
        assert f"Cannot use config file {conf}" in result.stderr
        assert "'statement_cache_size' is not a connection parameter" in result.stderr
        assert "Failed to connect" not in result.stderr

    async def test_config_with_invalid_toml_is_named(self, tmp_path, database_url):
        """Config is DATA now: the failure mode is a parse error at a line,
        never arbitrary code raising during import."""
        conf = tmp_path / "broken.toml"
        conf.write_text("= this is not toml\n")

        result = await run_cli(
            "--config", str(conf), "--database", database_url, "jobs", "list"
        )

        assert f"Cannot use config file {conf}" in result.stderr
        assert f"Failed to parse config file {conf}:" in result.stderr
        assert "Failed to connect" not in result.stderr
        assert result.exit_code == 1, result.output

    async def test_unreadable_config_file_is_named(self, tmp_path, database_url):
        if os.geteuid() == 0:
            pytest.skip("root ignores file permissions, so 000 is still readable")
        conf = tmp_path / "locked.toml"
        conf.write_text("priority_ceiling = 900\n")
        conf.chmod(0o000)
        try:
            result = await run_cli(
                "--config", str(conf), "--database", database_url, "jobs", "list"
            )
        finally:
            conf.chmod(0o600)

        assert f"Cannot use config file {conf}" in result.stderr
        assert f"Failed to read config file: {conf}:" in result.stderr
        assert "Permission denied" in result.stderr
        assert "Failed to connect" not in result.stderr
        assert result.exit_code == 1, result.output

    async def test_an_absent_default_config_is_silent(
        self, tmp_path, monkeypatch, database_url
    ):
        """The ordinary run names no config at all, and the default
        ./jobs.toml need not exist: a stale or missing file cannot block
        an emergency, and nothing is printed about a file nobody named."""
        monkeypatch.chdir(tmp_path)

        result = await run_cli("--database", database_url, "jobs", "list")

        assert result.exit_code == 0, result.output
        assert "No jobs found" in result.output
        assert result.stderr == ""


# ============================================================================
# --database failures
# ============================================================================


class TestBadDatabaseUrl:
    CONNECT_FAILURE = "Error: Failed to connect to the database at "

    async def test_malformed_url_exits_one(self):
        result = await run_cli("--database", "not-a-dsn", "jobs", "list")

        assert result.exit_code == 1
        assert f"{self.CONNECT_FAILURE}not-a-dsn:" in result.stderr
        assert "Traceback" not in result.output

    async def test_unreachable_port_exits_one(self, database_url):
        # the port stays reserved until the assertion: sampling one and
        # letting it go hands the next xdist worker a real listener to hit
        with reserved_unused_port() as port:
            bad = url_variant(database_url, host="127.0.0.1", port=port)

            result = await run_cli("--database", bad, "queues", "list")

        assert result.exit_code == 1
        assert f"{self.CONNECT_FAILURE}" in result.stderr
        assert f"127.0.0.1:{port}" in result.stderr

    async def test_unknown_database_exits_one(self, database_url):
        bad = url_variant(database_url, database=NO_SUCH_DATABASE)

        result = await run_cli("--database", bad, "stats")

        assert result.exit_code == 1
        assert self.CONNECT_FAILURE in result.stderr
        assert f'database "{NO_SUCH_DATABASE}" does not exist' in result.stderr

    async def test_unknown_role_exits_one(self, database_url):
        # NOTE: an authentication *failure* (wrong password) is not testable on
        # a host whose pg_hba.conf trusts local connections; an unknown role
        # exercises the same connection-error handler. What the server SAYS
        # about it is the server's business and differs by auth method --
        # trust answers 'role ... does not exist', scram answers 'password
        # authentication failed for user ...' -- so the assertion is the
        # handler's framing plus the role name, not the server's sentence.
        bad = url_variant(database_url, user="pj_no_such_role", password="whatever")

        result = await run_cli("--database", bad, "workers", "list")

        assert result.exit_code == 1
        assert self.CONNECT_FAILURE in result.stderr
        assert "pj_no_such_role" in result.stderr
        # the password the URL carries is never printed
        assert "whatever" not in result.stderr

    async def test_every_group_fails_the_same_way(self, database_url):
        """One broken URL, one shared handler: no group swallows the error."""
        bad = url_variant(database_url, database=NO_SUCH_DATABASE)
        commands = (
            ("jobs", "list"),
            ("jobs", "inspect", "1"),
            ("queues", "list"),
            ("queues", "stats"),
            ("workers", "stats"),
            ("dead-letters", "list"),
            ("schedules", "list"),
            ("dags", "runs"),
            ("db", "status"),
            ("stats",),
        )
        for command in commands:
            result = await run_cli("--database", bad, *command)
            assert result.exit_code == 1, f"{command}: {result.output}"
            assert f'database "{NO_SUCH_DATABASE}" does not exist' in result.stderr, (
                command
            )


# ============================================================================
# jobs: unknown ids
# ============================================================================


class TestJobsUnknownId:
    async def test_inspect_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "inspect", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_inspect_json_also_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "inspect", str(MISSING_ID), "--json"
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr
        assert result.stdout == ""

    async def test_cancel_exits_one(self, database_url):
        """cancel/retry/rerun answer one refusal for "missing" and "wrong
        state" alike, so the message names both -- an operator must not have
        to guess which one they hit."""
        result = await run_cli(
            "--database", database_url, "jobs", "cancel", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_retry_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: no job {MISSING_ID}\n" in result.stderr

    async def test_rerun_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "rerun", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_fork_exits_one(self, database_url):
        """A fork of a job that is not there is a refusal like any other —
        and it names the id rather than the SQL that could not find it."""
        result = await run_cli(
            "--database", database_url, "jobs", "fork", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_fork_from_failure_exits_one(self, database_url):
        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "fork",
            str(MISSING_ID),
            "--from-failure",
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_rerun_resume_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "rerun", str(MISSING_ID), "--resume"
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_delete_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "delete", str(MISSING_ID), "--yes"
        )

        assert result.exit_code == 1
        assert f"Error: Job {MISSING_ID} not found" in result.stderr

    async def test_history_is_not_an_error(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "history", str(MISSING_ID)
        )

        # NOTE: read-only introspection of a missing job exits 0 (an absent job
        # and a job with no transitions are indistinguishable here).
        assert result.exit_code == 0, result.output
        assert f"No history for job {MISSING_ID}" in result.output
        assert "Error" not in result.output

    async def test_history_json_is_an_empty_array(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "history", str(MISSING_ID), "--json"
        )

        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == "[]"

    async def test_steps_is_not_an_error(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "steps", str(MISSING_ID)
        )

        assert result.exit_code == 0, result.output
        assert f"No step checkpoints for job {MISSING_ID}" in result.output

    async def test_steps_json_is_an_empty_array(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "steps", str(MISSING_ID), "--json"
        )

        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == "[]"

    async def test_delete_declined_at_the_prompt_changes_nothing(
        self, database_url, db_pool, unique_queue
    ):
        job_id = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "delete",
            str(job_id),
            input="n\n",
            terminal=True,
        )

        assert result.exit_code == 0, result.output
        assert "Cancelled" in result.output
        assert await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", job_id
        )


class TestJobsDeleteMany:
    """`jobs delete` takes as many ids as `jobs retry` and `jobs cancel`."""

    async def test_several_ids_are_deleted_with_a_per_id_line(
        self, database_url, db_pool, unique_queue
    ):
        ids = [await make_job(db_pool, unique_queue, "finished") for _ in range(3)]

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "delete",
            *[str(i) for i in ids],
            "--yes",
        )

        assert result.exit_code == 0, result.output
        for job_id in ids:
            assert f"Job {job_id} deleted" in result.output
        assert "Done: 3" in result.output
        assert (
            await db_pool.query_val(
                "SELECT COUNT(*) FROM jorb WHERE id = ANY($1::bigint[])", ids
            )
            == 0
        )

    async def test_a_missing_id_is_reported_and_exits_one(
        self, database_url, db_pool, unique_queue
    ):
        """The rest still go: a bulk verb reports per id and then fails."""
        job_id = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "delete",
            str(job_id),
            str(MISSING_ID),
            "--yes",
        )

        assert result.exit_code == 1
        assert f"Job {job_id} deleted" in result.output
        assert f"Error: Job {MISSING_ID} not found" in result.stderr
        assert "Done: 1" in result.output
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", job_id
        )

    async def test_one_prompt_covers_the_whole_list(
        self, database_url, db_pool, unique_queue
    ):
        """Declining once leaves every one of them alone."""
        ids = [await make_job(db_pool, unique_queue, "finished") for _ in range(2)]

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "delete",
            *[str(i) for i in ids],
            input="n\n",
            terminal=True,
        )

        assert result.exit_code == 0, result.output
        assert "Delete 2 job(s)?" in result.output
        assert "Cancelled" in result.output
        assert (
            await db_pool.query_val(
                "SELECT COUNT(*) FROM jorb WHERE id = ANY($1::bigint[])", ids
            )
            == 2
        )

    async def test_no_ids_at_all_is_a_usage_error(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "delete", "--yes")

        assert result.exit_code == 2


# ============================================================================
# jobs: wrong state
# ============================================================================


class TestJobsWrongState:
    @pytest.mark.parametrize("state", ["finished", "dead_lettered", "cancelled"])
    async def test_cancel_terminal_job_exits_one(
        self, database_url, db_pool, unique_queue, state
    ):
        job_id = await make_job(db_pool, unique_queue, state)

        result = await run_cli(
            "--database", database_url, "jobs", "cancel", str(job_id)
        )

        assert result.exit_code == 1
        assert (
            f"Error: Job {job_id} is {state}: it already has its outcome"
            in result.stderr
        )
        assert (
            await db_pool.query_val(
                "SELECT state::text FROM jorb WHERE id = $1", job_id
            )
            == state
        )

    @pytest.mark.parametrize("state", ["queued", "running", "finished"])
    async def test_retry_non_retriable_state_exits_one(
        self, database_url, db_pool, unique_queue, state
    ):
        job_id = await make_job(db_pool, unique_queue, state)

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(job_id)
        )

        assert result.exit_code == 1
        assert f"Error: job {job_id} is {state}, not a dead letter" in result.stderr

    async def test_retry_crashed_job_succeeds(
        self, database_url, db_pool, unique_queue
    ):
        """Control case: the rejection above is about the state, not the id."""
        job_id = await make_job(
            db_pool, unique_queue, "dead_lettered", error_message="boom", error_count=3
        )

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(job_id)
        )

        assert result.exit_code == 0, result.output
        assert f"Requeued 1 dead-lettered job(s): {job_id}" in result.output
        assert (
            await db_pool.query_val(
                "SELECT state::text FROM jorb WHERE id = $1", job_id
            )
            == "queued"
        )

    @pytest.mark.parametrize("state", ["queued", "running", "claimed"])
    async def test_rerun_non_terminal_job_exits_one(
        self, database_url, db_pool, unique_queue, state
    ):
        job_id = await make_job(db_pool, unique_queue, state)

        result = await run_cli("--database", database_url, "jobs", "rerun", str(job_id))

        assert result.exit_code == 1
        assert (
            f"Error: Job {job_id} is {state}: only a dead_lettered, cancelled, "
            "finished job is rerun" in result.stderr
        )

    async def test_bulk_retry_exits_one_when_every_job_failed(self, database_url):
        """The bulk path exits non-zero when any id was not requeued, so
        `hyper jobs dead-letters retry a b && next-step` cannot run after a
        failure."""
        a, b = MISSING_ID, MISSING_ID - 1

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(a), str(b)
        )

        assert result.exit_code == 1
        assert f"Error: no job {a}\n" in result.stderr
        assert f"Error: no job {b}\n" in result.stderr
        assert "Requeued 0 dead-lettered job(s)" in result.output

    async def test_bulk_retry_exits_zero_when_every_job_succeeded(
        self, database_url, db_pool, unique_queue
    ):
        """Control case: the exit code tracks the failures, not the batch."""
        a = await make_job(db_pool, unique_queue, "dead_lettered", error_count=2)
        b = await make_job(db_pool, unique_queue, "dead_lettered", error_count=1)

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(a), str(b)
        )

        assert result.exit_code == 0, result.output
        assert (
            f"Requeued 2 dead-lettered job(s): {min(a, b)}, {max(a, b)}"
            in result.output
        )
        assert "Error" not in result.output + result.stderr

    async def test_bulk_cancel_mixes_success_and_failure(
        self, database_url, db_pool, unique_queue
    ):
        """One bad id in the batch is still a failure: the per-job lines are
        unchanged, but the command exits 1."""
        good = await make_job(db_pool, unique_queue, "queued")
        done = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, "jobs", "cancel", str(good), str(done)
        )

        assert result.exit_code == 1
        assert f"Job {good} cancelled" in result.output
        assert (
            f"Error: Job {done} is finished: it already has its outcome"
            in result.stderr
        )
        assert "Done: 1" in result.output
        assert "Error:   Refused: 1" in result.stderr


# ============================================================================
# jobs: invalid filters
# ============================================================================


class TestJobsInvalidFilters:
    VALID_STATES = (
        "queued, claimed, running, waiting, finished, dead_lettered, cancelled"
    )

    async def test_unknown_state_filter_is_rejected_with_the_valid_states(
        self, database_url
    ):
        """A typo'd state never reaches the database: the operator gets
        the name they typed back plus the list of states that do exist."""
        result = await run_cli(
            "--database", database_url, "jobs", "list", "--state", "bogus"
        )

        # 2, not 1: the arguments were wrong, which is what the command framework itself
        # exits 2 for -- nothing was attempted against the database
        assert result.exit_code == 2
        assert "Error: Unknown job state: 'bogus'" in result.stderr
        assert f"Error: Valid states: {self.VALID_STATES}" in result.stderr
        assert not isinstance(result.exception, DatabaseError)
        assert "jorb_state_enum" not in result.stderr

    async def test_fork_refuses_two_ways_of_naming_the_same_thing(
        self, database_url, db_pool, unique_queue
    ):
        """--from-step and --from-failure both answer "where does the fork
        start", so passing both is a question with two answers. 2, not 1:
        nothing was attempted."""
        job_id = await make_job(db_pool, unique_queue, "dead_lettered")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "fork",
            str(job_id),
            "--from-step",
            "2",
            "--from-failure",
        )

        assert result.exit_code == 2
        assert "both name where to start; pass one" in result.stderr

    async def test_fork_refuses_the_pair_without_opening_a_connection(
        self, database_url
    ):
        """The refusal is about the operator's arguments, so it must not need
        a reachable database to be made -- and must not blame one.

        The check used to live INSIDE the async body, after get_api: pointed
        at a database that is down, `jobs fork ID --from-step 2
        --from-failure` reported a connection failure for a command that was
        never going to run. `jobs set-app-version` checks its own
        VERSION/--clear pair before the async body for this reason.
        """
        with reserved_unused_port() as port:
            unreachable = url_variant(database_url, host="127.0.0.1", port=port)

            result = await run_cli(
                "--database",
                unreachable,
                "jobs",
                "fork",
                "1",
                "--from-step",
                "2",
                "--from-failure",
            )

        assert result.exit_code == 2
        assert "both name where to start; pass one" in result.stderr
        assert "Failed to connect" not in result.stderr

    async def test_fork_past_the_recorded_steps_names_the_count(
        self, database_url, db_pool, unique_queue
    ):
        """The refusal an operator hits when they guess: it answers with the
        number they needed."""
        job_id = await make_job(db_pool, unique_queue, "dead_lettered")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "fork",
            str(job_id),
            "--from-step",
            "4",
        )

        assert result.exit_code == 1
        assert (
            f"Error: job {job_id} recorded 0 step(s), so a fork may start at "
            f"step 1 at the latest; got 4" in result.stderr
        )

    async def test_unknown_state_in_queues_clear_is_rejected_too(
        self, database_url, unique_queue, db_pool
    ):
        """The same guard runs before `queues purge` deletes anything."""
        job_id = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "purge",
            unique_queue,
            "--state",
            "bogus",
            "--yes",
        )

        assert result.exit_code == 2
        assert "Error: Unknown job state: 'bogus'" in result.stderr
        assert f"Error: Valid states: {self.VALID_STATES}" in result.stderr
        assert not isinstance(result.exception, DatabaseError)
        # rejected before any database work: the queue is untouched
        assert await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", job_id
        )

    @pytest.mark.parametrize(
        "state",
        [
            "queued",
            "claimed",
            "running",
            "waiting",
            "finished",
            "dead_lettered",
            "cancelled",
        ],
    )
    async def test_every_advertised_state_is_accepted(
        self, database_url, unique_queue, state
    ):
        """Control case: every state named in the rejection message works."""
        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "list",
            "--queue",
            unique_queue,
            "--state",
            state,
        )

        assert result.exit_code == 0, result.output
        assert "No jobs found" in result.output

    async def test_unmatched_filters_are_not_an_error(self, database_url, unique_queue):
        result = await run_cli(
            "--database", database_url, "jobs", "list", "--queue", unique_queue
        )

        assert result.exit_code == 0, result.output
        assert "No jobs found" in result.output


# ============================================================================
# dead_letters
# ============================================================================


class TestDlq:
    async def test_retry_unknown_job_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: no job {MISSING_ID}\n" in result.stderr

    @pytest.mark.parametrize("state", ["queued", "running", "finished", "cancelled"])
    async def test_retry_job_that_is_not_crashed_exits_one(
        self, database_url, db_pool, unique_queue, state
    ):
        job_id = await make_job(db_pool, unique_queue, state)

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(job_id)
        )

        assert result.exit_code == 1
        assert f"Error: job {job_id} is {state}, not a dead letter" in result.stderr
        assert (
            await db_pool.query_val(
                "SELECT state::text FROM jorb WHERE id = $1", job_id
            )
            == state
        )

    async def test_retry_crashed_job_resets_the_error_budget(
        self, database_url, db_pool, unique_queue
    ):
        job_id = await make_job(
            db_pool, unique_queue, "dead_lettered", error_message="boom", error_count=5
        )

        result = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(job_id)
        )

        assert result.exit_code == 0, result.output
        assert (
            f"Requeued 1 dead-lettered job(s): {job_id} (error counts reset to 0)"
            in result.output
        )
        row = await db_pool.query_one(
            "SELECT state::text AS state, error_count FROM jorb WHERE id = $1", job_id
        )
        assert (row["state"], row["error_count"]) == ("queued", 0)


# ============================================================================
# queues
# ============================================================================


class TestQueues:
    async def test_stats_is_fleet_wide_only(self, database_url, unique_queue):
        """`queues stats` has no per-queue option: `queues show NAME` is the
        single-queue view, with the pause/limit controls alongside. Two
        spellings of one question is how they drift."""
        result = await run_cli(
            "--database", database_url, "queues", "stats", "-q", unique_queue
        )

        assert result.exit_code == 2
        assert "unknown argument" in result.output.lower() + result.stderr.lower()

    async def test_stats_json_is_an_array_of_queues(
        self, database_url, unique_queue, db_pool
    ):
        await make_job(db_pool, unique_queue, "queued")

        result = await run_cli("--database", database_url, "queues", "stats", "--json")

        assert result.exit_code == 0, result.output
        stats = json.loads(result.stdout)
        assert isinstance(stats, list)
        assert unique_queue in {row["queue"] for row in stats}

    async def test_show_for_unknown_queue_says_so(self, database_url, unique_queue):
        result = await run_cli(
            "--database", database_url, "queues", "show", unique_queue
        )

        assert result.exit_code == 0, result.output
        assert f"Queue '{unique_queue}' has no jobs and no control row" in result.output

    async def test_show_json_for_unknown_queue_is_all_empty(
        self, database_url, unique_queue
    ):
        import json

        result = await run_cli(
            "--database", database_url, "queues", "show", unique_queue, "--json"
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"control": None, "stats": []}

    async def test_limits_for_unknown_queue_says_no_control_row(
        self, database_url, unique_queue
    ):
        result = await run_cli(
            "--database", database_url, "queues", "limits", unique_queue
        )

        assert result.exit_code == 0, result.output
        assert (
            f"Queue '{unique_queue}' has no control row "
            "(unpaused, unlimited defaults)" in result.output
        )

    async def test_limits_rejects_non_integer_max_active_jobs(
        self, database_url, unique_queue
    ):
        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--max-active-jobs",
            "abc",
        )

        assert result.exit_code == 2
        assert (
            "Error: --max-active-jobs must be an integer or 'none' (got 'abc')"
            in result.stderr
        )

    async def test_limits_rejects_non_integer_rate_limit(
        self, database_url, unique_queue, db_pool
    ):
        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--rate-limit",
            "5x",
        )

        assert result.exit_code == 2
        assert (
            "Error: --rate-limit must be an integer or 'none' (got '5x')"
            in result.stderr
        )
        # rejected before any database work: no control row was created
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb_queue WHERE name = $1", unique_queue
        )

    async def test_limits_rejects_non_float_rate_period(
        self, database_url, unique_queue
    ):
        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--rate-period-seconds",
            "abc",
        )

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for --rate-period-seconds: expected float, got 'abc'"
            in result.stderr
        )

    async def test_limits_accepts_none_to_clear(
        self, database_url, unique_queue, db_pool
    ):
        """Control case: 'none' is the documented spelling for unlimited."""
        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--max-active-jobs",
            "none",
        )

        assert result.exit_code == 0, result.output
        assert "Max active jobs:     -" in result.output
        assert (
            await db_pool.query_val(
                "SELECT max_active_jobs FROM jorb_queue WHERE name = $1", unique_queue
            )
            is None
        )

    async def test_pause_unknown_queue_creates_a_control_row(
        self, database_url, unique_queue, db_pool
    ):
        # A queue is just a name on a job row, so there is nothing to "not
        # find": pausing pre-creates the control row and later jobs obey it.
        paused = await run_cli(
            "--database", database_url, "queues", "pause", unique_queue
        )

        assert paused.exit_code == 0, paused.output
        assert f"Queue '{unique_queue}' paused" in paused.output
        assert (
            await db_pool.query_val(
                "SELECT paused FROM jorb_queue WHERE name = $1", unique_queue
            )
            is True
        )

        resumed = await run_cli(
            "--database", database_url, "queues", "resume", unique_queue
        )

        assert resumed.exit_code == 0, resumed.output
        assert f"Queue '{unique_queue}' resumed" in resumed.output
        assert (
            await db_pool.query_val(
                "SELECT paused FROM jorb_queue WHERE name = $1", unique_queue
            )
            is False
        )

    @pytest.mark.parametrize("name", ["", "   "])
    async def test_clear_with_empty_queue_name_is_refused(
        self, database_url, db_pool, unique_queue, name
    ):
        """An empty name filters nothing, so clearing it would delete every
        job: refused up front with an explanation, not a bare ValueError."""
        job_id = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, "queues", "purge", name, "--yes"
        )

        assert result.exit_code == 1
        assert "Error: Queue name must not be empty" in result.stderr
        assert (
            "Error: Refusing to run: an empty name filters nothing and would "
            "target every job." in result.stderr
        )
        assert not isinstance(result.exception, ValueError)
        # nothing was deleted
        assert await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", job_id
        )

    async def test_clear_declined_at_the_prompt_deletes_nothing(
        self, database_url, db_pool, unique_queue
    ):
        await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "purge",
            unique_queue,
            input="n\n",
            terminal=True,
        )

        assert result.exit_code == 0, result.output
        assert "Cancelled" in result.output
        assert await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE queue = $1", unique_queue
        )

    async def test_clear_leaves_running_work_alone_by_default(
        self, database_url, db_pool, unique_queue
    ):
        """The default is unstarted work: deleting a claimed or running row
        does not stop its worker, it strands the run."""
        queued = await make_job(db_pool, unique_queue, "queued")
        running = await make_job(db_pool, unique_queue, "running")
        finished = await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, "queues", "purge", unique_queue, "--yes"
        )

        assert result.exit_code == 0, result.output
        assert "Deleted 1 job(s)" in result.output
        survivors = await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = ANY($1::bigint[])",
            [running, finished],
        )
        assert survivors == 2
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", queued
        )

    async def test_the_prompt_names_the_states_it_will_delete(
        self, database_url, db_pool, unique_queue
    ):
        await make_job(db_pool, unique_queue, "queued")

        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "purge",
            unique_queue,
            input="n\n",
            terminal=True,
        )

        assert "in state queued/waiting" in result.output

    async def test_an_explicit_state_reaches_running_work(
        self, database_url, db_pool, unique_queue
    ):
        running = await make_job(db_pool, unique_queue, "running")

        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "purge",
            unique_queue,
            "--state",
            "running",
            "--yes",
        )

        assert result.exit_code == 0, result.output
        assert "Deleted 1 job(s)" in result.output
        assert "in state running" in result.output
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", running
        )

    async def test_not_updated_for_days_spares_fresh_rows(
        self, database_url, db_pool, unique_queue
    ):
        fresh = await make_job(db_pool, unique_queue, "queued")
        stale = await make_job(db_pool, unique_queue, "queued")
        await db_pool.execute(
            "UPDATE jorb SET updated_at = now() - interval '30 days' WHERE id = $1",
            stale,
        )

        result = await run_cli(
            "--database",
            database_url,
            "queues",
            "purge",
            unique_queue,
            "--not-updated-for-days",
            "7",
            "--yes",
        )

        assert result.exit_code == 0, result.output
        assert "Deleted 1 job(s)" in result.output
        assert await db_pool.query_val("SELECT COUNT(*) FROM jorb WHERE id = $1", fresh)
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb WHERE id = $1", stale
        )


# ============================================================================
# schedule
# ============================================================================


class TestScheduleUnknownName:
    """Unknown schedules print an error AND exit 1.

    Every one of these commands reports "Schedule not found" on stderr and
    exits non-zero, so `hyper jobs schedules show x && deploy` stops before the
    deploy instead of running it against a schedule that isn't there.
    """

    async def test_show_by_name(self, database_url):
        result = await run_cli(
            "--database", database_url, "schedules", "show", "no_such_sched"
        )

        assert result.exit_code == 1
        assert "Error: Schedule 'no_such_sched' not found" in result.stderr

    async def test_show_by_id(self, database_url):
        result = await run_cli(
            "--database", database_url, "schedules", "show", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: Schedule '{MISSING_ID}' not found" in result.stderr

    async def test_history(self, database_url):
        result = await run_cli(
            "--database", database_url, "schedules", "history", "no_such_sched"
        )

        assert result.exit_code == 1
        assert "Error: Schedule 'no_such_sched' not found" in result.stderr

    async def test_enable(self, database_url):
        result = await run_cli(
            "--database", database_url, "schedules", "enable", "no_such_sched"
        )

        assert result.exit_code == 1
        assert "Error: Schedule 'no_such_sched' not found" in result.stderr

    async def test_disable(self, database_url):
        result = await run_cli(
            "--database", database_url, "schedules", "disable", "no_such_sched"
        )

        assert result.exit_code == 1
        assert "Error: Schedule 'no_such_sched' not found" in result.stderr

    async def test_delete_confirmed(self, database_url):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "delete",
            "no_such_sched",
            "--yes",
        )

        assert result.exit_code == 1
        assert "Error: Schedule 'no_such_sched' not found" in result.stderr

    async def test_delete_declined_at_the_prompt_does_nothing(
        self, database_url, db_pool
    ):
        """Declining is not a failure -- the same prompt/--yes shape (and the
        same 'Cancelled' + exit 0) as `jobs delete` and `queues purge`."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "delete",
            "no_such_sched",
            input="n\n",
            terminal=True,
        )

        assert result.exit_code == 0, result.output
        assert "Cancelled" in result.output


class TestScheduleAddValidation:
    """`schedules add` rejections.

    Every rejection -- malformed --kwargs, invalid cron, unknown time zone,
    duplicate name -- reports on stderr and exits 1, and leaves no schedule
    behind. A provisioning script can rely on the exit status.
    """

    async def _count(self, db_pool, name: str) -> int:
        return await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
        )

    async def test_invalid_cron_expression(self, database_url, db_pool, test_id):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "nope",
        )

        assert result.exit_code == 2, result.output
        assert "Error: malformed cron expression 'nope'" in result.stderr
        assert await self._count(db_pool, test_id) == 0

    async def test_cron_with_out_of_range_field(self, database_url, db_pool, test_id):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 99 * * *",
        )

        assert result.exit_code == 2, result.output
        assert "Error: malformed cron expression '0 99 * * *'" in result.stderr
        assert await self._count(db_pool, test_id) == 0

    async def test_invalid_timezone(self, database_url, db_pool, test_id):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--timezone",
            "Mars/Phobos",
        )

        assert result.exit_code == 2, result.output
        assert "Error: unknown time zone 'Mars/Phobos'" in result.stderr
        assert await self._count(db_pool, test_id) == 0

    async def test_invalid_kwargs_json(self, database_url, db_pool, test_id):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--kwargs",
            "{bad json",
        )

        # this branch DOES go through fail(): malformed JSON exits 1
        assert result.exit_code == 2
        assert "Error: Invalid JSON for --kwargs:" in result.stderr
        assert "Expecting property name enclosed in double quotes" in result.stderr
        assert await self._count(db_pool, test_id) == 0

    async def test_duplicate_name(self, database_url, db_pool, test_id):
        first = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
        )
        assert first.exit_code == 0, first.output
        assert f"Schedule created: {test_id}" in first.output

        second = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 3 * * *",
        )

        assert second.exit_code == 1, second.output
        # the duplicate is named as what it is (ScheduleNameTaken), not as
        # the driver's unique-violation text
        assert f"Error: a schedule named {test_id!r} already exists" in second.stderr
        assert await self._count(db_pool, test_id) == 1

    async def test_non_integer_priority_is_a_usage_error(self, database_url, test_id):
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            "high",
        )

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for --priority: expected int, got 'high'"
            in result.stderr
        )

    async def test_priority_above_the_ceiling_writes_no_schedule(
        self, database_url, db_pool, test_id
    ):
        """A schedule mints a job on EVERY firing, so one unclaimable
        priority is an unbounded stream of jobs nobody will ever run: the
        row must not exist at all, not merely be reported."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            str(DEFAULT_PRIORITY_CEILING + 1),
        )

        # 2: a refused ARGUMENT, reported before the database is touched
        assert result.exit_code == 2, result.output
        assert (
            f"Error: priority {DEFAULT_PRIORITY_CEILING + 1} is above the worker "
            f"priority ceiling ({DEFAULT_PRIORITY_CEILING})" in result.stderr
        )
        # names the inverted ordering, which is what produces the bad value
        assert "LOWER numbers are MORE urgent" in result.stderr
        # and the escape hatch is the one an operator can actually type here
        assert (
            f"--priority {DEFAULT_PRIORITY_CEILING + 1} --priority-ceiling "
            f"{DEFAULT_PRIORITY_CEILING + 1}" in result.stderr
        )
        assert await self._count(db_pool, test_id) == 0

    async def test_priority_at_the_ceiling_is_accepted(
        self, database_url, db_pool, test_id
    ):
        """The mirror: the ceiling itself is claimable, so it is allowed."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            str(DEFAULT_PRIORITY_CEILING),
        )

        assert result.exit_code == 0, result.output
        assert f"Schedule created: {test_id}" in result.output
        assert await self._count(db_pool, test_id) == 1
        assert (
            await db_pool.query_val(
                "SELECT priority FROM jorb_schedule WHERE name = $1", test_id
            )
            == DEFAULT_PRIORITY_CEILING
        )

    async def test_a_backfill_limit_the_concurrency_cap_swallows_is_warned_about(
        self, database_url, db_pool, test_id
    ):
        """The two safety features interact and the interaction is invisible.

        A backfilled tick goes through the SAME fire path an on-time one does,
        so `max_active_runs` refuses it the same way -- and the
        currently-due tick already occupies a slot before the backfill runs.
        At the default of 1, `--backfill-limit 3` therefore fires NOTHING: the
        feature is switched on, recorded in `schedules show`, and completely
        inert, with no signal anywhere. WARN and not refuse, because "catch up
        on what fits" is a legitimate request and the fires are ordered
        newest-first so what survives is the freshest.
        """
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 * * * *",
            "--backfill-limit",
            "3",
        )

        assert result.exit_code == 0, result.output
        assert "--backfill-limit 3 needs --max-active-runs 4" in result.stderr
        assert "0 of 3 backfilled tick(s) can fire per recovery" in result.stderr
        # on stderr, so a script parsing the command's result is unaffected
        assert "--backfill-limit" not in result.stdout
        assert await self._count(db_pool, test_id) == 1

    async def test_sizing_the_two_together_warns_about_nothing(
        self, database_url, db_pool, test_id
    ):
        """backfill_limit + 1 slots is the rule; meeting it is silent."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 * * * *",
            "--backfill-limit",
            "3",
            "--max-active-runs",
            "4",
        )

        assert result.exit_code == 0, result.output
        assert "--backfill-limit" not in result.stderr
        assert await self._count(db_pool, test_id) == 1

    async def test_the_default_backfill_limit_warns_about_nothing(
        self, database_url, db_pool, test_id
    ):
        """A schedule that never opted in must not be nagged about a feature
        it is not using -- that is how a real warning gets ignored."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 * * * *",
        )

        assert result.exit_code == 0, result.output
        assert "--backfill-limit" not in result.stderr

    async def test_a_fleet_that_declares_a_higher_ceiling_may_use_it(
        self, database_url, db_pool, test_id
    ):
        """`--priority-ceiling` is the CLI's version of `JobClient(priority_ceiling=N)`:
        the deployment saying what its workers actually run with."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            "5000",
            "--priority-ceiling",
            "5000",
        )

        assert result.exit_code == 0, result.output
        assert (
            await db_pool.query_val(
                "SELECT priority FROM jorb_schedule WHERE name = $1", test_id
            )
            == 5000
        )

    async def test_a_declared_ceiling_still_has_a_top(
        self, database_url, db_pool, test_id
    ):
        """Raising the declaration does not disable the check -- it moves
        it, so `--priority 5001 --priority-ceiling 5000` is still refused."""
        result = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            "5001",
            "--priority-ceiling",
            "5000",
        )

        assert result.exit_code == 2, result.output
        assert (
            "Error: priority 5001 is above the worker priority ceiling (5000)"
            in result.stderr
        )
        assert await self._count(db_pool, test_id) == 0


class TestScheduleAddArgs:
    """`schedules add --args`: positions bound to the task's parameter names,
    over the class a worker resolves -- the deployment's [worker] jobs -- or
    refused by name (exit 2) where no class may be loaded."""

    async def _kwargs(self, db_pool, name: str) -> dict | None:
        return await db_pool.query_val(
            "SELECT kwargs FROM jorb_schedule WHERE name = $1", name
        )

    async def test_positions_are_bound_to_names(
        self, tmp_path, database_url, db_pool, test_id
    ):
        conf = write_config_toml(
            tmp_path / "jobs.toml",
            priority_ceiling=DEFAULT_PRIORITY_CEILING,
            job_packages=("pyjobby_tests",),
        )

        result = await run_cli(
            "--config",
            str(conf),
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--args",
            "[21]",
        )

        assert result.exit_code == 0, result.output
        assert await self._kwargs(db_pool, test_id) == {"x": 21}

    async def test_values_that_do_not_fit_are_refused(
        self, tmp_path, database_url, db_pool, test_id
    ):
        conf = write_config_toml(
            tmp_path / "jobs.toml",
            priority_ceiling=DEFAULT_PRIORITY_CEILING,
            job_packages=("pyjobby_tests",),
        )

        result = await run_cli(
            "--config",
            str(conf),
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--args",
            "[1, 2]",
        )

        assert result.exit_code == 2, result.output
        assert "--args: schedule args= (1, 2) do not fit" in result.stderr
        assert await self._kwargs(db_pool, test_id) is None

    async def test_no_declared_job_packages_is_refused_by_name(
        self, tmp_path, database_url, db_pool, test_id
    ):
        conf = write_config_toml(
            tmp_path / "jobs.toml", priority_ceiling=DEFAULT_PRIORITY_CEILING
        )

        result = await run_cli(
            "--config",
            str(conf),
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--args",
            "[21]",
        )

        assert result.exit_code == 2, result.output
        assert "the deployment declares no [worker] jobs" in result.stderr
        assert await self._kwargs(db_pool, test_id) is None

    async def test_a_dag_target_and_a_non_array_are_refused(
        self, database_url, db_pool, test_id
    ):
        dag = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "etl.nightly",
            "0 2 * * *",
            "--dag",
            "--args",
            "[1]",
        )
        assert dag.exit_code == 2, dag.output
        assert "a DAG run takes --params" in dag.stderr

        mapping = await run_cli(
            "--database",
            database_url,
            "schedules",
            "add",
            test_id,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--args",
            '{"x": 1}',
        )
        assert mapping.exit_code == 2, mapping.output
        assert "--args is a JSON array" in mapping.stderr
        assert await self._kwargs(db_pool, test_id) is None


class TestPriorityCeilingFromConfig:
    """The fleet's ceiling is a deployment fact, declared once.

    `hyper jobs` reads `priority_ceiling` from the config file, exactly as the
    daemons do -- before this, a fleet
    running `hyper jobs worker --priority-ceiling 5000` could not set a priority its own workers
    claim happily from any CLI verb but `schedules add`.
    """

    @staticmethod
    def _config(tmp_path, ceiling: int | None) -> str:
        """A config declaring ``ceiling`` (or nothing at all): the database
        is never the file's, so it comes from --database."""
        return str(
            write_config_toml(
                tmp_path / "jobs.toml",
                priority_ceiling=ceiling,
                job_packages=("pyjobby_tests",),
            )
        )

    async def test_set_priority_above_the_default_is_refused(
        self, database_url, db_pool, unique_queue
    ):
        job_id = await make_job(db_pool, unique_queue, "queued")

        result = await run_cli(
            "--database", database_url, "jobs", "set-priority", str(job_id), "5000"
        )

        assert result.exit_code == 2
        assert "above the worker priority ceiling" in result.stderr
        assert (
            await db_pool.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
            != 5000
        )

    async def test_set_priority_accepts_it_with_max_prio(
        self, database_url, db_pool, unique_queue
    ):
        job_id = await make_job(db_pool, unique_queue, "queued")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "set-priority",
            str(job_id),
            "5000",
            "--priority-ceiling",
            "5000",
        )

        assert result.exit_code == 0, result.output
        assert (
            await db_pool.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
            == 5000
        )

    async def test_set_priority_accepts_it_from_the_config_ceiling(
        self, tmp_path, database_url, db_pool, unique_queue
    ):
        """No flag at all: the config file said what the fleet runs."""
        job_id = await make_job(db_pool, unique_queue, "queued")
        config = self._config(tmp_path, 5000)

        result = await run_cli(
            "--config",
            config,
            "--database",
            database_url,
            "jobs",
            "set-priority",
            str(job_id),
            "5000",
        )

        assert result.exit_code == 0, result.output
        assert (
            await db_pool.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
            == 5000
        )

    async def test_schedule_add_reads_the_config_ceiling_too(
        self, tmp_path, database_url, db_pool
    ):
        config = self._config(tmp_path, 5000)
        name = "config_ceiling_schedule"
        await db_pool.execute("DELETE FROM jorb_schedule WHERE name = $1", name)

        result = await run_cli(
            "--config",
            config,
            "--database",
            database_url,
            "schedules",
            "add",
            name,
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            "5000",
        )

        try:
            assert result.exit_code == 0, result.output
            assert (
                await db_pool.query_val(
                    "SELECT priority FROM jorb_schedule WHERE name = $1", name
                )
                == 5000
            )
        finally:
            await db_pool.execute("DELETE FROM jorb_schedule WHERE name = $1", name)

    async def test_a_config_without_a_ceiling_keeps_the_platform_default(
        self, tmp_path, database_url, db_pool, unique_queue
    ):
        job_id = await make_job(db_pool, unique_queue, "queued")
        config = self._config(tmp_path, None)

        result = await run_cli(
            "--config",
            config,
            "--database",
            database_url,
            "jobs",
            "set-priority",
            str(job_id),
            str(DEFAULT_PRIORITY_CEILING + 1),
        )

        assert result.exit_code == 2
        assert (
            f"above the worker priority ceiling ({DEFAULT_PRIORITY_CEILING})"
            in result.stderr
        )

    async def test_an_unreadable_named_config_refuses_the_command(
        self, tmp_path, database_url, db_pool, unique_queue
    ):
        """The whole failure, end to end.

        A `-c` at a path that cannot be read used to leave the ceiling at the
        default, and the very next line refused a priority the fleet claims
        happily -- blaming the priority for a file the operator had named.
        The file is refused, by name, before the command does anything: the
        job's priority is untouched and the priority is not what is blamed.
        """
        job_id = await make_job(db_pool, unique_queue, "queued")
        missing = tmp_path / "absent.toml"

        result = await run_cli(
            "--config",
            str(missing),
            "--database",
            database_url,
            "jobs",
            "set-priority",
            str(job_id),
            "5000",
        )

        assert result.exit_code == 1
        assert f"Cannot use config file {missing}" in result.stderr
        assert "above the worker priority ceiling" not in result.stderr
        assert (
            await db_pool.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
            != 5000
        )

    async def test_schedule_add_is_refused_on_an_unreadable_config_too(
        self, tmp_path, database_url, db_pool
    ):
        """`schedules add` reads the ceiling before it opens a connection, so
        it takes its own path through load_prio_ceiling: the refusal at entry
        reaches it as well, and no schedule is written."""
        missing = tmp_path / "absent.toml"

        result = await run_cli(
            "--config",
            str(missing),
            "--database",
            database_url,
            "schedules",
            "add",
            "ceiling_refused_schedule",
            "pyjobby_tests.dxe_jobs.OkJob",
            "0 2 * * *",
            "--priority",
            "5000",
        )

        assert result.exit_code == 1
        assert f"Cannot use config file {missing}" in result.stderr
        assert not await db_pool.query_val(
            "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1",
            "ceiling_refused_schedule",
        )

    async def test_a_readable_config_is_used_and_refuses_nothing(
        self, tmp_path, database_url, db_pool, unique_queue
    ):
        """Control: the refusal is for an UNUSABLE named config, not every
        named one; its ceiling applies."""
        job_id = await make_job(db_pool, unique_queue, "queued")
        config = self._config(tmp_path, 5000)

        result = await run_cli(
            "--config",
            config,
            "--database",
            database_url,
            "jobs",
            "set-priority",
            str(job_id),
            "5000",
        )

        assert result.exit_code == 0, result.output
        assert "Cannot use config file" not in result.stderr

    async def test_list_enabled_is_a_flag(self, database_url):
        """--enabled / --no-enabled: the platform's bool option, so no
        private reading of a string -- the flag takes no value at all."""
        for flag in ("--enabled", "--no-enabled"):
            result = await run_cli(
                "--database", database_url, "schedules", "list", flag
            )
            assert result.exit_code == 0, result.stderr

        result = await run_cli(
            "--database", database_url, "schedules", "list", "--enabled=maybe"
        )
        assert result.exit_code == 2


# ============================================================================
# dag
# ============================================================================


class TestDag:
    async def test_show_unknown_dag_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "dags", "show", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: DAG run {MISSING_ID} not found" in result.stderr

    async def test_visualize_unknown_dag_exits_one(self, database_url):
        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(MISSING_ID)
        )

        assert result.exit_code == 1
        assert f"Error: DAG {MISSING_ID} not found or has no jobs" in result.stderr

    async def test_visualize_dag_without_jobs_exits_one(
        self, database_url, db_pool, test_id
    ):
        dag_id = await db_pool.query_val(
            "INSERT INTO jorb_dag (name) VALUES ($1) RETURNING id", test_id
        )

        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(dag_id)
        )

        # an existing DAG with no jobs is reported with the same message
        assert result.exit_code == 1
        assert f"Error: DAG {dag_id} not found or has no jobs" in result.stderr


# ============================================================================
# db setup / status
# ============================================================================


class TestDbCommands:
    async def test_status_on_an_empty_database(self, scratch_db):
        scratch = await scratch_db()

        result = await run_cli("--database", scratch.url, "db", "status")

        assert result.exit_code == 1, result.output
        assert result.output.strip() == (
            f"Schema: not installed ({schema.SETUP_REMEDY})"
        )

    async def test_status_on_a_complete_database(self, database_url):
        result = await run_cli("--database", database_url, "db", "status")

        assert result.exit_code == 0, result.output
        assert result.output.strip() == (
            f"Schema: as the models declare it ({len(schema.TABLES)} tables, "
            f"{len(schema.FUNCTIONS)} functions, {len(schema.TRIGGERS)} triggers)"
        )

    async def test_status_on_a_drifted_database_lists_every_difference(
        self, scratch_db
    ):
        scratch = await scratch_db(stale=True)

        result = await run_cli("--database", scratch.url, "db", "status")

        assert result.exit_code == 1, result.output
        lines = result.output.splitlines()
        assert lines[0].startswith("Schema: ")
        assert "difference(s) from the models" in lines[0]
        assert lines[0].endswith(f"({schema.SETUP_REMEDY})")
        assert "  table jorb_tag: missing" in lines
        assert "  table jorb: missing columns claimed_at" in lines
        assert "  table jorb_worker: missing columns job_threads" in lines
        assert any(line.startswith("  function jorb_claim(") for line in lines)

    async def test_status_json_is_the_status(self, database_url):
        """A deploy gate reads this: the same facts, as data."""
        result = await run_cli("--database", database_url, "db", "status", "--json")

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "complete": True,
            "missing_tables": [],
            "table_drift": [],
            "object_drift": [],
        }

    async def test_status_json_names_the_differences_on_a_drifted_database(
        self, scratch_db
    ):
        scratch = await scratch_db(stale=True)

        result = await run_cli("--database", scratch.url, "db", "status", "--json")

        assert result.exit_code == 1, result.output
        info = json.loads(result.stdout)
        assert info["complete"] is False
        assert info["missing_tables"] == ["jorb_tag"]
        drift = {entry["table"]: entry for entry in info["table_drift"]}
        assert "missing columns job_threads" in drift["jorb_worker"]["changes"]
        assert drift["jorb_worker"]["refused"] is False
        assert any(
            entry.startswith("function jorb_claim(") for entry in info["object_drift"]
        )

    async def test_setup_on_an_empty_database_installs_the_whole_schema(
        self, scratch_db
    ):
        scratch = await scratch_db()

        result = await run_cli("--database", scratch.url, "db", "setup")

        assert result.exit_code == 0, result.output
        assert (
            f"Schema set up as the models declare it: {len(schema.TABLES)} "
            f"table(s), {len(schema.FUNCTIONS)} function(s), "
            f"{len(schema.TRIGGERS)} trigger(s), 3 view(s)"
        ) in result.output
        status = await run_cli("--database", scratch.url, "db", "status")
        assert status.exit_code == 0, status.output

    async def test_setup_repairs_a_drifted_database(self, scratch_db):
        """The setup repairs a schema that is not as declared: a missing
        column, index and function are brought back, and status agrees."""
        scratch = await scratch_db(schema=True)
        database = await pjdb.open_database(scratch.url, min_size=1, max_size=2)
        try:
            await database.execute_script(
                [
                    "ALTER TABLE jorb_worker DROP COLUMN version",
                    "DROP INDEX jorb_tag_lookup_idx",
                    "DROP FUNCTION jorb_claim",
                ]
            )
        finally:
            await database.disconnect()
        drifted = await run_cli("--database", scratch.url, "db", "status")
        assert drifted.exit_code == 1, drifted.output

        result = await run_cli("--database", scratch.url, "db", "setup")

        assert result.exit_code == 0, result.output
        status = await run_cli("--database", scratch.url, "db", "status")
        assert status.exit_code == 0, status.output

    async def test_setup_is_idempotent_on_an_installed_database(self, scratch_db):
        scratch = await scratch_db(schema=True)

        first = await run_cli("--database", scratch.url, "db", "setup")
        second = await run_cli("--database", scratch.url, "db", "setup")

        assert first.exit_code == 0, first.output
        assert second.exit_code == 0, second.output
        assert "Schema set up as the models declare it" in second.output

    async def test_setup_refuses_a_change_only_an_operator_can_decide(self, scratch_db):
        """A NOT NULL column with no default, missing from a table that holds
        rows: there is no value to give them, so the setup refuses by name
        and status says the remedy is the operator's, not the setup's."""
        scratch = await scratch_db(schema=True)
        database = await pjdb.open_database(scratch.url, min_size=1, max_size=2)
        try:
            await database.execute(
                "INSERT INTO jorb_dag_definition (name, queue, spec_hash) "
                "VALUES ('nightly', 'default', 'x')"
            )
            await database.execute(
                "ALTER TABLE jorb_dag_definition DROP COLUMN spec_hash"
            )
        finally:
            await database.disconnect()

        result = await run_cli("--database", scratch.url, "db", "setup")

        assert result.exit_code == 1, result.output
        assert "Error: Schema setup refused:" in result.stderr
        assert "spec_hash" in result.stderr
        assert "Traceback" not in result.output + result.stderr
        status = await run_cli("--database", scratch.url, "db", "status")
        assert status.exit_code == 1, status.output
        assert f"({schema.REFUSED_REMEDY})" in status.output

    async def test_setup_without_create_privilege_fails(self, scratch_db, db_pool):
        scratch = await scratch_db()
        # A superuser bypasses schema ACLs entirely, so on an install where
        # the test role IS the superuser (CI's postgres container has no other
        # role) a revoke would never bind and the setup would succeed. The
        # premise then needs a dedicated unprivileged role to connect as,
        # allowed to USE the empty schema but not to CREATE in it; everywhere
        # else the test role itself is made unprivileged on that schema.
        is_super = await db_pool.query_val(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        )
        role = f"pj_nocreate_{secrets.token_hex(4)}"
        if is_super:
            await db_pool.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{role}'")
            await db_pool.execute(f'GRANT USAGE ON SCHEMA "{scratch.schema}" TO {role}')
            connect_as = url_variant(scratch.url, user=role, password=role)
        else:
            await db_pool.execute(
                f'REVOKE CREATE ON SCHEMA "{scratch.schema}" FROM CURRENT_USER'
            )
            connect_as = scratch.url
        try:
            result = await run_cli("--database", connect_as, "db", "setup")
        finally:
            if is_super:
                await db_pool.execute(
                    f'REVOKE ALL ON SCHEMA "{scratch.schema}" FROM {role}'
                )
                await db_pool.execute(f"DROP ROLE IF EXISTS {role}")

        # the privilege error is translated into an operator-facing message
        # naming the missing grant -- no traceback escapes asyncio.run()
        assert result.exit_code == 1
        assert not isinstance(result.exception, DatabaseError)
        assert "Not permitted to install the schema:" in result.stderr
        assert f"permission denied for schema {scratch.schema}" in result.stderr
        assert (
            "Error: The connecting role needs CREATE on the target schema."
            in result.stderr
        )
        assert "Traceback" not in result.output

        # and the schema is still empty afterwards
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM pg_class WHERE relnamespace = $1::regnamespace",
                scratch.schema,
            )
            == 0
        )

    async def test_setup_with_bad_database_url_exits_one(self, database_url):
        result = await run_cli(
            "--database",
            url_variant(database_url, database=NO_SUCH_DATABASE),
            "db",
            "setup",
        )

        assert result.exit_code == 1
        assert f'database "{NO_SUCH_DATABASE}" does not exist' in result.stderr


# ============================================================================
# A schema that is missing or out of date
# ============================================================================


class TestStaleSchemaMessages:
    """What an operator sees when the database is not the shape this release
    needs, from commands that are not `doctor`.

    Every one of these used to print ~40 lines of driver stack ending in
    `column "job_threads" does not exist` -- true, and useless: it names a
    column nobody asked for, does not say the schema is out of date, and does
    not name the command that fixes it. The exit code was already 1, so
    scripts were safe; only the human was not.

    Three different command groups are covered because the handler is on the
    root group, not on the commands: if it regresses, it regresses for all of
    them at once, and a single-command test would be as likely to be checking
    a coincidence.
    """

    STALE_MESSAGE = "Error: The database schema is missing or out of date:"
    STALE_REMEDY = (
        f"Error: Install it ({schema.SETUP_REMEDY}), then confirm with "
        "`hyper jobs doctor`."
    )

    def assert_clean_failure(self, result) -> None:
        assert result.exit_code == 1, result.output
        assert self.STALE_MESSAGE in result.stderr
        assert self.STALE_REMEDY in result.stderr
        assert "Traceback" not in result.output
        assert "Traceback" not in result.stderr
        # The database exception must not escape as the command's result
        # either: `hyper jobs` is a program, and an unhandled exception is a
        # crash however it is rendered.
        assert not isinstance(result.exception, DatabaseError)

    async def test_workers_list_on_a_stale_database(self, scratch_db):
        scratch = await scratch_db(stale=True)

        result = await run_cli("--database", scratch.url, "workers", "list")

        self.assert_clean_failure(result)
        assert "job_threads" in result.stderr  # the underlying cause is kept

    async def test_jobs_tag_filter_on_a_stale_database(self, scratch_db):
        scratch = await scratch_db(stale=True)

        result = await run_cli(
            "--database", scratch.url, "jobs", "list", "--tag", "customer=acme"
        )

        self.assert_clean_failure(result)
        assert "jorb_tag" in result.stderr  # the underlying cause is kept

    async def test_stats_on_a_stale_database(self, scratch_db):
        scratch = await scratch_db(stale=True)

        result = await run_cli("--database", scratch.url, "stats")

        self.assert_clean_failure(result)

    async def test_a_database_with_no_schema_at_all(self, scratch_db):
        """The same message, and deliberately so: "there is no schema" and
        "the schema is too old" have one remedy, and inventing a second
        vocabulary for them would only make the runbook longer."""
        scratch = await scratch_db()

        result = await run_cli("--database", scratch.url, "jobs", "list")

        self.assert_clean_failure(result)

    async def test_the_same_commands_work_once_set_up(self, scratch_db):
        """Control: the failures above are about the schema, and `db setup`
        is genuinely the remedy the message names -- on an empty database it
        installs the whole schema and every command starts working."""
        scratch = await scratch_db()
        installed = await run_cli("--database", scratch.url, "db", "setup")
        assert installed.exit_code == 0, installed.output
        assert "Schema set up as the models declare it" in installed.output

        for args in (["workers", "list"], ["stats"], ["jobs", "list"]):
            result = await run_cli("--database", scratch.url, *args)
            assert result.exit_code == 0, f"{args}: {result.output}"


# ============================================================================
# Argument / flag validation (the command framework's, no database work)
# ============================================================================


class TestFlagValidation:
    async def test_unknown_command(self, database_url):
        result = await run_cli("--database", database_url, "bogus-cmd")

        assert result.exit_code == 2
        assert "Error: Unknown command: jobs bogus-cmd" in result.stderr

    async def test_unknown_subcommand(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "bogus-sub")

        assert result.exit_code == 2
        assert "Error: Unknown command: jobs jobs bogus-sub" in result.stderr

    async def test_non_integer_job_id(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "inspect", "abc")

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for JOB_ID: expected int, got 'abc'" in result.stderr
        )

    async def test_retry_requires_a_selection(self, database_url):
        result = await run_cli("--database", database_url, "dead-letters", "retry")

        assert result.exit_code == 2
        assert "--all" in result.stderr

    async def test_cancel_requires_at_least_one_id(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "cancel")

        assert result.exit_code == 2
        assert "Error: Missing argument JOB_IDS..." in result.stderr

    async def test_non_integer_limit(self, database_url):
        result = await run_cli(
            "--database", database_url, "jobs", "list", "--limit", "abc"
        )

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for --limit: expected int, got 'abc'" in result.stderr
        )

    async def test_doctor_thresholds_must_be_integers(self, database_url):
        result = await run_cli(
            "--database", database_url, "doctor", "--max-depth", "abc"
        )

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for --max-depth: expected int, got 'abc'"
            in result.stderr
        )

    async def test_unknown_option(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "list", "--nope")

        assert result.exit_code == 2
        # the platform's usage-error wording (hyperdjango.commands)
        assert "Error: Unknown argument: --nope" in result.stderr

    async def test_queues_clear_requires_a_queue_argument(self, database_url):
        result = await run_cli("--database", database_url, "queues", "purge")

        assert result.exit_code == 2
        assert "Error: Missing argument QUEUE" in result.stderr

    async def test_schedule_add_requires_three_arguments(self, database_url, test_id):
        result = await run_cli("--database", database_url, "schedules", "add", test_id)

        assert result.exit_code == 2
        assert "Error: Missing argument JOB_NAME" in result.stderr

    async def test_stats_since_hours_must_be_an_integer(self, database_url):
        result = await run_cli(
            "--database", database_url, "stats", "--since-hours", "lots"
        )

        assert result.exit_code == 2
        assert (
            "Error: Invalid value for --since-hours: expected int, got 'lots'"
            in result.stderr
        )

    @pytest.mark.parametrize(
        "command", [("stats",), ("jobs", "retry-stats"), ("jobs", "timeout-stats")]
    )
    @pytest.mark.parametrize("value", ["-24", "0"])
    async def test_non_positive_since_hours_is_rejected(
        self, database_url, db_pool, unique_queue, command, value
    ):
        """A sign typo is a usage error, not a window that silently looks into
        the future and matches nothing."""
        await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, *command, "--since-hours", value, "--json"
        )

        assert result.exit_code == 2
        assert (
            f"Error: Invalid value for --since-hours: {value} is below the "
            "minimum 1" in result.stderr
        )
        assert result.stdout == ""

    async def test_positive_since_hours_still_works(
        self, database_url, db_pool, unique_queue
    ):
        """Control case: the range guard rejects the typo, not the flag."""
        await make_job(db_pool, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, "stats", "--since-hours", "24", "--json"
        )

        assert result.exit_code == 0, result.output
        import json

        assert json.loads(result.stdout)["finished_count"] == 1


# ============================================================================
# Environment-driven database URL
# ============================================================================


class TestEnvironmentDatabaseUrl:
    """With no --database the platform resolves the database
    (HYPER_DATABASE_URL, then DATABASE_URL), so its failures matter too.
    Run from an empty directory: a .env file there is a locator as well."""

    async def test_database_url_env_var_is_used(
        self, monkeypatch, tmp_path, database_url
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("HYPER_DATABASE_URL", raising=False)
        monkeypatch.setenv(
            "DATABASE_URL", url_variant(database_url, database=NO_SUCH_DATABASE)
        )

        result = await run_cli("jobs", "list")

        assert result.exit_code == 1
        assert f'database "{NO_SUCH_DATABASE}" does not exist' in result.stderr

    async def test_explicit_database_url_beats_the_environment(
        self, monkeypatch, tmp_path, database_url
    ):
        monkeypatch.chdir(tmp_path)
        bad = url_variant(database_url, database=NO_SUCH_DATABASE)
        monkeypatch.setenv("HYPER_DATABASE_URL", bad)
        monkeypatch.setenv("DATABASE_URL", bad)

        result = await run_cli("--database", database_url, "jobs", "list")

        assert result.exit_code == 0, result.output
        assert "No jobs found" in result.output


# ============================================================================
# Stale rows: a job whose worker vanished
# ============================================================================


class TestStaleRegistryRows:
    async def test_cancel_running_job_with_a_dead_worker_is_a_request(
        self, database_url, db_pool, unique_queue
    ):
        """Cancelling a 'running' job only records the request; if the worker
        is gone (stale registry row) nothing else happens, and the operator
        must be able to see that instead of assuming the job stopped."""
        worker_id = await db_pool.query_val(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('gone', 1, $1, now() - $2::interval) RETURNING id""",
            unique_queue,
            timedelta(hours=1),
        )
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, queue, state, worker_id, worker_host,
                                 worker_pid, started_at)
               VALUES ('pyjobby_tests.dxe_jobs.SlowJob', $1, 'running', $2, 'gone', 1, now())
               RETURNING id""",
            unique_queue,
            worker_id,
        )

        result = await run_cli(
            "--database", database_url, "jobs", "cancel", str(job_id)
        )

        # the request was accepted, so the exit code is still 0 ...
        assert result.exit_code == 0, result.output
        # ... but the wording never claims the job stopped: the API returned
        # 'cancel_requested' and the operator is told exactly that.
        assert f"Job {job_id}: cancellation requested" in result.output
        assert "the worker stops it at its next await point" in result.output
        assert f"Job {job_id} cancelled" not in result.output
        row = await db_pool.query_one(
            "SELECT state::text AS state, cancel_requested FROM jorb WHERE id = $1",
            job_id,
        )
        # still running, only flagged: the dead worker will never act on it
        assert row["state"] == "running"
        assert row["cancel_requested"] is True

    @pytest.mark.parametrize("state", ["queued", "waiting"])
    async def test_cancel_of_an_unclaimed_job_reports_a_real_cancellation(
        self, database_url, db_pool, unique_queue, state
    ):
        """Contrast case: nothing is holding a queued/waiting job, so it really
        is cancelled and the CLI says so without the warning."""
        job_id = await make_job(db_pool, unique_queue, state)

        result = await run_cli(
            "--database", database_url, "jobs", "cancel", str(job_id)
        )

        assert result.exit_code == 0, result.output
        assert f"Job {job_id} cancelled" in result.output
        assert "cancellation requested" not in result.output
        assert (
            await db_pool.query_val(
                "SELECT state::text FROM jorb WHERE id = $1", job_id
            )
            == "cancelled"
        )
