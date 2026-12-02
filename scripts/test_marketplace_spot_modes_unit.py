"""Spot modes and the spot market's numbers, pure (SP1-5, SP1-6).

Everything here is a function of values — no database:

  - **schedule** (``spot_modes.schedule_post``) over New York business hours
    (Mon–Fri 09:00–17:00) across the spring-forward week of 2026 and a
    dated exception: the boundary tick is posted two minutes ahead and
    takes effect AT the boundary instant (09:00 EST = 14:00 UTC before the
    switch, 09:00 EDT = 13:00 UTC after it); a closed holiday posts no
    opening; a tick lives until the next change plus five minutes, at most
    24 h; nothing is posted twice for one boundary, a missing ask is posted
    at once (and not while one is announced at the right prices), an ask
    about to expire is refreshed; an increase notice longer than the
    default lookahead moves the post ahead by it;
  - **formula** (``spot_modes.formula_tick``): a fixture utilization series
    gives the exact EWMA, raw price and clamped price per period (step
    capped up and down); Hypothesis — over random series and bounds, every
    price is ledger-exact, inside the floor and ceiling, and within the step
    of the previous (what the post verb checks, so a formula tick is never
    refused for its size); ``formula_of`` refuses each malformed field by
    name; a stale index is two periods of unfolded attempts; the period read
    ends at the rollup's fold (a minute still being folded stays out);
  - **subscriptions** (``spot_notify.crossed``): below / above fire on the
    crossing only, change_bps on a large enough move;
  - **daily summaries** (``spot_market.daily_summary``) — Hypothesis over
    minute-aligned tick sequences (pending increases, decreases that
    supersede them, expiries, a policy change) against a reference that
    applies the tick rule minute by minute: open, high, low, close,
    time-weighted average, covered seconds and the count all equal;
  - **manipulation signals**: an offer posting low and selling high scores
    its bait in basis points; an ask withdrawn by a higher one within ten
    minutes with no sale counts, and names the offer only as a habit (three,
    a third of its rises); two providers moving together minute by minute
    are a collusion pair, one moving alone is not; ticks a schedule or a
    formula posted are the platform's, never read as the provider's moves;
    the doctor WARNs naming what is flagged;
  - **the demand grain** (``rollups``): a route decision's measures go to
    its demand cell only — decisions, routed, refused on price, the bid
    sketches and the unfilled amount — at minute, hour and day, hour ==
    Σ minutes; the spot sums of a ledger line of a spot sale; the per-metric
    sketches round-trip through the row; the disclosure authority's demand
    rule.

Run: uv run hyper-test marketplace_spot_modes_unit

Peak RSS: small (pure; Hypothesis ≤ 200 examples a property, a few rows each).
"""

# hyper-test: unit

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from hyperdjango.civil import Weekday
from hyperdjango.doctor import CheckStatus
from hyperdjango.pricing import quantize_for_ledger
from hyperdjango.sketch import COST_NANO, ExpHistogram
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.windows import WeeklySpan, WeeklyWindow, WindowException
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.models import (
    Grain,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
    PerfRollup,
    RollupBucket,
    RouteDecision,
    RouteOutcome,
    SpotMode,
    ThresholdKind,
)
from services.marketplace.rollups import (
    Contribution,
    Dims,
    Measures,
    decision_contributions,
    line_measures,
    route,
)
from services.marketplace.routing_checks import evaluate_spot_signals
from services.marketplace.spot_ask import SpotAsk, SpotPrices
from services.marketplace.spot_jobs import DemandCells
from services.marketplace.spot_market import (
    OfferPlace,
    PolicySpan,
    Signals,
    TickRow,
    amount_text,
    bait_of,
    collusion_pairs,
    daily_summary,
    moves_by_minute,
)
from services.marketplace.spot_modes import (
    SCHEDULE_OVERLAP,
    Bounds,
    FormulaSpec,
    ScheduleSpec,
    SpotModeRefused,
    WindowState,
    clamp,
    folded_end,
    formula_of,
    formula_tick,
    index_stale,
    schedule_key,
    schedule_post,
)
from services.marketplace.spot_notify import crossed

