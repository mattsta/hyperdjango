"""HTTP surface of federation: our identity, and the operator's peers.

    GET  /.well-known/irx                      → This router's identity document and its signature (public)
    GET  /api/operator/irx/peers               → Every peer (``irx.manage``)
    POST /api/operator/irx/peers               → Propose a peer: {base_url, tier, org_id, reason}
    POST /api/operator/irx/peers/{id}/refresh  → Fetch and verify its identity again
    POST /api/operator/irx/peers/{id}/activate → pending → active ({reason, agreement_ref})
    POST /api/operator/irx/peers/{id}/suspend  → active → suspended ({reason})
    POST /api/operator/irx/peers/{id}/resume   → suspended → active ({reason})
    POST /api/operator/irx/peers/{id}/end      → → ended, terminal ({reason})
    PUT  /api/operator/irx/exports/{feed}      → Set a feed's export policy (``public`` or a peer id)
    DELETE /api/operator/irx/exports/{feed}    → End it ({reason})
    POST /api/operator/irx/peers/{id}/import   → Import its catalog ({markup_bps, import_key, reason})
    PUT  /api/operator/irx/aliases             → Map a peer's model id to a catalog model ({peer_id, peer_model, model})
    GET  /api/operator/irx/imports?peer=&state= → The ads taken from peers, and what they became
    GET  /irx/v1/feed?after=&limit=            → The caller's feed: a peer's (its organization's key) or the public one
    GET  /irx/v1/snapshot?after=&limit=        → The ads that feed carries now, keyset-paged
    POST /irx/v1/quote                         → A peer's price lock on one offer ({offer_ref, currency}) and the prices it locks
    GET  /irx/v1/statements/{currency}/{period}?cursor= → The peer's signed statement page of a closed period
    PUT  /api/operator/irx/peers/{id}/credit   → How much this router may owe the peer ({currency, limit, reason})
    POST /api/operator/irx/peers/{id}/reconcile → Reconcile a period against the peer's statements ({currency, period})
    POST /irx/v1/receipts                      → A peer's signed usage receipt (final, pushed)
    POST /irx/v1/cancel                        → A peer's signed cancel of a request it forwarded
    POST /irx/v1/wake                          → A peer's signed wake: 202, a pull of that peer queued

The public tier: anyone may read the public feed and its snapshot without
a key — an answer a shared cache may keep ``IRX_PUBLIC_CACHE_SECONDS``, at
most ``IRX_PUBLIC_RPM`` reads a minute per client address (429 past it);
a caller with a key reads its own feed, never cached. Every feed answer
varies on ``Authorization`` (one URL, each caller's own feed).

The identity answers 404 when this router takes no part in federation
(``IRX_HOST`` unset) and 503 when it has no signing key valid now. The
verbs, their locks and their audit are
:mod:`services.marketplace.federation.peers`'.
"""

from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal, InvalidOperation

from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database, get_db
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.guard import Require, guard
from hyperdjango.keybuilder import injective_join
from hyperdjango.limits import bounded_int
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgPrincipal, require_org_id
from hyperdjango.orgs.context import current_org
from hyperdjango.orgs.models import Organization
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import QuotaPolicy, ServiceLimit, refusal_headers
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.federation.export import (
    FEED_PAGE,
    ExportRefused,
    ExportSpec,
    end_export_policy,
    feed_entries,
    feed_head,
    feed_snapshot,
    feeds_in_force,
    peer_feed,
    set_export_policy,
)
from services.marketplace.federation.forwarding import (
    CANCEL_PATH,
    QUOTE_PATH,
    quote_lock,
    receive_cancel,
)
from services.marketplace.federation.identity import (
    IDENTITY_PATH,
    NoRouterKey,
    NotARouter,
    signed_identity,
)
from services.marketplace.federation.imports import map_alias
from services.marketplace.federation.peer_credit import (
    PeerCreditRefused,
    peer_exposure,
    set_peer_credit,
)
from services.marketplace.federation.peers import (
    PERM_MANAGE_PEERS,
    REASON_MAX,
    PeerRefused,
    activate_peer,
    enable_import,
    end_peer,
    peer_json,
    propose_peer,
    refresh_identity,
    resume_peer,
    suspend_peer,
)
from services.marketplace.federation.protocol import SEQ_LIMIT
from services.marketplace.federation.receipts import (
    RECEIPTS_PATH,
    Ingest,
    receive_receipt,
)
from services.marketplace.federation.statements import (
    STATEMENT_PAGES_PER_MINUTE,
    StatementRefused,
    http_fetch,
    irx_reconcile,
    parse_statement_period,
    statement_page,
)
from services.marketplace.federation.wake import WAKE_PATH, receive_wake
from services.marketplace.models import (
    PUBLIC_FEED,
    ExportScope,
    ImportedAd,
    ImportState,
    IrxAd,
    IrxFeedEntry,
    PeerRouter,
    PeerState,
    PeerTier,
    ReceiptStatus,
)

