"""The candidate pipeline and the perf board, pure
(``services.marketplace.candidates``, ``services.marketplace.perf_board``).

  - **stages 1–3 partition the rows** (Hypothesis): for random index rows
    (masks, providers, deployments, context limits) and random compiled
    policies, every row is kept or excluded exactly once; a kept row passes a
    reference evaluator written from the spec, an excluded one fails it at
    the stage and for the reason the reference names; after the price stage
    and the sort, no excluded offer is a candidate — the pipeline never
    admits an excluded candidate;
  - **narrowing only shrinks** (Hypothesis): a policy narrowed by more
    required or forbidden bits, another one-of group, a smaller provider
    allow list, more ignored providers, a larger context — keeps a subset of
    what the wider one keeps;
  - **the sort is deterministic** (Hypothesis): under a fixed seed every
    sort mode ranks the same lines the same way twice and whatever order
    they arrive in; with no seed the default sort is the price order;
  - **sort modes, exact**: price, latency, throughput and balanced over a
    seeded board; a policy's ``order`` first; a deployment below a preferred
    threshold demoted behind the passing ones, an open circuit behind
    everything; a half-open circuit lets about one selection in ten
    through; a stale board sorts latency and throughput by price and demotes
    nothing; the default inverse-square draw puts a candidate at half the
    price first about four times in five;
  - **the board**: percentiles and error rate from minute cells; the circuit
    opens on a 50 % error rate over 20 attempts in two minutes or on five
    connect / 5xx failures with no success in the last minute — only when the
    failing cells hold at least two customer organizations (one customer's
    provoked failures never open a rival's circuit) — is half-open 30 s
    after the newest failing cell ends, and closed otherwise; each
    deployment's percentile audience decided by the disclosure authority; a
    thread's copy is taken again when a new board is published;
  - **withheld percentiles route as unknown** (the bisection attack): a
    customer the board may not show a deployment's percentiles to gets the
    same route, the same ``demoted`` flags and the same explain columns for
    every threshold and every sort whatever those percentiles are — fifty
    bisection steps on ``preferred_max_latency`` learn nothing — while a
    published deployment's p50 is recovered by the same steps (the control);
  - **order without fallbacks**: ``order`` with ``allow_fallbacks: false``
    keeps only the ordered providers (``not_in_order``, naming ``order``);
    with fallbacks, the rest follow;
  - **price caps**: per canonical unit, exact at the boundary, and per
    request;
  - **the fields responsible**: an attribute exclusion names the policy
    fields its bits come from, a deployment that declared nothing every
    attribute field the policy states.

Run: uv run hyper-test marketplace_route_candidates

Peak RSS: small (pure; Hypothesis ≤ 400 examples a property, ≤ 40 rows each).
"""

# hyper-test: unit

import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.sketch import LATENCY_US, TPS_MILLI, ExpHistogram
from hyperdjango.testkit import check, finish, run_main
from services.marketplace.analytics_disclosure import (
    EVERYONE,
    NOBODY,
    KAnonymity,
    PercentileAudience,
)
from services.marketplace.attribute_bits import (
    AttributeRegistry,
    build_registry,
    fixed_codes,
    group_code,
    region_code,
)
from services.marketplace.candidates import (
    Exclusion,
    Ranked,
    Stage,
    price_screen,
    rank,
    responsible_fields,
    screen,
    seed_of,
)
from services.marketplace.market import (
    USAGE_METER,
    LoadedCard,
    QuoteLine,
    declared_usage,
    loaded_card,
    usage_rows,
)
from services.marketplace.models import (
    AttributeBit,
    Continent,
    Grain,
    PerfRollup,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
    Region,
    RegionGroup,
    RollupBucket,
)
from services.marketplace.perf_board import (
    BoardSource,
    Circuit,
    PerfSummary,
    build_board,
    perf_front,
    publish_board,
)
from services.marketplace.policy import CompiledPredicate, compile_predicate
from services.marketplace.route_explain import performance_of
from services.marketplace.routing import (
    BalancedWeights,
    CompiledRoutingPolicy,
    ExclusionReason,
    LayerScope,
    PeerRule,
    PercentileBound,
    Pin,
    PinKind,
    PolicyLayer,
    SortBy,
    SortSpec,
    combine,
    compile_policy,
    parse_policy,
)

MILLION = Decimal(1_000_000)
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING}
NOW = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
BITS = 12
READER = 5
"""The customer every ranking in this file is for."""
K = KAnonymity(3, 10)


# ── Fixtures ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Row:
    """An index row as stages 1–3 read it."""

    offer_id: int
    listing_id: int
    provider_id: int
    deployment_id: int | None
    context_limit: int | None


BASE = CompiledRoutingPolicy(
    require_all=0,
    forbid_any=0,
    one_of=(),
    provider_only=None,
    provider_ignore=frozenset(),
    pin=None,
    max_unit=(),
    max_request=None,
    min_context=0,
    demote_tps=None,
    demote_ttft=None,
    sort=None,
    order=(),
    allow_fallbacks=True,
    required_params=0,
    peers=PeerRule(),
    generation_key="test",
)
"""A compiled policy that asks nothing (tests narrow it with ``replace``)."""


