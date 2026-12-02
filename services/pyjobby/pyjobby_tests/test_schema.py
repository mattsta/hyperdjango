"""``hyperdjango.jobs.schema``: the models are the schema, the platform builds it.

``install`` is ``hyper setup`` over PyJobby's models and nothing else;
``status`` reads, without changing anything, what ``install`` would change;
``installed`` is the one-query readiness answer. These tests hold each to
what a live catalog says:

* an install into an empty schema is complete, and a second install changes
  nothing down to the catalog;
* a damaged schema -- a dropped trigger, a dropped index, a column default
  gone, a function body replaced, a column dropped -- is named by ``status``,
  item by item, and ``install`` restores it to exactly a fresh install's
  catalog;
* a difference only an operator can decide is reported as refused, and the
  install refuses it by name;
* the names PyJobby derives from its models (tables, functions, triggers)
  are exactly what an install creates.

Nothing here uses the file's own schema. Every test creates its own (a
scratch SCHEMA in the file's database: a complete, independent pyjobby
install, see schema_fixtures), and every assertion is about the CATALOG of
that schema.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from hyperdjango.jobs import schema
from hyperdjango.migrations import SchemaRepairRefused
from hyperdjango.testkit.isolation import database_name

from pyjobby_tests.schema_fixtures import ScratchSchemas, catalog

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def scratch(database_url: str) -> AsyncIterator[ScratchSchemas]:
    """Throwaway schemas; all of them dropped when the test ends."""
    async with ScratchSchemas(database_url, prefix="pj_schema") as factory:
        yield factory


# ============================================================================
# install
# ============================================================================


class TestInstall:
    async def test_an_install_into_an_empty_schema_is_complete(
        self, scratch: ScratchSchemas
    ):
        database = await scratch.open(await scratch.create(install=False))

        report = await schema.install(database)
        state = await schema.status(database)

        assert state.complete, state.problems()
        assert sorted(report.tables) == sorted(schema.TABLES)
        assert report.functions == len(schema.FUNCTIONS)
        assert report.triggers == len(schema.TRIGGERS)
        assert await schema.installed(database)

    async def test_installing_twice_changes_nothing(self, scratch: ScratchSchemas):
        """`hyper jobs db setup` / `hyper setup` belongs in every deploy, so the
        second run of the day has to be a no-op down to the catalog."""
        database = await scratch.open(await scratch.create())
        before = await catalog(database)

        await schema.install(database)

        assert await catalog(database) == before
        assert (await schema.status(database)).complete


# ============================================================================
# status, on a damaged schema, and install putting it back
# ============================================================================


class TestDamageIsNamedAndRepaired:
    async def test_status_names_each_damage_and_install_restores_a_fresh_catalog(
        self, scratch: ScratchSchemas
    ):
        """The strongest form of "repaired": after the install, the damaged
        schema's catalog is a fresh install's catalog, byte for byte."""
        fresh = await catalog(await scratch.open(await scratch.create()))
        database = await scratch.open(await scratch.create())
        await database.execute("DROP TRIGGER jorb_history_record ON jorb")
        await database.execute("DROP INDEX jorb_dag_idx")
        await database.execute("ALTER TABLE jorb ALTER COLUMN priority DROP DEFAULT")
        await database.execute(
            "CREATE OR REPLACE FUNCTION jorb_claim_queue_lock(p_queue text) "
            "RETURNS boolean LANGUAGE sql AS 'SELECT true'"
        )

        state = await schema.status(database)

        assert not state.complete
        assert not state.refused
        problems = state.problems()
        assert any(
            "jorb_history_record on jorb: missing" in line for line in problems
        ), problems
        assert any(
            line.startswith("table jorb: ") and "jorb_dag_idx" in line
            for line in problems
        ), problems
        assert any(
            line.startswith("table jorb: ") and "priority" in line for line in problems
        ), problems
        assert any(
            line.startswith("function jorb_claim_queue_lock(") for line in problems
        ), problems
        assert [d.name for d in state.trigger_drift] == ["jorb_history_record on jorb"]
        assert state.missing_tables == ()

        await schema.install(database)

        assert (await schema.status(database)).complete
        assert await catalog(database) == fresh

    async def test_a_dropped_column_is_named_and_added_back(
        self, scratch: ScratchSchemas
    ):
        fresh = await catalog(await scratch.open(await scratch.create()))
        database = await scratch.open(await scratch.create())
        await database.execute("ALTER TABLE jorb_worker DROP COLUMN version")

        state = await schema.status(database)

        assert [d.table for d in state.table_drift] == ["jorb_worker"]
        assert "table jorb_worker: missing columns version" in state.problems()

        await schema.install(database)

        assert await catalog(database) == fresh

    async def test_a_dropped_table_is_missing_and_recreated(
        self, scratch: ScratchSchemas
    ):
        fresh = await catalog(await scratch.open(await scratch.create()))
        database = await scratch.open(await scratch.create())
        await database.execute("DROP TABLE jorb_schedule_log")

        state = await schema.status(database)

        assert state.missing_tables == ("jorb_schedule_log",)
        assert not state.absent
        # Its trigger went with it, and is named as missing too.
        assert [d.name for d in state.trigger_drift] == [
            "jorb_schedule_executed_notify on jorb_schedule_log"
        ]
        assert not await schema.installed(database)

        await schema.install(database)

        assert await catalog(database) == fresh

    async def test_a_change_only_an_operator_can_decide_is_refused_by_name(
        self, scratch: ScratchSchemas
    ):
        """A NOT NULL column with no default cannot be added to a table that
        holds rows: the install has no value to give them. status says so
        (refused, and a remedy that is not the command that will refuse),
        and the install refuses it by name rather than guessing."""
        database = await scratch.open(await scratch.create())
        await database.execute(
            "INSERT INTO jorb_dag_definition (name, queue, spec_hash) "
            "VALUES ('nightly', 'default', 'x')"
        )
        await database.execute("ALTER TABLE jorb_dag_definition DROP COLUMN spec_hash")

        state = await schema.status(database)

        assert state.refused
        assert state.remedy == schema.REFUSED_REMEDY
        assert any(
            "REFUSED" in line and "spec_hash" in line for line in state.problems()
        ), state.problems()
        with pytest.raises(SchemaRepairRefused, match="spec_hash"):
            await schema.install(database)

    async def test_a_complete_schema_has_nothing_to_say(self, scratch: ScratchSchemas):
        database = await scratch.open(await scratch.create())

        state = await schema.status(database)

        assert state.complete
        assert state.problems() == ()
        assert state.to_json() == {
            "complete": True,
            "missing_tables": [],
            "table_drift": [],
            "object_drift": [],
        }


# ============================================================================
# installed: the readiness question
# ============================================================================


class TestInstalled:
    async def test_false_on_an_empty_schema(self, scratch: ScratchSchemas):
        database = await scratch.open(await scratch.create(install=False))

        assert not await schema.installed(database)
        state = await schema.status(database)
        assert state.absent
        assert state.missing_tables == schema.TABLES

    async def test_true_after_install(self, scratch: ScratchSchemas):
        database = await scratch.open(await scratch.create(install=False))

        await schema.install(database)

        assert await schema.installed(database)

    async def test_a_missing_function_is_not_installed(self, scratch: ScratchSchemas):
        database = await scratch.open(await scratch.create())
        await database.execute("DROP FUNCTION jorb_claim_queue_lock(text)")

        assert not await schema.installed(database)

    async def test_drift_that_leaves_every_object_present_is_still_installed(
        self, scratch: ScratchSchemas
    ):
        """installed() is the cheap question -- every table and function is
        there -- and asks nothing about drift; that is status()'s."""
        database = await scratch.open(await scratch.create())
        await database.execute("DROP INDEX jorb_dag_idx")

        assert await schema.installed(database)
        assert not (await schema.status(database)).complete


