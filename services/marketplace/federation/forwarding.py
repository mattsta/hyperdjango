"""A request crossing between routers: the IRX hop headers, both ways.

**Out** (:func:`outbound_hop`): a request the gateway dispatches to an
offer of a PEER provider (an import) goes to the peer's inference endpoint
as this router's organization there — ``Authorization: Bearer`` the key the
peer issued us (never the customer's) — pinned to the peer's own offer of
the ad, with:

=================  =========================================================
``IRX-Request-Id``  our request's uid (the settlement join)
``IRX-Path``        the routers the request has passed, ending with ours
``IRX-Hop-Limit``   how many more times the peer may forward it: the
                    transits between the peer and the origin (its import's
                    path), never more than the request arrived with, less one
``IRX-Deadline``    when the answer is due (RFC 3339): now plus the
                    gateway's total deadline, never later than the one the
                    request arrived with less :data:`HOP_OVERHEAD_MS`
``IRX-Offer-Ref``   the peer's offer of the ad — strict: the peer serves it
                    or refuses, never routes elsewhere (the screen that
                    chose it ran here, on the customer's policy)
``Idempotency-Key`` ``irx:<our router id>:<uid>:<attempt>`` — one generation
                    per attempt at the peer
=================  =========================================================

Nothing about the customer crosses: not its organization, user, key or app.

A request whose imported offer sells at the peer's spot ask first asks the
peer's :data:`QUOTE_PATH` for a lock on it (``IRX-Price-Lock``) — within
the request's deadline, never past it — and forwards only under a lock whose
prices are the ones this router owes (its tick's provider prices): the peer
then bills exactly that. No lock, a lock at other prices, or no time left to
ask: the hop is refused (:class:`HopRefused`, counted) and the gateway falls
back — never an unlocked request the peer would bill at its own current
ask. A peer offer that cannot be routed (the peer no longer active, the
import ended or expired) is refused the same way. A request given up (the client left,
its deadline passed) is cancelled at the peer too (:func:`send_cancel`, a
JWS naming our request id, best effort).

**In** (:func:`inbound_hop`): headers a caller sends are honoured only when
it is an active peer's organization (anyone else's are a customer's and
ignored). Refused by name, before anything is accepted: this router on the
path — 508 (Loop Detected); a path that does not end with the peer that
sent it, a malformed header — 400; a deadline already past — 504; an
idempotency key the peer used before — 409 (the first call's generation
stands; a key is never generated twice). The accept then routes to the
pinned offer only (``offer_ref_invalid`` when it cannot), serves locally
when no hop is left (``local_only``), and the dispatch's total deadline is
the arrived one less :data:`HOP_OVERHEAD_MS`. The row
(:class:`~services.marketplace.models.IrxInboundRequest`) records the
request each key became. A peer's quote (:func:`quote_lock`) answers a
lock on the offer it names; its cancel (:func:`receive_cancel`, signed by
its router, naming its own request id) cancels the request that id became.
"""

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from hyperdjango.canonical import jcs
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.exceptions import HTTPException
from hyperdjango.jws import JwsRefused, load_keyring, strict_json
from hyperdjango.models import row_id_ceiling
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.accept import RequestOrder, quote_route
from services.marketplace.federation.chain import MAX_EDGES
from services.marketplace.federation.identity import (
    HOST,
    PURPOSE,
    router_id_of,
    target_policy,
)
from services.marketplace.federation.peers import verify_from_peer
from services.marketplace.models import (
    IRX_INBOUND_KEEP,
    CatalogModel,
    FulfillmentMode,
    ImportedAd,
    ImportState,
    IrxInboundRequest,
    Offer,
    OfferIndex,
    PeerRouter,
    PeerState,
    Provider,
    ProviderKind,
    RequestSnapshot,
    ServiceTier,
    SpotCurrent,
    SpotTick,
)
from services.marketplace.price_locks import PriceLock, lock_lines
from services.marketplace.router_reports import CancelTaken, report_cancel

_THIS = sys.modules[__name__]

REQUEST_ID = "IRX-Request-Id"
PATH = "IRX-Path"
HOP_LIMIT = "IRX-Hop-Limit"
DEADLINE = "IRX-Deadline"
OFFER_REF = "IRX-Offer-Ref"
PRICE_LOCK = "IRX-Price-Lock"
IDEMPOTENCY_KEY = "Idempotency-Key"

