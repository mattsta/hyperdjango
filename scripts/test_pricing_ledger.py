"""The charge ledger can hold what the pricing authority computes.

The module computes at 50 significant digits by design, the ledger's columns
hold 18 decimal places, and nothing decided what to do about the difference. A
rate card of "1.00 per 3 units" — three for a dollar, a rate per 6 hours, any
price whose unit price does not terminate — produced a 50-digit amount that
``ChargeRecord.from_charge`` then refused, so the exact-pricing module could not
persist its own output at all.

``quantize_for_ledger`` is now where that decision lives, once: half-even at
``LEDGER_SCALE``, which is the scale the columns are declared from, applied by
``from_charge`` to ``quantity``, ``unit_price`` and ``amount`` alike so one
row's three numbers are all at one scale. Everything upstream stays exact and
the ``Charge`` keeps every digit it was rated with.

The row itself was also the one model in the platform without
``TimestampMixin``: a hand-rolled ``created_at``, no ``updated_at``, on the
argument that a ledger line is never updated. The argument is right about the
ledger and wrong about the mechanism — immutability by convention is not
immutability, and nothing stopped an ``.update()`` from rewriting what was
billed with no column to record that it happened. The row now carries the mixin
like every other model, so a bulk-created row is stamped by the same code path
as a saved one, and the table declares ``Meta.append_only``, so UPDATE and
DELETE are refused by the database itself.

The test stores such a charge and reads the row back, asserting on the value the
column holds — never on the absence of an exception. Reverting the quantization
fails the checks named for it: ``from_charge`` refuses the amount again and
there is no row to read. Reverting the mixin loses the columns the stamp checks
query, and reverting ``append_only`` lets the UPDATE through, which the check on
the amount afterwards reads back as 99.

# hyper-test: db_isolated
"""

