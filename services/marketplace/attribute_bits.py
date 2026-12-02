"""The attribute registry as routing reads it: codes, bits and masks.

Every attribute a deployment can have and a routing policy can name is one
CODE with one BIT (:class:`~services.marketplace.models.AttributeBit`,
allocated in order, never reused, at most :data:`MAX_BITS`). A deployment's
promise (its :class:`~services.marketplace.models.DeploymentPolicy` in force)
is then one Python ``int`` — its attribute MASK — and a routing policy is a
handful of masks (:mod:`services.marketplace.routing`): deciding whether an
offer meets a policy is a few AND/compare operations on integers, no query
and no per-attribute loop.

The codes, by family:

==========================  ===================================================
``policy:declared``         the deployment declared a policy at all (a
                            policy that constrains any attribute requires it,
                            so a deployment that promised nothing is never
                            taken to have promised what was asked)
``training_use:<v>``        one bit per :class:`TrainingUse` value
``retention<=<v>``          ordered: "at most this much retention" — a policy
                            retaining ``abuse_only`` has ``retention<=
                            abuse_only``, ``<=bounded`` and ``<=unbounded``
``quant:<v>``               the deployment's quantization, exactly
``quant>=<v>``              ordered: "this fidelity or better" — ``fp8`` has
                            ``quant>=fp8`` … ``quant>=int4`` (``unknown`` has
                            none)
``moderation:<v>``          one bit per :class:`Moderation` value
``continent:<CC>``          per continent
``region:<code>``           per registered region
``country:<CC>``            per country a registered region is in
``group:<code>``            per registered region group
``jurisdiction:<CC>``       the operator's legal country (allocated the first
                            time a deployment declares it)
``cert:<code>``             per registered certification
``param:<code>``            per registered request parameter
``attested>=<l>:<claim>``   ordered: a claim (``training_use``,
                            ``prompt_retention``, ``cert:<code>``) attested at
                            ``platform_verified`` or better / ``third_party``
==========================  ===================================================

A deployment's processing regions contribute the UNION of their region,
country, continent and group bits: a deployment that may process in Tokyo and
in Virginia has ``continent:AS`` — "no providers in Asia" must exclude a
deployment that MIGHT process there.

This module reads; the writer of every row it reads is
:mod:`services.marketplace.attributes`. The registry is built once per
generation of the named generation :data:`REGISTRY_GENERATION` (every
registry verb raises it) into a :class:`~hyperdjango.buildonce.BuildOnceCache`
— pinned, one shelf lookup per read — and a reader that meets a code its
table does not hold reads the generation again at once
(:func:`registry_covering`): the table only ever grows, so a stale one is a
correct subset and the miss is the proof it is stale.

Usage:
    registry = await attribute_registry(db)
    mask = deployment_mask(policy, deployment.quantization, registry, at)
    row.attr_mask = encode_mask(mask)
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.generations import GenerationWatch
from hyperdjango.immortal import immortal, pin_class
from services.marketplace.models import (
    Attestation,
    AttributeBit,
    Continent,
    Deployment,
    DeploymentPolicy,
    Moderation,
    OfferIndex,
    PromptRetention,
    Quantization,
    Region,
    RegionGroup,
    TrainingUse,
)

MAX_BITS = 512
"""The most codes the registry holds — the width of every mask. A registry
write past it is refused by name (:class:`AttributeRegistryFull`)."""

REGISTRY_GENERATION = "mkt-attribute-registry"
"""The named generation every registry verb raises."""

REGISTRY_RECHECK_SECONDS = 5.0
"""How often a thread re-reads the registry generation: the longest another
process's new region or certification goes unseen here (a code this process
is asked about and does not hold is read at once)."""

REGISTRY_CAPACITY = 1024
"""Built registries one process keeps — one per generation it saw; the
registry grows by at most :data:`MAX_BITS` codes, so a process sees at most
that many generations of bits plus its regions and groups."""

DECLARED = "policy:declared"

QUANT_ORDER: tuple[Quantization, ...] = (
    Quantization.FP32,
    Quantization.BF16,
    Quantization.FP16,
    Quantization.FP8,
    Quantization.INT8,
    Quantization.FP6,
    Quantization.FP4,
    Quantization.INT4,
)
"""Known quantizations, highest fidelity first — "X or better" is every
member up to X. ``unknown`` is not in it: it is better than nothing."""

RETENTION_ORDER: tuple[PromptRetention, ...] = (
    PromptRetention.NONE,
    PromptRetention.ABUSE_ONLY,
    PromptRetention.BOUNDED,
    PromptRetention.UNBOUNDED,
)
"""Retention, least first — "at most X" is every member from X on."""

TRAINING_ORDER: tuple[TrainingUse, ...] = (
    TrainingUse.NEVER,
    TrainingUse.OPT_IN,
    TrainingUse.OPT_OUT,
    TrainingUse.ALWAYS,
)
"""Training use, least permissive first — a weaker promise is further on."""

ATTESTATION_ORDER: tuple[Attestation, ...] = (
    Attestation.SELF,
    Attestation.PLATFORM_VERIFIED,
    Attestation.THIRD_PARTY,
)
"""Attestation, weakest first."""

ATTESTED_LEVELS: tuple[Attestation, ...] = ATTESTATION_ORDER[1:]
"""The levels an ``attested>=`` bit exists for (``self`` holds always)."""

TRAINING_USE = "training_use"
PROMPT_RETENTION = "prompt_retention"
CERT_PREFIX = "cert:"
PARAM_PREFIX = "param:"

ATTESTABLE_CLAIMS: tuple[str, ...] = (TRAINING_USE, PROMPT_RETENTION)
"""The fixed claims an operator may attest; every ``cert:<code>`` too."""


class AttributeRegistryFull(ValueError):
    """A registry write that would take the mask past :data:`MAX_BITS`."""


class AttributeUnknown(LookupError):
    """A code, region or group the registry does not hold."""


register_exception_status(AttributeRegistryFull, 409, safe_detail=True)
register_exception_status(AttributeUnknown, 400, safe_detail=True)


# ── Codes ────────────────────────────────────────────────────────────────────


def training_code(value: TrainingUse) -> str:
    return f"training_use:{value.value}"


def retention_code(level: PromptRetention) -> str:
    return f"retention<={level.value}"


def quant_code(value: Quantization) -> str:
    return f"quant:{value.value}"


def quant_floor_code(level: Quantization) -> str:
    return f"quant>={level.value}"


def moderation_code(value: Moderation) -> str:
    return f"moderation:{value.value}"


def continent_code(value: Continent) -> str:
    return f"continent:{value.value}"


def region_code(code: str) -> str:
    return f"region:{code}"


def country_code(country: str) -> str:
    return f"country:{country}"


def group_code(code: str) -> str:
    return f"group:{code}"


def jurisdiction_code(country: str) -> str:
    return f"jurisdiction:{country}"


def cert_code(code: str) -> str:
    return f"{CERT_PREFIX}{code}"


def param_code(code: str) -> str:
    return f"{PARAM_PREFIX}{code}"


def attested_code(level: Attestation, claim: str) -> str:
    """``attested>=<level>:<claim>`` — the claim attested at ``level`` or
    better."""
    return f"attested>={level.value}:{claim}"


def attestation_codes(claim: str) -> tuple[str, ...]:
    """The ``attested>=`` codes a claim has a bit for."""
    return tuple(attested_code(level, claim) for level in ATTESTED_LEVELS)


def fixed_codes() -> tuple[str, ...]:
    """Every code the registry holds whatever the operator registers: the
    enumerated and ordered attributes, the continents, the attestation of the
    fixed claims — in the order they are allocated."""
    return (
        DECLARED,
        *(training_code(v) for v in TrainingUse),
        *(retention_code(v) for v in RETENTION_ORDER),
        *(quant_code(v) for v in Quantization),
        *(quant_floor_code(v) for v in QUANT_ORDER),
        *(moderation_code(v) for v in Moderation),
        *(continent_code(v) for v in Continent),
        *(code for claim in ATTESTABLE_CLAIMS for code in attestation_codes(claim)),
    )


# ── The registry table ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RegionInfo:
    """A registered region as masks read it."""

    id: int
    code: str
    country: str
    continent: Continent
    groups: tuple[str, ...]

    def codes(self) -> tuple[str, ...]:
        """The codes a deployment processing here has."""
        return (
            region_code(self.code),
            country_code(self.country),
            continent_code(self.continent),
            *(group_code(g) for g in self.groups),
        )


@dataclass(frozen=True, slots=True)
class AttributeRegistry:
    """The attribute registry at one generation: every code's bit, the
    regions by id and by code, the groups, certifications and parameters.
    Built once per generation, frozen and pinned (:func:`attribute_registry`)."""

    generation: int
    bits: Mapping[str, int]
    regions: Mapping[int, RegionInfo]
    region_ids: Mapping[str, int]
    groups: frozenset[str]
    certifications: frozenset[str]
    parameters: frozenset[str]
    countries: frozenset[str]

    @property
    def width(self) -> int:
        """How many bits this table allocates. Bits are allocated in order
        from 0 and never reused, so a mask with a bit at or past ``width``
        was built from a NEWER registry than this one."""
        return len(self.bits)

    def covers(self, mask: int) -> bool:
        """Whether every bit of ``mask`` is one this table allocates."""
        return not mask >> len(self.bits)

    def missing(self, codes: Iterable[str]) -> list[str]:
        """The codes of ``codes`` this table does not hold, sorted."""
        return sorted({code for code in codes if code not in self.bits})

    def holds_regions(self, region_ids: Iterable[int]) -> bool:
        """Whether every region of ``region_ids`` is in this table."""
        return all(region_id in self.regions for region_id in region_ids)

    def mask_of(self, codes: Iterable[str]) -> int:
        """The mask with every code of ``codes`` set — refused by name
        (:class:`AttributeUnknown`) when one is not registered."""
        mask = 0
        unknown: list[str] = []
        for code in codes:
            bit = self.bits.get(code)
            if bit is None:
                unknown.append(code)
            else:
                mask |= 1 << bit
        if unknown:
            raise AttributeUnknown(
                "not attribute codes of the registry: " + ", ".join(sorted(unknown))
            )
        return mask

    def codes_of(self, mask: int) -> list[str]:
        """The codes ``mask`` has set, sorted — what a mask means, for
        explaining it."""
        return sorted(code for code, bit in self.bits.items() if mask >> bit & 1)

    def region(self, code: str) -> RegionInfo:
        """The region registered as ``code`` — refused by name when there is
        none."""
        found = self.region_ids.get(code)
        if found is None:
            raise AttributeUnknown(f"{code!r} is not a registered region")
        return self.regions[found]

    def region_code_of(self, region_id: int | None) -> str:
        """The code of region ``region_id`` ("" for none or one this table
        does not hold)."""
        if region_id is None:
            return ""
        found = self.regions.get(region_id)
        return "" if found is None else found.code


def build_registry(
    generation: int,
    bits: Sequence[AttributeBit],
    regions: Sequence[Region],
    groups: Sequence[RegionGroup],
) -> AttributeRegistry:
    """The registry the rows say — pure."""
    by_code = {row.code: row.bit for row in bits}
    infos = {
        r.id: RegionInfo(r.id, r.code, r.country, r.continent, tuple(sorted(r.groups)))
        for r in regions
    }
    return AttributeRegistry(
        generation,
        by_code,
        infos,
        {info.code: info.id for info in infos.values()},
        frozenset(g.code for g in groups),
        frozenset(
            code.removeprefix(CERT_PREFIX)
            for code in by_code
            if code.startswith(CERT_PREFIX)
        ),
        frozenset(
            code.removeprefix(PARAM_PREFIX)
            for code in by_code
            if code.startswith(PARAM_PREFIX)
        ),
        frozenset(info.country for info in infos.values()),
    )


REGISTRY_WATCH = GenerationWatch(
    REGISTRY_GENERATION, recheck_seconds=REGISTRY_RECHECK_SECONDS
)
"""This process's view of the registry generation (raised by every registry
verb, :mod:`services.marketplace.attributes`)."""

_REGISTRIES: BuildOnceCache[int, AttributeRegistry] = immortal(
    BuildOnceCache("marketplace.attribute_registry", REGISTRY_CAPACITY)
)


async def read_registry(generation: int, db: Database) -> AttributeRegistry:
    """The registry as its rows stand now, labelled ``generation`` — three
    reads."""
    return build_registry(
        generation,
        await AttributeBit.objects.using(db).order_by("bit").all(),
        await Region.objects.using(db).order_by("id").all(),
        await RegionGroup.objects.using(db).order_by("id").all(),
    )


async def _registry_at(generation: int, db: Database) -> AttributeRegistry:
    shelf = _REGISTRIES.on(db)
    found = shelf.get(generation)
    if found is not None:
        return found
    return shelf.put(generation, await read_registry(generation, db))


async def attribute_registry(db: Database) -> AttributeRegistry:
    """The registry at the newest generation this thread knows — built once
    per generation, then one pinned shelf lookup."""
    return await _registry_at(await REGISTRY_WATCH.current(db), db)


async def registry_covering(
    codes: Collection[str], db: Database, region_ids: Collection[int] = ()
) -> AttributeRegistry:
    """The registry, read at the committed generation when the one this
    thread knows does not hold every code of ``codes`` and every region of
    ``region_ids`` (one another process registered moments ago). One still
    missing then is the caller's to refuse."""
    registry = await attribute_registry(db)
    if not registry.missing(codes) and registry.holds_regions(region_ids):
        return registry
    return await committed_registry(db)


