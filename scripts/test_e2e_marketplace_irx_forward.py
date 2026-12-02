"""Federation forwarding end to end: a request crossing from one router to another.

Two marketplace routers on the native server over one database — the ORIGIN
(``IRX_HOST`` its own address) and the CONSUMER (its own) — and a fake
OpenAI-compatible provider behind the origin's deployments
(``scripts/_fake_provider.py``). The consumer peers with the origin
(bilateral, importing, the key umbrella holds at the origin) and the origin
with the consumer (umbrella's traffic is the consumer's); the origin exports,
the consumer imports. Then, over HTTP:

* **forwarded** — initech asks the consumer for Llama from the peer only:
  the consumer accepts, dispatches to the origin's inference endpoint with
  umbrella's key and the IRX headers, the origin accepts it as the
  consumer's (its idempotency key, request id, path [consumer], no hop
  left, pinned to its own offer), dials the fake provider — the answer
  (non-streamed and streamed) comes back through both, with the catalog's
  model id upstream and usage taken on both sides;
* **refused at the origin, by name** — a path through the origin itself
  (508), a deadline already past (504), the idempotency key used again
  (409), an offer the origin does not sell (409 ``offer_ref_invalid``) —
  whose key the refusal freed, so its retry is judged again, not a
  duplicate;
* **not a peer** — IRX headers from initech (no peering) are a customer's:
  ignored, the call served as initech's;
* **a spot ask, locked across the hop** — the origin's Llama offer sells at
  a spot tick; the imported offer carries it, and the forwarded call is
  sent with the lock the origin's quote answered (the origin's snapshot
  holds the lock's id);
* **receipts** — the origin's signed usage receipt of the forwarded call
  reaches the consumer in the answer (never shown to the client) and is kept
  as evidence — no provider report is made of it (the consumer's trailer
  holds the same numbers); when the origin's own provider later reports
  other numbers, the origin pushes a final receipt once (a second run sends
  nothing) and the consumer takes it (202) as the peer provider's first
  report — FINAL at once, before the deadline — so once both have rated,
  what the consumer owes equals what the origin bills: reconciliation finds
  nothing. The consumer's /irx/v1/receipts refuses a router it does not
  import from (403), what is not a JWS (400), and 20 receipts naming the
  origin and the request under a signature that does not verify (401 each,
  and not one row kept);
* **hop overhead** — the receipt states how long the origin took (holding
  the request to its last byte) and the operator's per-peer view reads what
  the hop added from it;
* **settlement** — the origin's statement of a period not closed is 409;
  its statement lines of the forwarded call (the origin's ledger: its net
  receivable from umbrella), signed by the origin, verify at the consumer
  and reconcile with what the consumer owes the peer for it — no findings;
  a line stating another amount is ``amount_mismatch``, a request stated
  nowhere (the next period read) ``missing_at_peer``, a request the
  consumer never sent ``missing_here``; a page signed for another router
  is refused whole, and so is a statement whose next key never moves
  forward or that states one request on two pages;
* **peer credit** — the consumer owes the peer what its payable says (the
  balance the journals keep); a line set at exactly that is reached and a
  call only the peer can serve is refused 409 ``peer_credit``; raised, the
  call is served again;
* **cancel** — the consumer's signed cancel of a forwarded call still in
  flight (the fake provider stalling) cancels the origin's request; one for
  an id the origin never took is 404, a token that is not a cancel 401, and
  a request that already ended is 409.

Run: uv run hyper-test e2e_marketplace_irx_forward

Measured peak RSS: about 950 MB in the run JSON (this process, the setup
subprocess, two marketplace servers and the fake provider).
"""

# hyper-test: e2e

import asyncio
import os
import sys
import threading
import time
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import bearer, detail, is_unified, mint, sign_in  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    http_get,
    http_post,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.auth import seed_password  # noqa: E402
from hyperdjango.auth.permissions import PermissionChecker  # noqa: E402
from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jws import (  # noqa: E402
    SigningKeyring,
    b64url_encode,
    generate_key,
    load_keyring,
)
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.determinism import await_until  # noqa: E402
from hyperdjango.testkit.reads import JSONObject, field  # noqa: E402
from services.marketplace.analytics_internal import peer_hops  # noqa: E402
from services.marketplace.analytics_read import trailing_window  # noqa: E402

