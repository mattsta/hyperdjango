"""Price locks: a quoted spot ask, guaranteed to the organization for a short while.

A spot ask moves every few minutes; a customer that quoted a price and
accepts a moment later must not find the price moved under it (spec H15).
``POST /api/quote`` with ``lock: true`` answers, beside every line priced at
a spot ask, a **price lock**: a stateless token signed by the platform
(:class:`~hyperdjango.signing.TokenEngine`, keys derived for
``mkt:spot-lock`` from the deployment's session secrets — any process
verifies what another issued) naming the organization, the key it was quoted
by (0: a session), the offer, the tick and a digest of the tick's prices,
and when it expires: the platform's clock at the quote plus the lock TTL the
offer's spot policy states (at most 120 s, a CHECK on the policy).

An accept carrying the lock (``price_lock``) is routed to that offer only,
priced at the LOCKED tick even when a newer one is in force (the view's
``locked`` asks, :func:`~services.marketplace.market.quote_in_view`), and
freezes the lock's id on the snapshot. It is refused 409
``price_lock_invalid`` — never re-priced silently — naming why: the token is
not one the platform signed or was altered (``malformed``), it was quoted for
another organization or key (``foreign``), it expired by the platform's
clock (``expired``), its tick is gone or its prices differ from the digest
(``tick``), or its offer is no longer live, no longer passes the customer's
policy and bids, or the policy its tick was posted under is no longer in
force or is suspended by the operator (``offer``) — checked when the accept
starts and again in its admission transaction. A lock is issued only on an
ask the tables still hold in force now (never the
board's, which may be a second stale). A lock is not single-use and holds
no inventory: it is a price guarantee for its TTL, to its organization.

Every lock issued, honoured and refused is counted
(``hyperdjango_marketplace_spot_locks_total{result}``).

Usage:
    locks = await lock_lines(lines, org_id=org, key_id=key, db=db)
    lock, ask = await locked_ask(token, org_id=org, key_id=key, db=db)
"""

import functools
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hyperdjango.canonical import content_digest
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.native import sha256_hex_truncated
from hyperdjango.signing import SESSION_SECRETS, TokenEngine, derived_token_engine
from hyperdjango.types import JSONValue
from services.marketplace.market import QuoteLine
from services.marketplace.models import SpotPolicy, SpotTick
from services.marketplace.observability import SPOT_LOCKS, SpotLockResult
from services.marketplace.spot_ask import (
    SpotAsk,
    SpotPrices,
    fresh_states,
    same_ask,
    tick_ask,
)

LOCK_CONTEXT = "mkt:spot-lock"
"""What the lock's signing keys are derived for — one secret never signs a
lock and a session cookie alike."""

MAX_LOCK_CHARS = 512
"""The longest lock token an accept reads (one the platform issued is well
under it)."""


class PriceLockInvalid(ValueError):
    """A price lock an accept cannot honour (409; ``errors.
    price_lock_invalid`` names why — :class:`SpotLockResult`)."""

    def __init__(self, message: str, reason: SpotLockResult) -> None:
        ValueError.__init__(self, message)
        self.reason = reason
        self.errors = {"price_lock_invalid": [reason.value]}


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, PriceLockInvalid) else {}


register_exception_status(PriceLockInvalid, 409, safe_detail=True, errors=_errors)


@functools.cache
def lock_engine() -> TokenEngine:
    """The engine every lock is signed and verified with: keys derived for
    :data:`LOCK_CONTEXT` from the session secrets (newest first — a rotation
    keeps verifying the locks of the one before for their few seconds)."""
    return derived_token_engine(SESSION_SECRETS, LOCK_CONTEXT)


def prices_digest(prices: SpotPrices) -> str:
    """A digest of a tick's prices — the customer's ask and the provider's —
    in canonical form: what a lock names, so a tick whose prices are not the
    locked ones is never priced under the lock."""
    return content_digest(
        {"c": prices.prices_json(), "p": prices.provider_prices_json()}, length=16
    )


def lock_id(token: str) -> str:
    """The id a snapshot freezes for the lock it honoured (a digest of the
    token: the token itself is a bearer of the guarantee, not stored)."""
    return sha256_hex_truncated(token.encode(), 32)


@dataclass(frozen=True, slots=True)
class PriceLock:
    """One price lock: the organization and key it was quoted for (0: a
    session), the offer and tick it locks, the digest of the tick's prices,
    when it expires (the platform's clock), and the signed token."""

    org_id: int
    key_id: int
    offer_id: int
    tick_id: int
    digest: str
    expires_at: datetime
    token: str

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "token": self.token,
            "offer_id": self.offer_id,
            "tick_id": self.tick_id,
            "expires_at": self.expires_at.isoformat(),
        }


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)

MAX_EXPIRY_MS = (datetime(9999, 12, 31, tzinfo=UTC) - _EPOCH) // _MS
"""The latest expiry a lock may state (a token past it is not a lock)."""


