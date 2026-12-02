"""An enum column holds its members' values in the values' own type, and reads back as members.

# hyper-test: db_isolated

Run: uv run hyper-test enum_columns

What was wrong
--------------
The DDL generator mapped every enum-annotated field to TEXT. A member is
written as its ``.value`` and a row is read back by calling the enum on what
the column returns, so an int-valued enum — ``TaskPriority(IntEnum)`` with
``HIGH = 20`` — was stored as the text ``'20'`` and every hydration
(``objects.get``, ``from_record``, ``only()``, ``refresh_from_db``) called
``TaskPriority('20')`` and raised: the row could be written and never read.
The task queue showcase read its execution log with ``values()`` to avoid it.
A plain ``Enum`` whose values mixed an int and a str had no column type at all
and was accepted.

What this proves
----------------
The column's type is the values' type, read from the catalog: an ``IntEnum``,
an ``IntFlag`` and a plain ``Enum`` of ints are ``integer`` (``bigint`` when a
value, or a flag's combination of members, passes 32 bits), a ``StrEnum`` is
``text`` — with annotations spelled as strings and optional. The DEFAULT is the
value's literal, applied by an INSERT that omits the column and read back as
the member. Every write path (``save``, ``bulk_create``, ``update``) and every
read path (``get``, ``filter`` by member, ``only``, ``refresh_from_db``,
``values``) gives back the same member, of the enum's type, or the raw value
for ``values()``. A JSONB dict whose values, or whose keys, are int-valued members reads back
as members.
The derived CHECK holds an integer column to the members' values. An enum that
mixes value types is refused at class creation naming the model, the field
and the enum.

A table an earlier release created — the enum's column as TEXT with its CHECK
over the text values — is converted by the schema repair to the integer
column in place, the stale CHECK dropped first so the conversion can run, and
its rows read back as members; a row whose text is not a number is refused
naming the table, the column and the row count, and nothing is converted. A
generated migration drops the stale CHECK before it changes the column's type,
and applying it converts the rows.

Measured peak RSS: the file finishes in about a second, before the runner's
sampler takes a sample. One interpreter, one connection, a few rows.
"""

from __future__ import annotations

