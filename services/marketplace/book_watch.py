"""Market watches: an organization told when the asks it cares about move (OB3a).

A watch is a standing question about ONE instrument (the design's §7): WHEN
the best ask of ``metric`` among the offers WHAT names moves as it asks, send
a notice. Written by the watch verbs; judged by the book job inside the step
that moved the book, under the instrument's lock.

**What** — a routing policy body (:func:`~services.marketplace.routing.parse_policy`)
restricted to the static filters a deployment either meets or does not:
``only``/``ignore``, ``data_collection``, ``zdr``, ``quantizations``,
``min_quantization``, ``regions``, ``jurisdictions``,
``require_certifications``, ``min_attestation``, ``max_context_needed``.
Refused by name: the fields that describe a request or rank its candidates
(:data:`WHAT_REFUSED`). Compiled with the routing language's own compiler, and
judged per offer with its stage 1–3 methods (the attribute mask the offer
index holds at the step's instant, the provider lists, the context limit) —
and only over the offers the watching organization may be shown
(:func:`~services.marketplace.book_read.disclosed_offers`, the one rule).
An ``only``/``ignore`` naming a provider that does not exist is refused by
name, as a request's policy is: provider slugs are public (the catalog
lists them), so the refusal tells nothing a reader could not read.

**When** — a closed grammar, no expressions (:func:`parse_when`), compiled to
a frozen :class:`WhenClause` on the instrument's integer grid:

* ``{"ask_crosses": {"direction": "below", "price": "<p>"}}`` — the best ask
  comes to ``p`` or under it and was not before (a stream of asks under the
  line is one notice, not one per move);
* ``{"ask_crosses": {"direction": "above", "price": "<p>"}}`` — to ``p`` or
  over it, and was not before;
* ``{"ask_moved": {"bps": n}}`` — the best ask is at least ``n`` basis points
  away from the one last notified (or appeared, or went away);
* ``{"spread": {"kind": "indicative", "bps": n}}`` — the best ask comes
  within ``n`` basis points of the top of the best bid band the organization
  may be shown (or under it), and was not before;
* ``{"bid_depth": {"kind": "indicative", "from": "<p>", "quantity": q}}`` —
  the published bid depth at or above ``p`` comes to at least ``q``, and was
  not before.

The bid clauses read the bid side ONLY as the organization's own depth read
shows it (:class:`BidView`: the published bands, each at the least of its
decade band, through
:meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`) and
move only on its cadence (each completed minute) — a watch can never learn
more about another organization's bids than a depth read would tell it, nor
sooner.

``p`` is per the metric's canonical unit (per seat-hour on a CAPACITY
instrument) and on the instrument's grid — refused by name off it, never
rounded (a bid's rule). A watch never fires for the state it was placed in:
its baseline is the book as it stood when it was placed.

**A clause is a state, judged against what the watch last held.** Each
crossing, spread and depth watch keeps whether its clause held when it was
last judged (``WatchState.holds``; at placement, of the book as it stands),
and fires when that turns true — whatever turned it: an ask, an offer's
mask lapsing or re-attested, a disclosure. Never "old best vs new best"
recomputed under today's masks, which misses every transition the rows do
not carry. ``ask_moved`` is measured from the ask last notified.

**Evaluation costs groups, not watches.** Watches sharing an organization,
a ``what`` and a metric are one GROUP. A step judges a group only when a
row that changed prices its metric, its bid clauses' depth was recomputed,
or one of its watches is due — a transition nothing in the rows carries
(a mask lapsing) is reported at the next step that judges the group. A
judged group's best ask is computed once, over the offers its organization
may be shown (read once per organization per step) that its ``what``
(compiled once per step for every group sharing it, against the registry
the index masks need) keeps; its watches' clauses are compared with it in
memory, and the watches whose ``holds`` changed are written in two
statements for the whole step, the first returning the hits.

**Notices are state snapshots, not deltas**: the instrument, ``ask_seq``
(the book's ask and size events — never its seq, which counts every
organization's bid events),
the watch's notice count (``watch_seq``), the clause, ``fired`` (the clause
turned to hold or the ask moved — during the interval, for a notice an
interval held back), ``holds`` (whether the clause holds of the book now; a
held notice's may be false again; ``null`` for ``ask_moved``), and
the best ask now (the offer, its provider, exact and on the grid). At least
once, unordered: apply iff ``watch_seq`` is past the last applied — the
watch's own count, strictly increasing, where ``ask_seq`` is not (a bid
depth recomputed on its minute moves no seq, and may fire a watch twice at
one). Event id ``watch:<uid>:<watch_seq>``, in the step's transaction
(:func:`deliver`): on
the ``webhook`` channel through the platform outbox, on the ``sse`` channel
as a row of the organization's stream ledger with a NOTIFY at COMMIT
(:mod:`services.marketplace.book_stream`). ``{"own_order": {}}`` — ``sse``
only — forwards every move of the organization's own bids on the instrument
(:func:`forward_own_order`). **At most one per** ``min_interval_seconds``: a watch that fires
inside its interval is held (:class:`~services.marketplace.models.WatchState`
``pending``) and the book's clock wakes the instrument when the interval ends,
when the latest state is sent — a flapping ask is one notice per interval.

Limits: ``MARKETPLACE_BOOK_WATCHES_PER_ORG``,
``MARKETPLACE_BOOK_WATCHES_PER_INSTRUMENT``; verbs rate-limited per
organization (``MARKETPLACE_BOOK_WATCH_VERBS_PER_MINUTE``, 429).

Usage:
    watch, state = await open_watch(spec, principal, db)
    await end_watch(org_id, uid, db, actor="user:7")
    run = await judge_watches(info, old, new, seq, at, db, ledger=ledger, ...)  # the job
    await ledger.write(db, at)  # last before COMMIT
"""

import sys
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database, get_db
from hyperdjango.enums import Enum
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.immortal import pin_class, pin_constants, pin_frozen_value
from hyperdjango.keybuilder import injective_join
from hyperdjango.locks import locked_key
from hyperdjango.native import token_hex
from hyperdjango.orgs.signals import api_key_revoked, membership_changed, org_changed
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import QuotaPolicy, ServiceLimit, refusal_headers
from hyperdjango.telemetry.metrics import Counter, CounterVec
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.webhooks import WebhookEvent, emit_many
from hyperdjango.write_authority import authority_objects
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.attribute_bits import row_mask, union_mask
from services.marketplace.book_controls import require_not_suspended
from services.marketplace.book_depth import BPS, NO_BANDS, BidBands
from services.marketplace.book_read import SEAT_HOURS_METRIC, disclosed_offers
from services.marketplace.book_rows import (
    BOOK_NS,
    EMPTY_ROWS,
    AskRow,
    BookRows,
    InstrumentInfo,
    OffGrid,
    bid_ticks,
    price_of,
)
from services.marketplace.book_terms import Principal, principal_standing
from services.marketplace.market import viewer_provider_id
from services.marketplace.models import (
    BidKind,
    BookSnapshot,
    BookSuspensionScope,
    Instrument,
    InstrumentClass,
    MarketWatch,
    MetricDefinition,
    OfferIndex,
    WatchChannel,
    WatchLedgerHead,
    WatchNotice,
    WatchState,
)
from services.marketplace.notifications import BOOK_OWN_ORDER, BOOK_WATCH, org_owner
from services.marketplace.routing import (
    CompiledRoutingPolicy,
    EffectivePolicy,
    LayerScope,
    MaskBeyondRegistry,
    PolicyLayer,
    ProviderPolicyBody,
    RoutingPolicyRefused,
    combine,
    compile_policy,
    parse_policy,
    providers_by_slug,
    registry_covering_mask,
    registry_for,
)

_THIS = sys.modules[__name__]
"""This module, as the one writer of the watch tables."""

WATCH_UID_PREFIX = "wch_"

WATCH_ORG_NS = "mkt_watch_org"
"""The lock namespace of one organization's watch limit (:func:`open_watch`)."""

WATCHES_PER_ORG = "MARKETPLACE_BOOK_WATCHES_PER_ORG"
"""The setting: the most live watches one organization holds."""

WATCHES_PER_INSTRUMENT = "MARKETPLACE_BOOK_WATCHES_PER_INSTRUMENT"
"""The setting: the most live watches one instrument holds — what one step's
judgement of it is bounded by."""

WATCH_NOTICES_PER_MINUTE = "MARKETPLACE_BOOK_WATCH_NOTICES_PER_MINUTE"
"""The setting: the most stream notices one organization's ledger takes a
minute (:meth:`NoticeLedger.write`)."""

