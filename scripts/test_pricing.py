"""Pricing authority: exact Decimal rating, rate cards, tiers, and the
NUMERIC storage contract for MoneyField and the charge ledger.

# hyper-test: db_isolated
"""

import asyncio
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.currency import currency_of
from hyperdjango.database import get_db
from hyperdjango.fields import (
    MoneyField,
    convert_from_db,
    convert_to_db,
    create_field,
    get_column_type,
)
from hyperdjango.metering import AggregateResult, UsageReport
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.pricing import (
    Charge,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    Tier,
    TierMode,
    ensure_pricing_tables,
    rate,
    round_for_display,
)
from hyperdjango.testkit import check, finish, run_main

USD = currency_of("USD")


def _raises(name: str, fn) -> bool:
    try:
        fn()
    except ValueError:
        return check(name, True)
    return check(name, False, "expected ValueError")


# ── MoneyField: NUMERIC storage, no cents ─────────────────────────────────


def test_money_field_storage() -> None:
    mf = MoneyField()
    check("money.db_type is NUMERIC", mf.db_type() == "numeric(38, 18)", mf.db_type())
    check("money.default currency", mf.currency == "USD")
    check("money.default max_digits", mf.max_digits == 38)
    check("money.default decimal_places", mf.decimal_places == 18)

    # Decimal in, the SAME Decimal out — no scaling step exists to lose digits.
    pico = Decimal("0.000000000001")
    check("money.to_db picodollar", mf.to_db_value(pico) == pico)
    check("money.from_db picodollar", mf.from_db_value(pico) == pico)
    check("money.to_db None", mf.to_db_value(None) is None)
    check("money.from_db None", mf.from_db_value(None) is None)
    check("money.from_db str", mf.from_db_value("19.99") == Decimal("19.99"))

    token_price = Decimal("0.0000003")
    check("money.token unit price exact", mf.validate(token_price) == token_price)
    check("money.nanodollar exact", mf.validate(Decimal("1E-9")) == Decimal("1E-9"))


def test_money_field_validation() -> None:
    mf = MoneyField()
    check("money.validate None", mf.validate(None) is None)
    check("money.validate zero", mf.validate(Decimal(0)) == Decimal(0))
    _raises("money.rejects negative by default", lambda: mf.validate(Decimal(-1)))
    _raises("money.rejects NaN", lambda: mf.validate(Decimal("NaN")))
    _raises("money.rejects Infinity", lambda: mf.validate(Decimal("Infinity")))
    _raises("money.rejects non-numeric", lambda: mf.validate("abc"))

    # Over-scale is a rejection, not a silent rounding.
    narrow = MoneyField(max_digits=12, decimal_places=2)
    _raises("money.rejects over-scale value", lambda: narrow.validate(Decimal("1.005")))
    check(
        "money.accepts at-scale value",
        narrow.validate(Decimal("1.00")) == Decimal("1.00"),
    )
    _raises(
        "money.rejects over-magnitude value",
        lambda: narrow.validate(Decimal(10000000000)),
    )

    credit = MoneyField(allow_negative=True)
    check(
        "money.allow_negative accepts refund",
        credit.validate(Decimal("-12.50")) == Decimal("-12.50"),
    )
    attrs = credit.form_widget_attrs()
    check("money.negative widget has no min", "min" not in attrs)
    check(
        "money.widget step matches scale",
        MoneyField(decimal_places=2).form_widget_attrs()["step"] == "0.01",
        MoneyField(decimal_places=2).form_widget_attrs()["step"],
    )
    check(
        "money.widget step is plain decimal at 18",
        attrs["step"] == "0.000000000000000001",
        attrs["step"],
    )

    rep = mf.to_representation(Decimal("0.0000003"))
    check("money.to_representation amount", rep["amount"] == "3E-7", rep["amount"])
    check("money.to_representation currency", rep["currency"] == "USD")
    check(
        "money.to_internal_value dict",
        mf.to_internal_value({"amount": "0.0000003"}) == Decimal("0.0000003"),
    )


