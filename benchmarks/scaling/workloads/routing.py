"""Routing — the marketplace's candidate pipeline, per accept.

``route_candidates``
    one accept's pipeline over this thread's market view: stages 1–3
    (``screen`` — the policy's masks, provider lists and context over 200
    index rows), stage 7 (``price_screen`` — a per-token cap and a
    per-request cap over the ~60 lines they leave) and stages 9–11 (``rank`` —
    this thread's copy of the perf board, each deployment's disclosure
    audience for the customer, the demotion thresholds, the health circuits
    and the default inverse-square draw from a seed), then the
    decision's exclusion counts by stage and reason (``excluded_by_stage`` —
    what every accept's route decision and its metrics are built from)

``route_policy_resolve``
    ``routing_policy_for`` on accept's warm path for a request carrying its
    own ``provider`` object: the organization's table by its
    per-organization generation, the registry, the stored compile and the
    request compile from the canonical-form cache — shelf reads only

Every thread owns its index rows, masks and quote lines: production reads
them per request. What threads share is what production shares — ONE
compiled routing policy (the pinned value the policy cache hands every
request thread) and ONE published perf board, of which each thread keeps
its own copy in a native thread slot.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine
from hyperdjango.database import CacheSource, Database
from hyperdjango.immortal import immortal, pin_frozen_value
from services.marketplace.analytics_disclosure import (
    EVERYONE,
    NOBODY,
    PercentileAudience,
)
from services.marketplace.attribute_bits import (
    _REGISTRIES,
    REGISTRY_WATCH,
    AttributeRegistry,
    build_registry,
    country_code,
    fixed_codes,
    group_code,
    region_code,
)
from services.marketplace.candidates import (
    excluded_by_stage,
    price_screen,
    rank,
    screen,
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
    OfferIndex,
    OnStale,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
    Region,
    RegionGroup,
)
from services.marketplace.perf_board import (
    BoardSource,
    Circuit,
    PerfSummary,
    perf_front,
    publish_board,
)
from services.marketplace.policy import (
    CompiledPredicate,
    RequestFacts,
    compile_predicate,
)
from services.marketplace.routing import (
    _TABLES,
    ROUTING_WATCH,
    CompiledRoutingPolicy,
    OrgPolicies,
    PeerRule,
    PercentileBound,
    ProviderPolicyBody,
    StoredPolicy,
    parse_policy,
    routing_policy_for,
)
from services.marketplace.spot_ask import (
    SPOT_HISTORY,
    SpotAsk,
    SpotPrices,
    SpotState,
    SpotTerms,
    hold_states,
    spot_states,
)

_COVERS = (
    "services/marketplace/candidates.py",
    "services/marketplace/perf_board.py",
)

_ROWS = 200
_ORG = 7
"""The customer the workload routes for: some deployments' percentiles are
withheld from it (ranked as unmeasured), as production's audiences do."""
_PROVIDERS = 40
_MILLION = Decimal(1_000_000)
_AT = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
_ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
_PREDICATES: dict[int, CompiledPredicate] = {1: _ANYTHING}

# Bits 0..63 of a registry: bit 0 is ``policy:declared``, 1..8 the training /
# retention bits, 9..63 regions and the rest.
_DECLARED = 1
_NEVER = 1 << 1
_RETENTION_NONE = 1 << 3
_ASIA = 1 << 20

_POLICY = CompiledRoutingPolicy(
    require_all=_DECLARED | _NEVER,
    forbid_any=_ASIA,
    one_of=(),
    provider_only=None,
    provider_ignore=frozenset({7, 13}),
    pin=None,
    max_unit=(("tokens_in", Decimal(3) / _MILLION),),
    max_request=Decimal("0.05"),
    min_context=8192,
    demote_tps=PercentileBound(p50=30.0),
    demote_ttft=PercentileBound(p50=1.5),
    sort=None,
    order=(),
    allow_fallbacks=True,
    required_params=0,
    peers=PeerRule(),
    generation_key="bench:1:-:-:r1",
    declared_bit=_DECLARED,
)
"""The organization's compiled policy — one value every request thread reads,
pinned with its graph as the policy cache pins it."""
pin_frozen_value(_POLICY)


def _mask(i: int) -> int:
    """Three rows in four declared-never, one in six processing in Asia."""
    mask = _DECLARED | _RETENTION_NONE | (1 << (9 + i % 40))
    if i % 4:
        mask |= _NEVER
    if i % 6 == 0:
        mask |= _ASIA
    return mask


