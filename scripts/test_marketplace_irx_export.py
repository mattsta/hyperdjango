"""The export: policies, signed ads, the gapless feed (FED-2).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process, with ``IRX_HOST`` set and a signing key generated:

* **nothing to sign** — no host, or no key valid: a run writes nothing;
* **ads** — a public policy exports one ad per live, priced,
  unrestricted offer whose deployment declares its promises (a second is
  published on globex's declared eu-west deployment, so two models carry
  ads); an offer that promises nothing is left out as ``undeclared``, one
  in a mode that sells reserved capacity as ``reserved``: the feed's seqs
  are 1…n with no gap, every ad a
  compact JWS (``typ: irx-ad+jws``) our published key verifies, naming our
  router as origin, and every price exactly the card's customer price times
  exactly (what this router bills the peer's organization);
* **conditions** — an offer priced by time-of-week cards (acme's peak and
  off-peak) states the card in force and expires at the card's next change
  (or its TTL, whichever is first); a card's override under a platform
  predicate travels in the ad with the predicate's definition (globex's
  filtered completions billed nothing); a PRIVATE offer on a bilateral feed
  that includes private offers and exports to anyone is still marked
  ``peer_only`` (so a re-export of it is a route leak downstream);
* **idempotent** — a second run with nothing changed writes nothing; one
  model's inputs moved with no change writes nothing and never withdraws
  another model's ads (a run recomputes only the models that moved);
* **a change** — a new policy granting fewer hops re-issues every ad (new
  seq, same ad ids);
* **expiry** — an ad within an hour of expiring is issued again, alone;
* **withdrawal** — the policy ended, the next run withdraws every ad with a
  signed withdraw notice;
* **the public tier** — an anonymous read of the public feed carries
  ``Cache-Control: public, max-age=30`` and ``Vary: Authorization``; past
  ``IRX_PUBLIC_RPM`` reads a minute from one address it is 429 (retry-after
  and the IETF policy);
* **reads** — ``GET /irx/v1/feed`` pages the public feed by ``after`` and
  ``limit`` (``next_after`` is the last seq), ``GET /irx/v1/snapshot`` lists
  what it carries now; before any policy the feed is 404, and once its
  policy ended it still serves its ledger (the withdrawals are how its
  readers learn) with an empty snapshot.

Run: uv run hyper-test marketplace_irx_export

Measured peak RSS: about 500 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jws import generate_key, published_keys, verify  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import quantize_for_ledger  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.types import JSONValue  # noqa: E402
from hyperdjango.write_authority import authority_objects  # noqa: E402

# The service's app installs the routes and the jobs.
from services.marketplace.app import app  # noqa: E402
from services.marketplace.book_inputs import book_inputs_moved  # noqa: E402
from services.marketplace.federation import peers  # noqa: E402
from services.marketplace.federation.api import PUBLIC_RPM  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    AD_TYPE,
    WITHDRAW_TYPE,
    ExportSpec,
    end_export_policy,
    peer_feed,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.identity import HOST, PURPOSE  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    OfferSpec,
    OverrideSpec,
    grant_access,
    load_offer_cards,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    PUBLIC_FEED,
    AccessEffect,
    AccessRule,
    CatalogModel,
    Deployment,
    ExportScope,
    FeedEventKind,
    IrxAd,
    IrxFeedEntry,
    Listing,
    PeerRouter,
    PeerState,
    PeerTier,
    Predicate,
    PriceParty,
    Provider,
    RateCard,
    RateCardPrice,
)
from services.marketplace.seed import MISTRAL, token_prices  # noqa: E402

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
ROUTER = "router.example.com"
DAY = timedelta(days=1)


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


async def _entries(db: Database) -> list[IrxFeedEntry]:
    return (
        await IrxFeedEntry.objects.using(db)
        .filter(feed=PUBLIC_FEED)
        .order_by("seq")
        .all()
    )


async def _card_prices(db: Database, offer_id: int) -> dict[str, set[Decimal]]:
    """The customer usage prices of ``offer_id``'s cards on the base
    (``any``) predicate — what the offer is listed at, by metric: one per
    card (which is in force is the card's window's, at the ad's instant)."""
    cards = await RateCard.objects.using(db).filter(offer_id=offer_id).all()
    base = (
        await Predicate.objects.using(db)
        .filter(code="any", owner_provider_id=None)
        .first()
    )
    rows = (
        await RateCardPrice.objects.using(db)
        .filter(
            rate_card_id__in=[c.id for c in cards],
            party=PriceParty.CUSTOMER,
            predicate_id=base.id,
        )
        .all()
    )
    found: dict[str, set[Decimal]] = {}
    for r in rows:
        found.setdefault(r.dimension, set()).add(r.amount)
    return found


async def _second_promised_offer(db: Database) -> None:
    """A mistral-large batch/priority offer on globex's eu-west deployment
    (whose promises the seed declares): a second model with a promised ad,
    its filtered completions billed nothing (an override under the seed's
    platform ``content-filter`` predicate); and a priority/standard one there
    PRIVATE to umbrella (an allow rule under the seed's
    ``globex-umbrella-only``)."""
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
    umbrella_only = (
        await Predicate.objects.using(db)
        .filter(owner_provider_id=globex.id, code="globex-umbrella-only")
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
    private = await publish_offer(
        globex,
        OfferSpec(
            listing_id=listing.id,
            mode="priority",
            tier="standard",
            deployment_id=deployment.id,
            cards=(CardSpec("private", "USD", token_prices("1.10", "5.00")),),
        ),
        by=None,
        db=db,
    )
    await grant_access(
        globex, private.id, umbrella_only.id, AccessEffect.ALLOW, by=None, db=db
    )


async def run_checks(db: Database) -> None:
    await _second_promised_offer(db)
    print("\n== nothing to sign ==")
    with override_setting(HOST, ""):
        hostless = await run_exports(db)
    with override_setting(HOST, ROUTER):
        keyless = await run_exports(db)
        now = await _now(db)
        await generate_key(
            PURPOSE, "r1", not_before=now - DAY, expires=now + 30 * DAY, db=db
        )
        await ads_tour(db)
    check(
        "no host, or no key valid: a run writes nothing",
        (hostless.upserts, keyless.upserts) == (0, 0),
    )


async def conditions(db: Database, payloads: list[JSONValue]) -> None:
    print("\n== conditions ==")
    ttl = timedelta(hours=6)
    windowed: list[str] = []
    wrong: list[str] = []
    overridden: list[JSONValue] = []
    for payload in payloads:
        offer_id = int(str(payload["offer_ref"]).removeprefix("o_"))
        cards = (await load_offer_cards([offer_id], db))[offer_id]
        issued = datetime.fromisoformat(str(payload["issued_at"]))
        expires = datetime.fromisoformat(str(payload["expires_at"]))
        change = cards.next_change(issued)
        expected = issued + ttl if change is None else min(issued + ttl, change)
        if change is not None:
            windowed.append(str(payload["ad_id"]))
        if expires != expected:
            wrong.append(f"{offer_id}: {expires} != {expected}")
        overridden.extend(payload.get("overrides", []))
    filtered = [
        o
        for o in overridden
        if o["predicate"]["code"] == "content-filter"
        and o["predicate"]["phase"] == "output"
        and o["predicate"]["attributes"] == {"finish_reason": ["content_filter"]}
        and o["metric"] == "tokens_out"
        and Decimal(o["amount"]) == 0
    ]
    check(
        "a windowed offer's ad ends at its card's next change (or its TTL, "
        "whichever is first); globex's content-filter override travels with "
        "its predicate's definition",
        windowed and not wrong and filtered,
        f"{windowed} {wrong[:3]} {overridden}",
    )


async def private_scope(db: Database) -> None:
    print("\n== a private offer's scope ==")
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    await (
        authority_objects(PeerRouter, peers)
        .using(db)
        .bulk_create(
            [
                PeerRouter(
                    router_id="irx:umbrella.example",
                    base_url="https://umbrella.example",
                    tier=PeerTier.BILATERAL,
                    org_id=umbrella.id,
                    state=PeerState.ACTIVE,
                )
            ]
        )
    )
    peer = (
        await PeerRouter.objects.using(db)
        .filter(router_id="irx:umbrella.example")
        .first()
    )
    await set_export_policy(
        peer.id,
        ExportSpec({}, export_scope=ExportScope.ANYONE, include_private=True),
        "bilateral, private included",
        by=None,
        db=db,
    )
    await run_exports(db)
    scopes: dict[str, str] = {}
    keys = {k.kid: k for k in await published_keys(PURPOSE, await _now(db), db)}
    for ad in await IrxAd.objects.using(db).filter(feed=peer_feed(peer.id)).all():
        payload = verify(ad.jws, keys.get, at=await _now(db)).json()
        offer_id = int(str(payload["offer_ref"]).removeprefix("o_"))
        private = await AccessRule.objects.using(db).filter(offer_id=offer_id).exists()
        scopes[f"{offer_id}{'*' if private else ''}"] = str(payload["export_scope"])
    check(
        "on a bilateral feed exporting to anyone with private offers included, "
        "the private offer's ad is peer_only and the rest anyone",
        any(k.endswith("*") for k in scopes)
        and all((v == "peer_only") == k.endswith("*") for k, v in scopes.items()),
        f"{scopes}",
    )


async def ads_tour(db: Database) -> None:
    client = TestClient(app)
    none_yet = client.get("/irx/v1/feed")
    print("\n== ads ==")
    await set_export_policy(None, ExportSpec({}), "launch", by=None, db=db)
    first = await run_exports(db)
    entries = await _entries(db)
    keys = {k.kid: k for k in await published_keys(PURPOSE, await _now(db), db)}
    at = await _now(db)
    verified = [verify(e.jws, keys.get, at=at) for e in entries]
    payloads = [v.json() for v in verified]
    mismatched: list[str] = []
    for payload in payloads:
        offer_id = int(str(payload["offer_ref"]).removeprefix("o_"))
        card = await _card_prices(db, offer_id)
        for price in payload["prices"]:
            base = card.get(price["metric"], set())
            if Decimal(price["amount"]) not in {quantize_for_ledger(b) for b in base}:
                mismatched.append(
                    f"{offer_id}:{price['metric']} ad {price['amount']} card {base}"
                )
    check(
        "a public policy exports one signed ad per priced offer: "
        "seqs 1…n gapless, every JWS an irx-ad our key verifies with us as "
        "origin, every price exactly its card's (the one in force)",
        first.upserts > 0
        and [e.seq for e in entries] == list(range(1, len(entries) + 1))
        and all(e.kind is FeedEventKind.UPSERT for e in entries)
        and all(v.header.get("typ") == AD_TYPE for v in verified)
        and all(p["origin"] == f"irx:{ROUTER}" for p in payloads)
        and first.left_out.get("undeclared", 0) > 0
        and first.left_out.get("reserved", 0) > 0
        and not mismatched,
        f"{first} {mismatched[:5]}",
    )
    await conditions(db, payloads)
    n = len(entries)
    ads_by_model: dict[int, int] = {}
    for ad in await IrxAd.objects.using(db).filter(feed=PUBLIC_FEED).all():
        ads_by_model[ad.model_id] = ads_by_model.get(ad.model_id, 0) + 1
    one_model = min(ads_by_model)
    async with db.transaction():
        await book_inputs_moved(db, models=(one_model,))
    scoped = await run_exports(db)
    check(
        "one model's inputs moved with no change to its ads: the run reads that "
        "model alone and writes nothing — the other models' ads are never "
        "withdrawn for not having been re-read",
        len(ads_by_model) > 1 and scoped.upserts == 0 and scoped.withdrawals == 0,
        f"{scoped} {ads_by_model}",
    )
    again = await run_exports(db)
    check(
        "a run with nothing changed writes nothing",
        again.upserts == 0 and again.withdrawals == 0,
    )

    print("\n== a change ==")
    await set_export_policy(
        None, ExportSpec({}, max_hops=1), "fewer hops", by=None, db=db
    )
    changed = await run_exports(db)
    latest = (await _entries(db))[n:]
    ad_ids = {e.ad_id for e in entries}
    doubled = [verify(e.jws, keys.get, at=await _now(db)).json() for e in latest]
    check(
        "a new policy granting fewer hops re-issues every ad: new seqs, the same ad ids",
        changed.upserts == n
        and {e.ad_id for e in latest} == ad_ids
        and [e.seq for e in latest] == list(range(n + 1, 2 * n + 1))
        and all(p["prices"] for p in doubled),
        f"{changed}",
    )

    print("\n== expiry ==")
    one = await IrxAd.objects.using(db).filter(feed=PUBLIC_FEED).order_by("id").first()
    await db.execute(
        "UPDATE irx_ads SET expires_at = clock_timestamp() + interval '30 minutes' "
        "WHERE id = $1",
        one.id,
    )
    refreshed = await run_exports(db)
    tail = (await _entries(db))[-1]
    check(
        "an ad within a quarter of its TTL of expiring is issued again, alone, "
        "under the same ad id",
        refreshed.upserts == 1 and tail.ad_id == one.ad_id and tail.seq == 2 * n + 1,
        f"{refreshed}",
    )

    print("\n== reads ==")
    page = client.get("/irx/v1/feed?after=0&limit=2").json()
    rest = client.get(f"/irx/v1/feed?after={page['next_after']}&limit=500").json()
    snapshot = client.get("/irx/v1/snapshot").json()
    check(
        "the public feed is read from after by limit (next_after is the last seq); "
        "the snapshot lists every ad it carries now; with no policy yet the feed "
        "was 404",
        none_yet.status == 404
        and [e["seq"] for e in page["entries"]] == [1, 2]
        and page["next_after"] == 2
        and rest["entries"][0]["seq"] == 3
        and len(rest["entries"]) == 2 * n + 1 - 2
        and len(snapshot["entries"]) == n,
        f"{none_yet.status} {page.get('next_after')} {len(snapshot.get('entries', []))}",
    )
    anonymous = client.get("/irx/v1/feed?after=0&limit=1")

    print("\n== withdrawal ==")
    await end_export_policy(None, "closing", by=None, db=db)
    gone = await run_exports(db)
    withdrawn = [e for e in await _entries(db) if e.kind is FeedEventKind.WITHDRAW]
    notices = [verify(e.jws, keys.get, at=await _now(db)) for e in withdrawn]
    closed = client.get(f"/irx/v1/feed?after={2 * n + 1}")
    emptied = client.get("/irx/v1/snapshot")
    check(
        "the policy ended: the next run withdraws every ad with a signed notice; "
        "the feed still serves its ledger — the withdrawals — and its snapshot "
        "is empty",
        gone.withdrawals == n
        and len(withdrawn) == n
        and all(v.header.get("typ") == WITHDRAW_TYPE for v in notices)
        and closed.status == 200
        and [e["kind"] for e in closed.json()["entries"]] == ["withdraw"] * n
        and emptied.status == 200
        and emptied.json()["entries"] == [],
        f"{gone} {closed.status} {emptied.status}",
    )
    # Last: the limiter's window keeps a denial for its minute.
    with override_setting(PUBLIC_RPM, 1):
        limited = client.get("/irx/v1/feed?after=0&limit=1")
    check(
        "an anonymous read of the public feed may be cached a short while and "
        "varies on the credential; past the per-address rate it is 429 with "
        "retry-after and the IETF policy naming its limit",
        anonymous.headers.get("Cache-Control") == "public, max-age=30"
        and anonymous.headers.get("Vary") == "Authorization"
        and limited.status == 429
        and int(limited.headers.get("retry-after", "0")) >= 1
        and "irx_public_feed" in limited.headers.get("ratelimit-policy", ""),
        f"{anonymous.headers} {limited.status}",
    )
    await private_scope(db)


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run_checks(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