def test_money_field_field_integration() -> None:
    fi = create_field(MoneyField(currency="EUR", max_digits=20, decimal_places=12))
    check(
        "money.create_field column type",
        get_column_type(fi) == "numeric(20, 12)",
        str(get_column_type(fi)),
    )
    value = Decimal("0.000000000001")
    check("money.convert_to_db exact", convert_to_db(fi, value) == value)
    check("money.convert_from_db exact", convert_from_db(fi, value) == value)


# ── Price ─────────────────────────────────────────────────────────────────


def test_price() -> None:
    p = Price.per_million(Decimal("0.30"), "tokens")
    check("price.per_million amount", p.amount == Decimal("0.30"))
    check("price.per_million per", p.per == Decimal(1_000_000))
    check("price.per_million unit", p.unit == "tokens")
    check("price.unit_price exact", p.unit_price == Decimal("3E-7"), str(p.unit_price))

    # The headline exactness case: 0.30 per 1M tokens x 1,234,567 tokens.
    total = p.amount_for(Decimal(1_234_567))
    check(
        "price.per-million rating is exact",
        total == Decimal("0.3703701"),
        str(total),
    )

    thousand = Price.per_thousand(Decimal(2), "requests")
    check("price.per_thousand unit_price", thousand.unit_price == Decimal("0.002"))
    unit = Price.per_unit(Decimal("9.99"), "seats")
    check("price.per_unit unit_price", unit.unit_price == Decimal("9.99"))
    check("price.per_unit x 7", unit.amount_for(Decimal(7)) == Decimal("69.93"))

    # A non-terminating unit price still bills whole denominators exactly.
    thirds = Price(amount=Decimal("1.00"), per=Decimal(3), unit="widgets")
    check(
        "price.non-terminating bills exactly",
        thirds.amount_for(Decimal(3)) == Decimal("1.00"),
    )

    # Sub-picodollar rates survive.
    tiny = Price(amount=Decimal("0.000000000001"), per=Decimal(1_000_000), unit="bytes")
    check(
        "price.picodollar per million",
        tiny.unit_price == Decimal("1E-18"),
        str(tiny.unit_price),
    )

    _raises("price.rejects zero per", lambda: Price(Decimal(1), Decimal(0)))
    _raises("price.rejects negative per", lambda: Price(Decimal(1), Decimal(-1)))
    _raises("price.rejects NaN amount", lambda: Price(Decimal("NaN")))
    check("price.is frozen", Price(Decimal(1)) == Price(Decimal(1)))


# ── Tiers ─────────────────────────────────────────────────────────────────


def _tiered(mode: TierMode) -> RateCardEntry:
    return RateCardEntry(
        meter="api",
        dimension="calls",
        tiers=(
            Tier(Decimal(1_000), Price.per_unit(Decimal("0.10"))),
            Tier(Decimal(5_000), Price.per_unit(Decimal("0.05"))),
            Tier(None, Price.per_unit(Decimal("0.01"))),
        ),
        mode=mode,
    )


def test_tiers() -> None:
    graduated = _tiered(TierMode.GRADUATED)
    volume = _tiered(TierMode.VOLUME)

    check(
        "tier.graduated within first band",
        graduated.amount_for(Decimal(500)) == Decimal("50.00"),
        str(graduated.amount_for(Decimal(500))),
    )
    # 1000*0.10 + 500*0.05 = 125
    check(
        "tier.graduated spans two bands",
        graduated.amount_for(Decimal(1_500)) == Decimal("125.00"),
        str(graduated.amount_for(Decimal(1_500))),
    )
    # 1000*0.10 + 4000*0.05 + 5000*0.01 = 100 + 200 + 50 = 350
    check(
        "tier.graduated spans all bands",
        graduated.amount_for(Decimal(10_000)) == Decimal("350.00"),
        str(graduated.amount_for(Decimal(10_000))),
    )
    check(
        "tier.volume prices whole quantity at band rate",
        volume.amount_for(Decimal(1_500)) == Decimal("75.00"),
        str(volume.amount_for(Decimal(1_500))),
    )
    check(
        "tier.volume last band",
        volume.amount_for(Decimal(10_000)) == Decimal("100.00"),
        str(volume.amount_for(Decimal(10_000))),
    )
    check("tier.zero quantity is free", graduated.amount_for(Decimal(0)) == Decimal(0))
    check(
        "tier.unit_price_at picks the band",
        graduated.unit_price_at(Decimal(2_000)) == Decimal("0.05"),
    )

    _raises(
        "tier.rejects non-increasing bounds",
        lambda: RateCardEntry(
            "m",
            "d",
            tiers=(
                Tier(Decimal(10), Price.per_unit(Decimal(1))),
                Tier(Decimal(5), Price.per_unit(Decimal(1))),
            ),
        ),
    )
    _raises(
        "tier.rejects unbounded band before the end",
        lambda: RateCardEntry(
            "m",
            "d",
            tiers=(
                Tier(None, Price.per_unit(Decimal(1))),
                Tier(Decimal(5), Price.per_unit(Decimal(1))),
            ),
        ),
    )
    _raises(
        "entry.rejects both price and tiers",
        lambda: RateCardEntry(
            "m",
            "d",
            price=Price.per_unit(Decimal(1)),
            tiers=(Tier(None, Price.per_unit(Decimal(1))),),
        ),
    )
    _raises("entry.rejects neither price nor tiers", lambda: RateCardEntry("m", "d"))