def _card(card_id: int, tin: str, tout: str) -> LoadedCard:
    card = RateCard(id=card_id, offer_id=card_id, name="c", currency="USD")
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


def line(
    offer_id: int,
    provider_id: int,
    tin: str,
    tout: str = "0",
    deployment_id: int | None = None,
) -> QuoteLine:
    """What one offer charges for 1,000,000 input tokens (and no output)."""
    card = _card(offer_id, tin, tout)
    declared = declared_usage(1_000_000, 0, {})
    selection = card.base
    return QuoteLine(
        offer_id=offer_id,
        listing_id=offer_id,
        provider_id=provider_id,
        deployment_id=offer_id if deployment_id is None else deployment_id,
        predicate=ANYTHING,
        card=card,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
    )


def summary(
    ttft_ms: int | None = None,
    tps: int | None = None,
    circuit: Circuit = Circuit.CLOSED,
    audience: PercentileAudience = EVERYONE,
) -> PerfSummary:
    ttft = None if ttft_ms is None else ttft_ms * 1000
    rate = None if tps is None else tps * 1000
    return PerfSummary(
        (ttft, ttft, ttft, ttft), (rate, rate, rate, rate), 100, 0.0, circuit, audience
    )


def seed_board(entries: dict[int, PerfSummary], *, stale: bool = False) -> None:
    publish_board(
        BoardSource(NOW, tuple(sorted(entries.items()))),
        built_monotonic=monotonic() - (1000.0 if stale else 0.0),
    )


def ranked_ids(
    lines: list[QuoteLine], compiled: CompiledRoutingPolicy, seed: int | None = None
) -> list[int]:
    return [
        c.line.offer_id
        for c in rank(lines, compiled, perf_front(), seed, READER).candidates
    ]


# ── The reference ────────────────────────────────────────────────────────────


def reference(
    compiled: CompiledRoutingPolicy, row: Row, mask: int, needed: int
) -> tuple[Stage, ExclusionReason] | None:
    """Stages 1–3 as the spec states them, written over the fields."""
    for bit in range(BITS):
        if compiled.require_all >> bit & 1 and not mask >> bit & 1:
            declared = compiled.declared_bit
            if declared and not mask & declared:
                return Stage.MASK, ExclusionReason.ATTRIBUTES_UNKNOWN
            return Stage.MASK, ExclusionReason.ATTRIBUTES_MISSING
    if any(compiled.forbid_any >> b & 1 and mask >> b & 1 for b in range(BITS)):
        return Stage.MASK, ExclusionReason.ATTRIBUTES_FORBIDDEN
    for group in compiled.one_of:
        if not any(group >> b & 1 and mask >> b & 1 for b in range(BITS)):
            return Stage.MASK, ExclusionReason.NOT_IN_ALLOWED_SET
    if (
        compiled.provider_only is not None
        and row.provider_id not in compiled.provider_only
    ):
        return Stage.PROVIDER, ExclusionReason.PROVIDER_NOT_ALLOWED
    if row.provider_id in compiled.provider_ignore:
        return Stage.PROVIDER, ExclusionReason.PROVIDER_IGNORED
    if (
        compiled.order
        and not compiled.allow_fallbacks
        and row.provider_id not in compiled.order
    ):
        return Stage.PROVIDER, ExclusionReason.NOT_IN_ORDER
    pin = compiled.pin
    if pin is not None:
        held = {
            PinKind.PROVIDER: row.provider_id,
            PinKind.OFFER: row.offer_id,
            PinKind.DEPLOYMENT: row.deployment_id,
        }[pin.kind]
        if held != pin.id:
            return Stage.PROVIDER, ExclusionReason.PIN_MISMATCH
    wanted = max(compiled.min_context, needed)
    if row.context_limit is not None and row.context_limit < wanted:
        return Stage.CONTEXT, ExclusionReason.CONTEXT_TOO_SMALL
    return None


masks_st = st.integers(min_value=0, max_value=(1 << BITS) - 1)
providers_st = st.integers(min_value=1, max_value=5)


@st.composite
def rows_st(draw: st.DrawFn) -> tuple[list[Row], dict[int, int]]:
    n = draw(st.integers(min_value=0, max_value=40))
    rows: list[Row] = []
    masks: dict[int, int] = {}
    for i in range(n):
        offer_id = 100 + i
        rows.append(
            Row(
                offer_id,
                offer_id,
                draw(providers_st),
                draw(st.one_of(st.none(), st.integers(min_value=1, max_value=8))),
                draw(st.one_of(st.none(), st.integers(min_value=1, max_value=4096))),
            )
        )
        masks[offer_id] = draw(masks_st)
    return rows, masks


