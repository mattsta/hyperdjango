"""The attribute registry's and the deployment policies' verbs — their only
writer.

**The registry** (operator verbs): region groups (:func:`define_region_group`),
regions (:func:`define_region`: code, country, continent, groups — a
deployment's region is one of these, never free text), certifications
(:func:`register_certification`) and request parameters
(:func:`register_parameter`). Every one allocates the attribute bits its
codes need (:mod:`services.marketplace.attribute_bits`) under one lock, in
order, never past :data:`~services.marketplace.attribute_bits.MAX_BITS`, and
raises the registry generation in its transaction. Rows are append-only: a
region's country, continent and groups mean what they meant when it was
defined, so a mask built from them never changes meaning.
:func:`ensure_attribute_registry` allocates the fixed codes (the enumerated
and ordered attributes, the continents) — idempotent, run by the seed.

**Deployment policies** (:class:`~services.marketplace.models.DeploymentPolicy`,
a frozen interval ledger per deployment):

* :func:`declare_policy` — the provider's publisher states what a deployment
  of its own promises; every claim is attested ``self``. A new interval (the
  previous one ends in the same transaction).
* :func:`attest` — the operator (platform permission ``market.attest``)
  raises one claim's attestation, with evidence and an expiry: a new
  interval copying the row with the claim raised (a frozen row is never
  edited).
* :func:`lapse_attestations` — the sweep: a policy whose ``attested_until``
  has passed is replaced by the same promise attested ``self`` (the
  scheduler runs it every minute). Routing never waits for it: every index
  row carries its lapse instant and the mask it lapses to, and
  :func:`~services.marketplace.attribute_bits.row_mask` reads the lapsed
  mask from that instant on — the sweep records in the policy ledger what
  routing already does.

Each writes under the listing's lock (:func:`~services.marketplace.market.
lock_listing`) and rebuilds the listing's routing rows in the same
transaction, so the index never carries a promise that is not the one in
force.

Usage:
    await ensure_attribute_registry(db)
    await define_region("aws:ap-northeast-1", "JP", Continent.AS, ("asia",), db=db)
    policy = await declare_policy(provider, deployment_id, spec, by=user_id, db=db)
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from services.marketplace.attribute_bits import (
    ATTESTABLE_CLAIMS,
    MAX_BITS,
    REGISTRY_WATCH,
    AttributeRegistryFull,
    AttributeUnknown,
    attestation_codes,
    cert_code,
    continent_code,
    country_code,
    fixed_codes,
    group_code,
    jurisdiction_code,
    param_code,
    region_code,
    registry_covering,
)
from services.marketplace.book_inputs import book_inputs_moved
from services.marketplace.market import (
    MarketNotFound,
    lock_listing,
    rebuild_index,
)
from services.marketplace.models import (
    MAX_CERTIFICATIONS,
    MAX_PARAMETERS,
    MAX_PROCESSING_REGIONS,
    Attestation,
    AttributeBit,
    CatalogModel,
    Continent,
    Deployment,
    DeploymentPolicy,
    Listing,
    Moderation,
    PromptRetention,
    Provider,
    ProviderKind,
    Region,
    RegionGroup,
    TrainingUse,
)

REGISTRY_LOCK = "mkt_attribute_bits"
"""The lock every registry write takes: bits are allocated one writer at a
time, in order."""

MAX_RETENTION_DAYS = 3650
MAX_EVIDENCE_URL = 500

_REGION_CODE = immortal(re.compile(r"[a-z0-9][a-z0-9:_-]{0,63}\Z"))
_GROUP_CODE = immortal(re.compile(r"[a-z][a-z0-9_-]{0,31}\Z"))
_REGISTRY_CODE = immortal(re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z"))
_COUNTRY = immortal(re.compile(r"[A-Z]{2}\Z"))
_HOST = immortal(
    re.compile(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]\Z"
    )
)

RESERVED_PREFIXES: tuple[str, ...] = (
    "region:",
    "country:",
    "continent:",
    "group:",
    "jurisdiction:",
    "cert:",
    "param:",
)
"""Family prefixes a routing policy may name a code with — no region code
starts with one, so ``region:<code>`` and a bare region code never collide
with another family."""


class AttributeRefused(ValueError):
    """A registry entry or a deployment policy that cannot be taken as
    stated."""


class AttributeTaken(ValueError):
    """A registry code already defined — a code's meaning never changes."""


