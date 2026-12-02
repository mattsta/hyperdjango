"""Federation across three routers on their own databases: promises and spot prices through a transit.

C originates, B is a transit (it pauses its own providers and re-exports
C's ads, keeping what it proxies 30 days — its policy's
``transit_downgrade``), A imports B (bilateral) and also C directly
(community). Every router on its own database, key and identity
(``scripts/_irx_routers.py``); requests cross over HTTP to one fake
provider behind C.

* **the promise through the chain** — C's Llama deployment trains on
  nothing (attested by a third party) and keeps nothing; B states on its
  hop the 30-day retention it adds (the only part that weakens the ad):
  A's imported policy keeps prompts 30 days and still holds C's
  third-party training claim (the bilateral tier accepts it); through the
  direct community peering the same claim is ``self`` (the tier's cap);
* **customers' policies decide** — a zero-retention customer is refused
  the transit offer (409, the routing policy) and served without it; a
  customer requiring never-train attested by a third party is refused the
  community import and served through B (A → B → C);
* **spot across two hops** — C posts a tick; B takes it on its import and
  re-exports; A's imported offer carries C's tick times B's import markup
  (1.03), exactly; a call sent through B is locked at B, and B's to C at C
  (each router's snapshot holds its lock);
* **a markup changed** — B's operator raises its import markup on C from
  300 to 500 bps: B's next import run re-takes C's ads (card and hop at 500)
  and re-exports. Before A has pulled, A still owes the old price, which B no
  longer locks — A's call through B is refused at A (it never reaches B)
  instead of going unlocked; once A has pulled, what A owes B per metric is
  exactly what B's card bills, and the call is served.

Run: uv run hyper-test e2e_irx_attributes

Measured peak RSS: about 1.3 GB in the run JSON (this process, three setup
subprocesses, three marketplace servers and the fake provider).
"""

# hyper-test: e2e
# hyper-test-isolation: database  # three routers, three databases
# hyper-test-databases: router_b, router_c

import asyncio
import sys
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _irx_routers import (  # noqa: E402
    DAY,
    FAKE_APP,
    Router,
    acting,
    connect,
    disconnect,
    peer,
)
from _marketplace_e2e import bearer, is_unified, mint, sign_in  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    http_post,
)

from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.jws import load_keyring  # noqa: E402
from hyperdjango.pricing import quantize_for_ledger  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import JSONObject, field  # noqa: E402
from services.marketplace.attributes import AttestationSpec, attest  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    ExportSpec,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.identity import PURPOSE  # noqa: E402
from services.marketplace.federation.imports import run_imports  # noqa: E402
from services.marketplace.federation.peers import enable_import  # noqa: E402
from services.marketplace.federation.wake import WAKE_PATH, WAKE_TYPE  # noqa: E402
from services.marketplace.market import set_provider_state  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    PUBLIC_FEED,
    Attestation,
    CatalogModel,
    DeploymentPolicy,
    ExportScope,
    ImportedAd,
    ImportState,
    InferenceRequest,
    IrxInboundRequest,
    Listing,
    Offer,
    PeerRouter,
    PeerTier,
    PriceParty,
    PromptRetention,
    Provider,
    ProviderKind,
    ProviderState,
    RateCard,
    RateCardPrice,
    RequestSnapshot,
    SpotMode,
    SpotTick,
)
from services.marketplace.policy import ensure_any_predicate  # noqa: E402
from services.marketplace.spot import (  # noqa: E402
    SpotPolicySpec,
    post_tick,
    set_spot_policy,
)

LLAMA = "meta-llama/llama-3.1-70b"
UPSTREAM = TEST_PORTS["irx_attr_upstream"]
OPEN = ExportSpec({}, export_scope=ExportScope.ANYONE)
KEEPS_30_DAYS = {"prompt_retention": "bounded:30"}


def _router(name: str, alias: str) -> Router:
    return Router(
        name,
        TEST_PORTS[f"irx_attr_{name.lower()}"],
        isolated_database_url(alias=alias),
        UPSTREAM,
    )


A = _router("A", "")
B = _router("B", "router_b")
C = _router("C", "router_c")


def _chat(key: str, provider: JSONObject) -> E2EResponse:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
        "provider": provider,
    }
    return http_post(f"{A.url}/v1/chat/completions", body, headers=bearer(key))


async def _slug(router: Router, peer_name: str) -> str:
    with acting(router) as db:
        provider = (
            await Provider.objects.using(db)
            .filter(id=router.peers[peer_name].provider_id)
            .first()
        )
        return provider.slug


async def _imported_policy(router: Router, peer_name: str) -> DeploymentPolicy:
    with acting(router) as db:
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        held = (
            await ImportedAd.objects.using(db)
            .filter(
                peer_id=router.peers[peer_name].id,
                state=ImportState.ACTIVE,
                model_id=llama.id,
            )
            .first()
        )
        return (
            await DeploymentPolicy.objects.using(db)
            .filter(deployment_id=held.deployment_id)
            .current()
            .first()
        )


