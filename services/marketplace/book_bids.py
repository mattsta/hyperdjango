"""Resting bids: an organization's standing requests in the order book (OB2).

A bid is a request that is never sent (the design's §4.2): what an
organization would buy on one instrument, at what price, until when —
INDICATIVE (a cross is announced, nothing is bought) or, on a CAPACITY
instrument, FIRM (a cross fills: the book job buys the seats through
:func:`~services.marketplace.capacity.reserve`). FIRM on RATE is refused by
name — it would oblige a provider to sell a volume it never committed to.

**A FIRM bid stands behind a credit hold** (:mod:`services.marketplace.credit`):
opening one authorizes ``seats × term × seat_hour_limit`` — the most its
fill can bill — against its organization's credit limit, under the
instrument's lock and in the bid's transaction (no credit line in force is
409 ``credit_not_managed``; past the limit 409 ``credit_exceeded``). The hold
(:func:`~services.marketplace.book.firm_hold_ref`) ends exactly once:
released when the bid leaves the book unfilled — cancelled by its
organization or the platform, replaced, or expired (the book job's step that
first sees it gone) — and consumed by its fill.

**Terms** (:class:`BidSpec`, immutable once placed — an amend is a cancel and
a new bid naming the one it ``replaces``, and loses its time priority):

* RATE — the request shape (``tokens_in``, ``max_tokens_out`` — left out, a
  per-request cap derives the output budget per offer as a live request's
  does — ``attributes``, ``used_parameters``), ``max_price`` (the routing
  language's object: per-unit caps per canonical unit, each on the
  instrument's grid — refused by name off it, never rounded — and/or a
  per-request cap, ``enforcement``; in the instrument's currency), and the
  ``provider`` policy body of what it accepts (its own ``max_price`` refused:
  the bid states its price once);
* CAPACITY — ``seats`` for the instrument's term, at least ``min_fill`` of
  them, and ``seat_hour_limit`` on the grid; its per-request cap is DERIVED
  (seats × term × limit), so a spend ceiling bounds the whole purchase.

**Entry** is the live request's fold
(:func:`~services.marketplace.book_terms.fold_bid` →
:func:`~services.marketplace.routing.routing_policy_for`): above a cap in
force — a mandatory policy price, a spend ceiling of the principal's roles,
key or app — is the same refusal, 403 ``bid_above_ceiling`` naming it.

**Under the instrument's lock** (:data:`~services.marketplace.book.BOOK_NS`,
then the organization's bid lock): the limits (``BOOK_OPEN_BIDS_PER_ORG``,
``BOOK_OPEN_BIDS_PER_INSTRUMENT`` — resting, unexpired bids), the
:class:`~services.marketplace.models.RestingBid` insert, its
:class:`~services.marketplace.models.BidStanding`, and the ``bid_opened`` book
event (:func:`~services.marketplace.book.record_bid_verb`) — whose seq is the
bid's TIME PRIORITY: commit order under the lock, never ``created_at``. A
cancel appends ``bid_cancelled`` the same way and is acknowledged only once
it commits, so any later cross — the job takes the same lock — is ordered
after it and sees the bid gone.

**After entry** the book job judges it (:mod:`services.marketplace.book_judge`)
and re-folds it whenever its organization's routing generation moves; the
organization lifecycle signals — a key revoked, a membership removed,
suspended or its roles changed, the organization taken out of service —
settle the organization's bids at once (:func:`settle_org`): a bid whose
principal may no longer stand behind it is cancelled by the platform, and
the rest are folded again at the job's next pass.

Opening a bid is rate-limited per organization
(``MARKETPLACE_BOOK_BID_VERBS_PER_MINUTE``, 429 with ``Retry-After``); a
cancel never is — it is bounded by the openings it withdraws, and refusing
one would leave a bid free to fill that its organization asked to withdraw.

Usage:
    bid, state = await open_bid(spec, principal, db)
    state = await cancel_bid(org_id, uid, db, actor="user:7")
    await settle_org(org_id, db)
"""

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database, get_db
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.keybuilder import injective_join
from hyperdjango.locks import locked_key
from hyperdjango.native import token_hex
from hyperdjango.orgs.signals import api_key_revoked, membership_changed, org_changed
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import QuotaPolicy, ServiceLimit, refusal_headers
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.book import (
    BOOK_NS,
    PLATFORM_ACTOR,
    BidMove,
    FirmEnd,
    firm_ends,
    firm_hold_ref,
    record_bid_verb,
    release_firm_holds,
)
from services.marketplace.book_controls import require_not_suspended, require_open
from services.marketplace.book_rows import (
    BidLevel,
    BidRow,
    BookRows,
    InstrumentInfo,
    OffGrid,
    bid_ticks,
)
from services.marketplace.book_terms import fold_bid, standing
from services.marketplace.client_app_attribution import app_table, resolve_client_app
from services.marketplace.credit import authorize
from services.marketplace.market import SEAT_HOURS
from services.marketplace.models import (
    RESTING_BID_STATES,
    BidKind,
    BidStanding,
    BidState,
    BookEventKind,
    BookSnapshot,
    BookSuspensionScope,
    Instrument,
    InstrumentClass,
    RestingBid,
)
from services.marketplace.routing import (
    ROUTING_WATCH,
    MaxPrice,
    ProviderPolicyBody,
)

