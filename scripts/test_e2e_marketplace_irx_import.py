"""Federation end to end: the marketplace importing its own feed over HTTP.

One database, two routers: the served one (``IRX_HOST`` its own address,
the ORIGIN) and this process acting as a second (``consumer.example``, the
CONSUMER) — this process exports as the origin and imports as the consumer
(a router importing from itself is a loop). The consumer proposes the
origin as its peer, activates and imports from it, and pulls — every step
over real HTTP through the SSRF-pinned client (loopback let through by the
development settings):

* **identity** — proposing fetches ``/.well-known/irx`` and records the peer
  with its key, its router id bound to the address it was fetched from;
* **import** — the peer becomes a provider here (``kind=peer``, under a
  spread contract); after an export at 100 bps, a pull takes every ad in seq
  order (the position at the feed's head) and each becomes an offer whose card
  owes the peer the advertised price (provider side) and charges the
  customer that times 1.05 (the import markup) at the ledger scale; the
  origin's third-party-attested training use arrives with its evidence and
  lapse, accepted (a bilateral peer) on the imported deployment's policy;
  an ad's override (globex's filtered completions billed nothing, under the
  platform ``content-filter`` predicate) becomes the imported card's
  override under this router's own predicate of that code, owed and charged
  as a base price is;
* **no re-export** — an export run after the import writes nothing: the
  imported offers are a peer's and the policy does not re-export;
* **spot** — the origin posts a tick on its offer; the consumer's pull
  posts it on the imported offer at the path's markups and its own (the
  peer owed the advertised tick, the customer that times 1.05), without
  republishing the offer; the same tick seen again is not posted twice;
* **a refresh** — every ad near its expiry is issued again with the same
  body under a new seq: the pull changes no offer (a refresh);
* **transit** — the consumer re-exports what it imported under a policy
  that includes transit: each ad a hop (``irx-hop+jws``) around the token
  it received, one edge fewer, that unwraps to the path [origin, consumer]
  with the consumer's markup; a policy without transit leaves them out;
* **withdrawal** — the export policy ended, the export withdraws, and the
  pull closes every imported offer (their ads withdrawn);
* **wakes** — the origin wakes its peer after its feed moved: the served
  router takes a wake signed by an active peer it imports from (202, a pull
  of that peer queued) and refuses the rest by name: a router it does not
  import from (403), a token that is not a wake or is addressed to another
  router (401), a stale one (400),
  more than 30 a minute (429).

Run: uv run hyper-test e2e_marketplace_irx_import

Measured peak RSS: about 520 MB in the run JSON (this process, the setup
subprocess and the native server).
"""

# hyper-test: e2e

import asyncio
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    http_post,
    hyper_setup,
    service_app,
    service_seed,
)

