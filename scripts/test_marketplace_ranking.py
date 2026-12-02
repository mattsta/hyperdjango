"""Quotes ranked by what the customer pays, pure (``services.marketplace.ranking``).

The worked example's declaration — 10,000 input and 2,800 output tokens —
against two offers: A at 3.00 / 15.00 per million (list 0.072), B at 2.80 /
14.00 (list 0.0672). By the list B is cheaper; the customer pays:

  - with a platform-funded −20 % promotion in scope on A: A 0.0576 — A first,
    each line carrying its net;
  - with no discounts: each line's net is its list, B first;
  - with a customer rider funding 25 % on B as well: B 0.0504 — B first again
    (the contract's funded terms are discounts like a promotion);
  - a line with no contract is ranked at its list;
  - ties go to the lower list, then the lower offer id;
  - the net is exact: computed with the thread's default decimal context at
    one digit and rounding trapped, as the money gate runs the platform's
    paths (``tests/test_money_arithmetic_is_exact.py``) — no step reads it.

Run: uv run hyper-test marketplace_ranking
"""

# hyper-test: unit

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext

from hyperdjango.testkit import check, finish, run_main
from services.marketplace.market import (
    USAGE_METER,
    LoadedCard,
    Quote,
    QuoteLine,
    declared_usage,
    loaded_card,
    usage_rows,
)
from services.marketplace.models import (
    Contract,
    ContractKind,
    FundedBy,
    ModifierKind,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
)
from services.marketplace.policy import (
    CompiledPredicate,
    RequestFacts,
    compile_predicate,
)
from services.marketplace.promotions import NO_DISCOUNTS, CompiledModifier
from services.marketplace.ranking import DiscountBook, line_net, ranked

MILLION = Decimal(1_000_000)
AT = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
CUSTOMER_ORG = 7
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING}
FACTS = RequestFacts(AT, CUSTOMER_ORG, 1, 1, 1, 10_000, {}, settled=False)


def _card(card_id: int, offer_id: int, tin: str, tout: str) -> LoadedCard:
    card = RateCard(id=card_id, offer_id=offer_id, name="c", currency="USD")
    rows = [
        RateCardPrice(
            id=card_id * 10 + index,
            rate_card_id=card_id,
            meter=USAGE_METER,
            dimension=dimension,
            amount=Decimal(amount),
            per=MILLION,
            unit="tokens",
            party=PriceParty.CUSTOMER,
            predicate_id=1,
        )
        for index, (dimension, amount) in enumerate(
            (("tokens_in", tin), ("tokens_out", tout)), 1
        )
    ]
    return loaded_card(card, rows, None, PREDICATES)


def _line(
    offer_id: int, listing_id: int, provider_id: int, card: LoadedCard
) -> QuoteLine:
    """What the quote prices for the worked declaration on ``card``."""
    declared = declared_usage(10_000, 2_800, {})
    selection = card.base
    return QuoteLine(
        offer_id=offer_id,
        listing_id=listing_id,
        provider_id=provider_id,
        deployment_id=None,
        predicate=ANYTHING,
        card=card,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
    )


def _contract(
    contract_id: int, *, provider_bps: int = 0, platform_bps: int = 0
) -> Contract:
    return Contract(
        id=contract_id,
        scope=f"test:{contract_id}",
        kind=ContractKind.PLATFORM_DEFAULT,
        take_bps=1500,
        provider_funding_bps=provider_bps,
        platform_funding_bps=platform_bps,
        valid_from=AT,
    )


def _percent_off(modifier_id: int, bps: int) -> CompiledModifier:
    return CompiledModifier(
        modifier_id,
        f"promo-{modifier_id}",
        ModifierKind.PERCENT,
        bps,
        None,
        None,
        None,
        FundedBy.PLATFORM,
        False,
        0,
        None,
    )


A = _line(101, 11, 1, _card(1, 101, "3.00", "15.00"))
B = _line(102, 12, 2, _card(2, 102, "2.80", "14.00"))
QUOTE = Quote((B, A), (), FACTS)
PLAIN = {(1, 11): _contract(1), (2, 12): _contract(2)}


def _exact[T](fn: Callable[[], T]) -> T:
    """``fn()`` with the thread's default decimal context at one digit,
    rounding trapped: any step that reads it raises."""
    with localcontext(Context(prec=1, traps=[Rounded, Inexact, InvalidOperation])):
        return fn()


def _order(quote: Quote) -> list[tuple[int, str]]:
    return [(line.offer_id, str(line.net)) for line in quote.lines]


def main() -> bool:
    check(
        "the lists: A 0.072, B 0.0672",
        A.cost.amount == Decimal("0.072") and B.cost.amount == Decimal("0.0672"),
        f"{A.cost.amount} {B.cost.amount}",
    )
    plain = _exact(lambda: ranked(QUOTE, DiscountBook(PLAIN, {})))
    check(
        "no discounts: each net is its list, B first",
        [(x.offer_id, x.net) for x in plain.lines]
        == [(102, Decimal("0.0672")), (101, Decimal("0.072"))],
        str(_order(plain)),
    )
    promoted = _exact(
        lambda: ranked(QUOTE, DiscountBook(PLAIN, {101: (_percent_off(9, 2000),)}))
    )
    check(
        "a platform −20 % promotion on A: A pays 0.0576 and comes first",
        [(x.offer_id, x.net) for x in promoted.lines]
        == [(101, Decimal("0.0576")), (102, Decimal("0.0672"))],
        str(_order(promoted)),
    )
    rider = {(1, 11): _contract(1), (2, 12): _contract(2, provider_bps=2500)}
    both = _exact(
        lambda: ranked(QUOTE, DiscountBook(rider, {101: (_percent_off(9, 2000),)}))
    )
    check(
        "a rider funding 25 % on B as well: B pays 0.0504 and is first again",
        [(x.offer_id, x.net) for x in both.lines]
        == [(102, Decimal("0.0504")), (101, Decimal("0.0576"))],
        str(_order(both)),
    )
    no_contract = _exact(
        lambda: line_net(
            A, DiscountBook({}, {101: (_percent_off(9, 2000),)}).terms(A, FACTS)
        )
    )
    check(
        "a line no contract holds for is ranked at its list",
        no_contract == Decimal("0.072")
        and _exact(lambda: line_net(A, NO_DISCOUNTS)) == Decimal("0.072"),
        str(no_contract),
    )
    twin = _line(100, 13, 3, _card(3, 100, "3.00", "15.00"))
    tied = ranked(Quote((A, twin), (), FACTS), DiscountBook({}, {}))
    check(
        "equal nets and lists go to the lower offer id",
        [x.offer_id for x in tied.lines] == [100, 101],
        str(_order(tied)),
    )
    discounted_first = ranked(
        Quote((A, twin), (), FACTS),
        DiscountBook({(1, 11): _contract(1, platform_bps=1)}, {}),
    )
    check(
        "a lower net wins over a lower offer id",
        [x.offer_id for x in discounted_first.lines] == [101, 100],
        str(_order(discounted_first)),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