def expiry_ms(expires_at: datetime) -> int:
    """``expires_at`` as whole milliseconds since the epoch, rounded UP — a
    lock is never shortened below the TTL the policy promises (whole seconds
    cut a 1 s lock by up to all of it). Exact integer arithmetic."""
    return -((_EPOCH - expires_at) // _MS)


def expiry_at(ms: int) -> datetime:
    """The instant ``ms`` milliseconds after the epoch."""
    return _EPOCH + ms * _MS


def issue_lock(
    org_id: int, key_id: int | None, offer_id: int, ask: SpotAsk, expires_at: datetime
) -> PriceLock:
    """A signed lock of ``ask`` on ``offer_id`` for ``org_id`` (and its key)
    until ``expires_at``."""
    digest = prices_digest(ask.prices)
    held = 0 if key_id is None else key_id
    token = lock_engine().encode_data(
        {
            "o": org_id,
            "k": held,
            "f": offer_id,
            "t": ask.prices.tick_id,
            "h": digest,
            "xm": expiry_ms(expires_at),
        }
    )
    SPOT_LOCKS.inc_tuple((SpotLockResult.ISSUED.value,))
    return PriceLock(
        org_id,
        held,
        offer_id,
        ask.prices.tick_id,
        digest,
        expiry_at(expiry_ms(expires_at)),
        token,
    )


async def lock_lines(
    lines: Sequence[QuoteLine],
    *,
    org_id: int,
    key_id: int | None,
    db: Database,
) -> dict[int, PriceLock]:
    """A lock for every line of ``lines`` priced at a spot ask that is still
    the ask in force in the tables now (the platform's clock, the one every
    spot instant is written on), by offer id: until that instant plus the
    lock TTL of the policy in force. One fresh read for every line; none
    when no line has an ask."""
    asked = [line for line in lines if line.ask is not None]
    if not asked:
        return {}
    # The one read a guarantee is issued on is the tables now, never the
    # board the quote was priced from: a line whose ask
    # moved since (a decrease, a withdrawal, a suspension) gets no lock.
    fresh = await fresh_states([line.offer_id for line in asked], db)
    out: dict[int, PriceLock] = {}
    for line in asked:
        ask = fresh.ask(line.offer_id)
        terms = fresh.terms(line.offer_id)
        if ask is None or terms is None or not same_ask(ask, line.ask):
            continue
        out[line.offer_id] = issue_lock(
            org_id, key_id, line.offer_id, ask, fresh.at + terms.lock_ttl
        )
    return out


def _refuse(reason: SpotLockResult, message: str) -> PriceLockInvalid:
    SPOT_LOCKS.inc_tuple((reason.value,))
    return PriceLockInvalid(message, reason)


def _whole(value: str | int | float | bool | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def read_lock(token: str) -> PriceLock:
    """``token`` verified and read — refused ``malformed`` when the platform
    did not sign it, it was altered, or it does not say what a lock says."""
    if not token or len(token) > MAX_LOCK_CHARS:
        raise _refuse(SpotLockResult.MALFORMED, "price_lock is not a price lock")
    data = lock_engine().decode_data(token)
    if data is None:
        raise _refuse(
            SpotLockResult.MALFORMED,
            "price_lock is not one the platform signed, or it was altered",
        )
    org_id, key_id, offer_id, tick_id, expires = (
        _whole(data.get("o")),
        _whole(data.get("k")),
        _whole(data.get("f")),
        _whole(data.get("t")),
        _whole(data.get("xm")),
    )
    digest = data.get("h")
    if (
        org_id is None
        or key_id is None
        or offer_id is None
        or tick_id is None
        or expires is None
        or not 0 < expires <= MAX_EXPIRY_MS
        or not isinstance(digest, str)
    ):
        raise _refuse(SpotLockResult.MALFORMED, "price_lock does not name a lock")
    return PriceLock(
        org_id,
        key_id,
        offer_id,
        tick_id,
        digest,
        expiry_at(expires),
        token,
    )


async def locked_ask(
    token: str, *, org_id: int, key_id: int | None, db: Database
) -> tuple[PriceLock, SpotAsk]:
    """The lock ``token`` names and the tick it locks, as an ask — for an
    accept by ``org_id`` with ``key_id``. Refused (:class:`PriceLockInvalid`)
    as the module docstring says: ``malformed``, ``foreign``, ``expired`` by
    the platform's clock, ``tick``."""
    lock = read_lock(token)
    held = 0 if key_id is None else key_id
    if lock.org_id != org_id or lock.key_id != held:
        raise _refuse(
            SpotLockResult.FOREIGN,
            "price_lock was quoted for another organization or key",
        )
    now = utc_now()
    if now >= lock.expires_at:
        raise _refuse(
            SpotLockResult.EXPIRED,
            f"price_lock expired at {lock.expires_at.isoformat()}; quote again",
        )
    tick = (
        await SpotTick.objects.using(db)
        .filter(id=lock.tick_id, offer_id=lock.offer_id)
        .first()
    )
    if tick is None:
        raise _refuse(SpotLockResult.TICK, "the tick price_lock locks is gone")
    policy = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id=lock.offer_id)
        .current(now)
        .first()
    )
    if policy is None or policy.id != tick.policy_id or policy.suspended:
        # The guarantee is the policy's: once the operator suspends the
        # offer's spot price, or the policy it was quoted under ends, no sale
        # is made at the locked ask.
        raise offer_refused(lock)
    ask = tick_ask(tick, policy.currency)
    if prices_digest(ask.prices) != lock.digest:
        raise _refuse(
            SpotLockResult.TICK, "the tick's prices are not the ones price_lock locks"
        )
    return lock, ask


def offer_refused(lock: PriceLock) -> PriceLockInvalid:
    """The refusal of a lock whose offer the accept could not route to: no
    longer live, or no longer within the customer's policy and bids."""
    return _refuse(
        SpotLockResult.OFFER,
        f"offer {lock.offer_id} of price_lock is no longer on sale within this "
        "organization's policy and bids",
    )


def honoured(lock: PriceLock) -> None:
    """Count ``lock`` honoured (by an accept that committed under it)."""
    SPOT_LOCKS.inc_tuple((SpotLockResult.HONOURED.value,))


pin_class(PriceLock)
