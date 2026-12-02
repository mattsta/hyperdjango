"""Usage receipts between routers: what a forwarded request used, signed by the router that served it.

**Serving side.** A router answering a request a peer forwarded
(:class:`~.forwarding.InboundHop`) signs, with the answer, an
``irx-usage+jws`` receipt (:func:`sign_receipt`) over what it took as the
request's usage: its router id, its request, the peer's request id
(``IRX-Request-Id``), the idempotency key it came with, the quantities as
the upstream reported them (integers, by metric code), the output facts and
``finality: provisional``. It travels in the answer's body — a top-level
``irx_usage`` member of a non-streamed answer, a last event
``{"irx_usage": …}`` before ``[DONE]`` of a streamed one (no ``choices``: a
client is never shown it). When the request's usage later becomes final on
other numbers (its provider's report, an accepted issue), the job
:func:`push_final_receipts` sends a ``final`` receipt of those numbers to
the peer's ``/irx/v1/receipts`` (the JWS is its own authentication, as a
wake's is), once per new final usage record: each peer's due rows are
selected in SQL (the latest final record of the request newer than the one
last considered), so every forwarded request in the keep is reached however
many there are. It is marked sent when the peer answers 202 (taken) or 409
(refused for good — reconciliation shows the difference); anything else is
tried again next run.

**Consuming side.** The gateway hands the receipt of an answer it relayed
from a peer to :func:`take_receipt`: verified with the peer's keys, of the
peer's router, for OUR request (``irx_request_id``). A ``provisional``
receipt is kept as evidence only — its numbers are the ones the answer
carried, which this router's own trailer already recorded — so the peer's
FINAL numbers are the first report of the peer provider: ingested
(:func:`~services.marketplace.reports.ingest_provider_report`, generation
``irx:<peer request>:final:<digest of its numbers>`` — each correction its
own generation) and the settlement rules decide: before the request's
report deadline it is FINAL at once (the trailer superseded), after it (or
after a final already stood) a differing one is held DISPUTED under an
issue. Every receipt the gateway relayed is kept (:class:`~services.
marketplace.models.UsageReceipt`, its token the evidence): ``taken``,
``invalid`` (did not verify or names another request — the trailer stands
alone) or ``refused`` (the report verb refused its numbers). A PUSHED
receipt that does not verify is counted and answered 401 and nothing is
kept (anyone may post there; a forged token earns no row), and the endpoint
admits at most :data:`RECEIPTS_PER_MINUTE` a minute per peer before it
verifies anything; a taken one is answered 202, a refused one 409. Counted
by direction and result.

What the peer BILLS is not in a receipt: this router rates the usage with
its own frozen card (the peer owed the card's provider side), and a peer
billing otherwise is found by reconciling its signed statement (FED-5b).
"""

import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.canonical import content_digest, jcs
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.jws import JwsRefused, b64url_decode, load_keyring, strict_json
from hyperdjango.keybuilder import injective_join
from hyperdjango.logging import logger
from hyperdjango.native import sha256_hex
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.ratelimit import admit
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.units import UnitError
from hyperdjango.write_authority import authority_objects
from services.marketplace.federation.forwarding import (
    InboundHop,
    final_considered,
    ours,
)
from services.marketplace.federation.identity import PURPOSE, target_policy
from services.marketplace.federation.peers import verify_from_peer
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    IRX_INBOUND_KEEP,
    InferenceRequest,
    PeerRouter,
    PeerState,
    Provider,
    ReceiptStatus,
    RequestSnapshot,
    UsageFinality,
    UsageReceipt,
)
from services.marketplace.policy import PolicyRefused
from services.marketplace.reports import ProviderReport, ReportRefused
from services.marketplace.traffic import RequestClosed, UsageConflict

_THIS = sys.modules[__name__]

RECEIPT_TYPE = "irx-usage+jws"
RECEIPTS_PATH = "/irx/v1/receipts"
RECEIPT_MAX_BYTES = 8 * 1024
RECEIPT_MAX_METRICS = 32
RECEIPT_FIELD = "irx_usage"
"""The answer's member (non-streamed) or event key (streamed) it travels in."""
PUSH_TIMEOUT = 5.0
PUSH_BATCH = 200
RECEIPTS_PER_MINUTE = 600
"""The most pushed receipts one peer may post a minute (before any is
verified)."""


class ReceiptRefused(HTTPException):
    """A pushed receipt this router does not take — its status names why."""


IRX_RECEIPTS = CounterVec(
    "hyperdjango_marketplace_irx_receipts_total",
    "Usage receipts between routers, by direction (signed, pushed, taken) and result",
    ["direction", "result"],
)