# The service's app: its verbs, its jobs, its organization service.
from services.marketplace.app import orgs  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    ExportSpec,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.forwarding import (  # noqa: E402
    CANCEL_PATH,
    CANCEL_TYPE,
)
from services.marketplace.federation.identity import (  # noqa: E402
    ALLOW_HTTP,
    ALLOWED_PRIVATE_NETWORKS,
    HOST,
    PURPOSE,
)
from services.marketplace.federation.imports import run_imports  # noqa: E402
from services.marketplace.federation.peer_credit import (  # noqa: E402
    peer_exposure,
    set_peer_credit,
)
from services.marketplace.federation.peers import (  # noqa: E402
    activate_peer,
    enable_import,
    propose_peer,
)
from services.marketplace.federation.receipts import (  # noqa: E402
    RECEIPTS_PATH,
    push_final_receipts,
)
from services.marketplace.federation.statements import (  # noqa: E402
    Fetch,
    StatementPage,
    StatementRefused,
    irx_reconcile,
    read_page,
    sign_statement,
    statement_lines,
    statement_path,
)
from services.marketplace.models import (  # noqa: E402
    AttemptOutcome,
    AttemptTiming,
    CatalogModel,
    ExportScope,
    ImportedAd,
    ImportState,
    InferenceRequest,
    IrxInboundRequest,
    IrxReconFinding,
    LedgerAccount,
    LedgerEntry,
    Listing,
    Offer,
    PeerRouter,
    PeerTier,
    Provider,
    ReceiptStatus,
    ReconFindingKind,
    RequestSnapshot,
    RequestState,
    SpotCurrent,
    SpotMode,
    UsageFinality,
    UsageReceipt,
    UsageRecord,
    UsageSource,
)
from services.marketplace.periods import following, period_of  # noqa: E402
from services.marketplace.rating import account_net  # noqa: E402
from services.marketplace.reports import (  # noqa: E402
    ProviderReport,
    ingest_provider_report,
    rate_or_hold,
)
from services.marketplace.spot import (  # noqa: E402
    SpotPolicySpec,
    post_tick,
    set_spot_policy,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
FAKE_APP = "scripts._fake_provider:app"
ORIGIN_PORT = TEST_PORTS["marketplace_irx_forward_origin"]
CONSUMER_PORT = TEST_PORTS["marketplace_irx_forward_consumer"]
UPSTREAM_PORT = TEST_PORTS["marketplace_irx_forward_upstream"]
ORIGIN = f"127.0.0.1:{ORIGIN_PORT}"
CONSUMER = f"127.0.0.1:{CONSUMER_PORT}"
LLAMA = "meta-llama/llama-3.1-70b"
DAY = timedelta(days=1)


def _env(host: str) -> dict[str, str]:
    return {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_SEED_BASE_URL": (
            f"http://127.0.0.1:{UPSTREAM_PORT}/{{provider}}/{{region}}"
        ),
        "HYPER_MARKETPLACE_GATEWAY_ALLOW_HTTP": "1",
        "HYPER_MARKETPLACE_GATEWAY_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
        "HYPER_IRX_HOST": host,
        "HYPER_IRX_SCHEME": "http",
        "HYPER_IRX_ALLOW_HTTP": "1",
        "HYPER_IRX_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
        # The test drives every export and import itself; a router's own
        # minute passes would move feed and import state between a step and
        # its assertion.
        "HYPER_MARKETPLACE_IRX_JOBS": "0",
    }


def _seed() -> bool:
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **_env(ORIGIN)})
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def _chat(
    base: str, key: str, body: JSONObject, extra: dict[str, str] | None = None
) -> E2EResponse:
    return http_post(
        f"{base}/v1/chat/completions", body, headers={**bearer(key), **(extra or {})}
    )


def _body(**more: JSONObject | str | bool | list[JSONObject]) -> JSONObject:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
    }
    body.update(more)
    return body


async def federate(db: Database, umbrella_key: str) -> str:
    """Peer the routers both ways, export at the origin, import at the
    consumer; the peer provider's slug at the consumer."""
    now = await db.query_val("SELECT clock_timestamp()")
    await generate_key(
        PURPOSE, "r1", not_before=now - DAY, expires=now + 30 * DAY, db=db
    )
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    checker = PermissionChecker(db)
    owner = await checker.create_user(
        "rita", seed_password("rita"), email="rita@origin-router.example"
    )
    await checker.grant_user_perm(owner.id, "create", "organization")
    router_org = await orgs.create_org(owner, "origin-router", "Origin Router")
    # The consumer's view of the origin: origin-router's traffic would be the
    # origin's (the organization its provider row is under); it imports with
    # umbrella's key at the origin.
    origin = await propose_peer(
        f"http://{ORIGIN}", PeerTier.BILATERAL, router_org.id, "origin", by=None, db=db
    )
    await activate_peer(origin.id, "go", agreement_ref="FWD-1", by=None, db=db)
    origin = await enable_import(origin.id, 500, umbrella_key, "import", by=None, db=db)
    # The origin's view of the consumer: umbrella's traffic is the consumer's.
    consumer = await propose_peer(
        f"http://{CONSUMER}",
        PeerTier.BILATERAL,
        umbrella.id,
        "consumer",
        by=None,
        db=db,
    )
    await activate_peer(consumer.id, "go", agreement_ref="FWD-1", by=None, db=db)
    with override_setting(HOST, ORIGIN):
        await set_export_policy(
            None,
            ExportSpec({}, export_scope=ExportScope.ANYONE),
            "public",
            by=None,
            db=db,
        )
        exported = await run_exports(db)
    with override_setting(HOST, CONSUMER):
        pulled = await run_imports(db)
    live = await ImportedAd.objects.using(db).filter(state=ImportState.ACTIVE).count()
    check(
        "the origin exported and the consumer imported its ads",
        exported.upserts > 0 and live == exported.upserts and not pulled.failures,
        f"{exported} {pulled} {live}",
    )
    await spot_at_origin(db)
    provider = await Provider.objects.using(db).filter(id=origin.provider_id).first()
    return provider.slug


