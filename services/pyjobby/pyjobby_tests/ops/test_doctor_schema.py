"""Schema-drift symptoms and their documented remedies, end to end.

TROUBLESHOOTING.md § "The schema is missing or stale" makes a chain of
falsifiable claims: doctor detects each drift shape, names it, the checks
that read what is missing SKIP naming the schema instead of crashing, it exits
1, and the remedy it prints actually repairs the condition (or honestly
refuses). Every test here induces the drift for real and runs the documented
commands the way an operator would -- ``hyper jobs doctor``, the alias of
``hyper doctor --category jobs``, read through the platform's JSON report.
"""

from __future__ import annotations

import pytest
from hyperdjango.jobs.schema import REFUSED_REMEDY, SETUP_REMEDY, TABLES, TRIGGERS

from pyjobby_tests.ops.conftest import run_sql
from pyjobby_tests.utils.cli import Finding, doctor_findings

pytestmark = [pytest.mark.ops, pytest.mark.slow]


def doctor(admin, **kwargs) -> tuple[int, dict[str, Finding]]:
    """(exit code, findings) of one real `hyper jobs doctor --json` run."""
    report = admin("doctor", "--json", **kwargs)
    return report.returncode, doctor_findings(report.stdout)


class TestEmptyDatabase:
    async def test_doctor_fails_names_remedy_and_skips_the_rest(self, admin, scratch):
        install = await scratch.create(install=False)
        code, found = doctor(admin, database_url=install.url)
        assert code == 1
        assert found["database"].pair == ("PASS", "database connected")
        assert found["schema"].pair == ("FAIL", "schema not installed")
        assert found["schema"].hint == SETUP_REMEDY
        # Nothing that reads a PyJobby table answers: each SKIPs naming why.
        assert found["triggers"].status == "SKIP"
        assert found["workers"].status == "SKIP"
        assert "see jobs/schema" in found["workers"].message

    async def test_setup_installs_and_doctor_passes(self, admin, scratch):
        install = await scratch.create(install=False)
        url = install.url
        setup = admin("db", "setup", database_url=url)
        assert setup.returncode == 0, setup.stdout + setup.stderr
        assert "Schema set up as the models declare it" in setup.stdout

        code, found = doctor(admin, database_url=url)
        # A WARN on workers alone must not change the exit code: FAIL is the
        # only thing that does.
        assert code == 0
        assert found["schema"].pair == (
            "PASS",
            f"schema installed as the models declare it ({len(TABLES)} tables)",
        )
        assert found["triggers"].pair == (
            "PASS",
            f"all schema triggers present ({len(TRIGGERS)})",
        )
        assert found["workers"].pair == ("WARN", "no live workers seen in last 60s")


class TestRepairableDrift:
    """Drift heals through the command doctor names."""

    async def test_dropped_index_fail_names_it_and_setup_recreates_it(
        self, admin, scratch
    ):
        install = await scratch.create()
        url = install.url
        await run_sql(url, "DROP INDEX jorb_dag_retention_idx")

        code, found = doctor(admin, database_url=url)
        assert code == 1
        assert found["schema"].status == "FAIL"
        assert found["schema"].message.startswith("schema installed, but ")
        assert "jorb_dag_retention_idx" in found["schema"].message
        assert found["schema"].hint == SETUP_REMEDY

        status = admin("db", "status", database_url=url)
        assert status.returncode == 1
        assert "jorb_dag_retention_idx" in status.stdout

        setup = admin("db", "setup", database_url=url)
        assert setup.returncode == 0, setup.stdout + setup.stderr
        assert doctor(admin, database_url=url)[0] == 0
        assert admin("db", "status", database_url=url).returncode == 0

    async def test_dropped_trigger_fail_names_it_and_setup_recreates_it(
        self, admin, scratch
    ):
        install = await scratch.create()
        url = install.url
        await run_sql(url, "DROP TRIGGER jorb_history_record ON jorb")

        code, found = doctor(admin, database_url=url)
        assert code == 1
        # The schema shape check must PASS -- a dropped trigger is reported
        # as the specific thing it is, by its own check.
        assert found["schema"].status == "PASS"
        assert found["triggers"].pair == (
            "FAIL",
            "triggers not as declared: jorb_history_record on jorb: missing",
        )
        assert found["triggers"].hint == SETUP_REMEDY

        setup = admin("db", "setup", database_url=url)
        assert setup.returncode == 0, setup.stdout + setup.stderr
        assert doctor(admin, database_url=url)[0] == 0

    async def test_dropped_column_fail_names_it_and_setup_adds_it_back(
        self, admin, scratch
    ):
        """A column with a default is added back: the rows already there get
        the default, so there is nothing for an operator to decide."""
        install = await scratch.create()
        url = install.url
        await run_sql(url, "ALTER TABLE jorb_worker DROP COLUMN version")

        code, found = doctor(admin, database_url=url)
        assert code == 1
        assert "table jorb_worker: missing columns version" in found["schema"].message
        assert found["schema"].hint == SETUP_REMEDY

        setup = admin("db", "setup", database_url=url)
        assert setup.returncode == 0, setup.stdout + setup.stderr
        assert doctor(admin, database_url=url)[0] == 0