# ── Rate cards and effective dates ────────────────────────────────────────

_JAN = datetime(2026, 1, 1, tzinfo=UTC)
_JUL = datetime(2026, 7, 1, tzinfo=UTC)


def test_rate_card_effective_dates() -> None:
    old = RateCardEntry(
        "llm",
        "input_tokens",
        Price.per_million(Decimal("0.30"), "tokens"),
        effective_until=_JUL,
    )
    new = RateCardEntry(
        "llm",
        "input_tokens",
        Price.per_million(Decimal("0.25"), "tokens"),
        effective_from=_JUL,
    )
    card = RateCard([old, new], currency="USD")

    before = card.price_for("llm", "input_tokens", _JAN)
    after = card.price_for("llm", "input_tokens", _JUL)
    check(
        "card.old price before cutover",
        before is not None and before.amount == Decimal("0.30"),
    )
    check(
        "card.new price at cutover",
        after is not None and after.amount == Decimal("0.25"),
    )
    check(
        "card.unpriced dimension is None",
        card.price_for("llm", "cached_tokens", _JAN) is None,
    )
    check(
        "card.amount_for uses the effective entry",
        card.amount_for("llm", "input_tokens", Decimal(1_000_000), _JUL)
        == Decimal("0.25"),
    )
    check(
        "card.entries normalized to a tuple",
        isinstance(card.entries, tuple),
    )
    _raises(
        "card.rejects naive datetime lookup",
        lambda: card.price_for("llm", "input_tokens", datetime(2026, 1, 1)),  # noqa: DTZ001
    )
    _raises(
        "entry.rejects naive effective_from",
        lambda: RateCardEntry(
            "m",
            "d",
            Price.per_unit(Decimal(1)),
            effective_from=datetime(2026, 1, 1),  # noqa: DTZ001
        ),
    )
    _raises(
        "entry.rejects inverted window",
        lambda: RateCardEntry(
            "m",
            "d",
            Price.per_unit(Decimal(1)),
            effective_from=_JUL,
            effective_until=_JAN,
        ),
    )

    # The later effective_from shadows an open-ended older entry.
    open_ended = RateCardEntry("s", "seats", Price.per_unit(Decimal(10)))
    raised = RateCardEntry(
        "s", "seats", Price.per_unit(Decimal(12)), effective_from=_JUL
    )
    shadow = RateCard([open_ended, raised])
    picked = shadow.price_for("s", "seats", _JUL)
    check(
        "card.latest effective_from wins",
        picked is not None and picked.amount == Decimal(12),
    )


# ── rate() ────────────────────────────────────────────────────────────────


def _report() -> UsageReport:
    def agg(name: str, value: float, unit: str) -> AggregateResult:
        return AggregateResult(
            dimension_name=name,
            unit=unit,
            value_sum=value,
            value_count=1,
            value_min=value,
            value_max=value,
            value_last=value,
            exact_sum=Decimal(repr(value)),
        )

    return UsageReport(
        meter_name="llm",
        account_id="org:42",
        period="month",
        start=_JAN,
        end=_JUL,
        dimensions={
            "input_tokens": agg("input_tokens", 1_234_567.0, "tokens"),
            "output_tokens": agg("output_tokens", 98_765.0, "tokens"),
            "cached_tokens": agg("cached_tokens", 5.0, "tokens"),
        },
    )