async def spot_at_origin(db: Database) -> None:
    """The origin's Llama offer (the one the consumer imported) sells at a
    spot tick; re-exported and re-imported, the imported offer carries it."""
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    imported = (
        await ImportedAd.objects.using(db)
        .filter(state=ImportState.ACTIVE, model_id=llama.id)
        .first()
    )
    offer = (
        await Offer.objects.using(db)
        .filter(id=int(imported.offer_ref.removeprefix("o_")))
        .first()
    )
    listing = await Listing.objects.using(db).filter(id=offer.listing_id).first()
    provider = await Provider.objects.using(db).filter(id=listing.provider_id).first()
    await set_spot_policy(
        provider,
        offer.id,
        SpotPolicySpec(
            metrics=("tokens_in",),
            floor={"tokens_in": Decimal(0)},
            ceiling={"tokens_in": Decimal(10)},
            max_step_bps=5000,
            min_interval=timedelta(seconds=60),
            default_ttl=timedelta(hours=1),
            lock_ttl=timedelta(seconds=120),
        ),
        by=None,
        db=db,
    )
    await post_tick(
        offer.id,
        {"tokens_in": Decimal("0.50")},
        provider_prices=None,
        ttl=timedelta(hours=1),
        source=SpotMode.PUSH,
        key="origin-tick",
        by=None,
        db=db,
    )
    with override_setting(HOST, ORIGIN):
        await run_exports(db)
    with override_setting(HOST, CONSUMER):
        await run_imports(db)
    held = await ImportedAd.objects.using(db).filter(id=imported.id).first()
    ticking = (
        await SpotCurrent.objects.using(db).filter(offer_id=held.offer_id).exists()
    )
    check(
        "the origin's spot tick reached the imported offer",
        held.spot_seq > 0 and ticking,
        f"{held.spot_seq} {ticking}",
    )


def forwarded(consumer: str, origin: str, key: str, peer_slug: str, fake: str) -> str:
    print("\n== forwarded ==")
    before = field(http_get(f"{fake}/_stats/acme/us-east").expect(200), "requests", int)
    r = _chat(consumer, key, _body(provider={"only": [peer_slug]}))
    after = http_get(f"{fake}/_stats/acme/us-east").expect(200)
    check(
        "initech's call to the consumer, peer only, is answered through the "
        "origin by the fake provider: 200, the peer named, usage read back, "
        "the catalog's model id upstream",
        r.status == 200
        and r.headers.get("x-marketplace-provider") == peer_slug
        and field(r.expect(200), "usage.completion_tokens", int) > 0
        and field(after, "requests", int) == before + 1
        and field(after, "last_body.model", str) == LLAMA,
        f"{r.status} {r.body[:300]}",
    )
    streamed = _chat(consumer, key, _body(provider={"only": [peer_slug]}, stream=True))
    check(
        "streamed, the events cross both routers and end with [DONE]",
        streamed.status == 200 and "data: [DONE]" in streamed.body,
        f"{streamed.status} {streamed.body[-200:]}",
    )
    check(
        "the receipt crossing with the answer is never shown to the client",
        "irx_usage" not in r.body and "irx_usage" not in streamed.body,
    )
    return r.headers.get("x-marketplace-request", "")