HOP_OVERHEAD_MS = "IRX_HOP_OVERHEAD_MS"
register_setting(
    SettingDefinition(
        name=HOP_OVERHEAD_MS,
        type=int,
        default=250,
        min_value=0,
        max_value=10_000,
        description="milliseconds a router keeps for itself out of a forwarded "
        "request's deadline (what it forwards is that much earlier)",
    )
)

QUOTE_TIMEOUT_MS = "IRX_QUOTE_TIMEOUT_MS"
register_setting(
    SettingDefinition(
        name=QUOTE_TIMEOUT_MS,
        type=int,
        default=2_000,
        min_value=1,
        max_value=60_000,
        description="milliseconds a router waits for a peer's price lock "
        "before a forwarded call through a spot offer goes elsewhere (at most "
        "half the time left to the call's deadline)",
    )
)

UNIQUE_VIOLATION = "23505"

HEADER_MAX = 1024
"""The longest IRX header value taken."""

IRX_FORWARDED = CounterVec(
    "hyperdjango_marketplace_irx_forwarded_total",
    "Requests crossing between routers, by direction (out, in) and result",
    ["direction", "result"],
)


def ours() -> str:
    """This router's id, or ``""`` when it takes no part in federation."""
    host = str(get_setting(HOST))
    return router_id_of(host) if host else ""


def _refuse(status: int, reason: str, detail: str) -> HTTPException:
    IRX_FORWARDED.inc_tuple(("in", reason))
    return HTTPException(status, detail, errors={"irx": [reason]})


# ── In ───────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class InboundHop:
    """A peer's forwarded request, as its headers state it."""

    peer: PeerRouter
    request_id: str
    path: tuple[str, ...]
    hop_limit: int
    deadline: datetime | None
    offer_id: int | None
    price_lock: str
    idempotency_key: str

    def total_seconds(self, total: float, at: datetime) -> float:
        """The dispatch's total deadline, in seconds: ``total``, never past
        the arrived deadline less the hop overhead."""
        if self.deadline is None:
            return total
        overhead = int(get_setting(HOP_OVERHEAD_MS)) / 1000
        return max(0.0, min(total, (self.deadline - at).total_seconds() - overhead))


def _header(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name, "")
    if len(value) > HEADER_MAX or not value.isprintable():
        raise _refuse(400, "malformed", f"{name}: printable, at most {HEADER_MAX}")
    return value.strip()


async def inbound_hop(
    headers: Mapping[str, str], org_id: int, at: datetime, db: Database
) -> InboundHop | None:
    """The hop a call of ``org_id`` states (module docstring), or ``None``
    when the caller is not an active peer or states none."""
    request_id = _header(headers, REQUEST_ID)
    if not request_id:
        return None
    peer = (
        await PeerRouter.objects.using(db)
        .filter(org_id=org_id, state=PeerState.ACTIVE)
        .first()
    )
    if peer is None:
        return None
    raw_path = _header(headers, PATH)
    path = tuple(p.strip() for p in raw_path.split(",") if p.strip())
    if not path or len(path) > MAX_EDGES + 1 or path[-1] != peer.router_id:
        raise _refuse(400, "path", f"{PATH} ends with the peer that sent it")
    if ours() in path or len(set(path)) != len(path):
        raise _refuse(508, "loop", f"{PATH}: this router is on the request's path")
    raw_limit = _header(headers, HOP_LIMIT) or "0"
    if (
        len(raw_limit) > 2
        or not raw_limit.isascii()
        or not raw_limit.isdigit()
        or int(raw_limit) > MAX_EDGES
    ):
        raise _refuse(400, "malformed", f"{HOP_LIMIT}: 0 to {MAX_EDGES}")
    deadline: datetime | None = None
    raw_deadline = _header(headers, DEADLINE)
    if raw_deadline:
        try:
            deadline = datetime.fromisoformat(raw_deadline)
        except ValueError:
            raise _refuse(
                400, "malformed", f"{DEADLINE}: an RFC 3339 instant"
            ) from None
        if deadline.tzinfo is None:
            raise _refuse(400, "malformed", f"{DEADLINE}: with its offset")
        if deadline <= at:
            raise _refuse(504, "deadline", f"{DEADLINE} has passed")
    offer_id: int | None = None
    raw_ref = _header(headers, OFFER_REF)
    if raw_ref:
        number = raw_ref.removeprefix("o_")
        if (
            number == raw_ref
            or not 0 < len(number) <= 19
            or not number.isascii()
            or not number.isdigit()
        ):
            raise _refuse(400, "malformed", f"{OFFER_REF}: o_ and a number")
        offer_id = int(number)
        if not 0 < offer_id <= row_id_ceiling(Offer):
            raise _refuse(400, "malformed", f"{OFFER_REF}: o_ and a number")
    key = _header(headers, IDEMPOTENCY_KEY)
    if not key or len(key) > 200:
        raise _refuse(400, "malformed", f"{IDEMPOTENCY_KEY}: 1 to 200 characters")
    hop = InboundHop(
        peer=peer,
        request_id=request_id[:64],
        path=path,
        hop_limit=int(raw_limit),
        deadline=deadline,
        offer_id=offer_id,
        price_lock=_header(headers, PRICE_LOCK),
        idempotency_key=key,
    )
    rows = authority_objects(IrxInboundRequest, _THIS).using(db)
    try:
        async with db.transaction():
            await rows.bulk_create(
                [
                    IrxInboundRequest(
                        peer_id=peer.id,
                        idempotency_key=key,
                        peer_request_id=hop.request_id,
                        path=list(path),
                        hop_limit=hop.hop_limit,
                        deadline=deadline,
                    )
                ]
            )
    except IntegrityError as exc:
        if exc.sqlstate != UNIQUE_VIOLATION:
            raise
        raise _refuse(
            409, "duplicate", f"{IDEMPOTENCY_KEY} was used: one generation per key"
        ) from None
    IRX_FORWARDED.inc_tuple(("in", "taken"))
    return hop


