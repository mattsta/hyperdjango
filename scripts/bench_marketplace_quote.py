#!/usr/bin/env python3
"""The marketplace quote's CPU path over 100 live windowed offers: rebuilt per
quote vs built once.

What a quote does per live offer once its rows are read: pick the card in
force at the instant (a ``WindowedChoice`` over the card windows), select its
price rows (the predicate matcher), and cost the declared tokens. Before the
built-object caches, every quote also rebuilt every card window
(``WeeklyWindow`` construction with all its proofs), every card's price
lists, and the offer's ``WindowedChoice`` (with its overlap proof) — for every
live offer, on every request.

Two modes, same inputs, no database (the rows are built in memory once):

* ``rebuild`` — the per-request work the quote path did before: per offer,
  ``weekly_window`` for each card window, ``assemble_offer_cards`` (price
  lists + ``WindowedChoice``), then pick, select and cost;
* ``cached`` — the path now: the built ``OfferCards`` read from a
  ``BuildOnceCache`` by offer id, then pick, select and cost.

Each mode runs single-threaded and on ``THREADS`` threads at once (each
thread quoting independently, with its own inputs), on the platform's scaling
core (``benchmarks/scaling/core.py``): ``RUNS`` passes of ``MIN_SECONDS``
each, alternating direction, the median reported with its speedup. The report goes to
``logs/bench_marketplace_quote.json`` and its path is printed; ``--profile``
instead cProfiles the cached path into ``logs/bench_marketplace_quote.profile.txt``;
``--stages`` measures the cached quote cut after each step (read the built
offer, pick the card, select its rows, cost the tokens) at one thread and at
``THREADS``, so the step that stops scaling is named rather than guessed.

Usage:
    HYPER_DEBUG=1 uv run scripts/bench_marketplace_quote.py

(``HYPER_DEBUG=1``: importing the service needs a signing secret; debug
signs with a per-process one. Nothing here signs.)
"""

import cProfile
import io
import json
import pstats
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.scaling.core import ScalingResult, measure_scaling  # noqa: E402
from benchmarks.scaling.registry import MakeWork  # noqa: E402
from hyperdjango.buildonce import BuildOnceCache, BuildOnceShelf  # noqa: E402
from hyperdjango.civil import Weekday  # noqa: E402
from hyperdjango.query_cache import NO_DATABASE  # noqa: E402
from hyperdjango.windows import WeeklySpan, WeeklyWindow  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    PER_MILLION,
    USAGE_METER,
    OfferCards,
    assemble_offer_cards,
    declared_usage,
    usage_rows,
    weekly_window,
)
from services.marketplace.models import (  # noqa: E402
    Predicate,
    PredicatePhase,
    PriceParty,
    PricingWindow,
    RateCard,
    RateCardPrice,
    WindowSpan,
)
from services.marketplace.policy import (  # noqa: E402
    CompiledPredicate,
    RequestFacts,
    compile_predicate,
)

OFFERS = 100
THREADS = 8
RUNS = 3
MIN_SECONDS = 1.0
REPORT = (
    Path(__file__).resolve().parent.parent / "logs" / "bench_marketplace_quote.json"
)
PROFILE = REPORT.with_suffix(".profile.txt")
PROFILE_QUOTES = 300

NEW_YORK = "America/New_York"
WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)


@dataclass(frozen=True, slots=True)
class Inputs:
    """The rows one quote over ``OFFERS`` offers reads, built once."""

    windows: dict[int, tuple[PricingWindow, list[WindowSpan]]]
    cards: dict[int, list[RateCard]]
    prices: dict[int, list[RateCardPrice]]
    predicates: dict[int, CompiledPredicate]


@dataclass(frozen=True, slots=True)
class ModeResult:
    mode: str
    threads: int
    quotes_per_second: float
    microseconds_per_quote: float
    speedup: float


def _window_rows(window_id: int, name: str, spans: tuple[WeeklySpan, ...]):
    window = PricingWindow(id=window_id, provider_id=1, name=name, zone=NEW_YORK)
    built = WeeklyWindow(name, NEW_YORK, spans)
    rows = [
        WindowSpan(
            id=window_id * 100 + i,
            window_id=window_id,
            start_minute=span.start_minute,
            end_minute=span.end_minute,
        )
        for i, span in enumerate(built.spans)
    ]
    return window, rows


