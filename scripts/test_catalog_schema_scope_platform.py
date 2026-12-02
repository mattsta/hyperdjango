"""The platform's catalogue reads answer about the schema the connection works in.

What was wrong: every platform function that asks the PostgreSQL catalogue
about a table named the table without saying which schema it meant, or named
the wrong one outright.

- ``DatabaseIntrospector.introspect`` (hyperdjango/migrations.py) defaulted to
  ``schema="public"``. Every ``SchemaRepairer`` entry point (``plan``,
  ``plan_many``, ``repair``, ``repair_all``) inherited that default, and so did
  every caller that passed nothing: ``ensure_rbac_tables``, the doctor's
  ``database/rbac_schema`` check, ``makemigrations``/``migrate``/``check``, and
  ``hyper inspectdb`` (whose ``--schema`` option defaulted to ``public``). But
  ``create_table_for_model`` writes an unqualified ``CREATE TABLE``, which lands
  in ``current_schema()``. On a connection whose ``search_path`` puts another
  schema first — a tenant-per-schema deployment, a runner schema — the walk read
  ``public`` while every write went elsewhere: a drifted table was reported as
  absent and never repaired, and a same-named table in ``public`` was diffed in
  its place, so the repair's ``ALTER TABLE`` (unqualified, so it hits the
  working schema) was computed from another table's shape.
- ``SafetyAnalyzer.analyze`` sized its warnings from ``pg_class WHERE relname =
  $1`` — every schema's table of that name, first row wins, which is the one in
  the lowest-numbered namespace, i.e. ``public``.
- The doctor's ``security/rbac_group_coverage`` asked ``information_schema.
  tables`` whether ANY schema had a ``hyper_users``, then queried the
  unqualified name, which resolves in the working schema only.
- The doctor's ``database/db_connect`` opened its native pool with the raw
  locator and no search path argument, so a ``?options=-csearch_path=…`` /
  ``?search_path=…`` locator — the one ``Database`` honours — was ignored and
  every native-handle check read the server default schema.
- The doctor's organizations check asked ``pg_indexes`` whether an index named
  ``idx_membership_default`` existed in ANY schema.

The fix: the introspector's default is ``None`` meaning ``current_schema()``,
resolved once per walk; the reltuples read goes through
``to_regclass(quote_ident($1))`` (search-path resolution, one row); the doctor
probes use ``to_regclass`` and ``schemaname = current_schema()``; the doctor
passes the locator's search path to its native pool as ``Database`` does.

What this proves, on a database of its own whose ``public`` schema holds
same-named DECOY tables of a different shape and a pool whose ``search_path`` is
a second schema: the introspector reports the working schema's columns; the
repairer finds the working table and plans the column it lacks; the safety
analyzer reports the working table's row estimate; the security doctor check
says the working schema has no ``hyper_users`` and, once it does, reads that
one; the organizations doctor fact reports the index in the working schema
only; and an explicit ``schema="public"`` still reads ``public``.

Peak RSS from the run JSON: 157 MB (the interpreter and the native module; the
file itself holds a handful of rows and catalogue reads).

Run: uv run hyper-test catalog_schema_scope_platform
"""

# hyper-test: db_isolated
# hyper-test-isolation: database  # writes decoy tables into public and works in a second schema of its own

from __future__ import annotations

import asyncio

from hyperdjango.conf import search_path_url
from hyperdjango.database import Database
from hyperdjango.doctor._checks_database import check_db_connect
from hyperdjango.doctor._checks_orgs import _DEFAULT_MEMBERSHIP_INDEX, _read_facts
from hyperdjango.doctor._checks_security import check_rbac_group_coverage
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.migrations import (
    DatabaseIntrospector,
    DropTable,
    SafetyAnalyzer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.orgs.models import Organization
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

#: The schema the working pool resolves unqualified names in.
WORK_SCHEMA = "csp_work"

#: Rows written to the working table so its planner estimate is non-zero while
#: the public decoy's is zero.
WORK_ROWS = 50


class CspWidget(TimestampMixin, Model):
    """A model whose table exists in both schemas with different shapes."""

    class Meta:
        table = "csp_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")
    extra: str | None = Field(default=None)


async def reset(public: Database) -> None:
    await public.execute(f"DROP SCHEMA IF EXISTS {WORK_SCHEMA} CASCADE")
    await public.execute(f"CREATE SCHEMA {WORK_SCHEMA}")
    for table in (
        "csp_widgets",
        "hyper_users",
        "csp_decoy_membership",
        Organization._meta.table,
    ):
        await public.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")


async def build(public: Database, work: Database) -> None:
    # public: the full model shape plus a column only the decoy has, empty.
    await create_table_for_model(CspWidget, db=public)
    await public.execute("ALTER TABLE public.csp_widgets ADD COLUMN decoy_only TEXT")
    await public.execute("ANALYZE public.csp_widgets")
    await public.execute("CREATE TABLE public.hyper_users (id int)")
    # working schema: the model minus ``extra`` (drift), populated.
    await create_table_for_model(CspWidget, db=work)
    await work.execute("ALTER TABLE csp_widgets DROP COLUMN extra")
    for i in range(WORK_ROWS):
        await work.execute("INSERT INTO csp_widgets (name) VALUES ($1)", f"w{i}")
    await work.execute("ANALYZE csp_widgets")


