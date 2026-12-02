"""Bids and price locks, pure (SP1-3, SP1-4).

``services.marketplace.bids`` (the headers), ``routing.combine`` with spend
ceilings (one fold for every source of a cap), stage 7
(``candidates.price_screen`` / ``budget_tokens``), the rater's capped split
(``split_usage(cap=…)``), the cached ceilings key part and ``price_locks`` —
everything a function of values, no database.

  - **headers, strictly**: ``X-Max-Price-Request`` one plain decimal;
    ``X-Max-Price`` ``metric=amount[/unit]`` pairs converted exactly into the
    canonical unit (``tokens_out=4/M_tokens`` is 0.000004 per token); a sign,
    an exponent, a space inside, an unknown metric or unit, a metric twice, a
    header past its length, an unknown enforcement — each refused by name;
    headers and the body are one source (each cap the lower);
  - **caps bound, defaults yield** (Hypothesis, against a reference): a
    mandatory organization ``max_price`` and every spend ceiling are caps —
    never exceeded; a narrower scope or the request above one is refused
    ``bid_above_ceiling`` naming the source holding it; a ``max_price`` not
    mandatory is a default — the bid when nothing narrower states one, which
    a narrower scope or the request may raise up to the caps and no further;
    a ceiling above a stored bid lowers nothing and refuses nothing; roles
    combine by the most they grant;
  - **a stored max_price names its currency** (SP1-b; Hypothesis with the
    cross-currency paths named): ``max_price.currency`` read strictly
    against the currency authority and the priced set; a fold is the layers
    of the request's currency alone, a cap in another currency refuses the
    request ``bid_above_ceiling: currency:<scope>`` (as a spend ceiling
    does), a default in another is not folded, a request's own bid in
    another currency is 400;
  - **the worst case bounds the charge** (Hypothesis): over cards with and
    without granularity, the per-request worst case at ``max_tokens`` is at
    least what the rater charges for any output within it;
  - **the budget** (Hypothesis): ``budget_tokens`` is the largest output the
    bid pays for — within it, one more is not — and under the minimum
    output the line is excluded; stage 7 sets the line's budget, excludes a
    capped bid's line whose terms do not honour one (``cap_not_honoured``) and
    names the cap and source in explain's detail;
  - **a capped bid never charges above it, and balances** (Hypothesis over
    take, take base, funded discounts, usage and bid): the charge is
    ``min(actual, bid)`` exactly, a capped line's take is the rate times what
    was collected on it, the excess is funded by the provider up to what the
    sale leaves it owed (never below zero over the sale) and by the platform on
    ``promo_expense`` past it, debits equal credits;
  - **price locks**: a lock reads back what it locks; a tampered, foreign or
    garbage token is refused ``malformed``; the prices digest names the
    prices exactly.

Run: uv run hyper-test marketplace_bids_unit

Peak RSS: small (pure; Hypothesis ≤ 200 examples a property, a few rows each).
"""

# hyper-test: unit

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from hyperdjango.database import CacheSource, Database
from hyperdjango.immortal import immortal
from hyperdjango.pricing import PRICING_CONTEXT, quantize_for_ledger, total
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.units import Rounding
from services.marketplace.accept import RequestBids
from services.marketplace.attribute_bits import build_registry
from services.marketplace.bids import header_bid, with_header_bid
from services.marketplace.candidates import (
    SP_MIN_OUTPUT_TOKENS,
    Exclusion,
    Stage,
    budget_tokens,
    exclusion_detail,
    price_screen,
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
    BidEnforcement,
    Contract,
    ContractKind,
    LedgerAccount,
    LedgerSide,
    LineRole,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
    TakeBase,
)
from services.marketplace.policy import CompiledPredicate, compile_predicate
from services.marketplace.price_locks import (
    PriceLockInvalid,
    issue_lock,
    lock_id,
    prices_digest,
    read_lock,
)
from services.marketplace.promotions import DiscountTerms
from services.marketplace.ranking import DiscountBook
from services.marketplace.rating import (
    Parties,
    SplitLine,
    SplitTerms,
    split_usage,
)
from services.marketplace.routing import (
    CompiledRoutingPolicy,
    ExclusionReason,
    LayerScope,
    MaxPrice,
    OrgPolicies,
    PeerRule,
    PolicyBodyRefused,
    PolicyCodeUnknown,
    PolicyLayer,
    PolicyNarrowingRefused,
    ProviderPolicyBody,
    RoutingPolicyRefused,
    StoredCeiling,
    ceilings_part,
    combine,
    parse_policy,
)
from services.marketplace.spot_ask import SpotAsk, SpotPrices
from services.marketplace.traffic import ledger_bid

MILLION = Decimal(1_000_000)
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING}
PARTIES = Parties(7, 9)
REGISTRY = build_registry(0, [], [], [])
_AT = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
KEYS_DB = Database("postgresql://localhost/bids_unit")
KEYS_DB.cache_source = immortal(
    CacheSource(immortal("bids-unit\x1f"), immortal("bids-unit"))
)
"""A database the build-once shelves are named by (no server is read)."""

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


def refusal(call, kind: type[RoutingPolicyRefused]) -> dict[str, list[str]]:
    try:
        call()
    except kind as exc:
        return exc.errors
    except RoutingPolicyRefused as exc:
        return {"wrong-kind:" + type(exc).__name__: [str(exc)]}
    return {}


def _card(
    card_id: int,
    tin: str,
    tout: str,
    increment: Decimal | None = None,
    provider: bool = False,
) -> LoadedCard:
    card = RateCard(id=card_id, offer_id=card_id, name="c", currency="USD")
    prices = [("tokens_in", tin), ("tokens_out", tout)]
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
            increment=increment,
            increment_unit="" if increment is None else "tokens",
            minimum=Decimal(0),
            rounding=Rounding.UP,
        )
        for index, (dimension, amount) in enumerate(prices, 1)
    ]
    if provider:
        rows.extend(
            RateCardPrice(
                id=card_id * 10 + 5 + index,
                rate_card_id=card_id,
                meter=USAGE_METER,
                dimension=dimension,
                amount=Decimal(amount) / 2,
                per=MILLION,
                unit="tokens",
                party=PriceParty.PROVIDER,
                predicate_id=1,
            )
            for index, (dimension, amount) in enumerate(prices, 1)
        )
    return loaded_card(card, rows, None, PREDICATES)


