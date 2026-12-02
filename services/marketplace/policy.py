"""Policy: the metric catalog, predicates, and the ONE matcher.

Three decisions the marketplace makes are the same question asked of a
:class:`~services.marketplace.models.Predicate` — "does this rule hold for
this sale?":

* **which offer applies** — an offer is keyed by an input-phase predicate
  (``any``, or "prompts of 100k tokens and more", or "reasoning effort
  high"), and a request is routed only to offers whose predicate it matches;
* **who may buy** — an :class:`~services.marketplace.models.AccessRule` is an
  input-phase predicate with an effect (deny wins; an offer with allow rules
  is private to the requests they match);
* **which price row applies** — a card's rows are each under a predicate:
  ``any`` for the base price, another for an override. Input-phase overrides
  are chosen at accept; output-phase ones (``finish_reason =
  content_filter``) only when the rater prices the usage, with the facts the
  trailer reported.

All three call :meth:`CompiledPredicate.matches` — there is no second
matcher, so an access rule and a price can never disagree about what a
predicate means (the architecture's hard rule 3).

**Two phases.** At accept the output is unknown, so an output-phase
predicate never matches in the input phase (``RequestFacts.settled`` is
False): it cannot choose an offer or gate access, and a quote never shows its
price. When the usage is rated, the facts are the input facts frozen on the
snapshot plus the output facts on the usage record (``settled`` True), and
the same matcher decides the price rows. An input-phase decision re-made at
rating reads the same frozen facts, so it answers what it answered at accept.

**The metric catalog** says what a code is: a QUANTITY (a metric of the
platform's metric catalog, :mod:`hyperdjango.metrics_catalog` — what it
counts, its canonical unit, who measures it, the sums it is a part of), or a
flag / enum / band (a FACT: a declared input attribute, or an output value on
the trailer); when it is known (input, output, either, internal); billable (a
price row may price it) and matchable (a predicate may name it). A usage
report's codes are resolved against it by :func:`resolve_report`: known
quantities are normalised by the platform
(:func:`~hyperdjango.metrics_catalog.normalise_usage` — exact canonical
quantities, sums checked, who may report which metric its adapter's
``measured_by``), known facts are the record's facts, and every code the
catalog does not know is QUARANTINED
(:class:`~services.marketplace.models.UnmappedMetric`) — never dropped, and
never a reason to refuse the known ones (hard rule 6).

Usage:
    facts = RequestFacts(at, org_id, model.id, mode.id, tier.id, 1000, {}, settled=False)
    if predicate.matches(facts, listing_id, offer_mask): ...
    verdict = decide_access(rules, facts, listing_id, offer_mask)
"""

import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import (
    METRICS,
    MeasuredBy,
    MetricAdapter,
    metric_of,
    normalise_usage,
    register_metric,
)
from hyperdjango.metrics_catalog import MetricDirection as FlowDirection
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.models import Organization
from hyperdjango.units import UnitError, unit_of
from hyperdjango.windows import WeeklyWindow
from services.marketplace import (
    metric_adapters,  # noqa: F401 — registers the service's own metric adapters
)
from services.marketplace.attribute_bits import AttributeRegistry, registry_covering
from services.marketplace.models import (
    QUANTITY_MAX,
    AccessEffect,
    MetricAssertor,
    MetricDefinition,
    MetricDirection,
    MetricKind,
    MetricMapping,
    Predicate,
    PredicatePhase,
    PricingWindow,
    UnmappedMetric,
    UnmappedReason,
)
from services.marketplace.observability import METRIC_MAPPINGS, MappingKind

ANY = "any"
"""The code of the predicate with no conditions — the one every base price
row and every offer that serves all of a listing's traffic is under."""

_OWNER_CODE: tuple[str, ...] = ("owner_provider_id", "code")
"""The per-owner key a predicate code is unique under (NULLS NOT DISTINCT:
the platform is one owner) — the ON CONFLICT target of every insert."""

MAX_METRIC_CODE = 100
MAX_FACT_VALUE = 200

MAX_FACT_VALUES = 64
"""The most values one predicate attribute matches."""

MAX_CUSTOMERS = 256

#: The largest id the organization table's key holds: a customer list naming
#: a larger one names no organization and is refused.
_ORG_ID_MAX = row_id_ceiling(Organization)
"""The most organization ids one predicate's allow and deny lists name."""

MAX_OFFER_CODES = 32
"""The most offer attribute codes one predicate names (required and
forbidden together)."""

# Which metric directions a predicate of each phase may name: an input-phase
# rule may only read what is known at accept, an output-phase one what the
# call reports, and an either-phase one both.
_PHASE_DIRECTIONS: frozendict[PredicatePhase, frozenset[MetricDirection]] = frozendict(
    {
        PredicatePhase.INPUT: frozenset(
            {MetricDirection.INPUT, MetricDirection.EITHER}
        ),
        PredicatePhase.OUTPUT: frozenset(
            {MetricDirection.OUTPUT, MetricDirection.EITHER}
        ),
        PredicatePhase.EITHER: frozenset(
            {MetricDirection.INPUT, MetricDirection.OUTPUT, MetricDirection.EITHER}
        ),
    }
)

# A report's facts are OUTPUT facts: an input fact reported after the call
# could change what the input phase decided at accept.
_REPORTABLE_FACT_DIRECTIONS: frozenset[MetricDirection] = frozenset(
    {MetricDirection.OUTPUT, MetricDirection.EITHER, MetricDirection.INTERNAL}
)


# ── Refusals ─────────────────────────────────────────────────────────────────


class PolicyRefused(ValueError):
    """A predicate, an access rule, a declared fact or a report's codes that
    cannot be taken as stated."""


register_exception_status(PolicyRefused, 400, safe_detail=True)


