"""Explain's disclosure, the fallback's candidate order, the route metrics and
the router's doctor verdicts, pure (``services.marketplace.candidates``,
``services.marketplace.fallback``, ``services.marketplace.perf_board``,
``services.marketplace.route_decisions``, ``services.marketplace.routing_checks``,
``services.marketplace.analytics_disclosure``).

  - **disclosure** (the one rule over each offer's access rules): an offer
    with no rule, or of the viewer's own provider, is listed; an offer only
    another customer is allowed is absent — never named, never counted; the
    refusal summary lists ``offer:stage:reason`` for the first 64 and
    nothing else; a caller's sort seed is exactly 16 lowercase hex digits;
  - **exclusion detail**: an attribute exclusion names the registry codes
    it failed on (the missing, the forbidden, every code of an unmet
    one-of group); a bid's names its cap and source; any other stage names none; counts by ``(stage,
    reason)``;
  - **k-anonymity of a candidate's percentiles**: shown only with at least
    ``k`` OTHER organizations and the request floor;
  - **the board's audiences**: each deployment's percentile audience from
    its distinct organizations (saturated) and requests, carried into a
    thread's copy (a set of its own); the gauges report the board's age and
    open circuits; a failed refresh is counted and its record written at
    most once a minute, kept until a write succeeds;
  - **the fallback's order**: the frozen candidates after the failed offer,
    those the new instant still keeps, in the FROZEN order; none after a
    refusal;
  - **route metrics**: a recorded decision counts its outcome and its
    exclusions by stage and reason;
  - **doctor verdicts**: missing policies, lapsed and lapsing attestations,
    the perf board (built from the database, refresh failures recorded by
    any process, a scraped age when there is one — never a SKIP for want of
    a scrape), policies that leave nothing on sale, the refusal share (with
    its floor), and the decision writer's drops.

Run: uv run hyper-test marketplace_route_explain_unit

Peak RSS: small (pure; a few dozen objects).
"""

# hyper-test: unit

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic

from hyperdjango.batchwriter import DroppedRows
from hyperdjango.doctor import CheckStatus
from hyperdjango.ledger import LedgerEntry
from hyperdjango.telemetry.metrics import (
    collect_prometheus_text,
    disable,
    enable,
    is_enabled,
)
from hyperdjango.testkit import check, finish, run_main
from services.marketplace.accept import Refusal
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
    Candidate,
    Exclusion,
    Ranked,
    Stage,
    disclose,
    excluded_by_stage,
    exclusion_detail,
    refusal_summary,
)
from services.marketplace.fallback import next_candidates
from services.marketplace.market import (
    USAGE_METER,
    LoadedCard,
    QuoteLine,
    declared_usage,
    loaded_card,
    usage_rows,
)
from services.marketplace.models import (
    ORGS_SATURATE,
    AccessEffect,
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
    RouteOutcome,
    WriterDrop,
)
from services.marketplace.observability import AcceptResult
from services.marketplace.perf_board import (
    CIRCUITS_OPEN,
    FAILURE_REPORT_EVERY,
    PERF_BOARD_AGE,
    PERF_BOARD_LEDGER,
    BoardSource,
    Circuit,
    PerfSummary,
    RefreshFailures,
    board_state,
    build_board,
    perf_front,
    publish_board,
    sample_board_gauges,
)
from services.marketplace.policy import (
    CompiledPredicate,
    CompiledRule,
    compile_predicate,
)
from services.marketplace.route_decisions import (
    DecisionFact,
    decision_writer,
    record_decision,
)
from services.marketplace.route_explain import SEED_TEXT
from services.marketplace.routing import (
    ExclusionReason,
    LayerScope,
    PolicyLayer,
    combine,
    compile_policy,
    parse_policy,
)
from services.marketplace.routing_checks import (
    Attested,
    BoardReading,
    OrgRefusals,
    evaluate_attestations,
    evaluate_board,
    evaluate_decision_drops,
    evaluate_excluding,
    evaluate_missing_policies,
    evaluate_refusals,
)
from services.marketplace.traffic import NoLiveOffer

NOW = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
MILLION = Decimal(1_000_000)
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING}


def allow_only(org_id: int) -> CompiledRule:
    """An access rule selling the offer to ``org_id`` alone."""
    predicate = compile_predicate(
        Predicate(
            id=100 + org_id,
            code=f"only-{org_id}",
            phase=PredicatePhase.EITHER,
            customer_allow=[org_id],
        ),
        None,
    )
    return CompiledRule(AccessEffect.ALLOW, predicate)


