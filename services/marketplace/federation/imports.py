"""What this router takes from its peers: their feeds, their ads, as offers.

**The pull.** :func:`run_imports` reads, for every active peer this router
imports from (:func:`~.peers.enable_import`), the peer's feed past its
position (:class:`~services.marketplace.models.IrxImportPosition`) through the
SSRF-pinned client (:mod:`hyperdjango.outbound`, with the key the peer
issued us), and takes each event in seq order — each event and the position
move in one transaction, so an event is taken once. A feed that says
``reset``, or whose first event is not the next seq (this router fell behind
the peer's keep — a gapless ledger that skips is exactly that), is resynced
from the peer's snapshot. Each event is taken in its own savepoint: whatever
it raises (short of the database itself failing) refuses THAT event,
counted and recorded, and the position moves on — one hostile event never
stalls the feed. Each peer is pulled on its own (a peer that fails is
counted, logged and named) and at most ``IRX_IMPORT_MAX_PAGES`` pages per
run. The sweeps that protect everyone run first: ads whose end passed are
expired (:func:`expire_imports`) and ads a revoked key signed withdrawn
(:func:`withdraw_revoked`). The position's ``read_at`` is stamped when a read
advanced it or found the feed caught up — never by a read that took
nothing, so a feed that answers but never advances shows as lag.

**An ad.** :func:`import_event` unwraps the token the peer sent
(:func:`~.chain.unwrap`: the origin's ad inside every transit's hop, each
layer verified with its own router's keys — the peer's recorded ones, the
peer's identity refetched once on a failure; a remote router's from its own
identity — and the path refused by name for a loop, a hop limit passed, an
extended expiry or a route leak), reads the origin's ad strictly
(:func:`parse_ad`: sizes, counts, text lengths, decimals, instants — every
bound refused by name), ignores an event the peer signed under a seq not
newer than the one held, and maps it:

* the model through an alias (the peer's, then every peer's) or its
  canonical id equal to a catalog model's slug; the mode and tier by code;
  every price metric in the metrics catalog; every processing region
  registered here — anything unmapped QUARANTINES the ad (it waits for the
  operator's alias, :func:`map_alias`, which re-imports it);
* the peer's cap (``IRX_MAX_ADS_PER_PEER`` active ads) refuses the rest.

**What the ad promises here** (:func:`effective_promises`) is the lattice
meet over the origin's promises and every hop's downgrade — a hop may only
weaken (``attribute_upgrade`` otherwise): training use more permissive,
retention longer, processing regions added, certifications dropped. A claim
a hop touched is attested ``self``; every other claim keeps the origin's
attestation only as far as the peer's trust tier accepts
(:data:`TRUST_CAP`: bilateral up to ``third_party``, community and public
``self``) and only with an https evidence URL, until the earlier of its
stated lapse and the ad's end.

**Conditions.** An ad's ``overrides`` (a price that replaces the base one
for a metric where a PLATFORM predicate matches — a filtered completion
billed nothing, say) are mapped onto this router's own platform predicate of
the same code, only when its definition — phase, attributes, input-token
bounds, priority — is the one the ad states; anything else QUARANTINES the ad
(``predicate``), so an imported card never bills under a condition the
origin's card does not. Each override is owed and charged as a base price is.

**What it costs** is the origin's price with every hop's markup applied in
path order, each at the ledger's scale (:func:`path_owed`) — exactly what
each router upstream bills the next, so what this router owes the peer is
what the peer bills it, to the last digit, however long the path.

A mapped ad becomes rows under the peer's provider (``kind=peer``): its
listing for the model, its deployment in the first effective processing
region behind the peer's inference endpoint, the deployment's promises
(:func:`~services.marketplace.attributes.declare_imported_policy` — only when
they changed) and an offer (:func:`~services.marketplace.market.publish_offer`)
whose one card owes the peer the path-marked price (the provider side,
spread pricing) and charges the customer that times ``1 +
import_markup_bps/10⁴``, each at the ledger's scale. The markup the card
was built with is kept on the import (``markup_bps``: what a transit's hop
of it states); when the operator changes a peer's markup, every import
built with another is re-taken on the next run (:func:`remark_imports`).
A new seq that says the same thing (a refresh) changes no rows; a changed
price closes the offer and publishes the new one. A withdraw closes the
offer; so does the end of an ad not refreshed in time. So does its peer
revoking the key it signed the token with (:func:`withdraw_revoked`, each
import run: nothing a possibly compromised key signed stands).

**Spot.** An ad's ``spot`` (the origin's tick: its seq, when it takes
effect and ends, a price per metric the ad prices) is not part of what the
ad says for refresh purposes — a tick never republishes the offer. The
first tick puts a push spot policy on the imported offer (:data:`SPOT_RULE`:
floor 0, ceiling twice the offer's customer price, the widest step and the
shortest interval the platform allows — the origin's own policy bounded its
ticks); a tick newer than the one last posted (``spot_seq``) is posted
(:func:`~services.marketplace.spot.post_tick`, source ``push``, keyed by the
origin's tick seq) at the path's markups and ours, until the tick's own end.
A tick the spot rules refuse is counted and skipped: the card still sells.
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from hyperdjango.audit import Actor, ActorVia, EntityRef, record_activity
from hyperdjango.canonical import NotCanonical, content_digest
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import InterfaceError, OperationalError
from hyperdjango.exceptions import register_exception_status
from hyperdjango.intervals import IntervalConflictError
from hyperdjango.jws import Ed25519Key, JwsRefused, strict_json
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import UnknownMetric, metric_of
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE, quantize_for_ledger
from hyperdjango.telemetry.metrics import CounterVec, Gauge
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.attribute_bits import (
    ATTESTATION_ORDER,
    PROMPT_RETENTION,
    RETENTION_ORDER,
    TRAINING_ORDER,
    TRAINING_USE,
    AttributeUnknown,
    cert_code,
    param_code,
    registry_covering,
)
from services.marketplace.attributes import (
    AttestationRefused,
    Attested,
    AttributeRefused,
    PolicySpec,
    check_evidence,
    declare_imported_policy,
)
from services.marketplace.federation.chain import (
    AD_MAX_BYTES,
    Chain,
    ChainRefused,
    Hop,
    unwrap,
)
from services.marketplace.federation.export import WITHDRAW_TYPE
from services.marketplace.federation.identity import (
    HOST,
    IdentityRefused,
    router_id_of,
    target_policy,
)
from services.marketplace.federation.peers import (
    IRX_NS,
    FetchBudget,
    PeerRefused,
    refetch_once,
    router_keys,
    verify_from_peer,
)
from services.marketplace.federation.protocol import SEQ_LIMIT
from services.marketplace.market import (
    PRICED_CURRENCIES,
    CardSpec,
    CurrencyRefused,
    MetricPrice,
    OfferSpec,
    OverrideSpec,
    PublishRefused,
    close_offer,
    publish_offer,
)
from services.marketplace.models import (
    QUANTITY_MAX,
    SPOT_MAX_STEP_BPS,
    SPOT_MAX_TTL,
    SPOT_MIN_INTERVAL,
    Attestation,
    CatalogModel,
    CatalogModelAlias,
    Deployment,
    DeploymentPolicy,
    ExportScope,
    FeedEventKind,
    FulfillmentMode,
    ImportedAd,
    ImportState,
    IrxImportPosition,
    Listing,
    ListingState,
    Moderation,
    Offer,
    PeerKey,
    PeerRouter,
    PeerState,
    PeerTier,
    Predicate,
    PredicatePhase,
    PriceParty,
    PromptRetention,
    Provider,
    Region,
    RemoteRouter,
    ServiceTier,
    SpotMode,
    SpotPolicy,
    TrainingUse,
)
from services.marketplace.spot import (
    SpotConflict,
    SpotPolicySpec,
    SpotRefused,
    SpotTooSoon,
    post_tick,
    set_spot_policy,
)

_THIS = sys.modules[__name__]

MAX_PRICES = 32
MAX_OVERRIDES = 16
MAX_PREDICATE_ATTRIBUTES = 16
MAX_ATTRIBUTE_VALUES = 32
PRIORITY_MAX = 1_000_000
MAX_PARAMETERS = 64
MAX_REGIONS = 16
TEXT_MAX = 255
CLOCK_SKEW = timedelta(seconds=60)
MAX_AD_LIFETIME = timedelta(hours=24)
CHAT_SUFFIX = "/chat/completions"

TRUST_CAP: frozendict[PeerTier, Attestation] = frozendict(
    {
        PeerTier.BILATERAL: Attestation.THIRD_PARTY,
        PeerTier.COMMUNITY: Attestation.SELF,
        PeerTier.PUBLIC: Attestation.SELF,
    }
)
"""The highest attestation this router accepts from an ad, by the tier of
the peer that sent it: a bilateral peer's contract stands behind what it
passes on; a community or public one's claims are the provider's own."""

MAX_ADS_PER_PEER = "IRX_MAX_ADS_PER_PEER"
IMPORT_PAGE = "IRX_IMPORT_PAGE"
FEED_MAX_BYTES = "IRX_FEED_MAX_BYTES"
MAX_PAGES = "IRX_IMPORT_MAX_PAGES"
AD_ID_MAX = 200
"""The longest ad id taken (an ``ImportedAd`` row's); a longer one is
refused by name, never cut."""
RETENTION_DAYS_MAX = 3650
"""The longest ``bounded:<days>`` retention a promise may state (the
deployment policy's own check)."""

register_setting(
    SettingDefinition(
        name=MAX_PAGES,
        type=int,
        default=20,
        min_value=1,
        max_value=10_000,
        description="the most feed or snapshot pages one import run reads from "
        "one peer (the rest waits for the next run)",
    )
)

register_setting(
    SettingDefinition(
        name=MAX_ADS_PER_PEER,
        type=int,
        default=5000,
        min_value=1,
        max_value=1_000_000,
        description="the most active ads this router imports from one peer",
    )
)
register_setting(
    SettingDefinition(
        name=IMPORT_PAGE,
        type=int,
        default=200,
        min_value=1,
        max_value=500,
        description="feed events one read of a peer's feed asks for",
    )
)
register_setting(
    SettingDefinition(
        name=FEED_MAX_BYTES,
        type=int,
        default=4 * 1024 * 1024,
        min_value=64 * 1024,
        max_value=64 * 1024 * 1024,
        description="the largest feed page read from a peer",
    )
)

IRX_IMPORT_REFUSALS = CounterVec(
    "hyperdjango_marketplace_irx_import_refusals_total",
    "Peer feed events refused, by reason (loop, hop_limit, route_leak, "
    "signature, bounds, clock, expiry, peer_cap …)",
    ["reason"],
)

IRX_IMPORT_FAILURES = CounterVec(
    "hyperdjango_marketplace_irx_import_failures_total",
    "Peer pulls that failed, by reason (outbound: the feed did not answer, "
    "refused: its page broke a rule, internal: anything else — logged)",
    ["reason"],
)

IRX_IMPORT_LAG = Gauge(
    "hyperdjango_marketplace_irx_import_lag_seconds",
    "The longest time since an imported peer's feed was last read",
)

IRX_IMPORT_TICKS = CounterVec(
    "hyperdjango_marketplace_irx_import_ticks_total",
    "Imported ads' spot ticks, by what became of them (posted, skipped)",
    ["result"],
)

SPOT_LOCK_TTL = timedelta(seconds=60)
SPOT_CEILING_FACTOR = Decimal(2)
"""An imported offer's spot ceiling: its customer price times this."""

IRX_IMPORTS = CounterVec(
    "hyperdjango_marketplace_irx_imports_total",
    "Peer feed events taken, by what they did (active, refreshed, quarantined, "
    "refused, stale, withdrawn, expired, resync: a snapshot resync began)",
    ["result"],
)


class AdRefused(ValueError):
    """An ad that does not verify or breaks a bound — ``reason`` its name."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


def _retention_days(text: str, what: str) -> int:
    """``bounded:<days>``'s days: ASCII digits, 1 to
    :data:`RETENTION_DAYS_MAX` (``"²".isdigit()`` is true and ``int`` of it
    is not a number)."""
    if not text.isascii() or not text.isdigit() or len(text) > 4:
        raise AdRefused("bounds", what)
    days = int(text)
    if not 1 <= days <= RETENTION_DAYS_MAX:
        raise AdRefused("bounds", f"{what}: 1 to {RETENTION_DAYS_MAX}")
    return days


class AdUnmapped(LookupError):
    """An ad that verified but names what this router cannot map."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


class AliasRefused(ValueError):
    """A model alias that cannot be set as stated (400)."""


register_exception_status(AliasRefused, 400, safe_detail=True)


# ── Reading an ad ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AdPrice:
    metric: str
    amount: Decimal
    per: Decimal
    unit: str


@dataclass(frozen=True, slots=True)
class AdPredicate:
    """A platform predicate as an ad states its definition."""

    code: str
    phase: PredicatePhase
    attributes: tuple[tuple[str, tuple[str, ...]], ...]
    tokens_in_from: int | None
    tokens_in_until: int | None
    priority: int


@dataclass(frozen=True, slots=True)
class AdOverride:
    """A customer price the ad states under a platform predicate."""

    metric: str
    amount: Decimal
    per: Decimal
    predicate: AdPredicate


@dataclass(frozen=True, slots=True)
class AdPromises:
    training_use: TrainingUse
    prompt_retention: PromptRetention
    retention_days: int | None
    operator_jurisdiction: str
    moderation: Moderation
    regions: tuple[str, ...]
    certifications: tuple[str, ...]
    parameters: tuple[str, ...]
    context_limit: int | None
    max_output: int | None
    attested: Mapping[str, tuple[Attestation, str]] = field(default_factory=dict)
    """claim → (level above ``self``, evidence URL), as the ad states it."""
    attested_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class AdSpot:
    """The origin's spot tick an ad carries: a price per metric, from
    ``effective_at`` until ``expires_at``."""

    tick_seq: int
    effective_at: datetime
    expires_at: datetime
    prices: Mapping[str, Decimal]


@dataclass(frozen=True, slots=True)
class ParsedAd:
    """An ad as :func:`parse_ad` read it."""

    ad_id: str
    origin: str
    seq: int
    issued_at: datetime
    expires_at: datetime
    canonical: str
    mode: str
    tier: str
    currency: str
    prices: tuple[AdPrice, ...]
    promises: AdPromises
    digest: str
    spot: AdSpot | None = None
    overrides: tuple[AdOverride, ...] = ()


def _text(value: JSONValue, what: str, limit: int = TEXT_MAX) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= limit
        or not value.isprintable()
    ):
        raise AdRefused("bounds", f"{what}: printable text of 1 to {limit} characters")
    return value


def _decimal(value: JSONValue, what: str, *, positive: bool = False) -> Decimal:
    if not isinstance(value, str):
        raise AdRefused("bounds", f"{what}: a decimal string")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise AdRefused("bounds", f"{what}: a decimal string") from None
    if not amount.is_finite() or amount < 0 or (positive and amount == 0):
        raise AdRefused(
            "bounds",
            f"{what}: a finite {'positive' if positive else 'non-negative'} decimal",
        )
    if amount.adjusted() >= LEDGER_DIGITS - LEDGER_SCALE:
        raise AdRefused("bounds", f"{what}: too large for the ledger")
    if amount.as_tuple().exponent < -LEDGER_SCALE:
        raise AdRefused("bounds", f"{what}: at most {LEDGER_SCALE} decimal places")
    return amount


def _instant(value: JSONValue, what: str) -> datetime:
    text = _text(value, what, 40)
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        raise AdRefused("bounds", f"{what}: an RFC 3339 instant") from None
    if at.tzinfo is None:
        raise AdRefused("bounds", f"{what}: an instant with its offset")
    return at


def _claim(attributes: Mapping[str, JSONValue], name: str) -> JSONValue:
    held = attributes.get(name)
    return held.get("v") if isinstance(held, dict) else None


def _whole(value: JSONValue, what: str) -> int | None:
    if value is None:
        return None
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 0 < value <= QUANTITY_MAX
    ):
        raise AdRefused("bounds", f"{what}: a positive whole number")
    return value


