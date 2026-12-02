"""A tenant-scoped row can only name a parent of its own organization — in the
schema, not just in the managers.

# hyper-test: db_isolated

Run: uv run hyper-test tenant_scoped_foreign_keys

What was wrong
--------------
A ``TenantMixin`` model's foreign key to another ``TenantMixin`` model was a
plain ``column REFERENCES parent (id)``. The scoped managers never write a row
naming another organization's parent, but the database accepted one from any
other writer — a raw statement, a fixture, a migration, a bug in a service's
own writer — and from then on the row was half in one organization and half in
another: its parent invisible to it, a cascade from the other organization
reaching it.

What this proves
----------------
* DDL: a row-scoped table keyed by one column carries ``UNIQUE (tenant_id,
  id)``; a row-scoped child's foreign key to it is ``FOREIGN KEY (tenant_id,
  col) REFERENCES parent (tenant_id, id)``, and ``SET NULL`` writes ``(col)``
  alone. A key to an unscoped table, to a named column, or from an unscoped
  table stays single-column. A table that declares ``(tenant_id, id)`` itself
  keeps its own declaration (no duplicate).
* The database refuses a child row of organization 2 naming organization 1's
  parent, accepts one of organization 1, nulls only the column on a ``SET
  NULL`` delete and removes the row on a ``CASCADE`` one.
* The migration differ reads the live tables back as their models: no drift.
* A table an older release created (a single-column key, no ``(tenant_id,
  id)`` key) is repaired to the scoped key in one replace — and while a
  cross-organization row is present the repair refuses, naming the table,
  the column and the row count, and changes nothing.

Peak RSS: 78 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db import IntegrityError
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    foreign_key_scope,
    generate_ddl_for_model,
)
from hyperdjango.tenancy import TenantMixin
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class ScopedTeam(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tsfk_teams"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class Plain(TimestampMixin, Model):
    class Meta:
        table = "tsfk_plain"

    id: int = Field(primary_key=True, auto=True)


class ScopedMember(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tsfk_members"

    id: int = Field(primary_key=True, auto=True)
    team_id: int = Field(foreign_key=ScopedTeam, on_delete="CASCADE")
    backup_team_id: int | None = Field(
        default=None, foreign_key=ScopedTeam, on_delete="SET NULL"
    )
    plain_id: int | None = Field(default=None, foreign_key=Plain)
    named_id: int | None = Field(default=None, foreign_key="tsfk_teams.id")


class Unscoped(TimestampMixin, Model):
    class Meta:
        table = "tsfk_unscoped"

    id: int = Field(primary_key=True, auto=True)
    team_id: int = Field(foreign_key=ScopedTeam)


class DeclaresItsKey(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tsfk_declares"
        unique_together = [("id", "tenant_id")]

    id: int = Field(primary_key=True, auto=True)


TABLES: tuple[type[Model], ...] = (ScopedTeam, Plain, ScopedMember, Unscoped)


def _create_sql(model: type[Model]) -> str:
    return next(
        s for s in generate_ddl_for_model(model) if "CREATE" in s and "TABLE" in s
    )


def test_ddl() -> None:
    print("\n── DDL ──")
    team = _create_sql(ScopedTeam)
    check(
        "a row-scoped table keyed by one column carries UNIQUE (tenant_id, id)",
        'UNIQUE ("tenant_id", "id")' in team,
        team,
    )
    member = _create_sql(ScopedMember)
    check(
        "a scoped child's key is (tenant_id, team_id) REFERENCES (tenant_id, id)",
        'FOREIGN KEY ("tenant_id", "team_id") REFERENCES "tsfk_teams" '
        '("tenant_id", "id") ON DELETE CASCADE' in member,
        member,
    )
    check(
        "…and SET NULL writes the column alone, never the organization",
        'ON DELETE SET NULL ("backup_team_id")' in member,
        member,
    )
    check(
        "…with no single-column REFERENCES on either column",
        '"team_id" INTEGER NOT NULL REFERENCES' not in member
        and '"backup_team_id" INTEGER REFERENCES' not in member,
        member,
    )
    check(
        "a key to an unscoped table and one to a named column stay single-column",
        foreign_key_scope(ScopedMember, "plain_id") is None
        and foreign_key_scope(ScopedMember, "named_id") is None
        and 'REFERENCES "tsfk_plain"("id")' in member,
        member,
    )
    check(
        "a key from an unscoped table stays single-column",
        foreign_key_scope(Unscoped, "team_id") is None,
    )
    declares = _create_sql(DeclaresItsKey)
    check(
        "a table that declares the key itself keeps one UNIQUE over it",
        declares.count("UNIQUE (") == 1,
        declares,
    )


async def _rows(db: Database) -> tuple[int, int]:
    a = await db.query_val(
        "INSERT INTO tsfk_teams (tenant_id, name, created_at, updated_at) "
        "VALUES (1, 'a', now(), now()) RETURNING id"
    )
    b = await db.query_val(
        "INSERT INTO tsfk_teams (tenant_id, name, created_at, updated_at) "
        "VALUES (2, 'b', now(), now()) RETURNING id"
    )
    return a, b


async def _member(db: Database, tenant: int, team: int, backup: int | None) -> int:
    return await db.query_val(
        "INSERT INTO tsfk_members (tenant_id, team_id, backup_team_id, "
        "created_at, updated_at) VALUES ($1, $2, $3, now(), now()) RETURNING id",
        tenant,
        team,
        backup,
    )


async def test_the_database_refuses(db: Database) -> None:
    print("\n── The database refuses another organization's parent ──")
    a, b = await _rows(db)
    refused = ""
    try:
        await _member(db, 2, a, None)
    except IntegrityError as exc:
        refused = str(exc)
    check(
        "a row of organization 2 naming organization 1's team is refused",
        "foreign key" in refused.lower(),
        refused,
    )
    refused = ""
    try:
        await _member(db, 1, a, b)
    except IntegrityError as exc:
        refused = str(exc)
    check("…so is a nullable key naming it", "foreign key" in refused.lower(), refused)
    kept = await _member(db, 1, a, a)
    gone = await _member(db, 2, b, None)
    check("a row naming its own organization's team is accepted", kept > 0)
    await db.execute("DELETE FROM tsfk_teams WHERE id = $1", b)
    check(
        "CASCADE removes the row of the deleted team",
        await db.query_val("SELECT count(*) FROM tsfk_members WHERE id = $1", gone)
        == 0,
    )
    other = await db.query_val(
        "INSERT INTO tsfk_teams (tenant_id, name, created_at, updated_at) "
        "VALUES (1, 'c', now(), now()) RETURNING id"
    )
    await db.execute("UPDATE tsfk_members SET team_id = $1 WHERE id = $2", other, kept)
    await db.execute("DELETE FROM tsfk_teams WHERE id = $1", a)
    row = await db.query_one(
        "SELECT tenant_id, backup_team_id FROM tsfk_members WHERE id = $1", kept
    )
    check(
        "SET NULL clears the backup team and leaves the organization",
        row is not None and row["backup_team_id"] is None and row["tenant_id"] == 1,
        repr(row),
    )


async def _drift(db: Database) -> list[str]:
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset(m._meta.table for m in TABLES)
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(m) for m in TABLES], snapshot)
    return [op.description() for op in ops if "Drop table" not in op.description()]


async def test_no_drift(db: Database) -> None:
    print("\n── The live tables read back as their models ──")
    drift = await _drift(db)
    check("the differ finds nothing to change", drift == [], str(drift))


async def _older_release(db: Database) -> None:
    """The tables as a release before scoped keys created them."""
    await db.execute("DROP TABLE IF EXISTS tsfk_members, tsfk_unscoped")
    await db.execute(
        "ALTER TABLE tsfk_teams DROP CONSTRAINT IF EXISTS tsfk_teams_tenant_id_id_key"
    )
    await db.execute(
        "CREATE TABLE tsfk_members ("
        "id SERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL, "
        "team_id INTEGER NOT NULL REFERENCES tsfk_teams(id) ON DELETE CASCADE, "
        "backup_team_id INTEGER REFERENCES tsfk_teams(id) ON DELETE SET NULL, "
        "plain_id INTEGER REFERENCES tsfk_plain(id), "
        "named_id INTEGER REFERENCES tsfk_teams(id), "
        "created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL)"
    )
    await create_table_for_model(Unscoped, db=db)
    await create_table_for_model(
        ScopedMember, db=db
    )  # IF NOT EXISTS: the old one stays
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_tsfk_members_tenant_id "
        "ON tsfk_members (tenant_id)"
    )


async def test_repair(db: Database) -> None:
    print("\n── An older release's tables are repaired, or refused by name ──")
    await _older_release(db)
    x = await db.query_val(
        "INSERT INTO tsfk_teams (tenant_id, name, created_at, updated_at) "
        "VALUES (1, 'x', now(), now()) RETURNING id"
    )
    y = await db.query_val(
        "INSERT INTO tsfk_teams (tenant_id, name, created_at, updated_at) "
        "VALUES (2, 'y', now(), now()) RETURNING id"
    )
    crossing = await _member(db, 2, x, None)
    refused: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair_all(db, list(TABLES))
    except SchemaRepairRefused as exc:
        refused = exc
    named = "" if refused is None else str(refused)
    check(
        "a cross-organization row makes the repair refuse, naming table and column",
        refused is not None and "tsfk_members" in named and "team_id" in named,
        named,
    )
    check(
        "…and the single-column key is still the one in place",
        await db.query_val(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = "
            "to_regclass('tsfk_members') AND contype = 'f' "
            "AND conname = 'tsfk_members_team_id_fkey'"
        )
        == 1,
    )
    await db.execute("UPDATE tsfk_members SET team_id = $1 WHERE id = $2", y, crossing)
    await SchemaRepairer.repair_all(db, list(TABLES))
    keys = await db.query(
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = to_regclass('tsfk_members') AND contype = 'f' "
        "ORDER BY conname"
    )
    defs = {str(k["conname"]): str(k["def"]) for k in keys}
    check(
        "with the row corrected, the scoped key replaces the single-column one",
        "tsfk_members_tenant_id_team_id_fkey" in defs
        and "tsfk_members_team_id_fkey" not in defs
        and "SET NULL (backup_team_id)" in " ".join(defs.values()),
        str(defs),
    )
    check("…and the tables read back as their models", await _drift(db) == [])
    refused_row = ""
    try:
        await _member(db, 1, y, None)
    except IntegrityError as exc:
        refused_row = str(exc)
    check(
        "…and the repaired table refuses another organization's team",
        "foreign key" in refused_row.lower(),
        refused_row,
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        for model in reversed(TABLES):
            await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
        for model in TABLES:
            await create_table_for_model(model, db=db)
        await test_the_database_refuses(db)
        await test_no_drift(db)
        await test_repair(db)
    finally:
        await db.disconnect()


def main() -> bool:
    test_ddl()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