async def origin_side(db: Database, consumer_uid: str) -> str:
    """What the origin recorded of the forwarded call: its row, the request
    it became; the idempotency key the consumer sent."""
    row = (
        await IrxInboundRequest.objects.using(db)
        .filter(peer_request_id=consumer_uid)
        .first()
    )
    request = (
        None
        if row is None or not row.request_uid
        else await InferenceRequest.objects.using(db)
        .filter(uid=row.request_uid)
        .first()
    )
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    snapshot = (
        None
        if request is None
        else await RequestSnapshot.objects.using(db)
        .filter(request_id=request.id)
        .first()
    )
    check(
        "the forwarded call carried the lock the origin's quote answered: the "
        "origin's snapshot holds its id",
        snapshot is not None and snapshot.price_lock_id != "",
        f"{snapshot and snapshot.price_lock_id}",
    )
    check(
        "the origin took it as the consumer's: umbrella's request, path "
        "[consumer], no hop left, the consumer's request id and an irx: "
        "idempotency key of the first attempt",
        row is not None
        and request is not None
        and request.org_id == umbrella.id
        and row.path == [f"irx:{CONSUMER}"]
        and row.hop_limit == 0
        and row.idempotency_key == f"irx:irx:{CONSUMER}:{consumer_uid}:1",
        f"{row and (row.path, row.hop_limit, row.idempotency_key, row.request_uid)}",
    )
    return "" if row is None else row.idempotency_key


def refusals(origin: str, key: str, used_key: str, initech_key: str) -> None:
    print("\n== refused at the origin, by name ==")
    soon = (utc_now() + timedelta(seconds=30)).isoformat()

    def hop(**over: str) -> dict[str, str]:
        headers = {
            "IRX-Request-Id": "probe",
            "IRX-Path": f"irx:{CONSUMER}",
            "IRX-Hop-Limit": "0",
            "IRX-Deadline": soon,
            "Idempotency-Key": f"irx:probe:{len(over)}:{sorted(over.items())}",
        }
        headers.update(over)
        return headers

    loop = _chat(
        origin, key, _body(), hop(**{"IRX-Path": f"irx:{ORIGIN},irx:{CONSUMER}"})
    )
    late = _chat(
        origin,
        key,
        _body(),
        hop(**{"IRX-Deadline": (utc_now() - timedelta(seconds=1)).isoformat()}),
    )
    again = _chat(origin, key, _body(), hop(**{"Idempotency-Key": used_key}))
    unknown = _chat(origin, key, _body(), hop(**{"IRX-Offer-Ref": "o_999999999"}))
    retried = _chat(origin, key, _body(), hop(**{"IRX-Offer-Ref": "o_999999999"}))
    check(
        "a path through the origin is 508, a passed deadline 504, a used "
        "idempotency key 409, an offer it does not sell 409 offer_ref_invalid",
        is_unified(loop, 508)
        and is_unified(late, 504)
        and is_unified(again, 409)
        and is_unified(unknown, 409)
        and "offer_ref_invalid" in unknown.body,
        f"{loop.status} {late.status} {again.status} {unknown.status} "
        f"{detail(unknown)}",
    )
    check(
        "the refused call generated nothing, so its key is free: the same call "
        "again under the same key is judged again (offer_ref_invalid), never a "
        "409 duplicate",
        is_unified(retried, 409)
        and "offer_ref_invalid" in retried.body
        and "duplicate" not in retried.body,
        f"{retried.status} {retried.body[:200]}",
    )
    print("\n== not a peer ==")
    # Pinned to acme: over one database the origin also sees the consumer's
    # imports, which separate routers never would.
    customer = _chat(
        origin,
        initech_key,
        _body(provider={"only": ["acme"]}),
        hop(**{"IRX-Path": f"irx:{ORIGIN}"}),
    )
    check(
        "IRX headers from initech (no peering) are a customer's: ignored, served",
        customer.status == 200,
        f"{customer.status} {customer.body[:200]}",
    )


async def _receivable(db: Database, request_id: int) -> Decimal:
    entries = (
        await LedgerEntry.objects.using(db)
        .filter(request_id=request_id, account=LedgerAccount.CUSTOMER_RECEIVABLE)
        .all()
    )
    return account_net(entries, LedgerAccount.CUSTOMER_RECEIVABLE)


async def reconcile_now(
    db: Database, consumer_uid: str
) -> tuple[Mapping[ReconFindingKind, int], IrxReconFinding | None]:
    """The origin's statement of the current period as it stands, reconciled
    at the consumer: the findings, and the forwarded call's one if any."""
    period = period_of(await db.query_val("SELECT clock_timestamp()"))
    consumer_view = (
        await PeerRouter.objects.using(db).filter(router_id=f"irx:{ORIGIN}").first()
    )
    origin_view = (
        await PeerRouter.objects.using(db).filter(router_id=f"irx:{CONSUMER}").first()
    )
    with override_setting(HOST, ORIGIN):
        lines, _next = await statement_lines(origin_view, "USD", period, "", db)
        token = await sign_statement(origin_view, "USD", period, lines, None, db)
    with override_setting(HOST, CONSUMER):
        page = await read_page(consumer_view, token, "USD", period, db)

        async def fetch(asked: date, _cursor: str | None) -> StatementPage | None:
            return page if asked == period else None

        done = await irx_reconcile(consumer_view, "USD", period, fetch, db)
    finding = (
        await IrxReconFinding.objects.using(db)
        .filter(request_uid=consumer_uid, period_start=period)
        .first()
    )
    return done.findings, finding


