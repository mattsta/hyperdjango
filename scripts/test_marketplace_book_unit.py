"""The order book's rows, pure: the tick grid, change and replay, disclosure.

No database — every function here is one of frozen values
(:mod:`services.marketplace.book_rows`, :mod:`services.marketplace.book_read`):

  - **the tick grid** (Hypothesis, with named examples at the edges): for an
    ask displayed rounded UP to the grid and a bid on it,
    ``ceil(ask) ≤ bid ⇔ ask ≤ bid`` — on the RATE grid (1e-12) and the
    CAPACITY grid (0.0001), for asks on the grid, a hair under and a hair
    over it, zero; a bid off the grid is refused by name, never rounded;
  - **change and replay** (Hypothesis over books): folding the changes that
    turn one book into another over the first gives the second exactly; a
    book diffed with itself is no change; a book's stored JSON reads back as
    the same book (exact decimals — ``0.450000000000000000`` is ``0.45``);
  - **disclosure**: an offer with an allow rule is never in the public
    rendering; a CAPACITY level's seats are shown to a non-owner only as a
    decade band of the OTHER providers' seats and only where at least ``k``
    other providers are there — so one provider's seats moving anywhere
    within a band leaves every non-owner's rendering byte-identical
    (Hypothesis, named examples at the band's edges: subtracting two
    renderings recovers nothing), with fewer than ``k`` it is withheld, a
    provider's own seats never count toward the ``k`` that hides the
    others', and no non-owner rendering names a deployment or an exact
    count; the owner sees its own seats exactly.

Run: uv run hyper-test marketplace_book_unit
"""

# hyper-test: unit

from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import KAnonymity, count_band
from services.marketplace.book_read import (
    PUBLIC,
    Viewer,
    every_row,
    render,
    render_public,
)
from services.marketplace.book_rows import (
    EMPTY_ROWS,
    AskRow,
    BookRows,
    InstrumentInfo,
    MetricAsk,
    OffGrid,
    RuleRef,
    SizeRow,
    ask_ticks,
    bid_ticks,
    crosses,
    diff_rows,
    replay,
)
from services.marketplace.models import (
    CAPACITY_BAND_TICKS,
    CAPACITY_TICK,
    RATE_BAND_TICKS,
    RATE_TICK,
    InstrumentClass,
)

TICKS = (RATE_TICK, CAPACITY_TICK)

# ── The tick grid ────────────────────────────────────────────────────────────


def _grid_holds(numerator: int, denominator: int, bid: int, tick: Decimal) -> bool:
    ask = Fraction(numerator, denominator)
    return crosses(ask_ticks(ask, tick), bid) == (ask <= bid * Fraction(tick))


@settings(max_examples=300, deadline=None, database=None)
@given(
    numerator=st.integers(min_value=0, max_value=10**15),
    denominator=st.integers(min_value=1, max_value=10**9),
    bid=st.integers(min_value=0, max_value=10**12),
    tick=st.sampled_from(TICKS),
)
@example(numerator=3, denominator=1_000_000, bid=3_000_000, tick=RATE_TICK)
@example(numerator=3, denominator=1_000_000, bid=2_999_999, tick=RATE_TICK)
@example(numerator=3_000_001, denominator=10**12, bid=3_000_000, tick=RATE_TICK)
@example(numerator=2_999_999, denominator=10**12, bid=3_000_000, tick=RATE_TICK)
@example(numerator=1, denominator=2, bid=5000, tick=CAPACITY_TICK)
@example(numerator=5001, denominator=10_000, bid=5000, tick=CAPACITY_TICK)
@example(numerator=0, denominator=1, bid=0, tick=RATE_TICK)
@example(numerator=1, denominator=10**15, bid=0, tick=RATE_TICK)
def grid_property(numerator: int, denominator: int, bid: int, tick: Decimal) -> None:
    assert _grid_holds(numerator, denominator, bid, tick), (
        numerator,
        denominator,
        bid,
        tick,
    )


