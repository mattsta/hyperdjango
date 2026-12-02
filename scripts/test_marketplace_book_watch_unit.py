"""Market watches, pure: the when grammar, the what restriction, holding.

No database — the parts of :mod:`services.marketplace.book_watch` that are
functions of frozen values:

  - **when** — each clause reads to a frozen value on the instrument's grid
    and writes back as itself; a price off the grid is refused by name, never
    rounded; every other shape (two clauses, an unknown one, a direction
    that is not below/above, a negative or non-decimal price, bps of 0, a
    bool, past the ceiling) is refused naming the field;
  - **what** — a routing policy stating only static filters reads; one
    stating a request field (sort, max_price, pin, order, …) is refused
    naming each one;
  - **holding** — a ``below`` line holds at or under it, an ``above`` line at
    or over it, no ask holds neither; judged along any path of best asks
    against what it held when last judged, a watch fires exactly on each
    entry into its side (a stream of asks under the line is one notice),
    however many of the moves between two judgements were never seen
    (Hypothesis); ``ask_moved`` compares with the ask last notified, and an
    ask appearing or going away is a move; a move clause is not a state and
    a state clause is not a move;
  - **the changed metrics** — the metrics a step judges are exactly those
    priced (before or after) by a row that changed: none when the rows are
    equal, a removed or added row's, a repriced row's;
  - **best ask** — the lowest ask of the metric among the named offers,
    ties to the lowest offer id; offers without the metric and offers not
    named are skipped;
  - **the bid clauses** — spread and bid_depth read and write back as
    themselves, their refusals name the field; a bid clause is never judged
    on asks alone; the bid side a watch judges is exactly the published
    depth (a band only where k OTHER organizations rest, each at its decade
    band, the viewer's own bids never counted); a spread holds within its
    basis points of the best band's top or at or under it, and a depth
    counts only bands at or above its price.

Run: uv run hyper-test marketplace_book_watch_unit
"""

# hyper-test: unit

from collections.abc import Callable
from decimal import Decimal

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.book_depth import BandLevel, BidBands
from services.marketplace.book_rows import AskRow, BookRows, MetricAsk
from services.marketplace.book_watch import (
    Best,
    WatchRefused,
    WhenClause,
    WhenKind,
    best_of,
    bid_holds,
    bid_view,
    holds_of,
    moved_metrics,
    moved_past,
    parse_what,
    parse_when,
)
from services.marketplace.models import CAPACITY_TICK, RATE_TICK, BidKind
from services.marketplace.routing import PolicyBodyRefused


def _refused(raw: JSONValue, tick: Decimal = RATE_TICK) -> WatchRefused | None:
    try:
        parse_when(raw, tick)
    except WatchRefused as exc:
        return exc
    return None


def _run(prop: Callable[[], None]) -> bool:
    try:
        prop()
    except AssertionError as exc:
        print(f"    falsified: {exc}")
        return False
    return True


# ── When ─────────────────────────────────────────────────────────────────────


def when_grammar() -> None:
    print("\n== the when grammar ==")
    below = parse_when(
        {"ask_crosses": {"direction": "below", "price": "0.000003"}}, RATE_TICK
    )
    check(
        "a line reads to its ticks on the grid (3e-6 on 1e-12: 3 000 000)",
        below == WhenClause(WhenKind.BELOW, ticks=3_000_000),
        repr(below),
    )
    check(
        "and writes back as itself",
        parse_when(below.to_json(RATE_TICK), RATE_TICK) == below,
        repr(below.to_json(RATE_TICK)),
    )
    above = parse_when(
        {"ask_crosses": {"direction": "above", "price": "12.5"}}, CAPACITY_TICK
    )
    check(
        "on the capacity grid (12.5 on 1e-4: 125 000)",
        above == WhenClause(WhenKind.ABOVE, ticks=125_000),
        repr(above),
    )
    moved = parse_when({"ask_moved": {"bps": 250}}, RATE_TICK)
    check(
        "a move reads to its basis points and back",
        moved == WhenClause(WhenKind.MOVED, bps=250)
        and parse_when(moved.to_json(RATE_TICK), RATE_TICK) == moved,
    )
    off = _refused({"ask_crosses": {"direction": "below", "price": "0.0000000000005"}})
    check(
        "a line off the grid is refused by name, never rounded",
        off is not None and "off_grid" in off.errors,
        repr(off),
    )
    for label, raw, name in (
        ("two clauses", {"ask_moved": {"bps": 1}, "x": {}}, "when"),
        ("an unknown clause", {"bid_count": {"bps": 1}}, "when"),
        ("not an object", ["ask_moved"], "when"),
        (
            "a direction not below/above",
            {"ask_crosses": {"direction": "sideways", "price": "1"}},
            "when.ask_crosses.direction",
        ),
        (
            "a price that is not a decimal string",
            {"ask_crosses": {"direction": "below", "price": 1}},
            "when.ask_crosses.price",
        ),
        (
            "a negative price",
            {"ask_crosses": {"direction": "below", "price": "-1"}},
            "when.ask_crosses.price",
        ),
        (
            "a non-finite price",
            {"ask_crosses": {"direction": "below", "price": "NaN"}},
            "when.ask_crosses.price",
        ),
        (
            "a missing price",
            {"ask_crosses": {"direction": "below"}},
            "when.ask_crosses",
        ),
        ("bps of 0", {"ask_moved": {"bps": 0}}, "when.ask_moved.bps"),
        ("bps as a bool", {"ask_moved": {"bps": True}}, "when.ask_moved.bps"),
        ("bps past the ceiling", {"ask_moved": {"bps": 10**7}}, "when.ask_moved.bps"),
    ):
        exc = _refused(raw)
        check(
            f"refused, naming {name}: {label}",
            exc is not None and exc.errors.get("watch") == [name],
            repr(exc),
        )