class AttestationRefused(ValueError):
    """An attestation that cannot be recorded: the policy is not in force,
    the claim is not one it makes, the evidence or the expiry is not
    usable."""


register_exception_status(AttributeRefused, 400, safe_detail=True)
register_exception_status(AttributeTaken, 409, safe_detail=True)
register_exception_status(AttestationRefused, 409, safe_detail=True)


# ── The registry ─────────────────────────────────────────────────────────────


async def allocate_codes(
    codes: Sequence[str], db: Database, descriptions: Mapping[str, str] | None = None
) -> int:
    """Give every code of ``codes`` the registry does not hold the next bit,
    in order, inside ``db``'s open transaction; the number allocated.

    One writer at a time (:data:`REGISTRY_LOCK`); refused whole
    (:class:`~services.marketplace.attribute_bits.AttributeRegistryFull`,
    409) when the new codes would take the registry past
    :data:`~services.marketplace.attribute_bits.MAX_BITS`. Raises the
    registry generation when it allocates anything."""
    await locked_key(db, REGISTRY_LOCK)
    held = await AttributeBit.objects.using(db).order_by("bit").all()
    known = {row.code for row in held}
    new = [code for code in dict.fromkeys(codes) if code not in known]
    if not new:
        return 0
    next_bit = held[-1].bit + 1 if held else 0
    if next_bit + len(new) > MAX_BITS:
        raise AttributeRegistryFull(
            f"the attribute registry holds at most {MAX_BITS} codes; "
            f"{next_bit} are allocated and this write needs {len(new)} more"
        )
    notes = descriptions or {}
    for offset, code in enumerate(new):
        await AttributeBit(
            code=code, bit=next_bit + offset, description=notes.get(code, "")
        ).save(db=db)
    await REGISTRY_WATCH.raise_in(db)
    return len(new)


async def ensure_attribute_registry(db: Database) -> int:
    """Allocate the registry's fixed codes (idempotent); how many were new."""
    async with db.transaction():
        return await allocate_codes(fixed_codes(), db)


def _check_description(description: str) -> None:
    if len(description) > 200:
        raise AttributeRefused("a description is at most 200 characters")


async def define_region_group(
    code: str, description: str = "", *, db: Database
) -> RegionGroup:
    """Register the region group ``code`` (``eu``, ``asia`` …) and its bit.
    Refused by name for a malformed code or one a region or group already
    has (409)."""
    if not _GROUP_CODE.match(code):
        raise AttributeRefused(
            "a region group code is 1 to 32 lowercase letters, digits, '_' or "
            "'-', starting with a letter"
        )
    _check_description(description)
    async with db.transaction():
        await locked_key(db, REGISTRY_LOCK)
        if await RegionGroup.objects.using(db).filter(code=code).exists():
            raise AttributeTaken(f"region group {code!r} is defined already")
        if await Region.objects.using(db).filter(code=code).exists():
            raise AttributeTaken(f"{code!r} is a region's code")
        group = RegionGroup(code=code, description=description)
        await group.save(db=db)
        await allocate_codes([group_code(code)], db, {group_code(code): description})
    return group


