"""The order book's bid side, pure: banded depth, the prefilter, replay, moves.

No database — every function here is one of frozen values
(:mod:`services.marketplace.book_depth`, :mod:`services.marketplace.book_rows`,
the transitions of :mod:`services.marketplace.book`):

  - **banded depth differencing** (Hypothesis, named examples at a decade's
    edges): with five organizations resting at a band, a SIXTH adding a bid
    there — of any quantity that keeps the total inside its decade — leaves
    the public rendering byte-identical: subtracting two cadence points
    recovers nothing of its quantity; a band with fewer than ``k``
    organizations is not listed at all; a viewer's own organization neither
    counts toward ``k`` nor appears in what it is shown (a provider never
    sees its own demand); a suspended bid does not rest in the depth;
  - **the prefilter is exact on per-unit caps** (Hypothesis): a bid the
    prefilter passes over for an offer is one whose per-unit cap the exact
    list ask is above (stage 7's refusal), and a bid whose caps the ask is
    within is always re-judged; a bid that crossed a changed offer is always
    re-judged; the per-request bound widened by an unbounded discount
    re-judges every per-request bid;
  - **replay with bid events**: opened → crossed → suspended → resumed →
    cancelled, folded over a book, leaves the bid rows each event states,
    a cancelled bid gone, and an expired one gone at its ``valid_until``
    (derived, no event); a bid row's JSON reads back as the same row;
  - **sybil organizations** (A9-10): with k = 2 a viewer and its free sybil
    beside one organization with standing — the band is withheld; a second
    organization with standing publishes it;
  - **moves**: a verdict's transitions — suspend an open bid, resume a
    suspended one (with its cross), announce a cross, a better cross (and
    not a worse one), an uncross, a platform cancellation;
  - **fill allocation** (:func:`~services.marketplace.book_fill.plan_fills`):
    price then time priority; the cheapest line first, one reservation per
    deployment, a line above the limit never taken; ``min_fill`` all or
    nothing (a bid that cannot get it takes nothing, the seats stay for
    the next); seats taken by one bid are gone for the next; replay of a
    ``bid_filled`` event removes the bid.

Run: uv run hyper-test marketplace_book_bids_unit
"""

# hyper-test: unit

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.book import PLATFORM_ACTOR, moves_of
from services.marketplace.book_depth import (
    BidBands,
    bands_of,
    may_cross,
    rejudged,
    render_bands,
)
from services.marketplace.book_fill import Allocation, FirmBid, plan_fills
from services.marketplace.book_judge import CrossLine, Verdict
from services.marketplace.book_read import render_public
from services.marketplace.book_rows import (
    EMPTY_ROWS,
    AskRow,
    BidLevel,
    BidRow,
    BookChange,
    BookRows,
    InstrumentInfo,
    MetricAsk,
    ask_ticks,
    replay,
)
from services.marketplace.models import (
    RATE_BAND_TICKS,
    RATE_TICK,
    BidKind,
    BidStanding,
    BidState,
    BookEventKind,
    InstrumentClass,
)

AT = datetime(2026, 10, 6, 13, 15, tzinfo=UTC)
UNTIL = AT + timedelta(days=1)
INFO = InstrumentInfo(
    7,
    "m",
    "realtime",
    "standard",
    "USD",
    InstrumentClass.RATE,
    0,
    RATE_TICK,
    RATE_BAND_TICKS,
)
K5 = KAnonymity(5, 1)
PER_MILLION = Decimal(1_000_000)


def _run(prop: Callable[[], None]) -> bool:
    try:
        prop()
    except AssertionError as exc:
        print(f"    falsified: {exc}")
        return False
    return True


def _bid(
    bid_id: int,
    org_id: int,
    ticks: int,
    *,
    quantity: int = 1,
    state: BidState = BidState.OPEN,
    request: Decimal | None = None,
    until: datetime = UNTIL,
    crossing: bool = False,
) -> BidRow:
    return BidRow(
        bid_id,
        f"bid_{bid_id}",
        org_id,
        BidKind.INDICATIVE,
        state,
        bid_id,
        until,
        (BidLevel("tokens_out", ticks),),
        request,
        1000,
        1000,
        quantity,
        crossing,
    )