async def settlement(
    db: Database, origin: str, umbrella_key: str, consumer_uid: str
) -> None:
    print("\n== settlement ==")
    now = await db.query_val("SELECT clock_timestamp()")
    period = period_of(now)
    open_period = http_get(
        f"{origin}{statement_path('USD', period)}", headers=bearer(umbrella_key)
    )
    check(
        "the origin's statement of a period it has not closed is 409",
        is_unified(open_period, 409),
        f"{open_period.status} {open_period.body[:200]}",
    )

    async def has_entry(request_id: int, account: LedgerAccount) -> bool:
        return (
            await LedgerEntry.objects.using(db)
            .filter(request_id=request_id, account=account)
            .exists()
        )

    async def rated() -> bool:
        """EVERY call the origin took from the consumer is rated at both ends:
        a receivable at the origin and a payable at the consumer. The
        statement and the reconciliation below cover all of them -- the plain
        call and the streamed one. This waited for the plain call alone, and
        on a slow runner the origin's statement was read before it had rated
        the streamed call the consumer already owed: one missing_at_peer in
        every case."""
        taken = await IrxInboundRequest.objects.using(db).all()
        for row in taken:
            at_origin = (
                await InferenceRequest.objects.using(db)
                .filter(uid=row.request_uid)
                .first()
            )
            at_consumer = (
                await InferenceRequest.objects.using(db)
                .filter(uid=row.peer_request_id)
                .first()
            )
            if at_origin is None or at_consumer is None:
                return False
            if not await has_entry(at_origin.id, LedgerAccount.CUSTOMER_RECEIVABLE):
                return False
            if not await has_entry(at_consumer.id, LedgerAccount.PROVIDER_PAYABLE):
                return False
        return bool(taken)

    # timing-window: both servers' raters rate within seconds; the bound only
    # names a rating that never comes.
    await await_until(rated, 60.0, desc="both routers rated every forwarded call")
    consumer_view = (
        await PeerRouter.objects.using(db).filter(router_id=f"irx:{ORIGIN}").first()
    )
    origin_view = (
        await PeerRouter.objects.using(db).filter(router_id=f"irx:{CONSUMER}").first()
    )
    with override_setting(HOST, ORIGIN):
        lines, _next = await statement_lines(origin_view, "USD", period, "", db)
        honest = await sign_statement(origin_view, "USD", period, lines, None, db)
        tampered = await sign_statement(
            origin_view,
            "USD",
            period,
            [
                {**line, "amount": str(Decimal(str(line["amount"])) + 1)}
                if line["irx_request_id"] == consumer_uid
                else line
                for line in lines
            ],
            None,
            db,
        )
        dropped = await sign_statement(
            origin_view,
            "USD",
            period,
            [line for line in lines if line["irx_request_id"] != consumer_uid],
            None,
            db,
        )
        extra = await sign_statement(
            origin_view,
            "USD",
            period,
            [*lines, {"irx_request_id": "never-sent", "request": "x", "amount": "1"}],
            None,
            db,
        )
        empty = await sign_statement(origin_view, "USD", period, [], None, db)
    with override_setting(HOST, CONSUMER):
        read = await read_page(consumer_view, honest, "USD", period, db)
        try:
            await read_page(consumer_view, honest, "USD", following(period), db)
            wrong_period = False
        except StatementRefused:
            wrong_period = True

        async def run(token: str) -> Mapping[ReconFindingKind, int]:
            page = await read_page(consumer_view, token, "USD", period, db)
            following_page = await read_page(consumer_view, empty, "USD", period, db)

            async def fetch(asked: date, _cursor: str | None) -> StatementPage | None:
                if asked == period:
                    return page
                if asked == following(period):
                    return following_page
                return None

            done = await irx_reconcile(consumer_view, "USD", period, fetch, db)
            return done.findings

        clean = await run(honest)
        mismatch = await run(tampered)
        missing = await run(dropped)
        unknown = await run(extra)
        honest_page = await read_page(consumer_view, honest, "USD", period, db)

        async def refused(fetch: Fetch) -> str:
            try:
                await irx_reconcile(consumer_view, "USD", period, fetch, db)
            except StatementRefused as exc:
                return str(exc)
            return ""

        async def stuck(_asked: date, _cursor: str | None) -> StatementPage | None:
            return StatementPage({}, "a")

        async def twice(_asked: date, cursor: str | None) -> StatementPage | None:
            return StatementPage(dict(honest_page.lines), None if cursor else "z")

        never_moves = await refused(stuck)
        stated_twice = await refused(twice)
    check(
        "a peer's statement whose next_cursor never moves forward, or that states "
        "one request on two pages, is refused whole",
        "does not move forward" in never_moves and "stated twice" in stated_twice,
        f"{never_moves!r} {stated_twice!r}",
    )
    check(
        "the origin's signed statement lines verify at the consumer, and a "
        "page read as another period's is refused whole",
        consumer_uid in read.lines and wrong_period,
        f"{sorted(read.lines)} {wrong_period}",
    )
    check(
        "reconciled with what the consumer owes the peer: none found; another "
        "amount is amount_mismatch, a request stated nowhere missing_at_peer, "
        "one never sent missing_here",
        not clean
        and mismatch == {ReconFindingKind.AMOUNT_MISMATCH: 1}
        and missing == {ReconFindingKind.MISSING_AT_PEER: 1}
        and unknown == {ReconFindingKind.MISSING_HERE: 1},
        f"{clean} {mismatch} {missing} {unknown}",
    )


