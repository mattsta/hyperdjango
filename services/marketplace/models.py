"""The marketplace's tables — catalog, listings, offers, rate cards, the offer index.

Four groups, each with one owner, following the contexts the architecture
names (catalog, marketplace, pricing, and the routing index):

**Catalog** — the platform's taxonomy, written by the operator:
:class:`ServiceTier`, :class:`FulfillmentMode`, :class:`CatalogModel`, and
:class:`Provider`, which makes an ORGANIZATION a seller. A customer buys a
catalog model in a mode and a tier; it never buys a provider.

**Metrics and policy** — :class:`MetricDefinition`, the metric catalog (every
code a usage report or a declared fact may carry: when it is known, whether it
is billable, whether a predicate may match on it), and :class:`Predicate`, the
one kind of rule the marketplace decides with: an offer's scope, an access
rule's reach and a price override's condition are all predicates, decided by
one matcher (:mod:`services.marketplace.policy`), in an input or an output
phase.

**Marketplace** — what a provider publishes onto that catalog:
:class:`Listing` ("Acme serves Llama 3.1 70B"), :class:`Deployment` (where it
runs), :class:`Offer` (what can actually be bought: listing × mode × tier ×
input predicate, for a span of time) and its :class:`AccessRule` rows (who may
buy it). An offer is an interval-ledger row keyed by ``(listing_id, mode_id,
tier_id, predicate_id)``: the database's exclusion constraint holds one offer
at a time per key, whoever writes the table.

**Attributes** — where and how a deployment serves: :class:`Region` and
:class:`RegionGroup` (the operator's registry of processing regions — a
deployment names one, never free text), :class:`AttributeBit` (every
attribute code's bit in the routing mask, allocated in order, at most 512)
and :class:`DeploymentPolicy` (what a deployment promises — training use,
retention, jurisdiction, every region it may process in, certifications,
parameters, limits — a frozen interval ledger per deployment, attested by
the operator claim by claim). Written only by
:mod:`services.marketplace.attributes`; read as masks by
:mod:`services.marketplace.attribute_bits`.

**Pricing** — every price lives in a :class:`RateCard` attached to one offer,
as :class:`RateCardPrice` rows — one per billable metric the card sells
(input tokens, reasoning tokens, seconds of audio, characters, the router's
measured request time …), each in any unit of the metric's dimension with an
optional billing granularity, each for one side of the market
(:class:`PriceParty`: what the customer pays, and optionally the provider's
own list price) under a predicate (``any``, or an override such as
"completion is free when the output was filtered"). No metric is special: a
card is a uniform list of per-metric prices. A card
may be selected by time of week through a :class:`PricingWindow` (its
:class:`WindowSpan` rows are minutes of the local week in the window's zone).
Cards, prices and windows are append-only: a price that changes is a new offer
version with new cards, never an edit of a card an earlier instant was quoted
from.

**Contracts** — :class:`Contract`, the platform's agreement for a scope (the
platform default, a provider, one listing, a customer on one listing): the
take the platform keeps, for a span of time. An interval-ledger row keyed by
its ``scope``, so one contract at a time holds per scope; the one in force at
accept is frozen on the request's snapshot. Its terms may fund a discount
(``provider_funding_bps`` / ``platform_funding_bps``) and say whether the
take is a share of the list or the discounted amount (``take_base``).

**Modifiers** — :class:`Modifier`, a promotion: a percent or fixed discount
on the customer's list amount, scoped to an offer, a listing and/or a
customer, for a span of time, funded by the platform (a ``promo_expense``
line) or by the provider (it is owed less). The promotions in scope at
accept are frozen on the snapshot beside the contract.

**Routing** — :class:`OfferIndex`, one flattened row per routable offer,
rebuilt in the transaction that changes what is routable. The router reads it
by ``(model, mode, tier)`` and the instant; it is derived data, the one table
here that is rewritten.

**Traffic** — what a customer's key asks for and what it used:
:class:`InferenceRequest` (the mutable state of one call),
:class:`RequestSnapshot` (what was frozen at accept: the offer, its listing
and deployment, the mode, the tier and the rate card — append-only, so a
later change to the offer or the listing never reaches a request already in
flight), :class:`Attempt` (routing telemetry, never billable) and
:class:`AttemptTiming` (how each attempt performed, as the router measured
it: telemetry, written through a buffered writer),
:class:`UsageRecord` + :class:`UsageMetric` (usage as it arrives — an
estimate, a stream trailer — one row per known metric code, idempotent by a
natural key, with the output facts on the record) and :class:`UnmappedMetric`
(the codes the catalog does not know, quarantined).

**Client applications** — :class:`ClientApp` (an application a customer
organization registered: the unit its traffic is attributed to) and
:class:`KeyAppBinding` (an organization key bound to one app for a span).
Each request's app is resolved at accept and frozen on its snapshot.
:class:`RoutingPolicy` is a customer's routing policy at the organization,
an app or a key (a frozen interval ledger per scope, written only by
:mod:`services.marketplace.routing`).

**Batch and quota** — :class:`BatchJob` and its :class:`BatchJobItem` rows: a
settlement envelope, each item a request frozen at submission on the batch
offer (a second offer of a listing, in a batch mode, with its own card — no
discount flag anywhere), completed by usage or expired, billed nothing, at
the job's window; the job's state is derived from its items, never stored.
:class:`QuotaPlan` — a named set of limits (in flight, per minute, tokens per
minute, per day); :class:`QuotaGrant` — a plan in force for an
organization's use of one quota pool (a mode's; batch is a pool of its own),
narrowed to a key, a listing or an offer.

**Capacity** — :class:`CapacitySeat` (one request a deployment serves at
once, as the provider declared), :class:`Reservation` (paid concurrency:
seats held by one organization on one offer for a term — a quota grant that
is sold, never a surcharge on tokens), :class:`ReservedSeat` (one seat held,
an interval the database keeps to one reservation at an instant, so
reservations never oversubscribe a deployment) and :class:`ReservationEntry`
(the reservation's balanced three-party bill).

**Ledger** — :class:`Rating` (one rating of one billable usage record) and
:class:`LedgerEntry` (its immutable rated lines: the customer's receivable,
the provider's payable and the platform's revenue, debits equal to credits per
request). Both are append-only and written only by
:mod:`services.marketplace.rating`: a re-rating appends lines that reverse the
previous rating's, it never edits one. An estimate is never billable: it is a
:class:`UsageHold` (an interval, open until the first billable rating closes
it), never a ledger line.

**Issues** — :class:`UsageIssue` (a dispute about a request's final usage:
a provider report after the deadline) and its :class:`IssueStateInterval` rows
(open → accepted / rejected, each with who set it). Written only by
:mod:`services.marketplace.reports`.

**Order book** — :class:`Instrument` (one book: a model, mode, tier and
currency, RATE or CAPACITY with its term, and its immutable price grid),
:class:`BookEvent` (each change of its asks, gapless per instrument, with
the exact values it moved to), :class:`BookSnapshot` (the book as its last
event left it, and when it next changes with no write),
:class:`BookCheckpoint` (the day's first state, where a replay starts) and
:class:`BookFeed` (how far the book job has read the ``mkt-book-inputs``
generation). Written only by :mod:`services.marketplace.book`; the asks are
DERIVED from the offers, cards, spot ticks and seats — nothing here is a
price anyone sells at. :class:`RestingBid` (a standing request that is never
sent: its terms, immutable) and :class:`BidStanding` (where its lifecycle
stands); a bid's lifecycle is ``bid_*`` book events, written under the
instrument's lock by the bid verbs (:mod:`services.marketplace.book_bids`)
and the book job.

There is no price column anywhere but ``RateCardPrice``, no billable quantity
as a column of a request (usage is ``UsageMetric`` rows keyed by metric
code), and no user table: the people are platform accounts, and the parties
are organizations.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from hyperdjango.balances import BalanceCache
from hyperdjango.constraints import Check, Unique
from hyperdjango.enums import Enum
from hyperdjango.expressions import F, Q
from hyperdjango.fields import EncryptedField, HistogramField, create_field
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.journal import JournalBalance
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.orgs import Organization
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE
from hyperdjango.retention import Retention
from hyperdjango.sketch import (
    COST_NANO,
    LATENCY_US,
    TOKENS,
    TPS_MILLI,
    UTIL_BPS,
    ExpHistogram,
)
from hyperdjango.types import JSONValue
from hyperdjango.units import Rounding
from hyperdjango.write_authority import WriteAuthority

QUANTITY_MAX = INTEGER_COLUMN_RANGES["INTEGER"][1]
"""The largest count an INTEGER column holds — the type of every count column
this bounds: a quota's limits, a predicate's token bounds, a corrected report
count, a quarantined quantity. Far above any real request's tokens, calls or
images; a value naming more is refused by name, never stored or overflowed.
(A row id is bounded by its own table's key: ``models.row_id_ceiling``.)"""


# ── Catalog ──────────────────────────────────────────────────────────────────


class LatencyClass(Enum):
    """How a fulfillment mode answers: in the request, soon, or by callback."""

    SYNC = "sync"
    NEARLINE = "nearline"
    ASYNC = "async"


class Modality(Enum):
    """What a catalog model takes and gives."""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    EMBEDDING = "embedding"
    RERANK = "rerank"
    VIDEO = "video"


class ProviderKind(Enum):
    """How a provider is reached: ``direct`` (its own deployments, under a
    contract with this platform) or ``peer`` (another IRX router; its
    listings are written by the federation importer, never a publisher)."""

    DIRECT = "direct"
    PEER = "peer"


class ProviderState(Enum):
    """Whether a provider's offers may be routed to."""

    ACTIVE = "active"
    PAUSED = "paused"
    SUSPENDED = "suspended"


class ListingState(Enum):
    """Where a listing is in its life. Only ``active`` listings are routable.

    draft → in_review (the provider submits it) → active (the operator
    approves) or back to draft (the operator rejects, with a reason, or the
    provider withdraws it); active ⇄ paused by the provider; retired is
    final. No provider activates its own listing."""

    DRAFT = "draft"
    IN_REVIEW = "in_review"
    ACTIVE = "active"
    PAUSED = "paused"
    RETIRED = "retired"


class DayKind(Enum):
    """What a window's dated exception does to its date — the platform's
    :class:`hyperdjango.windows.ExceptionKind`, stored."""

    CLOSED = "closed"
    OPEN_EXTRA = "open_extra"
    REPLACE = "replace"


class ReviewAction(Enum):
    """One step of a listing's review: the provider submits or withdraws it,
    the operator approves or rejects it."""

    SUBMITTED = "submitted"
    WITHDRAWN = "withdrawn"
    APPROVED = "approved"
    REJECTED = "rejected"


class ServiceTier(TimestampMixin, Model):
    """A service tier the catalog sells in: flex, standard, priority, realtime."""

    class Meta:
        table = "mkt_service_tiers"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=32)
    rank: int = Field()
    description: str = Field(default="", max_length=200)


class FulfillmentMode(TimestampMixin, Model):
    """How a request is fulfilled: realtime, priority, reserved, batch.

    ``shares_quota_with`` names the mode whose quota pool this one draws from
    (priority draws from realtime); a mode naming none is a pool of its own
    (batch). ``latency_class`` ``async`` with a ``default_sla`` is a batch
    mode: a job is submitted in it and its items have that long to complete
    (:mod:`services.marketplace.batch`). Any other mode's ``default_sla`` is
    how long a request answered in the call may run: one the router never
    reports on by then is failed as timed out, billed nothing, and its place
    in flight is freed (:func:`services.marketplace.traffic.fail_timed_out`);
    none is no timeout.

    ``requires_reservation`` marks a mode that sells RESERVED capacity: a
    request in it is routed only to an offer the organization holds a
    reservation on, and the reservation's seats are how many it may hold in
    flight there (:mod:`services.marketplace.capacity`).
    """

    class Meta:
        table = "mkt_fulfillment_modes"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=32)
    latency_class: LatencyClass = Field(default=LatencyClass.SYNC)
    default_sla: timedelta | None = Field(default=None)
    shares_quota_with_id: int | None = Field(
        default=None, foreign_key="mkt_fulfillment_modes", on_delete="SET NULL"
    )
    requires_reservation: bool = Field(default=False)


class CatalogModel(TimestampMixin, Model):
    """A model the platform sells, by catalog identity (``meta-llama/llama-3.1-70b``)."""

    class Meta:
        table = "mkt_models"

    id: int = Field(primary_key=True, auto=True)
    slug: str = Field(unique=True, max_length=200)
    family: str = Field(default="", max_length=100)
    modality: Modality = Field(default=Modality.TEXT)
    context_window: int | None = Field(default=None)
    max_output: int | None = Field(default=None)


class Provider(TimestampMixin, Model):
    """An organization that sells on the marketplace.

    An organization is a provider exactly when a row here names it; every
    other organization is a customer. Made by the operator (the seed, the
    admin); the provider's own people then publish under it with the
    ``publisher`` organization role.

    ``org_id`` is fixed at insert: the requests a provider sold froze the
    organization its payable lines name, and a provider under another
    organization is a new provider. ``state`` decides what routes, so it
    moves only through :func:`services.marketplace.market.set_provider_state`
    (the operator's verb), which re-routes every listing of the provider in
    the same transaction.
    """

    class Meta:
        table = "mkt_providers"
        immutable_columns = ("org_id", "kind")
        write_authority = WriteAuthority(
            services=("services.marketplace.market",),
            columns=frozenset({"state"}),
            verbs=(("state", "market.set_provider_state"),),
        )

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE", unique=True)
    slug: str = Field(unique=True, max_length=100)
    display_name: str = Field(max_length=200)
    state: ProviderState = Field(default=ProviderState.ACTIVE, editable=False)
    # Direct, or another router reached through federation — fixed at insert.
    kind: ProviderKind = Field(default=ProviderKind.DIRECT)
    # The provider's own zone, for the settlement periods its payable closes
    # on (the dispute and payout step); nothing reads it yet.
    timezone: str = Field(default="UTC", max_length=64)


# ── Metrics and predicates ───────────────────────────────────────────────────


class MetricDirection(Enum):
    """When a metric is known: at accept (input), only once the call has run
    (output), in either, or never to the caller (internal processing)."""

    INPUT = "input"
    OUTPUT = "output"
    INTERNAL = "internal"
    EITHER = "either"


class MetricKind(Enum):
    """What a metric's value is: a count, a yes/no, one of a set, a band."""

    QUANTITY = "quantity"
    FLAG = "flag"
    ENUM = "enum"
    BAND = "band"


class MetricAssertor(Enum):
    """Who may state a metric's value in a usage report: the platform's
    ``router`` only (it observed the call: ``finish_reason``, a safety
    verdict — a fact a price may depend on, never the seller's to assert),
    the ``provider`` only, or ``either``."""

    ROUTER = "router"
    PROVIDER = "provider"
    EITHER = "either"


class MetricDefinition(TimestampMixin, Model):
    """One metric code the marketplace knows — the metric catalog.

    ``billable`` codes are what price rows price; ``matchable`` codes are what
    predicates may name. A ``quantity`` is a metric of the platform's metric
    catalog (:mod:`hyperdjango.metrics_catalog`): its adapter says what it
    counts, its canonical unit, who measures it and which sums it is a part
    of; ``unit`` is the adapter's reporting unit (a registered unit code). A
    quantity defined here that the process has not registered is registered
    from this row when it is read
    (:func:`services.marketplace.policy.load_metrics`). A ``quantity``
    arrives as a usage metric (its canonical quantity);
    a flag, enum or band arrives as a FACT (a string: a declared input
    attribute at accept, or a trailer value such as ``finish_reason``).
    ``asserted_by`` is who may report it; a report carrying a code its
    reporter may not assert has that code quarantined, and the rater reads a
    router-asserted fact from the router's report even when a provider's
    report is the request's usage. A new meter is a row here, never a column
    of a request. Append-only: a code's meaning never changes under the usage
    already recorded against it.
    """

    class Meta:
        table = "mkt_metrics"
        append_only = True

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=100)
    direction: MetricDirection = Field()
    kind: MetricKind = Field()
    # A quantity's reporting unit — a registered unit code; empty for a fact.
    unit: str = Field(default="", max_length=32)
    billable: bool = Field(default=True)
    matchable: bool = Field(default=False)
    asserted_by: MetricAssertor = Field(default=MetricAssertor.EITHER)
    description: str = Field(default="", max_length=300)


class PredicatePhase(Enum):
    """When a predicate can be decided.

    ``input`` — from what is known at accept (the caller, the catalog key,
    the declared input facts, the instant); it may choose an offer, gate
    access and select an input price. ``output`` — only from what the call
    reported (``finish_reason``…); it selects prices INSIDE the frozen card
    when the usage is rated, never an offer. ``either`` — its facts may be
    of both kinds.
    """

    INPUT = "input"
    OUTPUT = "output"
    EITHER = "either"


class Predicate(TimestampMixin, Model):
    """A rule about a sale, decided by ONE matcher for access and for price.

    Every condition must hold: each non-null catalog anchor equals the sale's,
    ``window_id``'s weekly window contains the instant, the declared input
    tokens fall in ``[tokens_in_from, tokens_in_until)``, every
    ``attributes`` key's fact is one of its listed values, the customer is
    not in ``customer_deny`` and — when ``customer_allow`` is non-empty — is
    in it. A predicate with no conditions is the one that always matches
    (code ``any``). Higher ``priority`` wins; ties break on the more specific.

    ``owner_provider_id`` is the provider that may use it on its offers and
    cards; ``None`` is a platform predicate every provider may use.
    Append-only: a rule that changes is a new predicate.

    A code is unique per owner, the platform (a NULL owner) included — the
    key's NULLs collide (``Unique(..., nulls_distinct=False)``), so the
    platform's ``any`` is one row however many writers ensure it, and one
    provider's codes say nothing about another's.
    """

    class Meta:
        table = "mkt_predicates"
        append_only = True
        constraints = [Unique(("owner_provider_id", "code"), nulls_distinct=False)]

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(max_length=100)
    phase: PredicatePhase = Field(default=PredicatePhase.INPUT)
    owner_provider_id: int | None = Field(
        default=None, foreign_key="mkt_providers", on_delete="RESTRICT", index=True
    )
    listing_id: int | None = Field(
        default=None, foreign_key="mkt_listings", on_delete="RESTRICT"
    )
    model_id: int | None = Field(
        default=None, foreign_key="mkt_models", on_delete="RESTRICT"
    )
    mode_id: int | None = Field(
        default=None, foreign_key="mkt_fulfillment_modes", on_delete="RESTRICT"
    )
    tier_id: int | None = Field(
        default=None, foreign_key="mkt_service_tiers", on_delete="RESTRICT"
    )
    window_id: int | None = Field(
        default=None, foreign_key="mkt_windows", on_delete="RESTRICT"
    )
    tokens_in_from: int | None = Field(default=None)
    tokens_in_until: int | None = Field(default=None)
    attributes: dict[str, list[str]] = Field(default_factory=dict)
    customer_allow: list[int] = Field(default_factory=list)
    customer_deny: list[int] = Field(default_factory=list)
    # Attribute codes of the attribute registry (AttributeBit) the OFFER's
    # deployment must have / must not have — a price row that applies only on
    # the zero-retention deployment. Decided on the offer's attribute mask by
    # the same matcher.
    offer_require: list[str] = Field(default_factory=list)
    offer_forbid: list[str] = Field(default_factory=list)
    priority: int = Field(default=0)
    description: str = Field(default="", max_length=300)


# ── Marketplace ──────────────────────────────────────────────────────────────


class Listing(TimestampMixin, Model):
    """A provider's mapping onto one catalog model — its commercial identity.

    ``state`` decides what routes, so it moves only through
    :func:`services.marketplace.market.set_listing_state`, which re-routes
    the listing in the same transaction (a column-scoped write authority). A
    listing is never re-pointed at another provider or model: the database
    refuses the change (``immutable_columns``) and the admin shows those
    columns read-only once the listing is stored."""

    class Meta:
        table = "mkt_listings"
        immutable_columns = ("provider_id", "model_id")
        unique_together = [("provider_id", "model_id", "provider_ref", "lineage")]
        write_authority = WriteAuthority(
            services=("services.marketplace.market",),
            columns=frozenset({"state"}),
            verbs=(("state", "market.set_listing_state / market.review_listing"),),
        )

    id: int = Field(primary_key=True, auto=True)
    provider_id: int = Field(foreign_key=Provider, on_delete="CASCADE", index=True)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="CASCADE", index=True)
    state: ListingState = Field(default=ListingState.DRAFT, editable=False)
    display_name: str = Field(default="", max_length=200)
    provider_ref: str = Field(default="", max_length=200)
    # An imported listing's ad lineage (the federation importer's: one
    # listing per ad, so a peer advertising one model twice — two origins,
    # two deployments — sells two products); "" for a provider's own.
    lineage: str = Field(default="", max_length=200)


class ListingReview(TimestampMixin, Model):
    """One step of a listing's review, as it happened: the provider's
    submission or withdrawal, the operator's approval or rejection — who,
    and why (a rejection always says). Append-only: the history a provider
    reads back and the operator decides from. Written only by the verbs that
    move the listing's state (:mod:`services.marketplace.market`), in the
    same transaction."""

    class Meta:
        table = "mkt_listing_reviews"
        append_only = True
        write_authority = "services.marketplace.market"
        indexes = [Index(fields=("listing_id", "-id"), name="idx_mkt_review_listing")]

    id: int = Field(primary_key=True, auto=True)
    listing_id: int = Field(foreign_key=Listing, on_delete="CASCADE")
    action: ReviewAction = Field()
    reason: str = Field(default="", max_length=500)
    by: int | None = Field(default=None)


# ── Attributes: where and how a deployment serves ────────────────────────────


class Continent(Enum):
    """The seven continents, by their two-letter codes. A region's continent
    is the operator's statement when the region is defined; a provider never
    types one."""

    AF = "AF"
    AN = "AN"
    AS = "AS"
    EU = "EU"
    NA = "NA"
    OC = "OC"
    SA = "SA"


class Quantization(Enum):
    """The numeric format a deployment serves the model's weights in, in
    order of fidelity (highest first): "fp8 or better" is every member up to
    and including ``fp8``. ``unknown`` is below every known one and is never
    "or better" than anything."""

    FP32 = "fp32"
    BF16 = "bf16"
    FP16 = "fp16"
    FP8 = "fp8"
    INT8 = "int8"
    FP6 = "fp6"
    FP4 = "fp4"
    INT4 = "int4"
    UNKNOWN = "unknown"


class TrainingUse(Enum):
    """Whether a deployment's operator trains on the prompts and completions
    it serves."""

    NEVER = "never"
    OPT_IN = "opt_in"
    OPT_OUT = "opt_out"
    ALWAYS = "always"


class PromptRetention(Enum):
    """How long a deployment keeps what it served, least first: nothing,
    only for abuse review, a bounded number of days, without bound."""

    NONE = "none"
    ABUSE_ONLY = "abuse_only"
    BOUNDED = "bounded"
    UNBOUNDED = "unbounded"


class Moderation(Enum):
    """Who moderates what a deployment serves."""

    NONE = "none"
    PROVIDER = "provider"
    PLATFORM = "platform"


class Attestation(Enum):
    """Who stands behind a claim, weakest first: the provider itself, the
    platform's verification, a third party's audit."""

    SELF = "self"
    PLATFORM_VERIFIED = "platform_verified"
    THIRD_PARTY = "third_party"


class RegionGroup(TimestampMixin, Model):
    """A named set of regions a routing policy may name at once — ``eu``,
    ``eea``, ``asia`` … The operator's registry; a group's code never
    changes meaning (append-only), and a region states its groups when it is
    defined (:class:`Region`)."""

    class Meta:
        table = "mkt_region_groups"
        append_only = True
        write_authority = "services.marketplace.attributes"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=32)
    description: str = Field(default="", max_length=200)


class Region(TimestampMixin, Model):
    """A processing region the market knows (``us-east``, ``aws:us-east-1``,
    ``onprem:de-fra-1``): its country, continent and groups, stated by the
    operator when it is defined and never changed after (append-only) — what
    a routing policy that names a country, a continent or a group means for a
    deployment is decided by rows no one edits. A deployment names its
    region by id; a provider never types a country or a continent."""

    class Meta:
        table = "mkt_regions"
        append_only = True
        write_authority = "services.marketplace.attributes"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=64)
    country: str = Field(max_length=2)
    continent: Continent = Field()
    groups: list[str] = Field(default_factory=list)


class AttributeBit(TimestampMixin, Model):
    """One attribute code's bit in the routing mask — the attribute
    registry.

    Every ``(attribute, value)`` a deployment's policy can have and a routing
    policy can name is one code (``training_use:never``, ``quant>=fp8``,
    ``continent:AS``, ``cert:soc2`` …) with one bit, allocated in order and
    never reused (append-only): a mask stored on an index row reads the same
    whichever process built it, for as long as the row exists. At most
    :data:`~services.marketplace.attribute_bits.MAX_BITS` codes; the
    registry verb refuses the one past it. Certifications and request
    parameters are the ``cert:`` and ``param:`` codes here — each registered
    by the operator, with a description the public registry shows."""

    class Meta:
        table = "mkt_attribute_bits"
        append_only = True
        write_authority = "services.marketplace.attributes"
        constraints = [
            Check("mkt_attribute_bit_range", Q(bit__gte=0) & Q(bit__lte=511)),
        ]

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=120)
    bit: int = Field(unique=True)
    description: str = Field(default="", max_length=200)


class Deployment(TimestampMixin, Model):
    """Where a listing runs: a region and a quantization behind a base URL.

    The listing is fixed at insert — offers and snapshots name a deployment
    as one of THEIR listing's; where it runs (base URL) is the operator's to
    correct. The region is a registered :class:`Region` (a code the market
    knows, never free text) and the quantization one of
    :class:`Quantization`; what the deployment promises about data and
    serving is its :class:`DeploymentPolicy` in force."""

    class Meta:
        table = "mkt_deployments"
        immutable_columns = ("listing_id", "region_id", "quantization")
        unique_together = [("listing_id", "region_id", "quantization")]

    id: int = Field(primary_key=True, auto=True)
    listing_id: int = Field(foreign_key=Listing, on_delete="CASCADE", index=True)
    region_id: int = Field(foreign_key=Region, on_delete="RESTRICT")
    quantization: Quantization = Field(default=Quantization.UNKNOWN)
    base_url: str = Field(default="", max_length=500)


MAX_PROCESSING_REGIONS = 16
"""The most regions a deployment policy may name it processes in (at least
one: its own) — a CHECK, and the declare verb's bound."""

