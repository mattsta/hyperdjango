"""Federation across three routers on their own databases: loops, a bilateral hop, transit, withdrawal, a filter, resync.

Three marketplaces — A, B and C — each on the native server over its own
database (A the file's, B and C declared below), each with its own
``IRX_HOST``, signing key and ``/.well-known/irx``, seeded alike with their
deployments pointed at one fake provider (``scripts/_fake_provider.py``).
This process peers them as their operators would (``scripts/_irx_routers.
py``) and drives the verbs AS each router; the requests cross over HTTP.

* **loops** — A exports publicly; B imports A and re-exports publicly with
  transit; A imports B: B's own ads become offers at A, and A's own ads
  wrapped by B are refused ``loop`` (A is on their path);
* **a bilateral hop** — A's customer asks A for Llama from B only: A
  forwards to B, B serves it from its deployment, the answer comes back
  (non-streamed and streamed) and A takes B's receipt;
* **transit** — B imports C at a 300 bps markup and pauses its own
  providers; its re-export carries C's ads as hops of B stating that markup
  (what B's card for them bills A); A's imports of B's own ads
  are withdrawn and C's arrive with path [C, B], owing B C's price × 1.03;
  A's customer's call goes A → B → C (C records it from B with path [A, B]);
* **withdrawal** — C ends its export: B's imports of C close, B's re-export
  withdraws them, and A's imported offers of them close;
* **a filter** — B resumes its providers, publishes an offer in the EU, and
  exports only what an EU-only policy selects: A holds B's EU offer and not
  its US one;
* **resync** — A re-reads B's snapshot whole: no offer is duplicated, none
  that B carries is lost;
* **below the keep** — B's feeds lose their first half to the retention
  sweep and A's position goes back to 0 (a new importer of an old feed): the
  next import run sees a first event past the next seq, resyncs from B's
  snapshot and ends at B's head, with the same offers — never stuck.

Hop limits, extended expiries, attribute upgrades and route leaks are
refused inside :func:`services.marketplace.federation.chain.unwrap`, proven
case by case in ``scripts/test_marketplace_irx_chain_unit.py``.

Run: uv run hyper-test e2e_irx_topology

Measured peak RSS: about 1.3 GB in the run JSON (this process, three setup
subprocesses, three marketplace servers and the fake provider).
"""

# hyper-test: e2e
# hyper-test-isolation: database  # three routers, three databases
# hyper-test-databases: router_b, router_c

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _irx_routers import (  # noqa: E402
    FAKE_APP,
    Router,
    acting,
    connect,
    disconnect,
    peer,
)
from _marketplace_e2e import bearer, mint, sign_in  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    http_post,
)

from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.jws import b64url_decode, strict_json  # noqa: E402
from hyperdjango.pricing import quantize_for_ledger  # noqa: E402
from hyperdjango.retention import purge  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import JSONObject  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    ExportSpec,
    end_export_policy,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.imports import (  # noqa: E402
    resync_peer,
    run_imports,
)
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    OfferSpec,
    publish_offer,
    set_provider_state,
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    Deployment,
    ExportScope,
    ImportedAd,
    ImportState,
    IrxFeedEntry,
    IrxImportPosition,
    IrxInboundRequest,
    Listing,
    Offer,
    PriceParty,
    Provider,
    ProviderKind,
    ProviderState,
    RateCard,
    RateCardPrice,
    UsageReceipt,
)
from services.marketplace.seed import MISTRAL, token_prices  # noqa: E402

LLAMA = "meta-llama/llama-3.1-70b"
UPSTREAM = TEST_PORTS["irx_upstream"]
OPEN = ExportSpec({}, export_scope=ExportScope.ANYONE)


def _router(name: str, alias: str) -> Router:
    return Router(
        name,
        TEST_PORTS[f"irx_router_{name.lower()}"],
        isolated_database_url(alias=alias),
        UPSTREAM,
    )


A = _router("A", "")
B = _router("B", "router_b")
C = _router("C", "router_c")


def _chat(router: Router, key: str, slug: str, *, stream: bool = False) -> E2EResponse:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
        "provider": {"only": [slug]},
    }
    if stream:
        body["stream"] = True
    return http_post(f"{router.url}/v1/chat/completions", body, headers=bearer(key))


async def _active(router: Router, peer_name: str) -> list[ImportedAd]:
    with acting(router) as db:
        return (
            await ImportedAd.objects.using(db)
            .filter(peer_id=router.peers[peer_name].id, state=ImportState.ACTIVE)
            .order_by("id")
            .all()
        )


async def _peer_slug(router: Router, peer_name: str) -> str:
    with acting(router) as db:
        provider = (
            await Provider.objects.using(db)
            .filter(id=router.peers[peer_name].provider_id)
            .first()
        )
        return provider.slug


