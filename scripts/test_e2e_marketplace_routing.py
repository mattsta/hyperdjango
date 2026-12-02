#!/usr/bin/env python3
# hyper-test: e2e
"""Provider attributes, customer routing policy and the candidate pipeline end
to end (PA2-1..4).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). Then, over HTTP:

  - **the registry**: ``GET /api/v1/regions`` answers anyone with the
    seed's regions (their countries, continents, groups), groups,
    certifications and parameters; the operator registers a region (201), a
    code taken is a 409 and a customer's attempt a 403 — the unified body
    each time;
  - **deployments name registered regions**: acme's publisher adds three
    deployments of its Llama listing (us-west, eu-north, ap-northeast); an
    unregistered region is a 400 naming it;
  - **deployment policies**: acme declares each one's promise (never /
    opt_out / always training; the us-west one may also process in Tokyo);
    globex declaring on acme's deployment is the 404 of one that does not
    exist; the history lists every interval; the operator attests a claim
    (a new interval, 201) and a publisher may not;
  - **the snapshot freezes the promise**: a request accepted on acme's
    Llama freezes the deployment policy in force (its id and mask); acme
    declaring a new promise afterwards leaves that snapshot as it was, and
    the next request freezes the new one;
  - **routing policies**: initech's owner sets "zero-training providers
    only" for the organization (201) and reads it back; the effective
    policy compiles to ``training_use:never`` + ``policy:declared``, and
    against the live index rows of the three deployments admits the
    ``never`` one alone; a request adding "no providers in Asia" excludes
    the deployment that might process in Tokyo, by the group or the
    continent; a key's policy that would allow data collection is a 403
    ``policy_widens``; a request stating another sort than the
    organization's mandatory one a 403 ``policy_field_mandatory``; an
    empty provider intersection a 409 ``policy_unsatisfiable``; an unknown
    region a 400 ``unknown_codes``; OpenRouter's ``max_price.prompt`` is
    read; an analyst (no ``routing.policy.set``) is refused 403; the policy
    is cleared;
  - **which requests an app's policy binds**: hr-bot's policy (``zdr``) is
    answered with the keys it is enforced on (the one bound key); an
    unbound key naming no app is not under it, naming hr-bot narrows itself
    by it (attributed by header), and the bound key is under it even when
    it names another app (the binding wins);
  - **the candidate pipeline** (acme's and globex's standard Llama): a
    quote under ``sort: price`` names both, cheapest first, and accept
    routes to its first line; ``order`` puts the named provider first;
    "zero-training only" quotes and routes acme alone; ``require_parameters``
    with ``tools`` routes to the deployment declaring it; ``sort: latency``
    with no measurements sorts by price; "EU processing only" is a 409
    ``no_offer_matches_policy`` naming ``regions`` and the reason codes, a
    price cap under every offer a 409 naming ``max_price``; every accept —
    refused too — leaves a route decision (request, sort, seed, ranked
    candidates, exclusions by reason) and the operator's refusals count them
    by outcome;
  - **reservations under a policy**: initech reserves a seat of globex's
    Mistral; a policy excluding it is a 409 ``policy_excludes_reservations``
    naming the field; without it the reserved offer is routed to;
  - **order without fallbacks**: ``order: [globex]`` with
    ``allow_fallbacks: false`` under "zero-training only" (which excludes
    globex) is the 409 naming ``order`` and ``data_collection`` — never a
    201 on acme, the provider the customer did not order;
  - **quota fallback**: acme's offer-scoped bucket full, an accept preferring
    acme is admitted on globex in the same accept (the decision records the
    fallback); with ``allow_fallbacks: false`` it is the 429 naming the
    bucket; the organization's own bucket full is a 429 at once;
  - **races** (``_marketplace_race``: every racer in flight behind a held
    lock, then let go together): two accepts for the LAST place of
    umbrella's acme-offer bucket — one is admitted on acme, the other on
    globex, both 201, never two on acme; the acme one's fallback asked twice
    at once — exactly one new request, the other ask answering it as the
    duplicate.

Peak RSS: about 450 MB (this process, the setup subprocess and the native
server; a handful of requests; two racer threads).

Usage:
    uv run hyper-test e2e_marketplace_routing
"""

import asyncio
import os
import sys
import time as time_mod
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import is_unified, mint, sign_in, with_db  # noqa: E402
from _marketplace_race import Writer, start_behind  # noqa: E402
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    excerpt_of,
    field,
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)
from services.marketplace.accept import (  # noqa: E402
    Accepted,
    RequestOrder,
    accept_request,
)
from services.marketplace.attribute_bits import decode_mask  # noqa: E402
from services.marketplace.fallback import FellBack, fall_back  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    MetricPrice,
    OfferSpec,
    fulfillment_mode,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    Deployment,
    InferenceRequest,
    OfferIndex,
    Provider,
    RequestSnapshot,
    RouteDecision,
    RouteOutcome,
)
from services.marketplace.quotas import (  # noqa: E402
    COUNT_NAMESPACE,
    GrantSpec,
    PlanSpec,
    create_plan,
    grant_plan,
    pool_of,
)
from services.marketplace.routing import (  # noqa: E402
    ExclusionReason,
    parse_policy,
    routing_policy_for,
)