def _board() -> BoardSource:
    """Every other deployment measured; one in nine slow, one in thirteen
    open, one in seventeen half-open."""
    entries: list[tuple[int, PerfSummary]] = []
    for i in range(0, _ROWS, 2):
        ttft = 2_000_000 if i % 9 == 0 else 300_000 + i * 1000
        circuit = (
            Circuit.OPEN
            if i % 13 == 0
            else Circuit.HALF_OPEN
            if i % 17 == 0
            else Circuit.CLOSED
        )
        audience = (
            NOBODY
            if i % 11 == 0
            else PercentileAudience(True, frozenset({_ORG, 8, 9, 10, 11}))
            if i % 7 == 0
            else EVERYONE
        )
        entries.append(
            (
                1000 + i,
                PerfSummary(
                    (ttft, ttft, ttft, ttft),
                    (60_000, 50_000, 40_000, 20_000),
                    500,
                    0.01,
                    circuit,
                    audience,
                ),
            )
        )
    return BoardSource(_AT, tuple(entries))


def _line(row: OfferIndex, tin: str) -> QuoteLine:
    card = loaded_card(
        RateCard(id=row.offer_id, offer_id=row.offer_id, name="c", currency="USD"),
        [
            RateCardPrice(
                id=row.offer_id * 10 + index,
                rate_card_id=row.offer_id,
                meter=USAGE_METER,
                dimension=dimension,
                amount=Decimal(amount),
                per=_MILLION,
                unit="tokens",
                party=PriceParty.CUSTOMER,
                predicate_id=1,
            )
            for index, (dimension, amount) in enumerate(
                (("tokens_in", tin), ("tokens_out", "4.00")), 1
            )
        ],
        None,
        _PREDICATES,
    )
    declared = declared_usage(2_000, 800, {})
    selection = card.base
    return QuoteLine(
        offer_id=row.offer_id,
        listing_id=row.listing_id,
        provider_id=row.provider_id,
        deployment_id=row.deployment_id,
        predicate=_ANYTHING,
        card=card,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
        attr_mask=_mask(row.offer_id),
    )


def make_route_candidates(index: int) -> Callable[[int], None]:
    """This thread's market view: its own rows, masks and lines."""
    rows: list[OfferIndex] = []
    masks: dict[int, int] = {}
    for i in range(_ROWS):
        offer_id = 1 + i
        rows.append(
            OfferIndex(
                id=offer_id,
                offer_id=offer_id,
                listing_id=offer_id,
                provider_id=1 + i % _PROVIDERS,
                model_id=1,
                mode_id=1,
                tier_id=1,
                predicate_id=1,
                deployment_id=1000 + i,
                valid_from=_AT - timedelta(days=1),
                context_limit=4096 if i % 10 == 0 else 131_072,
            )
        )
        masks[offer_id] = _mask(offer_id)
    kept, _excluded = screen(rows, masks, _POLICY, 2_800)
    lines = {
        row.offer_id: _line(row, f"{1 + (row.offer_id + index) % 4}.00") for row in kept
    }
    policy = _POLICY
    seed = [0x9E3779B97F4A7C15 ^ index]

    def work(_i: int) -> None:
        survivors, out = screen(rows, masks, policy, 2_800)
        priced, capped = price_screen([lines[r.offer_id] for r in survivors], policy)
        s = seed[0] = (seed[0] * 6364136223846793005 + 1442695040888963407) & (
            (1 << 64) - 1
        )
        rank(priced, policy, perf_front(), s, _ORG)
        out.extend(capped)
        excluded_by_stage(out)

    return work


def _market_view(
    index: int,
) -> tuple[list[OfferIndex], dict[int, int], dict[int, QuoteLine]]:
    """This thread's rows, masks and the quote lines of the rows the
    policy keeps — what each stage workload below starts from."""
    rows: list[OfferIndex] = []
    masks: dict[int, int] = {}
    for i in range(_ROWS):
        offer_id = 1 + i
        rows.append(
            OfferIndex(
                id=offer_id,
                offer_id=offer_id,
                listing_id=offer_id,
                provider_id=1 + i % _PROVIDERS,
                model_id=1,
                mode_id=1,
                tier_id=1,
                predicate_id=1,
                deployment_id=1000 + i,
                valid_from=_AT - timedelta(days=1),
                context_limit=4096 if i % 10 == 0 else 131_072,
            )
        )
        masks[offer_id] = _mask(offer_id)
    kept, _excluded = screen(rows, masks, _POLICY, 2_800)
    lines = {
        row.offer_id: _line(row, f"{1 + (row.offer_id + index) % 4}.00") for row in kept
    }
    return rows, masks, lines