async def _export(router: Router, spec: ExportSpec, reason: str) -> None:
    with acting(router) as db:
        await set_export_policy(None, spec, reason, by=None, db=db)
        await run_exports(db)


async def _pull(router: Router) -> None:
    with acting(router) as db:
        await run_imports(db)


def _layers(token: str) -> list[dict]:
    """A chain token's layers, outermost first (read, not verified — the
    import verified them)."""
    found: list[dict] = []
    while True:
        payload = strict_json(b64url_decode(token.split(".")[1]), "layer")
        found.append(payload)
        inner = payload.get("inner") if isinstance(payload, dict) else None
        if not isinstance(inner, str):
            return found
        token = inner


# ── Phases ───────────────────────────────────────────────────────────────────


async def loops() -> None:
    print("\n== loops ==")
    await _export(A, OPEN, "public")
    await peer(B, A)
    await _pull(B)
    await _export(
        B,
        ExportSpec({}, export_scope=ExportScope.ANYONE, include_transit=True),
        "public",
    )
    await peer(A, B)
    await _pull(A)
    with acting(A) as db:
        rows = await ImportedAd.objects.using(db).filter(peer_id=A.peers["B"].id).all()
    looped = [r for r in rows if r.refusal.startswith("loop")]
    taken = [r for r in rows if r.state is ImportState.ACTIVE]
    check(
        "A takes B's own ads and refuses its own ads wrapped by B: loop",
        taken and looped and all(r.origin_router_id == B.router_id for r in taken),
        f"{[(r.state.value, r.refusal[:40]) for r in rows]}",
    )


async def bilateral(key: str) -> None:
    print("\n== a bilateral hop ==")
    slug = await _peer_slug(A, "B")
    plain = _chat(A, key, slug)
    streamed = _chat(A, key, slug, stream=True)
    with acting(B) as db:
        taken_at_b = (
            await IrxInboundRequest.objects.using(db).exclude(request_uid="").count()
        )
    uid = plain.headers.get("x-marketplace-request", "")
    with acting(A) as db:
        receipt = await UsageReceipt.objects.using(db).filter(request_uid=uid).first()
    check(
        "A's customer is served by B's offer through the hop, non-streamed and "
        "streamed; B took both, A took B's receipt",
        plain.status == 200
        and streamed.status == 200
        and "data: [DONE]" in streamed.body
        and taken_at_b == 2
        and receipt is not None
        and receipt.status.value == "taken",
        f"{plain.status} {plain.body[:200]} {streamed.status} {taken_at_b} {receipt}",
    )


async def transit(key: str) -> None:
    print("\n== transit ==")
    await _export(C, OPEN, "public")
    await peer(B, C, markup_bps=300)
    await _pull(B)
    with acting(B) as db:
        for provider in (
            await Provider.objects.using(db).filter(kind=ProviderKind.DIRECT).all()
        ):
            await set_provider_state(provider.id, ProviderState.PAUSED, db=db)
    with acting(B) as db:
        await set_export_policy(
            None,
            ExportSpec(
                {},
                export_scope=ExportScope.ANYONE,
                include_transit=True,
            ),
            "transit",
            by=None,
            db=db,
        )
        b_run = await run_exports(db)
    b_imports = await _active(B, "C")
    await _pull(A)
    with acting(A) as db:
        a_rows = [
            (r.state.value, r.refusal[:120], r.path)
            for r in await ImportedAd.objects.using(db)
            .filter(peer_id=A.peers["B"].id)
            .all()
        ]
    active = await _active(A, "B")
    via_c = [a for a in active if a.path == [C.router_id, B.router_id]]
    wrong: list[str] = []
    with acting(A) as db:
        for held in via_c:
            layers = _layers(held.jws)
            origin_prices = {
                p["metric"]: Decimal(p["amount"]) for p in layers[-1]["prices"]
            }
            card = (
                await RateCard.objects.using(db).filter(offer_id=held.offer_id).first()
            )
            for row in (
                await RateCardPrice.objects.using(db)
                .filter(rate_card_id=card.id, party=PriceParty.PROVIDER)
                .all()
            ):
                expected = quantize_for_ledger(
                    origin_prices[row.dimension] * Decimal("1.03")
                )
                if row.amount != expected:
                    wrong.append(f"{row.dimension} {row.amount} != {expected}")
    check(
        "B's own ads at A are withdrawn and C's arrive through B: path [C, B], "
        "A owing B C's price × 1.03",
        via_c and len(via_c) == len(active) and not wrong,
        f"{[(a.path, a.state.value) for a in active]} {wrong[:3]} "
        f"B imports of C {[(i.state.value, i.refusal) for i in b_imports]} {b_run} "
        f"A rows {a_rows}",
    )
    slug = await _peer_slug(A, "B")
    served = _chat(A, key, slug)
    with acting(C) as db:
        at_c = (
            await IrxInboundRequest.objects.using(db)
            .exclude(request_uid="")
            .order_by("-id")
            .first()
        )
    check(
        "A's customer's call goes A → B → C: served, and C took it from B with "
        "path [A, B]",
        served.status == 200
        and at_c is not None
        and at_c.path == [A.router_id, B.router_id],
        f"{served.status} {served.body[:200]} {at_c and at_c.path}",
    )