def _line(
    card: LoadedCard, tokens_in: int, tokens_out: int, offer_id: int = 1
) -> QuoteLine:
    declared = declared_usage(tokens_in, tokens_out, {})
    selection = card.base
    return QuoteLine(
        offer_id=offer_id,
        listing_id=offer_id,
        provider_id=offer_id,
        deployment_id=offer_id,
        predicate=ANYTHING,
        card=card,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
    )


def _bids(
    tokens_in: int, stated: bool, honours: bool = False, context: int | None = None
) -> RequestBids:
    contracts = (
        {
            (1, 1): Contract(
                id=1,
                scope="listing:1",
                kind=ContractKind.LISTING,
                take_bps=550,
                honours_bid_cap=True,
            )
        }
        if honours
        else {}
    )
    return RequestBids(
        DiscountBook(contracts, {}), None, tokens_in, {}, {1: context}, stated
    )


# ── Headers ──────────────────────────────────────────────────────────────────


def headers_tour() -> None:
    print("\n== bid headers, read strictly ==")
    bid = header_bid(
        {
            "x-max-price-request": "0.05",
            "x-max-price": "tokens_out=4/M_tokens, tokens_in=0.000001",
            "x-max-price-enforcement": "cap",
        }
    )
    check(
        "a request bid, per-unit bids (4 per million = 0.000004 per token, "
        "exactly) and cap enforcement read back",
        bid is not None
        and bid.request == Decimal("0.05")
        and dict(bid.per_unit)
        == {"tokens_in": Decimal("0.000001"), "tokens_out": Decimal("0.000004")}
        and bid.enforcement is BidEnforcement.CAP,
        str(bid),
    )
    check("no bid header is no bid", header_bid({"x-other": "1"}) is None)
    bad = (
        ("x-max-price-request", "-1"),
        ("x-max-price-request", "1e3"),
        ("x-max-price-request", "0x10"),
        ("x-max-price-request", "1 0"),
        ("x-max-price-request", "1,5"),
        ("x-max-price-request", ".5"),
        ("x-max-price-request", "5."),
        ("x-max-price-request", "NaN"),
        ("x-max-price-request", "9" * 31),
        ("x-max-price", "tokens_out"),
        ("x-max-price", "tokens_out=1,tokens_out=2"),
        ("x-max-price", "tokens_out=1/lightyears"),
        ("x-max-price", "tokens_out=1/s"),
        ("x-max-price", "Tokens_out=1"),
        ("x-max-price", "tokens_out=1" + ",tokens_in=1" * 20),
        ("x-max-price", "x" * 2000),
        ("x-max-price-enforcement", "strict"),
    )
    for name, value in bad:
        errors = refusal(lambda n=name, v=value: header_bid({n: v}), PolicyBodyRefused)
        check(
            f"{name}: {value[:30]!r} is refused naming the header",
            errors.get("policy") == [name]
            or (name == "x-max-price" and "policy" in errors),
            str(errors),
        )
    unknown = refusal(
        lambda: header_bid({"x-max-price": "widgets=1"}), PolicyCodeUnknown
    )
    check(
        "an unknown metric is refused naming it",
        unknown == {"unknown_codes": ["widgets"]},
        str(unknown),
    )
    body = parse_policy({"max_price": {"request": "0.10", "completion": 2}})
    merged = with_header_bid(body, header_bid({"x-max-price-request": "0.07"}))
    check(
        "headers and the body are one source: each cap the lower",
        merged is not None
        and merged.max_price is not None
        and merged.max_price.request == Decimal("0.07")
        and dict(merged.max_price.per_unit) == {"tokens_out": Decimal("0.000002")},
        str(merged),
    )
    raised = with_header_bid(body, header_bid({"x-max-price-request": "0.50"}))
    check(
        "a header stating more than the body lowers nothing",
        raised is not None
        and raised.max_price is not None
        and raised.max_price.request == Decimal("0.10"),
    )


# ── Narrowing never raises a ceiling ─────────────────────────────────────────

_AMOUNTS = st.integers(1, 50).map(lambda n: Decimal(n) / 100)
_PRICES = st.builds(
    lambda request, out: MaxPrice(
        () if out is None else (("tokens_out", out),), request
    ),
    st.none() | _AMOUNTS,
    st.none() | _AMOUNTS,
).filter(lambda p: p.request is not None or p.per_unit)


def _layer(
    scope: LayerScope, price: MaxPrice, label: str = "", *, mandatory: bool = False
) -> PolicyLayer:
    return PolicyLayer(
        scope,
        ProviderPolicyBody(max_price=price),
        frozenset({"max_price"}) if mandatory else frozenset(),
        label=label,
    )


def _caps(price: MaxPrice) -> dict[str, Decimal]:
    out = dict(price.per_unit)
    if price.request is not None:
        out["request"] = price.request
    return out


def _refused_above(layers: list[PolicyLayer]) -> list[str]:
    try:
        combine(layers)
    except PolicyNarrowingRefused as exc:
        return exc.errors.get("bid_above_ceiling", [])
    return []


_NARROWED = [0]
_RAISED = [0]