NY = "America/New_York"
WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
OPEN = {"tokens_out": Decimal("0.000004")}
CLOSED = {"tokens_out": Decimal("0.000003")}
SPEC = ScheduleSpec(7, OPEN, CLOSED)
POLICY = 11


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def _ask(
    prices: dict[str, Decimal],
    effective: datetime,
    expires: datetime,
    *,
    policy: int = POLICY,
    seq: int = 1,
) -> SpotAsk:
    return SpotAsk(
        SpotPrices(seq, seq, effective, tuple(sorted(prices.items()))),
        policy,
        expires,
        effective,
    )


def _window(*exceptions: WindowException) -> WeeklyWindow:
    return WeeklyWindow(
        "business", NY, WeeklySpan.every(WEEKDAYS, time(9), time(17)), exceptions
    )


# ── Schedule ─────────────────────────────────────────────────────────────────


def schedule_tour() -> None:
    print("\n== schedule: boundary ticks across a DST week and a holiday ==")
    window = _window(WindowException.closed(date(2026, 3, 11)))
    # Friday 6 March, EST: 09:00 is 14:00 UTC.
    now = _utc(2026, 3, 6, 13, 58)
    held = _ask(CLOSED, now - timedelta(hours=10), now + timedelta(hours=6))
    post = schedule_post(window, SPEC, POLICY, held, held, now, timedelta(0))
    check(
        "two minutes before the opening (EST), the open tick is posted for "
        "14:00 UTC exactly",
        post is not None
        and post.reason == "boundary"
        and post.effective_at == _utc(2026, 3, 6, 14, 0)
        and post.state is WindowState.OPEN
        and dict(post.prices) == OPEN
        and post.key == schedule_key(POLICY, _utc(2026, 3, 6, 14, 0)),
        repr(post),
    )
    check(
        "it lives until the close (17:00 EST = 22:00 UTC) plus five minutes",
        post is not None
        and post.expires_at == _utc(2026, 3, 6, 22, 0) + SCHEDULE_OVERLAP,
        repr(post),
    )
    announced = _ask(OPEN, _utc(2026, 3, 6, 14, 0), _utc(2026, 3, 6, 22, 5), seq=2)
    check(
        "once announced it is not posted again",
        schedule_post(window, SPEC, POLICY, held, announced, now, timedelta(0)) is None,
    )
    # Monday 9 March, EDT since Sunday: 09:00 is 13:00 UTC.
    now = _utc(2026, 3, 9, 12, 58)
    held = _ask(CLOSED, now - timedelta(hours=10), now + timedelta(hours=6))
    post = schedule_post(window, SPEC, POLICY, held, held, now, timedelta(0))
    check(
        "after the switch to daylight time the opening is 13:00 UTC",
        post is not None and post.effective_at == _utc(2026, 3, 9, 13, 0),
        repr(post),
    )
    # Tuesday evening: the close, then Wednesday 11 March is a holiday.
    now = _utc(2026, 3, 10, 20, 59)
    held = _ask(OPEN, now - timedelta(hours=7), now + timedelta(hours=1))
    post = schedule_post(window, SPEC, POLICY, held, held, now, timedelta(0))
    check(
        "the close is posted for 21:00 UTC; over the holiday the next change "
        "is Thursday's opening, past 24 h — the tick lives 24 h",
        post is not None
        and post.effective_at == _utc(2026, 3, 10, 21, 0)
        and dict(post.prices) == CLOSED
        and post.expires_at == _utc(2026, 3, 11, 21, 0),
        repr(post),
    )
    now = _utc(2026, 3, 11, 12, 58)
    held = _ask(CLOSED, _utc(2026, 3, 10, 21, 0), _utc(2026, 3, 11, 21, 0))
    check(
        "on the holiday no opening is posted",
        schedule_post(window, SPEC, POLICY, held, held, now, timedelta(0)) is None,
    )
    now = _utc(2026, 3, 11, 20, 59)
    refresh = schedule_post(window, SPEC, POLICY, held, held, now, timedelta(0))
    check(
        "an ask about to expire with nothing announced is refreshed at once, "
        "same prices",
        refresh is not None
        and refresh.reason == "refresh"
        and refresh.effective_at == now
        and dict(refresh.prices) == CLOSED,
        repr(refresh),
    )
    missing = schedule_post(window, SPEC, POLICY, None, None, now, timedelta(0))
    other = _ask(OPEN, now - timedelta(hours=1), now + timedelta(hours=5), policy=3)
    check(
        "no ask of the policy in force (none, or another policy's) is "
        "posted at once at the window's state",
        missing is not None
        and missing.reason == "missing"
        and missing.effective_at == now
        and dict(missing.prices) == CLOSED
        and schedule_post(window, SPEC, POLICY, other, other, now, timedelta(0))
        == missing,
        repr(missing),
    )
    coming = _ask(CLOSED, now + timedelta(minutes=5), now + timedelta(hours=5), seq=4)
    check(
        "…but not while an ask at the right prices is announced",
        schedule_post(window, SPEC, POLICY, None, coming, now, timedelta(0)) is None,
    )
    now = _utc(2026, 3, 12, 12, 30)
    held = _ask(CLOSED, now - timedelta(hours=3), now + timedelta(hours=9))
    early = schedule_post(window, SPEC, POLICY, held, held, now, timedelta(minutes=40))
    check(
        "an increase notice of 40 minutes posts the opening 41 minutes ahead "
        "(so the increase takes effect on the boundary)",
        early is not None and early.effective_at == _utc(2026, 3, 12, 13, 0),
        repr(early),
    )


