"""
Hypothesis property tests for the pricing authority.

Proves, for ALL inputs a rate card can express:
1. Rating a flat price is linear: rate(q1) + rate(q2) == rate(q1 + q2).
2. Rating loses no precision: every amount equals the exact rational
   (amount * quantity / per) computed with Fraction.
3. Graduated tier totals are monotonic in quantity and continuous at every
   band boundary (no jump when a quantity crosses into the next band).
4. Volume tier totals equal the band rate applied to the whole quantity.
5. round_for_display never moves an amount by more than half a minor unit,
   and is idempotent.

# hyper-test: unit
"""

from decimal import Decimal
from fractions import Fraction

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.pricing import (
    PRICING_CONTEXT,
    Price,
    RateCard,
    RateCardEntry,
    Tier,
    TierMode,
    rate,
    round_for_display,
    total,
)
from hyperdjango.testkit import check, finish, run_main, run_property

_EXAMPLES = 300

# Amounts span nine orders of magnitude below a dollar so per-token,
# nanodollar and picodollar rates are all generated.
_amounts = st.decimals(
    min_value=Decimal("0.000000000001"),
    max_value=Decimal(10000),
    allow_nan=False,
    allow_infinity=False,
    places=12,
)
# Denominators are the ones real rate cards use — per unit, per thousand, per
# million. All are powers of ten, so every unit price terminates and the
# 50-digit context is exact rather than merely close; a denominator like 3
# makes the unit price recurring, which is a documented property of the price,
# not of the rating code.
_pers = st.sampled_from(
    [Decimal(1), Decimal(10), Decimal(1_000), Decimal(100_000), Decimal(1_000_000)]
)
_quantities = st.integers(min_value=0, max_value=10**12).map(Decimal)


def _fraction(d: Decimal) -> Fraction:
    return Fraction(d)


# ---------------------------------------------------------------------------
# Property 1: flat rating is linear
# ---------------------------------------------------------------------------


@given(amount=_amounts, per=_pers, q1=_quantities, q2=_quantities)
@settings(max_examples=_EXAMPLES)
def prop_flat_rating_is_linear(amount, per, q1, q2):
    card = RateCard(
        [RateCardEntry("m", "d", Price(amount=amount, per=per, unit="u"))],
        currency="USD",
    )

    def amount_for(q):
        charges = rate([("m", "d", q)], card, currency="USD")
        return charges[0].amount

    # Summed through total(): a plain `+` runs in Python's default 28-digit
    # context and drops trailing digits once a per-unit and a per-trillion
    # charge meet, which is exactly the loss the pricing context prevents.
    separate = total([amount_for(q1), amount_for(q2)])
    together = amount_for(q1 + q2)
    assert separate == together, (
        f"rate({q1}) + rate({q2}) = {separate} != rate({q1 + q2}) = {together} "
        f"at {amount}/{per}"
    )


# ---------------------------------------------------------------------------
# Property 2: rating matches an exact rational reference
# ---------------------------------------------------------------------------


@given(amount=_amounts, per=_pers, quantity=_quantities)
@settings(max_examples=_EXAMPLES)
def prop_rating_matches_fraction(amount, per, quantity):
    price = Price(amount=amount, per=per, unit="u")
    computed = price.amount_for(quantity)
    exact = _fraction(amount) * _fraction(quantity) / _fraction(per)
    assert Fraction(computed) == exact, (
        f"{amount} per {per} x {quantity}: got {computed}, exact {exact}"
    )


# ---------------------------------------------------------------------------
# Property 3: graduated totals are monotonic and continuous at boundaries
# ---------------------------------------------------------------------------

_band_prices = st.lists(_amounts, min_size=2, max_size=4)
_bounds = st.lists(
    st.integers(min_value=1, max_value=10**6), min_size=1, max_size=3, unique=True
)


def _graduated(bounds, prices, mode=TierMode.GRADUATED):
    ordered = sorted(bounds)
    tiers = [Tier(Decimal(b), Price.per_unit(prices[i])) for i, b in enumerate(ordered)]
    tiers.append(Tier(None, Price.per_unit(prices[len(ordered)])))
    return RateCardEntry("m", "d", tiers=tuple(tiers), mode=mode)