def _attested(attributes: Mapping[str, JSONValue], claim: str) -> JSONValue:
    held = attributes.get(claim)
    return held if isinstance(held, dict) else None


def _claims_attested(
    attributes: Mapping[str, JSONValue], certifications: Sequence[str]
) -> tuple[dict[str, tuple[Attestation, str]], datetime | None]:
    """The claims the ad says are attested above ``self``, with evidence."""
    found: dict[str, tuple[Attestation, str]] = {}
    until: datetime | None = None

    def level_of(raw: JSONValue) -> Attestation:
        try:
            return Attestation(raw if isinstance(raw, str) else "")
        except ValueError:
            raise AdRefused("bounds", f"attestation {str(raw)[:40]!r}") from None

    def take(claim: str, level: Attestation, evidence: JSONValue) -> None:
        if level is not Attestation.SELF and isinstance(evidence, str):
            found[claim] = (level, evidence[:TEXT_MAX])

    for name in (TRAINING_USE, PROMPT_RETENTION):
        held = _attested(attributes, name)
        if held is not None and "att" in held:
            take(name, level_of(held["att"]), held.get("evidence"))
            if "until" in held:
                stated = _instant(held["until"], f"{name} until")
                until = stated if until is None else min(until, stated)
    certs = _attested(attributes, "certifications")
    if certs is not None and isinstance(certs.get("att"), dict):
        levels = certs["att"]
        evidence = certs.get("evidence")
        for code in certifications:
            if code in levels:
                take(
                    f"cert:{code}",
                    level_of(levels[code]),
                    evidence.get(code) if isinstance(evidence, dict) else None,
                )
        if "until" in certs:
            stated = _instant(certs["until"], "certifications until")
            until = stated if until is None else min(until, stated)
    return found, until