def excl(
    offer_id: int, provider_id: int, stage: Stage, reason: ExclusionReason
) -> Exclusion:
    return Exclusion(offer_id, offer_id, provider_id, stage, reason)


# ── Disclosure ───────────────────────────────────────────────────────────────


def test_disclosure() -> None:
    mask = ExclusionReason.ATTRIBUTES_MISSING
    excluded = [
        excl(1, 10, Stage.MASK, mask),  # public
        excl(2, 20, Stage.MASK, mask),  # sold to org 7 alone
        excl(3, 30, Stage.ACCESS, ExclusionReason.NOT_ALLOWLISTED),  # org 99 alone
    ]
    rules = {2: [allow_only(7)], 3: [allow_only(99)]}
    seen = disclose(excluded, rules, 5, None)
    check(
        "a customer reads the public offer; the private ones are absent",
        [e.offer_id for e in seen] == [1],
        str([e.offer_id for e in seen]),
    )
    seen = disclose(excluded, rules, 7, None)
    check(
        "the customer an offer is sold to reads it",
        [e.offer_id for e in seen] == [1, 2],
    )
    seen = disclose(excluded, rules, 5, 30)
    check(
        "a provider reads its own private offer",
        [e.offer_id for e in seen] == [1, 3],
    )
    summary = refusal_summary(seen)
    check(
        "the refusal summary: offer:stage:reason, and no count of the others",
        summary
        == {
            "excluded_offers": [
                "1:mask:attributes_missing",
                "3:access:not_allowlisted",
            ],
        },
        str(summary),
    )
    alone = refusal_summary(disclose(excluded[:1], rules, 5, None))
    check(
        "the summary is the same whether or not another customer's private "
        "offers were excluded too",
        alone
        == refusal_summary(disclose(excluded[:2], rules, 5, None))
        == refusal_summary(disclose(excluded, rules, 5, None)),
        str(alone),
    )
    many = [
        excl(i, 10, Stage.PRICE, ExclusionReason.ABOVE_MAX_PRICE) for i in range(70)
    ]
    summary = refusal_summary(disclose(many, {}, 5, None))
    check(
        "the summary names the first 64",
        len(summary["excluded_offers"]) == 64 and set(summary) == {"excluded_offers"},
    )
    good = "0123456789abcdef"
    check(
        "a sort seed is exactly 16 lowercase hex digits — no sign, prefix, "
        "separator, space or capital",
        SEED_TEXT.fullmatch(good) is not None
        and all(
            SEED_TEXT.fullmatch(bad) is None
            for bad in (
                "-123456789abcdef",
                "0x3456789abcdef0",
                "0123_456789abcde",
                " 123456789abcdef",
                "0123456789abcde ",
                "0123456789ABCDEF",
                "0123456789abcdef\n",
                "0123456789abcde",
            )
        ),
    )
    counts = excluded_by_stage([*excluded, *many[:2]])
    check(
        "exclusions counted by (stage, reason)",
        counts
        == {
            ("mask", "attributes_missing"): 2,
            ("access", "not_allowlisted"): 1,
            ("price", "above_max_price"): 2,
        },
        str(counts),
    )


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


def test_detail() -> None:
    registry = small_registry()
    effective = combine(
        [
            PolicyLayer(
                LayerScope.ORG,
                parse_policy({"data_collection": "deny", "regions": {"deny": ["eu"]}}),
            )
        ]
    )
    compiled = compile_policy(effective, registry, {})
    opt_out_eu = registry.mask_of(
        ("policy:declared", "training_use:opt_out", "region:eu-west", "group:eu")
    )
    masks = {1: opt_out_eu}
    e = excl(1, 10, Stage.MASK, ExclusionReason.ATTRIBUTES_MISSING)
    detail = exclusion_detail(e, masks, compiled, registry)
    check(
        "an attribute exclusion names the codes it failed on — the missing and "
        "the forbidden",
        "training_use:never" in detail and "group:eu" in detail,
        str(detail),
    )
    price = excl(1, 10, Stage.PRICE, ExclusionReason.ABOVE_MAX_PRICE)
    price.cap = "request"
    check(
        "a bid's exclusion names its cap and the source holding it (none "
        "stated here: an empty source)",
        exclusion_detail(price, masks, compiled, registry) == ["max_price.request:"],
        str(exclusion_detail(price, masks, compiled, registry)),
    )
    context = excl(1, 10, Stage.CONTEXT, ExclusionReason.CONTEXT_TOO_SMALL)
    check(
        "any other stage names none",
        exclusion_detail(context, masks, compiled, registry) == [],
    )