@st.composite
def policies_st(draw: st.DrawFn) -> CompiledRoutingPolicy:
    sparse = st.integers(min_value=0, max_value=(1 << BITS) - 1).map(
        lambda m: m & (m >> 1) & (m >> 2)
    )
    only = draw(st.one_of(st.none(), st.frozensets(providers_st, max_size=5)))
    pin = draw(
        st.one_of(
            st.none(),
            st.builds(Pin, st.sampled_from(list(PinKind)), st.integers(1, 8)),
        )
    )
    declared = draw(st.sampled_from((0, 1)))
    require = draw(sparse)
    return replace(
        BASE,
        require_all=require | declared,
        forbid_any=draw(sparse) & ~(require | declared),
        one_of=tuple(draw(st.lists(masks_st.filter(bool), max_size=2))),
        provider_only=only,
        provider_ignore=draw(st.frozensets(providers_st, max_size=2)),
        pin=pin,
        min_context=draw(st.integers(min_value=0, max_value=4096)),
        order=tuple(draw(st.lists(providers_st, max_size=3, unique=True))),
        allow_fallbacks=draw(st.booleans()),
        declared_bit=declared,
    )


# ── Properties ───────────────────────────────────────────────────────────────


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    fleet=rows_st(),
    compiled=policies_st(),
    needed=st.integers(min_value=0, max_value=4096),
    cap=st.one_of(st.none(), st.integers(min_value=0, max_value=6)),
    seed=st.integers(min_value=0, max_value=2**64 - 1),
)
def property_pipeline_never_admits_an_excluded_candidate(
    fleet: tuple[list[Row], dict[int, int]],
    compiled: CompiledRoutingPolicy,
    needed: int,
    cap: int | None,
    seed: int,
) -> None:
    rows, masks = fleet
    kept, excluded = screen(rows, masks, compiled, needed)
    seen = [r.offer_id for r in kept] + [e.offer_id for e in excluded]
    assert sorted(seen) == sorted(r.offer_id for r in rows), "not a partition"
    by_id = {r.offer_id: r for r in rows}
    for r in kept:
        assert reference(compiled, r, masks[r.offer_id], needed) is None, r
    for e in excluded:
        expected = reference(compiled, by_id[e.offer_id], masks[e.offer_id], needed)
        assert expected == (e.stage, e.reason), (e.offer_id, expected, e.reason)
    capped = replace(compiled, max_request=None if cap is None else Decimal(cap))
    lines = [line(r.offer_id, r.provider_id, str(1 + r.offer_id % 7)) for r in kept]
    survivors, priced_out = price_screen(lines, capped)
    ranked = rank(survivors, capped, perf_front(), seed, READER)
    out = {e.offer_id for e in excluded} | {e.offer_id for e in priced_out}
    chosen = {c.line.offer_id for c in ranked.candidates}
    assert not chosen & out, chosen & out
    assert chosen == {x.offer_id for x in survivors}
    for x in survivors:
        assert cap is None or x.price <= cap


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    fleet=rows_st(),
    wide=policies_st(),
    more_require=masks_st,
    more_forbid=masks_st,
    group=masks_st.filter(bool),
    drop=st.frozensets(providers_st, max_size=3),
    ignore=st.frozensets(providers_st, max_size=2),
    more_context=st.integers(min_value=0, max_value=2048),
    needed=st.integers(min_value=0, max_value=4096),
)
def property_narrowing_only_shrinks(
    fleet: tuple[list[Row], dict[int, int]],
    wide: CompiledRoutingPolicy,
    more_require: int,
    more_forbid: int,
    group: int,
    drop: frozenset[int],
    ignore: frozenset[int],
    more_context: int,
    needed: int,
) -> None:
    rows, masks = fleet
    only = frozenset(range(1, 6)) if wide.provider_only is None else wide.provider_only
    narrow = replace(
        wide,
        require_all=wide.require_all | more_require,
        forbid_any=wide.forbid_any | more_forbid,
        one_of=(*wide.one_of, group),
        provider_only=only - drop,
        provider_ignore=wide.provider_ignore | ignore,
        min_context=wide.min_context + more_context,
        allow_fallbacks=False if wide.order else wide.allow_fallbacks,
    )
    kept_wide = {r.offer_id for r in screen(rows, masks, wide, needed)[0]}
    kept_narrow = {r.offer_id for r in screen(rows, masks, narrow, needed)[0]}
    assert kept_narrow <= kept_wide, kept_narrow - kept_wide