# ── The matcher ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RequestFacts:
    """What a sale is known to be — everything a predicate may ask about.

    ``attributes`` are the declared input facts, and once the usage is being
    rated (``settled``) the reported output facts too. ``tokens_in`` is the
    DECLARED input size at accept (it chooses the offer) and the MEASURED one
    at rating (it chooses the prices inside the frozen card).
    """

    at: datetime
    customer_org_id: int
    model_id: int
    mode_id: int
    tier_id: int
    tokens_in: int
    attributes: Mapping[str, str]
    settled: bool
    dated: Mapping[int, WeeklyWindow] = field(default_factory=lambda: NO_DATED)
    """The windows (by id) with a dated exception on the local date ``at``
    falls on, each built WITH it — read fresh for the sale
    (:mod:`services.marketplace.window_days`); a window not here reads its
    weekly pattern."""


NO_DATED: Mapping[int, WeeklyWindow] = immortal({})
"""No window has a dated exception on the sale's date."""


@dataclass(frozen=True, slots=True)
class CompiledPredicate:
    """A stored :class:`~services.marketplace.models.Predicate`, ready to match.

    Built once per predicate id (predicates are append-only) with its window
    built; ``attributes`` as ``(code, allowed values)`` pairs, the customer
    lists as sets.
    """

    id: int
    code: str
    phase: PredicatePhase
    owner_provider_id: int | None
    listing_id: int | None
    model_id: int | None
    mode_id: int | None
    tier_id: int | None
    window: WeeklyWindow | None
    window_id: int | None
    tokens_in_from: int | None
    tokens_in_until: int | None
    attributes: tuple[tuple[str, frozenset[str]], ...]
    customer_allow: frozenset[int]
    customer_deny: frozenset[int]
    priority: int
    specificity: int
    offer_require: int = 0
    """Attribute bits the offer's deployment must have (its index row's mask,
    :mod:`services.marketplace.attribute_bits`); 0 asks for none."""
    offer_forbid: int = 0
    """Attribute bits the offer's deployment must not have; 0 forbids none."""

    @property
    def rank(self) -> tuple[int, int, int]:
        """Which of several matching predicates wins: higher priority, then
        the more specific, then the later (higher id)."""
        return (self.priority, self.specificity, self.id)

    def admits_customer(self, customer_org_id: int) -> bool:
        """Whether this predicate's customer conditions hold for
        ``customer_org_id`` — the allow and deny lists, nothing else."""
        if customer_org_id in self.customer_deny:
            return False
        return not self.customer_allow or customer_org_id in self.customer_allow

    @property
    def customer_only(self) -> bool:
        """Whether the customer lists are this predicate's only conditions —
        whatever request the customer sends, the predicate decides the same."""
        return (
            self.phase is not PredicatePhase.OUTPUT
            and self.listing_id is None
            and self.model_id is None
            and self.mode_id is None
            and self.tier_id is None
            and self.window is None
            and self.tokens_in_from is None
            and self.tokens_in_until is None
            and not self.attributes
            and not self.offer_require
            and not self.offer_forbid
        )

    def matches(self, facts: RequestFacts, listing_id: int, offer_mask: int) -> bool:
        """Whether every condition of this predicate holds for ``facts`` on
        ``listing_id``, sold on an offer whose deployment's attribute mask is
        ``offer_mask`` (its index row's; the snapshot's at rating). An
        output-phase predicate never matches before the output is known."""
        if (offer_mask & self.offer_require) != self.offer_require or (
            offer_mask & self.offer_forbid
        ):
            return False
        if self.phase is PredicatePhase.OUTPUT and not facts.settled:
            return False
        if self.listing_id is not None and self.listing_id != listing_id:
            return False
        if self.model_id is not None and self.model_id != facts.model_id:
            return False
        if self.mode_id is not None and self.mode_id != facts.mode_id:
            return False
        if self.tier_id is not None and self.tier_id != facts.tier_id:
            return False
        if self.tokens_in_from is not None and facts.tokens_in < self.tokens_in_from:
            return False
        if self.tokens_in_until is not None and facts.tokens_in >= self.tokens_in_until:
            return False
        if facts.customer_org_id in self.customer_deny:
            return False
        if self.customer_allow and facts.customer_org_id not in self.customer_allow:
            return False
        for code, allowed in self.attributes:
            if facts.attributes.get(code) not in allowed:
                return False
        if self.window_id is None or self.window is None:
            return True
        # The window as it stands on the sale's date: with its dated
        # exception when it has one then, else its weekly pattern.
        return facts.dated.get(self.window_id, self.window).contains(facts.at)


def compile_predicate(
    row: Predicate,
    window: WeeklyWindow | None,
    registry: AttributeRegistry | None = None,
) -> CompiledPredicate:
    """``row`` as a :class:`CompiledPredicate`, its window already built.

    A predicate naming offer attributes (``offer_require`` /
    ``offer_forbid``) compiles them to masks against ``registry`` — the
    attribute registry holding every code it names (bits never change, so
    the masks are the predicate's for the life of the process); one naming
    none needs no registry."""
    offer_require = offer_forbid = 0
    if row.offer_require or row.offer_forbid:
        if registry is None:
            raise PolicyRefused(
                f"predicate {row.code} names offer attributes; compiling it "
                "needs the attribute registry"
            )
        offer_require = registry.mask_of(row.offer_require)
        offer_forbid = registry.mask_of(row.offer_forbid)
    attributes = tuple(
        (code, frozenset(values)) for code, values in sorted(row.attributes.items())
    )
    anchors = (row.listing_id, row.model_id, row.mode_id, row.tier_id, row.window_id)
    specificity = (
        sum(1 for anchor in anchors if anchor is not None)
        + len(attributes)
        + (
            1
            if row.tokens_in_from is not None or row.tokens_in_until is not None
            else 0
        )
        + (1 if row.customer_allow else 0)
        + (1 if offer_require or offer_forbid else 0)
    )
    return CompiledPredicate(
        id=row.id,
        code=row.code,
        phase=row.phase,
        owner_provider_id=row.owner_provider_id,
        listing_id=row.listing_id,
        model_id=row.model_id,
        mode_id=row.mode_id,
        tier_id=row.tier_id,
        window=window,
        window_id=row.window_id,
        tokens_in_from=row.tokens_in_from,
        tokens_in_until=row.tokens_in_until,
        attributes=attributes,
        customer_allow=frozenset(row.customer_allow),
        customer_deny=frozenset(row.customer_deny),
        priority=row.priority,
        specificity=specificity,
        offer_require=offer_require,
        offer_forbid=offer_forbid,
    )