_THIS = sys.modules[__name__]

BID_UID_PREFIX = "bid_"

OPEN_PER_ORG = "MARKETPLACE_BOOK_OPEN_BIDS_PER_ORG"
"""The setting: the most resting (open or suspended, unexpired) bids one
organization holds across every instrument."""

OPEN_PER_INSTRUMENT = "MARKETPLACE_BOOK_OPEN_BIDS_PER_INSTRUMENT"
"""The setting: the most resting bids one instrument holds — the worst case
one judgement of a book is bounded by."""

VERBS_PER_MINUTE = "MARKETPLACE_BOOK_BID_VERBS_PER_MINUTE"
"""The setting: bid verbs (open, cancel) one organization may call a
minute."""

MAX_HOURS = "MARKETPLACE_BOOK_BID_MAX_HOURS"
MIN_SECONDS = "MARKETPLACE_BOOK_BID_MIN_SECONDS"
"""The setting: the shortest a bid may rest (two of the depth's cadence
points by default) — a bid placed to flash in one minute's depth and expire
before it could trade is layering (A9-11)."""

register_setting(
    SettingDefinition(
        name=MIN_SECONDS,
        type=int,
        default=120,
        min_value=1,
        max_value=86_400,
        description="the shortest a resting bid may rest, in seconds",
    )
)
"""The setting: the longest a bid may rest, from the instant it is placed."""

register_setting(
    SettingDefinition(
        name=OPEN_PER_ORG,
        type=int,
        default=100,
        min_value=1,
        max_value=100_000,
        description="resting order-book bids one organization may hold",
    )
)
register_setting(
    SettingDefinition(
        name=OPEN_PER_INSTRUMENT,
        type=int,
        default=1_000,
        min_value=1,
        max_value=1_000_000,
        description="resting order-book bids one instrument may hold",
    )
)
register_setting(
    SettingDefinition(
        name=VERBS_PER_MINUTE,
        type=int,
        default=60,
        min_value=1,
        max_value=1_000_000,
        description="order-book bid verbs (open, cancel) one organization may "
        "call per minute",
    )
)
register_setting(
    SettingDefinition(
        name=MAX_HOURS,
        type=int,
        default=24 * 90,
        min_value=1,
        max_value=24 * 366,
        description="the longest an order-book bid may rest (hours)",
    )
)

BIDS_PAGE = 200
"""The most bids one listing answers, newest first."""


# ── Refusals ─────────────────────────────────────────────────────────────────


class BidRefused(ValueError):
    """A bid the verbs cannot take as stated (400): ``errors`` names what."""

    def __init__(self, message: str, errors: dict[str, list[str]]) -> None:
        ValueError.__init__(self, message)
        self.errors = errors


class BidConflict(BidRefused):
    """A bid the book's state refuses (409): too many resting, or one to
    cancel or replace that no longer rests."""


class BidNotFound(LookupError):
    """A bid or instrument that does not exist — or is another
    organization's, told the same thing (404)."""


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, BidRefused) else {}