async def origin_c() -> Decimal:
    """C's Llama offer: its training claim attested by a third party, a
    spot tick posted; exported to anyone. The tick's price."""
    with acting(C) as db:
        now = await db.query_val("SELECT clock_timestamp()")
        for policy in await DeploymentPolicy.objects.using(db).current().all():
            await attest(
                policy.id,
                AttestationSpec(
                    "training_use",
                    Attestation.THIRD_PARTY,
                    "https://audits.example/c-training",
                    now + 30 * DAY,
                ),
                by=None,
                db=db,
            )
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        listing = (
            await Listing.objects.using(db)
            .filter(provider_id=acme.id, model_id=llama.id)
            .first()
        )
        offer = (
            await Offer.objects.using(db)
            .filter(listing_id=listing.id, deployment_id__isnull=False)
            .current()
            .first()
        )
        await set_spot_policy(
            acme,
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
        tick = Decimal("0.50")
        await post_tick(
            offer.id,
            {"tokens_in": tick},
            provider_prices=None,
            ttl=timedelta(hours=1),
            source=SpotMode.PUSH,
            key="c-tick",
            by=None,
            db=db,
        )
        await set_export_policy(None, OPEN, "public", by=None, db=db)
        await run_exports(db)
    return tick


async def transit_b() -> None:
    """B imports C at 300 bps, pauses its own providers and re-exports what
    it imported, keeping what it proxies 30 days."""
    await peer(B, C, markup_bps=300)
    with acting(B) as db:
        await run_imports(db)
        for provider in (
            await Provider.objects.using(db).filter(kind=ProviderKind.DIRECT).all()
        ):
            await set_provider_state(provider.id, ProviderState.PAUSED, db=db)
        await set_export_policy(
            None,
            ExportSpec(
                {},
                export_scope=ExportScope.ANYONE,
                include_transit=True,
                transit_downgrade=KEEPS_30_DAYS,
            ),
            "transit",
            by=None,
            db=db,
        )
        await run_exports(db)


async def promises() -> None:
    print("\n== the promise through the chain ==")
    via_b = await _imported_policy(A, "B")
    direct = await _imported_policy(A, "C")
    check(
        "through B, A's imported policy keeps prompts 30 days (B's hop) and "
        "holds C's third-party training claim; through the community "
        "peering the claim is self",
        via_b.prompt_retention is PromptRetention.BOUNDED
        and via_b.retention_days == 30
        and via_b.attestation == {"training_use": "third_party"}
        and direct.prompt_retention is PromptRetention.NONE
        and direct.attestation == {},
        f"{via_b.prompt_retention} {via_b.retention_days} {via_b.attestation} "
        f"{direct.prompt_retention} {direct.attestation}",
    )


async def customers(key: str) -> None:
    print("\n== customers' policies decide ==")
    via_b = await _slug(A, "B")
    direct = await _slug(A, "C")
    zdr = _chat(key, {"only": [via_b], "zdr": True})
    plain = _chat(key, {"only": [via_b]})
    attested = {"data_collection": "deny", "min_attestation": "third_party"}
    community = _chat(key, {"only": [direct], **attested})
    through_b = _chat(key, {"only": [via_b], **attested})
    check(
        "zero retention refuses the transit offer (409) and it serves without; "
        "never-train attested by a third party refuses the community import "
        "and is served through B",
        is_unified(zdr, 409)
        and plain.status == 200
        and is_unified(community, 409)
        and through_b.status == 200,
        f"{zdr.status} {plain.status} {community.status} {through_b.status} "
        f"{through_b.body[:200]}",
    )


async def spot(tick: Decimal, key: str) -> None:
    print("\n== spot across two hops ==")
    with acting(A) as db:
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        held = (
            await ImportedAd.objects.using(db)
            .filter(
                peer_id=A.peers["B"].id,
                state=ImportState.ACTIVE,
                model_id=llama.id,
            )
            .first()
        )
        posted = await SpotTick.objects.using(db).filter(offer_id=held.offer_id).first()
    owed = quantize_for_ledger(tick * Decimal("1.03"))
    served = _chat(key, {"only": [await _slug(A, "B")]})
    uid = served.headers.get("x-marketplace-request", "")

    async def locked(router: Router, peer_request: str) -> tuple[str, str]:
        with acting(router) as db:
            row = (
                await IrxInboundRequest.objects.using(db)
                .filter(peer_request_id=peer_request)
                .first()
            )
            if row is None:
                return "", ""
            request = (
                await InferenceRequest.objects.using(db)
                .filter(uid=row.request_uid)
                .first()
            )
            snapshot = (
                await RequestSnapshot.objects.using(db)
                .filter(request_id=request.id)
                .first()
            )
            return row.request_uid, snapshot.price_lock_id

    b_uid, at_b = await locked(B, uid)
    _c_uid, at_c = await locked(C, b_uid)
    check(
        "A's import carries C's tick times B's import markup (1.03), exactly; "
        "a call through B is locked at B, and B's to C at C",
        posted is not None
        and Decimal(posted.provider_prices["tokens_in"]) == owed
        and served.status == 200
        and at_b != ""
        and at_c != "",
        f"{posted and posted.provider_prices} {owed} {served.status} {at_b!r} {at_c!r}",
    )


async def _base_prices(
    router: Router, offer_id: int, party: PriceParty
) -> dict[str, Decimal]:
    with acting(router) as db:
        base = await ensure_any_predicate(db)
        card = await RateCard.objects.using(db).filter(offer_id=offer_id).first()
        return {
            r.dimension: r.amount
            for r in await RateCardPrice.objects.using(db)
            .filter(rate_card_id=card.id, predicate_id=base.id, party=party)
            .all()
        }


async def _llama_import(router: Router, peer_name: str) -> ImportedAd:
    with acting(router) as db:
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        return (
            await ImportedAd.objects.using(db)
            .filter(
                peer_id=router.peers[peer_name].id,
                state=ImportState.ACTIVE,
                model_id=llama.id,
            )
            .first()
        )


async def remarked(key: str) -> None:
    print("\n== a markup changed ==")
    with acting(B) as db:
        view = await PeerRouter.objects.using(db).filter(id=B.peers["C"].id).first()
        await enable_import(view.id, 500, view.import_key, "reprice", by=None, db=db)
        await run_imports(db)
        await run_exports(db)
        inbound_before = await IrxInboundRequest.objects.using(db).count()
    stale = _chat(key, {"only": [await _slug(A, "B")]})
    with acting(B) as db:
        inbound_after = await IrxInboundRequest.objects.using(db).count()
    with acting(A) as db:
        await run_imports(db)
    at_b = await _llama_import(B, "C")
    at_a = await _llama_import(A, "B")
    billed = await _base_prices(B, at_b.offer_id, PriceParty.CUSTOMER)
    owed = await _base_prices(A, at_a.offer_id, PriceParty.PROVIDER)
    only = {"only": [await _slug(A, "B")]}
    began = time.monotonic()
    served = _chat(key, only)
    took = time.monotonic() - began
    check(
        "B re-took C's ads at 500 bps; before A pulled, A's call through B was "
        "refused at A and never reached B; after, what A owes B per metric is "
        "what B's card bills, and the call is served",
        at_b.markup_bps == 500
        and stale.status != 200
        and inbound_after == inbound_before
        and billed
        and owed == billed
        and served.status == 200,
        f"{at_b.markup_bps} {stale.status} {stale.body[:160]} "
        f"{inbound_before}->{inbound_after} {billed} {owed} {served.status} "
        f"in {took:.2f}s {served.body[:300]}",
    )


async def driven_here() -> None:
    """The routers run no federation passes of their own (MARKETPLACE_IRX_JOBS
    off, as _irx_routers starts them): every export, import and pull above
    is a step this test took, at the moment it chose. A peer's wake — the
    one thing that would make a router pull on its own — is accepted and
    queues nothing."""
    print("\n== the test drives every step ==")
    with acting(B) as db:
        at = await db.query_val("SELECT clock_timestamp()")
        ring = await load_keyring(PURPOSE, at, db)
        token = ring.sign(
            jcs(
                {
                    "irx": "1.0",
                    "router": B.router_id,
                    "to": A.router_id,
                    "feed": PUBLIC_FEED,
                    "at": at.isoformat(),
                }
            ),
            at=at,
            headers={"typ": WAKE_TYPE},
        )
    woke = http_post(
        f"{A.url}{WAKE_PATH}",
        token.encode("ascii"),
        content_type="application/jose",
    )
    check(
        "B's signed wake is accepted by A and queues no pull",
        field(woke.expect(202), "queued", bool) is False,
        f"{woke.status} {woke.body[:200]}",
    )


async def tour(key: str) -> None:
    for router in (A, B, C):
        await connect(router)
    try:
        tick = await origin_c()
        await transit_b()
        await peer(A, B)
        await peer(A, C, tier=PeerTier.COMMUNITY)
        with acting(A) as db:
            await run_imports(db)
        await promises()
        await customers(key)
        await spot(tick, key)
        await remarked(key)
        await driven_here()
    finally:
        for router in (A, B, C):
            await disconnect(router)


def main() -> bool:
    for router in (A, B, C):
        failed = router.seed()
        check(
            f"router {router.name}'s database is set up and seeded", not failed, failed
        )
    with (
        AppRunner(FAKE_APP, port=UPSTREAM, readiness_path="/health"),
        A.serve(),
        B.serve(),
        C.serve(),
    ):
        key = mint(sign_in(A.url, "cara"), "initech", "irx").raw
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(tour(key))
        finally:
            loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
