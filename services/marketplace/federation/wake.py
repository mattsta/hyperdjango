"""Wakes: a router telling its import peers that their feed moved.

A consumer pulls every peer's feed each minute; a wake makes it pull one
peer now. After an export run appended to feeds (:func:`send_wakes`), the
exporter POSTs to the ``wake`` endpoint each reader of a feed that moved
advertises — the peer whose own feed it is, and for the public feed every
active peer without a feed of its own — a compact JWS (``typ:
irx-wake+jws``) naming this router, the feed and the instant, over the
SSRF-pinned client, bounded and fire-and-forget: a wake not delivered is
counted, and the minute's pull is the safety net.

The wake names the router it is for (``to``): a consumer takes a wake
(:func:`receive_wake`) addressed to itself — one replayed at another router
is refused — from an active peer it imports from, verified with that peer's
keys (the router the unverified payload names only chooses the keys; the
signature decides), issued within
:data:`WAKE_FRESH` of now and at most :data:`WAKE_PER_MINUTE` a minute per
peer (the platform limiter) — then the caller queues a pull of that peer.
Everything else is refused by name: an unknown router (403), a token that
does not verify or is not a wake (401), a stale one (400), too many (429).
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from hyperdjango.canonical import jcs
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.jws import (
    JwsRefused,
    SigningKeyring,
    b64url_decode,
    load_keyring,
    strict_json,
)
from hyperdjango.keybuilder import injective_join
from hyperdjango.logging import logger
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.ratelimit import admit
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from services.marketplace.federation.export import feeds_in_force, peer_feed
from services.marketplace.federation.identity import (
    HOST,
    PURPOSE,
    router_id_of,
    target_policy,
)
from services.marketplace.federation.peers import verify_from_peer
from services.marketplace.models import PUBLIC_FEED, PeerRouter, PeerState

WAKE_TYPE = "irx-wake+jws"
WAKE_PATH = "/irx/v1/wake"
"""Where a router takes wakes (its identity's ``wake`` endpoint)."""
WAKE_MAX_BYTES = 4096
"""The largest wake a router takes."""
WAKE_FRESH = timedelta(minutes=5)
"""How far from now a wake's instant may be."""
WAKE_PER_MINUTE = 30
"""Wakes one peer may send a minute."""
WAKE_TIMEOUT = 5.0
"""Seconds one wake may take to deliver."""

IRX_WAKES = CounterVec(
    "hyperdjango_marketplace_irx_wakes_total",
    "Feed wakes, by direction (sent, received) and result",
    ["direction", "result"],
)


class WakeRefused(HTTPException):
    """A wake this router does not take — its status names why."""


def _payload(token: str) -> dict[str, JSONValue]:
    """The router a token names, read before it is verified (only to choose
    the keys that verify it)."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        doc = strict_json(b64url_decode(parts[1]), "wake")
    except JwsRefused, ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


async def receive_wake(body: bytes, db: Database) -> int:
    """The id of the peer whose wake ``body`` is (module docstring) — or
    :class:`WakeRefused`."""
    if len(body) > WAKE_MAX_BYTES:
        IRX_WAKES.inc_tuple(("received", "bounds"))
        raise WakeRefused(400, f"a wake is at most {WAKE_MAX_BYTES} bytes")
    try:
        token = body.decode("ascii").strip()
    except UnicodeDecodeError:
        IRX_WAKES.inc_tuple(("received", "bounds"))
        raise WakeRefused(400, "a wake is a compact JWS") from None
    router = _payload(token).get("router")
    peer = (
        None
        if not isinstance(router, str)
        else await PeerRouter.objects.using(db)
        .filter(router_id=router, state=PeerState.ACTIVE, provider_id__isnull=False)
        .first()
    )
    if peer is None:
        IRX_WAKES.inc_tuple(("received", "unknown"))
        raise WakeRefused(403, "not an active peer this router imports from")
    try:
        verified = await verify_from_peer(token, peer.id, db)
    except JwsRefused:
        IRX_WAKES.inc_tuple(("received", "signature"))
        raise WakeRefused(401, "the wake does not verify") from None
    doc = verified.json()
    if verified.header.get("typ") != WAKE_TYPE or not isinstance(doc, dict):
        IRX_WAKES.inc_tuple(("received", "signature"))
        raise WakeRefused(401, "not an irx wake")
    if doc.get("to") != router_id_of(str(get_setting(HOST))):
        IRX_WAKES.inc_tuple(("received", "misaddressed"))
        raise WakeRefused(401, "a wake for another router")
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    stated = doc.get("at")
    try:
        when = datetime.fromisoformat(stated) if isinstance(stated, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None or abs(at - when) > WAKE_FRESH:
        IRX_WAKES.inc_tuple(("received", "stale"))
        raise WakeRefused(400, "a wake states when it was sent, within 5 minutes")
    admission = await admit(
        injective_join(["irx-wake", str(peer.id)]), WAKE_PER_MINUTE, 60
    )
    if not admission.allowed:
        IRX_WAKES.inc_tuple(("received", "limited"))
        raise WakeRefused(429, f"at most {WAKE_PER_MINUTE} wakes a minute")
    IRX_WAKES.inc_tuple(("received", "accepted"))
    return peer.id


async def _wake(
    peer: PeerRouter, feed: str, ring: SigningKeyring, ours: str, at: datetime
) -> bool:
    endpoints = peer.identity_doc.get("endpoints")
    url = endpoints.get("wake") if isinstance(endpoints, dict) else None
    if not isinstance(url, str):
        IRX_WAKES.inc_tuple(("sent", "no_endpoint"))
        return False
    token = ring.sign(
        jcs(
            {
                "irx": "1.0",
                "router": ours,
                "to": peer.router_id,
                "feed": feed,
                "at": at.isoformat(),
            }
        ),
        at=at,
        headers={"typ": WAKE_TYPE},
    )
    try:
        answer = await request(
            "POST",
            url,
            policy=target_policy(),
            max_bytes=4096,
            timeout_seconds=WAKE_TIMEOUT,
            body=token.encode("ascii"),
            headers=(("Content-Type", "application/jose"),),
        )
    except OutboundFailed as exc:
        IRX_WAKES.inc_tuple(("sent", "failed"))
        logger.info("irx: wake of {peer} failed: {why}", peer=peer.router_id, why=exc)
        return False
    if answer.status != 202:
        IRX_WAKES.inc_tuple(("sent", "refused"))
        return False
    IRX_WAKES.inc_tuple(("sent", "delivered"))
    return True


async def send_wakes(moved: Sequence[str], db: Database) -> int:
    """Wake every reader of a feed in ``moved`` (module docstring); how many
    wakes were delivered."""
    host = str(get_setting(HOST))
    if not moved or not host:
        return 0
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError:
        return 0
    ours = router_id_of(host)
    # The keyring is judged at the database's clock, the export policies at
    # the platform's (their ledger's, held_now).
    own_feeds = {
        f.name for f in await feeds_in_force(utc_now(), db) if f.peer is not None
    }
    delivered = 0
    for peer in (
        await PeerRouter.objects.using(db)
        .filter(state=PeerState.ACTIVE)
        .order_by("id")
        .all()
    ):
        feed = peer_feed(peer.id)
        if feed not in own_feeds:
            feed = PUBLIC_FEED
        if feed in moved and await _wake(peer, feed, ring, ours, at):
            delivered += 1
    return delivered
