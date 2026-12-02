"""Funded discounts on the marketplace's rater: who pays for a lower price.

The rater's split with discounts, pure (``rating.split_usage`` over a
stored-shape card and ``promotions.discounts_for``), on the architecture's
worked example: 10,000 prompt tokens and 2,800 completion tokens at 3.00 /
15.00 per million (provider list 2.70 / 13.50), a listing take of 550 bps —
list 0.072 (0.03 + 0.042).

  - fixture 6: a platform-funded −20 % and a provider-funded −20 % charge the
    customer the SAME 0.0576 and owe the provider different amounts — the
    platform's discount is a ``promo_expense`` line (0.0144) and the
    provider is owed the list less the take; the provider's discount is a
    debit on its own payable. Under ``take_base = discounted`` the take is
    5.5 % of 0.0576 (0.003168): provider 0.068832 vs 0.054432; under
    ``take_base = list`` it is 5.5 % of 0.072 (0.00396): provider 0.06804
    (the doc's "provider still owed 0.06804") vs 0.05364. The same numbers
    come from a customer rider's funded terms as from a promotion;
  - the stacking rule: stackable promotions add on the LIST amount, never
    compound; an exclusive one stands alone (the best ranked of several);
    the contract's own funded terms are never removed by an exclusive
    promotion; the discounts are taken in order up to the list amount, so
    the customer pays zero at most and is never credited; a fixed promotion
    is an amount per unit of its one dimension; a promotion's predicate is
    the one matcher's (an output-phase one only on settled facts);
  - spread pricing: the customer paying less than the provider is owed is
    expressible only as a funded discount — a platform-funded 100 % off the
    filtered completion balances with the provider paid its own price and
    ``promo_expense`` absorbing the difference; the same zero stated as a
    customer-only card override still does not;
  - every metric its own line (the seed's reasoning card: input 0.55, the
    visible completion 2.19 and the reasoning 2.19 per million, cached input
    0.14): each metric the card sells is its own rated line — 10,000 in, 800
    content out, 2,000 reasoning and 5,000 cached input owe 0.012332
    (provider 0.0110988 under a 10 % take,
    0.0112 under spread) — and a billable metric it does not sell writes no
    line; a promotion naming no dimension discounts every metric the card
    sells, one naming a metric discounts that line alone, and on a card that
    does not sell it nothing;
  - a Hypothesis property over prices, quantities, takes, bases and stacks:
    every set balances, no amount is negative, and the customer never pays
    above the list amount.

Run: uv run hyper-test marketplace_modifiers
"""

# hyper-test: unit

from datetime import UTC, datetime
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.pricing import PRICING_CONTEXT, total
from hyperdjango.testkit import check, finish, run_main
from services.marketplace.market import USAGE_METER, LoadedCard, loaded_card
from services.marketplace.models import (
    FundedBy,
    LedgerAccount,
    LedgerSide,
    ModifierKind,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
    TakeBase,
)
from services.marketplace.policy import (
    CompiledPredicate,
    RequestFacts,
    canonical_usage,
    compile_predicate,
)
from services.marketplace.promotions import (
    CompiledModifier,
    DiscountTerms,
    ListLine,
    discounts_for,
)
from services.marketplace.rating import (
    Parties,
    SplitLine,
    SplitTerms,
    balance,
    split_usage,
)

MILLION = Decimal(1_000_000)
CUSTOMER, PROVIDER = PriceParty.CUSTOMER, PriceParty.PROVIDER
CUSTOMER_ORG, PROVIDER_ORG = 7, 9
PARTIES = Parties(CUSTOMER_ORG, PROVIDER_ORG)
LISTING = 11
WORKED = {"tokens_in": 10_000, "tokens_out": 2_800}

ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
FILTERED = compile_predicate(
    Predicate(
        id=2,
        code="content-filter",
        phase=PredicatePhase.OUTPUT,
        attributes={"finish_reason": ["content_filter"]},
    ),
    None,
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING, 2: FILTERED}
CARD = RateCard(id=501, offer_id=601, name="c", currency="USD", window_id=None)