def test_k_anonymity() -> None:
    k = KAnonymity(3, 10)
    check(
        "three organizations, the reader one of them: two others, withheld",
        not k.publishes_percentiles_to({1, 2, 3}, 100, 1),
    )
    check(
        "three others and the floor: shown",
        k.publishes_percentiles_to({1, 2, 3, 4}, 10, 1)
        and k.publishes_percentiles_to({2, 3, 4}, 10, 1),
    )
    check(
        "under the request floor: withheld",
        not k.publishes_percentiles_to({2, 3, 4}, 9, 1),
    )


# ── The board's audiences and gauges ────────────────────────────────────────


def cell(deployment_id: int, orgs: list[int], requests: int) -> PerfRollup:
    """A minute cell of one deployment: its organizations and requests."""
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=3)
    return PerfRollup(
        grain=Grain.MARKET,
        bucket=RollupBucket.MINUTE,
        bucket_start=minute,
        cell=f"d={deployment_id}|{requests}",
        deployment_id=deployment_id,
        currency="USD",
        attempts=requests,
        requests=requests,
        succeeded=requests,
        failed=0,
        orgs=orgs,
    )


def test_audiences() -> None:
    k = KAnonymity(3, 15)
    board = build_board(
        [
            cell(1, [1, 2], 10),
            cell(1, [2, 3], 5),
            cell(2, list(range(ORGS_SATURATE)), 20),
            cell(2, [1000, 1001], 1),
            cell(3, [1, 2, 3, 4], 14),
        ],
        NOW,
        k,
    )
    got = dict(board.entries)
    check(
        "the organizations (union) and requests (sum): exactly k — anyone but them",
        got[1].audience == PercentileAudience(True, frozenset({1, 2, 3})),
        str(got[1].audience),
    )
    check(
        "saturated organizations: anyone",
        got[2].audience == EVERYONE,
        str(got[2].audience),
    )
    check(
        "under the request floor: no one",
        got[3].audience == NOBODY,
        str(got[3].audience),
    )
    check(
        "the newest cell's end is kept (what the doctor reports)",
        board.newest_cell_end
        == NOW.replace(second=0, microsecond=0) - timedelta(minutes=2),
        str(board.newest_cell_end),
    )
    publish_board(board)
    front = perf_front()
    mine = front.summary(1)
    check(
        "a thread's copy carries each audience, the set its own",
        mine is not None
        and mine.audience == got[1].audience
        and mine.audience.except_orgs is not got[1].audience.except_orgs
        and front.summary(2) is not None
        and front.summary(2).audience is EVERYONE
        and front.summary(3) is not None
        and front.summary(3).audience is NOBODY,
    )
    open_one = PerfSummary((None,) * 4, (None,) * 4, 30, 0.9, Circuit.OPEN, EVERYONE)
    publish_board(
        BoardSource(NOW, ((5, open_one),)), built_monotonic=monotonic() - 42.0
    )
    age, opened = board_state()
    check(
        "the board's age and its open circuits",
        42.0 <= age < 60.0 and opened == 1,
        f"{age} {opened}",
    )
    was = is_enabled()
    enable()
    try:
        sample_board_gauges()
        check(
            "the gauges report them in whole seconds",
            42 <= PERF_BOARD_AGE.value() < 60 and CIRCUITS_OPEN.value() == 1,
            f"{PERF_BOARD_AGE.value()} {CIRCUITS_OPEN.value()}",
        )
    finally:
        if not was:
            disable()