def build_inputs() -> Inputs:
    peak = _window_rows(1, "ny-peak", WeeklySpan.every(WEEKDAYS, time(9), time(17)))
    off_peak = _window_rows(
        2,
        "ny-off-peak",
        (
            *WeeklySpan.every(WEEKDAYS[:4], time(17), time(9)),
            WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),
        ),
    )
    anything = compile_predicate(
        Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
    )
    cards: dict[int, list[RateCard]] = {}
    prices: dict[int, list[RateCardPrice]] = {}
    for offer_id in range(1, OFFERS + 1):
        offer_cards = [
            RateCard(
                id=offer_id * 10 + w,
                offer_id=offer_id,
                name=name,
                currency="USD",
                window_id=w,
            )
            for w, name in ((1, "peak"), (2, "off-peak"))
        ]
        cards[offer_id] = offer_cards
        for card in offer_cards:
            prices[card.id] = [
                RateCardPrice(
                    id=card.id * 10 + i,
                    rate_card_id=card.id,
                    meter=USAGE_METER,
                    unit="tokens",
                    dimension=dimension,
                    amount=Decimal(offer_id) / Decimal(100),
                    per=PER_MILLION,
                    party=PriceParty.CUSTOMER,
                    predicate_id=1,
                )
                for i, dimension in enumerate(("tokens_in", "tokens_out"))
            ]
    return Inputs({1: peak, 2: off_peak}, cards, prices, {1: anything})


@dataclass(frozen=True, slots=True)
class QuoteArgs:
    """What one quote brings: its instant, its request facts and the declared
    tokens. Built per thread, as each request builds its own — a quote whose
    inputs every thread shared would measure the harness's contention on
    them, not the quote's."""

    at: datetime
    facts: RequestFacts
    declared: dict[str, Decimal]
    quantities: list[tuple[str, str, Decimal]]


def own_args() -> QuoteArgs:
    """A fresh :class:`QuoteArgs`: Tuesday 16:59 in New York, 1,000 tokens in
    and 500 out (the declaration as a quote reads it: canonical quantities of
    every metric it states or implies, and their rows)."""
    at = datetime(2026, 10, 6, 16, 59, tzinfo=ZoneInfo(NEW_YORK)).astimezone(UTC)
    declared = declared_usage(1_000, 500)
    return QuoteArgs(
        at,
        RequestFacts(at, 1, 1, 1, 1, 1_000, {}, settled=False),
        declared,
        usage_rows(declared),
    )


def quote_rebuild(inputs: Inputs, args: QuoteArgs) -> int:
    """One quote as the path did it before: rebuild everything per offer."""
    priced = 0
    for offer_id, offer_cards in inputs.cards.items():
        windows = {
            wid: weekly_window(window, spans)
            for wid, (window, spans) in inputs.windows.items()
        }
        built = assemble_offer_cards(
            offer_id, offer_cards, inputs.prices, windows, inputs.predicates
        )
        priced += _price(built, args)
    return priced


def quote_cached(cache: BuildOnceShelf[int, OfferCards], args: QuoteArgs) -> int:
    """One quote as the path does it now: every offer read back built."""
    priced = 0
    for offer_id in range(1, OFFERS + 1):
        built = cache.get(offer_id)
        if built is not None:
            priced += _price(built, args)
    return priced


def _price(built: OfferCards, args: QuoteArgs) -> int:
    card = built.card_at(args.at)
    if card is None:
        return 0
    selection = card.select(args.facts, 1, 0)
    cost = selection.customer.cost(
        selection.declared_rows(args.declared, args.quantities)
    )
    return 1 if cost.amount >= 0 else 0


STAGES: tuple[str, ...] = ("lookup", "pick", "select", "cost")
"""The cached quote cut after each of its steps, for ``--stages``: read the
built offer, pick its card, select the card's rows, cost the tokens."""


def quote_stage(
    cache: BuildOnceShelf[int, OfferCards], args: QuoteArgs, stage: str
) -> int:
    """The cached quote over every offer, stopped after ``stage``."""
    done = 0
    for offer_id in range(1, OFFERS + 1):
        built = cache.get(offer_id)
        if built is None or stage == "lookup":
            done += built is not None
            continue
        card = built.card_at(args.at)
        if card is None or stage == "pick":
            done += card is not None
            continue
        selection = card.select(args.facts, 1, 0)
        if stage == "select":
            done += 1
            continue
        rows = selection.declared_rows(args.declared, args.quantities)
        done += selection.customer.cost(rows).amount >= 0
    return done


def measure_stages(cache: BuildOnceShelf[int, OfferCards]) -> None:
    """How each step of the cached quote scales: the quote cut after each of
    :data:`STAGES`, single-threaded and on ``THREADS`` threads, with the
    speedup. The first cut that loses the speedup names the step sharing
    state. Printed only; nothing is written."""
    for stage in STAGES:
        result = _measure(stage, _stage_work(cache, stage))
        one, many = result.points
        print(
            f"{stage:8} 1: {one.ops_per_sec:10.1f}/s  {THREADS}: "
            f"{many.ops_per_sec:10.1f}/s  {result.speedup_at(THREADS):5.2f}x"
        )


