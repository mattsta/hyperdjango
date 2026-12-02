"""The analytics rollup's pure core: cells, contributions, routing, merging
(services.marketplace.rollups) — no database.

# hyper-test: unit

Proves:
  - a cell is its grain's dimensions and nothing else: the market cell names
    no organization, the customer cell its app, the key cell its key; the
    canonical text tells every cell apart (``streamed`` unknown is not
    ``streamed`` false); an organization's ``other`` cell keeps only the
    organization and the currency;
  - an attempt's contribution: one attempt, one request only for the first
    attempt, its outcome and error class counted, its tokens summed; a
    SUCCEEDED attempt of a mode answered in the call shapes the latency
    sketches (output speed = (out_gen − 1) / decode seconds, in milli-tokens
    per second), a failed one and an async mode's shape none; with its
    deployment's context limit it shapes ``context_util`` (input over limit,
    in bps: 1 000 of 4 000 is 2 500, capped at 20 000, none without a
    limit);
  - a ledger line's contribution: a charge adds, its reversal subtracts, a
    discount moves the list amount only, the provider's and platform's lines
    add nothing, the first line of a first rating counts one rated request
    and its charge in the cost sketch; money stays exact under a default
    decimal context of ONE digit with rounding trapped (38-digit amounts);
    a line whose request has no snapshot is named (never dropped silently),
    the rest contribute;
  - routing (Hypothesis over random attempts and lines across minutes, hours
    and days): every hour row equals the merge of its minutes and every day
    row the merge of its hours, cell by cell and byte for byte; the result
    does not depend on the order the contributions arrive in, nor on how
    they are cut into batches (the cap's ``known`` cells carried between
    them); a cap of N keeps at most N cells per organization and bucket plus
    its ``other`` cell, and moves no measure — the totals are the uncapped
    totals; a bucket past its retention is not written;
  - the organizations set saturates at ORGS_SATURATE ids and its merge is
    associative;
  - one bucket per request: an attempt reported at 11:01 of a request priced
    at 10:59 is bucketed at 10:59, where its ledger lines are, so the hour
    holding its money holds its tokens.

Peak RSS: about 200 MB (the service's modules imported; every input a few
dozen small rows).
"""

import random
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from hyperdjango.sketch import LATENCY_US, ExpHistogram  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    GRAIN_BUCKETS,
    ORGS_SATURATE,
    AttemptOutcome,
    AttemptTiming,
    ErrorClass,
    Grain,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
    RequestSnapshot,
    RollupBucket,
)
from services.marketplace.rollups import (  # noqa: E402
    Cell,
    Contribution,
    Dims,
    FirstRating,
    Measures,
    RatingFacts,
    Routed,
    RowKey,
    bucket_start,
    cell_of,
    context_util_bps,
    ledger_contributions,
    line_measures,
    nano,
    output_tps_milli,
    route,
    timing_contributions,
    timing_measures,
)

NOW = datetime(2026, 9, 27, 12, 30, 15, tzinfo=UTC)
DIMS = Dims(
    model_id=1,
    listing_id=2,
    provider_id=3,
    deployment_id=4,
    mode_id=5,
    tier_id=6,
    org_id=7,
    client_app_id=8,
    key_id=9,
    streamed=True,
    currency="USD",
)


@contextmanager
def one_digit_context() -> Iterator[None]:
    """The thread's default decimal context at one digit, rounding trapped:
    any money step that reads it for a wider result raises."""
    with localcontext(Context(prec=1, traps=[Rounded, Inexact, InvalidOperation])):
        yield