def test_refresh_failures() -> None:
    failures = RefreshFailures()
    check("nothing failed: nothing to record", failures.due(1000.0) is None)
    failures.failed(ConnectionError("down"), NOW)
    failures.failed(TimeoutError("slow"), NOW + timedelta(seconds=15))
    drop = failures.due(1000.0)
    check(
        "failed refreshes are one record: the ledger, how many, the span, the "
        "last error's class",
        drop is not None
        and drop.ledger == PERF_BOARD_LEDGER
        and drop.rows == 2
        and drop.first_dropped_at == NOW
        and drop.last_dropped_at == NOW + timedelta(seconds=15)
        and drop.error == "TimeoutError",
        "" if drop is None else str(drop.to_dict()),
    )
    check(
        "until a record is written the failures are kept",
        failures.due(1001.0) is not None,
    )
    if drop is not None:
        failures.recorded(drop, 1000.0)
    failures.failed(ConnectionError("down"), NOW + timedelta(seconds=30))
    check(
        "at most one record a minute",
        failures.due(1000.0 + FAILURE_REPORT_EVERY - 1) is None
        and failures.due(1000.0 + FAILURE_REPORT_EVERY) is not None
        and failures.due(1000.0 + FAILURE_REPORT_EVERY).rows == 1,
    )


# ── The fallback's order ─────────────────────────────────────────────────────


def _card(card_id: int) -> LoadedCard:
    card = RateCard(id=card_id, offer_id=card_id, name="c", currency="USD")
    rows = [
        RateCardPrice(
            id=card_id * 10 + 1,
            rate_card_id=card_id,
            meter=USAGE_METER,
            dimension="tokens_in",
            amount=Decimal(card_id),
            per=MILLION,
            unit="tokens",
            party=PriceParty.CUSTOMER,
            predicate_id=1,
        )
    ]
    return loaded_card(card, rows, None, PREDICATES)