def _card(
    customer: tuple[str, str], provider: tuple[str, str] | None = None
) -> LoadedCard:
    """A card's base rows under ``any``, per million: the customer's, and the
    provider's when given."""
    prices = [
        (CUSTOMER, "tokens_in", customer[0]),
        (CUSTOMER, "tokens_out", customer[1]),
    ]
    if provider is not None:
        prices += [
            (PROVIDER, "tokens_in", provider[0]),
            (PROVIDER, "tokens_out", provider[1]),
        ]
    rows = [
        RateCardPrice(
            id=index,
            rate_card_id=CARD.id,
            meter=USAGE_METER,
            dimension=dimension,
            amount=Decimal(amount),
            per=MILLION,
            unit="tokens",
            party=party,
            predicate_id=1,
        )
        for index, (party, dimension, amount) in enumerate(prices, 1)
    ]
    return loaded_card(CARD, rows, None, PREDICATES)


SONNET = _card(("3.00", "15.00"), ("2.70", "13.50"))


def _promo(
    modifier_id: int,
    funded_by: FundedBy,
    *,
    percent_bps: int | None = None,
    amount: str | None = None,
    dimension: str | None = None,
    exclusive: bool = False,
    priority: int = 0,
    predicate: CompiledPredicate | None = None,
) -> CompiledModifier:
    return CompiledModifier(
        modifier_id,
        f"promo-{modifier_id}",
        ModifierKind.PERCENT if percent_bps is not None else ModifierKind.FIXED,
        percent_bps,
        None if amount is None else Decimal(amount),
        None if amount is None else MILLION,
        dimension,
        funded_by,
        exclusive,
        priority,
        predicate,
    )


def _facts(finish_reason: str) -> RequestFacts:
    return RequestFacts(
        datetime(2026, 10, 6, 13, 15, tzinfo=UTC),
        CUSTOMER_ORG,
        1,
        1,
        1,
        10_000,
        {"finish_reason": finish_reason},
        settled=True,
    )


def _terms(
    take_bps: int | None,
    take_base: TakeBase = TakeBase.DISCOUNTED,
    *,
    modifiers: tuple[CompiledModifier, ...] = (),
    provider_bps: int = 0,
    platform_bps: int = 0,
    facts: RequestFacts | None = None,
) -> SplitTerms:
    return SplitTerms(
        take_bps,
        take_base,
        DiscountTerms(provider_bps, platform_bps, modifiers, facts, LISTING),
    )


def _net(lines: list[SplitLine], account: LedgerAccount, normal: LedgerSide) -> Decimal:
    grows = total(x.amount for x in lines if x.account is account and x.side is normal)
    shrinks = total(
        x.amount for x in lines if x.account is account and x.side is not normal
    )
    return PRICING_CONTEXT.subtract(grows, shrinks)