async def define_region(
    code: str,
    country: str,
    continent: Continent,
    groups: Sequence[str] = (),
    *,
    db: Database,
) -> Region:
    """Register the processing region ``code`` in ``country`` on
    ``continent``, a member of ``groups`` (registered groups), with the bits
    of its code and its country. Refused by name for a malformed code or
    country, a code starting with a family prefix, a group that is not
    registered, or a code a region or group already has (409). A region's
    country, continent and groups are fixed from here on."""
    if not _REGION_CODE.match(code) or code.startswith(RESERVED_PREFIXES):
        raise AttributeRefused(
            "a region code is 1 to 64 lowercase letters, digits, ':', '_' or "
            "'-', and starts with none of " + ", ".join(RESERVED_PREFIXES)
        )
    if not _COUNTRY.match(country):
        raise AttributeRefused("a country is an ISO 3166-1 alpha-2 code (US, DE …)")
    wanted = sorted(set(groups))
    async with db.transaction():
        await locked_key(db, REGISTRY_LOCK)
        if await Region.objects.using(db).filter(code=code).exists():
            raise AttributeTaken(f"region {code!r} is defined already")
        if await RegionGroup.objects.using(db).filter(code=code).exists():
            raise AttributeTaken(f"{code!r} is a region group's code")
        if wanted:
            known = set(
                await RegionGroup.objects.using(db)
                .filter(code__in=wanted)
                .values_list("code", flat=True)
                .all()
            )
            unknown = [g for g in wanted if g not in known]
            if unknown:
                raise AttributeUnknown(
                    "not registered region groups: " + ", ".join(unknown)
                )
        region = Region(code=code, country=country, continent=continent, groups=wanted)
        await region.save(db=db)
        await allocate_codes(
            [region_code(code), country_code(country), continent_code(continent)], db
        )
    return region


async def _register_code(
    kind: str, code: str, codes: Sequence[str], description: str, db: Database
) -> None:
    if not _REGISTRY_CODE.match(code):
        raise AttributeRefused(
            f"a {kind} code is 1 to 64 lowercase letters, digits, '_', '.' or '-'"
        )
    _check_description(description)
    async with db.transaction():
        await locked_key(db, REGISTRY_LOCK)
        if await AttributeBit.objects.using(db).filter(code=codes[0]).exists():
            raise AttributeTaken(f"{kind} {code!r} is registered already")
        await allocate_codes(codes, db, {codes[0]: description})


async def register_certification(
    code: str, description: str = "", *, db: Database
) -> None:
    """Register the certification ``code`` (``soc2``, ``iso27001`` …): its
    bit and the bits of its attestation levels."""
    await _register_code(
        "certification",
        code,
        (cert_code(code), *attestation_codes(cert_code(code))),
        description,
        db,
    )


async def register_parameter(code: str, description: str = "", *, db: Database) -> None:
    """Register the request parameter ``code`` (``tools``, ``json_schema`` …)
    a deployment may declare it supports."""
    await _register_code("parameter", code, (param_code(code),), description, db)


# ── Deployment policies ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PolicySpec:
    """What a provider declares a deployment promises."""

    training_use: TrainingUse
    prompt_retention: PromptRetention
    operator_jurisdiction: str
    processing_region_ids: tuple[int, ...]
    moderation: Moderation
    retention_days: int | None = None
    certifications: tuple[str, ...] = ()
    supported_parameters: tuple[str, ...] = ()
    context_limit: int | None = None
    max_output: int | None = None


@dataclass(frozen=True, slots=True)
class _Owned:
    deployment: Deployment
    listing: Listing
    model: CatalogModel


async def _owned_deployment(
    provider: Provider, deployment_id: int, db: Database
) -> _Owned:
    """``deployment_id`` when it is one of ``provider``'s — any other is the
    404 of one that does not exist."""
    deployment = await Deployment.objects.using(db).filter(id=deployment_id).first()
    listing = (
        None
        if deployment is None
        else await Listing.objects.using(db)
        .filter(id=deployment.listing_id, provider_id=provider.id)
        .first()
    )
    if deployment is None or listing is None:
        raise MarketNotFound(f"deployment {deployment_id} does not exist")
    model = await CatalogModel.objects.using(db).filter(id=listing.model_id).first()
    if model is None:
        raise MarketNotFound(f"deployment {deployment_id} does not exist")
    return _Owned(deployment, listing, model)


