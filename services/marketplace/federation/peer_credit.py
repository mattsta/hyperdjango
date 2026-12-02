"""How much this router may owe a peer router: the outbound credit line.

A peer's offers are sold here under its PEER provider, so what this router
owes the peer is that provider's payable (and its dispute reserve — money
held back is still owed), kept per currency by the journals' triggers
(:class:`~services.marketplace.models.PayableBalance`): a few rows, however
long the history. The operator states how far that may run
(:func:`set_peer_credit`, a :class:`~services.marketplace.models.
PeerCreditLine` interval ledger keyed by peer and currency — what was
prepaid at the peer, or what the agreement allows; every limit kept with
who set it and why). A peer with no line in force in a currency is not
managed there.

The check (:func:`blocked_providers`) is the platform's credit rule: usage
is not held back request by request (it accrues as it is rated); once what
this router owes a peer has REACHED its line, the accept routes no further
request to that peer's offers — they are left out of the route, and a
request no other offer can serve is refused ``peer_credit`` (409). Raising
the line (after a top-up) opens it again.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.database import Database
from hyperdjango.locks import locked_key
from services.marketplace.models import (
    PayableBalance,
    PeerCreditLine,
    PeerRouter,
)

PEER_CREDIT_NS = "irx_peer_credit"
REASON_MAX = 200

_OWED_SQL = (
    f"SELECT coalesce(sum(balance), 0) FROM {PayableBalance._meta.table} "
    "WHERE org_id = $1 AND currency = $2"
)
"""A provider organization's payable balance in one currency (debits less
credits: what it is owed is its negative), its shards summed."""

_OWED_BY_ORG_SQL = (
    f"SELECT org_id, coalesce(sum(balance), 0) AS balance "
    f"FROM {PayableBalance._meta.table} "
    "WHERE org_id = ANY($1) AND currency = $2 GROUP BY org_id"
)
""":data:`_OWED_SQL` for several organizations at once."""


class PeerCreditRefused(ValueError):
    """A peer credit limit that cannot be set as stated (400)."""


@dataclass(frozen=True, slots=True)
class PeerExposure:
    """What this router owes a peer in one currency, and the line in force
    (``None``: not managed)."""

    peer_id: int
    currency: str
    owed: Decimal
    limit: Decimal | None

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.owed >= self.limit


async def set_peer_credit(
    peer_id: int,
    currency: str,
    limit: Decimal | None,
    *,
    by: int | None,
    reason: str,
    db: Database,
) -> PeerCreditLine | None:
    """Set how much this router may owe ``peer_id`` in ``currency`` from now
    — ``None`` ends the line (not managed). The new line, or ``None``."""
    if len(currency) != 3 or not currency.isascii() or not currency.isupper():
        raise PeerCreditRefused("currency is a three-letter code")
    why = reason.strip()[:REASON_MAX]
    if not why:
        raise PeerCreditRefused("a peer credit line states its reason")
    if limit is not None and (not limit.is_finite() or limit < 0):
        raise PeerCreditRefused("a peer credit limit is a non-negative amount")
    key = {"peer_id": peer_id, "currency": currency}
    async with db.transaction():
        await locked_key(db, PEER_CREDIT_NS, peer_id, currency)
        # The ledger's held instant once the key is held: the clock the line
        # is judged by (every accept reads the lines in force at its
        # utc_now()), never before the key's latest recorded write.
        at = await PeerCreditLine.held_now(key, db=db)
        await PeerCreditLine.close(
            key,
            at=at,
            by=by,
            reason=why,
            db=db,
        )
        if limit is None:
            return None
        return await PeerCreditLine.open(
            key,
            valid_from=at,
            valid_until=None,
            db=db,
            limit=limit,
            set_by=by,
            set_reason=why,
        )


async def peer_exposure(
    peer: PeerRouter, currency: str, at: datetime, db: Database
) -> PeerExposure:
    """What this router owes ``peer`` in ``currency`` at ``at``, and its line."""
    balance = await db.query_val(_OWED_SQL, peer.org_id, currency)
    line = (
        await PeerCreditLine.objects.using(db)
        .filter(peer_id=peer.id, currency=currency)
        .current(at)
        .first()
    )
    return PeerExposure(
        peer.id, currency, -Decimal(balance), None if line is None else line.limit
    )


async def blocked_providers(
    provider_ids: set[int], currency: str, at: datetime, db: Database
) -> frozenset[int]:
    """Of ``provider_ids``, the peer providers whose peer's line in
    ``currency`` has been reached (module docstring) — the peers, their
    lines and what is owed each read once for all of them, never per peer
    (this runs on every accept)."""
    peers = (
        await PeerRouter.objects.using(db)
        .filter(provider_id__in=sorted(provider_ids))
        .all()
    )
    if not peers:
        return frozenset()
    limits = {
        line.peer_id: line.limit
        for line in await PeerCreditLine.objects.using(db)
        .filter(peer_id__in=sorted(p.id for p in peers), currency=currency)
        .current(at)
        .all()
    }
    managed = [p for p in peers if p.id in limits]
    if not managed:
        return frozenset()
    owed = {
        int(str(row["org_id"])): -Decimal(str(row["balance"]))
        for row in await db.query(
            _OWED_BY_ORG_SQL, sorted({p.org_id for p in managed}), currency
        )
    }
    return frozenset(
        p.provider_id
        for p in managed
        if p.provider_id is not None and owed.get(p.org_id, Decimal(0)) >= limits[p.id]
    )