def attempt(
    *,
    attempt_no: int = 1,
    outcome: AttemptOutcome = AttemptOutcome.SUCCEEDED,
    error: ErrorClass = ErrorClass.NONE,
    streamed: bool = True,
    mode_id: int = 5,
    org_id: int = 7,
    app: int | None = 8,
    key: int | None = 9,
    model_id: int = 1,
    listing_id: int = 2,
    at: datetime = NOW,
    e2e: int | None = 900_000,
    out_gen: int | None = 151,
    content_out: int | None = 100,
    reasoning: int | None = 51,
    provider_org_id: int = 70,
) -> AttemptTiming:
    succeeded = outcome is AttemptOutcome.SUCCEEDED
    itl = ExpHistogram(LATENCY_US)
    itl.add(9_000)
    itl.add(12_000)
    return AttemptTiming(
        idempotency_key=f"u:{attempt_no}",
        request_id=1,
        attempt_no=attempt_no,
        observed_at=at,
        priced_at=at,
        org_id=org_id,
        key_id=key,
        client_app_id=app,
        model_id=model_id,
        listing_id=listing_id,
        provider_id=3,
        provider_org_id=provider_org_id,
        deployment_id=4,
        offer_id=10,
        mode_id=mode_id,
        tier_id=6,
        currency="USD",
        outcome=outcome,
        error_class=error,
        streamed=streamed,
        queue_us=5_000,
        route_us=1_000,
        ttfb_us=80_000 if succeeded else None,
        ttft_us=120_000 if succeeded and streamed else None,
        ttft_content_us=150_000 if succeeded and streamed else None,
        e2e_us=e2e if succeeded else None,
        client_e2e_us=910_000,
        input_total=800 if succeeded else None,
        cache_read=200 if succeeded else None,
        cache_write=0 if succeeded else None,
        out_gen=out_gen if succeeded else None,
        content_out=content_out if succeeded else None,
        reasoning=reasoning if succeeded else None,
        characters=None,
        itl=itl if succeeded and streamed else None,
    )


def line(
    *,
    amount: str,
    side: LedgerSide = LedgerSide.DEBIT,
    account: LedgerAccount = LedgerAccount.CUSTOMER_RECEIVABLE,
    role: LineRole = LineRole.CHARGE,
    metric: str = "uncached_tokens_in",
    quantity: str = "1000",
    line_id: int = 1,
    rating_id: int = 1,
    request_id: int = 1,
) -> LedgerEntry:
    platform = account in (LedgerAccount.PLATFORM_REVENUE, LedgerAccount.PROMO_EXPENSE)
    return LedgerEntry(
        id=line_id,
        request_id=request_id,
        rating_id=rating_id,
        usage_record_id=1,
        rate_card_price_id=1,
        contract_id=1,
        metric_code=metric,
        quantity=Decimal(quantity),
        unit_price=Decimal(0),
        amount=Decimal(amount),
        currency="USD",
        account=account,
        side=side,
        role=role,
        party_org_id=None if platform else 7,
        customer_org_id=7,
        provider_org_id=70,
        period_start=date(2026, 9, 1),
    )


# ── Cells ────────────────────────────────────────────────────────────────────


def cells() -> None:
    print("\n── cells ──")
    market = cell_of(Grain.MARKET, DIMS)
    customer = cell_of(Grain.CUSTOMER, DIMS)
    key = cell_of(Grain.CUSTOMER_KEY, DIMS)
    check(
        "the market cell names no customer",
        market.org_id is None
        and market.client_app_id is None
        and market.key_id is None
        and market.deployment_id == 4
        and market.tier_id == 6,
    )
    check(
        "the customer cell names its app, not its key or deployment",
        customer.client_app_id == 8
        and customer.key_id is None
        and customer.deployment_id is None
        and customer.org_id == 7,
    )
    check(
        "the key cell names its key and model only",
        (key.org_id, key.key_id, key.model_id, key.listing_id, key.streamed)
        == (7, 9, 1, None, None),
    )
    texts = {c.text for c in (market, customer, key)}
    unknown = cell_of(
        Grain.MARKET,
        Dims(1, 2, 3, 4, 5, 6, 7, 8, 9, None, "USD"),
    )
    unstreamed = cell_of(
        Grain.MARKET,
        Dims(1, 2, 3, 4, 5, 6, 7, 8, 9, False, "USD"),
    )
    check(
        "every cell's text is its own; streamed unknown is not streamed false",
        len(texts) == 3 and len({unknown.text, unstreamed.text, market.text}) == 3,
        f"{texts} {unknown.text} {unstreamed.text}",
    )
    other = customer.other()
    check(
        "the organization's other cell keeps only the organization and currency",
        other == Cell(Grain.CUSTOMER, "USD", org_id=7, collapsed=True)
        and other.text.endswith("|other"),
        other.text,
    )
    check(
        "a bucket starts at its minute, hour or day in UTC",
        [bucket_start(NOW, b) for b in RollupBucket]
        == [
            datetime(2026, 9, 27, 12, 30, tzinfo=UTC),
            datetime(2026, 9, 27, 12, 0, tzinfo=UTC),
            datetime(2026, 9, 27, tzinfo=UTC),
        ],
    )