def tick_grid() -> None:
    print("\n== the tick grid ==")
    check(
        "ceil(ask) ≤ bid ⇔ ask ≤ bid, on both grids, at every edge",
        _run(grid_property),
    )
    check(
        "an ask on the grid is its own tick count",
        ask_ticks(Fraction(3, 10**6), RATE_TICK) == 3_000_000,
    )
    check(
        "an ask a hair over the grid rounds up",
        ask_ticks(Fraction(3_000_001, 10**12) - Fraction(1, 10**15), RATE_TICK)
        == 3_000_001,
    )
    check(
        "a bid on the grid is its tick count",
        bid_ticks(Fraction(1, 2), CAPACITY_TICK) == 5000,
    )
    refused: OffGrid | None = None
    try:
        bid_ticks(Fraction(1, 3), CAPACITY_TICK)
    except OffGrid as exc:
        refused = exc
    check("a bid off the grid is refused by name, never rounded", refused is not None)


def _run(prop: Callable[[], None]) -> bool:
    try:
        prop()
    except AssertionError as exc:
        print(f"    falsified: {exc}")
        return False
    return True


# ── Change and replay ────────────────────────────────────────────────────────

_METRICS = ("tokens_in", "tokens_out", "request_duration")


def _ask(offer_id: int, amounts: tuple[int, ...], rules: bool) -> AskRow:
    return AskRow(
        offer_id,
        offer_id * 10,
        offer_id % 3 + 1,
        f"p{offer_id % 3 + 1}",
        None,
        "any",
        tuple(
            MetricAsk(
                metric, Decimal(amount) / 100, Decimal(1_000_000), "tokens", amount
            )
            for metric, amount in zip(_METRICS, amounts, strict=False)
        ),
        (RuleRef("allow", 7),) if rules else (),
        not rules,
        offer_id % 2 == 0,
    )


asks_strategy = st.dictionaries(
    st.integers(min_value=1, max_value=40),
    st.tuples(
        st.tuples(
            st.integers(min_value=0, max_value=500),
            st.integers(min_value=0, max_value=500),
        ),
        st.booleans(),
    ),
    max_size=12,
)
sizes_strategy = st.dictionaries(
    st.integers(min_value=1, max_value=10),
    st.tuples(
        st.integers(min_value=0, max_value=64), st.integers(min_value=0, max_value=64)
    ),
    max_size=5,
)


def _book(
    asks: dict[int, tuple[tuple[int, int], bool]],
    sizes: dict[int, tuple[int, int]],
) -> BookRows:
    return BookRows(
        {oid: _ask(oid, amounts, rules) for oid, (amounts, rules) in asks.items()},
        {
            did: SizeRow(did, did % 2 + 1, max(seats, free), min(seats, free))
            for did, (seats, free) in sizes.items()
        },
    )


@settings(max_examples=200, deadline=None, database=None)
@given(asks_strategy, sizes_strategy, asks_strategy, sizes_strategy)
@example({}, {}, {1: ((5, 7), False)}, {1: (4, 4)})
@example({1: ((5, 7), False)}, {1: (4, 4)}, {}, {})
@example({1: ((5, 7), False)}, {1: (4, 2)}, {1: ((5, 8), True)}, {1: (4, 4)})
def replay_property(
    asks_a: dict[int, tuple[tuple[int, int], bool]],
    sizes_a: dict[int, tuple[int, int]],
    asks_b: dict[int, tuple[tuple[int, int], bool]],
    sizes_b: dict[int, tuple[int, int]],
) -> None:
    old = _book(asks_a, sizes_a)
    new = _book(asks_b, sizes_b)
    assert replay(old, diff_rows(old, new)) == new
    assert diff_rows(new, new) == []
    assert BookRows.from_json(new.to_json()) == new


def change_and_replay() -> None:
    print("\n== change and replay ==")
    check(
        "folding a diff over a book gives the other book exactly", _run(replay_property)
    )
    stored = BookRows.from_json(
        {
            "asks": [
                {
                    **_ask(1, (45, 60), False).to_json(),
                    "prices": [
                        {
                            "metric": "tokens_in",
                            "amount": "0.450000000000000000",
                            "per": "1000000.000000000000000000",
                            "unit": "tokens",
                            "ticks": 45,
                        }
                    ],
                }
            ],
            "sizes": [],
        }
    )
    check(
        "a stored ask reads back exactly (0.450000000000000000 is 0.45)",
        stored.asks[1].prices[0].amount == Decimal("0.45"),
    )
    check(
        "a book diffed with nothing is every row gone",
        len(diff_rows(_book({1: ((1, 2), False)}, {}), EMPTY_ROWS)) == 1,
    )


# ── Disclosure ───────────────────────────────────────────────────────────────