def check_policy(spec: PolicySpec, owned: _Owned, regions: frozenset[int]) -> None:
    """Refuse a policy the deployment cannot promise, by name: retention
    days out of step with the retention, a jurisdiction that is not a
    country code, processing regions that are not 1 to 16 registered
    regions including the deployment's own, lists past their bounds or with
    duplicates, limits past the model's."""
    if (spec.prompt_retention is PromptRetention.BOUNDED) != (
        spec.retention_days is not None
    ):
        raise AttributeRefused(
            "retention_days is stated exactly when prompt_retention is bounded"
        )
    if spec.retention_days is not None and not (
        1 <= spec.retention_days <= MAX_RETENTION_DAYS
    ):
        raise AttributeRefused(f"retention_days is 1 to {MAX_RETENTION_DAYS}")
    if not _COUNTRY.match(spec.operator_jurisdiction):
        raise AttributeRefused(
            "operator_jurisdiction is an ISO 3166-1 alpha-2 code (US, DE …)"
        )
    places = spec.processing_region_ids
    if not 1 <= len(places) <= MAX_PROCESSING_REGIONS or len(set(places)) != len(
        places
    ):
        raise AttributeRefused(
            f"processing_region_ids names 1 to {MAX_PROCESSING_REGIONS} distinct "
            "regions"
        )
    unknown = sorted(set(places) - regions)
    if unknown:
        raise AttributeUnknown(
            "not registered regions: " + ", ".join(str(r) for r in unknown)
        )
    if owned.deployment.region_id not in places:
        raise AttributeRefused(
            "processing_region_ids includes the deployment's own region"
        )
    for label, values, cap in (
        ("certifications", spec.certifications, MAX_CERTIFICATIONS),
        ("supported_parameters", spec.supported_parameters, MAX_PARAMETERS),
    ):
        if len(values) > cap or len(set(values)) != len(values):
            raise AttributeRefused(f"{label} names at most {cap} distinct codes")
    window = owned.model.context_window
    if spec.context_limit is not None and (
        spec.context_limit < 1 or (window is not None and spec.context_limit > window)
    ):
        raise AttributeRefused(
            f"context_limit is 1 to the model's context window ({window})"
        )
    most = owned.model.max_output
    if spec.max_output is not None and (
        spec.max_output < 1 or (most is not None and spec.max_output > most)
    ):
        raise AttributeRefused(f"max_output is 1 to the model's max output ({most})")


def spec_of(policy: DeploymentPolicy) -> PolicySpec:
    """The promise ``policy`` states, as a :class:`PolicySpec`."""
    return PolicySpec(
        training_use=policy.training_use,
        prompt_retention=policy.prompt_retention,
        operator_jurisdiction=policy.operator_jurisdiction,
        processing_region_ids=tuple(policy.processing_region_ids),
        moderation=policy.moderation,
        retention_days=policy.retention_days,
        certifications=tuple(policy.certifications),
        supported_parameters=tuple(policy.supported_parameters),
        context_limit=policy.context_limit,
        max_output=policy.max_output,
    )


@dataclass(frozen=True, slots=True)
class Attested:
    """How a policy's claims are attested: claim → level value, claim →
    evidence URL, and when every verified claim lapses."""

    levels: Mapping[str, str]
    evidence: Mapping[str, str]
    until: datetime | None


SELF_ATTESTED = Attested({}, {}, None)
"""Every claim ``self``."""


async def _next_policy(
    deployment_id: int,
    spec: PolicySpec,
    attested: Attested,
    *,
    now: datetime,
    published_by: int | None,
    by: int | None,
    reason: str,
    db: Database,
) -> DeploymentPolicy:
    """End the deployment's interval in force and open the next one stating
    ``spec`` attested as ``attested`` — under the ledger key's lock, which
    the caller's transaction holds (``now`` is when it was granted)."""
    return await DeploymentPolicy.replace_held(
        {"deployment_id": deployment_id},
        now=now,
        valid_until=None,
        by=by,
        reason=reason,
        db=db,
        training_use=spec.training_use,
        prompt_retention=spec.prompt_retention,
        retention_days=spec.retention_days,
        operator_jurisdiction=spec.operator_jurisdiction,
        processing_region_ids=list(spec.processing_region_ids),
        certifications=sorted(spec.certifications),
        moderation=spec.moderation,
        supported_parameters=sorted(spec.supported_parameters),
        context_limit=spec.context_limit,
        max_output=spec.max_output,
        attestation=dict(attested.levels),
        evidence=dict(attested.evidence),
        attested_until=attested.until,
        published_by=published_by,
    )