def one_bucket() -> None:
    print("\n── a request's attempts and money in one bucket ──")
    priced = NOW.replace(hour=10, minute=59, second=30)
    reported = NOW.replace(hour=11, minute=1)
    row = attempt(at=reported)
    row.priced_at = priced
    timing = timing_contributions([row], frozenset())
    facts = RatingFacts({1: _snapshot(priced)}, {1: 1}, {1: Decimal("0.00055")})
    ledger = ledger_contributions([line(amount="0.00055")], facts)
    check(
        "an attempt reported at 11:01 of a request priced at 10:59 is bucketed "
        "at 10:59, where the request's ledger lines are",
        [c.at for c in timing] == [priced] == [c.at for c in ledger.contributions],
        f"{[c.at for c in timing]} {[c.at for c in ledger.contributions]}",
    )
    routed = route([*timing, *ledger.contributions], {}, now=reported, max_cells=100)
    hour = Measures()
    for (grain, bucket, start, _text), pending in routed.rows.items():
        if grain is Grain.CUSTOMER and bucket is RollupBucket.HOUR:
            check(
                "... so the hour holding the money is the hour holding the tokens",
                start == priced.replace(minute=0, second=0),
                f"{start}",
            )
            hour.merge(pending.measures)
    check(
        "the hour's merged cell: one request, one rated, its billed tokens and "
        "its money together",
        (hour.requests, hour.rated_requests) == (1, 1)
        and hour.amount_customer == Decimal("0.00055")
        and hour.qty_by_dim == {"uncached_tokens_in": Decimal(1000)},
        f"{hour.requests} {hour.rated_requests} {hour.amount_customer}",
    )


# ── Contributions ────────────────────────────────────────────────────────────


