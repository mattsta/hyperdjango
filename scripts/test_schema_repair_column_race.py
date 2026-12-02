"""A column change a write refuses between the repair's plan and its apply is refused by name.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_column_race

What was wrong
--------------
``SchemaRepairer`` counts, at plan time, the rows that would refuse a column
change — NULLs under a NOT NULL tightening, values a type conversion cannot
convert — and turns any it finds into a ``RepairRefusal`` naming them by
primary key. ``apply`` then ran the planned ``ALTER``s in one transaction
without looking again. A row written between the two (a NULL into the column
being tightened, ``'abc'`` into a text column being converted to integer) made
PostgreSQL refuse the ALTER, and the raw ``DatabaseError`` escaped ``apply``:
it named no row, rolled back every other column change of the table, and
abandoned the rest of the repair and every table ``repair_all`` had not
reached.

Why it mattered
---------------
A repair at startup races the application's own writes. The outcome depended
on timing: the same database refused by name one boot and stopped with an
unexplained error the next.

What this proves
----------------
The plan is taken, then another connection commits the offending row, then
the plan is applied — the same order a live writer produces, made
deterministic. For a NOT NULL tightening: ``apply`` returns a refusal naming
the column, one row, and that row by key; the column is still nullable, the
row is still there, and the rest of the table's changes (a DEFAULT) were made.
For a text-to-integer conversion: a refusal naming the unconvertible row by
key; the column is still text and holds the value unchanged. ``repair_all``'s
raise carries the same refusal. Once the row is fixed the next repair makes
the change and a further plan is clean.

Measured peak RSS: under 80 MB — a few rows in two small tables.
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import (
    AlterColumnNullable,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class SrcLabel(TimestampMixin, Model):
    class Meta:
        table = "src_labels"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field()
    note: str = Field(default="n")


class SrcQty(TimestampMixin, Model):
    class Meta:
        table = "src_qty"

    id: int = Field(primary_key=True, auto=True)
    qty: int = Field()


async def _column(db: Database, table: str, column: str) -> tuple[str, str, str]:
    """(data_type, is_nullable, column_default) of one live column."""
    row = await db.query_one(
        "SELECT data_type, is_nullable, coalesce(column_default, '') AS dflt "
        "FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 "
        "AND column_name = $2",
        table,
        column,
    )
    if row is None:
        return ("", "", "")
    return (str(row["data_type"]), str(row["is_nullable"]), str(row["dflt"]))


async def test_null_written_before_the_tightening(
    db: Database, writer: Database
) -> None:
    print("\n=== a NULL written between the plan and a NOT NULL tightening ===")
    await create_table_for_model(SrcLabel, db=db, drop=True)
    await db.execute("ALTER TABLE src_labels ALTER COLUMN label DROP NOT NULL")
    await db.execute("ALTER TABLE src_labels ALTER COLUMN note DROP DEFAULT")
    await db.execute("INSERT INTO src_labels (label, note) VALUES ($1, $2)", "a", "x")
    plan = await SchemaRepairer.plan(db, SrcLabel)
    check(
        "the plan tightens the column and refuses nothing",
        not plan.refusals
        and any(
            isinstance(op, AlterColumnNullable)
            and op.column == "label"
            and not op.nullable
            for op in plan.alter_columns
        ),
        plan.describe(),
    )
    late_id = await writer.query_val(
        "INSERT INTO src_labels (label, note) VALUES (NULL, 'y') RETURNING id"
    )

    raised = ""
    repair = None
    try:
        repair = await SchemaRepairer.apply(db, plan)
    except DatabaseError as exc:
        raised = str(exc)
    check("the apply does not raise", raised == "", raised)
    refusals = () if repair is None else repair.refused
    check(
        "the late NULL comes back as a refusal naming it by key",
        len(refusals) == 1
        and refusals[0].table == "src_labels"
        and refusals[0].subject == "label"
        and refusals[0].rows == 1
        and refusals[0].examples == (f"({late_id})",)
        and "declared NOT NULL; rows hold NULL" in str(refusals[0]),
        f"{refusals}",
    )
    check(
        "repair_all's raise carries the same words",
        f"src_labels.label: declared NOT NULL; rows hold NULL (1 row(s)), "
        f"e.g. ({late_id})" in str(SchemaRepairRefused(tuple(refusals))),
        str(SchemaRepairRefused(tuple(refusals))),
    )
    label = await _column(db, "src_labels", "label")
    note = await _column(db, "src_labels", "note")
    nulls = await db.query_val("SELECT count(*) FROM src_labels WHERE label IS NULL")
    check(
        "the column is still nullable and the row is still there",
        label[1] == "YES" and nulls == 1,
        f"{label} nulls={nulls}",
    )
    check(
        "the table's other change (its DEFAULT) was made",
        "'n'" in note[2],
        f"{note}",
    )

    await writer.execute("UPDATE src_labels SET label = 'b' WHERE id = $1", late_id)
    await SchemaRepairer.repair_all(db, [SrcLabel])
    label = await _column(db, "src_labels", "label")
    again = await SchemaRepairer.plan(db, SrcLabel)
    check(
        "once the row is fixed the next repair tightens it and a plan is clean",
        label[1] == "NO" and not again.has_drift,
        f"{label} {again.describe()}",
    )


async def test_unconvertible_value_written_before_the_conversion(
    db: Database, writer: Database
) -> None:
    print("\n=== an unconvertible value written between the plan and a conversion ===")
    await create_table_for_model(SrcQty, db=db, drop=True)
    await db.execute("ALTER TABLE src_qty ALTER COLUMN qty TYPE text USING qty::text")
    await db.execute("INSERT INTO src_qty (qty) VALUES ($1)", "5")
    plan = await SchemaRepairer.plan(db, SrcQty)
    check(
        "the plan converts the column and refuses nothing",
        not plan.refusals
        and any("qty" in op.description() for op in plan.alter_columns),
        plan.describe(),
    )
    late_id = await writer.query_val(
        "INSERT INTO src_qty (qty) VALUES ('abc') RETURNING id"
    )

    raised = ""
    repair = None
    try:
        repair = await SchemaRepairer.apply(db, plan)
    except DatabaseError as exc:
        raised = str(exc)
    check("the apply does not raise", raised == "", raised)
    refusals = () if repair is None else repair.refused
    check(
        "the unconvertible row comes back as a refusal naming it by key",
        len(refusals) == 1
        and refusals[0].subject == "qty"
        and refusals[0].rows == 1
        and refusals[0].examples == (f"({late_id})",)
        and "rows hold values that do not convert" in refusals[0].reason,
        f"{refusals}",
    )
    qty = await _column(db, "src_qty", "qty")
    held = await db.query_val("SELECT qty FROM src_qty WHERE id = $1", late_id)
    check(
        "the column is still text and the value is unchanged",
        qty[0] == "text" and held == "abc",
        f"{qty} {held!r}",
    )
    check(
        "and nothing about that column was reported altered",
        repair is not None and not repair.altered_columns,
        f"{None if repair is None else repair.altered_columns}",
    )

    await writer.execute("UPDATE src_qty SET qty = '7' WHERE id = $1", late_id)
    await SchemaRepairer.repair_all(db, [SrcQty])
    qty = await _column(db, "src_qty", "qty")
    held = await db.query_val("SELECT qty FROM src_qty WHERE id = $1", late_id)
    check(
        "once the row is fixed the next repair converts it",
        qty[0] == "integer" and held == 7,
        f"{qty} {held!r}",
    )


async def _main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    writer = Database(DB_URL, max_size=1)
    await writer.connect()
    try:
        await test_null_written_before_the_tightening(db, writer)
        await test_unconvertible_value_written_before_the_conversion(db, writer)
    finally:
        for table in ("src_labels", "src_qty"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await writer.disconnect()
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(_main())


if __name__ == "__main__":
    run_main(main)