async def released(hop: InboundHop, db: Database) -> None:
    """Free ``hop``'s key when the accept refused it: one generation per key,
    and a refused call generated nothing, so its retry is taken."""
    await (
        authority_objects(IrxInboundRequest, _THIS)
        .using(db)
        .filter(
            peer_id=hop.peer.id, idempotency_key=hop.idempotency_key, request_uid=""
        )
        .delete()
    )
    IRX_FORWARDED.inc_tuple(("in", "released"))


async def took(hop: InboundHop, request_uid: str, db: Database) -> None:
    """Record the request ``hop``'s key became here — again on a fallback,
    so statements, receipts and cancels name the request that served."""
    await (
        authority_objects(IrxInboundRequest, _THIS)
        .using(db)
        .filter(peer_id=hop.peer.id, idempotency_key=hop.idempotency_key)
        .update(request_uid=request_uid)
    )


async def receipt_sent(
    peer_id: int, idempotency_key: str, digest: str, db: Database
) -> None:
    """Record the usage numbers the peer last received for the request its
    ``idempotency_key`` became (:mod:`.receipts`)."""
    await (
        authority_objects(IrxInboundRequest, _THIS)
        .using(db)
        .filter(peer_id=peer_id, idempotency_key=idempotency_key)
        .update(receipt_digest=digest)
    )


async def final_considered(
    peer_id: int, idempotency_key: str, record_id: int, digest: str, db: Database
) -> None:
    """Record that the FINAL usage record ``record_id`` of the request
    ``idempotency_key`` became was considered for a push, and the numbers
    the peer holds now (:mod:`.receipts`)."""
    await (
        authority_objects(IrxInboundRequest, _THIS)
        .using(db)
        .filter(peer_id=peer_id, idempotency_key=idempotency_key)
        .update(final_record_id=record_id, receipt_digest=digest)
    )


