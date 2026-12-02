"""A list, tuple, set or frozenset column is JSONB and reads back as what was written.

# hyper-test: db_isolated

Run: uv run hyper-test sequence_columns

What was wrong
--------------
``_field_to_sql_type`` read an annotation's type through the one Python-type →
PostgreSQL-type table, and that table had ``dict`` (JSONB) but no ``list``,
``tuple``, ``set`` or ``frozenset``: every sequence column fell through to
``TEXT``. The driver bound a list to a text parameter as the PostgreSQL array
literal ``{1,2}``, so the column held text, and hydration handed that text to
the field: ``list[Decimal]`` (whose elements the ORM reads back through the
field's container coercer) raised "Expected list, got str", and a plain
``list[str]`` came back as the string ``'{a,b}'``. The row could be written
and never read as the value it was. The model documentation has always said a
``list`` is a JSONB column.

What this proves
----------------
One rule, applied on every path: a sequence annotation, bare or
parameterised, optional or not, is a ``JSONB`` column (the catalog says so)
unless its declaration names a PostgreSQL array type (``db_type="integer[]"``),
and a sequence over any other explicit column type is refused at class
creation naming the model and the field. Each column is written by ``save()``,
``bulk_create``, ``bulk_update`` and the set-based ``update()`` and read back
by ``get`` (``from_record``), ``only()`` (``from_partial_record``) and
``refresh_from_db`` as the same value of the same type: a set is a set, a
tuple a tuple (nested ones too), a ``list[float]`` holds floats even when a
value is integral past 2**53, a ``list[Decimal]``/``list[date]``/
``list[Colour]`` holds Decimals, dates and members. A model whose hydration
runs its constructor (it declares a validator) reads the same values. An
array column declared ``set[int]`` reads back as a set.

A table an earlier release created — the column as ``TEXT`` — is converted to
``JSONB`` by the schema repair when every row holds a JSON document, and the
rows read back through the field; a row holding the array literal ``{1,2}`` is
refused naming the table, the column and the row count, and the column is
left as it was. A generated migration converts the same column.

Measured peak RSS: the file finishes in about a second, before the runner's
sampler takes a sample. One interpreter, one connection, a few rows.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import enum
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.migrations import (  # noqa: E402
    AlterColumnType,
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import (  # noqa: E402
    Field,
    Model,
    _model_registry,
    create_table_for_model,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.validation.core import field_validator  # noqa: E402

DB_URL = isolated_database_url()


class Colour(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2**40


class SeqRow(TimestampMixin, Model):
    class Meta:
        table = "seq_col_row"

    id: int = Field(primary_key=True, auto=True)
    words: list[str] = Field(default_factory=list)
    anything: list | None = Field(default=None)
    amounts: list[decimal.Decimal] | None = Field(default=None)
    days: list[dt.date] | None = Field(default=None)
    colours: list[Colour] | None = Field(default=None)
    levels: tuple[Level, ...] | None = Field(default=None)
    ratios: list[float] | None = Field(default=None)
    tags: set[str] | None = Field(default=None)
    frozen: frozenset[int] | None = Field(default=None)
    pair: tuple[int, str] | None = Field(default=None)
    bare_tuple: tuple | None = Field(default=None)
    bare_set: set | None = Field(default=None)
    points: list[tuple[int, int]] | None = Field(default=None)
    ids: set[int] | None = Field(default=None, db_type="integer[]")


class SeqChecked(TimestampMixin, Model):
    """Declares a validator, so a row is hydrated through its constructor."""

    class Meta:
        table = "seq_col_checked"

    id: int = Field(primary_key=True, auto=True)
    tags: set[str] = Field(default_factory=set)
    pair: tuple[int, str] | None = Field(default=None)

    @field_validator("tags")
    @classmethod
    def _no_blank(cls, value: set[str]) -> set[str]:
        if "" in value:
            raise ValueError("a tag is not blank")
        return value


class LegacyTags(TimestampMixin, Model):
    class Meta:
        table = "seq_col_legacy"

    id: int = Field(primary_key=True, auto=True)
    tags: list[str] | None = Field(default=None)


SAMPLE: dict[str, object] = {
    "words": ["a", "", "null", "b c"],
    "anything": [1, 1.5, "x", None, True, [2], {"k": "v"}],
    "amounts": [decimal.Decimal("1.10"), decimal.Decimal("-0.5")],
    "days": [dt.date(2026, 1, 2), dt.date(1999, 12, 31)],
    "colours": [Colour.RED, Colour.BLUE],
    "levels": (Level.HIGH, Level.LOW),
    "ratios": [1e20, 0.5, 3.0],
    "tags": {"x", "y"},
    "frozen": frozenset({1, 2}),
    "pair": (7, "seven"),
    "bare_tuple": (1, "a"),
    "bare_set": {"q"},
    "points": [(1, 2), (3, 4)],
    "ids": {3, 5},
}


def _same(want: object, got: object) -> bool:
    """Equal AND of the same types all the way down — 1.0 == 1 and a list of
    ints == a list of floats, which is exactly the loss this file detects."""
    if type(want) is not type(got):
        return False
    if isinstance(want, (list, tuple)):
        assert isinstance(got, (list, tuple))
        return len(want) == len(got) and all(
            _same(w, g) for w, g in zip(want, got, strict=True)
        )
    if isinstance(want, (set, frozenset)):
        assert isinstance(got, (set, frozenset))
        return {(type(v), v) for v in want} == {(type(v), v) for v in got}
    if isinstance(want, dict):
        assert isinstance(got, dict)
        return want.keys() == got.keys() and all(_same(want[k], got[k]) for k in want)
    return want == got


async def _column_type(db: Database, table: str, column: str) -> str:
    return await db.query_val(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = to_regclass($1) AND a.attname = $2",
        table,
        column,
    )


async def _ddl(db: Database) -> None:
    await create_table_for_model(SeqRow, db=db, drop=True)
    await create_table_for_model(SeqChecked, db=db, drop=True)
    for column in SAMPLE:
        want = "integer[]" if column == "ids" else "jsonb"
        got = await _column_type(db, "seq_col_row", column)
        check(f"{column} is a {want} column", got == want, got)


def _refused_over_text() -> None:
    message = ""
    try:

        class SeqText(TimestampMixin, Model):
            class Meta:
                table = "seq_col_text"

            id: int = Field(primary_key=True, auto=True)
            tags: list[str] = Field(default_factory=list, db_type="TEXT")

    except TypeError as exc:
        message = str(exc)
    check(
        "a sequence over an explicit TEXT column is refused at class creation, by name",
        "SeqText.tags" in message and "TEXT" in message,
        message,
    )
    check(
        "the refused class is not left in the model registry",
        not any(cls.__name__ == "SeqText" for cls in _model_registry.values()),
        repr(sorted(k for k in _model_registry if "SeqText" in k)),
    )


def _check_row(label: str, row: SeqRow, fields: tuple[str, ...]) -> None:
    for name in fields:
        got = row.__dict__[name]
        check(
            f"{label}: {name} reads back as written",
            _same(SAMPLE[name], got),
            repr(got),
        )


async def _round_trip(db: Database) -> None:
    fields = tuple(SAMPLE)
    saved = SeqRow(**SAMPLE)
    await saved.save()
    _check_row("save → get", await SeqRow.objects.get(id=saved.id), fields)

    (bulk,) = await SeqRow.objects.bulk_create([SeqRow(**SAMPLE)])
    _check_row("bulk_create → get", await SeqRow.objects.get(id=bulk.id), fields)

    partial = await SeqRow.objects.only("id", "tags", "pair", "amounts").get(
        id=saved.id
    )
    _check_row("only() → from_partial_record", partial, ("tags", "pair", "amounts"))

    fresh = SeqRow(id=saved.id)
    await fresh.refresh_from_db()
    _check_row("refresh_from_db", fresh, fields)

    # Writers that do not go through save(): each must bind the column in the
    # form save() does, or a set (which has no spelling of its own) never
    # reaches the column at all.
    loaded = await SeqRow.objects.get(id=saved.id)
    loaded.tags = {"z"}
    loaded.pair = (8, "eight")
    loaded.amounts = [decimal.Decimal("2.25")]
    loaded.ids = {9}
    await SeqRow.objects.bulk_update([loaded], ["tags", "pair", "amounts", "ids"])
    back = await SeqRow.objects.get(id=saved.id)
    check(
        "bulk_update writes a set, a tuple, Decimals and an array column that read back",
        _same({"z"}, back.tags)
        and _same((8, "eight"), back.pair)
        and _same([decimal.Decimal("2.25")], back.amounts)
        and _same({9}, back.ids),
        repr((back.tags, back.pair, back.amounts, back.ids)),
    )

    await SeqRow.objects.filter(id=saved.id).update(
        tags={"u", "v"}, colours=[Colour.BLUE], ids={1, 2}
    )
    back = await SeqRow.objects.get(id=saved.id)
    check(
        "update() writes a set, members and an array column that read back",
        _same({"u", "v"}, back.tags)
        and _same([Colour.BLUE], back.colours)
        and _same({1, 2}, back.ids),
        repr((back.tags, back.colours, back.ids)),
    )

    empty = SeqRow()
    await empty.save()
    got = await SeqRow.objects.get(id=empty.id)
    check(
        "an unset optional sequence is NULL and reads back as None; the empty list as []",
        got.tags is None and got.pair is None and got.words == [],
        repr((got.tags, got.pair, got.words)),
    )

    checked = SeqChecked(tags={"a", "b"}, pair=(1, "one"))
    await checked.save()
    got_checked = await SeqChecked.objects.get(id=checked.id)
    check(
        "a model hydrated through its constructor reads a set and a tuple back",
        _same({"a", "b"}, got_checked.tags) and _same((1, "one"), got_checked.pair),
        repr((got_checked.tags, got_checked.pair)),
    )


async def _legacy_table(db: Database, *, array_literal_row: bool) -> None:
    """The table as an earlier release created it: the list column as TEXT."""
    await db.execute("DROP TABLE IF EXISTS seq_col_legacy")
    await db.execute(
        "CREATE TABLE seq_col_legacy ("
        "id SERIAL PRIMARY KEY, tags TEXT, "
        "created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ)"
    )
    await db.execute(
        'INSERT INTO seq_col_legacy (tags) VALUES (\'["a", "b"]\'), (NULL)'
    )
    if array_literal_row:
        await db.execute("INSERT INTO seq_col_legacy (tags) VALUES ('{a,b}')")


async def _repair(db: Database) -> None:
    await _legacy_table(db, array_literal_row=False)
    await SchemaRepairer.repair_all(db, [LegacyTags])
    got = await _column_type(db, "seq_col_legacy", "tags")
    check("the repair converts a legacy TEXT list column to jsonb", got == "jsonb", got)
    rows = await LegacyTags.objects.order_by("id").all()
    check(
        "the converted rows read back as lists",
        [r.tags for r in rows] == [["a", "b"], None],
        repr([r.tags for r in rows]),
    )

    await _legacy_table(db, array_literal_row=True)
    message = ""
    try:
        await SchemaRepairer.repair_all(db, [LegacyTags])
    except SchemaRepairRefused as exc:
        message = str(exc)
    check(
        "a row holding no JSON document is refused by name, with the count",
        "seq_col_legacy" in message and "tags" in message and "1 row" in message,
        message,
    )
    got = await _column_type(db, "seq_col_legacy", "tags")
    check("a refused conversion leaves the column as it was", got == "text", got)


async def _migration(db: Database) -> None:
    await _legacy_table(db, array_literal_row=False)
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"seq_col_legacy"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(LegacyTags)], snapshot)
    check(
        "a generated migration converts the TEXT list column to jsonb",
        any(
            isinstance(op, AlterColumnType)
            and op.column == "tags"
            and op.new_type.upper() == "JSONB"
            for op in ops
        ),
        repr([op.description() for op in ops]),
    )
    for op in ops:
        await db.execute(op.up_sql())
    rows = await LegacyTags.objects.order_by("id").all()
    check(
        "the applied migration's rows read back as lists",
        [r.tags for r in rows] == [["a", "b"], None],
        repr([r.tags for r in rows]),
    )
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"seq_col_row"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(SeqRow)], snapshot)
    check(
        "a table hyper setup created diffs empty against its sequence columns",
        not ops,
        repr([op.description() for op in ops]),
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await _ddl(db)
        _refused_over_text()
        await _round_trip(db)
        await _repair(db)
        await _migration(db)
    finally:
        for table in ("seq_col_row", "seq_col_checked", "seq_col_legacy"):
            await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.disconnect()


def main() -> int:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
