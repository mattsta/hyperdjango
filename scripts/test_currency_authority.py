"""The currency authority — one table says what a currency code means.

A currency used to be any string: a rate card, a recurring instrument, a
ledger row and a money column each accepted ``"usd"`` or ``"XAU"`` without a
word, and the minor units a total is shown to were a number every caller
stated for itself (``PriceList(card, minor_units=2)``,
``summarize_cost(..., minor_units=2)``, a marketplace's own table). Now
:mod:`hyperdjango.currency` holds the ISO 4217 table, pinned, and everything
that names a currency asks it.

Proves:
  - a known code resolves to its minor units FROM THE TABLE (USD 2, JPY 0,
    KWD 3, BHD 3, CLP 0, EUR 2) and its quantum;
  - an unknown code is refused BY NAME — lower case, a commodity (XAU), a
    withdrawn code (HRK, BGN), an empty string, four letters — and a non-string
    is a TypeError;
  - the table and every Currency in it are pinned;
  - every structure that names a currency routes through it: RateCard,
    Instrument, Schedule, MoneyField and the CurrencyField column refuse an
    unknown code by name, and hold the authority's own code string;
  - a display rounding takes the currency's minor units from the table: a
    PriceList in JPY shows whole yen, in KWD three places, and
    round_for_display(x, currency) equals rounding to its minor units;
  - summarize_cost refuses an unknown code by name;
  - a ChargeRecord round-trips through the ledger with its currency and exact
    amounts, and a row naming an unknown currency is refused before it is
    written; a MoneyField value round-trips through its representation.

Peak RSS: a few tens of MB (the pricing modules and one ledger table).

# hyper-test: db_isolated
"""