# ── What ─────────────────────────────────────────────────────────────────────


def what_restriction() -> None:
    print("\n== the what restriction ==")
    body = parse_what({"only": ["globex"], "zdr": True, "regions": {"allow": ["eu"]}})
    check(
        "static filters read",
        body.only == ("globex",) and body.zdr is True,
        repr(body),
    )
    check("no what is every offer", parse_what(None).stated() == frozenset())
    for field in ("sort", "max_price", "pin", "order", "allow_fallbacks"):
        raw: dict[str, JSONValue] = {
            "sort": "price",
            "max_price": {"prompt": 1, "currency": "USD"},
            "pin": {"provider": "globex"},
            "order": ["globex"],
            "allow_fallbacks": False,
        }
        try:
            parse_what({field: raw[field]})
        except WatchRefused as exc:
            ok = exc.errors.get("watch") == [f"what.{field}"]
        except PolicyBodyRefused:
            ok = False
        else:
            ok = False
        check(f"a what stating {field} is refused naming it", ok)
    try:
        parse_what({"no_such_field": 1})
        unknown = False
    except PolicyBodyRefused:
        unknown = True
    check("a field the routing language does not know is its own 400", unknown)


# ── Holding and moving ───────────────────────────────────────────────────────


def _line_holds(clause: WhenClause, best: Best | None) -> bool:
    return holds_of(clause, "m", best, None, 1)


def firing() -> None:
    print("\n== holding and moving ==")
    below = WhenClause(WhenKind.BELOW, ticks=100)
    above = WhenClause(WhenKind.ABOVE, ticks=100)
    moved = WhenClause(WhenKind.MOVED, bps=500)
    b = Best
    check("below: at the line holds", _line_holds(below, b(100, 1)))
    check("below: under it holds", _line_holds(below, b(50, 1)))
    check("below: over it does not", not _line_holds(below, b(101, 1)))
    check("below: no ask does not", not _line_holds(below, None))
    check("above: at the line holds", _line_holds(above, b(100, 1)))
    check("above: under it does not", not _line_holds(above, b(99, 1)))
    check("above: no ask does not", not _line_holds(above, None))
    check("moved: 5 % off the last notified fires", moved_past(moved, b(105, 1), 100))
    check("moved: 4 % does not", not moved_past(moved, b(104, 1), 100))
    check("moved: down 5 % fires", moved_past(moved, b(95, 1), 100))
    check("moved: an ask appearing fires", moved_past(moved, b(5, 1), None))
    check("moved: an ask going away fires", moved_past(moved, None, 100))
    check("moved: no ask before or now does not", not moved_past(moved, None, None))
    check("moved: from 0, any ask fires", moved_past(moved, b(1, 1), 0))
    for label, call in (
        ("a move clause is not a state", lambda: _line_holds(moved, b(1, 1))),
        ("a line is not a move", lambda: moved_past(below, b(1, 1), 1)),
    ):
        try:
            call()
            refused = False
        except ValueError:
            refused = True
        check(label, refused)


_PATH = st.lists(st.one_of(st.none(), st.integers(0, 40)), min_size=1, max_size=30)


