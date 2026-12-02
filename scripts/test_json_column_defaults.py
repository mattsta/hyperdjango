"""A JSON column's DEFAULT is its declared value's JSON text, in every generator.

What was wrong. The DEFAULT clause of every column came from one scalar rule
that did not know the column's type: a str became a quoted SQL string, a number
or a boolean was written bare, a dict or list became ``json.dumps`` text. For a
JSON/JSONB column that is the wrong literal for everything but a dict or list.
``default=""`` rendered ``DEFAULT ''``, which is not JSON, so PostgreSQL refused
the whole CREATE TABLE; ``default="done"`` likewise; ``default="12"`` was
accepted as the NUMBER 12 where the str "12" was declared, so a row that took
the default read back an int; ``default=0`` or ``default=True`` is an integer or
boolean expression a jsonb column will not take. And a dict default rendered
with ``sort_keys`` came back from the catalog in jsonb's own key order (byte
length first), so the migration differ read a freshly created table as a
``SET DEFAULT`` to the same document, on every run.

Why it mattered. A model could declare a default its own table could not be
created with, or be created with a default that is a different value of a
different type; the ORM's JSON writer, which binds a str as its JSON text, and
the DDL disagreed about what the same Python value means in that column.

What this proves. For a str (empty, plain, one that spells another JSON type), a
number, a boolean, a list and a dict whose sorted and jsonb key orders differ,
declared both through ``Field(default=)`` and ``Field(db_default=)``: the table
is created; a row inserted with every column left to its DEFAULT reads back
through the ORM as exactly the declared value and type, and as the same value a
row saved with it through the ORM reads back as; the migration differ finds
nothing to change against the table ``create_table_for_model`` built; and a
column the schema repairer ADDs to an older table carries the same default.

Run: uv run hyper-test json_column_defaults
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, _column_default_sql, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

TABLE = "jcd_defaults"

DECLARED: dict[str, JSONValue] = {
    "empty": "",
    "word": "done",
    "numeral": "12",
    "quoted": 'it\'s "x"',
    "count": 0,
    "ratio": 1.5,
    "flag": True,
    "items": [1, "x", None],
    "doc": {"b": 2, "ab": {"zz": 1, "a": [True]}, "é": "ü"},
}


class JcdDefaults(TimestampMixin, Model):
    class Meta:
        table = TABLE

    id: int = Field(primary_key=True, auto=True)
    empty: JSONValue = Field(default="", db_type="JSONB")
    word: str = Field(default="done", db_type="JSONB")
    numeral: JSONValue = Field(default="12", db_type="JSONB")
    quoted: JSONValue = Field(default='it\'s "x"', db_type="JSONB")
    count: JSONValue = Field(default=0, db_type="JSONB")
    ratio: JSONValue = Field(db_default=1.5, db_type="JSONB")
    flag: JSONValue = Field(db_default=True, db_type="JSONB")
    items: JSONValue = Field(default=[1, "x", None], db_type="JSONB")
    doc: dict[str, JSONValue] = Field(
        default={"b": 2, "ab": {"zz": 1, "a": [True]}, "é": "ü"}
    )


def _same(want: JSONValue, got: JSONValue) -> bool:
    if type(want) is not type(got):
        return False
    if isinstance(want, dict):
        return want.keys() == got.keys() and all(_same(want[k], got[k]) for k in want)
    if isinstance(want, list):
        return len(want) == len(got) and all(
            _same(w, g) for w, g in zip(want, got, strict=True)
        )
    return want == got


def _unit() -> None:
    print("\n=== the rendered literal ===")
    check(
        "an empty str default is the JSON empty string",
        _column_default_sql(JcdDefaults.__dict__["empty"], "JSONB") == "'\"\"'::jsonb",
        f"{_column_default_sql(JcdDefaults.__dict__['empty'], 'JSONB')!r}",
    )
    check(
        "a str on a TEXT column is still a quoted SQL string",
        _column_default_sql("", "TEXT") == "''",
    )
    check(
        "a factory default (default=dict) is no DEFAULT, as on any column",
        _column_default_sql(dict, "JSONB") is None,
        f"{_column_default_sql(dict, 'JSONB')!r}",
    )
    check(
        "a dict is spelled in jsonb's key order",
        _column_default_sql({"b": 2, "ab": 1}, "JSONB")
        == '\'{"b": 2, "ab": 1}\'::jsonb',
        f"{_column_default_sql({'b': 2, 'ab': 1}, 'JSONB')!r}",
    )


async def _defaults_read_back(db: Database) -> None:
    print("\n=== a row taking every default ===")
    await db.execute(f"INSERT INTO {TABLE} (id) VALUES (DEFAULT)")
    defaulted = await JcdDefaults.objects.order_by("-id").first()
    saved = JcdDefaults(**DECLARED)
    await saved.save()
    reread = await JcdDefaults.objects.get(id=saved.id)
    for name, want in DECLARED.items():
        # dynamic-attr: the column under test is named by the DECLARED table
        got = getattr(defaulted, name)
        check(
            f"{name}: the DEFAULT is the declared value", _same(want, got), f"{got!r}"
        )
        # dynamic-attr: same column, on the row saved through the ORM
        via_orm = getattr(reread, name)
        check(
            f"{name}: and the same value a save of it reads back as",
            _same(via_orm, got),
            f"orm={via_orm!r} default={got!r}",
        )


async def _differ_sees_nothing(db: Database) -> None:
    print("\n=== the migration differ ===")
    schema = ModelExtractor.extract(JcdDefaults)
    snapshot = await DatabaseIntrospector.introspect(db, only_tables=frozenset({TABLE}))
    ops = SchemaDiffer.diff([schema], snapshot)
    check(
        "a freshly created table has nothing to migrate",
        not ops,
        "; ".join(op.description() for op in ops),
    )


async def _repair_adds_the_default(db: Database) -> None:
    print("\n=== the schema repairer ===")
    await db.execute(f"DELETE FROM {TABLE}")
    for name in DECLARED:
        await db.execute(f'ALTER TABLE {TABLE} DROP COLUMN "{name}"')
    await SchemaRepairer.repair(db, JcdDefaults)
    await db.execute(f"INSERT INTO {TABLE} (id) VALUES (DEFAULT)")
    row = await JcdDefaults.objects.order_by("-id").first()
    for name, want in DECLARED.items():
        # dynamic-attr: the column under test is named by the DECLARED table
        got = getattr(row, name)
        check(
            f"{name}: a repaired column defaults to the declared value",
            _same(want, got),
            f"{got!r}",
        )
    await _differ_sees_nothing(db)


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(JcdDefaults, db=db, drop=True)
        await _defaults_read_back(db)
        await _differ_sees_nothing(db)
        await _repair_adds_the_default(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()


def main() -> bool:
    _unit()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