def contributions() -> None:
    print("\n── an attempt's contribution ──")
    ok = timing_measures(attempt(), latency=True)
    check(
        "a succeeded first attempt: one attempt, one request, its tokens",
        (ok.attempts, ok.requests, ok.succeeded, ok.failed) == (1, 1, 1, 0)
        and (ok.input_total, ok.cache_read, ok.out_gen) == (800, 200, 151)
        and ok.orgs == [7]
        and ok.errors_by_class == {},
    )
    own = timing_measures(attempt(org_id=70, provider_org_id=70), latency=True)
    retry = timing_measures(
        attempt(org_id=70, provider_org_id=70, attempt_no=2), latency=True
    )
    mixed = timing_measures(attempt(), latency=True)
    mixed.merge(own)
    check(
        "a request whose customer is the provider's own organization is its "
        "own traffic (a retry adds no request, own or not); another's is not; "
        "the counts merge",
        (own.requests, own.own_requests) == (1, 1)
        and (retry.requests, retry.own_requests) == (0, 0)
        and (ok.requests, ok.own_requests) == (1, 0)
        and (mixed.requests, mixed.own_requests) == (2, 1),
        f"{own.own_requests} {retry.own_requests} {mixed.own_requests}",
    )
    unsplit = timing_measures(attempt(content_out=None, reasoning=None), latency=True)
    both = timing_measures(attempt(), latency=True)
    both.merge(unsplit)
    check(
        "output keeps its parts apart: content 100 and reasoning 51 of 151; an "
        "attempt whose report split nothing adds its output and no part",
        (ok.content_out, ok.reasoning) == (100, 51)
        and (unsplit.out_gen, unsplit.content_out, unsplit.reasoning) == (151, 0, 0)
        and (both.out_gen, both.content_out, both.reasoning) == (302, 100, 51),
        f"{both.out_gen} {both.content_out} {both.reasoning}",
    )
    check(
        "its timings shape the latency sketches, one observation each, and the "
        "inter-token gaps merge in",
        [
            h.count
            for h in (
                ok.h_queue,
                ok.h_ttfb,
                ok.h_ttft,
                ok.h_ttft_content,
                ok.h_e2e,
                ok.h_client_e2e,
                ok.h_tps,
                ok.h_context,
            )
        ]
        == [1] * 8
        and ok.h_itl.count == 2
        and ok.h_e2e.sum == 900_000,
    )
    check(
        "output speed is (out_gen - 1) / decode seconds in milli-tokens/s: "
        "150 tokens over 0.78 s",
        output_tps_milli(attempt()) == 150 * 1_000_000_000 // 780_000
        and ok.h_tps.sum == 150 * 1_000_000_000 // 780_000,
        f"{output_tps_milli(attempt())}",
    )
    check(
        "no output speed with fewer than two tokens or unstreamed",
        output_tps_milli(attempt(out_gen=1)) is None
        and output_tps_milli(attempt(streamed=False)) is None,
    )
    failed = timing_measures(
        attempt(
            attempt_no=2, outcome=AttemptOutcome.FAILED, error=ErrorClass.UPSTREAM_5XX
        ),
        latency=True,
    )
    check(
        "a failed fallback counts (failed, its class) but is no request and "
        "shapes no latency",
        (failed.attempts, failed.requests, failed.failed) == (1, 0, 1)
        and failed.errors_by_class == {"upstream_5xx": 1}
        and failed.h_client_e2e.count == 0
        and failed.input_total == 0,
    )
    batch = timing_measures(attempt(), latency=False)
    check(
        "an async mode's attempt counts and shapes no latency",
        batch.succeeded == 1 and batch.h_e2e.count == 0 and batch.h_tps.count == 0,
    )
    quarter = timing_measures(attempt(), latency=True, context_limit=4 * ok.input_total)
    unlimited = timing_measures(attempt(), latency=True)
    check(
        "context_util: an attempt with its deployment's limit shapes input over "
        "limit in bps (a quarter full is 2500), capped at 20000, none without "
        "a limit",
        quarter.h_context_util.count == 1
        and abs(quarter.h_context_util.quantile(Fraction(1, 2)) - 2_500) <= 2_500 // 20
        and unlimited.h_context_util.count == 0
        and context_util_bps(1_000, 4_000) == 2_500
        and context_util_bps(100_000, 1_000) == 20_000
        and context_util_bps(None, 4_000) is None
        and context_util_bps(1_000, None) is None,
        f"{quarter.h_context_util.quantile(Fraction(1, 2))}",
    )

    print("\n── a ledger line's contribution ──")
    charge = line_measures(line(amount="0.00055", quantity="1000"), None)
    reversal = line_measures(
        line(amount="0.00055", quantity="1000", side=LedgerSide.CREDIT), None
    )
    discount = line_measures(
        line(
            amount="0.0001",
            account=LedgerAccount.PROMO_EXPENSE,
            role=LineRole.DISCOUNT,
        ),
        None,
    )
    payable = line_measures(
        line(
            amount="0.0004",
            account=LedgerAccount.PROVIDER_PAYABLE,
            side=LedgerSide.CREDIT,
            role=LineRole.PAYABLE,
        ),
        None,
    )
    check(
        "a charge adds the charged amount, its metric's amount and billed "
        "quantity, and the list amount",
        charge is not None
        and charge.amount_customer == Decimal("0.00055")
        and charge.amount_by_dim == {"uncached_tokens_in": Decimal("0.00055")}
        and charge.qty_by_dim == {"uncached_tokens_in": Decimal(1000)}
        and charge.amount_list == Decimal("0.00055")
        and charge.orgs == [7],
    )
    total = Measures()
    for m in (charge, reversal):
        assert m is not None
        total.merge(m)
    check(
        "its reversal subtracts everything it added",
        total.amount_customer == 0
        and total.amount_by_dim == {"uncached_tokens_in": Decimal(0)}
        and total.qty_by_dim == {"uncached_tokens_in": Decimal(0)},
    )
    check(
        "a discount moves the list amount only",
        discount is not None
        and discount.amount_customer == 0
        and discount.amount_list == Decimal("0.0001")
        and discount.list_by_dim == {"uncached_tokens_in": Decimal("0.0001")},
    )
    check("the provider's payable adds nothing", payable is None)
    first = line_measures(
        line(
            amount="0.0004",
            account=LedgerAccount.PROVIDER_PAYABLE,
            side=LedgerSide.CREDIT,
            role=LineRole.PAYABLE,
        ),
        FirstRating(Decimal("0.00123")),
    )
    check(
        "the first line of a first rating counts one rated request and its "
        "charge (in billionths) in the cost sketch, whatever account it is on",
        first is not None
        and first.rated_requests == 1
        and first.amount_customer == 0
        and first.h_request_cost.sum == 1_230_000,
    )
    wide = "12345678901234567890.123456789012345678"
    with one_digit_context():
        big = line_measures(line(amount=wide, quantity="123456789.000000001"), None)
        assert big is not None
        doubled = Measures()
        doubled.merge(big)
        doubled.merge(big)
        back = line_measures(
            line(amount=wide, quantity="123456789.000000001", side=LedgerSide.CREDIT),
            FirstRating(Decimal(wide)),
        )
        assert back is not None
        doubled.merge(back)
        cost = nano(Decimal("0.0000000014999"))
    check(
        "money is exact at ledger width under a one-digit trapped default "
        "context (no step reads it)",
        doubled.amount_customer == Decimal(wide)
        and doubled.qty_by_dim["uncached_tokens_in"] == Decimal("123456789.000000001")
        and cost == 1,
        f"{doubled.amount_customer} {cost}",
    )