async def prune_inbound(db: Database) -> int:
    """Drop forwarded-request rows past :data:`IRX_INBOUND_KEEP`; how many."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    return await (
        authority_objects(IrxInboundRequest, _THIS)
        .using(db)
        .filter(created_at__lt=at - IRX_INBOUND_KEEP)
        .delete()
    )


# ── Out ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OutboundHop:
    """What a dispatch to a peer adds: the key we hold there and the IRX
    headers (the idempotency key is the attempt's, added per attempt)."""

    authorization: str
    headers: tuple[tuple[str, str], ...]
    ours: str
    peer_base: str = ""
    """The peer's base URL (its IRX endpoints; a cancel goes there)."""
    peer_id: int = 0
    """The peer (whose keys its receipt verifies with)."""
    deadline: datetime | None = None
    """When the answer is due (what ``IRX-Deadline`` states): the dispatch's
    waits end there too, whatever a quote took before it."""


class HopRefused(Exception):
    """A dispatch to a peer's offer that may not go (module docstring): the
    attempt fails and the gateway falls back."""


async def outbound_hop(
    snapshot: RequestSnapshot,
    uid: str,
    inbound: InboundHop | None,
    total: float,
    at: datetime,
    db: Database,
) -> OutboundHop | None:
    """The hop of a dispatch of ``snapshot`` (module docstring), ``None``
    when its provider is not a peer — or :class:`HopRefused`."""
    provider = (
        await Provider.objects.using(db)
        .filter(id=snapshot.provider_id, kind=ProviderKind.PEER)
        .first()
    )
    if provider is None:
        return None
    peer = (
        await PeerRouter.objects.using(db)
        .filter(provider_id=provider.id, state=PeerState.ACTIVE)
        .first()
    )
    imported = (
        await ImportedAd.objects.using(db)
        .filter(offer_id=snapshot.offer_id, state=ImportState.ACTIVE, expires_at__gt=at)
        .first()
    )
    me = ours()
    if peer is None or imported is None or not me:
        IRX_FORWARDED.inc_tuple(("out", "unroutable"))
        raise HopRefused("the peer's offer is not routable now")
    path = (*inbound.path, me) if inbound is not None else (me,)
    limit = len(imported.path) - 1
    if inbound is not None:
        limit = min(limit, inbound.hop_limit - 1)
    deadline = at + timedelta(seconds=total)
    if inbound is not None and inbound.deadline is not None:
        overhead = timedelta(milliseconds=int(get_setting(HOP_OVERHEAD_MS)))
        deadline = min(deadline, inbound.deadline - overhead)
    headers = [
        (REQUEST_ID, uid),
        (PATH, ",".join(path)),
        (HOP_LIMIT, str(max(0, limit))),
        (DEADLINE, deadline.isoformat()),
        (OFFER_REF, imported.offer_ref),
    ]
    ticking = (
        await SpotCurrent.objects.using(db)
        .filter(offer_id=snapshot.offer_id, expires_at__gt=at)
        .first()
    )
    if ticking is not None:
        # The imported offer sells at the peer's spot ask: lock it at the
        # peer, at the prices this router owes, or do not go.
        left = (deadline - at).total_seconds()
        if left <= QUOTE_MIN_SECONDS:
            IRX_FORWARDED.inc_tuple(("out", "lock_no_time"))
            raise HopRefused("no time left to lock the peer's price")
        lock = await _peer_lock(
            peer,
            imported.offer_ref,
            snapshot.currency,
            min(int(get_setting(QUOTE_TIMEOUT_MS)) / 1000, left / 2),
        )
        owed = _prices(ticking.provider_prices)
        if isinstance(lock, LockMiss):
            raise HopRefused(f"the peer locked no price: {lock.reason}")
        if owed is None:
            IRX_FORWARDED.inc_tuple(("out", "lock_mismatch"))
            raise HopRefused("this router holds no price it owes for the offer")
        if lock.prices != owed:
            IRX_FORWARDED.inc_tuple(("out", "lock_mismatch"))
            raise HopRefused(
                f"the peer locks {_price_text(lock.prices)} where this router "
                f"owes {_price_text(owed)}"
            )
        headers.append((PRICE_LOCK, lock.token))
    IRX_FORWARDED.inc_tuple(("out", "dispatched"))
    return OutboundHop(
        f"Bearer {peer.import_key}",
        tuple(headers),
        me,
        peer.base_url,
        peer.id,
        deadline,
    )


# ── Cancel ───────────────────────────────────────────────────────────────────

CANCEL_TYPE = "irx-cancel+jws"
CANCEL_PATH = "/irx/v1/cancel"
CANCEL_MAX_BYTES = 4096
CANCEL_FRESH = timedelta(minutes=5)
CANCEL_TIMEOUT = 2.0
"""Seconds a cancel may take to deliver (best effort: the connection's close
is the peer's other signal)."""


async def send_cancel(hop: OutboundHop, uid: str, db: Database) -> bool:
    """Tell the peer ``hop`` dispatched request ``uid`` to that it is given
    up (the client left, or its deadline passed): a JWS we sign naming our
    request id, POSTed to the peer's :data:`CANCEL_PATH` with our key there
    — best effort, bounded; whether the peer took it."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError:
        IRX_FORWARDED.inc_tuple(("out", "cancel_unsigned"))
        return False
    token = ring.sign(
        jcs(
            {
                "irx": "1.0",
                "router": hop.ours,
                "irx_request_id": uid,
                "at": at.isoformat(),
            }
        ),
        at=at,
        headers={"typ": CANCEL_TYPE},
    )
    try:
        answer = await request(
            "POST",
            f"{hop.peer_base}{CANCEL_PATH}",
            policy=target_policy(),
            max_bytes=4096,
            timeout_seconds=CANCEL_TIMEOUT,
            body=token.encode("ascii"),
            headers=(
                ("Authorization", hop.authorization),
                ("Content-Type", "application/jose"),
            ),
        )
    except OutboundFailed:
        IRX_FORWARDED.inc_tuple(("out", "cancel_failed"))
        return False
    taken = answer.status == 200
    IRX_FORWARDED.inc_tuple(("out", "cancel_taken" if taken else "cancel_refused"))
    return taken


async def receive_cancel(body: bytes, org_id: int, db: Database) -> CancelTaken:
    """A peer's cancel of a request it forwarded here (the caller is the
    peer's organization; the JWS its router signed names its request id) —
    the request that key became is cancelled. Refused by name: not an active
    peer (403), a token that does not verify or is not a cancel (401), stale
    or malformed (400), no request of that peer by that id (404); a request
    that already ended is the cancel verb's 409."""
    if len(body) > CANCEL_MAX_BYTES:
        raise _refuse(
            400, "cancel_bounds", f"a cancel is at most {CANCEL_MAX_BYTES} bytes"
        )
    peer = (
        await PeerRouter.objects.using(db)
        .filter(org_id=org_id, state=PeerState.ACTIVE)
        .first()
    )
    if peer is None:
        raise _refuse(403, "cancel_not_peer", "not an active peer of this router")
    try:
        verified = await verify_from_peer(body.decode("ascii").strip(), peer.id, db)
    except JwsRefused, UnicodeDecodeError:
        raise _refuse(401, "cancel_signature", "the cancel does not verify") from None
    doc = verified.json()
    if verified.header.get("typ") != CANCEL_TYPE or not isinstance(doc, dict):
        raise _refuse(401, "cancel_signature", "not an irx cancel")
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    stated = doc.get("at")
    request_id = doc.get("irx_request_id")
    try:
        when = datetime.fromisoformat(stated) if isinstance(stated, str) else None
    except ValueError:
        when = None
    if (
        when is None
        or when.tzinfo is None
        or abs(at - when) > CANCEL_FRESH
        or doc.get("router") != peer.router_id
        or not isinstance(request_id, str)
        or not 0 < len(request_id) <= 64
    ):
        raise _refuse(
            400, "cancel_bounds", "a cancel names its router, request and instant"
        )
    row = (
        await IrxInboundRequest.objects.using(db)
        .filter(peer_id=peer.id, peer_request_id=request_id)
        .exclude(request_uid="")
        .first()
    )
    if row is None:
        raise _refuse(
            404, "cancel_unknown", f"no request {request_id[:64]} of this peer"
        )
    taken = await report_cancel(row.request_uid, None, db=db)
    IRX_FORWARDED.inc_tuple(("in", "cancelled"))
    return taken


# ── Quote ────────────────────────────────────────────────────────────────────

QUOTE_PATH = "/irx/v1/quote"
QUOTE_MIN_SECONDS = 0.05
"""Less time than this before the deadline: no quote is asked (it could not
come back in time to be used)."""


@dataclass(frozen=True, slots=True)
class PeerLock:
    """A peer's lock on its offer: the token and the prices it locks (what
    the peer bills, per metric)."""

    token: str
    prices: dict[str, Decimal]


@dataclass(frozen=True, slots=True)
class LockMiss:
    """Why a peer's quote produced no lock — the refusal names it, so a hop
    that did not go says whether the peer was silent, refused, or answered
    something that is not a lock."""

    reason: str


def _price_text(prices: dict[str, Decimal]) -> str:
    """``metric=amount`` pairs in metric order, for a refusal's text."""
    return ", ".join(f"{metric}={prices[metric]}" for metric in sorted(prices))


def _prices(raw: JSONValue) -> dict[str, Decimal] | None:
    """A ``{metric: amount}`` object as exact decimals, or ``None`` when it
    is not one."""
    if not isinstance(raw, dict) or not raw:
        return None
    found: dict[str, Decimal] = {}
    for metric, amount in raw.items():
        if not isinstance(amount, str) or len(amount) > 40:
            return None
        try:
            value = Decimal(amount)
        except InvalidOperation:
            return None
        if not value.is_finite():
            return None
        found[metric] = value
    return found


async def quote_lock(
    org_id: int, key_id: int | None, offer_id: int, currency: str, db: Database
) -> tuple[PriceLock, dict[str, str]] | None:
    """A price lock on offer ``offer_id`` for a peer's organization — the
    offer's spot ask in force, guaranteed for its lock TTL — and the prices
    it locks (the customer's ask per metric: what this router bills the
    peer); ``None`` when it has no ask, or is not routable to that
    organization now."""
    row = await OfferIndex.objects.using(db).filter(offer_id=offer_id).first()
    if row is None:
        return None
    model = await CatalogModel.objects.using(db).filter(id=row.model_id).first()
    mode = await FulfillmentMode.objects.using(db).filter(id=row.mode_id).first()
    tier = await ServiceTier.objects.using(db).filter(id=row.tier_id).first()
    # A quote's instant: the platform's clock, the one the market's offers and
    # spot asks are written and judged on (as POST /api/quote reads it).
    at = utc_now()
    _screened, route = await quote_route(
        RequestOrder(
            model=model.slug,
            mode=mode.code,
            tier=tier.code,
            tokens_in=0,
            max_tokens_out=0,
            currency=currency,
            pinned_offer=offer_id,
        ),
        at,
        org_id=org_id,
        key_id=key_id,
        db=db,
    )
    lines = [c.line for c in route.candidates if c.line.offer_id == offer_id]
    if not lines:
        IRX_FORWARDED.inc_tuple(("in", "quote_unroutable"))
        return None
    locks = await lock_lines(lines, org_id=org_id, key_id=key_id, db=db)
    lock = locks.get(offer_id)
    tick = (
        None
        if lock is None
        else await SpotTick.objects.using(db).filter(id=lock.tick_id).first()
    )
    if lock is None or tick is None:
        IRX_FORWARDED.inc_tuple(("in", "quote_none"))
        return None
    IRX_FORWARDED.inc_tuple(("in", "quote_locked"))
    return lock, dict(tick.prices)


async def _peer_lock(
    peer: PeerRouter, offer_ref: str, currency: str, timeout: float
) -> PeerLock | LockMiss:
    """The peer's lock on its offer ``offer_ref`` and the prices it locks —
    a :class:`LockMiss` naming why when it answers none, a malformed one, or
    not within ``timeout``."""
    try:
        answer = await request(
            "POST",
            f"{peer.base_url}{QUOTE_PATH}",
            policy=target_policy(),
            max_bytes=16 * 1024,
            timeout_seconds=timeout,
            body=jcs({"offer_ref": offer_ref, "currency": currency}),
            headers=(
                ("Authorization", f"Bearer {peer.import_key}"),
                ("Content-Type", "application/json"),
            ),
        )
    except OutboundFailed as exc:
        IRX_FORWARDED.inc_tuple(("out", "lock_failed"))
        return LockMiss(f"the quote got no answer within {timeout:g}s ({exc})")
    if answer.status != 200:
        IRX_FORWARDED.inc_tuple(("out", "lock_refused"))
        return LockMiss(f"the quote was answered {answer.status}")
    try:
        doc = strict_json(answer.body, "quote")
    except JwsRefused:
        IRX_FORWARDED.inc_tuple(("out", "lock_refused"))
        return LockMiss("the quote's answer is not a JSON document")
    lock = doc.get("price_lock") if isinstance(doc, dict) else None
    token = lock.get("token") if isinstance(lock, dict) else None
    if not isinstance(token, str) or not 0 < len(token) <= HEADER_MAX:
        IRX_FORWARDED.inc_tuple(("out", "lock_none"))
        return LockMiss("the quote's answer carries no lock token")
    if not token.isascii() or not token.isprintable() or " " in token:
        # It goes into the request head as a header value: visible ASCII only.
        IRX_FORWARDED.inc_tuple(("out", "lock_refused"))
        return LockMiss("the quote's lock token is not a header value")
    prices = _prices(doc.get("prices") if isinstance(doc, dict) else None)
    if prices is None:
        IRX_FORWARDED.inc_tuple(("out", "lock_refused"))
        return LockMiss("the quote's lock carries no prices")
    IRX_FORWARDED.inc_tuple(("out", "locked"))
    return PeerLock(token, prices)