# ── Access ───────────────────────────────────────────────────────────────────


class AccessReason(Enum):
    """Why a customer may or may not buy an offer — the reason code a refusal
    carries."""

    ALLOWED = "allowed"
    DENIED_BY_RULE = "denied_by_rule"
    NOT_ALLOWLISTED = "not_allowlisted"


@dataclass(frozen=True, slots=True)
class CompiledRule:
    """An access rule in force: its effect and its predicate."""

    effect: AccessEffect
    predicate: CompiledPredicate


@dataclass(frozen=True, slots=True)
class AccessVerdict:
    """What :func:`decide_access` answered, and which rule decided it."""

    allowed: bool
    reason: AccessReason
    predicate_code: str


def decide_access(
    rules: Sequence[CompiledRule],
    facts: RequestFacts,
    listing_id: int,
    offer_mask: int,
) -> AccessVerdict:
    """May the sale ``facts`` describe buy the offer these rules guard (its
    deployment's attribute mask ``offer_mask``)?

    A matching ``deny`` refuses (deny wins over allow). When the offer has
    ``allow`` rules it is private: a request none of them matches is refused
    as not allowlisted. An offer with no rules is open.
    """
    allows = False
    allowed_by = ""
    for rule in rules:
        if rule.effect is AccessEffect.ALLOW:
            allows = True
        if not rule.predicate.matches(facts, listing_id, offer_mask):
            continue
        if rule.effect is AccessEffect.DENY:
            return AccessVerdict(
                False, AccessReason.DENIED_BY_RULE, rule.predicate.code
            )
        allowed_by = rule.predicate.code
    if allows and not allowed_by:
        codes = sorted(
            r.predicate.code for r in rules if r.effect is AccessEffect.ALLOW
        )
        return AccessVerdict(False, AccessReason.NOT_ALLOWLISTED, ",".join(codes))
    return AccessVerdict(True, AccessReason.ALLOWED, allowed_by)


def may_disclose_anonymously(rules: Sequence[CompiledRule]) -> bool:
    """Whether an offer these rules guard is shown to a viewer who is no
    organization (a public page) — the disclosure rule's anonymous case: an
    offer with an allow rule is sold to the customers it lists and shown to
    them alone; one whose deny rules name customers is still shown, since
    the viewer is none of them."""
    return not any(rule.effect is AccessEffect.ALLOW for rule in rules)


def may_disclose(rules: Sequence[CompiledRule], customer_org_id: int) -> bool:
    """Whether an offer these rules guard is shown to ``customer_org_id`` at
    all — the ONE disclosure rule, for the offer list, a single offer and the
    refusals a quote or an accept reports.

    An offer is disclosed to a customer that some request of its could buy:
    it is hidden when a deny rule refuses the customer whatever it sends (its
    predicate's only conditions are the customer lists, and they take this
    customer in), or when the offer has allow rules and none of their
    customer lists takes this customer in. Every other condition (a window,
    a declared fact, a token range) says which requests, not who — an offer
    refused to one request of a customer that may buy it otherwise is shown,
    and that request's refusal carries its reason code. Whenever this answers
    False, :func:`decide_access` refuses every request of the customer, so a
    hidden offer is never one the customer could have bought.
    """
    allows = False
    admitted = False
    for rule in rules:
        takes_in = rule.predicate.admits_customer(customer_org_id)
        if rule.effect is AccessEffect.DENY:
            if takes_in and rule.predicate.customer_only:
                return False
            continue
        allows = True
        admitted = admitted or takes_in
    return admitted or not allows


# ── The metric catalog ───────────────────────────────────────────────────────

_ADAPTER_LOCK = threading.Lock()
"""Orders the registration of a catalog quantity the process has not
registered yet (one defined by the operator in another process) — the rare
path; a registered adapter is read with no lock."""

_DEFINED_MAX = Decimal(QUANTITY_MAX)
"""The per-report bound of a quantity the operator defines: what one usage
metric row has always held."""

_FLOW: frozendict[MetricDirection, FlowDirection] = frozendict(
    {
        MetricDirection.INPUT: FlowDirection.INPUT,
        MetricDirection.EITHER: FlowDirection.INPUT,
        MetricDirection.OUTPUT: FlowDirection.OUTPUT,
        MetricDirection.INTERNAL: FlowDirection.INTERNAL,
    }
)


def metric_adapter(definition: MetricDefinition) -> MetricAdapter:
    """The platform adapter of a catalog QUANTITY — registered from
    ``definition`` the first time this process meets a code the operator
    defined (:func:`map_metric`), measured by the provider, in the unit the
    row names. Every other quantity is the platform's own or this service's
    (:mod:`services.marketplace.metric_adapters`) and is read as it is."""
    found = METRICS.get(definition.code)
    if found is not None:
        return found
    with _ADAPTER_LOCK:
        found = METRICS.get(definition.code)
        if found is not None:
            return found
        unit = unit_of(definition.unit)
        return register_metric(
            MetricAdapter(
                definition.code,
                unit.dimension,
                unit.code,
                _FLOW[definition.direction],
                MeasuredBy.PROVIDER,
                _DEFINED_MAX,
                definition.description,
            )
        )


