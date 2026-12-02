"""Pricing in any unit: metric-bound rate-card entries convert canonical
quantities into the price's unit exactly, apply billing granularity per use,
and refuse what cannot be priced by name (hyperdjango.pricing + units).

# hyper-test: unit
"""

import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.metering import AggregateResult, UsageReport
from hyperdjango.metrics_catalog import UnknownMetric, normalise_usage
from hyperdjango.pricing import (
    Charge,
    ChargeRecord,
    Price,
    PriceList,
    RateCard,
    RateCardEntry,
    Tier,
    TierMode,
    rate,
    total,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.token_metering import TokenMeter
from hyperdjango.units import (
    Granularity,
    GranularityScope,
    IncompatibleUnits,
    InexactQuantity,
    Rounding,
    UnitError,
    UnknownUnit,
)

METER = "media"


def _refused(name: str, error: type[Exception], fn, *needles: str) -> bool:
    try:
        fn()
    except error as exc:
        text = str(exc)
        missing = [n for n in needles if n not in text]
        return check(name, not missing, f"message {text!r} lacks {missing}")
    except Exception as exc:  # noqa: BLE001 — the test reports the wrong type by name
        return check(name, False, f"raised {type(exc).__name__}: {exc}")
    return check(name, False, f"expected {error.__name__}")


def _one(card: RateCard, metric: str, quantity: Decimal) -> Charge:
    charges = rate([(METER, metric, quantity)], card, currency="USD")
    assert len(charges) == 1
    return charges[0]


def test_audio_hour_from_ms_reports() -> None:
    """An audio price per HOUR rates a report in MILLISECONDS exactly."""
    card = RateCard(
        [
            RateCardEntry.for_metric(
                METER, "audio_in_duration", Price(Decimal("0.36"), unit="h")
            )
        ],
        currency="USD",
    )
    usage = normalise_usage(
        {"audio_in_duration": 5_400_000}, units={"audio_in_duration": "ms"}
    )
    charge = rate(usage.triples(METER), card, currency="USD")[0]
    check("audio.canonical seconds", charge.quantity == 5400 and charge.unit == "s")
    check(
        "audio.1.5 h costs 0.54", charge.amount == Decimal("0.54"), str(charge.amount)
    )
    check(
        "audio.unit price per second",
        charge.unit_price == Decimal("0.0001"),
        str(charge.unit_price),
    )
    check(
        "audio.quantity × unit_price = amount",
        charge.quantity * charge.unit_price == charge.amount,
    )
    # 100 s is 1/36 h — no terminating decimal quantity in hours, still exact money.
    odd = _one(card, "audio_in_duration", Decimal(100))
    check("audio.100 s = 0.01", odd.amount == Decimal("0.01"), str(odd.amount))
    one_ms = _one(card, "audio_in_duration", Decimal("0.001"))
    check("audio.1 ms = 1E-7", one_ms.amount == Decimal("1E-7"), str(one_ms.amount))
    record = ChargeRecord.from_charge(charge)
    check("audio.ledger row stores canonical quantity", record.quantity == 5400)


def test_audio_per_started_second() -> None:
    """$0.006 per started second, 1 s minimum."""
    price = Price(
        Decimal("0.006"),
        unit="s",
        granularity=Granularity(Decimal(1), "s", minimum=Decimal(1)),
    )
    card = RateCard(
        [RateCardEntry.for_metric(METER, "audio_out_duration", price)], currency="USD"
    )
    for measured, billed, amount in (
        ("0", "0", "0"),
        ("0.001", "1", "0.006"),
        ("0.2", "1", "0.006"),
        ("1", "1", "0.006"),
        ("1.000000000000000001", "2", "0.012"),
        ("61.5", "62", "0.372"),
    ):
        charge = _one(card, "audio_out_duration", Decimal(measured))
        check(
            f"started-second.{measured} s",
            charge.quantity == Decimal(billed)
            and charge.amount == Decimal(amount)
            and charge.measured == Decimal(measured),
            f"billed {charge.quantity} amount {charge.amount}",
        )
    # The same rule on a per-hour price bills 1 s steps of an hourly rate.
    hourly = RateCard(
        [
            RateCardEntry.for_metric(
                METER,
                "audio_out_duration",
                Price(
                    Decimal("21.60"),
                    unit="h",
                    granularity=Granularity(Decimal(1), "s", minimum=Decimal(1)),
                ),
            )
        ],
        currency="USD",
    )
    check(
        "started-second.on hourly price",
        _one(hourly, "audio_out_duration", Decimal("0.4")).amount == Decimal("0.006"),
    )


def test_characters_per_1k_rounded_up() -> None:
    price = Price(
        Decimal("0.015"), unit="K_characters", granularity=Granularity(Decimal(1))
    )
    card = RateCard(
        [RateCardEntry.for_metric(METER, "characters_in", price)], currency="USD"
    )
    for chars, amount in (
        (0, "0"),
        (1, "0.015"),
        (1000, "0.015"),
        (1001, "0.030"),
        (2500, "0.045"),
    ):
        charge = _one(card, "characters_in", Decimal(chars))
        check(f"chars.{chars}", charge.amount == Decimal(amount), str(charge.amount))
    check(
        "chars.billed in canonical characters",
        _one(card, "characters_in", Decimal(1001)).quantity == 2000,
    )


def test_gpu_per_100ms() -> None:
    price = Price(
        Decimal("0.0002"),
        per=Decimal(100),
        unit="ms",
        granularity=Granularity(Decimal(100), "ms"),
    )
    card = RateCard(
        [RateCardEntry.for_metric(METER, "gpu_time", price)], currency="USD"
    )
    for seconds, amount in (
        ("0.05", "0.0002"),
        ("0.1", "0.0002"),
        ("0.101", "0.0004"),
        ("2", "0.004"),
    ):
        charge = _one(card, "gpu_time", Decimal(seconds))
        check(f"gpu.{seconds} s", charge.amount == Decimal(amount), str(charge.amount))


def test_reasoning_priced_apart_from_content() -> None:
    card = RateCard(
        [
            RateCardEntry.for_metric(
                METER,
                "content_tokens_out",
                Price.per_million(Decimal("10.00"), "tokens"),
            ),
            RateCardEntry.for_metric(
                METER, "reasoning_tokens", Price(Decimal("4.00"), unit="M_tokens")
            ),
        ],
        currency="USD",
    )
    usage = normalise_usage({"tokens_out": 1_500_000, "reasoning_tokens": 1_000_000})
    charges = rate(usage.triples(METER), card, currency="USD")
    by = {c.dimension: c.amount for c in charges}
    check(
        "reasoning.content 0.5M at 10/M",
        by["content_tokens_out"] == Decimal("5.00"),
        str(by),
    )
    check(
        "reasoning.reasoning 1M at 4/M",
        by["reasoning_tokens"] == Decimal("4.00"),
        str(by),
    )
    check("reasoning.total output not priced", "tokens_out" not in by)
    check("reasoning.total", total(charges) == Decimal("9.00"))


def test_tiers_in_price_units() -> None:
    # First 10 hours at 0.60/h, then 0.30/h — bounds written in hours.
    entry = RateCardEntry.for_metric(
        METER,
        "gpu_time",
        tiers=(
            Tier(Decimal(10), Price(Decimal("0.60"), unit="h")),
            Tier(None, Price(Decimal("0.30"), unit="h")),
        ),
    )
    card = RateCard([entry], currency="USD")
    check(
        "tiers.9 h", _one(card, "gpu_time", Decimal(9 * 3600)).amount == Decimal("5.40")
    )
    check(
        "tiers.12 h graduated",
        _one(card, "gpu_time", Decimal(12 * 3600)).amount == Decimal("6.60"),
    )
    volume = RateCard(
        [
            RateCardEntry.for_metric(
                METER,
                "gpu_time",
                tiers=entry.tiers,
                mode=TierMode.VOLUME,
            )
        ],
        currency="USD",
    )
    check(
        "tiers.12 h volume",
        _one(volume, "gpu_time", Decimal(12 * 3600)).amount == Decimal("3.60"),
    )
    _refused(
        "tiers.mixed units refused",
        ValueError,
        lambda: RateCardEntry.for_metric(
            METER,
            "gpu_time",
            tiers=(
                Tier(Decimal(10), Price(Decimal(1), unit="h")),
                Tier(None, Price(Decimal(1), unit="s")),
            ),
        ),
        "same unit",
    )
    _refused(
        "tiers.mixed granularity refused",
        ValueError,
        lambda: RateCardEntry.for_metric(
            METER,
            "gpu_time",
            tiers=(
                Tier(
                    Decimal(10), Price(Decimal(1), unit="h", granularity=Granularity())
                ),
                Tier(None, Price(Decimal(1), unit="h")),
            ),
        ),
        "same granularity",
    )


def test_refusals() -> None:
    _refused(
        "refuse.price unit of another dimension",
        IncompatibleUnits,
        lambda: RateCardEntry.for_metric(
            METER, "audio_in_duration", Price(Decimal(1), unit="tokens")
        ),
        "duration",
        "'tokens'",
    )
    _refused(
        "refuse.unknown price unit on a metric",
        UnknownUnit,
        lambda: RateCardEntry.for_metric(
            METER, "audio_in_duration", Price(Decimal(1), unit="fortnights")
        ),
    )
    _refused(
        "refuse.unknown metric",
        UnknownMetric,
        lambda: RateCardEntry(METER, "x", Price(Decimal(1)), metric="no_such_metric"),
    )
    card = RateCard(
        [RateCardEntry.for_metric(METER, "gpu_time", Price(Decimal(1), unit="s"))],
        currency="USD",
    )
    _refused(
        "refuse.float quantity on a metric",
        InexactQuantity,
        lambda: rate([(METER, "gpu_time", 0.1)], card, currency="USD"),
        "float",
    )
    grained = RateCard(
        [
            RateCardEntry.for_metric(
                METER,
                "gpu_time",
                Price(Decimal(1), unit="s", granularity=Granularity()),
            )
        ],
        currency="USD",
    )
    _refused(
        "refuse.negative under a granularity",
        UnitError,
        lambda: rate([(METER, "gpu_time", Decimal(-1))], grained, currency="USD"),
        "negative",
    )
    report = UsageReport(
        meter_name=METER,
        account_id="acct",
        period="month",
        start=datetime(2026, 9, 1, tzinfo=UTC),
        end=datetime(2026, 10, 1, tzinfo=UTC),
        dimensions={
            "gpu_time": AggregateResult(
                "gpu_time", "s", 1.5, 3, 0.5, 0.5, 0.5, Decimal("1.5")
            )
        },
    )
    _refused(
        "refuse.per-use granularity on a period aggregate",
        ValueError,
        lambda: rate(report, grained, currency="USD"),
        "per-use granularity",
    )
    _refused(
        "refuse.per-use granularity via PriceList",
        ValueError,
        lambda: PriceList(grained).cost(report),
        "per-use granularity",
    )
    monthly = RateCard(
        [
            RateCardEntry.for_metric(
                METER,
                "gpu_time",
                Price(
                    Decimal(1),
                    unit="h",
                    granularity=Granularity(
                        Decimal(1),
                        "min",
                        minimum=Decimal(60),
                        scope=GranularityScope.PERIOD,
                    ),
                ),
            )
        ],
        currency="USD",
    )
    charge = rate(report, monthly, currency="USD")[0]
    check(
        "period.minimum 1 h over the month",
        charge.quantity == 3600 and charge.amount == 1,
        str(charge),
    )


def test_label_prices_unchanged() -> None:
    """An entry with no metric prices the quantity in the price's own unit —
    the behaviour every existing card has — and may carry a granularity."""
    seats = RateCard(
        [RateCardEntry("plan", "seats", Price.per_unit(Decimal("12.00"), "seats"))],
        currency="USD",
    )
    charge = rate([("plan", "seats", Decimal(7))], seats, currency="USD")[0]
    check("label.amount", charge.amount == Decimal("84.00"))
    check(
        "label.no unit, no measured, no scale",
        charge.unit == "" and charge.measured is None and charge.scale is None,
    )
    tickets = RateCard(
        [
            RateCardEntry(
                "t",
                "tickets",
                Price(
                    Decimal("3.00"),
                    per=Decimal(1000),
                    unit="tickets",
                    granularity=Granularity(Decimal(1000)),
                ),
            )
        ],
        currency="USD",
    )
    check(
        "label.granularity per 1000 tickets",
        rate([("t", "tickets", Decimal(1))], tickets, currency="USD")[0].amount == 3,
    )
    check(
        "label.float quantity still coerced",
        rate([("plan", "seats", 2.0)], seats, currency="USD")[0].amount == 24,
    )
    _refused(
        "label.granularity in a unit on a label price refused",
        UnitError,
        lambda: RateCardEntry(
            "t",
            "tickets",
            Price(Decimal(1), unit="tickets", granularity=Granularity(unit="s")),
        ),
    )
    check(
        "price.amount_for applies granularity",
        Price(
            Decimal(1),
            unit="s",
            granularity=Granularity(Decimal(1), rounding=Rounding.UP),
        ).amount_for(Decimal("0.5"))
        == 1,
    )


def test_token_meter_card() -> None:
    llm = TokenMeter("llm_units_test")
    card = llm.rate_card(
        input_per_million=Decimal("0.30"),
        output_per_million=Decimal("1.50"),
        currency="USD",
    )
    check(
        "tokenmeter.entries are metric-bound",
        {e.metric for e in card.entries} == {"tokens_in", "tokens_out"},
    )
    summary = PriceList(card).cost(llm.quantities(1_000_000, 2_000_000))
    check(
        "tokenmeter.cost unchanged",
        summary.amount == Decimal("3.30"),
        str(summary.amount),
    )
    check(
        "tokenmeter.lines unchanged",
        [line.to_json() for line in summary.lines]
        == [
            {
                "dimension": "tokens_in",
                "quantity": "1000000",
                "unit_price": "3E-7",
                "amount": "0.30",
            },
            {
                "dimension": "tokens_out",
                "quantity": "2000000",
                "unit_price": "0.0000015",
                "amount": "3.00",
            },
        ],
        str([line.to_json() for line in summary.lines]),
    )


def main() -> bool:
    test_audio_hour_from_ms_reports()
    test_audio_per_started_second()
    test_characters_per_1k_rounded_up()
    test_gpu_per_100ms()
    test_reasoning_priced_apart_from_content()
    test_tiers_in_price_units()
    test_refusals()
    test_label_prices_unchanged()
    test_token_meter_card()
    return finish()


if __name__ == "__main__":
    run_main(main)
