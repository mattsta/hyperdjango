"""The pricing functions that take amounts: what they refuse, what they round
and how they measure a band.

Three defects, each at the point where an exact Decimal meets something that is
not one:

1. ``round_for_display`` threw ``InvalidOperation`` on any amount above about
   1e26. ``Decimal.quantize`` refuses when the *result* would carry more
   significant digits than its context allows, and it reads the thread's
   default context, which carries 28 — so the module's only rounding function
   could not render an invoice total the module's own 50-digit arithmetic
   produces. A fixed context is the wrong ceiling either way: the quantized
   value is exactly representable, it is only the context that declines to
   write it down. The precision now comes from the value's own digits, so
   every finite amount rounds.

2. ``total()`` summed euros into dollars and returned the number as though it
   meant something. ``rate()`` refuses a currency that does not match its card,
   at the other end of the same pipeline; ``total()`` is where lines from
   separate rating calls meet, and it read only ``amount`` and never
   ``currency``. It now refuses, naming both currencies, and a caller holding
   several owns the grouping.

3. ``RateCardEntry.amount_for`` measured each graduated band as
   ``upper - lower`` (and the remainder past the last bound as ``q - lower``)
   with Python's ``-``, in the thread's default 28-digit context: a bound or a
   quantity with the ledger's 38 digits made a band short or long by its
   rounding. The widths are now taken in the pricing context, exact at that
   width; the bill equals a 200-digit reference sum.

4. A price or a rate that is a RATIO of exact sums was divided in the
   50-digit pricing context and then rounded for display — two roundings, so
   a ratio within 10^-50 of a display tie went the wrong way.
   ``round_for_display`` now takes the ``Fraction`` and rounds it once, in
   integers.

All are asserted on returned values — the rounded amount, the summed amount,
the text of the refusal — never on the absence of an exception. Reverting
any fix fails the checks named for it.

# hyper-test: unit
"""

import sys
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.currency import currency_of
from hyperdjango.pricing import (
    PRICING_CONTEXT,
    Charge,
    Price,
    RateCard,
    RateCardEntry,
    Tier,
    TierMode,
    rate,
    round_for_display,
    total,
)
from hyperdjango.testkit import check, finish, run_main


def _display(amount: Decimal, minor_units: int = 2) -> Decimal | None:
    """``round_for_display`` or ``None`` when it refuses to round at all.

    A refusal is the defect itself, so it is turned into a value the caller can
    assert against rather than a traceback that ends the run.
    """
    try:
        return round_for_display(amount, minor_units)
    except ArithmeticError:
        return None


# ── Display rounding has no upper bound ───────────────────────────────────


def test_round_for_display_large_amounts() -> None:
    # 1e26 is where the thread default's 28 digits ran out. The literals are
    # written out rather than computed, because building them with ``+`` would
    # itself round in the default context — the very loss under test.
    big = Decimal("100000000000000000000000000.007")
    check(
        "display.rounds an amount above 1e26",
        _display(big) == Decimal("100000000000000000000000000.01"),
        repr(_display(big)),
    )
    # An exact half at 1e30, which only half-even sends to the even neighbour.
    bigger = Decimal("1000000000000000000000000000000.005")
    check(
        "display.rounds an amount above 1e30",
        _display(bigger) == Decimal("1000000000000000000000000000000.00"),
        repr(_display(bigger)),
    )
    check(
        "display.half-even holds at 1e30 too",
        _display(Decimal("1000000000000000000000000000000.015"))
        == Decimal("1000000000000000000000000000000.02"),
        repr(_display(Decimal("1000000000000000000000000000000.015"))),
    )
    # Beyond the module's own 50-digit context, which the value's own digits
    # cover and a fixed context never can.
    huge = Decimal("1E+60")
    rounded = _display(huge)
    check(
        "display.rounds an amount above the pricing context's 50 digits",
        rounded == huge and rounded is not None,
        repr(rounded),
    )
    check(
        "display.a huge amount is quantized, not passed through",
        rounded is not None and rounded.as_tuple().exponent == -2,
        repr(rounded),
    )
    check(
        "display.a huge JPY amount takes zero minor units",
        _display(huge, 0) == huge,
        repr(_display(huge, 0)),
    )
    # The ordinary cases still behave.
    check("display.two places", _display(Decimal("0.3703701")) == Decimal("0.37"))
    check(
        "display.half-even at small magnitudes",
        _display(Decimal("0.125")) == Decimal("0.12")
        and _display(Decimal("0.135")) == Decimal("0.14"),
    )
    check(
        "display.zero minor units",
        _display(Decimal("1234.5"), 0) == Decimal(1234),
        repr(_display(Decimal("1234.5"), 0)),
    )