STREAM_BACKLOG = "backlog"
"""The stream event written in place of an organization's notices past its
minute's budget: re-read the watches' state."""

WATCH_VERBS_PER_MINUTE = "MARKETPLACE_BOOK_WATCH_VERBS_PER_MINUTE"
"""The setting: watch verbs (open, end) one organization may call a minute."""

register_setting(
    SettingDefinition(
        name=WATCHES_PER_ORG,
        type=int,
        default=100,
        min_value=1,
        max_value=100_000,
        description="live market watches one organization may hold",
    )
)
register_setting(
    SettingDefinition(
        name=WATCHES_PER_INSTRUMENT,
        type=int,
        default=10_000,
        min_value=1,
        max_value=1_000_000,
        description="live market watches one instrument may hold",
    )
)
register_setting(
    SettingDefinition(
        name=WATCH_NOTICES_PER_MINUTE,
        type=int,
        default=600,
        min_value=1,
        max_value=1_000_000,
        description="market-watch stream notices one organization's ledger "
        "takes per minute (past it, one backlog notice)",
    )
)
register_setting(
    SettingDefinition(
        name=WATCH_VERBS_PER_MINUTE,
        type=int,
        default=60,
        min_value=1,
        max_value=1_000_000,
        description="market-watch verbs (open, end) one organization may call "
        "per minute",
    )
)

MIN_INTERVAL_SECONDS = 1
MAX_INTERVAL_SECONDS = 86_400
DEFAULT_INTERVAL_SECONDS = 60

MAX_BPS = 1_000_000
"""The largest ``ask_moved`` a watch may state (10 000 %)."""

MAX_PRICE_TEXT = 64
"""The longest ``price`` a clause may spell."""

WATCHES_PAGE = 200
"""The most watches one listing answers, newest first."""

WHAT_REFUSED: tuple[str, ...] = (
    "order",
    "allow_fallbacks",
    "require_parameters",
    "sort",
    "max_price",
    "preferred_min_throughput",
    "preferred_max_latency",
    "pin",
    "peers",
)
"""Routing policy fields a watch's ``what`` may not state: they describe one
request (its parameters, its price, a pin) or rank candidates, never which
offers are in view."""

WATCH_NOTICES = CounterVec(
    "hyperdjango_marketplace_watch_notices_total",
    "Market-watch notices, by channel and result (sent, or held by the "
    "watch's interval to be sent when it ends)",
    ["channel", "result"],
)
WATCH_GROUPS_JUDGED = Counter(
    "hyperdjango_marketplace_watch_groups_judged_total",
    "Watch groups (organization, what, metric) whose best ask a book step computed",
)
WATCH_HITS = Counter(
    "hyperdjango_marketplace_watch_hits_total",
    "Watches a book step found fired (the index's hits)",
)
WATCHES_ENDED = CounterVec(
    "hyperdjango_marketplace_watches_ended_by_platform_total",
    "Market watches the platform ended — their principal may no longer stand "
    "behind them, or their terms no longer resolve — by reason",
    ["reason"],
)

TERMS_UNRESOLVABLE = "terms_unresolvable"
"""The reason a watch is ended when its stored terms no longer resolve: a
``when`` that no longer reads on the instrument's grid, or a ``what`` the
routing compiler now refuses by name (a provider it names renamed or
removed, a code gone from the registry) — as it would a request's policy."""

WATCH_JUDGING_SKIPPED = CounterVec(
    "hyperdjango_marketplace_watch_judging_skipped_total",
    "Book steps that judged none of their instrument's market watches, by "
    "reason (the platform's fault, never the watches': they stand and are "
    "judged at the next step that can)",
    ["reason"],
)


# ── Refusals ─────────────────────────────────────────────────────────────────


class WatchRefused(ValueError):
    """A watch the verbs cannot take as stated (400): ``errors`` names what."""

    def __init__(self, message: str, errors: dict[str, list[str]]) -> None:
        ValueError.__init__(self, message)
        self.errors = errors


class WatchConflict(WatchRefused):
    """A watch the book's state refuses (409): too many live."""


class WatchNotFound(LookupError):
    """A watch or instrument that does not exist — or another
    organization's watch, told the same thing (404)."""


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, WatchRefused) else {}


register_exception_status(WatchRefused, 400, safe_detail=True, errors=_errors)
register_exception_status(WatchConflict, 409, safe_detail=True, errors=_errors)
register_exception_status(WatchNotFound, 404, safe_detail=True)


class WatchVerbsTooFast(HTTPException):
    """More watch verbs than the organization's rate: 429 with
    ``Retry-After`` and the IETF limit headers."""

    def __init__(self, per_minute: int, retry: int) -> None:
        name = "book_watch_rate"
        headers = refusal_headers(
            QuotaPolicy(name=name, quota=per_minute, window_seconds=60),
            ServiceLimit(policy_name=name, remaining=0, reset=retry),
            retry,
        )
        # The base is named rather than reached through super(): see
        # HTTPException.
        HTTPException.__init__(
            self,
            429,
            f"at most {per_minute} watch verbs a minute per organization",
            headers,
            {"watch": [name]},
        )


async def admit_watch_verb(org_id: int) -> None:
    """Count one watch verb of ``org_id`` — 429 past the rate."""
    per_minute = int(get_setting(WATCH_VERBS_PER_MINUTE))
    admission = await admit(
        injective_join(["mkt-book-watch", str(org_id)]), per_minute, 60
    )
    if not admission.allowed:
        raise WatchVerbsTooFast(per_minute, max(1, admission.reset))


def _refuse(name: str, message: str) -> WatchRefused:
    return WatchRefused(f"{name}: {message}", {"watch": [name]})


# ── When: the closed grammar ─────────────────────────────────────────────────


class WhenKind(Enum):
    """What a clause asks: about the best ask (a crossing, a move), or about
    the bid side as the organization may see it (the spread to the best
    published bid band, the published depth at or above a price)."""

    BELOW = "below"
    ABOVE = "above"
    MOVED = "moved"
    SPREAD = "spread"
    DEPTH = "bid_depth"
    OWN_ORDER = "own_order"


def own_order_body() -> JSONObject:
    """A fresh ``when`` body for an ``own_order`` watch. A function, not a
    shared constant: a JSON body is a value its receiver may keep or change,
    and one module-level dict handed to every caller would be changed for all
    of them."""
    return {"own_order": {}}


OWN_ORDER_KEY = "own_order"
"""The stored ``when`` key of an ``own_order`` watch — tested per watch per
step by membership (an interned key), never by comparing a shared dict."""
"""The one spelling of the own-order clause: the organization's own resting
bids on the instrument, each move forwarded to its stream as it is
announced (over webhooks those are ``book.own_order`` already)."""


BID_CLAUSES: frozenset[WhenKind] = frozenset({WhenKind.SPREAD, WhenKind.DEPTH})
"""The clauses judged against the bid side — moved only on its cadence."""


def is_bid_clause(kind: WhenKind) -> bool:
    """Whether ``kind`` is one of :data:`BID_CLAUSES` — by identity: a set
    lookup hashes the enum member through ``Enum.__hash__``, attribute reads
    on one object every judging thread shares, per watch per step."""
    return kind is WhenKind.SPREAD or kind is WhenKind.DEPTH


MAX_DEPTH_QUANTITY = 10**12
"""The largest quantity a ``bid_depth`` clause may ask for."""


@dataclass(frozen=True, slots=True)
class WhenClause:
    """A compiled clause: a line on the grid (``ticks``: a crossing, or the
    price a depth is counted from), basis points (``bps``: a move, or a
    spread), and — for a bid clause — the bid kind and the ``quantity``."""

    kind: WhenKind
    ticks: int = 0
    bps: int = 0
    bid_kind: BidKind = BidKind.INDICATIVE
    quantity: int = 0

    def to_json(self, tick: Decimal) -> dict[str, JSONValue]:
        """The clause as stored and shown — every price exact on the grid."""
        match self.kind:
            case WhenKind.MOVED:
                return {"ask_moved": {"bps": self.bps}}
            case WhenKind.SPREAD:
                return {"spread": {"kind": self.bid_kind.value, "bps": self.bps}}
            case WhenKind.OWN_ORDER:
                return {"own_order": {}}
            case WhenKind.DEPTH:
                return {
                    "bid_depth": {
                        "kind": self.bid_kind.value,
                        "from": format(price_of(self.ticks, tick), "f"),
                        "quantity": self.quantity,
                    }
                }
        return {
            "ask_crosses": {
                "direction": self.kind.value,
                "price": format(price_of(self.ticks, tick), "f"),
            }
        }