PORT = TEST_PORTS["marketplace_routing"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"

# timing-window: the longest the race harness waits for both racers to show
# blocked behind the held lock; the wait ends as soon as both have (a few
# milliseconds), and the bound exists only so a harness defect fails with each
# racer's trail instead of hanging.
LOCK_WAIT_SECONDS = 10.0


def _errors(r: E2EResponse) -> JSONObject:
    """The unified error body's ``errors`` map, required."""
    return obj(r.object(), "errors")


SUMMARY_KEYS = frozenset({"excluded_offers"})
"""The exclusion summary a policy refusal carries beside the fields it names
(the offers the customer may know of — never a count of the others)."""


def _named(r: E2EResponse) -> JSONObject:
    """A policy refusal's ``errors`` without its exclusion summary."""
    return {k: v for k, v in _errors(r).items() if k not in SUMMARY_KEYS}


def _summary(r: E2EResponse) -> list[str]:
    """A policy refusal's exclusion summary: each disclosed exclusion's
    ``stage:reason`` (the offer id dropped), sorted."""
    errors = _errors(r)
    return sorted(entry.split(":", 1)[1] for entry in strs(errors, "excluded_offers"))


def _by_code(items: list[JSONObject]) -> dict[str, JSONObject]:
    """Registry rows keyed by their required ``code``."""
    return {field(x, "code", str): x for x in items}


# ── The registry ─────────────────────────────────────────────────────────────


def registry(base: str, admin: Session, cara: Session) -> None:
    print("\n── the registry ──")
    r = Session(base).get("/api/v1/regions")
    data = r.expect(200)
    regions = _by_code(objs(data, "regions"))
    check("the registry lists ap-northeast", "ap-northeast" in regions, r.body[:300])
    tokyo = regions["ap-northeast"]
    check(
        "anyone reads the registry: regions with country, continent, groups",
        field(tokyo, "continent", str) == "AS"
        and "asia" in strs(tokyo, "groups")
        and "asia" in strs(data, "groups")
        and "soc2" in strs(data, "certifications")
        and "tools" in strs(data, "parameters"),
        r.body[:300],
    )
    body = {
        "code": "aws:ap-south-1",
        "country": "IN",
        "continent": "AS",
        "groups": ["asia"],
    }
    r = admin.post("/api/operator/regions", body)
    check("the operator registers a region (201)", r.status == 201, r.body[:200])
    r = admin.post("/api/operator/regions", body)
    check(
        "the same code again is a 409 with the unified body",
        is_unified(r, 409),
        r.body[:200],
    )
    r = cara.post("/api/operator/regions", {**body, "code": "x-1"})
    check(
        "a customer may not extend the registry (403)", is_unified(r, 403), r.body[:200]
    )


# ── Deployments and their promises ───────────────────────────────────────────


def _acme_llama(pat: Session) -> int:
    """acme's fp8 Llama listing: exactly one, or the check names the rows."""
    listings = objs(pat.get("/api/provider").expect(200), "listings")
    found = [
        field(x, "id", int)
        for x in listings
        if field(x, "display_name", str) == "Llama 3.1 70B (fp8)"
    ]
    check("acme has one fp8 Llama listing", len(found) == 1, str(listings)[:300])
    return found[0]


def deployments(pat: Session) -> dict[str, int]:
    print("\n── deployments name registered regions ──")
    listing = _acme_llama(pat)
    r = pat.post(
        f"/api/provider/listings/{listing}/deployments",
        {"region": "mars-1", "quantization": "fp8"},
    )
    check(
        "an unregistered region is a 400 naming it",
        is_unified(r, 400) and "mars-1" in r.field("detail", str),
        r.body[:200],
    )
    made: dict[str, int] = {}
    for region in ("us-west", "eu-north", "ap-northeast"):
        r = pat.post(
            f"/api/provider/listings/{listing}/deployments",
            {"region": region, "quantization": "fp8"},
        )
        data = r.expect(201)
        check(
            f"a deployment in {region} is recorded (201)",
            field(data, "region", str) == region,
            r.body[:200],
        )
        made[region] = field(data, "id", int)
    return made


def _policy(training: str, regions: list[str], **more: str | int) -> JSONObject:
    return {
        "training_use": training,
        "prompt_retention": "none",
        "operator_jurisdiction": "US",
        "processing_regions": regions,
        "moderation": "provider",
        "certifications": ["soc2"],
        "supported_parameters": ["tools"],
        **more,
    }


def promises(
    pat: Session, gil: Session, admin: Session, made: dict[str, int]
) -> dict[str, int]:
    print("\n── deployment policies ──")
    policies: dict[str, int] = {}
    shapes = {
        "us-west": ("never", ["us-west", "ap-northeast"]),
        "eu-north": ("opt_out", ["eu-north"]),
        "ap-northeast": ("always", ["ap-northeast"]),
    }
    for region, (training, places) in shapes.items():
        r = pat.put(
            f"/api/provider/deployments/{made[region]}/policy",
            _policy(
                training,
                places,
                operator_jurisdiction="IE" if region == "eu-north" else "US",
            ),
        )
        data = r.expect(201)
        check(
            f"acme declares the {region} deployment's promise (201)",
            field(data, "training_use", str) == training
            and strs(data, "processing_regions") == places
            and obj(data, "attestation") == {},
            r.body[:300],
        )
        policies[region] = field(data, "id", int)
    r = gil.put(
        f"/api/provider/deployments/{made['us-west']}/policy",
        _policy("never", ["us-west"]),
    )
    check(
        "globex declaring on acme's deployment is a 404",
        is_unified(r, 404),
        r.body[:200],
    )
    r = pat.put(
        f"/api/provider/deployments/{made['us-west']}/policy",
        _policy("never", ["us-west"], prompt_retention="bounded"),
    )
    check("bounded retention with no days is a 400", is_unified(r, 400), r.body[:200])
    until = (utc_now() + timedelta(days=30)).isoformat()
    attestation = {
        "claim": "training_use",
        "level": "platform_verified",
        "evidence": "https://audits.example/acme-training",
        "until": until,
    }
    r = pat.post(
        f"/api/operator/deployment-policies/{policies['us-west']}/attest", attestation
    )
    check("a publisher may not attest (403)", is_unified(r, 403), r.body[:200])
    r = admin.post(
        f"/api/operator/deployment-policies/{policies['us-west']}/attest", attestation
    )
    data = r.expect(201)
    check(
        "the operator's attestation is a new interval (201)",
        field(data, "id", int) != policies["us-west"]
        and obj(data, "attestation") == {"training_use": "platform_verified"},
        r.body[:300],
    )
    policies["us-west"] = field(data, "id", int)
    r = pat.get(f"/api/provider/deployments/{made['us-west']}/policy")
    history = objs(r.expect(200), "policies")
    check(
        "the history lists both intervals, newest first, the first ended",
        len(history) == 2
        and field(history[0], "id", int) == policies["us-west"]
        and nullable(history[0], "valid_until", str) is None
        and nullable(history[1], "valid_until", str) is not None,
        r.body[:300],
    )
    return policies


async def _publish_on(made: dict[str, int], db: Database) -> None:
    """One offer on each new deployment (flex, priority, realtime tiers — one
    offer per listing, mode, tier and predicate)."""
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    deployment = await Deployment.objects.using(db).filter(id=made["us-west"]).first()
    listing_id = deployment.listing_id
    for tier, region in zip(("flex", "priority", "realtime"), made, strict=True):
        await publish_offer(
            acme,
            OfferSpec(
                listing_id=listing_id,
                mode="realtime",
                tier=tier,
                deployment_id=made[region],
                cards=(
                    CardSpec(
                        f"routing-{region}",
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


# ── The snapshot freezes the promise ─────────────────────────────────────────


def _accept(cara: Session) -> JSONObject:
    r = cara.post(
        "/api/v1/requests",
        {
            "model": LLAMA,
            "tokens_in": 100,
            "max_tokens_out": 50,
            "allow_providers": ["acme"],
        },
    )
    return r.expect(201)


async def _snapshot(uid: str, db: Database) -> RequestSnapshot | None:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    if request is None:
        return None
    return await RequestSnapshot.objects.using(db).filter(request_id=request.id).first()


def frozen(base: str, pat: Session, cara: Session) -> int:
    """The snapshot checks; acme's standard Llama deployment's id."""
    print("\n── the snapshot freezes the promise ──")
    first = _accept(cara)
    deployment = field(first, "deployment_id", int)
    uid = field(first, "id", str)
    r = pat.get(f"/api/provider/deployments/{deployment}/policy")
    in_force = field(r.expect(200), "policies.0.id", int)
    frozen_id = nullable(first, "deployment_policy_id", int)
    check(
        "the accepted request names the deployment policy in force",
        frozen_id == in_force,
        f"{frozen_id} vs {in_force}",
    )
    before = asyncio.run(with_db(DB_URL, lambda db: _snapshot(uid, db)))
    r = pat.put(
        f"/api/provider/deployments/{deployment}/policy",
        _policy("opt_out", ["us-east"]),
    )
    declared = field(r.expect(201), "id", int)
    after = asyncio.run(with_db(DB_URL, lambda db: _snapshot(uid, db)))
    check(
        "the earlier snapshot still names what was promised at accept",
        before is not None
        and after is not None
        and after.deployment_policy_id == in_force
        and after.attr_mask == before.attr_mask
        and decode_mask(after.attr_mask) != 0,
    )
    second = _accept(cara)
    refrozen = nullable(second, "deployment_policy_id", int)
    check(
        "the next request freezes the new promise",
        refrozen == declared,
        f"{refrozen} vs {declared}",
    )
    return deployment


# ── Routing policies ─────────────────────────────────────────────────────────


async def _judge(
    made: dict[str, int], org_slug: str, request: JSONObject | None, db: Database
) -> dict[str, ExclusionReason | None]:
    """Stage 1 of routing over the live index rows of the new deployments:
    each one's exclusion reason under the organization's policy (and the
    request's own, when given)."""
    org = await Organization.objects.using(db).filter(slug=org_slug).first()
    resolved = await routing_policy_for(
        org.id,
        None,
        None,
        None if request is None else parse_policy(request),
        (),
        db,
        currency="USD",
    )
    verdicts: dict[str, ExclusionReason | None] = {}
    for region, deployment_id in made.items():
        row = (
            await OfferIndex.objects.using(db)
            .filter(deployment_id=deployment_id)
            .first()
        )
        verdicts[region] = (
            ExclusionReason.NO_APPLICABLE_OFFER
            if row is None
            else resolved.compiled.mask_exclusion(decode_mask(row.attr_mask))
        )
    return verdicts


def routing(base: str, cara: Session, ana: Session, made: dict[str, int]) -> None:
    print("\n── routing policies ──")
    r = cara.put("/api/v1/routing-policy", {"policy": {"data_collection": "deny"}})
    check(
        "zero-training providers only, for the organization (201)",
        r.status == 201,
        r.body[:300],
    )
    r = cara.get("/api/v1/routing-policy")
    check(
        "it reads back in its canonical form",
        obj(r.expect(200), "org.policy") == {"data_collection": "deny"},
        r.body[:300],
    )
    r = cara.post("/api/v1/routing-policy/effective", {})
    compiled = obj(r.expect(200), "compiled")
    check(
        "the effective policy compiles to training_use:never, declared",
        {"training_use:never", "policy:declared"} <= set(strs(compiled, "require")),
        r.body[:400],
    )
    verdicts = asyncio.run(
        with_db(DB_URL, lambda db: _judge(made, "initech", None, db))
    )
    check(
        "against the live index rows only the never deployment routes",
        verdicts
        == {
            "us-west": None,
            "eu-north": ExclusionReason.ATTRIBUTES_MISSING,
            "ap-northeast": ExclusionReason.ATTRIBUTES_MISSING,
        },
        str(verdicts),
    )
    for spelling in ("asia", "continent:AS"):
        verdicts = asyncio.run(
            with_db(
                DB_URL,
                lambda db, s=spelling: _judge(
                    made, "initech", {"regions": {"deny": [s]}}, db
                ),
            )
        )
        check(
            f"no providers in Asia ({spelling}) excludes the deployment that might "
            "process in Tokyo",
            verdicts["us-west"] is ExclusionReason.ATTRIBUTES_FORBIDDEN,
            str(verdicts),
        )
    r = cara.post(
        "/api/v1/routing-policy/effective",
        {"provider": {"regions": {"deny": ["asia"]}, "max_price": {"prompt": 1}}},
    )
    data = r.expect(200)
    check(
        "a request narrows it over HTTP too, OpenRouter's max_price read",
        "group:asia" in strs(data, "compiled.forbid")
        and field(data, "effective.sources.regions", str) == "request",
        r.body[:400],
    )
    key_id = mint(cara, "initech", "routing").id
    r = cara.put(
        f"/api/v1/routing-policy/keys/{key_id}",
        {"policy": {"data_collection": "allow"}},
    )
    check(
        "a key's policy allowing data collection is a 403 naming it",
        is_unified(r, 403) and _errors(r) == {"policy_widens": ["data_collection"]},
        r.body[:300],
    )
    r = cara.put(
        "/api/v1/routing-policy",
        {
            "policy": {"data_collection": "deny", "sort": "price", "only": ["acme"]},
            "mandatory": ["sort"],
        },
    )
    check("a mandatory sort is set (201)", r.status == 201, r.body[:300])
    r = cara.post("/api/v1/routing-policy/effective", {"provider": {"sort": "latency"}})
    check(
        "a request stating another sort is a 403 naming it",
        is_unified(r, 403) and _errors(r) == {"policy_field_mandatory": ["sort"]},
        r.body[:300],
    )
    r = cara.post(
        "/api/v1/routing-policy/effective", {"provider": {"only": ["globex"]}}
    )
    check(
        "an empty provider intersection is a 409",
        is_unified(r, 409) and _errors(r) == {"policy_unsatisfiable": ["only"]},
        r.body[:300],
    )
    r = cara.post(
        "/api/v1/routing-policy/effective",
        {"provider": {"regions": {"deny": ["mars"]}}},
    )
    check(
        "an unknown region is a 400 naming it",
        is_unified(r, 400) and _errors(r) == {"unknown_codes": ["mars"]},
        r.body[:300],
    )
    r = cara.put("/api/v1/routing-policy", {"policy": {"zdr": "yes"}})
    check(
        "a malformed policy is a 400 naming the field",
        is_unified(r, 400) and _errors(r) == {"policy": ["zdr"]},
        r.body[:300],
    )
    r = ana.put("/api/v1/routing-policy", {"policy": {"zdr": True}})
    check("an analyst may not set the policy (403)", is_unified(r, 403), r.body[:200])
    r = cara.delete("/api/v1/routing-policy")
    check(
        "the organization's policy is cleared",
        r.expect(200) == {"cleared": True},
        r.body[:200],
    )
    r = cara.get("/api/v1/routing-policy")
    check("and is gone", nullable_obj(r.expect(200), "org") is None, r.body[:200])


def _effective(cara: Session, body: JSONObject) -> JSONObject:
    return cara.post("/api/v1/routing-policy/effective", body).expect(200)


def app_scope(cara: Session) -> None:
    """An app's policy is enforced through its key bindings; a request that
    merely names an app can only narrow by it."""
    print("\n── which requests an app's policy binds ──")
    for slug in ("hr-bot", "other-bot"):
        r = cara.post("/api/v1/apps", {"slug": slug, "display_name": slug})
        check(f"initech registers {slug} (201)", r.status == 201, r.body[:200])
    unbound = mint(cara, "initech", "unbound").id
    bound = mint(cara, "initech", "bound").id
    r = cara.post("/api/v1/apps/hr-bot/keys", {"key": bound})
    check("a key is bound to hr-bot", r.status in (200, 201), r.body[:200])
    r = cara.put("/api/v1/routing-policy/apps/hr-bot", {"policy": {"zdr": True}})
    check(
        "hr-bot's policy is set, answering the keys it is enforced on",
        r.status == 201 and arr(r.object(), "enforced_on_keys") == [bound],
        r.body[:300],
    )
    zdr = "retention<=none"
    cases: tuple[tuple[str, JSONObject, bool, str], ...] = (
        (
            "an unbound key naming no app is not under it",
            {"key_id": unbound},
            False,
            "none",
        ),
        (
            "an unbound key naming hr-bot narrows itself by it",
            {"key_id": unbound, "app": "hr-bot"},
            True,
            "header",
        ),
        ("the bound key is under it", {"key_id": bound}, True, "binding"),
        (
            "the bound key naming another app is still under it (the binding wins)",
            {"key_id": bound, "app": "other-bot"},
            True,
            "binding",
        ),
    )
    for what, body, under, source in cases:
        data = _effective(cara, body)
        check(
            what,
            (zdr in strs(data, "compiled.require")) is under
            and field(data, "attributed_by", str) == source,
            str(data)[:400],
        )
    r = cara.delete("/api/v1/routing-policy/apps/hr-bot")
    check("hr-bot's policy is cleared", r.expect(200) == {"cleared": True}, r.body)


# ── The candidate pipeline (PA2-4) ───────────────────────────────────────────

MISTRAL = "mistralai/mistral-large"


def _ask(
    cara: Session, provider: JSONObject | None = None, **more: str | list[str]
) -> E2EResponse:
    """An accept of acme's and globex's standard-tier Llama, with the
    request's own routing policy when given."""
    body: JSONObject = {"model": LLAMA, "tokens_in": 1000, "max_tokens_out": 100}
    if provider is not None:
        body["provider"] = provider
    body.update(more)
    return cara.post("/api/v1/requests", body)


def _quote(cara: Session, provider: JSONObject) -> JSONObject:
    return cara.post(
        "/api/quote",
        {"model": LLAMA, "tokens_in": 1000, "tokens_out": 100, "provider": provider},
    ).expect(200)


@dataclass(frozen=True, slots=True)
class Routed:
    """An accepted request as the pipeline tests read it."""

    uid: str
    provider: str
    offer_id: int
    listing_id: int


def _routed(r: E2EResponse, what: str) -> Routed:
    body = r.expect(201)
    got = Routed(
        field(body, "id", str),
        field(body, "provider", str),
        field(body, "offer_id", int),
        field(body, "listing_id", int),
    )
    check(what, True, f"{got.provider} offer {got.offer_id}")
    return got


async def _decisions(uids: list[str], db: Database) -> dict[str, RouteDecision]:
    rows = await RouteDecision.objects.using(db).filter(uid__in=uids).all()
    return {row.uid: row for row in rows}


def _wait_decisions(uids: list[str]) -> dict[str, RouteDecision]:
    """The route decisions of ``uids``, polled until every one is written
    (the decision writer flushes in the background) or 10 s."""
    deadline = time_mod.monotonic() + 10.0
    found = asyncio.run(with_db(DB_URL, lambda db: _decisions(uids, db)))
    while len(found) < len(uids) and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        found = asyncio.run(with_db(DB_URL, lambda db: _decisions(uids, db)))
    return found


async def _request_id(uid: str, db: Database) -> int:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    return 0 if request is None else request.id


async def _refused(org_slug: str, db: Database) -> list[RouteDecision]:
    org = await Organization.objects.using(db).filter(slug=org_slug).first()
    return (
        await RouteDecision.objects.using(db)
        .filter(org_id=org.id, request_id__isnull=True)
        .order_by("id")
        .all()
    )


def pipeline(
    pat: Session, cara: Session, admin: Session, acme_deployment: int
) -> dict[str, Routed]:
    print("\n── the candidate pipeline ──")
    r = pat.put(
        f"/api/provider/deployments/{acme_deployment}/policy",
        _policy("never", ["us-east"]),
    )
    check(
        "acme promises zero training on its standard Llama again (201)",
        field(r.expect(201), "training_use", str) == "never",
        r.body[:200],
    )
    by_price = {"sort": "price"}
    quote = _quote(cara, by_price)
    lines = objs(quote, "lines")
    check(
        "the quote under sort=price names both standard offers, cheapest first",
        field(quote, "sort", str) == "price"
        and field(quote, "count", int) == 2
        and {field(x, "provider", str) for x in lines} == {"acme", "globex"},
        excerpt_of(quote),
    )
    cheapest = field(lines[0], "offer_id", int)
    first = _routed(_ask(cara, by_price), "sort=price is accepted")
    check(
        "accept routes to the quote's first line",
        first.offer_id == cheapest,
        f"{first.offer_id} vs {cheapest}",
    )
    routed: dict[str, Routed] = {"price": first}
    for name in ("acme", "globex"):
        got = _routed(
            _ask(cara, {"order": [name], "sort": "price"}),
            f"order=[{name}] is accepted",
        )
        check(f"order=[{name}] routes to {name}", got.provider == name, got.provider)
        routed[name] = got
    quote = _quote(cara, {"data_collection": "deny"})
    check(
        "zero-training only: the quote names acme's never deployment alone",
        field(quote, "count", int) == 1
        and field(quote, "excluded_by_policy", int) == 1
        and field(quote, "lines.0.provider", str) == "acme",
        excerpt_of(quote),
    )
    got = _routed(
        _ask(cara, {"data_collection": "deny"}), "zero-training only is accepted"
    )
    check("…and routes to acme", got.provider == "acme", got.provider)
    got = _routed(
        _ask(cara, {"require_parameters": True}, used_parameters=["tools"]),
        "require_parameters with tools is accepted",
    )
    check(
        "…on the deployment that declares tools", got.provider == "acme", got.provider
    )
    got = _routed(_ask(cara, {"sort": "latency"}), "sort=latency is accepted")
    check(
        "no measurements on the board: latency sorts by price",
        got.offer_id == cheapest,
        f"{got.offer_id} vs {cheapest}",
    )
    r = _ask(cara, {"regions": {"allow": ["eu"]}})
    check(
        "EU processing only: every standard offer excluded, 409 naming regions",
        is_unified(r, 409)
        and _named(r)
        == {
            "no_offer_matches_policy": ["regions"],
            "excluded": ["attributes_forbidden", "attributes_unknown"],
        },
        r.body[:300],
    )
    check(
        "…carrying the exclusion summary: each disclosed offer by stage and "
        "reason, and no count of any other",
        _summary(r) == ["mask:attributes_forbidden", "mask:attributes_unknown"]
        and "excluded_undisclosed" not in _errors(r),
        r.body[:400],
    )
    r = _ask(cara, {"max_price": {"prompt": "0.01"}})
    check(
        "a price cap under every offer: 409 naming max_price",
        is_unified(r, 409)
        and _named(r)
        == {"no_offer_matches_policy": ["max_price"], "excluded": ["above_max_price"]},
        r.body[:300],
    )
    check(
        "…its summary names both offers priced out",
        _summary(r) == ["price:above_max_price", "price:above_max_price"],
        r.body[:400],
    )

    uids = [x.uid for x in routed.values()]
    decisions = _wait_decisions(uids)
    check(
        "every accept leaves a route decision",
        len(decisions) == len(uids),
        f"{len(decisions)} of {len(uids)}",
    )
    price = decisions.get(first.uid)
    request_id = asyncio.run(with_db(DB_URL, lambda db: _request_id(first.uid, db)))
    check(
        "the decision names the request, its sort, the chosen offer first, "
        "and nothing excluded",
        price is not None
        and price.outcome is RouteOutcome.ROUTED
        and price.request_id == request_id
        and price.sort == "price"
        and price.chosen_offer_id == first.offer_id
        and price.candidates[:1] == [first.offer_id]
        and len(price.candidates) == 2
        and price.excluded == {}
        and len(price.seed) == 16,
        "" if price is None else str(price.to_dict()),
    )
    ordered = decisions.get(routed["globex"].uid)
    check(
        "order=[globex]: globex's offer ranked first",
        ordered is not None and ordered.candidates[:1] == [routed["globex"].offer_id],
    )
    refused = asyncio.run(with_db(DB_URL, lambda db: _refused("initech", db)))
    deadline = time_mod.monotonic() + 10.0
    while len(refused) < 2 and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        refused = asyncio.run(with_db(DB_URL, lambda db: _refused("initech", db)))
    outcomes = {row.outcome: row for row in refused}
    check(
        "a refused accept leaves a decision too, with no request and its "
        "exclusions counted",
        RouteOutcome.REFUSED_POLICY in outcomes
        and RouteOutcome.REFUSED_PRICE in outcomes
        and outcomes[RouteOutcome.REFUSED_PRICE].excluded == {"above_max_price": 2}
        and outcomes[RouteOutcome.REFUSED_POLICY].excluded
        == {"attributes_forbidden": 1, "attributes_unknown": 1},
        str([(row.outcome.value, row.excluded) for row in refused]),
    )
    doc = admin.get("/api/internal/analytics?window=24h").expect(200)
    counted = obj(doc, "refusals.route_decisions")
    check(
        "the operator's refusals count the router's decisions by outcome",
        field(counted, "routed", int) >= len(uids)
        and field(counted, "refused_policy", int) >= 1
        and field(counted, "refused_price", int) >= 1,
        excerpt_of(counted),
    )
    r = _ask(
        cara,
        {"order": ["globex"], "allow_fallbacks": False, "data_collection": "deny"},
    )
    named = _named(r)
    check(
        "order=[globex] without fallbacks, globex excluded by the policy: the "
        "409 naming order (acme, never ordered, is not routed to)",
        is_unified(r, 409)
        and strs(named, "no_offer_matches_policy") == ["data_collection", "order"]
        and "not_in_order" in strs(named, "excluded")
        and "provider:not_in_order" in _summary(r)
        and len(_summary(r)) == 2,
        r.body[:400],
    )
    got = _routed(
        _ask(cara, {"order": ["globex"], "data_collection": "deny"}),
        "the same with fallbacks allowed is accepted",
    )
    check("…on acme, after the ordered one", got.provider == "acme", got.provider)
    return routed


def _reserved_offer(cara: Session) -> int:
    body = cara.post(
        "/api/quote",
        {"model": MISTRAL, "mode": "reserved", "tokens_in": 10, "tokens_out": 10},
    ).expect(200)
    return field(body, "lines.0.offer_id", int)


def reservations(cara: Session) -> None:
    print("\n── reservations under a policy ──")
    offer_id = _reserved_offer(cara)
    r = cara.post(
        "/api/v1/reservations",
        {"model": MISTRAL, "offer_id": offer_id, "seats": 1, "hours": 1},
    )
    check("initech reserves a seat of globex's Mistral", r.status == 201, r.body[:300])
    body: JSONObject = {
        "model": MISTRAL,
        "mode": "reserved",
        "tokens_in": 100,
        "max_tokens_out": 10,
    }
    r = cara.post("/api/v1/requests", {**body, "provider": {"data_collection": "deny"}})
    check(
        "a policy excluding every held offer: 409 naming the field",
        is_unified(r, 409)
        and _named(r) == {"policy_excludes_reservations": ["data_collection"]},
        r.body[:300],
    )
    r = cara.post("/api/v1/requests", body)
    check(
        "without it, the reserved offer is routed to",
        field(r.expect(201), "offer_id", int) == offer_id,
        r.body[:200],
    )


async def _grant(
    org_slug: str, name: str, *, offer_id: int | None, listing_id: int | None
) -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        org = await Organization.objects.using(db).filter(slug=org_slug).first()
        await create_plan(PlanSpec(name, max_in_flight=1), by=None, db=db)
        await grant_plan(
            GrantSpec(
                org.id, name, "realtime", listing_id=listing_id, offer_id=offer_id
            ),
            by=None,
            db=db,
        )
    finally:
        await db.disconnect()


def fallback(cara: Session, routed: dict[str, Routed]) -> None:
    print("\n── quota fallback across candidates ──")
    acme = routed["acme"]
    asyncio.run(
        _grant(
            "initech",
            "acme-offer-one",
            offer_id=acme.offer_id,
            listing_id=acme.listing_id,
        )
    )
    prefer_acme = {"order": ["acme"], "sort": "price"}
    got = _routed(
        _ask(cara, prefer_acme),
        "acme's offer-scoped bucket is full; the accept still succeeds",
    )
    check(
        "…on the next candidate, in the same accept",
        got.provider == "globex",
        got.provider,
    )
    decision = _wait_decisions([got.uid]).get(got.uid)
    check(
        "the decision records the fallback",
        decision is not None
        and decision.fallbacks == 1
        and decision.candidates[:2] == [acme.offer_id, got.offer_id],
        "" if decision is None else str(decision.to_dict()),
    )
    r = _ask(cara, {**prefer_acme, "allow_fallbacks": False})
    check(
        "allow_fallbacks=false: the full bucket refuses (429 naming it)",
        is_unified(r, 429)
        and strs(r.object(), "errors.quota") == ["org.offer.realtime.max_in_flight"],
        r.body[:300],
    )
    asyncio.run(_grant("initech", "org-one", offer_id=None, listing_id=None))
    r = _ask(cara, {"order": ["globex"], "sort": "price"})
    check(
        "the organization's own bucket full: 429 at once, no other candidate",
        is_unified(r, 429)
        and strs(r.object(), "errors.quota") == ["org.realtime.max_in_flight"],
        r.body[:300],
    )


# ── Races ────────────────────────────────────────────────────────────────────


def _umbrella_order() -> RequestOrder:
    return RequestOrder(
        LLAMA,
        "realtime",
        "standard",
        1000,
        100,
        provider=parse_policy({"order": ["acme"], "sort": "price"}),
    )


async def _race_accepts(
    umbrella: int, acme_offer: int
) -> tuple[list[Writer[Accepted]], bool, str, list[int]]:
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    try:
        pool = await pool_of(await fulfillment_mode("realtime", db), db)

        async def accept() -> Accepted:
            return await accept_request(
                _umbrella_order(), org_id=umbrella, user_id=None, key_id=None, db=db
            )

        async with locker.transaction():
            holder = await locker.query_val("SELECT pg_backend_pid()")
            # The pool's counting lock: every covered admission of umbrella
            # takes it exclusively — both accepts queue behind it.
            await locked_key(locker, COUNT_NAMESPACE, umbrella, pool.id)
            writers = [Writer(accept, db, "first"), Writer(accept, db, "second")]
            overlap = await start_behind(
                locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
            )
        for writer in writers:
            await writer.joined()
        on_acme = [
            r.id
            for r in await InferenceRequest.objects.using(db)
            .filter(org_id=umbrella, offer_id=acme_offer)
            .all()
        ]
        return writers, overlap.overlapped, overlap.diagnosis, on_acme
    finally:
        await locker.disconnect()
        await db.disconnect()


async def _race_fallbacks(
    request_id: int, uid: str
) -> tuple[list[Writer[FellBack]], bool, str, int]:
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    try:

        async def ask() -> FellBack:
            return await fall_back(uid, db=db)

        async with locker.transaction():
            holder = await locker.query_val("SELECT pg_backend_pid()")
            await (
                InferenceRequest.objects.using(locker)
                .filter(id=request_id)
                .select_for_update()
                .first()
            )
            writers = [Writer(ask, db, "first"), Writer(ask, db, "second")]
            overlap = await start_behind(
                locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
            )
        for writer in writers:
            await writer.joined()
        children = (
            await InferenceRequest.objects.using(db)
            .filter(parent_request_id=request_id)
            .count()
        )
        return writers, overlap.overlapped, overlap.diagnosis, children
    finally:
        await locker.disconnect()
        await db.disconnect()


def races(routed: dict[str, Routed]) -> None:
    print("\n── races ──")
    acme = routed["acme"]
    umbrella = asyncio.run(with_db(DB_URL, lambda db: _org_id("umbrella", db)))
    asyncio.run(
        _grant(
            "umbrella",
            "umbrella-acme-one",
            offer_id=acme.offer_id,
            listing_id=acme.listing_id,
        )
    )
    writers, overlapped, diagnosis, on_acme = asyncio.run(
        _race_accepts(umbrella, acme.offer_id)
    )
    results = [w.result for w in writers]
    providers = sorted("" if r is None else r.provider.slug for r in results)
    check(
        "two accepts for the last place of an offer-scoped bucket, in flight at "
        "once: one on acme, the other on globex — both admitted, never two on "
        "acme",
        overlapped
        and all(w.error is None for w in writers)
        and providers == ["acme", "globex"]
        and len(on_acme) == 1,
        f"overlapped={overlapped} {diagnosis} {providers} "
        f"{[repr(w.error) for w in writers]} on_acme={on_acme}",
    )
    first = next(
        (r for r in results if r is not None and r.provider.slug == "acme"), None
    )
    if first is None:
        return
    check(
        "the fallback route is frozen on the snapshot in the accept's "
        "transaction: acme first, globex next",
        first.snapshot.route_candidates[:1] == [acme.offer_id]
        and len(first.snapshot.route_candidates) == 2,
        str(first.snapshot.route_candidates),
    )
    asks, overlapped, diagnosis, children = asyncio.run(
        _race_fallbacks(first.request.id, first.request.uid)
    )
    made = [w.result for w in asks]
    fresh = [f for f in made if f is not None and not f.duplicate]
    dupes = [f for f in made if f is not None and f.duplicate]
    check(
        "the same fallback asked twice at once: exactly one new request, the "
        "other ask answering it as the duplicate",
        overlapped
        and all(w.error is None for w in asks)
        and len(fresh) == 1
        and len(dupes) == 1
        and fresh[0].request.uid == dupes[0].request.uid
        and children == 1
        and fresh[0].provider == "globex",
        f"overlapped={overlapped} {diagnosis} "
        f"{[(None if f is None else (f.request.uid, f.duplicate)) for f in made]} "
        f"{[repr(w.error) for w in asks]} children={children}",
    )


async def _org_id(slug: str, db: Database) -> int:
    org = await Organization.objects.using(db).filter(slug=slug).first()
    return 0 if org is None else org.id


def main() -> bool:
    print("=" * 64)
    print("marketplace — provider attributes and customer routing policy")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        pat = sign_in(base, "pat")
        gil = sign_in(base, "gil")
        cara = sign_in(base, "cara")
        ana = sign_in(base, "ana")
        registry(base, admin, cara)
        made = deployments(pat)
        promises(pat, gil, admin, made)
        asyncio.run(with_db(DB_URL, lambda db: _publish_on(made, db)))
        acme_deployment = frozen(base, pat, cara)
        routing(base, cara, ana, made)
        app_scope(cara)
        routed = pipeline(pat, cara, admin, acme_deployment)
        reservations(cara)
        fallback(cara, routed)
        races(routed)
    return finish()


if __name__ == "__main__":
    run_main(main)