# ── A ratio rounds once ───────────────────────────────────────────────────


def test_round_for_display_fraction() -> None:
    # A ratio 1/(3·10^57) past the six-place tie 0.1234565: its nearest six-
    # place value is 0.123457. Divided first in the 50-digit pricing context
    # it lands exactly ON the tie, and the second rounding sends it to the
    # even 0.123456 — the double rounding the Fraction path does not do.
    near_tie = Fraction(1_234_565, 10**7) + Fraction(1, 3 * 10**57)
    divided = PRICING_CONTEXT.divide(
        Decimal(near_tie.numerator), Decimal(near_tie.denominator)
    )
    check(
        "fraction.dividing first lands on the tie (the defect this avoids)",
        round_for_display(divided, 6) == Decimal("0.123456"),
        repr(round_for_display(divided, 6)),
    )
    check(
        "fraction.a ratio just past a tie rounds up, from the ratio itself",
        round_for_display(near_tie, 6) == Decimal("0.123457"),
        repr(round_for_display(near_tie, 6)),
    )
    below = Fraction(1_234_565, 10**7) - Fraction(1, 3 * 10**57)
    check(
        "fraction.a ratio just short of a tie rounds down",
        round_for_display(below, 6) == Decimal("0.123456"),
        repr(round_for_display(below, 6)),
    )
    check(
        "fraction.an exact tie is half-even",
        round_for_display(Fraction(1, 8), 2) == Decimal("0.12")
        and round_for_display(Fraction(3, 8), 2) == Decimal("0.38"),
    )
    check(
        "fraction.negative ties are half-even too (floored quotient)",
        round_for_display(Fraction(-5, 2), 0) == Decimal(-2)
        and round_for_display(Fraction(-7, 2), 0) == Decimal(-4)
        and round_for_display(Fraction(-1, 3), 2) == Decimal("-0.33"),
    )
    third = round_for_display(Fraction(1, 3), 4)
    check(
        "fraction.the result carries exactly the places asked for",
        third == Decimal("0.3333") and third.as_tuple().exponent == -4,
        repr(third),
    )
    check(
        "fraction.a currency names its own minor units",
        round_for_display(Fraction(2, 3), currency_of("JPY")) == Decimal(1)
        and round_for_display(Fraction(2, 3), currency_of("KWD")) == Decimal("0.667"),
    )
    huge = Fraction(10**70 + 1, 3)
    check(
        "fraction.no upper bound: every digit of a huge ratio is kept",
        round_for_display(huge, 2) == Decimal(f"{(10**70 + 1) // 3}.67"),
        repr(round_for_display(huge, 2)),
    )


# ── total() is single-currency ────────────────────────────────────────────


def _usd_and_eur() -> tuple[list[Charge], list[Charge]]:
    usd_card = RateCard(
        [RateCardEntry("seats", "active", Price.per_unit(Decimal("2.50")))],
        currency="USD",
    )
    eur_card = RateCard(
        [RateCardEntry("seats", "active", Price.per_unit(Decimal("2.50")))],
        currency="EUR",
    )
    usd = rate([("seats", "active", Decimal(4))], usd_card, currency="USD")
    eur = rate([("seats", "active", Decimal(4))], eur_card, currency="EUR")
    return usd, eur


