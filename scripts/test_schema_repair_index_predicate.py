"""Schema repair rebuilds a declared index whose live definition is not the model's.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_index_predicate

What was wrong
--------------
``SchemaDiffer._diff_indexes`` matched a ``Meta.indexes`` entry against the
live table by NAME and nothing else, and ``CREATE INDEX IF NOT EXISTS`` does
the same. So when a model changed what an index says while keeping its name —
the organization API-key tables' partial unique on ``(org_id, name)`` gained
``AND superseded_at IS NULL`` so a rotated key and its successor can share a
name through the overlap window — every database created before the change
kept the OLD index forever. ``SchemaRepairer`` reported no drift, and the
invariant was enforced as it used to be: a rotation keeping the name answered
409 on exactly the databases that had been in service longest, until someone
recreated the table by hand. The same held for an index whose columns or
uniqueness changed under one name. And a per-field index the model withdrew
(``index=True`` removed) stayed on every existing table, a write on every
insert that nothing reads.

What this proves
----------------
A table created from an OLD declaration of the model — a narrower partial
unique predicate, a composite index over other columns, a non-unique index
since declared unique, and a per-field index the model withdrew — is planned
for repair with exactly those four named, and the behaviour the stale
predicate caused (a superseded row and a live row sharing a name refused) is
gone after the repair, while the declared uniqueness among live rows still
binds. The repaired table re-plans to NO drift: the comparison is PostgreSQL's
own deparse on both sides, so it is exact and idempotent. A declared unique
index that existing rows violate is refused (``SchemaRepairRefused``) naming
the index, the rows in a shared key and the key, and the old index is still
there afterwards. Tables freshly created from every shipped
organization, RBAC and metering model plan to no drift, so the comparison
raises nothing on a correct schema.

Peak RSS: 154 MB (measured) — a few small tables.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from hyperdjango.auth.user import RBAC_MODELS, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.metering import METERING_MODELS
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model, create_table_for_model
from hyperdjango.orgs.models import ORG_MODELS, drop_org_tables, ensure_org_tables
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "repair_index_drift"


class DriftOld(TimestampMixin, Model):
    """The table as an older release of the model created it."""

    class Meta:
        table = TABLE
        indexes = [
            Index(
                fields=("org_id", "name"),
                unique=True,
                where="active",
                name="uq_drift_live_name",
            ),
            Index(fields=("org_id",), name="idx_drift_roster"),
            Index(fields=("code",), name="idx_drift_code"),
        ]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    name: str = Field(default="")
    code: str = Field(default="")
    active: bool = Field(default=True)
    superseded_at: datetime | None = Field(default=None)
    tag: str = Field(default="", index=True)


class DriftNew(TimestampMixin, Model):
    """The model now: the same names, other definitions, and no tag index."""

    class Meta:
        table = TABLE
        indexes = [
            Index(
                fields=("org_id", "name"),
                unique=True,
                where="active AND superseded_at IS NULL",
                name="uq_drift_live_name",
            ),
            Index(fields=("org_id", "name"), name="idx_drift_roster"),
            Index(fields=("code",), unique=True, name="idx_drift_code"),
        ]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    name: str = Field(default="")
    code: str = Field(default="")
    active: bool = Field(default=True)
    superseded_at: datetime | None = Field(default=None)
    tag: str = Field(default="")


async def _indexdef(db: Database, name: str) -> str:
    value = await db.query_val(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = $1",
        name,
    )
    return "" if value is None else str(value)


async def _insert(db: Database, name: str, code: str, superseded: bool) -> str:
    """Insert one row; the error's text when the database refuses it, else ''."""
    try:
        await db.execute(
            f"INSERT INTO {TABLE} (org_id, name, code, active, superseded_at, tag, "
            "created_at, updated_at) VALUES (1, $1, $2, TRUE, $3, '', now(), now())",
            name,
            code,
            datetime.now(UTC) if superseded else None,
        )
    except DatabaseError as exc:
        return str(exc)
    return ""