async def test_introspector(work: Database) -> None:
    print("\n=== The introspector reads the working schema by default ===")
    snapshot = await DatabaseIntrospector.introspect(
        work, only_tables=frozenset({"csp_widgets"})
    )
    table = snapshot.tables.get("csp_widgets")
    check("the working table is found", table is not None, repr(snapshot.tables))
    if table is not None:
        names = set(table.columns)
        check("its columns lack the drifted one", "extra" not in names, repr(names))
        check(
            "the decoy's column is not reported", "decoy_only" not in names, repr(names)
        )
        check("its own columns are reported", {"id", "name"} <= names, repr(names))

    explicit = await DatabaseIntrospector.introspect(
        work, schema="public", only_tables=frozenset({"csp_widgets"})
    )
    decoy = explicit.tables.get("csp_widgets")
    check(
        "an explicit schema='public' still reads public",
        decoy is not None and "decoy_only" in decoy.columns,
        repr(explicit.tables),
    )


async def test_repairer(work: Database) -> None:
    print("\n=== The repairer plans the working table's drift ===")
    plan = await SchemaRepairer.plan(work, CspWidget)
    check("the working table exists to the repairer", plan.exists, repr(plan))
    added = [op.column for op in plan.add_columns]
    check("the missing column is planned", added == ["extra"], repr(added))

    repair = await SchemaRepairer.repair(work, CspWidget)
    check("the repair adds it", repair.added_columns == ("extra",), repr(repair))
    present = await work.query_val(
        "SELECT count(*) FROM pg_attribute WHERE attrelid = 'csp_widgets'::regclass "
        "AND attname = 'extra' AND NOT attisdropped"
    )
    check("the working table now holds the column", present == 1, repr(present))


async def test_safety_analyzer(work: Database) -> None:
    print("\n=== The safety analyzer sizes the working table ===")
    reports = await SafetyAnalyzer.analyze([DropTable(table="csp_widgets")], db=work)
    row_count = reports[0]["row_count"] if reports else None
    check(
        "the row estimate is the working table's",
        row_count == WORK_ROWS,
        f"row_count={row_count!r}",
    )


def test_security_doctor() -> None:
    print("\n=== security/rbac_group_coverage asks the working schema ===")
    ctx = DoctorContext(database_url=search_path_url(DB_URL, WORK_SCHEMA))
    connect = check_db_connect(ctx)
    check(
        "the doctor connects in the working schema",
        connect[0].status == CheckStatus.PASS,
        repr(connect),
    )
    results = check_rbac_group_coverage(ctx)
    check(
        "a hyper_users only in public reads as not found",
        results[0].status == CheckStatus.SKIP
        and results[0].message == "hyper_users table not found",
        repr(results),
    )


async def test_security_doctor_positive(work: Database) -> None:
    await work.execute(
        "CREATE TABLE hyper_users (id int PRIMARY KEY, username text, "
        "is_staff boolean, is_superuser boolean)"
    )
    await work.execute("CREATE TABLE hyper_groups (id int PRIMARY KEY, name text)")
    await work.execute(
        "CREATE TABLE hyper_user_groups (user_id int, group_id int, tenant_id int)"
    )
    await work.execute("INSERT INTO hyper_users VALUES (1, 'csp_staffer', true, false)")
    ctx = DoctorContext(database_url=search_path_url(DB_URL, WORK_SCHEMA))
    check_db_connect(ctx)
    results = check_rbac_group_coverage(ctx)
    check(
        "a hyper_users in the working schema is read",
        results[0].status == CheckStatus.WARN and "csp_staffer" in results[0].message,
        repr(results),
    )


async def test_orgs_doctor(public: Database, work: Database) -> None:
    print("\n=== The organizations fact reads the working schema's index ===")
    org_table = Organization._meta.table
    await public.execute("CREATE TABLE public.csp_decoy_membership (id int)")
    await public.execute(
        f"CREATE INDEX {_DEFAULT_MEMBERSHIP_INDEX} ON public.csp_decoy_membership (id)"
    )
    # One org table in the working schema: a partial install, which reports the
    # index fact without reading any rows.
    await work.execute(f"CREATE TABLE {org_table} (id int)")
    facts = await _read_facts(work)
    check("the working schema is a partial install", facts.installed, repr(facts))
    check(
        "an index only in public is not the working schema's",
        facts.default_index_present is False,
        repr(facts),
    )
    await work.execute(f"CREATE INDEX {_DEFAULT_MEMBERSHIP_INDEX} ON {org_table} (id)")
    facts = await _read_facts(work)
    check(
        "the working schema's own index is found",
        facts.default_index_present is True,
        repr(facts),
    )


async def main_async() -> bool:
    public = Database(DB_URL, min_size=1, max_size=4)
    await public.connect()
    await reset(public)
    work = Database(DB_URL, min_size=1, max_size=4, search_path=WORK_SCHEMA)
    await work.connect()
    try:
        await build(public, work)
        await test_introspector(work)
        await test_repairer(work)
        await test_safety_analyzer(work)
        test_security_doctor()
        await test_security_doctor_positive(work)
        await test_orgs_doctor(public, work)
    finally:
        await work.disconnect()
        await reset(public)
        await public.execute(f"DROP SCHEMA IF EXISTS {WORK_SCHEMA} CASCADE")
        await public.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