Ingest = Callable[[Provider, ProviderReport], Awaitable[None]]
"""The provider-report verb with the application's rater and meter engine."""


def usage_digest(metrics: Mapping[str, int]) -> str:
    """The digest of a receipt's numbers (what the peer last received)."""
    return content_digest(dict(metrics))


async def sign_receipt(
    hop: InboundHop,
    request_uid: str,
    metrics: Mapping[str, int],
    facts: Mapping[str, str],
    finality: str,
    db: Database,
) -> str:
    """The ``irx-usage+jws`` receipt of request ``request_uid`` a peer
    forwarded (module docstring); ``""`` when this router has no key to sign
    with (the peer then has the trailer alone)."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError:
        IRX_RECEIPTS.inc_tuple(("signed", "no_key"))
        return ""
    IRX_RECEIPTS.inc_tuple(("signed", finality))
    return ring.sign(
        jcs(
            {
                "irx": "1.0",
                "router": ours(),
                "request": request_uid,
                "irx_request_id": hop.request_id,
                "idempotency_key": hop.idempotency_key,
                "metrics": dict(metrics),
                "facts": dict(facts),
                "finality": finality,
                "at": at.isoformat(),
            }
        ),
        at=at,
        headers={"typ": RECEIPT_TYPE},
    )


@dataclass(frozen=True, slots=True)
class ReceiptTaken:
    status: ReceiptStatus
    refusal: str


async def _keep(
    peer: PeerRouter,
    request_uid: str,
    peer_request: str,
    finality: str,
    status: ReceiptStatus,
    refusal: str,
    metrics: Mapping[str, int],
    token: str,
    db: Database,
    served_us: int | None = None,
) -> ReceiptTaken:
    await (
        authority_objects(UsageReceipt, _THIS)
        .using(db)
        .bulk_create(
            [
                UsageReceipt(
                    request_uid=request_uid[:40],
                    peer_id=peer.id,
                    peer_request_uid=peer_request[:64],
                    finality=finality[:16],
                    status=status,
                    refusal=refusal[:200],
                    metrics=dict(metrics),
                    served_us=served_us,
                    digest=sha256_hex(token.encode()),
                    jws=token[:RECEIPT_MAX_BYTES],
                )
            ],
            ignore_conflicts=True,
        )
    )
    IRX_RECEIPTS.inc_tuple(("taken", status.value))
    return ReceiptTaken(status, refusal)


def _metrics(doc: JSONValue) -> dict[str, int] | None:
    if not isinstance(doc, dict) or not 0 < len(doc) <= RECEIPT_MAX_METRICS:
        return None
    found: dict[str, int] = {}
    for code, value in doc.items():
        if (
            not 0 < len(code) <= 100
            or not isinstance(value, int)
            or isinstance(value, bool)
            or not 0 <= value < 2**53
        ):
            return None
        found[code] = value
    return found


SERVED_FACT = "served_us"
"""The receipt fact naming how long the serving router took (µs)."""


def _served_us(doc: JSONValue) -> int | None:
    """A receipt's :data:`SERVED_FACT`: ASCII digits, at most a day."""
    value = doc.get(SERVED_FACT) if isinstance(doc, dict) else None
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    if len(value) > 12 or int(value) > 86_400_000_000:
        return None
    return int(value)


def _facts(doc: JSONValue) -> dict[str, str]:
    if not isinstance(doc, dict):
        return {}
    return {
        k[:100]: v[:200]
        for k, v in list(doc.items())[:RECEIPT_MAX_METRICS]
        if isinstance(v, str)
    }


def _invalid_pushed(why: str) -> ReceiptRefused:
    IRX_RECEIPTS.inc_tuple(("pushed_in", "invalid"))
    return ReceiptRefused(401, f"the receipt does not verify: {why[:120]}")