def _snapshot(priced_at: datetime) -> RequestSnapshot:
    return RequestSnapshot(
        request_id=1,
        org_id=7,
        key_id=9,
        model_id=1,
        mode_id=5,
        tier_id=6,
        listing_id=2,
        offer_id=10,
        deployment_id=4,
        provider_id=3,
        provider_org_id=70,
        rate_card_id=1,
        contract_id=1,
        currency="USD",
        priced_at=priced_at,
        report_due_at=priced_at + timedelta(hours=1),
        client_app_id=8,
    )


def orphans() -> None:
    print("\n── a ledger line with no snapshot ──")
    facts = RatingFacts({1: _snapshot(NOW)}, {}, {})
    out = ledger_contributions(
        [
            line(amount="0.00055", line_id=41),
            line(amount="0.00055", line_id=42, request_id=2),
            line(amount="0.00020", line_id=43, request_id=3),
        ],
        facts,
    )
    check(
        "is never dropped silently: the lines whose request has no snapshot "
        "are named (for the cursor's unfoldable count and the log), the rest "
        "contribute",
        out.no_snapshot == (42, 43) and len(out.contributions) == 1,
        f"{out.no_snapshot} {len(out.contributions)}",
    )


# ── Routing ──────────────────────────────────────────────────────────────────


def _contributions(seed: int, count: int) -> list[Contribution]:
    """``count`` attempts and charge lines over two orgs, three apps, two
    models, spread over two days (seeded)."""
    rng = random.Random(seed)
    out: list[Contribution] = []
    for i in range(count):
        at = NOW - timedelta(minutes=rng.randrange(0, 36 * 60))
        org = rng.choice((7, 8))
        app = rng.choice((None, 11, 12))
        dims = Dims(
            rng.choice((1, 2)),
            2,
            3,
            4,
            5,
            6,
            org,
            app,
            rng.choice((None, 21, 22)),
            rng.choice((True, False, None)),
            "USD",
        )
        if i % 3 == 2:
            m = line_measures(
                line(amount=f"0.000{rng.randrange(1, 999)}", line_id=i), None
            )
            assert m is not None
            out.append(Contribution(dims, at, m))
            continue
        failed = rng.random() < 0.3
        row = attempt(
            outcome=AttemptOutcome.FAILED if failed else AttemptOutcome.SUCCEEDED,
            error=ErrorClass.CONNECT if failed else ErrorClass.NONE,
            at=at,
            e2e=rng.randrange(200_000, 2_000_000),
            out_gen=rng.randrange(2, 400),
        )
        out.append(Contribution(dims, at, timing_measures(row, latency=True)))
    return out


def _measures(routed: Routed) -> dict[RowKey, Measures]:
    return {key: slot.measures for key, slot in routed.rows.items()}


def _finer_merge(
    rows: dict[RowKey, Measures], coarse: RollupBucket, fine: RollupBucket
) -> list[str]:
    """Every ``coarse`` row compared to the merge of its ``fine`` rows."""
    wrong: list[str] = []
    for (grain, bucket, start, text), m in rows.items():
        if bucket is not coarse or fine not in GRAIN_BUCKETS[grain]:
            continue
        total = Measures()
        for (g, b, s, t), part in rows.items():
            if (g, b, t) == (grain, fine, text) and bucket_start(s, coarse) == start:
                total.merge(part)
        if total != m:
            wrong.append(f"{grain.value} {coarse.value} {start} {text}")
    return wrong


def _totals(routed: Routed, grain: Grain, bucket: RollupBucket) -> Measures:
    total = Measures()
    for (g, b, _s, _t), slot in sorted(
        routed.rows.items(), key=lambda kv: (kv[0][2], kv[0][3])
    ):
        if (g, b) == (grain, bucket):
            total.merge(slot.measures)
    return total