import asyncio
import contextlib
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango import billing as billing_module
from hyperdjango.database import get_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.pricing import (
    LEDGER_DIGITS,
    LEDGER_SCALE,
    Charge,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
    quantize_for_ledger,
    rate,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.validator import ValidationErrors
from hyperdjango.write_authority import authority_objects

# "1.00 for 3" — the shape of every real price whose unit price does not
# terminate: three for a dollar, a rate per 6 hours, a third of a cent.
_THIRD_CARD = RateCard(
    [RateCardEntry("widgets", "count", Price(amount=Decimal("1.00"), per=Decimal(3)))],
    currency="USD",
)
_SIXTH_CARD = RateCard(
    [RateCardEntry("compute", "hours", Price(amount=Decimal("1.00"), per=Decimal(6)))],
    currency="USD",
)


def _one_charge(card: RateCard, meter: str, dimension: str) -> Charge:
    return rate(
        [(meter, dimension, Decimal(1))], card, currency="USD", account_id="acct:1"
    )[0]


# ── The storage contract, without a database ──────────────────────────────


def test_quantize_for_ledger() -> None:
    third = _THIRD_CARD.entries[0].price.unit_price
    check(
        "ledger.the rated unit price really is non-terminating",
        -third.as_tuple().exponent == 50,
        str(third),
    )

    stored = quantize_for_ledger(third)
    check(
        "ledger.quantize brings it to the column's scale",
        stored == Decimal("0.333333333333333333"),
        str(stored),
    )
    check(
        "ledger.quantize lands exactly on LEDGER_SCALE places",
        -stored.as_tuple().exponent == LEDGER_SCALE,
        str(-stored.as_tuple().exponent),
    )

    # Half-even is the named mode, and these two values are the only way to see
    # it: an exact half rounds to the even neighbour, in both directions.
    check(
        "ledger.half-even rounds 5e-19 down to even zero",
        quantize_for_ledger(Decimal("0.0000000000000000005")) == Decimal(0),
        str(quantize_for_ledger(Decimal("0.0000000000000000005"))),
    )
    check(
        "ledger.half-even rounds 1.5e-18 up to even two",
        quantize_for_ledger(Decimal("0.0000000000000000015"))
        == Decimal("0.000000000000000002"),
        str(quantize_for_ledger(Decimal("0.0000000000000000015"))),
    )

    # The rating keeps every digit; only the ledger copy is quantized.
    check(
        "ledger.the exact unit price is untouched by quantizing it",
        _THIRD_CARD.entries[0].price.unit_price == third,
    )

    # Too large for the columns' integer digits is refused by name, not left to
    # surface as a NUMERIC overflow from PostgreSQL three layers down.
    integer_digits = LEDGER_DIGITS - LEDGER_SCALE
    too_big = Decimal(10) ** integer_digits
    try:
        quantize_for_ledger(too_big)
        check("ledger.refuses an amount wider than the column", False, "no refusal")
    except ValueError as exc:
        check(
            "ledger.refuses an amount wider than the column",
            str(integer_digits) in str(exc),
            str(exc),
        )
    biggest = quantize_for_ledger(Decimal(10) ** integer_digits - Decimal(1))
    check(
        "ledger.the widest storable amount is accepted",
        biggest == Decimal(10) ** integer_digits - Decimal(1),
        str(biggest),
    )


def _try_build(charge: Charge, key: str) -> ChargeRecord | None:
    """``from_charge`` or ``None`` when the ledger refuses its own input.

    Refusing is the defect under test, so it becomes a value the checks can
    name rather than a traceback that ends the run before any of them are
    recorded.
    """
    try:
        return ChargeRecord.from_charge(charge, idempotency_key=key)
    except ValueError, ArithmeticError, ValidationErrors:
        return None


def _build(charge: Charge, key: str) -> ChargeRecord | None:
    """:func:`_try_build`, recording whether the row could be built at all."""
    record = _try_build(charge, key)
    check(
        "from_charge.builds a row from a non-terminating unit price",
        record is not None,
        "from_charge refused the amount the rating produced",
    )
    return record


def test_from_charge_quantizes_every_column() -> None:
    charge = _one_charge(_THIRD_CARD, "widgets", "count")
    record = _build(charge, "unit/third")
    columns: dict[str, Decimal | None] = {
        "amount": record.amount if record is not None else None,
        "unit_price": record.unit_price if record is not None else None,
        "quantity": record.quantity if record is not None else None,
    }
    for column, value in columns.items():
        check(
            f"from_charge.{column} is at the ledger's scale",
            value is not None and -value.as_tuple().exponent == LEDGER_SCALE,
            "no row was built" if value is None else f"{value}",
        )
    check(
        "from_charge.amount is the exact amount quantized, not something else",
        record is not None and record.amount == quantize_for_ledger(charge.amount),
        "no row was built" if record is None else str(record.amount),
    )
    check(
        "from_charge.leaves the charge exact",
        -charge.amount.as_tuple().exponent == 50,
        str(charge.amount),
    )


# ── The ledger row itself ─────────────────────────────────────────────────


def test_model_shape() -> None:
    check(
        "model.ChargeRecord carries TimestampMixin like every other model",
        TimestampMixin in ChargeRecord.__mro__,
    )
    columns = ChargeRecord._meta.fields
    check("model.created_at is a column", "created_at" in columns)
    check("model.updated_at is a column", "updated_at" in columns)
    check(
        "model.the ledger declares itself append-only",
        ChargeRecord._meta.append_only,
    )


async def _run_db() -> None:
    db = get_db()
    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
    await ensure_pricing_tables(db=db)

    # The columns are declared from the same constants the quantization uses,
    # so read the catalog rather than trusting the literal in the source.
    for column in ("amount", "quantity", "unit_price"):
        col_type = await db.query_val(
            "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "WHERE a.attrelid = 'hyper_charges'::regclass AND a.attname = $1",
            column,
        )
        check(
            f"db.{column} column matches the declared ledger scale",
            col_type == f"numeric({LEDGER_DIGITS},{LEDGER_SCALE})",
            str(col_type),
        )

    # ── A non-terminating unit price, stored and read back ────────────────
    charge = _one_charge(_THIRD_CARD, "widgets", "count")
    record = _try_build(charge, "acct:1/third")
    check(
        "db.a non-terminating unit price yields a row the ledger accepts",
        record is not None,
        "from_charge refused the amount the rating produced",
    )
    if record is not None:
        await record.save()

    stored = await ChargeRecord.objects.filter(idempotency_key="acct:1/third").first()
    check("db.the row is there", stored is not None)
    check(
        "db.the stored amount is the exact price at the ledger's scale",
        stored is not None and stored.amount == Decimal("0.333333333333333333"),
        repr(stored.amount if stored is not None else None),
    )
    check(
        "db.the stored unit price is the exact rate at the ledger's scale",
        stored is not None and stored.unit_price == Decimal("0.333333333333333333"),
        repr(stored.unit_price if stored is not None else None),
    )
    check(
        "db.the stored amount is within one ledger unit of an exact third",
        stored is not None
        and abs(stored.amount * 3 - Decimal(1)) <= Decimal(1).scaleb(-LEDGER_SCALE) * 3,
        repr(stored.amount if stored is not None else None),
    )

    # A second non-terminating shape, rounding the other way: 1/6 at 18 places
    # ends ...667, which only half-even away from the stored value produces.
    sixth = _one_charge(_SIXTH_CARD, "compute", "hours")
    sixth_record = _try_build(sixth, "acct:1/sixth")
    if sixth_record is not None:
        await sixth_record.save()
    stored_sixth = await ChargeRecord.objects.filter(
        idempotency_key="acct:1/sixth"
    ).first()
    check(
        "db.a sixth stores rounded half-even at the last place",
        stored_sixth is not None
        and stored_sixth.amount == Decimal("0.166666666666666667"),
        repr(stored_sixth.amount if stored_sixth is not None else None),
    )

    # ── Timestamps come from the shared mixin, on both write paths ────────
    #
    # Read from the table rather than off the instance: a missing column and an
    # unstamped one are the same failure to a reader of the ledger, and the
    # query names both at once.
    row_id = stored.id if stored is not None else 0
    stamps: dict[str, datetime | None] | None = None
    try:
        stamps = await db.query_one(
            "SELECT created_at, updated_at FROM hyper_charges WHERE id = $1", row_id
        )
    except DatabaseError as exc:
        check(
            "db.the ledger has both timestamp columns",
            False,
            str(exc).splitlines()[0],
        )
    else:
        check("db.the ledger has both timestamp columns", True)
    check(
        "db.the saved row is stamped in both columns",
        stamps is not None
        and stamps["created_at"] is not None
        and stamps["updated_at"] is not None,
        repr(stamps),
    )
    check(
        "db.an inserted row's two stamps are the same instant",
        stamps is not None and stamps["created_at"] == stamps["updated_at"],
        repr(stamps),
    )

    # The same quantization and the same stamping on the bulk write path, which
    # does not go through ``save()`` at all.
    bulk = [
        built
        for i in range(2)
        if (
            built := _try_build(
                _one_charge(_THIRD_CARD, "widgets", "count"), f"acct:1/bulk/{i}"
            )
        )
        is not None
    ]
    if bulk:
        # The ledger's writer is the billing close; the bulk path is exercised
        # through its handle, the one a bulk-writing close would use.
        await authority_objects(ChargeRecord, billing_module).bulk_create(bulk)
    bulk_rows = await ChargeRecord.objects.filter(
        idempotency_key__in=["acct:1/bulk/0", "acct:1/bulk/1"]
    ).all()
    check("db.bulk_create wrote both rows", len(bulk_rows) == 2, str(len(bulk_rows)))
    stamped: int | None = None
    try:
        stamped = await db.query_val(
            "SELECT count(*) FROM hyper_charges WHERE account_id = $1 "
            "AND idempotency_key LIKE 'acct:1/bulk/%' "
            "AND created_at IS NOT NULL AND updated_at IS NOT NULL",
            "acct:1",
        )
    except DatabaseError:
        stamped = None
    check(
        "db.bulk-created rows are stamped by the same path as saved ones",
        stamped == 2,
        repr(stamped),
    )
    check(
        "db.bulk-created rows store the quantized amount",
        len(bulk_rows) == 2
        and all(row.amount == Decimal("0.333333333333333333") for row in bulk_rows),
        repr([row.amount for row in bulk_rows]),
    )

    # ── The ledger cannot be rewritten ────────────────────────────────────
    with contextlib.suppress(DatabaseError):
        await db.execute(
            "UPDATE hyper_charges SET amount = $1 WHERE id = $2", Decimal(99), row_id
        )
    after_update = await db.query_val(
        "SELECT amount FROM hyper_charges WHERE id = $1", row_id
    )
    check(
        "db.an UPDATE leaves the billed amount exactly as it was",
        after_update == Decimal("0.333333333333333333"),
        repr(after_update),
    )

    with contextlib.suppress(DatabaseError):
        await db.execute("DELETE FROM hyper_charges WHERE id = $1", row_id)
    survivors = await db.query_val(
        "SELECT count(*) FROM hyper_charges WHERE id = $1", row_id
    )
    check(
        "db.a DELETE leaves the charge line in the ledger",
        survivors == 1,
        repr(survivors),
    )

    # A correction is a new line, and the two net to zero.
    credit = _try_build(
        Charge(
            meter="widgets",
            dimension="count",
            account_id="acct:1",
            quantity=Decimal(-1),
            price=_THIRD_CARD.entries[0].price,
            amount=-charge.amount,
            period_start=None,
            period_end=None,
            currency="USD",
        ),
        "acct:1/third/credit",
    )
    if credit is not None:
        await credit.save()
    net = await db.query_val(
        "SELECT sum(amount) FROM hyper_charges WHERE idempotency_key IN "
        "('acct:1/third', 'acct:1/third/credit')"
    )
    check("db.a credit line nets the charge to zero", net == Decimal(0), repr(net))

    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")


def main() -> bool:
    test_quantize_for_ledger()
    test_from_charge_quantizes_every_column()
    test_model_shape()
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