def _promises(attributes: JSONValue) -> AdPromises:
    if not isinstance(attributes, dict):
        raise AdRefused("bounds", "attributes: an object")
    try:
        training = TrainingUse(_claim(attributes, "training_use"))
        retention_text = _text(
            _claim(attributes, "prompt_retention"), "prompt_retention", 40
        )
        kind, _, days = retention_text.partition(":")
        retention = PromptRetention(kind)
        moderation = Moderation(
            _claim(attributes, "moderation") or Moderation.NONE.value
        )
    except ValueError as exc:
        raise AdRefused("bounds", f"attributes: {exc}") from None
    retention_days: int | None = None
    if days:
        retention_days = _retention_days(days, "prompt_retention: bounded:<days>")
    regions = _claim(attributes, "processing_regions")
    if not isinstance(regions, list) or not 0 < len(regions) <= MAX_REGIONS:
        raise AdRefused("bounds", f"processing_regions: 1 to {MAX_REGIONS}")
    certifications = _claim(attributes, "certifications") or []
    parameters = _claim(attributes, "supported_parameters") or []
    if not isinstance(certifications, list) or len(certifications) > MAX_PARAMETERS:
        raise AdRefused("bounds", "certifications: a list")
    if not isinstance(parameters, list) or len(parameters) > MAX_PARAMETERS:
        raise AdRefused("bounds", f"supported_parameters: at most {MAX_PARAMETERS}")
    jurisdiction = _text(_claim(attributes, "operator_jurisdiction"), "jurisdiction", 2)
    cert_codes = tuple(_text(c, "certification", 64) for c in certifications)
    attested, attested_until = _claims_attested(attributes, cert_codes)
    return AdPromises(
        training_use=training,
        prompt_retention=retention,
        retention_days=retention_days,
        operator_jurisdiction=jurisdiction,
        moderation=moderation,
        regions=tuple(_text(r, "region", 64) for r in regions),
        certifications=cert_codes,
        parameters=tuple(_text(p, "parameter", 64) for p in parameters),
        context_limit=_whole(_claim(attributes, "context_limit"), "context_limit"),
        max_output=_whole(_claim(attributes, "max_output"), "max_output"),
        attested=attested,
        attested_until=attested_until,
    )


def parse_ad(payload: JSONValue, *, origin: str, at: datetime) -> ParsedAd:
    """``payload`` read strictly as an ad of ``origin`` at ``at`` (module
    docstring) — every bound refused by name (:class:`AdRefused`)."""
    if not isinstance(payload, dict):
        raise AdRefused("bounds", "an ad is an object")
    version = payload.get("irx")
    if not isinstance(version, str) or version.split(".", 1)[0] != "1":
        raise AdRefused("version", f"IRX version {version!r} is not 1.x")
    if payload.get("origin") != origin:
        raise AdRefused("chain", f"the ad's origin is not {origin}")
    ad_id = _text(payload.get("ad_id"), "ad_id", 200)
    if not ad_id.startswith(f"{origin}/ad/"):
        raise AdRefused("bounds", "ad_id: under its origin")
    seq = payload.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 < seq < SEQ_LIMIT:
        raise AdRefused("bounds", "seq: a positive whole number")
    issued = _instant(payload.get("issued_at"), "issued_at")
    expires = _instant(payload.get("expires_at"), "expires_at")
    if issued > at + CLOCK_SKEW:
        raise AdRefused("clock", "issued_at is in the future")
    if expires <= at or expires - issued > MAX_AD_LIFETIME:
        raise AdRefused("expiry", "expired, or living more than 24 h")
    model = payload.get("model")
    if not isinstance(model, dict):
        raise AdRefused("bounds", "model: an object")
    currency = _text(payload.get("currency"), "currency", 3)
    if currency not in PRICED_CURRENCIES:
        raise AdRefused("currency", f"{currency} is not priced here")
    prices_doc = payload.get("prices")
    if not isinstance(prices_doc, list) or not 0 < len(prices_doc) <= MAX_PRICES:
        raise AdRefused("bounds", f"prices: 1 to {MAX_PRICES}")
    prices: list[AdPrice] = []
    for item in prices_doc:
        if not isinstance(item, dict):
            raise AdRefused("bounds", "a price is an object")
        prices.append(
            AdPrice(
                metric=_text(item.get("metric"), "metric", 100),
                amount=_decimal(item.get("amount"), "amount"),
                per=_decimal(item.get("per", "1"), "per", positive=True),
                unit=_text(item.get("unit"), "unit", 32) if "unit" in item else "",
            )
        )
    if len({p.metric for p in prices}) != len(prices):
        raise AdRefused("bounds", "a metric priced twice")
    spot = _spot(payload.get("spot"), {p.metric for p in prices}, expires)
    overrides = _overrides(payload.get("overrides"), {p.metric for p in prices})
    content = {
        k: v
        for k, v in payload.items()
        if k not in ("seq", "issued_at", "expires_at", "spot")
    }
    return ParsedAd(
        ad_id=ad_id,
        origin=origin,
        seq=seq,
        issued_at=issued,
        expires_at=expires,
        canonical=_text(model.get("canonical"), "model", 200),
        mode=_text(payload.get("mode"), "mode", 32),
        tier=_text(payload.get("tier"), "tier", 32),
        currency=currency,
        prices=tuple(prices),
        promises=_promises(payload.get("attributes")),
        digest=content_digest(content),
        spot=spot,
        overrides=overrides,
    )


def _bound(value: JSONValue, what: str) -> int | None:
    if value is None:
        return None
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 0 <= value <= QUANTITY_MAX
    ):
        raise AdRefused("bounds", f"{what}: a whole number or null")
    return value


def _predicate(doc: JSONValue) -> AdPredicate:
    if not isinstance(doc, dict):
        raise AdRefused("bounds", "an override's predicate is an object")
    try:
        phase = PredicatePhase(_text(doc.get("phase"), "predicate phase", 16))
    except ValueError:
        raise AdRefused("bounds", "predicate phase: not one") from None
    attributes = doc.get("attributes")
    if not isinstance(attributes, dict) or len(attributes) > MAX_PREDICATE_ATTRIBUTES:
        raise AdRefused("bounds", "predicate attributes: a small object")
    pairs: list[tuple[str, tuple[str, ...]]] = []
    for code, values in attributes.items():
        if (
            not isinstance(values, list)
            or not 0 < len(values) <= MAX_ATTRIBUTE_VALUES
            or not all(isinstance(v, str) and 0 < len(v) <= 100 for v in values)
        ):
            raise AdRefused("bounds", "predicate attribute values: 1 to 32 texts")
        pairs.append((_text(code, "predicate attribute", 100), tuple(sorted(values))))
    priority = doc.get("priority")
    if (
        not isinstance(priority, int)
        or isinstance(priority, bool)
        or not -PRIORITY_MAX <= priority <= PRIORITY_MAX
    ):
        raise AdRefused("bounds", "predicate priority: a whole number")
    return AdPredicate(
        code=_text(doc.get("code"), "predicate code", 100),
        phase=phase,
        attributes=tuple(sorted(pairs)),
        tokens_in_from=_bound(doc.get("tokens_in_from"), "tokens_in_from"),
        tokens_in_until=_bound(doc.get("tokens_in_until"), "tokens_in_until"),
        priority=priority,
    )


def _overrides(doc: JSONValue, metrics: set[str]) -> tuple[AdOverride, ...]:
    """An ad's overrides, bounds checked — each under a predicate, on a
    metric the ad prices, one per (predicate, metric)."""
    if doc is None:
        return ()
    if not isinstance(doc, list) or not 0 < len(doc) <= MAX_OVERRIDES:
        raise AdRefused("bounds", f"overrides: 1 to {MAX_OVERRIDES}")
    found: list[AdOverride] = []
    for item in doc:
        if not isinstance(item, dict):
            raise AdRefused("bounds", "an override is an object")
        metric = _text(item.get("metric"), "override metric", 100)
        if metric not in metrics:
            raise AdRefused("bounds", "an override of a metric the ad does not price")
        found.append(
            AdOverride(
                metric=metric,
                amount=_decimal(item.get("amount"), "override amount"),
                per=_decimal(item.get("per", "1"), "override per", positive=True),
                predicate=_predicate(item.get("predicate")),
            )
        )
    keys = {(o.predicate.code, o.metric) for o in found}
    if len(keys) != len(found):
        raise AdRefused("bounds", "a metric overridden twice under one predicate")
    return tuple(found)


