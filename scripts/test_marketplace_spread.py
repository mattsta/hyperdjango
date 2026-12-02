"""Which marketplace cards can be rated under spread pricing (a contract with no take).

Under spread pricing the provider is owed its own price rows and the platform
keeps ``customer − provider``; a negative spread has no account to absorb it,
so the rater refuses the whole set. ``market.spread_shortfalls`` finds every
sale of a card that would do that BEFORE one is sold — publish refuses a card
whose stated provider prices can never balance, signing refuses a spread
contract over such an offer, and accept refuses to sell one — so the rater's
refusal is a defence the verbs never reach.

Which rows a sale selects is the one matcher's: per party and dimension the
highest-ranked matching override, else the base row. The cases here are the
ones that decide the rule: no provider prices at all; a provider base above
the customer's; a customer-only override (the "completion free when
filtered" override on a card with provider prices — the customer pays 0 while
the provider's base is still owed); the same override priced on both sides
under one predicate, which always balances; and an override the provider's
higher-ranked one outranks. Per metric (a card selling input, content and
reasoning tokens and cached input tokens, each its own price): each is judged on its
own — one the customer pays for with no provider price, and one whose
provider price is above the customer's, are named alone, and a card balanced
on every metric passes and rates balanced under spread pricing.

Run: uv run hyper-test marketplace_spread
"""

# hyper-test: unit

from datetime import UTC, datetime
from decimal import Decimal

from hyperdjango.testkit import check, finish, run_main
from services.marketplace.market import (
    USAGE_METER,
    LoadedCard,
    card_points,
    loaded_card,
    spread_shortfalls,
)
from services.marketplace.models import (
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
from services.marketplace.rating import Parties, SplitTerms, balance, split_usage

MILLION = Decimal(1_000_000)
CUSTOMER, PROVIDER = PriceParty.CUSTOMER, PriceParty.PROVIDER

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
URGENT = compile_predicate(
    Predicate(
        id=3,
        code="urgent",
        phase=PredicatePhase.OUTPUT,
        priority=10,
        attributes={"safety_verdict": ["urgent"]},
    ),
    None,
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING, 2: FILTERED, 3: URGENT}
CARD = RateCard(id=501, offer_id=601, name="c", currency="USD", window_id=None)


def _card(*prices: tuple[PriceParty, str, str, int]) -> LoadedCard:
    """A card of ``(party, metric, per-million-tokens amount, predicate id)``."""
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
            predicate_id=predicate_id,
        )
        for index, (party, dimension, amount, predicate_id) in enumerate(prices, 1)
    ]
    return loaded_card(CARD, rows, None, PREDICATES)


def _base(
    customer: tuple[str, str],
    provider: tuple[str, str] | None,
    output: str = "tokens_out",
    input_metric: str = "tokens_in",
) -> list[tuple[PriceParty, str, str, int]]:
    """A card's base rows under ``any``: ``input_metric`` (every input token,
    or — on a card that prices cache reads apart — the uncached input,
    ``uncached_tokens_in``) and ``output`` (all
    output tokens, or — on a card that prices reasoning apart — the visible
    completion, ``content_tokens_out``), the customer's, and the provider's
    when given."""
    rows = [
        (CUSTOMER, input_metric, customer[0], 1),
        (CUSTOMER, output, customer[1], 1),
    ]
    if provider is not None:
        rows += [
            (PROVIDER, input_metric, provider[0], 1),
            (PROVIDER, output, provider[1], 1),
        ]
    return rows


def test_a_card_with_no_provider_prices_says_nothing_owed() -> None:
    found = spread_shortfalls(card_points(_card(*_base(("1.00", "2.00"), None))))
    check(
        "a card with no provider prices cannot be rated with no take",
        len(found) == 1 and "no provider prices" in found[0],
        str(found),
    )