def test_rate() -> None:
    card = RateCard(
        [
            RateCardEntry(
                "llm", "input_tokens", Price.per_million(Decimal("0.30"), "tokens")
            ),
            RateCardEntry(
                "llm", "output_tokens", Price.per_million(Decimal("1.50"), "tokens")
            ),
        ],
        currency="USD",
    )
    charges = rate(_report(), card, currency="USD")
    by_dim = {c.dimension: c for c in charges}

    check("rate.skips unpriced dimensions", len(charges) == 2, str(len(charges)))
    check(
        "rate.input token amount is exact",
        by_dim["input_tokens"].amount == Decimal("0.3703701"),
        str(by_dim["input_tokens"].amount),
    )
    check(
        "rate.output token amount is exact",
        by_dim["output_tokens"].amount == Decimal("0.1481475"),
        str(by_dim["output_tokens"].amount),
    )
    check(
        "rate.quantity from float count is exact",
        by_dim["input_tokens"].quantity == Decimal(1234567),
        str(by_dim["input_tokens"].quantity),
    )
    check("rate.account from report", by_dim["input_tokens"].account_id == "org:42")
    check("rate.period from report", by_dim["input_tokens"].period_start == _JAN)
    check("rate.currency recorded", by_dim["input_tokens"].currency == "USD")
    check(
        "rate.charge unit_price",
        by_dim["input_tokens"].unit_price == Decimal("3E-7"),
        str(by_dim["input_tokens"].unit_price),
    )
    check("rate.charge is frozen", isinstance(by_dim["input_tokens"], Charge))

    triples = rate(
        [("llm", "input_tokens", Decimal(1_000_000))],
        card,
        currency="USD",
        account_id="org:7",
    )
    check("rate.triples supported", len(triples) == 1)
    check("rate.triple amount", triples[0].amount == Decimal("0.30"))
    check("rate.explicit account", triples[0].account_id == "org:7")

    _raises(
        "rate.refuses a currency mismatch",
        lambda: rate(_report(), card, currency="EUR"),
    )
    _raises(
        "rate.refuses a bare AggregateResult",
        lambda: rate(_report().dimensions["input_tokens"], card, currency="USD"),
    )

    # Rating is additive over quantities at a flat price.
    a = rate([("llm", "input_tokens", Decimal(7))], card, currency="USD")[0].amount
    b = rate([("llm", "input_tokens", Decimal(11))], card, currency="USD")[0].amount
    both = rate([("llm", "input_tokens", Decimal(18))], card, currency="USD")[0].amount
    check("rate.is additive at a flat price", a + b == both, f"{a}+{b} != {both}")


def test_round_for_display() -> None:
    check(
        "display.a currency rounds to its own minor units (USD: two)",
        round_for_display(Decimal("0.3703701"), USD) == Decimal("0.37"),
    )
    check(
        "display.banker's rounding is unbiased",
        round_for_display(Decimal("0.125"), USD) == Decimal("0.12")
        and round_for_display(Decimal("0.135"), USD) == Decimal("0.14"),
    )
    check(
        "display.zero minor units",
        round_for_display(Decimal("1234.5"), 0) == Decimal(1234),
    )
    check(
        "display.three minor units",
        round_for_display(Decimal("1.23456"), 3) == Decimal("1.235"),
    )
    check(
        "display.negative amounts round too",
        round_for_display(Decimal("-0.3703701"), USD) == Decimal("-0.37"),
    )
    check(
        "display.JPY and KWD round to 0 and 3 places from the authority",
        round_for_display(Decimal("1234.5"), currency_of("JPY")) == Decimal(1234)
        and round_for_display(Decimal("1.23456"), currency_of("KWD"))
        == Decimal("1.235"),
    )
    _raises(
        "display.rejects negative minor units",
        lambda: round_for_display(Decimal(1), -1),
    )


# ── Live NUMERIC round-trip ───────────────────────────────────────────────


class PriceRow(Model):
    class Meta:
        table = "pricing_test_prices"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field()
    price: Decimal = create_field(MoneyField(currency="USD"), default=Decimal(0))