import asyncio
import enum
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.constraints import ConstraintDefinitionError, enum_check  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.db.pgzig_connection import DatabaseError  # noqa: E402
from hyperdjango.migrations import (  # noqa: E402
    AlterColumnType,
    DatabaseIntrospector,
    DropConstraint,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model, create_table_for_model  # noqa: E402
from hyperdjango.pgtypes import enum_column_type  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()


class Priority(enum.IntEnum):
    LOW = 10
    NORMAL = 20
    HIGH = 30


class Wide(enum.IntEnum):
    SMALL = 1
    HUGE = 2**40


class Perm(enum.IntFlag):
    READ = 1
    WRITE = 2
    ADMIN = 4


class Plain(enum.Enum):
    ONE = 1
    TWO = 2


class Colour(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Mixed(enum.Enum):
    NUMBER = 1
    WORD = "word"


class EnumRow(TimestampMixin, Model):
    class Meta:
        table = "enum_col_row"

    id: int = Field(primary_key=True, auto=True)
    priority: Priority = Field(default=Priority.NORMAL)
    maybe: Priority | None = Field(default=None)
    wide: Wide | None = Field(default=None)
    perm: Perm | None = Field(default=None)
    plain: Plain | None = Field(default=None)
    colour: Colour = Field(default=Colour.RED)
    by_room: dict[str, Priority] = Field(default_factory=dict)
    counts: dict[Priority, int] = Field(default_factory=dict)


class LegacyRow(TimestampMixin, Model):
    """The model a legacy TEXT enum table is repaired to."""

    class Meta:
        table = "enum_col_legacy"

    id: int = Field(primary_key=True, auto=True)
    priority: Priority = Field(default=Priority.NORMAL)


async def _column_type(db: Database, table: str, column: str) -> str:
    return await db.query_val(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 "
        "AND column_name = $2",
        table,
        column,
    )


async def _ddl(db: Database) -> None:
    await create_table_for_model(EnumRow, db=db, drop=True)
    for column, want in (
        ("priority", "integer"),
        ("maybe", "integer"),
        ("wide", "bigint"),
        ("perm", "integer"),
        ("plain", "integer"),
        ("colour", "text"),
        ("by_room", "jsonb"),
        ("counts", "jsonb"),
    ):
        got = await _column_type(db, "enum_col_row", column)
        check(f"{column} column is {want}", got == want, got)
    default = await db.query_val(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'enum_col_row' "
        "AND column_name = 'priority'"
    )
    check("an int member's DEFAULT is its value's literal", default == "20", default)
    check(
        "enum_column_type names the value type",
        (
            enum_column_type(Priority),
            enum_column_type(Wide),
            enum_column_type(Colour),
        )
        == ("INTEGER", "BIGINT", "TEXT"),
    )


def _text_column_refusal() -> None:
    refused = ""
    try:
        enum_check("t", "priority", Priority, "TEXT")
    except ConstraintDefinitionError as exc:
        refused = str(exc)
    check(
        "an int-valued enum given a TEXT column is refused by name",
        "Priority" in refused and "TEXT" in refused,
        refused,
    )


def _class_refusal() -> None:
    refused = ""
    try:

        class MixedRow(TimestampMixin, Model):
            class Meta:
                table = "enum_col_mixed"

            id: int = Field(primary_key=True, auto=True)
            kind: Mixed = Field(default=Mixed.NUMBER)

    except TypeError as exc:
        refused = str(exc)
    check(
        "an enum mixing value types is refused at class creation, by name",
        "MixedRow.kind" in refused and "Mixed" in refused and "mixes" in refused,
        refused,
    )


async def _round_trip(db: Database) -> None:
    row = EnumRow(
        priority=Priority.HIGH,
        maybe=Priority.LOW,
        wide=Wide.HUGE,
        perm=Perm.READ | Perm.WRITE,
        plain=Plain.TWO,
        colour=Colour.BLUE,
        by_room={"hall": Priority.LOW, "den": Priority.HIGH},
        counts={Priority.LOW: 2, Priority.HIGH: 5},
    )
    await row.save()
    stored = await db.query_one(
        "SELECT priority, wide, perm, plain, colour FROM enum_col_row WHERE id = $1",
        row.id,
    )
    check(
        "the columns hold the values in their own type",
        stored
        == {"priority": 30, "wide": 2**40, "perm": 3, "plain": 2, "colour": "blue"},
        repr(stored),
    )

    back = await EnumRow.objects.get(id=row.id)
    check(
        "get() reads every enum column back as its member",
        back.priority is Priority.HIGH
        and back.maybe is Priority.LOW
        and back.wide is Wide.HUGE
        and back.perm == Perm.READ | Perm.WRITE
        and type(back.perm) is Perm
        and back.plain is Plain.TWO
        and back.colour is Colour.BLUE,
        repr(back.__dict__),
    )
    check(
        "a JSONB dict of int members reads back as members",
        back.by_room == {"hall": Priority.LOW, "den": Priority.HIGH}
        and all(type(item) is Priority for item in back.by_room.values()),
        repr(back.by_room),
    )
    check(
        "a JSONB dict keyed by int members reads its keys back as members",
        back.counts == {Priority.LOW: 2, Priority.HIGH: 5}
        and all(type(key) is Priority for key in back.counts),
        repr(back.counts),
    )

    by_member = await EnumRow.objects.filter(priority=Priority.HIGH).all()
    check("filter by a member finds the row", [r.id for r in by_member] == [row.id])

    partial = await EnumRow.objects.only("id", "priority").get(id=row.id)
    check("only() reads the member back", partial.priority is Priority.HIGH)

    values = await EnumRow.objects.filter(id=row.id).values("priority").all()
    check(
        "values() reads the stored value, an int",
        values == [{"priority": 30}] and type(values[0]["priority"]) is int,
        repr(values),
    )

    await EnumRow.objects.filter(id=row.id).update(priority=Priority.LOW)
    await back.refresh_from_db()
    check(
        "update() then refresh_from_db() gives the member",
        back.priority is Priority.LOW,
    )

    defaulted_id = await db.query_val(
        "INSERT INTO enum_col_row (by_room, counts, created_at, updated_at) "
        "VALUES ('{}', '{}', now(), now()) RETURNING id"
    )
    defaulted = await EnumRow.objects.get(id=defaulted_id)
    check(
        "an INSERT that omits the column reads the DEFAULT back as the member",
        defaulted.priority is Priority.NORMAL and defaulted.colour is Colour.RED,
        repr((defaulted.priority, defaulted.colour)),
    )

    await EnumRow.objects.bulk_create(
        [EnumRow(priority=Priority.LOW), EnumRow(priority=Priority.HIGH)]
    )
    bulk = (
        await EnumRow.objects.filter(priority__in=[Priority.LOW, Priority.HIGH])
        .order_by("id")
        .all()
    )
    check(
        "bulk_create rows read back as members",
        [r.priority for r in bulk] == [Priority.LOW, Priority.LOW, Priority.HIGH]
        and all(type(r.priority) is Priority for r in bulk),
        repr([r.priority for r in bulk]),
    )

    refused = False
    try:
        await db.execute("UPDATE enum_col_row SET priority = 99 WHERE id = $1", row.id)
    except DatabaseError as exc:
        refused = "check" in str(exc).lower()
    check("the derived CHECK holds the integer column to the members", refused)


# The CHECK an earlier release derived for the column while it was TEXT: the
# int values spelled as the decimal text the ORM wrote there, under a name of
# the derived shape (``<table>_<column>_enum_<digest>``).
LEGACY_CHECK_NAME = "enum_col_legacy_priority_enum_0a1b2c3d"
LEGACY_CHECK_SQL = (
    f'CONSTRAINT "{LEGACY_CHECK_NAME}" '
    "CHECK (\"priority\" = ANY(ARRAY['10', '20', '30']))"
)


async def _legacy_table(db: Database, *, with_bad_row: bool) -> None:
    """The table as an earlier release created it: the enum column as TEXT."""
    await db.execute("DROP TABLE IF EXISTS enum_col_legacy")
    await db.execute(
        "CREATE TABLE enum_col_legacy ("
        "id SERIAL PRIMARY KEY, "
        "priority TEXT NOT NULL DEFAULT '20', "
        "created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ)"
    )
    if with_bad_row:
        await db.execute(
            "INSERT INTO enum_col_legacy (priority) VALUES ('10'), ('high')"
        )
        return
    await db.execute(f"ALTER TABLE enum_col_legacy ADD {LEGACY_CHECK_SQL}")
    await db.execute("INSERT INTO enum_col_legacy (priority) VALUES ('10'), ('30')")


async def _check_defs(db: Database) -> list[str]:
    rows = await db.query(
        "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'enum_col_legacy'::regclass AND contype = 'c'"
    )
    return [row["def"] for row in rows]


async def _repair(db: Database) -> None:
    await _legacy_table(db, with_bad_row=False)
    await SchemaRepairer.repair_all(db, [LegacyRow])
    got = await _column_type(db, "enum_col_legacy", "priority")
    check(
        "the repair converts the legacy TEXT enum column to integer",
        got == "integer",
        got,
    )
    rows = await LegacyRow.objects.order_by("id").all()
    check(
        "the converted rows read back as members",
        [r.priority for r in rows] == [Priority.LOW, Priority.HIGH]
        and all(type(r.priority) is Priority for r in rows),
        repr([r.priority for r in rows]),
    )
    defs = await _check_defs(db)
    check(
        "the text CHECK is replaced by one over the integer values",
        len(defs) == 1 and "'" not in defs[0] and "30" in defs[0],
        repr(defs),
    )

    await _legacy_table(db, with_bad_row=True)
    message = ""
    try:
        await SchemaRepairer.repair_all(db, [LegacyRow])
    except SchemaRepairRefused as exc:
        message = str(exc)
    check(
        "a row whose text is not a number is refused by name, with the count",
        "enum_col_legacy" in message and "priority" in message and "1 row" in message,
        message,
    )
    got = await _column_type(db, "enum_col_legacy", "priority")
    check("a refused conversion leaves the column as it was", got == "text", got)


async def _migration(db: Database) -> None:
    await _legacy_table(db, with_bad_row=False)
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"enum_col_legacy"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(LegacyRow)], snapshot)
    drop_at = next(
        (
            i
            for i, op in enumerate(ops)
            if isinstance(op, DropConstraint) and op.name == LEGACY_CHECK_NAME
        ),
        None,
    )
    alter_at = next(
        (
            i
            for i, op in enumerate(ops)
            if isinstance(op, AlterColumnType) and op.column == "priority"
        ),
        None,
    )
    check(
        "the migration drops the stale CHECK before it converts the column",
        drop_at is not None and alter_at is not None and drop_at < alter_at,
        repr([op.description() for op in ops]),
    )
    for op in ops:
        await db.execute(op.up_sql())
    rows = await LegacyRow.objects.order_by("id").all()
    check(
        "the applied migration's rows read back as members",
        [r.priority for r in rows] == [Priority.LOW, Priority.HIGH],
        repr([r.priority for r in rows]),
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await _ddl(db)
        _class_refusal()
        _text_column_refusal()
        await _round_trip(db)
        await _repair(db)
        await _migration(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS enum_col_row")
        await db.execute("DROP TABLE IF EXISTS enum_col_legacy")
        await db.disconnect()


def main() -> int:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