def _ask(offer_id: int, per_million_out: Decimal, per_million_in: Decimal) -> AskRow:
    prices = []
    for metric, amount in (
        ("tokens_in", per_million_in),
        ("tokens_out", per_million_out),
    ):
        prices.append(
            MetricAsk(
                metric,
                amount,
                PER_MILLION,
                "tokens",
                ask_ticks(Fraction(amount) / Fraction(PER_MILLION), RATE_TICK),
            )
        )
    return AskRow(
        offer_id,
        offer_id,
        offer_id,
        f"p{offer_id}",
        None,
        "any",
        tuple(prices),
        (),
        True,
        False,
    )


# ── Banded depth ─────────────────────────────────────────────────────────────

BAND_TICKS = 3 * RATE_BAND_TICKS + 17
"""A level inside band 3 of the RATE grid."""


def _public(bids: list[BidRow]) -> bytes:
    raw = bands_of(bids, RATE_BAND_TICKS, AT)
    return fast_json_dumps(render_bands(BidBands.from_json(raw), INFO, None, K5))


def differencing_property(base: int, added: int) -> None:
    """Five organizations rest ``base`` requests together at a band; a sixth
    adds ``added`` — the public rendering moves only if the total leaves its
    decade."""
    five = [
        _bid(n, 100 + n, BAND_TICKS, quantity=q)
        for n, q in enumerate(_split(base, 5), 1)
    ]
    before = _public(five)
    after = _public([*five, _bid(99, 999, BAND_TICKS, quantity=added)])
    same_decade = len(str(base)) == len(str(base + added))
    assert (before == after) == same_decade, (base, added, before, after)


def _split(total: int, parts: int) -> list[int]:
    share, rest = divmod(total, parts)
    return [share + (1 if n < rest else 0) for n in range(parts)]


@settings(max_examples=200, deadline=None, database=None)
@given(
    base=st.integers(min_value=5, max_value=10**6),
    added=st.integers(min_value=1, max_value=10**6),
)
@example(base=5, added=4)
@example(base=5, added=5)
@example(base=10, added=89)
@example(base=10, added=90)
def differencing(base: int, added: int) -> None:
    differencing_property(base, added)


def sybil_bands() -> None:
    """A9-10: only organizations standing in the market count toward k."""
    print("\n== sybil organizations never make a band publish ==")
    k2 = KAnonymity(2, 1)
    viewer, sybil, victim, other = 900, 901, 902, 903
    rows = [
        _bid(1, viewer, BAND_TICKS),
        _bid(2, sybil, BAND_TICKS),
        _bid(3, victim, BAND_TICKS),
    ]
    # The sybil (minted for free) has no standing: its bid does not count.
    bands = BidBands.from_json(bands_of(rows, RATE_BAND_TICKS, AT, frozenset({1, 3})))
    (level,) = bands.levels
    withheld = k2.book_band(level.quantities, viewer, level.counted)
    with_other = BidBands.from_json(
        bands_of(
            [*rows, _bid(4, other, BAND_TICKS)],
            RATE_BAND_TICKS,
            AT,
            frozenset({1, 3, 4}),
        )
    ).levels[0]
    shown = k2.book_band(with_other.quantities, viewer, with_other.counted)
    check(
        "k = 2: a viewer and its free sybil beside one organization with "
        "standing — the band is withheld from the viewer (it would name the "
        "victim's band); a second organization with standing there publishes "
        "it, the sybil's quantity still in the sum",
        level.counted == frozenset({viewer, victim})
        and withheld is None
        and shown is not None,
        f"{level.counted} {withheld} {shown}",
    )