def _books(lines: list[SplitLine]) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(customer owes, provider is owed, platform revenue, promo expense)."""
    return (
        _net(lines, LedgerAccount.CUSTOMER_RECEIVABLE, LedgerSide.DEBIT),
        _net(lines, LedgerAccount.PROVIDER_PAYABLE, LedgerSide.CREDIT),
        _net(lines, LedgerAccount.PLATFORM_REVENUE, LedgerSide.CREDIT),
        _net(lines, LedgerAccount.PROMO_EXPENSE, LedgerSide.DEBIT),
    )


# ── Fixture 6 ────────────────────────────────────────────────────────────────


def test_undiscounted_worked_example() -> None:
    lines = split_usage(SONNET, _terms(550), WORKED, PARTIES)
    check(
        "with no discount the worked example is unchanged: customer 0.072, "
        "provider 0.06804, platform 0.00396, no promo line",
        _books(lines)
        == (Decimal("0.072"), Decimal("0.06804"), Decimal("0.00396"), Decimal(0))
        and balance(lines).balanced,
        str(_books(lines)),
    )


def _fixture_6(take_base: TakeBase) -> tuple[tuple[Decimal, ...], tuple[Decimal, ...]]:
    platform = split_usage(
        SONNET,
        _terms(
            550, take_base, modifiers=(_promo(1, FundedBy.PLATFORM, percent_bps=2000),)
        ),
        WORKED,
        PARTIES,
    )
    provider = split_usage(
        SONNET,
        _terms(
            550, take_base, modifiers=(_promo(2, FundedBy.PROVIDER, percent_bps=2000),)
        ),
        WORKED,
        PARTIES,
    )
    check(
        f"fixture 6 ({take_base.value}): both sets balance to the last digit",
        balance(platform).balanced and balance(provider).balanced,
        f"{balance(platform)} {balance(provider)}",
    )
    return _books(platform), _books(provider)


def test_fixture_6_take_on_discounted() -> None:
    platform, provider = _fixture_6(TakeBase.DISCOUNTED)
    check(
        "platform-funded −20 %: customer 0.0576, provider 0.068832, take "
        "0.003168, promo_expense 0.0144",
        platform
        == (
            Decimal("0.0576"),
            Decimal("0.068832"),
            Decimal("0.003168"),
            Decimal("0.0144"),
        ),
        str(platform),
    )
    check(
        "provider-funded −20 %: the SAME customer charge 0.0576, the provider "
        "owed 0.054432, take 0.003168, no promo_expense",
        provider
        == (Decimal("0.0576"), Decimal("0.054432"), Decimal("0.003168"), Decimal(0)),
        str(provider),
    )


def test_fixture_6_take_on_list() -> None:
    platform, provider = _fixture_6(TakeBase.LIST)
    check(
        "take on list, platform-funded: the provider is still owed 0.06804 "
        "(the doc's number), the platform keeps 0.00396 and expenses 0.0144",
        platform
        == (
            Decimal("0.0576"),
            Decimal("0.06804"),
            Decimal("0.00396"),
            Decimal("0.0144"),
        ),
        str(platform),
    )
    check(
        "take on list, provider-funded: customer 0.0576, provider 0.05364",
        provider
        == (Decimal("0.0576"), Decimal("0.05364"), Decimal("0.00396"), Decimal(0)),
        str(provider),
    )


def test_a_rider_funds_the_same_numbers() -> None:
    by_rider = _books(
        split_usage(
            SONNET, _terms(550, TakeBase.LIST, platform_bps=2000), WORKED, PARTIES
        )
    )
    by_provider_rider = _books(
        split_usage(
            SONNET, _terms(550, TakeBase.LIST, provider_bps=2000), WORKED, PARTIES
        )
    )
    check(
        "a customer rider's funded terms (platform 2000 bps / provider 2000 "
        "bps) give exactly the promotions' numbers",
        by_rider
        == (
            Decimal("0.0576"),
            Decimal("0.06804"),
            Decimal("0.00396"),
            Decimal("0.0144"),
        )
        and by_provider_rider
        == (Decimal("0.0576"), Decimal("0.05364"), Decimal("0.00396"), Decimal(0)),
        f"{by_rider} {by_provider_rider}",
    )


def test_discount_lines_name_their_promotion() -> None:
    lines = split_usage(
        SONNET,
        _terms(550, modifiers=(_promo(41, FundedBy.PLATFORM, percent_bps=2000),)),
        WORKED,
        PARTIES,
    )
    promo = [x for x in lines if x.account is LedgerAccount.PROMO_EXPENSE]
    check(
        "each dimension's platform-funded discount is one promo_expense debit "
        "naming promotion 41 and no party (0.006 + 0.0084)",
        len(promo) == 2
        and all(x.modifier_id == 41 and x.party_org_id is None for x in promo)
        and sorted(x.amount for x in promo) == [Decimal("0.006"), Decimal("0.0084")],
        str(promo),
    )


# ── Stacking ─────────────────────────────────────────────────────────────────

LINE = ListLine("tokens_out", Decimal(2_800), Decimal("0.042"))


def _amounts(*modifiers: CompiledModifier, **funding: int) -> list[Decimal]:
    terms = DiscountTerms(
        funding.get("provider", 0), funding.get("platform", 0), modifiers, None, LISTING
    )
    return [d.amount for d in discounts_for(LINE, terms)]


def test_stackable_promotions_add_on_list() -> None:
    found = _amounts(
        _promo(1, FundedBy.PLATFORM, percent_bps=1000),
        _promo(2, FundedBy.PROVIDER, percent_bps=500),
    )
    check(
        "10 % and 5 % take 0.0042 and 0.0021 of the 0.042 list — added (15 %), "
        "never compounded (which would be 0.0042 + 0.00189)",
        found == [Decimal("0.0042"), Decimal("0.0021")],
        str(found),
    )


def test_an_exclusive_promotion_stands_alone() -> None:
    found = _amounts(
        _promo(1, FundedBy.PLATFORM, percent_bps=1000),
        _promo(2, FundedBy.PLATFORM, percent_bps=3000, exclusive=True),
        _promo(3, FundedBy.PROVIDER, percent_bps=5000, exclusive=True, priority=5),
    )
    check(
        "when exclusive promotions apply, only the best ranked one does "
        "(priority 5's 50 %): the stackable 10 % and the other exclusive drop",
        found == [Decimal("0.021")],
        str(found),
    )
    with_rider = _amounts(
        _promo(2, FundedBy.PLATFORM, percent_bps=3000, exclusive=True), provider=1000
    )
    check(
        "an exclusive promotion never removes the contract's own funded terms: "
        "the rider's 10 % first, then the exclusive 30 %",
        with_rider == [Decimal("0.0042"), Decimal("0.0126")],
        str(with_rider),
    )


def test_discounts_stop_at_the_list_amount() -> None:
    found = _amounts(
        _promo(1, FundedBy.PLATFORM, percent_bps=6000),
        _promo(2, FundedBy.PROVIDER, percent_bps=6000),
    )
    lines = split_usage(
        SONNET,
        _terms(
            550,
            modifiers=(
                _promo(1, FundedBy.PLATFORM, percent_bps=6000),
                _promo(2, FundedBy.PROVIDER, percent_bps=6000),
            ),
        ),
        WORKED,
        PARTIES,
    )
    customer = _books(lines)[0]
    check(
        "60 % + 60 % takes the first 60 % and the remaining 40 % — never past "
        "the list: the customer pays zero and is never credited",
        found == [Decimal("0.0252"), Decimal("0.0168")]
        and customer == Decimal(0)
        and all(x.amount >= 0 for x in lines)
        and balance(lines).balanced,
        f"{found} {customer}",
    )


def test_a_fixed_promotion_is_per_unit_of_its_dimension() -> None:
    fixed = _promo(1, FundedBy.PROVIDER, amount="2.50", dimension="tokens_out")
    lines = split_usage(SONNET, _terms(550, modifiers=(fixed,)), WORKED, PARTIES)
    off = [x for x in lines if x.modifier_id == 1]
    check(
        "2.50 off per million completion tokens: 0.007 on 2,800 tokens, and "
        "nothing on the prompt",
        len(off) == 1
        and off[0].metric_code == "tokens_out"
        and off[0].amount == Decimal("0.007")
        and off[0].account is LedgerAccount.PROVIDER_PAYABLE
        and off[0].side is LedgerSide.DEBIT
        and balance(lines).balanced,
        str(off),
    )


def test_a_promotion_predicate_is_the_matcher() -> None:
    filtered_only = _promo(
        1,
        FundedBy.PLATFORM,
        percent_bps=10_000,
        dimension="tokens_out",
        predicate=FILTERED,
    )
    hit = split_usage(
        SONNET,
        _terms(550, modifiers=(filtered_only,), facts=_facts("content_filter")),
        WORKED,
        PARTIES,
    )
    miss = split_usage(
        SONNET,
        _terms(550, modifiers=(filtered_only,), facts=_facts("stop")),
        WORKED,
        PARTIES,
    )
    unknown = split_usage(
        SONNET, _terms(550, modifiers=(filtered_only,)), WORKED, PARTIES
    )
    check(
        "a promotion under an output predicate applies when the rated facts "
        "match (completion free: customer 0.03) and never otherwise (0.072)",
        _books(hit)[0] == Decimal("0.03")
        and _books(miss)[0] == Decimal("0.072")
        and _books(unknown)[0] == Decimal("0.072"),
        f"{_books(hit)} {_books(miss)} {_books(unknown)}",
    )


# ── Spread pricing ───────────────────────────────────────────────────────────


def test_a_funded_discount_is_the_only_negative_spread() -> None:
    free_when_filtered = _promo(
        1,
        FundedBy.PLATFORM,
        percent_bps=10_000,
        dimension="tokens_out",
        predicate=FILTERED,
    )
    lines = split_usage(
        SONNET,
        _terms(None, modifiers=(free_when_filtered,), facts=_facts("content_filter")),
        WORKED,
        PARTIES,
    )
    check(
        "spread pricing, completion free to the customer as a PLATFORM-funded "
        "promotion: the customer pays 0.03, the provider is owed its own "
        "0.0648, promo_expense 0.042, the platform keeps the list spread "
        "0.0072 — balanced",
        _books(lines)
        == (Decimal("0.03"), Decimal("0.0648"), Decimal("0.0072"), Decimal("0.042"))
        and balance(lines).balanced,
        str(_books(lines)),
    )
    inverted = _card(("1.00", "1.00"), ("2.00", "0.50"))
    refused = split_usage(inverted, _terms(None), WORKED, PARTIES)
    check(
        "a card whose provider list is above the customer's is still unbalanced "
        "without a funded discount (the refusal is kept)",
        not balance(refused).balanced,
        str(balance(refused)),
    )


# ── Every set balances ───────────────────────────────────────────────────────

_PRICE = st.decimals(
    min_value=Decimal(0), max_value=Decimal(100), places=4, allow_nan=False
)


@settings(max_examples=150, deadline=None)
@given(
    customer=st.tuples(_PRICE, _PRICE),
    provider_share=st.tuples(
        st.integers(min_value=0, max_value=100), st.integers(min_value=0, max_value=100)
    ),
    tokens=st.tuples(
        st.integers(min_value=0, max_value=2_000_000),
        st.integers(min_value=0, max_value=2_000_000),
    ),
    take=st.one_of(st.none(), st.integers(min_value=0, max_value=10_000)),
    take_base=st.sampled_from(list(TakeBase)),
    funding=st.tuples(
        st.integers(min_value=0, max_value=5_000),
        st.integers(min_value=0, max_value=5_000),
    ),
    promos=st.lists(
        st.tuples(
            st.sampled_from(list(FundedBy)),
            st.integers(min_value=1, max_value=10_000),
            st.booleans(),
            st.integers(min_value=-3, max_value=3),
        ),
        max_size=4,
    ),
)
def prop_every_discounted_set_balances(
    customer: tuple[Decimal, Decimal],
    provider_share: tuple[int, int],
    tokens: tuple[int, int],
    take: int | None,
    take_base: TakeBase,
    funding: tuple[int, int],
    promos: list[tuple[FundedBy, int, bool, int]],
) -> None:
    # The provider's list is a share of the customer's, so no card inverts.
    provider = tuple(
        str(
            PRICING_CONTEXT.divide(
                PRICING_CONTEXT.multiply(c, Decimal(s)), Decimal(100)
            )
        )
        for c, s in zip(customer, provider_share, strict=True)
    )
    card = _card((str(customer[0]), str(customer[1])), (provider[0], provider[1]))
    modifiers = tuple(
        _promo(i, funder, percent_bps=bps, exclusive=exclusive, priority=priority)
        for i, (funder, bps, exclusive, priority) in enumerate(promos, 1)
    )
    lines = split_usage(
        card,
        _terms(
            take,
            take_base,
            modifiers=modifiers,
            provider_bps=funding[0],
            platform_bps=funding[1],
        ),
        {"tokens_in": tokens[0], "tokens_out": tokens[1]},
        PARTIES,
    )
    listed = split_usage(
        card, _terms(take), {"tokens_in": tokens[0], "tokens_out": tokens[1]}, PARTIES
    )
    owes, _, _, _ = _books(lines)
    assert balance(lines).balanced, (balance(lines), lines)
    assert all(x.amount >= 0 for x in lines), lines
    assert owes <= _books(listed)[0], (owes, _books(listed))


# ── Catalog metrics beyond the token pair ────────────────────────────────────

REASONER_CARD = RateCard(id=502, offer_id=602, name="r", currency="USD", window_id=None)


def _reasoner() -> LoadedCard:
    """The seed's reasoning card: uncached input 0.55, the visible completion 2.19,
    the reasoning 2.19 and cached input 0.14 per million (provider list 0.50,
    2.00, 2.00, 0.12) — four metrics, output priced by its parts."""
    prices = [
        (CUSTOMER, USAGE_METER, "uncached_tokens_in", "0.55"),
        (CUSTOMER, USAGE_METER, "content_tokens_out", "2.19"),
        (PROVIDER, USAGE_METER, "uncached_tokens_in", "0.50"),
        (PROVIDER, USAGE_METER, "content_tokens_out", "2.00"),
        (CUSTOMER, USAGE_METER, "reasoning_tokens", "2.19"),
        (PROVIDER, USAGE_METER, "reasoning_tokens", "2.00"),
        (CUSTOMER, USAGE_METER, "cached_tokens_in", "0.14"),
        (PROVIDER, USAGE_METER, "cached_tokens_in", "0.12"),
    ]
    rows = [
        RateCardPrice(
            id=100 + index,
            rate_card_id=REASONER_CARD.id,
            meter=meter,
            dimension=dimension,
            amount=Decimal(amount),
            per=MILLION,
            unit="tokens",
            party=party,
            predicate_id=1,
        )
        for index, (party, meter, dimension, amount) in enumerate(prices, 1)
    ]
    return loaded_card(REASONER_CARD, rows, None, PREDICATES)


REASONER = _reasoner()
REASONED = canonical_usage(
    {
        # Every input token, 5,000 of them cached: the 10,000 uncached are
        # derived, and priced at the uncached input price.
        "tokens_in": Decimal(15_000),
        "content_tokens_out": Decimal(800),
        "reasoning_tokens": Decimal(2_000),
        "cached_tokens_in": Decimal(5_000),
        # Billable in the catalog, and not sold on this card: no line.
        "tool_calls": Decimal(3),
    }
)
"""The usage as the rater prices it: stated and implied quantities."""


def _by_metric(lines: list[SplitLine], account: LedgerAccount) -> dict[str, Decimal]:
    found: dict[str, Decimal] = {}
    for line in lines:
        if line.account is account and line.side is LedgerSide.DEBIT:
            found[line.metric_code] = line.amount
    return found


def test_catalog_metrics_rate_exactly() -> None:
    lines = split_usage(REASONER, _terms(1000), REASONED, PARTIES)
    check(
        "a card selling reasoning and cache reads rates each on its own line: "
        "0.0055 in, 0.001752 out, 0.00438 reasoning, 0.0007 cache reads — the "
        "customer owes 0.012332, the provider 0.0110988, the take 0.0012332",
        _by_metric(lines, LedgerAccount.CUSTOMER_RECEIVABLE)
        == {
            "uncached_tokens_in": Decimal("0.0055"),
            "content_tokens_out": Decimal("0.001752"),
            "reasoning_tokens": Decimal("0.00438"),
            "cached_tokens_in": Decimal("0.0007"),
        }
        and _books(lines)
        == (
            Decimal("0.012332"),
            Decimal("0.0110988"),
            Decimal("0.0012332"),
            Decimal(0),
        )
        and balance(lines).balanced,
        f"{_by_metric(lines, LedgerAccount.CUSTOMER_RECEIVABLE)} {_books(lines)}",
    )
    check(
        "a billable metric the card does not sell (tool_calls) writes no line: "
        "it is not in the card's priced set",
        "tool_calls" not in {x.metric_code for x in lines}
        and REASONER.priced
        == frozenset(
            {
                "uncached_tokens_in",
                "content_tokens_out",
                "reasoning_tokens",
                "cached_tokens_in",
            }
        ),
        str(sorted(REASONER.priced)),
    )
    spread = split_usage(REASONER, _terms(None), REASONED, PARTIES)
    check(
        "under spread pricing each catalog metric pays the provider its own "
        "list: 0.005 + 0.0016 + 0.004 + 0.0006 = 0.0112, the platform keeps "
        "0.001132",
        _books(spread)[1:3] == (Decimal("0.0112"), Decimal("0.001132"))
        and balance(spread).balanced,
        str(_books(spread)),
    )


def test_a_promotion_naming_no_dimension_discounts_every_metric() -> None:
    lines = split_usage(
        REASONER,
        _terms(1000, modifiers=(_promo(1, FundedBy.PLATFORM, percent_bps=1000),)),
        REASONED,
        PARTIES,
    )
    check(
        "a platform −10 % naming no dimension takes 10 % off each of the four "
        "lines the card sells: promo_expense 0.0012332, the customer owes "
        "0.0110988, the provider is still owed list less take",
        _by_metric(lines, LedgerAccount.PROMO_EXPENSE)
        == {
            "uncached_tokens_in": Decimal("0.00055"),
            "content_tokens_out": Decimal("0.0001752"),
            "reasoning_tokens": Decimal("0.000438"),
            "cached_tokens_in": Decimal("0.00007"),
        }
        and _books(lines)[0] == Decimal("0.0110988")
        and _books(lines)[3] == Decimal("0.0012332")
        and balance(lines).balanced,
        f"{_by_metric(lines, LedgerAccount.PROMO_EXPENSE)} {_books(lines)}",
    )


def test_a_promotion_naming_a_metric_discounts_it_alone() -> None:
    lines = split_usage(
        REASONER,
        _terms(
            1000,
            modifiers=(
                _promo(
                    2,
                    FundedBy.PROVIDER,
                    percent_bps=5000,
                    dimension="reasoning_tokens",
                ),
                _promo(
                    3, FundedBy.PLATFORM, amount="0.07", dimension="cached_tokens_in"
                ),
            ),
        ),
        REASONED,
        PARTIES,
    )
    discounts = {
        (x.metric_code, x.account): x.amount
        for x in lines
        if x.side is LedgerSide.DEBIT
        and x.account is not LedgerAccount.CUSTOMER_RECEIVABLE
    }
    check(
        "a provider −50 % on reasoning_tokens discounts that line alone "
        "(0.00219 off the provider's payable) and a platform 0.07 per million "
        "off cache reads takes 0.00035 there; tokens are not discounted",
        discounts
        == {
            ("reasoning_tokens", LedgerAccount.PROVIDER_PAYABLE): Decimal("0.00219"),
            ("cached_tokens_in", LedgerAccount.PROMO_EXPENSE): Decimal("0.00035"),
        }
        and _books(lines)[0] == Decimal("0.009792")
        and balance(lines).balanced,
        f"{discounts} {_books(lines)}",
    )
    none = split_usage(
        SONNET,
        _terms(
            550,
            modifiers=(
                _promo(
                    4, FundedBy.PLATFORM, percent_bps=5000, dimension="reasoning_tokens"
                ),
            ),
        ),
        {**WORKED, "reasoning_tokens": 2_000},
        PARTIES,
    )
    check(
        "the same promotion on a card that does not sell reasoning discounts "
        "nothing: there is no list amount to take it from",
        _books(none)
        == (Decimal("0.072"), Decimal("0.06804"), Decimal("0.00396"), Decimal(0)),
        str(_books(none)),
    )


def test_every_discounted_set_balances() -> None:
    prop_every_discounted_set_balances()
    check(
        "150 random cards, quantities, takes, take bases, funded terms and "
        "promotion stacks: every set balances, no amount is negative, the "
        "customer never pays above list",
        True,
    )


def main() -> bool:
    print("\n── fixture 6: platform- vs provider-funded −20 % ──")
    test_undiscounted_worked_example()
    test_fixture_6_take_on_discounted()
    test_fixture_6_take_on_list()
    test_a_rider_funds_the_same_numbers()
    test_discount_lines_name_their_promotion()
    print("\n── stacking ──")
    test_stackable_promotions_add_on_list()
    test_an_exclusive_promotion_stands_alone()
    test_discounts_stop_at_the_list_amount()
    test_a_fixed_promotion_is_per_unit_of_its_dimension()
    test_a_promotion_predicate_is_the_matcher()
    print("\n── spread pricing ──")
    test_a_funded_discount_is_the_only_negative_spread()
    print("\n── catalog metrics beyond the token pair ──")
    test_catalog_metrics_rate_exactly()
    test_a_promotion_naming_no_dimension_discounts_every_metric()
    test_a_promotion_naming_a_metric_discounts_it_alone()
    print("\n── every set balances ──")
    test_every_discounted_set_balances()
    return finish()


if __name__ == "__main__":
    run_main(main)