async def _lock_policy(deployment_id: int, db: Database) -> datetime:
    """Take the deployment's policy-ledger key; then the ledger's held
    instant (:meth:`~hyperdjango.intervals.IntervalLedgerMixin.held_now`):
    the platform's clock -- the one the ledger is judged by (``current()``
    and the lapse sweep read ``utc_now()``) -- never before the key's latest
    recorded write."""
    key = {"deployment_id": deployment_id}
    await locked_key(db, DeploymentPolicy._meta.table, deployment_id)
    return await DeploymentPolicy.held_now(key, db=db)


async def declare_policy(
    provider: Provider,
    deployment_id: int,
    spec: PolicySpec,
    *,
    by: int | None,
    db: Database,
) -> DeploymentPolicy:
    """State what ``provider``'s deployment ``deployment_id`` promises from
    now on — every claim attested ``self`` — and re-route its listing.

    Refused before anything is written: a deployment not the provider's
    (404), a policy :func:`check_policy` refuses (400), a certification or
    parameter the registry does not hold (400). The previous interval ends
    where this one starts, under the deployment's ledger lock and the
    listing's lock, and the listing's index rows carry the new promise when
    the transaction commits."""
    return await _declare(
        provider, deployment_id, spec, SELF_ATTESTED, reason="declared", by=by, db=db
    )


async def declare_imported_policy(
    provider: Provider,
    deployment_id: int,
    spec: PolicySpec,
    attested: Attested,
    *,
    db: Database,
) -> DeploymentPolicy:
    """What a peer's deployment promises, as this router accepted it from
    the peer's ad — the federation import's verb (``provider`` a ``peer``
    provider). Each claim carries the attestation the import accepted (the
    ad's, never above what the peer's trust tier allows), its evidence URL
    and when the verified claims lapse; otherwise :func:`declare_policy`.

    Refused (:class:`AttestationRefused`): a provider that is not a peer, a
    claim the spec does not make, a level that is not one, evidence that is
    not an https URL, a lapse not in the future."""
    if provider.kind is not ProviderKind.PEER:
        raise AttestationRefused("an imported policy is a peer provider's")
    claims = {*ATTESTABLE_CLAIMS, *(cert_code(c) for c in spec.certifications)}
    for claim, level in attested.levels.items():
        if claim not in claims:
            raise AttestationRefused(f"{claim!r} is not a claim this policy makes")
        if Attestation(level) is Attestation.SELF:
            raise AttestationRefused("an attested claim is above self")
        check_evidence(attested.evidence.get(claim, ""))
    if attested.levels and attested.until is None:
        raise AttestationRefused("attested claims lapse")
    return await _declare(
        provider, deployment_id, spec, attested, reason="imported", by=None, db=db
    )


async def _declare(
    provider: Provider,
    deployment_id: int,
    spec: PolicySpec,
    attested: Attested,
    *,
    reason: str,
    by: int | None,
    db: Database,
) -> DeploymentPolicy:
    owned = await _owned_deployment(provider, deployment_id, db)
    codes = [
        *(cert_code(c) for c in spec.certifications),
        *(param_code(p) for p in spec.supported_parameters),
    ]
    registry = await registry_covering(codes, db, spec.processing_region_ids)
    unknown = registry.missing(codes)
    if unknown:
        raise AttributeUnknown("not registered attribute codes: " + ", ".join(unknown))
    check_policy(spec, owned, frozenset(registry.regions))
    async with db.transaction():
        await lock_listing(owned.listing.id, db)
        await allocate_codes([jurisdiction_code(spec.operator_jurisdiction)], db)
        now = await _lock_policy(owned.deployment.id, db)
        if attested.until is not None and attested.until <= now:
            raise AttestationRefused("an attestation's expiry is in the future")
        policy = await _next_policy(
            owned.deployment.id,
            spec,
            attested,
            now=now,
            published_by=by,
            by=by,
            reason=reason,
            db=db,
        )
        await rebuild_index(owned.listing.id, db)
        await book_inputs_moved(db, listings=(owned.listing.id,))
    logger.info(
        "marketplace: deployment {deployment} policy {policy} {reason} by {by}",
        deployment=owned.deployment.id,
        policy=policy.id,
        reason=reason,
        by=by,
    )
    return policy