register_exception_status(BidRefused, 400, safe_detail=True, errors=_errors)
register_exception_status(BidConflict, 409, safe_detail=True, errors=_errors)
register_exception_status(BidNotFound, 404, safe_detail=True)


class BidVerbsTooFast(HTTPException):
    """More bid verbs than the organization's rate: 429 with
    ``Retry-After`` and the IETF limit headers."""

    def __init__(self, per_minute: int, retry: int) -> None:
        name = "book_bid_rate"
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
            f"at most {per_minute} bid verbs a minute per organization",
            headers,
            {"book": [name]},
        )


async def admit_bid_verb(org_id: int) -> None:
    """Count one bid verb of ``org_id`` — 429 past the rate."""
    per_minute = int(get_setting(VERBS_PER_MINUTE))
    admission = await admit(
        injective_join(["mkt-book-bid", str(org_id)]), per_minute, 60
    )
    if not admission.allowed:
        raise BidVerbsTooFast(per_minute, max(1, admission.reset))


# ── Terms ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BidSpec:
    """A bid as its organization states it (module docstring)."""

    instrument_id: int
    valid_until: datetime
    kind: BidKind = BidKind.INDICATIVE
    tokens_in: int = 0
    max_tokens_out: int | None = None
    attributes: Mapping[str, str] = field(default_factory=dict)
    used_parameters: tuple[str, ...] = ()
    seats: int | None = None
    min_fill: int | None = None
    max_price: MaxPrice | None = None
    seat_hour_limit: Decimal | None = None
    policy: ProviderPolicyBody | None = None
    replaces: str | None = None


@dataclass(frozen=True, slots=True)
class BidPrincipal:
    """Who places a bid: the organization, the member (a key's creator for a
    key), the key, and the roles the member holds there."""

    org_id: int
    user_id: int | None
    key_id: int | None
    roles: frozenset[str]


def _refuse(name: str, message: str) -> BidRefused:
    return BidRefused(f"{name}: {message}", {"bid": [name]})


def _grid(name: str, amount: Decimal, tick: Decimal) -> int:
    try:
        return bid_ticks(Fraction(amount), tick)
    except OffGrid:
        raise BidRefused(
            f"{name}: {amount} is not a whole number of the instrument's ticks "
            f"({tick}) — a bid is stated on the grid, never rounded",
            {"bid": [name], "off_grid": [name]},
        ) from None


@dataclass(frozen=True, slots=True)
class Terms:
    """What a spec becomes on its instrument: the price it folds with, the
    levels it rests at, its quantity and CAPACITY's derived fields."""

    max_price: MaxPrice
    levels: tuple[BidLevel, ...]
    quantity: int
    seats: int | None
    min_fill: int | None
    seat_hour_limit: Decimal | None


def terms_of(spec: BidSpec, instrument: Instrument) -> Terms:
    """Check ``spec`` against its instrument's class, currency and grid and
    derive its terms (module docstring) — every refusal by name."""
    if spec.kind is BidKind.FIRM and instrument.kind is not InstrumentClass.CAPACITY:
        raise BidRefused(
            "kind: a FIRM bid buys reserved seats (a CAPACITY instrument); on a "
            "rate instrument a bid is indicative — a firm one would oblige a "
            "provider to sell a volume it never committed to",
            {"bid": ["kind"], "firm_on_rate": ["kind"]},
        )
    if spec.policy is not None and spec.policy.max_price is not None:
        raise _refuse(
            "provider.max_price",
            "a bid states its price once, as its own max_price (or seat_hour_limit)",
        )
    if instrument.kind is InstrumentClass.CAPACITY:
        if spec.max_price is not None:
            raise _refuse(
                "max_price",
                "a capacity bid's price is its seat_hour_limit (its per-request "
                "cap is derived: seats × term × limit)",
            )
        if spec.tokens_in or spec.max_tokens_out is not None or spec.attributes:
            raise _refuse("tokens_in", "a capacity bid buys seats, not a request")
        if spec.seats is None or spec.seat_hour_limit is None:
            raise _refuse("seats", "a capacity bid states seats and a seat_hour_limit")
        min_fill = spec.seats if spec.min_fill is None else spec.min_fill
        if not 1 <= min_fill <= spec.seats:
            raise _refuse("min_fill", f"1 to the seats asked for ({spec.seats})")
        ticks = _grid("seat_hour_limit", spec.seat_hour_limit, instrument.tick)
        total = spec.seat_hour_limit * spec.seats * instrument.term_hours
        return Terms(
            MaxPrice(request=total, currency=instrument.currency),
            (BidLevel(SEAT_HOURS, ticks),),
            spec.seats,
            spec.seats,
            min_fill,
            spec.seat_hour_limit,
        )
    if (
        spec.seats is not None
        or spec.min_fill is not None
        or spec.seat_hour_limit is not None
    ):
        raise _refuse("seats", "a rate bid is a request: tokens, not seats")
    price = spec.max_price
    if price is None or (not price.per_unit and price.request is None):
        raise _refuse("max_price", "a rate bid states a per-unit or a per-request cap")
    if price.currency is not None and price.currency != instrument.currency:
        raise _refuse(
            "max_price.currency",
            f"the instrument is in {instrument.currency}, the bid names "
            f"{price.currency} (no currency is converted)",
        )
    levels = tuple(
        BidLevel(code, _grid(f"max_price.per_metric.{code}", amount, instrument.tick))
        for code, amount in price.per_unit
    )
    return Terms(price, levels, 1, None, None, None)