register_exception_status(PeerCreditRefused, 400, safe_detail=True)

IDENTITY_CACHE_SECONDS = 300
"""How long a fetched identity document may be served from a cache."""

PUBLIC_RPM = "IRX_PUBLIC_RPM"
PUBLIC_CACHE_SECONDS = "IRX_PUBLIC_CACHE_SECONDS"
register_setting(
    SettingDefinition(
        name=PUBLIC_RPM,
        type=int,
        default=120,
        min_value=1,
        max_value=100_000,
        description="reads of the public feed one anonymous client address may "
        "make a minute (429 past it)",
    )
)
register_setting(
    SettingDefinition(
        name=PUBLIC_CACHE_SECONDS,
        type=int,
        default=30,
        min_value=0,
        max_value=3600,
        description="how long a shared cache may keep a public feed read",
    )
)


class PublicReadsTooFast(HTTPException):
    """More anonymous reads of the public feed from one address than
    ``IRX_PUBLIC_RPM`` a minute: 429 with ``retry-after`` and the IETF limit
    headers."""

    def __init__(self, per_minute: int, retry: int) -> None:
        name = "irx_public_feed"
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
            "too many reads of the public feed from this address",
            headers,
        )


async def _admit_public(request) -> None:
    """An anonymous read of the public feed, counted against its client
    address — 429 past ``IRX_PUBLIC_RPM`` a minute."""
    per_minute = int(get_setting(PUBLIC_RPM))
    admission = await admit(
        injective_join(["irx-public", request.client_ip]), per_minute, 60
    )
    if not admission.allowed:
        raise PublicReadsTooFast(per_minute, admission.reset)


PAGE_BYTES = 2 * 1024 * 1024
"""The most token bytes one feed or snapshot page answers (at least one
entry): half the smallest page a consumer reads (``IRX_FEED_MAX_BYTES``'s
default), so an honest page of long transit chains is never too large."""


def _within_bytes[T: ("IrxFeedEntry", "IrxAd")](rows: Sequence[T]) -> list[T]:
    kept: list[T] = []
    size = 0
    for row in rows:
        size += len(row.jws) + 128
        if kept and size > PAGE_BYTES:
            break
        kept.append(row)
    return kept


def _feed_response(payload: dict[str, JSONValue], public: bool) -> Response:
    """A feed read: one URL answers each caller's own feed, so every answer
    varies on the credential; an anonymous read of the public feed may be
    kept by a shared cache a short while, anything read with a key never."""
    cache = (
        f"public, max-age={int(get_setting(PUBLIC_CACHE_SECONDS))}"
        if public
        else "private, no-store"
    )
    return Response.json(
        payload, headers={"Cache-Control": cache, "Vary": "Authorization"}
    )


class ReasonBody(BaseModel):
    reason: str = VField(min_length=1, max_length=REASON_MAX)


class ActivateBody(BaseModel):
    reason: str = VField(min_length=1, max_length=REASON_MAX)
    agreement_ref: str = VField(default="", max_length=REASON_MAX)


class ProposeBody(BaseModel):
    base_url: str = VField(min_length=1, max_length=255)
    tier: str = VField(min_length=1, max_length=16)
    org_id: int = VField(ge=1, le=row_id_ceiling(Organization))
    reason: str = VField(min_length=1, max_length=REASON_MAX)


def _id(value: int) -> int:
    if not 0 < value <= row_id_ceiling(PeerRouter):
        raise HTTPException(404, f"peer {value} does not exist")
    return value


class QuoteBody(BaseModel):
    offer_ref: str = VField(min_length=3, max_length=21)
    currency: str = VField(default="USD", min_length=3, max_length=3)


class PeerCreditBody(BaseModel):
    currency: str = VField(min_length=3, max_length=3)
    limit: str | None = VField(default=None, max_length=40)
    reason: str = VField(min_length=1, max_length=REASON_MAX)