import asyncio
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.accrual import CalendarMonth, Instrument, Schedule  # noqa: E402
from hyperdjango.currency import (  # noqa: E402
    CURRENCIES,
    UnknownCurrencyError,
    currency_of,
)
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.fields import CurrencyField, MoneyField  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.pricing import (  # noqa: E402
    Charge,
    ChargeRecord,
    Price,
    PriceList,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
    rate,
    round_for_display,
    summarize_cost,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core.validator import ValidationErrors  # noqa: E402

_ENTRY = RateCardEntry("llm", "tokens_in", Price.per_million(Decimal("0.30")))


def _refusal(fn: Callable[[], object]) -> str:
    """The message of the UnknownCurrencyError ``fn`` raises, or ``accepted``."""
    try:
        fn()
    except UnknownCurrencyError as exc:
        return str(exc)
    except ValidationErrors as exc:
        return str(exc)
    return "accepted"


def _runtime(text: str) -> str:
    """A string built at run time: a code constant is already immortal."""
    return "".join([text[:1], text[1:]])


def test_table() -> None:
    print("\n== the table: minor units and quanta ==")
    expected = {"USD": 2, "EUR": 2, "JPY": 0, "KWD": 3, "BHD": 3, "CLP": 0}
    for code, minor in expected.items():
        found = currency_of(code)
        check(
            f"{code} has {minor} minor units, quantum 1E-{minor}",
            found.code == code
            and found.minor_units == minor
            and found.quantum == Decimal(1).scaleb(-minor),
            repr(found),
        )
    check(
        "a code resolves to the table's one object",
        currency_of(_runtime("USD")) is CURRENCIES["USD"],
    )
    check("the table is pinned", is_immortal(CURRENCIES))
    check(
        "every Currency in it, and its quantum, is pinned",
        all(is_immortal(c) and is_immortal(c.quantum) for c in CURRENCIES.values()),
    )


def test_unknown_refused_by_name() -> None:
    print("\n== an unknown code is refused by name ==")
    for code in ("usd", "XAU", "HRK", "BGN", "", "USDX", "US$"):
        message = _refusal(lambda code=code: currency_of(code))
        check(f"{code!r} is refused, named", repr(code) in message, message)
    try:
        currency_of(840)  # type: ignore[arg-type]  # the refusal under test
        wrong_type = "accepted"
    except TypeError as exc:
        wrong_type = str(exc)
    check("a non-string code is a TypeError", "840" in wrong_type, wrong_type)


def test_structures_route_through() -> None:
    print("\n== every structure that names a currency asks the authority ==")
    tiling = CalendarMonth()
    cases: dict[str, Callable[[], object]] = {
        "RateCard": lambda: RateCard((_ENTRY,), currency="usd"),
        "Instrument": lambda: Instrument(
            "rent", Decimal("10.00"), tiling, currency="usd"
        ),
        "Schedule": lambda: Schedule("usd"),
        "MoneyField": lambda: MoneyField(currency="usd"),
        "CurrencyField": lambda: CurrencyField().validate("usd"),
        "summarize_cost": lambda: summarize_cost([], currency="usd"),
    }
    for label, build in cases.items():
        message = _refusal(build)
        check(f"{label} refuses 'usd' by name", "'usd'" in message, message)
    code = _runtime("EUR")
    card = RateCard((_ENTRY,), currency=code)
    instrument = Instrument("rent", Decimal("10.00"), tiling, currency=code)
    check(
        "a card and an instrument hold the authority's own code string",
        card.currency is CURRENCIES["EUR"].code
        and instrument.currency is CURRENCIES["EUR"].code,
    )


def test_display_from_the_table() -> None:
    print("\n== display rounding takes the currency's minor units ==")
    usage = [("llm", "tokens_in", Decimal(1_234_567))]
    yen = PriceList(RateCard((_ENTRY,), currency="JPY")).cost(usage)
    dinar = PriceList(RateCard((_ENTRY,), currency="KWD")).cost(usage)
    check(
        "JPY: the exact amount, shown as whole yen",
        yen.amount == Decimal("0.3703701") and str(yen.display) == "0",
        f"{yen.amount} {yen.display}",
    )
    check(
        "KWD: the same amount, shown to three places",
        dinar.amount == Decimal("0.3703701") and str(dinar.display) == "0.370",
        f"{dinar.amount} {dinar.display}",
    )
    check(
        "a PriceList states its currency from the authority",
        PriceList(RateCard((_ENTRY,), currency="JPY")).currency is CURRENCIES["JPY"],
    )
    amount = Decimal("1234.5678")
    check(
        "round_for_display(x, currency) is rounding to its minor units",
        all(
            round_for_display(amount, c) == round_for_display(amount, c.minor_units)
            for c in CURRENCIES.values()
        ),
    )


def test_money_representation_round_trip() -> None:
    print("\n== a MoneyField value round-trips through its representation ==")
    field = MoneyField(currency="JPY", allow_negative=True)
    for value in (Decimal("0.0000003"), Decimal("-12.5"), Decimal("1E+19")):
        shown = field.to_representation(value)
        back = field.to_internal_value(shown)
        check(
            f"{value} comes back exactly, in JPY",
            back == value and shown["currency"] == "JPY",
            repr(shown),
        )
    message = ""
    try:
        field.to_internal_value({"amount": "5", "currency": "EUR"})
    except ValueError as exc:
        message = str(exc)
    check("an amount in another currency is refused", "EUR" in message, message)


async def _ledger_round_trip() -> None:
    db = get_db()
    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
    await ensure_pricing_tables(db=db)
    card = RateCard(
        (RateCardEntry("llm", "tokens_in", Price(Decimal("1.00"), Decimal(3))),),
        currency="KWD",
    )
    start = datetime(2026, 9, 1, tzinfo=UTC)
    end = datetime(2026, 10, 1, tzinfo=UTC)
    charge = rate(
        [("llm", "tokens_in", Decimal(7))],
        card,
        currency="KWD",
        account_id="acct:kwd",
        period_start=start,
        period_end=end,
    )[0]
    record = ChargeRecord.from_charge(charge, idempotency_key="acct:kwd/1")
    await record.save()
    stored = await ChargeRecord.objects.filter(idempotency_key="acct:kwd/1").first()
    check("ledger.the row is there", stored is not None)
    if stored is not None:
        check(
            "ledger.currency, quantity, unit price and amount come back as written",
            stored.currency == "KWD"
            and stored.quantity == record.quantity
            and stored.unit_price == record.unit_price
            and stored.amount == record.amount
            and stored.amount == Decimal("2.333333333333333333"),
            f"{stored.currency} {stored.quantity} {stored.unit_price} {stored.amount}",
        )
        check(
            "ledger.the period comes back as the same instants",
            stored.period_start == start and stored.period_end == end,
        )
    forged = Charge(
        meter="llm",
        dimension="tokens_in",
        account_id="acct:forged",
        quantity=Decimal(1),
        price=Price(Decimal(1)),
        amount=Decimal(1),
        period_start=None,
        period_end=None,
        currency="kwd",
    )
    message = _refusal(
        lambda: ChargeRecord.from_charge(forged, idempotency_key="acct:forged/1")
    )
    check(
        "ledger.a row naming an unknown currency is refused", "kwd" in message, message
    )
    count = await db.query_val(
        "SELECT count(*) FROM hyper_charges WHERE account_id = $1", "acct:forged"
    )
    check("ledger.and nothing was written", count == 0, str(count))
    await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")


def main() -> bool:
    test_table()
    test_unknown_refused_by_name()
    test_structures_route_through()
    test_display_from_the_table()
    test_money_representation_round_trip()
    asyncio.run(_ledger_round_trip())
    return finish()


if __name__ == "__main__":
    run_main(main)