# Every measurement runs on the platform's one scaling core
# (benchmarks/scaling/core.py), whose discipline this bench once lacked and
# measured itself instead of the quote: each thread gets its OWN callable
# (a shared closure is a shared cell read per quote) and starts in an EMPTY
# context, as a serving thread does (a plain Thread inherits the starter's
# context, and with it the one decimal context every Decimal comparison
# reads). The quote scaled 2.1x on this bench's own threads and 4.7x on the
# core's, same code, same inputs.


def _measure(label: str, make_work: MakeWork) -> ScalingResult:
    return measure_scaling(
        make_work,
        threads=(1, THREADS),
        seconds=MIN_SECONDS,
        label=label,
        repeats=RUNS,
    )


def _rebuild_work(inputs: Inputs) -> MakeWork:
    def make_work(_index: int) -> Callable[[int], None]:
        args = own_args()
        quote = quote_rebuild
        held = inputs

        def work(_i: int) -> None:
            quote(held, args)

        return work

    return make_work


def _cached_work(cache: BuildOnceShelf[int, OfferCards]) -> MakeWork:
    def make_work(_index: int) -> Callable[[int], None]:
        args = own_args()
        quote = quote_cached
        held = cache

        def work(_i: int) -> None:
            quote(held, args)

        return work

    return make_work


def _stage_work(cache: BuildOnceShelf[int, OfferCards], stage: str) -> MakeWork:
    def make_work(_index: int) -> Callable[[int], None]:
        args = own_args()
        quote = quote_stage
        held = cache
        cut = stage

        def work(_i: int) -> None:
            quote(held, args, cut)

        return work

    return make_work


def mode_results(mode: str, result: ScalingResult) -> list[ModeResult]:
    """The report rows of one mode: quotes per second at each thread count."""
    return [
        ModeResult(
            mode,
            point.threads,
            round(point.ops_per_sec, 1),
            round(1e6 / point.ops_per_sec * point.threads, 1),
            round(result.speedup_at(point.threads), 2),
        )
        for point in result.points
    ]


def profile_cached(cache: BuildOnceShelf[int, OfferCards]) -> None:
    """cProfile the cached quote path (single thread), top 15 by self time,
    written to ``PROFILE`` — where the remaining per-offer cost is."""
    profiler = cProfile.Profile()
    profiler.enable()
    args = own_args()
    for _ in range(PROFILE_QUOTES):
        quote_cached(cache, args)
    profiler.disable()
    out = io.StringIO()
    pstats.Stats(profiler, stream=out).sort_stats("tottime").print_stats(15)
    PROFILE.write_text(out.getvalue())
    print(f"→ profile: {PROFILE}")


def main() -> None:
    inputs = build_inputs()
    # Pinned as the service's own (market._OFFER_CARDS) is: every quote reads
    # it once per offer from every thread. Built from no database, so kept on
    # the shelf of the source that names none.
    cache: BuildOnceShelf[int, OfferCards] = BuildOnceCache("bench", OFFERS).shelf(
        NO_DATABASE
    )
    windows = {
        wid: weekly_window(window, spans)
        for wid, (window, spans) in inputs.windows.items()
    }
    for offer_id, offer_cards in inputs.cards.items():
        cache.put(
            offer_id,
            assemble_offer_cards(
                offer_id, offer_cards, inputs.prices, windows, inputs.predicates
            ),
        )
    check = own_args()
    if quote_rebuild(inputs, check) != OFFERS or quote_cached(cache, check) != OFFERS:
        raise SystemExit("a mode did not price every offer")
    if "--profile" in sys.argv:
        profile_cached(cache)
        return
    if "--stages" in sys.argv:
        measure_stages(cache)
        return
    results = [
        *mode_results("rebuild", _measure("rebuild", _rebuild_work(inputs))),
        *mode_results("cached", _measure("cached", _cached_work(cache))),
    ]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(
        json.dumps(
            {"offers": OFFERS, "results": [asdict(r) for r in results]}, indent=2
        )
    )
    for r in results:
        print(
            f"{r.mode:8} threads={r.threads:2}  {r.quotes_per_second:10.1f} quotes/s"
            f"  {r.microseconds_per_quote:9.1f} µs/quote (per thread)"
            f"  {r.speedup:5.2f}x"
        )
    print(f"→ report: {REPORT}")


if __name__ == "__main__":
    main()