def banded_depth() -> None:
    print("\n== banded depth ==")
    check(
        "a sixth organization's bid within the band's decade changes nothing the "
        "public is shown; one leaving the decade moves only the decade band",
        _run(differencing),
    )
    four = [_bid(n, 200 + n, BAND_TICKS) for n in range(1, 5)]
    doc = render_bands(
        BidBands.from_json(bands_of(four, RATE_BAND_TICKS, AT)), INFO, None, K5
    )
    check(
        "a band with fewer than k organizations is not listed at all",
        doc["levels"] == {} and doc["best"] == {},
        str(doc),
    )
    five = [_bid(n, 200 + n, BAND_TICKS) for n in range(1, 6)]
    raw = BidBands.from_json(bands_of(five, RATE_BAND_TICKS, AT))
    public = render_bands(raw, INFO, None, K5)
    own = render_bands(raw, INFO, 201, K5)
    check(
        "k organizations at a band publish it to the public, as a decade band "
        "of their quantity, with the prices it spans",
        public["best"]
        == {
            "indicative": {
                "tokens_out": {
                    "band": 3,
                    "from": "0.000000300000",
                    "below": "0.000000400000",
                    "quantity": {"at_least": 1, "below": 10},
                }
            }
        },
        str(public),
    )
    check(
        "one of the five reading the book: its own bid never counts toward k — "
        "four others are withheld from it",
        own["levels"] == {},
        str(own),
    )
    suspended = [
        *four,
        _bid(9, 209, BAND_TICKS, state=BidState.SUSPENDED),
    ]
    check(
        "a suspended bid does not rest in the depth",
        bands_of(suspended, RATE_BAND_TICKS, AT) == bands_of(four, RATE_BAND_TICKS, AT),
    )
    rows = BookRows({}, {}, {b.bid_id: b for b in five})
    rendered = render_public(INFO, 3, rows, K5, raw)
    check(
        "the public book names no bid, no organization and no exact quantity",
        b"bid_" not in fast_json_dumps(rendered)
        and b"org" not in fast_json_dumps(rendered["bids"])
        and "quantity" in fast_json_dumps(rendered["bids"]).decode(),
        str(rendered["bids"]),
    )


# ── The prefilter ────────────────────────────────────────────────────────────


def prefilter_property(out_millionths: int, cap_ticks: int) -> None:
    ask = _ask(1, Decimal(out_millionths) / 1000, Decimal(1))
    bid = _bid(1, 1, cap_ticks)
    exact = Fraction(ask.prices[1].amount) / Fraction(PER_MILLION)
    within = exact <= cap_ticks * Fraction(RATE_TICK)
    assert may_cross(ask, bid, RATE_TICK, 0) == within, (
        out_millionths,
        cap_ticks,
        exact,
    )
    picked = rejudged([bid], {}, {1: ask}, RATE_TICK, {1: 0})
    assert (1 in picked) == within
    assert 1 in rejudged([bid], {1: frozenset({1})}, {1: ask}, RATE_TICK, {1: 0})
    assert 1 in rejudged([bid], {1: frozenset({1})}, {1: None}, RATE_TICK, {1: 0})


@settings(max_examples=300, deadline=None, database=None)
@given(
    out_millionths=st.integers(min_value=0, max_value=10**8),
    cap_ticks=st.integers(min_value=0, max_value=10**8),
)
@example(out_millionths=15_000, cap_ticks=15_000_000)
@example(out_millionths=15_000, cap_ticks=14_999_999)
@example(out_millionths=15_001, cap_ticks=15_000_000)
@example(out_millionths=0, cap_ticks=0)
def prefilter(out_millionths: int, cap_ticks: int) -> None:
    prefilter_property(out_millionths, cap_ticks)