def make_route_screen(index: int) -> Callable[[int], None]:
    """Stages 1–3 alone: the policy's masks, providers and context."""
    rows, masks, _lines = _market_view(index)
    policy = _POLICY

    def work(_i: int) -> None:
        screen(rows, masks, policy, 2_800)

    return work


def make_route_price_screen(index: int) -> Callable[[int], None]:
    """Stage 7 alone: the per-token and per-request caps over the kept
    lines."""
    _rows, _masks, lines = _market_view(index)
    kept = list(lines.values())
    policy = _POLICY

    def work(_i: int) -> None:
        price_screen(kept, policy)

    return work


def make_route_rank(index: int) -> Callable[[int], None]:
    """Stages 9–11 alone: the ranking over this thread's perf-board copy."""
    _rows, _masks, lines = _market_view(index)
    priced, _capped = price_screen(list(lines.values()), _POLICY)
    policy = _POLICY
    seed = [0x9E3779B97F4A7C15 ^ index]

    def work(_i: int) -> None:
        s = seed[0] = (seed[0] * 6364136223846793005 + 1442695040888963407) & (
            (1 << 64) - 1
        )
        rank(priced, policy, perf_front(), s, _ORG)

    return work


def _setup() -> None:
    publish_board(_board())


@register
def _route_candidates() -> ScalingWorkload:
    return ScalingWorkload(
        name="route_candidates",
        area="routing",
        make_work=make_route_candidates,
        description=(
            "marketplace candidate pipeline for one accept: screen 200 index "
            "rows by the policy's masks/providers/context, cap prices, rank the "
            "survivors over this thread's perf-board copy (default seeded draw)"
        ),
        covers=_COVERS,
        setup=_setup,
    )


@register
def _route_screen() -> ScalingWorkload:
    return ScalingWorkload(
        name="route_screen",
        area="routing",
        make_work=make_route_screen,
        description="route_candidates' stages 1–3 alone: screen 200 index rows by "
        "the policy's masks, provider lists and context",
        covers=_COVERS,
        setup=_setup,
    )


@register
def _route_price_screen() -> ScalingWorkload:
    return ScalingWorkload(
        name="route_price_screen",
        area="routing",
        make_work=make_route_price_screen,
        description="route_candidates' stage 7 alone: the per-token and "
        "per-request caps over the lines the screen kept",
        covers=_COVERS,
        setup=_setup,
    )


@register
def _route_rank() -> ScalingWorkload:
    return ScalingWorkload(
        name="route_rank",
        area="routing",
        make_work=make_route_rank,
        description="route_candidates' stages 9–11 alone: rank the priced "
        "lines over this thread's perf-board copy, default seeded draw",
        covers=_COVERS,
        setup=_setup,
    )


# ── Resolving the policy a request routes under ─────────────────────────────
#
# ``route_policy_resolve``: ``routing_policy_for`` as accept calls it for a
# request that carries its own OpenRouter ``provider`` object — the
# organization's table from its per-organization generation, the attribute
# registry from its generation, the stored compile, then the request's own
# compile from the canonical-form cache. Every lookup is a pinned shelf read;
# the watches hold the committed values this fixture declares (a database
# with no server: its source is declared, as a test double's is), so the curve
# is the warm request path, never a query.

_RESOLVE_COVERS = (
    "services/marketplace/routing.py",
    "hyperdjango/generations.py",
)

_ORG_ID = 4242
_HELD_UNTIL = float("inf")

RESOLVE_DB = Database("postgresql://localhost/bench_scaling_routing")
RESOLVE_DB.cache_source = immortal(
    CacheSource(immortal("bench-routing\x1f"), immortal("bench-routing"))
)
RESOLVE_DB.pin_process_lifetime()