# The service's app: its verbs, its jobs.
import services.marketplace.app  # noqa: E402, F401
from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jws import (  # noqa: E402
    b64url_decode,
    generate_key,
    load_keyring,
    strict_json,
)
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import quantize_for_ledger  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from services.marketplace.attributes import AttestationSpec, attest  # noqa: E402
from services.marketplace.federation.chain import unwrap  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    HOP_TYPE,
    ExportSpec,
    end_export_policy,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.identity import (  # noqa: E402
    ALLOW_HTTP,
    ALLOWED_PRIVATE_NETWORKS,
    HOST,
    PURPOSE,
    SCHEME,
)
from services.marketplace.federation.imports import run_imports  # noqa: E402
from services.marketplace.federation.peers import (  # noqa: E402
    FetchBudget,
    activate_peer,
    enable_import,
    propose_peer,
    router_keys,
)
from services.marketplace.federation.wake import (  # noqa: E402
    WAKE_PER_MINUTE,
    WAKE_TYPE,
    send_wakes,
)
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    OfferSpec,
    OverrideSpec,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    PUBLIC_FEED,
    Attestation,
    CatalogModel,
    Deployment,
    DeploymentPolicy,
    ExportScope,
    FeedEventKind,
    ImportedAd,
    ImportState,
    IrxAd,
    IrxFeedEntry,
    IrxImportPosition,
    Listing,
    Offer,
    PeerTier,
    Predicate,
    PriceParty,
    Provider,
    ProviderKind,
    RateCard,
    RateCardPrice,
    SpotMode,
    SpotTick,
)
from services.marketplace.policy import ensure_any_predicate  # noqa: E402
from services.marketplace.seed import MISTRAL, token_prices  # noqa: E402
from services.marketplace.spot import (  # noqa: E402
    SpotPolicySpec,
    post_tick,
    set_spot_policy,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
PORT = TEST_PORTS["marketplace_irx_import"]
HOST_PORT = f"127.0.0.1:{PORT}"
CONSUMER = "consumer.example"
OPEN = ExportSpec({}, export_scope=ExportScope.ANYONE)
DAY = timedelta(days=1)
IMPORT_MARKUP = 500


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _live_imports(db: Database) -> list[ImportedAd]:
    return (
        await ImportedAd.objects.using(db)
        .filter(state=ImportState.ACTIVE)
        .order_by("id")
        .all()
    )


async def _offer_prices(
    db: Database, offer_id: int
) -> dict[str, tuple[Decimal, Decimal]]:
    """``offer_id``'s card: metric → (customer, provider), its base rows."""
    card = await RateCard.objects.using(db).filter(offer_id=offer_id).first()
    base = await ensure_any_predicate(db)
    rows = (
        await RateCardPrice.objects.using(db)
        .filter(rate_card_id=card.id, predicate_id=base.id)
        .all()
    )
    customer = {r.dimension: r.amount for r in rows if r.party is PriceParty.CUSTOMER}
    provider = {r.dimension: r.amount for r in rows if r.party is PriceParty.PROVIDER}
    return {m: (customer[m], provider.get(m, Decimal(-1))) for m in customer}


async def _override_offer(db: Database) -> int:
    """A mistral-large batch/priority offer on globex's eu-west deployment
    (whose promises the seed declares), its filtered completions billed
    nothing under the seed's platform ``content-filter`` predicate: that
    predicate's id."""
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
    content_filter = (
        await Predicate.objects.using(db)
        .filter(owner_provider_id__isnull=True, code="content-filter")
        .first()
    )
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=listing.id,
            mode="batch",
            tier="priority",
            deployment_id=deployment.id,
            cards=(
                CardSpec(
                    "batch",
                    "USD",
                    token_prices("1.40", "7.00"),
                    overrides=(
                        OverrideSpec(content_filter.id, "tokens_out", Decimal(0)),
                    ),
                ),
            ),
        ),
        by=None,
        db=db,
    )
    return content_filter.id