@settings(max_examples=25, deadline=None)
@given(st.integers(0, 10_000), st.integers(1, 90), st.integers(1, 5))
def _routing(seed: int, count: int, cuts: int) -> None:
    items = _contributions(seed, count)
    whole = route(items, {}, now=NOW, max_cells=10_000)
    rows = _measures(whole)
    assert _finer_merge(rows, RollupBucket.HOUR, RollupBucket.MINUTE) == []
    assert _finer_merge(rows, RollupBucket.DAY, RollupBucket.HOUR) == []
    shuffled = list(items)
    random.Random(seed + 1).shuffle(shuffled)
    assert _measures(route(shuffled, {}, now=NOW, max_cells=10_000)) == rows
    # The same contributions cut into batches, the cap's known cells carried
    # between them and each batch's rows merged into the last: the same rows.
    for cap in (10_000, 1):
        known: dict[tuple[Grain, datetime, int], set[str]] = {}
        merged: dict[RowKey, Measures] = {}
        step = max(1, len(items) // cuts)
        for lo in range(0, len(items), step):
            part = route(items[lo : lo + step], known, now=NOW, max_cells=cap)
            for key, slot in part.rows.items():
                merged.setdefault(key, Measures()).merge(slot.measures)
        assert merged == _measures(route(items, {}, now=NOW, max_cells=cap)), cap


def routing() -> None:
    print("\n── routing: hour == Σ minutes, order- and batch-free ──")
    try:
        _routing()
        ok, detail = True, ""
    except AssertionError as exc:
        ok, detail = False, str(exc)[:300]
    check(
        "every hour row is the merge of its minutes and every day row of its "
        "hours; order and batching change nothing (Hypothesis)",
        ok,
        detail,
    )

    items = _contributions(3, 120)
    free = route(items, {}, now=NOW, max_cells=10_000)
    capped = route(items, {}, now=NOW, max_cells=1)
    per_bucket: dict[tuple[Grain, datetime, int], set[str]] = {}
    for grain, bucket, start, text in capped.rows:
        if grain is Grain.MARKET or bucket is not GRAIN_BUCKETS[grain][0]:
            continue
        org = int(text.split("|o=")[1].split("|")[0])
        per_bucket.setdefault((grain, start, org), set()).add(text)
    check(
        "a cap of 1 keeps one cell per organization and finest bucket plus its "
        "other cell",
        all(
            len([t for t in texts if not t.endswith("|other")]) <= 1
            for texts in per_bucket.values()
        )
        and sum(capped.collapsed.values()) > 0,
        f"{capped.collapsed}",
    )
    same = all(
        _totals(capped, grain, bucket) == _totals(free, grain, bucket)
        for grain, buckets in GRAIN_BUCKETS.items()
        for bucket in buckets
    )
    check("... and moves no measure: the totals are the uncapped totals", same)

    old = Contribution(
        DIMS, NOW - timedelta(hours=50), timing_measures(attempt(), latency=True)
    )
    kept = {(g, b) for g, b, _s, _t in route([old], {}, now=NOW, max_cells=9).rows}
    check(
        "a contribution 50 hours old writes no minute row (past its 48 h), "
        "every hour and day row",
        (Grain.MARKET, RollupBucket.MINUTE) not in kept
        and {
            (Grain.MARKET, RollupBucket.HOUR),
            (Grain.MARKET, RollupBucket.DAY),
            (Grain.CUSTOMER, RollupBucket.HOUR),
            (Grain.CUSTOMER_KEY, RollupBucket.DAY),
        }
        <= kept,
        f"{kept}",
    )

    a, b, c = (Measures(orgs=list(range(n, n + 30))) for n in (0, 20, 40))
    left = Measures()
    for m in (a, b):
        left.merge(Measures(orgs=list(m.orgs)))
    left.merge(c)
    right = Measures(orgs=list(a.orgs))
    bc = Measures(orgs=list(b.orgs))
    bc.merge(c)
    right.merge(bc)
    check(
        f"the organizations set saturates at {ORGS_SATURATE} ids and merges "
        "associatively",
        left.orgs == right.orgs == list(range(ORGS_SATURATE)),
        f"{left.orgs}",
    )


def main() -> bool:
    orphans()
    cells()
    contributions()
    routing()
    one_bucket()
    return finish()


if __name__ == "__main__":
    run_main(main)