async def load_metrics(
    codes: set[str], db: Database | None = None
) -> dict[str, MetricDefinition]:
    """The catalog entries of ``codes`` that exist, by code — each quantity
    with its platform adapter registered (:func:`metric_adapter`), so
    :func:`~hyperdjango.metrics_catalog.metric_of` answers for every
    quantity this returns."""
    if not codes:
        return {}
    qs = MetricDefinition.objects.filter(code__in=sorted(codes))
    if db is not None:
        qs = qs.using(db)
    found = {m.code: m for m in await qs.all()}
    for definition in found.values():
        if definition.kind is MetricKind.QUANTITY:
            metric_adapter(definition)
    return found


async def load_aliases(codes: set[str], db: Database | None = None) -> dict[str, str]:
    """The operator's mappings among ``codes``: code sent → the catalog
    metric it means (:class:`~services.marketplace.models.MetricMapping`
    rows whose metric is another code — a code mapped by defining it is in
    the catalog itself)."""
    if not codes:
        return {}
    qs = MetricMapping.objects.filter(code__in=sorted(codes), defined=False)
    if db is not None:
        qs = qs.using(db)
    return {m.code: m.metric_code for m in await qs.all()}


@dataclass(frozen=True, slots=True)
class ReportCatalog:
    """What a report's codes are resolved against: the catalog rows of every
    code it sent and of every metric a mapped code means, and the mappings."""

    metrics: dict[str, MetricDefinition]
    aliases: dict[str, str]


async def report_catalog(codes: set[str], db: Database | None = None) -> ReportCatalog:
    """The catalog a report sending ``codes`` is resolved against (two
    reads, the second only when a code is mapped)."""
    metrics = await load_metrics(codes, db)
    aliases = await load_aliases(codes - set(metrics), db)
    targets = set(aliases.values()) - set(metrics)
    if targets:
        metrics |= await load_metrics(targets, db)
    return ReportCatalog(metrics, aliases)


REQUESTS = "requests"
"""The platform's request count: measured by the marketplace itself — one
per request's usage — never reported, and priced like any other metric (a
per-call fee is a card's ``requests`` price)."""

TOKENS_IN = "tokens_in"
"""The input tokens a request declares (``tokens_in``): what chooses an
offer by input size, and what a rating measures in its place. Priced like
every other metric."""

TOKENS_OUT = "tokens_out"
"""All output tokens (content plus reasoning, the platform's sum): what a
request's ``max_tokens_out`` declares a bound on. Priced like every other
metric — or by its parts."""

MAX_DECLARED_QUANTITIES = 16
"""Input quantities one request may declare beyond ``tokens_in``."""


async def check_declared_quantities(
    quantities: Mapping[str, int], db: Database | None = None
) -> None:
    """Refuse declared input quantities the catalog does not allow: each a
    known billable QUANTITY known at accept (``input`` or ``either``) — an
    image count, seconds of audio, characters — in the metric's reporting
    unit, never one the request's own fields declare (``tokens_in``,
    ``max_tokens_out``, the one request), never a sum derived from others,
    never an output or internal meter, 0 to
    :data:`~services.marketplace.models.QUANTITY_MAX` and within the metric's
    bound. What a quote prices beyond the input tokens, and what a snapshot
    freezes as declared."""
    check_quantities_in(await load_metrics(set(quantities), db), quantities)


def check_quantities_in(
    catalog: Mapping[str, MetricDefinition], quantities: Mapping[str, int]
) -> None:
    """:func:`check_declared_quantities` against a catalog already read
    (``catalog`` holds every code of ``quantities`` the catalog knows) — pure,
    so a batch reads the catalog once for all its items."""
    if len(quantities) > MAX_DECLARED_QUANTITIES:
        raise PolicyRefused(
            f"a request declares at most {MAX_DECLARED_QUANTITIES} input quantities"
        )
    for code, value in quantities.items():
        metric = catalog.get(code)
        if metric is None:
            raise PolicyRefused(f"{code!r} is not a metric in the catalog")
        if metric.kind is not MetricKind.QUANTITY or not metric.billable:
            raise PolicyRefused(f"{code} is not a quantity a request may declare")
        if metric.direction not in _PHASE_DIRECTIONS[PredicatePhase.INPUT]:
            raise PolicyRefused(f"{code} is not known at accept")
        if code in DECLARED_BY_NAME:
            raise PolicyRefused(
                f"{code} is declared by the request's own fields (tokens_in, "
                "max_tokens_out), not as a quantity"
            )
        adapter = metric_of(code)
        if adapter.measured_by is MeasuredBy.DERIVED:
            raise PolicyRefused(
                f"{code} is the sum of {', '.join(adapter.parts)}; declare those"
            )
        if not 0 <= value <= QUANTITY_MAX:
            raise PolicyRefused(f"a declared {code} is 0 to {QUANTITY_MAX}")
        try:
            adapter.normalise(value)
        except UnitError as exc:
            raise PolicyRefused(f"a declared {exc}") from None


DECLARED_BY_NAME: frozenset[str] = frozenset({TOKENS_IN, TOKENS_OUT, REQUESTS})
"""What the request's own fields state: its input tokens, its most output
tokens and the one request — never declared as a quantity."""


class Reporter(Enum):
    """Who sent a usage report: the platform's router (an estimate, the
    stream trailer) or the provider (its own billing system's report)."""

    ROUTER = "router"
    PROVIDER = "provider"


# Which assertors each reporter speaks for — the rule for FACTS.
_MAY_ASSERT: frozendict[Reporter, frozenset[MetricAssertor]] = frozendict(
    {
        Reporter.ROUTER: frozenset({MetricAssertor.ROUTER, MetricAssertor.EITHER}),
        Reporter.PROVIDER: frozenset({MetricAssertor.PROVIDER, MetricAssertor.EITHER}),
    }
)

# Who may state each QUANTITY, by its adapter's `measured_by`: the provider
# only what it measures; the router what it measures and what it relays from
# the provider's stream trailer. A derived sum and the platform's own request
# count are nobody's to report.
_MAY_MEASURE: frozendict[Reporter, frozenset[MeasuredBy]] = frozendict(
    {
        Reporter.ROUTER: frozenset({MeasuredBy.ROUTER, MeasuredBy.PROVIDER}),
        Reporter.PROVIDER: frozenset({MeasuredBy.PROVIDER}),
    }
)