def _resolve_registry() -> AttributeRegistry:
    """A registry of the fixed codes, two regions and their groups."""
    regions = (
        Region(
            id=1, code="us-east", country="US", continent=Continent.NA, groups=["us"]
        ),
        Region(
            id=2,
            code="ap-northeast",
            country="JP",
            continent=Continent.AS,
            groups=["asia"],
        ),
    )
    codes = [
        *fixed_codes(),
        *(group_code(g) for g in ("us", "asia")),
        *(c for r in regions for c in (region_code(r.code), country_code(r.country))),
    ]
    return build_registry(
        1,
        [AttributeBit(code=code, bit=i) for i, code in enumerate(dict.fromkeys(codes))],
        list(regions),
        [RegionGroup(code="us"), RegionGroup(code="asia")],
    )


def _request_body() -> ProviderPolicyBody:
    """A request's OpenRouter ``provider`` object, parsed — one per thread."""
    return parse_policy(
        {
            "sort": "price",
            "zdr": True,
            "regions": {"deny": ["asia"]},
            "max_price": {"prompt": 3, "completion": 12},
        }
    )


def _resolve_setup() -> None:
    """The organization's table and the registry on their shelves, at the
    generations the watches will hold."""
    registry = _resolve_registry()
    _REGISTRIES.on(RESOLVE_DB).put(registry.generation, registry)
    org = StoredPolicy(1, parse_policy({"data_collection": "deny"}), frozenset(), 1)
    _TABLES.on(RESOLVE_DB).put(
        (_ORG_ID, 1), OrgPolicies(_ORG_ID, org, immortal({}), immortal({}))
    )


def make_route_policy_resolve(_index: int) -> Callable[[int], None]:
    """This thread's hold on the committed generations, its own request
    body, and one warm resolution (the first compiles; every later call
    hits)."""
    ROUTING_WATCH.hold(RESOLVE_DB, _ORG_ID, 1, _HELD_UNTIL)
    REGISTRY_WATCH.hold(RESOLVE_DB, 1, _HELD_UNTIL)
    body = _request_body()
    resolve = routing_policy_for
    drive = drive_ready_coroutine
    db = RESOLVE_DB
    drive(resolve(_ORG_ID, None, None, body, (), db, currency="USD"))

    def work(_i: int) -> None:
        drive(resolve(_ORG_ID, None, None, body, (), db, currency="USD"))

    return work


@register
def _route_policy_resolve() -> ScalingWorkload:
    return ScalingWorkload(
        name="route_policy_resolve",
        area="routing",
        make_work=make_route_policy_resolve,
        description=(
            "routing_policy_for on accept's warm path: the organization's policy "
            "table by its generation, the registry, the stored compile, and a "
            "request provider object's compile from the canonical-form cache"
        ),
        covers=_RESOLVE_COVERS,
        setup=_resolve_setup,
    )


# ── The spot ask on a quote line ─────────────────────────────────────────────
#
# ``spot_overlay_select``: what the quote path does per offer of a view once
# spot prices exist — this thread's board answers the offers' spot states
# (no read between rechecks: the fixture holds the board past the run),
# the state answers the ask in force at the instant, and the card's selection
# is overlaid with it from this thread's overlay cache. Twenty offers, five
# of them spot; the cards are shared and pinned as the offer-card cache pins
# them, the states and overlays are the thread's own.

_SPOT_OFFERS = 20
_SPOT_EVERY = 4
_SPOT_AT = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
_SPOT_COVERS = (
    "services/marketplace/spot_ask.py",
    "services/marketplace/market.py",
)
SPOT_DB = Database("postgresql://localhost/bench_scaling_spot")
SPOT_DB.cache_source = immortal(
    CacheSource(immortal("bench-spot\x1f"), immortal("bench-spot"))
)
SPOT_DB.pin_process_lifetime()


def _spot_card(offer_id: int) -> LoadedCard:
    card = loaded_card(
        RateCard(id=offer_id, offer_id=offer_id, name="c", currency="USD"),
        [
            RateCardPrice(
                id=offer_id * 10 + index,
                rate_card_id=offer_id,
                meter=USAGE_METER,
                dimension=dimension,
                amount=Decimal(amount),
                per=_MILLION,
                unit="tokens",
                party=PriceParty.CUSTOMER,
                predicate_id=1,
            )
            for index, (dimension, amount) in enumerate(
                (("tokens_in", "0.70"), ("tokens_out", "0.95")), 1
            )
        ],
        None,
        _PREDICATES,
    )
    pin_frozen_value(card)
    return card


