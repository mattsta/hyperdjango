"""Normalized price metrics from a rollup's exact sums
(services.marketplace.price_metrics) — no database.

# hyper-test: unit

A fixed fixture on a known card (uncached input 0.55, cache reads 0.14,
output 2.19 per million tokens, a 10 % discount on output): one request of
1 000 uncached + 200 cached input tokens and 150 output tokens, 5 000
characters, folded into a cell through the rollup's own ledger contributions
(charges, the discount, the first rating). Proves, exact to the digit:
  - effective and list price per metric (per million tokens), the discount
    a tenth of the output's list price;
  - blended at 3:1 ((3 × 0.55 + 1.971) / 4 = 0.90525) and at the cell's own
    mix (which equals the all-in price per million when the mix is the
    billed one); a component with no traffic takes the caller's fallback and
    is flagged, with none the blend is None;
  - all-in per million, average request cost and its percentiles, size-
    normalized (per million input-equivalent tokens), effective input price
    (cache-aware), cache savings (200 × 0.41 / 1e6), average cache price,
    per 1 000 BILLED characters (None when none are billed);
  - money over billed quantities only: a group holding the attempts' tokens
    and no money prices None everywhere, never 0; tokens reported twice by a
    retry move no price; the money-bearing reads (customer usage, the
    provider page) refuse ``group_by=streamed`` by name;
  - a zero quantity is None, never 0 or infinity; a re-rating that reverses
    everything leaves every price None;
  - every ratio is exact under a default decimal context of ONE digit with
    rounding trapped; display rounds once, half-even;
  (That the money path never imports the price metrics, the rollups or any
    other analytics module is the gate
    tests/test_money_path_does_not_import_analytics.py.)

Peak RSS: about 200 MB (the service's modules imported).
"""

import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.analytics_customer import (  # noqa: E402
    UsageQuery,
    usage_query,
)
from services.marketplace.analytics_provider import (  # noqa: E402
    ProviderQuery,
    provider_query,
)
from services.marketplace.analytics_read import AnalyticsQueryRefused  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
)
from services.marketplace.price_metrics import (  # noqa: E402
    THREE_TO_ONE,
    Blended,
    MixWeights,
    PriceComponent,
    all_in_per_million,
    as_decimal,
    average_cache_price,
    average_request_cost,
    billed_in_dimension,
    billed_input,
    billed_output,
    blended,
    cache_savings,
    effective_input_price,
    effective_price,
    list_price,
    own_mix,
    per_1k_characters,
    price_metrics,
    request_cost_quantiles,
    size_normalized_price,
)
from services.marketplace.rollups import (  # noqa: E402
    FirstRating,
    Measures,
    line_measures,
)

F = Fraction
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def _line(
    metric: str,
    amount: str,
    quantity: str,
    *,
    side: LedgerSide = LedgerSide.DEBIT,
    discount: bool = False,
) -> LedgerEntry:
    return LedgerEntry(
        id=1,
        request_id=1,
        rating_id=1,
        usage_record_id=1,
        rate_card_price_id=1,
        contract_id=1,
        metric_code=metric,
        quantity=Decimal(quantity),
        unit_price=Decimal(0),
        amount=Decimal(amount),
        currency="USD",
        account=LedgerAccount.PROMO_EXPENSE
        if discount
        else LedgerAccount.CUSTOMER_RECEIVABLE,
        side=side,
        role=LineRole.DISCOUNT if discount else LineRole.CHARGE,
        party_org_id=None if discount else 7,
        customer_org_id=7,
        provider_org_id=70,
        period_start=date(2026, 9, 1),
    )


# The request's lines: 1 000 uncached at 0.55/M, 200 cached at 0.14/M, 150
# output listed at 2.19/M less a 10 % platform-funded discount.
CHARGE = "0.00087365"
LINES = (
    (_line("uncached_tokens_in", "0.00055", "1000"), FirstRating(Decimal(CHARGE))),
    (_line("cached_tokens_in", "0.000028", "200"), None),
    (_line("tokens_out", "0.00029565", "150"), None),
    (_line("tokens_out", "0.00003285", "150", discount=True), None),
)