# The reporter a whole report is normalised as: a provider's report may carry
# only what the provider measures; the router's carries both parties'.
_NORMALISED_AS: frozendict[Reporter, MeasuredBy | None] = frozendict(
    {
        Reporter.ROUTER: None,
        Reporter.PROVIDER: MeasuredBy.PROVIDER,
    }
)


@dataclass(frozen=True, slots=True)
class ResolvedReport:
    """A usage report's codes, resolved against the metric catalog.

    ``quantities`` are the CANONICAL quantities of the metrics the report
    states (:func:`~hyperdjango.metrics_catalog.normalise_usage`: in each
    metric's canonical unit, exact); ``derived`` the ones its sums imply
    (``content_tokens_out`` from ``tokens_out`` and ``reasoning_tokens``) —
    never stored, derived again wherever usage is read. ``facts`` are the
    known output facts. The codes it quarantines are kept with what was
    reported for each — the quantity and the unit named for it, as sent —
    and why. ``reported_as`` names, for a quantity recorded under a catalog
    code the report did not send, the code it sent (a mapped code:
    :class:`~services.marketplace.models.MetricMapping`)."""

    quantities: dict[str, Decimal]
    derived: dict[str, Decimal]
    facts: dict[str, str]
    unmapped_quantities: dict[str, int]
    unmapped_units: dict[str, str]
    unmapped_facts: dict[str, str]
    reasons: dict[str, UnmappedReason]
    reported_as: dict[str, str] = field(default_factory=dict)

    @property
    def unmapped_codes(self) -> list[str]:
        return sorted({*self.unmapped_quantities, *self.unmapped_facts})

    @property
    def usage(self) -> dict[str, Decimal]:
        """Every quantity the report states or implies, canonical."""
        return self.quantities | self.derived


_NO_ALIASES: Mapping[str, str] = immortal({})
_NO_UNITS: Mapping[str, str] = immortal({})

MAX_UNIT_CODE = 32


def resolve_report(
    catalog: Mapping[str, MetricDefinition],
    quantities: Mapping[str, int],
    facts: Mapping[str, str],
    reporter: Reporter = Reporter.ROUTER,
    aliases: Mapping[str, str] = _NO_ALIASES,
    units: Mapping[str, str] = _NO_UNITS,
) -> ResolvedReport:
    """Split a report's codes into known quantities, known output facts and
    the codes that cannot be recorded as reported — quarantined with a
    reason, never refused, so they never block the known meters (hard rule
    6): a code the catalog does not know, a known code sent as the wrong kind
    (a quantity as a fact or the reverse), a known INPUT fact (it is declared
    at accept; reported after the call it could change what accept decided),
    a fact ``reporter`` may not assert (``MetricDefinition.asserted_by``),
    and a quantity ``reporter`` may not state (its adapter's
    ``measured_by``: a sum derived from others, the platform's own request
    count, or — from a provider — what only the router measures, which
    :func:`services.marketplace.reports.ingest_provider_report` refuses
    first).

    The known quantities are normalised together through the platform's
    metric catalog (:func:`~hyperdjango.metrics_catalog.normalise_usage`),
    each in the unit ``units`` names for it (the metric's reporting unit
    otherwise): exact canonical quantities, every sum they are a part of
    checked, and the members they imply derived.

    ``aliases`` are the operator's mappings of quantity codes into the
    catalog (code sent → catalog code, :func:`load_aliases`): a quantity sent
    under a mapped code is recorded as the catalog metric it means, as that
    metric's own code would be (``catalog`` holds the targets too), and
    remembered as sent; when the report also states that metric itself, or
    another mapped code of it, the mapped one is quarantined ``duplicate`` —
    one meter stated twice is neither statement's to choose.

    Refused by name (:class:`PolicyRefused`) only when the report itself is
    malformed: a code empty or too long to be a metric code, a value too long
    to store, a negative quantity or one past what a count holds, a code
    sent both as a quantity and as a fact, a unit named for a code the report
    does not state as a quantity, and known quantities the platform refuses
    (a unit of another dimension, a fraction of a counted unit, past the
    metric's bound, parts that do not add up to the total stated).
    """
    for code, unit in units.items():
        if code not in quantities:
            raise PolicyRefused(
                f"a unit is named for {code!r}, which the report does not state "
                "as a quantity"
            )
        if not 0 < len(unit) <= MAX_UNIT_CODE:
            raise PolicyRefused(f"a unit code is 1 to {MAX_UNIT_CODE} characters long")
    known_q: dict[str, int] = {}
    known_units: dict[str, str] = {}
    unmapped_q: dict[str, int] = {}
    unmapped_units: dict[str, str] = {}
    unmapped_f: dict[str, str] = {}
    reasons: dict[str, UnmappedReason] = {}
    reported_as: dict[str, str] = {}
    mapped: list[tuple[str, int]] = []
    for code, value in quantities.items():
        _check_code(code)
        if value < 0:
            raise PolicyRefused(f"metric {code} may not be negative")
        if value > QUANTITY_MAX:
            raise PolicyRefused(
                f"metric {code} is {value}; one report's quantity is at most "
                f"{QUANTITY_MAX}"
            )
        metric = catalog.get(code)
        if metric is None and code in aliases:
            # Decided after every code the report states directly.
            mapped.append((code, value))
            continue
        reason = _quantity_refusal(metric, reporter)
        if reason is None:
            known_q[code] = value
            if code in units:
                known_units[code] = units[code]
        else:
            unmapped_q[code] = value
            reasons[code] = reason
            if code in units:
                unmapped_units[code] = units[code]
    for code, value in sorted(mapped):
        target = aliases[code]
        reason = _quantity_refusal(catalog.get(target), reporter)
        if reason is None and (target in known_q or target in quantities):
            reason = UnmappedReason.DUPLICATE
        if reason is None:
            known_q[target] = value
            reported_as[target] = code
            if code in units:
                known_units[target] = units[code]
        else:
            unmapped_q[code] = value
            reasons[code] = reason
            if code in units:
                unmapped_units[code] = units[code]
    known_f: dict[str, str] = {}
    for code, value in facts.items():
        _check_code(code)
        if len(value) > MAX_FACT_VALUE:
            raise PolicyRefused(
                f"the value of fact {code} is longer than {MAX_FACT_VALUE} characters"
            )
        if code in quantities:
            raise PolicyRefused(f"{code} is reported both as a quantity and a fact")
        metric = catalog.get(code)
        reason = _fact_refusal(metric, reporter)
        if reason is None:
            known_f[code] = value
        else:
            unmapped_f[code] = value
            reasons[code] = reason
    try:
        usage = normalise_usage(
            known_q, units=known_units, reporter=_NORMALISED_AS[reporter]
        )
    except UnitError as exc:
        raise PolicyRefused(str(exc)) from None
    return ResolvedReport(
        {code: q for code, q in usage.quantities.items() if code not in usage.derived},
        {code: q for code, q in usage.quantities.items() if code in usage.derived},
        known_f,
        unmapped_q,
        unmapped_units,
        unmapped_f,
        reasons,
        reported_as,
    )