#: The paths the property must take on every run, named — random draws take
#: them only by chance, and a coverage count over random draws fails by chance.
_D = Decimal
_RAISE_UNDER_CEILING = (
    MaxPrice((), _D("0.10")),
    False,
    None,
    [MaxPrice((), _D("0.50"))],
    MaxPrice((), _D("0.20")),
)
_RAISE_PER_UNIT_KEY_DEFAULT = (
    None,
    False,
    MaxPrice((("tokens_out", _D("0.10")),), None),
    [],
    MaxPrice((("tokens_out", _D("0.30")),), None),
)
_RAISE_WITH_NO_CAP = (
    MaxPrice((), _D("0.10")),
    False,
    None,
    [],
    MaxPrice((), _D("0.90")),
)
_REFUSE_ABOVE_MANDATORY = (
    MaxPrice((), _D("0.10")),
    True,
    None,
    [],
    MaxPrice((), _D("0.20")),
)
_REFUSE_ABOVE_CEILING = (
    MaxPrice((), _D("0.10")),
    False,
    None,
    [MaxPrice((), _D("0.15"))],
    MaxPrice((), _D("0.20")),
)
#: How many of the named cases raise a default and fold (the first three).
_NAMED_RAISES = 3


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    org=st.none() | _PRICES,
    org_mandatory=st.booleans(),
    key=st.none() | _PRICES,
    ceilings=st.lists(_PRICES, max_size=3),
    request=st.none() | _PRICES,
)
@example(*_RAISE_UNDER_CEILING)
@example(*_RAISE_PER_UNIT_KEY_DEFAULT)
@example(*_RAISE_WITH_NO_CAP)
@example(*_REFUSE_ABOVE_MANDATORY)
@example(*_REFUSE_ABOVE_CEILING)
def property_caps_bound_and_defaults_yield(
    org: MaxPrice | None,
    org_mandatory: bool,
    key: MaxPrice | None,
    ceilings: list[MaxPrice],
    request: MaxPrice | None,
) -> None:
    """Against a reference: a cap (a mandatory organization ``max_price``, a
    spend ceiling) bounds every source after it; a default (the key's, the
    organization's when not mandatory) is the bid until a narrower source
    states another — higher or lower — and never passes a cap."""
    layers: list[PolicyLayer] = []
    caps: dict[str, tuple[Decimal, str]] = {}
    bids: dict[str, Decimal] = {}
    if org is not None:
        layers.append(_layer(LayerScope.ORG, org, mandatory=org_mandatory))
        bids.update(_caps(org))
        if org_mandatory:
            caps.update({n: (a, "org") for n, a in _caps(org).items()})
    if key is not None:
        layers.append(_layer(LayerScope.KEY, key))
        above_org = sorted(
            f"{n}:org" for n, a in _caps(key).items() if n in caps and a > caps[n][0]
        )
        if above_org:
            assert _refused_above(layers) == above_org, (layers, above_org)
            return
        bids.update(_caps(key))
    for index, ceiling in enumerate(ceilings):
        label = f"ceiling:key:{index}"
        layers.append(_layer(LayerScope.CEILING, ceiling, label))
        for name, amount in _caps(ceiling).items():
            if name not in caps or amount < caps[name][0]:
                caps[name] = (amount, label)
    # The stored layers and ceilings alone always fold: a ceiling never
    # refuses what the organization stated, it lowers it.
    held = _caps_of(combine(layers))
    for name, (amount, _source) in caps.items():
        assert held[name] <= amount, (name, held, caps)
    if request is not None:
        layers.append(_layer(LayerScope.REQUEST, request))
        above = sorted(
            f"{n}:{caps[n][1]}"
            for n, a in _caps(request).items()
            if n in caps and a > caps[n][0]
        )
        if above:
            assert _refused_above(layers) == above, (layers, above)
            return
        for name, amount in _caps(request).items():
            if name in bids and amount > bids[name]:
                _RAISED[0] += 1
            bids[name] = amount
    expected: dict[str, Decimal] = {}
    for name in caps.keys() | bids.keys():
        cap = caps.get(name)
        bid = bids.get(name)
        expected[name] = (
            bid if cap is None or (bid is not None and bid < cap[0]) else cap[0]
        )
    got = _caps_of(combine(layers))
    assert got == expected, (got, expected, layers)
    for name, (amount, _source) in caps.items():
        assert got[name] <= amount, "a cap is never exceeded"
    _NARROWED[0] += 1


def _caps_of(effective) -> dict[str, Decimal]:
    out = dict(effective.max_unit)
    if effective.max_request is not None:
        out["request"] = effective.max_request
    return out


