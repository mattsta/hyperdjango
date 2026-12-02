# hyper-test: unit
"""A billing period is the UTC bucket, and a cost reads the same on a receipt and a report.

Three services (hyperai, metering_api, org_saas) each computed "this month" by
hand, and two (hyperai, metering_api) carried a near-identical pricing module
and LLM meter declaration, differing in prices and docstrings. Each copy was a
place for the rule to drift: a month window taken from local time instead of
the UTC bucket every aggregate row is written under; a report quantity read
from a ``NUMERIC`` column quoted as ``1000.000000000000000000`` while the
receipt for the same tokens said ``1000``; a latency gauge summed.

The platform now owns each rule once — ``metering.period_window``,
``pricing.quantity`` / ``summarize_cost`` / ``PriceList``, and
``token_metering.TokenMeter`` — and the services hold only their prices. What
this proves:

- ``period_window`` returns the UTC bucket an instant falls in whatever zone
  the instant is written in (a New York evening on 31 January is already
  February in UTC), rolls December into January, refuses a naive datetime and
  an unknown period, and ``seconds_until_end`` is the wait until the reset;
- ``quantity`` gives one spelling for one number, whatever scale it arrived
  in, and never changes the value;
- a ``PriceList`` costs a receipt's triples and a metering ``UsageReport`` of
  the same quantities to identical lines, with the exact amount and a display
  rounded once to the minor units the currency authority states; a charge in
  another currency is refused, and a card in a code the authority does not
  know is refused by name;
- a ``TokenMeter`` derives the capped ``tokens`` dimension from its halves,
  requires exactly the extra dimensions it declares, and prices only input and
  output tokens;
- a recurring close of an empty price list is refused by name before it
  reads anything, never answered with a zero-length period.

Run: uv run hyper-test billing_period_window_and_cost
"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from hyperdjango.accrual import Schedule
from hyperdjango.billing import close_recurring
from hyperdjango.currency import UnknownCurrencyError
from hyperdjango.database import Database
from hyperdjango.intervals import Holding
from hyperdjango.metering import (
    AggregateResult,
    BucketSize,
    DimensionSpec,
    UsageReport,
    period_window,
)
from hyperdjango.pricing import (
    Charge,
    Price,
    PriceList,
    RateCard,
    quantity,
    summarize_cost,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.token_metering import (
    TOKENS_IN,
    TOKENS_OUT,
    TOKENS_TOTAL,
    TokenMeter,
)

LLM = TokenMeter(
    "test_llm",
    extra=(DimensionSpec("duration_ms", "gauge", "ms", "avg"),),
)
PRICES = PriceList(
    LLM.rate_card(
        input_per_million=Decimal("0.20"),
        output_per_million=Decimal("0.80"),
        currency="USD",
    ),
)


def test_period_window() -> None:
    evening = datetime(2026, 1, 31, 23, 30, tzinfo=ZoneInfo("America/New_York"))
    window = period_window(BucketSize.MONTHLY, evening)
    check(
        "a New York evening on 31 January is February's billing month in UTC",
        window.start == datetime(2026, 2, 1, tzinfo=UTC)
        and window.end == datetime(2026, 3, 1, tzinfo=UTC),
        f"{window.start} .. {window.end}",
    )
    check(
        "the period is named by its bucket",
        window.period is BucketSize.MONTHLY,
        str(window.period),
    )

    december = period_window("monthly", datetime(2026, 12, 15, 8, tzinfo=UTC))
    check(
        "December ends at the start of next January",
        december.end == datetime(2027, 1, 1, tzinfo=UTC),
        str(december.end),
    )
    check(
        "a month's length is its real length (31 days for December)",
        december.length_seconds == 31 * 86_400,
        str(december.length_seconds),
    )

    daily = period_window(
        BucketSize.DAILY, datetime(2026, 5, 4, 23, 59, 30, tzinfo=UTC)
    )
    check(
        "the wait until a daily period resets is the seconds left in the UTC day",
        daily.seconds_until_end(datetime(2026, 5, 4, 23, 59, 30, tzinfo=UTC)) == 30,
        str(daily.seconds_until_end(datetime(2026, 5, 4, 23, 59, 30, tzinfo=UTC))),
    )
    check(
        "and it is never less than one second",
        daily.seconds_until_end(daily.end) == 1,
        str(daily.seconds_until_end(daily.end)),
    )

    try:
        period_window(BucketSize.MONTHLY, datetime(2026, 5, 4, 12))
        naive = "accepted"
    except ValueError as exc:
        naive = str(exc)
    check(
        "a naive datetime names no instant and is refused",
        "timezone-aware" in naive,
        naive,
    )
    try:
        period_window("weekly")
        unknown = "accepted"
    except ValueError as exc:
        unknown = str(exc)
    check("an unknown period is refused", unknown != "accepted", unknown)


def test_quantity() -> None:
    cases = (
        (Decimal("1000.000000000000000000"), "1000"),
        (1000.0, "1000"),
        (1000, "1000"),
        (Decimal("1.500000"), "1.5"),
        (Decimal("0.000000200"), "2E-7"),
    )
    for raw, spelled in cases:
        got = quantity(raw)
        check(
            f"{raw!r} is quoted as {spelled}",
            str(got) == spelled and got == Decimal(str(raw)),
            str(got),
        )
    try:
        quantity(float("nan"))
        refused = False
    except ValueError:
        refused = True
    check("a non-finite quantity is refused", refused)


def test_cost_presentation() -> None:
    receipt = PRICES.cost(LLM.quantities(1000, 250))
    report = PRICES.cost(
        UsageReport(
            meter_name=LLM.name,
            account_id="acct",
            period="monthly",
            start=datetime(2026, 2, 1, tzinfo=UTC),
            end=datetime(2026, 3, 1, tzinfo=UTC),
            dimensions={
                name: AggregateResult(
                    name, "tokens", float(value), 1, None, None, None, value
                )
                for name, value in (
                    (TOKENS_IN, Decimal("1000.000000000000000000")),
                    (TOKENS_OUT, Decimal("250.000000000000000000")),
                    (TOKENS_TOTAL, Decimal("1250.000000000000000000")),
                )
            },
        )
    )
    check(
        "a receipt and a report of the same usage quote identical lines",
        receipt.to_json() == report.to_json(),
        f"{receipt.to_json()} vs {report.to_json()}",
    )
    lines = {line.dimension: line for line in receipt.lines}
    check(
        "only input and output tokens are priced",
        set(lines) == {TOKENS_IN, TOKENS_OUT},
        str(sorted(lines)),
    )
    check(
        "1,000 input tokens at 0.20 per million cost exactly 0.0002",
        str(lines[TOKENS_IN].amount) == "0.0002"
        and str(lines[TOKENS_IN].quantity) == "1000"
        and str(lines[TOKENS_IN].unit_price) == "2E-7",
        str(lines[TOKENS_IN]),
    )
    check(
        "the total is exact and the display is rounded once, to the minor unit",
        receipt.amount == Decimal("0.0004") and str(receipt.display) == "0.00",
        f"{receipt.amount} {receipt.display}",
    )
    payload = receipt.to_json()
    check(
        "every figure in the JSON is an exact decimal string",
        payload["currency"] == "USD"
        and payload["amount"] == "0.0004"
        and all(isinstance(v, str) for line in payload["lines"] for v in line.values()),
        str(payload),
    )

    euro = Charge(
        meter=LLM.name,
        dimension=TOKENS_IN,
        account_id="",
        quantity=Decimal(1),
        price=Price.per_unit(Decimal(1), "tokens"),
        amount=Decimal(1),
        period_start=None,
        period_end=None,
        currency="EUR",
    )
    try:
        summarize_cost([euro], currency="USD")
        mixed = "accepted"
    except ValueError as exc:
        mixed = str(exc)
    check("a charge in another currency is refused, naming both", "EUR" in mixed, mixed)
    try:
        RateCard(PRICES.card.entries, currency="usd")
        unknown = "accepted"
    except UnknownCurrencyError as exc:
        unknown = str(exc)
    check(
        "a card in a code the currency authority does not know is refused by name",
        "'usd'" in unknown,
        unknown,
    )
    check(
        "a price list shows its currency with the authority's minor units",
        PRICES.currency.minor_units == 2,
    )


def test_token_meter() -> None:
    event = LLM.event(1000, 250, duration_ms=42)
    check(
        "one completion records the capped total as the sum of its halves",
        event
        == {
            "requests": 1.0,
            TOKENS_IN: 1000.0,
            TOKENS_OUT: 250.0,
            TOKENS_TOTAL: 1250.0,
            "duration_ms": 42.0,
        },
        str(event),
    )
    try:
        LLM.event(1, 2)
        missing = False
    except ValueError:
        missing = True
    check("an event without a declared extra dimension is refused", missing)
    try:
        LLM.event(1, 2, duration_ms=1, surprise=3)
        extra = False
    except ValueError:
        extra = True
    check("an event with an undeclared dimension is refused", extra)
    try:
        TokenMeter("dup", extra=(DimensionSpec(TOKENS_IN, "counter", "tokens", "sum"),))
        dup = False
    except ValueError:
        dup = True
    check("an extra dimension may not shadow a token dimension", dup)
    check(
        "the meter declares the token dimensions and then its extras",
        [spec.name for spec in LLM.dimensions]
        == ["requests", TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL, "duration_ms"],
        str([spec.name for spec in LLM.dimensions]),
    )


async def _no_holdings(
    start: datetime, end: datetime, db: Database
) -> tuple[Holding, ...]:
    raise AssertionError("an empty price list must be refused before any read")


def test_empty_price_list_is_refused() -> None:
    try:
        asyncio.run(
            close_recurring(
                "acct-1",
                _no_holdings,
                Schedule("USD"),
                period_start=datetime(2026, 2, 1, tzinfo=UTC),
            )
        )
        message = "not refused"
    except ValueError as exc:
        message = str(exc)
    check(
        "recurring.an empty price list is refused, not closed as a zero-length period",
        "names no plan" in message,
        message,
    )


def main() -> bool:
    print("\n── billing period ──")
    test_period_window()
    print("\n── quantity ──")
    test_quantity()
    print("\n── cost presentation ──")
    test_cost_presentation()
    print("\n── token meter ──")
    test_token_meter()
    print("\n── recurring close ──")
    test_empty_price_list_is_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
