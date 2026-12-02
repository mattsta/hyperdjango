"""A JSON document column created with the text default is repaired to ``{}``.

What was wrong. A tenant's settings and an
organization's settings and public metadata declared ``db_default="{}"`` on
dict fields. Once a JSON column's DEFAULT became its declared value's JSON
text, that str meant the JSON STRING, and every table created while the
declarations stood holds ``DEFAULT '"{}"'::jsonb``. The declarations now say
``{}``, but ``CREATE TABLE IF NOT EXISTS`` leaves an existing table as it was
created: a row inserted from SQL without those columns still gets the string
``"{}"`` where a mapping is declared. And the tenant table's provisioning
function only ever created its table; unlike the RBAC and organization ones it
never ran the schema repairer, so nothing but ``hyper setup`` would ever have
corrected it.

Why it mattered. The databases that ran the longest keep the wrong default
forever unless the repair path changes it, and a wrong default is a wrong
value in every row that takes it.

What this proves. With the three columns set to the old ``'"{}"'::jsonb``
default, ``SchemaRepairer.repair_all`` sets each to ``'{}'::jsonb`` and the
default evaluates to a JSON object; then, with the old default put back,
each subsystem's own provisioning function (``ensure_tenant_table``,
``ensure_rbac_tables``, ``ensure_org_tables``) does the same; and a tenant row
inserted from SQL without its settings reads back through the ORM as an empty
dict.

Run: uv run hyper-test json_document_default_repair
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.orgs.models import Organization, drop_org_tables, ensure_org_tables
from hyperdjango.sqlident import qi
from hyperdjango.tenancy import Tenant, ensure_tenant_table
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

OLD_DEFAULT = "'\"{}\"'::jsonb"
NEW_DEFAULT = "'{}'::jsonb"

COLUMNS: tuple[tuple[type, str], ...] = (
    (Tenant, "settings"),
    (Organization, "settings"),
    (Organization, "public_metadata"),
)

DEFAULT_SQL = (
    "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d "
    "JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
    "WHERE d.adrelid = to_regclass($1) AND a.attname = $2"
)


async def _column_default(db: Database, table: str, column: str) -> str | None:
    return await db.query_val(DEFAULT_SQL, table, column)


async def _age(db: Database) -> None:
    """Put every column back to the default the text declaration created."""
    for model_cls, column in COLUMNS:
        table = model_cls._meta.table
        await db.execute(
            f"ALTER TABLE {qi(table)} ALTER COLUMN {qi(column)} SET DEFAULT {OLD_DEFAULT}"
        )
        got = await _column_default(db, table, column)
        check(
            f"{table}.{column} starts with the old text default",
            got == OLD_DEFAULT,
            f"{got!r}",
        )


async def _check_repaired(db: Database, by: str) -> None:
    for model_cls, column in COLUMNS:
        table = model_cls._meta.table
        got = await _column_default(db, table, column)
        check(
            f"{by}: {table}.{column} defaults to the empty object",
            got == NEW_DEFAULT,
            f"{got!r}",
        )
        if got is not None:
            kind = await db.query_val(f"SELECT jsonb_typeof({got})")
            check(
                f"{by}: {table}.{column}'s default is a JSON object",
                kind == "object",
                f"{kind!r}",
            )


async def _tenant_row_reads_a_mapping(db: Database) -> None:
    table = Tenant._meta.table
    await db.execute(
        f"INSERT INTO {qi(table)} (name, slug) VALUES ($1, $2)", "Repaired", "repaired"
    )
    tenant = await Tenant.objects.get(slug="repaired")
    check(
        "a tenant inserted without settings reads back an empty mapping",
        tenant.settings == {} and isinstance(tenant.settings, dict),
        f"{tenant.settings!r}",
    )


async def run() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.execute(f"DROP TABLE IF EXISTS {qi(Tenant._meta.table)} CASCADE")
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_tenant_table(db)

        print("\n=== the schema repairer ===")
        await _age(db)
        await SchemaRepairer.repair_all(db, [Tenant, Organization])
        await _check_repaired(db, "repair_all")

        print("\n=== each subsystem's provisioning ===")
        await _age(db)
        await ensure_tenant_table(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await _check_repaired(db, "ensure_*")

        print("\n=== a row that takes the default ===")
        await _tenant_row_reads_a_mapping(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.execute(f"DROP TABLE IF EXISTS {qi(Tenant._meta.table)} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