_ROUND_TRIP_VALUES = [
    Decimal(0),
    Decimal("0.01"),
    Decimal("19.99"),
    Decimal("0.0000003"),
    Decimal("0.000000001"),
    Decimal("0.000000000001"),
    Decimal("0.000000000000000001"),
    Decimal(1000000000000000),
    Decimal("12345678901234567890.123456789012345678"),
]


async def _run_db() -> None:
    db = get_db()

    ddl_ok = False
    await db.execute("DROP TABLE IF EXISTS pricing_test_prices CASCADE")
    await create_table_for_model(PriceRow, db=db)
    col_type = await db.query_val(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = 'pricing_test_prices'::regclass AND a.attname = 'price'"
    )
    ddl_ok = col_type == "numeric(38,18)"
    check("db.MoneyField column is NUMERIC(38,18)", ddl_ok, str(col_type))

    for i, value in enumerate(_ROUND_TRIP_VALUES):
        row = PriceRow(label=f"v{i}", price=value)
        await row.save()
        stored = await db.query_val(
            "SELECT price FROM pricing_test_prices WHERE label = $1", f"v{i}"
        )
        check(
            f"db.MoneyField round-trip {value}",
            isinstance(stored, Decimal) and stored == value,
            f"{stored!r} ({type(stored).__name__})",
        )

    # The driver hands NUMERIC back as an exact Decimal, never a float.
    fetched = await PriceRow.objects.filter(label="v5").first()
    check(
        "db.ORM read is an exact Decimal",
        fetched is not None
        and isinstance(fetched.price, Decimal)
        and fetched.price == Decimal("0.000000000001"),
        repr(fetched.price if fetched is not None else None),
    )

    # The charge ledger.
    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
    await ensure_pricing_tables(db=db)
    amount_type = await db.query_val(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = 'hyper_charges'::regclass AND a.attname = 'amount'"
    )
    check(
        "db.charge amount is NUMERIC(38,18)",
        amount_type == "numeric(38,18)",
        str(amount_type),
    )
    qty_type = await db.query_val(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = 'hyper_charges'::regclass AND a.attname = 'quantity'"
    )
    check(
        "db.charge quantity is NUMERIC(38,18)",
        qty_type == "numeric(38,18)",
        str(qty_type),
    )

    card = RateCard(
        [
            RateCardEntry(
                "llm", "input_tokens", Price.per_million(Decimal("0.30"), "tokens")
            )
        ],
        currency="USD",
    )
    charge = rate(_report(), card, currency="USD")[0]
    record = ChargeRecord.from_charge(charge, idempotency_key="org:42/2026-01/input")
    await record.save()

    stored = await ChargeRecord.objects.filter(
        idempotency_key="org:42/2026-01/input"
    ).first()
    check(
        "db.charge amount stored exactly",
        stored is not None and stored.amount == Decimal("0.3703701"),
        repr(stored.amount if stored is not None else None),
    )
    check(
        "db.charge unit_price stored exactly",
        stored is not None and stored.unit_price == Decimal("3E-7"),
        repr(stored.unit_price if stored is not None else None),
    )
    check(
        "db.charge quantity stored exactly",
        stored is not None and stored.quantity == Decimal(1234567),
        repr(stored.quantity if stored is not None else None),
    )
    check("db.charge currency stored", stored is not None and stored.currency == "USD")

    # A credit is a negative line in the same ledger.
    credit = ChargeRecord(
        account_id="org:42",
        meter="llm",
        dimension="input_tokens",
        quantity=Decimal(-1234567),
        unit_price=Decimal("3E-7"),
        amount=Decimal("-0.3703701"),
        currency="USD",
        idempotency_key="org:42/2026-01/input/credit",
    )
    await credit.save()
    net = await db.query_val(
        "SELECT SUM(amount) FROM hyper_charges WHERE account_id = $1", "org:42"
    )
    check("db.credit nets the charge to zero", net == Decimal(0), repr(net))

    await db.execute("DROP TABLE IF EXISTS pricing_test_prices CASCADE")
    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")


def main() -> bool:
    test_money_field_storage()
    test_money_field_validation()
    test_money_field_field_integration()
    test_price()
    test_tiers()
    test_rate_card_effective_dates()
    test_rate()
    test_round_for_display()
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