def equivalence_property(
    asks: list[tuple[int, int]],
    caps: list[tuple[int | None, int | None, int | None]],
    discount: int | None,
) -> None:
    """The prefilter over many offers and bids is exactly ``may_cross`` over
    each changed offer (the brute force it is an integer rewrite of)."""
    changed: dict[int, AskRow | None] = {
        n: _ask(n, Decimal(out) / 1000, Decimal(inp) / 1000)
        for n, (out, inp) in enumerate(asks, 1)
    }
    bids = [
        BidRow(
            n,
            f"bid_{n}",
            n % 3,
            BidKind.INDICATIVE,
            BidState.OPEN,
            n,
            UNTIL,
            ()
            if cap_out is None and cap_in is None
            else tuple(
                BidLevel(metric, ticks)
                for metric, ticks in (("tokens_in", cap_in), ("tokens_out", cap_out))
                if ticks is not None
            ),
            None if request is None else Decimal(request) / 10**6,
            1000,
            None if n % 2 else 500,
            1,
            False,
        )
        for n, (cap_out, cap_in, request) in enumerate(caps, 1)
    ]
    discounts = {org: discount for org in range(3)}
    brute = frozenset(
        bid.bid_id
        for bid in bids
        if any(
            row is not None and may_cross(row, bid, RATE_TICK, discount)
            for row in changed.values()
        )
    )
    fast = rejudged(bids, {}, changed, RATE_TICK, discounts)
    assert fast == brute, (sorted(fast), sorted(brute))


_TICKS = st.one_of(st.none(), st.integers(min_value=0, max_value=2 * 10**7))


@settings(max_examples=150, deadline=None, database=None)
@given(
    asks=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=20_000),
            st.integers(min_value=0, max_value=20_000),
        ),
        min_size=1,
        max_size=6,
    ),
    caps=st.lists(
        st.tuples(_TICKS, _TICKS, st.one_of(st.none(), st.integers(0, 40_000))),
        min_size=1,
        max_size=8,
    ),
    discount=st.one_of(st.none(), st.integers(min_value=0, max_value=10_000)),
)
def equivalence(
    asks: list[tuple[int, int]],
    caps: list[tuple[int | None, int | None, int | None]],
    discount: int | None,
) -> None:
    equivalence_property(asks, caps, discount)


def prefilter_tour() -> None:
    print("\n== the prefilter ==")
    check(
        "per-unit caps: passed over exactly when the list ask is above the cap "
        "(stage 7's refusal); a bid that crossed a changed or gone offer is "
        "always re-judged",
        _run(prefilter),
    )
    check(
        "over many offers and bids the prefilter picks exactly the bids "
        "may_cross admits on some changed offer (integers, one comparison "
        "skipping a bid under every changed ask)",
        _run(equivalence),
    )
    ask = _ask(1, Decimal(15), Decimal(3))
    # list worst: 1000 × 3e-6 + 1000 × 15e-6 = 0.018; the floor a tick under.
    capped = _bid(1, 1, 10**9, request=Decimal("0.017"))
    check(
        "a per-request cap under the list worst case with no discount is passed "
        "over; the same cap with a 20 % discount possible is re-judged (the "
        "bound widens downward); with a fixed discount possible, always",
        not may_cross(ask, capped, RATE_TICK, 0)
        and may_cross(ask, capped, RATE_TICK, 2_000)
        and may_cross(ask, capped, RATE_TICK, None),
    )
    check(
        "a suspended bid is not re-judged by an ask change (its fold is)",
        rejudged(
            [_bid(1, 1, 10**9, state=BidState.SUSPENDED)],
            {},
            {1: ask},
            RATE_TICK,
            {},
        )
        == frozenset(),
    )


# ── Replay ───────────────────────────────────────────────────────────────────


