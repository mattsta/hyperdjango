"""Customer routing policy, pure: the language, combination and compile
(``services.marketplace.routing``) over the attribute masks of
``services.marketplace.attribute_bits``.

Against a registry built in memory (four groups, four regions — two in Asia
— three jurisdictions, one certification, two parameters):

  - **the language**: OpenRouter's spellings (``max_price.prompt`` per
    million tokens, ``sort: "throughput"``, a bare number for a percentile)
    read to exactly the policy the marketplace's own spelling states, and
    compile identically; an unknown field, a malformed value, a price that is
    not a decimal is a 400 naming it; ``parse(to_json(p)) == p`` for any
    policy (Hypothesis);
  - **the user's examples**: "zero-training providers only"
    (``data_collection: deny``) routes only to the ``never`` deployment of
    three (never / opt_out / always); "no providers in Asia" excludes a
    deployment that processes in us-east AND ap-northeast, by the continent,
    by the group and by the country alike; "EU processing only" excludes a
    deployment that also processes in the US; a deployment that declared no
    policy is ``attributes_unknown`` to any constraining policy and routable
    under none;
  - **combination**: allow sets intersect, deny and requirement sets
    unite, restrictive booleans OR, ordered minima take the max, caps the
    min, preferences are the narrowest scope's — table-driven; a narrower
    scope stating a weaker restriction is 403 ``policy_widens`` (a bid above
    a mandatory outer ``max_price`` ``bid_above_ceiling``, naming the cap's
    source; one not mandatory is a default the request may raise), another
    value of a mandatory preference 403 ``policy_field_mandatory``, an empty
    intersection 409 ``policy_unsatisfiable``; Hypothesis: whenever an
    organization policy and a request policy combine, every deployment the
    combination admits the organization's alone admits too — a request
    narrows, never widens;
  - **compile = reference**: for random deployment promises and random
    policies, the compiled mask check admits exactly the deployments a
    brute-force evaluator written over the dataclasses admits (the spec's
    semantics, processing-anywhere regions included) — the named examples
    (empty, zdr admitting and refusing, no-Asia with a parameter) every run,
    random draws beside them;
  - **every stage never widens** (Hypothesis): organization, app, key and
    request layers folded one at a time — each outer layer's stated
    preferences and ``max_price`` mandatory — and each fold run through ``screen``,
    ``price_screen`` and ``rank``: the candidates under one more layer are a
    subset of those without it at the masks, provider lists and pin, context
    floor, price caps and ``order`` without fallbacks alike;
  - **registry growth**: a mask built from a registry one region and one
    jurisdiction wider than the compile's is never admitted by the stale
    compile where the current one refuses it (Hypothesis) — the compile
    carries its registry's width and excludes a wider mask as unknown, and an
    allow list forbids the continents no allowed region is on;
  - **codes**: an unknown region, certification, parameter, provider or
    metric is a 400 naming every one of them together; a provider predicate
    naming offer attributes compiles to masks the matcher decides first.

Run: uv run hyper-test marketplace_routing_compile

Peak RSS: small (pure; one in-memory registry, Hypothesis ≤ 600 examples a
property).
"""

# hyper-test: unit

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from services.marketplace.attribute_bits import (
    ATTESTATION_ORDER,
    QUANT_ORDER,
    AttributeRegistry,
    attestation_codes,
    build_registry,
    cert_code,
    country_code,
    deployment_mask,
    fixed_codes,
    group_code,
    jurisdiction_code,
    param_code,
    region_code,
)
from services.marketplace.candidates import price_screen, rank, screen
from services.marketplace.market import (
    USAGE_METER,
    QuoteLine,
    declared_usage,
    loaded_card,
    usage_rows,
)
from services.marketplace.models import (
    Attestation,
    AttributeBit,
    Continent,
    DeploymentPolicy,
    Moderation,
    Predicate,
    PredicatePhase,
    PriceParty,
    PromptRetention,
    Quantization,
    RateCard,
    RateCardPrice,
    Region,
    RegionGroup,
    TrainingUse,
)
from services.marketplace.perf_board import perf_front
from services.marketplace.policy import RequestFacts, compile_predicate
from services.marketplace.routing import (
    PREFERENCE_FIELDS,
    CompiledRoutingPolicy,
    EffectivePolicy,
    ExclusionReason,
    LayerScope,
    PolicyBodyRefused,
    PolicyCodeUnknown,
    PolicyLayer,
    PolicyNarrowingRefused,
    PolicyUnsatisfiable,
    ProviderPolicyBody,
    RoutingPolicyRefused,
    check_mandatory,
    combine,
    compile_policy,
    parse_policy,
    resolve_region_code,
)

AT = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)

GROUPS = ("us", "eu", "eea", "asia")
REGIONS: tuple[tuple[int, str, str, Continent, tuple[str, ...]], ...] = (
    (1, "us-east", "US", Continent.NA, ("us",)),
    (2, "eu-west", "IE", Continent.EU, ("eu", "eea")),
    (3, "ap-northeast", "JP", Continent.AS, ("asia",)),
    (4, "ap-southeast", "SG", Continent.AS, ("asia",)),
)
JURISDICTIONS = ("US", "IE", "JP")
CERTS = ("soc2",)
PARAMS = ("tools", "json_schema")
PROVIDERS = {"acme": 1, "globex": 2}


def registry() -> AttributeRegistry:
    """The registry the tests compile against, built as the verbs would
    allocate it."""
    codes = [
        *fixed_codes(),
        *(group_code(g) for g in GROUPS),
        *(
            c
            for _, code, cc, _, _ in REGIONS
            for c in (region_code(code), country_code(cc))
        ),
        *(jurisdiction_code(j) for j in JURISDICTIONS),
        *(
            c
            for cert in CERTS
            for c in (cert_code(cert), *attestation_codes(cert_code(cert)))
        ),
        *(param_code(p) for p in PARAMS),
    ]
    return _built(1, codes, REGIONS)


def _built(
    generation: int,
    codes: list[str],
    regions: tuple[tuple[int, str, str, Continent, tuple[str, ...]], ...],
) -> AttributeRegistry:
    unique = list(dict.fromkeys(codes))
    return build_registry(
        generation,
        [AttributeBit(code=code, bit=i) for i, code in enumerate(unique)],
        [
            Region(id=rid, code=code, country=cc, continent=cont, groups=list(groups))
            for rid, code, cc, cont, groups in regions
        ],
        [RegionGroup(code=g) for g in GROUPS],
    )


