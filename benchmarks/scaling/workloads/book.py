"""The order book — the job's fold and a member's depth read.

``book_fold_batch``
    one step of the book job with its database reads taken out: an
    instrument of 200 offers (three metrics each, a tenth of them repriced
    since the last snapshot) diffed against its snapshot (``diff_rows``),
    the changes folded back over it (``replay`` — what replay-and-verify
    runs), and the public rendering the snapshot stores (``render_public``:
    the levels of every metric, bisect-built)

``book_depth_read``
    one organization's read of a book on its warm path: this thread's board
    answers the held snapshot with no query (``held_book``), and the rows are
    filtered by the disclosure rule and rendered for the reader
    (``org_depth`` — the offers carry no access rule, so no predicate is
    compiled)

``watch_eval``
    market-watch evaluation of one step, reads taken out: 1 000 watches in 50
    groups over the 200-offer book — the metrics the changed rows price, each
    group's best ask once, every crossing clause's ``holds`` against what it
    held, the ask_moved watches against their last notified ask

``book_cross_rejudge``
    the cross prefilter of one step (``rejudged``): which of 1 000 open bids
    an ask change of 20 offers re-judges — the design's target is ≤ 1 ms per
    1 000 bids touched; the judgement itself (the accept's stages, one
    batch per organization) reads the database and is measured by the job's
    own counters

Each thread owns its rows, its snapshot and its board (a native thread
slot); what threads share is what production shares — the pinned row
classes and the watch.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from hyperdjango.database import CacheSource, Database
from hyperdjango.immortal import immortal
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.book_depth import rejudged
from services.marketplace.book_read import (
    HeldBook,
    held_book,
    held_of,
    hold_book,
    org_depth,
    render_public,
)
from services.marketplace.book_rows import (
    AskRow,
    BidLevel,
    BidRow,
    BookRows,
    InstrumentInfo,
    MetricAsk,
    diff_rows,
    replay,
)
from services.marketplace.book_watch import (
    WhenClause,
    WhenKind,
    best_of,
    holds_of,
    moved_metrics,
    moved_past,
)
from services.marketplace.models import (
    RATE_BAND_TICKS,
    RATE_TICK,
    BidKind,
    BidState,
    InstrumentClass,
)

_OFFERS = 200
_REPRICED_EVERY = 10
_METRICS = ("tokens_in", "tokens_out", "cached_tokens_in")
_COVERS = (
    "services/marketplace/book_rows.py",
    "services/marketplace/book_read.py",
)

BOOK_DB = Database("postgresql://localhost/bench_scaling_book")
BOOK_DB.cache_source = immortal(
    CacheSource(immortal("bench-book\x1f"), immortal("bench-book"))
)
BOOK_DB.pin_process_lifetime()


def _info(index: int) -> InstrumentInfo:
    return InstrumentInfo(
        index + 1,
        own_str("meta-llama/llama-3.1-70b"),
        own_str("realtime"),
        own_str("standard"),
        own_str("USD"),
        InstrumentClass.RATE,
        0,
        RATE_TICK,
        RATE_BAND_TICKS,
    )


def _row(offer_id: int, bump: int, index: int) -> AskRow:
    """One offer's ask, this thread's own values."""
    return AskRow(
        offer_id,
        offer_id,
        offer_id % 17 + 1,
        own_str(f"provider-{offer_id % 17}"),
        None,
        own_str("any"),
        tuple(
            MetricAsk(
                own_str(metric),
                Decimal(f"0.{offer_id % 90 + 10}{index % 10}") + bump,
                Decimal(1_000_000),
                own_str("tokens"),
                (offer_id % 90 + 10) * 10**4 + bump * 10**6 + n,
            )
            for n, metric in enumerate(_METRICS)
        ),
        (),
        True,
        False,
    )


def _books(index: int) -> tuple[BookRows, BookRows]:
    """The snapshot and the recompute a step diffs (a tenth repriced)."""
    old = {o: _row(o, 0, index) for o in range(1, _OFFERS + 1)}
    new = {
        o: _row(o, 1 if o % _REPRICED_EVERY == 0 else 0, index)
        for o in range(1, _OFFERS + 1)
    }
    return BookRows(old, {}), BookRows(new, {})


def make_book_fold_batch(index: int) -> Callable[[int], None]:
    old, new = _books(index)
    info = _info(index)
    k = KAnonymity(5, 100)
    diff = diff_rows
    fold = replay
    public = render_public

    def work(_i: int) -> None:
        changes = diff(old, new)
        fold(old, changes)
        public(info, len(changes), new, k)

    return work


def make_book_depth_read(index: int) -> Callable[[int], None]:
    _old, rows = _books(index)
    info = _info(index)
    k = KAnonymity(5, 100)
    at = datetime(2026, 10, 6, 13, 15, tzinfo=UTC) + timedelta(microseconds=index)
    held = held_of(1, info, 7, 7, at, rows, {}, 5)
    hold_book(BOOK_DB, held, float("inf"))
    db = BOOK_DB
    org_id = 1000 + index
    drive = drive_ready_coroutine
    read = held_book
    depth = org_depth
    instrument_id = info.id

    def work(_i: int) -> None:
        found = drive(read(instrument_id, db))
        if not isinstance(found, HeldBook):
            raise RuntimeError("the held book was not answered from the board")
        drive(depth(found, org_id, None, db, k))

    return work


_BIDS = 1_000
_ORGS = 50


def _bids(index: int) -> tuple[BidRow, ...]:
    """A thousand open bids on the book's metrics, this thread's own:
    per-unit caps spread across the asks' range, a quarter with a
    per-request cap too."""
    until = datetime(2027, 1, 1, tzinfo=UTC) + timedelta(microseconds=index)
    found: list[BidRow] = []
    for n in range(1, _BIDS + 1):
        cap = (n % 90 + 10) * 10**4 + (n % 7) * 10**5
        found.append(
            BidRow(
                n,
                own_str(f"bid_{index}_{n}"),
                n % _ORGS + 1,
                BidKind.INDICATIVE,
                BidState.OPEN,
                n,
                until,
                (
                    BidLevel(own_str("tokens_in"), cap),
                    BidLevel(own_str("tokens_out"), cap * 2),
                ),
                Decimal("0.0021") if n % 4 == 0 else None,
                1000 + n,
                None if n % 3 else 500,
                1,
                n % 5 == 0,
            )
        )
    return tuple(found)


def make_book_cross_rejudge(index: int) -> Callable[[int], None]:
    old, new = _books(index)
    bids = _bids(index)
    changed = {
        offer_id: new.asks[offer_id]
        for offer_id in range(_REPRICED_EVERY, _OFFERS + 1, _REPRICED_EVERY)
    }
    crossed = {
        bid.bid_id: frozenset({bid.bid_id % _OFFERS + 1})
        for bid in bids
        if bid.crossing
    }
    discounts: dict[int, int | None] = {
        org: (None if org % 10 == 0 else org * 10) for org in range(1, _ORGS + 1)
    }
    tick = RATE_TICK
    select = rejudged

    def work(_i: int) -> None:
        select(bids, crossed, changed, tick, discounts)

    return work


@register
def _book_cross_rejudge() -> ScalingWorkload:
    return ScalingWorkload(
        name="book_cross_rejudge",
        area="book",
        make_work=make_book_cross_rejudge,
        description=(
            "order book cross prefilter: which of 1 000 open bids an ask "
            "change of 20 offers (of 200) re-judges — the crossed offers, the "
            "per-unit caps against the list ask exactly, the per-request cap "
            "against the net floor widened by the organization's discounts"
        ),
        covers=(*_COVERS, "services/marketplace/book_depth.py"),
    )


@register
def _book_fold_batch() -> ScalingWorkload:
    return ScalingWorkload(
        name="book_fold_batch",
        area="book",
        make_work=make_book_fold_batch,
        description=(
            "order book job step, reads taken out: diff a 200-offer book "
            "against its snapshot (a tenth repriced), fold the changes back, "
            "render the public levels"
        ),
        covers=_COVERS,
    )


@register
def _book_depth_read() -> ScalingWorkload:
    return ScalingWorkload(
        name="book_depth_read",
        area="book",
        make_work=make_book_depth_read,
        description=(
            "a member's book read, warm: this thread's board answers the held "
            "200-offer snapshot with no query, filtered by disclosure and "
            "rendered for the organization"
        ),
        covers=_COVERS,
    )


_GROUPS = 50
_WATCHES_PER_GROUP = 20


def make_watch_eval(index: int) -> Callable[[int], None]:
    old, new = _books(index)
    metric = _METRICS[0]
    groups: list[tuple[frozenset[int], list[tuple[WhenClause, bool]], list[int]]] = []
    for g in range(_GROUPS):
        covered = frozenset(o for o in range(1, _OFFERS + 1) if o % 5 == g % 5)
        base = (g + 10) * 10**4
        before = best_of(old, covered, metric)
        lines: list[tuple[WhenClause, bool]] = []
        for w in range(16):
            clause = WhenClause(
                WhenKind.BELOW if w % 2 else WhenKind.ABOVE,
                ticks=base + w * 10**5,
            )
            # What each watch held when the old book was judged.
            lines.append(
                (clause, holds_of(clause, metric, before, None, RATE_BAND_TICKS))
            )
        refs = [base + w * 10**3 for w in range(_WATCHES_PER_GROUP - 16)]
        groups.append((covered, lines, refs))
    moved = WhenClause(WhenKind.MOVED, bps=100)
    best = best_of
    holds = holds_of
    past = moved_past
    changed_of = moved_metrics
    # This thread's own int, as a step's is (parsed from its snapshot).
    band = int(str(RATE_BAND_TICKS))

    def work(_i: int) -> None:
        changed = changed_of(old, new)
        hits = 0
        for covered, lines, refs in groups:
            if metric not in changed:
                continue
            after = best(new, covered, metric)
            for clause, held in lines:
                if holds(clause, metric, after, None, band) and not held:
                    hits += 1
            for ref in refs:
                if past(moved, after, ref):
                    hits += 1

    return work


@register
def _watch_eval() -> ScalingWorkload:
    return ScalingWorkload(
        name="watch_eval",
        area="book",
        make_work=make_watch_eval,
        description=(
            "market-watch evaluation of one book step, reads taken out: 1 000 "
            "watches in 50 groups (40 offers each) over a 200-offer book with "
            "a tenth repriced — the metrics the changed rows price, each "
            "group's best ask once, every crossing clause against what it "
            "held, the ask_moved watches against each one's last notified ask"
        ),
        covers=(*_COVERS, "services/marketplace/book_watch.py"),
    )