class TestRefusedDrift:
    """What only an operator can decide is refused by every surface."""

    async def test_doctor_prescribes_the_operator_not_the_setup(self, admin, scratch):
        install = await scratch.create()
        url = install.url
        await run_sql(
            url,
            "INSERT INTO jorb_dag_definition (name, queue, spec_hash) "
            "VALUES ('nightly', 'default', 'x')",
        )
        await run_sql(url, "ALTER TABLE jorb_dag_definition DROP COLUMN spec_hash")

        code, found = doctor(admin, database_url=url)
        assert code == 1
        assert "spec_hash" in found["schema"].message
        # doctor must NOT send the operator to a command that will refuse.
        assert found["schema"].hint == REFUSED_REMEDY

        setup = admin("db", "setup", database_url=url)
        assert setup.returncode == 1
        assert "Schema setup refused" in setup.stderr + setup.stdout
        assert "spec_hash" in setup.stderr + setup.stdout

    async def test_admin_command_turns_missing_table_into_remedy(self, admin, scratch):
        install = await scratch.create()
        await run_sql(install.url, "DROP TABLE jorb_worker CASCADE")

        listing = admin("workers", "list", database_url=install.url)
        assert listing.returncode == 1
        out = listing.stdout + listing.stderr
        # The remedy line leads with the classification, and the driver's own
        # report of the failure (its wording is the driver's) names the table.
        assert "Error: The database schema is missing or out of date: " in out
        assert 'relation "jorb_worker" does not exist' in out
        assert f"Install it ({SETUP_REMEDY})" in out
        assert "Traceback" not in out


class TestConfigErrors:
    async def test_a_named_config_that_cannot_be_read_fails_the_config_check(
        self, admin
    ):
        """A config file the operator TYPED is this deployment's declaration
        of its fleet's numbers (priority_ceiling, liveness_grace_seconds). One
        that cannot be read used to be a warning while the report ran on the
        defaults -- a doctor judging liveness by a number hyper jobs monitor is not
        using. It is refused by name, as pj, hyper jobs monitor and hyper jobs scheduler
        refuse it: doctor FAILs its config check saying which file and why,
        does not blame the database (whose own check passes), and skips the
        checks that judge by the configuration."""
        report = admin("-c", "/nonexistent.toml", "doctor", "--json")
        assert report.returncode == 1, report.stdout + report.stderr
        found = doctor_findings(report.stdout)
        config = found["config"]
        assert config.status == "FAIL"
        assert "Cannot use config file /nonexistent.toml" in config.message
        assert "doesn't exist" in config.message
        assert found["database"].pair == ("PASS", "database connected")
        assert found["workers"].status == "SKIP"
        assert "Traceback" not in report.stdout + report.stderr
