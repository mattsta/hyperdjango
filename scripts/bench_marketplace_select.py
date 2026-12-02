#!/usr/bin/env python3
"""How the marketplace's card selection scales: ``LoadedCard.select`` with no
override, with an override that does not match, and with one that does.

Every quote line and every rating asks the frozen card which price rows are
in force for the sale (``LoadedCard.select``). A card with no override answers
its base selection; a card with overrides asks the predicate matcher of each,
and when one matches answers the selection built for that set of rows — built
once per card and read back after (A2-27: before, a matching override rebuilt
the price lists on every call, 5.26 µs against 0.07 µs).

Rows, each on the shape production reads — ONE built card every thread
shares, read out of a pinned ``BuildOnceCache`` as the quote does
(``market._OFFER_CARDS``), with each thread's own request facts:

``select_base``          a card with no override: the base selection
``select_override_miss`` a card with one input override whose predicate does
                         not match the facts: the matcher runs, base answers
``select_override_hit``  the same card, facts that match: the kept selection

Each runs at 1, 8 and 24 threads on the platform's scaling core
(``benchmarks/scaling/core.py``), next to the machine's no-shared-state
control, and is reported as a fraction of that control at each thread count
(the ledger's verdict: scales ≥ 0.75 at 24 threads, not scaling < 0.40). The
report goes to ``logs/bench_marketplace_select.json`` and its path is printed.

Usage:
    HYPER_DEBUG=1 uv run scripts/bench_marketplace_select.py

(``HYPER_DEBUG=1``: importing the service needs a signing secret; debug
signs with a per-process one. Nothing here signs.)
"""

import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.scaling.core import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)
from benchmarks.scaling.registry import MakeWork  # noqa: E402
from hyperdjango.buildonce import BuildOnceCache, BuildOnceShelf  # noqa: E402
from hyperdjango.query_cache import NO_DATABASE  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    PER_MILLION,
    USAGE_METER,
    LoadedCard,
    OfferCards,
    assemble_offer_cards,
)
from services.marketplace.models import (  # noqa: E402
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
)
from services.marketplace.policy import (  # noqa: E402
    TOKENS_IN,
    TOKENS_OUT,
    CompiledPredicate,
    RequestFacts,
    compile_predicate,
)

THREADS = (1, 8, 24)
RUNS = 3
MIN_SECONDS = 1.0
REPORT = (
    Path(__file__).resolve().parent.parent / "logs" / "bench_marketplace_select.json"
)

_ANY = 1
_LOW_EFFORT = 2
_BASE_OFFER = 1
_OVERRIDE_OFFER = 2
_EFFORT = "reasoning_effort"


@dataclass(frozen=True, slots=True)
class Row:
    """One row of the report: a workload at one thread count."""

    workload: str
    threads: int
    selects_per_second: float
    speedup: float
    of_control: float


def _predicates() -> dict[int, CompiledPredicate]:
    return {
        _ANY: compile_predicate(
            Predicate(id=_ANY, code="any", phase=PredicatePhase.EITHER), None
        ),
        _LOW_EFFORT: compile_predicate(
            Predicate(
                id=_LOW_EFFORT,
                code="low-effort",
                phase=PredicatePhase.INPUT,
                attributes={_EFFORT: ["low"]},
            ),
            None,
        ),
    }


def _price(
    row_id: int, card_id: int, dimension: str, amount: str, predicate_id: int
) -> RateCardPrice:
    return RateCardPrice(
        id=row_id,
        rate_card_id=card_id,
        meter=USAGE_METER,
        unit="tokens",
        dimension=dimension,
        amount=Decimal(amount),
        per=PER_MILLION,
        party=PriceParty.CUSTOMER,
        predicate_id=predicate_id,
    )