def ceilings_tour() -> None:
    print("\n== caps, defaults and spend ceilings in the fold ==")
    org = _layer(LayerScope.ORG, MaxPrice((), Decimal("1.00")))
    role = _layer(
        LayerScope.CEILING, MaxPrice((), Decimal("0.20")), "ceiling:role:buyer"
    )
    below = combine(
        [org, role, _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.05")))]
    )
    check(
        "a request below the ceiling narrows: the request's bid, its source "
        "the request",
        below.max_request == Decimal("0.05")
        and dict(below.price_sources) == {"request": "request"},
        str(below.price_sources),
    )
    alone = combine([org, role])
    check(
        "the ceiling lowers the organization's default and never refuses it",
        alone.max_request == Decimal("0.20")
        and dict(alone.price_sources) == {"request": "ceiling:role:buyer"},
    )
    errors = refusal(
        lambda: combine(
            [org, role, _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.50")))]
        ),
        PolicyNarrowingRefused,
    )
    check(
        "a request above the ceiling is 403 bid_above_ceiling naming it",
        errors == {"bid_above_ceiling": ["request:ceiling:role:buyer"]},
        str(errors),
    )
    default = _layer(LayerScope.ORG, MaxPrice((), Decimal("0.10")))
    raised = combine(
        [default, role, _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.15")))]
    )
    check(
        "a request raises the organization's default (not mandatory) up to the "
        "ceiling: its bid, its source the request",
        raised.max_request == Decimal("0.15")
        and dict(raised.price_sources) == {"request": "request"},
        str(raised),
    )
    check(
        "stating none, the default is the bid",
        combine([default, role]).max_request == Decimal("0.10"),
    )
    mandatory = _layer(LayerScope.ORG, MaxPrice((), Decimal("0.10")), mandatory=True)
    errors = refusal(
        lambda: combine(
            [mandatory, role, _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.15")))]
        ),
        PolicyNarrowingRefused,
    )
    check(
        "a mandatory organization max_price is a cap: a request above it is "
        "403 bid_above_ceiling naming the organization",
        errors == {"bid_above_ceiling": ["request:org"]},
        str(errors),
    )
    key_raise = combine(
        [default, _layer(LayerScope.KEY, MaxPrice((), Decimal("0.30"))), role]
    )
    check(
        "a key's default replaces the organization's, still held by the ceiling",
        key_raise.max_request == Decimal("0.20")
        and dict(key_raise.price_sources) == {"request": "ceiling:role:buyer"},
        str(key_raise),
    )
    capped = combine(
        [
            org,
            _layer(LayerScope.KEY, MaxPrice((), None, BidEnforcement.CAP)),
        ]
    )
    widened = refusal(
        lambda: combine(
            [
                _layer(
                    LayerScope.ORG,
                    MaxPrice((), Decimal(1), BidEnforcement.CAP),
                    mandatory=True,
                ),
                _layer(LayerScope.REQUEST, MaxPrice((), None, BidEnforcement.ROUTE)),
            ]
        ),
        PolicyNarrowingRefused,
    )
    routed = combine(
        [
            _layer(LayerScope.ORG, MaxPrice((), Decimal(1), BidEnforcement.CAP)),
            _layer(LayerScope.REQUEST, MaxPrice((), None, BidEnforcement.ROUTE)),
        ]
    )
    check(
        "cap enforcement from a mandatory scope stays (a narrower route is a "
        "widening); a default's is the narrowest statement's",
        capped.bid_cap
        and widened == {"policy_widens": ["max_price.enforcement"]}
        and not routed.bid_cap,
        str(widened),
    )
    table = OrgPolicies(
        1,
        None,
        {},
        {},
        {
            "buyer": {
                "USD": StoredCeiling(
                    1, MaxPrice((("tokens_out", Decimal("0.01")),), Decimal("0.10")), 1
                )
            },
            "lead": {"USD": StoredCeiling(2, MaxPrice((), Decimal("0.30")), 1)},
            "free": {
                "USD": StoredCeiling(
                    3, MaxPrice((("tokens_out", Decimal("0.02")),), Decimal("0.20")), 1
                )
            },
            "euro": {"EUR": StoredCeiling(6, MaxPrice((), Decimal("0.05")), 1)},
        },
        {5: {"USD": StoredCeiling(4, MaxPrice((), Decimal("0.25")), 1)}},
    )
    both = table.ceiling_layers(
        None, None, frozenset({"buyer", "lead", "analyst"}), "USD"
    )
    check(
        "roles grant together the most any grants: request 0.30, and no "
        "per-token cap (the lead role states none)",
        len(both) == 1
        and both[0].source == "ceiling:role:buyer+lead"
        and both[0].body.max_price == MaxPrice((), Decimal("0.30")),
        str(both),
    )
    two = table.ceiling_layers(None, 5, frozenset({"buyer", "free"}), "USD")
    check(
        "roles stating a cap each: the highest (0.02 per token, 0.20); the "
        "key's ceiling is a layer of its own",
        [layer.source for layer in two] == ["ceiling:role:buyer+free", "ceiling:key:5"]
        and two[0].body.max_price
        == MaxPrice((("tokens_out", Decimal("0.02")),), Decimal("0.20")),
        str(two),
    )
    check(
        "the compiled key names the ceilings folded",
        table.ceilings_key(None, 5, frozenset({"buyer"}), "USD") == "r1,k4"
        and table.ceilings_key(None, None, frozenset({"analyst"}), "USD") == "-",
    )
    cached = replace(table, generation=3)
    first = ceilings_part(cached, None, 5, frozenset({"buyer"}), "USD", KEYS_DB)
    again = ceilings_part(cached, None, 5, frozenset({"buyer"}), "USD", KEYS_DB)
    check(
        "the ceilings key part is built once per table generation, role set, "
        "app, key and currency (the same object after), and is the table\x27s "
        "own reading; another currency is another part",
        first == "r1,k4"
        and again is first
        and ceilings_part(cached, None, 5, frozenset({"buyer"}), "EUR", KEYS_DB)
        != first
        and ceilings_part(
            replace(table, role_ceilings={}, key_ceilings={}),
            None,
            5,
            frozenset({"buyer"}),
            "USD",
            KEYS_DB,
        )
        == "-",
        f"{first!r} {again!r}",
    )
    mixed = table.ceiling_layers(None, None, frozenset({"buyer", "euro"}), "EUR")
    check(
        "a ceiling binds only requests in its currency: in EUR the buyer's USD "
        "ceiling does not fold, the euro role's does",
        [layer.source for layer in mixed] == ["ceiling:role:euro"]
        and mixed[0].body.max_price == MaxPrice((), Decimal("0.05")),
        str(mixed),
    )
    for label, roles, key_id, currency, named in (
        ("roles", frozenset({"buyer"}), None, "GBP", "ceiling:role:buyer"),
        ("key", frozenset({"analyst"}), 5, "JPY", "ceiling:key:5"),
    ):
        refused = None
        try:
            table.ceiling_layers(None, key_id, roles, currency)
        except PolicyNarrowingRefused as exc:
            refused = exc
        check(
            f"a principal whose {label} ceiling names another currency is "
            f"refused a {currency} request by name (403, fail closed — never "
            "an unbounded bid, never an amount read in another currency)",
            refused is not None
            and refused.errors == {"bid_above_ceiling": [f"currency:{named}"]}
            and table.ceilings_key(None, key_id, roles, currency) != "-",
            "" if refused is None else str(refused.errors),
        )


# ── A stored max_price names its currency ────────────────────────────────────


def currency_tour() -> None:
    print("\n== a stored max_price names its currency ==")
    usd = parse_policy({"max_price": {"request": "0.05", "currency": "USD"}})
    check(
        "a max_price reads its currency and round-trips it",
        usd.max_price == MaxPrice((), Decimal("0.05"), None, "USD")
        and parse_policy(usd.to_json()) == usd
        and usd.to_json() == {"max_price": {"currency": "USD", "request": "0.05"}},
        str(usd.to_json()),
    )
    for raw, why in (
        ("usd", "not an ISO 4217 code as ISO writes it"),
        ("XYZ", "no such currency"),
        ("CHF", "a currency the marketplace does not price in"),
        (12, "not a code"),
    ):
        errors = refusal(
            lambda r=raw: parse_policy(
                {"max_price": {"request": "0.05", "currency": r}}
            ),
            PolicyBodyRefused,
        )
        check(
            f"max_price.currency {raw!r} is refused by name ({why})",
            errors == {"policy": ["max_price.currency"]},
            str(errors),
        )
    errors = refusal(
        lambda: parse_policy({"max_price": {"currency": "USD"}}), PolicyBodyRefused
    )
    check(
        "a currency alone states no price",
        errors == {"policy": ["max_price"]},
        str(errors),
    )
    org_usd = _layer(
        LayerScope.ORG, MaxPrice((), Decimal("0.05"), None, "USD"), mandatory=True
    )
    errors = refusal(lambda: combine([org_usd], currency="EUR"), PolicyNarrowingRefused)
    check(
        "a mandatory max_price in USD refuses a EUR request by name (403 "
        "bid_above_ceiling: currency:org — never an unbounded bid, never 0.05 "
        "read as euros)",
        errors == {"bid_above_ceiling": ["currency:org"]},
        str(errors),
    )
    in_usd = combine(
        [org_usd, _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.01")))],
        currency="USD",
    )
    check(
        "in its own currency it caps as before, and the bid names its currency",
        in_usd.max_request == Decimal("0.01")
        and in_usd.price_currency == "USD"
        and in_usd.to_json()["max_price"] == {"currency": "USD", "request": "0.01"},
        str(in_usd.to_json().get("max_price")),
    )
    default_usd = _layer(LayerScope.ORG, MaxPrice((), Decimal("0.05"), None, "USD"))
    eur = combine([default_usd], currency="EUR")
    check(
        "a default in USD is not a EUR request's bid: nothing folds, no source",
        eur.max_request is None and "max_price" not in dict(eur.sources),
        str(eur),
    )
    errors = refusal(
        lambda: combine(
            [
                org_usd,
                _layer(
                    LayerScope.CEILING,
                    MaxPrice((), Decimal("0.02")),
                    "ceiling:role:buyer",
                ),
                _layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.03"))),
            ],
            currency="EUR",
        ),
        PolicyNarrowingRefused,
    )
    check(
        "the currency refusal and a bid above a ceiling are named together, as "
        "one bid_above_ceiling list",
        errors == {"bid_above_ceiling": ["currency:org", "request:ceiling:role:buyer"]},
        str(errors),
    )
    errors = refusal(
        lambda: combine(
            [_layer(LayerScope.REQUEST, MaxPrice((), Decimal("0.03"), None, "GBP"))],
            currency="USD",
        ),
        PolicyBodyRefused,
    )
    check(
        "a request's own bid in a currency it is not billed in is 400 by name",
        errors == {"policy": ["max_price.currency"]},
        str(errors),
    )
    stored_only = combine(
        [
            org_usd,
            _layer(LayerScope.APP, MaxPrice((), Decimal("0.50"), None, "EUR")),
        ]
    )
    check(
        "stored layers alone fold each currency apart: an app's EUR default is "
        "never compared with the organization's USD cap",
        stored_only.max_request is None and stored_only.price_currency is None,
        str(stored_only),
    )
    errors = refusal(
        lambda: MaxPrice((), Decimal(1), None, "USD").lowered(
            MaxPrice((), Decimal(2), None, "EUR")
        ),
        PolicyBodyRefused,
    )
    check(
        "one source's two statements in different currencies are refused",
        errors == {"policy": ["max_price.currency"]},
        str(errors),
    )
    merged = with_header_bid(
        parse_policy({"max_price": {"request": "0.10", "currency": "EUR"}}),
        header_bid({"x-max-price-request": "0.07"}),
    )
    check(
        "a header bid (no currency: the request's) lowers a body bid and keeps "
        "the body's currency",
        merged is not None
        and merged.max_price == MaxPrice((), Decimal("0.07"), None, "EUR"),
        str(merged),
    )


_CURRENCY = st.sampled_from(["USD", "EUR"])

#: The cross-currency paths, named — each runs every time.
_CAP_IN_ANOTHER_CURRENCY = (
    MaxPrice((), _D("0.10")),
    "USD",
    True,
    None,
    "USD",
    False,
    None,
    "EUR",
)
_DEFAULT_IN_ANOTHER_CURRENCY = (
    MaxPrice((), _D("0.10")), "USD", False, None, "USD", False,
    MaxPrice((), _D("0.90")), "EUR",
)  # fmt: skip
_KEY_CAP_OTHER_ORG_CAP_OWN = (
    MaxPrice((), _D("0.10")), "EUR", True, MaxPrice((), _D("0.05")), "USD", True,
    MaxPrice((), _D("0.20")), "EUR",
)  # fmt: skip
_KEY_DEFAULT_OTHER_UNDER_OWN_CAP = (
    MaxPrice((), _D("0.10")), "EUR", True, MaxPrice((), _D("0.50")), "USD", False,
    None, "EUR",
)  # fmt: skip
_BILLED_IN_NEITHER = (
    MaxPrice((), _D("0.10")), "USD", False, MaxPrice((), _D("0.20")), "EUR", True,
    MaxPrice((), _D("0.30")), "GBP",
)  # fmt: skip


def _stored_errors(call) -> dict[str, list[str]] | None:
    try:
        call()
    except PolicyNarrowingRefused as exc:
        return exc.errors
    return None


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    org=st.none() | _PRICES,
    org_currency=_CURRENCY,
    org_mandatory=st.booleans(),
    key=st.none() | _PRICES,
    key_currency=_CURRENCY,
    key_mandatory=st.booleans(),
    request=st.none() | _PRICES,
    billed=st.sampled_from(["USD", "EUR", "GBP"]),
)
@example(*_CAP_IN_ANOTHER_CURRENCY)
@example(*_DEFAULT_IN_ANOTHER_CURRENCY)
@example(*_KEY_CAP_OTHER_ORG_CAP_OWN)
@example(*_KEY_DEFAULT_OTHER_UNDER_OWN_CAP)
@example(*_BILLED_IN_NEITHER)
def property_caps_fold_per_currency(
    org: MaxPrice | None,
    org_currency: str,
    org_mandatory: bool,
    key: MaxPrice | None,
    key_currency: str,
    key_mandatory: bool,
    request: MaxPrice | None,
    billed: str,
) -> None:
    """A fold for a request billed in ``billed`` is the fold of the layers
    in that currency alone (their amounts read as the request's), except
    that a cap (a mandatory ``max_price``) naming another currency refuses
    the request by name, ahead of any bid above a cap; a default naming
    another currency is not folded at all."""
    layers: list[PolicyLayer] = []
    own: list[PolicyLayer] = []
    unpriced: list[str] = []
    for scope, price, currency, mandatory in (
        (LayerScope.ORG, org, org_currency, org_mandatory),
        (LayerScope.KEY, key, key_currency, key_mandatory),
    ):
        if price is None:
            continue
        layers.append(
            _layer(scope, replace(price, currency=currency), mandatory=mandatory)
        )
        if currency == billed:
            own.append(_layer(scope, price, mandatory=mandatory))
        elif mandatory:
            unpriced.append(f"currency:{scope.value}")
    if request is not None:
        layers.append(_layer(LayerScope.REQUEST, request))
        own.append(_layer(LayerScope.REQUEST, request))
    reference = _stored_errors(lambda: combine(own))
    got = _stored_errors(lambda: combine(layers, currency=billed))
    if unpriced:
        expected = dict(reference or {})
        expected["bid_above_ceiling"] = [
            *sorted(unpriced),
            *expected.get("bid_above_ceiling", []),
        ]
        assert got == expected, (got, expected, layers)
        return
    assert got == reference, (got, reference, layers)
    if got is None:
        folded = combine(layers, currency=billed)
        alone = combine(own)
        assert _caps_of(folded) == _caps_of(alone), (folded, alone)
        assert folded.price_sources == alone.price_sources
        assert folded.sources == alone.sources
        assert folded.bid_cap == alone.bid_cap
        assert folded.price_currency == billed


# ── The worst case bounds the charge ─────────────────────────────────────────

_GRAIN = st.sampled_from([None, Decimal(1), Decimal(1000)])
_PRICE = st.integers(0, 50_000).map(lambda n: str(Decimal(n) / 1000))


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tin=_PRICE,
    tout=_PRICE,
    grain=_GRAIN,
    tokens_in=st.integers(0, 200_000),
    most=st.integers(0, 200_000),
    used=st.floats(0, 1),
)
def property_worst_case_bounds_the_charge(
    tin: str, tout: str, grain: Decimal | None, tokens_in: int, most: int, used: float
) -> None:
    card = _card(1, tin, tout, grain)
    worst = _bids(tokens_in, True).worst_case(_line(card, tokens_in, most), most)
    out = int(most * used)
    lines = split_usage(
        card,
        SplitTerms(550),
        {"tokens_in": Decimal(tokens_in), "tokens_out": Decimal(out)},
        PARTIES,
    )
    charged = total(line.amount for line in lines if line.role is LineRole.CHARGE)
    assert charged <= worst, (charged, worst, out, most)


# ── The budget and stage 7 ───────────────────────────────────────────────────

_BUDGET = [0]
"""How many examples took the budget path (a positive budget the bid pays
for) — the named ones below take it every run; random draws only add."""

#: The budget path, named: 1 000 input tokens at 0.50 / 2.00 per million and a
#: 0.01 bid leave about 4 750 output tokens — ungrained and at a 1 000-token
#: grain.
_BUDGET_UNGRAINED = ("0.5", "2", None, 1_000, Decimal("0.01"), None)
_BUDGET_GRAINED = ("0.5", "2", Decimal(1000), 1_000, Decimal("0.01"), None)
_NAMED_BUDGETS = 2


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tin=_PRICE,
    tout=st.integers(1, 50_000).map(lambda n: str(Decimal(n) / 1000)),
    grain=_GRAIN,
    tokens_in=st.integers(0, 100_000),
    bid=st.integers(0, 10_000).map(lambda n: Decimal(n) / 10_000),
    context=st.none() | st.integers(1, 400_000),
)
@example(*_BUDGET_UNGRAINED)
@example(*_BUDGET_GRAINED)
def property_budget_is_the_most_the_bid_pays_for(
    tin: str,
    tout: str,
    grain: Decimal | None,
    tokens_in: int,
    bid: Decimal,
    context: int | None,
) -> None:
    card = _card(1, tin, tout, grain)
    line = _line(card, tokens_in, 0)
    bids = _bids(tokens_in, False, context=context)
    found = budget_tokens(line, bid, bids)
    most = bids.most_tokens(line)
    if found is None:
        assert (
            bids.worst_case(line, 0) > bid
            or bids.worst_case(line, SP_MIN_OUTPUT_TOKENS) > bid
            or most < SP_MIN_OUTPUT_TOKENS
        ), (bid, most)
        return
    if found == 0:
        assert bids.worst_case(line, most) == bids.worst_case(line, 0)
        return
    assert bids.worst_case(line, found) <= bid
    assert found == most or bids.worst_case(line, found + 1) > bid
    _BUDGET[0] += 1


def stage_seven_tour() -> None:
    print("\n== stage 7: budgets, capped bids, explain's detail ==")
    card = _card(1, "1", "8")  # 1 / 8 per million tokens
    line = _line(card, 1_000, 0)
    policy = replace(
        BASE,
        max_request=Decimal("1.001"),
        price_sources=(("request", "ceiling:role:buyer"),),
    )
    kept, out = price_screen([line], policy, _bids(1_000, False))
    check(
        "no max_tokens and a request bid of 1.001: 1,000 input tokens cost "
        "0.001, so the budget is 125,000 output tokens (1.00 at 8 per million)",
        len(kept) == 1 and not out and kept[0].budget_tokens_out == 125_000,
        str([k.budget_tokens_out for k in kept]),
    )
    kept, out = price_screen([line], policy, _bids(1_000, False, context=4_000))
    check(
        "the budget stops at the deployment's context less the input",
        len(kept) == 1 and kept[0].budget_tokens_out == 3_000,
    )
    tight = replace(
        BASE, max_request=Decimal("0.000001"), price_sources=(("request", "request"),)
    )
    kept, out = price_screen([line], tight, _bids(1_000, False))
    check(
        "a bid that pays for fewer than the minimum output excludes the line",
        not kept
        and len(out) == 1
        and out[0].reason is ExclusionReason.ABOVE_MAX_PRICE
        and out[0].cap == "request",
    )
    capped = replace(
        BASE,
        max_request=Decimal(1),
        bid_cap=True,
        price_sources=(("request", "key"),),
    )
    stated = _line(card, 1_000, 100)
    kept, out = price_screen([stated], capped, _bids(1_000, True, honours=False))
    check(
        "a capped bid excludes an offer whose terms do not honour one",
        not kept and out[0].reason is ExclusionReason.CAP_NOT_HONOURED,
    )
    kept, out = price_screen([stated], capped, _bids(1_000, True, honours=True))
    check("and keeps one whose terms do", len(kept) == 1 and not out)
    unit = replace(
        BASE,
        max_unit=(("tokens_out", Decimal("0.000007")),),
        price_sources=(("tokens_out", "org"),),
    )
    kept, out = price_screen([stated], unit, None)
    detail = exclusion_detail(out[0], {}, unit, REGISTRY) if out else []
    check(
        "a per-unit bid below the price excludes the line; explain names the "
        "cap and the source holding it",
        not kept and detail == ["max_price.tokens_out:org"],
        str(detail),
    )
    excluded = Exclusion(
        1, 1, 1, Stage.PRICE, ExclusionReason.ABOVE_MAX_PRICE, "request"
    )
    check(
        "a per-request exclusion names the ceiling that held the bid",
        exclusion_detail(excluded, {}, policy, REGISTRY)
        == ["max_price.request:ceiling:role:buyer"],
    )


# ── A capped bid ─────────────────────────────────────────────────────────────

_CAPPED_PATHS: dict[str, int] = {"take_on_collected": 0, "platform_absorbed": 0}
"""Which capped-bid paths the property took — the named examples take each
every run (the random draws only add to them)."""


def _book(lines: list[SplitLine]) -> tuple[Decimal, Decimal]:
    debits = total(line.amount for line in lines if line.side is LedgerSide.DEBIT)
    credits = total(line.amount for line in lines if line.side is LedgerSide.CREDIT)
    return debits, credits


def _provider_net(lines: list[SplitLine]) -> Decimal:
    """What the provider is owed over the sale: its payable credits less
    every debit on it (the discounts and bid caps it funds)."""
    owed = total(
        line.amount
        for line in lines
        if line.account is LedgerAccount.PROVIDER_PAYABLE
        and line.side is LedgerSide.CREDIT
    )
    funded = total(
        line.amount
        for line in lines
        if line.account is LedgerAccount.PROVIDER_PAYABLE
        and line.side is LedgerSide.DEBIT
    )
    return PRICING_CONTEXT.subtract(owed, funded)


def _of(lines: list[SplitLine], role: LineRole, metric: str) -> Decimal:
    return total(
        line.amount
        for line in lines
        if line.role is role and line.metric_code == metric
    )


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tin=_PRICE,
    tout=_PRICE,
    grain=_GRAIN,
    take=st.none() | st.integers(0, 10_000),
    listed_base=st.booleans(),
    provider_bps=st.integers(0, 3000),
    platform_bps=st.integers(0, 3000),
    tokens_in=st.integers(0, 300_000),
    tokens_out=st.integers(0, 300_000),
    share=st.integers(0, 150),
)
# The audit's case: take 20 %, list 1.00, the bid half the charge — the take
# is a share of the 0.50 collected, not of the 1.00 listed.
@example(
    tin="0",
    tout="1",
    grain=None,
    take=2000,
    listed_base=False,
    provider_bps=0,
    platform_bps=0,
    tokens_in=0,
    tokens_out=1_000_000,
    share=50,
)
# The same under a LIST take base: a capped line's take is on what was
# collected all the same.
@example(
    tin="0",
    tout="1",
    grain=None,
    take=2000,
    listed_base=True,
    provider_bps=0,
    platform_bps=0,
    tokens_in=0,
    tokens_out=1_000_000,
    share=10,
)
# Found by the property: a spread line whose provider-funded discount (on
# the granular list) passes the provider's own price (billed as measured) is
# below zero while the other is above: the provider funds the cap only down
# to what the SALE leaves it owed (zero), never line by line past it.
@example(
    tin="0.001",
    tout="0.001",
    grain=Decimal(1000),
    take=None,
    listed_base=False,
    provider_bps=6,
    platform_bps=0,
    tokens_in=1,
    tokens_out=2,
    share=0,
)
# Spread pricing (the provider owed half the list) and a bid of a tenth of
# the charge: the provider funds up to what it is owed, the platform the rest.
@example(
    tin="1",
    tout="1",
    grain=None,
    take=None,
    listed_base=False,
    provider_bps=2000,
    platform_bps=0,
    tokens_in=1_000_000,
    tokens_out=1_000_000,
    share=10,
)
def property_capped_bid_is_funded_never_below_zero(
    tin: str,
    tout: str,
    grain: Decimal | None,
    take: int | None,
    listed_base: bool,
    provider_bps: int,
    platform_bps: int,
    tokens_in: int,
    tokens_out: int,
    share: int,
) -> None:
    card = _card(1, tin, tout, grain, provider=take is None)
    terms = SplitTerms(
        take,
        TakeBase.LIST if listed_base else TakeBase.DISCOUNTED,
        DiscountTerms(provider_bps, platform_bps),
    )
    metrics = {"tokens_in": Decimal(tokens_in), "tokens_out": Decimal(tokens_out)}
    lines = split_usage(card, terms, metrics, PARTIES)
    actual = total(line.amount for line in lines if line.role is LineRole.CHARGE)
    bid = ledger_bid(
        PRICING_CONTEXT.divide(
            PRICING_CONTEXT.multiply(actual, Decimal(share)), Decimal(100)
        )
    )
    capped = split_usage(card, terms, metrics, PARTIES, cap=bid)
    charged = total(line.amount for line in capped if line.role is LineRole.CHARGE)
    funded = total(line.amount for line in capped if line.role is LineRole.BID_CAP)
    assert charged == min(actual, bid), (charged, actual, bid)
    assert funded == max(Decimal(0), actual - bid), (funded, actual, bid)
    assert all(line.amount >= 0 for line in capped)
    assert quantize_for_ledger(charged) == charged
    before, after = _book(lines), _book(capped)
    assert before[0] == before[1], before
    assert after[0] == after[1], (before, after)
    # A cap never takes the provider below zero over the sale — nor below
    # what the uncapped sale left it, when the terms already did (a spread
    # line whose provider-funded discount passes its own ungranular price).
    assert _provider_net(capped) >= min(_provider_net(lines), Decimal(0)), (
        _provider_net(capped),
        _provider_net(lines),
    )
    for line in capped:
        if line.role is not LineRole.BID_CAP:
            continue
        assert line.side is LedgerSide.DEBIT
        assert (
            line.account is LedgerAccount.PROVIDER_PAYABLE
            and line.party_org_id == PARTIES.provider_org_id
        ) or (line.account is LedgerAccount.PROMO_EXPENSE and line.party_org_id is None)
        if line.account is LedgerAccount.PROMO_EXPENSE:
            _CAPPED_PATHS["platform_absorbed"] += 1
    if take is not None and actual > bid:
        rate = PRICING_CONTEXT.divide(Decimal(take), Decimal(10_000))
        for metric in metrics:
            if not _of(capped, LineRole.BID_CAP, metric):
                continue
            # A capped line's take is the rate times what was collected on it.
            collected = _of(capped, LineRole.CHARGE, metric)
            assert _of(capped, LineRole.REVENUE, metric) == quantize_for_ledger(
                PRICING_CONTEXT.multiply(collected, rate)
            ), (metric, collected, _of(capped, LineRole.REVENUE, metric))
            _CAPPED_PATHS["take_on_collected"] += 1


# ── Price locks ──────────────────────────────────────────────────────────────


def locks_tour() -> None:
    print("\n== price locks ==")
    prices = SpotPrices(
        41,
        3,
        _AT,
        (("tokens_out", Decimal("0.0000070")),),
        (("tokens_out", Decimal("0.0000050")),),
    )
    ask = SpotAsk(prices, 5, _AT, _AT, "USD")
    with override_setting("DEBUG", True):
        lock = issue_lock(12, 34, 77, ask, _AT)
        read = read_lock(lock.token)
        check(
            "a lock reads back: organization, key, offer, tick, digest, expiry",
            (read.org_id, read.key_id, read.offer_id, read.tick_id) == (12, 34, 77, 41)
            and read.digest == prices_digest(prices)
            and read.expires_at == lock.expires_at,
        )
        check(
            "a session's lock names key 0",
            read_lock(issue_lock(12, None, 77, ask, _AT).token).key_id == 0,
        )
        # Issued 0.9 s into a second with a 1 s TTL: whole seconds would cut
        # it to 0.1 s; the expiry keeps the TTL, rounded up to the millisecond.
        promised = _AT + timedelta(milliseconds=1900, microseconds=1)
        short = read_lock(issue_lock(12, 34, 77, ask, promised).token)
        check(
            "a lock's expiry is never before the promised instant, and at most a "
            "millisecond after it",
            promised <= short.expires_at < promised + timedelta(milliseconds=1),
            short.expires_at.isoformat(),
        )
        flipped = (
            lock.token[:-2] + ("A" if lock.token[-2] != "A" else "B") + lock.token[-1]
        )
        for name, token in (
            ("an altered token", flipped),
            ("garbage", "not-a-lock"),
            ("an empty one", ""),
            ("an over-long one", "x" * 600),
        ):
            try:
                read_lock(token)
                reason = ""
            except PriceLockInvalid as exc:
                reason = exc.reason.value
            check(f"{name} is refused as malformed", reason == "malformed", reason)
    other = SpotPrices(41, 3, _AT, (("tokens_out", Decimal("0.000007")),))
    check(
        "the digest names the prices exactly (a tick at other prices, or the "
        "same without its provider prices, is not the one locked)",
        prices_digest(prices) != prices_digest(other)
        and prices_digest(prices) == prices_digest(prices),
    )
    check("a lock's id is 32 hex digits", len(lock_id("abc")) == 32)


def main() -> bool:
    print("=" * 64)
    print("marketplace — bids and price locks (pure)")
    print("=" * 64)
    headers_tour()
    ceilings_tour()
    property_caps_bound_and_defaults_yield()
    # The named examples run every time: at least these took the raise path
    # and folded; the random draws only add to them.
    # pinned: _RAISE_UNDER_CEILING, _RAISE_PER_UNIT_KEY_DEFAULT, _RAISE_WITH_NO_CAP
    raised = _NARROWED[0] >= _NAMED_RAISES and _RAISED[0] >= _NAMED_RAISES
    check(
        "a cap (mandatory, ceiling) is never exceeded; a default yields to a "
        "narrower bid up to the caps and no further (Hypothesis)",
        raised,
        f"{_NARROWED[0]} folded, {_RAISED[0]} defaults raised",
    )
    currency_tour()
    property_caps_fold_per_currency()
    check(
        "caps fold per currency: a fold is its currency's layers alone, a cap "
        "in another currency refuses the request by name, a default in "
        "another is not folded (Hypothesis; the cross-currency paths named)",
        True,
    )
    # Every example of this property takes its one path, so a count of them
    # protected nothing: reaching the check is the property holding.
    property_worst_case_bounds_the_charge()
    check(
        "the worst case at max_tokens bounds the charge of any output within it",
        True,
    )
    property_budget_is_the_most_the_bid_pays_for()
    # pinned: _BUDGET_UNGRAINED, _BUDGET_GRAINED
    budgeted = _BUDGET[0] >= _NAMED_BUDGETS
    check(
        "the budget is the most output the bid pays for (the named budget "
        "examples take the positive-budget path every run)",
        budgeted,
        f"{_BUDGET[0]} examples took the budget path",
    )
    stage_seven_tour()
    property_capped_bid_is_funded_never_below_zero()
    # pinned: the take-20% examples under a discounted and a LIST base (two
    # collected takes) and the spread-pricing, tenth-of-the-charge example
    # (the platform absorbs the rest)
    paths = (
        _CAPPED_PATHS["take_on_collected"] >= 2
        and _CAPPED_PATHS["platform_absorbed"] >= 1
    )
    check(
        "a capped bid charges min(actual, bid), the take is a share of what is "
        "collected, the provider funds the excess up to what it is owed and the "
        "platform any rest, the set balances (Hypothesis; the named examples "
        "take the collected-take and platform-absorbed paths every run)",
        paths,
        str(_CAPPED_PATHS),
    )
    locks_tour()
    return finish()


if __name__ == "__main__":
    run_main(main)