def _entries_agree(
    kind: WhenKind, line: int, path: list[int | None], seen: list[bool]
) -> None:
    """Judged against what it held when last judged, over only the steps of
    ``path`` that were judged (``seen``), a watch fires once per judged step
    at which the line holds and did not at the last judged one — and never
    between two judgements at which it held throughout."""
    clause = WhenClause(kind, ticks=line)
    bests = [None if t is None else Best(t, 1) for t in path]
    held = _line_holds(clause, bests[0])
    fires = 0
    judged = [bests[0]]
    for best, looked in zip(bests[1:], seen, strict=False):
        if not looked:
            continue
        judged.append(best)
        now = _line_holds(clause, best)
        if now and not held:
            fires += 1
        held = now
    wanted = sum(
        1
        for before, after in zip(judged, judged[1:], strict=False)
        if _line_holds(clause, after) and not _line_holds(clause, before)
    )
    assert fires == wanted, (kind, line, path, seen, fires, wanted)


@settings(max_examples=300, deadline=None, database=None)
@given(
    kind=st.sampled_from((WhenKind.BELOW, WhenKind.ABOVE)),
    line=st.integers(0, 40),
    path=_PATH,
    seen=st.lists(st.booleans(), max_size=30),
)
# pinned: a stream of asks under the line is one notice.
@example(kind=WhenKind.BELOW, line=20, path=[30, 10, 5, 1], seen=[True, True, True])
# pinned: an entry and an exit between two judgements are no notice.
@example(kind=WhenKind.BELOW, line=20, path=[30, 10, 30], seen=[False, True])
# pinned: an ask appearing under the line, and going away.
@example(kind=WhenKind.BELOW, line=20, path=[None, 10, None, 10], seen=[True] * 3)
def entries_property(
    kind: WhenKind, line: int, path: list[int | None], seen: list[bool]
) -> None:
    _entries_agree(kind, line, path, seen)


def entries() -> None:
    print("\n== entries ==")
    check(
        "judged against what it last held, a watch fires once per entry into "
        "its side among the steps judged",
        _run(entries_property),
    )


def changed_metrics() -> None:
    print("\n== the changed metrics ==")
    a = _row(1, {"m1": 10, "m2": 20})
    b = _row(2, {"m3": 30})
    old = BookRows(sizes={}, asks={1: a, 2: b})
    check(
        "equal rows: none",
        moved_metrics(old, BookRows(sizes={}, asks={1: a, 2: b})) == set(),
    )
    check(
        "a repriced row: every metric it prices",
        moved_metrics(
            old, BookRows(sizes={}, asks={1: _row(1, {"m1": 11, "m2": 20}), 2: b})
        )
        == {"m1", "m2"},
    )
    check(
        "a removed row: its metrics",
        moved_metrics(old, BookRows(sizes={}, asks={1: a})) == {"m3"},
    )
    check(
        "an added row: its metrics",
        moved_metrics(BookRows(sizes={}, asks={1: a}), old) == {"m3"},
    )


# ── Best ask ─────────────────────────────────────────────────────────────────


def _row(offer_id: int, prices: dict[str, int]) -> AskRow:
    return AskRow(
        offer_id,
        offer_id,
        1,
        "p",
        None,
        "any",
        tuple(
            MetricAsk(m, Decimal(t), Decimal(1), "tokens", t)
            for m, t in sorted(prices.items())
        ),
        (),
        True,
        False,
    )


def best() -> None:
    print("\n== the best ask ==")
    rows = BookRows(
        {
            1: _row(1, {"tokens_in": 30, "tokens_out": 90}),
            2: _row(2, {"tokens_in": 20}),
            3: _row(3, {"tokens_in": 20, "tokens_out": 50}),
            4: _row(4, {"tokens_out": 10}),
        },
        {},
    )
    check(
        "the lowest ask, ties to the lowest offer id",
        best_of(rows, {1, 2, 3, 4}, "tokens_in") == Best(20, 2),
    )
    check(
        "only the named offers",
        best_of(rows, {1, 3}, "tokens_out") == Best(50, 3),
    )
    check(
        "an offer without the metric is skipped",
        best_of(rows, {2}, "tokens_out") is None,
    )
    check(
        "an offer not in the book is skipped", best_of(rows, {99}, "tokens_in") is None
    )


# ── The bid clauses ──────────────────────────────────────────────────────────


def _bands(*levels: tuple[int, dict[int, int]]) -> BidBands:
    return BidBands(
        None,
        tuple(
            BandLevel(
                BidKind.INDICATIVE,
                "tokens_out",
                band,
                quantities,
                frozenset(quantities),
            )
            for band, quantities in levels
        ),
        frozenset(o for _, q in levels for o in q),
    )


