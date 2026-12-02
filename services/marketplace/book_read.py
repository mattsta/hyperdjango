"""Reading the order book: a thread's own copy of each snapshot, and what
each viewer may be shown of it.

**Where a read comes from.** The book job (:mod:`services.marketplace.book`)
writes one :class:`~services.marketplace.models.BookSnapshot` per instrument
and raises the instrument's key of the ``mkt-book`` keyed generation
(:data:`BOOK_WATCH`) as the last statement of the step that changed it.
Each request thread keeps its OWN board (a native thread slot — scaling rule
2): per instrument the generation it read and the snapshot loaded at it
(:class:`HeldBook`); every :data:`BOOK_RECHECK_SECONDS` it asks, in one
statement, which instruments moved since the counter value it last saw, and
reloads only those, on first read — and sooner when another thread of the
process has already read further (:meth:`KeyedGenerationWatch.observed_in`),
so reads never go backwards across the process's threads: a client whose
second request lands on another thread never reads an older book than its
first.

**No bid event is shown per event** (A9-1): every rendering carries
``ask_seq`` — the book's ask and size events — never the book's own seq,
which counts every organization's bid events too; the job raises the
readers' key only when asks, sizes or the cadenced bid depth moved, so a
bid opened, cancelled, crossed or filled changes nothing a reader who does
not own it can see until the depth's next minute. Nothing is pinned: a snapshot replaced is
an ordinary object the thread drops, so a book moved forever does not grow
the process (the spot board's reason, :mod:`services.marketplace.spot_ask`).

**Who sees what** (the design's §4.1/§8, one rule per viewer):

* the PUBLIC — the asks of offers an anonymous viewer may be shown (no
  allow rule; :func:`~services.marketplace.policy.may_disclose_anonymously`)
  at their exact prices; the public rendering is built by the job with the
  snapshot and served as bytes, rendered once per ``(generation,
  thresholds)`` per thread;
* an ORGANIZATION — the raw rows filtered by the one disclosure rule for it
  (:func:`~services.marketplace.market.disclosed_to`: its own offers as a
  provider, and every offer some request of it could buy) — only the
  offers an access rule guards are judged per reader — and rendered once
  per (generation, ask_seq, visible set, viewer's provider, thresholds) per
  thread: two
  organizations that may see the same offers read the same rendering;
* capacity SIZES — to anyone but its owner, a level's seats are shown only
  where the providers there other than the viewer's own are at least ``k``
  (:meth:`~services.marketplace.analytics_disclosure.KAnonymity.publishes_capacity`)
  and only as a decade band (:func:`~services.marketplace.analytics_disclosure.count_band`)
  of the OTHERS' seats; the owning provider sees its own deployments'
  seats exactly; the operator sees every number exactly;
* BIDS — to everyone but the operator, only as banded, cadenced depth
  (:mod:`services.marketplace.book_depth`: coarse price bands, decade-banded
  quantities, a band shown only where ``k`` organizations OTHER than the
  viewer's rest there, as the last completed minute left it): a provider
  never sees its own organization's demand, a customer never finds its own
  bids in the depth (it reads them exactly as its own orders,
  :mod:`services.marketplace.book_bids`).

A deployment's size is shown at the lowest level of its offers the viewer
may see (its seats are what that viewer can buy there), once.

Usage:
    held = await held_book(instrument_id, db)          # this thread's copy
    doc = await org_depth(held, org_id, provider_id, db, k)  # an organization's view
    body = public_body(held, k)                         # bytes, per seq
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic

from hyperdjango.boundedmap import BoundedMap, ThreadBoundedMap
from hyperdjango.database import Database
from hyperdjango.generations import KeyedGenerationWatch, database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.native import fast_json_dumps
from hyperdjango.threadstate import read_thread_slot, thread_slot, write_thread_slot
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import (
    INSUFFICIENT,
    KAnonymity,
    count_band,
)
from services.marketplace.book_depth import NO_BANDS, BidBands, render_bands
from services.marketplace.book_rows import (
    AskRow,
    BookRows,
    InstrumentInfo,
    Levels,
    levels_of,
    metrics_of,
    price_of,
)
from services.marketplace.market import compiled_predicates, disclosed_to
from services.marketplace.models import (
    AccessEffect,
    BookSnapshot,
    InstrumentClass,
)
from services.marketplace.policy import CompiledRule

BOOK_RECHECK_SECONDS = 0.25
"""How long a thread answers from its board before it asks which
instruments' books moved — the bound on how stale a book read in another
process may be, past the job's own fold."""