REGISTRY = registry()

GROWN_REGION = (5, "us-west-9", "US", Continent.NA, ("us",))
GROWN_JURISDICTION = "CN"


def grown_registry() -> AttributeRegistry:
    """:data:`REGISTRY` as another process grew it moments later: one region
    in North America and one jurisdiction, their bits allocated after every
    bit of :data:`REGISTRY` (in order, never reused)."""
    codes = [
        *REGISTRY.bits,
        region_code(GROWN_REGION[1]),
        jurisdiction_code(GROWN_JURISDICTION),
    ]
    return _built(2, codes, (*REGIONS, GROWN_REGION))


GROWN = grown_registry()


@dataclass(frozen=True, slots=True)
class Promise:
    """A deployment's promise, as the reference evaluator reads it."""

    declared: bool
    training: TrainingUse
    retention: PromptRetention
    quant: Quantization
    regions: tuple[int, ...]
    jurisdiction: str
    certs: tuple[str, ...]
    params: tuple[str, ...]
    attested: tuple[tuple[str, Attestation], ...] = ()

    def policy(self) -> DeploymentPolicy | None:
        if not self.declared:
            return None
        return DeploymentPolicy(
            id=1,
            deployment_id=1,
            training_use=self.training,
            prompt_retention=self.retention,
            retention_days=30 if self.retention is PromptRetention.BOUNDED else None,
            operator_jurisdiction=self.jurisdiction,
            processing_region_ids=list(self.regions),
            certifications=list(self.certs),
            moderation=Moderation.NONE,
            supported_parameters=list(self.params),
            attestation={claim: level.value for claim, level in self.attested},
            evidence={},
            attested_until=AT + timedelta(days=1) if self.attested else None,
            valid_from=AT - timedelta(days=1),
        )

    def mask(self) -> int:
        return deployment_mask(self.policy(), self.quant, REGISTRY, AT)

    def mask_in(self, registry: AttributeRegistry) -> int:
        """The mask a rebuild reading ``registry`` writes for it."""
        return deployment_mask(self.policy(), self.quant, registry, AT)


def body(raw: dict[str, JSONValue]) -> ProviderPolicyBody:
    return parse_policy(raw)


def compiled(
    *raws: dict[str, JSONValue], used: tuple[str, ...] = ()
) -> CompiledRoutingPolicy:
    layers = [
        PolicyLayer(scope, body(raw))
        for scope, raw in zip(
            (LayerScope.ORG, LayerScope.APP, LayerScope.KEY, LayerScope.REQUEST),
            raws,
            strict=False,
        )
    ]
    return compile_policy(combine(layers), REGISTRY, PROVIDERS, used_parameters=used)


def refusal(call, kind: type[RoutingPolicyRefused]) -> dict[str, list[str]]:
    try:
        call()
    except kind as exc:
        return exc.errors
    except RoutingPolicyRefused as exc:
        return {"wrong-kind:" + type(exc).__name__: [str(exc)]}
    return {}


# ── The reference evaluator (the spec's semantics, over the dataclasses) ────


def _region_matches(code: str, region_id: int) -> bool:
    found = resolve_region_code(code, REGISTRY)
    return found is not None and region_id in found.region_ids


def _level(p: Promise, claim: str) -> Attestation:
    return dict(p.attested).get(claim, Attestation.SELF)


def reference_admits(eff: EffectivePolicy, p: Promise, used: tuple[str, ...]) -> bool:
    """Whether a deployment promising ``p`` meets ``eff`` — written
    directly from the policy language, no masks."""
    needs_params = eff.require_parameters and bool(used)
    if eff.constrains_attributes or needs_params:
        if not p.declared:
            return False
    else:
        return True
    claims: list[str] = []
    if eff.zdr:
        if p.retention is not PromptRetention.NONE:
            return False
        claims.append("prompt_retention")
    if eff.data_collection_deny:
        if p.training is not TrainingUse.NEVER:
            return False
        claims.append("training_use")
    if eff.min_quantization is not None:
        if p.quant is Quantization.UNKNOWN:
            return False
        if QUANT_ORDER.index(p.quant) > QUANT_ORDER.index(eff.min_quantization):
            return False
    if eff.quantizations is not None and p.quant not in eff.quantizations:
        return False
    for cert in eff.certifications:
        if cert not in p.certs:
            return False
        claims.append(cert_code(cert))
    rank = ATTESTATION_ORDER.index(eff.min_attestation)
    if any(ATTESTATION_ORDER.index(_level(p, c)) < rank for c in claims):
        return False
    for code in eff.region_deny:
        if any(_region_matches(code, r) for r in p.regions):
            return False
    for listed in eff.region_allow:
        if not all(any(_region_matches(code, r) for code in listed) for r in p.regions):
            return False
    if eff.jurisdiction_allow is not None and (
        p.jurisdiction not in eff.jurisdiction_allow
        or p.jurisdiction in eff.jurisdiction_deny
    ):
        return False
    if p.jurisdiction in eff.jurisdiction_deny:
        return False
    return not needs_params or set(used) <= set(p.params)


# ── The language ─────────────────────────────────────────────────────────────


def test_openrouter_spelling_is_the_same_policy() -> None:
    openrouter = body(
        {
            "order": ["acme"],
            "allow_fallbacks": False,
            "data_collection": "deny",
            "zdr": True,
            "quantizations": ["fp8", "bf16"],
            "sort": "throughput",
            "max_price": {"prompt": 1, "completion": 2.5, "request": "0.01"},
            "preferred_min_throughput": 50,
            "preferred_max_latency": {"p90": 3},
        }
    )
    ours = body(
        {
            "order": ["acme"],
            "allow_fallbacks": False,
            "data_collection": "deny",
            "zdr": True,
            "quantizations": ["bf16", "fp8"],
            "sort": {"by": "throughput", "partition": "model"},
            "max_price": {
                "per_metric": {
                    "tokens_in": {"amount": "1", "unit": "M_tokens"},
                    "tokens_out": "0.0000025",
                },
                "request": "0.010",
            },
            "preferred_min_throughput": {"p50": 50.0},
            "preferred_max_latency": {"p90": 3.0},
        }
    )
    check("OpenRouter's spelling reads to the marketplace's policy", openrouter == ours)
    check(
        "a price per million tokens is kept per token, exactly",
        dict(openrouter.max_price.per_unit if openrouter.max_price else ())
        == {"tokens_in": Decimal("0.000001"), "tokens_out": Decimal("0.0000025")},
        str(openrouter.max_price),
    )
    a = compile_policy(
        combine([PolicyLayer(LayerScope.REQUEST, openrouter)]), REGISTRY, PROVIDERS
    )
    b = compile_policy(
        combine([PolicyLayer(LayerScope.REQUEST, ours)]), REGISTRY, PROVIDERS
    )
    check("and compiles identically", a == b)
    check(
        "its canonical form reads back to it",
        parse_policy(openrouter.to_json()) == openrouter,
        str(openrouter.to_json()),
    )