MAX_CERTIFICATIONS = 32
"""The most certifications one deployment policy names — a CHECK too."""

MAX_PARAMETERS = 64
"""The most request parameters one deployment policy supports — a CHECK too."""


class DeploymentPolicy(IntervalLedgerMixin, TimestampMixin, Model):
    """What a deployment promises about data, place and serving, for a span.

    Frozen (``LedgerConfig.frozen``): a changed promise is a new interval
    (the old one ends), so a snapshot's frozen promise
    (``RequestSnapshot.deployment_policy_id``) is always a row that existed
    as it was read. Written only by :mod:`services.marketplace.attributes`:
    the provider declares (every claim attested ``self``), the operator
    attests a claim (a new interval with the claim raised), and a verified
    claim whose ``attested_until`` has passed lapses to ``self`` (a new
    interval, written by the lapse sweep) — every write rebuilds the
    listing's routing rows in its transaction.

    ``processing_region_ids`` are every region the deployment may process a
    request in — the deployment's own region among them; a routing policy
    that excludes a region excludes a deployment that MIGHT process there.
    ``attestation`` maps a claim (``training_use``, ``prompt_retention``,
    ``cert:<code>``) to an :class:`Attestation` value; a claim not in it is
    ``self``. ``evidence`` maps the same claims to an https URL.
    """

    class Meta:
        table = "mkt_deployment_policies"
        write_authority = "services.marketplace.attributes"
        constraints = [
            Check(
                "mkt_deployment_policy_retention_days",
                (
                    Q(prompt_retention=PromptRetention.BOUNDED.value)
                    & Q(retention_days__isnull=False)
                    & Q(retention_days__gte=1)
                    & Q(retention_days__lte=3650)
                )
                | (
                    ~Q(prompt_retention=PromptRetention.BOUNDED.value)
                    & Q(retention_days__isnull=True)
                ),
            ),
            Check(
                "mkt_deployment_policy_limits",
                (Q(context_limit__isnull=True) | Q(context_limit__gte=1))
                & (Q(max_output__isnull=True) | Q(max_output__gte=1)),
            ),
            Check(
                "mkt_deployment_policy_cardinalities",
                Q(processing_region_ids__len__gte=1)
                & Q(processing_region_ids__len__lte=MAX_PROCESSING_REGIONS)
                & Q(certifications__len__lte=MAX_CERTIFICATIONS)
                & Q(supported_parameters__len__lte=MAX_PARAMETERS),
            ),
        ]

    class LedgerConfig:
        key = ("deployment_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    deployment_id: int = Field(foreign_key=Deployment, on_delete="RESTRICT")
    training_use: TrainingUse = Field()
    prompt_retention: PromptRetention = Field()
    retention_days: int | None = Field(default=None)
    operator_jurisdiction: str = Field(max_length=2)
    processing_region_ids: list[int] = Field()
    certifications: list[str] = Field(default_factory=list)
    moderation: Moderation = Field()
    supported_parameters: list[str] = Field(default_factory=list)
    context_limit: int | None = Field(default=None)
    max_output: int | None = Field(default=None)
    attestation: dict[str, str] = Field(default_factory=dict)
    evidence: dict[str, str] = Field(default_factory=dict)
    attested_until: datetime | None = Field(default=None)
    published_by: int | None = Field(default=None)


class CapacitySeat(TimestampMixin, Model):
    """One unit of a deployment's declared concurrency — one request it can
    hold in flight — as inventory a reservation can hold.

    The provider declares how many requests a deployment serves at once, and
    that many seats exist, numbered ``0 … n-1``; the declaration only grows
    (:func:`services.marketplace.capacity.declare_capacity`). A reservation
    holds seats, each a :class:`ReservedSeat` interval, and the database holds
    each seat to one reservation at an instant — so the seats reserved at any
    instant are at most the seats that exist: reservations cannot oversubscribe
    what the deployment declared, from any writer. Append-only (a seat that
    was sold is never taken back under its reservation)."""

    class Meta:
        table = "mkt_capacity_seats"
        append_only = True
        write_authority = "services.marketplace.capacity"
        unique_together = [("deployment_id", "seat_no")]
        constraints = [Check("mkt_capacity_seat_no", Q(seat_no__gte=0))]

    id: int = Field(primary_key=True, auto=True)
    deployment_id: int = Field(foreign_key=Deployment, on_delete="RESTRICT")
    seat_no: int = Field()


class Offer(IntervalLedgerMixin, TimestampMixin, Model):
    """What a customer can buy: a listing, in one mode and tier, under an input
    predicate, for a span of time.

    ``[valid_from, valid_until)`` is the catalog clock — "is this on sale at
    that instant". One offer at a time per ``(listing, mode, tier,
    predicate)``: the interval ledger's exclusion constraint refuses a second
    that shares an instant, from the publish verb and from a hand-written
    INSERT alike. The predicate is an input-phase one (``any`` unless the
    provider sells the listing differently to part of the traffic — long
    context, a region, a reasoning effort), so two offers of one listing, mode
    and tier coexist only when they apply to different requests. A new price
    is a new offer from the instant the old one ends
    (:meth:`IntervalLedgerMixin.replace`), so what was quoted at any instant is
    still on the ledger.

    Frozen (``LedgerConfig.frozen``): every column is fixed at insert but the
    ones a close writes, and a close may only cut the span short from now on —
    the database refuses a rewrite of what an offer was, from any writer.
    """

    class Meta:
        table = "mkt_offers"
        indexes = [Index(fields=("listing_id", "-valid_from"), name="idx_mkt_offer")]
        # Publishing and closing re-route the listing in the same
        # transaction; only the market's verbs do both.
        write_authority = "services.marketplace.market"

    class LedgerConfig:
        key = ("listing_id", "mode_id", "tier_id", "predicate_id")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    listing_id: int = Field(foreign_key=Listing, on_delete="CASCADE")
    mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    tier_id: int = Field(foreign_key=ServiceTier, on_delete="RESTRICT")
    predicate_id: int = Field(foreign_key=Predicate, on_delete="RESTRICT")
    # RESTRICT, not SET NULL: the offer is frozen, so a deployment that its
    # offers (and the requests they sold) name is not deleted under them.
    deployment_id: int | None = Field(
        default=None, foreign_key=Deployment, on_delete="RESTRICT"
    )
    published_by: int | None = Field(default=None)


# ── Pricing ──────────────────────────────────────────────────────────────────


class PricingWindow(TimestampMixin, Model):
    """A named weekly schedule in one IANA zone, owned by the provider using it.

    The spans are :class:`WindowSpan` rows. Append-only: a card quoted inside
    this window at some instant must be quotable the same way afterwards.
    """

    class Meta:
        table = "mkt_windows"
        append_only = True
        unique_together = [("provider_id", "name")]

    id: int = Field(primary_key=True, auto=True)
    provider_id: int = Field(foreign_key=Provider, on_delete="CASCADE", index=True)
    name: str = Field(max_length=100)
    zone: str = Field(max_length=64)


class WindowSpan(TimestampMixin, Model):
    """One ``[start_minute, end_minute)`` span of a window's local week.

    Minutes count from Monday 00:00 in the window's zone, ``[0, 10080)``; an
    end at or before the start wraps past the end of the week.
    """

    class Meta:
        table = "mkt_window_spans"
        append_only = True
        constraints = [
            Check(
                "mkt_window_span_bounds",
                Q(start_minute__gte=0)
                & Q(start_minute__lt=10080)
                & Q(end_minute__gte=0)
                & Q(end_minute__lt=10080),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    window_id: int = Field(foreign_key=PricingWindow, on_delete="CASCADE", index=True)
    start_minute: int = Field()
    end_minute: int = Field()


class WindowDay(IntervalLedgerMixin, TimestampMixin, Model):
    """A dated exception of one window: on one local calendar date in the
    window's zone it is closed, opens extra spans on top of its weekly
    pattern, or opens exactly the spans given
    (:class:`hyperdjango.windows.WindowException`) — a holiday, a promotion
    night.

    ``minutes`` are the spans' ``start, end`` minutes of that date's wall
    clock, flat and in pairs, each in ``[0, 1440]`` (1440 is the midnight
    that ends the date); none for ``closed``. An interval ledger keyed by
    ``(window, local_date)`` — one
    exception per date at a time — whose span is when it was in force as a
    rule: set before its date begins and ended (closed) before its date
    begins, never after (:func:`services.marketplace.market.set_window_days`,
    :func:`~services.marketplace.market.end_window_days`), so what a window
    said for an instant that has passed never changes, and a card quoted or
    a price chosen then is chosen the same way afterwards. The window itself
    stays append-only (its built weekly pattern is cached by id); an
    exception is read fresh for the date an instant falls on
    (:mod:`services.marketplace.window_days`). Frozen
    (``LedgerConfig.frozen``)."""

    class Meta:
        table = "mkt_window_days"
        write_authority = "services.marketplace.market"
        indexes = [Index(fields=("window_id", "local_date"), name="idx_mkt_wday")]

    class LedgerConfig:
        key = ("window_id", "local_date")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    window_id: int = Field(foreign_key=PricingWindow, on_delete="CASCADE")
    local_date: date = Field()
    kind: DayKind = Field()
    minutes: list[int] = Field(default_factory=list)
    created_by: int | None = Field(default=None)


class RateCard(TimestampMixin, Model):
    """A price sheet attached to one offer, optionally for one weekly window.

    An offer has either one card with no window (the price at every instant)
    or several windowed cards that partition the week — never a gap, so every
    instant an offer is on sale has exactly one card. Append-only.
    """

    class Meta:
        table = "mkt_rate_cards"
        append_only = True
        unique_together = [("offer_id", "name")]

    id: int = Field(primary_key=True, auto=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="CASCADE", index=True)
    name: str = Field(max_length=100)
    currency: str = Field(default="USD", max_length=3)
    window_id: int | None = Field(
        default=None, foreign_key=PricingWindow, on_delete="RESTRICT"
    )


class PriceParty(Enum):
    """Which side of the market a price row prices.

    ``customer`` is what the buyer pays — every card prices each dimension for
    the customer. ``provider`` is the provider's own list price for the same
    dimension, optional: under a contract with a take rate the provider's
    payable is the customer's amount less the take and these rows are the
    provider's stated list only; under a contract with no take rate (spread
    pricing) they ARE the payable, and the platform keeps the spread.
    """

    CUSTOMER = "customer"
    PROVIDER = "provider"


class RateCardPrice(TimestampMixin, Model):
    """One price on a card: ``amount`` per ``per`` ``unit`` of one metric,
    for one side of the market, when its predicate holds.

    The ONLY price column in the service. ``dimension`` is a billable metric
    of the catalog (``meter`` the usage meter,
    :data:`services.marketplace.market.USAGE_METER`) — input tokens,
    reasoning tokens, seconds of audio, characters, the router's measured
    request time: no metric is special, and a card prices exactly the
    metrics it names (a zero is sold free, stated). ``unit`` is a registered
    unit code of the metric's dimension (``M_tokens``, ``min``,
    ``K_characters`` …): the price is written in it and the canonical
    quantity is converted into it exactly. The granularity columns say how a
    measured quantity becomes a billable one before it is priced —
    ``increment`` of ``increment_unit`` (the price's unit when empty),
    rounded by ``rounding``, never below ``minimum`` — applied to each
    request's usage (per use); ``increment`` NULL is no granularity.
    ``seat_hours`` on the capacity meter is a reservation's price (unit
    ``h``: one seat held for an hour), bound to no metric — a reservation's
    term, never usage a report states. A row under another predicate is an
    override: where its predicate matches it replaces the ``any`` row — an
    input-phase one from accept on, an output-phase one (``finish_reason =
    content_filter`` → completion at zero) only when the rater prices the
    usage — in its base row's unit and granularity. Append-only.
    """

    class Meta:
        table = "mkt_rate_card_prices"
        append_only = True
        unique_together = [("rate_card_id", "dimension", "party", "predicate_id")]
        constraints = [
            Check("mkt_price_non_negative", Q(amount__gte=0)),
            Check("mkt_price_per_positive", Q(per__gt=0)),
            Check(
                "mkt_price_increment_positive",
                Q(increment__isnull=True) | Q(increment__gt=0),
            ),
            Check("mkt_price_minimum_non_negative", Q(minimum__gte=0)),
        ]

    id: int = Field(primary_key=True, auto=True)
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="CASCADE", index=True)
    meter: str = Field(max_length=100)
    dimension: str = Field(max_length=100)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    per: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    unit: str = Field(max_length=32)
    party: PriceParty = Field(default=PriceParty.CUSTOMER)
    predicate_id: int = Field(foreign_key=Predicate, on_delete="RESTRICT")
    increment: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    increment_unit: str = Field(default="", max_length=32)
    minimum: Decimal = Field(
        default=Decimal(0), max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    rounding: Rounding = Field(default=Rounding.UP)


# ── Spot prices ──────────────────────────────────────────────────────────────


class SpotMode(Enum):
    """How an offer's spot price is posted: by the provider through the API
    (``push``), from a weekly schedule (``schedule``) or by the platform from
    a demand index (``formula``). Every mode posts through the one verb,
    :func:`services.marketplace.spot.post_tick`."""

    PUSH = "push"
    SCHEDULE = "schedule"
    FORMULA = "formula"


class OnStale(Enum):
    """What a spot offer sells at when no tick is in force (none posted yet,
    or the last one expired): the card's own prices (``base``), or nothing —
    the offer is not routed (``unroutable``)."""

    BASE = "base"
    UNROUTABLE = "unroutable"


SPOT_MAX_TTL = timedelta(hours=24)
"""The longest a tick may stay in force after it takes effect (I7): a
provider that stops posting cannot leave a price in force for longer."""

SPOT_MIN_INTERVAL = timedelta(seconds=60)
"""The shortest ``min_interval`` a spot policy may state between two ticks
of one offer (I4)."""

SPOT_MAX_LOCK_TTL = timedelta(seconds=120)
"""The longest a provider may honour a price lock for."""

SPOT_MAX_STEP_BPS = 5000
"""The largest move one tick may make per metric, in basis points of the
previous ask (I3): half the price, either way."""

SPOT_MAX_METRICS = 16
"""The most metrics one spot policy prices."""


class SpotPolicy(IntervalLedgerMixin, TimestampMixin, Model):
    """How one offer's spot price may move, for a span of time.

    ``metrics`` are the catalog metrics a tick prices — each priced by the
    customer side of every card of the offer, in one unit, ``per`` and
    currency (``currency``) on all of them, so a tick's amount means the same
    thing whichever card is in force. ``floor`` and ``ceiling`` bound every
    ask (metric → exact decimal string, per that unit, I2); ``max_step_bps``
    bounds one tick's move from the previous ask (I3); ``min_interval``
    spaces two posts of the offer (I4); ``increase_notice`` delays an
    increase (I5); ``default_ttl`` is a tick's lifetime when the post names
    none (≤ :data:`SPOT_MAX_TTL`, I7); ``lock_ttl`` how long a quoted price
    lock is honoured; ``on_stale`` what is sold when no tick is in force.
    ``mode`` says who posts: the provider (``push``), the platform from
    ``schedule_window_id`` and ``schedule_prices`` (``{"open": {metric:
    price}, "closed": {…}}``) or from ``formula``
    (:mod:`services.marketplace.spot_modes`). ``suspended``: the operator
    suspended the offer's spot price (:func:`~services.marketplace.spot.
    suspend_spot`) — no tick is posted or in force under it, so the offer
    sells as ``on_stale`` says.

    Frozen (``LedgerConfig.frozen``): a changed rule is a new interval, one
    per offer at a time. An offer with no policy in force has no spot price.
    Written only by :mod:`services.marketplace.spot`."""

    class Meta:
        table = "mkt_spot_policies"
        write_authority = "services.marketplace.spot"
        constraints = [
            Check(
                "mkt_spot_policy_step",
                Q(max_step_bps__gte=1) & Q(max_step_bps__lte=SPOT_MAX_STEP_BPS),
            ),
            Check("mkt_spot_policy_interval", Q(min_interval__gte=SPOT_MIN_INTERVAL)),
            Check(
                "mkt_spot_policy_ttl",
                Q(default_ttl__gt=timedelta(0)) & Q(default_ttl__lte=SPOT_MAX_TTL),
            ),
            Check(
                "mkt_spot_policy_lock",
                Q(lock_ttl__gt=timedelta(0)) & Q(lock_ttl__lte=SPOT_MAX_LOCK_TTL),
            ),
            Check(
                "mkt_spot_policy_notice",
                Q(increase_notice__gte=timedelta(0))
                & Q(increase_notice__lte=SPOT_MAX_TTL),
            ),
        ]

    class LedgerConfig:
        key = ("offer_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    mode: SpotMode = Field()
    currency: str = Field(max_length=3)
    metrics: list[str] = Field(default_factory=list)
    floor: dict[str, str] = Field(default_factory=dict)
    ceiling: dict[str, str] = Field(default_factory=dict)
    max_step_bps: int = Field()
    min_interval: timedelta = Field()
    default_ttl: timedelta = Field()
    increase_notice: timedelta = Field(default=timedelta(0))
    lock_ttl: timedelta = Field()
    on_stale: OnStale = Field(default=OnStale.BASE)
    formula: dict[str, JSONValue] | None = Field(default=None)
    schedule_window_id: int | None = Field(
        default=None, foreign_key=PricingWindow, on_delete="RESTRICT"
    )
    schedule_prices: dict[str, dict[str, str]] | None = Field(default=None)
    suspended: bool = Field(default=False)
    set_by: int | None = Field(default=None)


SPOT_TICK_KEEP = timedelta(days=90)
"""How long a tick is kept after it expires. A snapshot freezes the prices
themselves (never a reference a sweep could break), so the sweep never
touches money."""


class SpotTick(TimestampMixin, Model):
    """One posted ask for one offer: a price per metric of its policy, in
    force from ``effective_at`` until ``expires_at`` or a later tick of the
    offer takes effect, whichever is first — "in force at t" is the highest
    ``seq`` whose ``effective_at`` ≤ t, and none when that one has expired.

    ``seq`` counts the offer's ticks from 1, gapless (I1: assigned under the
    offer's spot lock, unique per offer). ``published_at`` and
    ``effective_at`` are the database's clock in the posting transaction,
    never the provider's; an increase takes effect ``increase_notice`` after
    it is published (I5). ``prices`` is the customer's ask (metric → exact
    decimal string, per the unit and ``per`` of the card's price for it),
    ``provider_prices`` the provider's own under a spread contract (empty
    otherwise). ``idempotency_key`` is ``<offer>:<the poster's key>``: a retry
    with the same prices answers the stored tick, with others a 409.
    ``index_ewma`` is the smoothed demand index a formula tick was computed
    from (the next period's ``û_{t−1}``; ``None`` for every other source).
    Append-only; swept :data:`SPOT_TICK_KEEP` after it expires."""

    class Meta:
        table = "mkt_spot_ticks"
        append_only = True
        write_authority = ("services.marketplace.spot", "hyperdjango.retention")
        retention = Retention.at_expiry("expires_at", grace=SPOT_TICK_KEEP)
        unique_together = [("offer_id", "seq")]
        constraints = [
            Check("mkt_spot_seq_positive", Q(seq__gte=1)),
            Check(
                "mkt_spot_span",
                Q(expires_at__gt=F("effective_at"))
                & Q(expires_at__lte=F("effective_at") + SPOT_MAX_TTL),
            ),
            Check("mkt_spot_effective", Q(effective_at__gte=F("published_at"))),
        ]
        indexes = [
            Index(fields=("offer_id", "-effective_at"), name="idx_mkt_spot_offer_at")
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    policy_id: int = Field(foreign_key=SpotPolicy, on_delete="RESTRICT")
    seq: int = Field(db_type="BIGINT")
    published_at: datetime = Field()
    effective_at: datetime = Field()
    expires_at: datetime = Field()
    prices: dict[str, str] = Field(default_factory=dict)
    provider_prices: dict[str, str] = Field(default_factory=dict)
    source: SpotMode = Field()
    published_by: int | None = Field(default=None)
    idempotency_key: str = Field(unique=True, max_length=160)
    index_ewma: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )


class SpotCurrent(TimestampMixin, Model):
    """The latest ticks of one offer — the one row a reader loads per offer:
    the tick that took effect last (``tick_id`` … ``provider_prices``, its
    policy and seq), the announced increases not yet in force when it was
    written (``pending_tick_ids``, in seq order: each takes effect at its own
    instant, and the one of highest seq taken effect by an instant is the
    ask then — so a later increase never hides an earlier one's span, and a
    decrease, which takes effect at once, supersedes them all) and the last
    seq assigned. Written by the post verb in the transaction that inserts
    the tick. No reference to a tick is a foreign key: ticks are swept, this
    row's copy of the current prices is not (a pending tick is never swept —
    it has not taken effect)."""

    class Meta:
        table = "mkt_spot_current"
        write_authority = "services.marketplace.spot"

    offer_id: int = Field(primary_key=True)
    tick_id: int = Field(db_type="BIGINT")
    policy_id: int = Field()
    seq: int = Field(db_type="BIGINT")
    published_at: datetime = Field()
    effective_at: datetime = Field()
    expires_at: datetime = Field()
    prices: dict[str, str] = Field(default_factory=dict)
    provider_prices: dict[str, str] = Field(default_factory=dict)
    pending_tick_ids: list[int] = Field(default_factory=list)
    last_seq: int = Field(db_type="BIGINT")


SPOT_DAILY_KEEP = timedelta(days=3 * 366)
"""How long a day's summary of an offer's asks is kept (the ticks
themselves: :data:`SPOT_TICK_KEEP` after they expire)."""


class SpotTickDaily(TimestampMixin, Model):
    """One offer's asks over one UTC day, compacted: per metric the ask in
    force when the day's first ask took effect in it (``open``), the highest
    and lowest in force, the one in force at its end (``close``) and the
    time-weighted average over the seconds an ask was in force (``twap``) —
    exact decimal strings, per the card's unit of the metric — how many
    ticks took effect that day and for how many seconds any ask was in
    force (``covered_seconds``; a stale or unsold stretch is not averaged).

    Written once per (offer, day) by the compaction job
    (:mod:`services.marketplace.spot_market`) after the day ends and long
    before its ticks are swept; kept :data:`SPOT_DAILY_KEEP` — the public
    history of a posted price. "In force" is the tick rule (highest seq
    taken effect, not expired). Append-only."""

    class Meta:
        table = "mkt_spot_daily"
        append_only = True
        write_authority = ("services.marketplace.spot_market", "hyperdjango.retention")
        retention = Retention(keep=SPOT_DAILY_KEEP, field="day_start")
        unique_together = [("offer_id", "day_start")]
        indexes = [
            Index(fields=("model_id", "day_start"), name="idx_mkt_spot_daily_model")
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    listing_id: int = Field()
    provider_id: int = Field()
    model_id: int = Field()
    day_start: datetime = Field()
    currency: str = Field(max_length=3)
    ticks: int = Field(default=0)
    covered_seconds: int = Field(default=0)
    ohlc: dict[str, dict[str, str]] = Field(default={})


class ThresholdKind(Enum):
    """When a price subscription fires on a tick of its model: the ask
    crosses below ``value`` (``below``), crosses above it (``above``), or
    moves by at least ``value`` basis points (``change_bps``)."""

    BELOW = "below"
    ABOVE = "above"
    CHANGE_BPS = "change_bps"


SPOT_SUBSCRIPTIONS_PER_ORG = 50
"""The most price subscriptions one organization holds."""

SPOT_SUBSCRIPTIONS_PER_MODEL = 1000
"""The most price subscriptions one model has, across every organization —
the bound on what one tick of an offer of it fans out to."""


class SpotSubscription(TimestampMixin, Model):
    """An organization's wish to hear of an ask moving: on every tick posted
    for an offer of ``model_id`` whose ask of ``metric`` meets the threshold
    (:class:`ThresholdKind`; ``value`` a price per the card's unit of the
    metric, or basis points), a ``spot.price_moved`` webhook event to the
    organization's endpoints — once per subscription per tick (the event id
    names both), and only for an offer the organization may be shown.
    At most :data:`SPOT_SUBSCRIPTIONS_PER_ORG` per organization. Written only
    by :mod:`services.marketplace.spot_notify`."""

    class Meta:
        table = "mkt_spot_subscriptions"
        write_authority = "services.marketplace.spot_notify"
        indexes = [Index(fields=("model_id", "metric"), name="idx_mkt_spot_sub_model")]
        constraints = [Check("mkt_spot_sub_value", Q(value__gte=0))]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE", index=True)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="CASCADE")
    metric: str = Field(max_length=100)
    threshold_kind: ThresholdKind = Field()
    value: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    created_by: int | None = Field(default=None)


# ── Access ───────────────────────────────────────────────────────────────────


class AccessEffect(Enum):
    """What an access rule does when its predicate matches the request."""

    ALLOW = "allow"
    DENY = "deny"


class AccessRule(IntervalLedgerMixin, TimestampMixin, Model):
    """Who may buy one offer, decided by the same matcher as prices.

    An input-phase predicate and an effect, for a span of time: a matching
    ``deny`` refuses; when the offer has ``allow`` rules, a request none of
    them matches is refused (a private offer). One interval at a time per
    ``(offer, predicate)``; a rule that ends is closed, never deleted, and
    its effect is fixed at insert (``LedgerConfig.frozen``).
    """

    class Meta:
        table = "mkt_access_rules"
        write_authority = "services.marketplace.market"

    class LedgerConfig:
        key = ("offer_id", "predicate_id")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="CASCADE", index=True)
    predicate_id: int = Field(foreign_key=Predicate, on_delete="RESTRICT")
    effect: AccessEffect = Field(default=AccessEffect.ALLOW)
    created_by: int | None = Field(default=None)


# ── Contracts ────────────────────────────────────────────────────────────────

DEFAULT_REPORT_DEADLINE = timedelta(hours=24)
"""How long a provider has to report a request's usage when a contract is
signed without saying."""


class ContractKind(Enum):
    """Who a contract binds, most specific first: a customer on one listing,
    one listing, every listing of a provider, and the platform's default."""

    CUSTOMER_RIDER = "customer_rider"
    LISTING = "listing"
    PROVIDER = "provider"
    PLATFORM_DEFAULT = "platform_default"


class TakeBase(Enum):
    """What a contract's take is a share of: the customer's LIST amount (the
    card's price, before any discount) or the DISCOUNTED amount the customer
    pays. With no discount the two are the same number."""

    LIST = "list"
    DISCOUNTED = "discounted"


class Contract(IntervalLedgerMixin, TimestampMixin, Model):
    """The platform's commercial terms for one scope, for a span of time.

    ``take_bps`` is the platform's take in basis points of the customer's
    amount (550 = 5.5 %) — of the list amount or of the discounted one, as
    ``take_base`` says; the provider is owed the list amount less the take
    and less the discounts it funds. ``None`` is spread pricing: the provider
    is owed its own price rows (less the discounts it funds) and the platform
    keeps the difference between the two list prices.

    ``provider_funding_bps`` and ``platform_funding_bps`` are a discount the
    terms give the customer, in basis points of the list amount, each funded
    by its party: the provider's share lowers what it is owed, the platform's
    is a ``promo_expense`` line. A customer rider is the contract that
    usually carries one — a customer-specific term — but any scope may. One contract at a time per ``scope`` (the interval
    ledger's exclusion constraint); new terms are a new version from an
    instant (:meth:`IntervalLedgerMixin.replace`), never an edit, so the
    contract a request froze at accept still says what it said.

    ``scope`` is the one text key the ledger holds one interval per, derived
    from the kind and its parties by
    :func:`services.marketplace.contracts.contract_scope`.

    ``reserve_bps`` is the dispute reserve: that share, in basis points, of
    what the provider is owed under this contract in a settlement period is
    held back in ``dispute_reserve`` when the period closes, and released —
    less whatever it covered of the provider's later corrections — at the
    first close after the period's dispute window has ended with no issue on
    it still open (:mod:`services.marketplace.settlement`). A contract term,
    so the provider scope states it per provider and a listing or rider may
    state it otherwise.

    ``report_deadline`` is how long after accept the provider's own usage
    report is still taken as the request's usage (the settlement clock). It is
    a contract term, not a listing column: the contract is frozen on the
    snapshot at accept, so nothing edited afterwards can move the deadline an
    in-flight request is held to — the snapshot records the instant it falls
    on (``report_due_at``).

    Frozen (``LedgerConfig.frozen``): ``scope``, ``take_bps``,
    ``take_base``, the funding and ``report_deadline`` — every term — are
    fixed at insert; a version is only
    ever closed, from now on, by the next one's signing.
    """

    class Meta:
        table = "mkt_contracts"
        # Signed by the sign verb only: it checks the terms can rate what
        # they will govern, and a version is replaced, never edited.
        write_authority = "services.marketplace.contracts"
        constraints = [
            Check(
                "mkt_contract_take_bps",
                Q(take_bps__isnull=True)
                | (Q(take_bps__gte=0) & Q(take_bps__lte=10000)),
            ),
            Check(
                "mkt_contract_funding_bps",
                Q(provider_funding_bps__gte=0)
                & Q(platform_funding_bps__gte=0)
                & Q(provider_funding_bps__lte=10000)
                & Q(platform_funding_bps__lte=10000),
            ),
            Check(
                "mkt_contract_reserve_bps",
                Q(reserve_bps__gte=0) & Q(reserve_bps__lte=10000),
            ),
        ]

    class LedgerConfig:
        key = ("scope",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    scope: str = Field(max_length=100)
    kind: ContractKind = Field()
    provider_id: int | None = Field(
        default=None, foreign_key=Provider, on_delete="RESTRICT"
    )
    listing_id: int | None = Field(
        default=None, foreign_key=Listing, on_delete="RESTRICT"
    )
    customer_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    take_bps: int | None = Field(default=None)
    take_base: TakeBase = Field(default=TakeBase.DISCOUNTED)
    provider_funding_bps: int = Field(default=0)
    platform_funding_bps: int = Field(default=0)
    reserve_bps: int = Field(default=0)
    report_deadline: timedelta = Field(default=DEFAULT_REPORT_DEADLINE)
    # Whether the provider under these terms honours a customer's capped bid
    # (``max_price.enforcement = cap``): a request whose usage costs more than
    # its per-request bid is billed the bid, and the excess is a ``bid_cap``
    # line the PROVIDER funds up to what the sale leaves it owed (the take a
    # share of what is collected; any rest the platform's). An offer sold
    # under terms without it is never a candidate for a capped bid
    # (``cap_not_honoured``).
    honours_bid_cap: bool = Field(default=False)
    signed_by: int | None = Field(default=None)


# ── Modifiers ────────────────────────────────────────────────────────────────


class ModifierKind(Enum):
    """How a modifier lowers a list amount: ``percent`` — ``percent_bps``
    basis points of it; ``fixed`` — ``amount`` per ``per`` ``unit`` of one
    priced metric."""

    PERCENT = "percent"
    FIXED = "fixed"


class FundedBy(Enum):
    """Who pays for a discount. ``platform`` — a ``promo_expense`` line on
    the platform's book; ``provider`` — a debit on the provider's payable
    (it is owed that much less)."""

    PLATFORM = "platform"
    PROVIDER = "provider"


class Modifier(IntervalLedgerMixin, TimestampMixin, Model):
    """A promotion: a discount on the customer's list amount, funded by one
    party, for a span of time, on part of the market.

    **Scope** — ``offer_id``, ``listing_id`` and ``customer_org_id`` narrow
    it (each ``None`` = any; at least one is set): a sale is in scope when
    every set one equals the sale's. ``dimension`` narrows it to one priced
    dimension (``None`` = every one; a fixed modifier names one), and
    ``predicate_id`` to the sales its predicate matches, decided by the one
    matcher when the usage is rated (an output-phase predicate included).

    **Funding** — ``funded_by``: a platform promotion is the operator's; a
    provider promotion is its provider's own (``provider_id``) and reaches
    only that provider's listings.

    **Stacking** — a sale's discounts are its contract's funded discount,
    then its promotions: every matching ``stackable`` one, or — when any
    matching one is ``exclusive`` — only the highest ranked exclusive one
    (``priority`` desc, then the lower id). Each is computed on the LIST
    amount (discounts add, never compound) and taken in that order up to
    what is left of the list amount, so the customer never pays below zero.

    **Frozen at accept** — the promotions in scope when a request is
    accepted are written on its snapshot; a promotion that starts later, or
    ends before the usage arrives, never changes what that request owes. An
    interval-ledger row keyed by ``(owner, code)`` — one version of a code at
    a time per owner — and frozen (``LedgerConfig.frozen``): every term is
    fixed at insert; a promotion is only ever ended.
    """

    class Meta:
        table = "mkt_modifiers"
        write_authority = "services.marketplace.promotions"
        indexes = [Index(fields=("listing_id",), name="idx_mkt_modifier_listing")]
        constraints = [
            Check(
                "mkt_modifier_scoped",
                Q(offer_id__isnull=False)
                | Q(listing_id__isnull=False)
                | Q(customer_org_id__isnull=False),
            ),
            Check(
                "mkt_modifier_shape",
                (
                    Q(kind=ModifierKind.PERCENT.value)
                    & Q(percent_bps__gte=1)
                    & Q(percent_bps__lte=10000)
                    & Q(amount__isnull=True)
                )
                | (
                    Q(kind=ModifierKind.FIXED.value)
                    & Q(percent_bps__isnull=True)
                    & Q(amount__gt=0)
                    & Q(per__gt=0)
                    & Q(dimension__isnull=False)
                ),
            ),
            Check(
                "mkt_modifier_funder",
                (Q(funded_by=FundedBy.PLATFORM.value) & Q(owner="platform"))
                | (
                    Q(funded_by=FundedBy.PROVIDER.value)
                    & Q(provider_id__isnull=False)
                    & ~Q(owner="platform")
                ),
            ),
        ]

    class LedgerConfig:
        key = ("owner", "code")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    owner: str = Field(max_length=40)
    code: str = Field(max_length=64)
    kind: ModifierKind = Field()
    percent_bps: int | None = Field(default=None)
    amount: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    per: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    # A fixed modifier's unit: a registered unit of its metric's dimension
    # (``M_tokens``, ``min``); empty is the metric's canonical unit.
    unit: str = Field(default="", max_length=32)
    dimension: str | None = Field(default=None, max_length=100)
    funded_by: FundedBy = Field()
    provider_id: int | None = Field(
        default=None, foreign_key=Provider, on_delete="RESTRICT"
    )
    offer_id: int | None = Field(default=None, foreign_key=Offer, on_delete="RESTRICT")
    listing_id: int | None = Field(
        default=None, foreign_key=Listing, on_delete="RESTRICT"
    )
    customer_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    predicate_id: int | None = Field(
        default=None, foreign_key=Predicate, on_delete="RESTRICT"
    )
    exclusive: bool = Field(default=False)
    priority: int = Field(default=0)
    description: str = Field(default="", max_length=300)
    created_by: int | None = Field(default=None)


# ── Routing ──────────────────────────────────────────────────────────────────


class OfferIndex(TimestampMixin, Model):
    """One routable offer, flattened for the router's key lookup.

    A row exists exactly while its offer's listing is ``active`` and its
    provider is ``active``; it carries the offer's span, so "the live offers
    for this model, mode and tier at this instant" is one indexed read with no
    join. Rebuilt per listing inside the transaction that publishes or closes
    an offer or changes the listing's state.
    """

    class Meta:
        table = "mkt_offer_index"
        write_authority = "services.marketplace.market"
        indexes = [
            Index(fields=("model_id", "mode_id", "tier_id"), name="idx_mkt_route"),
        ]

    id: int = Field(primary_key=True, auto=True)
    offer_id: int = Field(foreign_key=Offer, on_delete="CASCADE", unique=True)
    listing_id: int = Field(foreign_key=Listing, on_delete="CASCADE", index=True)
    provider_id: int = Field(foreign_key=Provider, on_delete="CASCADE")
    model_id: int = Field(foreign_key=CatalogModel, on_delete="CASCADE")
    mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="CASCADE")
    tier_id: int = Field(foreign_key=ServiceTier, on_delete="CASCADE")
    predicate_id: int = Field(foreign_key=Predicate, on_delete="CASCADE")
    deployment_id: int | None = Field(default=None)
    valid_from: datetime = Field()
    valid_until: datetime | None = Field(default=None)
    # What the offer's deployment promised when the row was built — its
    # policy in force, the policy's attribute mask (the big-endian bytes of
    # the int :mod:`services.marketplace.attribute_bits` builds; empty for a
    # deployment with no policy, which carries no attribute at all), its
    # context limit and its region. Written by the rebuild, read by routing.
    deployment_policy_id: int | None = Field(default=None)
    region_id: int | None = Field(default=None)
    attr_mask: bytes = Field(default=b"")
    context_limit: int | None = Field(default=None)
    # When the policy's verified claims lapse to ``self`` (``None``: they do
    # not, or already have), and the mask they lapse to — so routing reads the
    # mask in force at ITS instant (``attribute_bits.row_mask``) and a lapse
    # routes at the instant it happens, whatever the lapse sweep has done.
    attested_until: datetime | None = Field(default=None)
    attr_mask_lapsed: bytes = Field(default=b"")


# ── Client applications ──────────────────────────────────────────────────────


class ClientAppState(Enum):
    """Whether a client application attributes requests. A retired app keeps
    the requests it was given; it attributes no new one."""

    ACTIVE = "active"
    RETIRED = "retired"


class ClientApp(TimestampMixin, Model):
    """An application of one customer organization that calls the router —
    the unit its traffic is attributed to.

    Registered by the organization (:mod:`services.marketplace.client_apps`),
    never inferred: a header can name an app, never mint one, so an unknown
    name never becomes a row (bounded cardinality, no free text stored).
    ``slug`` is how a request names it (``X-Client-App``), fixed at insert
    with the organization; ``origin`` is the https origin a browser request's
    ``Referer`` is matched against. ``public`` is the organization's consent
    to show the app by name on a public leaderboard. At most
    :data:`~services.marketplace.client_apps.MAX_CLIENT_APPS_PER_ORG` per
    organization, retired ones included.
    """

    class Meta:
        table = "mkt_client_apps"
        unique_together = [("org_id", "slug")]
        immutable_columns = ("org_id", "slug")
        write_authority = "services.marketplace.client_apps"

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", index=True)
    slug: str = Field(max_length=64)
    display_name: str = Field(max_length=120)
    origin: str = Field(default="", max_length=255)
    public: bool = Field(default=False)
    state: ClientAppState = Field(default=ClientAppState.ACTIVE, editable=False)
    created_by: int | None = Field(default=None)


class PolicyScope(Enum):
    """Where a customer's routing policy is set: the whole organization, one
    of its client applications, or one of its keys (most general first)."""

    ORG = "org"
    APP = "app"
    KEY = "key"


class RoutingPolicy(IntervalLedgerMixin, TimestampMixin, Model):
    """A customer's routing policy at one scope, for a span.

    ``body`` is a provider-policy body (:mod:`services.marketplace.routing`),
    validated and stored in its canonical form: only the fields the scope
    states. ``mandatory`` names the preference fields (``sort``, ``order``,
    ``pin``, ``allow_fallbacks``) a narrower scope may not state otherwise;
    restrictions only ever narrow, mandatory or not. ``scope_ref`` is the
    client application's or the key's id (0 for the organization).
    ``generation`` is the routing-policy generation the write raised: every
    compiled policy is keyed by the generations of the rows it folds.

    One interval at a time per ``(org, scope, scope_ref)``; a policy that
    changes is a new interval, a cleared one is closed — never edited
    (``LedgerConfig.frozen``). Written only by the routing verbs.
    """

    class Meta:
        table = "mkt_routing_policies"
        write_authority = "services.marketplace.routing"
        constraints = [
            Check(
                "mkt_routing_policy_scope_ref",
                (Q(scope=PolicyScope.ORG.value) & Q(scope_ref=0))
                | (~Q(scope=PolicyScope.ORG.value) & Q(scope_ref__gte=1)),
            ),
        ]

    class LedgerConfig:
        key = ("org_id", "scope", "scope_ref")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", index=True)
    scope: PolicyScope = Field()
    scope_ref: int = Field(default=0)
    body: dict[str, JSONValue] = Field(default_factory=dict)
    mandatory: list[str] = Field(default_factory=list)
    set_by: int | None = Field(default=None)
    generation: int = Field()


class KeyAppBinding(IntervalLedgerMixin, TimestampMixin, Model):
    """An organization key bound to one of its applications for a span: every
    request sent with the key is that application's, whatever the request's
    headers say. One binding at a time per key (the interval ledger's
    exclusion constraint); a binding that ends is closed, never deleted, and
    which app it names is fixed at insert (``LedgerConfig.frozen``)."""

    class Meta:
        table = "mkt_key_app_bindings"
        write_authority = "services.marketplace.client_apps"

    class LedgerConfig:
        key = ("key_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    key_id: int = Field(foreign_key=OrgAPIKey, on_delete="RESTRICT", index=True)
    app_id: int = Field(foreign_key=ClientApp, on_delete="RESTRICT", index=True)
    created_by: int | None = Field(default=None)


class BidEnforcement(Enum):
    """What a per-request bid does when the usage costs more than it: ``route``
    — it was a routing filter, the usage is billed as measured (the default);
    ``cap`` — the charge is the bid, the excess funded by the provider (only
    offers whose terms honour capped bids are candidates)."""

    ROUTE = "route"
    CAP = "cap"


class CeilingScope(Enum):
    """Whom a spend ceiling binds: every member (and member's key) holding an
    organization role, one key, or one client application."""

    ROLE = "role"
    KEY = "key"
    APP = "app"


class SpendCeiling(IntervalLedgerMixin, TimestampMixin, Model):
    """The most a principal of an organization may bid, for a span — an RBAC
    grant of spend authority, set by the organization's billing
    administrators (``billing.ceilings.set``).

    ``max_price`` is a ``max_price`` object of the routing language
    (:mod:`services.marketplace.routing`), stored canonical: the most per
    request and per canonical unit of each metric, in the buyer's currency.
    A request is routed under every ceiling that binds it — its key's, its
    attributed application's and, for its member's roles, the most any of
    those roles grants — each a cap from one more source, folded as every cap
    is (the minimum): a caller may bid less, never more (403
    ``bid_above_ceiling``, naming the ceiling).

    ``role`` names the organization role of a ``role`` ceiling (empty
    otherwise); ``scope_ref`` the key's or the application's id (0 for a
    role); ``currency`` the currency its amounts are in — a ceiling binds a
    request billed in that currency, and a principal a ceiling binds in any
    currency is refused a request in a currency none of its ceilings names
    (fail closed: an amount is never read in another currency). One
    interval per ``(org, scope, role, scope_ref, currency)``; frozen — a
    changed ceiling is a new interval. Written only by
    :mod:`services.marketplace.bids`.
    """

    class Meta:
        table = "mkt_spend_ceilings"
        write_authority = "services.marketplace.bids"
        constraints = [
            Check(
                "mkt_spend_ceiling_scope",
                (Q(scope=CeilingScope.ROLE.value) & ~Q(role="") & Q(scope_ref=0))
                | (
                    ~Q(scope=CeilingScope.ROLE.value) & Q(role="") & Q(scope_ref__gte=1)
                ),
            ),
        ]

    class LedgerConfig:
        key = ("org_id", "scope", "role", "scope_ref", "currency")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", index=True)
    scope: CeilingScope = Field()
    role: str = Field(default="", max_length=64)
    scope_ref: int = Field(default=0)
    currency: str = Field(max_length=3)
    max_price: dict[str, JSONValue] = Field(default_factory=dict)
    set_by: int | None = Field(default=None)
    generation: int = Field()


# ── Traffic ──────────────────────────────────────────────────────────────────


class RequestState(Enum):
    """Where one inference request is in its life."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class AttemptOutcome(Enum):
    """What one routing attempt did. Telemetry, never money. ``dispatched``
    is accept's (the attempt routed); the others are the router's report of
    how it ended (:class:`AttemptTiming`)."""

    DISPATCHED = "dispatched"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class UsageSource(Enum):
    """Where a usage record came from. When a request has several, the rater
    prices the best billable one: an accepted issue's adjustment, then a
    provider report, then the stream trailer. The router's estimate is never
    billable — it becomes a :class:`UsageHold`, never a ledger line."""

    ADJUSTMENT = "adjustment"
    PROVIDER_REPORT = "provider_report"
    STREAM_TRAILER = "stream_trailer"
    ROUTER_ESTIMATE = "router_estimate"


class UsageFinality(Enum):
    """Where a usage record is on the settlement clock.

    ``provisional`` — may still be replaced by a better source (a trailer
    until the provider reports or the deadline passes). ``final`` — the
    request's usage, by a provider report before the deadline or by the
    finalize job at it. ``superseded`` — replaced; never rated again.
    ``disputed`` — a report that arrived after the request's usage was final:
    held by an open :class:`UsageIssue`, never rated as it stands.
    """

    PROVISIONAL = "provisional"
    FINAL = "final"
    SUPERSEDED = "superseded"
    DISPUTED = "disputed"


PENDING_STATES: frozenset[RequestState] = frozenset(
    {RequestState.QUEUED, RequestState.RUNNING}
)
"""The states of a request still in flight: it holds a place in its quota
pool, and — a batch item — it may still complete."""


class InferenceRequest(TimestampMixin, Model):
    """One call a customer organization made: its state.

    The mutable half of a request. What it was sold under — the mode and tier
    it asked for included — is its :class:`RequestSnapshot`; what it used is
    its :class:`UsageRecord` rows; how each dispatch of it performed is its
    :class:`AttemptTiming` rows (telemetry, one per attempt — a request has
    many attempts when it falls back, so no timing is a column here). No
    billable quantity is a column here — a new meter is a metric code on a
    usage record, never a migration of this table. The ``cancelled`` state
    is the router's to report (:func:`services.marketplace.traffic.cancel_request`:
    a request in flight, billed only what its usage measured).
    ``failed`` with ``error_code = "timeout"`` is
    the timeout's (below).

    ``pool_mode_id`` is the fulfillment mode whose quota pool the request
    draws from, fixed at accept (:func:`services.marketplace.quotas.pool_of`:
    priority draws from realtime, batch from its own). ``key_id``,
    ``listing_id`` and ``offer_id`` are the rest of the sale's quota scope —
    the key it was sent with (none for a session), the listing and the offer
    it was sold on — fixed at accept beside the pool, so the in-flight count
    of any grant's scope is one read of this table
    (:mod:`services.marketplace.quotas`). ``due_by`` is a batch item's window:
    it completes before then or expires, billed nothing; ``None`` for a
    request answered in the call. ``timeout_at`` is such a request's answer
    deadline (accept + its mode's ``default_sla``): one still pending then is
    failed as timed out (``error_code = "timeout"``), billed nothing, and no
    longer holds a place in flight; ``None`` for a batch item or a mode with
    no deadline.

    ``parent_request_id`` is the request this one falls back from
    (:func:`services.marketplace.fallback.fall_back`: the router's attempt
    on the parent failed, and the next candidate of the parent's frozen route
    was admitted as this NEW request, with its own snapshot) — ``None`` for
    a request accepted in its own right. Unique: a request falls back once;
    a second attempt falls back from the child.

    ``state`` moves only under the request's row lock, through the verbs
    that decide it (a column-scoped write authority): usage that completes a
    request (:func:`services.marketplace.traffic.complete_request`, from the
    router's trailer or a provider's report), the expiry of a batch item past
    its window (:mod:`~services.marketplace.batch`), the timeout of a
    request answered in the call
    (:func:`~services.marketplace.traffic.fail_timed_out`) and the failure
    a fallback closes its parent with
    (:func:`~services.marketplace.traffic.fail_for_fallback`), and the
    router's report of a request that failed in flight with nothing to fall
    back to (:func:`~services.marketplace.traffic.fail_request`) — so a request
    completed and expired (or timed out) at once is impossible: whichever
    holds the lock first decides, the other reads what it decided.
    """

    class Meta:
        table = "mkt_requests"
        # Who the request is, who pays for it, the quota scope it draws from
        # and its deadlines never change; its state and timings do.
        immutable_columns = (
            "uid",
            "org_id",
            "pool_mode_id",
            "key_id",
            "listing_id",
            "offer_id",
            "due_by",
            "timeout_at",
            "parent_request_id",
        )
        write_authority = WriteAuthority(
            services=(
                "services.marketplace.traffic",
                "services.marketplace.batch",
            ),
            columns=frozenset({"state", "finished_at", "error_code"}),
            verbs=(
                (
                    "state",
                    "traffic.ingest_usage / traffic.fail_timed_out / "
                    "traffic.cancel_request / traffic.fail_for_fallback / "
                    "traffic.fail_request / batch.expire_due_items",
                ),
                (
                    "finished_at",
                    "traffic.ingest_usage / traffic.fail_timed_out / "
                    "traffic.cancel_request / traffic.fail_for_fallback / "
                    "traffic.fail_request / batch.expire_due_items",
                ),
                (
                    "error_code",
                    "traffic.fail_timed_out / traffic.fail_for_fallback / "
                    "traffic.fail_request",
                ),
            ),
        )
        indexes = [
            Index(fields=("org_id", "-created_at"), name="idx_mkt_req_org"),
            # The quota pool's in-flight count at accept.
            Index(fields=("org_id", "pool_mode_id", "state"), name="idx_mkt_req_pool"),
            # The batch expiry job's read: pending items by window end.
            Index(fields=("state", "due_by"), name="idx_mkt_req_due"),
            # The timeout job's read: pending requests by answer deadline.
            Index(fields=("state", "timeout_at"), name="idx_mkt_req_timeout"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    uid: str = Field(unique=True, max_length=40)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    pool_mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    listing_id: int = Field(foreign_key=Listing, on_delete="RESTRICT")
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    state: RequestState = Field(default=RequestState.QUEUED, editable=False)
    due_by: datetime | None = Field(default=None)
    timeout_at: datetime | None = Field(default=None)
    error_code: str = Field(default="", max_length=64, editable=False)
    finished_at: datetime | None = Field(default=None, editable=False)
    parent_request_id: int | None = Field(
        default=None, foreign_key="mkt_requests", on_delete="RESTRICT", unique=True
    )


class RequestSnapshot(TimestampMixin, Model):
    """What a request was sold under, frozen at accept.

    The offer, its listing and deployment, the mode and tier, the provider
    and the organization it was, the rate card and the contract in force at
    ``priced_at``. The rater prices a request's
    usage against THIS card and splits it by THIS contract's take, whatever
    the offer, the listing, the index or the contracts say later: pausing a
    listing, closing an offer or signing a new contract version after accept
    changes what new requests can buy, never what an in-flight one owes. Append-only — the database refuses an UPDATE.

    ``declared`` holds the input quantities the caller declared (metric code →
    quantity), ``attributes`` the input facts it declared (a matchable
    input metric code → its value: ``reasoning_effort = high``), ``quoted``
    the authorized input lines (dimension → exact amount): a quote, not
    usage. Output is never quoted as a binding number. The input facts are
    what the predicate matcher reads again when the rater prices the usage,
    so a price chosen at accept is chosen the same way at rating.

    ``report_due_at`` is the settlement clock's deadline, frozen at accept:
    ``priced_at`` plus the frozen contract's ``report_deadline`` — for a batch
    item, the end of its window (``InferenceRequest.due_by``) plus that
    deadline, since the item may run at any instant of its window. Before it, a
    provider report supersedes the request's provisional usage; at it, the
    finalize job makes the best usage final; after it, a report opens an issue
    instead of re-rating.

    ``quota_tokens`` is what the sale charges a tokens-per-minute quota: the
    declared input plus the most output it may produce (``max_tokens_out``)
    — a reservation of rate, never usage and never billed.

    ``modifier_ids`` are the promotions (:class:`Modifier`) in scope for the
    sale at ``priced_at``, frozen like the contract: the rater applies these
    and no other, so a promotion published after accept never reaches the
    request and one ended after accept still does.
    """

    class Meta:
        table = "mkt_request_snapshots"
        append_only = True
        indexes = [
            # A quota scope's rate windows (requests and tokens per minute,
            # requests per day): the organization's sales since an instant.
            Index(fields=("org_id", "priced_at"), name="idx_mkt_snap_rate"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", unique=True
    )
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", index=True)
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    user_id: int | None = Field(default=None)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="RESTRICT")
    mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    tier_id: int = Field(foreign_key=ServiceTier, on_delete="RESTRICT")
    listing_id: int = Field(foreign_key=Listing, on_delete="RESTRICT")
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT", index=True)
    deployment_id: int | None = Field(
        default=None, foreign_key=Deployment, on_delete="RESTRICT"
    )
    provider_id: int = Field(foreign_key=Provider, on_delete="RESTRICT")
    # The organization the provider was at accept — the party its payable
    # lines name, on every rating and re-rating of the request, whatever the
    # provider row says later.
    provider_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="RESTRICT")
    contract_id: int = Field(foreign_key=Contract, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    priced_at: datetime = Field()
    report_due_at: datetime = Field()
    declared: dict[str, int] = Field(default={})
    quoted: dict[str, str] = Field(default={})
    attributes: dict[str, str] = Field(default={})
    quota_tokens: int = Field(default=0)
    modifier_ids: list[int] = Field(default_factory=list)
    # The customer's application the request was attributed to at accept
    # (services.marketplace.client_app_attribution.resolve_client_app) — None is
    # unattributed. Frozen with the rest: a re-rating or a report reads what
    # the request was, whatever the app is called or bound to later.
    client_app_id: int | None = Field(
        default=None, foreign_key=ClientApp, on_delete="RESTRICT"
    )
    # What the deployment promised at accept (the policy interval in force
    # on the index row the sale was routed from; None: it declared none) and
    # the attribute mask routing and the matcher read then — frozen, so a
    # rating's predicates decide on the offer as it was sold, and a later
    # promise (or a lapsed attestation) never reaches this request.
    deployment_policy_id: int | None = Field(
        default=None, foreign_key=DeploymentPolicy, on_delete="RESTRICT"
    )
    attr_mask: bytes = Field(default=b"")
    # The route the request was admitted from, frozen in the accept's own
    # transaction: the ranked candidates (the first ROUTE_TOP_K offer ids, in
    # order), the request's own ``provider`` policy in canonical form (empty:
    # none) and the parameters it declared — everything the fallback verb
    # (services.marketplace.fallback) needs to route the next candidate, so a
    # request can always fall back whatever became of its RouteDecision
    # (telemetry, written in the background). A batch item freezes the policy
    # and parameters its job was routed under; its candidates stay empty (a
    # batch item never falls back).
    route_candidates: list[int] = Field(default_factory=list)
    request_policy: dict[str, JSONValue] = Field(default_factory=dict)
    used_parameters: list[str] = Field(default_factory=list)
    # The spot ask the sale was priced at (services.marketplace.spot): the
    # tick in force at accept (for a batch item, at submission) — its id,
    # seq and instant, and its prices themselves (metric → exact decimal
    # string: the customer's ask and, under a spread contract, the
    # provider's). The rater overlays these on the frozen card and reads no
    # tick (I8), so the tick table's retention never reaches money. None /
    # empty: no spot price applied (the card's own prices).
    spot_tick_id: int | None = Field(default=None, db_type="BIGINT")
    spot_seq: int | None = Field(default=None, db_type="BIGINT")
    spot_effective_at: datetime | None = Field(default=None)
    spot_prices: dict[str, str] = Field(default_factory=dict)
    spot_provider_prices: dict[str, str] = Field(default_factory=dict)
    # The price lock the accept honoured (empty: none): the digest of the
    # signed lock (services.marketplace.price_locks); the locked tick's
    # prices are the spot prices above, even when a newer tick was in force.
    price_lock_id: str = Field(default="", max_length=64)
    # The customer's per-request bid in force at accept — the least
    # ``max_price.request`` of every source that states one (the
    # organization, its spend ceilings, the app, the key, the request) — and
    # how it is enforced: ``route``, a routing filter (the usage is billed as
    # measured); ``cap``, the charge never passes it (the excess funded as
    # ``bid_cap`` lines, services.marketplace.rating).
    # None / None: no per-request bid.
    bid_request: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    bid_enforcement: BidEnforcement | None = Field(default=None)


class Attempt(TimestampMixin, Model):
    """One routing attempt of a request against an offer, as accept routed
    it. Never billable; how it performed is its :class:`AttemptTiming`."""

    class Meta:
        table = "mkt_attempts"
        append_only = True

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", index=True
    )
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    outcome: AttemptOutcome = Field(default=AttemptOutcome.DISPATCHED)
    error: str = Field(default="", max_length=500)


class ErrorClass(Enum):
    """Why an attempt did not succeed — a bounded set, so it is also a
    metric label. ``none`` for an attempt that succeeded."""

    NONE = "none"
    CONNECT = "connect"
    TLS = "tls"
    UPSTREAM_4XX = "upstream_4xx"
    UPSTREAM_429 = "upstream_429"
    UPSTREAM_5XX = "upstream_5xx"
    TIMEOUT_FIRST_BYTE = "timeout_first_byte"
    TIMEOUT_TOTAL = "timeout_total"
    STREAM_BROKEN = "stream_broken"
    CONTENT_FILTER = "content_filter"
    CLIENT_CANCEL = "client_cancel"
    REFUSED_POLICY = "refused_policy"
    REFUSED_PRICE = "refused_price"
    # The upstream answered, and the usage it reported was refused (a
    # malformed or contradictory trailer): the request fails at once, billed
    # nothing, rather than wait out its answer deadline.
    USAGE_REFUSED = "usage_refused"


ATTEMPT_TIMING_KEEP = timedelta(days=35)
"""How long an attempt's fact row lives."""


class AttemptTiming(TimestampMixin, Model):
    """One dispatch attempt as the router measured it — telemetry, never money.

    Written once per attempt, idempotent by ``{uid}:{attempt_no}``, through a
    buffered writer (:mod:`services.marketplace.analytics`): the report that
    carries it pays an append, never a database round trip. Never read by the
    rater, the finalize job or settlement. The request's dimensions are
    copied from its snapshot at ingest (``org_id`` … ``client_app_id``, and
    ``priced_at``, the instant the rollup buckets it at — its ledger lines'
    too), so a rollup never joins back; ``observed_at`` is when the report
    arrived. ``request_id`` is no foreign key — telemetry may outlive the
    rows it describes, and the request is checked at ingest.

    Durations are integer microseconds on the router's one monotonic clock
    (never a difference of two hosts' wall clocks), each the platform metric
    of its name (:mod:`hyperdjango.metrics_catalog`: ``queue_duration`` …):
    ``queue_us`` from the router holding the request to dispatch (its own
    queue — never priced), ``route_us`` to accept, ``ttfb_us`` / ``ttft_us``
    / ``ttft_content_us`` / ``e2e_us`` from dispatch to the first byte, the
    first token, the first content token and the last token
    (``request_duration``), ``client_e2e_us`` from the router holding the
    request to the response written. ``None`` when the mark was never
    reached (no token on a failed attempt; no token timing on a response
    that was not streamed). The token columns are the usage the same report
    stated (every input token, cache reads, cache writes, generated output),
    ``None`` for an attempt that produced none; ``characters`` the
    characters in and out it stated (``characters_in`` + ``characters_out``,
    the tokenizer-independent size). ``currency`` is the snapshot's: a
    rollup cell is one currency. ``itl`` is the attempt's
    inter-token gaps as an exponential histogram
    (:data:`hyperdjango.sketch.LATENCY_US`), streamed attempts only.
    ``provider_claimed_ttft_us`` is what the provider said — a cross-check,
    never merged into what the router measured. Rows live
    :data:`ATTEMPT_TIMING_KEEP` (the retention sweeper's), folded into
    :class:`PerfRollup` long before.
    """

    class Meta:
        table = "mkt_attempt_timings"
        append_only = True
        # The facts live 35 days; what they add up to lives in the rollups.
        retention = Retention(keep=ATTEMPT_TIMING_KEEP)
        indexes = [
            Index(fields=("request_id",), name="idx_mkt_timing_request"),
            Index(fields=("org_id", "observed_at"), name="idx_mkt_timing_org"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    idempotency_key: str = Field(unique=True, max_length=80)
    request_id: int = Field(big=True)
    attempt_no: int = Field()
    observed_at: datetime = Field()
    # The request's snapshot's priced_at, copied at ingest: the instant the
    # rollup buckets the attempt at — the one its ledger lines are bucketed
    # at — so a request's tokens, timings and money land in one bucket.
    priced_at: datetime = Field()
    org_id: int = Field()
    key_id: int | None = Field(default=None)
    client_app_id: int | None = Field(default=None)
    model_id: int = Field()
    listing_id: int = Field()
    provider_id: int = Field()
    # The provider's organization at accept (the snapshot's): an attempt
    # whose customer is it is the provider's own traffic, which a demand
    # formula never reads as demand.
    provider_org_id: int = Field()
    deployment_id: int | None = Field(default=None)
    offer_id: int = Field()
    mode_id: int = Field()
    tier_id: int = Field()
    currency: str = Field(max_length=3)
    outcome: AttemptOutcome = Field()
    error_class: ErrorClass = Field(default=ErrorClass.NONE)
    upstream_status: int | None = Field(default=None)
    streamed: bool = Field(default=False)
    client_cancelled: bool = Field(default=False)
    queue_us: int = Field(big=True)
    route_us: int = Field(big=True)
    ttfb_us: int | None = Field(default=None, big=True)
    ttft_us: int | None = Field(default=None, big=True)
    ttft_content_us: int | None = Field(default=None, big=True)
    e2e_us: int | None = Field(default=None, big=True)
    client_e2e_us: int | None = Field(default=None, big=True)
    input_total: int | None = Field(default=None, big=True)
    cache_read: int | None = Field(default=None, big=True)
    cache_write: int | None = Field(default=None, big=True)
    out_gen: int | None = Field(default=None, big=True)
    # out_gen's two parts when the report stated or derived them (a report
    # of tokens_out alone splits nothing): content_tokens_out, reasoning_tokens.
    content_out: int | None = Field(default=None, big=True)
    reasoning: int | None = Field(default=None, big=True)
    characters: int | None = Field(default=None, big=True)
    itl: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    provider_claimed_ttft_us: int | None = Field(default=None, big=True)


WRITER_DROP_KEEP = timedelta(days=35)
"""How long a record of dropped attempt rows is kept (as the facts are)."""


class WriterDrop(TimestampMixin, Model):
    """Rows a serving process's buffered writer dropped at its bound, recorded
    by that process after its next flush that succeeded
    (:class:`hyperdjango.batchwriter.DroppedRows`).

    The live counter (``hyperdjango_ledger_rows_dropped_total``) is one
    process's since it started; this table is every process's, for as long
    as :data:`WRITER_DROP_KEEP` — what ``hyper doctor``'s
    ``marketplace.timing_writer_drops`` reads to answer "were attempts lost
    in the last day, anywhere". Append-only: one row per report.

    The same shape records a process's perf board refreshes that failed
    (``ledger = "marketplace.perf_board"``, ``rows`` the failed refreshes,
    ``error`` the last one's exception class) — what
    ``marketplace.perf_board_stale`` reads."""

    class Meta:
        table = "mkt_writer_drops"
        append_only = True
        retention = Retention(keep=WRITER_DROP_KEEP)
        indexes = [
            Index(fields=("ledger", "last_dropped_at"), name="idx_mkt_drop_ledger"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    ledger: str = Field(max_length=64)
    rows: int = Field(big=True)
    first_dropped_at: datetime = Field()
    last_dropped_at: datetime = Field()
    host: str = Field(max_length=255)
    pid: int = Field()
    error: str = Field(default="", max_length=64)


# ── Route decisions ──────────────────────────────────────────────────────────


class RouteOutcome(Enum):
    """How one accept's routing ended — a bounded set, so it is also a
    label: routed, or which refusal. A batch item's decision is one of
    these too: ``batch_refused`` is an item its own routing left offers for,
    in a batch refused for another item's refusal or for no one offer
    serving every item (:mod:`services.marketplace.batch`)."""

    ROUTED = "routed"
    REFUSED_POLICY = "refused_policy"
    REFUSED_PRICE = "refused_price"
    NO_OFFER = "no_offer"
    ACCESS_DENIED = "access_denied"
    QUOTA = "quota"
    NOT_RESERVED = "not_reserved"
    NO_CONTRACT = "no_contract"
    UNRATABLE = "unratable"
    PRICE_LOCK_INVALID = "price_lock_invalid"
    OFFER_REF_INVALID = "offer_ref_invalid"
    PEER_CREDIT = "peer_credit"
    BATCH_REFUSED = "batch_refused"


ROUTE_DECISION_KEEP = timedelta(days=35)
"""How long a route decision lives (as the attempt facts do)."""


class RouteDecision(TimestampMixin, Model):
    """Why one accept was routed where it was, or refused — telemetry, never
    money (the chosen offer is ALSO on the request's snapshot, which is the
    money truth).

    One row per accept, refused or not, and one per batch item, written
    through a background-only buffered writer
    (:mod:`services.marketplace.route_decisions`), idempotent by the
    request's ``uid`` (a refused accept's or batch item's uid names no
    request row; ``request_id`` is then ``None``). ``decided_at`` is the accept instant.
    ``policy_key`` is the compiled policy's generation key (the layers'
    generations, the registry's, a digest of the request's own policy);
    ``seed`` the sort's seed (hex; the default sort's draw is reproduced from
    it); ``candidates`` the ranked offer ids, the first
    :data:`~services.marketplace.candidates.ROUTE_TOP_K`; ``excluded`` the
    exclusions counted by reason code and ``excluded_offers`` the first
    :data:`ROUTE_EXCLUDED_KEEP` of them by offer id (what explain reads —
    filtered by disclosure when it is read, never when it is written);
    ``demoted`` how many candidates were ranked behind the healthy ones;
    ``fallbacks`` how many candidates an offer- or listing-scoped quota
    refused before the chosen one; ``board_stale`` whether the perf board
    was read as stale. ``request_policy`` is the request's own ``provider``
    object in its canonical form (empty: it stated none) and
    ``used_parameters`` the parameters it declared. The fallback verb never
    reads this row: what it needs is frozen on the request's snapshot, in
    the accept's transaction (:attr:`RequestSnapshot.route_candidates`), so
    a decision dropped or late changes no request's ability to fall back."""

    class Meta:
        table = "mkt_route_decisions"
        append_only = True
        retention = Retention(keep=ROUTE_DECISION_KEEP)
        indexes = [
            Index(fields=("request_id",), name="idx_mkt_route_request"),
            Index(fields=("decided_at", "outcome"), name="idx_mkt_route_outcome"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    uid: str = Field(unique=True, max_length=80)
    request_id: int | None = Field(default=None, big=True)
    decided_at: datetime = Field()
    org_id: int = Field(index=True)
    key_id: int | None = Field(default=None)
    client_app_id: int | None = Field(default=None)
    model_id: int = Field()
    mode_id: int = Field()
    tier_id: int = Field()
    currency: str = Field(max_length=3)
    policy_key: str = Field(max_length=200)
    seed: str = Field(max_length=16)
    sort: str = Field(max_length=16)
    candidates: list[int] = Field(default_factory=list)
    chosen_offer_id: int | None = Field(default=None)
    excluded: dict[str, int] = Field(default={})
    excluded_offers: dict[str, str] = Field(default={})
    demoted: int = Field(default=0)
    fallbacks: int = Field(default=0)
    board_stale: bool = Field(default=False)
    outcome: RouteOutcome = Field()
    request_policy: dict[str, JSONValue] = Field(default_factory=dict)
    used_parameters: list[str] = Field(default_factory=list)
    # The customer's bids in force for the accept (every source folded,
    # services.marketplace.routing): per request, and per canonical unit of
    # each metric (exact decimal strings) — the market's bid distribution —
    # and, for a refusal on price, the least the request would have cost
    # (the lowest worst case among the offers its bid excluded): the
    # market's unfilled demand. Telemetry, like the rest of the row.
    bid_request: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    bid_unit: dict[str, str] = Field(default={})
    unfilled_worst: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )


ROUTE_EXCLUDED_KEEP = 64
"""How many excluded offers a route decision names by id (the counts cover
every one)."""


# ── Analytics rollups ────────────────────────────────────────────────────────


class Grain(Enum):
    """Who a rollup row is for, which fixes the dimensions its cell keys.

    ``market`` — model, listing (its provider), deployment, mode, tier,
    streamed: the market's numbers, no customer in them. ``customer`` — an
    organization's own traffic by client app, model, listing, mode,
    streamed. ``customer_key`` — an organization's traffic by key and model.
    ``demand`` — the market's route decisions by model, mode and tier: bids
    stated and refusals on price, routed or not (the spot market's demand
    side, SP1-6; no sale's traffic in it). Every cell is also one
    currency."""

    MARKET = "market"
    CUSTOMER = "customer"
    CUSTOMER_KEY = "customer_key"
    DEMAND = "demand"


class RollupBucket(Enum):
    """The span one rollup row covers, starting at its ``bucket_start``."""

    MINUTE = "minute"
    HOUR = "hour"
    DAY = "day"


GRAIN_BUCKETS: frozendict[Grain, tuple[RollupBucket, ...]] = frozendict(
    {
        Grain.MARKET: (RollupBucket.MINUTE, RollupBucket.HOUR, RollupBucket.DAY),
        Grain.CUSTOMER: (RollupBucket.HOUR, RollupBucket.DAY),
        Grain.CUSTOMER_KEY: (RollupBucket.DAY,),
    }
)
"""The buckets each grain of a sale's contributions (an attempt's, a ledger
line's) is kept at, finest first."""

DEMAND_BUCKETS: tuple[RollupBucket, ...] = (
    RollupBucket.MINUTE,
    RollupBucket.HOUR,
    RollupBucket.DAY,
)
"""The buckets the ``demand`` grain (route decisions) is kept at."""


def buckets_of(grain: Grain) -> tuple[RollupBucket, ...]:
    """The buckets ``grain`` is kept at, finest first."""
    return DEMAND_BUCKETS if grain is Grain.DEMAND else GRAIN_BUCKETS[grain]


MINUTE_KEEP = timedelta(hours=48)
HOUR_KEEP = timedelta(days=90)
DAY_KEEP = timedelta(days=3 * 366)
KEY_DAY_KEEP = timedelta(days=400)


def rollup_keep(grain: Grain, bucket: RollupBucket) -> timedelta:
    """How long a row of ``grain`` at ``bucket`` lives past its start — what
    :class:`PerfRollup`'s retention rules say, and what the rollup job reads
    so it never writes a row the sweeper would take straight back."""
    if bucket is RollupBucket.MINUTE:
        return MINUTE_KEEP
    if bucket is RollupBucket.HOUR:
        return HOUR_KEEP
    return KEY_DAY_KEEP if grain is Grain.CUSTOMER_KEY else DAY_KEEP


class PerfRollup(TimestampMixin, Model):
    """What a cell's attempts and ledger lines added up to over one bucket.

    One row per ``(grain, bucket, bucket_start, cell)``; ``cell`` is the
    canonical text of the grain's dimensions (``m=12|l=3|…``), and the same
    dimensions are typed columns for filtering (``None`` where the grain has
    no such dimension). Written only by :mod:`services.marketplace.rollups`,
    which folds each fact and each ledger line into the rows of its cell
    once (a watermark per source), and read by every analytics surface —
    never the facts.

    Every measure is an exact sum that MERGES by addition: counts and
    integer token sums, :class:`~hyperdjango.sketch.ExpHistogram` sketches
    (bucket-wise addition), Decimal money. So the rows of any group of cells
    or buckets merge into the group's row exactly — an hour's row equals the
    merge of its minutes — and a ratio (a price, a rate, a hit ratio) is
    computed when read, never stored.

    ``streamed`` is a TIMING dimension: an attempt's cell carries it, a
    ledger line's (which does not know) carries ``None``; a reader grouping
    by model merges both. ``collapsed`` is an organization's "other" cell
    of a customer grain: its traffic past the cardinality cap
    (:mod:`services.marketplace.rollups`), with every dimension but the
    organization and currency ``None``.

    Money (``amount_*``, ``*_by_dim`` as exact decimal strings, keyed by
    metric code) is what the customer's receivable was charged, net of
    reversals — a re-rating nets in the rows of the request's own bucket —
    and the list amount before discounts. ``qty_by_dim`` is the billed
    quantity, canonical. ``orgs`` is the sorted distinct customer
    organizations, saturated at :data:`ORGS_SATURATE` ids (enough for any
    k-anonymity threshold under it).
    """

    class Meta:
        table = "mkt_perf_rollups"
        write_authority = ("services.marketplace.rollups", "hyperdjango.retention")
        unique_together = [("grain", "bucket", "bucket_start", "cell")]
        retention = (
            Retention(keep=MINUTE_KEEP, field="bucket_start", where=Q(bucket="minute")),
            Retention(keep=HOUR_KEEP, field="bucket_start", where=Q(bucket="hour")),
            Retention(
                keep=DAY_KEEP,
                field="bucket_start",
                where=Q(bucket="day") & ~Q(grain="customer_key"),
            ),
            Retention(
                keep=KEY_DAY_KEEP,
                field="bucket_start",
                where=Q(bucket="day", grain="customer_key"),
            ),
        )
        indexes = [
            Index(
                fields=("grain", "bucket", "model_id", "bucket_start"),
                name="idx_mkt_perf_model",
            ),
            Index(
                fields=("grain", "bucket", "org_id", "bucket_start"),
                name="idx_mkt_perf_org",
            ),
            # The provider's own view reads its cells by provider; the public
            # page and the customer's market side read the listings they
            # name — each a range of one index, not the whole market window
            # filtered after.
            Index(
                fields=("grain", "bucket", "provider_id", "bucket_start"),
                name="idx_mkt_perf_provider",
            ),
            Index(
                fields=("grain", "bucket", "listing_id", "bucket_start"),
                name="idx_mkt_perf_listing",
            ),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    grain: Grain = Field()
    bucket: RollupBucket = Field()
    bucket_start: datetime = Field()
    cell: str = Field(max_length=200)
    # The cell's dimensions (no foreign keys: analytics outlives what it
    # describes, and every id was checked where the fact was taken).
    model_id: int | None = Field(default=None)
    listing_id: int | None = Field(default=None)
    provider_id: int | None = Field(default=None)
    deployment_id: int | None = Field(default=None)
    mode_id: int | None = Field(default=None)
    tier_id: int | None = Field(default=None)
    org_id: int | None = Field(default=None)
    client_app_id: int | None = Field(default=None)
    key_id: int | None = Field(default=None)
    streamed: bool | None = Field(default=None)
    currency: str = Field(max_length=3)
    collapsed: bool = Field(default=False)
    # A market cell of the platform's synthetic probes (their own cells:
    # never mixed into organic numbers, never demand).
    probe: bool = Field(default=False)
    # Counts.
    attempts: int = Field(default=0, big=True)
    requests: int = Field(default=0, big=True)
    # Of the requests, those the provider's own organization sent to its own
    # offers: never demand to a spot formula (SP1-c).
    own_requests: int = Field(default=0, big=True)
    succeeded: int = Field(default=0, big=True)
    failed: int = Field(default=0, big=True)
    cancelled: int = Field(default=0, big=True)
    timed_out: int = Field(default=0, big=True)
    errors_by_class: dict[str, int] = Field(default={})
    orgs: list[int] = Field(default_factory=list)
    # Tokens and characters, as the attempts reported them.
    input_total: int = Field(default=0, big=True)
    cache_read: int = Field(default=0, big=True)
    cache_write: int = Field(default=0, big=True)
    out_gen: int = Field(default=0, big=True)
    # out_gen's parts, summed over the attempts that split it: content +
    # reasoning <= out_gen, the gap the output no report split.
    content_out: int = Field(default=0, big=True)
    reasoning: int = Field(default=0, big=True)
    characters: int = Field(default=0, big=True)
    # Distributions (succeeded attempts; latency ones not for async modes).
    h_queue: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_ttfb: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_ttft: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_ttft_content: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_e2e: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_client_e2e: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_itl: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    h_tps: ExpHistogram | None = create_field(
        HistogramField(spec=TPS_MILLI), default=None
    )
    h_context: ExpHistogram | None = create_field(
        HistogramField(spec=TOKENS), default=None
    )
    # How full each prompt left its deployment's context: input tokens over
    # the deployment's context limit (else its model's window), in bps.
    h_context_util: ExpHistogram | None = create_field(
        HistogramField(spec=UTIL_BPS), default=None
    )
    h_request_cost: ExpHistogram | None = create_field(
        HistogramField(spec=COST_NANO), default=None
    )
    # What the provider CLAIMED its time to first token was, beside the
    # router's own h_ttft — a cross-check the operator reads, never merged
    # into the measured sketch.
    h_claimed_ttft: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )
    # Money, exact, in the cell's currency.
    amount_customer: Decimal = Field(
        default=Decimal(0), max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    amount_list: Decimal = Field(
        default=Decimal(0), max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    amount_by_dim: dict[str, str] = Field(default={})
    list_by_dim: dict[str, str] = Field(default={})
    qty_by_dim: dict[str, str] = Field(default={})
    rated_requests: int = Field(default=0, big=True)
    # The spot market (SP1-6). A market cell's sales priced at a spot ask:
    # their list amount and billed quantity per metric (Σ ask·qty and Σ qty
    # — the clearing price is their ratio, read). A demand cell's route
    # decisions (every accept, routed or refused — grain ``demand``):
    # how many, routed, refused on price; the per-request bids stated
    # (sketch, nanos) and the per-unit bids per metric (a sketch per metric,
    # nanos per canonical unit, each encoded base64); the unfilled demand of
    # the price refusals (Σ and sketch of the least each would have cost).
    spot_list_by_dim: dict[str, str] = Field(default={})
    spot_qty_by_dim: dict[str, str] = Field(default={})
    decisions: int = Field(default=0, big=True)
    routed: int = Field(default=0, big=True)
    refused_price: int = Field(default=0, big=True)
    h_bid_request: ExpHistogram | None = create_field(
        HistogramField(spec=COST_NANO), default=None
    )
    h_bid_unit: dict[str, str] = Field(default={})
    unfilled_amount: Decimal = Field(
        default=Decimal(0), max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    h_unfilled: ExpHistogram | None = create_field(
        HistogramField(spec=COST_NANO), default=None
    )


ORGS_SATURATE = 32
"""The most distinct organization ids a rollup row keeps: past it the set is
saturated ("at least this many"), which is all a k-anonymity check with
k below it needs, and a union of saturated sets stays saturated."""


class BatchJob(TimestampMixin, Model):
    """A batch a customer submitted — the settlement envelope of its items.

    Not a workflow: a job names what its items were sold under (the one offer
    every item was routed to, at one instant, in a batch mode) and the window
    they had (``due_by`` = submission + the mode's ``default_sla``). Its items
    are :class:`BatchJobItem` rows, each a request with its own frozen
    snapshot. There is no state column: a job's state is derived from its
    items' request states every time it is read
    (:func:`services.marketplace.batch.job_state`), so it can never drift
    from them. Append-only, written only by :mod:`services.marketplace.batch`.
    """

    class Meta:
        table = "mkt_batch_jobs"
        append_only = True
        write_authority = "services.marketplace.batch"
        indexes = [Index(fields=("org_id", "-id"), name="idx_mkt_batch_org")]

    id: int = Field(primary_key=True, auto=True, big=True)
    uid: str = Field(unique=True, max_length=40)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    user_id: int | None = Field(default=None)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="RESTRICT")
    mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    tier_id: int = Field(foreign_key=ServiceTier, on_delete="RESTRICT")
    listing_id: int = Field(foreign_key=Listing, on_delete="RESTRICT")
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    provider_id: int = Field(foreign_key=Provider, on_delete="RESTRICT")
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    item_count: int = Field()
    submitted_at: datetime = Field()
    due_by: datetime = Field()


class BatchJobItem(TimestampMixin, Model):
    """One item of a batch job: the caller's ``custom_id`` for it and the
    request it is. Where the item stands is its request's state (completed =
    ``succeeded``, expired, or still pending), never a column here.
    Append-only."""

    class Meta:
        table = "mkt_batch_job_items"
        append_only = True
        write_authority = "services.marketplace.batch"
        unique_together = [("job_id", "custom_id")]

    id: int = Field(primary_key=True, auto=True, big=True)
    job_id: int = Field(foreign_key=BatchJob, on_delete="RESTRICT", index=True)
    custom_id: str = Field(max_length=64)
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", unique=True
    )


class QuotaPlan(TimestampMixin, Model):
    """A named set of limits a grant puts in force.

    ``max_in_flight`` — how many requests of the grant's scope may be pending
    at once (a batch item from submission until it completes or expires);
    ``requests_per_minute`` / ``requests_per_day`` — how many may be accepted
    in any sliding minute / day; ``tokens_per_minute`` — how many tokens they
    may declare in any sliding minute (input plus the most output each may
    produce, :attr:`RequestSnapshot.quota_tokens`). ``None`` is no limit of
    that kind; a plan sets at least one. Append-only: the grants that name a
    plan keep what it said, and a new set of limits is a new plan.
    """

    class Meta:
        table = "mkt_quota_plans"
        append_only = True
        write_authority = "services.marketplace.quotas"
        constraints = [
            Check(
                "mkt_quota_plan_limits",
                (Q(max_in_flight__isnull=True) | Q(max_in_flight__gte=0))
                & (Q(requests_per_minute__isnull=True) | Q(requests_per_minute__gte=0))
                & (Q(tokens_per_minute__isnull=True) | Q(tokens_per_minute__gte=0))
                & (Q(requests_per_day__isnull=True) | Q(requests_per_day__gte=0)),
            ),
            Check(
                "mkt_quota_plan_sets_a_limit",
                Q(max_in_flight__isnull=False)
                | Q(requests_per_minute__isnull=False)
                | Q(tokens_per_minute__isnull=False)
                | Q(requests_per_day__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True, max_length=64)
    max_in_flight: int | None = Field(default=None)
    requests_per_minute: int | None = Field(default=None)
    tokens_per_minute: int | None = Field(default=None)
    requests_per_day: int | None = Field(default=None)
    created_by: int | None = Field(default=None)


class QuotaGrant(IntervalLedgerMixin, TimestampMixin, Model):
    """A plan in force for one scope, for a span of time.

    The scope is always an organization's use of one quota pool — a pool is a
    fulfillment mode's (:attr:`FulfillmentMode.shares_quota_with_id` folds
    priority into realtime; batch is its own), so batch items never spend the
    realtime pool and realtime requests never spend the batch one — narrowed
    by any of one of the organization's API keys (``key_id``: the platform's
    organization key, the sub-key of a workspace), one listing and one offer.
    ``scope`` is the one text the interval ledger holds one grant per
    (:attr:`services.marketplace.quotas.Scope.ledger_key`); a new plan for a
    scope replaces the grant from an instant (the operator's verb,
    :func:`services.marketplace.quotas.grant_plan`), and every column is fixed
    at insert (``LedgerConfig.frozen``). A sale is checked against every grant
    whose scope covers it, the most specific first; no grant is no limit.
    """

    class Meta:
        table = "mkt_quota_grants"
        write_authority = "services.marketplace.quotas"
        indexes = [
            # Every grant an admission reads: the organization's in one pool.
            Index(fields=("org_id", "pool_mode_id"), name="idx_mkt_quota_org"),
        ]

    class LedgerConfig:
        key = ("scope",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    scope: str = Field(max_length=120)
    plan_id: int = Field(foreign_key=QuotaPlan, on_delete="RESTRICT")
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    pool_mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    listing_id: int | None = Field(
        default=None, foreign_key=Listing, on_delete="RESTRICT"
    )
    offer_id: int | None = Field(default=None, foreign_key=Offer, on_delete="RESTRICT")
    granted_by: int | None = Field(default=None)


class QuotaMinute(TimestampMixin, Model):
    """How many requests one grant admitted in one clock minute — the day
    window's count, read as at most 1,440 rows instead of a day of sales.

    Kept only for a grant whose plan sets ``requests_per_day``: written when
    the grant is made (the scope's sales of the last day, counted from the
    snapshots under the pool's exclusive lock, so nothing admitted concurrently
    is missed) and by every admission the grant covers (under the pool's
    counting lock, which every such admission holds, so a read-then-write of
    one minute is never interleaved). A minute older than a day is never
    read again; :func:`services.marketplace.quotas.prune_quota_minutes`
    removes those. The snapshots stay the source of truth: the doctor's
    ``quota_pressure`` compares the two.
    """

    class Meta:
        table = "mkt_quota_minutes"
        write_authority = "services.marketplace.quotas"
        unique_together = [("grant_id", "minute")]

    id: int = Field(primary_key=True, auto=True, big=True)
    grant_id: int = Field(foreign_key=QuotaGrant, on_delete="RESTRICT")
    minute: datetime = Field()
    requests: int = Field(default=0)


class Reservation(IntervalLedgerMixin, TimestampMixin, Model):
    """Reserved concurrency — a paid grant: ``seats`` of one deployment's
    declared capacity held by one organization on one offer, for a term.

    Its seats are how many of the organization's requests on the offer may be
    in flight (the offer is in a mode that sells reserved capacity, and a
    request in it is routed only to an offer the organization holds a
    reservation on). What it costs is the offer's card in force at purchase —
    its ``seat_hours`` price row, frozen here with the contract in force —
    billed as balanced three-party lines (:class:`ReservationEntry`) when it
    is bought. Its seats are :class:`ReservedSeat` intervals, so the
    deployment's inventory holds it. An organization may hold several on one
    offer at once (each its own interval, keyed by itself — a fill of a bid
    is one more): what it may have in flight there is their seats summed.
    Every term is fixed at insert (``LedgerConfig.frozen``). Written only by
    :mod:`services.marketplace.capacity`.
    """

    class Meta:
        table = "mkt_reservations"
        write_authority = "services.marketplace.capacity"
        constraints = [Check("mkt_reservation_seats", Q(seats__gt=0))]
        indexes = [Index(fields=("org_id", "-id"), name="idx_mkt_rsv_org")]

    class LedgerConfig:
        key = ("uid",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    uid: str = Field(unique=True, max_length=40)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT", index=True)
    listing_id: int = Field(foreign_key=Listing, on_delete="RESTRICT")
    deployment_id: int = Field(foreign_key=Deployment, on_delete="RESTRICT")
    provider_id: int = Field(foreign_key=Provider, on_delete="RESTRICT")
    # The organization the provider was at purchase: the party its payable
    # lines name.
    provider_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    seats: int = Field()
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="RESTRICT")
    contract_id: int = Field(foreign_key=Contract, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    bought_by: int | None = Field(default=None)
    # The end of the hours a cancel keeps (set at purchase from the setting
    # then in force; NULL: none — a reservation keeps the terms it was
    # bought under).
    non_refundable_until: datetime | None = Field(default=None)


class ReservedSeat(IntervalLedgerMixin, TimestampMixin, Model):
    """One seat of a deployment held by one reservation, for its term.

    An interval ledger keyed by the seat: the database's exclusion
    constraint holds each seat to one reservation at an instant, whoever
    writes the table, so the seats reserved at any instant are at most the
    seats the deployment declared — reservations cannot oversubscribe it.
    ``deployment_id`` is the seat's, carried so an instant's reserved count
    is one indexed read. Frozen (``LedgerConfig.frozen``).
    """

    class Meta:
        table = "mkt_reserved_seats"
        write_authority = "services.marketplace.capacity"
        indexes = [
            Index(fields=("deployment_id", "valid_from"), name="idx_mkt_rseat_dep"),
            Index(fields=("reservation_id",), name="idx_mkt_rseat_rsv"),
        ]

    class LedgerConfig:
        key = ("seat_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    seat_id: int = Field(foreign_key=CapacitySeat, on_delete="RESTRICT")
    deployment_id: int = Field(foreign_key=Deployment, on_delete="RESTRICT")
    reservation_id: int = Field(foreign_key=Reservation, on_delete="RESTRICT")


class UsageRecord(TimestampMixin, Model):
    """One report of what a request used, from one source.

    Idempotent by a natural key (``{request uid}:trailer``,
    ``{request uid}:estimate``): a replay of the same report inserts nothing.
    The quantities are :class:`UsageMetric` rows, one per known quantity
    metric code; ``facts`` the output facts the report carried (a known
    flag/enum/band metric code → its value: ``finish_reason =
    content_filter``), set at insert and never changed — what output-phase
    predicates are decided on. Codes the metric catalog does not know are
    :class:`UnmappedMetric` rows, never dropped and never blocking the known
    ones. ``finality`` is the one column that moves, and only
    :mod:`services.marketplace.reports` moves it (a column-scoped write
    authority): a provider report supersedes provisional usage, the finalize
    job makes usage final at ``report_due_at``, an accepted issue supersedes
    what it corrects. ``report_due_at`` is the snapshot's deadline, carried
    on the record so the finalize job's read is one index range. Every other
    column is fixed at insert, from any writer (``mutable_columns``): the
    rater re-reads ``facts`` and the metrics on every re-rating, so a
    rewrite would re-price history.

    A provider report's key is ``provider:{provider id}:{generation id}`` —
    the provider's own id for the report, namespaced so two providers can
    never collide; an adjustment's is ``{issue uid}:adj:1``.
    """

    class Meta:
        table = "mkt_usage_records"
        mutable_columns = ("finality",)
        write_authority = WriteAuthority(
            services=("services.marketplace.reports",),
            columns=frozenset({"finality"}),
            verbs=(("finality", "reports.finalize_due_usage"),),
        )
        indexes = [
            Index(fields=("request_id", "source"), name="idx_mkt_usage_req"),
            Index(fields=("finality", "report_due_at"), name="idx_mkt_usage_due"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    idempotency_key: str = Field(unique=True, max_length=200)
    request_id: int = Field(foreign_key=InferenceRequest, on_delete="RESTRICT")
    offer_id: int = Field(foreign_key=Offer, on_delete="RESTRICT")
    source: UsageSource = Field()
    finality: UsageFinality = Field(default=UsageFinality.PROVISIONAL, editable=False)
    occurred_at: datetime = Field()
    report_due_at: datetime = Field()
    facts: dict[str, str] = Field(default={})
    # The report as it was SENT — every quantity by the code it carried, and
    # the unit it named for any — what a replay under the same key is
    # compared with, whatever the catalog makes of the codes since.
    reported: dict[str, int] = Field(default={})
    units: dict[str, str] = Field(default={})


class UsageMetric(TimestampMixin, Model):
    """One metric's quantity on one usage record: the CANONICAL quantity of a
    metric the report stated (seconds, tokens, characters — the metric's
    dimension's base unit, exact), never one derived from others (those are
    derived again wherever usage is read:
    :func:`services.marketplace.market.settled_quantities`). Append-only."""

    class Meta:
        table = "mkt_usage_metrics"
        append_only = True
        unique_together = [("usage_record_id", "metric_code")]
        constraints = [Check("mkt_usage_quantity_non_negative", Q(quantity__gte=0))]

    id: int = Field(primary_key=True, auto=True, big=True)
    usage_record_id: int = Field(foreign_key=UsageRecord, on_delete="RESTRICT")
    metric_code: str = Field(max_length=100)
    quantity: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    # The code the report SENT when it was not ``metric_code`` itself: a code
    # the operator mapped onto a catalog metric (:class:`MetricMapping`) is
    # recorded as that metric and remembered as sent, so a replay of the
    # report is compared with what was sent, never with how it was recorded.
    reported_as: str = Field(default="", max_length=100)


class UnmappedReason(Enum):
    """Why a reported code was quarantined rather than recorded: the catalog
    does not know it, it is known as the other kind (a quantity sent as a fact
    or the reverse), it is an input fact (declared at accept, never reported
    after the call), its reporter may not assert it (a router-only fact in
    a provider's report), or it is mapped onto a metric the same report also
    states (``duplicate`` — two statements of one meter, neither chosen)."""

    UNKNOWN = "unknown"
    WRONG_KIND = "wrong_kind"
    INPUT_FACT = "input_fact"
    NOT_REPORTER = "not_reporter"
    DUPLICATE = "duplicate"


class UnmappedMetric(TimestampMixin, Model):
    """A code a usage report carried that cannot be recorded as reported.

    Quarantined, never dropped and never blocking: the report is taken, its
    known metrics rate, and the code waits here with what was reported for it
    (a quantity, or a fact's value) and why it could not be recorded
    (:class:`UnmappedReason`) until the operator maps it or answers the
    reporter. Written once with its usage record, so a replayed report writes
    nothing new. Append-only.
    """

    class Meta:
        table = "mkt_unmapped_metrics"
        append_only = True
        unique_together = [("usage_record_id", "metric_code")]
        indexes = [
            Index(fields=("metric_code", "-created_at"), name="idx_mkt_unmapped")
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    usage_record_id: int = Field(foreign_key=UsageRecord, on_delete="RESTRICT")
    request_id: int = Field(foreign_key=InferenceRequest, on_delete="RESTRICT")
    metric_code: str = Field(max_length=100)
    quantity: int | None = Field(default=None)
    # The unit the report named for the quantity, as sent (empty: none named).
    unit: str = Field(default="", max_length=32)
    value: str = Field(default="", max_length=200)
    reason: UnmappedReason = Field(default=UnmappedReason.UNKNOWN)


class MetricMapping(TimestampMixin, Model):
    """A quarantined quantity code mapped into the metric catalog — the
    operator's decision (platform permission ``metric.map``), once per code,
    never edited.

    ``metric_code`` is the catalog metric the code now means: an existing
    quantity metric (``defined`` False — the code is another reporter's name
    for it, ``thinking_tokens`` for ``reasoning_tokens``), or the code itself,
    added to the catalog by this mapping (``defined`` True). From the mapping
    on, a report's quantity under the code is recorded as ``metric_code``
    (remembered as sent, ``UsageMetric.reported_as``); every request whose
    billable usage carried it in quarantine is re-rated against its FROZEN
    card (:class:`MetricRemap`, one row per request, saying what happened).
    Append-only; one writer, :mod:`services.marketplace.policy`.
    """

    class Meta:
        table = "mkt_metric_mappings"
        append_only = True
        write_authority = "services.marketplace.policy"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True, max_length=100)
    metric_code: str = Field(max_length=100)
    defined: bool = Field(default=False)
    mapped_by: int | None = Field(default=None)
    note: str = Field(default="", max_length=500)


class RemapOutcome(Enum):
    """What mapping a code did to one request that carried it in quarantine:

    ``rerated`` — its frozen card prices the metric: an adjustment usage
    record carrying the mapped quantity replaced its usage and the rater
    re-rated it (reversal bundle); ``unpriced`` — the frozen card prices
    nothing for the metric: the mapping is recorded and nothing changes (the
    request was sold on a card that did not sell it, and a card is never
    re-read as another); ``duplicate`` — its usage already states the metric
    itself (the mapped quantity would count one meter twice); ``not_billed``
    — the record that carried the code is no longer the request's billable
    usage (a later report replaced it); ``refused`` — the quantity as it was
    sent is not one of the metric (a unit of another dimension, a fraction of
    a counted unit, past the metric's bound, or parts that would exceed the
    total the usage states): it stays quarantined and nothing changes."""

    RERATED = "rerated"
    UNPRICED = "unpriced"
    DUPLICATE = "duplicate"
    NOT_BILLED = "not_billed"
    REFUSED = "refused"


class MetricRemap(TimestampMixin, Model):
    """What one :class:`MetricMapping` did to one request — written once, in
    the request's own transaction under its lock (so a re-run of the job
    finds it and does nothing). ``adjustment_record_id`` is the usage record
    a re-rating wrote. Append-only; written only by
    :mod:`services.marketplace.reports` (the settlement clock's writer)."""

    class Meta:
        table = "mkt_metric_remaps"
        append_only = True
        write_authority = "services.marketplace.reports"
        unique_together = [("mapping_id", "request_id")]

    id: int = Field(primary_key=True, auto=True, big=True)
    mapping_id: int = Field(foreign_key=MetricMapping, on_delete="RESTRICT")
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", index=True
    )
    outcome: RemapOutcome = Field()
    usage_record_id: int = Field(foreign_key=UsageRecord, on_delete="RESTRICT")
    adjustment_record_id: int | None = Field(
        default=None, foreign_key=UsageRecord, on_delete="RESTRICT"
    )


class UsageHold(IntervalLedgerMixin, TimestampMixin, Model):
    """What an estimate reserves against a customer — never billable.

    The router's estimate is priced (the customer's side of the frozen card)
    and held: an interval keyed by the request, open from the estimate until
    the request's first billable rating closes it (``reason = "rated"``). A
    hold writes no ledger line, so the ledger only ever carries billable
    facts; the sum of an organization's open holds is what a credit or quota
    reservation reads. Frozen (``LedgerConfig.frozen``): the amount held is
    fixed at insert; only the close moves.
    """

    class Meta:
        table = "mkt_usage_holds"
        write_authority = "services.marketplace.rating"
        constraints = [Check("mkt_hold_amount_non_negative", Q(amount__gte=0))]

    class LedgerConfig:
        key = ("request_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(foreign_key=InferenceRequest, on_delete="RESTRICT")
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", index=True)
    usage_record_id: int = Field(
        foreign_key=UsageRecord, on_delete="RESTRICT", unique=True
    )
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="RESTRICT")
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    currency: str = Field(max_length=3)


# ── Settlement periods and statements ───────────────────────────────────────


class SettlementPeriod(TimestampMixin, Model):
    """One closed settlement period of one currency — the close, as a fact.

    Periods are the platform's calendar months in UTC
    (:data:`services.marketplace.periods.PERIOD_TILING`), one book per
    currency. Every line the marketplace posts (a rating's, a reservation's
    bill, a reserve posting, an issue's credit) names the period it was
    posted in (``period_start``), decided under the period's lock when it is
    written: the month it is written in, or — when that month is already
    closed — the first month after the last closed one. A row here is the
    close: the statements it issued and the totals they reconcile to, which
    must sum to zero over the parties. Append-only: a closed period is never
    reopened, and a correction after the close lands in a later period.
    Written only by :mod:`services.marketplace.settlement`.
    """

    class Meta:
        table = "mkt_settlement_periods"
        append_only = True
        write_authority = "services.marketplace.settlement"
        unique_together = [("currency", "period_start")]

    id: int = Field(primary_key=True, auto=True)
    currency: str = Field(max_length=3)
    period_start: date = Field()
    period_end: date = Field()
    closed_at: datetime = Field()
    closed_by: int | None = Field(default=None)
    # The period's books by account (each net on its normal side): what the
    # customers owe, what the providers are owed and hold in reserve, what
    # the platform kept and spent on promotions. receivable + promo ==
    # payable + reserve + revenue, exactly — the close refuses otherwise.
    receivable: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    payable: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    reserve: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    revenue: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    promo: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    lines: int = Field()


class StatementView(Enum):
    """Whose view of a period's lines a statement is: a customer's invoice
    (its receivable, promotions shown as discounts), a provider's settlement
    (its payable, the take, reserves held and released, promotion funding)
    or the platform's own book (revenue, promotion expense, issue credits it
    funded)."""

    CUSTOMER_INVOICE = "customer_invoice"
    PROVIDER_SETTLEMENT = "provider_settlement"
    PLATFORM_BOOK = "platform_book"


class Statement(TimestampMixin, Model):
    """One party's statement for one closed period — a snapshot, never edited.

    Issued by the period's close from the SAME ledger lines for every party:
    a customer's invoice groups the lines of its sales on its receivable, a
    provider's settlement the lines of its sales on its payable (and its
    reserve), the platform's book the rest. ``total`` is the party's net on
    its account for the period (what it owes / is owed / kept); the lines
    (:class:`StatementLine`) break it down. Append-only at the database —
    no UPDATE, no DELETE, from any writer: a later correction is a line of a
    later period (an adjustment), never an edit of this one. Written only by
    :mod:`services.marketplace.settlement`.
    """

    class Meta:
        table = "mkt_statements"
        append_only = True
        write_authority = "services.marketplace.settlement"
        constraints = [
            Unique(("period_id", "view", "party_org_id"), nulls_distinct=False),
            Check(
                "mkt_statement_party_shape",
                (
                    Q(view=StatementView.PLATFORM_BOOK.value)
                    & Q(party_org_id__isnull=True)
                )
                | (
                    ~Q(view=StatementView.PLATFORM_BOOK.value)
                    & Q(party_org_id__isnull=False)
                ),
            ),
        ]
        indexes = [
            Index(fields=("party_org_id", "-period_start"), name="idx_mkt_stmt_party")
        ]

    id: int = Field(primary_key=True, auto=True)
    uid: str = Field(unique=True, max_length=40)
    period_id: int = Field(foreign_key=SettlementPeriod, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    period_start: date = Field()
    view: StatementView = Field()
    party_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    total: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    requests: int = Field(default=0)
    reservations: int = Field(default=0)


class StatementCategory(Enum):
    """What one statement line is.

    A customer's invoice: ``list`` (the card's list amount), ``discount_platform``
    / ``discount_provider`` (what a discount took off it, by who funds it),
    ``issue_credit``. A provider's settlement: ``payable`` (what it is owed
    before the discounts it funds), ``discount_provider``, ``reserve_held`` /
    ``reserve_released`` / ``reserve_applied`` (the reserve covering a
    correction), ``issue_credit``; memo lines ``list``, ``take`` and
    ``discount_platform`` (what its sales listed at, what the platform kept on
    them, what the platform funded on them) and ``reserve_balance`` (its
    reserve's movement). The platform's book: ``take``, ``promo_expense``,
    ``issue_credit``. ``bid_cap`` — on both the customer's invoice and the
    provider's settlement — is what a capped bid let the customer off, funded
    by the provider up to what the sale leaves it owed (a memo line on its
    settlement, and ``promo_expense`` on the platform's book, for any rest)."""

    LIST = "list"
    DISCOUNT_PLATFORM = "discount_platform"
    DISCOUNT_PROVIDER = "discount_provider"
    BID_CAP = "bid_cap"
    PAYABLE = "payable"
    TAKE = "take"
    PROMO_EXPENSE = "promo_expense"
    RESERVE_HELD = "reserve_held"
    RESERVE_RELEASED = "reserve_released"
    RESERVE_APPLIED = "reserve_applied"
    RESERVE_BALANCE = "reserve_balance"
    ISSUE_CREDIT = "issue_credit"


class StatementSource(Enum):
    """Which journal a statement line summarizes: requests' ratings, the
    bills of reservations (seat-hours), or the settlement postings (reserve
    holds and releases, issue credits)."""

    USAGE = "usage"
    RESERVATION = "reservation"
    SETTLEMENT = "settlement"


class StatementLine(TimestampMixin, Model):
    """One line of a statement: a category, from one journal, for one metric,
    current or an ``adjustment`` (lines posted this period for a request, a
    reservation or an issue subject that an earlier period's statement
    already carried). ``amount`` is signed the statement's way — owed by the
    customer on an invoice, owed to the provider on a settlement, kept by the
    platform on its book; ``memo`` lines explain and do not add to the total.
    ``quantity`` is the metric's net units where a line prices them.
    Append-only — see :class:`Statement`."""

    class Meta:
        table = "mkt_statement_lines"
        append_only = True
        write_authority = "services.marketplace.settlement"

    id: int = Field(primary_key=True, auto=True)
    statement_id: int = Field(foreign_key=Statement, on_delete="RESTRICT", index=True)
    category: StatementCategory = Field()
    source: StatementSource = Field()
    metric_code: str = Field(default="", max_length=100)
    adjustment: bool = Field(default=False)
    memo: bool = Field(default=False)
    quantity: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)


# ── Issues ───────────────────────────────────────────────────────────────────


class IssueParty(Enum):
    """Who opened an issue."""

    CUSTOMER = "customer"
    PROVIDER = "provider"
    PLATFORM = "platform"


class IssueSubject(Enum):
    """What an issue is about: one request (its usage, its quality), one
    batch job (its window, its items), or one line of a closed statement."""

    REQUEST = "request"
    JOB = "job"
    STATEMENT_LINE = "statement_line"


class IssueKind(Enum):
    """What an issue disputes.

    Opened by the service itself: ``late_report`` — a provider's usage
    report that arrived after the request's usage was final (the provider
    opens it by reporting); ``unratable`` — usage the rater refused to price
    under the request's frozen terms, held for the operator instead of
    retried; ``declaration_mismatch`` — usage whose measured input tokens fall
    outside the band the offer was chosen for at accept, or whose measured
    context (input plus output tokens) passed the context limit the
    deployment promised at accept (its policy frozen on the snapshot).

    Opened by a party: ``usage_dispute`` — the usage a request was billed on
    is wrong (the operator may accept corrected usage, re-rated, or a
    credit); ``quality`` — the request was served badly (a credit);
    ``batch_sla`` — a batch job missed its window or expired items it should
    have run (a credit); ``statement_error`` — a line of a closed statement is
    wrong (a credit, posted in the open period)."""

    LATE_REPORT = "late_report"
    UNRATABLE = "unratable"
    DECLARATION_MISMATCH = "declaration_mismatch"
    USAGE_DISPUTE = "usage_dispute"
    QUALITY = "quality"
    BATCH_SLA = "batch_sla"
    STATEMENT_ERROR = "statement_error"


class IssueState(Enum):
    """Where an issue is — one state at a time, on its interval ledger.

    ``open`` → ``answered`` (the counterparty stated its side) or
    ``escalated`` (its answer deadline passed first); from any of those the
    operator ``accepted`` or ``rejected`` it, or its opener ``withdrawn`` it.
    The last three are final. Which party may make which move is the
    decider table (:data:`services.marketplace.issues.TRANSITIONS`)."""

    OPEN = "open"
    ANSWERED = "answered"
    ESCALATED = "escalated"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


class IssueDecider(Enum):
    """Who moved an issue into a state: its opener, its counterparty (the
    other party of the subject), the operator, or the answer deadline's
    timer. ``opener`` on the ``open`` state itself."""

    OPENER = "opener"
    COUNTERPARTY = "counterparty"
    OPERATOR = "operator"
    TIMER = "timer"


class UsageIssue(TimestampMixin, Model):
    """An issue: what is disputed, about what, by whom — never where it
    stands (its :class:`IssueStateInterval` rows).

    The subject is one request (``request_id``; ``usage_record_id`` when the
    issue is about one usage record — a late report kept ``disputed``, an
    unratable record), one batch job (``job_id``) or one line of a closed
    statement (``statement_line_id``). The parties are the subject's:
    ``customer_org_id`` (the buyer) and ``provider_id`` (the seller), either
    empty when the subject has none (a platform-book line). ``currency`` is
    the subject's, the currency a credit is posted in; ``subject_period`` the
    settlement period the subject was first stated in — its dispute window
    is open until the close of the period after it, and its provider's
    reserve for it is held while the issue is open. ``respond_by`` is the
    counterparty's answer deadline (the SLA timer), frozen at open; none for
    an issue with no counterparty to answer. ``amount_claimed`` is the credit
    the opener asks for, if any.

    Append-only; written only by :mod:`services.marketplace.issues`.
    """

    class Meta:
        table = "mkt_issues"
        append_only = True
        write_authority = "services.marketplace.issues"
        indexes = [
            Index(fields=("customer_org_id", "-id"), name="idx_mkt_issue_customer"),
            # What holds a provider's reserve for a period: its issues on it.
            Index(
                fields=("provider_org_id", "subject_period"),
                name="idx_mkt_issue_period",
            ),
            # The SLA timer's read: issues by answer deadline.
            Index(fields=("respond_by",), name="idx_mkt_issue_respond"),
        ]
        constraints = [
            Check(
                "mkt_issue_subject_shape",
                (
                    Q(subject=IssueSubject.REQUEST.value)
                    & Q(request_id__isnull=False)
                    & Q(job_id__isnull=True)
                    & Q(statement_line_id__isnull=True)
                )
                | (
                    Q(subject=IssueSubject.JOB.value)
                    & Q(job_id__isnull=False)
                    & Q(request_id__isnull=True)
                    & Q(usage_record_id__isnull=True)
                    & Q(statement_line_id__isnull=True)
                )
                | (
                    Q(subject=IssueSubject.STATEMENT_LINE.value)
                    & Q(statement_line_id__isnull=False)
                    & Q(request_id__isnull=True)
                    & Q(usage_record_id__isnull=True)
                    & Q(job_id__isnull=True)
                ),
            ),
            Check(
                "mkt_issue_has_a_party",
                Q(customer_org_id__isnull=False) | Q(provider_id__isnull=False),
            ),
            Check(
                "mkt_issue_claim_non_negative",
                Q(amount_claimed__isnull=True) | Q(amount_claimed__gte=0),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    uid: str = Field(unique=True, max_length=40)
    subject: IssueSubject = Field(default=IssueSubject.REQUEST)
    request_id: int | None = Field(
        default=None, foreign_key=InferenceRequest, on_delete="RESTRICT", index=True
    )
    usage_record_id: int | None = Field(
        default=None, foreign_key=UsageRecord, on_delete="RESTRICT", unique=True
    )
    job_id: int | None = Field(
        default=None, foreign_key=BatchJob, on_delete="RESTRICT", index=True
    )
    statement_line_id: int | None = Field(
        default=None, foreign_key=StatementLine, on_delete="RESTRICT", index=True
    )
    customer_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    provider_id: int | None = Field(
        default=None, foreign_key=Provider, on_delete="RESTRICT", index=True
    )
    # The provider's organization when the subject was sold — the party its
    # webhooks and its reserve name (a provider never moves organization).
    provider_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    listing_id: int | None = Field(
        default=None, foreign_key=Listing, on_delete="RESTRICT"
    )
    contract_id: int | None = Field(
        default=None, foreign_key=Contract, on_delete="RESTRICT"
    )
    currency: str = Field(max_length=3)
    subject_period: date | None = Field(default=None)
    opened_by: IssueParty = Field()
    opened_by_user: int | None = Field(default=None)
    kind: IssueKind = Field()
    detail: str = Field(default="", max_length=500)
    amount_claimed: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    respond_by: datetime | None = Field(default=None)


class IssueStateInterval(IntervalLedgerMixin, TimestampMixin, Model):
    """One state of one issue, for as long as it held.

    An interval ledger keyed by the issue: the database holds one state at a
    time per issue, a transition ends the current state and opens the next at
    one instant under the issue's lock, and every state stays on the table
    with who set it (``decider`` — which party's move it was — and
    ``set_by``, the account), why (``note``) and — for an acceptance — the
    adjustment it wrote. A status timeline is the platform's primitive for
    several independent statuses of one entity, each with its own expiry
    (banned AND muted); an issue has exactly one state at a time and none
    expires, which is what an interval ledger's exclusion constraint states.
    Frozen (``LedgerConfig.frozen``): a state, who set it and why are fixed
    at insert; the next state's transition only closes it.
    """

    class Meta:
        table = "mkt_issue_states"
        write_authority = "services.marketplace.issues"
        indexes = [
            # The SLA timer's and the doctor's read: the issues whose state in
            # force is still open — a handful, however many were ever decided.
            Index(
                fields=("issue_id",),
                where="valid_until IS NULL AND state = 'open'",
                name="idx_mkt_issue_state_open",
            ),
        ]

    class LedgerConfig:
        key = ("issue_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    issue_id: int = Field(foreign_key=UsageIssue, on_delete="RESTRICT")
    state: IssueState = Field()
    decider: IssueDecider = Field(default=IssueDecider.OPENER)
    set_by: int | None = Field(default=None)
    note: str = Field(default="", max_length=500)
    adjustment_record_id: int | None = Field(
        default=None, foreign_key=UsageRecord, on_delete="RESTRICT"
    )


class MeteredUsage(TimestampMixin, Model):
    """What the organization's usage page was told about one request, and
    where — one row per statement, append-only.

    The first row is the request's final usage as metered (idempotency key
    ``{request uid}:final``, the meter event's own key) on the account it
    landed on: the member who sent the request, or the organization when the
    member had left — which cannot be re-derived once a membership ends, so it
    is recorded here. Every later row is a signed correction of that event
    (``MeterEngine.correct``) when an accepted issue re-rates the request to
    other quantities, keyed by the issue. The request's metered usage is the
    sum of its rows, so a correction is always the difference between the
    newly rated counts and that sum. Written only by
    :mod:`services.marketplace.reports`, in the transaction that decided it.
    """

    class Meta:
        table = "mkt_metered_usage"
        append_only = True
        write_authority = "services.marketplace.reports"

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", index=True
    )
    idempotency_key: str = Field(unique=True, max_length=200)
    account_id: str = Field(max_length=200)
    # Every metric the usage page was told, by code: a canonical quantity
    # (or, on a correction, a signed difference of them) on the usage meter
    # (``marketplace_usage``), as its exact decimal string.
    metrics: dict[str, str] = Field(default={})


# ── Ledger ───────────────────────────────────────────────────────────────────


class LedgerAccount(Enum):
    """The account a rated line posts to — one per party on every dollar.

    ``customer_receivable`` (the customer owes: a debit), ``provider_payable``
    (the platform owes the provider: a credit; a discount the provider funds
    is a debit on it), ``platform_revenue`` (the platform's take or spread: a
    credit) and ``promo_expense`` (a discount the platform funds: a debit).
    The last two are the platform's own book and name no party.
    ``dispute_reserve`` is the provider's money the platform holds back at a
    period's close (a credit, naming the provider) until the period's
    dispute window ends — moved there from its payable and back, by postings.
    The credit journal (:class:`CreditEntry`) adds three:
    ``customer_authorization`` (a customer's credit committed to an open
    authorization hold: a debit, naming the customer), its counterpart
    ``authorization_clearing`` (the platform's) and ``platform_cash`` (money
    the platform received: a customer's payment debits it and credits the
    customer's receivable).
    The account for internal processing arrives with the step that posts to
    it.
    """

    CUSTOMER_RECEIVABLE = "customer_receivable"
    PROVIDER_PAYABLE = "provider_payable"
    PLATFORM_REVENUE = "platform_revenue"
    PROMO_EXPENSE = "promo_expense"
    DISPUTE_RESERVE = "dispute_reserve"
    CUSTOMER_AUTHORIZATION = "customer_authorization"
    AUTHORIZATION_CLEARING = "authorization_clearing"
    PLATFORM_CASH = "platform_cash"


class LineRole(Enum):
    """What a rated line is, whatever account it posts to: the customer's
    ``charge`` (its receivable), the provider's ``payable`` (what it is owed
    before the discounts it funds), the platform's ``revenue`` (its take or
    spread), or a ``discount`` (on ``promo_expense`` when the platform funds
    it, on the provider's payable when the provider does). A reversal line
    carries the role of the line it reverses, so a statement groups a
    period's lines by role and never has to read a reversal's history.
    ``bid_cap`` is what a capped bid let the customer off — the usage cost
    more than the request's bid, and the provider, whose terms honour capped
    bids, funds the excess (a debit on its payable) up to what the sale leaves
    it owed; any rest is the platform's (a debit on ``promo_expense``)."""

    CHARGE = "charge"
    PAYABLE = "payable"
    REVENUE = "revenue"
    DISCOUNT = "discount"
    BID_CAP = "bid_cap"


PLATFORM_ACCOUNTS: tuple[LedgerAccount, ...] = (
    LedgerAccount.PLATFORM_REVENUE,
    LedgerAccount.PROMO_EXPENSE,
    LedgerAccount.AUTHORIZATION_CLEARING,
    LedgerAccount.PLATFORM_CASH,
)
"""The accounts of the platform's own book: their lines name no party."""


def _party_shape(name: str) -> Check:
    """A ledger line names a party exactly when its account is not the
    platform's own."""
    platform = [account.value for account in PLATFORM_ACCOUNTS]
    return Check(
        name,
        (Q(account__in=platform) & Q(party_org_id__isnull=True))
        | (~Q(account__in=platform) & Q(party_org_id__isnull=False)),
    )


class LedgerSide(Enum):
    """Debit or credit: an amount is never negative, the side carries the sign."""

    DEBIT = "debit"
    CREDIT = "credit"


class ReceivableBalance(TimestampMixin, Model):
    """What an organization owes on its receivable in one currency, kept by
    the database: its lines on the four journals (rated usage, reservations,
    settlement postings, the credit journal) summed, debits less credits,
    by their triggers (``Meta.balances``, :mod:`hyperdjango.balances`) — a
    credit check reads a few rows, never the organization's whole history.

    Spread over shards (the writing backend's), so an organization's
    concurrent ratings never wait on one row; its balance is every shard
    summed. Written only by those triggers and
    :func:`~hyperdjango.balances.reconcile_balances` (the doctor's
    ``credit_receivable_drift`` names a key that differs from its lines; a
    restored dump that brings these rows with the journals is reconciled
    once)."""

    class Meta:
        table = "mkt_receivable_balances"
        write_authority = "hyperdjango.balances"
        unique_together = [("org_id", "currency", "shard")]

    id: int = Field(primary_key=True, auto=True, big=True)
    org_id: int = Field()
    currency: str = Field(max_length=3)
    shard: int = Field()
    # Wider than a line: it sums an organization's every line.
    balance: Decimal = Field(
        default=Decimal(0),
        max_digits=LEDGER_DIGITS + 8,
        decimal_places=LEDGER_SCALE,
    )


RECEIVABLE_BALANCE = BalanceCache(
    ReceivableBalance,
    key=(("party_org_id", "org_id"), ("currency", "currency")),
    where=Q(account=LedgerAccount.CUSTOMER_RECEIVABLE.value),
)
"""How every journal carrying a customer's receivable keeps its balance."""


class PayableBalance(TimestampMixin, Model):
    """What the platform owes an organization as a provider in one currency,
    kept by the database: its lines on the provider payable and the dispute
    reserve (money held back is still owed) of the three journals that post
    them, summed debits less credits — so what is owed is the NEGATIVE of
    the balance. Spread over shards like :class:`ReceivableBalance`; read by
    a peer router's outbound credit check
    (:mod:`services.marketplace.federation.peer_credit`), a few rows however
    long the history. Written only by the journals' triggers and
    :func:`~hyperdjango.balances.reconcile_balances`."""

    class Meta:
        table = "mkt_payable_balances"
        write_authority = "hyperdjango.balances"
        unique_together = [("org_id", "currency", "shard")]

    id: int = Field(primary_key=True, auto=True, big=True)
    org_id: int = Field()
    currency: str = Field(max_length=3)
    shard: int = Field()
    balance: Decimal = Field(
        default=Decimal(0),
        max_digits=LEDGER_DIGITS + 8,
        decimal_places=LEDGER_SCALE,
    )


PAYABLE_BALANCE = BalanceCache(
    PayableBalance,
    key=(("party_org_id", "org_id"), ("currency", "currency")),
    where=Q(account=LedgerAccount.PROVIDER_PAYABLE.value)
    | Q(account=LedgerAccount.DISPUTE_RESERVE.value),
)
"""How every journal carrying a provider's payable (and its reserve) keeps
its balance."""


class Rating(TimestampMixin, Model):
    """One rating of a request: the usage record it priced, the frozen card it
    priced it with, and the rating it replaced. At most one per usage record —
    a rater run twice on the same usage finds it and writes nothing — and each
    rating is replaced at most once."""

    class Meta:
        table = "mkt_ratings"
        append_only = True
        write_authority = "services.marketplace.rating"

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(
        foreign_key=InferenceRequest, on_delete="RESTRICT", index=True
    )
    usage_record_id: int = Field(
        foreign_key=UsageRecord, on_delete="RESTRICT", unique=True
    )
    rate_card_id: int = Field(foreign_key=RateCard, on_delete="RESTRICT")
    replaces_id: int | None = Field(
        default=None, foreign_key="mkt_ratings", on_delete="RESTRICT", unique=True
    )


class LedgerEntry(TimestampMixin, Model):
    """One immutable rated line.

    ``party_org_id`` is the organization the line is owed by or to — the
    customer on its receivable, the provider on its payable and reserve — and
    empty on the platform's revenue and promotion expense, whose party is the
    book itself (a CHECK holds that shape). A request's lines balance, debits
    equal to credits exactly, per currency: the rater checks its own lines
    before it commits, and the database refuses any COMMIT that leaves a
    ``(request, currency)`` group out of balance, whoever wrote it
    (``balanced_by``, SQLSTATE 23H04).

    Every line also names both parties of the sale it prices
    (``customer_org_id``, ``provider_org_id`` — frozen on the snapshot at
    accept), what it is (``role``) and the settlement period it was posted
    in (``period_start``, decided under the period's lock when the line is
    written; ``adjustment`` when an earlier period already carried lines of
    the request): a period's statements are GROUP BYs over these columns, the
    same lines for every party.

    A line is never edited: a re-rating appends a line on the other side for
    every line of the rating it replaces (``reverses_id`` — each line is
    reversed at most once, carrying its role) and then the new lines — in the
    period open when the re-rating is written, so a correction to a closed
    period lands in a later one. Append-only at the database — UPDATE and
    DELETE are refused whoever sends them — and written only by
    :mod:`services.marketplace.rating`.
    """

    class Meta:
        table = "mkt_ledger_entries"
        append_only = True
        write_authority = "services.marketplace.rating"
        balanced_by = JournalBalance(group=("request_id", "currency"))
        balances = (RECEIVABLE_BALANCE, PAYABLE_BALANCE)
        indexes = [
            Index(fields=("party_org_id", "-created_at"), name="idx_mkt_ledger_party"),
            # An organization's receivable (credit.exposure): its lines on one
            # account in one currency.
            Index(
                fields=("party_org_id", "account", "currency"),
                name="idx_mkt_ledger_party_account",
            ),
            # A request's lines (the rater's read) and the balance check's
            # per-group sum at COMMIT.
            Index(fields=("request_id", "currency"), name="idx_mkt_ledger_req"),
            # A period's statements: every line of one period and currency.
            Index(fields=("period_start", "currency"), name="idx_mkt_ledger_period"),
        ]
        constraints = [
            Check("mkt_ledger_amount_non_negative", Q(amount__gte=0)),
            _party_shape("mkt_ledger_party_shape"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    request_id: int = Field(foreign_key=InferenceRequest, on_delete="RESTRICT")
    rating_id: int = Field(foreign_key=Rating, on_delete="RESTRICT", index=True)
    usage_record_id: int = Field(foreign_key=UsageRecord, on_delete="RESTRICT")
    rate_card_price_id: int = Field(foreign_key=RateCardPrice, on_delete="RESTRICT")
    contract_id: int = Field(foreign_key=Contract, on_delete="RESTRICT")
    # The promotion a discount line is funded by; empty on every other line
    # (and on a discount the contract's own terms fund).
    modifier_id: int | None = Field(
        default=None, foreign_key=Modifier, on_delete="RESTRICT"
    )
    reverses_id: int | None = Field(
        default=None,
        foreign_key="mkt_ledger_entries",
        on_delete="RESTRICT",
        unique=True,
    )
    metric_code: str = Field(max_length=100)
    quantity: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    unit_price: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    currency: str = Field(max_length=3)
    account: LedgerAccount = Field()
    side: LedgerSide = Field()
    role: LineRole = Field()
    party_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    customer_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    provider_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    period_start: date = Field()
    adjustment: bool = Field(default=False)


class ReservationEntry(TimestampMixin, Model):
    """One immutable line of a reservation's bill — the same three accounts,
    sides, roles and split as a request's :class:`LedgerEntry`, grouped by
    the reservation instead of a request, and posted in the settlement period
    open when it is bought (``period_start``).

    A reservation is priced by its frozen card's ``seat_hours`` row times
    ``seats × hours`` and split by its frozen contract's take (or the
    provider's own seat price under spread pricing). Its lines balance —
    debits equal to credits per ``(reservation, currency)`` — which the rater
    checks before it commits and the database holds at every COMMIT whoever
    wrote them (``balanced_by``, SQLSTATE 23H04). Append-only, written only
    by :mod:`services.marketplace.rating`.
    """

    class Meta:
        table = "mkt_reservation_entries"
        append_only = True
        write_authority = "services.marketplace.rating"
        balanced_by = JournalBalance(group=("reservation_id", "currency"))
        balances = (RECEIVABLE_BALANCE, PAYABLE_BALANCE)
        indexes = [
            Index(fields=("reservation_id", "currency"), name="idx_mkt_rsv_ledger"),
            Index(fields=("party_org_id", "-created_at"), name="idx_mkt_rsv_party"),
            Index(
                fields=("party_org_id", "account", "currency"),
                name="idx_mkt_rsv_party_account",
            ),
            Index(fields=("period_start", "currency"), name="idx_mkt_rsv_period"),
        ]
        constraints = [
            Check("mkt_rsv_amount_non_negative", Q(amount__gte=0)),
            _party_shape("mkt_rsv_party_shape"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    reservation_id: int = Field(foreign_key=Reservation, on_delete="RESTRICT")
    # A cancellation's reversal of one line of the bill, on the opposite side
    # (the unused share of the term); each line is reversed at most once.
    reverses_id: int | None = Field(
        default=None,
        foreign_key="mkt_reservation_entries",
        on_delete="RESTRICT",
        unique=True,
    )
    rate_card_price_id: int = Field(foreign_key=RateCardPrice, on_delete="RESTRICT")
    contract_id: int = Field(foreign_key=Contract, on_delete="RESTRICT")
    metric_code: str = Field(max_length=100)
    quantity: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    unit_price: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    currency: str = Field(max_length=3)
    account: LedgerAccount = Field()
    side: LedgerSide = Field()
    role: LineRole = Field()
    party_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    customer_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    provider_org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    period_start: date = Field()


class SettlementKind(Enum):
    """What a settlement posting does.

    ``reserve_hold`` — at a period's close, the provider's reserve share of
    what it is owed for the period moves from its payable to
    ``dispute_reserve``. ``reserve_applied`` / ``reserve_release`` — at the
    first close after that period's dispute window ended with no issue on it
    open, the reserve moves back to the payable: the part that covers the
    provider's corrections to the period since (``applied``), and the rest
    (``release``). ``issue_credit`` — an accepted issue's credit, from the
    party that funds it to the party it is owed to."""

    RESERVE_HOLD = "reserve_hold"
    RESERVE_APPLIED = "reserve_applied"
    RESERVE_RELEASE = "reserve_release"
    ISSUE_CREDIT = "issue_credit"


class SettlementEntry(TimestampMixin, Model):
    """One immutable line of a settlement posting — the journal of what
    moves money between accounts outside a rating: reserve holds, releases
    and applications at a period's close, and accepted issues' credits.

    A posting is a balanced set of lines named by ``posting``
    (``close:<currency>:<period>`` for a close, ``credit:<issue uid>`` for an
    issue's credit), debits equal to credits per ``(posting, currency)`` at
    every COMMIT (``balanced_by``). Lines carry the same attribution a rated
    line does — the party on the account (``party_org_id``, none on the
    platform's own accounts), the sale's two parties where there is one, the
    period posted in — plus what the posting did (``kind``), the contract a
    reserve is held under, the period a reserve belongs to
    (``reserve_period``) and the issue a credit settles. A release is a
    posting, never an edit of the hold. Append-only; written only by
    :mod:`services.marketplace.settlement`.
    """

    class Meta:
        table = "mkt_settlement_entries"
        append_only = True
        write_authority = "services.marketplace.settlement"
        balanced_by = JournalBalance(group=("posting", "currency"))
        balances = (RECEIVABLE_BALANCE, PAYABLE_BALANCE)
        indexes = [
            Index(fields=("posting", "currency"), name="idx_mkt_settle_posting"),
            Index(
                fields=("party_org_id", "account", "currency"),
                name="idx_mkt_settle_party_account",
            ),
            Index(fields=("period_start", "currency"), name="idx_mkt_settle_period"),
            Index(
                fields=("reserve_period", "party_org_id"), name="idx_mkt_settle_reserve"
            ),
        ]
        constraints = [
            Check("mkt_settle_amount_non_negative", Q(amount__gte=0)),
            _party_shape("mkt_settle_party_shape"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    posting: str = Field(max_length=100)
    kind: SettlementKind = Field()
    currency: str = Field(max_length=3)
    account: LedgerAccount = Field()
    side: LedgerSide = Field()
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    party_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    customer_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    provider_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    period_start: date = Field()
    adjustment: bool = Field(default=False)
    contract_id: int | None = Field(
        default=None, foreign_key=Contract, on_delete="RESTRICT"
    )
    reserve_period: date | None = Field(default=None)
    issue_id: int | None = Field(
        default=None, foreign_key=UsageIssue, on_delete="RESTRICT"
    )


# ── Credit ───────────────────────────────────────────────────────────────────


class CreditLine(IntervalLedgerMixin, TimestampMixin, Model):
    """How much an organization may owe in one currency — the operator's
    limit on its exposure (:mod:`services.marketplace.credit`: what it owes
    on its receivable, less its payments, plus its open authorization
    holds). An interval ledger keyed by ``(org, currency)``: a new limit
    closes the one in force and opens the next, so every limit it ever had
    is kept with who set it and why (``set_by``/``set_reason``) and who
    ended it and why (the ledger's ``ended_by``/``reason``). An
    organization with no line in force in a currency is not credit-managed
    there. Frozen; written only by :mod:`services.marketplace.credit`."""

    class Meta:
        table = "mkt_credit_lines"
        write_authority = "services.marketplace.credit"
        constraints = [Check("mkt_credit_limit_non_negative", Q(limit__gte=0))]

    class LedgerConfig:
        key = ("org_id", "currency")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    limit: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class CreditHold(IntervalLedgerMixin, TimestampMixin, Model):
    """An authorization hold: ``amount`` of an organization's credit
    committed to one thing that may yet cost it (``ref`` — a FIRM bid, a
    purchase in progress), from the instant it was authorized until it is
    released (the thing ended costing nothing) or consumed (it cost, and
    the charge was posted on its own journal). Keyed by ``ref``: one hold
    per thing at a time. Its lines are in the credit journal
    (:class:`CreditEntry`, posting ``hold:<id>``). Frozen; written only by
    :mod:`services.marketplace.credit`."""

    class Meta:
        table = "mkt_credit_holds"
        write_authority = "services.marketplace.credit"
        constraints = [Check("mkt_credit_hold_positive", Q(amount__gt=0))]
        indexes = [
            Index(fields=("org_id", "currency"), name="idx_mkt_credit_hold_org"),
        ]

    class LedgerConfig:
        key = ("ref",)
        frozen = True

    id: int = Field(primary_key=True, auto=True, big=True)
    ref: str = Field(max_length=100)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)


class CreditKind(Enum):
    """What a credit posting does: a customer's ``payment`` received, an
    authorization ``hold`` opened, or one ended — ``hold_release`` (it
    cost nothing) or ``hold_consumed`` (it cost; the charge is on its own
    journal)."""

    PAYMENT = "payment"
    PAYMENT_REVERSAL = "payment_reversal"
    HOLD = "hold"
    HOLD_RELEASE = "hold_release"
    HOLD_CONSUMED = "hold_consumed"


class Payment(TimestampMixin, Model):
    """Money received from an organization, named by the payment's own
    ``reference`` (a bank transfer's, a card charge's) — unique across the
    marketplace, so a payment is recorded once whoever records it. Its lines
    are the credit journal's posting ``payment:<reference>``; a reversal (a
    chargeback, a mistake) posts the opposite lines on the same posting and
    stamps ``reversed_at`` with who and why. Written only by
    :mod:`services.marketplace.credit`."""

    class Meta:
        table = "mkt_payments"
        write_authority = "services.marketplace.credit"
        constraints = [Check("mkt_payment_positive", Q(amount__gt=0))]
        indexes = [Index(fields=("org_id", "-id"), name="idx_mkt_payment_org")]

    id: int = Field(primary_key=True, auto=True, big=True)
    reference: str = Field(unique=True, max_length=100)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    recorded_by: int | None = Field(default=None)
    reversed_at: datetime | None = Field(default=None)
    reversed_by: int | None = Field(default=None)
    reversal_reason: str = Field(default="", max_length=200)


class CreditEntry(TimestampMixin, Model):
    """One immutable line of the credit journal — money received and
    credit committed, outside any rating: a payment (``payment:<reference>``:
    debit ``platform_cash``, credit the customer's receivable) and an
    authorization hold (``hold:<id>``: debit the customer's
    ``customer_authorization``, credit ``authorization_clearing``) with the
    reversal that ends it. Debits equal credits per ``(posting, currency)``
    at every COMMIT (``balanced_by``). Append-only; written only by
    :mod:`services.marketplace.credit`."""

    class Meta:
        table = "mkt_credit_entries"
        append_only = True
        write_authority = "services.marketplace.credit"
        balanced_by = JournalBalance(group=("posting", "currency"))
        balances = (RECEIVABLE_BALANCE,)
        indexes = [
            Index(fields=("posting", "currency"), name="idx_mkt_credit_posting"),
            Index(
                fields=("party_org_id", "account", "currency"),
                name="idx_mkt_credit_party_account",
            ),
        ]
        constraints = [
            Check("mkt_credit_amount_positive", Q(amount__gt=0)),
            _party_shape("mkt_credit_party_shape"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    posting: str = Field(max_length=120)
    kind: CreditKind = Field()
    currency: str = Field(max_length=3)
    account: LedgerAccount = Field()
    side: LedgerSide = Field()
    amount: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    party_org_id: int | None = Field(
        default=None, foreign_key=Organization, on_delete="RESTRICT"
    )
    by: int | None = Field(default=None)


# ── Federation: peer routers (IRX) ──────────────────────────────────────────


class PeerTier(Enum):
    """How far a peer router is trusted: ``bilateral`` (an agreement signed
    by both operators), ``community`` (a member of a curated community) or
    ``public`` (anyone reading the public feed)."""

    BILATERAL = "bilateral"
    COMMUNITY = "community"
    PUBLIC = "public"


class PeerState(Enum):
    """Where a peering stands: ``pending`` (proposed, its identity verified),
    ``active``, ``suspended`` (by the operator; resumable) or ``ended``
    (terminal)."""

    PENDING = "pending"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    ENDED = "ended"


class PeerRouter(TimestampMixin, Model):
    """Another IRX router this one imports from and/or exports to.

    ``router_id`` is ``irx:<host>`` of the origin it was proposed at — the
    host its identity document is fetched from over TLS — and never
    changes. ``org_id`` is the peer as an organization here (its traffic to
    us is a customer's). ``identity_doc`` is the last identity document
    verified (its signature, its host, its keys); ``state`` moves only
    through :mod:`services.marketplace.federation.peers`' verbs, each
    audited in its transaction."""

    class Meta:
        table = "irx_peers"
        write_authority = "services.marketplace.federation.peers"
        immutable_columns = ("router_id", "base_url")

    id: int = Field(primary_key=True, auto=True)
    router_id: str = Field(unique=True, max_length=255)
    base_url: str = Field(max_length=255)
    tier: PeerTier = Field()
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT", unique=True)
    state: PeerState = Field(default=PeerState.PENDING, editable=False)
    state_reason: str = Field(default="", max_length=200)
    agreement_ref: str = Field(default="", max_length=200)
    identity_doc: dict[str, JSONValue] = Field(default_factory=dict)
    identity_fetched_at: datetime | None = Field(default=None)
    # The last fetch of the identity TRIED (verified or not) and why it
    # failed, if it did: the refetch pause is measured from an attempt, so
    # tokens under unknown kids cannot fetch a failing identity at will.
    identity_attempted_at: datetime | None = Field(default=None)
    identity_failure: str = Field(default="", max_length=200)
    # Import (this router buys the peer's catalog): the peer as a provider
    # here, what this router adds to every imported price (bps), and the
    # organization key the peer issued us — the feed is read with it.
    provider_id: int | None = Field(
        default=None, foreign_key=Provider, on_delete="RESTRICT", unique=True
    )
    import_markup_bps: int = Field(default=0)
    import_key: str = create_field(EncryptedField(), default="", exclude=True)


class PeerKey(TimestampMixin, Model):
    """One public key a peer's identity document published: its window and,
    once the document lists it revoked, when that was seen. A kid is bound
    to one key forever (a document re-using a kid for another key is
    refused)."""

    class Meta:
        table = "irx_peer_keys"
        write_authority = "services.marketplace.federation.peers"
        mutable_columns = ("revoked_at",)
        unique_together = [("peer_id", "kid")]

    id: int = Field(primary_key=True, auto=True)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    kid: str = Field(max_length=128)
    public_jwk: dict[str, JSONValue] = Field(default_factory=dict)
    not_before: datetime = Field()
    expires_at: datetime = Field()
    revoked_at: datetime | None = Field(default=None)


IRX_REMOTE_ROUTER_KEEP = timedelta(days=7)
"""How long a remote router's row outlives its last fetch attempt: the
identity job re-fetches every remote router an active import was signed by,
so only routers nothing here depends on age out."""


class RemoteRouter(TimestampMixin, Model):
    """A router on an imported ad's path that is not a peer of this one (or
    a peer whose peering ended) — its identity fetched from its own
    ``/.well-known/irx`` (never from the transit that carried its ad) and the
    keys it published then, not revoked, kept until the identity is older
    than ``IRX_IDENTITY_MAX_AGE_SECONDS``. A fetch that failed is kept too
    (``attempted_at``, ``failure``): it is not tried again for
    ``IRX_KEY_REFETCH_SECONDS``. Written only by
    :mod:`services.marketplace.federation.peers`; swept
    :data:`IRX_REMOTE_ROUTER_KEEP` after its last attempt."""

    class Meta:
        table = "irx_remote_routers"
        write_authority = (
            "services.marketplace.federation.peers",
            "hyperdjango.retention",
        )
        retention = Retention(keep=IRX_REMOTE_ROUTER_KEEP, field="attempted_at")

    id: int = Field(primary_key=True, auto=True)
    router_id: str = Field(unique=True, max_length=255)
    public_jwks: list[dict[str, JSONValue]] = Field(default_factory=list)
    fetched_at: datetime | None = Field(default=None)
    attempted_at: datetime = Field()
    failure: str = Field(default="", max_length=200)


class ProbeProfile(Enum):
    """The fixed prompt a synthetic probe sends: about 1k, 10k or 100k
    input tokens."""

    K1 = "1k"
    K10 = "10k"
    K100 = "100k"


class ProbePlan(IntervalLedgerMixin, TimestampMixin, Model):
    """How the platform probes one deployment with no traffic of its own to
    measure (:mod:`services.marketplace.probes`): every ``cadence_seconds``
    a fixed prompt of ``profile`` asking at most ``max_tokens`` back, sent
    through the gateway as the platform's probe organization — billed like
    any request, its numbers in cells of their own. An interval ledger keyed
    by the deployment: every plan kept, with who set it and why. Frozen;
    written only by that module."""

    class Meta:
        table = "mkt_probe_plans"
        write_authority = "services.marketplace.probes"
        constraints = [
            Check(
                "mkt_probe_cadence",
                Q(cadence_seconds__gte=60) & Q(cadence_seconds__lte=86_400),
            ),
            Check(
                "mkt_probe_max_tokens",
                Q(max_tokens__gte=1) & Q(max_tokens__lte=4096),
            ),
        ]

    class LedgerConfig:
        key = ("deployment_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    deployment_id: int = Field(foreign_key=Deployment, on_delete="RESTRICT")
    cadence_seconds: int = Field()
    profile: ProbeProfile = Field()
    max_tokens: int = Field()
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class ProbeState(TimestampMixin, Model):
    """The last probe of one deployment: when it ran, the request it became
    and how it ended (``status`` the HTTP status the gateway answered, 0
    when it could not be sent, and why) — what the job reads to know a
    probe is due and the doctor reads to know probes fail. Written only by
    :mod:`services.marketplace.probes`."""

    class Meta:
        table = "mkt_probe_states"
        write_authority = "services.marketplace.probes"

    deployment_id: int = Field(primary_key=True)
    last_at: datetime = Field()
    request_uid: str = Field(default="", max_length=40)
    status: int = Field(default=0)
    detail: str = Field(default="", max_length=200)
    failures: int = Field(default=0)


class PeerCreditLine(IntervalLedgerMixin, TimestampMixin, Model):
    """How much this router may owe a peer router in one currency — what it
    prepaid there (a community line) or what the bilateral agreement lets
    it run up: forwarding to the peer's offers is refused ``peer_credit``
    once what it owes the peer's provider reaches it
    (:mod:`services.marketplace.federation.peer_credit`). An interval
    ledger keyed by ``(peer, currency)``: every limit kept, with who set it
    and why. A peer with no line in force in a currency is not managed
    there (forwarding is not limited). Frozen; written only by that
    module."""

    class Meta:
        table = "irx_peer_credit_lines"
        write_authority = "services.marketplace.federation.peer_credit"
        constraints = [Check("irx_peer_credit_non_negative", Q(limit__gte=0))]

    class LedgerConfig:
        key = ("peer_id", "currency")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    limit: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class ExportScope(Enum):
    """How far an advertisement may travel past the router it was exported
    to — signed into the ad, so a leak is detectable downstream:
    ``peer_only`` (the receiving router routes to it, never re-exports it),
    ``peer_and_customers`` (it may re-export to its own customers' routers)
    or ``anyone``."""

    PEER_ONLY = "peer_only"
    PEER_AND_CUSTOMERS = "peer_and_customers"
    ANYONE = "anyone"


IRX_MAX_HOPS = 4
"""The most hops any advertisement may be granted."""

PUBLIC_FEED = "public"
"""The feed anyone may read (no peer)."""


class ExportPolicy(IntervalLedgerMixin, TimestampMixin, Model):
    """What this router advertises on one feed — a peer's (``peer:<id>``)
    or the public one — for a span: which offers (``offer_filter``, a
    routing-policy body the export compiles like a request's), whether
    offers imported from peers (``include_transit``) or offers allowlisted to
    the peer's organization (``include_private``, bilateral only) go out, the
    markup every advertised price carries, the hops granted downstream, the
    scope mark, whether spot ticks travel, and how long an ad lives.
    Frozen: a changed policy is a new interval. Written only by
    :mod:`services.marketplace.federation.export`."""

    class Meta:
        table = "irx_export_policies"
        write_authority = "services.marketplace.federation.export"
        constraints = [
            Check(
                "irx_export_hops", Q(max_hops__gte=1) & Q(max_hops__lte=IRX_MAX_HOPS)
            ),
            Check("irx_export_ttl", Q(ad_ttl_hours__gte=1) & Q(ad_ttl_hours__lte=24)),
        ]

    class LedgerConfig:
        key = ("feed",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    feed: str = Field(max_length=40)
    peer_id: int | None = Field(
        default=None, foreign_key=PeerRouter, on_delete="RESTRICT"
    )
    offer_filter: dict[str, JSONValue] = Field(default_factory=dict)
    include_transit: bool = Field(default=False)
    include_private: bool = Field(default=False)
    max_hops: int = Field(default=2)
    spot: bool = Field(default=True)
    export_scope: ExportScope = Field(default=ExportScope.PEER_ONLY)
    ad_ttl_hours: int = Field(default=6)
    # What this router, as a transit, does with the requests it proxies —
    # stated on every hop it adds where it weakens the ad's promise
    # (training_use, prompt_retention, processing_regions).
    transit_downgrade: dict[str, JSONValue] = Field(default_factory=dict)
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class FeedEventKind(Enum):
    """What one feed entry says: an ad (new, changed or re-issued before it
    expires) ``upsert``, or ``withdraw`` (the offer left the feed)."""

    UPSERT = "upsert"
    WITHDRAW = "withdraw"


class IrxAd(TimestampMixin, Model):
    """The advertisement one feed carries for one offer lineage now: its
    last signed JWS, the digest of what it says (a re-run that would say the
    same thing writes nothing), the feed seq it went out at, when it
    expires, and whether it was withdrawn. Written only by the export."""

    class Meta:
        table = "irx_ads"
        write_authority = "services.marketplace.federation.export"
        unique_together = [("feed", "ad_id")]

    id: int = Field(primary_key=True, auto=True, big=True)
    feed: str = Field(max_length=40)
    ad_id: str = Field(max_length=200)
    offer_id: int = Field()
    # The catalog model it advertises: a run that recomputes some models
    # withdraws only among their ads.
    model_id: int = Field()
    digest: str = Field(max_length=64)
    seq: int = Field(db_type="BIGINT")
    jws: str = Field()
    expires_at: datetime = Field()
    withdrawn: bool = Field(default=False)


class IrxExportPosition(TimestampMixin, Model):
    """How far the export has read one generation it follows (``inputs``:
    the book inputs' counter; ``watch``: the book renderings'), or which
    policy a feed was last exported under (``policy:<feed>``: its id).
    Written only by the export, forward only."""

    class Meta:
        table = "irx_export_positions"
        write_authority = "services.marketplace.federation.export"

    name: str = Field(primary_key=True, max_length=100)
    seen: int = Field(db_type="BIGINT", default=0)


class ImportState(Enum):
    """Where an imported advertisement stands: ``active`` (its offer on sale
    here), ``quarantined`` (it verified, but names a model, metric or region
    this router cannot map — the operator maps it), ``withdrawn`` (the peer
    withdrew it), ``expired`` (not refreshed before its end) or ``refused``
    (it did not verify, or broke a bound — never imported)."""

    ACTIVE = "active"
    QUARANTINED = "quarantined"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"
    REFUSED = "refused"


class ImportedAd(TimestampMixin, Model):
    """One advertisement a peer's feed carried, as this router took it: the
    signed token (evidence — the origin's ad inside every transit's hop), its
    origin and origin seq, the path it came by (origin first, the peer last),
    the seq the peer signed it under (an event not newer is ignored), how
    many more edges it may travel from here and its origin's export scope
    (what a re-export may do), the origin's spot tick last posted on its
    offer (``spot_seq``), what it became here — the listing,
    deployment and offer it maps to, its model — or why it did not
    (``refusal``), and when it expires. Written only by
    :mod:`services.marketplace.federation.imports`."""

    class Meta:
        table = "irx_imported_ads"
        write_authority = "services.marketplace.federation.imports"
        unique_together = [("peer_id", "ad_id")]

    id: int = Field(primary_key=True, auto=True, big=True)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    ad_id: str = Field(max_length=200)
    origin_router_id: str = Field(max_length=255)
    origin_seq: int = Field(db_type="BIGINT")
    sender_seq: int = Field(default=0, db_type="BIGINT")
    path: list[str] = Field(default_factory=list)
    edges_left: int = Field(default=0)
    export_scope: ExportScope = Field(default=ExportScope.PEER_ONLY)
    spot_seq: int = Field(default=0, db_type="BIGINT")
    offer_ref: str = Field(default="", max_length=64)
    # Every layer's signer, outermost first — ``{"router", "kid"}``: a key
    # any of them revokes (or stops publishing) withdraws the import.
    signers: list[dict[str, str]] = Field(default_factory=list)
    # The import markup (bps) its card was built with — what a transit's hop
    # of it states; a peer's markup changed since re-takes the ad.
    markup_bps: int = Field(default=0)
    peer_model: str = Field(default="", max_length=200)
    jws: str = Field()
    digest: str = Field(default="", max_length=64)
    state: ImportState = Field()
    refusal: str = Field(default="", max_length=200)
    model_id: int | None = Field(default=None)
    listing_id: int | None = Field(default=None)
    deployment_id: int | None = Field(default=None)
    offer_id: int | None = Field(default=None)
    expires_at: datetime = Field()


class IrxInboundRequest(TimestampMixin, Model):
    """A request a peer router forwarded here: the peer, the idempotency key
    it sent (one generation per key — a second call with the same key is
    refused, never generated twice), its own request id (``IRX-Request-Id``,
    the settlement join), the path the request came by, the hops it had
    left, its deadline and the request it became here (``request_uid``,
    written once the accept took it). Written only by
    :mod:`services.marketplace.federation.forwarding`; kept
    :data:`IRX_INBOUND_KEEP`."""

    class Meta:
        table = "irx_inbound_requests"
        write_authority = "services.marketplace.federation.forwarding"
        unique_together = [("peer_id", "idempotency_key")]
        indexes = [
            Index(fields=("created_at",), name="idx_irx_inbound_age"),
            Index(
                fields=("peer_id", "peer_request_id"), name="idx_irx_inbound_peer_id"
            ),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    idempotency_key: str = Field(max_length=200)
    peer_request_id: str = Field(max_length=64)
    request_uid: str = Field(default="", max_length=40)
    path: list[str] = Field(default_factory=list)
    hop_limit: int = Field(default=0)
    deadline: datetime | None = Field(default=None)
    # The digest of the usage numbers the peer last received in a receipt
    # ("" until one is signed): a final usage on other numbers is pushed.
    receipt_digest: str = Field(default="", max_length=64)
    # The FINAL usage record of the request last considered for a pushed
    # final receipt (0: none): a newer one is due.
    final_record_id: int = Field(default=0, db_type="BIGINT")


IRX_INBOUND_KEEP = timedelta(days=100)
"""How long a forwarded request's row is kept: its idempotency key dedups
for as long, and it is what joins a statement line to the peer's request id
— a monthly period, the next one (its dispute window) and a margin."""


class ReconFindingKind(Enum):
    """What reconciling a peer's statement found about one request:
    ``missing_at_peer`` (we owe the peer for it; its statements name it in
    no period read), ``missing_here`` (the peer states it; we owe nothing
    for it) or ``amount_mismatch`` (both do, for different amounts)."""

    MISSING_AT_PEER = "missing_at_peer"
    MISSING_HERE = "missing_here"
    AMOUNT_MISMATCH = "amount_mismatch"


class IrxReconFinding(TimestampMixin, Model):
    """One disagreement between what this router owes a peer for a request
    it forwarded and what the peer's signed statement says it is owed —
    per currency and period, replaced whole by each reconciliation of that
    period (:mod:`services.marketplace.federation.statements`)."""

    class Meta:
        table = "irx_recon_findings"
        write_authority = "services.marketplace.federation.statements"
        unique_together = [("peer_id", "currency", "period_start", "request_uid")]

    id: int = Field(primary_key=True, auto=True, big=True)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    period_start: date = Field()
    request_uid: str = Field(max_length=40)
    kind: ReconFindingKind = Field()
    ours: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    theirs: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )


class ReceiptStatus(Enum):
    """What became of a peer's usage receipt: ``taken`` (ingested as the
    peer provider's report), ``invalid`` (it did not verify, or does not
    describe the request it came with — the trailer stands alone) or
    ``refused`` (it verified, and the report verb refused its numbers)."""

    TAKEN = "taken"
    INVALID = "invalid"
    REFUSED = "refused"


class UsageReceipt(TimestampMixin, Model):
    """A peer router's signed account of what one of our forwarded requests
    used at its end (``irx-usage+jws``): the request (ours), the peer and
    its request, ``provisional`` (with the answer) or ``final`` (pushed
    later), what became of it and the token (evidence). Written only by
    :mod:`services.marketplace.federation.receipts`."""

    class Meta:
        table = "irx_usage_receipts"
        write_authority = (
            "services.marketplace.federation.receipts",
            "hyperdjango.retention",
        )
        retention = Retention(keep=IRX_INBOUND_KEEP)
        unique_together = [("peer_id", "peer_request_uid", "finality", "digest")]
        indexes = [Index(fields=("request_uid",), name="idx_irx_receipt_request")]

    id: int = Field(primary_key=True, auto=True, big=True)
    request_uid: str = Field(max_length=40)
    peer_id: int = Field(foreign_key=PeerRouter, on_delete="RESTRICT")
    peer_request_uid: str = Field(max_length=64)
    finality: str = Field(max_length=16)
    status: ReceiptStatus = Field()
    refusal: str = Field(default="", max_length=200)
    metrics: dict[str, int] = Field(default_factory=dict)
    # What the serving router states it took, from holding the request to
    # its last byte (µs) — the consumer's own end to end less this is the
    # hop's overhead (the operator's per-peer view).
    served_us: int | None = Field(default=None, big=True)
    digest: str = Field(max_length=64)
    jws: str = Field()


class CatalogModelAlias(TimestampMixin, Model):
    """A peer's model identifier mapped to this router's catalog model — for
    one peer, or for every peer (``peer_id`` NULL). A canonical id equal to
    a catalog model's slug maps with no alias. Written only by the import
    verbs (the operator's mapping)."""

    class Meta:
        table = "irx_model_aliases"
        write_authority = "services.marketplace.federation.imports"
        constraints = [Unique(("peer_id", "peer_model"), nulls_distinct=False)]

    id: int = Field(primary_key=True, auto=True)
    peer_id: int | None = Field(
        default=None, foreign_key=PeerRouter, on_delete="RESTRICT"
    )
    peer_model: str = Field(max_length=200)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="RESTRICT")


class IrxImportPosition(TimestampMixin, Model):
    """How far this router has read one peer's feed (the last seq imported).
    Written only by the import, in the transaction of the page it imported."""

    class Meta:
        table = "irx_import_positions"
        write_authority = "services.marketplace.federation.imports"

    peer_id: int = Field(primary_key=True)
    seen: int = Field(db_type="BIGINT", default=0)
    # When the peer's feed was last read successfully (with events or none):
    # the import lag the doctor and the gauge read.
    read_at: datetime | None = Field(default=None)


IRX_FEED_KEEP = timedelta(days=14)
"""How long a feed entry is kept: a consumer further behind resyncs from the
snapshot."""


class IrxFeedEntry(TimestampMixin, Model):
    """One event of one outbound feed, ``seq`` gapless per feed (written
    under the feed's lock): the replay ledger a peer reads. Append-only;
    kept :data:`IRX_FEED_KEEP`."""

    class Meta:
        table = "irx_feed_entries"
        append_only = True
        write_authority = (
            "services.marketplace.federation.export",
            "hyperdjango.retention",
        )
        retention = Retention(keep=IRX_FEED_KEEP)
        unique_together = [("feed", "seq")]

    id: int = Field(primary_key=True, auto=True, big=True)
    feed: str = Field(max_length=40)
    seq: int = Field(db_type="BIGINT")
    kind: FeedEventKind = Field()
    ad_id: str = Field(max_length=200)
    jws: str = Field(default="")


# ── The order book (asks) ────────────────────────────────────────────────────


class InstrumentClass(Enum):
    """What an instrument's asks are prices OF.

    ``rate`` — per-unit prices (per canonical unit of each metric an offer's
    card sells the customer): a posted price to any request while in force,
    with no size. ``capacity`` — seats of a deployment held for a whole
    term of ``term_hours``, priced per seat-hour by the card's
    ``seat_hours`` row: the one thing the platform sells with a finite,
    exclusive size."""

    RATE = "rate"
    CAPACITY = "capacity"


RATE_TICK = Decimal("0.000000000001")
"""The price grid of a RATE instrument at its creation: 1e-12 of its
currency per canonical unit ($0.000001 per million tokens)."""

CAPACITY_TICK = Decimal("0.0001")
"""The price grid of a CAPACITY instrument at its creation: 0.0001 of its
currency per seat-hour."""

RATE_BAND_TICKS = 100_000
"""The price band bid depth is shown in on a RATE instrument created now:
100 000 ticks of 1e-12 — 0.10 of its currency per million tokens."""

CAPACITY_BAND_TICKS = 1_000
"""The price band bid depth is shown in on a CAPACITY instrument created
now: 1 000 ticks of 0.0001 — 0.10 of its currency per seat-hour."""


class Instrument(TimestampMixin, Model):
    """One book: the asks of ``(model, mode, tier, currency, class[,
    term_hours])``.

    Derived from the offer index by the book job
    (:mod:`services.marketplace.book`) — an offer on sale under a key with no
    instrument yet creates it — never by the publish path. ``tick`` is the
    price grid, fixed at creation and never changed (a different grid is a
    different instrument): displayed asks are rounded UP to it, so an
    integer comparison of a price on the grid with an ask is exact. A RATE
    instrument has ``term_hours`` 0; a CAPACITY one the term its size is free
    for. Attributes, regions, providers and predicates are never instrument
    dimensions — they filter a read. ``band_ticks`` is the width, in ticks,
    of the coarse price bands bid depth is shown in to anyone but the
    bids' owners (:meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`),
    fixed at creation like the tick. Append-only."""

    class Meta:
        table = "mkt_instruments"
        append_only = True
        write_authority = "services.marketplace.book"
        unique_together = [
            ("model_id", "mode_id", "tier_id", "currency", "kind", "term_hours")
        ]
        constraints = [
            Check("mkt_instrument_tick_positive", Q(tick__gt=0)),
            Check("mkt_instrument_band_positive", Q(band_ticks__gt=0)),
            Check(
                "mkt_instrument_term",
                (Q(kind=InstrumentClass.RATE.value) & Q(term_hours=0))
                | (Q(kind=InstrumentClass.CAPACITY.value) & Q(term_hours__gte=1)),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    model_id: int = Field(foreign_key=CatalogModel, on_delete="RESTRICT", index=True)
    mode_id: int = Field(foreign_key=FulfillmentMode, on_delete="RESTRICT")
    tier_id: int = Field(foreign_key=ServiceTier, on_delete="RESTRICT")
    currency: str = Field(max_length=3)
    kind: InstrumentClass = Field()
    term_hours: int = Field(default=0)
    tick: Decimal = Field(max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE)
    band_ticks: int = Field(db_type="BIGINT")


class BookEventKind(Enum):
    """What one book event moved.

    ``ask`` — an offer's ask row as it now stands (its exact prices, its
    predicate, who may be shown it); ``ask_gone`` — the offer has no ask any
    more (off sale, no card, unsold while stale); ``size`` — a
    deployment's seats free for the whole term (CAPACITY); ``size_gone`` —
    the deployment is no longer in the book.

    A resting bid's lifecycle (:class:`RestingBid`), each carrying the bid's
    row as it now stands: ``bid_opened`` (its seq is the bid's time
    priority), ``bid_suspended`` (a fold of its caps refused it — it never
    crosses while suspended), ``bid_resumed``, ``bid_crossed`` (the accept's
    own stages keep a line for it, or a better one than last announced),
    ``bid_uncrossed`` (no line any more), ``bid_cancelled`` (the row
    names the actor and the reason; the bid leaves the book) and
    ``bid_filled`` (a FIRM bid bought its seats — the note names how many
    and the reservations; the bid leaves the book). A bid's expiry is not
    an event: it is DERIVED from ``valid_until``."""

    ASK = "ask"
    ASK_GONE = "ask_gone"
    SIZE = "size"
    SIZE_GONE = "size_gone"
    BID_OPENED = "bid_opened"
    BID_SUSPENDED = "bid_suspended"
    BID_RESUMED = "bid_resumed"
    BID_CROSSED = "bid_crossed"
    BID_UNCROSSED = "bid_uncrossed"
    BID_CANCELLED = "bid_cancelled"
    BID_FILLED = "bid_filled"


BID_EVENT_KINDS: frozenset[BookEventKind] = frozenset(
    {
        BookEventKind.BID_OPENED,
        BookEventKind.BID_SUSPENDED,
        BookEventKind.BID_RESUMED,
        BookEventKind.BID_CROSSED,
        BookEventKind.BID_UNCROSSED,
        BookEventKind.BID_CANCELLED,
        BookEventKind.BID_FILLED,
    }
)
"""The events whose subject is a bid (``bid_id`` set)."""

BID_LEAVING_KINDS: frozenset[BookEventKind] = frozenset(
    {BookEventKind.BID_CANCELLED, BookEventKind.BID_FILLED}
)
"""The bid events after which the bid is no longer in the book."""

JUDGED_BID_EVENT_KINDS: frozenset[BookEventKind] = frozenset(
    {
        BookEventKind.BID_SUSPENDED,
        BookEventKind.BID_RESUMED,
        BookEventKind.BID_CROSSED,
        BookEventKind.BID_UNCROSSED,
        BookEventKind.BID_FILLED,
    }
)
"""The bid events the book job writes from a judgement (each announced to
the bid's organization) — none may be recorded at or after the bid's
``valid_until``."""


class BookEventCause(Enum):
    """Why the event was written: a writer raised its model's book inputs
    (``input``), an instant the job had recorded as the next change arrived
    with no write (``clock``), it had never been computed (``cold``), an
    organization's routing policies or ceilings moved and its bids were
    folded again (``routing``), or a bid verb wrote it (``bid`` — open,
    cancel, a cancellation by the platform)."""

    INPUT = "input"
    CLOCK = "clock"
    COLD = "cold"
    ROUTING = "routing"
    BID = "bid"


BOOK_EVENT_KEEP = timedelta(days=90)
"""How long a book event is kept (replay starts from the daily checkpoint,
:class:`BookCheckpoint`, kept far longer). A constant, not a setting: the
table is append-only, and its delete trigger fixes the window when it is
installed."""


class BookEvent(TimestampMixin, Model):
    """One change of one instrument's asks, as the book job recorded it.

    ``seq`` counts the instrument's events from 1, gapless: written only
    under the instrument's lock (:data:`~services.marketplace.book.BOOK_NS`),
    by the book module — its job, and the bid verbs
    (:mod:`services.marketplace.book_bids`) through it: a bid opened or
    cancelled is ordered among the book's events by the same lock. ``row`` is the ask,
    size or bid row as it now stands — exact decimal strings, never a
    reference to a tick (ticks are swept) — so the log alone replays the
    book: fold the events past a :class:`BookCheckpoint` over its rows and
    the result is the :class:`BookSnapshot` at the same seq. ``at`` is the
    database's clock at the instrument's lock. Append-only; kept
    :data:`BOOK_EVENT_KEEP`."""

    class Meta:
        table = "mkt_book_events"
        append_only = True
        write_authority = ("services.marketplace.book", "hyperdjango.retention")
        retention = Retention(keep=BOOK_EVENT_KEEP, field="at")
        unique_together = [("instrument_id", "seq")]
        constraints = [
            Check("mkt_book_event_seq_positive", Q(seq__gte=1)),
            Check(
                "mkt_book_event_subject",
                (
                    Q(kind__in=[BookEventKind.ASK.value, BookEventKind.ASK_GONE.value])
                    & Q(offer_id__isnull=False)
                    & Q(deployment_id__isnull=True)
                    & Q(bid_id__isnull=True)
                )
                | (
                    Q(
                        kind__in=[
                            BookEventKind.SIZE.value,
                            BookEventKind.SIZE_GONE.value,
                        ]
                    )
                    & Q(offer_id__isnull=True)
                    & Q(deployment_id__isnull=False)
                    & Q(bid_id__isnull=True)
                )
                | (
                    Q(kind__in=sorted(k.value for k in BID_EVENT_KINDS))
                    & Q(offer_id__isnull=True)
                    & Q(deployment_id__isnull=True)
                    & Q(bid_id__isnull=False)
                ),
            ),
        ]
        indexes = [
            Index(fields=("at",), name="idx_mkt_book_event_at"),
            Index(fields=("bid_id",), name="idx_mkt_book_event_bid"),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    instrument_id: int = Field(foreign_key=Instrument, on_delete="RESTRICT")
    seq: int = Field(db_type="BIGINT")
    kind: BookEventKind = Field()
    cause: BookEventCause = Field()
    at: datetime = Field()
    offer_id: int | None = Field(default=None)
    deployment_id: int | None = Field(default=None)
    bid_id: int | None = Field(default=None)
    row: dict[str, JSONValue] = Field(default_factory=dict)


class BookSnapshot(TimestampMixin, Model):
    """One instrument's book as its last event left it: every ask, size and
    bid row (``rows``, raw — who may see each is decided per reader), the
    public rendering built from them (``public``), the event ``seq`` they
    stand at, the two instants its last step ran at, and the next instant
    anything changes with no write.

    The two instants, one per clock:

    * ``at`` — the DATABASE's clock when the step took the instrument's lock
      (``clock_timestamp()``): the step's order (a book is never computed
      for an earlier one), its events' ``at``, the input stand-down proof (a
      step whose inputs were read before ``at`` stands down), and what is
      judged on that clock — halts, suspensions, credit and the bids
      (placed, expired and cancelled at the lock's clock), bid depth's
      minute and the daily checkpoint;
    * ``market_at`` — the PLATFORM's clock the market inputs were judged at
      (offers, access rules, cards and their windows, promotions, contracts,
      reserved seats, spot — every one written on ``utc_now()``):
      ``max(utc_now(), the previous market_at)`` read under the lock, so per
      instrument it never goes back across app hosts whose clocks differ.

    ``next_change_at`` is on the platform clock — the book job's clock: a
    pending increase, a tick's expiry, a card window, an offer's end, a
    reservation's term, and, carried onto the platform clock by their
    distance from ``at``, a bid's expiry, the next minute of bid depth and
    the next database day's checkpoint. ``asks_change_at`` is the part of it
    that moves an ask or who may buy it, which re-judges every bid.

    ``bands`` is the bid depth as it stood at ``bands_at`` — the last
    COMPLETED minute's cadence point (per kind, metric and price band, each
    organization's quantity there; raw, rendered per viewer through
    :meth:`~services.marketplace.analytics_disclosure.KAnonymity.book_band`),
    so no reader sees bid depth move per event. ``eligibility`` is what the
    last judgement of the bids was made under beside the asks (the
    promotions and contracts in force): a step that finds it moved re-judges
    every bid. Written only under the instrument's lock, by the book module
    (its job, and the bid verbs through it); readers load it through the
    ``mkt-book`` keyed generation."""

    class Meta:
        table = "mkt_book_snapshots"
        write_authority = "services.marketplace.book"
        indexes = [Index(fields=("next_change_at",), name="idx_mkt_book_next_change")]
        constraints = [Check("mkt_book_snapshot_seq", Q(seq__gte=0))]

    instrument_id: int = Field(primary_key=True)
    seq: int = Field(db_type="BIGINT")
    ask_seq: int = Field(default=0, db_type="BIGINT")
    """How many ask and size events the book has had — the one counter a
    reader who is not the owner of a bid is shown (``seq`` counts every
    event, bid events included, and a bid event is never shown per event)."""
    at: datetime = Field()
    """The database's clock at the step's lock (class docstring)."""
    market_at: datetime = Field()
    """The platform's clock the step judged the market inputs at (class
    docstring)."""
    rows: dict[str, JSONValue] = Field(default_factory=dict)
    public: dict[str, JSONValue] = Field(default_factory=dict)
    next_change_at: datetime | None = Field(default=None)
    asks_change_at: datetime | None = Field(default=None)
    bands: dict[str, JSONValue] = Field(default_factory=dict)
    bands_at: datetime | None = Field(default=None)
    eligibility: str = Field(default="", max_length=64)


BOOK_CHECKPOINT_KEEP = timedelta(days=3 * 366)
"""How long a daily checkpoint of a book is kept (its events:
:data:`BOOK_EVENT_KEEP`)."""


class BookCheckpoint(TimestampMixin, Model):
    """An instrument's book as it stood when the job first stepped it on
    UTC day ``day_start``: the rows at ``seq`` and how many events the book
    had taken the day before (``events_before``) — where a replay starts
    (fold the events past ``seq``), and the book's daily history kept long
    after its events are swept. Written once per (instrument, day) by the
    book job. Append-only."""

    class Meta:
        table = "mkt_book_checkpoints"
        append_only = True
        write_authority = ("services.marketplace.book", "hyperdjango.retention")
        retention = Retention(keep=BOOK_CHECKPOINT_KEEP, field="day_start")
        unique_together = [("instrument_id", "day_start")]
        constraints = [Check("mkt_book_checkpoint_seq", Q(seq__gte=0))]

    id: int = Field(primary_key=True, auto=True, big=True)
    instrument_id: int = Field(foreign_key=Instrument, on_delete="RESTRICT")
    day_start: datetime = Field()
    seq: int = Field(db_type="BIGINT")
    rows: dict[str, JSONValue] = Field(default_factory=dict)
    events_before: int = Field(default=0)


class BookFeed(TimestampMixin, Model):
    """How far the book job has folded one keyed generation it reads: the
    watch's counter value (``seen``) every key raised at or below which the
    job has recomputed. Absent: never folded — the job's cold start
    recomputes every instrument. Written only by the book job, forward
    only."""

    class Meta:
        table = "mkt_book_feeds"
        write_authority = "services.marketplace.book"

    name: str = Field(primary_key=True, max_length=100)
    seen: int = Field(db_type="BIGINT", default=0)


# ── The order book (bids) ────────────────────────────────────────────────────


class BidKind(Enum):
    """What a resting bid obliges. ``indicative`` — nothing: a cross is
    announced to the bidder, nothing is bought. ``firm`` — a cross fills
    (CAPACITY only; refused by name on RATE), behind a credit hold of the
    most its fill can bill (:mod:`services.marketplace.book_bids`)."""

    INDICATIVE = "indicative"
    FIRM = "firm"


class BidState(Enum):
    """Where a resting bid's lifecycle stands (its events say how it got
    there). ``open`` — resting, judged against every ask it may cross;
    ``suspended`` — a fold of its caps refused it after entry (a ceiling
    lowered, a policy narrowed): it never crosses until a later fold allows
    it; ``cancelled`` — by its organization or by the platform (a key
    revoked, a principal's role gone, the organization out of service);
    ``filled`` — a FIRM bid bought its seats (``BidStanding.filled``). A
    bid past its ``valid_until`` is EXPIRED whatever this says — derived,
    never written."""

    OPEN = "open"
    SUSPENDED = "suspended"
    CANCELLED = "cancelled"
    FILLED = "filled"


RESTING_BID_STATES: frozenset[BidState] = frozenset({BidState.OPEN, BidState.SUSPENDED})
"""The states of a bid still in the book (until its ``valid_until``)."""


class RestingBid(TimestampMixin, Model):
    """A standing request that is never sent: what an organization would buy
    on one instrument, at what price, until when.

    Its TERMS are immutable (an amend is a cancel and a new bid naming the
    one it replaces, ``replaces_id`` — time priority visibly lost): the
    principal it was placed by (``user_id``; ``key_id`` for an API key, with
    the client app the key is bound to, ``app_id``), the request shape (RATE:
    ``tokens_in``, ``max_tokens_out`` — ``None`` lets a per-request cap
    derive the output budget per offer, as a live request does —
    ``attributes`` declared and ``used_parameters``; CAPACITY: ``seats`` for
    the instrument's term, at least ``min_fill`` of them), the price —
    ``max_price`` (the same :class:`~services.marketplace.routing.MaxPrice`
    a live request carries, per-unit caps on the instrument's grid) and, on
    CAPACITY, ``seat_hour_limit`` on the grid — the routing-policy body
    of what it accepts (``policy_body``), ``valid_from`` (the instant it was
    placed at, the database's clock at the instrument's lock) and
    ``valid_until``, and ``folded_under`` — the routing generation key its
    caps were folded under at entry.

    Its lifecycle is :class:`BookEvent` rows (``bid_*``) and one
    :class:`BidStanding` row. Written only by the bid verbs
    (:mod:`services.marketplace.book_bids`). Append-only."""

    class Meta:
        table = "mkt_resting_bids"
        append_only = True
        write_authority = "services.marketplace.book_bids"
        constraints = [
            Check("mkt_resting_bid_tokens_in", Q(tokens_in__gte=0)),
            Check(
                "mkt_resting_bid_tokens_out",
                Q(max_tokens_out__isnull=True) | Q(max_tokens_out__gte=0),
            ),
            Check(
                "mkt_resting_bid_seats",
                (Q(seats__isnull=True) & Q(min_fill__isnull=True))
                | (Q(seats__gte=1) & Q(min_fill__gte=1) & Q(min_fill__lte=F("seats"))),
            ),
            Check(
                "mkt_resting_bid_limit",
                Q(seat_hour_limit__isnull=True) | Q(seat_hour_limit__gte=0),
            ),
            Check(
                "mkt_resting_bid_span",
                Q(valid_until__gt=F("valid_from")),
            ),
        ]
        indexes = [
            Index(fields=("org_id", "instrument_id"), name="idx_mkt_bid_org"),
            Index(fields=("instrument_id",), name="idx_mkt_bid_instrument"),
        ]

    id: int = Field(primary_key=True, auto=True)
    uid: str = Field(unique=True, max_length=40)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    user_id: int | None = Field(default=None)
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    app_id: int | None = Field(default=None)
    instrument_id: int = Field(foreign_key=Instrument, on_delete="RESTRICT")
    kind: BidKind = Field()
    tokens_in: int = Field(default=0)
    max_tokens_out: int | None = Field(default=None)
    attributes: dict[str, str] = Field(default_factory=dict)
    used_parameters: list[str] = Field(default_factory=list)
    seats: int | None = Field(default=None)
    min_fill: int | None = Field(default=None)
    max_price: dict[str, JSONValue] = Field(default_factory=dict)
    seat_hour_limit: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    policy_body: dict[str, JSONValue] = Field(default_factory=dict)
    valid_from: datetime = Field()
    valid_until: datetime = Field()
    folded_under: str = Field(default="", max_length=400)
    replaces_id: int | None = Field(default=None)


class BidStanding(TimestampMixin, Model):
    """Where one resting bid stands now — updated in the transaction of each
    of its lifecycle events, under the instrument's lock: its ``state``
    (and the ``reason`` of a suspension or cancellation, with who
    cancelled), the seq of its opening event (``opened_seq`` — its time
    priority: commit order under the lock) and of its last, whether the
    accept's own stages keep a line for it now (``crossing``, the offers
    they keep, the best of them and its price — the net for the stated
    request on RATE, the seat-hour price on CAPACITY), the best price last
    announced to its organization (``announced_price``), when it was last
    judged (``judged_at``; ``None``: not yet — the job judges it at its next
    step), and the quantity filled with the reservations that bought it
    (none: an indicative bid buys nothing). ``org_id``,
    ``instrument_id`` and ``valid_until`` repeat the bid's so the
    organization's own orders and the open bids per organization and per
    instrument are one indexed read. Written by the bid verbs and the book
    job only."""

    class Meta:
        table = "mkt_bid_states"
        write_authority = (
            "services.marketplace.book",
            "services.marketplace.book_bids",
        )
        constraints = [
            Check("mkt_bid_state_filled", Q(filled__gte=0)),
            Check("mkt_bid_state_opened_seq", Q(opened_seq__gte=1)),
        ]
        indexes = [
            Index(fields=("org_id", "state"), name="idx_mkt_bid_state_org"),
            Index(
                fields=("instrument_id", "state"), name="idx_mkt_bid_state_instrument"
            ),
        ]

    bid_id: int = Field(primary_key=True)
    org_id: int = Field()
    instrument_id: int = Field()
    valid_until: datetime = Field()
    state: BidState = Field(default=BidState.OPEN)
    reason: str = Field(default="", max_length=200)
    actor: str = Field(default="", max_length=100)
    opened_seq: int = Field(db_type="BIGINT")
    last_seq: int = Field(db_type="BIGINT")
    moves: int = Field(default=0)
    """How many book events this bid has had — its own-order notices' order
    (never the book's seq, which counts every organization's events)."""
    crossing: bool = Field(default=False)
    cross_offers: list[int] = Field(default_factory=list)
    best_offer_id: int | None = Field(default=None)
    best_price: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    announced_price: Decimal | None = Field(
        default=None, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    filled: int = Field(default=0)
    reservations: list[str] = Field(default_factory=list)
    fill_refusals: int = Field(default=0)
    """How many of the book's steps planned a fill for this bid and were
    refused by the sale (the book moved under the plan; the bid rested)."""
    fill_refused: str = Field(default="", max_length=40)
    """The last refusal's name (book_fill.refusal_name)."""
    judged_at: datetime | None = Field(default=None)
    closed_at: datetime | None = Field(default=None)


# ── Market watches ───────────────────────────────────────────────────────────


class WatchChannel(Enum):
    """Where a market watch's notices go. ``webhook`` — the organization's
    webhook endpoints, through the platform outbox."""

    WEBHOOK = "webhook"
    SSE = "sse"


WATCH_NOTICE_KEEP = timedelta(days=1)
"""How long a stream notice is kept for a client to resume from."""


class WatchNotice(TimestampMixin, Model):
    """One notice for an organization's watch stream — the durable ledger a
    stream reads, woken by ``NOTIFY`` at the COMMIT that wrote it (a lossy
    wake; the ledger is the truth). ``position`` is its event id: the
    organization's own sequence (:class:`WatchLedgerHead`), taken under the
    organization's ledger lock held to COMMIT, so positions are in the order
    the notices became visible — a stream that read up to ``p`` has seen
    every notice at or below ``p`` it ever will (a row id is taken at INSERT,
    so two steps under different instruments' locks commit their ids out of
    order and a reader paging by id would pass one forever). ``event`` is the webhook event type it corresponds to
    (``book.watch``, ``book.own_order``), ``payload`` the same snapshot the
    webhook would carry. Written only by
    :mod:`services.marketplace.book_watch`, in the book step's transaction.
    Kept :data:`WATCH_NOTICE_KEEP`; a client resuming from before that is
    told to resync. Append-only."""

    class Meta:
        table = "mkt_watch_notices"
        append_only = True
        write_authority = ("services.marketplace.book_watch", "hyperdjango.retention")
        retention = Retention(keep=WATCH_NOTICE_KEEP)
        unique_together = [("org_id", "position")]

    id: int = Field(primary_key=True, auto=True, big=True)
    org_id: int = Field()
    position: int = Field(db_type="BIGINT")
    watch_id: int = Field()
    instrument_id: int = Field()
    book_seq: int = Field(db_type="BIGINT")
    event: str = Field(max_length=40)
    payload: dict[str, JSONValue] = Field(default_factory=dict)


class WatchLedgerHead(TimestampMixin, Model):
    """The last position an organization's watch-notice ledger gave out
    (:class:`WatchNotice`): advanced under the organization's ledger lock in
    the transaction that writes the notices, so it only ever moves forward
    and a committed head names a position every notice at or below which is
    committed. Never swept (the retention sweep deletes notices, never their
    positions — a position is never given out twice). ``window_at`` and
    ``window_count``: the minute its notices were last counted in and how
    many were offered then — what the per-minute budget reads (past it the
    count exceeds the budget; a ``backlog`` notice was written);
    ``flooded_at``: the last minute notices were dropped for the budget
    (what the doctor reads). Written only by
    :mod:`services.marketplace.book_watch`."""

    class Meta:
        table = "mkt_watch_ledger_heads"
        write_authority = "services.marketplace.book_watch"

    org_id: int = Field(primary_key=True)
    position: int = Field(default=0, db_type="BIGINT")
    window_at: datetime | None = Field(default=None)
    window_count: int = Field(default=0)
    flooded_at: datetime | None = Field(default=None)


# ── The book's operator controls ─────────────────────────────────────────────


class BookHalt(IntervalLedgerMixin, TimestampMixin, Model):
    """An instrument's book halted by the operator: while a halt is in
    force no bid opens on it and its bids are neither judged nor filled
    (its asks are still computed, and a bid may still be cancelled — every
    organization can leave). An interval ledger keyed by instrument: who
    halted it and why (``set_by``/``set_reason``), who resumed it and why
    (the ledger's ``ended_by``/``reason``). Written only by
    :mod:`services.marketplace.book_operator`."""

    class Meta:
        table = "mkt_book_halts"
        write_authority = "services.marketplace.book_operator"

    class LedgerConfig:
        key = ("instrument_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    instrument_id: int = Field(foreign_key=Instrument, on_delete="RESTRICT")
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class BookSuspensionScope(Enum):
    """What of an organization's use of the book an operator suspends:
    ``bids`` (its resting bids cancelled, no new one opens) or ``watches``
    (its live market watches ended, no new one opens)."""

    BIDS = "bids"
    WATCHES = "watches"


class BookSuspension(IntervalLedgerMixin, TimestampMixin, Model):
    """An organization suspended from the book by the operator, per
    :class:`BookSuspensionScope`. An interval ledger keyed by ``(org_id,
    scope)``: who suspended it and why, who lifted it and why. Written only
    by :mod:`services.marketplace.book_operator`."""

    class Meta:
        table = "mkt_book_suspensions"
        write_authority = "services.marketplace.book_operator"

    class LedgerConfig:
        key = ("org_id", "scope")
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    scope: BookSuspensionScope = Field()
    set_by: int | None = Field(default=None)
    set_reason: str = Field(default="", max_length=200)


class MarketWatch(TimestampMixin, Model):
    """An organization's standing question about one instrument's asks: tell
    me WHEN (``when_body``, a clause of the closed grammar of
    :mod:`services.marketplace.book_watch`) the best ask of ``metric`` among
    the offers WHAT names (``what_body``, a routing policy restricted to the
    static filters) — and the organization may be shown — does so; at most
    one notice per ``min_interval_seconds``, carrying the latest state.

    Its terms are immutable; ending it (``ended_at``, with who ended it) is
    the one change. Written only by :mod:`services.marketplace.book_watch`."""

    class Meta:
        table = "mkt_market_watches"
        write_authority = "services.marketplace.book_watch"
        constraints = [
            Check("mkt_market_watch_interval", Q(min_interval_seconds__gte=1)),
        ]
        indexes = [
            Index(fields=("org_id", "ended_at"), name="idx_mkt_watch_org"),
            Index(
                fields=("instrument_id", "ended_at"), name="idx_mkt_watch_instrument"
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    uid: str = Field(unique=True, max_length=40)
    org_id: int = Field(foreign_key=Organization, on_delete="RESTRICT")
    user_id: int | None = Field(default=None)
    key_id: int | None = Field(
        default=None, foreign_key=OrgAPIKey, on_delete="RESTRICT"
    )
    instrument_id: int = Field(foreign_key=Instrument, on_delete="RESTRICT")
    metric: str = Field(max_length=100)
    what_body: dict[str, JSONValue] = Field(default_factory=dict)
    when_body: dict[str, JSONValue] = Field(default_factory=dict)
    channel: WatchChannel = Field(default=WatchChannel.WEBHOOK)
    min_interval_seconds: int = Field(default=60)
    ended_at: datetime | None = Field(default=None)
    ended_by: str = Field(default="", max_length=100)


class WatchState(TimestampMixin, Model):
    """Where one market watch stands — written by the watch module only (in
    the book job's step, under the instrument's lock, and by the watch
    verbs): the best ask it last notified
    (``ref_ticks``, ``ref_offer_id``, and ``ref_provider`` — the offer's
    provider as it was disclosed then — what ``ask_moved`` is measured
    from; ``None``: no ask), how many notices it sent (``notices``) and the book
    seq and instant of the last (``last_book_seq``, ``last_at``), the
    earliest instant it may send the next (``next_allowed_at``), and a
    notice held back by that interval (``pending``: the latest state it
    would have carried — sent when the interval ends, whatever the book did
    meanwhile), and whether its clause held of the book when it was last
    judged (``holds``; set at placement from the book as it stands) — a
    crossing, spread or depth watch fires when that turns true, whatever
    moved it (an ask, a mask lapsing, a disclosure). ``instrument_id`` and
    ``org_id`` repeat the watch's."""

    class Meta:
        table = "mkt_watch_states"
        write_authority = "services.marketplace.book_watch"
        indexes = [
            Index(
                fields=("instrument_id", "pending", "next_allowed_at"),
                name="idx_mkt_watch_state_due",
            ),
        ]

    watch_id: int = Field(primary_key=True)
    org_id: int = Field()
    instrument_id: int = Field()
    ref_ticks: int | None = Field(default=None, db_type="BIGINT")
    ref_offer_id: int | None = Field(default=None)
    ref_provider: str = Field(default="", max_length=100)
    notices: int = Field(default=0)
    last_book_seq: int = Field(default=0, db_type="BIGINT")
    last_at: datetime | None = Field(default=None)
    next_allowed_at: datetime | None = Field(default=None)
    pending: bool = Field(default=False)
    holds: bool = Field(default=False)


MARKETPLACE_MODELS: tuple[type[Model], ...] = (
    ServiceTier,
    FulfillmentMode,
    CatalogModel,
    Provider,
    MetricDefinition,
    Listing,
    Deployment,
    CapacitySeat,
    PricingWindow,
    WindowSpan,
    Predicate,
    Offer,
    AccessRule,
    RateCard,
    RateCardPrice,
    Contract,
    Modifier,
    OfferIndex,
    InferenceRequest,
    RequestSnapshot,
    Attempt,
    BatchJob,
    BatchJobItem,
    QuotaPlan,
    QuotaGrant,
    Reservation,
    ReservedSeat,
    UsageRecord,
    UsageMetric,
    UnmappedMetric,
    MetricMapping,
    MetricRemap,
    UsageHold,
    SettlementPeriod,
    Statement,
    StatementLine,
    UsageIssue,
    IssueStateInterval,
    MeteredUsage,
    Rating,
    LedgerEntry,
    ReservationEntry,
    SettlementEntry,
)
"""Every table the service owns, parents first."""