def test_a_provider_base_above_the_customer_is_found() -> None:
    card = _card(*_base(("1.00", "1.00"), ("2.00", "0.50")))
    found = spread_shortfalls(card_points(card))
    check(
        "the provider owed 2.00 where the customer pays 1.00 is named, and only it",
        len(found) == 1 and found[0].startswith("tokens_in:"),
        str(found),
    )
    lines = split_usage(
        card, SplitTerms(None), {"tokens_in": 1_000, "tokens_out": 1_000}, Parties(1, 2)
    )
    check(
        "and the rater's own lines for it do not balance — the defence the "
        "verbs keep it from reaching",
        not balance(lines).balanced,
        str(balance(lines)),
    )


def test_a_balanced_card_passes() -> None:
    card = _card(*_base(("3.00", "15.00"), ("2.70", "13.50")))
    check(
        "provider prices at or below the customer's always balance",
        spread_shortfalls(card_points(card)) == [],
        str(spread_shortfalls(card_points(card))),
    )


def test_a_customer_only_override_leaves_the_provider_base_owed() -> None:
    card = _card(
        *_base(("1.00", "1.00"), ("0.90", "0.90")),
        (CUSTOMER, "tokens_out", "0", 2),
    )
    found = spread_shortfalls(card_points(card))
    check(
        "a filtered completion free to the customer while the provider's base "
        "is still owed is found",
        len(found) == 1
        and found[0].startswith("tokens_out:")
        and "content-filter" in found[0]
        and "(base)" in found[0],
        str(found),
    )


def test_an_override_priced_on_both_sides_balances() -> None:
    card = _card(
        *_base(("1.00", "1.00"), ("0.90", "0.90")),
        (CUSTOMER, "tokens_out", "0", 2),
        (PROVIDER, "tokens_out", "0", 2),
    )
    check(
        "the same override on both sides under one predicate always balances: "
        "the provider's base is never selected while the customer pays zero",
        spread_shortfalls(card_points(card)) == [],
        str(spread_shortfalls(card_points(card))),
    )


def test_a_higher_ranked_provider_override_is_reached() -> None:
    # Filtered: both sides 0. Urgent (priority 10) raises only the provider's
    # output to 1.50 — above the customer's base AND the filtered zero, and a
    # sale can match both predicates.
    card = _card(
        *_base(("1.00", "1.00"), ("0.90", "0.90")),
        (CUSTOMER, "tokens_out", "0", 2),
        (PROVIDER, "tokens_out", "0", 2),
        (PROVIDER, "tokens_out", "1.50", 3),
    )
    found = spread_shortfalls(card_points(card))
    check(
        "a higher-ranked provider override above the customer's price is found "
        "against every customer row it can be selected with",
        len(found) == 2 and all("urgent" in line for line in found),
        str(found),
    )


def _metric_rows(
    *prices: tuple[PriceParty, str, str],
) -> list[tuple[PriceParty, str, str, int]]:
    """Base rows of catalog metrics ``(party, code, per-million amount)``."""
    return [(party, code, amount, 1) for party, code, amount in prices]


REASONING = "content_tokens_out"
"""A reasoning card prices the visible completion and the reasoning apart —
never ``tokens_out`` (their sum) beside ``reasoning_tokens``."""

UNCACHED = "uncached_tokens_in"
"""A card that prices cache reads prices the uncached input beside them —
never ``tokens_in`` (every input token, cached ones included)."""


def test_a_metric_the_customer_pays_with_no_provider_price_is_found() -> None:
    card = _card(
        *_base(("1.00", "2.00"), ("0.90", "1.80"), REASONING),
        *_metric_rows((CUSTOMER, "reasoning_tokens", "2.00")),
    )
    found = spread_shortfalls(card_points(card))
    check(
        "per metric: reasoning tokens the customer pays for with no provider "
        "price on a card that states provider prices are named, and only they",
        len(found) == 1
        and found[0].startswith("reasoning_tokens:")
        and "no provider price" in found[0],
        str(found),
    )


