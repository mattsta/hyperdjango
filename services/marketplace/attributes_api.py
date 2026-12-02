"""HTTP surface of the attribute registry and the deployment policies.

    GET  /api/v1/regions                                  → The registry: regions, groups, certifications, parameters (public)
    POST /api/operator/region-groups                      → Register a region group (market.registry)
    POST /api/operator/regions                            → Register a region (market.registry)
    POST /api/operator/certifications                     → Register a certification (market.registry)
    POST /api/operator/parameters                         → Register a request parameter (market.registry)
    PUT  /api/provider/deployments/{id}/policy            → Declare what a deployment promises (publisher)
    GET  /api/provider/deployments/{id}/policy            → Its policy history, newest first (publisher)
    POST /api/operator/deployment-policies/{id}/attest    → Raise one claim's attestation (market.attest)

The verbs are :mod:`services.marketplace.attributes`'; this module reads the
bodies, names the actor and shapes the answers. Every refusal is the
unified error body, by the verbs' registered exception statuses.
"""

from datetime import datetime

from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.attribute_bits import (
    ATTESTED_LEVELS,
    AttributeRegistry,
    attribute_registry,
    region_code,
    registry_covering,
)
from services.marketplace.attributes import (
    AttestationSpec,
    AttributeRefused,
    PolicySpec,
    attest,
    declare_policy,
    define_region,
    define_region_group,
    register_certification,
    register_parameter,
)
from services.marketplace.market import MarketNotFound, provider_for_org
from services.marketplace.models import (
    Attestation,
    Continent,
    Deployment,
    DeploymentPolicy,
    Listing,
    Moderation,
    PromptRetention,
    TrainingUse,
)

PERM_REGISTRY = "market.registry"
"""The operator's permission to extend the attribute registry."""

PERM_ATTEST = "market.attest"
"""The operator's permission to attest a deployment's claim."""

POLICY_HISTORY_MAX = 100


class RegionGroupBody(BaseModel):
    code: str = VField(min_length=1, max_length=32)
    description: str = VField(default="", max_length=200)


class RegionBody(BaseModel):
    code: str = VField(min_length=1, max_length=64)
    country: str = VField(min_length=2, max_length=2)
    continent: str = VField(min_length=2, max_length=2)
    groups: list[str] = VField(default_factory=list, max_length=16)


class RegistryCodeBody(BaseModel):
    code: str = VField(min_length=1, max_length=64)
    description: str = VField(default="", max_length=200)


class DeploymentPolicyBody(BaseModel):
    """What a deployment promises: training use, prompt retention (and its
    days when bounded), the operator's jurisdiction, every region it may
    process in (codes of the registry, its own among them), moderation,
    certifications and supported parameters (registry codes), limits."""

    training_use: str = VField(min_length=1, max_length=16)
    prompt_retention: str = VField(min_length=1, max_length=16)
    retention_days: int | None = VField(default=None, ge=1, le=3650)
    operator_jurisdiction: str = VField(min_length=2, max_length=2)
    processing_regions: list[str] = VField(min_length=1, max_length=16)
    moderation: str = VField(min_length=1, max_length=16)
    certifications: list[str] = VField(default_factory=list, max_length=32)
    supported_parameters: list[str] = VField(default_factory=list, max_length=64)
    context_limit: int | None = VField(default=None, ge=1, le=100_000_000)
    max_output: int | None = VField(default=None, ge=1, le=100_000_000)


class AttestBody(BaseModel):
    """One claim (``training_use``, ``prompt_retention``, ``cert:<code>``)
    raised to ``platform_verified`` or ``third_party``, the evidence's https
    URL and when the verification lapses."""

    claim: str = VField(min_length=1, max_length=100)
    level: str = VField(min_length=1, max_length=32)
    evidence: str = VField(min_length=1, max_length=500)
    until: datetime


def _member[
    E: ("TrainingUse", "PromptRetention", "Moderation", "Continent", "Attestation")
](kind: type[E], raw: str, what: str) -> E:
    try:
        return kind(raw)
    except ValueError:
        raise AttributeRefused(
            f"{what} is one of " + ", ".join(str(m.value) for m in kind)
        ) from None


def registry_json(registry: AttributeRegistry) -> dict[str, JSONValue]:
    """The registry as the public reads it."""
    return {
        "generation": registry.generation,
        "regions": [
            {
                "code": info.code,
                "country": info.country,
                "continent": info.continent.value,
                "groups": list(info.groups),
            }
            for info in sorted(registry.regions.values(), key=lambda r: r.code)
        ],
        "groups": sorted(registry.groups),
        "certifications": sorted(registry.certifications),
        "parameters": sorted(registry.parameters),
        "codes": sorted(registry.bits),
    }


def policy_json(
    policy: DeploymentPolicy, registry: AttributeRegistry
) -> dict[str, JSONValue]:
    """A deployment policy interval as its provider and the operator read it."""
    return {
        "id": policy.id,
        "deployment_id": policy.deployment_id,
        "training_use": policy.training_use.value,
        "prompt_retention": policy.prompt_retention.value,
        "retention_days": policy.retention_days,
        "operator_jurisdiction": policy.operator_jurisdiction,
        "processing_regions": [
            registry.region_code_of(r) for r in policy.processing_region_ids
        ],
        "moderation": policy.moderation.value,
        "certifications": list(policy.certifications),
        "supported_parameters": list(policy.supported_parameters),
        "context_limit": policy.context_limit,
        "max_output": policy.max_output,
        "attestation": dict(policy.attestation),
        "evidence": dict(policy.evidence),
        "attested_until": None
        if policy.attested_until is None
        else policy.attested_until.isoformat(),
        "valid_from": policy.valid_from.isoformat(),
        "valid_until": None
        if policy.valid_until is None
        else policy.valid_until.isoformat(),
        "reason": policy.reason,
    }