def _bps(name: str, raw: JSONValue) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= MAX_BPS:
        raise _refuse(name, f"an integer in 1..{MAX_BPS}")
    return raw


def _bid_kind(name: str, raw: JSONValue) -> BidKind:
    if raw not in {k.value for k in BidKind}:
        raise _refuse(name, ", ".join(k.value for k in BidKind))
    return BidKind(raw)


def parse_when(raw: JSONValue, tick: Decimal) -> WhenClause:
    """A ``when`` body read strictly on the grid of ``tick`` (module
    docstring) — every refusal by name."""
    if not isinstance(raw, dict) or len(raw) != 1:
        raise _refuse(
            "when",
            "exactly one of ask_crosses, ask_moved, spread, bid_depth, own_order",
        )
    ((name, body),) = raw.items()
    if name == "ask_crosses":
        if not isinstance(body, dict) or set(body) != {"direction", "price"}:
            raise _refuse("when.ask_crosses", "an object of direction and price")
        direction = body["direction"]
        if direction not in (WhenKind.BELOW.value, WhenKind.ABOVE.value):
            raise _refuse("when.ask_crosses.direction", "below or above")
        return WhenClause(
            WhenKind(direction),
            ticks=_grid_price("when.ask_crosses.price", body["price"], tick),
        )
    if name == "ask_moved":
        if not isinstance(body, dict) or set(body) != {"bps"}:
            raise _refuse("when.ask_moved", "an object of bps")
        return WhenClause(WhenKind.MOVED, bps=_bps("when.ask_moved.bps", body["bps"]))
    if name == "spread":
        if not isinstance(body, dict) or set(body) != {"kind", "bps"}:
            raise _refuse("when.spread", "an object of kind and bps")
        return WhenClause(
            WhenKind.SPREAD,
            bps=_bps("when.spread.bps", body["bps"]),
            bid_kind=_bid_kind("when.spread.kind", body["kind"]),
        )
    if name == "bid_depth":
        if not isinstance(body, dict) or set(body) != {"kind", "from", "quantity"}:
            raise _refuse("when.bid_depth", "an object of kind, from and quantity")
        quantity = body["quantity"]
        if (
            isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or not 1 <= quantity <= MAX_DEPTH_QUANTITY
        ):
            raise _refuse(
                "when.bid_depth.quantity", f"an integer in 1..{MAX_DEPTH_QUANTITY}"
            )
        return WhenClause(
            WhenKind.DEPTH,
            ticks=_grid_price("when.bid_depth.from", body["from"], tick),
            bid_kind=_bid_kind("when.bid_depth.kind", body["kind"]),
            quantity=quantity,
        )
    if name == "own_order":
        if body != {}:
            raise _refuse("when.own_order", "an empty object")
        return WhenClause(WhenKind.OWN_ORDER)
    raise _refuse("when", f"not a clause: {name}")


# ── The bid side, as one organization may see it ────────────────────────────


@dataclass(frozen=True, slots=True)
class BidView:
    """The bid depth one organization may be shown at one cadence point —
    the published bands only, through the one rule
    (:meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`):
    per (kind, metric) each published band's lowest tick and the least of
    its decade band, highest first. A clause judged on it can never tell the
    organization more than its own depth read shows it."""

    levels: Mapping[tuple[BidKind, str], tuple[tuple[int, int], ...]]

    def best_low(self, kind: BidKind, metric: str) -> int | None:
        """The lowest tick of the best (highest) published band; its top is
        that plus the band's width less one."""
        found = self.levels.get((kind, metric))
        return None if not found else found[0][0]

    def depth_from(self, kind: BidKind, metric: str, ticks: int) -> int:
        """The published quantity of the bands at or above ``ticks`` (each
        at the least its decade band says)."""
        return sum(
            least for low, least in self.levels.get((kind, metric), ()) if low >= ticks
        )


NO_BIDS = BidView({})


def bid_view(bands: BidBands, band_ticks: int, org_id: int, k: KAnonymity) -> BidView:
    """``bands`` as ``org_id`` may be shown them (:class:`BidView`)."""
    held: dict[tuple[BidKind, str], list[tuple[int, int]]] = {}
    for level in bands.levels:
        shown = k.book_band(level.quantities, org_id, level.counted)
        if shown is None:
            continue
        quantity = shown["quantity"]
        least = quantity.get("at_least", 0) if isinstance(quantity, dict) else 0
        held.setdefault((level.kind, level.metric), []).append(
            (level.band * band_ticks, least if isinstance(least, int) else 0)
        )
    return BidView(
        {key: tuple(sorted(found, reverse=True)) for key, found in held.items()}
    )


def bid_holds(
    clause: WhenClause, metric: str, best: Best | None, view: BidView, band_ticks: int
) -> bool:
    """Whether a bid clause holds of the best ask ``best`` and the bid side
    ``view``. ``spread``: the best ask is within ``bps`` of the top of the
    best published bid band (a band's top: its lowest tick plus
    ``band_ticks`` less one), or at or under it; ``bid_depth``: the
    published quantity at or above the clause's price is at least its
    ``quantity``."""
    if clause.kind is WhenKind.DEPTH:
        return view.depth_from(clause.bid_kind, metric, clause.ticks) >= clause.quantity
    low = view.best_low(clause.bid_kind, metric)
    if best is None or low is None:
        return False
    top = low + band_ticks - 1
    if top >= best.ticks:
        return True
    return (best.ticks - top) * BPS <= clause.bps * best.ticks


def _grid_price(name: str, raw: JSONValue, tick: Decimal) -> int:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PRICE_TEXT:
        raise _refuse(name, "a decimal string")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise _refuse(name, "a decimal string") from None
    if not amount.is_finite() or amount < 0:
        raise _refuse(name, "a finite amount, not negative")
    try:
        return bid_ticks(Fraction(amount), tick)
    except OffGrid:
        raise WatchRefused(
            f"{name}: {raw} is not a whole number of the instrument's ticks "
            f"({tick}) — a line is stated on the grid, never rounded",
            {"watch": [name], "off_grid": [name]},
        ) from None


def channel_of(raw: str) -> WatchChannel:
    """Where a watch's notices go, read strictly — refused by name."""
    if raw not in {c.value for c in WatchChannel}:
        raise _refuse("channel", ", ".join(c.value for c in WatchChannel))
    return WatchChannel(raw)


# ── What: a routing policy, static filters only ─────────────────────────────


def parse_what(raw: JSONValue) -> ProviderPolicyBody:
    """A ``what`` body: a routing policy (400 naming the field, as a
    request's) stating none of :data:`WHAT_REFUSED`."""
    body = parse_policy({} if raw is None else raw)
    stated = sorted(body.stated() & frozenset(WHAT_REFUSED))
    if stated:
        raise WatchRefused(
            "what: a watch names offers by static filters only, not "
            + ", ".join(stated),
            {"watch": [f"what.{name}" for name in stated]},
        )
    return body


async def compile_what(
    body: ProviderPolicyBody, db: Database, *, covering: int = 0
) -> CompiledRoutingPolicy:
    """``body`` compiled by the routing language's own compiler — refused
    as a request's policy is (an unknown code, a combination no deployment
    could meet) — against a registry that allocates every bit of
    ``covering`` (the union of the index masks it will judge)."""
    (compiled,) = (await compile_whats({"": body}, covering, db)).values()
    if isinstance(compiled, RoutingPolicyRefused):
        raise compiled
    return compiled


async def compile_whats(
    bodies: Mapping[str, ProviderPolicyBody], covering: int, db: Database
) -> dict[str, CompiledRoutingPolicy | RoutingPolicyRefused]:
    """Each of ``bodies`` compiled (or its refusal, by key) — one registry
    covering ``covering`` (:func:`registry_covering_mask`, as routing reads
    index masks: never a narrower one, which would fail closed on an offer
    a newer bit describes) and one provider read for them all."""
    registry = await registry_covering_mask(covering, db)
    effective: dict[str, EffectivePolicy | RoutingPolicyRefused] = {}
    for key, body in bodies.items():
        try:
            effective[key] = combine((PolicyLayer(LayerScope.REQUEST, body),))
        except RoutingPolicyRefused as refused:
            effective[key] = refused
    slugs = {
        slug
        for folded in effective.values()
        if not isinstance(folded, RoutingPolicyRefused)
        for slug in (*(folded.only or ()), *folded.ignore)
    }
    ids = await providers_by_slug(slugs, db)
    compiled: dict[str, CompiledRoutingPolicy | RoutingPolicyRefused] = {}
    for key, folded in effective.items():
        if isinstance(folded, RoutingPolicyRefused):
            compiled[key] = folded
            continue
        try:
            compiled[key] = compile_policy(
                folded, await registry_for(folded, registry, db), ids
            )
        except RoutingPolicyRefused as refused:
            compiled[key] = refused
    return compiled