@given(bounds=_bounds, prices=_band_prices, quantity=_quantities, step=_quantities)
@settings(max_examples=_EXAMPLES)
def prop_graduated_is_monotonic(bounds, prices, quantity, step):
    if len(prices) < len(bounds) + 1:
        return
    entry = _graduated(bounds, prices)
    lower = entry.amount_for(quantity)
    upper = entry.amount_for(quantity + step)
    assert upper >= lower, (
        f"graduated total fell from {lower} to {upper} between "
        f"{quantity} and {quantity + step}"
    )


@given(bounds=_bounds, prices=_band_prices)
@settings(max_examples=_EXAMPLES)
def prop_graduated_is_continuous_at_boundaries(bounds, prices):
    if len(prices) < len(bounds) + 1:
        return
    entry = _graduated(bounds, prices)
    for bound in sorted(bounds):
        b = Decimal(bound)
        at = entry.amount_for(b)
        # One more unit past the boundary costs exactly the next band's rate:
        # the total is continuous, only the slope changes.
        just_after = entry.amount_for(b + 1)
        next_rate = entry.unit_price_at(b + 1)
        assert just_after - at == next_rate, (
            f"discontinuity at {b}: {at} -> {just_after} with next rate {next_rate}"
        )


@given(bounds=_bounds, prices=_band_prices, quantity=_quantities)
@settings(max_examples=_EXAMPLES)
def prop_volume_prices_whole_quantity(bounds, prices, quantity):
    if len(prices) < len(bounds) + 1:
        return
    entry = _graduated(bounds, prices, mode=TierMode.VOLUME)
    whole = entry.amount_for(quantity)
    band_rate = entry.unit_price_at(quantity)
    assert whole == PRICING_CONTEXT.multiply(band_rate, quantity), (
        f"volume total {whole} != {band_rate} x {quantity}"
    )


# ---------------------------------------------------------------------------
# Property 4: display rounding is bounded and idempotent
# ---------------------------------------------------------------------------


@given(
    amount=st.decimals(
        min_value=Decimal(-1000000),
        max_value=Decimal(1000000),
        allow_nan=False,
        allow_infinity=False,
        places=12,
    ),
    minor_units=st.integers(min_value=0, max_value=6),
)
@settings(max_examples=_EXAMPLES)
def prop_display_rounding_is_bounded_and_idempotent(amount, minor_units):
    rounded = round_for_display(amount, minor_units)
    half = Decimal(1).scaleb(-minor_units) / 2
    assert abs(rounded - amount) <= half, (
        f"round_for_display({amount}, {minor_units}) moved it to {rounded}"
    )
    assert round_for_display(rounded, minor_units) == rounded, (
        f"rounding {rounded} again changed it"
    )


_PROPERTIES = (
    prop_flat_rating_is_linear,
    prop_rating_matches_fraction,
    prop_graduated_is_monotonic,
    prop_graduated_is_continuous_at_boundaries,
    prop_volume_prices_whole_quantity,
    prop_display_rounding_is_bounded_and_idempotent,
)


def _known_token_prices() -> tuple[bool, str]:
    """Published token prices rated against known-exact totals."""
    cases = [
        (Decimal("0.30"), 1_234_567, Decimal("0.3703701")),
        (Decimal("1.50"), 98_765, Decimal("0.1481475")),
        (Decimal("0.075"), 1_000_000, Decimal("0.075")),
        (Decimal("15.00"), 1, Decimal("0.000015")),
    ]
    for amount, tokens, expected in cases:
        got = Price.per_million(amount, "tokens").amount_for(Decimal(tokens))
        if got != expected:
            return False, f"{amount}/1M x {tokens}: got {got}, want {expected}"
    return True, ""


def run_tests() -> bool:
    print("\n-- Pricing Hypothesis Property Tests --\n")
    for prop in _PROPERTIES:
        run_property(prop)
    ok, detail = _known_token_prices()
    check("published token prices rate exactly", ok, detail)

    # The case Hypothesis found: 29 significant digits, which the default
    # Decimal context (28) cannot hold. total() must, and plain + must not.
    price = Price(amount=Decimal("9999.999999990001"), per=Decimal(1), unit="u")
    small = price.amount_for(Decimal(1))
    large = price.amount_for(Decimal(1000000000000))
    exact = price.amount_for(Decimal(1000000000001))
    check("total() keeps every digit", total([small, large]) == exact)
    check("plain + loses digits (why total exists)", small + large != exact)
    check("total() of nothing is zero", total([]) == Decimal(0))
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
