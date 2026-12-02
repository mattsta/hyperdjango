"""A reservation's prorated reversal, pure (``rating.prorated_reversal``).

A cancelled reservation gives back the unused share of its term: every line
of its bill reversed at that exact share. The bill balances, so the reversal
must too — to the digit — while each line is quantized once:

  - the worked bill (a 10.00 charge; 9.45 owed to the provider, 0.55 taken)
    at a third of it: 3.333…, 3.15 and 0.1833… at ledger scale, and the
    quantization's residue taken on the largest line of the short side, so
    the sides are equal;
  - the whole share reverses every line to the digit; nothing is reversed at
    a zero share; a share outside [0, 1] is refused;
  - quantities are reversed at the same share;
  - a Hypothesis property over bills (a charge split into two or three
    credits, the provider's discount as a second debit) and shares: the
    reversal balances exactly, no amount is negative or above its line, and
    every line is within a few ledger quanta of its exact share;
  - every step runs with the thread's default decimal context at one digit,
    rounding trapped (the money gate's discipline): none reads it.

Run: uv run hyper-test marketplace_reservation_reversal
"""

# hyper-test: unit

from collections.abc import Callable
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext
from fractions import Fraction

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.pricing import LEDGER_SCALE, PRICING_CONTEXT, total
from hyperdjango.testkit import check, finish, run_main
from services.marketplace.models import LedgerSide
from services.marketplace.rating import BillLine, prorated_reversal

DEBIT, CREDIT = LedgerSide.DEBIT, LedgerSide.CREDIT
QUANTUM = Decimal(10) ** -LEDGER_SCALE
WORKED = (
    BillLine(DEBIT, Decimal("10.00"), Decimal(20)),
    BillLine(CREDIT, Decimal("9.45"), Decimal(20)),
    BillLine(CREDIT, Decimal("0.55"), Decimal(20)),
)
EXAMPLES = 200
"""Hypothesis examples: a few hundred small bills, one at a time."""


def _exact[T](fn: Callable[[], T]) -> T:
    """``fn()`` with the thread's default decimal context at one digit,
    rounding trapped: any step that reads it raises."""
    with localcontext(Context(prec=1, traps=[Rounded, Inexact, InvalidOperation])):
        return fn()


def _sides(
    lines: tuple[BillLine, ...], amounts: list[Decimal]
) -> tuple[Decimal, Decimal]:
    debits = total(a for a, x in zip(amounts, lines, strict=True) if x.side is DEBIT)
    credits = total(a for a, x in zip(amounts, lines, strict=True) if x.side is CREDIT)
    return debits, credits


def worked_checks() -> None:
    third = _exact(lambda: prorated_reversal(WORKED, Fraction(1, 3)))
    amounts = [a for a, _ in third]
    debits, credits = _exact(lambda: _sides(WORKED, amounts))
    check(
        "a third of the worked bill balances to the digit",
        debits == credits,
        f"{debits} {credits}",
    )
    check(
        "each line is its exact third at ledger scale, the residue on the "
        "largest credit (the provider's)",
        amounts[0] == Decimal("3.333333333333333333")
        and amounts[2] == Decimal("0.183333333333333333")
        and amounts[1] == PRICING_CONTEXT.subtract(amounts[0], amounts[2])
        and abs(PRICING_CONTEXT.subtract(amounts[1], Decimal("3.15"))) <= 2 * QUANTUM,
        str(amounts),
    )
    check(
        "quantities are reversed at the same share",
        all(q == Decimal("6.666666666666666667") for _, q in third),
        str(third),
    )
    whole = _exact(lambda: prorated_reversal(WORKED, Fraction(1)))
    check(
        "the whole share reverses every line to the digit",
        [a for a, _ in whole] == [x.amount for x in WORKED],
        str(whole),
    )
    none = _exact(lambda: prorated_reversal(WORKED, Fraction(0)))
    check("a zero share reverses nothing", all(a == 0 for a, _ in none), str(none))
    refused = 0
    for share in (Fraction(-1, 2), Fraction(3, 2)):
        try:
            prorated_reversal(WORKED, share)
        except ValueError:
            refused += 1
    check("a share outside [0, 1] is refused", refused == 2)


@st.composite
def bills(draw: st.DrawFn) -> tuple[BillLine, ...]:
    """A balanced bill: a charge split into credits, and optionally the
    provider's funded discount as a second debit taken from its payable."""
    cents = draw(st.integers(min_value=1, max_value=10_000_000))
    charge = Decimal(cents).scaleb(-draw(st.integers(min_value=2, max_value=9)))
    cut = Decimal(draw(st.integers(min_value=0, max_value=cents))).scaleb(
        charge.as_tuple().exponent
    )
    take = PRICING_CONTEXT.subtract(charge, cut)
    lines = [BillLine(DEBIT, charge, Decimal(1)), BillLine(CREDIT, cut, Decimal(1))]
    if draw(st.booleans()) and take > 0:
        lines.append(BillLine(CREDIT, take, Decimal(1)))
    else:
        lines[1] = BillLine(CREDIT, charge, Decimal(1))
    if draw(st.booleans()):
        extra = Decimal(draw(st.integers(min_value=1, max_value=999))).scaleb(-3)
        lines.append(BillLine(DEBIT, extra, Decimal(1)))
        lines.append(BillLine(CREDIT, extra, Decimal(1)))
    return tuple(lines)


@settings(max_examples=EXAMPLES, deadline=None)
@given(
    bill=bills(),
    share=st.fractions(min_value=0, max_value=1, max_denominator=10**9),
)
def _balanced(bill: tuple[BillLine, ...], share: Fraction) -> None:
    reversal = _exact(lambda: prorated_reversal(bill, share))
    amounts = [a for a, _ in reversal]
    debits, credits = _exact(lambda: _sides(bill, amounts))
    assert debits == credits, (bill, share, amounts)
    for (amount, _), line in zip(reversal, bill, strict=True):
        assert 0 <= amount <= line.amount, (line, amount)
        exact = Fraction(line.amount) * share
        assert abs(Fraction(amount) - exact) <= Fraction(len(bill)) * Fraction(
            QUANTUM
        ), (
            line,
            amount,
            exact,
        )


def property_checks() -> None:
    try:
        _balanced()
        failure = ""
    except AssertionError as exc:
        failure = str(exc)
    check(
        "over bills and shares: the reversal balances exactly, no amount is "
        "negative or above its line, each within a few quanta of its share",
        failure == "",
        failure[:400],
    )


def main() -> bool:
    worked_checks()
    property_checks()
    return finish()


if __name__ == "__main__":
    run_main(main)
