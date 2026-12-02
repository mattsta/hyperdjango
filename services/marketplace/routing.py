"""Customer routing policy: the language, the scopes, combination, compile.

A customer says what may serve its requests — "zero-training providers
only", "no providers in Asia", "EU processing only, SOC 2, fp8 or better,
under $2 per million output tokens, fastest first" — once for the
organization, per client application, per key, or per request. This module
is where such a statement is understood:

**The language** — :class:`ProviderPolicyBody`, a superset of OpenRouter's
``provider`` object (its field names verbatim: ``order``, ``only``,
``ignore``, ``allow_fallbacks``, ``require_parameters``, ``data_collection``,
``zdr``, ``quantizations``, ``sort``, ``max_price`` with ``prompt`` /
``completion`` / ``image`` / ``request``, ``preferred_min_throughput``,
``preferred_max_latency`` as a number or ``{p50, p75, p90, p99}``) plus the
marketplace's own (``min_quantization``, ``regions``, ``jurisdictions``,
``require_certifications``, ``min_attestation``, ``pin``,
``max_context_needed``, ``peers``). :func:`parse_policy` is its one strict
reader: an unknown field, a malformed value, a value past its bound is a 400
naming it — never ignored. :meth:`ProviderPolicyBody.to_json` is its
canonical form (only the fields stated), the form stored and compared;
``parse_policy(body.to_json()) == body``.

**The scopes** — :class:`~services.marketplace.models.RoutingPolicy`, a
frozen interval ledger per ``(org, scope, ref)``: :func:`set_policy` and
:func:`clear_policy` are its only writers (organization permission
``routing.policy.set``). Each write raises ITS ORGANIZATION's routing
generation (``mkt-routing:<org>``, a
:class:`~hyperdjango.generations.KeyedGenerationWatch`); the
per-organization table of policies in force (:func:`policy_table`) is built
once per organization generation and read with no query — one
organization's write re-reads only that organization, in every process.
The app layer folded is the app the request is ATTRIBUTED to
(:mod:`services.marketplace.client_app_attribution`): a key bound to an app
is always that app, so the binding is what enforces an app's policy; a
request from an unbound key or a session names its app itself, and a named
app's policy can only narrow the layers around it (the rule is stated in
:mod:`services.marketplace.routing_api`).

**Combination** — :func:`combine` folds ``[org, app, key, request]``, most
general first. Restrictions only ever narrow: allow sets intersect, deny
and requirement sets unite, restrictive booleans OR, ordered minima take the
max, caps the min (``max_price`` is its own rule: **Bids** below) — and a narrower scope that states a WEAKER value than an
outer one (``zdr: false`` under the organization's ``zdr: true``) is refused
403 by name (``policy_widens``), not silently overridden. Preferences
(``order``, ``sort``, ``pin``, ``allow_fallbacks``) are the narrowest
scope's, unless an outer scope made the field mandatory — then a narrower
scope stating another value is refused 403 by name
(``policy_field_mandatory``). A combination no deployment could meet is a 409
(``policy_unsatisfiable``) before any candidate is read.

**Bids** (SP1-3) are price limits from more sources: ``max_price`` (per
canonical unit of a metric, per request, and ``enforcement``: ``route`` or
``cap``) stated by the organization, an app, a key, the request (its body or
its ``X-Max-Price*`` headers, :mod:`services.marketplace.bids`) and the
organization's spend ceilings (:class:`~services.marketplace.models.
SpendCeiling` — RBAC: per role, per key, per app, each in one currency),
folded as :attr:`LayerScope.CEILING` layers after the stored ones — only the
ceilings of the request's billing currency; a source that binds the principal
in another currency only refuses the request (403 ``bid_above_ceiling:
currency:<source>``, :meth:`OrgPolicies.ceiling_layers`). A stored
``max_price`` names its currency too (``max_price.currency``, required of a
stored one, :func:`set_policy`); :func:`combine` folds the caps per currency
— an amount is compared only with amounts of its own, a stored default in
another currency is not the request's, and a mandatory one binding the
request in another currency only refuses it the same way (403
``bid_above_ceiling: currency:<scope>``). A request's own bid is in its
billing currency (naming another is a 400). Two kinds, each cap (``request``
or a metric code) on its own:

- a **cap** — a stored ``max_price`` its scope made MANDATORY, or a spend
  ceiling: bounds every source after it (the minimum of the caps in force);
  a narrower scope or the request stating more is refused 403 by name
  (``bid_above_ceiling``: ``<cap>:<source holding it>``). A ceiling lowers a
  stored cap and never refuses it (it is the organization's own, set by
  other people for other purposes);
- a **default** — a stored ``max_price`` NOT mandatory: the bid when no
  narrower source states one, which a narrower scope or the request may
  replace, higher or lower (the narrowest statement wins, like a
  preference), still bounded by every cap in force.

The bid in force is the narrowest statement, held under the caps; each cap
in force keeps its source (:attr:`EffectivePolicy.price_sources`), which
explain names beside an offer the cap excluded. ``enforcement`` follows the
same rule: ``cap`` from a mandatory scope or a ceiling stays (a narrower
``route`` is ``policy_widens``); a default's is the narrowest statement's.

**Compile** — :func:`compile_policy` turns an effective policy into a
:class:`CompiledRoutingPolicy`: attribute masks over the registry of
:mod:`services.marketplace.attribute_bits` (``require_all``, ``forbid_any``,
``one_of``) and provider ids — so deciding whether an index row's offer meets
the policy is a few integer operations (:meth:`CompiledRoutingPolicy.
mask_exclusion`, :meth:`~CompiledRoutingPolicy.provider_exclusion`,
:meth:`~CompiledRoutingPolicy.context_exclusion`), the same shape the
provider predicates' ``offer_require`` / ``offer_forbid`` have. The stored
layers compile once per generation key (:func:`routing_policy_for`); a
request's own ``provider`` object compiles once per canonical form (a bounded
cache of its own).

Region semantics are "processing anywhere": a deployment's mask carries the
region, country, continent and group bits of EVERY region it may process in,
so ``regions.deny`` forbids those bits ("no providers in Asia" excludes a
deployment that might process in Tokyo), and ``regions.allow`` forbids the
region bit of every registered region outside the allowed set ("EU
processing only" excludes a deployment that also processes in Virginia) and
the continent bit of every continent no allowed region is on.

A compile only judges masks of the registry it read: bits are allocated in
order and never reused, so an index mask with a bit past the compile's
registry width was built from a newer registry — :func:`routing_policy_for`
is handed the union of the masks it will judge (``covering``) and compiles
against the committed registry when that union is wider than the thread's,
and :meth:`CompiledRoutingPolicy.mask_exclusion` excludes such a mask as
unknown (fails closed) should it ever be judged anyway.

Seams for the candidate pipeline (PA2-4): :func:`routing_policy_for` is the
one call accept makes (the organization, the attributed app, the key, the
request's ``provider`` object, the parameters it uses); stages 1–3 are the
three ``*_exclusion`` methods over an index row's ``attr_mask``,
``provider_id`` and ``context_limit``; :class:`ExclusionReason` is the
bounded reason enum explain reports; ``demote_*``, ``sort``, ``order``,
``allow_fallbacks``, ``max_unit``/``max_request`` and ``peers`` are carried
compiled for the ranking, price and federation stages.

Usage:
    body = parse_policy({"data_collection": "deny", "regions": {"deny": ["asia"]}})
    policy = await set_policy(org_id, PolicyScope.ORG, 0, body, (), by=user, db=db)
    compiled = await routing_policy_for(
        org_id, None, key_id, None, (), db, currency="USD"
    )
    if compiled.mask_exclusion(decode_mask(row.attr_mask)) is None: ...
"""

import enum
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Context, Decimal, InvalidOperation
from fractions import Fraction

from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.canonical import content_digest
from hyperdjango.clock import utc_now
from hyperdjango.currency import UnknownCurrencyError, currency_of
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.generations import KeyedGenerationWatch
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.locks import locked_key
from hyperdjango.metrics_catalog import METRICS
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.types import JSONValue
from hyperdjango.units import UnitError, decimal_of_fraction, unit_of
from services.marketplace.attribute_bits import (
    ATTESTATION_ORDER,
    DECLARED,
    MAX_BITS,
    PROMPT_RETENTION,
    QUANT_ORDER,
    TRAINING_USE,
    AttributeRegistry,
    attested_code,
    attribute_registry,
    cert_code,
    committed_registry,
    continent_code,
    country_code,
    group_code,
    jurisdiction_code,
    param_code,
    quant_code,
    quant_floor_code,
    region_code,
    retention_code,
    training_code,
)
from services.marketplace.market import PRICED_CURRENCIES
from services.marketplace.models import (
    Attestation,
    BidEnforcement,
    CeilingScope,
    ClientApp,
    ClientAppState,
    Continent,
    Deployment,
    KeyAppBinding,
    Offer,
    PolicyScope,
    PromptRetention,
    Provider,
    Quantization,
    RoutingPolicy,
    SpendCeiling,
    TrainingUse,
)

# ── Refusals ─────────────────────────────────────────────────────────────────


class RoutingPolicyRefused(ValueError):
    """A routing policy that cannot be taken as stated. ``errors`` names
    what, in the unified error body's ``errors`` map."""

    def __init__(self, message: str, errors: dict[str, list[str]]) -> None:
        ValueError.__init__(self, message)
        self.errors = errors


class PolicyBodyRefused(RoutingPolicyRefused):
    """A malformed body: an unknown field, a value of the wrong shape or
    past its bound (400, ``errors.policy``)."""


class PolicyCodeUnknown(RoutingPolicyRefused):
    """A code the registry, the catalog or the providers do not hold (400,
    ``errors.unknown_codes``)."""


class PolicyNarrowingRefused(RoutingPolicyRefused):
    """A narrower scope that states a weaker restriction than an outer one
    (``errors.policy_widens``), a bid above a cap an outer source holds
    (``errors.bid_above_ceiling``: each cap as ``<cap>:<source>`` — the
    organization, an app, a key, or a spend ceiling ``ceiling:role:<name>``
    / ``ceiling:key:<id>`` / ``ceiling:app:<id>``) or another value of a
    field an outer scope made mandatory (``errors.policy_field_mandatory``)
    — 403."""


class PolicyUnsatisfiable(RoutingPolicyRefused):
    """A combination no deployment could meet (409,
    ``errors.policy_unsatisfiable``)."""


class PolicyScopeNotFound(LookupError):
    """A key or client application the organization does not have — the 404
    of one that does not exist."""


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, RoutingPolicyRefused) else {}


register_exception_status(PolicyBodyRefused, 400, safe_detail=True, errors=_errors)
register_exception_status(PolicyCodeUnknown, 400, safe_detail=True, errors=_errors)
register_exception_status(PolicyNarrowingRefused, 403, safe_detail=True, errors=_errors)
register_exception_status(PolicyUnsatisfiable, 409, safe_detail=True, errors=_errors)
register_exception_status(PolicyScopeNotFound, 404, safe_detail=True)


def _refuse(field_name: str, message: str) -> PolicyBodyRefused:
    return PolicyBodyRefused(f"{field_name}: {message}", {"policy": [field_name]})


# ── The language ─────────────────────────────────────────────────────────────


class DataCollection(Enum):
    """OpenRouter's ``data_collection``: ``deny`` routes only to deployments
    that never train on what they serve."""

    ALLOW = "allow"
    DENY = "deny"


class SortBy(Enum):
    """What the candidates are ranked by once the policy has filtered them
    (the ranking is PA2-4's)."""

    PRICE = "price"
    THROUGHPUT = "throughput"
    LATENCY = "latency"
    BALANCED = "balanced"


class Partition(Enum):
    """Whether a sort ranks within one model (the only form in v1)."""

    MODEL = "model"


class PinKind(Enum):
    """What a pin names."""

    DEPLOYMENT = "deployment_id"
    OFFER = "offer_id"
    PROVIDER = "provider"


#: The largest id each pinnable table's key holds: a pin naming a larger one
#: names no row of it.
_PIN_ID_MAX: frozendict[PinKind, int] = frozendict(
    {
        PinKind.DEPLOYMENT: row_id_ceiling(Deployment),
        PinKind.OFFER: row_id_ceiling(Offer),
    }
)

MAX_ORDER = 16
MAX_PROVIDERS = 64
MAX_REGION_CODES = 64
MAX_JURISDICTIONS = 64
MAX_CERTIFICATIONS = 16
MAX_PRICED_METRICS = 16
MAX_PEERS = 64
MAX_HOPS = 16
MAX_CONTEXT = 10_000_000
MAX_CODE = 100
MAX_PRICE_DIGITS = 30
MAX_PERCENTILE_VALUE = 1e9
USED_PARAMETERS_MAX = 64