# timing-window: the longest the attempt writer's background flush may take to
# land a request's timing row; the wait ends as soon as it is there.
TIMING_WAIT_SECONDS = 30.0


async def _no_rating(_request_id: int) -> None:
    """The ingest's enqueue: the test rates the request itself, after the
    ingest committed (:func:`rate_or_hold`)."""


async def receipts(db: Database, consumer: str, consumer_uid: str) -> None:
    print("\n== receipts ==")
    request = await InferenceRequest.objects.using(db).filter(uid=consumer_uid).first()
    receipt = (
        await UsageReceipt.objects.using(db)
        .filter(request_uid=consumer_uid, finality="provisional")
        .first()
    )
    inbound = (
        await IrxInboundRequest.objects.using(db)
        .filter(peer_request_id=consumer_uid)
        .first()
    )
    reported = (
        await UsageRecord.objects.using(db)
        .filter(request_id=request.id, source=UsageSource.PROVIDER_REPORT)
        .first()
    )
    check(
        "the origin's receipt of the forwarded call was kept at the consumer "
        "as evidence, and no provider report was made of it",
        receipt is not None
        and receipt.status is ReceiptStatus.TAKEN
        and receipt.peer_request_uid == inbound.request_uid
        and reported is None,
        f"{receipt and (receipt.status, receipt.refusal)} {reported}",
    )
    # The hop's overhead is this router's end to end (its AttemptTiming row)
    # less the origin's served_us. The timing row is written by the attempt
    # writer's background flush, not on the request, so the view is read once
    # that row has landed.
    if request is not None:
        deadline = time.monotonic() + TIMING_WAIT_SECONDS
        while time.monotonic() < deadline:
            landed = await (
                AttemptTiming.objects.using(db)
                .filter(request_id=request.id, outcome=AttemptOutcome.SUCCEEDED)
                .exists()
            )
            if landed:
                break
            await asyncio.sleep(0.05)
    hops = await peer_hops(trailing_window("24h", utc_now()), db)
    origin_hops = [
        h for h in hops if isinstance(h, dict) and h["peer"] == f"irx:{ORIGIN}"
    ]
    check(
        "the receipt states how long the origin took, and the operator's "
        "per-peer view reads the hop's overhead from it (this router's end to "
        "end less that)",
        receipt is not None
        and receipt.served_us is not None
        and receipt.served_us > 0
        and len(origin_hops) == 1
        and int(origin_hops[0]["answers"]) >= 1,
        f"{receipt and receipt.served_us} {hops}",
    )
    # The origin's own provider reports other numbers for the origin's
    # request: its usage becomes final on them.
    origin_request = (
        await InferenceRequest.objects.using(db).filter(uid=inbound.request_uid).first()
    )
    snapshot = (
        await RequestSnapshot.objects.using(db)
        .filter(request_id=origin_request.id)
        .first()
    )
    acme = await Provider.objects.using(db).filter(id=snapshot.provider_id).first()
    trailer = (
        await UsageRecord.objects.using(db)
        .filter(request_id=origin_request.id)
        .order_by("id")
        .first()
    )
    corrected = {
        **trailer.reported,
        "tokens_out": trailer.reported["tokens_out"] + 1,
        "content_tokens_out": trailer.reported["content_tokens_out"] + 1,
    }
    await ingest_provider_report(
        acme,
        ProviderReport(
            request_uid=origin_request.uid,
            generation_id="acme-correction",
            metrics=corrected,
        ),
        enqueue_rating=_no_rating,
        engine=MeterEngine(db),
        db=db,
    )
    with override_setting(HOST, ORIGIN):
        pushed = await push_final_receipts(db)
        again = await push_final_receipts(db)
    final = (
        await UsageReceipt.objects.using(db)
        .filter(request_uid=consumer_uid, finality="final")
        .first()
    )
    check(
        "the origin pushes a final receipt of its provider's numbers once "
        "(a second run sends nothing); the consumer took it",
        pushed == 1
        and again == 0
        and final is not None
        and final.status is ReceiptStatus.TAKEN
        and final.metrics == corrected,
        f"{pushed} {again} {final and (final.status, final.refusal, final.metrics)}",
    )
    # The origin's rater, run here on the corrected request (the correction
    # was ingested in this process, not by the origin's server).
    before = await _receivable(db, origin_request.id)
    outcome = await rate_or_hold(origin_request.id, db=db)
    after = await _receivable(db, origin_request.id)
    findings, finding = await reconcile_now(db, consumer_uid)
    check(
        "the origin re-rated the correction: its receivable from the consumer grew",
        outcome is not None and after > before,
        f"{outcome} {before} {after}",
    )
    consumer_record = (
        await UsageRecord.objects.using(db)
        .filter(
            request_id=request.id,
            source=UsageSource.PROVIDER_REPORT,
            finality=UsageFinality.FINAL,
        )
        .first()
    )

    async def settled() -> bool:
        await rate_or_hold(request.id, db=db)
        _found, one = await reconcile_now(db, consumer_uid)
        return one is None

    # timing-window: both raters are driven here; the bound only names a
    # rating that never lands.
    await await_until(settled, 30.0, desc="the consumer's payable matches")
    findings, finding = await reconcile_now(db, consumer_uid)
    check(
        "the consumer took the correction as FINAL (before its deadline) and, "
        "both rated, owes exactly what the origin bills: no finding for it",
        consumer_record is not None
        and consumer_record.reported == corrected
        and finding is None,
        f"{consumer_record and consumer_record.reported} {findings} "
        f"{finding and (finding.ours, finding.theirs)}",
    )
    stranger = http_post(
        f"{consumer}{RECEIPTS_PATH}",
        "eyJhbGciOiJFZERTQSJ9.eyJyb3V0ZXIiOiJpcng6c3RyYW5nZXIifQ.AA",
        content_type="application/jose",
    )
    garbage = http_post(
        f"{consumer}{RECEIPTS_PATH}", "not a jws", content_type="application/jose"
    )
    kept = await UsageReceipt.objects.using(db).count()
    header = b64url_encode(
        jcs({"alg": "EdDSA", "kid": "forged", "typ": "irx-usage+jws"})
    )
    claims = b64url_encode(
        jcs({"router": f"irx:{ORIGIN}", "irx_request_id": consumer_uid})
    )
    forged = [
        http_post(
            f"{consumer}{RECEIPTS_PATH}",
            f"{header}.{claims}.{b64url_encode(bytes([n]) * 64)}",
            content_type="application/jose",
        ).status
        for n in range(20)
    ]
    check(
        "the consumer's receipts endpoint refuses a router it does not import "
        "from (403), what is not a JWS (400), and 20 forged receipts naming the "
        "origin and our request (401 each, not one row kept)",
        (stranger.status, garbage.status) == (403, 400)
        and forged == [401] * 20
        and await UsageReceipt.objects.using(db).count() == kept,
        f"{stranger.status} {garbage.status} {forged}",
    )