def test_malformed_bodies_are_refused_by_name() -> None:
    cases: tuple[tuple[str, dict[str, JSONValue], str], ...] = (
        ("an unknown field", {"zdr": True, "fastest": True}, "fastest"),
        ("a non-boolean zdr", {"zdr": "yes"}, "zdr"),
        ("an unknown quantization", {"quantizations": ["fp7"]}, "quantizations"),
        ("unknown as a minimum", {"min_quantization": "unknown"}, "min_quantization"),
        ("a negative price", {"max_price": {"prompt": -1}}, "max_price.prompt"),
        (
            "a price that is not a number",
            {"max_price": {"prompt": "cheap"}},
            "max_price.prompt",
        ),
        (
            "a NaN percentile",
            {"preferred_max_latency": {"p50": float("nan")}},
            "preferred_max_latency.p50",
        ),
        ("an empty allow list", {"regions": {"allow": []}}, "regions.allow"),
        ("a region filter with neither", {"regions": {}}, "regions"),
        ("two pins", {"pin": {"provider": "acme", "offer_id": 3}}, "pin"),
        (
            "weights on a price sort",
            {"sort": {"by": "price", "weights": {"price": 1}}},
            "sort.weights",
        ),
        (
            "a partition v1 does not take",
            {"sort": {"by": "price", "partition": "none"}},
            "sort.partition",
        ),
        ("a duplicated provider", {"only": ["acme", "acme"]}, "only"),
    )
    for label, raw, field in cases:
        errors = refusal(lambda raw=raw: parse_policy(raw), PolicyBodyRefused)
        check(
            f"{label} is a 400 naming {field}",
            field in errors.get("policy", []),
            str(errors),
        )
    check(
        "a policy that is not an object is refused",
        bool(refusal(lambda: parse_policy(["zdr"]), PolicyBodyRefused)),
    )
    errors = refusal(
        lambda: parse_policy({"max_price": {"per_metric": {"widgets": "1"}}}),
        PolicyCodeUnknown,
    )
    check(
        "a price of a metric the catalog does not know names it",
        errors == {"unknown_codes": ["widgets"]},
        str(errors),
    )


# ── The user's examples ──────────────────────────────────────────────────────


BASE = Promise(
    declared=True,
    training=TrainingUse.NEVER,
    retention=PromptRetention.NONE,
    quant=Quantization.FP8,
    regions=(1,),
    jurisdiction="US",
    certs=(),
    params=(),
)
"""A deployment in us-east promising no training and no retention, fp8."""


def test_zero_training_only() -> None:
    policy = compiled({"data_collection": "deny"})
    never = replace(BASE, training=TrainingUse.NEVER)
    opt_out = replace(BASE, training=TrainingUse.OPT_OUT)
    always = replace(BASE, training=TrainingUse.ALWAYS)
    silent = replace(BASE, declared=False)
    check(
        "zero-training only: the never deployment routes",
        policy.mask_exclusion(never.mask()) is None,
    )
    check(
        "opt_out and always are missing the attribute",
        policy.mask_exclusion(opt_out.mask()) is ExclusionReason.ATTRIBUTES_MISSING
        and policy.mask_exclusion(always.mask()) is ExclusionReason.ATTRIBUTES_MISSING,
    )
    check(
        "a deployment that promised nothing is attributes_unknown",
        policy.mask_exclusion(silent.mask()) is ExclusionReason.ATTRIBUTES_UNKNOWN,
    )
    open_policy = compiled({"sort": "price"})
    check(
        "and routable under a policy that asks nothing of a promise",
        open_policy.mask_exclusion(silent.mask()) is None
        and open_policy.mask_exclusion(always.mask()) is None,
    )


def test_no_providers_in_asia() -> None:
    virginia = replace(BASE, regions=(1,))
    virginia_and_tokyo = replace(BASE, regions=(1, 3))
    dublin = replace(BASE, regions=(2,), jurisdiction="IE")
    for spelling in ("continent:AS", "asia", "group:asia"):
        policy = compiled({"regions": {"deny": [spelling]}})
        check(
            f"no providers in Asia ({spelling}): a deployment that might process "
            "in Tokyo is excluded",
            policy.mask_exclusion(virginia_and_tokyo.mask())
            is ExclusionReason.ATTRIBUTES_FORBIDDEN,
        )
        check(
            f"({spelling}) Virginia and Dublin alone route",
            policy.mask_exclusion(virginia.mask()) is None
            and policy.mask_exclusion(dublin.mask()) is None,
        )
    japan = compiled({"regions": {"deny": ["JP"]}})
    check(
        "the country spelling excludes it too",
        japan.mask_exclusion(virginia_and_tokyo.mask()) is not None,
    )
    eu_only = compiled({"regions": {"allow": ["continent:EU"]}})
    check(
        "EU processing only admits Dublin",
        eu_only.mask_exclusion(dublin.mask()) is None,
    )
    check(
        "and excludes a deployment that also processes outside the EU",
        eu_only.mask_exclusion(replace(BASE, regions=(1, 2)).mask()) is not None,
    )


# ── Combination ──────────────────────────────────────────────────────────────


def _effective(
    *raws: dict[str, JSONValue], mandatory: frozenset[str] | set[str] = frozenset()
) -> EffectivePolicy:
    """The organization's policy ``raws[0]`` (``mandatory`` the fields it made
    mandatory, those it states) folded with request policies ``raws[1:]``."""
    outer = body(raws[0])
    return combine(
        [PolicyLayer(LayerScope.ORG, outer, frozenset(mandatory) & outer.stated())]
        + [PolicyLayer(LayerScope.REQUEST, body(r)) for r in raws[1:]]
    )