def replay_tour() -> None:
    print("\n== replay with bid events ==")
    opened = _bid(1, 1, 10)
    crossed = opened.moved(BidState.OPEN, True)
    suspended = opened.moved(BidState.SUSPENDED, False)
    resumed = opened.moved(BidState.OPEN, True)
    other = _bid(2, 2, 11, until=AT + timedelta(minutes=5))
    changes = [
        BookChange(BookEventKind.BID_OPENED, None, None, opened, 1),
        BookChange(BookEventKind.BID_OPENED, None, None, other, 2),
        BookChange(BookEventKind.BID_CROSSED, None, None, crossed, 1),
        BookChange(BookEventKind.BID_SUSPENDED, None, None, suspended, 1),
        BookChange(BookEventKind.BID_RESUMED, None, None, resumed, 1),
    ]
    book = replay(EMPTY_ROWS, changes)
    check(
        "each bid event leaves the row it states",
        book.bids == {1: resumed, 2: other},
        str(book.bids),
    )
    check(
        "a bid expires at its valid_until with no event (derived)",
        set(book.live_at(AT + timedelta(minutes=5)).bids) == {1}
        and set(
            book.live_at(AT + timedelta(minutes=5) - timedelta(microseconds=1)).bids
        )
        == {1, 2},
    )
    gone = replay(
        book,
        [
            BookChange(
                BookEventKind.BID_CANCELLED,
                None,
                None,
                None,
                1,
                {"actor": "user:1", "reason": "cancelled"},
            )
        ],
    )
    check("a cancelled bid leaves the book", set(gone.bids) == {2})
    check(
        "a bid row's JSON reads back as the same row (exact decimals, the instant)",
        BidRow.from_json(_bid(3, 3, 5, request=Decimal("0.0170")).to_json())
        == _bid(3, 3, 5, request=Decimal("0.017")),
    )
    check(
        "a book with bids reads back from its JSON as the same book",
        BookRows.from_json(book.to_json()) == book,
    )


# ── Moves ────────────────────────────────────────────────────────────────────


def _line(offer_id: int, price: str) -> CrossLine:
    return CrossLine(offer_id, offer_id, f"p{offer_id}", Decimal(price))


def _state(bid_id: int, announced: str | None) -> BidStanding:
    return BidStanding(
        bid_id=bid_id,
        org_id=1,
        instrument_id=7,
        valid_until=UNTIL,
        opened_seq=bid_id,
        last_seq=bid_id,
        announced_price=None if announced is None else Decimal(announced),
    )


def moves_tour() -> None:
    print("\n== moves ==")
    open_row = _bid(1, 1, 10)
    crossing_row = _bid(2, 1, 10, crossing=True)
    suspended_row = _bid(3, 1, 10, state=BidState.SUSPENDED)
    live = {1: open_row, 2: crossing_row, 3: suspended_row}
    states = {1: _state(1, None), 2: _state(2, "0.5"), 3: _state(3, None)}

    def kinds(verdicts: list[Verdict]) -> list[BookEventKind]:
        return [m.kind for m in moves_of(verdicts, live, states)]

    check(
        "an open bid that now crosses is announced",
        kinds([Verdict(1, BidState.OPEN, "", (_line(9, "0.4"),))])
        == [BookEventKind.BID_CROSSED],
    )
    check(
        "a crossing bid: a better cross is announced, a worse or equal one is not",
        kinds([Verdict(2, BidState.OPEN, "", (_line(9, "0.4"),))])
        == [BookEventKind.BID_CROSSED]
        and kinds([Verdict(2, BidState.OPEN, "", (_line(9, "0.5"),))]) == []
        and kinds([Verdict(2, BidState.OPEN, "", (_line(9, "0.6"),))]) == [],
    )
    check(
        "a crossing bid with no line left is uncrossed",
        kinds([Verdict(2, BidState.OPEN, "", ())]) == [BookEventKind.BID_UNCROSSED],
    )
    moved = moves_of(
        [Verdict(1, BidState.SUSPENDED, "bid_above_ceiling", ())], live, states
    )
    check(
        "a fold refused suspends an open bid (never crossing while suspended)",
        [m.kind for m in moved] == [BookEventKind.BID_SUSPENDED]
        and moved[0].row.state is BidState.SUSPENDED
        and not moved[0].row.crossing
        and moved[0].reason == "bid_above_ceiling",
    )
    check(
        "a suspended bid refused again moves nothing",
        kinds([Verdict(3, BidState.SUSPENDED, "bid_above_ceiling", ())]) == [],
    )
    resumed = moves_of(
        [Verdict(3, BidState.OPEN, "", (_line(9, "0.4"),))], live, states
    )
    check(
        "an allowed fold resumes a suspended bid, carrying its cross",
        [m.kind for m in resumed] == [BookEventKind.BID_RESUMED]
        and resumed[0].row.crossing
        and resumed[0].row.state is BidState.OPEN,
    )
    cancelled = moves_of(
        [Verdict(1, BidState.CANCELLED, "key_revoked", ())], live, states
    )
    check(
        "a principal that no longer stands cancels the bid, by the platform",
        [m.kind for m in cancelled] == [BookEventKind.BID_CANCELLED]
        and cancelled[0].actor == PLATFORM_ACTOR
        and cancelled[0].reason == "key_revoked",
    )