def candidate(offer_id: int) -> Candidate:
    card = _card(offer_id)
    declared = declared_usage(1_000_000, 0, {})
    selection = card.base
    line = QuoteLine(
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
    return Candidate(line, 0, Circuit.CLOSED, None, None)


def test_next_candidates() -> None:
    # The new instant ranks them otherwise; the frozen order wins.
    ranked = Ranked([candidate(3), candidate(1), candidate(2)], "price", 7, False)
    frozen = [1, 2, 3]
    got = next_candidates(ranked, frozen, 1)
    check(
        "the frozen candidates after the failed one, in the frozen order",
        [c.line.offer_id for c in got.candidates] == [2, 3]
        and got.sort == "price"
        and got.seed == 7,
        str([c.line.offer_id for c in got.candidates]),
    )
    ranked = Ranked([candidate(3), candidate(1)], "price", 7, False)
    check(
        "a frozen candidate the new instant dropped is skipped",
        [c.line.offer_id for c in next_candidates(ranked, frozen, 1).candidates] == [3],
    )
    refused = Refusal(NoLiveOffer("none"), RouteOutcome.NO_OFFER, AcceptResult.NO_OFFER)
    check(
        "after a refusal there is nothing to fall back to",
        next_candidates(refused, frozen, 1).candidates == [],
    )


# ── Route metrics ────────────────────────────────────────────────────────────


def _series(text: str, name: str, *labels: str) -> float:
    for line in text.splitlines():
        if line.startswith(name + "{") and all(label in line for label in labels):
            return float(line.rpartition(" ")[2])
    return 0.0


def test_route_metrics() -> None:
    async def persist(entries: list[LedgerEntry[DecisionFact]]) -> None:
        return None

    async def persist_drops(report: DroppedRows) -> None:
        return None

    writer = decision_writer(persist, persist_drops)
    fact = DecisionFact(
        "req_test",
        None,
        NOW,
        1,
        None,
        None,
        1,
        1,
        1,
        "USD",
        "key",
        7,
        "price",
        [],
        None,
        {"attributes_missing": 2},
        {},
        0,
        0,
        False,
        RouteOutcome.REFUSED_POLICY,
        {"sort": "price"},
        [],
    )
    decisions = "hyperdjango_marketplace_route_decisions_total"
    exclusions = "hyperdjango_marketplace_route_exclusions_total"
    was = is_enabled()
    enable()
    try:
        before = collect_prometheus_text().decode()
        asyncio.run(record_decision(fact, {("mask", "attributes_missing"): 2}, writer))
        after = collect_prometheus_text().decode()
    finally:
        if not was:
            disable()
    moved_outcome = _series(after, decisions, 'outcome="refused_policy"') - _series(
        before, decisions, 'outcome="refused_policy"'
    )
    labels = ('stage="mask"', 'reason="attributes_missing"')
    moved_exclusions = _series(after, exclusions, *labels) - _series(
        before, exclusions, *labels
    )
    check(
        "a recorded decision counts its outcome and its exclusions by stage and reason",
        moved_outcome == 1 and moved_exclusions == 2,
        f"{moved_outcome} {moved_exclusions}",
    )


# ── Doctor verdicts ──────────────────────────────────────────────────────────


def test_doctor_verdicts() -> None:
    check(
        "deployments serving offers with no promise WARN, none PASS",
        evaluate_missing_policies([4, 9]).status is CheckStatus.WARN
        and evaluate_missing_policies([]).status is CheckStatus.PASS,
    )
    lapsed = Attested(1, 11, NOW - timedelta(minutes=5))
    soon = Attested(2, 12, NOW + timedelta(days=3))
    later = Attested(3, 13, NOW + timedelta(days=30))
    got = evaluate_attestations([lapsed, soon], NOW)
    check(
        "a claim past its attested_until still in force WARNs",
        got.status is CheckStatus.WARN and "policy 1" in got.detail,
        got.message,
    )
    got = evaluate_attestations([soon, later], NOW)
    check(
        "a claim lapsing within seven days is named on a PASS",
        got.status is CheckStatus.PASS
        and "policy 2" in got.detail
        and "policy 3" not in got.detail,
        got.detail,
    )
    check(
        "none lapsing: a plain PASS",
        evaluate_attestations([later], NOW).metric_value == "0",
    )
    failed = WriterDrop(
        ledger=PERF_BOARD_LEDGER,
        rows=3,
        first_dropped_at=NOW,
        last_dropped_at=NOW,
        host="h",
        pid=2,
        error="ConnectionError",
    )
    fresh = BoardReading("", 4, 30.0, (), None)
    got = evaluate_board(fresh)
    check(
        "no scrape, telemetry off: the board built from the database and no "
        "failure recorded PASS (never a SKIP)",
        got.status is CheckStatus.PASS and "4 deployment(s)" in got.message,
        got.message,
    )
    got = evaluate_board(BoardReading("", 4, 30.0, (failed,), None))
    check(
        "a process that recorded failed refreshes WARNs, naming it and the error",
        got.status is CheckStatus.WARN
        and "h:2 (ConnectionError)" in got.detail
        and got.metric_value == "3",
        got.detail,
    )
    check(
        "a board the doctor cannot build WARNs",
        evaluate_board(BoardReading("DatabaseError", 0, None, (), None)).status
        is CheckStatus.WARN,
    )
    check(
        "a scrape past the stale bound (or never built) WARNs; a fresh one is a "
        "PASS detail",
        evaluate_board(BoardReading("", 4, 30.0, (), 500.0)).status is CheckStatus.WARN
        and evaluate_board(BoardReading("", 4, 30.0, (), -1.0)).status
        is CheckStatus.WARN
        and "30 s old" in evaluate_board(BoardReading("", 4, 30.0, (), 30.0)).detail,
    )
    check(
        "an organization whose policy leaves nothing on sale WARNs",
        evaluate_excluding([3], 5).status is CheckStatus.WARN
        and evaluate_excluding([], 5).status is CheckStatus.PASS,
    )
    got = evaluate_refusals(
        [
            OrgRefusals(1, 20, 5),  # 25 %: named
            OrgRefusals(2, 19, 19),  # under the floor of 20 decisions
            OrgRefusals(3, 100, 20),  # 20 %: not more than the share
        ]
    )
    check(
        "the refusal share names only organizations past it with enough decisions",
        got.status is CheckStatus.PASS
        and "org 1:" in got.detail
        and "org 2:" not in got.detail
        and "org 3:" not in got.detail,
        got.detail,
    )
    drop = WriterDrop(
        ledger="marketplace.route_decisions",
        rows=4,
        first_dropped_at=NOW,
        last_dropped_at=NOW,
        host="h",
        pid=1,
    )
    check(
        "the decision writer's drops WARN, none PASS",
        evaluate_decision_drops([drop]).status is CheckStatus.WARN
        and evaluate_decision_drops([drop]).metric_value == "4"
        and evaluate_decision_drops([]).status is CheckStatus.PASS,
    )


def main() -> bool:
    print("\n── disclosure ──")
    test_disclosure()
    test_detail()
    test_k_anonymity()
    print("\n── the board ──")
    test_audiences()
    test_refresh_failures()
    print("\n── fallback ──")
    test_next_candidates()
    print("\n── metrics and doctor ──")
    test_route_metrics()
    test_doctor_verdicts()
    return finish()


if __name__ == "__main__":
    run_main(main)