class ReconcileBody(BaseModel):
    currency: str = VField(min_length=3, max_length=3)
    period: str = VField(min_length=7, max_length=7)


class ImportBody(BaseModel):
    reason: str = VField(min_length=1, max_length=REASON_MAX)
    markup_bps: int = VField(default=0, ge=0, le=10_000)
    import_key: str = VField(default="", max_length=512)


class AliasBody(BaseModel):
    peer_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(PeerRouter))
    peer_model: str = VField(min_length=1, max_length=200)
    model: str = VField(min_length=1, max_length=200)


class ExportBody(BaseModel):
    reason: str = VField(min_length=1, max_length=REASON_MAX)
    offer_filter: dict[str, JSONValue] | None = None
    max_hops: int = VField(default=2, ge=1, le=4)
    spot: bool = VField(default=True)
    export_scope: str = VField(default=ExportScope.PEER_ONLY.value, max_length=32)
    include_transit: bool = VField(default=False)
    include_private: bool = VField(default=False)
    ad_ttl_hours: int = VField(default=6, ge=1, le=24)


def _feed_peer(raw: str) -> int | None:
    """The path's feed: ``public`` (None) or a peer's id."""
    if raw == PUBLIC_FEED:
        return None
    if not raw.isascii() or not raw.isdigit():
        raise HTTPException(404, f"feed {raw[:40]!r} does not exist")
    return _id(int(raw))


async def _caller_feed(db: Database) -> str:
    """The feed the caller reads: its organization's peering's when it is
    an active peer whose feed exists, else the public one; 404 when that
    feed does not exist. A feed exists while a policy is in force for it
    and, once one ended, for as long as its ledger holds entries — the
    withdrawals of a feed that stopped are how its readers learn it did."""
    # The export policies are judged on the platform's clock, the one their
    # ledger is written on (held_now).
    live = {f.name for f in await feeds_in_force(utc_now(), db)}

    async def exists(feed: str) -> bool:
        return (
            feed in live
            or await IrxFeedEntry.objects.using(db).filter(feed=feed).exists()
        )

    org = current_org()
    if org is not None:
        peer = (
            await PeerRouter.objects.using(db)
            .filter(org_id=org.tenant_id, state=PeerState.ACTIVE)
            .first()
        )
        if peer is not None and await exists(peer_feed(peer.id)):
            return peer_feed(peer.id)
    if await exists(PUBLIC_FEED):
        return PUBLIC_FEED
    raise HTTPException(404, "no feed is advertised to this caller")


def _tier(raw: str) -> PeerTier:
    try:
        return PeerTier(raw)
    except ValueError:
        valid = ", ".join(t.value for t in PeerTier)
        raise PeerRefused(f"tier is one of {valid}") from None