def bid_row_of(bid: RestingBid, terms: Terms, opened_seq: int) -> BidRow:
    """A new bid as the book holds it."""
    return BidRow(
        bid.id,
        bid.uid,
        bid.org_id,
        bid.kind,
        BidState.OPEN,
        opened_seq,
        bid.valid_until,
        terms.levels,
        terms.max_price.request,
        bid.tokens_in,
        bid.max_tokens_out,
        terms.quantity,
        False,
    )


def new_bid_uid() -> str:
    """An opaque bid id: 96 random bits, never a row number."""
    return BID_UID_PREFIX + token_hex(12)


# ── The verbs ────────────────────────────────────────────────────────────────


async def _instrument(instrument_id: int, db: Database) -> Instrument:
    instrument = await Instrument.objects.using(db).filter(id=instrument_id).first()
    if instrument is None:
        raise BidNotFound(f"instrument {instrument_id} does not exist")
    return instrument


async def _snapshot(instrument_id: int, db: Database) -> BookSnapshot:
    snapshot = (
        await BookSnapshot.objects.using(db).filter(instrument_id=instrument_id).first()
    )
    if snapshot is None:
        raise BidNotFound(f"instrument {instrument_id} has no book yet")
    return snapshot


async def _resting(db: Database, at: datetime, **scope: int) -> int:
    return await (
        BidStanding.objects.using(db)
        .filter(
            state__in=sorted(s.value for s in RESTING_BID_STATES),
            valid_until__gt=at,
            **scope,
        )
        .count()
    )