def test_each_field_class_combines() -> None:
    e = _effective({"only": ["acme", "globex"]}, {"only": ["acme"]})
    check("allow sets intersect", e.only == frozenset({"acme"}))
    e = _effective({"ignore": ["acme"]}, {"ignore": ["globex"]})
    check("deny sets unite", e.ignore == frozenset({"acme", "globex"}))
    e = _effective({"require_certifications": ["soc2"]}, {"zdr": True})
    check(
        "requirements carry through", e.certifications == frozenset({"soc2"}) and e.zdr
    )
    e = _effective({"zdr": True}, {"data_collection": "deny"})
    check("restrictive booleans OR", e.zdr and e.data_collection_deny)
    e = _effective({"min_quantization": "fp8"}, {"min_quantization": "fp16"})
    check("ordered minima take the stricter", e.min_quantization is Quantization.FP16)
    e = _effective({"min_attestation": "self"}, {"min_attestation": "third_party"})
    check(
        "attestation minima take the stricter",
        e.min_attestation is Attestation.THIRD_PARTY,
    )
    e = _effective(
        {"max_price": {"prompt": 3}}, {"max_price": {"prompt": 1, "completion": 4}}
    )
    check(
        "caps take the lower",
        dict(e.max_unit)
        == {"tokens_in": Decimal("0.000001"), "tokens_out": Decimal("0.000004")},
        str(e.max_unit),
    )
    e = _effective(
        {"preferred_min_throughput": 20},
        {"preferred_min_throughput": {"p50": 40, "p90": 10}},
    )
    check(
        "throughput floors take the higher",
        e.min_throughput is not None
        and e.min_throughput.p50 == 40
        and e.min_throughput.p90 == 10,
    )
    e = _effective(
        {"sort": "price", "allow_fallbacks": True},
        {"sort": "latency", "allow_fallbacks": False},
    )
    check(
        "preferences are the narrowest scope's",
        e.sort is not None and e.sort.by.value == "latency" and not e.allow_fallbacks,
    )
    e = _effective(
        {"regions": {"allow": ["continent:EU"]}}, {"regions": {"allow": ["IE"]}}
    )
    check(
        "region allow lists are kept per scope",
        e.region_allow == (("continent:EU",), ("IE",)),
    )
    check(
        "and intersect as regions: EU ∩ Ireland admits Dublin",
        compile_policy(e, REGISTRY, PROVIDERS).mask_exclusion(
            replace(BASE, regions=(2,), jurisdiction="IE").mask()
        )
        is None,
    )
    check(
        "the sources say which scope decided",
        dict(_effective({"zdr": True}, {"sort": "price"}).sources)
        == {"zdr": "org", "sort": "request"},
    )


def test_narrowing_refusals() -> None:
    widen = (
        ({"zdr": True}, {"zdr": False}, "zdr"),
        ({"data_collection": "deny"}, {"data_collection": "allow"}, "data_collection"),
        (
            {"require_parameters": True},
            {"require_parameters": False},
            "require_parameters",
        ),
        ({"min_quantization": "fp16"}, {"min_quantization": "fp8"}, "min_quantization"),
        (
            {"min_attestation": "third_party"},
            {"min_attestation": "self"},
            "min_attestation",
        ),
        (
            {"max_price": {"request": 1, "enforcement": "cap"}},
            {"max_price": {"enforcement": "route"}},
            "max_price.enforcement",
        ),
        (
            {"preferred_max_latency": 2},
            {"preferred_max_latency": 5},
            "preferred_max_latency",
        ),
        (
            {"preferred_min_throughput": 50},
            {"preferred_min_throughput": 10},
            "preferred_min_throughput",
        ),
        ({"peers": {"allow": False}}, {"peers": {"allow": True}}, "peers"),
    )
    for outer, inner, field in widen:
        errors = refusal(
            lambda o=outer, i=inner: _effective(o, i, mandatory={"max_price"}),
            PolicyNarrowingRefused,
        )
        check(
            f"a request widening {field} is a 403 naming it",
            errors == {"policy_widens": [field]},
            str(errors),
        )
    errors = refusal(
        lambda: _effective(
            {"max_price": {"prompt": 1}},
            {"max_price": {"prompt": 2}},
            mandatory={"max_price"},
        ),
        PolicyNarrowingRefused,
    )
    check(
        "a request bidding above the organization's mandatory max_price (a "
        "cap) is a 403 naming the cap and its source (bid_above_ceiling)",
        errors == {"bid_above_ceiling": ["tokens_in:org"]},
        str(errors),
    )
    raised = _effective({"max_price": {"prompt": 1}}, {"max_price": {"prompt": 2}})
    check(
        "the organization's max_price not mandatory is a default: the request "
        "raises it",
        dict(raised.max_unit) == {"tokens_in": Decimal("0.000002")}
        and dict(raised.price_sources) == {"tokens_in": "request"},
        str(raised.max_unit),
    )
    mandatory = combine
    errors = refusal(
        lambda: mandatory(
            [
                PolicyLayer(
                    LayerScope.ORG, body({"sort": "price"}), frozenset({"sort"})
                ),
                PolicyLayer(LayerScope.REQUEST, body({"sort": "latency"})),
            ]
        ),
        PolicyNarrowingRefused,
    )
    check(
        "another value of a mandatory sort is a 403 naming it",
        errors == {"policy_field_mandatory": ["sort"]},
        str(errors),
    )
    same = combine(
        [
            PolicyLayer(LayerScope.ORG, body({"sort": "price"}), frozenset({"sort"})),
            PolicyLayer(LayerScope.REQUEST, body({"sort": "price"})),
        ]
    )
    check("the same value of a mandatory field is taken", same.sort is not None)
    unsat = (
        ({"only": ["acme"]}, {"only": ["globex"]}, "only"),
        ({"only": ["acme"]}, {"ignore": ["acme"]}, "only"),
        ({"quantizations": ["int4"]}, {"min_quantization": "fp8"}, "quantizations"),
        (
            {"jurisdictions": {"allow": ["US"]}},
            {"jurisdictions": {"allow": ["IE"]}},
            "jurisdictions",
        ),
        ({"ignore": ["acme"]}, {"pin": {"provider": "acme"}}, "pin"),
    )
    for outer, inner, field in unsat:
        errors = refusal(lambda o=outer, i=inner: _effective(o, i), PolicyUnsatisfiable)
        check(
            f"an empty {field} combination is a 409 naming it",
            field in errors.get("policy_unsatisfiable", []),
            str(errors),
        )
    errors = refusal(
        lambda: compiled(
            {"regions": {"allow": ["continent:EU"]}}, {"regions": {"allow": ["US"]}}
        ),
        PolicyUnsatisfiable,
    )
    check(
        "EU only ∩ US only is a 409 before any candidate",
        errors == {"policy_unsatisfiable": ["regions"]},
        str(errors),
    )
    errors = refusal(
        lambda: check_mandatory(body({"zdr": True}), ["sort", "fastest"]),
        PolicyBodyRefused,
    )
    check(
        "a mandatory list naming no field is refused by name",
        errors == {"mandatory": ["fastest"]},
        str(errors),
    )
    errors = refusal(
        lambda: check_mandatory(body({"zdr": True}), ["sort"]), PolicyBodyRefused
    )
    check(
        "a mandatory preference the scope does not state is refused",
        errors == {"mandatory": ["sort"]},
        str(errors),
    )