def _spot(doc: JSONValue, metrics: set[str], ad_ends: datetime) -> AdSpot | None:
    """An ad's spot tick, bounds checked — prices only metrics the ad
    prices, ends no later than the ad."""
    if doc is None:
        return None
    if not isinstance(doc, dict):
        raise AdRefused("bounds", "spot: an object")
    seq = doc.get("tick_seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 < seq < SEQ_LIMIT:
        raise AdRefused("bounds", "spot tick_seq: a positive whole number")
    prices_doc = doc.get("prices")
    if not isinstance(prices_doc, dict) or not 0 < len(prices_doc) <= MAX_PRICES:
        raise AdRefused("bounds", f"spot prices: 1 to {MAX_PRICES}")
    prices: dict[str, Decimal] = {}
    for metric, amount in prices_doc.items():
        if metric not in metrics:
            raise AdRefused("bounds", "spot prices a metric the ad does not")
        prices[metric] = _decimal(amount, f"spot {metric}")
    effective = _instant(doc.get("effective_at"), "spot effective_at")
    ends = _instant(doc.get("expires_at"), "spot expires_at")
    if not effective < ends <= ad_ends + MAX_AD_LIFETIME:
        raise AdRefused("bounds", "spot: effective before it ends")
    return AdSpot(seq, effective, ends, prices)


# ── What a chain promises and costs here ─────────────────────────────────────


def _retention_rank(kind: PromptRetention, days: int | None) -> tuple[int, int]:
    return RETENTION_ORDER.index(kind), days or 0


def _downgrade(p: AdPromises, hop: Hop) -> tuple[AdPromises, set[str]]:
    """``p`` after ``hop``'s downgrade, and the claims it touched — refused
    (``attribute_upgrade``) when it would strengthen one."""
    touched: set[str] = set()
    changes: dict[str, object] = {}
    for name, value in hop.downgrade.items():
        if name == TRAINING_USE:
            try:
                use = TrainingUse(value if isinstance(value, str) else "")
            except ValueError:
                raise AdRefused("bounds", "downgrade training_use") from None
            if TRAINING_ORDER.index(use) < TRAINING_ORDER.index(p.training_use):
                raise AdRefused("attribute_upgrade", f"{hop.router}: training_use")
            changes["training_use"] = use
            touched.add(TRAINING_USE)
        elif name == PROMPT_RETENTION:
            text = _text(value, "downgrade prompt_retention", 40)
            kind_text, _, days_text = text.partition(":")
            try:
                kind = PromptRetention(kind_text)
            except ValueError:
                raise AdRefused("bounds", "downgrade prompt_retention") from None
            days = (
                _retention_days(days_text, "downgrade prompt_retention days")
                if days_text
                else None
            )
            if _retention_rank(kind, days) < _retention_rank(
                p.prompt_retention, p.retention_days
            ):
                raise AdRefused("attribute_upgrade", f"{hop.router}: prompt_retention")
            changes["prompt_retention"] = kind
            changes["retention_days"] = days
            touched.add(PROMPT_RETENTION)
        elif name == "processing_regions":
            if not isinstance(value, list) or len(value) > MAX_REGIONS:
                raise AdRefused("bounds", "downgrade processing_regions")
            added = [_text(r, "region", 64) for r in value]
            regions = (*p.regions, *(r for r in added if r not in p.regions))
            if len(regions) > MAX_REGIONS:
                raise AdRefused("bounds", f"more than {MAX_REGIONS} regions")
            changes["regions"] = regions
        elif name == "certifications":
            if not isinstance(value, list):
                raise AdRefused("bounds", "downgrade certifications")
            kept = tuple(_text(c, "certification", 64) for c in value)
            if not set(kept) <= set(p.certifications):
                raise AdRefused("attribute_upgrade", f"{hop.router}: certifications")
            changes["certifications"] = kept
            touched.update(f"cert:{c}" for c in p.certifications if c not in kept)
        else:
            raise AdRefused("bounds", f"a downgrade of {name[:40]!r}")
    return replace(p, **changes), touched


def effective_promises(
    chain_promises: AdPromises,
    hops: Sequence[Hop],
    tier: PeerTier,
    at: datetime,
) -> tuple[AdPromises, Attested]:
    """What an ad of ``chain_promises`` passed through ``hops`` promises
    here at ``at``, sent by a peer of ``tier`` (module docstring): the
    promises, and the attestation this router accepts for them — none when
    the ad states no lapse for its attested claims, or one already past
    (attested claims lapse; the lapse is the ad's, stable across refreshes)."""
    p = chain_promises
    touched: set[str] = set()
    for hop in hops:
        p, more = _downgrade(p, hop)
        touched |= more
    cap = ATTESTATION_ORDER.index(TRUST_CAP[tier])
    levels: dict[str, str] = {}
    evidence: dict[str, str] = {}
    claims = {TRAINING_USE, PROMPT_RETENTION, *(f"cert:{c}" for c in p.certifications)}
    for claim, (level, url) in p.attested.items():
        if claim not in claims or claim in touched:
            continue
        accepted = ATTESTATION_ORDER[min(ATTESTATION_ORDER.index(level), cap)]
        if accepted is Attestation.SELF:
            continue
        try:
            check_evidence(url)
        except AttestationRefused:
            continue
        levels[claim] = accepted.value
        evidence[claim] = url
    if not levels or p.attested_until is None or p.attested_until <= at:
        return p, Attested({}, {}, None)
    return p, Attested(levels, evidence, p.attested_until)


def path_owed(amount: Decimal, hops: Sequence[Hop]) -> Decimal:
    """What the last router on ``hops`` bills for ``amount`` at the origin:
    each hop's markup applied in path order, rounded to the ledger's scale
    after each — as each transit's own card rounds what it bills — so the
    fold here equals the bill there exactly."""
    owed = amount
    for hop in hops:
        owed = quantize_for_ledger(
            owed * Decimal(10_000 + hop.markup_bps) / Decimal(10_000)
        )
    return owed


# ── Mapping ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Mapped:
    model: CatalogModel
    mode: FulfillmentMode
    tier: ServiceTier
    region_ids: tuple[int, ...]
    predicate_ids: Mapping[str, int] = field(default_factory=dict)
    """This router's predicate for each code the ad's overrides name."""


def same_predicate(row: Predicate, stated: AdPredicate) -> bool:
    """Whether this router's predicate ``row`` is the platform predicate the
    ad states: platform-owned, naming nothing of a router's own, and the
    same definition."""
    return (
        row.owner_provider_id is None
        and row.listing_id is None
        and row.model_id is None
        and row.mode_id is None
        and row.tier_id is None
        and row.window_id is None
        and not row.customer_allow
        and not row.customer_deny
        and not row.offer_require
        and not row.offer_forbid
        and row.phase is stated.phase
        and tuple(sorted((k, tuple(sorted(v))) for k, v in row.attributes.items()))
        == stated.attributes
        and row.tokens_in_from == stated.tokens_in_from
        and row.tokens_in_until == stated.tokens_in_until
        and row.priority == stated.priority
    )


async def _mapped(
    peer: PeerRouter, ad: ParsedAd, promises: AdPromises, db: Database
) -> Mapped:
    """What ``ad`` names, as this router's rows — or :class:`AdUnmapped`."""
    alias = (
        await CatalogModelAlias.objects.using(db)
        .filter(peer_id=peer.id, peer_model=ad.canonical)
        .first()
    ) or (
        await CatalogModelAlias.objects.using(db)
        .filter(peer_id=None, peer_model=ad.canonical)
        .first()
    )
    model = (
        await CatalogModel.objects.using(db).filter(id=alias.model_id).first()
        if alias is not None
        else await CatalogModel.objects.using(db).filter(slug=ad.canonical).first()
    )
    if model is None:
        raise AdUnmapped("model", f"no catalog model for {ad.canonical!r}")
    mode = await FulfillmentMode.objects.using(db).filter(code=ad.mode).first()
    tier = await ServiceTier.objects.using(db).filter(code=ad.tier).first()
    if mode is None or tier is None:
        raise AdUnmapped("mode_tier", f"mode {ad.mode!r} / tier {ad.tier!r}")
    if mode.requires_reservation:
        raise AdUnmapped(
            "mode_tier", f"mode {ad.mode!r} sells reserved capacity (not federated)"
        )
    for price in ad.prices:
        try:
            metric_of(price.metric)
        except UnknownMetric:
            raise AdUnmapped("metric", f"unknown metric {price.metric!r}") from None
    regions = {
        r.code: r.id
        for r in await Region.objects.using(db)
        .filter(code__in=list(promises.regions))
        .all()
    }
    missing = [r for r in promises.regions if r not in regions]
    if missing:
        raise AdUnmapped("region", f"unregistered region(s) {missing[:5]}")
    predicate_ids: dict[str, int] = {}
    for override in ad.overrides:
        stated = override.predicate
        row = (
            await Predicate.objects.using(db)
            .filter(owner_provider_id__isnull=True, code=stated.code)
            .first()
        )
        if row is None or not same_predicate(row, stated):
            raise AdUnmapped(
                "predicate",
                f"no platform predicate {stated.code!r} defined as the ad states it",
            )
        predicate_ids[stated.code] = row.id
    return Mapped(
        model,
        mode,
        tier,
        tuple(regions[r] for r in promises.regions),
        predicate_ids,
    )


# ── Rows ─────────────────────────────────────────────────────────────────────


def _inference_base(peer: PeerRouter) -> str:
    endpoints = peer.identity_doc.get("endpoints")
    url = endpoints.get("inference") if isinstance(endpoints, dict) else None
    if not isinstance(url, str):
        return peer.base_url
    return url.removesuffix(CHAT_SUFFIX)


async def _listing(
    provider: Provider, model: CatalogModel, ad: ParsedAd, db: Database
) -> Listing:
    """The peer provider's listing of ``ad`` — one per ad lineage (a peer
    advertising one model twice sells two products), its ``provider_ref``
    the peer's own model id, what a forwarded request names upstream."""
    held = (
        await Listing.objects.using(db)
        .filter(
            provider_id=provider.id,
            model_id=model.id,
            provider_ref=ad.canonical,
            lineage=ad.ad_id,
        )
        .first()
    )
    if held is not None:
        return held
    listing = Listing(
        provider_id=provider.id,
        model_id=model.id,
        provider_ref=ad.canonical,
        lineage=ad.ad_id,
        display_name=f"{model.slug} via {provider.slug}"[:200],
        state=ListingState.ACTIVE,
    )
    await listing.save(db=db)
    return listing


async def _deployment(
    listing: Listing, region_id: int, base_url: str, db: Database
) -> Deployment:
    held = (
        await Deployment.objects.using(db)
        .filter(listing_id=listing.id, region_id=region_id)
        .first()
    )
    if held is not None:
        return held
    deployment = Deployment(
        listing_id=listing.id, region_id=region_id, base_url=base_url
    )
    await deployment.save(db=db)
    return deployment


def _policy_spec(p: AdPromises, mapped: Mapped, unknown: set[str]) -> PolicySpec:
    """The deployment's promises — a certification or parameter this
    router's registry does not hold is dropped (a weaker promise: a customer
    requiring it is not routed here, never wrongly routed)."""
    return PolicySpec(
        training_use=p.training_use,
        prompt_retention=p.prompt_retention,
        retention_days=p.retention_days,
        operator_jurisdiction=p.operator_jurisdiction,
        processing_region_ids=mapped.region_ids,
        moderation=p.moderation,
        certifications=tuple(
            c for c in p.certifications if cert_code(c) not in unknown
        ),
        supported_parameters=tuple(
            q for q in p.parameters if param_code(q) not in unknown
        ),
        context_limit=p.context_limit,
        max_output=p.max_output,
    )


def _same_policy(
    held: DeploymentPolicy | None, spec: PolicySpec, attested: Attested
) -> bool:
    return held is not None and (
        held.training_use,
        held.prompt_retention,
        held.retention_days,
        held.operator_jurisdiction,
        tuple(held.processing_region_ids),
        held.moderation,
        tuple(sorted(held.certifications)),
        tuple(sorted(held.supported_parameters)),
        held.context_limit,
        held.max_output,
        held.attestation,
        held.evidence,
        held.attested_until,
    ) == (
        spec.training_use,
        spec.prompt_retention,
        spec.retention_days,
        spec.operator_jurisdiction,
        spec.processing_region_ids,
        spec.moderation,
        tuple(sorted(spec.certifications)),
        tuple(sorted(spec.supported_parameters)),
        spec.context_limit,
        spec.max_output,
        dict(attested.levels),
        dict(attested.evidence),
        attested.until,
    )


def _card_prices(
    ad: ParsedAd, hops: Sequence[Hop], markup_bps: int
) -> tuple[MetricPrice, ...]:
    """The imported card's base prices: the peer is owed the origin's price
    along the path (:func:`path_owed`), the customer charged that times ours
    — each at the ledger's scale."""
    ours = Decimal(10_000 + markup_bps) / Decimal(10_000)
    prices: list[MetricPrice] = []
    for p in ad.prices:
        owed = path_owed(p.amount, hops)
        prices.append(
            MetricPrice(
                metric=p.metric,
                amount=quantize_for_ledger(owed * ours),
                per=p.per,
                unit=p.unit,
                provider_amount=owed,
            )
        )
    return tuple(prices)


def _card(
    ad: ParsedAd, hops: Sequence[Hop], markup_bps: int, predicate_ids: Mapping[str, int]
) -> CardSpec:
    """The imported offer's card: its base prices and, under this router's
    own predicate of each code, every override the ad states — owed and
    charged as a base price is."""
    ours = Decimal(10_000 + markup_bps) / Decimal(10_000)
    overrides: list[OverrideSpec] = []
    for o in ad.overrides:
        owed = path_owed(o.amount, hops)
        predicate_id = predicate_ids[o.predicate.code]
        overrides.append(
            OverrideSpec(
                predicate_id,
                o.metric,
                quantize_for_ledger(owed * ours),
                PriceParty.CUSTOMER,
                o.per,
            )
        )
        overrides.append(
            OverrideSpec(predicate_id, o.metric, owed, PriceParty.PROVIDER, o.per)
        )
    return CardSpec(
        name="irx",
        currency=ad.currency,
        prices=_card_prices(ad, hops, markup_bps),
        overrides=tuple(overrides),
    )


async def _close(
    provider: Provider, offer_id: int | None, why: str, db: Database
) -> None:
    if offer_id is None:
        return
    live = await Offer.objects.using(db).filter(id=offer_id).current().first()
    if live is not None:
        await close_offer(provider, offer_id, at=None, by=None, reason=why, db=db)


async def _materialize(
    peer: PeerRouter,
    provider: Provider,
    taken: Taken,
    mapped: Mapped,
    held: ImportedAd | None,
    at: datetime,
    db: Database,
) -> tuple[int, int, int, bool]:
    """``taken``'s rows here (module docstring): its listing, deployment,
    promises and offer — the ids, and whether it was a pure refresh."""
    ad = taken.ad
    listing = await _listing(provider, mapped.model, ad, db)
    deployment = await _deployment(
        listing, mapped.region_ids[0], _inference_base(peer), db
    )
    codes = [
        *(cert_code(c) for c in taken.promises.certifications),
        *(param_code(p) for p in taken.promises.parameters),
    ]
    unknown = set(
        (await registry_covering(codes, db, mapped.region_ids)).missing(codes)
    )
    spec = _policy_spec(taken.promises, mapped, unknown)
    attested = Attested(
        {c: v for c, v in taken.attested.levels.items() if c not in unknown},
        {c: v for c, v in taken.attested.evidence.items() if c not in unknown},
        taken.attested.until,
    )
    if not attested.levels:
        attested = Attested({}, {}, None)
    current_policy = (
        await DeploymentPolicy.objects.using(db)
        .filter(deployment_id=deployment.id)
        .current(at)
        .first()
    )
    if not _same_policy(current_policy, spec, attested):
        await declare_imported_policy(provider, deployment.id, spec, attested, db=db)
    offer_id = None if held is None else held.offer_id
    live = (
        None
        if offer_id is None
        else await Offer.objects.using(db).filter(id=offer_id).current(at).first()
    )
    refreshed = (
        held is not None
        and held.state is ImportState.ACTIVE
        and held.digest == taken.digest
        and live is not None
    )
    if not refreshed:
        await _close(provider, offer_id, "re-advertised", db)
        offer = await publish_offer(
            provider,
            OfferSpec(
                listing_id=listing.id,
                mode=mapped.mode.code,
                tier=mapped.tier.code,
                cards=(
                    _card(
                        ad,
                        taken.chain.hops,
                        peer.import_markup_bps,
                        mapped.predicate_ids,
                    ),
                ),
                deployment_id=deployment.id,
            ),
            by=None,
            db=db,
        )
        offer_id = offer.id
    return listing.id, deployment.id, offer_id, refreshed


# ── Spot ─────────────────────────────────────────────────────────────────────


def _spot_rule(prices: Sequence[MetricPrice], metrics: Sequence[str]) -> SpotPolicySpec:
    """The push policy an imported offer's ticks post under (module
    docstring)."""
    customer = {p.metric: p.amount for p in prices}
    return SpotPolicySpec(
        metrics=tuple(sorted(metrics)),
        floor={m: Decimal(0) for m in metrics},
        ceiling={
            m: quantize_for_ledger(customer[m] * SPOT_CEILING_FACTOR) for m in metrics
        },
        max_step_bps=SPOT_MAX_STEP_BPS,
        min_interval=SPOT_MIN_INTERVAL,
        default_ttl=SPOT_MAX_TTL,
        lock_ttl=SPOT_LOCK_TTL,
        mode=SpotMode.PUSH,
    )


async def _post_spot(
    peer: PeerRouter,
    provider: Provider,
    taken: Taken,
    offer_id: int,
    posted: int,
    at: datetime,
    db: Database,
) -> int:
    """Post ``taken``'s spot tick on ``offer_id`` when it is newer than
    ``posted`` and not over (module docstring); the tick seq now posted."""
    spot = taken.ad.spot
    if spot is None or spot.tick_seq <= posted or spot.expires_at <= at:
        return posted
    ours = Decimal(10_000 + peer.import_markup_bps) / Decimal(10_000)
    owed = {m: path_owed(a, taken.chain.hops) for m, a in spot.prices.items()}
    asked = {m: quantize_for_ledger(a * ours) for m, a in owed.items()}
    prices = _card_prices(taken.ad, taken.chain.hops, peer.import_markup_bps)
    try:
        async with db.transaction():
            held = (
                await SpotPolicy.objects.using(db)
                .filter(offer_id=offer_id)
                .current(at)
                .first()
            )
            if held is None or set(held.metrics) != set(asked):
                await set_spot_policy(
                    provider, offer_id, _spot_rule(prices, list(asked)), by=None, db=db
                )
            await post_tick(
                offer_id,
                asked,
                provider_prices=owed,
                ttl=min(spot.expires_at - at, SPOT_MAX_TTL),
                source=SpotMode.PUSH,
                key=f"irx:{peer.id}:{offer_id}:{spot.tick_seq}",
                by=None,
                db=db,
            )
    except (SpotRefused, SpotConflict, SpotTooSoon) as exc:
        IRX_IMPORT_TICKS.inc_tuple(("skipped",))
        logger.info(
            "irx: peer {peer} tick {seq} on offer {offer} skipped: {why}",
            peer=peer.id,
            seq=spot.tick_seq,
            offer=offer_id,
            why=str(exc)[:200],
        )
        return posted
    IRX_IMPORT_TICKS.inc_tuple(("posted",))
    return spot.tick_seq


# ── Taking an event ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Taken:
    """An upsert event that verified and parsed: the chain, the origin's
    ad, what it promises and is attested here, the seq the peer signed it
    under, when it ends and its digest (the origin's content and every
    hop's terms — a re-issue saying the same is a refresh)."""

    chain: Chain
    ad: ParsedAd
    promises: AdPromises
    attested: Attested
    sender_seq: int
    expires_at: datetime
    digest: str


def _ours() -> str:
    host = str(get_setting(HOST))
    return router_id_of(host) if host else ""


async def _unwrap(
    peer: PeerRouter, token: str, at: datetime, db: Database, budget: FetchBudget
) -> Chain:
    """``token`` unwrapped as ``peer`` sent it; a signature the peer's
    recorded keys do not verify refetches its identity once (:func:`~.peers.
    refetch_once`: at most every ``IRX_KEY_REFETCH_SECONDS``, one caller at a
    time) and tries again. Remote signers' identities spend ``budget``."""

    async def keys_for(router_id: str) -> Mapping[str, Ed25519Key]:
        try:
            return await router_keys(router_id, db, budget)
        except (IdentityRefused, OutboundFailed) as exc:
            raise ChainRefused("signature", f"keys of {router_id}: {exc}") from None

    try:
        return await unwrap(
            token, sender=peer.router_id, keys_for=keys_for, at=at, ours=_ours()
        )
    except ChainRefused as exc:
        if exc.reason != "signature":
            raise
        why = await refetch_once(peer.id, db)
        if why:
            raise ChainRefused("signature", f"{exc} ({why})") from None
    return await unwrap(
        token, sender=peer.router_id, keys_for=keys_for, at=at, ours=_ours()
    )


async def _take(
    peer: PeerRouter,
    ad_id: str,
    token: str,
    at: datetime,
    db: Database,
    budget: FetchBudget,
) -> Taken:
    """An upsert event of ``peer``, verified and read — or :class:`AdRefused`."""
    try:
        chain = await _unwrap(peer, token, at, db, budget)
    except ChainRefused as exc:
        raise AdRefused(exc.reason, str(exc).partition(": ")[2]) from None
    ad = parse_ad(chain.ad, origin=chain.origin, at=at)
    if ad.ad_id != ad_id:
        raise AdRefused("bounds", "the feed's ad_id is not the ad's")
    promises, attested = effective_promises(ad.promises, chain.hops, peer.tier, at)
    terms = [
        {
            "router": h.router,
            "markup_bps": h.markup_bps,
            "downgrade": dict(h.downgrade),
            "max_hops_remaining": h.max_hops_remaining,
        }
        for h in chain.hops
    ]
    digest = content_digest(
        {"ad": ad.digest, "hops": terms, "markup": peer.import_markup_bps}
    )
    last = chain.hops[-1] if chain.hops else None
    return Taken(
        chain=chain,
        ad=ad,
        promises=promises,
        attested=attested,
        sender_seq=ad.seq if last is None else last.seq,
        expires_at=ad.expires_at if last is None else last.expires_at,
        digest=digest,
    )


async def _record(
    peer: PeerRouter,
    ad_id: str,
    values: dict[str, JSONValue | ImportState | ExportScope | datetime | None],
    db: Database,
) -> None:
    rows = authority_objects(ImportedAd, _THIS).using(db)
    held = (
        await ImportedAd.objects.using(db).filter(peer_id=peer.id, ad_id=ad_id).first()
    )
    if held is None:
        await rows.bulk_create([ImportedAd(peer_id=peer.id, ad_id=ad_id, **values)])
    else:
        await rows.filter(id=held.id).update(**values)


async def import_event(
    peer: PeerRouter,
    kind: FeedEventKind,
    ad_id: str,
    token: str,
    db: Database,
    *,
    budget: FetchBudget,
) -> ImportState | None:
    """Take one feed event of ``peer`` (module docstring). What the ad now
    is here, or ``None`` when it was ignored (a stale seq)."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    provider = await Provider.objects.using(db).filter(id=peer.provider_id).first()
    if provider is None:
        raise PeerRefused(f"peer {peer.id} is not imported from")
    if not 0 < len(ad_id) <= AD_ID_MAX:
        IRX_IMPORTS.inc_tuple(("refused",))
        IRX_IMPORT_REFUSALS.inc_tuple(("bounds",))
        return ImportState.REFUSED
    held = (
        await ImportedAd.objects.using(db).filter(peer_id=peer.id, ad_id=ad_id).first()
    )
    if kind is FeedEventKind.WITHDRAW:
        try:
            verified = await verify_from_peer(token, peer.id, db)
            notice = verified.json()
        except JwsRefused:
            IRX_IMPORTS.inc_tuple(("refused",))
            return ImportState.REFUSED
        if (
            verified.header.get("typ") != WITHDRAW_TYPE
            or not isinstance(notice, dict)
            or notice.get("ad_id") != ad_id
        ):
            IRX_IMPORTS.inc_tuple(("refused",))
            return ImportState.REFUSED
        if held is not None and held.state is ImportState.ACTIVE:
            await _close(provider, held.offer_id, "withdrawn by the peer", db)
        if held is not None:
            await _record(peer, ad_id, {"state": ImportState.WITHDRAWN}, db)
        IRX_IMPORTS.inc_tuple(("withdrawn",))
        return ImportState.WITHDRAWN
    try:
        taken = await _take(peer, ad_id, token, at, db, budget)
    except (AdRefused, JwsRefused, NotCanonical) as exc:
        IRX_IMPORTS.inc_tuple(("refused",))
        IRX_IMPORT_REFUSALS.inc_tuple(
            (exc.reason if isinstance(exc, AdRefused) else "bounds",)
        )
        refusal = str(exc) if isinstance(exc, AdRefused) else f"bounds: {exc}"
        await _record(
            peer,
            ad_id,
            {
                "origin_router_id": peer.router_id
                if held is None
                else held.origin_router_id,
                "origin_seq": 0 if held is None else held.origin_seq,
                "jws": token[:AD_MAX_BYTES] if held is None else held.jws,
                "state": ImportState.REFUSED if held is None else held.state,
                "refusal": refusal[:200],
                "expires_at": at if held is None else held.expires_at,
            },
            db,
        )
        return ImportState.REFUSED
    ad = taken.ad
    if held is not None and held.sender_seq >= taken.sender_seq:
        IRX_IMPORTS.inc_tuple(("stale",))
        return None
    newest = await (
        ImportedAd.objects.using(db)
        .filter(ad_id=ad_id, origin_router_id=ad.origin)
        .order_by("-origin_seq")
        .values_list("origin_seq", flat=True)
        .first()
    )
    if newest is not None and ad.seq < newest:
        # A transit re-serving a version its origin has since replaced
        # (under a newer hop seq of its own): the origin's seq is the ad's.
        IRX_IMPORTS.inc_tuple(("stale",))
        IRX_IMPORT_REFUSALS.inc_tuple(("stale_origin",))
        return None
    base: dict[str, JSONValue | ImportState | ExportScope | datetime | None] = {
        "origin_router_id": ad.origin,
        "origin_seq": ad.seq,
        "sender_seq": taken.sender_seq,
        "path": list(taken.chain.path),
        "edges_left": taken.chain.edges_left,
        "export_scope": taken.chain.scope,
        "offer_ref": taken.chain.offer_ref,
        "signers": [{"router": r, "kid": k} for r, k in taken.chain.signers],
        "markup_bps": peer.import_markup_bps,
        "peer_model": ad.canonical,
        "jws": token,
        "digest": taken.digest,
        "expires_at": taken.expires_at,
    }
    try:
        mapped = await _mapped(peer, ad, taken.promises, db)
    except AdUnmapped as exc:
        if held is not None and held.state is ImportState.ACTIVE:
            await _close(provider, held.offer_id, "no longer mapped", db)
        await _record(
            peer,
            ad_id,
            {**base, "state": ImportState.QUARANTINED, "refusal": str(exc)[:200]},
            db,
        )
        IRX_IMPORTS.inc_tuple(("quarantined",))
        return ImportState.QUARANTINED
    active = (
        await ImportedAd.objects.using(db)
        .filter(peer_id=peer.id, state=ImportState.ACTIVE)
        .count()
    )
    if (held is None or held.state is not ImportState.ACTIVE) and active >= int(
        get_setting(MAX_ADS_PER_PEER)
    ):
        await _record(
            peer,
            ad_id,
            {**base, "state": ImportState.REFUSED, "refusal": "peer_cap"},
            db,
        )
        IRX_IMPORTS.inc_tuple(("refused",))
        return ImportState.REFUSED
    try:
        async with db.transaction():
            listing_id, deployment_id, offer_id, refreshed = await _materialize(
                peer, provider, taken, mapped, held, at, db
            )
    except (
        AttestationRefused,
        AttributeRefused,
        AttributeUnknown,
        PublishRefused,
        CurrencyRefused,
        IntervalConflictError,
    ) as exc:
        # The ad verified and mapped, but this router's own verbs refuse
        # what it says: nothing of it was written (the savepoint); it waits
        # as quarantined, never wedging the feed behind it.
        if held is not None and held.state is ImportState.ACTIVE:
            await _close(provider, held.offer_id, "refused here", db)
        await _record(
            peer,
            ad_id,
            {
                **base,
                "state": ImportState.QUARANTINED,
                "refusal": f"local: {exc}"[:200],
            },
            db,
        )
        IRX_IMPORTS.inc_tuple(("quarantined",))
        return ImportState.QUARANTINED
    posted = held.spot_seq if held is not None and refreshed else 0
    await _record(
        peer,
        ad_id,
        {
            **base,
            "state": ImportState.ACTIVE,
            "refusal": "",
            "model_id": mapped.model.id,
            "listing_id": listing_id,
            "deployment_id": deployment_id,
            "offer_id": offer_id,
            "spot_seq": await _post_spot(
                peer, provider, taken, offer_id, posted, at, db
            ),
        },
        db,
    )
    IRX_IMPORTS.inc_tuple(("refreshed" if refreshed else "active",))
    return ImportState.ACTIVE


async def _standing_keys(signers: set[str], db: Database) -> dict[str, frozenset[str]]:
    """For each router in ``signers``, the kids that still stand: a peer's
    recorded keys not revoked (none for an ended peer, which is then read as
    a remote router), else the keys its own identity last published
    (every kid, while its identity was never fetched — nothing is known to
    have withdrawn it)."""
    standing: dict[str, frozenset[str]] = {}
    peers = {
        p.router_id: p
        for p in await PeerRouter.objects.using(db)
        .filter(router_id__in=sorted(signers))
        .exclude(state=PeerState.ENDED)
        .all()
    }
    for router_id, peer in peers.items():
        standing[router_id] = frozenset(
            await PeerKey.objects.using(db)
            .filter(peer_id=peer.id, revoked_at__isnull=True)
            .values_list("kid", flat=True)
            .all()
        )
    for remote in (
        await RemoteRouter.objects.using(db)
        .filter(router_id__in=sorted(signers - set(peers)))
        .all()
    ):
        if remote.fetched_at is not None:
            standing[remote.router_id] = frozenset(
                str(jwk.get("kid")) for jwk in remote.public_jwks
            )
    return standing


async def withdraw_revoked(db: Database) -> int:
    """Withdraw every active import any layer of which was signed with a key
    its router has since revoked or stopped publishing — the peer's outer
    layer, a transit's, the origin's (the key may be compromised, so nothing
    it signed stands); how many."""
    active = await ImportedAd.objects.using(db).filter(state=ImportState.ACTIVE).all()
    standing = await _standing_keys(
        {signer["router"] for held in active for signer in held.signers}, db
    )
    done = 0
    for held in active:
        revoked = [
            signer
            for signer in held.signers
            if signer["router"] in standing
            and signer["kid"] not in standing[signer["router"]]
        ]
        if not revoked:
            continue
        peer = await PeerRouter.objects.using(db).filter(id=held.peer_id).first()
        provider = await Provider.objects.using(db).filter(id=peer.provider_id).first()
        async with db.transaction():
            await locked_key(db, IRX_NS, held.peer_id)
            await _close(provider, held.offer_id, "its signing key was revoked", db)
            await _record(
                peer,
                held.ad_id,
                {
                    "state": ImportState.WITHDRAWN,
                    "refusal": f"key_revoked: {revoked[0]['router']} "
                    f"{revoked[0]['kid']}"[:200],
                },
                db,
            )
        IRX_IMPORTS.inc_tuple(("withdrawn",))
        done += 1
    return done


async def remark_imports(db: Database) -> int:
    """Re-take every active import whose card was built with another markup
    than its peer's now (the operator changed it): its card and the hop a
    transit states of it follow at once. How many were re-taken."""
    done = 0
    for peer in (
        await PeerRouter.objects.using(db)
        .filter(state=PeerState.ACTIVE, provider_id__isnull=False)
        .all()
    ):
        stale = (
            await ImportedAd.objects.using(db)
            .filter(peer_id=peer.id, state=ImportState.ACTIVE)
            .exclude(markup_bps=peer.import_markup_bps)
            .all()
        )
        budget = FetchBudget.from_settings()
        for held in stale:
            async with db.transaction():
                await locked_key(db, IRX_NS, peer.id)
                # The same seq again: let it through by forgetting the held
                # seq, as an alias does.
                await (
                    authority_objects(ImportedAd, _THIS)
                    .using(db)
                    .filter(id=held.id)
                    .update(sender_seq=0)
                )
                await _take_event(
                    peer, FeedEventKind.UPSERT, held.ad_id, held.jws, db, budget
                )
            done += 1
    return done


async def expire_imports(db: Database) -> int:
    """Close the offer of every active import whose end passed; how many."""
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    done = 0
    for held in (
        await ImportedAd.objects.using(db)
        .filter(state=ImportState.ACTIVE, expires_at__lte=now)
        .all()
    ):
        peer = await PeerRouter.objects.using(db).filter(id=held.peer_id).first()
        async with db.transaction():
            await locked_key(db, IRX_NS, held.peer_id)
            provider = (
                await Provider.objects.using(db).filter(id=peer.provider_id).first()
            )
            await _close(provider, held.offer_id, "expired: not refreshed", db)
            await _record(peer, held.ad_id, {"state": ImportState.EXPIRED}, db)
        IRX_IMPORTS.inc_tuple(("expired",))
        done += 1
    return done


# ── The pull ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ImportRun:
    peers: int
    events: int
    failures: tuple[str, ...]


async def _position(peer_id: int, db: Database) -> int:
    row = await IrxImportPosition.objects.using(db).filter(peer_id=peer_id).first()
    return 0 if row is None else row.seen


async def _read(peer_id: int, db: Database) -> None:
    """Record that ``peer_id``'s feed was just read and this router is
    current with it (a read that advanced the position, or found nothing
    past it)."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    rows = authority_objects(IrxImportPosition, _THIS).using(db)
    if await IrxImportPosition.objects.using(db).filter(peer_id=peer_id).exists():
        await rows.filter(peer_id=peer_id).update(read_at=at)
    else:
        await rows.bulk_create([IrxImportPosition(peer_id=peer_id, seen=0, read_at=at)])


async def _advance(peer_id: int, seen: int, db: Database) -> None:
    rows = authority_objects(IrxImportPosition, _THIS).using(db)
    if await IrxImportPosition.objects.using(db).filter(peer_id=peer_id).exists():
        await rows.filter(peer_id=peer_id).update(seen=seen)
    else:
        await rows.bulk_create([IrxImportPosition(peer_id=peer_id, seen=seen)])


def _events(doc: JSONValue) -> tuple[list[dict[str, JSONValue]], bool]:
    """A feed page's entries, checked, and its reset flag (the platform's
    ledger page: ``entries``, ``next_after``, ``reset``)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        raise AdRefused("bounds", "a feed page is an object with entries")
    events: list[dict[str, JSONValue]] = []
    for event in doc["entries"]:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("seq"), int)
            or event.get("kind") not in ("upsert", "withdraw")
            or not isinstance(event.get("ad_id"), str)
            or not isinstance(event.get("jws"), str)
        ):
            raise AdRefused("bounds", "a feed event is {seq, kind, ad_id, jws}")
        events.append(event)
    return events, doc.get("reset") is True


async def _get(peer: PeerRouter, path: str) -> JSONValue:
    headers: Sequence[tuple[str, str]] = (("Accept", "application/json"),)
    if peer.import_key:
        headers = (*headers, ("Authorization", f"Bearer {peer.import_key}"))
    answer = await request(
        "GET",
        f"{peer.base_url}{path}",
        policy=target_policy(),
        max_bytes=int(get_setting(FEED_MAX_BYTES)),
        timeout_seconds=30.0,
        headers=headers,
    )
    if answer.status != 200:
        raise AdRefused("feed", f"{path} answered {answer.status}")
    return strict_json(answer.body, "feed")


_DATABASE_DOWN = (OperationalError, InterfaceError)
"""What an event may raise that is the database's failure, not the event's:
the pull stops (and is tried again) instead of refusing the event."""


async def _take_event(
    peer: PeerRouter,
    kind: FeedEventKind,
    ad_id: str,
    token: str,
    db: Database,
    budget: FetchBudget,
) -> None:
    """One event in its own savepoint: whatever it raises — short of the
    database failing — refuses that event (counted ``internal``, logged,
    recorded when its ad id can be), never the feed."""
    try:
        async with db.transaction():
            await import_event(peer, kind, ad_id, token, db, budget=budget)
    except _DATABASE_DOWN:
        raise
    except Exception as exc:  # noqa: BLE001  # blind-except: the event's refusal, by name
        IRX_IMPORTS.inc_tuple(("refused",))
        IRX_IMPORT_REFUSALS.inc_tuple(("internal",))
        logger.warning(
            "irx: an event of {peer} ({ad_id}) was refused: {kind}: {why}",
            peer=peer.router_id,
            ad_id=ad_id[:AD_ID_MAX],
            kind=type(exc).__name__,
            why=str(exc)[:200],
        )
        if (
            0 < len(ad_id) <= AD_ID_MAX
            and not await ImportedAd.objects.using(db)
            .filter(peer_id=peer.id, ad_id=ad_id)
            .exists()
        ):
            at: datetime = await db.query_val("SELECT clock_timestamp()")
            await _record(
                peer,
                ad_id,
                {
                    "origin_router_id": peer.router_id,
                    "origin_seq": 0,
                    "jws": token[:AD_MAX_BYTES],
                    "state": ImportState.REFUSED,
                    "refusal": f"internal: {type(exc).__name__}"[:200],
                    "expires_at": at,
                },
                db,
            )


async def pull_peer(peer: PeerRouter, db: Database) -> int:
    """Take ``peer``'s feed past the position, in seq order, at most
    ``IRX_IMPORT_MAX_PAGES`` pages; how many events. A ``reset``, or a
    first event past the next seq, resyncs from the snapshot."""
    taken = 0
    page = int(get_setting(IMPORT_PAGE))
    budget = FetchBudget.from_settings()
    for _ in range(int(get_setting(MAX_PAGES))):
        after = await _position(peer.id, db)
        events, reset = _events(
            await _get(peer, f"/irx/v1/feed?after={after}&limit={page}")
        )
        if reset or (events and events[0]["seq"] != after + 1):
            IRX_IMPORTS.inc_tuple(("resync",))
            return taken + await resync_peer(peer, db)
        if not events:
            await _read(peer.id, db)
            return taken
        for event in events:
            if event["seq"] != after + 1:
                return taken
            async with db.transaction():
                await locked_key(db, IRX_NS, peer.id)
                if await _position(peer.id, db) != after:
                    return taken
                await _take_event(
                    peer,
                    FeedEventKind(event["kind"]),
                    str(event["ad_id"]),
                    str(event["jws"]),
                    db,
                    budget,
                )
                await _advance(peer.id, after + 1, db)
            after += 1
            taken += 1
        await _read(peer.id, db)
        if len(events) < page:
            return taken
    return taken


async def resync_peer(peer: PeerRouter, db: Database) -> int:
    """Take ``peer``'s snapshot whole: every ad in it imported, every active
    import not in it withdrawn, the feed position at the feed's head as the
    first page stated it (events past it are read from the feed; one the
    snapshot already carried is stale there)."""
    after = 0
    carried: set[str] = set()
    newest = 0
    taken = 0
    page = int(get_setting(IMPORT_PAGE))
    budget = FetchBudget.from_settings()
    for _ in range(int(get_setting(MAX_PAGES))):
        doc = await _get(peer, f"/irx/v1/snapshot?after={after}&limit={page}")
        ads = doc.get("entries") if isinstance(doc, dict) else None
        if not isinstance(ads, list):
            raise AdRefused("bounds", "a snapshot page is an object with entries")
        if after == 0:
            head = doc.get("head")
            if not isinstance(head, int) or isinstance(head, bool) or head < 0:
                raise AdRefused("bounds", "a snapshot states the feed's head")
            newest = head
        for ad in ads:
            if (
                not isinstance(ad, dict)
                or not isinstance(ad.get("jws"), str)
                or not isinstance(ad.get("ad_id"), str)
                or not isinstance(ad.get("seq"), int)
                or isinstance(ad.get("seq"), bool)
            ):
                raise AdRefused("bounds", "a snapshot ad is {seq, ad_id, jws}")
            ad_id = str(ad["ad_id"])
            carried.add(ad_id)
            newest = max(newest, int(ad["seq"]))
            async with db.transaction():
                await locked_key(db, IRX_NS, peer.id)
                await _take_event(
                    peer, FeedEventKind.UPSERT, ad_id, str(ad["jws"]), db, budget
                )
            taken += 1
        if not ads:
            break
        following = doc.get("next_after")
        if (
            not isinstance(following, int)
            or isinstance(following, bool)
            or following <= after
        ):
            raise AdRefused("bounds", "a snapshot page's next_after moves forward")
        after = following
    else:
        raise AdRefused(
            "bounds", "the snapshot is longer than one run reads (IRX_IMPORT_MAX_PAGES)"
        )
    provider = await Provider.objects.using(db).filter(id=peer.provider_id).first()
    for held in (
        await ImportedAd.objects.using(db)
        .filter(peer_id=peer.id, state=ImportState.ACTIVE)
        .all()
    ):
        if held.ad_id in carried:
            continue
        async with db.transaction():
            await locked_key(db, IRX_NS, peer.id)
            await _close(provider, held.offer_id, "not in the peer's snapshot", db)
            await _record(peer, held.ad_id, {"state": ImportState.WITHDRAWN}, db)
    async with db.transaction():
        await locked_key(db, IRX_NS, peer.id)
        await _advance(peer.id, newest, db)
    await _read(peer.id, db)
    return taken


async def pull_one(peer_id: int, db: Database) -> int:
    """Pull one peer now (a wake's, :mod:`.wake`): its feed past the position,
    when it is still an active peer imported from; how many events. A pull
    that fails is left for the minute's run."""
    peer = (
        await PeerRouter.objects.using(db)
        .filter(id=peer_id, state=PeerState.ACTIVE, provider_id__isnull=False)
        .first()
    )
    if peer is None:
        return 0
    events, _failure = await _pull_isolated(peer, db)
    return events


async def _pull_isolated(peer: PeerRouter, db: Database) -> tuple[int, str]:
    """``peer`` pulled on its own: how many events, and why it failed
    (counted, logged) — ``""`` when it did not. Only the database failing
    stops the run."""
    try:
        return await pull_peer(peer, db), ""
    except _DATABASE_DOWN:
        raise
    except Exception as exc:  # noqa: BLE001  # blind-except: one peer's failure, by name
        reason = (
            "outbound"
            if isinstance(exc, OutboundFailed)
            else "refused"
            if isinstance(exc, (AdRefused, JwsRefused))
            else "internal"
        )
        IRX_IMPORT_FAILURES.inc_tuple((reason,))
        logger.warning(
            "irx: the pull of {peer} failed ({reason}): {kind}: {why}",
            peer=peer.router_id,
            reason=reason,
            kind=type(exc).__name__,
            why=str(exc)[:200],
        )
        return 0, f"{peer.router_id}: {exc}"[:200]


async def run_imports(db: Database) -> ImportRun:
    """The sweeps (expired and revoked-key imports closed), then one pull of
    every active peer imported from, each on its own. A peer that fails is
    counted, logged, named and left for the next run."""
    await expire_imports(db)
    await withdraw_revoked(db)
    await remark_imports(db)
    peers = (
        await PeerRouter.objects.using(db)
        .filter(state=PeerState.ACTIVE, provider_id__isnull=False)
        .order_by("id")
        .all()
    )
    events = 0
    failures: list[str] = []
    for peer in peers:
        taken, failure = await _pull_isolated(peer, db)
        events += taken
        if failure:
            failures.append(failure)
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    reads = [
        c.read_at
        for c in await IrxImportPosition.objects.using(db)
        .filter(peer_id__in=[p.id for p in peers])
        .all()
        if c.read_at is not None
    ]
    IRX_IMPORT_LAG.set(int((now - min(reads)).total_seconds()) if reads else 0)
    return ImportRun(len(peers), events, tuple(failures))


# ── Aliases ──────────────────────────────────────────────────────────────────


async def map_alias(
    peer_id: int | None,
    peer_model: str,
    model_slug: str,
    *,
    by: int | None,
    db: Database,
) -> int:
    """Map ``peer_model`` (for ``peer_id``, or every peer) to the catalog
    model ``model_slug``, and re-import every quarantined ad that named it;
    how many became active."""
    text = peer_model.strip()
    if not 0 < len(text) <= 200:
        raise AliasRefused("peer_model: 1 to 200 characters")
    model = await CatalogModel.objects.using(db).filter(slug=model_slug).first()
    if model is None:
        raise AliasRefused(f"no catalog model {model_slug!r}")
    async with db.transaction():
        rows = authority_objects(CatalogModelAlias, _THIS).using(db)
        held = (
            await CatalogModelAlias.objects.using(db)
            .filter(peer_id=peer_id, peer_model=text)
            .first()
        )
        if held is None:
            await rows.bulk_create(
                [CatalogModelAlias(peer_id=peer_id, peer_model=text, model_id=model.id)]
            )
        else:
            await rows.filter(id=held.id).update(model_id=model.id)
        await record_activity(
            "irx.alias",
            EntityRef("irx_alias", 0 if held is None else held.id),
            actor=None if by is None else Actor(id=by, via=ActorVia.SESSION),
            detail={"peer_id": peer_id, "peer_model": text, "model": model_slug},
        )
    waiting = ImportedAd.objects.using(db).filter(
        state=ImportState.QUARANTINED, peer_model=text
    )
    if peer_id is not None:
        waiting = waiting.filter(peer_id=peer_id)
    activated = 0
    for held_ad in await waiting.all():
        peer = await PeerRouter.objects.using(db).filter(id=held_ad.peer_id).first()
        async with db.transaction():
            await locked_key(db, IRX_NS, held_ad.peer_id)
            # The same seq again: let it through by forgetting the held seq.
            await (
                authority_objects(ImportedAd, _THIS)
                .using(db)
                .filter(id=held_ad.id)
                .update(sender_seq=0)
            )
            state = await import_event(
                peer,
                FeedEventKind.UPSERT,
                held_ad.ad_id,
                held_ad.jws,
                db,
                budget=FetchBudget.from_settings(),
            )
        if state is ImportState.ACTIVE:
            activated += 1
    return activated