INFO = InstrumentInfo(
    1,
    "m",
    "reserved",
    "standard",
    "USD",
    InstrumentClass.CAPACITY,
    1,
    CAPACITY_TICK,
    CAPACITY_BAND_TICKS,
)
K = KAnonymity(3, 1)


def _seat_offer(offer_id: int, provider_id: int, deployment_id: int) -> AskRow:
    return AskRow(
        offer_id,
        offer_id,
        provider_id,
        f"p{provider_id}",
        deployment_id,
        "any",
        (MetricAsk("seat_hours", Decimal("0.5"), Decimal(1), "h", 5000),),
        (),
        True,
        False,
    )


def _capacity(free: dict[int, int]) -> BookRows:
    """One level (0.50 per seat-hour): provider ``p`` sells deployment
    ``p`` with ``free[p]`` seats free."""
    return BookRows(
        {p: _seat_offer(p, p, p) for p in free},
        {p: SizeRow(p, p, max(free[p], 1), free[p]) for p in free},
    )


def _level(rows: BookRows, viewer: Viewer) -> dict[str, JSONValue]:
    doc = render(INFO, 1, rows, every_row, viewer, K)
    return doc["levels"]["seat_hours"][0]


def _public_bytes(rows: BookRows) -> bytes:
    return fast_json_dumps(render_public(INFO, 1, rows, K))


def _same_band(a: int, b: int, others: int) -> bool:
    return count_band(a + others) == count_band(b + others)


@settings(max_examples=200, deadline=None, database=None)
@given(
    x1=st.integers(min_value=0, max_value=200),
    x2=st.integers(min_value=0, max_value=200),
)
@example(x1=0, x2=9)
@example(x1=1, x2=9)
@example(x1=9, x2=10)
@example(x1=69, x2=70)
@example(x1=70, x2=79)
def differencing_property(x1: int, x2: int) -> None:
    others = {2: 10, 3: 10, 4: 10}
    one = _capacity({1: x1, **others})
    two = _capacity({1: x2, **others})
    if _same_band(x1, x2, 30):
        assert _public_bytes(one) == _public_bytes(two), (x1, x2)
        for org in (PUBLIC, Viewer(99, None)):
            assert _level(one, org) == _level(two, org), (x1, x2)
    # Whatever the band, the owner sees its own seats exactly.
    assert _level(one, Viewer(1, 1))["own_size"] == x1


def disclosure() -> None:
    print("\n== disclosure ==")
    private = AskRow(
        9,
        9,
        1,
        "p1",
        None,
        "any",
        (MetricAsk("tokens_in", Decimal(3), Decimal(1_000_000), "tokens", 3_000_000),),
        (RuleRef("allow", 5),),
        False,
        False,
    )
    rate = InstrumentInfo(
        2,
        "m",
        "realtime",
        "standard",
        "USD",
        InstrumentClass.RATE,
        0,
        RATE_TICK,
        RATE_BAND_TICKS,
    )
    public = render_public(rate, 1, BookRows({9: private}, {}), K)
    check(
        "an offer with an allow rule is never in the public rendering",
        public["levels"] == {},
    )

    check(
        "one provider's seats moving within a band leave every non-owner's "
        "rendering byte-identical",
        _run(differencing_property),
    )
    four = _capacity({1: 5, 2: 10, 3: 10, 4: 10})
    level = _level(four, PUBLIC)
    check(
        "with k providers the public sees a decade band",
        level["size"] == {"at_least": 10, "below": 100},
    )
    check(
        "…and no deployment, no exact count",
        "deployments" not in level and "own_size" not in level,
    )
    two = _capacity({1: 5, 2: 10})
    check(
        "with fewer than k providers the size is withheld",
        _level(two, PUBLIC)["size"]
        == {"published": False, "reason": "insufficient traffic"},
    )
    three = _capacity({1: 5, 2: 10, 3: 10})
    check(
        "a provider's own seats never count toward the k hiding the others",
        _level(three, Viewer(1, 1))["size"]["published"] is False
        and _level(three, PUBLIC)["size"] == {"at_least": 10, "below": 100},
    )
    own = _level(four, Viewer(1, 1))
    check(
        "the owner sees its own seats exactly, and a band of the others' only",
        own["own_size"] == 5 and own["size"] == {"at_least": 10, "below": 100},
    )


def main() -> bool:
    tick_grid()
    change_and_replay()
    disclosure()
    return finish()


if __name__ == "__main__":
    run_main(main)