# ============================================================================
# The names derived from the models
# ============================================================================


class TestDerivedNames:
    async def test_tables_functions_and_triggers_are_what_an_install_creates(
        self, scratch: ScratchSchemas
    ):
        database = await scratch.open(await scratch.create())
        tables = {
            r["relname"]
            for r in await database.query(
                "SELECT c.relname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relkind = 'r'"
            )
        }
        functions = {
            r["proname"]
            for r in await database.query(
                "SELECT p.proname FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = current_schema()"
            )
        }
        triggers = {
            r["tgname"]
            for r in await database.query(
                "SELECT t.tgname FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND NOT t.tgisinternal"
            )
        }

        assert set(schema.TABLES) == tables
        assert set(schema.FUNCTIONS) == functions
        assert set(schema.TRIGGERS) == triggers
        assert len(schema.TRIGGERS) == len(set(schema.TRIGGERS))


# ============================================================================
# The startup preflight every daemon shares
# ============================================================================


class TestPreflightProblem:
    """``schema.preflight_problem`` -- the one question pj, hyper jobs monitor and
    hyper jobs scheduler each ask once before their loop; the daemons' own tests
    cover only their WIRING (that they call this, before the loop, and turn
    the answer into an exit code)."""

    async def test_a_usable_database_has_no_problem(self, database_url: str):
        assert await schema.preflight_problem(database_url) is None

    async def test_a_database_without_the_schema_names_the_remedy(
        self, scratch: ScratchSchemas
    ):
        """The problem string has to carry BOTH halves an operator needs:
        which database (and which schema in it), and what to do about it."""
        empty = await scratch.create(install=False)

        problem = await schema.preflight_problem(empty.url)

        assert problem is not None
        assert database_name(empty.url) in problem
        assert empty.schema in problem
        assert schema.SETUP_REMEDY in problem

    async def test_an_unreachable_database_names_the_target_not_the_password(self):
        """A failure message must say WHICH database -- an operator running
        four deployments cannot act on "connection refused" -- and must do it
        without printing the password the URL carries."""
        problem = await schema.preflight_problem(
            # privileged and unbound: connection refused, now
            "postgresql://nobody:hunter2-must-not-be-logged@127.0.0.1:1/pyjobby"
        )

        assert problem is not None
        assert "127.0.0.1:1/pyjobby" in problem
        assert "hunter2" not in problem