# ── Judging: best asks ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Best:
    """The lowest ask of one metric among a group's offers: on the grid
    (``ticks``) and which offer holds it (the lowest id at that level)."""

    ticks: int
    offer_id: int


@dataclass(frozen=True, slots=True)
class OfferFacts:
    """What stage 1–3 judge an offer by at the step's instant: the mask its
    index row holds then, and its deployment's context limit."""

    mask: int
    context_limit: int | None


NO_FACTS = OfferFacts(0, None)
"""An offer with no index row: no attribute (a constrained ``what``
excludes it — fails closed), no declared limit."""


def in_view(row: AskRow, compiled: CompiledRoutingPolicy, facts: OfferFacts) -> bool:
    """Whether ``what`` (compiled) keeps ``row``: its mask, its provider, its
    context limit — the routing stages' own methods."""
    return (
        compiled.mask_exclusion(facts.mask) is None
        and compiled.provider_exclusion(
            row.provider_id, row.offer_id, row.deployment_id
        )
        is None
        and compiled.context_exclusion(facts.context_limit, 0) is None
    )


def best_of(rows: BookRows, offers: Collection[int], metric: str) -> Best | None:
    """The best ask of ``metric`` among ``offers`` of ``rows``."""
    found: Best | None = None
    for offer_id in offers:
        row = rows.asks.get(offer_id)
        if row is None:
            continue
        ask = row.price(metric)
        if ask is None:
            continue
        if found is None or (ask.ticks, offer_id) < (found.ticks, found.offer_id):
            found = Best(ask.ticks, offer_id)
    return found


def _holds(kind: WhenKind, line: int, best: Best | None) -> bool:
    if best is None:
        return False
    return best.ticks <= line if kind is WhenKind.BELOW else best.ticks >= line


def holds_of(
    clause: WhenClause,
    metric: str,
    best: Best | None,
    view: BidView | None,
    band_ticks: int,
) -> bool:
    """Whether ``clause`` holds of the book as judged: the best ask ``best``
    (of ``metric``, among the watch's offers) and, for a bid clause, the bid
    side ``view`` as its organization may see it. A watch fires when this
    turns true — against what it held when last judged (``WatchState.holds``),
    never against a recomputed "before" (module docstring). ``ask_moved`` is
    not a state (:func:`moved_past`)."""
    kind = clause.kind
    if kind is WhenKind.BELOW or kind is WhenKind.ABOVE:
        return _holds(kind, clause.ticks, best)
    if is_bid_clause(kind):
        return view is not None and bid_holds(clause, metric, best, view, band_ticks)
    raise ValueError(f"a {clause.kind.value} clause is not a state")


def moved_past(clause: WhenClause, new: Best | None, ref: int | None) -> bool:
    """Whether an ``ask_moved`` clause fires: the best ask ``new`` is
    ``bps`` or more off ``ref`` (the ask last notified), or one of them is
    missing and the other is not."""
    if clause.kind is not WhenKind.MOVED:
        raise ValueError(f"a {clause.kind.value} clause is not a move")
    if new is None or ref is None:
        return (new is None) != (ref is None)
    return abs(new.ticks - ref) * BPS >= clause.bps * ref and new.ticks != ref


# ── The job's side ───────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Group:
    """Watches sharing an organization, a ``what`` and a metric."""

    org_id: int
    metric: str
    what_key: str
    what: ProviderPolicyBody
    watches: list[MarketWatch] = field(default_factory=list)
    clauses: dict[int, WhenClause] = field(default_factory=dict)
    bid_clauses: bool = False


@dataclass(frozen=True, slots=True)
class WatchRun:
    """What one step's judgement of an instrument's watches did: notices
    sent, held by an interval, and the earliest instant a held one is due
    (the book's clock wakes the instrument then)."""

    sent: int = 0
    held: int = 0
    wake_at: datetime | None = None


NO_RUN = WatchRun()


def _what_key(watch: MarketWatch) -> str:
    return injective_join(sorted(f"{k}={v}" for k, v in watch.what_body.items()))


def _grouped(
    watches: Sequence[MarketWatch], tick: Decimal
) -> tuple[list[_Group], list[MarketWatch]]:
    """``watches`` in their groups, each clause parsed once — and the
    watches whose stored terms no longer parse (ended by the caller)."""
    groups: dict[tuple[int, str, str], _Group] = {}
    unresolved: list[MarketWatch] = []
    for watch in watches:
        if OWN_ORDER_KEY in watch.when_body:
            # Forwarded as its organization's bids move (forward_own_order);
            # nothing about the asks moves it.
            continue
        what_key = _what_key(watch)
        key = (watch.org_id, watch.metric, what_key)
        group = groups.get(key)
        try:
            clause = parse_when(watch.when_body, tick)
            if group is None:
                group = groups[key] = _Group(
                    watch.org_id, watch.metric, what_key, parse_what(watch.what_body)
                )
        except WatchRefused, RoutingPolicyRefused:
            unresolved.append(watch)
            continue
        group.watches.append(watch)
        group.clauses[watch.id] = clause
        group.bid_clauses = group.bid_clauses or is_bid_clause(clause.kind)
    return list(groups.values()), unresolved


def moved_metrics(old: BookRows, new: BookRows) -> frozenset[str]:
    """Every metric an ask row that changed from ``old`` to ``new`` prices
    (before or after) — the only metrics whose best ask can have moved with
    the rows."""
    metrics: set[str] = set()
    for offer_id in old.asks.keys() | new.asks.keys():
        before = old.asks.get(offer_id)
        after = new.asks.get(offer_id)
        if before == after:
            continue
        for row in (before, after):
            if row is not None:
                metrics.update(ask.metric for ask in row.prices)
    return frozenset(metrics)


async def _facts(
    offers: Collection[int], at: datetime, db: Database
) -> dict[int, OfferFacts]:
    if not offers:
        return {}
    rows = await OfferIndex.objects.using(db).filter(offer_id__in=sorted(offers)).all()
    return {r.offer_id: OfferFacts(row_mask(r, at), r.context_limit) for r in rows}


def _covered(
    rows: BookRows,
    shown: Collection[int],
    compiled: CompiledRoutingPolicy,
    facts: Mapping[int, OfferFacts],
) -> list[int]:
    """Which offers of ``shown`` (those the organization may be shown)
    ``compiled`` keeps."""
    return [o for o in shown if in_view(rows.asks[o], compiled, facts.get(o, NO_FACTS))]


async def _flip(watch_ids: Sequence[int], holds: bool, db: Database) -> list[int]:
    """Set ``holds`` on those of ``watch_ids`` that held otherwise; the ones
    it changed — for ``holds=True``, exactly the watches that fire."""
    if not watch_ids:
        return []
    changed = await (
        authority_objects(WatchState, _THIS)
        .using(db)
        .filter(watch_id__in=sorted(watch_ids), holds=not holds)
        .update(holds=holds, returning=["watch_id"])
    )
    return [int(str(row["watch_id"])) for row in changed]