async def committed_registry(db: Database) -> AttributeRegistry:
    """The registry at the committed generation, read now — for a reader
    that has proved the one its thread holds stale."""
    return await _registry_at(await REGISTRY_WATCH.fresh(db), db)


# ── Masks ────────────────────────────────────────────────────────────────────


def encode_mask(mask: int) -> bytes:
    """A mask as the index and the snapshot store it: its big-endian bytes,
    the fewest that hold it (empty for none)."""
    return mask.to_bytes((mask.bit_length() + 7) // 8, "big")


def decode_mask(stored: bytes) -> int:
    """A stored mask as the int it encodes."""
    return int.from_bytes(stored, "big")


def union_mask(masks: Iterable[int]) -> int:
    """Every bit any of ``masks`` has — what a registry must allocate to
    read them all (:meth:`AttributeRegistry.covers`)."""
    union = 0
    for mask in masks:
        union |= mask
    return union


def lapsed(policy: DeploymentPolicy, at: datetime) -> bool:
    """Whether ``policy``'s verified claims have lapsed to ``self`` at
    ``at``: its ``attested_until`` is not after it."""
    return policy.attested_until is not None and policy.attested_until <= at


def attested_level(policy: DeploymentPolicy, claim: str, at: datetime) -> Attestation:
    """How ``claim`` of ``policy`` is attested at ``at`` (``self`` once the
    verification lapsed, or for a claim no one attested)."""
    if lapsed(policy, at):
        return Attestation.SELF
    raw = policy.attestation.get(claim)
    return Attestation.SELF if raw is None else Attestation(raw)


def policy_codes(
    policy: DeploymentPolicy,
    quantization: Quantization,
    registry: AttributeRegistry,
    at: datetime,
) -> list[str]:
    """Every code a deployment serving in ``quantization`` under ``policy``
    has at ``at`` (the module docstring's families)."""
    codes = [
        DECLARED,
        training_code(policy.training_use),
        moderation_code(policy.moderation),
        jurisdiction_code(policy.operator_jurisdiction),
        quant_code(quantization),
    ]
    at_retention = RETENTION_ORDER.index(policy.prompt_retention)
    codes.extend(retention_code(v) for v in RETENTION_ORDER[at_retention:])
    if quantization is not Quantization.UNKNOWN:
        at_quant = QUANT_ORDER.index(quantization)
        codes.extend(quant_floor_code(v) for v in QUANT_ORDER[at_quant:])
    for region_id in policy.processing_region_ids:
        info = registry.regions.get(region_id)
        if info is None:
            raise AttributeUnknown(f"region {region_id} is not a registered region")
        codes.extend(info.codes())
    codes.extend(cert_code(c) for c in policy.certifications)
    codes.extend(param_code(p) for p in policy.supported_parameters)
    claims = (
        TRAINING_USE,
        PROMPT_RETENTION,
        *(cert_code(c) for c in policy.certifications),
    )
    for claim in claims:
        level = ATTESTATION_ORDER.index(attested_level(policy, claim, at))
        codes.extend(
            attested_code(held, claim) for held in ATTESTATION_ORDER[1 : level + 1]
        )
    return codes


def deployment_mask(
    policy: DeploymentPolicy | None,
    quantization: Quantization,
    registry: AttributeRegistry,
    at: datetime,
) -> int:
    """The attribute mask of a deployment serving in ``quantization`` under
    ``policy`` at ``at`` — 0 for a deployment with no policy in force (it
    promised nothing, so it has no attribute a policy could ask for)."""
    if policy is None:
        return 0
    return registry.mask_of(policy_codes(policy, quantization, registry, at))


@dataclass(frozen=True, slots=True)
class OfferAttributes:
    """What an index row carries about its offer's deployment: its policy,
    region and context limit, the mask it makes when the row is built, and —
    when verified claims lapse later — the instant they do and the mask they
    lapse to."""

    deployment_policy_id: int | None
    region_id: int | None
    attr_mask: int
    context_limit: int | None
    attested_until: datetime | None = None
    lapsed_mask: int = 0


NO_ATTRIBUTES = immortal(OfferAttributes(None, None, 0, None))
"""An offer with no deployment: no region, no policy, no attribute."""


def row_mask(row: OfferIndex, at: datetime) -> int:
    """The attribute mask of index row ``row`` at ``at``: the mask it was
    built with, or — from the instant its verified claims lapse — the mask
    they lapse to. What routing and the matcher judge, so a lapse routes at
    its instant, not when the lapse sweep re-indexes it."""
    until = row.attested_until
    if until is not None and at >= until:
        return decode_mask(row.attr_mask_lapsed)
    return decode_mask(row.attr_mask)


async def deployment_attributes(
    deployment_ids: Collection[int], at: datetime, db: Database, *, latest: bool
) -> dict[int, OfferAttributes]:
    """For each deployment of ``deployment_ids``: its region, its policy, the
    mask it makes at ``at`` and its context limit — two reads and the
    registry.

    ``latest`` — the policy a rebuild writes onto the index: of the
    intervals not ended at ``at``, the one that started last (the promise
    just declared in the rebuild's own transaction, whose start is the
    database's clock, however this host's clock reads beside it). Otherwise
    the interval that contains ``at`` — the index rows of a past instant."""
    if not deployment_ids:
        return {}
    ids = sorted(set(deployment_ids))
    deployments = await Deployment.objects.using(db).filter(id__in=ids).all()
    qs = DeploymentPolicy.objects.using(db).filter(deployment_id__in=ids)
    if latest:
        qs = qs.filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
    else:
        qs = qs.current(at)
    policies: dict[int, DeploymentPolicy] = {}
    for p in await qs.order_by("valid_from", "id").all():
        policies[p.deployment_id] = p
    needed = {
        code
        for p in policies.values()
        for code in (
            jurisdiction_code(p.operator_jurisdiction),
            *(cert_code(c) for c in p.certifications),
            *(param_code(x) for x in p.supported_parameters),
        )
    }
    registry = await registry_covering(
        needed,
        db,
        {r for p in policies.values() for r in p.processing_region_ids},
    )
    found: dict[int, OfferAttributes] = {}
    for deployment in deployments:
        policy = policies.get(deployment.id)
        mask = deployment_mask(policy, deployment.quantization, registry, at)
        until = None if policy is None else policy.attested_until
        if until is None or until <= at:
            # Nothing left to lapse: the mask built at ``at`` holds for good.
            found[deployment.id] = OfferAttributes(
                None if policy is None else policy.id,
                deployment.region_id,
                mask,
                None if policy is None else policy.context_limit,
            )
            continue
        found[deployment.id] = OfferAttributes(
            policy.id,
            deployment.region_id,
            mask,
            policy.context_limit,
            until,
            deployment_mask(policy, deployment.quantization, registry, until),
        )
    return found


for _cls in (RegionInfo, AttributeRegistry, OfferAttributes):
    pin_class(_cls)
