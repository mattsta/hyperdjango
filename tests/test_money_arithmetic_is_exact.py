"""Validation gate: money arithmetic never reads the thread's default decimal context.

Python's ``+``, ``-``, ``*``, unary ``-``, ``abs`` and ``sum`` on ``Decimal``
round to the thread's default context, 28 significant digits. The charge
ledger stores NUMERIC(38, 18) — up to 38 — so every such step on a ledger
value can lose digits silently. Three did: ``billing._write_line`` summed a
window's posted lines with ``sum(..., Decimal(0))`` (a lone 38-digit line read
back rounded and every re-close wrote an ADJUSTMENT of the residue),
``billing.recurring_charge`` negated the plan price with unary minus, and
``RateCardEntry.amount_for`` took graduated band widths with ``-``. Money
arithmetic belongs in ``pricing.pricing_context()`` (50 digits, the thread's
own copy) or in exact rationals (``Fraction``), and ``copy_negate`` is the
exact negation.

Why this is a RUNTIME gate and not an AST scan: the money modules are full of
``+`` and ``-`` that are not money — month indexes and microseconds (int),
accrual rates (``Fraction``), dates and ``timedelta`` s — and an AST has no
types. ``upper - lower`` on two Decimals and ``index - 1`` on two ints are the
same node; a scan either flags every int step (a wall of false positives that
teaches readers to add exemptions) or matches only literal shapes such as
``sum(..., Decimal(0))`` and misses the band-width defect, which was two plain
names. The decimal module can answer the question exactly instead: every
money path below runs with the thread's default context set to ONE digit, with
``Rounded`` and ``Inexact`` trapped. Any step that consults the default context
for a result wider than one digit raises; a step in the pricing context, a
``Fraction`` step, a comparison, a constructor or ``copy_negate`` does not.
There are no false positives by construction, and the values are ordinary —
the trap fires on ``Decimal(12) + Decimal(3)``, no 38-digit input needed.

The paths are the pure ones: rating (flat, volume, graduated with a
remainder), totals, display rounding, quantity presentation, ledger
quantization, a cost summary, the accrual reads and the recurring charge.
The database close (``_write_line``) is covered by
``scripts/test_billing_period_close.py`` and ``scripts/test_orgs_plan_proration.py``
with ledger-width values.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import (
    Context,
    Decimal,
    Inexact,
    InvalidOperation,
    Rounded,
    localcontext,
)
from fractions import Fraction

import pytest

from hyperdjango.accrual import (
    CalendarMonth,
    Instrument,
    Polarity,
    Schedule,
    Window,
    fraction_to_decimal,
)
from hyperdjango.billing import recurring_charge
from hyperdjango.currency import currency_of
from hyperdjango.intervals import Holding
from hyperdjango.metrics_catalog import normalise_usage
from hyperdjango.pricing import (
    Price,
    PriceList,
    RateCard,
    RateCardEntry,
    Tier,
    TierMode,
    pricing_context,
    quantity,
    quantize_for_ledger,
    rate,
    round_for_display,
    summarize_cost,
    total,
)
from hyperdjango.units import Granularity, to_base

MARCH = Window(datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC))
MID_MARCH = datetime(2026, 3, 16, tzinfo=UTC)

TIERED = (
    Tier(Decimal(1000), Price.per_unit(Decimal("0.10"))),
    Tier(Decimal(5000), Price.per_unit(Decimal("0.07"))),
    Tier(None, Price.per_million(Decimal("35.25"))),
)
CARD = RateCard(
    entries=(
        RateCardEntry("llm", "input", price=Price.per_million(Decimal("0.30"))),
        RateCardEntry("llm", "output", tiers=TIERED, mode=TierMode.GRADUATED),
        RateCardEntry("llm", "cached", tiers=TIERED, mode=TierMode.VOLUME),
        RateCardEntry(
            "llm",
            "batch",
            tiers=(Tier(Decimal(100), Price(Decimal("1.00"), Decimal(3))),),
        ),
    ),
    currency="USD",
)
USAGE = (
    ("llm", "input", Decimal(1_234_567)),
    ("llm", "output", Decimal("7654.321")),
    ("llm", "cached", Decimal(2500)),
    ("llm", "batch", Decimal("250.5")),
)
PRICES = Schedule(
    "USD",
    (
        Instrument("basic", Decimal("31.99"), CalendarMonth()),
        Instrument("pro", Decimal("62.50"), CalendarMonth(zone="America/New_York")),
        Instrument(
            "credit", Decimal("5.25"), CalendarMonth(), polarity=Polarity.INCOME
        ),
    ),
)


# What a trapped default context raises for a result it would round: Inexact
# when digits that were not zero are dropped, Rounded when only zeros are.
_ROUNDING = (Inexact, Rounded)


@contextmanager
def default_context_refuses_arithmetic() -> Iterator[None]:
    """The thread's default decimal context at one digit, rounding trapped."""
    trap = Context(prec=1, traps=[Rounded, Inexact, InvalidOperation])
    with localcontext(trap):
        yield