async def judge_watches(
    info: InstrumentInfo,
    old: BookRows,
    new: BookRows,
    seq: int,
    at: datetime,
    db: Database,
    *,
    ask_seq: int,
    ledger: NoticeLedger,
    asks_moved: bool,
    new_bids: BidBands = NO_BANDS,
    bids_moved: bool = False,
) -> WatchRun:
    """Judge ``info``'s live watches on the step that moved its book from
    ``old`` to ``new`` (standing at ``seq``, at ``at``), in the step's
    transaction under the instrument's lock: fire what turned to hold or
    moved, send what may be sent, hold the rest, and send what was held and
    is now due (module docstring). ``asks_moved``: whether any ask row
    changed; ``bids_moved``: whether the bid depth was recomputed at this
    step (its cadence) to ``new_bids`` — when neither moved, only held
    notices can be due.

    A group is judged when its metric is priced by a row that changed, its
    bid clauses' depth was recomputed, or one of its watches is due: its
    best ask computed once, over the offers its organization may be shown
    (read once per organization) that its ``what`` (compiled once per step
    for every group sharing it) keeps."""
    pending = (
        await WatchState.objects.using(db)
        .filter(instrument_id=info.id, pending=True)
        .all()
    )
    due = {
        s.watch_id
        for s in pending
        if s.next_allowed_at is None or s.next_allowed_at <= at
    }
    if not asks_moved and not bids_moved and not due:
        return WatchRun(
            wake_at=min(
                (s.next_allowed_at for s in pending if s.next_allowed_at is not None),
                default=None,
            )
        )
    watches = (
        await MarketWatch.objects.using(db)
        .filter(instrument_id=info.id, ended_at__isnull=True)
        .order_by("id")
        .all()
    )
    if not watches:
        return NO_RUN
    groups, unresolved = _grouped(watches, info.tick)
    metrics = moved_metrics(old, new) if asks_moved else frozenset()
    wanted = [
        g
        for g in groups
        if g.metric in metrics
        or (bids_moved and g.bid_clauses)
        or any(w.id in due for w in g.watches)
    ]
    now_best: dict[int, Best | None] = {}
    now_view: dict[int, BidView] = {}
    clause_of: dict[int, WhenClause] = {}
    now_holds: dict[int, bool] = {}
    moved_ids: list[int] = []
    if wanted:
        facts = await _facts(new.asks, at, db)
        try:
            compiled = await compile_whats(
                {g.what_key: g.what for g in wanted},
                union_mask(f.mask for f in facts.values()),
                db,
            )
        except MaskBeyondRegistry:
            # The index and the registry disagree: nothing about the watches
            # can be judged, and it is not the watches' fault. The step goes
            # on; held notices stay held (their wake stands); the doctor's
            # index_mask_beyond_registry names the rows.
            WATCH_JUDGING_SKIPPED.inc_tuple(("mask_beyond_registry",))
            return WatchRun(
                wake_at=min(
                    (
                        s.next_allowed_at
                        for s in pending
                        if s.next_allowed_at is not None
                    ),
                    default=None,
                )
            )
        k = KAnonymity.from_settings()
        shown: dict[int, frozenset[int]] = {}
        views: dict[int, BidView] = {}
        for group in wanted:
            policy = compiled[group.what_key]
            if isinstance(policy, RoutingPolicyRefused):
                unresolved.extend(group.watches)
                continue
            org_id = group.org_id
            if org_id not in shown:
                shown[org_id] = await disclosed_offers(
                    new, org_id, await viewer_provider_id(org_id, db), db
                )
            best = best_of(
                new, _covered(new, shown[org_id], policy, facts), group.metric
            )
            WATCH_GROUPS_JUDGED.inc()
            view: BidView | None = None
            if group.bid_clauses:
                view = views.get(org_id)
                if view is None:
                    view = views[org_id] = bid_view(
                        new_bids, info.band_ticks, org_id, k
                    )
            for w in group.watches:
                clause = clause_of[w.id] = group.clauses[w.id]
                now_best[w.id] = best
                if clause.kind is WhenKind.MOVED:
                    moved_ids.append(w.id)
                    continue
                if is_bid_clause(clause.kind) and view is not None:
                    now_view[w.id] = view
                now_holds[w.id] = holds_of(
                    clause, group.metric, best, view, info.band_ticks
                )
    for watch in unresolved:
        await _end_by_platform(watch, TERMS_UNRESOLVABLE, at, db)
    gone = {w.id for w in unresolved}
    judged = [w for w in now_holds if w not in gone]
    # What each judged watch holds now against what it held when last
    # judged: two statements, whatever the count — the first returns the
    # watches that turned to hold, which are the hits.
    hits = set(await _flip([w for w in judged if now_holds[w]], True, db))
    await _flip([w for w in judged if not now_holds[w]], False, db)
    states = (
        {
            s.watch_id: s
            for s in await WatchState.objects.using(db)
            .filter(watch_id__in=sorted({*hits, *moved_ids, *due} - gone))
            .all()
        }
        if hits or moved_ids or due
        else {}
    )
    for watch_id in moved_ids:
        state = states.get(watch_id)
        if state is not None and moved_past(
            clause_of[watch_id], now_best[watch_id], state.ref_ticks
        ):
            hits.add(watch_id)
    WATCH_HITS.inc(len(hits))
    by_id = {w.id: w for w in watches if w.id not in gone}
    sent = held = 0
    newly_held: list[int] = []
    sent_states: list[WatchState] = []
    waking: dict[int, datetime | None] = {
        s.watch_id: s.next_allowed_at for s in pending if s.watch_id not in gone
    }
    # The backstop of the lifecycle signals: a watch about to be notified
    # whose principal may no longer stand behind it is ended instead — asked
    # of the hits only, so a quiet book asks nothing.
    notified = sorted((hits | due) & clause_of.keys())
    standings = await principal_standing(
        {principal_of(by_id[w]) for w in notified if w in by_id},
        at,
        db,
        buying=False,
    )
    for watch_id in notified:
        state = states.get(watch_id)
        watch = by_id.get(watch_id)
        if state is None or watch is None:
            continue
        reason = standings.reasons.get(principal_of(watch))
        if reason is not None:
            await _end_by_platform(watch, reason, at, db)
            waking.pop(watch_id, None)
            continue
        best = now_best.get(watch_id)
        if state.next_allowed_at is not None and at < state.next_allowed_at:
            if not state.pending:
                newly_held.append(watch_id)
                waking[watch_id] = state.next_allowed_at
                WATCH_NOTICES.inc_tuple((watch.channel.value, "held"))
                held += 1
            continue
        notices = state.notices + 1
        deliver(
            watch,
            notice_of(
                info,
                watch,
                clause_of[watch_id],
                new,
                best,
                ask_seq,
                notices,
                # A held notice fired when it was held; it is sent now.
                watch_id in hits or state.pending,
                now_holds.get(watch_id),
                at,
                now_view.get(watch_id),
            ),
            seq,
            notices,
            ledger,
        )
        state.pending = False
        state.notices = notices
        state.last_book_seq = seq
        state.last_at = at
        state.next_allowed_at = at + timedelta(seconds=watch.min_interval_seconds)
        state.ref_ticks = None if best is None else best.ticks
        state.ref_offer_id = None if best is None else best.offer_id
        state.ref_provider = "" if best is None else new.asks[best.offer_id].provider
        sent_states.append(state)
        waking.pop(watch_id, None)
        if watch.channel is WatchChannel.WEBHOOK:
            # An sse notice is counted when the ledger keeps it (its budget).
            WATCH_NOTICES.inc_tuple((watch.channel.value, "sent"))
        sent += 1
    # Every state this step changed, in two statements whatever the count.
    writes = authority_objects(WatchState, _THIS).using(db)
    if newly_held:
        await writes.filter(watch_id__in=sorted(newly_held)).update(pending=True)
    if sent_states:
        await writes.bulk_update(sent_states, SENT_STATE_FIELDS)
    # The earliest held notice still waiting — known without a read: what
    # was pending, less what was sent or ended, plus what was held now.
    return WatchRun(
        sent,
        held,
        min((w for w in waking.values() if w is not None), default=None),
    )


async def _update_state(
    watch_id: int,
    db: Database,
    **changes: bool | int | str | datetime | None,
) -> None:
    await (
        authority_objects(WatchState, _THIS)
        .using(db)
        .filter(watch_id=watch_id)
        .update(**changes)
    )


SENT_STATE_FIELDS = [
    "pending",
    "notices",
    "last_book_seq",
    "last_at",
    "next_allowed_at",
    "ref_ticks",
    "ref_offer_id",
    "ref_provider",
]
"""What a sent notice moves in its watch's state (one ``bulk_update`` per
step)."""


def notice_event_id(uid: str, watch_seq: int) -> str:
    """The one event id a watch notice is emitted under: once per notice of
    the watch (its ``watch_seq``), whatever retries — never the book's seq,
    which two notices of one watch can share."""
    return f"watch:{uid}:{watch_seq}"


WATCH_STREAM_CHANNEL = "mkt_watch_notices"
"""The PostgreSQL channel a stream notice notifies at COMMIT (payload: the
organization's id) — the wake of its streams in every process; the ledger
(:class:`~services.marketplace.models.WatchNotice`) is what they read."""