async def open_bid(
    spec: BidSpec, principal: BidPrincipal, db: Database
) -> tuple[RestingBid, BidStanding]:
    """Place ``spec`` for ``principal`` (module docstring): the bid and its
    state as they committed. Refused by name — 400 (terms), 403 (a cap in
    force, as a request is), 404 (no such instrument, or none with a book
    yet), 409 (limits; a ``replaces`` that no longer rests), 429 (rate)."""
    if principal.user_id is None:
        raise _refuse(
            "principal",
            "a bid is placed by a member or a member's key, never by a key "
            "the organization owns",
        )
    instrument = await _instrument(spec.instrument_id, db)
    await _snapshot(instrument.id, db)
    terms = terms_of(spec, instrument)
    await admit_bid_verb(principal.org_id)
    apps = await app_table(principal.org_id, db)
    app_id = resolve_client_app(apps, principal.key_id, "", "").app_id
    policy = spec.policy if spec.policy is not None else ProviderPolicyBody()
    draft = RestingBid(
        uid=new_bid_uid(),
        org_id=principal.org_id,
        user_id=principal.user_id,
        key_id=principal.key_id,
        app_id=app_id,
        instrument_id=instrument.id,
        kind=spec.kind,
        tokens_in=spec.tokens_in,
        max_tokens_out=spec.max_tokens_out,
        attributes=dict(spec.attributes),
        used_parameters=list(spec.used_parameters),
        seats=terms.seats,
        min_fill=terms.min_fill,
        max_price=terms.max_price.to_json(),
        seat_hour_limit=terms.seat_hour_limit,
        policy_body=policy.to_json(),
    )
    # Entry: the live request's fold — above a cap is its 403.
    resolved = await fold_bid(draft, instrument.currency, principal.roles, db)
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, instrument.id)
        await locked_key(db, BOOK_NS, "org", principal.org_id)
        # The operator's controls, under the locks their verbs take.
        await require_open(instrument.id, at, db)
        await require_not_suspended(principal.org_id, BookSuspensionScope.BIDS, at, db)
        longest = timedelta(hours=int(get_setting(MAX_HOURS)))
        shortest = timedelta(seconds=int(get_setting(MIN_SECONDS)))
        if spec.valid_until < at + shortest or spec.valid_until > at + longest:
            raise _refuse(
                "valid_until",
                f"at least {shortest} and at most {longest} from now "
                f"(MARKETPLACE_BOOK_BID_MIN_SECONDS, "
                f"MARKETPLACE_BOOK_BID_MAX_HOURS) — a bid rests long enough "
                f"to be seen in the depth's cadence, never to flash and go",
            )
        snapshot = await _snapshot(instrument.id, db)
        moves: list[BidMove] = []
        replaced: RestingBid | None = None
        if spec.replaces is not None:
            replaced = await _resting_bid(principal.org_id, spec.replaces, db)
            if replaced.instrument_id != instrument.id:
                raise _refuse("replaces", "a bid replaces one of its own instrument's")
            moves.append(
                await _cancel_move(
                    replaced, snapshot, at, f"user:{principal.user_id}", "replaced", db
                )
            )
        if replaced is not None and replaced.kind is BidKind.FIRM:
            # The replaced bid's credit comes back before the new one's is
            # taken: an amend never needs both at once.
            await release_firm_holds(
                [FirmEnd(replaced.org_id, replaced.id, replaced.uid, "replaced")], db
            )
        freed = 1 if replaced is not None else 0
        if await _resting(db, at, org_id=principal.org_id) - freed >= int(
            get_setting(OPEN_PER_ORG)
        ):
            raise BidConflict(
                "the organization holds as many resting bids as it may "
                f"({OPEN_PER_ORG})",
                {"bid_limit": ["organization"]},
            )
        if await _resting(db, at, instrument_id=instrument.id) - freed >= int(
            get_setting(OPEN_PER_INSTRUMENT)
        ):
            raise BidConflict(
                "the instrument holds as many resting bids as it may "
                f"({OPEN_PER_INSTRUMENT})",
                {"bid_limit": ["instrument"]},
            )
        if spec.kind is BidKind.FIRM:
            if terms.max_price.request is None:
                raise RuntimeError("a capacity bid's terms derive its request cap")
            await authorize(
                principal.org_id,
                instrument.currency,
                terms.max_price.request,
                firm_hold_ref(draft.uid),
                db,
            )
        (bid,) = await (
            authority_objects(RestingBid, _THIS)
            .using(db)
            .bulk_create(
                [
                    RestingBid(
                        uid=draft.uid,
                        org_id=draft.org_id,
                        user_id=draft.user_id,
                        key_id=draft.key_id,
                        app_id=draft.app_id,
                        instrument_id=draft.instrument_id,
                        kind=draft.kind,
                        tokens_in=draft.tokens_in,
                        max_tokens_out=draft.max_tokens_out,
                        attributes=draft.attributes,
                        used_parameters=draft.used_parameters,
                        seats=draft.seats,
                        min_fill=draft.min_fill,
                        max_price=draft.max_price,
                        seat_hour_limit=draft.seat_hour_limit,
                        policy_body=draft.policy_body,
                        valid_from=at,
                        valid_until=spec.valid_until,
                        folded_under=resolved.compiled.generation_key,
                        replaces_id=None if replaced is None else replaced.id,
                    )
                ]
            )
        )
        opened_seq = snapshot.seq + len(moves) + 1
        await (
            authority_objects(BidStanding, _THIS)
            .using(db)
            .bulk_create(
                [
                    BidStanding(
                        bid_id=bid.id,
                        org_id=bid.org_id,
                        instrument_id=bid.instrument_id,
                        valid_until=bid.valid_until,
                        opened_seq=opened_seq,
                        last_seq=opened_seq,
                    )
                ]
            )
        )
        moves.append(
            BidMove(
                BookEventKind.BID_OPENED,
                bid_row_of(bid, terms, opened_seq),
                BidState.OPEN,
                actor=f"user:{principal.user_id}",
            )
        )
        await record_bid_verb(snapshot, moves, at, db)
    state = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    if state is None:
        raise RuntimeError(f"bid {bid.uid}'s state was not written")
    return bid, state