async def tour(db: Database) -> None:
    now = await _now(db)
    await generate_key(
        PURPOSE, "r1", not_before=now - DAY, expires=now + 30 * DAY, db=db
    )
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()

    print("\n== identity ==")
    peer = await propose_peer(
        f"http://{HOST_PORT}",
        PeerTier.BILATERAL,
        umbrella.id,
        "loopback",
        by=None,
        db=db,
    )
    check(
        "proposing fetched the served router's identity: its router id bound to "
        "the address, its key recorded",
        peer.router_id == f"irx:{HOST_PORT}" and peer.identity_fetched_at is not None,
        peer.router_id,
    )
    await activate_peer(peer.id, "go", agreement_ref="LOOP-1", by=None, db=db)
    peer = await enable_import(peer.id, IMPORT_MARKUP, "", "import", by=None, db=db)
    provider = await Provider.objects.using(db).filter(id=peer.provider_id).first()
    check(
        "importing made the peer a provider here (kind peer)",
        provider is not None and provider.kind is ProviderKind.PEER,
    )

    print("\n== import ==")
    lapse = (await _now(db)) + 30 * DAY
    for held_policy in await DeploymentPolicy.objects.using(db).current().all():
        await attest(
            held_policy.id,
            AttestationSpec(
                "training_use",
                Attestation.THIRD_PARTY,
                "https://audits.example/training",
                lapse,
            ),
            by=None,
            db=db,
        )
    content_filter = await _override_offer(db)
    await set_export_policy(None, OPEN, "public", by=None, db=db)
    exported = await run_exports(db)
    with override_setting(HOST, CONSUMER):
        pulled = await run_imports(db)
    live = await _live_imports(db)
    head = await IrxFeedEntry.objects.using(db).filter(feed=PUBLIC_FEED).count()
    position = await IrxImportPosition.objects.using(db).filter(peer_id=peer.id).first()
    wrong: list[str] = []
    for held in live:
        for metric, (customer, owed) in (
            await _offer_prices(db, held.offer_id)
        ).items():
            if customer != quantize_for_ledger(owed * Decimal("1.05")):
                wrong.append(f"{held.offer_id}:{metric} {customer} vs {owed}")
    check(
        "a pull took every exported ad in seq order (the position at the feed's "
        "head); each became an offer owing the peer its advertised price and "
        "charging the customer that times 1.05 at the ledger scale",
        exported.upserts > 0
        and pulled.events == head
        and not pulled.failures
        and position is not None
        and position.seen == head
        and len(live) == exported.upserts
        and not wrong,
        f"{exported} {pulled} {wrong[:3]} "
        f"{[(a.state.value, a.refusal) for a in await ImportedAd.objects.using(db).all()]}",
    )

    overridden: list[tuple[PriceParty, Decimal]] = []
    for held in live:
        card = await RateCard.objects.using(db).filter(offer_id=held.offer_id).first()
        overridden.extend(
            (r.party, r.amount)
            for r in await RateCardPrice.objects.using(db)
            .filter(rate_card_id=card.id, predicate_id=content_filter)
            .all()
        )
    check(
        "the ad's content-filter override became the imported card's, under "
        "this router's own predicate: the peer owed nothing and the customer "
        "charged nothing for a filtered completion",
        sorted(overridden, key=lambda o: o[0].value)
        == [(PriceParty.CUSTOMER, Decimal(0)), (PriceParty.PROVIDER, Decimal(0))],
        f"{overridden}",
    )

    imported_policies = [
        await DeploymentPolicy.objects.using(db)
        .filter(deployment_id=held.deployment_id)
        .current()
        .first()
        for held in live
    ]
    check(
        "the origin's third-party-attested training use arrives with its "
        "evidence and lapse, accepted on each imported deployment's policy",
        bool(imported_policies)
        and all(
            ip is not None
            and ip.attestation == {"training_use": "third_party"}
            and ip.evidence == {"training_use": "https://audits.example/training"}
            and ip.attested_until == lapse
            for ip in imported_policies
        ),
        f"{[(ip.attestation, ip.attested_until) for ip in imported_policies if ip]}",
    )

    print("\n== no re-export ==")
    again = await run_exports(db)
    check(
        "an export after the import writes nothing: imported offers are a "
        "peer's and the policy does not re-export",
        again.upserts == 0 and again.left_out.get("transit", 0) >= len(live),
        f"{again}",
    )

    print("\n== spot ==")
    offers_before = {a.ad_id: a.offer_id for a in live}
    origin_ad = (
        await IrxAd.objects.using(db)
        .filter(feed=PUBLIC_FEED, withdrawn=False)
        .order_by("id")
        .first()
    )
    origin_offer = await Offer.objects.using(db).filter(id=origin_ad.offer_id).first()
    listing = await Listing.objects.using(db).filter(id=origin_offer.listing_id).first()
    origin_provider = (
        await Provider.objects.using(db).filter(id=listing.provider_id).first()
    )
    await set_spot_policy(
        origin_provider,
        origin_offer.id,
        SpotPolicySpec(
            metrics=("tokens_in",),
            floor={"tokens_in": Decimal(0)},
            ceiling={"tokens_in": Decimal(10)},
            max_step_bps=5000,
            min_interval=timedelta(seconds=60),
            default_ttl=timedelta(hours=1),
            lock_ttl=timedelta(seconds=60),
        ),
        by=None,
        db=db,
    )
    await post_tick(
        origin_offer.id,
        {"tokens_in": Decimal("0.50")},
        provider_prices=None,
        ttl=timedelta(hours=1),
        source=SpotMode.PUSH,
        key="origin-tick-1",
        by=None,
        db=db,
    )
    spotted = await run_exports(db)
    with override_setting(HOST, CONSUMER):
        await run_imports(db)
    imported = (
        await ImportedAd.objects.using(db)
        .filter(peer_id=peer.id, ad_id=origin_ad.ad_id)
        .first()
    )
    ticks = await SpotTick.objects.using(db).filter(offer_id=imported.offer_id).all()
    owed = Decimal("0.50")
    check(
        "the origin's tick reaches the imported offer: the peer owed the "
        "advertised tick, the customer that times 1.05; the offer is the same",
        spotted.upserts >= 1
        and imported.offer_id == offers_before[origin_ad.ad_id]
        and imported.spot_seq > 0
        and len(ticks) == 1
        and Decimal(ticks[0].provider_prices["tokens_in"]) == owed
        and Decimal(ticks[0].prices["tokens_in"])
        == quantize_for_ledger(owed * Decimal("1.05")),
        f"{spotted} {imported.spot_seq} {[(t.prices, t.provider_prices) for t in ticks]}",
    )
    live = await _live_imports(db)

    print("\n== a refresh ==")
    # Each ad's OWN expiry, brought near: an ad priced by time-of-week cards
    # already expires no later than its card's next change, and a re-issue
    # cannot outlive that change either. Setting every ad to one fixed
    # "now + 30 minutes" made the check fail in the half hour before any
    # card in the seed flipped: the capped ad, correctly, was not issued
    # again. One second under its own expiry is near expiry and always
    # strictly earlier than what a re-issue gives it, at any hour.
    await db.execute(
        "UPDATE irx_ads SET expires_at = "
        "LEAST(expires_at, clock_timestamp() + interval '30 minutes') "
        "- interval '1 second'"
    )
    reissued = await run_exports(db)
    with override_setting(HOST, CONSUMER):
        refreshed = await run_imports(db)
    after = {a.ad_id: a.offer_id for a in await _live_imports(db)}
    check(
        "every ad near expiry is issued again (same body, new seq): the pull "
        "takes each, changes no offer and posts no tick again",
        reissued.upserts == len(live)
        and refreshed.events == len(live)
        and after == offers_before
        and await SpotTick.objects.using(db).filter(offer_id=imported.offer_id).count()
        == 1,
        f"{reissued} {refreshed}",
    )

    print("\n== transit ==")
    head = await IrxFeedEntry.objects.using(db).filter(feed=PUBLIC_FEED).count()
    with override_setting(HOST, CONSUMER):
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
        await run_exports(db)
    hops = [
        e
        for e in await IrxFeedEntry.objects.using(db)
        .filter(feed=PUBLIC_FEED, seq__gt=head, kind=FeedEventKind.UPSERT)
        .order_by("seq")
        .all()
        if e.ad_id in offers_before
    ]
    at = await _now(db)

    budget = FetchBudget.from_settings()

    async def keys_for(router_id: str):
        # Both routers sign with this database's keyring; the origin's keys
        # come through its identity as any remote router's would.
        if router_id == f"irx:{CONSUMER}":
            return await router_keys(f"irx:{HOST_PORT}", db, budget)
        return await router_keys(router_id, db, budget)

    chains = [
        await unwrap(
            e.jws, sender=f"irx:{CONSUMER}", keys_for=keys_for, at=at, ours="irx:c"
        )
        for e in hops
    ]
    received = {a.ad_id: a.jws for a in await _live_imports(db)}
    inners = {
        e.ad_id: strict_json(b64url_decode(e.jws.split(".")[1]), "hop").get("inner")
        for e in hops
    }
    headers = {
        strict_json(b64url_decode(e.jws.split(".")[0]), "header").get("typ")
        for e in hops
    }
    check(
        "the consumer re-exports each import as a hop (irx-hop+jws) around "
        "exactly the token it received: path [origin, consumer], one edge "
        "fewer, its markup its import markup on the origin (what it bills)",
        len(hops) == len(offers_before)
        and headers == {HOP_TYPE}
        and inners == {ad_id: received[ad_id] for ad_id in inners}
        and all(c.path == (f"irx:{HOST_PORT}", f"irx:{CONSUMER}") for c in chains)
        and all(
            c.hops[0].markup_bps == IMPORT_MARKUP and c.hops[0].max_hops_remaining == 1
            for c in chains
        ),
        f"{len(hops)} {len(offers_before)} {headers}",
    )

    print("\n== withdrawal ==")
    await set_export_policy(None, OPEN, "origin again", by=None, db=db)
    await end_export_policy(None, "closing", by=None, db=db)
    withdrawn = await run_exports(db)
    with override_setting(HOST, CONSUMER):
        await run_imports(db)
    at = await _now(db)
    still = [
        o
        for o in await Offer.objects.using(db)
        .filter(id__in=list(offers_before.values()))
        .current(at)
        .all()
    ]
    states = {
        a.state
        for a in await ImportedAd.objects.using(db)
        .filter(peer_id=peer.id, ad_id__in=list(offers_before))
        .all()
    }
    check(
        "the export withdrew every ad and the pull closed every imported offer",
        withdrawn.withdrawals >= len(live)
        and not still
        and states == {ImportState.WITHDRAWN},
        f"{withdrawn} {len(still)} {states}",
    )

    await wakes(db)


