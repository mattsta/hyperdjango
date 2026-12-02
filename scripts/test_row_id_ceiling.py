"""A request id is bounded by the range its table's key column holds.

What was wrong: ``limits.MAX_ROW_ID`` was 2**63 - 1, on the stated ground that
every table addresses its rows with a 64-bit identity column. The default auto
key is a SERIAL — 32 bits — and a foreign key follows its target's key type, so
nearly every table holds ids up to 2**31 - 1. An id between the two passed
``bounded_row_id`` (and every ``le=MAX_ROW_ID`` / ``max_value=MAX_ROW_ID``) and
reached PostgreSQL, where the driver's untyped parameter takes the column's
type and the bind is "integer out of range": a database error on the request
path where the answer is "no such row". Services that knew kept their own
INT4 constants beside it.

What the fix is: ``models.row_id_ceiling(Model)`` reads the key column's own
type — the one ``hyper setup`` declares — through ``pgtypes.INTEGER_COLUMN_RANGES``
(also the migration engine's range table now), and ``bounded_row_id`` takes the
ceiling as an argument; there is no platform-wide one.

What this proves: the default SERIAL key is 2**31 - 1, ``big=True`` and an
explicit ``db_type="BIGINT"`` key 2**63 - 1, a declared ``INTEGER`` key
2**31 - 1; a composite key and a text key are refused by name; and against a
real table, the ceiling binds as a miss while one past it is PostgreSQL's
out-of-range error — the ceiling is the column's, not a guess at it.

Peak RSS: about 120 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model, row_id_ceiling
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class SerialRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_serial"

    id: int = Field(primary_key=True, auto=True)


class BigRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_big"

    id: int = Field(primary_key=True, auto=True, big=True)


class ExplicitBigRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_explicit_big"

    id: int = Field(primary_key=True, auto=True, db_type="BIGINT")


class IntegerKeyRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_integer"

    id: int = Field(primary_key=True)


class TextKeyRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_text"

    code: str = Field(primary_key=True)


class PairRow(TimestampMixin, Model):
    class Meta:
        table = "test_ceiling_pair"

    left: int = Field(primary_key=True)
    right: int = Field(primary_key=True)


def _refused(label: str, model: type, fragment: str) -> None:
    try:
        row_id_ceiling(model)
    except TypeError as exc:
        check(label, fragment in str(exc), str(exc))
    else:
        check(label, False, "no TypeError")


def test_ceilings() -> None:
    print("\n── each key column's own range ──")
    check("a default auto key is a SERIAL", row_id_ceiling(SerialRow) == 2**31 - 1)
    check("a big=True key is a BIGSERIAL", row_id_ceiling(BigRow) == 2**63 - 1)
    check(
        "an explicit BIGINT auto key is 64-bit",
        row_id_ceiling(ExplicitBigRow) == 2**63 - 1,
    )
    check(
        "a declared int key is an INTEGER",
        row_id_ceiling(IntegerKeyRow) == 2**31 - 1,
    )
    _refused("a text key names no row by number", TextKeyRow, "not an integer")
    _refused("a composite key names no row by one id", PairRow, "composite")


async def _bind(db: Database, table: str, value: int) -> str:
    try:
        rows = await db.query(f'SELECT 1 FROM "{table}" WHERE id = $1', value)
    except DatabaseError as exc:
        return f"error: {exc}"
    return f"rows: {len(rows)}"


async def test_against_the_column(db: Database) -> None:
    print("\n── the ceiling is the column's ──")
    for model in (SerialRow, BigRow):
        await create_table_for_model(model, db=db, drop=True)
    table = SerialRow._meta.table
    ceiling = row_id_ceiling(SerialRow)
    at = await _bind(db, table, ceiling)
    check("the SERIAL ceiling binds, as a miss", at == "rows: 0", at)
    past = await _bind(db, table, ceiling + 1)
    check(
        "one past it is the server's out-of-range error",
        past.startswith("error:") and "out of range" in past,
        past,
    )
    big = await _bind(db, BigRow._meta.table, row_id_ceiling(SerialRow) + 1)
    check("a BIGSERIAL column takes it, as a miss", big == "rows: 0", big)
    for model in (SerialRow, BigRow):
        await db.execute(f'DROP TABLE IF EXISTS "{model._meta.table}"')


def main() -> bool:
    test_ceilings()
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(test_against_the_column(db))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