# ── Formula ──────────────────────────────────────────────────────────────────

FORMULA = FormulaSpec(
    base={"tokens_out": Decimal("0.000003")},
    target=Decimal("0.70"),
    k=Decimal("1.5"),
    smoothing=Decimal("0.5"),
    period=timedelta(seconds=300),
    declared_rps=Decimal(1),
)
FLOOR = {"tokens_out": Decimal("0.000001")}
CEILING = {"tokens_out": Decimal("0.00001")}


def formula_tour() -> None:
    print("\n== formula: EWMA, raw, clamp, step ==")
    expected = [
        (210, Decimal("0.7"), "0.000003"),
        (300, Decimal("0.85"), "0.0000036"),  # raw 0.000003675, step +20 %
        (300, Decimal("0.925"), "0.0000040125"),  # raw inside the step
        (0, Decimal("0.4625"), "0.00000321"),  # raw 0.00000193125, step −20 %
    ]
    previous: SpotAsk | None = None
    smoothed: Decimal | None = None
    ok: list[str] = []
    at = _utc(2026, 9, 28, 12, 0)
    for n, (requests, ewma, price) in enumerate(expected, 1):
        tick = formula_tick(FORMULA, FLOOR, CEILING, 2000, previous, smoothed, requests)
        got = tick.prices["tokens_out"]
        if tick.smoothed != ewma or got != Decimal(price):
            ok.append(f"period {n}: {tick.smoothed} {got}")
        previous = _ask(dict(tick.prices), at, at + timedelta(hours=1), seq=n)
        smoothed = tick.smoothed
    check(
        "the fixture series prices exactly: 0.000003, 0.0000036 (capped up), "
        "0.0000040125, 0.00000321 (capped down)",
        not ok,
        "; ".join(ok),
    )
    refused: dict[str, str] = {}
    good = FORMULA.stored()
    for name, change in (
        ("target", {"target": "1.5"}),
        ("k", {"k": "11"}),
        ("smoothing", {"smoothing": "0"}),
        ("period_seconds", {"period_seconds": 30}),
        ("declared_rps", {"declared_rps": "0"}),
        ("index", {"index": "sentiment"}),
        ("unknown", {"surge": "1"}),
        ("base", {"base": {}}),
    ):
        try:
            formula_of({**good, **change})
            refused[name] = ""
        except SpotModeRefused as exc:
            refused[name] = str(exc)
    check(
        "formula_of refuses each malformed field by name",
        all(refused.values()),
        str(refused),
    )
    check(
        "the stored form reads back to the spec",
        formula_of(FORMULA.stored()) == FORMULA,
    )
    now = _utc(2026, 9, 28, 12, 0)
    check(
        "the index is stale past two periods of unfolded attempts, not before",
        index_stale(now - timedelta(seconds=601), now, FORMULA.period)
        and not index_stale(now - timedelta(seconds=600), now, FORMULA.period)
        and not index_stale(None, now, FORMULA.period),
    )
    # 12:03:30, the rollup folded every attempt before 12:03:10: the minute
    # 12:03 is still being folded (900 requests so far), the ones before it
    # are complete (100 in 12:02).
    minute = _utc(2026, 9, 28, 12, 3)
    cells = DemandCells({(4, minute - timedelta(minutes=1)): 100, (4, minute): 900})
    at = minute + timedelta(seconds=30)
    end = folded_end(at, minute + timedelta(seconds=10))
    read = cells.over(4, end - FORMULA.period, end)
    posted = formula_tick(FORMULA, FLOOR, CEILING, 2000, None, None, read)
    folded_only = formula_tick(FORMULA, FLOOR, CEILING, 2000, None, None, 100)
    check(
        "the formula reads the period ending at the rollup's fold: an attempt "
        "unfolded inside the last minute keeps that minute out, and the price "
        "is the one the folded minutes give",
        end == minute
        and read == 100
        and posted == folded_only
        and folded_end(at, None) == minute
        and folded_end(at, at + timedelta(minutes=5)) == minute,
        f"end={end} read={read}",
    )


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    series=st.lists(st.integers(0, 5000), min_size=1, max_size=8),
    base=st.integers(1, 10_000).map(lambda n: Decimal(n).scaleb(-9)),
    k=st.integers(0, 100).map(lambda n: Decimal(n) / 10),
    smoothing=st.integers(1, 100).map(lambda n: Decimal(n) / 100),
    step=st.integers(1, 5000),
    floor=st.integers(0, 5000).map(lambda n: Decimal(n).scaleb(-9)),
    width=st.integers(0, 20_000).map(lambda n: Decimal(n).scaleb(-9)),
)
def property_formula_prices_pass_the_verb(
    series: list[int],
    base: Decimal,
    k: Decimal,
    smoothing: Decimal,
    step: int,
    floor: Decimal,
    width: Decimal,
) -> None:
    spec = FormulaSpec(
        {"tokens_out": base},
        Decimal("0.7"),
        k,
        smoothing,
        timedelta(seconds=300),
        Decimal(2),
    )
    low = {"tokens_out": floor}
    high = {"tokens_out": floor + width}
    previous: SpotAsk | None = None
    smoothed: Decimal | None = None
    at = _utc(2026, 9, 28)
    for n, requests in enumerate(series, 1):
        tick = formula_tick(spec, low, high, step, previous, smoothed, requests)
        price = tick.prices["tokens_out"]
        assert quantize_for_ledger(price) == price, price
        assert low["tokens_out"] <= price <= high["tokens_out"], (price, low, high)
        if previous is not None:
            before = previous.prices.customer("tokens_out")
            assert before is not None
            if before == 0:
                assert price == 0
            else:
                assert abs(price - before) * 10_000 <= step * before, (price, before)
        previous = _ask({"tokens_out": price}, at, at + timedelta(hours=1), seq=n)
        smoothed = tick.smoothed