class TestAnAddedCheckOverViolatingRows:
    """A CHECK the schema is missing, over rows that violate it: the install
    adds it NOT VALID and refuses to validate it, naming the rows -- so
    ``status`` must report the same refusal (with the count), not a plain
    "missing check" whose remedy is the command that will refuse."""

    async def test_status_and_install_agree_and_the_rows_are_counted(
        self, scratch: ScratchSchemas
    ):
        database = await scratch.open(await scratch.create())
        await database.execute(
            "ALTER TABLE jorb_schedule DROP CONSTRAINT jorb_schedule_every_positive"
        )
        for name in ("backwards-a", "backwards-b"):
            await database.execute(
                "INSERT INTO jorb_schedule (name, job_name, every_seconds, "
                "anchor, next_run_at) VALUES ($1, 'x.Y', -5, now(), now())",
                name,
            )

        state = await schema.status(database)

        assert state.refused, state.problems()
        assert state.remedy == schema.REFUSED_REMEDY
        refused = [line for line in state.problems() if "REFUSED" in line]
        assert any(
            "jorb_schedule_every_positive" in line and "2 row" in line
            for line in refused
        ), state.problems()
        with pytest.raises(SchemaRepairRefused, match="jorb_schedule_every_positive"):
            await schema.install(database)

    async def test_a_check_over_a_column_the_install_adds_is_counted(
        self, scratch: ScratchSchemas
    ):
        """The column comes back NULL on every row, so a row whose tenant
        kind is set violates the tenant-pair CHECK once it is added: status
        counts it over the rows as the install will leave them, the way an
        added NOT NULL column over a populated table is refused."""
        database = await scratch.open(await scratch.create())
        await database.execute(
            "ALTER TABLE jorb_schedule DROP CONSTRAINT jorb_schedule_tenant_pair"
        )
        await database.execute("ALTER TABLE jorb_schedule DROP COLUMN tenant_id")
        await database.execute(
            "INSERT INTO jorb_schedule (name, job_name, cron, tenant_kind, "
            "next_run_at) VALUES ('half-a-tenant', 'x.Y', '0 3 * * *', 'org', now())"
        )

        state = await schema.status(database)

        assert state.refused, state.problems()
        assert any(
            "REFUSED" in line
            and "jorb_schedule_tenant_pair" in line
            and "1 row" in line
            for line in state.problems()
        ), state.problems()
        with pytest.raises(SchemaRepairRefused, match="jorb_schedule_tenant_pair"):
            await schema.install(database)

    async def test_a_check_over_a_column_the_install_converts_is_counted(
        self, scratch: ScratchSchemas
    ):
        """The interval column holds TEXT; the install converts it, then the
        positive-interval CHECK refuses the row holding -5. status counts it
        over the converted values."""
        database = await scratch.open(await scratch.create())
        await database.execute(
            "ALTER TABLE jorb_schedule DROP CONSTRAINT jorb_schedule_every_positive"
        )
        await database.execute(
            "ALTER TABLE jorb_schedule ALTER COLUMN every_seconds TYPE text"
        )
        await database.execute(
            "INSERT INTO jorb_schedule (name, job_name, every_seconds, anchor, "
            "next_run_at) VALUES ('backwards', 'x.Y', '-5', now(), now())"
        )

        state = await schema.status(database)

        assert state.refused, state.problems()
        assert any(
            "REFUSED" in line
            and "jorb_schedule_every_positive" in line
            and "1 row" in line
            for line in state.problems()
        ), state.problems()
        with pytest.raises(SchemaRepairRefused, match="jorb_schedule_every_positive"):
            await schema.install(database)

    async def test_an_added_column_whose_rows_satisfy_the_check_is_not_refused(
        self, scratch: ScratchSchemas
    ):
        """The count is of violating rows: a column added back NULL on rows
        whose tenant kind is NULL too leaves the pair CHECK satisfied, and
        the install adds and validates it."""
        database = await scratch.open(await scratch.create())
        await database.execute(
            "ALTER TABLE jorb_schedule DROP CONSTRAINT jorb_schedule_tenant_pair"
        )
        await database.execute("ALTER TABLE jorb_schedule DROP COLUMN tenant_id")
        await database.execute(
            "INSERT INTO jorb_schedule (name, job_name, cron, next_run_at) "
            "VALUES ('untenanted', 'x.Y', '0 3 * * *', now())"
        )

        state = await schema.status(database)

        assert not state.refused, state.problems()
        await schema.install(database)
        assert (await schema.status(database)).complete