def install_federation_routes(
    app, on_wake: Callable[[int], Awaitable[bool]], ingest_receipt: Ingest
) -> None:
    """Mount the identity document, the feed reads, the wake and the
    operator's peer routes; ``on_wake`` queues a pull of the peer a wake
    came from and says whether it did (no pull is queued on a router whose
    federation runs are driven elsewhere)."""
    managing = (Require.authenticated(), Require.permission(PERM_MANAGE_PEERS))

    @app.get("/irx/v1/statements/{currency}/{period}")
    @guard(Require.org_member())
    async def irx_statement(request, currency: str, period: str):
        """The calling peer's signed statement of a closed period here, one
        page after ``?cursor=`` (the previous page's ``next_cursor``;
        :func:`~.statements.statement_page`)."""
        db = get_db()
        peer = (
            await PeerRouter.objects.using(db)
            .filter(org_id=require_org_id(), state=PeerState.ACTIVE)
            .first()
        )
        if peer is None:
            raise HTTPException(403, "not an active peer of this router")
        admission = await admit(
            injective_join(["irx-statements", str(peer.id)]),
            STATEMENT_PAGES_PER_MINUTE,
            60,
        )
        if not admission.allowed:
            raise HTTPException(
                429,
                f"at most {STATEMENT_PAGES_PER_MINUTE} statement pages a minute",
                headers=refusal_headers(
                    QuotaPolicy(
                        name="irx_statements",
                        quota=STATEMENT_PAGES_PER_MINUTE,
                        window_seconds=60,
                    ),
                    ServiceLimit(
                        policy_name="irx_statements", remaining=0, reset=admission.reset
                    ),
                    admission.reset,
                ),
            )
        if len(currency) != 3 or not currency.isalpha() or not currency.isupper():
            raise HTTPException(404, f"no currency {currency[:8]!r}")
        cursor = request.query("cursor", "") or ""
        token = await statement_page(
            peer, currency, parse_statement_period(period), cursor, db
        )
        return {"statement": token}

    @app.put("/api/operator/irx/peers/{peer_id:int}/credit")
    @guard(*managing)
    async def irx_peer_credit_set(request, peer_id: int, body: PeerCreditBody):
        """Set how much this router may owe the peer in a currency from now
        (``limit`` null: not managed), with the reason
        (:func:`~.peer_credit.set_peer_credit`)."""
        db = get_db()
        peer = await PeerRouter.objects.using(db).filter(id=_id(peer_id)).first()
        if peer is None:
            raise HTTPException(404, f"peer {peer_id} does not exist")
        try:
            limit = None if body.limit is None else Decimal(body.limit)
        except InvalidOperation:
            raise HTTPException(400, "limit: a decimal amount") from None
        await set_peer_credit(
            peer.id,
            body.currency,
            limit,
            by=request.user.id,
            reason=body.reason,
            db=db,
        )
        found = await peer_exposure(peer, body.currency, utc_now(), db)
        return {
            "currency": found.currency,
            "owed": str(found.owed),
            "limit": None if found.limit is None else str(found.limit),
            "reached": found.reached,
        }

    @app.post("/api/operator/irx/peers/{peer_id:int}/reconcile")
    @guard(*managing)
    async def irx_reconcile_peer(request, peer_id: int, body: ReconcileBody):
        """Reconcile what this router owes the peer in a period against the
        peer's signed statements (:func:`~.statements.irx_reconcile`): the
        findings, by kind."""
        db = get_db()
        peer = await PeerRouter.objects.using(db).filter(id=_id(peer_id)).first()
        if peer is None or peer.provider_id is None:
            raise HTTPException(404, f"peer {peer_id} is not imported from")
        period = parse_statement_period(body.period)
        try:
            done = await irx_reconcile(
                peer, body.currency, period, http_fetch(peer, body.currency, db), db
            )
        except StatementRefused as exc:
            raise HTTPException(409, str(exc)) from None
        return {
            "compared": done.compared,
            "findings": {k.value: v for k, v in done.findings.items()},
        }

    @app.post(RECEIPTS_PATH)
    async def irx_receipts(request):
        """A peer's pushed usage receipt (the JWS its router signed is the
        authentication): 202 taken as its provider's report of our request,
        409 refused (:func:`~.receipts.receive_receipt`)."""
        taken = await receive_receipt(request.body, ingest_receipt, get_db())
        if taken.status is not ReceiptStatus.TAKEN:
            return Response.error(409, f"the receipt was refused: {taken.refusal}")
        return Response.json({"status": taken.status.value}, status=202)

    @app.post(CANCEL_PATH)
    @guard(Require.org_member())
    async def irx_cancel(request):
        """A peer's cancel of a request it forwarded here (signed by its
        router, naming its request id): the request that id became is
        cancelled (:func:`~.forwarding.receive_cancel`)."""
        taken = await receive_cancel(request.body, require_org_id(), get_db())
        return taken.cancelled.to_json()

    @app.post(QUOTE_PATH)
    @guard(Require.org_member())
    async def irx_quote(request, body: QuoteBody):
        """A peer's price lock on one offer of this router (the offer its
        ad named): the lock, or ``null`` when the offer has no spot ask or
        is not routable to the peer now. 403 for a caller that is not an
        active peer."""
        db = get_db()
        org_id = require_org_id()
        if (
            not await PeerRouter.objects.using(db)
            .filter(org_id=org_id, state=PeerState.ACTIVE)
            .exists()
        ):
            raise HTTPException(403, "not an active peer of this router")
        number = body.offer_ref.removeprefix("o_")
        if number == body.offer_ref or not number.isascii() or not number.isdigit():
            raise HTTPException(400, "offer_ref: o_ and a number")
        user = request.user
        locked = await quote_lock(
            org_id,
            user.key_id if isinstance(user, OrgPrincipal) else None,
            int(number),
            body.currency,
            db,
        )
        if locked is None:
            return {"offer_ref": body.offer_ref, "price_lock": None, "prices": None}
        lock, prices = locked
        return {
            "offer_ref": body.offer_ref,
            "price_lock": lock.to_json(),
            "prices": dict(prices),
        }

    @app.post(WAKE_PATH)
    async def irx_wake(request):
        """A peer's wake (:mod:`.wake`): 202, and whether a pull of that peer
        was queued."""
        peer_id = await receive_wake(request.body, get_db())
        return Response.json({"queued": await on_wake(peer_id)}, status=202)

    @app.get(IDENTITY_PATH)
    async def irx_identity(request):
        db = get_db()
        at = await db.query_val("SELECT clock_timestamp()")
        try:
            doc = await signed_identity(at, db)
        except NotARouter as exc:
            return Response.error(404, str(exc))
        except NoRouterKey as exc:
            return Response.error(503, str(exc))
        return Response.json(
            doc, headers={"Cache-Control": f"public, max-age={IDENTITY_CACHE_SECONDS}"}
        )

    @app.get("/irx/v1/feed")
    async def irx_feed(request):
        """The caller's feed read from seq ``after`` — the platform's ledger
        shape (``ChangeFeedWatcher``): ``entries`` past ``after``, at most
        ``limit`` and :data:`PAGE_BYTES` of tokens, and ``next_after``, the
        seq to ask from next. ``reset`` when the entries past ``after`` are no
        longer all kept (the first kept is past ``after + 1``): the caller
        resyncs from the snapshot."""
        db = get_db()
        public = current_org() is None
        if public:
            await _admit_public(request)
        feed = await _caller_feed(db)
        after = bounded_int(
            request.query("after", "0") or "0", name="after", lo=0, hi=SEQ_LIMIT - 1
        )
        limit = bounded_int(
            request.query("limit", str(FEED_PAGE)) or str(FEED_PAGE),
            name="limit",
            lo=1,
            hi=FEED_PAGE,
        )
        entries = _within_bytes(await feed_entries(feed, after, limit, db))
        return _feed_response(
            {
                "feed": feed,
                "entries": [
                    {
                        "seq": e.seq,
                        "kind": e.kind.value,
                        "ad_id": e.ad_id,
                        "jws": e.jws,
                    }
                    for e in entries
                ],
                "next_after": entries[-1].seq if entries else after,
                "reset": bool(entries) and entries[0].seq != after + 1,
            },
            public,
        )

    @app.get("/irx/v1/snapshot")
    async def irx_snapshot(request):
        """The ads the caller's feed carries now (a consumer too far behind
        the ledger's keep resyncs from here), read from ad position ``after``
        like the feed: ``entries`` (the ads, at most ``limit`` and
        :data:`PAGE_BYTES` of tokens) and ``next_after``, the position to ask
        from next; ``head`` is the feed's last seq when the page was read
        (where the consumer's feed position goes)."""
        db = get_db()
        public = current_org() is None
        if public:
            await _admit_public(request)
        feed = await _caller_feed(db)
        after = bounded_int(
            request.query("after", "0") or "0", name="after", lo=0, hi=SEQ_LIMIT - 1
        )
        limit = bounded_int(
            request.query("limit", str(FEED_PAGE)) or str(FEED_PAGE),
            name="limit",
            lo=1,
            hi=FEED_PAGE,
        )
        head = await feed_head(feed, db)
        ads = _within_bytes(await feed_snapshot(feed, after, limit, db))
        return _feed_response(
            {
                "feed": feed,
                "entries": [
                    {"seq": a.seq, "ad_id": a.ad_id, "jws": a.jws} for a in ads
                ],
                "next_after": ads[-1].id if ads else after,
                "head": head,
            },
            public,
        )

    @app.put("/api/operator/irx/exports/{feed}")
    @guard(*managing)
    async def api_irx_export_set(request, feed: str, body: ExportBody):
        """Set what one feed carries from now (a new policy interval)."""
        try:
            scope = ExportScope(body.export_scope)
        except ValueError:
            raise ExportRefused(
                f"export_scope is one of {', '.join(s.value for s in ExportScope)}"
            ) from None
        policy = await set_export_policy(
            _feed_peer(feed),
            ExportSpec(
                offer_filter=dict(body.offer_filter or {}),
                max_hops=body.max_hops,
                spot=body.spot,
                export_scope=scope,
                include_transit=body.include_transit,
                include_private=body.include_private,
                ad_ttl_hours=body.ad_ttl_hours,
            ),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"feed": policy.feed, "policy_id": policy.id}

    @app.delete("/api/operator/irx/exports/{feed}")
    @guard(*managing)
    async def api_irx_export_end(request, feed: str, body: ReasonBody):
        ended = await end_export_policy(
            _feed_peer(feed), body.reason, by=request.user.id, db=get_db()
        )
        if ended is None:
            raise HTTPException(409, f"feed {feed[:40]!r} has no policy in force")
        return {"feed": ended.feed, "ended": True}

    @app.post("/api/operator/irx/peers/{peer_id:int}/import")
    @guard(*managing)
    async def api_irx_import(request, peer_id: int, body: ImportBody):
        """Import the peer's catalog (its provider and spread contract made
        once), at this router's markup, reading its feed with the key given."""
        peer = await enable_import(
            _id(peer_id),
            body.markup_bps,
            body.import_key,
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"peer": peer_json(peer)}

    @app.put("/api/operator/irx/aliases")
    @guard(*managing)
    async def api_irx_alias(request, body: AliasBody):
        """Map a peer's model id; its quarantined ads are imported again."""
        activated = await map_alias(
            body.peer_id, body.peer_model, body.model, by=request.user.id, db=get_db()
        )
        return {"activated": activated}

    @app.get("/api/operator/irx/imports")
    @guard(*managing)
    async def api_irx_imports(request):
        """The ads taken from peers (newest first, at most 500)."""
        rows = ImportedAd.objects.using(get_db())
        peer_raw = request.query("peer", "")
        if peer_raw:
            rows = rows.filter(
                peer_id=bounded_int(
                    peer_raw, name="peer", lo=1, hi=row_id_ceiling(PeerRouter)
                )
            )
        state_raw = request.query("state", "")
        if state_raw:
            try:
                rows = rows.filter(state=ImportState(state_raw))
            except ValueError:
                raise HTTPException(400, "state is an import state") from None
        found = await rows.order_by("-id").limit(500).all()
        return {
            "imports": [
                {
                    "peer_id": a.peer_id,
                    "ad_id": a.ad_id,
                    "state": a.state.value,
                    "refusal": a.refusal,
                    "origin_seq": a.origin_seq,
                    "offer_id": a.offer_id,
                    "expires_at": a.expires_at.isoformat(),
                }
                for a in found
            ]
        }

    @app.get("/api/operator/irx/peers")
    @guard(*managing)
    async def api_irx_peers(request):
        """Every peer, oldest first."""
        peers = await PeerRouter.objects.using(get_db()).order_by("id").all()
        return {"peers": [peer_json(p) for p in peers]}

    @app.post("/api/operator/irx/peers")
    @guard(*managing)
    async def api_irx_propose(request, body: ProposeBody):
        """Propose a peer: its identity fetched and verified; pending."""
        peer = await propose_peer(
            body.base_url,
            _tier(body.tier),
            body.org_id,
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return Response.json({"peer": peer_json(peer)}, status=201)

    @app.post("/api/operator/irx/peers/{peer_id:int}/refresh")
    @guard(*managing)
    async def api_irx_refresh(request, peer_id: int):
        """Fetch and verify the peer's identity again; its keys folded in."""
        return {"peer": peer_json(await refresh_identity(_id(peer_id), get_db()))}

    @app.post("/api/operator/irx/peers/{peer_id:int}/activate")
    @guard(*managing)
    async def api_irx_activate(request, peer_id: int, body: ActivateBody):
        peer = await activate_peer(
            _id(peer_id),
            body.reason,
            agreement_ref=body.agreement_ref,
            by=request.user.id,
            db=get_db(),
        )
        return {"peer": peer_json(peer)}

    @app.post("/api/operator/irx/peers/{peer_id:int}/suspend")
    @guard(*managing)
    async def api_irx_suspend(request, peer_id: int, body: ReasonBody):
        peer = await suspend_peer(
            _id(peer_id), body.reason, by=request.user.id, db=get_db()
        )
        return {"peer": peer_json(peer)}

    @app.post("/api/operator/irx/peers/{peer_id:int}/resume")
    @guard(*managing)
    async def api_irx_resume(request, peer_id: int, body: ReasonBody):
        peer = await resume_peer(
            _id(peer_id), body.reason, by=request.user.id, db=get_db()
        )
        return {"peer": peer_json(peer)}

    @app.post("/api/operator/irx/peers/{peer_id:int}/end")
    @guard(*managing)
    async def api_irx_end(request, peer_id: int, body: ReasonBody):
        peer = await end_peer(
            _id(peer_id), body.reason, by=request.user.id, db=get_db()
        )
        return {"peer": peer_json(peer)}