def clamp_tour() -> None:
    bounds = Bounds(Decimal("0.1"), Decimal("0.9"), Decimal("0.3"), 1000)
    check(
        "clamp rounds towards the interior at the ledger's scale",
        clamp(Decimal(5), bounds) == Decimal("0.33")
        and clamp(Decimal(0), bounds) == Decimal("0.27")
        and clamp(Decimal("0.3000000000000000001"), bounds) == Decimal("0.3"),
    )


# ── Subscriptions ────────────────────────────────────────────────────────────


def crossing_tour() -> None:
    print("\n== subscriptions: crossings ==")
    v = Decimal("0.000002")
    below, above, moved = (
        ThresholdKind.BELOW,
        ThresholdKind.ABOVE,
        ThresholdKind.CHANGE_BPS,
    )
    check(
        "below fires on the crossing only; a first ask under the line crosses it",
        crossed(below, v, Decimal("0.000003"), Decimal("0.0000019"))
        and not crossed(below, v, Decimal("0.0000019"), Decimal("0.0000018"))
        and crossed(below, v, None, Decimal("0.000001"))
        and not crossed(below, v, Decimal("0.000003"), Decimal("0.000002")),
    )
    check(
        "above mirrors it",
        crossed(above, v, Decimal("0.000002"), Decimal("0.0000021"))
        and not crossed(above, v, Decimal("0.0000021"), Decimal("0.0000022")),
    )
    check(
        "change_bps fires on a move of at least its basis points",
        crossed(moved, Decimal(500), Decimal("1.00"), Decimal("1.05"))
        and crossed(moved, Decimal(500), Decimal("1.00"), Decimal("0.95"))
        and not crossed(moved, Decimal(500), Decimal("1.00"), Decimal("1.0499"))
        and not crossed(moved, Decimal(1), None, Decimal("1.00")),
    )