def test_total_refuses_mixed_currencies() -> None:
    usd, eur = _usd_and_eur()

    try:
        mixed = total(usd + eur)
        check(
            "total.refuses two currencies",
            False,
            f"summed to {mixed} instead of refusing",
        )
    except ValueError as exc:
        message = str(exc)
        check(
            "total.refuses two currencies",
            "USD" in message and "EUR" in message,
            message,
        )

    # Order does not matter: the second currency is caught whichever way round.
    try:
        total(eur + usd)
        check("total.refuses two currencies in the other order", False, "no refusal")
    except ValueError as exc:
        check(
            "total.refuses two currencies in the other order",
            "USD" in str(exc) and "EUR" in str(exc),
            str(exc),
        )

    # One currency still sums, exactly.
    check(
        "total.sums one currency",
        total(usd + usd) == Decimal("20.00"),
        str(total(usd + usd)),
    )
    check("total.of nothing is zero", total([]) == Decimal(0))
    check(
        "total.bare amounts carry no currency and still sum",
        total([Decimal("0.1"), Decimal("0.2")]) == Decimal("0.3"),
        str(total([Decimal("0.1"), Decimal("0.2")])),
    )
    check(
        "total.bare amounts mix with charges of one currency",
        total([usd[0], Decimal("0.50")]) == Decimal("10.50"),
        str(total([usd[0], Decimal("0.50")])),
    )
    # Grouping by currency is the caller's move after the refusal, and each
    # group totals on its own.
    charges = usd + eur
    due = {
        code: total([c for c in charges if c.currency == code])
        for code in {charge.currency for charge in charges}
    }
    check(
        "total.per-currency grouping totals each group",
        due == {"USD": Decimal("10.00"), "EUR": Decimal("10.00")},
        repr(due),
    )


# ── Graduated bands are measured exactly ──────────────────────────────────

# A tier bound and a quantity with 39 significant digits — the ledger's width
# and more than the 28 a thread's default decimal context keeps.
_BOUND = Decimal("123456789012345678901.234567890123456789")
_PAST_BOUND = Decimal("222222221122222222112.222222211222222221")
_ATOM = Decimal("0.000000000000000001")


def _exact(*terms: Decimal) -> Decimal:
    """``sum(terms)`` with enough precision that nothing rounds: the reference
    each rated amount is compared with, computed independently of pricing."""
    with localcontext(Context(prec=200)):
        return sum(terms, Decimal(0))


def test_graduated_bands_at_ledger_width() -> None:
    one = Price.per_unit(Decimal(1))
    two = Price.per_unit(Decimal(2))
    open_ended = RateCardEntry(
        "m", "d", tiers=(Tier(_BOUND, one), Tier(None, two)), mode=TierMode.GRADUATED
    )
    q = _exact(_BOUND, Decimal(1))
    check(
        "graduated.the first band's width is its bound, every digit",
        open_ended.amount_for(q) == _exact(_BOUND, Decimal(2)),
        str(open_ended.amount_for(q)),
    )
    check(
        "graduated.a quantity inside the first band bills itself exactly",
        open_ended.amount_for(_BOUND) == _BOUND,
        str(open_ended.amount_for(_BOUND)),
    )
    bounded = RateCardEntry("m", "d", tiers=(Tier(_BOUND, one),))
    check(
        "graduated.the remainder past the last bound is measured exactly",
        bounded.amount_for(_PAST_BOUND) == _PAST_BOUND,
        str(bounded.amount_for(_PAST_BOUND)),
    )
    three = RateCardEntry(
        "m",
        "d",
        tiers=(
            Tier(_BOUND, one),
            Tier(_PAST_BOUND, two),
            Tier(None, Price.per_unit(Decimal(3))),
        ),
    )
    middle = _exact(_PAST_BOUND, _BOUND.copy_negate())
    check(
        "graduated.three bands with ledger-width bounds bill the exact sum",
        three.amount_for(_exact(_PAST_BOUND, _ATOM))
        == _exact(_BOUND, middle, middle, _ATOM, _ATOM, _ATOM),
        str(three.amount_for(_exact(_PAST_BOUND, _ATOM))),
    )


def main() -> bool:
    test_round_for_display_large_amounts()
    test_round_for_display_fraction()
    test_total_refuses_mixed_currencies()
    test_graduated_bands_at_ledger_width()
    return finish()


if __name__ == "__main__":
    run_main(main)