@dataclass(slots=True)
class NoticeLedger:
    """The stream notices one transaction writes, held until its last step
    (:meth:`write`) — every path that notifies (the book's step, a bid verb)
    makes one, hands it to what may deliver, and writes it just before
    COMMIT.

    Written there, not per notice, because a notice's ``position`` is its
    organization's next (:class:`~services.marketplace.models.WatchLedgerHead`,
    advanced with its row lock held to COMMIT, so positions follow commit
    order): taking the heads one per notice, in whatever order the watches
    fire, would let two steps under different instruments take two
    organizations' heads in opposite orders and deadlock. :meth:`write` takes
    them in ascending organization order, once each, as the transaction's
    last lock but the book's market-wide counter — and inserts the notices
    in one statement."""

    notices: list[WatchNotice] = field(default_factory=list)
    webhooks: list[WebhookEvent] = field(default_factory=list)
    own_orders: dict[tuple[int, int], list[MarketWatch]] = field(default_factory=dict)

    async def own_order_watches(
        self, instrument_id: int, org_id: int, db: Database
    ) -> list[MarketWatch]:
        """``org_id``'s live ``sse`` own-order watches on ``instrument_id`` —
        read once per transaction, however many of its bids move."""
        key = (instrument_id, org_id)
        found = self.own_orders.get(key)
        if found is None:
            found = self.own_orders[key] = [
                w
                for w in await MarketWatch.objects.using(db)
                .filter(
                    org_id=org_id, instrument_id=instrument_id, ended_at__isnull=True
                )
                .all()
                if OWN_ORDER_KEY in w.when_body and w.channel is WatchChannel.SSE
            ]
        return found

    def add(
        self,
        watch: MarketWatch,
        event: str,
        payload: dict[str, JSONValue],
        seq: int,
    ) -> None:
        self.notices.append(
            WatchNotice(
                org_id=watch.org_id,
                position=0,
                watch_id=watch.id,
                instrument_id=watch.instrument_id,
                book_seq=seq,
                event=event,
                payload={"watch": watch.uid, **payload},
            )
        )

    def add_webhook(self, event: WebhookEvent) -> None:
        """Hold one webhook notice — sent with the rest in one
        :func:`~hyperdjango.webhooks.emit_many` when the ledger is written."""
        self.webhooks.append(event)

    async def write(self, db: Database, at: datetime) -> int:
        """Give the held notices their positions, insert them and NOTIFY
        each organization's streams (delivered at COMMIT) — in ``db``'s
        transaction, at ``at`` (the step's instant). How many it wrote.

        At most :data:`WATCH_NOTICES_PER_MINUTE` of an organization's notices
        are written in one minute; past it the rest of that minute's are
        not, and the first write past it adds ONE ``backlog`` notice in
        their place (:data:`STREAM_BACKLOG` — the client re-reads its
        watches' state). An organization's ledger grows by at most the
        budget and one a minute, whatever its watches do."""
        if self.webhooks:
            held, self.webhooks = self.webhooks, []
            await emit_many(held, db=db)
        if not self.notices:
            return 0
        minute = utc_truncate(at, TruncUnit.MINUTE)
        budget = int(get_setting(WATCH_NOTICES_PER_MINUTE))
        by_org: dict[int, list[WatchNotice]] = {}
        for notice in self.notices:
            by_org.setdefault(notice.org_id, []).append(notice)
        heads = await _lock_heads(sorted(by_org), db)
        written: list[WatchNotice] = []
        for org_id in sorted(by_org):
            written.extend(
                _admit_notices(heads[org_id], by_org[org_id], minute, budget)
            )
        await (
            authority_objects(WatchLedgerHead, _THIS)
            .using(db)
            .bulk_update(list(heads.values()), HEAD_FIELDS)
        )
        self.notices = []
        if not written:
            return 0
        await authority_objects(WatchNotice, _THIS).using(db).bulk_create(written)
        await db.execute(
            "SELECT pg_notify($1, org) FROM unnest($2::text[]) AS org",
            WATCH_STREAM_CHANNEL,
            [str(org_id) for org_id in sorted({n.org_id for n in written})],
        )
        return len(written)


async def ledger_head(org_id: int, db: Database) -> int:
    """The last position ``org_id``'s stream ledger gave out and committed
    (0: none) — every notice at or below it is committed, so a stream
    starting here misses nothing after it. Never swept."""
    head = await WatchLedgerHead.objects.using(db).filter(org_id=org_id).first()
    return 0 if head is None else head.position


async def flooded_orgs(since: datetime, db: Database) -> int:
    """How many organizations had stream notices dropped for their minute's
    budget at or after ``since`` (what the doctor reads)."""
    return await WatchLedgerHead.objects.using(db).filter(flooded_at__gte=since).count()


HEAD_FIELDS = ["position", "window_at", "window_count", "flooded_at"]
"""What a ledger write moves on each organization's head (one
``bulk_update`` per write)."""


async def _lock_heads(org_ids: list[int], db: Database) -> dict[int, WatchLedgerHead]:
    """The heads of ``org_ids`` (ascending), each row locked to the end of
    ``db``'s transaction — so positions follow commit order. One locking
    read in organization order; only an organization's first notice adds
    its head (inserted, then locked): a transaction reaches that only after
    it holds every existing head it needs, so no two writers wait on each
    other in a cycle."""
    heads = authority_objects(WatchLedgerHead, _THIS).using(db)
    found = {
        h.org_id: h
        for h in await heads.filter(org_id__in=org_ids)
        .order_by("org_id")
        .select_for_update()
        .all()
    }
    missing = [o for o in org_ids if o not in found]
    if missing:
        # A concurrent first writer's row wins the insert (this one waits for
        # it, then skips), and the lock then queues on it.
        await heads.bulk_create(
            [WatchLedgerHead(org_id=o) for o in missing], ignore_conflicts=True
        )
        for h in (
            await heads.filter(org_id__in=missing)
            .order_by("org_id")
            .select_for_update()
            .all()
        ):
            found[h.org_id] = h
    lost = [o for o in org_ids if o not in found]
    if lost:
        raise LookupError(f"watch ledger heads {lost} vanished under their lock")
    return found


def _admit_notices(
    head: WatchLedgerHead,
    held: list[WatchNotice],
    minute: datetime,
    budget: int,
) -> list[WatchNotice]:
    """``held`` (one organization's notices) as its ledger takes them, at
    ``head`` (locked by :func:`_lock_heads`, moved here and written by the
    caller): the minute's budget applied (:meth:`NoticeLedger.write`), each
    kept notice given the next position. The notices to insert."""
    # Steps of different instruments commit in their own order, each at the
    # instant its own book lock was granted: a step whose minute is already
    # behind the head's counts into the head's window, never back into an
    # older one (which would reset the count and give out a second budget).
    if head.window_at is not None and minute < head.window_at:
        minute = head.window_at
    used = head.window_count if head.window_at == minute else 0
    kept = held[: max(0, budget - used)]
    dropped = held[len(kept) :]
    marked = bool(dropped) and used <= budget
    if dropped:
        WATCH_NOTICES.inc_tuple((WatchChannel.SSE.value, "dropped"), len(dropped))
        if marked:
            # The first write past the budget this minute: one marker.
            first = dropped[0]
            kept.append(
                WatchNotice(
                    org_id=head.org_id,
                    position=0,
                    watch_id=first.watch_id,
                    instrument_id=first.instrument_id,
                    book_seq=first.book_seq,
                    event=STREAM_BACKLOG,
                    payload={
                        "window": minute.isoformat(),
                        "budget": budget,
                        "resync": True,
                    },
                )
            )
    for n, notice in enumerate(kept, head.position + 1):
        notice.position = n
    delivered = len(kept) - (1 if marked else 0)
    if delivered:
        WATCH_NOTICES.inc_tuple((WatchChannel.SSE.value, "sent"), delivered)
    head.position += len(kept)
    head.window_at = minute
    head.window_count = used + len(held) + (1 if marked else 0)
    if dropped:
        head.flooded_at = minute
    return kept


def deliver(
    watch: MarketWatch,
    payload: dict[str, JSONValue],
    book_seq: int,
    watch_seq: int,
    ledger: NoticeLedger,
) -> None:
    """Hold ``watch``'s ``watch_seq``-th notice (``book.watch``, the book at
    ``book_seq``) in ``ledger`` for its channel — a webhook through the
    platform outbox (idempotent by ``watch:<uid>:<watch_seq>``), or a row of
    the organization's stream ledger with a ``NOTIFY`` PostgreSQL delivers
    only at COMMIT. Both are written when the transaction writes the ledger
    (:meth:`NoticeLedger.write`): a stream is never woken for a notice it
    cannot yet read, and a rolled-back step announces nothing."""
    if watch.channel is WatchChannel.WEBHOOK:
        ledger.add_webhook(
            WebhookEvent(
                org_owner(watch.org_id),
                BOOK_WATCH,
                payload,
                notice_event_id(watch.uid, watch_seq),
            )
        )
        return
    ledger.add(watch, BOOK_WATCH, payload, book_seq)