# ── Daily summaries ──────────────────────────────────────────────────────────

START = _utc(2026, 9, 28, 0, 0)
SPAN_MINUTES = 180
M = timedelta(minutes=1)


def _rule(
    ticks: list[TickRow], policies: list[PolicySpan], at: datetime
) -> TickRow | None:
    """The reference: the tick rule, written again from the spec."""
    live = [t for t in ticks if t.effective_at <= at]
    if not live:
        return None
    top = max(live, key=lambda t: t.seq)
    if at >= top.expires_at:
        return None
    held = [p for p in policies if p.holds_at(at)]
    if not held or held[0].id != top.policy_id or held[0].suspended:
        return None
    return top


_TICKS = st.lists(
    st.tuples(
        st.integers(-60, SPAN_MINUTES + 30),  # effective, minutes from START
        st.integers(1, 240),  # lifetime, minutes
        st.integers(1, 99),  # price, cents
        st.sampled_from([1, 2]),  # policy
    ),
    min_size=1,
    max_size=10,
)
_SUMMARIES = [0]
"""How many examples summarised a covered day — the named ones below every
run; random draws only add to them."""

#: Covered days, named: one tick over the whole span under one policy; a
#: policy switch at noon handing over to a later tick of the new policy; a tick
#: that took effect before the day and expires inside it.
_ONE_TICK_ALL_DAY = ([(0, 240, 50, 1)], SPAN_MINUTES)
_POLICY_SWITCH_MIDSPAN = ([(0, 240, 50, 1), (90, 240, 70, 2)], 90)
_TICK_FROM_BEFORE_THE_DAY = ([(-30, 60, 20, 1)], SPAN_MINUTES)
_NAMED_SUMMARIES = 3


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(raw=_TICKS, switch=st.integers(0, SPAN_MINUTES))
@example(*_ONE_TICK_ALL_DAY)
@example(*_POLICY_SWITCH_MIDSPAN)
@example(*_TICK_FROM_BEFORE_THE_DAY)
def property_summary_is_the_rule(
    raw: list[tuple[int, int, int, int]], switch: int
) -> None:
    ticks = [
        TickRow(
            seq,
            seq,
            policy,
            START + eff * M,
            START + (eff + life) * M,
            (("tokens_out", Decimal(price) / 100),),
        )
        for seq, (eff, life, price, policy) in enumerate(raw, 1)
    ]
    policies = [
        PolicySpan(1, START - timedelta(days=3), START + switch * M),
        PolicySpan(2, START + switch * M, None),
    ]
    summary = daily_summary(ticks, policies, START, START + SPAN_MINUTES * M)
    seen: list[Decimal] = []
    for minute in range(SPAN_MINUTES):
        tick = _rule(ticks, policies, START + minute * M)
        if tick is not None:
            seen.append(tick.prices[0][1])
    assert summary.covered_seconds == 60 * len(seen), (summary, len(seen))
    assert summary.ticks == sum(
        1 for t in ticks if START <= t.effective_at < START + SPAN_MINUTES * M
    )
    if not seen:
        assert not summary.metrics
        return
    day = summary.metrics["tokens_out"]
    twap = sum((Fraction(p) for p in seen), Fraction(0)) / len(seen)
    assert (day.open, day.close) == (amount_text(seen[0]), amount_text(seen[-1]))
    assert (day.high, day.low) == (amount_text(max(seen)), amount_text(min(seen)))
    assert day.twap == amount_text(twap), (day.twap, twap)
    _SUMMARIES[0] += 1