async def withdrawal() -> None:
    print("\n== withdrawal ==")
    before = await _active(A, "B")
    with acting(C) as db:
        await end_export_policy(None, "closing", by=None, db=db)
        await run_exports(db)
    await _pull(B)
    with acting(B) as db:
        await run_exports(db)
    await _pull(A)
    after = await _active(A, "B")
    with acting(A) as db:
        still = (
            await Offer.objects.using(db)
            .filter(id__in=[a.offer_id for a in before])
            .current()
            .count()
        )
    check(
        "C withdraws: B's imports of C close, B's re-export withdraws them, "
        "and A's offers of them close",
        before and not after and still == 0,
        f"{len(before)} {len(after)} {still}",
    )


async def eu_filter() -> None:
    print("\n== a filter ==")
    with acting(B) as db:
        for provider in (
            await Provider.objects.using(db).filter(kind=ProviderKind.DIRECT).all()
        ):
            await set_provider_state(provider.id, ProviderState.ACTIVE, db=db)
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        mistral = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
        listing = (
            await Listing.objects.using(db)
            .filter(provider_id=globex.id, model_id=mistral.id)
            .first()
        )
        deployment = (
            await Deployment.objects.using(db).filter(listing_id=listing.id).first()
        )
        await publish_offer(
            globex,
            OfferSpec(
                listing_id=listing.id,
                mode="batch",
                tier="priority",
                deployment_id=deployment.id,
                cards=(CardSpec("batch", "USD", token_prices("1.40", "7.00")),),
            ),
            by=None,
            db=db,
        )
    await _export(
        B,
        ExportSpec(
            {"regions": {"allow": ["eu"]}},
            export_scope=ExportScope.ANYONE,
        ),
        "EU only",
    )
    await _pull(A)
    models = set()
    with acting(A) as db:
        for held in await _active(A, "B"):
            model = (
                await CatalogModel.objects.using(db).filter(id=held.model_id).first()
            )
            models.add(model.slug)
    check(
        "under an EU-only export policy A holds B's EU offer and not its US one",
        models == {MISTRAL},
        f"{models}",
    )


async def resync() -> None:
    print("\n== resync ==")
    before = sorted((a.ad_id, a.offer_id) for a in await _active(A, "B"))
    with acting(A) as db:
        await resync_peer(A.peers["B"], db)
        offers = (
            await Offer.objects.using(db)
            .filter(id__in=[offer_id for _ad, offer_id in before])
            .current()
            .count()
        )
    after = sorted((a.ad_id, a.offer_id) for a in await _active(A, "B"))
    check(
        "A re-reads B's snapshot whole: the same offers, none duplicated, none lost",
        before and after == before and offers == len(before),
        f"{before} {after} {offers}",
    )


async def below_the_keep() -> None:
    print("\n== below the keep ==")
    before = sorted((a.ad_id, a.offer_id) for a in await _active(A, "B"))
    heads: dict[str, int] = {}
    with acting(B) as db:
        for feed in set(
            await IrxFeedEntry.objects.using(db).values_list("feed", flat=True).all()
        ):
            head = await (
                IrxFeedEntry.objects.using(db)
                .filter(feed=feed)
                .order_by("-seq")
                .values_list("seq", flat=True)
                .first()
            )
            heads[feed] = int(head)
            await purge(
                IrxFeedEntry,
                before=await db.query_val("SELECT clock_timestamp()"),
                where=Q(feed=feed, seq__lte=head // 2),
                db=db,
            )
    with acting(A) as db:
        await db.execute(
            "UPDATE irx_import_positions SET seen = 0 WHERE peer_id = $1",
            A.peers["B"].id,
        )
        await run_imports(db)
        position = (
            await IrxImportPosition.objects.using(db)
            .filter(peer_id=A.peers["B"].id)
            .first()
        )
    after = sorted((a.ad_id, a.offer_id) for a in await _active(A, "B"))
    check(
        "a position below B's keep resyncs from the snapshot: the position ends at "
        "one of B's feed heads, the same offers, none duplicated",
        before
        and after == before
        and position is not None
        and position.seen in heads.values()
        and position.seen > 0,
        f"{heads} {position and position.seen} {before} {after}",
    )


async def tour(key: str) -> None:
    for router in (A, B, C):
        await connect(router)
    try:
        await loops()
        await bilateral(key)
        await transit(key)
        await withdrawal()
        await eu_filter()
        await resync()
        await below_the_keep()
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