async def _resting_bid(org_id: int, uid: str, db: Database) -> RestingBid:
    bid = await RestingBid.objects.using(db).filter(uid=uid, org_id=org_id).first()
    if bid is None:
        raise BidNotFound(f"bid {uid} does not exist")
    return bid


async def _cancel_move(
    bid: RestingBid,
    snapshot: BookSnapshot,
    at: datetime,
    actor: str,
    reason: str,
    db: Database,
) -> BidMove:
    """The cancellation of ``bid`` — refused 409 unless it rests (in force,
    unexpired, in the book)."""
    standing = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    row = BookRows.from_json(snapshot.rows).bids.get(bid.id)
    if (
        standing is None
        or standing.state not in RESTING_BID_STATES
        or bid.valid_until <= at
        or row is None
    ):
        stood = (
            "cancelled"
            if standing is None
            else "expired"
            if standing.state in RESTING_BID_STATES
            else standing.state.value
        )
        raise BidConflict(
            f"bid {bid.uid} no longer rests ({stood})", {"bid_closed": [stood]}
        )
    return BidMove(BookEventKind.BID_CANCELLED, row, BidState.CANCELLED, reason, actor)


async def cancel_bid(
    org_id: int,
    uid: str,
    db: Database,
    *,
    actor: str,
    reason: str = "cancelled",
) -> BidStanding:
    """Cancel ``org_id``'s bid ``uid`` under its instrument's lock (module
    docstring) — acknowledged once the ``bid_cancelled`` event commits, so
    nothing the book does after can see it resting. 404 for a bid of another
    organization, 409 for one that no longer rests. Never rate-limited: a
    cancel needs a resting bid whose opening was counted, and refusing one
    would leave a bid its organization asked to withdraw free to fill (the
    churn signal, book_bid_churn, watches cancels instead)."""
    bid = await _resting_bid(org_id, uid, db)
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, bid.instrument_id)
        snapshot = await _snapshot(bid.instrument_id, db)
        move = await _cancel_move(bid, snapshot, at, actor, reason, db)
        await record_bid_verb(snapshot, [move], at, db)
        await release_firm_holds(firm_ends([move]), db)
    state = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    if state is None:
        raise RuntimeError(f"bid {uid}'s state was not written")
    return state


type BidAudit = Callable[[RestingBid], Awaitable[None]]
"""What records an operator's cancel of one bid, in the cancel's own
transaction (its failure rolls the cancel back)."""

type InstrumentAudit = Callable[[int, int], Awaitable[None]]
"""What records an operator's share of a many-bid cancel on one instrument
(its id, how many it cancelled there), in that instrument's transaction."""


async def cancel_as_operator(
    uid: str, db: Database, *, actor: str, reason: str, audit: BidAudit
) -> BidStanding:
    """Cancel the bid ``uid`` of any organization (the operator's verb:
    ``actor`` is ``operator:<id>``) under its instrument's lock, as
    :func:`cancel_bid` does its organization's — no rate limit — audited
    in the same transaction. 404 for no such bid, 409 for one that no
    longer rests."""
    bid = await RestingBid.objects.using(db).filter(uid=uid).first()
    if bid is None:
        raise BidNotFound(f"bid {uid} does not exist")
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, bid.instrument_id)
        snapshot = await _snapshot(bid.instrument_id, db)
        move = await _cancel_move(bid, snapshot, at, actor, reason, db)
        await record_bid_verb(snapshot, [move], at, db)
        await release_firm_holds(firm_ends([move]), db)
        await audit(bid)
    state = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    if state is None:
        raise RuntimeError(f"bid {uid}'s state was not written")
    return state