# ── Signals ──────────────────────────────────────────────────────────────────


def signals_tour() -> None:
    print("\n== manipulation signals ==")
    place = OfferPlace(5, 50, 500, 9)
    policy = [PolicySpan(1, START - timedelta(days=1), None)]
    # Low (0.10) for 50 minutes, then 0.20 for 10: the time-weighted average
    # is 0.1166…; all six sales are at 0.20 — 7142 bps above it.
    ticks = [
        TickRow(1, 1, 1, START, START + timedelta(hours=2), (("m", Decimal("0.10")),)),
        TickRow(
            2,
            2,
            1,
            START + 50 * M,
            START + timedelta(hours=2),
            (("m", Decimal("0.20")),),
        ),
    ]
    sold = {2: [{"m": Decimal("0.20")}] * 6}
    bait = bait_of(place, ticks, policy, sold, START, START + 60 * M)
    check(
        "posting low and selling high scores its bait in basis points (flagged)",
        bait.score_bps == 7142 and bait.sales == 6 and bait.flagged,
        repr(bait),
    )
    fair = bait_of(
        place, ticks, policy, {1: [{"m": Decimal("0.10")}] * 6}, START, START + 60 * M
    )
    check(
        "selling at the low ask scores below zero (not flagged)",
        fair.score_bps is not None and fair.score_bps < 0 and not fair.flagged,
        repr(fair),
    )
    quick = [
        TickRow(1, 1, 1, START, START + timedelta(hours=2), (("m", Decimal("0.10")),)),
        TickRow(
            2,
            2,
            1,
            START + 5 * M,
            START + timedelta(hours=2),
            (("m", Decimal("0.30")),),
        ),
    ]
    withdrawn = bait_of(place, quick, policy, {}, START, START + 60 * M)
    check(
        "an ask replaced by a higher one within 10 minutes with no sale is "
        "withdrawn before any fill — one is a re-pricing, not named",
        withdrawn.withdrawn == 1 and withdrawn.rises == 1 and not withdrawn.flagged,
        repr(withdrawn),
    )

    def rising(minutes: list[int], source: SpotMode) -> list[TickRow]:
        rows = [
            TickRow(
                1, 1, 1, START, START + timedelta(hours=2), (("m", Decimal("0.10")),)
            )
        ]
        for n, minute in enumerate(minutes, 2):
            rows.append(
                TickRow(
                    n,
                    n,
                    1,
                    START + minute * M,
                    START + timedelta(hours=2),
                    (("m", Decimal("0.10") + Decimal(n) / 100),),
                    source,
                )
            )
        return rows

    habit = bait_of(
        place, rising([5, 10, 15], SpotMode.PUSH), policy, {}, START, START + 60 * M
    )
    platform = bait_of(
        place, rising([5, 10, 15], SpotMode.FORMULA), policy, {}, START, START + 60 * M
    )
    check(
        "three rises withdrawn before any fill, all of the provider's rises, "
        "are a habit (named); the same moves posted by a formula are the "
        "platform's, not the provider's (no rise counted, not named)",
        habit.withdrawn == 3
        and habit.rises == 3
        and habit.flagged
        and platform.rises == 0
        and not platform.flagged,
        f"{habit!r} / {platform!r}",
    )
    formula_ticks = [
        TickRow(1, 1, 1, START, START + timedelta(hours=2), (("m", Decimal("0.10")),)),
        TickRow(
            2,
            2,
            1,
            START + 50 * M,
            START + timedelta(hours=2),
            (("m", Decimal("0.20")),),
            SpotMode.FORMULA,
        ),
    ]
    priced_by_formula = bait_of(
        place,
        [replace(formula_ticks[0], source=SpotMode.FORMULA), formula_ticks[1]],
        policy,
        sold,
        START,
        START + 60 * M,
    )
    check(
        "a formula prices high exactly when sales happen: with no tick the "
        "provider pushed in the window there is no bait score",
        priced_by_formula.score_bps is None and not priced_by_formula.flagged,
        repr(priced_by_formula),
    )
    finding = evaluate_spot_signals(Signals(START, START + 60 * M, (bait, fair), ()))
    quiet = evaluate_spot_signals(Signals(START, START + 60 * M, (fair,), ()))
    check(
        "the doctor WARNs naming what the signals flagged, and passes when nothing is",
        finding.status is CheckStatus.WARN
        and "offer 5" in finding.detail
        and quiet.status is CheckStatus.PASS,
        f"{finding.status} {finding.detail} / {quiet.status}",
    )

    def moving(
        times: list[int], up: bool, source: SpotMode = SpotMode.PUSH
    ) -> list[TickRow]:
        rows = [TickRow(0, 0, 1, START - M, START + 5 * 60 * M, (("m", Decimal(1)),))]
        price = Decimal(1)
        for n, minute in enumerate(times, 1):
            price = price + Decimal("0.01") if up else price - Decimal("0.01")
            rows.append(
                TickRow(
                    n,
                    n,
                    1,
                    START + minute * M,
                    START + 5 * 60 * M,
                    (("m", price),),
                    source,
                )
            )
        return rows

    together = [3, 9, 15, 21, 27, 33]
    moves = {
        (9, 1): moves_by_minute(moving(together, True), START),
        (9, 2): moves_by_minute(moving(together, True), START),
        (9, 3): moves_by_minute(moving([4, 10, 16, 22, 28, 34], True), START),
        # Two formula offers on one demand index move together by
        # construction: the platform's moves, never a pair.
        (9, 4): moves_by_minute(moving(together, True, SpotMode.FORMULA), START),
        (9, 5): moves_by_minute(moving(together, True, SpotMode.FORMULA), START),
    }
    pairs = collusion_pairs(moves)
    check(
        "two providers moving the same way in the same six minutes are a pair; "
        "the one moving a minute apart is not, nor two whose moves a formula "
        "posted",
        [(p.provider_a, p.provider_b, p.co_moves) for p in pairs] == [(1, 2, 6)],
        repr(pairs),
    )