SORTS = (None, *SortBy)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    prices=st.lists(st.integers(min_value=1, max_value=20), min_size=1, max_size=12),
    perf=st.lists(
        st.tuples(
            st.one_of(st.none(), st.integers(min_value=50, max_value=5000)),
            st.one_of(st.none(), st.integers(min_value=1, max_value=500)),
            st.sampled_from(list(Circuit)),
        ),
        min_size=12,
        max_size=12,
    ),
    by=st.sampled_from(SORTS),
    order=st.lists(providers_st, max_size=3, unique=True),
    seed=st.integers(min_value=0, max_value=2**64 - 1),
    shuffle=st.randoms(use_true_random=False),
)
def property_sort_is_deterministic(
    prices: list[int],
    perf: list[tuple[int | None, int | None, Circuit]],
    by: SortBy | None,
    order: list[int],
    seed: int,
    shuffle: random.Random,
) -> None:
    lines = [line(200 + i, 1 + i % 5, str(p)) for i, p in enumerate(prices)]
    seed_board(
        {
            200 + i: summary(ttft, tps, circuit)
            for i, (ttft, tps, circuit) in enumerate(perf[: len(prices)])
        }
    )
    compiled = replace(
        BASE, sort=None if by is None else SortSpec(by), order=tuple(order)
    )
    first = ranked_ids(lines, compiled, seed)
    again = ranked_ids(lines, compiled, seed)
    mixed = list(lines)
    shuffle.shuffle(mixed)
    assert first == again == ranked_ids(mixed, compiled, seed), (first, again)
    assert sorted(first) == sorted(x.offer_id for x in lines)
    if by is None and not order:
        seed_board({})
        plain = ranked_ids(lines, compiled, None)
        assert plain == [
            x.offer_id for x in sorted(lines, key=lambda x: (x.price, x.offer_id))
        ]


def test_properties() -> None:
    # Each property asserts on every example it draws, so reaching its check
    # is the property holding. How MANY examples Hypothesis drew is not
    # asserted: every example takes the one path, so a count protected
    # nothing but the draw — and a floor over random draws fails by chance.
    property_pipeline_never_admits_an_excluded_candidate()
    check(
        "stages 1–3 partition the rows as the reference does, and no excluded "
        "offer is a candidate",
        True,
    )
    property_narrowing_only_shrinks()
    check("a narrower policy keeps a subset of what the wider one keeps", True)
    property_sort_is_deterministic()
    check(
        "every sort is the same under a fixed seed, whatever the input order",
        True,
    )


# ── Sort modes, exact ────────────────────────────────────────────────────────


def test_sort_modes() -> None:
    # A: cheapest, slow and low throughput; B: dearer, fastest; C: dearest,
    # highest throughput; D: no measurement at all.
    a = line(1, 1, "1.00")
    b = line(2, 2, "2.00")
    c = line(3, 3, "3.00")
    d = line(4, 4, "1.50")
    lines = [c, a, d, b]
    seed_board(
        {
            1: summary(ttft_ms=900, tps=20),
            2: summary(ttft_ms=100, tps=60),
            3: summary(ttft_ms=400, tps=200),
        }
    )
    check(
        "price: cheapest first",
        ranked_ids(lines, replace(BASE, sort=SortSpec(SortBy.PRICE))) == [1, 4, 2, 3],
    )
    check(
        "latency: lowest time to first token first, unmeasured last",
        ranked_ids(lines, replace(BASE, sort=SortSpec(SortBy.LATENCY))) == [2, 3, 1, 4],
    )
    check(
        "throughput: highest first, unmeasured last",
        ranked_ids(lines, replace(BASE, sort=SortSpec(SortBy.THROUGHPUT)))
        == [3, 2, 1, 4],
    )
    # Balanced, price-only weights: the price order.
    check(
        "balanced with all weight on price is the price order",
        ranked_ids(
            lines,
            replace(
                BASE, sort=SortSpec(SortBy.BALANCED, weights=BalancedWeights(1, 0, 0))
            ),
        )
        == [1, 4, 2, 3],
    )
    # Default weights: pct price a 0 b 2/3 c 1 d 1/3; ttft b 0 c .5 a 1 d 1;
    # 1/tps c 0 b .5 a 1 d 1 → a .5·0+.25+.25=.5; b .333+0+.125=.458;
    # c .5+.125+0=.625; d .167+.25+.25=.667.
    check(
        "balanced (0.5 / 0.25 / 0.25): the weighted rank percentiles",
        ranked_ids(lines, replace(BASE, sort=SortSpec(SortBy.BALANCED)))
        == [2, 1, 3, 4],
    )
    check(
        "a policy's order first, the rest by its sort",
        ranked_ids(lines, replace(BASE, sort=SortSpec(SortBy.PRICE), order=(3, 2)))
        == [3, 2, 1, 4],
    )