BOOK_BOARD_CAPACITY = 4096
"""Instruments one thread's board keeps. Past it the board starts over before
the next read of an instrument it does not hold and is refilled from what is
read next — never a wrong answer. It starts over rather than evicting one
entry because an absent instrument means "no book", so no entry may leave
between a read and the lookup that read was for (``held_book``)."""

BOOK_WATCH = KeyedGenerationWatch("mkt-book", recheck_seconds=BOOK_RECHECK_SECONDS)
"""Raised per instrument by the book job as the last statement of a step
that changed its book (``adopt=False``: readers keep their own boards)."""

_BOARD_SLOT = thread_slot("marketplace.book_board")

SEAT_HOURS_METRIC = "seat_hours"
"""The one metric a CAPACITY instrument's asks price."""


@dataclass(frozen=True, slots=True)
class HeldBook:
    """One instrument's snapshot as a thread holds it: the generation it was
    read at, what it is a book of, the event seq it stands at, when it was
    computed, its rows, and its public rendering as stored (``public``) with
    the thresholds it was rendered under (``k``)."""

    generation: int
    info: InstrumentInfo
    seq: int
    ask_seq: int
    """The book's ask and size events — the counter its renderings show (a
    bid event is never shown per event)."""
    at: datetime
    rows: BookRows
    public: dict[str, JSONValue]
    k: int
    open_ids: frozenset[int]
    """The offers with no access rule — shown to everyone (the disclosure
    rule over no rules discloses)."""
    gated: tuple[AskRow, ...]
    """The offers some access rule guards — judged per reader."""
    bands: BidBands
    """The bid depth at the last cadence point (raw; rendered per viewer by
    :meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`)."""


@dataclass(slots=True, eq=False)
class _Board:
    """One thread's books in one database. Written only by its thread."""

    seen: int = -1
    recheck_monotonic: float = 0.0
    generations: dict[int, int] = field(default_factory=dict)
    books: dict[int, HeldBook] = field(default_factory=dict)


def _board(tag: str) -> _Board:
    boards = read_thread_slot(_BOARD_SLOT)
    if boards is None:
        boards = {}
        write_thread_slot(_BOARD_SLOT, boards)
    board = boards.get(tag)
    if board is None:
        board = boards[tag] = _Board()
    return board


def held_from(snapshot: BookSnapshot, generation: int) -> HeldBook:
    """A stored snapshot as a thread holds it."""
    info = snapshot.rows.get("instrument")
    if not isinstance(info, dict):
        raise ValueError(f"book snapshot {snapshot.instrument_id} names no instrument")
    k = snapshot.public.get("k")
    return held_of(
        generation,
        InstrumentInfo.from_json(info),
        snapshot.seq,
        snapshot.ask_seq,
        snapshot.at,
        BookRows.from_json(snapshot.rows),
        snapshot.public,
        k if isinstance(k, int) and not isinstance(k, bool) else 0,
        BidBands.from_json(snapshot.bands),
    )


def held_of(
    generation: int,
    info: InstrumentInfo,
    seq: int,
    ask_seq: int,
    at: datetime,
    rows: BookRows,
    public: dict[str, JSONValue],
    k: int,
    bands: BidBands = NO_BANDS,
) -> HeldBook:
    """A held book, its offers split once into those no rule guards and
    those some rule does."""
    open_ids = frozenset(row.offer_id for row in rows.asks.values() if not row.rules)
    gated = tuple(
        rows.asks[offer_id]
        for offer_id in sorted(rows.asks)
        if rows.asks[offer_id].rules
    )
    return HeldBook(
        generation, info, seq, ask_seq, at, rows, public, k, open_ids, gated, bands
    )