def install_attribute_routes(app, perm_publish: str) -> None:
    """Register the registry's and the deployment policies' routes on
    ``app``; ``perm_publish`` is the organization permission a provider's
    publisher holds."""
    publisher = (Require.org_member(), Require.org_permission(perm_publish))
    registrar = (Require.authenticated(), Require.permission(PERM_REGISTRY))

    @app.get("/api/v1/regions")
    async def api_regions(request):
        """The attribute registry: every region (code, country, continent,
        groups), group, certification and parameter a policy may name."""
        return registry_json(await attribute_registry(get_db()))

    @app.post("/api/operator/region-groups")
    @guard(*registrar)
    async def api_region_group(request, body: RegionGroupBody):
        """Register a region group (409 for a code taken)."""
        group = await define_region_group(body.code, body.description, db=get_db())
        return Response.json({"code": group.code}, status=201)

    @app.post("/api/operator/regions")
    @guard(*registrar)
    async def api_region(request, body: RegionBody):
        """Register a processing region: its country, continent and groups
        are fixed from here on."""
        region = await define_region(
            body.code,
            body.country,
            _member(Continent, body.continent, "continent"),
            body.groups,
            db=get_db(),
        )
        return Response.json(
            {"id": region.id, "code": region.code, "country": region.country},
            status=201,
        )

    @app.post("/api/operator/certifications")
    @guard(*registrar)
    async def api_certification(request, body: RegistryCodeBody):
        """Register a certification a deployment may claim."""
        await register_certification(body.code, body.description, db=get_db())
        return Response.json({"code": body.code}, status=201)

    @app.post("/api/operator/parameters")
    @guard(*registrar)
    async def api_parameter(request, body: RegistryCodeBody):
        """Register a request parameter a deployment may support."""
        await register_parameter(body.code, body.description, db=get_db())
        return Response.json({"code": body.code}, status=201)

    @app.put("/api/provider/deployments/{deployment_id:int}/policy")
    @guard(*publisher)
    async def api_policy_declare(
        request, deployment_id: int, body: DeploymentPolicyBody
    ):
        """Declare what one of the provider's deployments promises from now
        on — every claim self-attested; its listing re-routes with it."""
        db = get_db()
        provider = await provider_for_org(require_org_id(), selling=False)
        registry = await registry_covering(
            [region_code(code) for code in body.processing_regions], db
        )
        ids = [registry.region(code).id for code in body.processing_regions]
        policy = await declare_policy(
            provider,
            deployment_id,
            PolicySpec(
                training_use=_member(TrainingUse, body.training_use, "training_use"),
                prompt_retention=_member(
                    PromptRetention, body.prompt_retention, "prompt_retention"
                ),
                operator_jurisdiction=body.operator_jurisdiction,
                processing_region_ids=tuple(ids),
                moderation=_member(Moderation, body.moderation, "moderation"),
                retention_days=body.retention_days,
                certifications=tuple(body.certifications),
                supported_parameters=tuple(body.supported_parameters),
                context_limit=body.context_limit,
                max_output=body.max_output,
            ),
            by=request.user.id,
            db=db,
        )
        return Response.json(
            policy_json(policy, await attribute_registry(db)), status=201
        )

    @app.get("/api/provider/deployments/{deployment_id:int}/policy")
    @guard(*publisher)
    async def api_policy_history(request, deployment_id: int):
        """One of the provider's deployments' policy intervals, newest
        first (another provider's deployment is a 404)."""
        db = get_db()
        provider = await provider_for_org(require_org_id(), selling=False)
        deployment = await Deployment.objects.using(db).filter(id=deployment_id).first()
        owned = (
            None
            if deployment is None
            else await Listing.objects.using(db)
            .filter(id=deployment.listing_id, provider_id=provider.id)
            .first()
        )
        if owned is None:
            raise MarketNotFound(f"deployment {deployment_id} does not exist")
        rows = (
            await DeploymentPolicy.objects.using(db)
            .filter(deployment_id=deployment_id)
            .history()
            .limit(POLICY_HISTORY_MAX)
            .all()
        )
        registry = await registry_covering(
            (), db, {r for row in rows for r in row.processing_region_ids}
        )
        return {"policies": [policy_json(row, registry) for row in rows]}

    @app.post("/api/operator/deployment-policies/{policy_id:int}/attest")
    @guard(Require.authenticated(), Require.permission(PERM_ATTEST))
    async def api_policy_attest(request, policy_id: int, body: AttestBody):
        """Raise one claim of the policy in force to a verified level, with
        its evidence and expiry — a new interval (409 when the policy is not
        the one in force or the claim is not one it makes)."""
        if body.until.tzinfo is None:
            raise AttributeRefused("until is an instant with its UTC offset")
        level = _member(Attestation, body.level, "level")
        if level not in ATTESTED_LEVELS:
            raise AttributeRefused(
                "level is one of " + ", ".join(a.value for a in ATTESTED_LEVELS)
            )
        db = get_db()
        policy = await attest(
            policy_id,
            AttestationSpec(body.claim, level, body.evidence, body.until),
            by=request.user.id,
            db=db,
        )
        return Response.json(
            policy_json(policy, await attribute_registry(db)), status=201
        )