async def take_receipt(
    peer: PeerRouter,
    request_uid: str,
    token: str,
    ingest: Ingest,
    db: Database,
    *,
    pushed: bool = False,
) -> ReceiptTaken:
    """Take ``peer``'s receipt ``token`` for our request ``request_uid``
    (module docstring). A ``pushed`` one that does not verify is
    :class:`ReceiptRefused` (401) and leaves no row."""
    if len(token) > RECEIPT_MAX_BYTES:
        if pushed:
            raise _invalid_pushed("too large")
        return await _keep(
            peer, request_uid, "", "", ReceiptStatus.INVALID, "too large", {}, token, db
        )
    try:
        verified = await verify_from_peer(token, peer.id, db)
        doc = verified.json()
    except JwsRefused as exc:
        if pushed:
            raise _invalid_pushed(str(exc)) from None
        return await _keep(
            peer,
            request_uid,
            "",
            "",
            ReceiptStatus.INVALID,
            f"signature: {exc}",
            {},
            token,
            db,
        )
    peer_request = doc.get("request") if isinstance(doc, dict) else None
    finality = doc.get("finality") if isinstance(doc, dict) else None
    metrics = _metrics(doc.get("metrics")) if isinstance(doc, dict) else None
    if (
        verified.header.get("typ") != RECEIPT_TYPE
        or not isinstance(doc, dict)
        or doc.get("router") != peer.router_id
        or doc.get("irx_request_id") != request_uid
        or not isinstance(peer_request, str)
        or not 0 < len(peer_request) <= 64
        or finality not in ("provisional", "final")
        or metrics is None
    ):
        if pushed:
            raise _invalid_pushed("not a receipt of this peer for this request")
        return await _keep(
            peer,
            request_uid,
            str(peer_request)[:64] if peer_request else "",
            str(finality)[:16] if finality else "",
            ReceiptStatus.INVALID,
            "not a receipt of this peer for this request",
            {},
            token,
            db,
        )
    if finality == "provisional":
        # Evidence only: the answer's own numbers, which the trailer already
        # recorded; the peer provider's first report is its final one.
        return await _keep(
            peer,
            request_uid,
            peer_request,
            finality,
            ReceiptStatus.TAKEN,
            "",
            metrics,
            token,
            db,
            served_us=_served_us(doc.get("facts")),
        )
    provider = await Provider.objects.using(db).filter(id=peer.provider_id).first()
    generation = f"irx:{peer_request}:final:{usage_digest(metrics)[:16]}"
    try:
        await ingest(
            provider,
            ProviderReport(
                request_uid=request_uid,
                generation_id=generation,
                metrics=metrics,
                facts=_facts(doc.get("facts")),
            ),
        )
    except (
        ReportRefused,
        UsageConflict,
        MarketNotFound,
        RequestClosed,
        PolicyRefused,
        UnitError,
    ) as exc:
        return await _keep(
            peer,
            request_uid,
            peer_request,
            finality,
            ReceiptStatus.REFUSED,
            str(exc),
            metrics,
            token,
            db,
        )
    return await _keep(
        peer,
        request_uid,
        peer_request,
        finality,
        ReceiptStatus.TAKEN,
        "",
        metrics,
        token,
        db,
    )


async def receive_receipt(body: bytes, ingest: Ingest, db: Database) -> ReceiptTaken:
    """A peer's pushed receipt (``POST /irx/v1/receipts``): the JWS is its
    own authentication — the router it names chooses the keys, the request
    of ours it names the row, and :func:`take_receipt` verifies both. 403
    for a router this router does not import from, 404 for no request of
    ours sold on that peer, 400 for what is not a compact JWS."""
    if len(body) > RECEIPT_MAX_BYTES:
        raise HTTPException(400, f"a receipt is at most {RECEIPT_MAX_BYTES} bytes")
    try:
        token = body.decode("ascii").strip()
        parts = token.split(".")
        claimed = (
            strict_json(b64url_decode(parts[1]), "receipt") if len(parts) == 3 else None
        )
    except UnicodeDecodeError, JwsRefused:
        raise HTTPException(400, "a receipt is a compact JWS") from None
    if not isinstance(claimed, dict):
        raise HTTPException(400, "a receipt is a compact JWS")
    router = claimed.get("router")
    named = claimed.get("irx_request_id")
    peer = (
        None
        if not isinstance(router, str)
        else await PeerRouter.objects.using(db)
        .filter(router_id=router, state=PeerState.ACTIVE, provider_id__isnull=False)
        .first()
    )
    if peer is None:
        raise HTTPException(403, "not an active peer this router imports from")
    admission = await admit(
        injective_join(["irx-receipts", str(peer.id)]), RECEIPTS_PER_MINUTE, 60
    )
    if not admission.allowed:
        IRX_RECEIPTS.inc_tuple(("pushed_in", "limited"))
        raise ReceiptRefused(429, f"at most {RECEIPTS_PER_MINUTE} receipts a minute")
    request_row = (
        None
        if not isinstance(named, str) or not 0 < len(named) <= 40
        else await InferenceRequest.objects.using(db).filter(uid=named).first()
    )
    snapshot = (
        None
        if request_row is None
        else await RequestSnapshot.objects.using(db)
        .filter(request_id=request_row.id)
        .first()
    )
    if snapshot is None or snapshot.provider_id != peer.provider_id:
        raise HTTPException(404, "no request of this router on that peer")
    return await take_receipt(peer, request_row.uid, token, ingest, db, pushed=True)