async def held_book(instrument_id: int, db: Database) -> HeldBook | None:
    """This thread's copy of ``instrument_id``'s book (``None``: the job has
    not computed it) — no read between rechecks unless its generation moved
    (module docstring)."""
    tag = database_tag(db)
    board = _board(tag)
    generations = board.generations
    known = generations.get(instrument_id)
    now = monotonic()
    if (
        known is None
        or now >= board.recheck_monotonic
        or BOOK_WATCH.observed_in(tag) > board.seen
    ):
        if known is None and len(generations) >= BOOK_BOARD_CAPACITY:
            # Started over BEFORE this read, never during it: an instrument
            # absent from `generations` reads as "no book" (generation 0), so
            # an entry an eviction dropped between the read below and the
            # lookup after it would answer None for a book that exists. The
            # board is a snapshot as of `board.seen`, not a memo.
            # bounded-map: board starts over before the read that would not fit
            generations.clear()
            # bounded-map: the books held at those generations go with them
            board.books.clear()
        changes = await BOOK_WATCH.changed_since(
            db, board.seen, (instrument_id,) if known is None else ()
        )
        generations.update(changes.values)
        if changes.seen > board.seen:
            board.seen = changes.seen
        board.recheck_monotonic = now + BOOK_RECHECK_SECONDS
    generation = generations.get(instrument_id, 0)
    if not generation:
        return None
    held = board.books.get(instrument_id)
    if held is None or held.generation != generation:
        snapshot = (
            await BookSnapshot.objects.using(db)
            .filter(instrument_id=instrument_id)
            .first()
        )
        if snapshot is None:
            return None
        held = held_from(snapshot, generation)
        board.books[instrument_id] = held
    return held


def hold_book(db: Database, held: HeldBook, until: float) -> None:
    """Put ``held`` on this thread's board for ``db`` and answer from it
    until the monotonic clock reaches ``until`` — for a caller that knows
    the committed snapshot without a query (a benchmark fixture over a
    database with no server). Request code never calls it. The board is
    stated current: its ``seen`` is taken up to what the process has
    observed, so no sibling's read sends it back to the database."""
    tag = database_tag(db)
    board = _board(tag)
    board.recheck_monotonic = until
    board.seen = max(board.seen, BOOK_WATCH.observed_in(tag))
    board.generations[held.info.id] = held.generation
    board.books[held.info.id] = held


# ── Rendering ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Viewer:
    """Who a rendering is for: an organization (``org_id``; ``None`` is the
    anonymous public), the provider it is (``provider_id``: its own offers
    and deployments are shown to it whole), or the operator (``exact``:
    every row, every number)."""

    org_id: int | None
    provider_id: int | None
    exact: bool = False


PUBLIC = Viewer(None, None)
OPERATOR = Viewer(None, None, exact=True)


def _offer_json(row: AskRow, metric: str) -> dict[str, JSONValue]:
    ask = row.price(metric)
    doc: dict[str, JSONValue] = {
        "offer_id": row.offer_id,
        "listing_id": row.listing_id,
        "provider": row.provider,
        "predicate": row.predicate,
        "spot": row.spot,
    }
    if ask is not None:
        doc["amount"] = format(ask.amount, "f")
        doc["per"] = format(ask.per, "f")
        doc["unit"] = ask.unit
    return doc


def _withheld() -> dict[str, JSONValue]:
    return {"published": False, "reason": INSUFFICIENT}


def _size_json(
    placed: dict[int, int],
    ticks: int,
    rows: BookRows,
    viewer: Viewer,
    k: KAnonymity,
) -> dict[str, JSONValue]:
    """The seats of the deployments placed at level ``ticks`` (each at the
    lowest level of its offers the viewer sees), as the viewer may be shown
    them (module docstring)."""
    deployments = sorted(d for d, at in placed.items() if at == ticks)
    sizes = [rows.sizes[d] for d in deployments if d in rows.sizes]
    doc: dict[str, JSONValue] = {}
    if viewer.exact:
        doc["size"] = sum(s.free for s in sizes)
        doc["deployments"] = [s.to_json() for s in sizes]
        return doc
    own = [s for s in sizes if s.provider_id == viewer.provider_id]
    others = [s for s in sizes if s.provider_id != viewer.provider_id]
    if k.publishes_capacity({s.provider_id for s in sizes}, viewer.provider_id):
        doc["size"] = count_band(sum(s.free for s in others))
    else:
        doc["size"] = _withheld()
    if own:
        doc["own_size"] = sum(s.free for s in own)
        doc["own_deployments"] = [s.to_json() for s in own]
    return doc


def bids_json(
    info: InstrumentInfo, bands: BidBands, viewer: Viewer, k: KAnonymity
) -> dict[str, JSONValue]:
    """The bid side as ``viewer`` may be shown it: banded, cadenced depth
    through the one disclosure rule for everyone (the viewer's own
    organization's bids never counted nor shown —
    :func:`~services.marketplace.book_depth.render_bands`); every band with
    its exact quantity and organization count for the operator."""
    if not viewer.exact:
        return render_bands(bands, info, viewer.org_id, k)
    levels: list[JSONValue] = []
    for level in bands.levels:
        low = level.band * info.band_ticks
        levels.append(
            {
                "kind": level.kind.value,
                "metric": level.metric,
                "band": level.band,
                "from": format(price_of(low, info.tick), "f"),
                "below": format(price_of(low + info.band_ticks, info.tick), "f"),
                "orgs": len(level.quantities),
                "quantity": sum(level.quantities.values()),
            }
        )
    return {
        "as_of": None if bands.at is None else bands.at.isoformat(),
        "band_ticks": info.band_ticks,
        "exact": levels,
    }