def test_unknown_codes_are_named_together() -> None:
    errors = refusal(
        lambda: compiled(
            {
                "regions": {"deny": ["mars", "continent:AS"]},
                "require_certifications": ["fedramp"],
                "only": ["initrode"],
                "require_parameters": True,
            },
            used=("tools", "telepathy"),
        ),
        PolicyCodeUnknown,
    )
    check(
        "every unknown code is named at once",
        errors
        == {
            "unknown_codes": sorted(
                ["mars", "cert:fedramp", "initrode", "param:telepathy"]
            )
        },
        str(errors),
    )


def test_required_parameters() -> None:
    policy = compiled({"require_parameters": True}, used=("tools",))
    with_tools = replace(BASE, params=("tools",))
    without = replace(BASE, params=("json_schema",))
    check(
        "require_parameters asks for the parameters the request uses",
        policy.mask_exclusion(with_tools.mask()) is None
        and policy.mask_exclusion(without.mask()) is ExclusionReason.ATTRIBUTES_MISSING,
    )
    check(
        "a request using none asks nothing",
        compiled({"require_parameters": True}).require_all == 0,
    )


def test_attestation_minimum() -> None:
    policy = compiled(
        {"require_certifications": ["soc2"], "min_attestation": "platform_verified"}
    )
    verified = replace(
        BASE,
        certs=("soc2",),
        attested=((cert_code("soc2"), Attestation.PLATFORM_VERIFIED),),
    )
    claimed = replace(BASE, certs=("soc2",))
    check(
        "a certification attested by the platform passes",
        policy.mask_exclusion(verified.mask()) is None,
    )
    check(
        "a self-attested one does not",
        policy.mask_exclusion(claimed.mask()) is not None,
    )
    lapsed = verified.policy()
    lapsed_mask = 0
    if lapsed is not None:
        lapsed.attested_until = AT - timedelta(seconds=1)
        lapsed_mask = deployment_mask(lapsed, Quantization.FP8, REGISTRY, AT)
    check(
        "a verification whose attested_until passed reads as self",
        policy.mask_exclusion(lapsed_mask) is ExclusionReason.ATTRIBUTES_MISSING,
    )


def test_provider_and_context_stages() -> None:
    policy = compiled(
        {"only": ["acme"], "pin": {"offer_id": 7}, "max_context_needed": 8000}
    )
    check(
        "a provider outside only is excluded",
        policy.provider_exclusion(2, 7, 1) is ExclusionReason.PROVIDER_NOT_ALLOWED,
    )
    check(
        "a pin mismatch is excluded",
        policy.provider_exclusion(1, 8, 1) is ExclusionReason.PIN_MISMATCH,
    )
    check("the pinned offer passes", policy.provider_exclusion(1, 7, 1) is None)
    check(
        "a context limit below what is needed is excluded; none is no limit",
        policy.context_exclusion(4096, 100) is ExclusionReason.CONTEXT_TOO_SMALL
        and policy.context_exclusion(None, 100) is None
        and policy.context_exclusion(9000, 9500) is ExclusionReason.CONTEXT_TOO_SMALL,
    )


def test_offer_attributes_in_provider_predicates() -> None:
    zdr_only = compile_predicate(
        Predicate(
            id=9,
            code="zdr-deployment",
            phase=PredicatePhase.INPUT,
            offer_require=["retention<=none"],
            offer_forbid=["continent:AS"],
        ),
        None,
        REGISTRY,
    )
    facts = RequestFacts(AT, 5, 1, 1, 1, 100, {}, settled=False)
    check(
        "a predicate naming offer attributes matches the offer that has them",
        zdr_only.matches(facts, 1, BASE.mask()),
    )
    check(
        "and not one missing them or having a forbidden one",
        not zdr_only.matches(
            facts, 1, replace(BASE, retention=PromptRetention.ABUSE_ONLY).mask()
        )
        and not zdr_only.matches(facts, 1, replace(BASE, regions=(3,)).mask()),
    )
    check("it is no longer customer-only (offers differ)", not zdr_only.customer_only)


def test_registry_growth() -> None:
    oregon = replace(BASE, regions=(GROWN_REGION[0],))
    beijing = replace(BASE, jurisdiction=GROWN_JURISDICTION)
    grown_oregon = oregon.mask_in(GROWN)
    grown_beijing = beijing.mask_in(GROWN)
    eu_only = compiled({"regions": {"allow": ["eu"]}})
    check(
        "a compile knows the width of the registry it read, and a mask built "
        "from a newer registry is not one it covers",
        eu_only.known_width == REGISTRY.width
        and not eu_only.covers(grown_oregon)
        and eu_only.covers(BASE.mask_in(GROWN)),
    )
    check(
        "EU processing only, compiled before the region existed, excludes a "
        "deployment in it",
        eu_only.mask_exclusion(grown_oregon) is not None,
    )
    check(
        "by the continent alone, too: the allow list forbids every continent no "
        "allowed region is on (fixed bits, always allocated)",
        replace(eu_only, known_width=GROWN.width).mask_exclusion(grown_oregon)
        is ExclusionReason.ATTRIBUTES_FORBIDDEN,
    )
    no_cn = compiled({"jurisdictions": {"deny": [GROWN_JURISDICTION]}})
    check(
        "a jurisdiction denied before any deployment declared it: the first "
        "that does is excluded as unknown, never admitted",
        no_cn.mask_exclusion(grown_beijing) is ExclusionReason.ATTRIBUTES_UNKNOWN,
    )
    recompiled = compile_policy(
        combine(
            [PolicyLayer(LayerScope.ORG, body({"jurisdictions": {"deny": ["CN"]}}))]
        ),
        GROWN,
        PROVIDERS,
    )
    check(
        "and forbidden once compiled against the registry that holds it",
        recompiled.covers(grown_beijing)
        and recompiled.mask_exclusion(grown_beijing)
        is ExclusionReason.ATTRIBUTES_FORBIDDEN,
    )
    check(
        "a policy asking nothing of a promise admits any mask, however new",
        compiled({"sort": "price"}).mask_exclusion(grown_oregon) is None,
    )


