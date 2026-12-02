"""The attribute registry, deployment policies and routing-policy scopes
against a seeded database (``services.marketplace.attributes``,
``attribute_bits``, ``routing``).

One database, ``hyper setup --drop --seed``. Then:

  - **the registry**: the seed's regions, groups, certifications and
    parameters hold bits; a group or region code already taken is a 409, a
    region naming an unregistered group or starting with a family prefix is
    refused by name; a write that would take the registry past 512 codes is
    refused whole (409) with nothing allocated;
  - **declaring**: a provider declares only on its own deployments (another
    provider's is the 404 of one that does not exist); retention days out of
    step with the retention, processing regions without the deployment's own,
    an unregistered certification are refused by name; a declared policy is
    on the listing's index rows in the same transaction — its id, the
    deployment's region, its context limit and the mask the registry makes
    of it; declaring again ends the previous interval and moves the rows;
  - **attesting**: the operator's attestation of a claim is a NEW interval
    (the attested one ends), the index mask gains the ``attested>=`` bit;
    attesting a policy no longer in force, a claim the policy does not make,
    evidence that is not https, is refused; the index row carries the lapse
    instant, and a market view read after it (no sweep run) already lacks the
    attested bit — the mask the lapsed promise makes; when ``attested_until``
    passes (the wall clock moved), the lapse sweep replaces the policy with
    the same promise self-attested and the index mask loses the bit;
  - **predicates**: a provider predicate naming an unregistered offer
    attribute is refused; one naming registered ones compiles to masks;
  - **routing policies**: set at the organization and a client app, an app
    stating a weaker restriction is refused 403 before anything is written, the
    organization's routing generation rises with every write,
    ``routing_policy_for`` hands back the same compiled object for the same
    generation key and a new one after a write, another organization's
    write keeps this organization's table and compile, a cleared policy
    leaves the app's layer out.

Run: uv run hyper-test marketplace_attributes

Peak RSS: about 400 MB (the setup subprocess, then one small pool).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from services.marketplace.attribute_bits import (  # noqa: E402
    MAX_BITS,
    AttributeRegistryFull,
    AttributeUnknown,
    attested_code,
    attribute_registry,
    decode_mask,
    deployment_mask,
    registry_covering,
    row_mask,
)
from services.marketplace.attributes import (  # noqa: E402
    AttestationRefused,
    AttestationSpec,
    AttributeRefused,
    AttributeTaken,
    PolicySpec,
    allocate_codes,
    attest,
    declare_policy,
    define_region,
    define_region_group,
    lapse_attestations,
)
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    MarketNotFound,
    MarketView,
    MetricPrice,
    OfferSpec,
    compiled_predicates,
    market_view,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    Attestation,
    AttributeBit,
    CatalogModel,
    ClientApp,
    Continent,
    Deployment,
    DeploymentPolicy,
    FulfillmentMode,
    Listing,
    Moderation,
    OfferIndex,
    PolicyScope,
    PromptRetention,
    Provider,
    Quantization,
    Region,
    ServiceTier,
    TrainingUse,
)
from services.marketplace.policy import (  # noqa: E402
    PolicyRefused,
    PredicateSpec,
    create_predicate,
)
from services.marketplace.routing import (  # noqa: E402
    ROUTING_WATCH,
    MaskBeyondRegistry,
    PolicyNarrowingRefused,
    clear_policy,
    parse_policy,
    policy_table,
    routing_policy_for,
    set_policy,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")


async def _raises[E: BaseException](kind: type[E], call) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def registry_verbs(db: Database) -> None:
    print("\n── the registry ──")
    registry = await attribute_registry(db)
    check(
        "the seed's regions, groups, certifications and parameters are registered",
        {"us-east", "eu-west", "ap-northeast"} <= set(registry.region_ids)
        and "asia" in registry.groups
        and "soc2" in registry.certifications
        and "tools" in registry.parameters,
        str(sorted(registry.region_ids)),
    )
    check(
        "each has its bit",
        {"region:ap-northeast", "country:JP", "group:asia", "continent:AS", "cert:soc2"}
        <= set(registry.bits),
    )
    exc = await _raises(AttributeTaken, define_region_group("asia", db=db))
    check("a group code already taken is a 409", exc is not None)
    exc = await _raises(
        AttributeTaken, define_region("asia", "JP", Continent.AS, (), db=db)
    )
    check("a region may not take a group's code", exc is not None)
    exc = await _raises(
        AttributeUnknown, define_region("xx-1", "JP", Continent.AS, ("nowhere",), db=db)
    )
    check(
        "a region naming an unregistered group is refused by name",
        exc is not None and "nowhere" in str(exc),
    )
    exc = await _raises(
        AttributeRefused, define_region("group:x", "JP", Continent.AS, (), db=db)
    )
    check("a region code starting with a family prefix is refused", exc is not None)
    before = await AttributeBit.objects.using(db).count()
    exc = None
    try:
        async with db.transaction():
            await allocate_codes([f"param:bulk{i}" for i in range(MAX_BITS)], db)
    except AttributeRegistryFull as caught:
        exc = caught
    after = await AttributeBit.objects.using(db).count()
    check(
        "a write past 512 codes is refused whole, nothing allocated",
        exc is not None and before == after,
        f"{before} → {after}",
    )
    region = await define_region("ap-south", "IN", Continent.AS, ("asia",), db=db)
    fresh = await attribute_registry(db)
    check(
        "a region this process registers is in its registry at once",
        region.id in fresh.regions and fresh.generation > registry.generation,
    )


async def _fresh_deployment(
    db: Database, region_code: str
) -> tuple[Provider, int, int]:
    """A new acme deployment of its Llama listing and an offer on it (flex
    tier); the provider, deployment id and listing id."""
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    listing = (
        await Listing.objects.using(db)
        .filter(provider_id=acme.id)
        .order_by("id")
        .first()
    )
    region = await Region.objects.using(db).filter(code=region_code).first()
    deployment = Deployment(
        listing_id=listing.id, region_id=region.id, quantization=Quantization.BF16
    )
    await deployment.save(db=db)
    await publish_offer(
        acme,
        OfferSpec(
            listing_id=listing.id,
            mode="realtime",
            tier="flex",
            deployment_id=deployment.id,
            cards=(
                CardSpec(
                    "attr",
                    "USD",
                    (
                        MetricPrice("tokens_in", Decimal(1), unit="M_tokens"),
                        MetricPrice("tokens_out", Decimal(2), unit="M_tokens"),
                    ),
                ),
            ),
        ),
        by=None,
        db=db,
    )
    return acme, deployment.id, listing.id


def _spec(region_ids: tuple[int, ...], **changes: int | None) -> PolicySpec:
    return PolicySpec(
        training_use=TrainingUse.NEVER,
        prompt_retention=PromptRetention.NONE,
        operator_jurisdiction="US",
        processing_region_ids=region_ids,
        moderation=Moderation.PROVIDER,
        certifications=("soc2",),
        supported_parameters=("tools",),
        context_limit=changes.get("context_limit", 32_000),
    )


async def _row(db: Database, deployment_id: int) -> OfferIndex:
    return (
        await OfferIndex.objects.using(db)
        .filter(deployment_id=deployment_id)
        .order_by("-id")
        .first()
    )


async def declaring(db: Database) -> tuple[int, int]:
    print("\n── declaring ──")
    acme, deployment_id, _ = await _fresh_deployment(db, "us-west")
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    registry = await registry_covering((), db)
    us_west = registry.region_ids["us-west"]
    tokyo = registry.region_ids["ap-northeast"]
    exc = await _raises(
        MarketNotFound,
        declare_policy(globex, deployment_id, _spec((us_west,)), by=None, db=db),
    )
    check("another provider's deployment is a 404", exc is not None)
    bad = (
        (
            "retention days with no bound",
            PolicySpec(
                TrainingUse.NEVER,
                PromptRetention.BOUNDED,
                "US",
                (us_west,),
                Moderation.NONE,
            ),
        ),
        (
            "processing regions without its own",
            PolicySpec(
                TrainingUse.NEVER, PromptRetention.NONE, "US", (tokyo,), Moderation.NONE
            ),
        ),
        (
            "a jurisdiction that is not a country code",
            PolicySpec(
                TrainingUse.NEVER,
                PromptRetention.NONE,
                "usa",
                (us_west,),
                Moderation.NONE,
            ),
        ),
    )
    for label, spec in bad:
        exc = await _raises(
            AttributeRefused, declare_policy(acme, deployment_id, spec, by=None, db=db)
        )
        check(f"{label} is refused by name", exc is not None, label)
    exc = await _raises(
        AttributeUnknown,
        declare_policy(
            acme,
            deployment_id,
            PolicySpec(
                TrainingUse.NEVER,
                PromptRetention.NONE,
                "US",
                (us_west,),
                Moderation.NONE,
                certifications=("fedramp",),
            ),
            by=None,
            db=db,
        ),
    )
    check(
        "an unregistered certification is refused by name",
        exc is not None and "fedramp" in str(exc),
    )
    row = await _row(db, deployment_id)
    check(
        "a deployment with no policy carries no attribute on its row",
        row is not None
        and row.deployment_policy_id is None
        and decode_mask(row.attr_mask) == 0,
    )
    first = await declare_policy(
        acme, deployment_id, _spec((us_west, tokyo)), by=None, db=db
    )
    row = await _row(db, deployment_id)
    registry = await attribute_registry(db)
    check(
        "the declared policy is on the index row with its region and limit",
        row is not None
        and row.deployment_policy_id == first.id
        and row.region_id == us_west
        and row.context_limit == 32_000,
        str(row),
    )
    expected = deployment_mask(first, Quantization.BF16, registry, utc_now())
    check(
        "and the mask the registry makes of it, every processing region's bits",
        row is not None
        and decode_mask(row.attr_mask) == expected
        and {
            "continent:AS",
            "continent:NA",
            "training_use:never",
            "quant>=bf16",
            "quant>=int4",
        }
        <= set(registry.codes_of(decode_mask(row.attr_mask))),
        str(registry.codes_of(decode_mask(row.attr_mask))),
    )
    second = await declare_policy(
        acme, deployment_id, _spec((us_west,), context_limit=64_000), by=None, db=db
    )
    ended = await DeploymentPolicy.objects.using(db).filter(id=first.id).first()
    row = await _row(db, deployment_id)
    check(
        "declaring again ends the previous interval and moves the rows",
        ended is not None
        and ended.valid_until is not None
        and row is not None
        and row.deployment_policy_id == second.id
        and row.context_limit == 64_000
        and "continent:AS" not in registry.codes_of(decode_mask(row.attr_mask)),
    )
    return deployment_id, second.id


async def attesting(db: Database, deployment_id: int, policy_id: int) -> None:
    print("\n── attesting ──")
    registry = await attribute_registry(db)
    bit = registry.bits[attested_code(Attestation.PLATFORM_VERIFIED, "cert:soc2")]
    until = utc_now() + timedelta(hours=1)
    spec = AttestationSpec(
        "cert:soc2", Attestation.PLATFORM_VERIFIED, "https://audits.example/acme", until
    )
    for label, bad in (
        (
            "evidence that is not https",
            AttestationSpec(
                "cert:soc2",
                Attestation.PLATFORM_VERIFIED,
                "http://audits.example/",
                until,
            ),
        ),
        (
            "a claim the policy does not make",
            AttestationSpec(
                "cert:hipaa",
                Attestation.PLATFORM_VERIFIED,
                "https://audits.example/",
                until,
            ),
        ),
        (
            "self",
            AttestationSpec(
                "cert:soc2", Attestation.SELF, "https://audits.example/", until
            ),
        ),
    ):
        exc = await _raises(AttestationRefused, attest(policy_id, bad, by=None, db=db))
        check(f"attesting {label} is refused", exc is not None, label)
    raised = await attest(policy_id, spec, by=None, db=db)
    old = await DeploymentPolicy.objects.using(db).filter(id=policy_id).first()
    row = await _row(db, deployment_id)
    check(
        "an attestation is a new interval, the attested one ended",
        raised.id != policy_id
        and old is not None
        and old.valid_until is not None
        and raised.attestation == {"cert:soc2": "platform_verified"}
        and raised.attested_until == until,
    )
    check(
        "and the index mask gains the attested bit",
        row is not None
        and row.deployment_policy_id == raised.id
        and bool(decode_mask(row.attr_mask) >> bit & 1),
    )
    exc = await _raises(AttestationRefused, attest(policy_id, spec, by=None, db=db))
    check("attesting a policy no longer in force is refused", exc is not None)
    check(
        "the index row carries the lapse instant",
        row is not None and row.attested_until == until,
    )
    model = await CatalogModel.objects.using(db).filter(id=row.model_id).first()
    mode = await FulfillmentMode.objects.using(db).filter(id=row.mode_id).first()
    tier = await ServiceTier.objects.using(db).filter(id=row.tier_id).first()
    views: dict[str, MarketView] = {}
    for label, at in (
        ("before", until - timedelta(minutes=1)),
        ("after", until + timedelta(minutes=1)),
    ):
        views[label] = await market_view(
            model, mode, tier, at, customer_org_id=0, currency="USD", db=db
        )
    unswept = await _row(db, deployment_id)
    check(
        "routing reads the lapse at its instant, with no sweep: the view before "
        "it has the attested bit, the view after it has not, and the row is "
        "untouched",
        bool(views["before"].masks[row.offer_id] >> bit & 1)
        and not views["after"].masks[row.offer_id] >> bit & 1
        and unswept is not None
        and bool(decode_mask(unswept.attr_mask) >> bit & 1),
    )
    check(
        "the mask read after the lapse is the one the lapsed promise makes",
        views["after"].masks[row.offer_id] == row_mask(row, until)
        and row_mask(row, until) == decode_mask(row.attr_mask_lapsed),
    )
    with shifted_wall_clock() as clock:
        clock.advance_past(until)
        run = await lapse_attestations(db)
        row = await _row(db, deployment_id)
        now_in_force = (
            await DeploymentPolicy.objects.using(db)
            .filter(deployment_id=deployment_id, valid_until__isnull=True)
            .first()
        )
    check(
        "the lapse sweep replaces the lapsed policy", raised.id in run.lapsed, str(run)
    )
    check(
        "with the same promise self-attested",
        now_in_force is not None
        and now_in_force.id != raised.id
        and now_in_force.attestation == {}
        and now_in_force.certifications == ["soc2"],
    )
    check(
        "and the index mask loses the attested bit, with nothing left to lapse",
        row is not None
        and not decode_mask(row.attr_mask) >> bit & 1
        and row.attested_until is None,
    )


async def predicates(db: Database) -> None:
    print("\n── predicates naming offer attributes ──")
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    exc = await _raises(
        PolicyRefused,
        create_predicate(
            PredicateSpec(code="zdr-bad", offer_require=("retention<=never-ever",)),
            owner_provider_id=acme.id,
            window_owner_id=acme.id,
            db=db,
        ),
    )
    check("an unregistered offer attribute is refused", exc is not None)
    made = await create_predicate(
        PredicateSpec(
            code="zdr-only",
            offer_require=("retention<=none",),
            offer_forbid=("continent:AS",),
        ),
        owner_provider_id=acme.id,
        window_owner_id=acme.id,
        db=db,
    )
    compiled = (await compiled_predicates({made.id}, db))[made.id]
    registry = await attribute_registry(db)
    check(
        "a registered one compiles to the registry's masks",
        compiled.offer_require == registry.mask_of(["retention<=none"])
        and compiled.offer_forbid == registry.mask_of(["continent:AS"]),
    )


async def routing_scopes(db: Database) -> None:
    print("\n── routing policy scopes ──")
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    app = ClientApp(org_id=initech.id, slug="routing-test", display_name="Routing")
    await app.save(db=db)
    start = await ROUTING_WATCH.fresh(db, initech.id)
    written = await set_policy(
        initech.id,
        PolicyScope.ORG,
        0,
        parse_policy({"data_collection": "deny", "sort": "price"}),
        ("sort",),
        by=None,
        db=db,
    )
    check("the organization's policy is written", written.policy.generation > start)
    exc = await _raises(
        PolicyNarrowingRefused,
        set_policy(
            initech.id,
            PolicyScope.APP,
            app.id,
            parse_policy({"data_collection": "allow"}),
            (),
            by=None,
            db=db,
        ),
    )
    check(
        "an app stating a weaker restriction is refused before anything is written",
        exc is not None and exc.errors == {"policy_widens": ["data_collection"]},
        "" if exc is None else str(exc.errors),
    )
    first = await routing_policy_for(
        initech.id, app.id, None, None, (), db, currency="USD"
    )
    again = await routing_policy_for(
        initech.id, app.id, None, None, (), db, currency="USD"
    )
    check("the same generation key hands back the same compiled object", first is again)
    table = await policy_table(initech.id, db)
    other_org = await Organization.objects.using(db).exclude(id=initech.id).first()
    await set_policy(
        other_org.id,
        PolicyScope.ORG,
        0,
        parse_policy({"zdr": True}),
        (),
        by=None,
        db=db,
    )
    check(
        "another organization's write moves only its own generation: this "
        "organization's table and compile are kept",
        await policy_table(initech.id, db) is table
        and await routing_policy_for(
            initech.id, app.id, None, None, (), db, currency="USD"
        )
        is first
        and await policy_table(other_org.id, db) is not table,
    )
    await clear_policy(other_org.id, PolicyScope.ORG, 0, by=None, db=db)
    asked = parse_policy({"sort": "price", "only": ["acme"]})
    one = await routing_policy_for(
        initech.id, app.id, None, asked, (), db, currency="USD"
    )
    two = await routing_policy_for(
        initech.id,
        app.id,
        None,
        parse_policy({"only": ["acme"], "sort": "price"}),
        (),
        db,
        currency="USD",
    )
    other_used = await routing_policy_for(
        initech.id, app.id, None, asked, ("tools",), db, currency="USD"
    )
    check(
        "a request's own policy compiles once per canonical form: the same "
        "policy stated again is the same compiled object, other parameters "
        "another",
        one is two
        and other_used is not one
        and one.compiled.provider_only is not None
        and one is not first,
    )
    committed = await registry_covering((), db)
    covered = await routing_policy_for(
        initech.id,
        app.id,
        None,
        None,
        (),
        db,
        currency="USD",
        covering=1 << (committed.width - 1),
    )
    beyond = await _raises(
        MaskBeyondRegistry,
        routing_policy_for(
            initech.id,
            app.id,
            None,
            None,
            (),
            db,
            currency="USD",
            covering=1 << (committed.width + 3),
        ),
    )
    check(
        "masks the registry allocates compile as before; a mask past even the "
        "committed registry is refused, never judged",
        covered is first and beyond is not None,
    )
    await set_policy(
        initech.id,
        PolicyScope.APP,
        app.id,
        parse_policy({"regions": {"deny": ["asia"]}}),
        (),
        by=None,
        db=db,
    )
    narrowed = await routing_policy_for(
        initech.id, app.id, None, None, (), db, currency="USD"
    )
    registry = await attribute_registry(db)
    check(
        "a write compiles anew: the app's layer folds onto the organization's",
        narrowed is not first
        and narrowed.compiled.generation_key != first.compiled.generation_key
        and "group:asia" in registry.codes_of(narrowed.compiled.forbid_any)
        and "training_use:never" in registry.codes_of(narrowed.compiled.require_all),
        narrowed.compiled.generation_key,
    )
    cleared = await clear_policy(initech.id, PolicyScope.APP, app.id, by=None, db=db)
    after = await routing_policy_for(
        initech.id, app.id, None, None, (), db, currency="USD"
    )
    check(
        "a cleared app policy leaves its layer out",
        cleared is not None
        and "group:asia" not in registry.codes_of(after.compiled.forbid_any),
    )


async def run() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await registry_verbs(db)
        deployment_id, policy_id = await declaring(db)
        await attesting(db, deployment_id, policy_id)
        await predicates(db)
        await routing_scopes(db)
    finally:
        await db.disconnect()


def main() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
