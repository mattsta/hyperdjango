"""Settlement between routers: a peer's signed statement, and reconciling ours against it.

Each router keeps its own balanced journal; no journal spans two. The
invariant between them is per request: what this router owes a peer for a
request it forwarded (its payable to the peer's provider) equals what the
peer says this router owes it for that request (its receivable from this
router's organization there), joined by ``IRX-Request-Id``.

**The statement** (:func:`statement_page`, ``GET
/irx/v1/statements/{currency}/{period}``, the peer's organization's key):
for a CLOSED period (409 otherwise — an open period's lines still move),
every request that peer forwarded here with lines in the period and the net
receivable from it (debits less credits on the customer receivable, exact),
keyset-paged by the peer's request id (``?cursor=``, the previous page's
``next_cursor``, at most
:data:`STATEMENT_PAGE` lines), signed as one compact JWS
(``irx-statement+jws``) naming both routers, the currency, the period, the
lines (``results``) and the next page's ``next_cursor``. Only forwarded requests made before the
period ended are read (a later one has no line in it), and the endpoint
admits at most :data:`STATEMENT_PAGES_PER_MINUTE` pages a minute per peer.

**Reconciling** (:func:`irx_reconcile`): the peer's statements of the period
and the two beside it are read (each page verified with the peer's keys, of
the peer's router, about this router, the currency and the period asked —
anything else is refused whole: a request stated twice, a ``next_cursor`` that
does not move past the page's, or more lines than this router has requests
on that peer and a page besides), because one request may be rated just before a period ends
at one router and just after at the other. What this router owes is read
for the same three periods. Then, per request:

* a request this router owes the peer for in the period whose total the
  peer states in none of the three is ``missing_at_peer`` — reported only
  once the NEXT period is closed at the peer (until then it may yet be
  stated there);
* a request the peer states in the period that this router owes nothing
  for, in any period, is ``missing_here``;
* a request both state, whose totals over every period differ, is
  ``amount_mismatch`` (ours and theirs kept).

The period's findings (:class:`~services.marketplace.models.
IrxReconFinding`) are replaced whole, in one transaction, and counted. The
period's close here is never held by them: the dispute reserve on the
peering contract holds the money (M9); the operator reads the findings.
"""

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from hyperdjango.canonical import jcs
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.jws import JwsRefused, load_keyring, strict_json
from hyperdjango.keyset import CURSOR_MAX_LENGTH, decode_boundary, encode_cursor
from hyperdjango.logging import logger
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.pricing import total
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.federation.forwarding import ours
from services.marketplace.federation.identity import PURPOSE, target_policy
from services.marketplace.federation.peers import verify_from_peer
from services.marketplace.models import (
    IRX_INBOUND_KEEP,
    InferenceRequest,
    IrxInboundRequest,
    IrxReconFinding,
    LedgerAccount,
    LedgerEntry,
    PeerRouter,
    ReconFindingKind,
    RequestSnapshot,
)
from services.marketplace.periods import (
    following,
    is_closed,
    last_closed,
    parse_period,
    period_begins,
    period_end,
    period_label,
    preceding,
)
from services.marketplace.rating import account_net

_THIS = sys.modules[__name__]

STATEMENT_TYPE = "irx-statement+jws"
STATEMENT_PAGE = 1000
STATEMENT_MAX_BYTES = 1024 * 1024
FETCH_TIMEOUT = 10.0
MAX_PAGES = 1000
"""The most pages one period's statement is read in (a million requests)."""
STATEMENT_PAGES_PER_MINUTE = 120
"""The most statement pages one peer may ask for a minute."""

IRX_RECONCILED = CounterVec(
    "hyperdjango_marketplace_irx_reconcile_findings_total",
    "Disagreements found reconciling a peer's statements, by kind",
    ["kind"],
)


def statement_path(currency: str, period: date) -> str:
    return f"/irx/v1/statements/{currency}/{period_label(period)}"


class StatementRefused(ValueError):
    """A peer's statement page that may not be read as one (refused whole)."""


# ── The serving side ─────────────────────────────────────────────────────────

ROW_BATCH = 5000
"""Forwarded-request rows a page reads at a time (keyset by the peer's id)."""