def render(
    held_info: InstrumentInfo,
    ask_seq: int,
    rows: BookRows,
    visible: Callable[[AskRow], bool],
    viewer: Viewer,
    k: KAnonymity,
    bands: BidBands = NO_BANDS,
) -> dict[str, JSONValue]:
    """The book as ``viewer`` may be shown it: L2 per metric (every level,
    ascending, with the offers at it and their exact asks), L1 (``best``:
    the lowest level of each metric), for CAPACITY the seats at each level
    as disclosure allows, and the bid side (``bids``: banded depth at the
    last completed minute, :func:`bids_json`). Pure."""
    shown = [row for row in rows.asks.values() if visible(row)]
    capacity = held_info.kind is InstrumentClass.CAPACITY
    metrics = [SEAT_HOURS_METRIC] if capacity else metrics_of(shown)
    book: dict[str, JSONValue] = {}
    best: dict[str, JSONValue] = {}
    for metric in metrics:
        levels: Levels = levels_of(shown, metric)
        placed: dict[int, int] = {}
        if capacity:
            for ticks in levels.prices:
                for row in levels.at[ticks]:
                    if row.deployment_id is not None:
                        placed.setdefault(row.deployment_id, ticks)
        out: list[JSONValue] = []
        for ticks in levels.prices:
            at_level = levels.at[ticks]
            level: dict[str, JSONValue] = {
                "ticks": ticks,
                "price": format(price_of(ticks, held_info.tick), "f"),
                "offers": [_offer_json(row, metric) for row in at_level],
            }
            if capacity:
                level.update(_size_json(placed, ticks, rows, viewer, k))
            out.append(level)
        book[metric] = out
        if levels.prices:
            top = levels.prices[0]
            best[metric] = {
                "ticks": top,
                "price": format(price_of(top, held_info.tick), "f"),
                "offers": len(levels.at[top]),
            }
    return {
        "instrument": held_info.to_json(),
        "ask_seq": ask_seq,
        "k": k.k,
        "best": best,
        "levels": book,
        "bids": bids_json(held_info, bands, viewer, k),
    }


def anonymous_row(row: AskRow) -> bool:
    return row.anonymous


def render_public(
    info: InstrumentInfo,
    ask_seq: int,
    rows: BookRows,
    k: KAnonymity,
    bands: BidBands = NO_BANDS,
) -> dict[str, JSONValue]:
    """The public rendering (module docstring) — what the job stores on the
    snapshot."""
    return render(info, ask_seq, rows, anonymous_row, PUBLIC, k, bands)


def public_body(held: HeldBook, k: KAnonymity) -> bytes:
    """The public rendering of ``held`` as the bytes a response carries —
    serialized once per ``(generation, k)`` per thread (the generation moves
    exactly when a rendering does); re-rendered from the rows when the
    thresholds in force are not the ones it was stored under."""
    board = _board_for_bodies()
    cached = board.get(held.info.id)
    if cached is not None and cached[0] == held.generation and cached[1] == k.k:
        return cached[2]
    doc = (
        held.public
        if held.k == k.k
        else render_public(held.info, held.ask_seq, held.rows, k, held.bands)
    )
    body: bytes = fast_json_dumps(doc)
    board[held.info.id] = (held.generation, k.k, body)
    return body


def _board_for_bodies() -> BoundedMap[int, tuple[int, int, bytes]]:
    return _BODIES.mine()


async def visible_offers(
    held: HeldBook, org_id: int, viewer_provider_id: int | None, db: Database
) -> frozenset[int]:
    """Which of ``held``'s offers ``org_id`` (the provider
    ``viewer_provider_id``, if it is one) may be shown — the one disclosure
    rule (:func:`~services.marketplace.market.disclosed_to`), over the rules
    each offer had in force when the book was computed (their predicates
    compiled once for the process). An offer no rule guards is disclosed to
    everyone by that rule, so only the guarded ones are judged: a book with
    none answers its open set itself, the same object every read."""
    if not held.gated:
        return held.open_ids
    extra = await disclosed_among(held.gated, org_id, viewer_provider_id, db)
    return held.open_ids if not extra else held.open_ids | frozenset(extra)


