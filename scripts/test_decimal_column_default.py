"""A NUMERIC column's declared default reaches the column.

``_python_default_to_sql`` turns a model's Python default into the DEFAULT
clause of its column. It had a branch for bool, for int and float, for str, for
dict and for Enum — and none for ``Decimal``. A ``Decimal`` is not an ``int``
and not a ``float``, so it reached the end of the function and came back as
"this field has no default".

Nothing failed loudly. The CREATE TABLE simply emitted ``NUMERIC(38,12) NOT
NULL`` with no DEFAULT, and the migration extractor derives the same clause
from the same function, so the drift check agreed with the DDL and reported a
clean schema. The cost lands on the first INSERT that omits the column: the
charge ledger's ``quantity``, ``unit_price`` and ``amount`` all declare
``default=Decimal(0)``, so every one of them was a NOT NULL column that no
partial INSERT could leave out — a null-violation at the database instead of
the zero the model promised.

This test writes a row through SQL that names only the columns the caller
supplied, and reads back what the database put in the ones it did not. With the
Decimal branch the row holds the declared defaults; without it the INSERT
raises a not-null violation, because the column has no default to fall back on.

Run: uv run hyper-test decimal_column_default
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    _python_default_to_sql,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class LedgerLine(TimestampMixin, Model):
    """A money row shaped like the platform's charge ledger."""

    class Meta:
        table = "decimal_default_probe"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field()
    quantity: Decimal = Field(default=Decimal(0), max_digits=38, decimal_places=12)
    unit_price: Decimal = Field(
        default=Decimal("2.50"), max_digits=38, decimal_places=12
    )
    amount: Decimal = Field(default=Decimal("-1.25"), max_digits=38, decimal_places=12)


def test_the_clause_the_generator_emits() -> None:
    """The DDL says DEFAULT for every Decimal-defaulted column."""
    ddl = "\n".join(generate_ddl_for_model(LedgerLine))
    for column, literal in (
        ("quantity", "0"),
        ("unit_price", "2.50"),
        ("amount", "-1.25"),
    ):
        line = next(
            (ln for ln in ddl.splitlines() if ln.strip().startswith(f'"{column}" ')),
            "",
        )
        check(
            f"{column} column is created with its declared default",
            f"DEFAULT {literal}" in line,
            f"line={line.strip()!r}",
        )


def test_a_non_finite_decimal_is_not_a_default() -> None:
    """NaN and Infinity are not values a NUMERIC column can hold."""
    check(
        "a NaN default yields no DEFAULT clause",
        _python_default_to_sql(Decimal("NaN")) is None,
        f"got {_python_default_to_sql(Decimal('NaN'))!r}",
    )
    check(
        "an Infinity default yields no DEFAULT clause",
        _python_default_to_sql(Decimal("Infinity")) is None,
        f"got {_python_default_to_sql(Decimal('Infinity'))!r}",
    )


async def test_an_insert_may_omit_the_column(db: Database) -> None:
    """The headline: the database supplies the value the model declared."""
    inserted = None
    refusal = ""
    try:
        inserted = await db.query_one(
            "INSERT INTO decimal_default_probe (label, created_at, updated_at) "
            "VALUES ($1, NOW(), NOW()) "
            "RETURNING quantity, unit_price, amount",
            "omits every money column",
        )
    except IntegrityError as exc:
        # A column with no DEFAULT refuses the row rather than filling it in,
        # which is the defect stated as an outcome the caller can see.
        refusal = str(exc)
    check(
        "an INSERT that omits the money columns is accepted",
        inserted is not None,
        f"refused: {refusal}" if refusal else f"row={inserted!r}",
    )
    if inserted is None:
        check("quantity holds the declared zero", False, "no row was written")
        check("unit_price holds the declared 2.50", False, "no row was written")
        check(
            "a negative declared default survives the round trip",
            False,
            "no row was written",
        )
        return
    check(
        "quantity holds the declared zero",
        inserted["quantity"] == Decimal(0),
        f"quantity={inserted['quantity']!r}",
    )
    check(
        "unit_price holds the declared 2.50",
        inserted["unit_price"] == Decimal("2.50"),
        f"unit_price={inserted['unit_price']!r}",
    )
    check(
        "a negative declared default survives the round trip",
        inserted["amount"] == Decimal("-1.25"),
        f"amount={inserted['amount']!r}",
    )


async def test_a_supplied_value_still_wins(db: Database) -> None:
    """A default is a fallback, never an override."""
    row = await db.query_one(
        "INSERT INTO decimal_default_probe "
        "(label, quantity, unit_price, amount, created_at, updated_at) "
        "VALUES ($1, $2, $3, $4, NOW(), NOW()) "
        "RETURNING quantity, unit_price, amount",
        "supplies every money column",
        Decimal(7),
        Decimal("11.5"),
        Decimal("80.5"),
    )
    check(
        "the supplied values are what the row holds",
        row is not None
        and row["quantity"] == Decimal(7)
        and row["unit_price"] == Decimal("11.5")
        and row["amount"] == Decimal("80.5"),
        f"row={row!r}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── the DDL the generator writes ──")
        test_the_clause_the_generator_emits()
        test_a_non_finite_decimal_is_not_a_default()

        await create_table_for_model(LedgerLine, db=db, drop=True)

        print("\n── what the database stores ──")
        await test_an_insert_may_omit_the_column(db)
        await test_a_supplied_value_still_wins(db)

        await db.execute("DROP TABLE IF EXISTS decimal_default_probe")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