# ── Properties ───────────────────────────────────────────────────────────────

REGION_POOL = (
    "continent:EU",
    "continent:AS",
    "continent:NA",
    "asia",
    "eu",
    "us",
    "US",
    "JP",
    "IE",
    "region:us-east",
    "ap-northeast",
    "group:eea",
    "SG",
)

raw_policies = st.fixed_dictionaries(
    {},
    optional={
        "data_collection": st.sampled_from(["allow", "deny"]),
        "zdr": st.booleans(),
        "quantizations": st.lists(
            st.sampled_from([q.value for q in Quantization]),
            min_size=1,
            max_size=3,
            unique=True,
        ),
        "min_quantization": st.sampled_from([q.value for q in QUANT_ORDER]),
        "regions": st.one_of(
            st.fixed_dictionaries(
                {
                    "allow": st.lists(
                        st.sampled_from(REGION_POOL),
                        min_size=1,
                        max_size=3,
                        unique=True,
                    )
                }
            ),
            st.fixed_dictionaries(
                {
                    "deny": st.lists(
                        st.sampled_from(REGION_POOL),
                        min_size=1,
                        max_size=3,
                        unique=True,
                    )
                }
            ),
        ),
        "jurisdictions": st.fixed_dictionaries(
            {
                "allow": st.lists(
                    st.sampled_from(JURISDICTIONS), min_size=1, max_size=2, unique=True
                )
            }
        ),
        "require_certifications": st.just(["soc2"]),
        "min_attestation": st.sampled_from([a.value for a in Attestation]),
        "require_parameters": st.booleans(),
        "only": st.lists(
            st.sampled_from(sorted(PROVIDERS)), min_size=1, max_size=2, unique=True
        ),
        "sort": st.sampled_from(["price", "latency", "throughput", "balanced"]),
        "max_price": st.fixed_dictionaries(
            {"prompt": st.integers(0, 50), "completion": st.integers(0, 50)}
        ),
    },
)

promises = st.builds(
    Promise,
    declared=st.booleans(),
    training=st.sampled_from(list(TrainingUse)),
    retention=st.sampled_from(list(PromptRetention)),
    quant=st.sampled_from(list(Quantization)),
    regions=st.lists(
        st.sampled_from([r[0] for r in REGIONS]), min_size=1, max_size=3, unique=True
    ).map(tuple),
    jurisdiction=st.sampled_from(JURISDICTIONS),
    certs=st.sampled_from([(), ("soc2",)]),
    params=st.lists(st.sampled_from(PARAMS), max_size=2, unique=True).map(tuple),
    attested=st.lists(
        st.tuples(
            st.sampled_from(["training_use", "prompt_retention", cert_code("soc2")]),
            st.sampled_from(list(Attestation)[1:]),
        ),
        max_size=3,
        unique_by=lambda pair: pair[0],
    ).map(tuple),
)

USED = st.lists(st.sampled_from(PARAMS), max_size=2, unique=True).map(tuple)

_PARITY: list[int] = [0]
_NARROWED: list[int] = [0]

#: The decided paths, named — each runs every time, so the coverage checks
#: floor on these and never on how many random draws happened to decide (a
#: floor over random draws fails by chance).
_ZERO_RETENTION = Promise(
    declared=True,
    training=TrainingUse.NEVER,
    retention=PromptRetention.NONE,
    quant=Quantization.FP16,
    regions=(1,),
    jurisdiction="US",
    certs=("soc2",),
    params=("tools",),
)
_UNDECLARED_IN_ASIA = Promise(
    declared=False,
    training=TrainingUse.ALWAYS,
    retention=PromptRetention.UNBOUNDED,
    quant=Quantization.INT8,
    regions=(3,),
    jurisdiction="JP",
    certs=(),
    params=(),
)
_PARITY_EMPTY = ({}, _ZERO_RETENTION, ())
_PARITY_ZDR_ADMITS = ({"zdr": True}, _ZERO_RETENTION, ())
_PARITY_ZDR_REFUSES = ({"zdr": True}, _UNDECLARED_IN_ASIA, ())
_PARITY_NO_ASIA_WITH_TOOLS = (
    {"regions": {"deny": ["asia"]}},
    _UNDECLARED_IN_ASIA,
    ("tools",),
)
_NAMED_PARITY = 4
_NARROW_NOTHING = ({}, {}, [_ZERO_RETENTION])
_NARROW_ZDR_THEN_NO_COLLECTION = (
    {"zdr": True},
    {"data_collection": "deny"},
    [_ZERO_RETENTION, _UNDECLARED_IN_ASIA],
)
_NAMED_NARROWED = 2


@settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(raw=raw_policies, deployment=promises, used=USED)
@example(*_PARITY_EMPTY)
@example(*_PARITY_ZDR_ADMITS)
@example(*_PARITY_ZDR_REFUSES)
@example(*_PARITY_NO_ASIA_WITH_TOOLS)
def property_compile_matches_the_reference(
    raw: dict[str, JSONValue], deployment: Promise, used: tuple[str, ...]
) -> None:
    try:
        effective = combine([PolicyLayer(LayerScope.ORG, parse_policy(raw))])
        policy = compile_policy(effective, REGISTRY, PROVIDERS, used_parameters=used)
    except PolicyUnsatisfiable:
        return
    admitted = policy.mask_exclusion(deployment.mask()) is None
    expected = reference_admits(effective, deployment, used)
    assert admitted == expected, (raw, deployment, used, admitted, expected)
    _PARITY[0] += 1