def _seat(offer: int, deployment: int, price: str) -> CrossLine:
    exact = Fraction(Decimal(price))
    return CrossLine(offer, 1, "p", Decimal(price), deployment, exact)


def fill_tour() -> None:
    print("\n== fill allocation ==")

    def firm(bid: int, seats: int, limit: str, seq: int, min_fill: int = 0) -> FirmBid:
        # ``seq``: the order it opened in (seconds after AT).
        return FirmBid(
            bid,
            10,
            seats,
            min_fill or seats,
            Fraction(Decimal(limit)),
            AT + timedelta(seconds=seq),
        )

    lines = {
        1: (_seat(100, 7, "0.5"), _seat(101, 8, "0.6")),
        2: (_seat(100, 7, "0.5"), _seat(101, 8, "0.6")),
        3: (_seat(100, 7, "0.5"),),
    }
    plans = plan_fills(
        [firm(1, 3, "0.6", seq=5), firm(2, 3, "0.7", seq=9)], lines, {7: 2, 8: 2}
    )
    check(
        "price first: the higher limit (placed later) takes the cheapest "
        "deployment's two seats and one of the next; the other gets what is left",
        [(p.bid_id, p.allocations) for p in plans]
        == [
            (
                2,
                (
                    Allocation(100, 7, 2, Fraction(1, 2)),
                    Allocation(101, 8, 1, Fraction(3, 5)),
                ),
            ),
        ]
        and plans[0].seats == 3,
        repr(plans),
    )
    same = plan_fills(
        [firm(1, 2, "0.6", seq=9), firm(3, 2, "0.6", seq=5)], lines, {7: 2, 8: 0}
    )
    check(
        "then time: at one limit the older bid (lower opening seq) fills; the "
        "newer finds the seats taken and gets nothing",
        [p.bid_id for p in same] == [3],
        repr(same),
    )
    partial = plan_fills([firm(1, 3, "0.6", seq=1, min_fill=2)], lines, {7: 1, 8: 1})
    none = plan_fills([firm(1, 3, "0.6", seq=1)], lines, {7: 1, 8: 1})
    check(
        "min_fill: two of three is enough for a min_fill of two (one seat on "
        "each deployment); with min_fill = seats nothing is taken",
        [p.seats for p in partial] == [2] and none == [],
        f"{partial} {none}",
    )
    capped = plan_fills([firm(1, 2, "0.5", seq=1)], lines, {7: 1, 8: 5})
    check(
        "a line above the bid's limit is never taken (0.6 > 0.5): one seat "
        "short of its two, the bid takes nothing",
        capped == [],
        repr(capped),
    )
    twice = plan_fills(
        [firm(1, 2, "0.6", seq=1)],
        {1: (_seat(100, 7, "0.5"), _seat(102, 7, "0.55"))},
        {7: 1},
    )
    check(
        "one reservation per deployment: a second offer on the same deployment "
        "is not a second allocation",
        twice == [],
        repr(twice),
    )
    row = _bid(1, 1, 10)
    filled = replay(
        EMPTY_ROWS.with_bids({1: row}),
        [BookChange(BookEventKind.BID_FILLED, None, None, None, 1)],
    )
    check("replay: a bid_filled event removes the bid", filled.bids == {})


def main() -> bool:
    banded_depth()
    sybil_bands()
    prefilter_tour()
    replay_tour()
    moves_tour()
    fill_tour()
    return finish()


if __name__ == "__main__":
    run_main(main)