_SPOT_CARDS: tuple[LoadedCard, ...] = tuple(
    _spot_card(1 + i) for i in range(_SPOT_OFFERS)
)
pin_frozen_value(_SPOT_CARDS)


def _spot_state(offer_id: int, index: int) -> SpotState:
    """One offer's spot state as a board loads it: a policy in force and the
    current tick (this thread's own amounts)."""
    effective = _SPOT_AT - timedelta(minutes=2)
    return SpotState(
        1,
        # This thread's own instant, as a board's load stamps it — never
        # the module's one datetime, whose count every thread would share.
        _SPOT_AT - SPOT_HISTORY + timedelta(microseconds=index + 1),
        (SpotTerms(offer_id, _SPOT_AT - timedelta(days=1), None, OnStale.BASE, "USD"),),
        SpotAsk(
            SpotPrices(
                offer_id * 1000 + 1,
                1,
                effective,
                (
                    ("tokens_in", Decimal(f"0.6{index % 10}")),
                    ("tokens_out", Decimal("0.90")),
                ),
            ),
            offer_id,
            effective + timedelta(hours=1),
            effective,
        ),
    )


def make_spot_overlay_select(index: int) -> Callable[[int], None]:
    """This thread's board, held past the run, and its facts."""
    offer_ids = [card.card.offer_id for card in _SPOT_CARDS]
    hold_states(
        SPOT_DB,
        offer_ids,
        {o: _spot_state(o, index) for o in offer_ids[::_SPOT_EVERY]},
        float("inf"),  # this thread's own: never a shared float on the path
    )
    facts = RequestFacts(
        _SPOT_AT + timedelta(microseconds=index + 1),
        _ORG,
        1,
        1,
        1,
        2_000,
        {},
        settled=False,
    )
    # The view's rows: this thread's own (offer id, card) pairs, as the quote
    # reads the offer id from its index row and the card from the cache.
    rows = list(zip(offer_ids, _SPOT_CARDS, strict=True))
    at = _SPOT_AT + timedelta(microseconds=index + 1)  # this thread's instant
    db = SPOT_DB
    drive = drive_ready_coroutine
    states_of = spot_states

    def work(_i: int) -> None:
        states = drive(states_of(offer_ids, at, db))
        for offer_id, card in rows:
            state = states.get(offer_id)
            ask = None if state is None else state.ask_at(at)
            if ask is None and state is not None and state.unsold_at(at):
                continue
            card.select(facts, 1, 0, None if ask is None else ask.prices)

    return work


@register
def _spot_overlay_select() -> ScalingWorkload:
    return ScalingWorkload(
        name="spot_overlay_select",
        area="routing",
        make_work=make_spot_overlay_select,
        description=(
            "the quote path's spot read over 20 offers (5 spot): this thread's "
            "board of spot states (no read between rechecks), the ask in force "
            "at the instant, and each card's selection overlaid from "
            "this thread's overlay cache"
        ),
        covers=_SPOT_COVERS,
    )


def make_spot_current_read(index: int) -> Callable[[int], None]:
    """``spot_overlay_select``'s first half alone: the board's states for the
    view's twenty offers and the ask each is sold at — no card touched."""
    offer_ids = [card.card.offer_id for card in _SPOT_CARDS]
    hold_states(
        SPOT_DB,
        offer_ids,
        {o: _spot_state(o, index) for o in offer_ids[::_SPOT_EVERY]},
        float("inf"),  # this thread's own: never a shared float on the path
    )
    at = _SPOT_AT + timedelta(microseconds=index + 1)  # this thread's instant
    db = SPOT_DB
    drive = drive_ready_coroutine
    states_of = spot_states

    def work(_i: int) -> None:
        states = drive(states_of(offer_ids, at, db))
        for offer_id in offer_ids:
            state = states.get(offer_id)
            if state is not None and state.ask_at(at) is None:
                state.unsold_at(at)

    return work


@register
def _spot_current_read() -> ScalingWorkload:
    return ScalingWorkload(
        name="spot_current_read",
        area="routing",
        make_work=make_spot_current_read,
        description=(
            "the quote path's spot state read over 20 offers (5 spot): this "
            "thread's board (no read between rechecks) and the ask in force at "
            "the instant — spot_overlay_select without the cards"
        ),
        covers=_SPOT_COVERS,
    )