@settings(max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    outer=raw_policies,
    inner=raw_policies,
    fleet=st.lists(promises, min_size=1, max_size=6),
)
@example(*_NARROW_NOTHING)
@example(*_NARROW_ZDR_THEN_NO_COLLECTION)
def property_a_request_never_widens(
    outer: dict[str, JSONValue], inner: dict[str, JSONValue], fleet: list[Promise]
) -> None:
    org = PolicyLayer(LayerScope.ORG, parse_policy(outer))
    request = PolicyLayer(LayerScope.REQUEST, parse_policy(inner))
    try:
        alone = compile_policy(combine([org]), REGISTRY, PROVIDERS)
        both = compile_policy(combine([org, request]), REGISTRY, PROVIDERS)
    except PolicyNarrowingRefused, PolicyUnsatisfiable:
        return
    for deployment in fleet:
        mask = deployment.mask()
        if both.mask_exclusion(mask) is None:
            assert alone.mask_exclusion(mask) is None, (outer, inner, deployment)
        for provider_id in PROVIDERS.values():
            if both.provider_exclusion(provider_id, 1, 1) is None:
                assert alone.provider_exclusion(provider_id, 1, 1) is None
    _NARROWED[0] += 1


# ── Every stage never widens ─────────────────────────────────────────────────

READER = 5
"""The customer the whole-pipeline property ranks for."""

MILLION = Decimal(1_000_000)
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)


@dataclass(frozen=True, slots=True)
class StageRow:
    """An index row as stages 1–3 read it."""

    offer_id: int
    listing_id: int
    provider_id: int
    deployment_id: int | None
    context_limit: int | None


def priced_line(row: StageRow, per_million: str) -> QuoteLine:
    """What ``row``'s offer charges for 1,000,000 input tokens."""
    card = loaded_card(
        RateCard(id=row.offer_id, offer_id=row.offer_id, name="c", currency="USD"),
        [
            RateCardPrice(
                id=row.offer_id * 10,
                rate_card_id=row.offer_id,
                meter=USAGE_METER,
                dimension="tokens_in",
                amount=Decimal(per_million),
                per=MILLION,
                unit="tokens",
                party=PriceParty.CUSTOMER,
                predicate_id=1,
            )
        ],
        None,
        {1: ANYTHING},
    )
    declared = declared_usage(1_000_000, 0, {})
    selection = card.base
    return QuoteLine(
        offer_id=row.offer_id,
        listing_id=row.listing_id,
        provider_id=row.provider_id,
        deployment_id=row.deployment_id,
        predicate=ANYTHING,
        card=card,
        selection=selection,
        cost=selection.customer.cost(
            selection.declared_rows(declared, usage_rows(declared))
        ),
    )


@dataclass(frozen=True, slots=True)
class Offered:
    """One offer of the fleet: its deployment's promise, its provider, its
    context limit and its price per million input tokens."""

    promise: Promise
    provider: str
    context_limit: int | None
    per_million: str


def pipeline(
    compiled: CompiledRoutingPolicy, fleet: list[Offered], needed: int, seed: int
) -> set[int]:
    """The offers a request under ``compiled`` may be routed to: stages 1–3
    (``screen``), the price caps (``price_screen``) and the ranking
    (``rank`` — ``order`` without fallbacks included)."""
    rows = [
        StageRow(i, i, PROVIDERS[o.provider], i, o.context_limit)
        for i, o in enumerate(fleet, 1)
    ]
    masks = {i: o.promise.mask() for i, o in enumerate(fleet, 1)}
    kept, _excluded = screen(rows, masks, compiled, needed)
    lines = [priced_line(r, fleet[r.offer_id - 1].per_million) for r in kept]
    priced, _capped = price_screen(lines, compiled)
    route = rank(priced, compiled, perf_front(), seed, READER)
    return {c.line.offer_id for c in route.candidates}


stage_extras = st.fixed_dictionaries(
    {},
    optional={
        "ignore": st.lists(st.sampled_from(sorted(PROVIDERS)), max_size=1, unique=True),
        "order": st.lists(
            st.sampled_from(sorted(PROVIDERS)), min_size=1, max_size=2, unique=True
        ),
        "allow_fallbacks": st.booleans(),
        "pin": st.one_of(
            st.fixed_dictionaries({"provider": st.sampled_from(sorted(PROVIDERS))}),
            st.fixed_dictionaries({"offer_id": st.integers(1, 6)}),
        ),
        "max_context_needed": st.integers(1, 200_000),
        "max_price": st.fixed_dictionaries(
            {"request": st.sampled_from(["0.5", "2", "5"])},
            optional={"prompt": st.integers(0, 6)},
        ),
    },
)
stage_policies = st.builds(lambda a, b: {**a, **b}, raw_policies, stage_extras)

fleets = st.lists(
    st.builds(
        Offered,
        promise=promises,
        provider=st.sampled_from(sorted(PROVIDERS)),
        context_limit=st.one_of(st.none(), st.integers(1024, 262_144)),
        per_million=st.sampled_from(["0.25", "1", "3", "6"]),
    ),
    min_size=1,
    max_size=6,
)

_EVERY_STAGE: list[int] = [0]

#: Fully folded paths, named (see _NAMED_PARITY).
_FOLD_TWO_EMPTY = ([{}, {}], [Offered(_ZERO_RETENTION, "acme", None, "1")], 0, 0)
_FOLD_FOUR_NARROWING = (
    [{"zdr": True}, {"only": ["acme", "globex"]}, {"ignore": ["globex"]}, {}],
    [
        Offered(_ZERO_RETENTION, "acme", None, "1"),
        Offered(_ZERO_RETENTION, "globex", 8192, "3"),
        Offered(_UNDECLARED_IN_ASIA, "acme", None, "0.25"),
    ],
    1024,
    7,
)
_NAMED_FOLDS = 2


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    layers=st.lists(stage_policies, min_size=2, max_size=4),
    fleet=fleets,
    needed=st.integers(0, 150_000),
    seed=st.integers(0, 2**64 - 1),
)
@example(*_FOLD_TWO_EMPTY)
@example(*_FOLD_FOUR_NARROWING)
def property_every_stage_never_widens(
    layers: list[dict[str, JSONValue]],
    fleet: list[Offered],
    needed: int,
    seed: int,
) -> None:
    """Organization, app, key and request layers folded one at a time: at
    every stage the compiled policy drives — the masks, the provider lists
    and the pin, the context floor, the price caps, ``order`` without
    fallbacks — the candidates under one more (narrower) layer are a subset
    of those without it. Each outer layer makes the preferences it states
    mandatory (a preference an outer scope leaves open is the narrower
    scope's to choose, by design)."""
    scopes = (LayerScope.ORG, LayerScope.APP, LayerScope.KEY, LayerScope.REQUEST)
    folded: list[PolicyLayer] = []
    before: set[int] | None = None
    for scope, raw in zip(scopes, layers, strict=False):
        body = parse_policy(raw)
        mandatory = frozenset((PREFERENCE_FIELDS | {"max_price"}) & body.stated())
        folded.append(PolicyLayer(scope, body, mandatory))
        try:
            compiled = compile_policy(combine(folded), REGISTRY, PROVIDERS)
        except PolicyNarrowingRefused, PolicyUnsatisfiable:
            return
        now = pipeline(compiled, fleet, needed, seed)
        if before is not None:
            assert now <= before, (layers[: len(folded)], fleet, now - before)
        before = now
    _EVERY_STAGE[0] += 1


