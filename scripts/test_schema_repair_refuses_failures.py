"""A schema repair treats only "already exists" as done; every other failure raises.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_refuses_failures

What was wrong
--------------
``SchemaRepairer.apply`` ran each ``ADD COLUMN`` and ``CREATE INDEX`` inside
``contextlib.suppress(IntegrityError, ProgrammingError)`` to tolerate a
concurrent repair that got there first. ``ProgrammingError`` is the whole of
SQLSTATE class 42 and kin: an undefined type, a column the index names that
does not exist, a DEFAULT PostgreSQL will not parse — and, since errors are
classified by SQLSTATE class, insufficient privilege (42501).
Every one of those left the column or index absent while the repair returned
normally, so ``ensure_rbac_tables`` and every other caller believed in a schema
the database did not hold.

What this proves
----------------
Against a live table: a column or index that is already there (42701 / 42P07,
the concurrent-repair race) is skipped and not reported as added; a column of
an undefined type and an index over a missing column each raise a typed
``ProgrammingError`` carrying their SQLSTATE, and the column is not in the
table afterwards.

Peak RSS: under 80 MB — one small table; the run ends before the sampler records it.
"""

from __future__ import annotations

import asyncio

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import ProgrammingError
from hyperdjango.migrations import (
    AddColumn,
    CreateIndex,
    SchemaRepairer,
    TableRepairPlan,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "repair_refusal"


async def _raised(db: Database, plan: TableRepairPlan) -> BaseException | None:
    try:
        await SchemaRepairer.apply(db, plan)
    except Exception as exc:  # noqa: BLE001 - the exception is the result
        return exc
    return None


async def _has_column(db: Database, column: str) -> bool:
    return bool(
        await db.query_val(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = $1 "
            "AND column_name = $2",
            TABLE,
            column,
        )
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (id int PRIMARY KEY, present int)")
        await db.execute(f"CREATE INDEX {TABLE}_present_idx ON {TABLE} (present)")

        raced = TableRepairPlan(
            table=TABLE,
            exists=True,
            add_columns=(AddColumn(table=TABLE, column="present", type_sql="int"),),
            add_indexes=(
                CreateIndex(
                    table=TABLE, name=f"{TABLE}_present_idx", columns=["present"]
                ),
            ),
        )
        done = await SchemaRepairer.apply(db, raced)
        check(
            "an already-present column and index are skipped, not reported added",
            done.added_columns == () and done.added_indexes == (),
            repr(done),
        )

        bad_type = TableRepairPlan(
            table=TABLE,
            exists=True,
            add_columns=(
                AddColumn(table=TABLE, column="fresh", type_sql="no_such_type_xyz"),
            ),
        )
        raised = await _raised(db, bad_type)
        check(
            "a column of an undefined type raises ProgrammingError 42704",
            isinstance(raised, ProgrammingError) and raised.sqlstate == "42704",
            repr(raised),
        )
        check(
            "and the column is not in the table",
            not await _has_column(db, "fresh"),
        )

        bad_index = TableRepairPlan(
            table=TABLE,
            exists=True,
            add_indexes=(
                CreateIndex(
                    table=TABLE, name=f"{TABLE}_missing_idx", columns=["missing"]
                ),
            ),
        )
        raised = await _raised(db, bad_index)
        check(
            "an index over a missing column raises ProgrammingError 42703",
            isinstance(raised, ProgrammingError) and raised.sqlstate == "42703",
            repr(raised),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
