"""The disclosure authority's rules, attacked (services.marketplace.analytics_disclosure).

# hyper-test: unit

Proves, by attempting the subtraction attacks the audit named:
  - **spatial complement**: provider P serves deployment A (6 customers, 500
    requests) and deployment B (1 customer, 12 requests). The provider row
    is built from its published deployments only, so "provider row minus
    deployment A's row" is zero in every count and B's latencies are in no
    published sketch — B's one customer is not recovered;
  - suppressed deployments that TOGETHER pass the threshold join the
    provider row (the difference then describes at least k customers);
    together failing, they stay out (Hypothesis: for any family, the
    provider row less its published deployments is empty or itself passes);
  - **no exact counts**: every disclosed count is a decade band, a
    percentile's count too, rates are at three places — the published JSON
    of a cell holds no integer outside a band;
  - **the customer's market side** is measured on the OTHER customers: with
    one competitor it is withheld whatever the volume; with enough others it
    is shown as bands and rounded rates, so "market − yours" is an interval,
    never the competitor's count;
  - count bands and disclosed rates at their boundaries; k never exceeds the
    saturated organization set (the setting's bound).

Peak RSS: about 200 MB (the service's modules imported).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from hyperdjango.conf import SETTING_DEFINITIONS  # noqa: E402
from hyperdjango.sketch import LATENCY_US, TPS_MILLI, ExpHistogram  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace.analytics_disclosure import (  # noqa: E402
    PUBLIC_K,
    WITHHELD,
    KAnonymity,
    count_band,
    disclose_family,
    disclosed_rate,
    market_side_json,
    performance_json,
    uptime_json,
)
from services.marketplace.models import ORGS_SATURATE  # noqa: E402
from services.marketplace.rollups import Measures  # noqa: E402

K = KAnonymity(k=5, min_requests=100)


def _cell(orgs: range | list[int], requests: int, failed: int, e2e_us: int) -> Measures:
    e2e = ExpHistogram(LATENCY_US)
    ttft = ExpHistogram(LATENCY_US)
    tps = ExpHistogram(TPS_MILLI)
    e2e.add(e2e_us, requests)
    ttft.add(e2e_us // 4, requests)
    tps.add(50_000, requests)
    return Measures(
        attempts=requests,
        requests=requests,
        succeeded=requests - failed,
        failed=failed,
        errors_by_class={"upstream_5xx": failed} if failed else {},
        orgs=sorted(orgs),
        h_e2e=e2e,
        h_ttft=ttft,
        h_tps=tps,
    )


_PERCENTILES = frozenset({"p50", "p90", "p95", "p99"})


def _counts(value: JSONValue, inside_band: bool = False) -> list[int]:
    """Every integer in a JSON document that is neither a band's bound nor
    a percentile — i.e. every exact count it discloses."""
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [] if inside_band else [value]
    if isinstance(value, dict):
        band = set(value) == {"at_least", "below"}
        return [
            n
            for key, v in value.items()
            if key not in _PERCENTILES
            for n in _counts(v, band)
        ]
    if isinstance(value, list):
        return [n for v in value for n in _counts(v)]
    return []


def spatial() -> None:
    print("\n── the spatial complement ──")
    a = _cell(range(1, 7), 500, 5, 900_000)
    b = _cell([42], 12, 3, 9_000_000)
    family = disclose_family({1: a, 2: b}, K)
    check(
        "A (6 customers, 500 requests) is published, B (1 customer) is not",
        family.published == frozenset({1}),
    )
    parent = family.parent
    check(
        "the provider row is A's alone: row − A = 0 in every count",
        (
            parent.requests - a.requests,
            parent.attempts - a.attempts,
            parent.failed - a.failed,
            len(parent.orgs) - len(a.orgs),
        )
        == (0, 0, 0, 0),
        f"{parent.requests} {parent.attempts} {parent.failed} {parent.orgs}",
    )
    check(
        "... and B's latencies are in no published sketch (its 9 s never shows)",
        parent.h_e2e.max == a.h_e2e.max and parent.h_e2e.count == a.h_e2e.count,
    )
    whole = Measures()
    whole.merge(a)
    whole.merge(b)
    check(
        "(the old provider row, the whole merge, would have shown 512 − 500 = "
        "B's 12 requests)",
        whole.requests - a.requests == b.requests == 12,
    )
    c = _cell([50, 51, 52], 60, 0, 800_000)
    d = _cell([53, 54, 55], 60, 0, 800_000)
    joined = disclose_family({1: a, 3: c, 4: d}, K)
    check(
        "two suppressed deployments that together pass k (6 customers, 120 "
        "requests) join the provider row",
        joined.published == frozenset({1})
        and joined.parent.requests == a.requests + 120,
    )
    lone = disclose_family({1: a, 2: b, 5: _cell([60], 40, 0, 700_000)}, K)
    check(
        "two that together fail (2 customers) stay out of it",
        lone.parent.requests == a.requests,
    )


@settings(max_examples=60, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.lists(st.integers(1, 40), min_size=1, max_size=8, unique=True),
            st.integers(1, 400),
        ),
        min_size=1,
        max_size=6,
    )
)
def _family_property(cells: list[tuple[list[int], int]]) -> None:
    children = {i: _cell(orgs, n, 0, 1_000_000) for i, (orgs, n) in enumerate(cells)}
    family = disclose_family(children, K)
    published = Measures()
    remainder = Measures()
    for key, m in children.items():
        (published if key in family.published else remainder).merge(m)
    difference = family.parent.requests - published.requests
    # What subtracting the published deployments from the provider row
    # reveals is either nothing or a remainder that itself passes k.
    assert difference == 0 or (
        difference == remainder.requests and K.publishes(remainder)
    ), (cells, sorted(family.published), difference, remainder.orgs)


def family_property() -> None:
    try:
        _family_property()
        held = True
        detail = ""
    except AssertionError as exc:
        held = False
        detail = str(exc)[:400]
    check(
        "for any family, provider row − published deployments is empty or "
        "itself passes k (Hypothesis)",
        held,
        detail,
    )


def no_exact_counts() -> None:
    print("\n── no exact counts ──")
    m = _cell(range(1, 8), 512, 7, 900_000)
    perf = performance_json(m, K, "72h")
    check(
        "a published block discloses no exact count",
        perf["published"] is True and _counts(perf) == [],
        f"{_counts(perf)} in {perf}",
    )
    check(
        "... its requests are a decade band",
        perf["requests"] == {"at_least": 100, "below": 1000},
    )
    ttft = perf["ttft_us"]
    check(
        "... a percentile's count is a band, the percentile itself shown",
        isinstance(ttft, dict)
        and ttft["count"] == {"at_least": 100, "below": 1000}
        and isinstance(ttft["p50"], int),
    )
    check(
        "... rates to three places (7 / 512 = 0.013671875 shows 0.014)",
        perf["error_rate"] == "0.014",
        f"{perf['error_rate']}",
    )
    check(
        "uptime to three places too",
        uptime_json(m, K, "7d")["uptime"] == "0.986",
    )
    check(
        "below the threshold: the reason and nothing else",
        performance_json(_cell([1, 2], 512, 0, 1), K, "72h") == WITHHELD,
    )


def market_side() -> None:
    print("\n── the customer's market side ──")
    me = 7
    two = _cell([me, 9], 10_000, 20, 900_000)
    check(
        "one competitor beside me: withheld whatever the volume (market − "
        "yours would be that competitor)",
        market_side_json(two, 5_000, me, KAnonymity(2, 3)) == WITHHELD,
    )
    many = _cell([me, *range(20, 26)], 800, 8, 900_000)
    check(
        "six others but their requests (800 − 750 = 50) under the minimum: withheld",
        market_side_json(many, 750, me, K) == WITHHELD,
    )
    shown = market_side_json(many, 100, me, K)
    check(
        "enough others: shown, as bands and rounded rates",
        shown["published"] is True
        and shown["rates"]["requests"] == {"at_least": 100, "below": 1000}
        and shown["rates"]["error_rate"] == "0.010",
        f"{shown}",
    )
    check(
        "... no exact count anywhere: 'market − yours' is an interval, never a number",
        _counts(shown) == [],
        f"{_counts(shown)}",
    )


def bounds() -> None:
    print("\n── bands and bounds ──")
    check(
        "decades: 0 → [0, 1), 1 → [1, 10), 9 → [1, 10), 10 → [10, 100), "
        "999 → [100, 1000), 1000 → [1000, 10000)",
        [count_band(n) for n in (0, 1, 9, 10, 999, 1000)]
        == [
            {"at_least": 0, "below": 1},
            {"at_least": 1, "below": 10},
            {"at_least": 1, "below": 10},
            {"at_least": 10, "below": 100},
            {"at_least": 100, "below": 1000},
            {"at_least": 1000, "below": 10000},
        ],
    )
    check(
        "a rate over nothing is None; one rounds once, half-even",
        disclosed_rate(1, 0) is None
        and disclosed_rate(1, 8) == "0.125"
        and disclosed_rate(1, 16) == "0.062",
    )
    definition = SETTING_DEFINITIONS.get(PUBLIC_K)
    check(
        f"k is bounded by the saturated organization set ({ORGS_SATURATE})",
        definition is not None and definition.max_value == ORGS_SATURATE,
    )
    check(
        "the thresholds key the public cache",
        K.cache_token() == (5, 100)
        and KAnonymity(6, 100).cache_token() != K.cache_token(),
    )


def main() -> bool:
    spatial()
    family_property()
    no_exact_counts()
    market_side()
    bounds()
    return finish()


if __name__ == "__main__":
    run_main(main)