def check_evidence(url: str) -> str:
    """``url`` when it is an https URL naming a host by its DNS name, with
    no credentials or port — refused by name otherwise. Evidence is shown,
    never fetched: a syntactic check, no resolution."""
    if len(url) > MAX_EVIDENCE_URL or not url.isascii() or not url.isprintable():
        raise AttestationRefused(
            f"evidence is an https URL of at most {MAX_EVIDENCE_URL} characters"
        )
    if not url.startswith("https://"):
        raise AttestationRefused("evidence is an https URL")
    rest = url[len("https://") :]
    end = len(rest)
    for mark in "/?#":
        at = rest.find(mark)
        if 0 <= at < end:
            end = at
    if not _HOST.match(rest[:end]):
        raise AttestationRefused(
            "evidence names a host by its DNS name (no credentials, port or address)"
        )
    return url


def claims_of(policy: DeploymentPolicy) -> tuple[str, ...]:
    """The claims of ``policy`` an attestation may raise."""
    return (*ATTESTABLE_CLAIMS, *(cert_code(c) for c in policy.certifications))


def attested_as(policy: DeploymentPolicy, at: datetime) -> Attested:
    """How ``policy``'s claims stand at ``at``: as the row says, or every
    one ``self`` once its verification lapsed."""
    if policy.attested_until is not None and policy.attested_until <= at:
        return SELF_ATTESTED
    return Attested(policy.attestation, policy.evidence, policy.attested_until)


@dataclass(frozen=True, slots=True)
class AttestationSpec:
    """One claim raised to ``level`` on the evidence at ``evidence`` until
    ``until``."""

    claim: str
    level: Attestation
    evidence: str
    until: datetime


async def _policy_and_deployment(
    deployment_policy_id: int, db: Database
) -> tuple[DeploymentPolicy, Deployment]:
    found = (
        await DeploymentPolicy.objects.using(db).filter(id=deployment_policy_id).first()
    )
    deployment = (
        None
        if found is None
        else await Deployment.objects.using(db).filter(id=found.deployment_id).first()
    )
    if found is None or deployment is None:
        raise MarketNotFound(f"deployment policy {deployment_policy_id} does not exist")
    return found, deployment


async def attest(
    deployment_policy_id: int,
    spec: AttestationSpec,
    *,
    by: int | None,
    db: Database,
) -> DeploymentPolicy:
    """Raise one claim of the policy in force ``deployment_policy_id`` to
    ``spec.level`` — the operator's verb — as a NEW interval copying the row
    with the claim raised and ``attested_until`` the earlier of the row's
    and ``spec.until`` (every verified claim of a row lapses together).

    Refused (409, :class:`AttestationRefused`): a policy that is not the one
    in force, a claim it does not make, ``self`` (a lapse is the sweep's), an
    expiry not in the future, evidence that is not an https URL."""
    if spec.level is Attestation.SELF:
        raise AttestationRefused(
            "an attestation raises a claim above self; a lapse is the sweep's"
        )
    check_evidence(spec.evidence)
    found, deployment = await _policy_and_deployment(deployment_policy_id, db)
    if spec.claim not in claims_of(found):
        raise AttestationRefused(
            f"{spec.claim!r} is not a claim this policy makes: "
            + ", ".join(claims_of(found))
        )
    async with db.transaction():
        await lock_listing(deployment.listing_id, db)
        now = await _lock_policy(deployment.id, db)
        if spec.until <= now:
            raise AttestationRefused("an attestation's expiry is in the future")
        current = (
            await DeploymentPolicy.objects.using(db)
            .filter(deployment_id=deployment.id)
            .current(now)
            .first()
        )
        if current is None or current.id != found.id:
            raise AttestationRefused(
                f"deployment policy {deployment_policy_id} is not the one in force"
            )
        held = attested_as(current, now)
        until = spec.until if held.until is None else min(held.until, spec.until)
        policy = await _next_policy(
            deployment.id,
            spec_of(current),
            Attested(
                {**held.levels, spec.claim: spec.level.value},
                {**held.evidence, spec.claim: spec.evidence},
                until,
            ),
            now=now,
            published_by=current.published_by,
            by=by,
            reason=f"attested {spec.claim} {spec.level.value}",
            db=db,
        )
        await rebuild_index(deployment.listing_id, db)
        await book_inputs_moved(db, listings=(deployment.listing_id,))
    logger.info(
        "marketplace: policy {old} → {new}: {claim} attested {level} by {by} "
        "until {until}",
        old=found.id,
        new=policy.id,
        claim=spec.claim,
        level=spec.level.value,
        by=by,
        until=until.isoformat(),
    )
    return policy