def test_a_metric_whose_provider_price_is_above_is_found() -> None:
    card = _card(
        *_base(("1.00", "2.00"), ("0.90", "1.80"), REASONING, UNCACHED),
        *_metric_rows(
            (CUSTOMER, "reasoning_tokens", "2.00"),
            (PROVIDER, "reasoning_tokens", "2.50"),
            (CUSTOMER, "cached_tokens_in", "0.25"),
            (PROVIDER, "cached_tokens_in", "0.20"),
        ),
    )
    found = spread_shortfalls(card_points(card))
    check(
        "per metric: a provider reasoning price above the customer's is named; "
        "input, content and cached input tokens, each balanced, are not",
        len(found) == 1 and found[0].startswith("reasoning_tokens:"),
        str(found),
    )
    lines = split_usage(
        card,
        SplitTerms(None),
        {
            "tokens_in": Decimal(1_000),
            "uncached_tokens_in": Decimal(1_000),
            "content_tokens_out": Decimal(1_000),
            "reasoning_tokens": Decimal(1_000),
        },
        Parties(1, 2),
    )
    check(
        "and the rater's lines for such a sale do not balance",
        not balance(lines).balanced,
        str(balance(lines)),
    )


def test_a_card_balanced_on_every_metric_passes() -> None:
    card = _card(
        *_base(("0.55", "2.19"), ("0.50", "2.00"), REASONING, UNCACHED),
        *_metric_rows(
            (CUSTOMER, "reasoning_tokens", "2.19"),
            (PROVIDER, "reasoning_tokens", "2.00"),
            (CUSTOMER, "cached_tokens_in", "0.14"),
            (PROVIDER, "cached_tokens_in", "0.12"),
        ),
    )
    lines = split_usage(
        card,
        SplitTerms(None),
        {
            "tokens_in": Decimal(15_000),
            "uncached_tokens_in": Decimal(10_000),
            "content_tokens_out": Decimal(800),
            "reasoning_tokens": Decimal(2_000),
            "tokens_out": Decimal(2_800),
            "cached_tokens_in": Decimal(5_000),
        },
        Parties(1, 2),
    )
    check(
        "a card balanced on every metric it sells passes, and its spread-priced "
        "set balances",
        spread_shortfalls(card_points(card)) == [] and balance(lines).balanced,
        f"{spread_shortfalls(card_points(card))} {balance(lines)}",
    )


def test_a_matching_override_selection_is_built_once() -> None:
    """A2-27: a card's rows never change, so the selection a set of matching
    overrides makes is built once and read back by identity."""
    card = _card(
        *_base(("1.00", "1.00"), ("0.90", "0.90")),
        (CUSTOMER, "tokens_out", "0", 2),
        (PROVIDER, "tokens_out", "0", 2),
    )
    filtered = RequestFacts(
        datetime(2026, 10, 6, 12, tzinfo=UTC),
        7,
        1,
        1,
        1,
        1_000,
        {"finish_reason": "content_filter"},
        settled=True,
    )
    unfiltered = RequestFacts(
        filtered.at, 7, 1, 1, 1, 1_000, {"finish_reason": "stop"}, settled=True
    )
    first, again = card.select(filtered, 11, 0), card.select(filtered, 11, 0)
    check(
        "the same matching overrides answer the same selection object, and a "
        "sale none matches answers the base",
        first is again
        and first is not card.base
        and card.select(unfiltered, 11, 0) is card.base
        and first.row(CUSTOMER, "tokens_out") is not None
        and first.row(CUSTOMER, "tokens_out").amount == Decimal(0),
        f"{first is again} {len(card.selections)}",
    )


def main() -> bool:
    print("\n── spread pricing: which cards can be rated ──")
    test_a_card_with_no_provider_prices_says_nothing_owed()
    test_a_provider_base_above_the_customer_is_found()
    test_a_balanced_card_passes()
    test_a_customer_only_override_leaves_the_provider_base_owed()
    test_an_override_priced_on_both_sides_balances()
    test_a_higher_ranked_provider_override_is_reached()
    print("\n── per catalog metric ──")
    test_a_metric_the_customer_pays_with_no_provider_price_is_found()
    test_a_metric_whose_provider_price_is_above_is_found()
    test_a_card_balanced_on_every_metric_passes()
    print("\n── a card's selections are built once ──")
    test_a_matching_override_selection_is_built_once()
    return finish()


if __name__ == "__main__":
    run_main(main)