_SLUG = immortal(re.compile(r"[a-z0-9][a-z0-9._/-]{0,99}\Z"))
_CODE = immortal(re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,99}\Z"))
_COUNTRY = immortal(re.compile(r"[A-Z]{2}\Z"))

PERCENTILES: tuple[str, ...] = ("p50", "p75", "p90", "p99")


@dataclass(frozen=True, slots=True)
class PercentileBound:
    """A bound on a latency or throughput percentile (OpenRouter's number is
    the ``p50``)."""

    p50: float | None = None
    p75: float | None = None
    p90: float | None = None
    p99: float | None = None

    def items(self) -> tuple[tuple[str, float], ...]:
        """The stated percentiles, in order."""
        values = (self.p50, self.p75, self.p90, self.p99)
        return tuple(
            (name, value)
            for name, value in zip(PERCENTILES, values, strict=True)
            if value is not None
        )

    def to_json(self) -> dict[str, JSONValue]:
        return dict(self.items())


def _bound(items: Mapping[str, float]) -> PercentileBound:
    return PercentileBound(
        items.get("p50"), items.get("p75"), items.get("p90"), items.get("p99")
    )


@dataclass(frozen=True, slots=True)
class BalancedWeights:
    """The ``balanced`` sort's weights (non-negative, not all zero)."""

    price: float
    latency: float
    throughput: float


@dataclass(frozen=True, slots=True)
class SortSpec:
    """How to rank: by what, within which partition, with which weights (the
    ``balanced`` sort only)."""

    by: SortBy
    partition: Partition = Partition.MODEL
    weights: BalancedWeights | None = None

    def to_json(self) -> JSONValue:
        if self.partition is Partition.MODEL and self.weights is None:
            return self.by.value
        out: dict[str, JSONValue] = {
            "by": self.by.value,
            "partition": self.partition.value,
        }
        if self.weights is not None:
            out["weights"] = {
                "price": self.weights.price,
                "latency": self.weights.latency,
                "throughput": self.weights.throughput,
            }
        return out


@dataclass(frozen=True, slots=True)
class CodeFilter:
    """Codes allowed (``None``: not stated) and denied."""

    allow: tuple[str, ...] | None = None
    deny: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JSONValue]:
        out: dict[str, JSONValue] = {}
        if self.allow is not None:
            out["allow"] = list(self.allow)
        if self.deny:
            out["deny"] = list(self.deny)
        return out


@dataclass(frozen=True, slots=True)
class MaxPrice:
    """The most the customer pays — its bid: per canonical unit of each
    metric (``per_unit``, sorted by metric code) and per request, and what a
    per-request bid does when the usage costs more (``enforcement``,
    ``None``: not stated — ``route``). ``currency`` is the currency its
    amounts are in: a stored routing policy's always names it
    (:func:`set_policy`); ``None`` — a request's own bid, a spend ceiling
    (its row names the currency) — is the request's billing currency. An
    amount is only ever compared with amounts of its own currency
    (:func:`combine`)."""

    per_unit: tuple[tuple[str, Decimal], ...] = ()
    request: Decimal | None = None
    enforcement: BidEnforcement | None = None
    currency: str | None = None

    def to_json(self) -> dict[str, JSONValue]:
        out: dict[str, JSONValue] = {}
        if self.currency is not None:
            out["currency"] = self.currency
        if self.per_unit:
            out["per_metric"] = {code: _decimal_text(v) for code, v in self.per_unit}
        if self.request is not None:
            out["request"] = _decimal_text(self.request)
        if self.enforcement is not None:
            out["enforcement"] = self.enforcement.value
        return out

    def lowered(self, other: MaxPrice) -> MaxPrice:
        """This bid and ``other`` stated together by one caller: each cap the
        lower of the two, ``cap`` enforcement if either says it — two
        statements of one source only ever narrow each other — in one
        currency (two that name different ones are refused by name)."""
        currency = self.currency
        if other.currency is not None:
            if currency is not None and currency != other.currency:
                raise _refuse(
                    "max_price.currency",
                    f"one bid is stated in {currency} and in {other.currency}",
                )
            currency = other.currency
        caps = dict(self.per_unit)
        for code, amount in other.per_unit:
            held = caps.get(code)
            caps[code] = amount if held is None else min(held, amount)
        request = self.request
        if other.request is not None:
            request = other.request if request is None else min(request, other.request)
        enforcement = self.enforcement
        if other.enforcement is not None and enforcement is not BidEnforcement.CAP:
            enforcement = other.enforcement
        return MaxPrice(tuple(sorted(caps.items())), request, enforcement, currency)


@dataclass(frozen=True, slots=True)
class PinSpec:
    """One deployment, one offer or one provider — nothing outside it."""

    kind: PinKind
    ident: int = 0
    provider: str = ""

    def to_json(self) -> dict[str, JSONValue]:
        if self.kind is PinKind.PROVIDER:
            return {"provider": self.provider}
        return {self.kind.value: self.ident}


@dataclass(frozen=True, slots=True)
class PeerFilter:
    """Federation: whether peers may serve, how many hops, which peers."""

    allow: bool | None = None
    max_hops: int | None = None
    only_peers: tuple[str, ...] | None = None

    def to_json(self) -> dict[str, JSONValue]:
        out: dict[str, JSONValue] = {}
        if self.allow is not None:
            out["allow"] = self.allow
        if self.max_hops is not None:
            out["max_hops"] = self.max_hops
        if self.only_peers is not None:
            out["only_peers"] = list(self.only_peers)
        return out


@dataclass(frozen=True, slots=True)
class ProviderPolicyBody:
    """One scope's routing policy, as stated: every field ``None`` (or empty)
    when the scope does not state it. See the module docstring for each
    field's meaning; :func:`parse_policy` builds one."""

    order: tuple[str, ...] | None = None
    only: tuple[str, ...] | None = None
    ignore: tuple[str, ...] | None = None
    allow_fallbacks: bool | None = None
    require_parameters: bool | None = None
    data_collection: DataCollection | None = None
    zdr: bool | None = None
    quantizations: tuple[Quantization, ...] | None = None
    min_quantization: Quantization | None = None
    regions: CodeFilter | None = None
    jurisdictions: CodeFilter | None = None
    require_certifications: tuple[str, ...] | None = None
    min_attestation: Attestation | None = None
    sort: SortSpec | None = None
    max_price: MaxPrice | None = None
    preferred_min_throughput: PercentileBound | None = None
    preferred_max_latency: PercentileBound | None = None
    pin: PinSpec | None = None
    max_context_needed: int | None = None
    peers: PeerFilter | None = None

    def stated(self) -> frozenset[str]:
        """The fields this body states."""
        return frozenset(name for name in POLICY_FIELDS if self.value(name) is not None)

    def value(
        self, name: str
    ) -> (
        tuple[str, ...]
        | tuple[Quantization, ...]
        | bool
        | int
        | DataCollection
        | Quantization
        | Attestation
        | CodeFilter
        | SortSpec
        | MaxPrice
        | PercentileBound
        | PinSpec
        | PeerFilter
        | None
    ):
        """The value of field ``name`` (one of :data:`POLICY_FIELDS`)."""
        match name:
            case "order":
                return self.order
            case "only":
                return self.only
            case "ignore":
                return self.ignore
            case "allow_fallbacks":
                return self.allow_fallbacks
            case "require_parameters":
                return self.require_parameters
            case "data_collection":
                return self.data_collection
            case "zdr":
                return self.zdr
            case "quantizations":
                return self.quantizations
            case "min_quantization":
                return self.min_quantization
            case "regions":
                return self.regions
            case "jurisdictions":
                return self.jurisdictions
            case "require_certifications":
                return self.require_certifications
            case "min_attestation":
                return self.min_attestation
            case "sort":
                return self.sort
            case "max_price":
                return self.max_price
            case "preferred_min_throughput":
                return self.preferred_min_throughput
            case "preferred_max_latency":
                return self.preferred_max_latency
            case "pin":
                return self.pin
            case "max_context_needed":
                return self.max_context_needed
            case "peers":
                return self.peers
        raise KeyError(name)

    def to_json(self) -> dict[str, JSONValue]:
        """The canonical form: the stated fields only, sets sorted, prices
        as exact decimal strings per canonical unit."""
        out: dict[str, JSONValue] = {}
        for name in POLICY_FIELDS:
            value = self.value(name)
            if value is None:
                continue
            match value:
                case bool() | int():
                    out[name] = value
                case DataCollection() | Quantization() | Attestation():
                    out[name] = value.value
                case tuple():
                    out[name] = [
                        v.value if isinstance(v, Quantization) else v for v in value
                    ]
                case (
                    CodeFilter()
                    | MaxPrice()
                    | PercentileBound()
                    | PinSpec()
                    | PeerFilter()
                ):
                    out[name] = value.to_json()
                case SortSpec():
                    out[name] = value.to_json()
        return out


POLICY_FIELDS: tuple[str, ...] = (
    "order",
    "only",
    "ignore",
    "allow_fallbacks",
    "require_parameters",
    "data_collection",
    "zdr",
    "quantizations",
    "min_quantization",
    "regions",
    "jurisdictions",
    "require_certifications",
    "min_attestation",
    "sort",
    "max_price",
    "preferred_min_throughput",
    "preferred_max_latency",
    "pin",
    "max_context_needed",
    "peers",
)
"""Every field of the language, in canonical order."""

PREFERENCE_FIELDS: frozenset[str] = frozenset(
    {"order", "sort", "pin", "allow_fallbacks"}
)
"""The fields the narrowest scope stating them decides — unless an outer
scope made them mandatory."""

OPENROUTER_PRICES: Mapping[str, tuple[str, str]] = frozendict(
    immortal(
        {
            "prompt": ("tokens_in", "M_tokens"),
            "completion": ("tokens_out", "M_tokens"),
            "image": ("images_in", ""),
        }
    )
)
"""OpenRouter's ``max_price`` keys: the catalog metric each prices and the
unit its number is per (OpenRouter prices tokens per million); ``request``
is the per-request cap in both spellings."""


# ── Reading a body ───────────────────────────────────────────────────────────


def _decimal_text(value: Decimal) -> str:
    """The canonical text of a price: its value without trailing zeros, in
    plain notation — exactly. ``normalize()`` alone rounds to the default
    context's 28 digits, so a longer amount was stored as another one."""
    exact = Context(prec=max(1, len(value.as_tuple().digits)))
    return format(value.normalize(exact), "f")