async def forward_own_order(
    instrument_id: int,
    org_id: int,
    notice: dict[str, JSONValue],
    seq: int,
    db: Database,
    ledger: NoticeLedger,
) -> int:
    """Forward one own-order notice of ``org_id`` on ``instrument_id`` (the
    book's bid event at ``seq``) to the organization's live ``own_order``
    watches there, in the step's transaction — on their streams only (an
    ``own_order`` watch is ``sse``: the organization's webhooks carry
    ``book.own_order`` already). How many it went to."""
    watches = await ledger.own_order_watches(instrument_id, org_id, db)
    for watch in watches:
        ledger.add(watch, BOOK_OWN_ORDER, notice, seq)
    return len(watches)


def notice_of(
    info: InstrumentInfo,
    watch: MarketWatch,
    clause: WhenClause,
    rows: BookRows,
    best: Best | None,
    seq: int,
    notices: int,
    fired_now: bool,
    holds_now: bool | None,
    at: datetime,
    view: BidView | None = None,
) -> dict[str, JSONValue]:
    """A watch notice: the watch's judged state as the book at ``seq``
    leaves it (module docstring) — naming only an offer the organization
    may be shown (the group's offers are disclosure-filtered), and for a bid
    clause the bid side exactly as the organization's own depth read shows
    it (``view``: the best published band, and the published depth from the
    clause's price)."""
    bids: dict[str, JSONValue] | None = None
    if is_bid_clause(clause.kind) and view is not None:
        low = view.best_low(clause.bid_kind, watch.metric)
        bids = {
            "kind": clause.bid_kind.value,
            "best_band": None
            if low is None
            else {
                "from": format(price_of(low, info.tick), "f"),
                "below": format(price_of(low + info.band_ticks, info.tick), "f"),
            },
        }
        if clause.kind is WhenKind.DEPTH:
            bids["depth"] = view.depth_from(clause.bid_kind, watch.metric, clause.ticks)
    shown: dict[str, JSONValue] | None = None
    if best is not None:
        row = rows.asks[best.offer_id]
        ask = row.price(watch.metric)
        shown = {
            "offer_id": row.offer_id,
            "listing_id": row.listing_id,
            "provider": row.provider,
            "ticks": best.ticks,
            "price": format(price_of(best.ticks, info.tick), "f"),
            "amount": None if ask is None else format(ask.amount, "f"),
            "per": None if ask is None else format(ask.per, "f"),
            "unit": None if ask is None else ask.unit,
        }
    return {
        "watch": watch.uid,
        "instrument": info.to_json(),
        "ask_seq": seq,
        "watch_seq": notices,
        "metric": watch.metric,
        "when": clause.to_json(info.tick),
        "fired": fired_now,
        "holds": holds_now,
        "best": shown,
        "bids": bids,
        "at": at.isoformat(),
    }


# ── Verbs ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class WatchSpec:
    """A watch as its organization states it (module docstring)."""

    instrument_id: int
    metric: str
    when: JSONValue
    what: ProviderPolicyBody = field(default_factory=ProviderPolicyBody)
    min_interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    channel: WatchChannel = WatchChannel.WEBHOOK


def principal_of(watch: MarketWatch) -> Principal:
    return Principal(watch.org_id, watch.user_id, watch.key_id)


async def _end_by_platform(
    watch: MarketWatch, reason: str, at: datetime, db: Database
) -> bool:
    """End ``watch`` because its principal may no longer stand behind it,
    or its terms no longer resolve (:data:`TERMS_UNRESOLVABLE`) — the
    platform the actor, the reason named. Whether it was live."""
    ended = (
        await authority_objects(MarketWatch, _THIS)
        .using(db)
        .filter(id=watch.id, ended_at__isnull=True)
        .update(ended_at=at, ended_by=f"platform:{reason}")
    )
    await _update_state(watch.id, db, pending=False)
    if ended:
        WATCHES_ENDED.inc_tuple((reason,))
    return bool(ended)


ENDED_BY_MAX = 100
"""The longest a watch's ``ended_by`` is (its column's bound)."""
OPERATOR_ENDED = "operator"
"""The reason label of watches the operator ended (the operator's own
reason is on its suspension's ledger row)."""


async def end_org_watches(
    org_id: int,
    db: Database,
    *,
    actor: str,
    audit: Callable[[int, int], Awaitable[None]],
) -> int:
    """End every live watch of ``org_id`` (the operator's verb: ``actor`` is
    ``operator:<id>``), one transaction per instrument, ascending, each under
    its lock, ``audit`` recording each instrument's share (its id, how many
    ended there) in that transaction. How many ended."""
    live = (
        await MarketWatch.objects.using(db)
        .filter(org_id=org_id, ended_at__isnull=True)
        .order_by("instrument_id", "id")
        .all()
    )
    by_instrument: dict[int, list[MarketWatch]] = {}
    for watch in live:
        by_instrument.setdefault(watch.instrument_id, []).append(watch)
    ended = 0
    for instrument_id in sorted(by_instrument):
        async with db.transaction():
            at = await locked_key(db, BOOK_NS, instrument_id)
            here = 0
            for watch in by_instrument[instrument_id]:
                done = (
                    await authority_objects(MarketWatch, _THIS)
                    .using(db)
                    .filter(id=watch.id, ended_at__isnull=True)
                    .update(ended_at=at, ended_by=actor[:ENDED_BY_MAX])
                )
                await _update_state(watch.id, db, pending=False)
                if done:
                    WATCHES_ENDED.inc_tuple((OPERATOR_ENDED,))
                    here += 1
            if here:
                await audit(instrument_id, here)
            ended += here
    return ended


async def settle_watches(org_id: int, db: Database) -> int:
    """End every live watch of ``org_id`` whose principal may no longer
    stand behind it — the one rule bids are held to
    (:func:`~services.marketplace.book_terms.principal_standing`), less the
    buying permission (a watch is a read). How many ended."""
    live = (
        await MarketWatch.objects.using(db)
        .filter(org_id=org_id, ended_at__isnull=True)
        .all()
    )
    if not live:
        return 0
    now = await db.query_val("SELECT clock_timestamp()")
    found = await principal_standing(
        {principal_of(w) for w in live}, now, db, buying=False
    )
    ended = 0
    for watch in live:
        reason = found.reasons.get(principal_of(watch))
        if reason is not None:
            async with db.transaction():
                at = await locked_key(db, BOOK_NS, watch.instrument_id)
                ended += await _end_by_platform(watch, reason, at, db)
    return ended


async def _settle_on_key_revoked(sender: int, **kwargs) -> None:
    """A key of the organization stopped working."""
    await settle_watches(sender, get_db())


async def _settle_on_membership(sender: int, **kwargs) -> None:
    """A membership was removed or suspended."""
    await settle_watches(sender, get_db())


async def _settle_on_org(sender: int, **kwargs) -> None:
    """The organization's own state changed (taken out of service, …)."""
    await settle_watches(sender, get_db())


def install_watch_signals() -> None:
    """Connect the organization lifecycle signals to :func:`settle_watches`
    (after commit, in the process that made the change; the book step asks
    the same question of every watch it is about to notify, as the
    backstop)."""
    api_key_revoked.connect(
        _settle_on_key_revoked, dispatch_uid="marketplace.book_watch"
    )
    membership_changed.connect(
        _settle_on_membership, dispatch_uid="marketplace.book_watch"
    )
    org_changed.connect(_settle_on_org, dispatch_uid="marketplace.book_watch")


async def _metric_of(instrument: Instrument, metric: str, db: Database) -> str:
    if instrument.kind is InstrumentClass.CAPACITY:
        if metric != SEAT_HOURS_METRIC:
            raise _refuse("metric", f"a capacity book prices {SEAT_HOURS_METRIC} only")
        return metric
    if not await MetricDefinition.objects.using(db).filter(code=metric).exists():
        raise _refuse("metric", f"not a metric the marketplace knows: {metric}")
    return metric