async def peer_credit(
    db: Database, consumer: str, initech_key: str, peer_slug: str
) -> None:
    print("\n== peer credit ==")
    consumer_view = (
        await PeerRouter.objects.using(db).filter(router_id=f"irx:{ORIGIN}").first()
    )
    at = await db.query_val("SELECT clock_timestamp()")
    owed = (await peer_exposure(consumer_view, "USD", at, db)).owed
    await set_peer_credit(
        consumer_view.id, "USD", owed, by=None, reason="prepaid, spent", db=db
    )
    reached = await peer_exposure(
        consumer_view, "USD", await db.query_val("SELECT clock_timestamp()"), db
    )
    refused = _chat(consumer, initech_key, _body(provider={"only": [peer_slug]}))
    await set_peer_credit(
        consumer_view.id, "USD", owed + 100, by=None, reason="topped up", db=db
    )
    served = _chat(consumer, initech_key, _body(provider={"only": [peer_slug]}))
    check(
        "the consumer owes the peer what it forwarded; a line at that amount "
        "is reached and a peer-only call is 409 peer_credit; raised, it is "
        "served",
        owed > 0
        and reached.reached
        and is_unified(refused, 409)
        and "peer_credit" in refused.body
        and served.status == 200,
        f"{owed} {reached} {refused.status} {refused.body[:200]} {served.status}",
    )