async def disclosed_among(
    gated: Sequence[AskRow], org_id: int, viewer_provider_id: int | None, db: Database
) -> list[int]:
    """Which of ``gated`` (offers some access rule guards) ``org_id`` may be
    shown — the one disclosure rule over the rules each had in force when
    the book was computed, their predicates compiled once for the process."""
    if not gated:
        return []
    wanted = {rule.predicate_id for row in gated for rule in row.rules}
    predicates = await compiled_predicates(wanted, db)
    return [
        row.offer_id
        for row in gated
        if disclosed_to(
            [
                CompiledRule(AccessEffect(rule.effect), predicates[rule.predicate_id])
                for rule in row.rules
                if rule.predicate_id in predicates
            ],
            org_id,
            row.provider_id,
            viewer_provider_id,
        )
    ]


async def disclosed_offers(
    rows: BookRows, org_id: int, viewer_provider_id: int | None, db: Database
) -> frozenset[int]:
    """Which of ``rows``' offers ``org_id`` may be shown — for a reader that
    holds raw rows rather than a thread's board (the book job judging a
    market watch)."""
    open_ids = [row.offer_id for row in rows.asks.values() if not row.rules]
    gated = [rows.asks[o] for o in sorted(rows.asks) if rows.asks[o].rules]
    return frozenset(
        (*open_ids, *await disclosed_among(gated, org_id, viewer_provider_id, db))
    )


RENDERS_PER_THREAD = 64
"""Renderings one thread keeps (per book, seq, visible set, viewer's provider
and thresholds), and public bodies one thread keeps. Past it the one kept
longest gives way — a book moved forever never grows the process. Small on
purpose: a rendering of a book of hundreds of offers is some hundreds of
kilobytes, and a request thread reads a handful of books between two of their
moves."""

type RenderKey = tuple[int, int, int, frozenset[int], int | None, bool, int, int | None]

_RENDERS: ThreadBoundedMap[RenderKey, dict[str, JSONValue]] = ThreadBoundedMap(
    "marketplace.book_renders", RENDERS_PER_THREAD
)
_BODIES: ThreadBoundedMap[int, tuple[int, int, bytes]] = ThreadBoundedMap(
    "marketplace.book_public_bodies", RENDERS_PER_THREAD
)


def _renders() -> BoundedMap[RenderKey, dict[str, JSONValue]]:
    return _RENDERS.mine()


def rendered(
    held: HeldBook, shown: frozenset[int], viewer: Viewer, k: KAnonymity
) -> dict[str, JSONValue]:
    """``held`` rendered for a reader who may see ``shown`` — built once per
    (book, seq, visible set, viewer's provider, thresholds, and — only when
    the viewer's organization rests bids in the book — the organization) on
    this thread, and the same answer after: two organizations that may see
    the same offers and rest no bid there are shown the same book (the
    rendering names no reader; the bid depth of an organization with none
    is everyone's)."""
    renders = _renders()
    bid_viewer = (
        viewer.org_id
        if viewer.org_id is not None and viewer.org_id in held.bands.orgs
        else None
    )
    key: RenderKey = (
        held.info.id,
        held.generation,
        held.ask_seq,
        shown,
        viewer.provider_id,
        viewer.exact,
        k.k,
        bid_viewer,
    )
    found = renders.get(key)
    if found is not None:
        return found

    def visible(row: AskRow) -> bool:
        return row.offer_id in shown

    doc = render(
        held.info,
        held.ask_seq,
        held.rows,
        visible,
        Viewer(bid_viewer, viewer.provider_id, viewer.exact),
        k,
        held.bands,
    )
    doc["at"] = held.at.isoformat()
    renders[key] = doc
    return doc


async def org_depth(
    held: HeldBook,
    org_id: int,
    viewer_provider_id: int | None,
    db: Database,
    k: KAnonymity,
) -> dict[str, JSONValue]:
    """The book as ``org_id`` may be shown it (module docstring)."""
    shown = await visible_offers(held, org_id, viewer_provider_id, db)
    return rendered(held, shown, Viewer(org_id, viewer_provider_id), k)


def every_row(row: AskRow) -> bool:
    return True


def operator_depth(held: HeldBook, k: KAnonymity) -> dict[str, JSONValue]:
    """The book exactly — every offer, every size (the operator's)."""
    return rendered(held, frozenset(held.rows.asks), OPERATOR, k)


for _cls in (HeldBook, _Board, Viewer):
    pin_class(_cls)