def canonical_usage(
    stated: Mapping[str, Decimal], *, requests: bool = True
) -> dict[str, Decimal]:
    """A usage record's stated canonical quantities with every quantity they
    imply: the platform's sums solved (``tokens_out`` from
    ``content_tokens_out`` and ``reasoning_tokens``, and back), and — for a
    request's usage — its one request (:data:`REQUESTS`, which the
    marketplace states itself). What the rater prices and the usage page
    counts. Refused (:class:`~hyperdjango.metrics_catalog.UsageRefused`) only
    for quantities no ingest would have stored."""
    report: dict[str, Decimal] = dict(stated)
    named: dict[str, str] = {code: metric_of(code).canonical_unit for code in stated}
    if requests:
        report[REQUESTS] = Decimal(1)
        named[REQUESTS] = metric_of(REQUESTS).canonical_unit
    return dict(normalise_usage(report, units=named).quantities)


async def canonical_quantities(
    stated: Mapping[str, Decimal], db: Database, *, requests: bool = True
) -> dict[str, Decimal]:
    """:func:`canonical_usage`, with the adapter of every stated code
    registered first (a quantity the operator defined in another process)."""
    unknown = {code for code in stated if METRICS.get(code) is None}
    if unknown:
        await load_metrics(unknown, db)
    return canonical_usage(stated, requests=requests)


def _quantity_refusal(
    metric: MetricDefinition | None, reporter: Reporter
) -> UnmappedReason | None:
    """Why a quantity cannot be recorded as reported, or None when it can."""
    if metric is None:
        return UnmappedReason.UNKNOWN
    if metric.kind is not MetricKind.QUANTITY:
        return UnmappedReason.WRONG_KIND
    if metric_adapter(metric).measured_by not in _MAY_MEASURE[reporter]:
        return UnmappedReason.NOT_REPORTER
    return None


def _fact_refusal(
    metric: MetricDefinition | None, reporter: Reporter
) -> UnmappedReason | None:
    """Why a fact cannot be recorded as reported, or None when it can."""
    if metric is None:
        return UnmappedReason.UNKNOWN
    if metric.kind is MetricKind.QUANTITY:
        return UnmappedReason.WRONG_KIND
    if metric.direction not in _REPORTABLE_FACT_DIRECTIONS:
        return UnmappedReason.INPUT_FACT
    if metric.asserted_by not in _MAY_ASSERT[reporter]:
        return UnmappedReason.NOT_REPORTER
    return None


def _check_code(code: str) -> None:
    if not code or len(code) > MAX_METRIC_CODE:
        raise PolicyRefused(f"a metric code is 1 to {MAX_METRIC_CODE} characters long")


async def check_declared(
    attributes: Mapping[str, str], db: Database | None = None
) -> None:
    """Refuse declared input facts the catalog does not allow: every code a
    known, matchable, non-quantity metric known at accept."""
    catalog = await load_metrics(set(attributes), db)
    for code, value in attributes.items():
        metric = catalog.get(code)
        if metric is None:
            raise PolicyRefused(f"{code!r} is not a metric in the catalog")
        if not metric.matchable or metric.kind is MetricKind.QUANTITY:
            raise PolicyRefused(f"{code} is not a fact a request may declare")
        if metric.direction not in _PHASE_DIRECTIONS[PredicatePhase.INPUT]:
            raise PolicyRefused(f"{code} is not known at accept")
        if len(value) > MAX_FACT_VALUE:
            raise PolicyRefused(
                f"the value of {code} is longer than {MAX_FACT_VALUE} characters"
            )


# ── Writing predicates ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PredicateSpec:
    """A predicate as its owner states it. Every field but ``code`` is a
    condition; the ones left at their defaults do not constrain."""

    code: str
    phase: PredicatePhase = PredicatePhase.INPUT
    listing_id: int | None = None
    model_id: int | None = None
    mode_id: int | None = None
    tier_id: int | None = None
    window_id: int | None = None
    tokens_in_from: int | None = None
    tokens_in_until: int | None = None
    attributes: Mapping[str, tuple[str, ...]] | None = None
    customer_allow: tuple[int, ...] = ()
    customer_deny: tuple[int, ...] = ()
    offer_require: tuple[str, ...] = ()
    offer_forbid: tuple[str, ...] = ()
    priority: int = 0
    description: str = ""


async def ensure_any_predicate(db: Database) -> Predicate:
    """The platform's ``any`` predicate, made the first time it is asked for.

    The upsert targets the per-owner key, whose NULLs collide, so the
    platform's (NULL-owner) ``any`` is one row however many writers race to
    ensure it."""
    await insert_new_rows(
        Predicate,
        [Predicate(code=ANY, phase=PredicatePhase.EITHER, description="Every sale")],
        conflict=_OWNER_CODE,
        db=db,
    )
    found = (
        await Predicate.objects.using(db)
        .filter(owner_provider_id__isnull=True, code=ANY)
        .first()
    )
    if found is None:
        raise PolicyRefused("the any predicate could not be written or read back")
    return found