def test_demotion_and_health() -> None:
    a = line(1, 1, "1.00")
    b = line(2, 2, "2.00")
    c = line(3, 3, "3.00")
    lines = [a, b, c]
    seed_board(
        {
            1: summary(ttft_ms=2500, tps=10),
            2: summary(ttft_ms=200, tps=80, circuit=Circuit.OPEN),
            3: summary(ttft_ms=300, tps=90),
        }
    )
    by_price = SortSpec(SortBy.PRICE)
    route = rank(
        lines,
        replace(BASE, sort=by_price, demote_ttft=PercentileBound(p50=1.0)),
        perf_front(),
        None,
        READER,
    )
    check(
        "below a preferred threshold: demoted behind the passing, an open "
        "circuit behind everything",
        [x.line.offer_id for x in route.candidates] == [3, 1, 2]
        and [x.level for x in route.candidates] == [0, 1, 2]
        and route.demoted == 2,
        str([(x.line.offer_id, x.level) for x in route.candidates]),
    )
    route = rank(
        lines,
        replace(BASE, sort=by_price, demote_tps=PercentileBound(p50=50.0)),
        perf_front(),
        None,
        READER,
    )
    check(
        "a minimum throughput demotes the slow one",
        [x.line.offer_id for x in route.candidates] == [3, 1, 2],
    )
    seed_board({1: summary(ttft_ms=100, tps=10, circuit=Circuit.HALF_OPEN)})
    probes = sum(
        1
        for s in range(2000)
        if rank([a, b], replace(BASE, sort=by_price), perf_front(), s, READER)
        .candidates[0]
        .line.offer_id
        == 1
    )
    check(
        "a half-open circuit lets about one selection in ten through",
        140 <= probes <= 260,
        f"{probes} of 2000",
    )
    seed_board(
        {
            1: summary(ttft_ms=2500, tps=10, circuit=Circuit.OPEN),
            2: summary(ttft_ms=100, tps=90),
        },
        stale=True,
    )
    route = rank(
        [b, a],
        replace(
            BASE, sort=SortSpec(SortBy.LATENCY), demote_ttft=PercentileBound(p50=1.0)
        ),
        perf_front(),
        None,
        READER,
    )
    check(
        "a stale board: latency sorts by price, nothing is demoted, no circuit is open",
        [x.line.offer_id for x in route.candidates] == [1, 2]
        and route.demoted == 0
        and route.stale,
    )


def test_inverse_square() -> None:
    seed_board({})
    cheap = line(1, 1, "1.00")
    dear = line(2, 2, "2.00")
    wins = sum(
        1
        for s in range(4000)
        if ranked_ids([cheap, dear], BASE, seed_of(f"req_{s}"))[0] == 1
    )
    check(
        "default sort: weight 1/price², so half the price wins about 4 in 5",
        0.76 <= wins / 4000 <= 0.84,
        f"{wins} of 4000",
    )
    check(
        "the draw is a function of the request's uid",
        ranked_ids([cheap, dear], BASE, seed_of("req_x"))
        == ranked_ids([dear, cheap], BASE, seed_of("req_x")),
    )


# ── The board ────────────────────────────────────────────────────────────────


def cell(
    deployment_id: int,
    minutes_ago: int,
    *,
    attempts: int,
    succeeded: int,
    errors: dict[str, int] | None = None,
    ttfts_ms: tuple[int, ...] = (),
    tps: tuple[int, ...] = (),
    orgs: tuple[int, ...] = (1, 2),
    requests: int | None = None,
) -> PerfRollup:
    h_ttft = ExpHistogram(LATENCY_US)
    for v in ttfts_ms:
        h_ttft.add(v * 1000)
    h_tps = ExpHistogram(TPS_MILLI)
    for v in tps:
        h_tps.add(v * 1000)
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=minutes_ago)
    return PerfRollup(
        grain=Grain.MARKET,
        bucket=RollupBucket.MINUTE,
        bucket_start=minute,
        cell=f"d={deployment_id}|t={minutes_ago}",
        deployment_id=deployment_id,
        currency="USD",
        attempts=attempts,
        requests=attempts if requests is None else requests,
        orgs=list(orgs),
        succeeded=succeeded,
        failed=attempts - succeeded,
        errors_by_class=errors or {},
        h_ttft=h_ttft if ttfts_ms else None,
        h_tps=h_tps if tps else None,
    )