# ── The serving side's final receipts ────────────────────────────────────────


_DUE = f"""
SELECT i.id, i.idempotency_key, i.peer_request_id, i.request_uid, i.path,
       i.hop_limit, i.deadline, i.receipt_digest, u.id AS record_id,
       u.reported
FROM irx_inbound_requests i
JOIN mkt_requests r ON r.uid = i.request_uid
JOIN LATERAL (
    SELECT id, reported FROM mkt_usage_records
    WHERE request_id = r.id AND finality = '{UsageFinality.FINAL.value}'
    ORDER BY id DESC LIMIT 1
) u ON true
WHERE i.peer_id = $1 AND i.request_uid <> '' AND i.created_at >= $2
  AND u.id > i.final_record_id
ORDER BY i.id
LIMIT $3
"""
"""A peer's forwarded requests whose latest FINAL usage record is newer
than the one last considered for it — the rows a push is due for."""


@dataclass(frozen=True, slots=True)
class _DueRow:
    """One row :data:`_DUE` selected."""

    idempotency_key: str
    peer_request_id: str
    request_uid: str
    path: tuple[str, ...]
    hop_limit: int
    deadline: datetime | None
    receipt_digest: str
    record_id: int
    reported: dict[str, int]

    @classmethod
    def of(cls, row: Mapping[str, JSONValue | datetime | None]) -> _DueRow:
        reported = row["reported"]
        path = row["path"]
        deadline = row["deadline"]
        return cls(
            str(row["idempotency_key"]),
            str(row["peer_request_id"]),
            str(row["request_uid"]),
            tuple(str(p) for p in path) if isinstance(path, list) else (),
            int(str(row["hop_limit"])),
            deadline if isinstance(deadline, datetime) else None,
            str(row["receipt_digest"]),
            int(str(row["record_id"])),
            {str(k): int(str(v)) for k, v in reported.items()}
            if isinstance(reported, dict)
            else {},
        )


async def push_final_receipts(db: Database) -> int:
    """Send a ``final`` receipt for every forwarded request whose final
    usage differs from what was last sent (module docstring); how many the
    peers took. A push that fails is tried again next run; a peer that does
    not answer is left for the next run whole."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    pushed = 0
    for peer in (
        await PeerRouter.objects.using(db)
        .filter(state=PeerState.ACTIVE)
        .order_by("id")
        .all()
    ):
        for raw in await db.query(_DUE, peer.id, at - IRX_INBOUND_KEEP, PUSH_BATCH):
            outcome = await _push_one(peer, _DueRow.of(raw), db)
            if outcome is None:
                break
            pushed += outcome
    return pushed


async def _push_one(peer: PeerRouter, row: _DueRow, db: Database) -> int | None:
    """Push one due row's final receipt: 1 taken, 0 not needed or refused
    for good (both recorded as considered), ``None`` when the peer did not
    answer (left, and the peer's other rows too, for the next run)."""
    final = row.reported
    digest = usage_digest(final)
    key = row.idempotency_key
    record_id = row.record_id
    sent = row.receipt_digest
    if digest == sent:
        await final_considered(peer.id, key, record_id, sent, db)
        return 0
    hop = InboundHop(
        peer=peer,
        request_id=row.peer_request_id,
        path=row.path,
        hop_limit=row.hop_limit,
        deadline=row.deadline,
        offer_id=None,
        price_lock="",
        idempotency_key=key,
    )
    token = await sign_receipt(hop, row.request_uid, final, {}, "final", db)
    if not token:
        return None
    try:
        answer = await request(
            "POST",
            f"{peer.base_url}{RECEIPTS_PATH}",
            policy=target_policy(),
            max_bytes=4096,
            timeout_seconds=PUSH_TIMEOUT,
            body=token.encode("ascii"),
            headers=(("Content-Type", "application/jose"),),
        )
    except OutboundFailed as exc:
        IRX_RECEIPTS.inc_tuple(("pushed", "failed"))
        logger.info(
            "irx: final receipt to {peer} failed: {why}", peer=peer.router_id, why=exc
        )
        return None
    if answer.status == 409:
        IRX_RECEIPTS.inc_tuple(("pushed", "refused"))
        await final_considered(peer.id, key, record_id, sent, db)
        return 0
    if answer.status != 202:
        IRX_RECEIPTS.inc_tuple(("pushed", "failed"))
        return None
    await final_considered(peer.id, key, record_id, digest, db)
    IRX_RECEIPTS.inc_tuple(("pushed", "taken"))
    return 1