async def cancel_by_platform(
    bids: Sequence[RestingBid],
    reasons: Mapping[int, str],
    db: Database,
    *,
    actor: str = PLATFORM_ACTOR,
    audit: InstrumentAudit | None = None,
) -> int:
    """Cancel ``bids`` for the reasons given (``actor``: the platform, or the
    operator's ``operator:<id>``) — one transaction per instrument,
    ascending, each under its lock; a bid that no longer rests by then is
    passed. ``audit`` records each instrument's share in its transaction
    (an operator's verb). How many were cancelled."""
    by_instrument: dict[int, list[RestingBid]] = {}
    for bid in bids:
        by_instrument.setdefault(bid.instrument_id, []).append(bid)
    cancelled = 0
    for instrument_id in sorted(by_instrument):
        async with db.transaction():
            at = await locked_key(db, BOOK_NS, instrument_id)
            snapshot = await _snapshot(instrument_id, db)
            moves: list[BidMove] = []
            for bid in sorted(by_instrument[instrument_id], key=lambda b: b.id):
                try:
                    moves.append(
                        await _cancel_move(
                            bid, snapshot, at, actor, reasons[bid.id], db
                        )
                    )
                except BidConflict:
                    continue
            if moves:
                await record_bid_verb(snapshot, moves, at, db)
                await release_firm_holds(firm_ends(moves), db)
                if audit is not None:
                    await audit(instrument_id, len(moves))
                cancelled += len(moves)
    return cancelled


async def resting_bids(org_id: int, db: Database) -> list[RestingBid]:
    """``org_id``'s bids that rest now (in force, unexpired)."""
    now = await db.query_val("SELECT clock_timestamp()")
    ids = (
        await BidStanding.objects.using(db)
        .filter(
            org_id=org_id,
            state__in=sorted(s.value for s in RESTING_BID_STATES),
            valid_until__gt=now,
        )
        .values_list("bid_id", flat=True)
        .all()
    )
    if not ids:
        return []
    return (
        await RestingBid.objects.using(db)
        .filter(id__in=sorted(ids))
        .order_by("id")
        .all()
    )


async def settle_org(org_id: int, db: Database) -> int:
    """Ask whether every resting bid of ``org_id`` still has a principal
    that may stand behind it (:func:`~services.marketplace.book_terms.standing`)
    and cancel, by the platform, those that do not; if any rest after, raise
    the organization's routing generation so the book job folds them again
    (a member's roles bind its bids through its spend ceilings). How many
    were cancelled."""
    bids = await resting_bids(org_id, db)
    if not bids:
        return 0
    now = await db.query_val("SELECT clock_timestamp()")
    found = await standing(bids, now, db)
    doomed = [bid for bid in bids if bid.id in found.reasons]
    cancelled = await cancel_by_platform(doomed, found.reasons, db) if doomed else 0
    if len(doomed) < len(bids):
        async with db.transaction():
            await ROUTING_WATCH.raise_in(db, org_id)
    return cancelled


# ── Signals: the organization's lifecycle settles its bids ──────────────────


async def _settle_on_key_revoked(sender: int, **kwargs) -> None:
    """A key of the organization stopped working."""
    await settle_org(sender, get_db())


async def _settle_on_membership(sender: int, **kwargs) -> None:
    """A membership was removed, suspended or had its roles changed."""
    await settle_org(sender, get_db())


async def _settle_on_org(sender: int, **kwargs) -> None:
    """The organization's own state changed (taken out of service, …)."""
    await settle_org(sender, get_db())


def install_bid_signals() -> None:
    """Connect the organization lifecycle signals to :func:`settle_org` (after
    commit, in the process that made the change; the book job's judgement is
    the backstop — it asks the same question of every bid it judges)."""
    api_key_revoked.connect(
        _settle_on_key_revoked, dispatch_uid="marketplace.book_bids"
    )
    membership_changed.connect(
        _settle_on_membership, dispatch_uid="marketplace.book_bids"
    )
    org_changed.connect(_settle_on_org, dispatch_uid="marketplace.book_bids")


# ── Reads: the organization's own orders (L3) ────────────────────────────────