def test_board() -> None:
    board = build_board(
        [
            cell(1, 10, attempts=10, succeeded=10, ttfts_ms=(100,) * 9 + (900,)),
            cell(1, 5, attempts=10, succeeded=10, tps=(50,) * 10),
            # 2: 30 attempts, 20 failed in the last two minutes — open.
            cell(2, 0, attempts=30, succeeded=10, errors={"upstream_5xx": 20}),
            # 3: five connects, no success, in the last minute — open.
            cell(3, 0, attempts=5, succeeded=0, errors={"connect": 5}),
            # 4: the same, but a success among them — closed.
            cell(4, 0, attempts=6, succeeded=1, errors={"connect": 5}),
            # 5: tripped two minutes ago; the newest failing cell ended more
            # than 30 s ago — half-open.
            cell(5, 2, attempts=25, succeeded=5, errors={"upstream_5xx": 20}),
            # 6: one customer's five provoked 5xx and nothing else — closed.
            cell(6, 0, attempts=5, succeeded=0, errors={"upstream_5xx": 5}, orgs=(9,)),
            # 7: one customer's 25 failures of 30 — closed; 8: two customers'
            # streak across two cells — open.
            cell(
                7, 0, attempts=30, succeeded=5, errors={"upstream_5xx": 25}, orgs=(9,)
            ),
            cell(8, 0, attempts=3, succeeded=0, errors={"connect": 3}, orgs=(9,)),
            cell(8, 1, attempts=2, succeeded=0, errors={"connect": 2}, orgs=(4,)),
            # Audiences (K: 3 others, 10 requests): 10 — four organizations,
            # anyone; 11 — three, anyone but them; 12 — two, no one; 13 —
            # enough organizations, too few requests, no one.
            cell(10, 3, attempts=10, succeeded=10, orgs=(1, 2, 3, 4)),
            cell(11, 3, attempts=10, succeeded=10, orgs=(1, 2, 3)),
            cell(12, 3, attempts=10, succeeded=10, orgs=(1, 2)),
            cell(13, 3, attempts=9, succeeded=9, orgs=(1, 2, 3, 4)),
        ],
        NOW.replace(second=45),
        K,
    )
    got = dict(board.entries)
    one = got[1]
    check(
        "percentiles from the minute cells",
        one.ttft_us[0] is not None
        and 90_000 <= one.ttft_us[0] <= 110_000
        and one.ttft_us[3] is not None
        and one.ttft_us[3] >= 800_000
        and one.tps_milli[0] is not None
        and 45_000 <= one.tps_milli[0] <= 55_000
        and one.error_rate == 0.0
        and one.circuit is Circuit.CLOSED,
        str(one),
    )
    check(
        "a 50 % error rate over 20 attempts opens the circuit",
        got[2].circuit is Circuit.OPEN,
    )
    check(
        "five connect failures and no success opens it",
        got[3].circuit is Circuit.OPEN,
    )
    check("a success among them keeps it closed", got[4].circuit is Circuit.CLOSED)
    check(
        "30 s after the newest failing cell ends it is half-open",
        got[5].circuit is Circuit.HALF_OPEN,
        str(got[5].circuit),
    )
    check(
        "one customer's provoked failures open no circuit (streak or rate); "
        "two customers' streak does",
        got[6].circuit is Circuit.CLOSED
        and got[7].circuit is Circuit.CLOSED
        and got[8].circuit is Circuit.OPEN,
        f"{got[6].circuit} {got[7].circuit} {got[8].circuit}",
    )
    check(
        "each deployment's audience, by the disclosure authority",
        got[10].audience == EVERYONE
        and got[11].audience == PercentileAudience(True, frozenset({1, 2, 3}))
        and got[11].audience.to(4)
        and not got[11].audience.to(1)
        and got[12].audience == NOBODY
        and got[13].audience == NOBODY,
        str([got[d].audience for d in (10, 11, 12, 13)]),
    )
    wrong = [
        (sorted(orgs), requests, reader)
        for orgs, requests in (
            (frozenset({1, 2, 3, 4}), 10),
            (frozenset({1, 2, 3}), 10),
            (frozenset({2, 3, 4}), 10),
            (frozenset({1, 2}), 50),
            (frozenset({1, 2, 3, 4}), 9),
        )
        for reader in range(6)
        if K.percentile_audience(orgs, requests).to(reader)
        != (len(orgs - {reader}) >= K.k and requests >= K.min_requests)
    ]
    check(
        "the audience answers exactly the per-reader rule (k others, the floor)",
        not wrong,
        str(wrong),
    )
    seed_board({7: summary(ttft_ms=100)})
    first = perf_front()
    again = perf_front()
    seed_board({7: summary(ttft_ms=300)})
    after = perf_front()
    check(
        "a thread keeps its copy until a new board is published",
        first is again
        and after is not first
        and after.summary(7) is not None
        and after.summary(7).ttft_p50_us == 300_000,
    )


# ── Withheld percentiles: the bisection attack ───────────────────────────────

type _Shown = tuple[tuple[int, int, bool, str, float | None, float | None], ...]


def _shown(route: Ranked) -> _Shown:
    """What explain (and X-Route-Explain, and a quote's order) shows of a
    route: each candidate in order, its level (``demoted``), its circuit,
    and the performance columns explain prints for it."""
    out: list[tuple[int, int, bool, str, float | None, float | None]] = []
    for c in route.candidates:
        ttft, tps, performance = performance_of(c)
        out.append((c.line.offer_id, c.level, c.demoted, performance, ttft, tps))
    return tuple(out)


def _bisect_p50(demoted_at: dict[float, bool], steps: int) -> tuple[float, float]:
    """The interval a reader narrows a deployment's p50 time to first token
    (seconds) to by ``steps`` asks of ``preferred_max_latency.p50`` — each
    answer in ``demoted_at`` is whether the deployment was demoted."""
    lo, hi = 0.0, 1000.0
    for _ in range(steps):
        mid = (lo + hi) / 2
        if demoted_at[mid]:
            lo = mid
        else:
            hi = mid
    return lo, hi


