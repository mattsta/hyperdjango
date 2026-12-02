# hyper-test: db_isolated
"""The charge ledger has a writer: usage for a period becomes stored charges.

``ChargeRecord`` shipped as a model, an append-only table, three NUMERIC(38,18)
columns, a unique idempotency index and a ``from_charge`` constructor — and had
zero references anywhere outside ``pricing.py``. Nothing in the framework and
nothing in any service ever wrote a row. A ledger nobody writes to is worse
than no ledger, because it looks like an audit trail: an operator opening
``hyper_charges`` sees an empty table and cannot tell "nothing was billed" from
"nothing ever recorded a bill".

``rate()`` produced exact :class:`Charge` values and they went to a response
body and were dropped. The period close is the missing half: it reads the
usage metering holds, prices it with the card pricing holds, and persists the
result.

It lives in its own module rather than on ``OrgService`` or in
``orgs/plans.py`` because a shipped gate forbids the organizations package from
importing pricing at all (``tests/test_no_org_authority_drift.py``), and it does
not need to: an account id is built by core metering, so binding metering to
pricing needs no organization concept.

What this proves, against a real database:

- an organization's usage for a period rates to charges and those charges land
  in ``hyper_charges`` with the right account, quantity, unit price and amount;
- a member's usage rolls up into the organization's bill, which is what the
  parent link on a meter account is for;
- closing the SAME period twice writes nothing the second time and reports the
  same bill — the idempotency key, not luck;
- a different period for the same account is a different close;
- a meter the card does not price is free rather than an error;
- a unit price that does not terminate is stored at the ledger's own scale
  rather than refused;
- a line carrying the ledger's full 38 significant digits re-closes to
  nothing, and late usage adjusts it by exactly the late quantity — what the
  window already bills is summed exactly, not in the default 28-digit context.

Reverting the close leaves nothing to import and every check fails.

Run: uv run hyper-test billing_period_close
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.billing import charge_idempotency_key, close_period
from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    member_account,
    org_account,
)
from hyperdjango.orgs.metering import (
    provision_member_account,
    provision_org_account,
)
from hyperdjango.orgs.plans import add_month
from hyperdjango.pricing import (
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "billing_close_llm"
INPUT = "input_tokens"
OUTPUT = "output_tokens"
UNPRICED = "cached_tokens"

ORG_ID = 7700
ALICE_ID = 7701
ORG = org_account(ORG_ID)
ALICE = member_account(ALICE_ID, ORG_ID)

# A close reads only a settled window, so the one closed here is the month
# before last, and usage is recorded into it with ``recorded_at`` — the instant
# decides the bucket. The window before it is the one nothing is recorded into.
_NOW = datetime.now(UTC)
_THIS_MONTH = _NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
PERIOD_START = (_THIS_MONTH - timedelta(days=1)).replace(day=1)
PERIOD_START = (PERIOD_START - timedelta(days=1)).replace(day=1)
PERIOD_END = add_month(PERIOD_START)
NEXT_START = (PERIOD_START - timedelta(days=1)).replace(day=1)
NEXT_END = PERIOD_START
USED_AT = PERIOD_START + timedelta(days=2)

CARD = RateCard(
    entries=(
        RateCardEntry(METER, INPUT, price=Price.per_million(Decimal("0.30"), "tokens")),
        RateCardEntry(
            METER, OUTPUT, price=Price.per_million(Decimal("1.50"), "tokens")
        ),
    ),
    currency="USD",
)

# 1.00 per 3 units has no finite decimal form — the case B3 showed the ledger
# could not store at all before quantization moved to the storage boundary.
THIRDS = RateCard(
    entries=(
        RateCardEntry(
            METER, INPUT, price=Price(amount=Decimal("1.00"), per=Decimal(3))
        ),
    ),
    currency="USD",
)


async def _rows(account_id: str) -> list[ChargeRecord]:
    return await ChargeRecord.objects.filter(account_id=account_id).all()


async def test_a_period_closes_into_the_ledger(engine: MeterEngine) -> None:
    """Usage in, priced rows out — the whole point of the table."""
    await engine.record(
        METER,
        ALICE,
        {INPUT: 1_000_000, OUTPUT: 200_000, UNPRICED: 5_000},
        recorded_at=USED_AT,
    )
    await engine.flush_buffer()

    close = await close_period(
        engine, ORG, CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )

    check(
        "both priced dimensions produced a line",
        len(close.charges) == 2,
        f"{[c.dimension for c in close.charges]}",
    )
    check(
        "the meter nobody priced is free, not an error",
        all(c.dimension != UNPRICED for c in close.charges),
        f"{[c.dimension for c in close.charges]}",
    )
    check(
        "a member's usage rolls up into the organization's bill",
        close.total() == Decimal("0.60"),
        f"total={close.total()}",
    )
    check("both lines were written", close.written == 2, str(close.written))
    check("nothing was skipped on a first close", close.skipped == 0)

    rows = await _rows(ORG)
    check("the ledger holds them", len(rows) == 2, f"{len(rows)} row(s)")
    stored = {row.dimension: row for row in rows}
    if not {INPUT, OUTPUT} <= stored.keys():
        # Nothing was written, which the check above already reported. The
        # column assertions below have no row to make; reporting them as
        # failures rather than crashing keeps the whole file's verdict visible.
        for name in (
            "the quantity is the usage that was rated",
            "the amount is exact at the ledger's scale",
            "the unit price it was billed at is stored with it",
            "the row names the period it covers",
            "and the currency the amount is in",
        ):
            check(name, False, "no ledger row was written")
        return
    check(
        "the quantity is the usage that was rated",
        stored[INPUT].quantity == Decimal(1000000).quantize(stored[INPUT].quantity),
        str(stored[INPUT].quantity),
    )
    check(
        "the amount is exact at the ledger's scale",
        stored[INPUT].amount == Decimal("0.30").quantize(stored[INPUT].amount),
        str(stored[INPUT].amount),
    )
    check(
        "the unit price it was billed at is stored with it",
        stored[OUTPUT].unit_price > 0,
        str(stored[OUTPUT].unit_price),
    )
    check(
        "the row names the period it covers",
        stored[INPUT].period_start == PERIOD_START
        and stored[INPUT].period_end == PERIOD_END,
        f"{stored[INPUT].period_start} .. {stored[INPUT].period_end}",
    )
    check(
        "and the currency the amount is in",
        stored[INPUT].currency == "USD",
        stored[INPUT].currency,
    )


async def test_closing_twice_writes_nothing_twice(engine: MeterEngine) -> None:
    """Idempotent per (account, meter, dimension, period) — the index says so."""
    again = await close_period(
        engine, ORG, CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    check("the re-run writes no row", again.written == 0, str(again.written))
    check(
        "and says both lines were already there", again.skipped == 2, str(again.skipped)
    )
    check(
        "the bill it reports is the same bill",
        again.total() == Decimal("0.60"),
        str(again.total()),
    )
    rows = await _rows(ORG)
    check("the ledger still holds exactly two rows", len(rows) == 2, f"{len(rows)}")

    keys = {row.idempotency_key for row in rows}
    expected = {
        charge_idempotency_key(ORG, METER, dim, PERIOD_START, PERIOD_END)
        for dim in (INPUT, OUTPUT)
    }
    check("every row carries its own period key", keys == expected, str(keys))


async def test_the_next_period_is_a_different_close(engine: MeterEngine) -> None:
    """A month is a month: closing one never closes the next."""
    check(
        "a line's key is specific to its period",
        charge_idempotency_key(ORG, METER, INPUT, PERIOD_START, PERIOD_END)
        != charge_idempotency_key(ORG, METER, INPUT, NEXT_START, NEXT_END),
    )

    close = await close_period(
        engine, ORG, CARD, period_start=NEXT_START, period_end=NEXT_END
    )
    check(
        "a period nothing was used in bills nothing",
        close.charges == [] and close.written == 0 and close.skipped == 0,
        f"charges={len(close.charges)} written={close.written}",
    )
    rows = await _rows(ORG)
    check(
        "and the closed period's rows are untouched",
        sum(1 for r in rows if r.period_start == PERIOD_START) == 2,
        f"{len(rows)} row(s) total",
    )


async def test_a_non_terminating_price_is_storable(engine: MeterEngine) -> None:
    """1.00 per 3 units: exact in the Charge, quantized at the ledger boundary."""
    other = org_account(ORG_ID + 1)
    await provision_org_account(ORG_ID + 1, display_name="Thirds Org")
    await engine.record(METER, other, {INPUT: 1}, recorded_at=USED_AT)
    await engine.flush_buffer()

    close = await close_period(
        engine, other, THIRDS, period_start=PERIOD_START, period_end=PERIOD_END
    )
    check("the close wrote its line", close.written == 1, str(close.written))
    row = (await _rows(other))[0]
    check(
        "the stored unit price is the ledger's scale, not 50 digits",
        row.unit_price == Decimal("0.333333333333333333"),
        str(row.unit_price),
    )
    check(
        "the Charge it came from kept every digit",
        len(str(close.charges[0].price.unit_price).split(".")[-1]) > 18,
        str(close.charges[0].price.unit_price),
    )


async def test_an_empty_or_inverted_window_is_refused(engine: MeterEngine) -> None:
    """A period with no extent cannot be billed, and says so at the call."""
    refused = None
    try:
        await close_period(
            engine, ORG, CARD, period_start=PERIOD_END, period_end=PERIOD_START
        )
    except ValueError as exc:
        refused = str(exc)
    check("an inverted window is refused", refused is not None, str(refused))

    naive = None
    try:
        await close_period(
            engine,
            ORG,
            CARD,
            period_start=datetime(2026, 3, 1),
            period_end=datetime(2026, 4, 1),
        )
    except ValueError as exc:
        naive = str(exc)
    check("a naive window is refused", naive is not None, str(naive))


# A quantity the ledger holds digit for digit (38 significant digits, 20 before
# the point) and more than the 28 a thread's default decimal context keeps.
WIDE = Decimal("12345678901234567890.123456789012345678")
WIDE_CARD = RateCard(
    entries=(RateCardEntry(METER, INPUT, price=Price.per_unit(Decimal(1))),),
    currency="USD",
)


async def test_a_ledger_wide_line_re_closes_exactly(engine: MeterEngine) -> None:
    """A re-close compares what the window's lines bill with the charge: that
    sum and the adjustment are exact at the ledger's 38 digits. Summed in the
    default 28-digit context, one stored 38-digit line read back rounded, the
    window looked under-billed by its own rounding, and every re-close wrote
    an ADJUSTMENT of that residue."""
    wide = org_account(ORG_ID + 2)
    await provision_org_account(ORG_ID + 2, display_name="Wide Org")
    await engine.record(METER, wide, {INPUT: WIDE}, recorded_at=USED_AT)
    await engine.flush_buffer()

    first = await close_period(
        engine, wide, WIDE_CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    check("the wide line is written", first.written == 1, str(first.written))
    again = await close_period(
        engine, wide, WIDE_CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    rows = await _rows(wide)
    check(
        "a re-close of the unchanged window writes nothing",
        again.written == 0 and again.skipped == 1 and len(rows) == 1,
        f"written={again.written} skipped={again.skipped} "
        f"rows={[(r.kind, r.quantity, r.amount) for r in rows]}",
    )
    check(
        "the line holds every digit of the quantity and the amount",
        rows[0].quantity == WIDE and rows[0].amount == WIDE,
        f"{rows[0].quantity} {rows[0].amount}",
    )

    # More usage in the same window: the adjustment is the exact difference
    # between the new 38-digit total and the 38-digit line already posted.
    extra = Decimal("0.000000000000000001")
    await engine.record(METER, wide, {INPUT: extra}, recorded_at=USED_AT)
    await engine.flush_buffer()
    late = await close_period(
        engine, wide, WIDE_CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    rows = sorted(await _rows(wide), key=lambda r: r.id)
    check(
        "late usage adds one adjustment of exactly the late quantity",
        late.written == 1
        and len(rows) == 2
        and rows[1].kind is ChargeKind.ADJUSTMENT
        and rows[1].quantity == extra
        and rows[1].amount == extra,
        f"{[(r.kind, r.quantity, r.amount) for r in rows]}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
        await engine.ensure_tables()
        await ensure_pricing_tables(db)
        await engine.define_meter(
            METER,
            [
                DimensionSpec(INPUT, "counter", "tokens", "sum"),
                DimensionSpec(OUTPUT, "counter", "tokens", "sum"),
                DimensionSpec(UNPRICED, "counter", "tokens", "sum"),
            ],
        )
        await provision_org_account(ORG_ID, display_name="Billing Close Org")
        await provision_member_account(ALICE_ID, ORG_ID)

        print("\n── one period, closed ──")
        await test_a_period_closes_into_the_ledger(engine)
        await test_closing_twice_writes_nothing_twice(engine)
        await test_the_next_period_is_a_different_close(engine)

        print("\n── the edges ──")
        await test_a_non_terminating_price_is_storable(engine)
        await test_an_empty_or_inverted_window_is_refused(engine)
        await test_a_ledger_wide_line_re_closes_exactly(engine)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