def _wake_token(
    ring,
    router: str,
    at: datetime,
    typ: str = WAKE_TYPE,
    to: str = f"irx:{HOST_PORT}",
) -> str:
    return ring.sign(
        jcs(
            {
                "irx": "1.0",
                "router": router,
                "to": to,
                "feed": PUBLIC_FEED,
                "at": at.isoformat(),
            }
        ),
        at=at,
        headers={"typ": typ},
    )


async def wakes(db: Database) -> None:
    print("\n== wakes ==")
    delivered = await send_wakes((PUBLIC_FEED,), db)
    at = await _now(db)
    ring = await load_keyring(PURPOSE, at, db)
    url = f"http://{HOST_PORT}/irx/v1/wake"
    ours = f"irx:{HOST_PORT}"

    seen: list[str] = []

    def post(token: str) -> int:
        answer = http_post(url, token, content_type="application/jose")
        seen.append(answer.body[:160])
        return answer.status

    stranger = post(_wake_token(ring, "irx:stranger.example", at))
    not_wake = post(_wake_token(ring, ours, at, typ="irx-ad+jws"))
    elsewhere = post(_wake_token(ring, ours, at, to="irx:elsewhere.example"))
    stale = post(_wake_token(ring, ours, at - timedelta(minutes=10)))
    statuses = [post(_wake_token(ring, ours, at)) for _ in range(WAKE_PER_MINUTE + 1)]
    check(
        "the origin's wake is delivered (202); a router not imported from is "
        "403, a token that is not a wake 401, one addressed to another router "
        "401, a stale one 400, past 30 a minute 429",
        delivered == 1
        and (stranger, not_wake, elsewhere, stale) == (403, 401, 401, 400)
        and 202 in statuses
        and statuses[-1] == 429,
        f"{delivered} {stranger} {not_wake} {stale} {statuses[-3:]} {seen[:4]}",
    )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_IRX_HOST": HOST_PORT,
        "HYPER_IRX_SCHEME": "http",
        # The tour drives every export and import itself and asserts what each
        # step leaves; the served router's own minute passes would export or
        # pull between a step and its assertion (a refresh it re-issued
        # before the tour's run_exports read 2 upserts of 3, 3 events).
        "HYPER_MARKETPLACE_IRX_JOBS": "0",
    }
    with (
        AppRunner(APP, port=PORT, readiness_path="/health", env=env),
        override_setting(HOST, HOST_PORT),
        override_setting(SCHEME, "http"),
        override_setting(ALLOW_HTTP, True),
        override_setting(ALLOWED_PRIVATE_NETWORKS, ["127.0.0.0/8"]),
    ):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        db = Database(DB_URL, max_size=8)
        loop.run_until_complete(db.connect())
        set_db(db)
        try:
            loop.run_until_complete(tour(db))
        finally:
            loop.run_until_complete(db.disconnect())
            loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