def _exact(fn: Callable[[], object]) -> object:
    """``fn()`` under the trap, the value it returns (the path is exact)."""
    with default_context_refuses_arithmetic():
        return fn()


def test_the_trap_catches_bare_decimal_arithmetic() -> None:
    """The gate's premise: each shape the three defects took raises under it."""
    a, b = Decimal("12.5"), Decimal("3.25")
    with default_context_refuses_arithmetic():
        with pytest.raises(_ROUNDING):
            _ = a + b
        with pytest.raises(_ROUNDING):
            _ = a - b
        with pytest.raises(_ROUNDING):
            _ = -a
        with pytest.raises(_ROUNDING):
            sum((a, b), Decimal(0))
        # The exact alternatives do not.
        assert pricing_context().add(a, b) == Decimal("15.75")
        assert a.copy_negate() == Decimal("-12.5")
        assert a > b and Decimal("15.75") == Decimal("15.750")


def test_rating_is_exact() -> None:
    expected = rate(USAGE, CARD, currency="USD")
    charges = _exact(lambda: rate(USAGE, CARD, currency="USD"))
    assert charges == expected
    for entry, (_, _, q) in zip(CARD.entries, USAGE, strict=True):
        _exact(lambda entry=entry, q=q: entry.amount_for(q))
        _exact(lambda entry=entry, q=q: entry.unit_price_at(q))


def test_totals_rounding_and_presentation_are_exact() -> None:
    charges = rate(USAGE, CARD, currency="USD")
    grand = _exact(lambda: total(charges))
    assert grand == total(charges)
    _exact(lambda: round_for_display(total(charges), currency_of("USD")))
    _exact(lambda: round_for_display(Decimal("123456789.987654321"), 4))
    _exact(lambda: quantity(Decimal("1000.000000000000000000")))
    _exact(lambda: quantity(Decimal("12.3400")))
    _exact(lambda: quantize_for_ledger(charges[0].amount))
    _exact(lambda: summarize_cost(charges, currency="USD"))
    _exact(lambda: PriceList(CARD).cost(USAGE))


def test_accrual_reads_are_exact() -> None:
    _exact(lambda: PRICES.at(MID_MARCH))
    _exact(lambda: PRICES.forecast(MARCH.start, MID_MARCH))
    _exact(lambda: PRICES.posted_total(MARCH.start, MARCH.end))
    for instrument in PRICES.instruments:
        _exact(lambda instrument=instrument: instrument.state_at(MID_MARCH))
        _exact(lambda instrument=instrument: instrument.signed_amount)
    _exact(lambda: fraction_to_decimal(Fraction(3199, 31)))


def test_the_recurring_charge_is_exact() -> None:
    holdings = (
        Holding("basic", datetime(2026, 2, 1, tzinfo=UTC), MID_MARCH),
        Holding("pro", MID_MARCH, None),
    )
    for instrument in PRICES.instruments:
        charge = _exact(
            lambda instrument=instrument: recurring_charge(
                "acct", instrument, MARCH, holdings
            )
        )
        assert charge == recurring_charge("acct", instrument, MARCH, holdings)


# Units: a metric-bound card — a per-hour price rated from canonical seconds
# with a per-started-second granularity, and a per-1K-characters price with a
# tier bound written in the price's unit — plus the normaliser that turns a
# raw report into those canonical quantities.
UNIT_CARD = RateCard(
    entries=(
        RateCardEntry.for_metric(
            "media",
            "audio_out_duration",
            Price(
                Decimal("0.36"),
                unit="h",
                granularity=Granularity(Decimal(1), "s", minimum=Decimal(1)),
            ),
        ),
        RateCardEntry.for_metric(
            "media",
            "characters_in",
            tiers=(
                Tier(Decimal(10), Price(Decimal("0.015"), unit="K_characters")),
                Tier(None, Price(Decimal("0.0125"), unit="K_characters")),
            ),
        ),
    ),
    currency="USD",
)
UNIT_USAGE = (
    ("media", "audio_out_duration", Decimal("5400.0004")),
    ("media", "characters_in", Decimal(12_345)),
)


def test_unit_rating_is_exact() -> None:
    expected = rate(UNIT_USAGE, UNIT_CARD, currency="USD")
    assert _exact(lambda: rate(UNIT_USAGE, UNIT_CARD, currency="USD")) == expected
    for charge in expected:
        _exact(lambda charge=charge: charge.unit_price)
    usage = _exact(
        lambda: normalise_usage(
            {
                "audio_out_duration": 5_400_000,
                "tokens_out": 1200,
                "reasoning_tokens": 900,
            },
            units={"audio_out_duration": "ms"},
        )
    )
    assert usage.quantities["audio_out_duration"] == Decimal(5400)
    assert usage.quantities["content_tokens_out"] == Decimal(300)
    _exact(lambda: to_base(Decimal("1.5"), "h"))