def _decimal(name: str, raw: JSONValue) -> Decimal:
    """A non-negative finite price from a JSON number or decimal string."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise _refuse(name, "a price is a number or a decimal string")
    try:
        value = Decimal(repr(raw)) if isinstance(raw, float) else Decimal(raw)
    except InvalidOperation:
        raise _refuse(name, f"{raw!r} is not a decimal number") from None
    if not value.is_finite() or value < 0:
        raise _refuse(name, "a price is finite and not negative")
    if len(value.normalize().as_tuple().digits) > MAX_PRICE_DIGITS:
        raise _refuse(name, f"a price has at most {MAX_PRICE_DIGITS} digits")
    return value


def _bool(name: str, raw: JSONValue) -> bool:
    if not isinstance(raw, bool):
        raise _refuse(name, "true or false")
    return raw


def _int(name: str, raw: JSONValue, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise _refuse(name, f"a whole number from {low} to {high}")
    return raw


def _strings(
    name: str, raw: JSONValue, cap: int, pattern: re.Pattern[str]
) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) > cap:
        raise _refuse(name, f"a list of at most {cap} codes")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not pattern.match(item):
            raise _refuse(name, f"{str(item)[:MAX_CODE]!r} is not a code")
        if item in out:
            raise _refuse(name, f"{item!r} is listed twice")
        out.append(item)
    return tuple(out)


def _enum[E: "enum.Enum"](name: str, kind: type[E], raw: JSONValue) -> E:
    if not isinstance(raw, str):
        raise _refuse(name, "one of " + ", ".join(str(m.value) for m in kind))
    try:
        return kind(raw)
    except ValueError:
        raise _refuse(name, "one of " + ", ".join(str(m.value) for m in kind)) from None


def _object(name: str, raw: JSONValue, keys: Collection[str]) -> dict[str, JSONValue]:
    if not isinstance(raw, dict):
        raise _refuse(name, "an object")
    unknown = sorted(set(raw) - set(keys))
    if unknown:
        raise _refuse(name, "unknown field(s) " + ", ".join(unknown))
    return raw


def _percentiles(name: str, raw: JSONValue) -> PercentileBound:
    """A number (the p50) or ``{p50, p75, p90, p99}`` — each positive and
    finite, at least one stated."""
    items: dict[str, float] = {}
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        items["p50"] = float(raw)
    else:
        for key, value in _object(name, raw, PERCENTILES).items():
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _refuse(f"{name}.{key}", "a number")
            items[key] = float(value)
    if not items:
        raise _refuse(name, "states at least one percentile")
    for key, value in items.items():
        if not math.isfinite(value) or not 0 < value <= MAX_PERCENTILE_VALUE:
            raise _refuse(f"{name}.{key}", "a positive finite number")
    return _bound(items)


def per_unit_price(name: str, code: str, amount: Decimal, unit: str) -> Decimal:
    """``amount`` per ``unit`` of metric ``code`` as an amount per canonical
    unit, exactly."""
    adapter = METRICS.get(code)
    if adapter is None:
        raise PolicyCodeUnknown(
            f"{name}: {code!r} is not a metric of the catalog",
            {"unknown_codes": [code]},
        )
    if not unit:
        return amount
    try:
        found = unit_of(unit)
    except UnitError:
        raise _refuse(name, f"{unit!r} is not a registered unit") from None
    if found.dimension != adapter.dimension:
        raise _refuse(name, f"{unit!r} does not measure {code}")
    try:
        return decimal_of_fraction(Fraction(amount) / Fraction(found.factor), name)
    except UnitError as exc:
        raise _refuse(name, str(exc)) from None


def price_currency(name: str, raw: JSONValue) -> str:
    """``raw`` as the currency a price is in: an ISO 4217 code the currency
    authority (:func:`~hyperdjango.currency.currency_of`) knows, and one the
    marketplace prices in — refused by name otherwise."""
    if not isinstance(raw, str):
        raise _refuse(name, "a currency code")
    try:
        code = currency_of(raw).code
    except UnknownCurrencyError as exc:
        raise _refuse(name, str(exc)) from None
    if code not in PRICED_CURRENCIES:
        raise _refuse(
            name,
            f"{code} is not a currency this marketplace prices in "
            f"({', '.join(sorted(PRICED_CURRENCIES))})",
        )
    return code


def parse_max_price(raw: JSONValue) -> MaxPrice:
    """A ``max_price`` object read strictly: OpenRouter's ``prompt`` /
    ``completion`` / ``image`` (per million tokens, per image), ``per_metric``
    (metric code → a price per canonical unit, or ``{amount, unit}`` in any
    registered unit of the metric's dimension — converted exactly, U1),
    ``request``, ``enforcement`` (``route`` or ``cap``) and ``currency``
    (:func:`price_currency`; a stored policy's states it, :func:`set_policy`).
    Every price non-negative and finite; at least one price or enforcement
    stated."""
    keys = ("per_metric", "request", "enforcement", "currency", *OPENROUTER_PRICES)
    body = _object("max_price", raw, keys)
    per_unit: dict[str, Decimal] = {}
    for alias, (code, unit) in OPENROUTER_PRICES.items():
        if alias in body:
            per_unit[code] = per_unit_price(
                f"max_price.{alias}",
                code,
                _decimal(f"max_price.{alias}", body[alias]),
                unit,
            )
    if "per_metric" in body:
        stated = body["per_metric"]
        if not isinstance(stated, dict) or len(stated) > MAX_PRICED_METRICS:
            raise _refuse(
                "max_price.per_metric", f"an object of at most {MAX_PRICED_METRICS}"
            )
        for code, value in stated.items():
            label = f"max_price.per_metric.{code}"
            if isinstance(value, dict):
                entry = _object(label, value, ("amount", "unit"))
                unit = entry.get("unit", "")
                if not isinstance(unit, str):
                    raise _refuse(label, "unit is a unit code")
                amount = per_unit_price(
                    label, code, _decimal(label, entry.get("amount")), unit
                )
            else:
                amount = per_unit_price(label, code, _decimal(label, value), "")
            if code in per_unit and per_unit[code] != amount:
                raise _refuse(label, "stated twice with different amounts")
            per_unit[code] = amount
    request = (
        _decimal("max_price.request", body["request"]) if "request" in body else None
    )
    enforcement = (
        _enum("max_price.enforcement", BidEnforcement, body["enforcement"])
        if "enforcement" in body
        else None
    )
    currency = (
        price_currency("max_price.currency", body["currency"])
        if "currency" in body
        else None
    )
    if not per_unit and request is None and enforcement is None:
        raise _refuse("max_price", "states at least one price")
    return MaxPrice(tuple(sorted(per_unit.items())), request, enforcement, currency)


def _sort(raw: JSONValue) -> SortSpec:
    if isinstance(raw, str):
        return SortSpec(_enum("sort", SortBy, raw))
    body = _object("sort", raw, ("by", "partition", "weights"))
    by = _enum("sort.by", SortBy, body.get("by"))
    partition = (
        _enum("sort.partition", Partition, body["partition"])
        if "partition" in body
        else Partition.MODEL
    )
    weights: BalancedWeights | None = None
    if "weights" in body:
        if by is not SortBy.BALANCED:
            raise _refuse("sort.weights", "only the balanced sort has weights")
        stated = _object(
            "sort.weights", body["weights"], ("price", "latency", "throughput")
        )
        values: dict[str, float] = {}
        for key in ("price", "latency", "throughput"):
            value = stated.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _refuse(f"sort.weights.{key}", "a number")
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise _refuse(f"sort.weights.{key}", "a number from 0 to 1")
            values[key] = float(value)
        if not any(values.values()):
            raise _refuse("sort.weights", "at least one weight above zero")
        weights = BalancedWeights(
            values["price"], values["latency"], values["throughput"]
        )
    return SortSpec(by, partition, weights)


def _filter(
    name: str, raw: JSONValue, cap: int, pattern: re.Pattern[str]
) -> CodeFilter:
    body = _object(name, raw, ("allow", "deny"))
    allow = (
        tuple(sorted(_strings(f"{name}.allow", body["allow"], cap, pattern)))
        if body.get("allow") is not None
        else None
    )
    if allow is not None and not allow:
        raise _refuse(f"{name}.allow", "names at least one code")
    deny = (
        tuple(sorted(_strings(f"{name}.deny", body["deny"], cap, pattern)))
        if body.get("deny") is not None
        else ()
    )
    if allow is None and not deny:
        raise _refuse(name, "states allow or deny")
    return CodeFilter(allow, deny)


def _pin(raw: JSONValue) -> PinSpec:
    body = _object("pin", raw, ("deployment_id", "offer_id", "provider"))
    if len(body) != 1:
        raise _refuse("pin", "names one of deployment_id, offer_id, provider")
    (key, value) = next(iter(body.items()))
    if key == "provider":
        if not isinstance(value, str) or not _SLUG.match(value):
            raise _refuse("pin.provider", "a provider slug")
        return PinSpec(PinKind.PROVIDER, provider=value)
    kind = PinKind(key)
    return PinSpec(kind, ident=_int(f"pin.{key}", value, 1, _PIN_ID_MAX[kind]))


def _peers(raw: JSONValue) -> PeerFilter:
    body = _object("peers", raw, ("allow", "max_hops", "only_peers"))
    return PeerFilter(
        _bool("peers.allow", body["allow"]) if "allow" in body else None,
        _int("peers.max_hops", body["max_hops"], 0, MAX_HOPS)
        if "max_hops" in body
        else None,
        tuple(
            sorted(_strings("peers.only_peers", body["only_peers"], MAX_PEERS, _SLUG))
        )
        if "only_peers" in body
        else None,
    )


def parse_policy(raw: JSONValue) -> ProviderPolicyBody:
    """A routing policy body, read strictly: every field one of
    :data:`POLICY_FIELDS` (OpenRouter's names included), every value of its
    shape and within its bound, or a 400 naming the field
    (:class:`PolicyBodyRefused`). ``null`` for a field is the field not
    stated."""
    if not isinstance(raw, dict):
        raise _refuse("provider", "a routing policy is an object")
    unknown = sorted(set(raw) - set(POLICY_FIELDS))
    if unknown:
        raise PolicyBodyRefused(
            "not fields of a routing policy: " + ", ".join(unknown),
            {"policy": unknown},
        )
    body = {name: value for name, value in raw.items() if value is not None}
    quantizations = (
        tuple(
            sorted(
                {
                    _enum("quantizations", Quantization, v)
                    for v in _list("quantizations", body["quantizations"], 9)
                },
                key=lambda q: q.value,
            )
        )
        if "quantizations" in body
        else None
    )
    if quantizations is not None and not quantizations:
        raise _refuse("quantizations", "names at least one quantization")
    min_quantization = (
        _enum("min_quantization", Quantization, body["min_quantization"])
        if "min_quantization" in body
        else None
    )
    if min_quantization is Quantization.UNKNOWN:
        raise _refuse("min_quantization", "unknown is not a fidelity to require")
    only = (
        tuple(sorted(_strings("only", body["only"], MAX_PROVIDERS, _SLUG)))
        if "only" in body
        else None
    )
    if only is not None and not only:
        raise _refuse("only", "names at least one provider")
    certs = (
        tuple(
            sorted(
                _strings(
                    "require_certifications",
                    body["require_certifications"],
                    MAX_CERTIFICATIONS,
                    _CODE,
                )
            )
        )
        if "require_certifications" in body
        else None
    )
    return ProviderPolicyBody(
        order=_strings("order", body["order"], MAX_ORDER, _SLUG)
        if "order" in body
        else None,
        only=only,
        ignore=tuple(sorted(_strings("ignore", body["ignore"], MAX_PROVIDERS, _SLUG)))
        if "ignore" in body
        else None,
        allow_fallbacks=_bool("allow_fallbacks", body["allow_fallbacks"])
        if "allow_fallbacks" in body
        else None,
        require_parameters=_bool("require_parameters", body["require_parameters"])
        if "require_parameters" in body
        else None,
        data_collection=_enum(
            "data_collection", DataCollection, body["data_collection"]
        )
        if "data_collection" in body
        else None,
        zdr=_bool("zdr", body["zdr"]) if "zdr" in body else None,
        quantizations=quantizations,
        min_quantization=min_quantization,
        regions=_filter("regions", body["regions"], MAX_REGION_CODES, _CODE)
        if "regions" in body
        else None,
        jurisdictions=_filter(
            "jurisdictions", body["jurisdictions"], MAX_JURISDICTIONS, _COUNTRY
        )
        if "jurisdictions" in body
        else None,
        require_certifications=certs,
        min_attestation=_enum("min_attestation", Attestation, body["min_attestation"])
        if "min_attestation" in body
        else None,
        sort=_sort(body["sort"]) if "sort" in body else None,
        max_price=parse_max_price(body["max_price"]) if "max_price" in body else None,
        preferred_min_throughput=_percentiles(
            "preferred_min_throughput", body["preferred_min_throughput"]
        )
        if "preferred_min_throughput" in body
        else None,
        preferred_max_latency=_percentiles(
            "preferred_max_latency", body["preferred_max_latency"]
        )
        if "preferred_max_latency" in body
        else None,
        pin=_pin(body["pin"]) if "pin" in body else None,
        max_context_needed=_int(
            "max_context_needed", body["max_context_needed"], 1, MAX_CONTEXT
        )
        if "max_context_needed" in body
        else None,
        peers=_peers(body["peers"]) if "peers" in body else None,
    )


def _list(name: str, raw: JSONValue, cap: int) -> list[JSONValue]:
    if not isinstance(raw, list) or len(raw) > cap:
        raise _refuse(name, f"a list of at most {cap}")
    return raw


# ── Combination ──────────────────────────────────────────────────────────────


class LayerScope(Enum):
    """Where a layer of the fold comes from, most general first — and the
    organization's spend ceilings (RBAC), folded after its stored policies
    and before the request: a ceiling is a cap from one more source, which
    lowers what the stored layers state without refusing them (they are the
    organization's own, set by other people for other purposes) and which
    the request may never exceed."""

    ORG = "org"
    APP = "app"
    KEY = "key"
    CEILING = "ceiling"
    REQUEST = "request"


@dataclass(frozen=True, slots=True)
class PolicyLayer:
    """One scope's stated policy and the fields it made mandatory.
    ``label`` names the source more narrowly than its scope where there are
    several of one scope (a spend ceiling: ``ceiling:role:buyer``)."""

    scope: LayerScope
    body: ProviderPolicyBody
    mandatory: frozenset[str] = frozenset()
    label: str = ""

    @property
    def source(self) -> str:
        """The name a price cap this layer holds is attributed to."""
        return self.label or self.scope.value


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """What the layers amount to together (:func:`combine`).

    ``region_allow`` keeps each stating layer's allow list apart — codes of
    different kinds (a continent, a country, a group) are intersected as the
    REGIONS they name, which only the registry knows (at compile)."""

    order: tuple[str, ...] | None = None
    only: frozenset[str] | None = None
    ignore: frozenset[str] = frozenset()
    allow_fallbacks: bool = True
    require_parameters: bool = False
    data_collection_deny: bool = False
    zdr: bool = False
    quantizations: frozenset[Quantization] | None = None
    min_quantization: Quantization | None = None
    region_allow: tuple[tuple[str, ...], ...] = ()
    region_deny: frozenset[str] = frozenset()
    jurisdiction_allow: frozenset[str] | None = None
    jurisdiction_deny: frozenset[str] = frozenset()
    certifications: frozenset[str] = frozenset()
    min_attestation: Attestation = Attestation.SELF
    sort: SortSpec | None = None
    max_unit: tuple[tuple[str, Decimal], ...] = ()
    max_request: Decimal | None = None
    bid_cap: bool = False
    """Whether the per-request bid is enforced by capping the charge
    (``max_price.enforcement = cap``) rather than by routing alone."""
    price_currency: str | None = None
    """The currency ``max_unit`` / ``max_request`` are in — the request's
    billing currency (``None``: a fold of stored layers alone, which states
    no bid in any one currency)."""
    min_throughput: PercentileBound | None = None
    max_latency: PercentileBound | None = None
    pin: PinSpec | None = None
    max_context_needed: int | None = None
    peers_allow: bool = True
    peers_max_hops: int | None = None
    peers_only: frozenset[str] | None = None
    sources: tuple[tuple[str, str], ...] = ()
    """Field → the scope that last decided or narrowed it."""
    price_sources: tuple[tuple[str, str], ...] = ()
    """Each price cap in force (``request`` or a metric code) → the source
    holding it (:attr:`PolicyLayer.source` — a spend ceiling by name), sorted:
    what explain names for an offer the cap excluded."""

    @property
    def constrains_attributes(self) -> bool:
        """Whether the policy asks anything of a deployment's promise — a
        deployment that promised nothing then never passes it."""
        return bool(
            self.zdr
            or self.data_collection_deny
            or self.quantizations is not None
            or self.min_quantization is not None
            or self.region_allow
            or self.region_deny
            or self.jurisdiction_allow is not None
            or self.jurisdiction_deny
            or self.certifications
            or self.min_attestation is not Attestation.SELF
        )

    def to_json(self) -> dict[str, JSONValue]:
        """The effective policy as explain reports it, with its sources."""
        out: dict[str, JSONValue] = {
            "allow_fallbacks": self.allow_fallbacks,
            "require_parameters": self.require_parameters,
            "data_collection": "deny" if self.data_collection_deny else "allow",
            "zdr": self.zdr,
            "min_attestation": self.min_attestation.value,
            "ignore": sorted(self.ignore),
            "regions": {
                "allow": [list(g) for g in self.region_allow],
                "deny": sorted(self.region_deny),
            },
            "jurisdictions": {
                "allow": None
                if self.jurisdiction_allow is None
                else sorted(self.jurisdiction_allow),
                "deny": sorted(self.jurisdiction_deny),
            },
            "require_certifications": sorted(self.certifications),
            "peers": {
                "allow": self.peers_allow,
                "max_hops": self.peers_max_hops,
                "only_peers": None
                if self.peers_only is None
                else sorted(self.peers_only),
            },
            "sources": dict(self.sources),
        }
        if self.order is not None:
            out["order"] = list(self.order)
        if self.only is not None:
            out["only"] = sorted(self.only)
        if self.quantizations is not None:
            out["quantizations"] = sorted(q.value for q in self.quantizations)
        if self.min_quantization is not None:
            out["min_quantization"] = self.min_quantization.value
        if self.sort is not None:
            out["sort"] = self.sort.to_json()
        if self.max_unit or self.max_request is not None or self.bid_cap:
            out["max_price"] = MaxPrice(
                self.max_unit,
                self.max_request,
                BidEnforcement.CAP if self.bid_cap else None,
                self.price_currency,
            ).to_json()
            out["price_sources"] = dict(self.price_sources)
        if self.min_throughput is not None:
            out["preferred_min_throughput"] = self.min_throughput.to_json()
        if self.max_latency is not None:
            out["preferred_max_latency"] = self.max_latency.to_json()
        if self.pin is not None:
            out["pin"] = self.pin.to_json()
        if self.max_context_needed is not None:
            out["max_context_needed"] = self.max_context_needed
        return out


def _quant_rank(q: Quantization) -> int:
    """Fidelity rank, 0 the highest."""
    return QUANT_ORDER.index(q)


def _attestation_rank(a: Attestation) -> int:
    return ATTESTATION_ORDER.index(a)


@dataclass(slots=True)
class _Fold:
    """The running fold of :func:`combine` — private, one per call."""

    order: tuple[str, ...] | None = None
    only: frozenset[str] | None = None
    ignore: set[str] = field(default_factory=set)
    allow_fallbacks: bool | None = None
    require_parameters: bool = False
    data_collection_deny: bool = False
    zdr: bool = False
    quantizations: frozenset[Quantization] | None = None
    min_quantization: Quantization | None = None
    region_allow: list[tuple[str, ...]] = field(default_factory=list)
    region_deny: set[str] = field(default_factory=set)
    jurisdiction_allow: frozenset[str] | None = None
    jurisdiction_deny: set[str] = field(default_factory=set)
    certifications: set[str] = field(default_factory=set)
    min_attestation: Attestation = Attestation.SELF
    sort: SortSpec | None = None
    currency: str | None = None
    """The request's billing currency (``None``: stored layers alone)."""
    caps: dict[tuple[str, str], tuple[Decimal, str]] = field(default_factory=dict)
    """Each price cap (currency, ``request`` or a metric code) held by a
    mandatory ``max_price`` or a spend ceiling → (the lowest amount, its
    source)."""
    bids: dict[tuple[str, str], tuple[Decimal, str]] = field(default_factory=dict)
    """Each price (currency, cap) the narrowest source stating it bids →
    (amount, source)."""
    enforced_cap: set[str] = field(default_factory=set)
    """The currencies ``cap`` enforcement is stated in by a mandatory scope
    or a ceiling."""
    enforcement: dict[str, BidEnforcement] = field(default_factory=dict)
    """Per currency, the narrowest non-ceiling statement of ``enforcement``."""
    unpriced: set[str] = field(default_factory=set)
    """The binding sources whose caps name a currency other than the
    request's — the request is refused naming them (never unbounded)."""
    foreign_bid: str | None = None
    """The currency a request's own bid names when it is not the one the
    request is billed in."""
    above: set[str] = field(default_factory=set)
    min_throughput: dict[str, float] = field(default_factory=dict)
    max_latency: dict[str, float] = field(default_factory=dict)
    pin: PinSpec | None = None
    max_context_needed: int | None = None
    peers_allow: bool | None = None
    peers_max_hops: int | None = None
    peers_only: frozenset[str] | None = None
    sources: dict[str, str] = field(default_factory=dict)
    mandatory: dict[str, str] = field(default_factory=dict)
    widened: set[str] = field(default_factory=set)
    forced: set[str] = field(default_factory=set)
    empty: set[str] = field(default_factory=set)

    def decided(self, name: str, scope: LayerScope) -> None:
        self.sources[name] = scope.value

    def preference(
        self,
        name: str,
        held: SortSpec | PinSpec | tuple[str, ...] | bool | None,
        stated: SortSpec | PinSpec | tuple[str, ...] | bool,
        scope: LayerScope,
    ) -> bool:
        """Whether ``stated`` may replace ``held``: not when an outer scope
        made the field mandatory and the value differs (recorded)."""
        if name in self.mandatory and held is not None and held != stated:
            self.forced.add(name)
            return False
        self.decided(name, scope)
        return True

    def restrict_bool(self, name: str, held: bool, stated: bool) -> bool:
        """A restrictive flag: once true it stays true; a narrower false is a
        widening (recorded)."""
        if held and not stated:
            self.widened.add(name)
        return held or stated

    def cap(
        self,
        name: str,
        held: Decimal | float | int | None,
        stated: Decimal | float | int,
    ) -> bool:
        """Whether ``stated`` (an upper bound) is no looser than ``held``."""
        if held is not None and stated > held:
            self.widened.add(name)
            return False
        return True

    def floor(
        self,
        name: str,
        held: Decimal | float | int | None,
        stated: Decimal | float | int,
    ) -> bool:
        """Whether ``stated`` (a lower bound) is no looser than ``held``."""
        if held is not None and stated < held:
            self.widened.add(name)
            return False
        return True

    def price(
        self,
        currency: str,
        name: str,
        stated: Decimal,
        layer: PolicyLayer,
        binds: bool,
    ) -> None:
        """One source's bid on cap ``name`` (``request`` or a metric code)
        in ``currency``. Above the cap in force in that currency: refused
        (recorded with the source holding it) — unless ``layer`` is a spend
        ceiling, which only ever lowers. Otherwise it is the bid (the
        narrowest statement wins), and, when it ``binds`` (a mandatory
        ``max_price`` or a ceiling), a cap on every source after it."""
        slot = (currency, name)
        held = self.caps.get(slot)
        ceiling = layer.scope is LayerScope.CEILING
        if held is not None and stated > held[0]:
            if not ceiling:
                self.above.add(f"{name}:{held[1]}")
            return
        if binds and (held is None or stated < held[0]):
            self.caps[slot] = (stated, layer.source)
        if not ceiling:
            self.bids[slot] = (stated, layer.source)

    def bid(self, price: MaxPrice, layer: PolicyLayer) -> bool:
        """One source's ``max_price`` folded in, cap by cap (:meth:`price`),
        among the amounts of its currency; ``cap`` enforcement from a
        binding source stays (a narrower ``route`` under it widens it —
        refused, except from a ceiling, which never refuses).

        Folding for a request billed in another currency than the price
        names: a binding source is recorded (the request is refused naming
        it — an amount is never read in another currency, and a cap is
        never lifted by asking in one it does not name), the request's own
        bid is recorded (refused: a bid in a currency it is not billed in),
        a stored default is not this request's (not folded — ``False``)."""
        ceiling = layer.scope is LayerScope.CEILING
        binds = ceiling or "max_price" in layer.mandatory
        currency = price.currency or self.currency or ""
        if self.currency is not None and currency != self.currency:
            if layer.scope is LayerScope.REQUEST:
                self.foreign_bid = currency
            elif binds:
                self.unpriced.add(layer.source)
            return False
        for code, amount in price.per_unit:
            self.price(currency, code, amount, layer, binds)
        if price.request is not None:
            self.price(currency, "request", price.request, layer, binds)
        if price.enforcement is not None:
            capped = price.enforcement is BidEnforcement.CAP
            if currency in self.enforced_cap and not capped:
                if not ceiling:
                    self.widened.add("max_price.enforcement")
                return True
            if binds and capped:
                self.enforced_cap.add(currency)
            if not ceiling:
                self.enforcement[currency] = price.enforcement
        return True

    def price_limits(self) -> tuple[dict[str, Decimal], dict[str, str]]:
        """Each price limit in force in the request's currency — the bid
        held under the caps — and the source holding it (at an equal
        amount, the cap's). A fold with no request currency (stored layers
        alone) reads only the amounts that name no currency."""
        currency = self.currency or ""
        limits: dict[str, Decimal] = {}
        sources: dict[str, str] = {}
        for (in_currency, name), bid in self.bids.items():
            if in_currency == currency:
                limits[name], sources[name] = bid
        for (in_currency, name), cap in self.caps.items():
            if in_currency == currency and (
                name not in limits or cap[0] <= limits[name]
            ):
                limits[name], sources[name] = cap
        return limits, sources

    def layer(self, layer: PolicyLayer) -> None:
        b = layer.body
        s = layer.scope
        if b.order is not None and self.preference("order", self.order, b.order, s):
            self.order = b.order
        if b.sort is not None and self.preference("sort", self.sort, b.sort, s):
            self.sort = b.sort
        if b.pin is not None and self.preference("pin", self.pin, b.pin, s):
            self.pin = b.pin
        if b.allow_fallbacks is not None and self.preference(
            "allow_fallbacks", self.allow_fallbacks, b.allow_fallbacks, s
        ):
            self.allow_fallbacks = b.allow_fallbacks
        if b.only is not None:
            stated = frozenset(b.only)
            self.only = stated if self.only is None else self.only & stated
            self.decided("only", s)
        if b.ignore:
            self.ignore |= set(b.ignore)
            self.decided("ignore", s)
        if b.require_parameters is not None:
            self.require_parameters = self.restrict_bool(
                "require_parameters", self.require_parameters, b.require_parameters
            )
            self.decided("require_parameters", s)
        if b.data_collection is not None:
            self.data_collection_deny = self.restrict_bool(
                "data_collection",
                self.data_collection_deny,
                b.data_collection is DataCollection.DENY,
            )
            self.decided("data_collection", s)
        if b.zdr is not None:
            self.zdr = self.restrict_bool("zdr", self.zdr, b.zdr)
            self.decided("zdr", s)
        if b.quantizations is not None:
            stated_q = frozenset(b.quantizations)
            self.quantizations = (
                stated_q
                if self.quantizations is None
                else self.quantizations & stated_q
            )
            self.decided("quantizations", s)
        if b.min_quantization is not None:
            held_rank = (
                None
                if self.min_quantization is None
                else _quant_rank(self.min_quantization)
            )
            if self.cap("min_quantization", held_rank, _quant_rank(b.min_quantization)):
                self.min_quantization = b.min_quantization
                self.decided("min_quantization", s)
        if b.regions is not None:
            if b.regions.allow is not None:
                self.region_allow.append(b.regions.allow)
            self.region_deny |= set(b.regions.deny)
            self.decided("regions", s)
        if b.jurisdictions is not None:
            if b.jurisdictions.allow is not None:
                stated_j = frozenset(b.jurisdictions.allow)
                self.jurisdiction_allow = (
                    stated_j
                    if self.jurisdiction_allow is None
                    else self.jurisdiction_allow & stated_j
                )
            self.jurisdiction_deny |= set(b.jurisdictions.deny)
            self.decided("jurisdictions", s)
        if b.require_certifications is not None:
            self.certifications |= set(b.require_certifications)
            self.decided("require_certifications", s)
        if b.min_attestation is not None:
            if self.floor(
                "min_attestation",
                _attestation_rank(self.min_attestation),
                _attestation_rank(b.min_attestation),
            ):
                self.min_attestation = b.min_attestation
                self.decided("min_attestation", s)
        if b.max_price is not None and self.bid(b.max_price, layer):
            self.decided("max_price", s)
        if b.preferred_min_throughput is not None:
            for key, value in b.preferred_min_throughput.items():
                if self.floor(
                    "preferred_min_throughput", self.min_throughput.get(key), value
                ):
                    self.min_throughput[key] = value
            self.decided("preferred_min_throughput", s)
        if b.preferred_max_latency is not None:
            for key, value in b.preferred_max_latency.items():
                if self.cap("preferred_max_latency", self.max_latency.get(key), value):
                    self.max_latency[key] = value
            self.decided("preferred_max_latency", s)
        if b.max_context_needed is not None:
            held_context = self.max_context_needed
            self.max_context_needed = (
                b.max_context_needed
                if held_context is None
                else max(held_context, b.max_context_needed)
            )
            self.decided("max_context_needed", s)
        if b.peers is not None:
            if b.peers.allow is not None:
                held_allow = True if self.peers_allow is None else self.peers_allow
                if not held_allow and b.peers.allow:
                    self.widened.add("peers")
                else:
                    self.peers_allow = b.peers.allow
            if b.peers.max_hops is not None and self.cap(
                "peers", self.peers_max_hops, b.peers.max_hops
            ):
                self.peers_max_hops = b.peers.max_hops
            if b.peers.only_peers is not None:
                stated_p = frozenset(b.peers.only_peers)
                self.peers_only = (
                    stated_p if self.peers_only is None else self.peers_only & stated_p
                )
            self.decided("peers", s)
        # A scope's mandatory fields bind the scopes AFTER it.
        for name in layer.mandatory:
            self.mandatory.setdefault(name, s.value)

    def unsatisfiable(self) -> list[str]:
        """The fields whose combination no deployment could meet — decided
        without the registry (regions are the compiler's)."""
        found: list[str] = []
        if self.only is not None and not self.only - self.ignore:
            found.append("only")
        if self.quantizations is not None:
            allowed = self.quantizations
            if self.min_quantization is not None:
                floor = _quant_rank(self.min_quantization)
                allowed = frozenset(
                    q
                    for q in allowed
                    if q is not Quantization.UNKNOWN and _quant_rank(q) <= floor
                )
            if not allowed:
                found.append("quantizations")
        if self.jurisdiction_allow is not None and not (
            self.jurisdiction_allow - self.jurisdiction_deny
        ):
            found.append("jurisdictions")
        if self.pin is not None and self.pin.kind is PinKind.PROVIDER:
            if self.pin.provider in self.ignore or (
                self.only is not None and self.pin.provider not in self.only
            ):
                found.append("pin")
        if self.peers_only is not None and not self.peers_only:
            found.append("peers")
        return found

    def result(self) -> EffectivePolicy:
        limits, sources = self.price_limits()
        request = limits.pop("request", None)
        return EffectivePolicy(
            order=self.order,
            only=self.only,
            ignore=frozenset(self.ignore),
            allow_fallbacks=True
            if self.allow_fallbacks is None
            else self.allow_fallbacks,
            require_parameters=self.require_parameters,
            data_collection_deny=self.data_collection_deny,
            zdr=self.zdr,
            quantizations=self.quantizations,
            min_quantization=self.min_quantization,
            region_allow=tuple(self.region_allow),
            region_deny=frozenset(self.region_deny),
            jurisdiction_allow=self.jurisdiction_allow,
            jurisdiction_deny=frozenset(self.jurisdiction_deny),
            certifications=frozenset(self.certifications),
            min_attestation=self.min_attestation,
            sort=self.sort,
            max_unit=tuple(sorted(limits.items())),
            max_request=request,
            bid_cap=(self.currency or "") in self.enforced_cap
            or self.enforcement.get(self.currency or "") is BidEnforcement.CAP,
            price_currency=self.currency,
            min_throughput=_bound(self.min_throughput) if self.min_throughput else None,
            max_latency=_bound(self.max_latency) if self.max_latency else None,
            pin=self.pin,
            max_context_needed=self.max_context_needed,
            peers_allow=True if self.peers_allow is None else self.peers_allow,
            peers_max_hops=self.peers_max_hops,
            peers_only=self.peers_only,
            sources=tuple(sorted(self.sources.items())),
            price_sources=tuple(sorted(sources.items())),
        )


def combine(
    layers: Sequence[PolicyLayer], *, currency: str | None = None
) -> EffectivePolicy:
    """Fold ``layers`` (most general first) into the effective policy of a
    request billed in ``currency`` — the module docstring's rules. Price
    caps fold per currency: an amount is compared only with amounts of its
    own (a ``max_price`` naming none is in ``currency``), and the bid in
    force is the request currency's. ``None``: the stored layers alone (a
    write's check, :func:`set_policy`) — each currency's caps folded apart,
    no bid in force.

    Refused by name: a narrower scope stating another value of a field an
    outer scope made mandatory (:class:`PolicyNarrowingRefused`,
    ``policy_field_mandatory``), a narrower scope stating a weaker
    restriction (the same, ``policy_widens``), a bid above a cap in force
    or a cap binding the request in another currency only (the same,
    ``bid_above_ceiling``: ``<cap>:<source>``, ``currency:<source>`` — as
    :meth:`OrgPolicies.ceiling_layers` refuses a spend ceiling), a request's
    own bid in a currency it is not billed in (:class:`PolicyBodyRefused`,
    ``max_price.currency``), a combination no deployment could meet
    (:class:`PolicyUnsatisfiable`)."""
    fold = _Fold(currency=currency)
    for layer in layers:
        fold.layer(layer)
    if fold.foreign_bid is not None:
        raise _refuse(
            "max_price.currency",
            f"the bid is stated in {fold.foreign_bid}, the request is billed "
            f"in {currency}",
        )
    if fold.forced:
        names = sorted(fold.forced)
        raise PolicyNarrowingRefused(
            "an outer scope made these fields mandatory: " + ", ".join(names),
            {"policy_field_mandatory": names},
        )
    if fold.widened or fold.above or fold.unpriced:
        errors: dict[str, list[str]] = {}
        said: list[str] = []
        if fold.widened:
            errors["policy_widens"] = sorted(fold.widened)
            said.append(
                "a narrower scope may only narrow these restrictions: "
                + ", ".join(errors["policy_widens"])
            )
        if fold.unpriced:
            unpriced = sorted(fold.unpriced)
            said.append(
                f"a price cap binds this request, and none is stated in "
                f"{currency}: " + ", ".join(unpriced)
            )
            errors["bid_above_ceiling"] = [f"currency:{s}" for s in unpriced]
        if fold.above:
            above = sorted(fold.above)
            said.append(
                "a bid may be raised above a default, never above a cap in "
                "force (a mandatory max_price or a spend ceiling): " + ", ".join(above)
            )
            errors["bid_above_ceiling"] = [*errors.get("bid_above_ceiling", ()), *above]
        raise PolicyNarrowingRefused("; ".join(said), errors)
    empty = fold.unsatisfiable()
    if empty:
        raise PolicyUnsatisfiable(
            "no deployment could meet this policy: " + ", ".join(empty),
            {"policy_unsatisfiable": empty},
        )
    return fold.result()


def check_mandatory(body: ProviderPolicyBody, mandatory: Collection[str]) -> None:
    """Refuse a mandatory list naming a field the language does not have, or
    a preference the same scope does not state (there is nothing to hold
    the narrower scopes to)."""
    names = sorted(set(mandatory))
    unknown = [n for n in names if n not in POLICY_FIELDS]
    if unknown:
        raise PolicyBodyRefused(
            "mandatory names fields a routing policy does not have: "
            + ", ".join(unknown),
            {"mandatory": unknown},
        )
    unstated = [n for n in names if n in PREFERENCE_FIELDS and n not in body.stated()]
    if unstated:
        raise PolicyBodyRefused(
            "a mandatory preference is one this scope states: " + ", ".join(unstated),
            {"mandatory": unstated},
        )


# ── Compile ──────────────────────────────────────────────────────────────────


class ExclusionReason(Enum):
    """Why a candidate offer is not routed to — the bounded set explain
    reports (a customer's own policy's reasons, then the provider's)."""

    ATTRIBUTES_MISSING = "attributes_missing"
    ATTRIBUTES_FORBIDDEN = "attributes_forbidden"
    NOT_IN_ALLOWED_SET = "not_in_allowed_set"
    ATTRIBUTES_UNKNOWN = "attributes_unknown"
    PROVIDER_NOT_ALLOWED = "provider_not_allowed"
    PROVIDER_IGNORED = "provider_ignored"
    PIN_MISMATCH = "pin_mismatch"
    NOT_IN_ORDER = "not_in_order"
    CONTEXT_TOO_SMALL = "context_too_small"
    NO_APPLICABLE_OFFER = "no_applicable_offer"
    DENIED_BY_RULE = "denied_by_rule"
    NOT_ALLOWLISTED = "not_allowlisted"
    CURRENCY = "currency"
    ABOVE_MAX_PRICE = "above_max_price"
    CAP_NOT_HONOURED = "cap_not_honoured"
    NOT_RESERVED = "not_reserved"
    SPOT_STALE = "spot_stale"
    PEER_NOT_ALLOWED = "peer_not_allowed"
    HOP_LIMIT = "hop_limit"


@dataclass(frozen=True, slots=True)
class Pin:
    """A compiled pin: what it names, by id."""

    kind: PinKind
    id: int


@dataclass(frozen=True, slots=True)
class PeerRule:
    """Federation's part of the policy, compiled."""

    allow: bool = True
    max_hops: int | None = None
    only_peers: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class CompiledRoutingPolicy:
    """An effective policy as integer masks and ids over the registry at
    one generation — what the candidate pipeline decides with.

    ``require_all`` — bits every candidate must have (``required_params``
    among them); ``forbid_any`` — bits none may have; ``one_of`` — each a
    group of which a candidate must have at least one bit. ``declared_bit``
    is ``policy:declared`` when the policy constrains attributes (then in
    ``require_all``), else 0. ``generation_key`` names everything the
    compile read: the organization's layers by generation, the registry's
    generation and a digest of the request's own policy."""

    require_all: int
    forbid_any: int
    one_of: tuple[int, ...]
    provider_only: frozenset[int] | None
    provider_ignore: frozenset[int]
    pin: Pin | None
    max_unit: tuple[tuple[str, Decimal], ...]
    max_request: Decimal | None
    min_context: int
    demote_tps: PercentileBound | None
    demote_ttft: PercentileBound | None
    sort: SortSpec | None
    order: tuple[int, ...]
    allow_fallbacks: bool
    required_params: int
    peers: PeerRule
    generation_key: str
    declared_bit: int = 0
    known_width: int = MAX_BITS
    """The width of the registry this was compiled against: an allow list
    and a jurisdiction deny forbid only the bits that registry allocates, so
    a mask with a bit past it (built from a newer registry) is never judged
    by this compile (:meth:`covers`; :func:`routing_policy_for` recompiles
    against the committed registry)."""
    bid_cap: bool = False
    """The per-request bid caps the charge (``enforcement = cap``): only
    offers whose terms honour a capped bid are candidates (stage 7)."""
    price_sources: tuple[tuple[str, str], ...] = ()
    """Each bid cap → the source holding it (what explain names)."""

    def covers(self, mask: int) -> bool:
        """Whether ``mask`` holds only bits of the registry this was compiled
        against — whether this compile may judge it."""
        return not mask >> self.known_width

    def price_source(self, cap: str) -> str:
        """The source holding bid cap ``cap`` (``request`` or a metric code),
        or empty when none states it."""
        for name, source in self.price_sources:
            if name == cap:
                return source
        return ""

    def mask_exclusion(self, mask: int) -> ExclusionReason | None:
        """Stage 1: why an offer whose deployment's mask is ``mask`` is
        excluded, or ``None`` — integer operations only. A mask this compile
        cannot read (a bit past :attr:`known_width`) is excluded as unknown
        when the policy constrains attributes: it fails closed, never open."""
        if self.declared_bit and mask >> self.known_width:
            return ExclusionReason.ATTRIBUTES_UNKNOWN
        if (mask & self.require_all) != self.require_all:
            if self.declared_bit and not mask & self.declared_bit:
                return ExclusionReason.ATTRIBUTES_UNKNOWN
            return ExclusionReason.ATTRIBUTES_MISSING
        if mask & self.forbid_any:
            return ExclusionReason.ATTRIBUTES_FORBIDDEN
        for group in self.one_of:
            if not mask & group:
                return ExclusionReason.NOT_IN_ALLOWED_SET
        return None

    def provider_exclusion(
        self, provider_id: int, offer_id: int, deployment_id: int | None
    ) -> ExclusionReason | None:
        """Stage 2: the provider lists, ``order`` under ``allow_fallbacks:
        false`` (only the providers it names — OpenRouter's semantics: the
        order first, the rest only when fallbacks are allowed) and the
        pin."""
        if self.provider_only is not None and provider_id not in self.provider_only:
            return ExclusionReason.PROVIDER_NOT_ALLOWED
        if provider_id in self.provider_ignore:
            return ExclusionReason.PROVIDER_IGNORED
        if self.order and not self.allow_fallbacks and provider_id not in self.order:
            return ExclusionReason.NOT_IN_ORDER
        pin = self.pin
        if pin is not None:
            held = (
                provider_id
                if pin.kind is PinKind.PROVIDER
                else offer_id
                if pin.kind is PinKind.OFFER
                else deployment_id
            )
            if held != pin.id:
                return ExclusionReason.PIN_MISMATCH
        return None

    def context_exclusion(
        self, context_limit: int | None, needed: int
    ) -> ExclusionReason | None:
        """Stage 3: a deployment whose declared context limit is below what
        the request needs (the larger of the policy's and ``needed``, the
        declared input plus the most output). No declared limit is no
        limit."""
        wanted = max(self.min_context, needed)
        if context_limit is not None and context_limit < wanted:
            return ExclusionReason.CONTEXT_TOO_SMALL
        return None


def _unknown(codes: Collection[str]) -> PolicyCodeUnknown:
    names = sorted(set(codes))
    return PolicyCodeUnknown(
        "not codes the marketplace knows: " + ", ".join(names),
        {"unknown_codes": names},
    )


@dataclass(frozen=True, slots=True)
class _Resolved:
    """A region filter code: its attribute code and the regions it names."""

    code: str
    region_ids: frozenset[int]


def resolve_region_code(raw: str, registry: AttributeRegistry) -> _Resolved | None:
    """What a ``regions`` code names: ``region:<code>`` or a bare region
    code, ``group:<code>`` or a bare group code, ``country:<CC>`` or a bare
    two-letter country, ``continent:<CC>`` — or ``None`` when the registry
    knows no such thing."""
    kind, _, rest = raw.partition(":")
    regions = registry.regions.values()
    if kind == "continent" and rest in {c.value for c in Continent}:
        continent = Continent(rest)
        return _Resolved(
            continent_code(continent),
            frozenset(r.id for r in regions if r.continent is continent),
        )
    if kind == "group" or (not rest and raw in registry.groups):
        name = rest if kind == "group" else raw
        if name in registry.groups:
            return _Resolved(
                group_code(name), frozenset(r.id for r in regions if name in r.groups)
            )
        return None
    if kind == "country" or (not rest and _COUNTRY.match(raw)):
        name = rest if kind == "country" else raw
        if name in registry.countries:
            return _Resolved(
                country_code(name),
                frozenset(r.id for r in regions if r.country == name),
            )
        return None
    name = rest if kind == "region" else raw
    found = registry.region_ids.get(name)
    if found is None:
        return None
    return _Resolved(region_code(name), frozenset({found}))


def compile_policy(
    effective: EffectivePolicy,
    registry: AttributeRegistry,
    providers_by_slug: Mapping[str, int],
    *,
    used_parameters: Sequence[str] = (),
    generation_key: str = "",
) -> CompiledRoutingPolicy:
    """``effective`` as masks and ids over ``registry`` — pure.

    ``zdr`` requires ``retention<=none``; ``data_collection=deny`` requires
    ``training_use:never``; ``min_quantization`` requires its ``quant>=``
    bit and ``quantizations`` is a one-of group of exact ``quant:`` bits;
    certifications require their bits, and ``min_attestation`` above
    ``self`` the ``attested>=`` bit of every claim the policy relies on
    (training use, retention, each certification); ``regions.deny`` forbids
    the named bits, ``regions.allow`` forbids the region bit of every
    registered region outside the allowed set (the intersection of every
    layer's list, less the denied regions — empty is
    :class:`PolicyUnsatisfiable`) and every continent none of them is on;
    ``jurisdictions`` are a one-of group and
    forbidden bits; ``require_parameters`` requires the bits of
    ``used_parameters``. Any constraint at all requires ``policy:declared``.
    Every code the registry, the catalog or ``providers_by_slug`` does not
    hold is refused together, by name (:class:`PolicyCodeUnknown`)."""
    unknown: list[str] = []
    require: set[str] = set()
    forbid: set[str] = set()
    groups: list[set[str]] = []
    claims: list[str] = []
    if effective.zdr:
        require.add(retention_code(PromptRetention.NONE))
        claims.append(PROMPT_RETENTION)
    if effective.data_collection_deny:
        require.add(training_code(TrainingUse.NEVER))
        claims.append(TRAINING_USE)
    if effective.min_quantization is not None:
        require.add(quant_floor_code(effective.min_quantization))
    if effective.quantizations is not None:
        groups.append({quant_code(q) for q in effective.quantizations})
    for cert in sorted(effective.certifications):
        if cert not in registry.certifications:
            unknown.append(cert_code(cert))
            continue
        require.add(cert_code(cert))
        claims.append(cert_code(cert))
    if effective.min_attestation is not Attestation.SELF:
        require.update(attested_code(effective.min_attestation, c) for c in claims)
    for raw in sorted(effective.region_deny):
        found = resolve_region_code(raw, registry)
        if found is None:
            unknown.append(raw)
        else:
            forbid.add(found.code)
    if effective.region_allow:
        allowed = frozenset(registry.regions)
        for listed in effective.region_allow:
            named: set[int] = set()
            for raw in listed:
                found = resolve_region_code(raw, registry)
                if found is None:
                    unknown.append(raw)
                else:
                    named |= found.region_ids
            allowed &= named
        for raw in effective.region_deny:
            found = resolve_region_code(raw, registry)
            if found is not None:
                allowed -= found.region_ids
        if not unknown and not allowed:
            raise PolicyUnsatisfiable(
                "no registered region is in every allowed set and outside the "
                "denied ones",
                {"policy_unsatisfiable": ["regions"]},
            )
        forbid.update(
            region_code(info.code)
            for region_id, info in registry.regions.items()
            if region_id not in allowed
        )
        # The continents are fixed codes, always allocated: forbidding every
        # one no allowed region is on also excludes a deployment in a region
        # registered after this registry was read.
        on = {registry.regions[region_id].continent for region_id in allowed}
        forbid.update(continent_code(c) for c in Continent if c not in on)
    if effective.jurisdiction_allow is not None:
        held = {
            jurisdiction_code(cc)
            for cc in effective.jurisdiction_allow - effective.jurisdiction_deny
            if jurisdiction_code(cc) in registry.bits
        }
        if not held:
            raise PolicyUnsatisfiable(
                "no deployment declares an allowed jurisdiction",
                {"policy_unsatisfiable": ["jurisdictions"]},
            )
        groups.append(held)
    forbid.update(
        jurisdiction_code(cc)
        for cc in effective.jurisdiction_deny
        if jurisdiction_code(cc) in registry.bits
    )
    required_params = 0
    if effective.require_parameters:
        params = sorted(set(used_parameters))
        missing = [p for p in params if p not in registry.parameters]
        unknown.extend(param_code(p) for p in missing)
        if not missing:
            required_params = registry.mask_of(param_code(p) for p in params)
    declared_bit = 0
    if effective.constrains_attributes or required_params:
        declared_bit = registry.mask_of((DECLARED,))
    unknown.extend(
        sorted(slug for slug in _slugs(effective) if slug not in providers_by_slug)
    )
    unknown.extend(code for code, _ in effective.max_unit if METRICS.get(code) is None)
    missing_bits = registry.missing(
        {*require, *forbid, *(c for g in groups for c in g)}
    )
    unknown.extend(missing_bits)
    if unknown:
        raise _unknown(unknown)
    pin: Pin | None = None
    if effective.pin is not None:
        pin = Pin(
            effective.pin.kind,
            providers_by_slug[effective.pin.provider]
            if effective.pin.kind is PinKind.PROVIDER
            else effective.pin.ident,
        )
    return CompiledRoutingPolicy(
        require_all=registry.mask_of(require) | required_params | declared_bit,
        forbid_any=registry.mask_of(forbid),
        one_of=tuple(registry.mask_of(g) for g in groups),
        provider_only=None
        if effective.only is None
        else frozenset(providers_by_slug[s] for s in effective.only),
        provider_ignore=frozenset(providers_by_slug[s] for s in effective.ignore),
        pin=pin,
        max_unit=effective.max_unit,
        max_request=effective.max_request,
        min_context=effective.max_context_needed or 0,
        demote_tps=effective.min_throughput,
        demote_ttft=effective.max_latency,
        sort=effective.sort,
        order=tuple(providers_by_slug[s] for s in effective.order or ()),
        allow_fallbacks=effective.allow_fallbacks,
        required_params=required_params,
        peers=PeerRule(
            effective.peers_allow, effective.peers_max_hops, effective.peers_only
        ),
        generation_key=generation_key,
        declared_bit=declared_bit,
        known_width=registry.width,
        bid_cap=effective.bid_cap,
        price_sources=effective.price_sources,
    )


# ── The scopes: storage ──────────────────────────────────────────────────────

ROUTING_GENERATION = "mkt-routing"
"""The name of the per-organization routing generations: a row
``mkt-routing:<org>`` each, raised by every write of that organization's
policies, and the counter ``mkt-routing-changes`` that orders them."""

POLICY_RECHECK_SECONDS = 5.0
"""The longest another process's policy change goes unseen here."""

ROUTING_WATCH = KeyedGenerationWatch(
    ROUTING_GENERATION, recheck_seconds=POLICY_RECHECK_SECONDS
)

POLICY_TABLE_CAPACITY = 16_384
"""Built per-organization tables one process keeps (one per organization
that routed, per generation it saw)."""

COMPILED_CAPACITY = 16_384
"""Compiled stored policies one process keeps, by generation key."""


@dataclass(frozen=True, slots=True)
class StoredPolicy:
    """A policy in force at one scope, parsed."""

    id: int
    body: ProviderPolicyBody
    mandatory: frozenset[str]
    generation: int

    def layer(self, scope: LayerScope) -> PolicyLayer:
        return PolicyLayer(scope, self.body, self.mandatory)


@dataclass(frozen=True, slots=True)
class StoredCeiling:
    """A spend ceiling in force, parsed."""

    id: int
    price: MaxPrice
    generation: int


NO_CURRENCY_CEILINGS: Mapping[str, StoredCeiling] = immortal({})
NO_ROLE_CEILINGS: Mapping[str, Mapping[str, StoredCeiling]] = immortal({})
NO_CEILINGS: Mapping[int, Mapping[str, StoredCeiling]] = immortal({})
"""An organization with no spend ceilings (pinned: read on every resolve).
Each map is by scope, then by currency."""


def _roles_ceiling(held: Sequence[tuple[str, StoredCeiling]]) -> MaxPrice:
    """What several roles' ceilings grant one principal together — the most
    any of them allows (RBAC grants add): a cap only where EVERY one states
    it (a role that states none on it grants no bound there), at the highest
    amount stated; ``cap`` enforcement only when every one says it."""
    prices = [ceiling.price for _role, ceiling in held]
    first = prices[0]
    per_unit: list[tuple[str, Decimal]] = []
    for code, amount in first.per_unit:
        most = amount
        for other in prices[1:]:
            found = dict(other.per_unit).get(code)
            if found is None:
                break
            most = max(most, found)
        else:
            per_unit.append((code, most))
    request = first.request
    for other in prices[1:]:
        request = (
            None
            if request is None or other.request is None
            else max(request, other.request)
        )
    capped = all(p.enforcement is BidEnforcement.CAP for p in prices)
    return MaxPrice(tuple(per_unit), request, BidEnforcement.CAP if capped else None)


@dataclass(frozen=True, slots=True)
class BindingCeilings:
    """The spend ceilings that bind one request, in its currency: the roles'
    (each role holding one in that currency), the app's and the key's — and
    every source that binds the principal in some other currency only
    (``missing``: the request is refused naming them, never unbounded)."""

    roles: tuple[tuple[str, StoredCeiling], ...]
    app: StoredCeiling | None
    key: StoredCeiling | None
    missing: tuple[str, ...]

    def key_part(self) -> str:
        """These ceilings as a key part (their row ids — a ceiling is never
        edited, a change is a new row); ``-`` for none."""
        ids = [f"r{ceiling.id}" for _role, ceiling in self.roles]
        if self.app is not None:
            ids.append(f"a{self.app.id}")
        if self.key is not None:
            ids.append(f"k{self.key.id}")
        if self.missing:
            ids.append("!" + "!".join(self.missing))
        return ",".join(ids) or "-"


NO_BINDING = immortal(BindingCeilings((), None, None, ()))


@dataclass(frozen=True, slots=True)
class OrgPolicies:
    """One organization's policies and spend ceilings in force, by scope —
    built once per routing generation (:func:`policy_table`), frozen and
    pinned. Each ceiling map is by scope and then by currency."""

    org_id: int
    org: StoredPolicy | None
    apps: Mapping[int, StoredPolicy]
    keys: Mapping[int, StoredPolicy]
    role_ceilings: Mapping[str, Mapping[str, StoredCeiling]] = field(
        default_factory=lambda: NO_ROLE_CEILINGS
    )
    key_ceilings: Mapping[int, Mapping[str, StoredCeiling]] = field(
        default_factory=lambda: NO_CEILINGS
    )
    app_ceilings: Mapping[int, Mapping[str, StoredCeiling]] = field(
        default_factory=lambda: NO_CEILINGS
    )
    generation: int = 0
    """The routing generation the table was built at (:func:`policy_table`;
    0 for one read outside it) — what a key part derived from it is keyed
    by."""

    @property
    def has_ceilings(self) -> bool:
        return bool(self.role_ceilings or self.key_ceilings or self.app_ceilings)

    def binding(
        self,
        app_id: int | None,
        key_id: int | None,
        roles: Collection[str],
        currency: str,
    ) -> BindingCeilings:
        """The ceilings that bind a request billed in ``currency`` from
        ``key_id`` attributed to ``app_id`` by a principal holding
        ``roles`` — no read of the roles when the organization has no
        ceiling."""
        if not self.has_ceilings:
            return NO_BINDING
        missing: list[str] = []
        ceilinged = [role for role in sorted(roles) if role in self.role_ceilings]
        held = tuple(
            (role, found)
            for role in ceilinged
            if (found := self.role_ceilings[role].get(currency)) is not None
        )
        if ceilinged and not held:
            missing.append("ceiling:role:" + "+".join(ceilinged))
        app = self._scoped(self.app_ceilings, app_id, currency, "app", missing)
        key = self._scoped(self.key_ceilings, key_id, currency, "key", missing)
        if not held and app is None and key is None and not missing:
            return NO_BINDING
        return BindingCeilings(held, app, key, tuple(missing))

    @staticmethod
    def _scoped(
        ceilings: Mapping[int, Mapping[str, StoredCeiling]],
        ref: int | None,
        currency: str,
        kind: str,
        missing: list[str],
    ) -> StoredCeiling | None:
        by_currency = None if ref is None else ceilings.get(ref)
        if by_currency is None:
            return None
        found = by_currency.get(currency)
        if found is None:
            missing.append(f"ceiling:{kind}:{ref}")
        return found

    def ceiling_layers(
        self,
        app_id: int | None,
        key_id: int | None,
        roles: Collection[str],
        currency: str,
    ) -> tuple[PolicyLayer, ...]:
        """The spend ceilings binding a request billed in ``currency`` from
        ``key_id`` attributed to ``app_id`` by a principal holding ``roles``:
        the most its roles grant together (only the roles with a ceiling in
        that currency count — a role granting no spend authority states
        none), its app's and its key's — each a ceiling layer named for its
        source. A source that binds the principal in another currency only
        refuses the request (403 ``bid_above_ceiling: currency:<source>``):
        an amount is never read in another currency, and a ceiling is never
        lifted by asking in one it does not name."""
        found = self.binding(app_id, key_id, roles, currency)
        if found.missing:
            raise PolicyNarrowingRefused(
                f"a spend ceiling binds this principal, and none is stated in "
                f"{currency}: " + ", ".join(found.missing),
                {"bid_above_ceiling": [f"currency:{s}" for s in found.missing]},
            )
        out: list[PolicyLayer] = []
        if found.roles:
            out.append(
                PolicyLayer(
                    LayerScope.CEILING,
                    ProviderPolicyBody(max_price=_roles_ceiling(found.roles)),
                    label="ceiling:role:" + "+".join(role for role, _c in found.roles),
                )
            )
        if found.app is not None:
            out.append(
                PolicyLayer(
                    LayerScope.CEILING,
                    ProviderPolicyBody(max_price=found.app.price),
                    label=f"ceiling:app:{app_id}",
                )
            )
        if found.key is not None:
            out.append(
                PolicyLayer(
                    LayerScope.CEILING,
                    ProviderPolicyBody(max_price=found.key.price),
                    label=f"ceiling:key:{key_id}",
                )
            )
        return tuple(out)

    def folded(
        self,
        app_id: int | None,
        key_id: int | None,
        roles: Collection[str],
        currency: str,
    ) -> tuple[PolicyLayer, ...]:
        """Every stored layer a request folds before its own: the policies,
        most general first, then the spend ceilings binding it in its
        currency."""
        return (
            *self.layers(app_id, key_id),
            *self.ceiling_layers(app_id, key_id, roles, currency),
        )

    def ceilings_key(
        self,
        app_id: int | None,
        key_id: int | None,
        roles: Collection[str],
        currency: str,
    ) -> str:
        """The ceilings a request folds, as a key part (:meth:`binding`);
        ``-`` for none — without a read of the roles when the organization
        has no ceiling."""
        return self.binding(app_id, key_id, roles, currency).key_part()

    def layers(self, app_id: int | None, key_id: int | None) -> tuple[PolicyLayer, ...]:
        """The stored layers a request from ``key_id`` attributed to
        ``app_id`` folds, most general first."""
        out: list[PolicyLayer] = []
        if self.org is not None:
            out.append(self.org.layer(LayerScope.ORG))
        app = None if app_id is None else self.apps.get(app_id)
        if app is not None:
            out.append(app.layer(LayerScope.APP))
        key = None if key_id is None else self.keys.get(key_id)
        if key is not None:
            out.append(key.layer(LayerScope.KEY))
        return tuple(out)

    def key_for(self, app_id: int | None, key_id: int | None) -> str:
        """The layers a request folds, as a key part: each stored row's id
        (a row is never edited — a new policy is a new row — so its id names
        its content for good)."""
        app = None if app_id is None else self.apps.get(app_id)
        key = None if key_id is None else self.keys.get(key_id)
        return ":".join(
            (
                str(self.org_id),
                "-" if self.org is None else f"#{self.org.id}",
                "-" if app is None else f"{app_id}#{app.id}",
                "-" if key is None else f"{key_id}#{key.id}",
            )
        )


def stored(row: RoutingPolicy) -> StoredPolicy:
    """A stored row, parsed — its body was validated when it was written."""
    return StoredPolicy(
        row.id, parse_policy(row.body), frozenset(row.mandatory), row.generation
    )


def stored_ceiling(row: SpendCeiling) -> StoredCeiling:
    """A stored ceiling, parsed — validated when it was written."""
    return StoredCeiling(row.id, parse_max_price(row.max_price), row.generation)


async def read_policy_table(org_id: int, db: Database) -> OrgPolicies:
    """``org_id``'s policies and spend ceilings in force now — two reads
    (both are raised by the one organization routing generation)."""
    now = utc_now()
    rows = (
        await RoutingPolicy.objects.using(db)
        .filter(org_id=org_id)
        .current(now)
        .order_by("id")
        .all()
    )
    org: StoredPolicy | None = None
    apps: dict[int, StoredPolicy] = {}
    keys: dict[int, StoredPolicy] = {}
    for row in rows:
        match row.scope:
            case PolicyScope.ORG:
                org = stored(row)
            case PolicyScope.APP:
                apps[row.scope_ref] = stored(row)
            case PolicyScope.KEY:
                keys[row.scope_ref] = stored(row)
    ceilings = (
        await SpendCeiling.objects.using(db)
        .filter(org_id=org_id)
        .current(now)
        .order_by("id")
        .all()
    )
    by_role: dict[str, dict[str, StoredCeiling]] = {}
    by_key: dict[int, dict[str, StoredCeiling]] = {}
    by_app: dict[int, dict[str, StoredCeiling]] = {}
    for ceiling in ceilings:
        match ceiling.scope:
            case CeilingScope.ROLE:
                by_role.setdefault(ceiling.role, {})[ceiling.currency] = stored_ceiling(
                    ceiling
                )
            case CeilingScope.KEY:
                by_key.setdefault(ceiling.scope_ref, {})[ceiling.currency] = (
                    stored_ceiling(ceiling)
                )
            case CeilingScope.APP:
                by_app.setdefault(ceiling.scope_ref, {})[ceiling.currency] = (
                    stored_ceiling(ceiling)
                )
    return OrgPolicies(
        org_id,
        org,
        apps,
        keys,
        by_role or NO_ROLE_CEILINGS,
        by_key or NO_CEILINGS,
        by_app or NO_CEILINGS,
    )


_TABLES: BuildOnceCache[tuple[int, int], OrgPolicies] = immortal(
    BuildOnceCache("marketplace.routing_policies", POLICY_TABLE_CAPACITY)
)


async def policy_table(org_id: int, db: Database) -> OrgPolicies:
    """``org_id``'s table at the newest generation of ``org_id``'s policies
    this thread knows — built once per generation, then one pinned shelf
    lookup."""
    generation = await ROUTING_WATCH.current(db, org_id)
    shelf = _TABLES.on(db)
    found = shelf.get((org_id, generation))
    if found is not None:
        return found
    table = await read_policy_table(org_id, db)
    return shelf.put((org_id, generation), replace(table, generation=generation))


CEILING_KEYS_CAPACITY = 65_536
"""Ceiling key parts one process keeps: one per organization table
generation, principal's role set, app, key and currency that routed (past it,
built per request — correct, only slower)."""

_CEILING_KEYS: BuildOnceCache[
    tuple[int, int, frozenset[str], int | None, int | None, str], str
] = immortal(BuildOnceCache("marketplace.ceiling_keys", CEILING_KEYS_CAPACITY))


def ceilings_part(
    table: OrgPolicies,
    app_id: int | None,
    key_id: int | None,
    roles: Collection[str],
    currency: str,
    db: Database,
) -> str:
    """:meth:`OrgPolicies.ceilings_key`, built once per table generation,
    role set, app, key and currency — then one pinned shelf lookup (no sort,
    no join, no format per request). ``-`` at once for an organization with
    no ceiling."""
    if not table.has_ceilings:
        return "-"
    probe = (table.org_id, table.generation, frozenset(roles), app_id, key_id, currency)
    shelf = _CEILING_KEYS.on(db)
    found = shelf.get(probe)
    if found is not None:
        return found
    return shelf.put(probe, table.ceilings_key(app_id, key_id, roles, currency))


async def providers_by_slug(slugs: Collection[str], db: Database) -> dict[str, int]:
    """The ids of the providers ``slugs`` name (the ones that exist)."""
    if not slugs:
        return {}
    rows = await Provider.objects.using(db).filter(slug__in=sorted(slugs)).all()
    return {p.slug: p.id for p in rows}


def _slugs(effective: EffectivePolicy) -> set[str]:
    return {
        *(effective.only or ()),
        *effective.ignore,
        *(effective.order or ()),
        *(
            (effective.pin.provider,)
            if effective.pin is not None and effective.pin.kind is PinKind.PROVIDER
            else ()
        ),
    }


class MaskBeyondRegistry(RuntimeError):
    """An index mask carries a bit the COMMITTED registry does not allocate —
    the index and the registry disagree, and routing refuses to judge it
    (a 500, never a route)."""


async def registry_covering_mask(covering: int, db: Database) -> AttributeRegistry:
    """The registry to judge masks whose union is ``covering`` with: this
    thread's, or the committed one when a mask carries a bit past this
    thread's width (built from a registry another process grew moments ago —
    bits are allocated in order, never reused, so the miss is the proof it is
    stale). Refused (:class:`MaskBeyondRegistry`) when even the committed one
    does not reach it."""
    registry = await attribute_registry(db)
    if registry.covers(covering):
        return registry
    registry = await committed_registry(db)
    if not registry.covers(covering):
        raise MaskBeyondRegistry(
            f"an index mask carries bit {covering.bit_length() - 1}, past the "
            f"committed attribute registry's {registry.width}"
        )
    return registry


async def registry_for(
    effective: EffectivePolicy, registry: AttributeRegistry, db: Database
) -> AttributeRegistry:
    """The registry to compile ``effective`` against: ``registry``, or the
    committed one when ``registry`` cannot resolve a region code the policy
    names (a region or group another process registered moments ago). A code
    still unresolved is the compiler's to refuse."""
    named = (*effective.region_deny, *(c for g in effective.region_allow for c in g))
    if all(resolve_region_code(raw, registry) is not None for raw in named):
        return registry
    return await committed_registry(db)


def request_digest(body: ProviderPolicyBody) -> str:
    """A digest of a request's own policy, for its compile's key."""
    return content_digest(body.to_json(), length=16)


@dataclass(frozen=True, slots=True)
class ResolvedRouting:
    """A request's routing policy: the effective policy (where each field
    came from — what explain shows) and its compiled form (what the
    candidate pipeline decides with)."""

    effective: EffectivePolicy
    compiled: CompiledRoutingPolicy


_RESOLVED: BuildOnceCache[str, ResolvedRouting] = immortal(
    BuildOnceCache("marketplace.routing_compiled", COMPILED_CAPACITY)
)

REQUEST_COMPILED_CAPACITY = 16_384
"""Compiled request-level policies one process keeps — by the stored key,
the request policy's canonical digest and the parameters it uses. A cache of
its own: request shapes are the caller's to choose, so however many a caller
invents they never take the place of a stored compile (past capacity a
compile is made and not kept — correct, one compile slower)."""

_REQUEST_RESOLVED: BuildOnceCache[str, ResolvedRouting] = immortal(
    BuildOnceCache("marketplace.routing_request_compiled", REQUEST_COMPILED_CAPACITY)
)


async def _compile(
    effective: EffectivePolicy,
    registry: AttributeRegistry,
    used_parameters: Sequence[str],
    key: str,
    db: Database,
) -> ResolvedRouting:
    return ResolvedRouting(
        effective,
        compile_policy(
            effective,
            registry,
            await providers_by_slug(_slugs(effective), db),
            used_parameters=used_parameters,
            generation_key=key,
        ),
    )


async def routing_policy_for(
    org_id: int,
    app_id: int | None,
    key_id: int | None,
    request: ProviderPolicyBody | None,
    used_parameters: Sequence[str],
    db: Database,
    *,
    currency: str,
    covering: int = 0,
    roles: Collection[str] = (),
) -> ResolvedRouting:
    """The policy a request from ``key_id`` (attributed to ``app_id``) of
    ``org_id`` billed in ``currency`` is routed under, with its own
    ``provider`` object ``request`` and the parameters it uses — THE call
    accept makes (PA2-4). ``roles`` are the acting principal's
    organization roles: the spend ceilings (of the request's currency) of
    those roles, of the app and of the key are folded after the stored
    layers and before the request (:attr:`LayerScope.CEILING`), so a
    request's bid is refused above them by name.

    ``covering`` is the union of the index masks the compile will judge
    (:func:`~services.marketplace.attribute_bits.union_mask` of the view's):
    the compile is made against a registry that allocates every bit of it
    (:func:`registry_covering_mask`), never a narrower one.

    The organization's stored layers are folded and compiled once per
    generation key (their generations and the registry's) and are then two
    pinned lookups — no query, no fold. A request stating its own policy is
    folded onto them and compiled once per stored key, canonical request
    policy and parameter set, and so is a stored policy requiring the
    parameters a request uses — kept in a cache of their own
    (:data:`REQUEST_COMPILED_CAPACITY`), so a repeated request shape is one
    more pinned lookup, with no fold, no compile and no provider read.
    Refused by name as :func:`combine` and :func:`compile_policy` refuse (a
    refusal is not kept)."""
    if len(used_parameters) > USED_PARAMETERS_MAX:
        raise _refuse("used_parameters", f"at most {USED_PARAMETERS_MAX}")
    table = await policy_table(org_id, db)
    registry = await registry_covering_mask(covering, db)
    # The fold is the request currency's (its caps, its bid): the currency
    # is part of the key whatever the layers state.
    layers_key = (
        f"{table.key_for(app_id, key_id)}:{currency}:c"
        f"{ceilings_part(table, app_id, key_id, roles, currency, db)}"
    )
    stored_key = f"{layers_key}:r{registry.generation}"
    shelf = _RESOLVED.on(db)
    base = shelf.get(stored_key)
    if base is None:
        effective = combine(
            table.folded(app_id, key_id, roles, currency), currency=currency
        )
        fresh = await registry_for(effective, registry, db)
        stored_key = f"{layers_key}:r{fresh.generation}"
        base = shelf.put(
            stored_key, await _compile(effective, fresh, (), stored_key, db)
        )
        registry = fresh
    used = ",".join(sorted(set(used_parameters)))
    if request is None:
        if not (base.effective.require_parameters and used_parameters):
            return base
        key = f"{stored_key}:-:{used}"
    else:
        key = f"{stored_key}:{request_digest(request)}:{used}"
    requests = _REQUEST_RESOLVED.on(db)
    found = requests.get(key)
    if found is not None:
        return found
    if request is None:
        resolved = await _compile(base.effective, registry, used_parameters, key, db)
    else:
        effective = combine(
            (
                *table.folded(app_id, key_id, roles, currency),
                PolicyLayer(LayerScope.REQUEST, request),
            ),
            currency=currency,
        )
        fresh = await registry_for(effective, registry, db)
        resolved = await _compile(effective, fresh, used_parameters, key, db)
    return requests.put(key, resolved)


# ── The scopes: verbs ────────────────────────────────────────────────────────


async def _check_scope(
    org_id: int, scope: PolicyScope, scope_ref: int, db: Database
) -> int | None:
    """Refuse a key or app the organization does not have (404); the app a
    key is bound to now, if any."""
    if scope is PolicyScope.ORG:
        if scope_ref != 0:
            raise PolicyScopeNotFound("the organization's policy has no reference")
        return None
    if scope is PolicyScope.APP:
        app = (
            await ClientApp.objects.using(db)
            .filter(id=scope_ref, org_id=org_id, state=ClientAppState.ACTIVE)
            .first()
        )
        if app is None:
            raise PolicyScopeNotFound(f"client app {scope_ref} does not exist")
        return app.id
    key = await OrgAPIKey.objects.using(db).filter(id=scope_ref, org_id=org_id).first()
    if key is None:
        raise PolicyScopeNotFound(f"key {scope_ref} does not exist")
    binding = (
        await KeyAppBinding.objects.using(db).filter(key_id=key.id).current().first()
    )
    return None if binding is None else binding.app_id


def _outer_layers(
    table: OrgPolicies, scope: PolicyScope, bound_app: int | None
) -> tuple[PolicyLayer, ...]:
    """The stored layers outside ``scope``: none for the organization, the
    organization's for an app, the organization's and the bound app's for a
    key."""
    if scope is PolicyScope.ORG:
        return ()
    if scope is PolicyScope.APP:
        return table.layers(None, None)
    return table.layers(bound_app, None)


def _scope_layer(scope: PolicyScope) -> LayerScope:
    return LayerScope(scope.value)


@dataclass(frozen=True, slots=True)
class PolicySet:
    """What :func:`set_policy` wrote, and the narrower scopes of the
    organization whose policies no longer combine with it (each refused by
    name at their next request until changed)."""

    policy: RoutingPolicy
    conflicts: tuple[str, ...]


async def set_policy(
    org_id: int,
    scope: PolicyScope,
    scope_ref: int,
    body: ProviderPolicyBody,
    mandatory: Collection[str],
    *,
    by: int | None,
    db: Database,
) -> PolicySet:
    """Put ``body`` in force for ``org_id`` at ``scope`` (``scope_ref``: the
    app or key id; 0 for the organization) from now on, with ``mandatory``
    the preference fields narrower scopes may not state otherwise (and
    ``max_price``, when named, a cap rather than a default).

    Refused before anything is written: a key or app not the
    organization's (404), a mandatory list :func:`check_mandatory` refuses
    (400), a body that does not combine with the scopes outside it —
    widening, a mandatory field overridden (403), unsatisfiable (409). One
    interval at a time per scope (the previous one ends here); the routing
    generation is raised in the same transaction. A ``max_price`` states
    the currency its amounts are in (400 ``max_price.currency`` when it does
    not): it binds, or is the default of, the requests billed in that
    currency, and a mandatory one refuses a request in any other (403
    ``bid_above_ceiling: currency:<scope>``, :func:`combine`)."""
    if body.max_price is not None and body.max_price.currency is None:
        raise _refuse(
            "max_price.currency",
            "a stored max_price names the currency its amounts are in",
        )
    check_mandatory(body, mandatory)
    bound_app = await _check_scope(org_id, scope, scope_ref, db)
    outer = _outer_layers(await read_policy_table(org_id, db), scope, bound_app)
    layer = PolicyLayer(_scope_layer(scope), body, frozenset(mandatory))
    effective = combine((*outer, layer))
    registry = await registry_for(effective, await attribute_registry(db), db)
    compile_policy(effective, registry, await providers_by_slug(_slugs(effective), db))
    key = {"org_id": org_id, "scope": scope.value, "scope_ref": scope_ref}
    async with db.transaction():
        await locked_key(db, RoutingPolicy._meta.table, org_id, scope.value, scope_ref)
        # The ledger's held instant once the key is held: the clock the ledger
        # is judged by (read_policy_table and every current() read
        # utc_now()), never before the key's latest recorded write.
        now = await RoutingPolicy.held_now(key, db=db)
        generation = await ROUTING_WATCH.raise_in(db, org_id)
        policy = await RoutingPolicy.replace_held(
            key,
            now=now,
            valid_until=None,
            by=by,
            reason="set",
            db=db,
            body=body.to_json(),
            mandatory=sorted(set(mandatory)),
            set_by=by,
            generation=generation,
        )
    conflicts = (
        await narrower_conflicts(org_id, db) if scope is not PolicyScope.KEY else ()
    )
    return PolicySet(policy, conflicts)


async def clear_policy(
    org_id: int, scope: PolicyScope, scope_ref: int, *, by: int | None, db: Database
) -> RoutingPolicy | None:
    """End ``org_id``'s policy at ``scope`` now; the ended interval, or
    ``None`` when none was in force."""
    await _check_scope(org_id, scope, scope_ref, db)
    key = {"org_id": org_id, "scope": scope.value, "scope_ref": scope_ref}
    async with db.transaction():
        await locked_key(db, RoutingPolicy._meta.table, org_id, scope.value, scope_ref)
        now = await RoutingPolicy.held_now(key, db=db)
        current = (
            await RoutingPolicy.objects.using(db)
            .filter(org_id=org_id, scope=scope, scope_ref=scope_ref)
            .current(now)
            .first()
        )
        if current is None:
            return None
        await ROUTING_WATCH.raise_in(db, org_id)
        return await RoutingPolicy.close(
            key,
            at=now,
            by=by,
            reason="cleared",
            db=db,
        )


async def narrower_conflicts(org_id: int, db: Database) -> tuple[str, ...]:
    """The app and key scopes of ``org_id`` whose stored policy no longer
    combines with the scopes outside it (``app:<id>``, ``key:<id>``) —
    reported to the writer of an outer scope."""
    table = await read_policy_table(org_id, db)
    found: list[str] = []
    for app_id in sorted(table.apps):
        try:
            combine(table.layers(app_id, None))
        except RoutingPolicyRefused:
            found.append(f"app:{app_id}")
    for key_id in sorted(table.keys):
        bindings = (
            await KeyAppBinding.objects.using(db)
            .filter(key_id=key_id)
            .current()
            .first()
        )
        try:
            combine(table.layers(None if bindings is None else bindings.app_id, key_id))
        except RoutingPolicyRefused:
            found.append(f"key:{key_id}")
    return tuple(found)


for _cls in (
    PercentileBound,
    BalancedWeights,
    SortSpec,
    CodeFilter,
    MaxPrice,
    PinSpec,
    PeerFilter,
    ProviderPolicyBody,
    PolicyLayer,
    EffectivePolicy,
    Pin,
    PeerRule,
    CompiledRoutingPolicy,
    StoredPolicy,
    StoredCeiling,
    OrgPolicies,
    PolicySet,
    ResolvedRouting,
):
    pin_class(_cls)
# ExclusionReason is loaded and stored per excluded offer of every accept (a
# screen of 200 rows drops ~140): a platform enum, so its class and members
# are pinned as it is created (hyperdjango.enums) — an ordinary member would
# be one reference count every request thread writes (rule 1).