def fixture(*, reversed_too: bool = False) -> Measures:
    m = Measures(input_total=1200, cache_read=200, cache_write=0, out_gen=150)
    m.characters = 5000
    for entry, first in LINES:
        part = line_measures(entry, first)
        assert part is not None
        m.merge(part)
    if reversed_too:
        for entry, _first in LINES:
            back = line_measures(
                _line(
                    entry.metric_code,
                    str(entry.amount),
                    str(entry.quantity),
                    side=LedgerSide.CREDIT,
                    discount=entry.role is LineRole.DISCOUNT,
                ),
                None,
            )
            assert back is not None
            m.merge(back)
    return m


@contextmanager
def one_digit_context() -> Iterator[None]:
    with localcontext(Context(prec=1, traps=[Rounded, Inexact, InvalidOperation])):
        yield


def prices() -> None:
    print("\n── per metric ──")
    m = fixture()
    check(
        "effective price per million tokens: 0.55 uncached, 0.14 cached, 1.971 "
        "output (after the discount)",
        (
            effective_price(m, "uncached_tokens_in"),
            effective_price(m, "cached_tokens_in"),
            effective_price(m, "tokens_out"),
        )
        == (F("0.55"), F("0.14"), F("1.971")),
    )
    check(
        "list price 2.19 for output (the discount let off exactly a tenth of "
        "it), 0.55 for uncached input (no discount)",
        list_price(m, "tokens_out") == F("2.19")
        and effective_price(m, "tokens_out") == F("2.19") * F(9, 10)
        and list_price(m, "uncached_tokens_in")
        == effective_price(m, "uncached_tokens_in")
        == F("0.55"),
    )
    check(
        "a metric with no quantity has no price (None, not 0)",
        effective_price(m, "cache_write_tokens_in") is None
        and list_price(m, "images_out") is None,
    )

    print("\n── blended ──")
    three = blended(m, THREE_TO_ONE)
    check(
        "3:1 blend = (3 × 0.55 + 1 × 1.971) / 4 = 0.90525, nothing estimated",
        three == Blended(F("0.90525"), ()),
        repr(three),
    )
    mine = blended(m, own_mix(m))
    check(
        "own mix (1000 uncached, 200 cached, 0 written, 150 out) = 873.65/1350 "
        "— the all-in price per million, the mix being the billed one",
        mine.price == F("873.65") / 1350 == all_in_per_million(m),
        repr(mine),
    )
    writes = MixWeights(F(1), F(0), F(1), F(0))
    check(
        "a weighted component with no traffic and no fallback: no blend",
        blended(m, writes) == Blended(None),
    )
    check(
        "... with the card's list price as fallback: blended, and flagged",
        blended(m, writes, {PriceComponent.CACHE_WRITE: F("0.6875")})
        == Blended((F("0.55") + F("0.6875")) / 2, (PriceComponent.CACHE_WRITE,)),
    )

    print("\n── per request, per size, cache ──")
    check(
        "average request cost is the whole charge of the one rated request",
        average_request_cost(m) == F(CHARGE),
    )
    q = request_cost_quantiles(m)
    check(
        "its percentiles come from the cost sketch (one request: all equal it)",
        q.count == 1 and q.p50 == q.p99 == F(873_650, 10**9),
        repr(q),
    )
    k = F("2.19") / F("0.55")
    check(
        "size-normalized: the charge per million input-equivalent tokens, "
        "output weighed by list output / list input",
        size_normalized_price(m) == F(CHARGE) / (1200 + k * 150) * 1_000_000,
    )
    check(
        "effective input price: (0.00055 + 0.000028) per 1 200 prompt tokens "
        "= 0.48166… per million",
        effective_input_price(m) == F("578") / 1200,
    )
    check(
        "cache savings: 200 reads × (0.55 − 0.14) per million = 0.000082",
        cache_savings(m) == F("0.000082"),
    )
    check("average cache price 0.14 per million", average_cache_price(m) == F("0.14"))
    check(
        "per 1 000 characters is over BILLED characters: none billed here, so "
        "None (the attempts' 5 000 reported characters are telemetry, not a "
        "denominator)",
        per_1k_characters(m) is None,
    )
    chars = fixture()
    billed_chars = line_measures(_line("characters_in", "0.0004", "4000"), None)
    assert billed_chars is not None
    chars.merge(billed_chars)
    check(
        "... and billed by the character, everything charged per 1 000 of them",
        per_1k_characters(chars) == (F(CHARGE) + F("0.0004")) / 4000 * 1000,
        repr(per_1k_characters(chars)),
    )

    print("\n── money over billed quantities only (A3-4) ──")
    timing_only = Measures(input_total=1200, cache_read=200, out_gen=150)
    timing_only.characters = 5000
    check(
        "a group holding the attempts' tokens and no money (what a streamed "
        "split used to make) prices None everywhere, never 0",
        all(
            price is None
            for price in (
                all_in_per_million(timing_only),
                effective_input_price(timing_only),
                size_normalized_price(timing_only),
                per_1k_characters(timing_only),
                blended(timing_only, own_mix(timing_only)).price,
                average_request_cost(timing_only),
            )
        ),
    )
    retried = fixture()
    retried.input_total *= 2
    retried.out_gen *= 2
    check(
        "a retried attempt's tokens (reported twice, billed once) move no "
        "price: every denominator is the ledger's billed quantity",
        all_in_per_million(retried) == all_in_per_million(fixture())
        and effective_input_price(retried) == effective_input_price(fixture())
        and size_normalized_price(retried) == size_normalized_price(fixture())
        and blended(retried, own_mix(retried)) == blended(m, own_mix(m)),
    )
    check(
        "the billed quantities: 1 200 input (1 000 uncached + 200 cached), 150 "
        "output, 1 350 tokens",
        (billed_input(m), billed_output(m), billed_in_dimension(m, "tokens"))
        == (1200, 150, 1350),
    )

    def refused(
        parse: Callable[[Mapping[str, str], datetime], UsageQuery | ProviderQuery],
    ) -> str:
        try:
            parse({"group_by": "model,streamed"}, NOW)
        except AnalyticsQueryRefused as exc:
            return str(exc)
        return ""

    check(
        "the money-bearing reads refuse group_by=streamed by name (money is the "
        "request's, streaming an attempt's): customer usage and the provider page",
        "'streamed'" in refused(usage_query)
        and "'streamed'" in refused(provider_query),
        f"{refused(usage_query)!r} {refused(provider_query)!r}",
    )

    print("\n── a re-rating that reverses everything ──")
    gone = fixture(reversed_too=True)
    check(
        "every charged amount nets to zero and every per-quantity price is None",
        gone.amount_customer == 0
        and effective_price(gone, "tokens_out") is None
        and blended(gone, THREE_TO_ONE) == Blended(None)
        and cache_savings(gone) is None,
    )

    print("\n── exactness and display ──")
    with one_digit_context():
        everything = price_metrics(fixture(), "USD")
        shown = as_decimal(F("0.90525"), "USD", 4)
        third = as_decimal(F(1, 3), "USD")
    check(
        "every price is exact under a one-digit trapped default context",
        everything.blended_3_1.price == F("0.90525")
        and everything.effective["tokens_out"] == F("1.971")
        and everything.cache_savings == F("0.000082"),
    )
    check(
        "display rounds once, half-even, to the currency's minor units plus "
        "the places asked",
        shown == Decimal("0.905250") and third == Decimal("0.33"),
        f"{shown} {third}",
    )


def main() -> bool:
    prices()
    return finish()


if __name__ == "__main__":
    run_main(main)