# ── The demand grain ─────────────────────────────────────────────────────────

AT = _utc(2026, 9, 28, 12, 30, 15)


def _decision(
    n: int,
    outcome: RouteOutcome,
    org: int,
    *,
    bid_request: Decimal | None = None,
    bid_unit: dict[str, str] | None = None,
    unfilled_worst: Decimal | None = None,
) -> RouteDecision:
    return RouteDecision(
        id=n,
        uid=f"u{n}",
        decided_at=AT + timedelta(minutes=n % 3),
        org_id=org,
        model_id=9,
        mode_id=1,
        tier_id=2,
        currency="USD",
        policy_key="k",
        seed="0" * 16,
        sort="default",
        outcome=outcome,
        bid_request=bid_request,
        bid_unit={} if bid_unit is None else bid_unit,
        unfilled_worst=unfilled_worst,
    )


def demand_tour() -> None:
    print("\n== the demand grain ==")
    rows = [
        _decision(1, RouteOutcome.ROUTED, 1, bid_request=Decimal("0.05")),
        _decision(
            2,
            RouteOutcome.REFUSED_PRICE,
            2,
            bid_unit={"tokens_out": "0.000002"},
            unfilled_worst=Decimal("0.0031"),
        ),
        _decision(3, RouteOutcome.REFUSED_PRICE, 3, unfilled_worst=Decimal("0.002")),
        _decision(4, RouteOutcome.REFUSED_POLICY, 3),
    ]
    routed = route(decision_contributions(rows), {}, now=AT, max_cells=10)
    grains = {g for g, _b, _s, _t in routed.rows}
    total: dict[RollupBucket, Measures] = {}
    for (_g, bucket, _s, _t), slot in routed.rows.items():
        total.setdefault(bucket, Measures()).merge(slot.measures)
    hour = total[RollupBucket.HOUR]
    check(
        "decisions go to the demand grain only, at minute, hour and day",
        grains == {Grain.DEMAND} and set(total) == set(RollupBucket),
        f"{grains} {set(total)}",
    )
    check(
        "the hour holds 4 decisions, 1 routed, 2 refused on price, 0.0051 "
        "unfilled, one per-request and one per-unit bid",
        (hour.decisions, hour.routed, hour.refused_price) == (4, 1, 2)
        and hour.unfilled_amount == Decimal("0.0051")
        and hour.h_bid_request.count == 1
        and hour.h_bid_unit["tokens_out"].count == 1
        and hour.h_unfilled.count == 2
        and sorted(hour.orgs) == [1, 2, 3],
        repr(hour)[:300],
    )
    minutes = Measures()
    for bucket_measures in (
        slot.measures
        for (_g, b, _s, _t), slot in routed.rows.items()
        if b is RollupBucket.MINUTE
    ):
        minutes.merge(bucket_measures)
    check("the hour is the merge of its minutes", minutes == hour)
    row = PerfRollup(
        grain=Grain.DEMAND,
        bucket=RollupBucket.HOUR,
        bucket_start=AT,
        cell="c",
        currency="USD",
    )
    hour.apply_to(row)
    check("a row's measures read back exactly", Measures.of_row(row) == hour)
    line = LedgerEntry(
        id=1,
        request_id=1,
        rating_id=1,
        account=LedgerAccount.CUSTOMER_RECEIVABLE,
        side=LedgerSide.DEBIT,
        role=LineRole.CHARGE,
        metric_code="tokens_out",
        amount=Decimal("0.004"),
        quantity=Decimal(1000),
        unit_price=Decimal("0.000004"),
        currency="USD",
        customer_org_id=1,
    )
    spot = line_measures(line, None, spot=True)
    plain = line_measures(line, None)
    check(
        "a spot sale's receivable line adds to the spot sums; a card sale's not",
        spot is not None
        and spot.spot_list_by_dim == {"tokens_out": Decimal("0.004")}
        and spot.spot_qty_by_dim == {"tokens_out": Decimal(1000)}
        and plain is not None
        and not plain.spot_list_by_dim,
    )
    k = KAnonymity(3, 4)
    check(
        "the demand side is disclosed at k organizations and the floor of "
        "decisions, not below either",
        k.publishes_demand({1, 2, 3}, 4)
        and not k.publishes_demand({1, 2}, 40)
        and not k.publishes_demand({1, 2, 3}, 3),
    )
    sketch = ExpHistogram(COST_NANO)
    sketch.add(2000)
    check(
        "a contribution carries its grains",
        Contribution(
            Dims(9, None, None, None, 1, 2, 1, None, None, None, "USD"),
            AT,
            Measures(),
        ).grains
        == (Grain.MARKET, Grain.CUSTOMER, Grain.CUSTOMER_KEY)
        and sketch.count == 1,
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — spot modes and the spot market (pure)")
    print("=" * 64)
    schedule_tour()
    formula_tour()
    # Every example of this property takes its one path, so a count of them
    # protected nothing: reaching the check is the property holding.
    property_formula_prices_pass_the_verb()
    check(
        "every formula price is ledger-exact, bounded and within the step (Hypothesis)",
        True,
    )
    clamp_tour()
    crossing_tour()
    property_summary_is_the_rule()
    # pinned: _ONE_TICK_ALL_DAY, _POLICY_SWITCH_MIDSPAN, _TICK_FROM_BEFORE_THE_DAY
    summarised = _SUMMARIES[0] >= _NAMED_SUMMARIES
    check(
        "a daily summary equals the tick rule applied minute by minute "
        "(Hypothesis; the named covered days every run)",
        summarised,
        str(_SUMMARIES[0]),
    )
    signals_tour()
    demand_tour()
    return finish()


if __name__ == "__main__":
    run_main(main)