_GROWN: list[int] = [0]

grown_promises = st.builds(
    Promise,
    declared=st.booleans(),
    training=st.sampled_from(list(TrainingUse)),
    retention=st.sampled_from(list(PromptRetention)),
    quant=st.sampled_from(list(Quantization)),
    regions=st.lists(
        st.sampled_from([r[0] for r in (*REGIONS, GROWN_REGION)]),
        min_size=1,
        max_size=3,
        unique=True,
    ).map(tuple),
    jurisdiction=st.sampled_from((*JURISDICTIONS, GROWN_JURISDICTION)),
    certs=st.sampled_from([(), ("soc2",)]),
    params=st.lists(st.sampled_from(PARAMS), max_size=2, unique=True).map(tuple),
)

grown_policies = st.one_of(
    raw_policies,
    st.fixed_dictionaries(
        {"jurisdictions": st.just({"deny": [GROWN_JURISDICTION, "JP"]})}
    ),
)


#: Decided paths against the grown registry, named (see _NAMED_PARITY).
_IN_GROWN_REGION = Promise(
    declared=True,
    training=TrainingUse.NEVER,
    retention=PromptRetention.NONE,
    quant=Quantization.FP16,
    regions=(GROWN_REGION[0],),
    jurisdiction=GROWN_JURISDICTION,
    certs=(),
    params=(),
)
_GROWN_EMPTY = ({}, _IN_GROWN_REGION)
_GROWN_DENIES_ITS_JURISDICTION = (
    {"jurisdictions": {"deny": [GROWN_JURISDICTION, "JP"]}},
    _IN_GROWN_REGION,
)
_NAMED_GROWN = 2


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(raw=grown_policies, deployment=grown_promises)
@example(*_GROWN_EMPTY)
@example(*_GROWN_DENIES_ITS_JURISDICTION)
def property_a_stale_registry_never_widens(
    raw: dict[str, JSONValue], deployment: Promise
) -> None:
    """A mask built from a registry one region and one jurisdiction wider
    than the compile's: the stale compile never admits what the compile
    against the wider registry refuses."""
    try:
        effective = combine([PolicyLayer(LayerScope.ORG, parse_policy(raw))])
        stale = compile_policy(effective, REGISTRY, PROVIDERS)
        current = compile_policy(effective, GROWN, PROVIDERS)
    except PolicyUnsatisfiable:
        return
    mask = deployment.mask_in(GROWN)
    if stale.mask_exclusion(mask) is None:
        assert current.mask_exclusion(mask) is None, (raw, deployment)
    _GROWN[0] += 1


@settings(max_examples=300, deadline=None)
@given(raw=raw_policies)
def property_canonical_round_trip(raw: dict[str, JSONValue]) -> None:
    parsed = parse_policy(raw)
    assert parse_policy(parsed.to_json()) == parsed, raw
    assert parsed.to_json() == parse_policy(parsed.to_json()).to_json()


def test_properties() -> None:
    # Each property returns early on a combination it refuses; the counts say
    # the deciding path ran. The floors are the named examples, which run
    # every time — random draws only add to them.
    property_compile_matches_the_reference()
    # pinned: _PARITY_EMPTY, _PARITY_ZDR_ADMITS, _PARITY_ZDR_REFUSES, _PARITY_NO_ASIA_WITH_TOOLS
    decided = _PARITY[0] >= _NAMED_PARITY
    check(
        "compiled masks admit exactly what the reference admits",
        decided,
        f"{_PARITY[0]} decided examples",
    )
    property_a_request_never_widens()
    # pinned: _NARROW_NOTHING, _NARROW_ZDR_THEN_NO_COLLECTION
    combined = _NARROWED[0] >= _NAMED_NARROWED
    check(
        "a request that combines never admits what the organization refuses",
        combined,
        f"{_NARROWED[0]} combined examples",
    )
    property_every_stage_never_widens()
    # pinned: _FOLD_TWO_EMPTY, _FOLD_FOUR_NARROWING
    folded = _EVERY_STAGE[0] >= _NAMED_FOLDS
    check(
        "a narrower layer never widens any stage: masks, providers and pin, "
        "context, price caps, order without fallbacks",
        folded,
        f"{_EVERY_STAGE[0]} fully folded examples",
    )
    property_a_stale_registry_never_widens()
    # pinned: _GROWN_EMPTY, _GROWN_DENIES_ITS_JURISDICTION
    grown = _GROWN[0] >= _NAMED_GROWN
    check(
        "a compile against a registry older than the mask never admits what "
        "the current registry's compile refuses",
        grown,
        f"{_GROWN[0]} examples",
    )
    property_canonical_round_trip()
    check("the canonical form reads back to the same policy", True)


def main() -> bool:
    print("\n── the language ──")
    test_openrouter_spelling_is_the_same_policy()
    test_malformed_bodies_are_refused_by_name()
    print("\n── the user's examples ──")
    test_zero_training_only()
    test_no_providers_in_asia()
    print("\n── combination ──")
    test_each_field_class_combines()
    test_narrowing_refusals()
    print("\n── compile ──")
    test_unknown_codes_are_named_together()
    test_required_parameters()
    test_attestation_minimum()
    test_provider_and_context_stages()
    test_offer_attributes_in_provider_predicates()
    test_registry_growth()
    print("\n── properties ──")
    test_properties()
    return finish()


if __name__ == "__main__":
    run_main(main)