def bid_state(standing: BidStanding, at: datetime) -> str:
    """A bid's state as its organization reads it — ``expired`` derived
    from its ``valid_until``."""
    if standing.state in RESTING_BID_STATES and standing.valid_until <= at:
        return "expired"
    return standing.state.value


def bid_json(
    bid: RestingBid, standing: BidStanding, info: InstrumentInfo | None, at: datetime
) -> dict[str, JSONValue]:
    """A bid as its own organization reads it: exact — its terms, its time
    priority (the seq of its opening event), where its lifecycle stands and
    its last judgement (the offers it crosses, all ones it may be shown)."""
    return {
        "id": bid.uid,
        "instrument": bid.instrument_id if info is None else info.to_json(),
        "kind": bid.kind.value,
        "state": bid_state(standing, at),
        "reason": standing.reason,
        "actor": standing.actor,
        # This bid's own event count, never the book's seq: that counts every
        # organization's bid events, and a bid's reader would learn from it
        # how many other organizations' bids moved (A9-1).
        "events": standing.moves,
        "valid_from": bid.valid_from.isoformat(),
        "valid_until": bid.valid_until.isoformat(),
        "tokens_in": bid.tokens_in,
        "max_tokens_out": bid.max_tokens_out,
        "attributes": dict(bid.attributes),
        "used_parameters": list(bid.used_parameters),
        "seats": bid.seats,
        "min_fill": bid.min_fill,
        "max_price": bid.max_price,
        "seat_hour_limit": None
        if bid.seat_hour_limit is None
        else format(bid.seat_hour_limit, "f"),
        "provider": bid.policy_body,
        "crossing": standing.crossing and standing.state is BidState.OPEN,
        "cross_offers": list(standing.cross_offers),
        "best": None
        if standing.best_offer_id is None or standing.best_price is None
        else {
            "offer_id": standing.best_offer_id,
            "price": format(standing.best_price, "f"),
        },
        "filled": standing.filled,
        "reservations": list(standing.reservations),
        "judged_at": None
        if standing.judged_at is None
        else standing.judged_at.isoformat(),
        "closed_at": None
        if standing.closed_at is None
        else standing.closed_at.isoformat(),
        "replaces": bid.replaces_id,
    }


async def bids_of(
    org_id: int,
    db: Database,
    *,
    instrument_id: int | None = None,
    resting_only: bool = False,
) -> list[dict[str, JSONValue]]:
    """``org_id``'s own bids — every one, newest first (at most
    :data:`BIDS_PAGE`), or on one instrument those that rest in time
    priority (``resting_only``: L3). One indexed read of each table."""
    at = await db.query_val("SELECT clock_timestamp()")
    states = BidStanding.objects.using(db).filter(org_id=org_id)
    if instrument_id is not None:
        states = states.filter(instrument_id=instrument_id)
    if resting_only:
        states = states.filter(
            state__in=sorted(s.value for s in RESTING_BID_STATES),
            valid_until__gt=at,
        ).order_by("opened_seq")
    else:
        states = states.order_by("-bid_id")
    held = await states.limit(BIDS_PAGE).all()
    if not held:
        return []
    bids = {
        b.id: b
        for b in await RestingBid.objects.using(db)
        .filter(id__in=sorted(s.bid_id for s in held))
        .all()
    }
    shown = [bid_json(bids[s.bid_id], s, None, at) for s in held]
    if resting_only:
        # L3: the organization's own bids there in time priority, ranked
        # among themselves — the book-wide priority is not disclosed.
        for rank, doc in enumerate(shown, 1):
            doc["rank"] = rank
    return shown


async def bid_of(org_id: int, uid: str, db: Database) -> dict[str, JSONValue]:
    """One of ``org_id``'s bids (another's: 404)."""
    bid = await _resting_bid(org_id, uid, db)
    state = await BidStanding.objects.using(db).filter(bid_id=bid.id).first()
    if state is None:
        raise BidNotFound(f"bid {uid} does not exist")
    at = await db.query_val("SELECT clock_timestamp()")
    return bid_json(bid, state, None, at)


for _cls in (BidSpec, BidPrincipal, Terms):
    pin_class(_cls)