async def create_predicate(
    spec: PredicateSpec,
    *,
    owner_provider_id: int | None,
    window_owner_id: int | None,
    db: Database,
) -> Predicate:
    """Store ``spec`` for ``owner_provider_id`` (``None`` = the platform).

    Refused by name: an attribute that is not a matchable fact of the metric
    catalog or is not known in the predicate's phase, a window that is not
    the owner's (``window_owner_id`` is the provider the window must belong
    to), an empty or inverted token range, a customer id that cannot be a
    row id (ids are never looked up: which organizations exist is not the
    publisher's to learn) — before anything is written; and a code this owner already
    uses, by the per-owner key itself (the insert skips a taken key, so two
    concurrent creations of one code have one winner). A code is the owner's
    own: another provider's codes are neither refused nor disclosed.
    """
    if not spec.code or spec.code == ANY or len(spec.code) > 100:
        raise PolicyRefused("a predicate code is 1 to 100 characters and not 'any'")
    attributes = {
        code: list(values) for code, values in (spec.attributes or {}).items()
    }
    catalog = await load_metrics(set(attributes), db)
    allowed = _PHASE_DIRECTIONS[spec.phase]
    for code, values in attributes.items():
        metric = catalog.get(code)
        if metric is None:
            raise PolicyRefused(f"{code!r} is not a metric in the catalog")
        if not metric.matchable or metric.kind is MetricKind.QUANTITY:
            raise PolicyRefused(f"{code} is not a fact a predicate may match on")
        if metric.direction not in allowed:
            raise PolicyRefused(
                f"{code} is a {metric.direction.value} fact; a {spec.phase.value} "
                "predicate cannot match on it"
            )
        if not values or any(len(v) > MAX_FACT_VALUE for v in values):
            raise PolicyRefused(f"{code} needs one or more values to match")
        if len(values) > MAX_FACT_VALUES:
            raise PolicyRefused(
                f"{code} matches at most {MAX_FACT_VALUES} values, not {len(values)}"
            )
    for bound in (spec.tokens_in_from, spec.tokens_in_until):
        if bound is not None and not 0 <= bound <= QUANTITY_MAX:
            raise PolicyRefused(
                f"a token bound is between 0 and {QUANTITY_MAX}, not {bound}"
            )
    if (
        spec.tokens_in_from is not None
        and spec.tokens_in_until is not None
        and spec.tokens_in_until <= spec.tokens_in_from
    ):
        raise PolicyRefused("tokens_in_until must be above tokens_in_from")
    if spec.window_id is not None:
        from_window = await _window_owner(spec.window_id, db)
        if from_window != window_owner_id:
            raise PolicyRefused(f"window {spec.window_id} is not one of this owner's")
    # A customer list is ids, never looked up: an id no organization has
    # matches no request, and the answer is the same whichever ids exist — a
    # publisher writing a list learns nothing of which organizations do (a
    # publish that succeeded only for existing ids would be that oracle). Only
    # an id that cannot be a row id is refused, without naming it.
    customers = sorted({*spec.customer_allow, *spec.customer_deny})
    if len(customers) > MAX_CUSTOMERS or any(
        not 0 < org_id <= _ORG_ID_MAX for org_id in customers
    ):
        raise PolicyRefused(
            f"a customer list is at most {MAX_CUSTOMERS} organization ids, "
            "each a row id"
        )
    offer_codes = sorted({*spec.offer_require, *spec.offer_forbid})
    if len(offer_codes) > MAX_OFFER_CODES:
        raise PolicyRefused(
            f"a predicate names at most {MAX_OFFER_CODES} offer attribute codes"
        )
    if set(spec.offer_require) & set(spec.offer_forbid):
        raise PolicyRefused("an offer attribute is both required and forbidden")
    if offer_codes:
        registry = await registry_covering(offer_codes, db)
        unknown = registry.missing(offer_codes)
        if unknown:
            raise PolicyRefused(
                "not attribute codes of the registry: " + ", ".join(unknown)
            )
    row = Predicate(
        code=spec.code,
        phase=spec.phase,
        owner_provider_id=owner_provider_id,
        listing_id=spec.listing_id,
        model_id=spec.model_id,
        mode_id=spec.mode_id,
        tier_id=spec.tier_id,
        window_id=spec.window_id,
        tokens_in_from=spec.tokens_in_from,
        tokens_in_until=spec.tokens_in_until,
        attributes=attributes,
        customer_allow=sorted(set(spec.customer_allow)),
        customer_deny=sorted(set(spec.customer_deny)),
        offer_require=sorted(set(spec.offer_require)),
        offer_forbid=sorted(set(spec.offer_forbid)),
        priority=spec.priority,
        description=spec.description,
    )
    written = await insert_new_rows(Predicate, [row], conflict=_OWNER_CODE, db=db)
    if not written:
        raise PolicyRefused(f"this owner already has a predicate {spec.code!r}")
    return written[0]


# ── Mapping a quarantined code into the catalog ──────────────────────────────


class MappingRefused(ValueError):
    """A mapping of a quarantined code that cannot be made as stated."""


class MappingTaken(ValueError):
    """A code already mapped: a mapping is made once and never changed (the
    requests it re-rated were re-rated to what it said)."""