def test_withheld_percentiles() -> None:
    """A deployment whose percentiles the board withholds from READER (the
    reader is one of exactly k organizations in its traffic): fifty
    explains on ``preferred_max_latency`` and every sort mode read the same
    whatever its true p50 — nothing beyond "withheld" — while the same
    fifty asks recover a published deployment's p50 (the attack works where
    it is allowed to, so the test is not vacuous)."""
    withheld = PercentileAudience(True, frozenset({READER, 8, 9}))
    hidden = line(1, 1, "1.00")
    shown = line(2, 2, "2.00")
    lines = [hidden, shown]

    def asks(hidden_ttft_ms: int) -> tuple[dict[float, bool], dict[float, _Shown]]:
        seed_board(
            {
                1: summary(hidden_ttft_ms, 40, audience=withheld),
                2: summary(700, 60),
            }
        )
        demoted: dict[float, bool] = {}
        views: dict[float, _Shown] = {}
        lo, hi = 0.0, 1000.0
        # Every threshold the bisection could ask, in both directions.
        pending = [(lo, hi)]
        for _ in range(50):
            nxt: list[tuple[float, float]] = []
            for a, b in pending[:2]:
                mid = (a + b) / 2
                route = rank(
                    lines,
                    replace(BASE, demote_ttft=PercentileBound(p50=mid)),
                    perf_front(),
                    None,
                    READER,
                )
                views[mid] = _shown(route)
                by = {c.line.offer_id: c for c in route.candidates}
                demoted[mid] = by[1].demoted
                nxt.extend(((a, mid), (mid, b)))
            pending = nxt
        return demoted, views

    fast_demoted, fast_views = asks(300)
    slow_demoted, slow_views = asks(5000)
    check(
        "fifty threshold asks: the withheld deployment is never demoted and "
        "every answer is the same whatever its true p50",
        not any(fast_demoted.values())
        and fast_demoted == slow_demoted
        and fast_views == slow_views,
        f"{sum(fast_demoted.values())} {sum(slow_demoted.values())}",
    )
    check(
        "explain prints it withheld, with no number",
        all(
            v[0][3] == "withheld" and v[0][4] is None and v[0][5] is None
            for v in fast_views.values()
        ),
        str(next(iter(fast_views.values()))),
    )
    lo, hi = _bisect_p50(fast_demoted | slow_demoted, 50)
    check(
        "the bisection learns nothing true: it would say p50 ≤ its lowest ask",
        hi < 1e-9,
        f"[{lo}, {hi}]",
    )
    # The control: the published deployment's p50 (0.7 s) is recovered.
    seed_board({1: summary(300, 40, audience=withheld), 2: summary(700, 60)})
    control: dict[float, bool] = {}
    a, b = 0.0, 1000.0
    for _ in range(50):
        mid = (a + b) / 2
        route = rank(
            lines,
            replace(BASE, demote_ttft=PercentileBound(p50=mid)),
            perf_front(),
            None,
            READER,
        )
        control[mid] = {c.line.offer_id: c for c in route.candidates}[2].demoted
        a, b = (mid, b) if control[mid] else (a, mid)
    check(
        "the same asks recover a PUBLISHED deployment's p50 (the control)",
        0.69 <= a <= 0.71 and 0.69 <= b <= 0.71,
        f"[{a}, {b}]",
    )
    for by in (*SortBy, None):
        sort = None if by is None else SortSpec(by)
        views = []
        for ttft in (1, 300, 5000, 90_000):
            seed_board(
                {
                    1: summary(ttft, 1 + ttft % 997, audience=withheld),
                    2: summary(700, 60),
                }
            )
            views.append(
                _shown(rank(lines, replace(BASE, sort=sort), perf_front(), 7, READER))
            )
        seed_board({1: summary(None, None), 2: summary(700, 60)})
        unmeasured = rank(lines, replace(BASE, sort=sort), perf_front(), 7, READER)
        check(
            f"sort {'default' if by is None else by.value}: the same order whatever "
            "the withheld numbers — the order of an unmeasured deployment",
            all(v == views[0] for v in views)
            and [x[0] for x in views[0]]
            == [c.line.offer_id for c in unmeasured.candidates],
            str(views),
        )
    seed_board({1: summary(300, 40, audience=withheld)})
    other = rank(
        lines,
        replace(BASE, demote_ttft=PercentileBound(p50=0.1)),
        perf_front(),
        None,
        4,
    )
    check(
        "a reader outside the k organizations routes on the numbers (demoted)",
        {c.line.offer_id: c for c in other.candidates}[1].demoted
        and not {c.line.offer_id: c for c in other.candidates}[1].withheld,
    )
    seed_board(
        {1: summary(300, 40, circuit=Circuit.OPEN, audience=NOBODY), 2: summary(700)}
    )
    route = rank(
        lines, replace(BASE, sort=SortSpec(SortBy.PRICE)), perf_front(), None, READER
    )
    check(
        "the health circuit still counts for a withheld deployment (routing "
        "safety): an open one goes last",
        [c.line.offer_id for c in route.candidates] == [2, 1]
        and route.candidates[1].health is Circuit.OPEN,
    )


# ── Order without fallbacks ──────────────────────────────────────────────────