@dataclass(frozen=True, slots=True)
class LapseRun:
    """What one lapse sweep did: the policies it replaced."""

    lapsed: tuple[int, ...]


LAPSE_BATCH = 200
"""How many lapsed policies the sweep reads at a time."""

LAPSE_BUDGET_SECONDS = 30.0
"""How long one sweep keeps reading batches; a longer backlog is the next
tick's. Routing never waits on it: an index row carries its lapse instant and
the mask it lapses to (``attribute_bits.row_mask``), so the sweep only turns
what routing already reads into the policy ledger's own interval."""


async def lapse_attestations(db: Database) -> LapseRun:
    """Replace every open policy whose verified claims have lapsed by the
    same promise attested ``self`` — a new interval (reason ``attestation
    lapsed``), the listing re-routed in its transaction. Reads batches of
    :data:`LAPSE_BATCH` until none is left or :data:`LAPSE_BUDGET_SECONDS`
    pass; a policy another writer replaced first is skipped."""
    lapsed: list[int] = []
    after = 0
    deadline = monotonic() + LAPSE_BUDGET_SECONDS
    while monotonic() < deadline:
        due = (
            await DeploymentPolicy.objects.using(db)
            .filter(
                valid_until__isnull=True, attested_until__lte=utc_now(), id__gt=after
            )
            .order_by("id")
            .limit(LAPSE_BATCH)
            .all()
        )
        for policy in due:
            after = policy.id
            if await _lapse(policy, db):
                lapsed.append(policy.id)
        if len(due) < LAPSE_BATCH:
            break
    if lapsed:
        logger.info(
            "marketplace: {n} deployment policies lapsed to self-attested",
            n=len(lapsed),
        )
    return LapseRun(tuple(lapsed))


async def _lapse(policy: DeploymentPolicy, db: Database) -> bool:
    """Replace ``policy`` by its promise attested self, if it is still the
    one in force; whether it was."""
    deployment = (
        await Deployment.objects.using(db).filter(id=policy.deployment_id).first()
    )
    if deployment is None:
        return False
    async with db.transaction():
        await lock_listing(deployment.listing_id, db)
        now = await _lock_policy(deployment.id, db)
        current = (
            await DeploymentPolicy.objects.using(db)
            .filter(deployment_id=deployment.id)
            .current(now)
            .first()
        )
        if current is None or current.id != policy.id:
            return False
        await _next_policy(
            deployment.id,
            spec_of(current),
            SELF_ATTESTED,
            now=now,
            published_by=current.published_by,
            by=None,
            reason="attestation lapsed",
            db=db,
        )
        await rebuild_index(deployment.listing_id, db)
        await book_inputs_moved(db, listings=(deployment.listing_id,))
    return True


for _cls in (PolicySpec, Attested, AttestationSpec, LapseRun):
    pin_class(_cls)