def _offer(offer_id: int, overridden: bool) -> OfferCards:
    """One offer's one card: 0.70 in / 0.95 out per million, and — when
    ``overridden`` — 0.50 in under the low-effort input predicate."""
    card = RateCard(id=offer_id, offer_id=offer_id, name="std", currency="USD")
    rows = [
        _price(offer_id * 10 + 1, card.id, TOKENS_IN, "0.70", _ANY),
        _price(offer_id * 10 + 2, card.id, TOKENS_OUT, "0.95", _ANY),
    ]
    if overridden:
        rows.append(_price(offer_id * 10 + 3, card.id, TOKENS_IN, "0.50", _LOW_EFFORT))
    return assemble_offer_cards(offer_id, [card], {card.id: rows}, {}, _predicates())


def _facts(index: int, effort: str) -> RequestFacts:
    """This thread's own facts: its own instant and declared input."""
    at = datetime(2026, 10, 6, 21, 0, tzinfo=UTC) + timedelta(microseconds=index)
    return RequestFacts(at, 1, 1, 1, 1, 1_000 + index, {_EFFORT: effort}, False)


def _select_work(
    cache: BuildOnceShelf[int, OfferCards], offer_id: int, effort: str
) -> MakeWork:
    def make_work(index: int) -> Callable[[int], None]:
        built = cache.get(offer_id)
        if built is None:
            raise RuntimeError(f"offer {offer_id} was not stored")
        card: LoadedCard = built.cards[0]
        facts = _facts(index, effort)

        def work(_i: int) -> None:
            card.select(facts, 1, 0)

        return work

    return make_work


def _rows(name: str, result: ScalingResult, control: ScalingResult) -> list[Row]:
    return [
        Row(
            name,
            point.threads,
            round(point.ops_per_sec, 1),
            round(result.speedup_at(point.threads), 2),
            round(
                result.speedup_at(point.threads) / control.speedup_at(point.threads), 2
            )
            if control.speedup_at(point.threads) > 0
            else 0.0,
        )
        for point in result.points
    ]


def main() -> None:
    # Pinned as the service's own is: every thread reads the one card. Built
    # from no database, so kept on the shelf of the source that names none.
    cache: BuildOnceShelf[int, OfferCards] = BuildOnceCache("bench.select", 2).shelf(
        NO_DATABASE
    )
    cache.put(_BASE_OFFER, _offer(_BASE_OFFER, overridden=False))
    cache.put(_OVERRIDE_OFFER, _offer(_OVERRIDE_OFFER, overridden=True))
    overridden = cache.get(_OVERRIDE_OFFER)
    if overridden is None:
        raise SystemExit("the overridden offer was not stored")
    card = overridden.cards[0]
    hit = card.select(_facts(0, "low"), 1, 0).row(PriceParty.CUSTOMER, TOKENS_IN)
    miss = card.select(_facts(0, "high"), 1, 0)
    if hit is None or hit.amount != Decimal("0.50") or miss is not card.base:
        raise SystemExit("the override does not select as the rows say")
    control = measure_control(threads=THREADS, seconds=MIN_SECONDS)
    workloads = (
        ("select_base", _select_work(cache, _BASE_OFFER, "low")),
        ("select_override_miss", _select_work(cache, _OVERRIDE_OFFER, "high")),
        ("select_override_hit", _select_work(cache, _OVERRIDE_OFFER, "low")),
    )
    rows = [*_rows("control", control, control)]
    for name, make_work in workloads:
        result = measure_scaling(
            make_work, threads=THREADS, seconds=MIN_SECONDS, label=name, repeats=RUNS
        )
        rows += _rows(name, result, control)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({"rows": [asdict(r) for r in rows]}, indent=2))
    for r in rows:
        print(
            f"{r.workload:21} threads={r.threads:2}  {r.selects_per_second:13.1f}/s"
            f"  {1e6 / r.selects_per_second * r.threads:7.3f} µs/select"
            f"  {r.speedup:6.2f}x  {r.of_control:5.2f} of control"
        )
    print(f"→ report: {REPORT}")


if __name__ == "__main__":
    main()