register_exception_status(MappingRefused, 400, safe_detail=True)
register_exception_status(MappingTaken, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class NewMetric:
    """A quarantined code added to the catalog as a quantity metric of its
    own: when it is known (``input``, ``output`` or ``either``), the
    registered unit reports state it in (its dimension is what the metric
    counts: ``tokens`` → tokens, ``ms`` → duration), and whether it is
    billable. It becomes a platform metric adapter measured by the provider
    (:func:`metric_adapter`)."""

    direction: MetricDirection
    unit: str
    billable: bool = True
    description: str = ""


async def map_metric(
    code: str,
    *,
    metric_code: str | None,
    define: NewMetric | None,
    by: int | None,
    note: str,
    enqueue_remap: Callable[[int], Awaitable[None]],
    db: Database,
) -> MetricMapping:
    """Map the quarantined quantity code ``code`` into the metric catalog —
    the operator's verb (platform permission ``metric.map``) — and enqueue the
    re-rating of every request whose usage carried it (``enqueue_remap``, in
    the same transaction: the mapping commits with its re-rating coming, or
    neither does).

    Exactly one of: ``metric_code`` — an existing catalog QUANTITY the code
    means (another reporter's name for it: ``thinking_tokens`` for
    ``reasoning_tokens``); or ``define`` — the code added to the catalog as a
    quantity of its own. From the commit on, a report's quantity under the
    code is recorded as the metric (:func:`resolve_report`).

    Refused (:class:`MappingRefused`, 400) with nothing written: a code the
    catalog already knows (only a code quarantined as ``unknown`` is
    mapped), a code never quarantined as a quantity, a target that is not a
    catalog quantity, a target derived from others or measured by the
    platform (never stated by a report), internal processing either way (the
    router's own count is never taken from a report), a definition's unit
    that is not registered (or measures another dimension than the
    platform's metric of that code), both or neither of ``metric_code`` and
    ``define``. A code mapped already is :class:`MappingTaken` (409) — a
    mapping is never changed, however many callers race to make one.

    Which requests move is the re-rating's
    (:func:`services.marketplace.reports.remap_requests`): a request's FROZEN
    card either sells the metric — it is re-rated, a reversal bundle — or it
    does not, and the mapping is recorded for it with nothing changed.
    """
    _check_code(code)
    if (metric_code is None) == (define is None):
        raise MappingRefused(
            "a mapping names the catalog metric the code means, or defines the "
            "code as a metric of its own — one of the two"
        )
    if await load_metrics({code}, db):
        raise MappingRefused(
            f"{code} is already a metric of the catalog; only a code the catalog "
            "does not know is mapped"
        )
    held = (
        await UnmappedMetric.objects.using(db)
        .filter(
            metric_code=code,
            reason=UnmappedReason.UNKNOWN,
            quantity__isnull=False,
        )
        .first()
    )
    if held is None:
        raise MappingRefused(
            f"{code} has never been quarantined as a quantity; there is nothing to map"
        )
    if metric_code is not None:
        target = (await load_metrics({metric_code}, db)).get(metric_code)
        if target is None or target.kind is not MetricKind.QUANTITY:
            raise MappingRefused(
                f"{metric_code!r} is not a quantity metric of the catalog"
            )
        if target.direction is MetricDirection.INTERNAL:
            raise MappingRefused(
                f"{metric_code} is the router's internal count, never taken from "
                "a report"
            )
        measured_by = metric_adapter(target).measured_by
        if measured_by in (MeasuredBy.DERIVED, MeasuredBy.PLATFORM):
            raise MappingRefused(
                f"{metric_code} is {measured_by.value}, never taken from a report"
            )
    if define is not None:
        if define.direction is MetricDirection.INTERNAL:
            raise MappingRefused("a code taken from reports is not internal processing")
        if len(define.description) > 300:
            raise MappingRefused("a defined metric's description is at most 300")
        try:
            unit = unit_of(define.unit)
        except UnitError as exc:
            raise MappingRefused(f"a defined metric's unit: {exc}") from None
        known = METRICS.get(code)
        if known is not None and known.dimension != unit.dimension:
            raise MappingRefused(
                f"{code} is a metric of the platform's catalog, counting "
                f"{known.dimension}; {define.unit!r} measures {unit.dimension}"
            )
    if len(note) > 500:
        raise MappingRefused("a mapping's note is at most 500 characters")
    async with db.transaction():
        written = await insert_new_rows(
            MetricMapping,
            [
                MetricMapping(
                    code=code,
                    metric_code=code if metric_code is None else metric_code,
                    defined=define is not None,
                    mapped_by=by,
                    note=note,
                )
            ],
            conflict=("code",),
            db=db,
        )
        if not written:
            raise MappingTaken(f"{code} is mapped already; a mapping never changes")
        mapping = written[0]
        definition: MetricDefinition | None = None
        if define is not None:
            definition = MetricDefinition(
                code=code,
                direction=define.direction,
                kind=MetricKind.QUANTITY,
                unit=define.unit,
                billable=define.billable,
                matchable=False,
                asserted_by=MetricAssertor.EITHER,
                description=define.description,
            )
            await definition.save(db=db)
        kind = MappingKind.DEFINED if define is not None else MappingKind.ALIAS
        METRIC_MAPPINGS.inc_tuple((kind.value,))
        await enqueue_remap(mapping.id)
    if definition is not None:
        # Committed: the metric is the platform's from now on in this process
        # (every other process registers it the first time it reads the row).
        metric_adapter(definition)
    logger.info(
        "marketplace: quarantined code {code} mapped to {metric} by {by}; its "
        "requests are re-rated on their frozen cards",
        code=code,
        metric=mapping.metric_code,
        by=by,
    )
    return mapping


async def _window_owner(window_id: int, db: Database) -> int | None:
    """The provider that owns window ``window_id``; ``None`` when there is none."""
    window = await PricingWindow.objects.using(db).filter(id=window_id).first()
    return None if window is None else window.provider_id


# The matcher runs once per override per quote line and per rating, from every
# request thread, on predicates every thread shares (built once, pinned by the
# offer-card cache). Its classes live for the process: pinned with their MRO
# and descriptors (hyperdjango.immortal rule 5), and the phase enum a match
# reads first.
pin_class(CompiledPredicate)
pin_class(RequestFacts)
pin_class(PredicatePhase)