async def _lines(
    rows: list[IrxInboundRequest], currency: str, period: date, db: Database
) -> list[dict[str, JSONValue]]:
    """The statement lines of ``rows`` (in their order): each request with
    receivable lines in ``period``, and its net."""
    by_uid = {r.request_uid: r.peer_request_id for r in rows}
    requests = {
        r.id: r.uid
        for r in await InferenceRequest.objects.using(db)
        .filter(uid__in=sorted(by_uid))
        .all()
    }
    entries = (
        await LedgerEntry.objects.using(db)
        .filter(
            request_id__in=sorted(requests),
            currency=currency,
            period_start=period,
            account=LedgerAccount.CUSTOMER_RECEIVABLE,
        )
        .all()
    )
    grouped: dict[int, list[LedgerEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.request_id, []).append(entry)
    return sorted(
        (
            {
                "irx_request_id": by_uid[requests[request_id]],
                "request": requests[request_id],
                "amount": str(account_net(found, LedgerAccount.CUSTOMER_RECEIVABLE)),
            }
            for request_id, found in grouped.items()
        ),
        key=lambda line: str(line["irx_request_id"]),
    )


async def statement_lines(
    peer: PeerRouter, currency: str, period: date, after: str, db: Database
) -> tuple[list[dict[str, JSONValue]], str]:
    """One page of ``peer``'s statement lines of ``period`` past ``after``,
    and the next page's key (``""`` for the last)."""
    lines: list[dict[str, JSONValue]] = []
    cursor = after
    while len(lines) <= STATEMENT_PAGE:
        rows = (
            await IrxInboundRequest.objects.using(db)
            .filter(
                peer_id=peer.id,
                peer_request_id__gt=cursor,
                created_at__lt=period_end(period),
            )
            .exclude(request_uid="")
            .order_by("peer_request_id")
            .limit(ROW_BATCH)
            .all()
        )
        if not rows:
            break
        cursor = rows[-1].peer_request_id
        lines.extend(await _lines(rows, currency, period, db))
    page = lines[:STATEMENT_PAGE]
    following_key = (
        str(page[-1]["irx_request_id"]) if len(lines) > STATEMENT_PAGE else ""
    )
    return page, following_key


async def sign_statement(
    peer: PeerRouter,
    currency: str,
    period: date,
    lines: list[dict[str, JSONValue]],
    next_cursor: str | None,
    db: Database,
) -> str:
    """A statement page, signed by this router (503 with no key): its lines
    under ``results`` and the cursor of the next page (null on the last)."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError:
        raise HTTPException(503, "this router has no signing key") from None
    doc: dict[str, JSONValue] = {
        "irx": "1.0",
        "router": ours(),
        "peer": peer.router_id,
        "currency": currency,
        "period": period_label(period),
        "results": lines,
        "next_cursor": next_cursor,
        "issued_at": at.isoformat(),
    }
    return ring.sign(jcs(doc), at=at, headers={"typ": STATEMENT_TYPE})


def statement_cursor_scope(peer: PeerRouter, currency: str, period: date) -> str:
    """What a statement page's cursor is signed for: the statement listing,
    the peer it is stated to, the currency and the period — a cursor of one
    statement read on another is refused (:class:`hyperdjango.keyset.CursorRefused`,
    a 400), never read as its first page."""
    return f"irx_statement:{peer.id}:{currency}:{period_label(period)}"


async def statement_page(
    peer: PeerRouter, currency: str, period: date, cursor: str, db: Database
) -> str:
    """The signed page of ``peer``'s statement after ``cursor`` (the previous
    page's ``next_cursor``, ``""`` for the first; module docstring) — 409 for
    a period not closed here, 503 with no key, 400 for a cursor that is not
    this statement's."""
    if not await is_closed(currency, period, db):
        raise HTTPException(409, f"{period_label(period)} is not closed here")
    scope = statement_cursor_scope(peer, currency, period)
    after = decode_boundary(cursor, scope, str) if cursor else ""
    lines, next_key = await statement_lines(peer, currency, period, after, db)
    next_cursor = encode_cursor("next", (next_key,), scope) if next_key else None
    return await sign_statement(peer, currency, period, lines, next_cursor, db)


# ── The consuming side ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StatementPage:
    """One verified page of a peer's statement: each request's net, and the
    peer's opaque cursor of the next page (None on the last)."""

    lines: dict[str, Decimal]
    next_cursor: str | None


Fetch = Callable[[date, str | None], Awaitable[StatementPage | None]]
"""One page of the peer's statement of a period after a cursor (None: the
first) — ``None`` when the peer has not closed that period."""


async def read_page(
    peer: PeerRouter, token: str, currency: str, period: date, db: Database
) -> StatementPage:
    """A statement page the peer signed, verified and read — or
    :class:`StatementRefused` naming why."""
    try:
        verified = await verify_from_peer(token, peer.id, db)
        doc = verified.json()
    except JwsRefused as exc:
        raise StatementRefused(f"signature: {exc}") from None
    if (
        verified.header.get("typ") != STATEMENT_TYPE
        or not isinstance(doc, dict)
        or doc.get("router") != peer.router_id
        or doc.get("peer") != ours()
        or doc.get("currency") != currency
        or doc.get("period") != period_label(period)
        or not isinstance(doc.get("results"), list)
        or not (
            doc.get("next_cursor") is None
            or (
                isinstance(doc.get("next_cursor"), str)
                and 0 < len(str(doc["next_cursor"])) <= CURSOR_MAX_LENGTH
            )
        )
    ):
        raise StatementRefused("not this peer's statement of this period for us")
    lines: dict[str, Decimal] = {}
    for line in doc["results"]:
        request_id = line.get("irx_request_id") if isinstance(line, dict) else None
        amount = line.get("amount") if isinstance(line, dict) else None
        if not isinstance(request_id, str) or not isinstance(amount, str):
            raise StatementRefused("a line names a request id and an amount")
        if request_id in lines:
            raise StatementRefused(f"request {request_id[:40]!r} stated twice")
        try:
            lines[request_id] = Decimal(amount)
        except InvalidOperation:
            raise StatementRefused(f"amount {amount[:40]!r}") from None
        if not lines[request_id].is_finite():
            raise StatementRefused(f"amount {amount[:40]!r}")
    following = doc["next_cursor"]
    return StatementPage(lines, None if following is None else str(following))


def http_fetch(peer: PeerRouter, currency: str, db: Database) -> Fetch:
    """Pages of ``peer``'s statements over HTTP, with the key we hold there."""

    async def fetch(period: date, cursor: str | None) -> StatementPage | None:
        query = "" if cursor is None else "?" + urlencode({"cursor": cursor})
        try:
            answer = await request(
                "GET",
                f"{peer.base_url}{statement_path(currency, period)}{query}",
                policy=target_policy(),
                max_bytes=STATEMENT_MAX_BYTES,
                timeout_seconds=FETCH_TIMEOUT,
                headers=(("Authorization", f"Bearer {peer.import_key}"),),
            )
        except OutboundFailed as exc:
            raise StatementRefused(f"fetch: {exc}") from None
        if answer.status == 409:
            return None
        if answer.status != 200:
            raise StatementRefused(f"the peer answered {answer.status}")
        try:
            doc = strict_json(answer.body, "statement")
        except JwsRefused as exc:
            raise StatementRefused(str(exc)) from None
        token = doc.get("statement") if isinstance(doc, dict) else None
        if not isinstance(token, str):
            raise StatementRefused("the answer carries no statement")
        return await read_page(peer, token, currency, period, db)

    return fetch


async def _stated(fetch: Fetch, period: date, bound: int) -> dict[str, Decimal] | None:
    """Every line of the peer's statement of ``period`` — refused whole for a
    request stated twice, a ``next_cursor`` that hands back the cursor the
    page was asked with (it does not move forward), or more than ``bound``
    lines. The cursor is the peer's own and opaque here; a peer cycling
    through several is stopped by the duplicate-line refusal and
    :data:`MAX_PAGES`."""
    lines: dict[str, Decimal] = {}
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        page = await fetch(period, cursor)
        if page is None:
            return None
        again = lines.keys() & page.lines.keys()
        if again:
            raise StatementRefused(f"request {min(again)[:40]!r} stated twice")
        lines.update(page.lines)
        if len(lines) > bound:
            raise StatementRefused(
                f"more than {bound} lines: this router's requests on the peer "
                "and a page of others"
            )
        if page.next_cursor is None:
            return lines
        if page.next_cursor == cursor:
            raise StatementRefused("a page's next_cursor does not move forward")
        cursor = page.next_cursor
    raise StatementRefused(f"more than {MAX_PAGES} pages")


@dataclass(frozen=True, slots=True)
class Reconciled:
    """What one reconciliation found, by kind (and what it compared)."""

    compared: int
    findings: Mapping[ReconFindingKind, int] = field(default_factory=dict)


async def _owed(
    peer: PeerRouter, currency: str, periods_read: Sequence[date], db: Database
) -> tuple[dict[str, Decimal], dict[str, set[date]]]:
    """What this router owes ``peer`` per forwarded request in
    ``periods_read`` (the ones the statements were read for), and the
    periods each has lines in. Requests made after the last of them ended,
    or before the forwarded-request keep reaches, hold no line there."""
    first, last = min(periods_read), max(periods_read)
    snapshots = (
        await RequestSnapshot.objects.using(db)
        .filter(
            provider_id=peer.provider_id,
            currency=currency,
            created_at__lt=period_end(last),
            created_at__gte=period_begins(first) - IRX_INBOUND_KEEP,
        )
        .all()
    )
    requests = {
        r.id: r.uid
        for r in await InferenceRequest.objects.using(db)
        .filter(id__in=sorted({s.request_id for s in snapshots}))
        .all()
    }
    entries = (
        await LedgerEntry.objects.using(db)
        .filter(
            request_id__in=sorted(requests),
            currency=currency,
            account=LedgerAccount.PROVIDER_PAYABLE,
            period_start__in=list(periods_read),
        )
        .all()
    )
    grouped: dict[int, list[LedgerEntry]] = {}
    periods: dict[str, set[date]] = {}
    for entry in entries:
        grouped.setdefault(entry.request_id, []).append(entry)
        periods.setdefault(requests[entry.request_id], set()).add(entry.period_start)
    owed = {
        requests[request_id]: account_net(found, LedgerAccount.PROVIDER_PAYABLE)
        for request_id, found in grouped.items()
    }
    return owed, periods


async def irx_reconcile(
    peer: PeerRouter, currency: str, period: date, fetch: Fetch, db: Database
) -> Reconciled:
    """Reconcile what this router owes ``peer`` against its statements
    (module docstring); ``fetch`` reads them (:func:`http_fetch`)."""
    # Every line names one of our requests on the peer, or is a finding
    # (missing_here): at most a page of those is read, never an unbounded
    # stream.
    bound = STATEMENT_PAGE + (
        await RequestSnapshot.objects.using(db)
        .filter(provider_id=peer.provider_id, currency=currency)
        .count()
    )
    before = await _stated(fetch, preceding(period), bound)
    during = await _stated(fetch, period, bound)
    after = await _stated(fetch, following(period), bound)
    if during is None:
        raise StatementRefused(f"{period_label(period)} is not closed at the peer")
    theirs: dict[str, Decimal] = {}
    for stated in (before, during, after):
        for request_id, amount in (stated or {}).items():
            theirs[request_id] = total([theirs.get(request_id, Decimal(0)), amount])
    owed, periods = await _owed(
        peer, currency, (preceding(period), period, following(period)), db
    )
    findings: list[IrxReconFinding] = []

    def found(
        uid: str,
        kind: ReconFindingKind,
        mine: Decimal | None,
        peer_says: Decimal | None,
    ) -> None:
        findings.append(
            IrxReconFinding(
                peer_id=peer.id,
                currency=currency,
                period_start=period,
                request_uid=uid,
                kind=kind,
                ours=mine,
                theirs=peer_says,
            )
        )

    compared = 0
    for uid, amount in sorted(owed.items()):
        if period not in periods.get(uid, set()):
            continue
        compared += 1
        if uid not in theirs:
            if after is not None:
                found(uid, ReconFindingKind.MISSING_AT_PEER, amount, None)
        elif theirs[uid] != amount:
            found(uid, ReconFindingKind.AMOUNT_MISMATCH, amount, theirs[uid])
    for uid in sorted(during):
        if uid not in owed:
            compared += 1
            found(uid, ReconFindingKind.MISSING_HERE, None, theirs[uid])
    async with db.transaction():
        rows = authority_objects(IrxReconFinding, _THIS).using(db)
        await rows.filter(
            peer_id=peer.id, currency=currency, period_start=period
        ).delete()
        if findings:
            await rows.bulk_create(findings)
    counts: dict[ReconFindingKind, int] = {}
    for finding in findings:
        counts[finding.kind] = counts.get(finding.kind, 0) + 1
        IRX_RECONCILED.inc_tuple((finding.kind.value,))
    return Reconciled(compared, counts)


def parse_statement_period(label: str) -> date:
    """A statement path's period, or 404."""
    try:
        return parse_period(label)
    except ValueError:
        raise HTTPException(404, f"no period {label[:20]!r}") from None


async def reconcile_last_closed(db: Database) -> int:
    """The job: reconcile, for every peer this router imports from and every
    currency it owes that peer in, the latest period closed here (a peer
    that has not closed it yet, or answers otherwise, is tried next run);
    how many periods were reconciled."""
    peers = (
        await PeerRouter.objects.using(db)
        .filter(provider_id__isnull=False)
        .order_by("id")
        .all()
    )
    done = 0
    for peer in peers:
        currencies = sorted(
            set(
                await RequestSnapshot.objects.using(db)
                .filter(provider_id=peer.provider_id)
                .values_list("currency", flat=True)
                .distinct()
                .all()
            )
        )
        for currency in currencies:
            closed = await last_closed(currency, db)
            if closed is None:
                continue
            try:
                await irx_reconcile(
                    peer,
                    currency,
                    closed.period_start,
                    http_fetch(peer, currency, db),
                    db,
                )
            except StatementRefused as exc:
                logger.info(
                    "irx: reconcile of {peer} {currency} not done: {why}",
                    peer=peer.router_id,
                    currency=currency,
                    why=exc,
                )
                continue
            done += 1
    return done