def _cancel_token(ring: SigningKeyring, request_id: str, typ: str = CANCEL_TYPE) -> str:
    at = utc_now()
    return ring.sign(
        jcs(
            {
                "irx": "1.0",
                "router": f"irx:{CONSUMER}",
                "irx_request_id": request_id,
                "at": at.isoformat(),
            }
        ),
        at=at,
        headers={"typ": typ},
    )


async def cancels(
    db: Database,
    origin: str,
    consumer: str,
    umbrella_key: str,
    initech_key: str,
    peer_slug: str,
    fake: str,
    ended_uid: str,
) -> None:
    print("\n== cancel ==")
    ring = await load_keyring(
        PURPOSE, await db.query_val("SELECT clock_timestamp()"), db
    )

    def post(token: str) -> E2EResponse:
        return http_post(
            f"{origin}{CANCEL_PATH}",
            token,
            headers=bearer(umbrella_key),
            content_type="application/jose",
        )

    unknown = post(_cancel_token(ring, "never-sent"))
    forged = post(_cancel_token(ring, ended_uid, typ="irx-ad+jws"))
    ended = post(_cancel_token(ring, ended_uid))
    check(
        "an id the origin never took is 404, a token that is not a cancel "
        "401, a request that already ended 409",
        (unknown.status, forged.status, ended.status) == (404, 401, 409),
        f"{unknown.status} {forged.status} {ended.status} {ended.body[:200]}",
    )
    known = {r.peer_request_id for r in await IrxInboundRequest.objects.using(db).all()}
    http_post(
        f"{fake}/_script/acme/us-east",
        {"default": {"mode": "ok"}, "queue": [{"mode": "stall", "stall_ms": 4000}]},
    ).expect(200)
    stalled = threading.Thread(
        target=_chat,
        args=(consumer, initech_key, _body(provider={"only": [peer_slug]})),
    )
    stalled.start()

    async def taken() -> IrxInboundRequest | None:
        for row in (
            await IrxInboundRequest.objects.using(db).exclude(request_uid="").all()
        ):
            if row.peer_request_id not in known:
                return row
        return None

    # timing-window: the origin takes the stalled call within a second; the
    # bound only turns a call that never arrives into a named failure.
    await await_until(taken, 30.0, desc="the origin took the stalled call")
    row = await taken()
    cancelled = post(_cancel_token(ring, row.peer_request_id))
    request = (
        await InferenceRequest.objects.using(db).filter(uid=row.request_uid).first()
    )
    stalled.join()
    check(
        "the consumer's signed cancel of a call still in flight cancels the "
        "origin's request",
        cancelled.status == 200 and request.state is RequestState.CANCELLED,
        f"{cancelled.status} {cancelled.body[:200]} {request.state}",
    )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    with (
        AppRunner(FAKE_APP, port=UPSTREAM_PORT, readiness_path="/health") as upstream,
        AppRunner(
            APP, port=ORIGIN_PORT, readiness_path="/health", env=_env(ORIGIN)
        ) as a,
        AppRunner(
            APP, port=CONSUMER_PORT, readiness_path="/health", env=_env(CONSUMER)
        ) as b,
        override_setting(ALLOW_HTTP, True),
        override_setting(ALLOWED_PRIVATE_NETWORKS, ["127.0.0.0/8"]),
    ):
        umbrella_key = mint(sign_in(a.url(), "uma"), "umbrella", "irx").raw
        initech_key = mint(sign_in(b.url(), "cara"), "initech", "irx").raw
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        db = Database(DB_URL, max_size=8)
        loop.run_until_complete(db.connect())
        set_db(db)
        try:
            peer_slug = loop.run_until_complete(federate(db, umbrella_key))
            consumer_uid = forwarded(
                b.url(), a.url(), initech_key, peer_slug, upstream.url()
            )
            used_key = loop.run_until_complete(origin_side(db, consumer_uid))
            refusals(a.url(), umbrella_key, used_key, initech_key)
            loop.run_until_complete(settlement(db, a.url(), umbrella_key, consumer_uid))
            loop.run_until_complete(receipts(db, b.url(), consumer_uid))
            loop.run_until_complete(peer_credit(db, b.url(), initech_key, peer_slug))
            loop.run_until_complete(
                cancels(
                    db,
                    a.url(),
                    b.url(),
                    umbrella_key,
                    initech_key,
                    peer_slug,
                    upstream.url(),
                    consumer_uid,
                )
            )
        finally:
            loop.run_until_complete(db.disconnect())
            loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