def bid_clauses() -> None:
    print("\n== the bid clauses ==")
    spread = parse_when({"spread": {"kind": "indicative", "bps": 500}}, RATE_TICK)
    check(
        "spread reads and writes back as itself",
        spread == WhenClause(WhenKind.SPREAD, bps=500, bid_kind=BidKind.INDICATIVE)
        and parse_when(spread.to_json(RATE_TICK), RATE_TICK) == spread,
    )
    depth = parse_when(
        {"bid_depth": {"kind": "firm", "from": "0.000001", "quantity": 10}}, RATE_TICK
    )
    check(
        "bid_depth reads its price on the grid and writes back as itself",
        depth
        == WhenClause(
            WhenKind.DEPTH, ticks=1_000_000, bid_kind=BidKind.FIRM, quantity=10
        )
        and parse_when(depth.to_json(RATE_TICK), RATE_TICK) == depth,
    )
    for label, raw, name in (
        (
            "a bid kind that is not one",
            {"spread": {"kind": "x", "bps": 1}},
            "when.spread.kind",
        ),
        ("spread of 0 bps", {"spread": {"kind": "firm", "bps": 0}}, "when.spread.bps"),
        (
            "a depth of 0",
            {"bid_depth": {"kind": "firm", "from": "1", "quantity": 0}},
            "when.bid_depth.quantity",
        ),
        (
            "a depth price off the grid",
            {"bid_depth": {"kind": "firm", "from": "0.0000000000001", "quantity": 1}},
            "when.bid_depth.from",
        ),
    ):
        exc = _refused(raw)
        check(
            f"refused, naming {name}: {label}",
            exc is not None and name in exc.errors.get("watch", []),
            repr(exc),
        )
    try:
        moved_past(spread, Best(1, 1), None)
        refused = False
    except ValueError:
        refused = True
    check("a bid clause is never judged as a move of the asks", refused)
    check(
        "a bid clause with no bid side to judge does not hold",
        not holds_of(spread, "m", Best(1, 1), None, 100),
    )

    k = KAnonymity(k=2, min_requests=0)
    band_ticks = 100
    # Band 10 holds orgs 7 and 8; band 12 only org 9 (below k for a viewer
    # other than 9, and org 9 itself never counts).
    bands = _bands((10, {7: 3, 8: 20}), (12, {9: 5}))
    seen_by_1 = bid_view(bands, band_ticks, 1, k)
    check(
        "a viewer sees only bands where k others rest, each at its decade band",
        seen_by_1.levels == {(BidKind.INDICATIVE, "tokens_out"): ((1000, 10),)},
        repr(seen_by_1),
    )
    seen_by_7 = bid_view(bands, band_ticks, 7, k)
    check(
        "an organization's own bids never count toward what it is shown",
        seen_by_7.levels == {},
        repr(seen_by_7),
    )
    within = WhenClause(WhenKind.SPREAD, bps=1000, bid_kind=BidKind.INDICATIVE)
    # The best band's top is 1099 ticks; an ask of 1200 is 8.4 % over it.
    check(
        "spread: 8.4 % over the band's top holds within 10 %",
        bid_holds(within, "tokens_out", Best(1200, 1), seen_by_1, band_ticks),
    )
    check(
        "spread: 18 % over does not",
        not bid_holds(within, "tokens_out", Best(1340, 1), seen_by_1, band_ticks),
    )
    check(
        "spread: an ask inside the band holds",
        bid_holds(within, "tokens_out", Best(1050, 1), seen_by_1, band_ticks),
    )
    check(
        "spread: no ask holds nothing",
        not bid_holds(within, "tokens_out", None, seen_by_1, band_ticks),
    )
    check(
        "spread: no published band holds nothing",
        not bid_holds(within, "tokens_out", Best(1050, 1), seen_by_7, band_ticks),
    )
    deep = WhenClause(
        WhenKind.DEPTH, ticks=1000, bid_kind=BidKind.INDICATIVE, quantity=10
    )
    check(
        "depth: 10 published from the band's floor holds 10",
        bid_holds(deep, "tokens_out", None, seen_by_1, band_ticks),
    )
    higher = WhenClause(
        WhenKind.DEPTH, ticks=1001, bid_kind=BidKind.INDICATIVE, quantity=1
    )
    check(
        "depth: counted only from bands at or above the price",
        not bid_holds(higher, "tokens_out", None, seen_by_1, band_ticks),
    )


def main() -> bool:
    when_grammar()
    what_restriction()
    firing()
    entries()
    best()
    changed_metrics()
    bid_clauses()
    return finish()


if __name__ == "__main__":
    run_main(main)