async def open_watch(
    spec: WatchSpec, principal: Principal, db: Database
) -> tuple[MarketWatch, WatchState]:
    """Place a watch (module docstring): its terms checked, the limits and
    its baseline read under the instrument's lock — the book as it stands is
    the state it never fires for."""
    if not MIN_INTERVAL_SECONDS <= spec.min_interval_seconds <= MAX_INTERVAL_SECONDS:
        raise _refuse(
            "min_interval_seconds",
            f"an integer in {MIN_INTERVAL_SECONDS}..{MAX_INTERVAL_SECONDS}",
        )
    instrument = (
        await Instrument.objects.using(db).filter(id=spec.instrument_id).first()
    )
    if instrument is None:
        raise WatchNotFound(f"instrument {spec.instrument_id} does not exist")
    metric = await _metric_of(instrument, spec.metric, db)
    clause = parse_when(spec.when, instrument.tick)
    if clause.kind is WhenKind.OWN_ORDER and spec.channel is WatchChannel.WEBHOOK:
        raise _refuse(
            "when.own_order",
            "own orders reach webhooks as book.own_order already; watch them on "
            "the sse channel",
        )
    # Refused by name before the lock; compiled again inside, against the
    # registry the index masks it judges need.
    await compile_what(spec.what, db)
    what_body = spec.what.to_json()
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, instrument.id)
        # The organization's limit counts watches on every instrument: two
        # placements on two instruments hold different book locks, so the
        # count is taken under the organization's own (after the book's —
        # nothing takes them the other way round).
        await locked_key(db, WATCH_ORG_NS, principal.org_id)
        await require_not_suspended(
            principal.org_id, BookSuspensionScope.WATCHES, at, db
        )
        per_org = int(get_setting(WATCHES_PER_ORG))
        if (
            await MarketWatch.objects.using(db)
            .filter(org_id=principal.org_id, ended_at__isnull=True)
            .count()
            >= per_org
        ):
            raise WatchConflict(
                f"watches: at most {per_org} live per organization",
                {"watch": ["watches_per_org"]},
            )
        per_instrument = int(get_setting(WATCHES_PER_INSTRUMENT))
        if (
            await MarketWatch.objects.using(db)
            .filter(instrument_id=instrument.id, ended_at__isnull=True)
            .count()
            >= per_instrument
        ):
            raise WatchConflict(
                f"watches: at most {per_instrument} live on one instrument",
                {"watch": ["watches_per_instrument"]},
            )
        snapshot = (
            await BookSnapshot.objects.using(db)
            .filter(instrument_id=instrument.id)
            .first()
        )
        rows = EMPTY_ROWS if snapshot is None else BookRows.from_json(snapshot.rows)
        facts = await _facts(rows.asks, at, db)
        compiled = await compile_what(
            spec.what, db, covering=union_mask(f.mask for f in facts.values())
        )
        shown = await disclosed_offers(
            rows,
            principal.org_id,
            await viewer_provider_id(principal.org_id, db),
            db,
        )
        best = best_of(rows, _covered(rows, shown, compiled, facts), metric)
        # What the watch holds of the book as it stands — the state it never
        # fires for; it fires when that turns to hold.
        holds = (
            False
            if clause.kind is WhenKind.MOVED or clause.kind is WhenKind.OWN_ORDER
            else holds_of(
                clause,
                metric,
                best,
                bid_view(
                    NO_BANDS
                    if snapshot is None
                    else BidBands.from_json(snapshot.bands),
                    instrument.band_ticks,
                    principal.org_id,
                    KAnonymity.from_settings(),
                ),
                instrument.band_ticks,
            )
        )
        (watch,) = await (
            authority_objects(MarketWatch, _THIS)
            .using(db)
            .bulk_create(
                [
                    MarketWatch(
                        uid=WATCH_UID_PREFIX + token_hex(12),
                        org_id=principal.org_id,
                        user_id=principal.user_id,
                        key_id=principal.key_id,
                        instrument_id=instrument.id,
                        metric=metric,
                        what_body=what_body,
                        when_body=clause.to_json(instrument.tick),
                        channel=spec.channel,
                        min_interval_seconds=spec.min_interval_seconds,
                    )
                ]
            )
        )
        (state,) = await (
            authority_objects(WatchState, _THIS)
            .using(db)
            .bulk_create(
                [
                    WatchState(
                        watch_id=watch.id,
                        org_id=watch.org_id,
                        instrument_id=instrument.id,
                        ref_ticks=None if best is None else best.ticks,
                        ref_offer_id=None if best is None else best.offer_id,
                        ref_provider=""
                        if best is None
                        else rows.asks[best.offer_id].provider,
                        holds=holds,
                        last_book_seq=0 if snapshot is None else snapshot.seq,
                    )
                ]
            )
        )
    return watch, state


async def watch_of(org_id: int, uid: str, db: Database) -> MarketWatch:
    """``org_id``'s watch ``uid`` — 404 for another organization's."""
    watch = await MarketWatch.objects.using(db).filter(uid=uid, org_id=org_id).first()
    if watch is None:
        raise WatchNotFound(f"watch {uid} does not exist")
    return watch


async def watches_of(org_id: int, db: Database) -> list[MarketWatch]:
    """``org_id``'s watches, newest first (live and ended)."""
    return (
        await MarketWatch.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(WATCHES_PAGE)
        .all()
    )


async def end_watch(org_id: int, uid: str, db: Database, *, actor: str) -> MarketWatch:
    """End ``org_id``'s watch ``uid`` under its instrument's lock (a step
    in flight sees it live or ended, never half): no notice after this
    commits, and a held one is dropped. Ending an ended watch is 409."""
    watch = await watch_of(org_id, uid, db)
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, watch.instrument_id)
        ended = (
            await authority_objects(MarketWatch, _THIS)
            .using(db)
            .filter(id=watch.id, ended_at__isnull=True)
            .update(ended_at=at, ended_by=actor)
        )
        if not ended:
            raise WatchConflict(f"watch {uid} has already ended", {"watch": ["ended"]})
        await _update_state(watch.id, db, pending=False)
    return await watch_of(org_id, uid, db)


async def watches_json(
    watches: Sequence[MarketWatch], db: Database
) -> list[dict[str, JSONValue]]:
    """``watches`` as their organization reads them, in order — their states
    and their instruments' grids read once for all of them."""
    if not watches:
        return []
    states = {
        s.watch_id: s
        for s in await WatchState.objects.using(db)
        .filter(watch_id__in=sorted({w.id for w in watches}))
        .all()
    }
    ticks = {
        i.id: i.tick
        for i in await Instrument.objects.using(db)
        .filter(id__in=sorted({w.instrument_id for w in watches}))
        .all()
    }
    return [
        watch_json(w, states.get(w.id), ticks.get(w.instrument_id, Decimal(0)))
        for w in watches
    ]


def watch_json(
    watch: MarketWatch, state: WatchState | None, tick: Decimal
) -> dict[str, JSONValue]:
    """A watch as its organization reads it (``tick``: its instrument's
    grid). The best ask names the provider as it was when the watch last
    judged it (placement or its last notice) — disclosed to the organization
    then; nothing is re-read or re-disclosed here."""
    return {
        "uid": watch.uid,
        "instrument": watch.instrument_id,
        "metric": watch.metric,
        "what": watch.what_body,
        "when": watch.when_body,
        "channel": watch.channel.value,
        "min_interval_seconds": watch.min_interval_seconds,
        "created_at": watch.created_at.isoformat(),
        "ended_at": None if watch.ended_at is None else watch.ended_at.isoformat(),
        "ended_by": watch.ended_by or None,
        "state": None
        if state is None
        else {
            "best": None
            if state.ref_ticks is None
            else {
                "ticks": state.ref_ticks,
                "price": format(price_of(state.ref_ticks, tick), "f"),
                "offer_id": state.ref_offer_id,
                "provider": state.ref_provider or None,
            },
            "notices": state.notices,
            "last_at": None if state.last_at is None else state.last_at.isoformat(),
            "pending": state.pending,
            "holds": state.holds,
            "next_allowed_at": None
            if state.next_allowed_at is None
            else state.next_allowed_at.isoformat(),
        },
    }


for _cls in (
    WhenClause,
    Best,
    OfferFacts,
    BidView,
    WatchRun,
    WatchSpec,
    NoticeLedger,
    _Group,
):
    pin_class(_cls)
# Read per watch per step on every judging thread: the clause kinds compared
# by identity and the basis-point scale (rule 1 — an ordinary module object
# read from many threads is a contended reference count).
for _kind in WhenKind:
    pin_frozen_value(_kind)
pin_constants(globals(), ("BPS", "BID_CLAUSES", "OWN_ORDER_KEY"))
pin_frozen_value(NO_FACTS)