async def test_stale_definitions_are_rebuilt(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await create_table_for_model(DriftOld, db=db)

    refused = await _insert(db, "ci", "a", superseded=True)
    check("a superseded row is written", refused == "", refused)
    refused = await _insert(db, "ci", "b", superseded=False)
    check(
        "under the OLD predicate its live successor with the same name is refused",
        refused != "",
        "the stale index must be what makes the rotation fail",
    )

    plan = await SchemaRepairer.plan(db, DriftNew)
    rebuilt = {op.name: op.reason for op in plan.rebuild_indexes}
    check(
        "the partial unique whose predicate changed is planned for rebuild",
        "uq_drift_live_name" in rebuilt,
        repr(rebuilt),
    )
    check(
        "the index whose columns changed is planned for rebuild",
        rebuilt.get("idx_drift_roster", "").startswith("columns"),
        repr(rebuilt),
    )
    check(
        "the index since declared unique is planned for rebuild",
        rebuilt.get("idx_drift_code") == "declared unique",
        repr(rebuilt),
    )
    check(
        "exactly those three, nothing else",
        set(rebuilt) == {"uq_drift_live_name", "idx_drift_roster", "idx_drift_code"},
        repr(rebuilt),
    )
    check(
        "the per-field index the model withdrew is planned for drop",
        [op.name for op in plan.drop_stale_indexes] == [f"idx_{TABLE}_tag"],
        repr(plan.drop_stale_indexes),
    )

    repair = await SchemaRepairer.repair(db, DriftNew)
    check(
        "the repair reports the three rebuilds and the drop",
        set(repair.rebuilt_indexes)
        == {"uq_drift_live_name", "idx_drift_roster", "idx_drift_code"}
        and repair.dropped_indexes == (f"idx_{TABLE}_tag",),
        repr(repair),
    )
    check(
        "the live index now carries the declared predicate",
        "superseded_at IS NULL" in await _indexdef(db, "uq_drift_live_name"),
        await _indexdef(db, "uq_drift_live_name"),
    )
    check(
        "the live index now has the declared columns",
        "(org_id, name)" in await _indexdef(db, "idx_drift_roster"),
        await _indexdef(db, "idx_drift_roster"),
    )
    check(
        "the withdrawn per-field index is gone",
        await _indexdef(db, f"idx_{TABLE}_tag") == "",
    )

    refused = await _insert(db, "ci", "b", superseded=False)
    check(
        "the live successor sharing the superseded row's name is now accepted",
        refused == "",
        refused,
    )
    refused = await _insert(db, "ci", "c", superseded=False)
    check(
        "a second LIVE row with that name is still refused",
        refused != "",
        "the rebuilt index must still bind among live rows",
    )
    refused = await _insert(db, "other", "a", superseded=False)
    check("the code index now binds as unique", refused != "", refused)

    again = await SchemaRepairer.plan(db, DriftNew)
    check(
        "the repaired table plans to no drift (the comparison is idempotent)",
        not again.has_drift,
        repr(again),
    )


async def test_a_refused_rebuild_keeps_the_old_index(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await create_table_for_model(DriftOld, db=db)
    for name in ("x", "y"):
        refused = await _insert(db, name, "same", superseded=False)
        check(f"row {name} with a shared code is written", refused == "", refused)

    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, DriftNew)
    except SchemaRepairRefused as exc:
        raised = exc
    check(
        "declaring unique over rows that violate it is refused naming the "
        "index, the rows that share a key and the key",
        raised is not None
        and "repair_index_drift.idx_drift_code: unique index (code) is declared"
        in str(raised)
        and "(2 row(s)), e.g. (same)" in str(raised),
        repr(raised),
    )
    check(
        "and the old index is still on the table",
        "(code)" in await _indexdef(db, "idx_drift_code")
        and "UNIQUE" not in await _indexdef(db, "idx_drift_code"),
        await _indexdef(db, "idx_drift_code"),
    )
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")


async def test_fresh_shipped_tables_plan_no_drift(db: Database) -> None:
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await ensure_org_tables(db)
    for model in METERING_MODELS:
        await create_table_for_model(model, db=db, drop=True)
    models = [*RBAC_MODELS, *ORG_MODELS, *METERING_MODELS]
    plans = await SchemaRepairer.plan_many(db, models)
    drifted = {
        plan.table: [op.description() for op in plan.rebuild_indexes]
        + [op.description() for op in plan.drop_stale_indexes]
        for plan in plans
        if plan.rebuild_indexes or plan.drop_stale_indexes
    }
    check(
        "every freshly created shipped table plans no index rebuild or drop",
        drifted == {},
        repr(drifted),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── a stale declared index is rebuilt ──")
        await test_stale_definitions_are_rebuilt(db)
        print("\n── a rebuild existing rows refuse changes nothing ──")
        await test_a_refused_rebuild_keeps_the_old_index(db)
        print("\n── a correct schema plans nothing ──")
        await test_fresh_shipped_tables_plan_no_drift(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