def test_order_without_fallbacks() -> None:
    rows = [Row(1, 1, 1, 1, None), Row(2, 2, 2, 2, None), Row(3, 3, 3, 3, None)]
    masks = {1: 0, 2: 0, 3: 0}
    only_two = replace(BASE, order=(2,), allow_fallbacks=False)
    kept, excluded = screen(rows, masks, only_two, 0)
    check(
        "order=[2], allow_fallbacks=false: only provider 2 is kept; the rest "
        "excluded as not_in_order",
        [r.offer_id for r in kept] == [2]
        and sorted((e.offer_id, e.stage, e.reason) for e in excluded)
        == [
            (1, Stage.PROVIDER, ExclusionReason.NOT_IN_ORDER),
            (3, Stage.PROVIDER, ExclusionReason.NOT_IN_ORDER),
        ],
        str([(e.offer_id, e.reason) for e in excluded]),
    )
    check(
        "the field responsible is order",
        responsible_fields(excluded, masks, only_two, combine([]), small_registry())
        == ["order"],
    )
    kept, excluded = screen(
        rows, masks, replace(BASE, order=(2,), allow_fallbacks=True), 0
    )
    check(
        "with fallbacks allowed every provider stays (order only sorts)",
        len(kept) == 3 and not excluded,
    )
    kept, excluded = screen(rows, masks, replace(BASE, allow_fallbacks=False), 0)
    check("no order: allow_fallbacks=false excludes nothing", len(kept) == 3)


# ── Price caps ───────────────────────────────────────────────────────────────


def test_price_caps() -> None:
    at_cap = line(1, 1, "2.00")
    above = line(2, 2, "2.01")
    per_token = Decimal(2) / MILLION
    kept, out = price_screen(
        [at_cap, above], replace(BASE, max_unit=(("tokens_in", per_token),))
    )
    check(
        "per canonical unit: exactly the cap is kept, a cent above is not",
        [x.offer_id for x in kept] == [1]
        and [(e.offer_id, e.reason) for e in out]
        == [(2, ExclusionReason.ABOVE_MAX_PRICE)],
    )
    kept, out = price_screen(
        [at_cap, above], replace(BASE, max_request=Decimal("2.005"))
    )
    check(
        "per request: the declared usage's price against the cap",
        [x.offer_id for x in kept] == [1] and [e.offer_id for e in out] == [2],
    )


# ── Fields responsible ───────────────────────────────────────────────────────


def small_registry() -> AttributeRegistry:
    codes = [
        *fixed_codes(),
        group_code("eu"),
        region_code("us-east"),
        region_code("eu-west"),
    ]
    return build_registry(
        1,
        [AttributeBit(code=c, bit=i) for i, c in enumerate(dict.fromkeys(codes))],
        [
            Region(
                id=1, code="us-east", country="US", continent=Continent.NA, groups=[]
            ),
            Region(
                id=2,
                code="eu-west",
                country="IE",
                continent=Continent.EU,
                groups=["eu"],
            ),
        ],
        [RegionGroup(code="eu")],
    )


def test_responsible_fields() -> None:
    registry = small_registry()
    effective = combine(
        [
            PolicyLayer(
                LayerScope.ORG,
                parse_policy({"data_collection": "deny", "regions": {"allow": ["eu"]}}),
            )
        ]
    )
    compiled = compile_policy(effective, registry, {})
    never_us = registry.mask_of(
        ("policy:declared", "training_use:never", "region:us-east", "continent:NA")
    )
    opt_out_eu = registry.mask_of(
        ("policy:declared", "training_use:opt_out", "region:eu-west", "group:eu")
    )
    masks = {1: never_us, 2: opt_out_eu, 3: 0}
    rows = [Row(1, 1, 1, 1, None), Row(2, 2, 2, 2, None), Row(3, 3, 3, 3, None)]
    kept, excluded = screen(rows, masks, compiled, 0)
    by = {e.offer_id: e for e in excluded}
    check(
        "each excluded, for its own reason",
        not kept
        and by[1].reason is ExclusionReason.ATTRIBUTES_FORBIDDEN
        and by[2].reason is ExclusionReason.ATTRIBUTES_MISSING
        and by[3].reason is ExclusionReason.ATTRIBUTES_UNKNOWN,
        str([(e.offer_id, e.reason) for e in excluded]),
    )

    def fields(which: list[Exclusion]) -> list[str]:
        return responsible_fields(which, masks, compiled, effective, registry)

    check(
        "a processing region outside the allowed set names regions",
        fields([by[1]]) == ["regions"],
        str(fields([by[1]])),
    )
    check(
        "a training promise that is not never names data_collection",
        fields([by[2]]) == ["data_collection"],
        str(fields([by[2]])),
    )
    check(
        "a deployment that declared nothing names every attribute field stated",
        fields([by[3]]) == ["data_collection", "regions"],
        str(fields([by[3]])),
    )
    price = Exclusion(9, 9, 9, Stage.PRICE, ExclusionReason.ABOVE_MAX_PRICE)
    access = Exclusion(8, 8, 8, Stage.ACCESS, ExclusionReason.DENIED_BY_RULE)
    check(
        "a price cap names max_price; the provider's rules name no policy field",
        fields([price, access]) == ["max_price"],
    )


def main() -> bool:
    print("\n── properties ──")
    test_properties()
    print("\n── sort modes ──")
    test_sort_modes()
    test_demotion_and_health()
    test_inverse_square()
    print("\n── the board ──")
    test_board()
    print("\n── withheld percentiles and order ──")
    test_withheld_percentiles()
    test_order_without_fallbacks()
    print("\n── price caps and fields ──")
    test_price_caps()
    test_responsible_fields()
    return finish()


if __name__ == "__main__":
    run_main(main)
