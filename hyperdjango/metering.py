"""
Multi-dimensional usage metering and accounting engine.

Track any usage across any number of dimensions: a single API call can record
requests, bytes transferred, tokens consumed, and duration — all as one event.
Aggregates incrementally into time buckets for efficient querying and reporting.

Billing providers are optional downstream hook consumers, NOT integrated.

Usage:
    from hyperdjango.metering import MeterEngine, DimensionSpec, set_meter_engine

    engine = MeterEngine(db)
    await engine.ensure_tables()
    set_meter_engine(engine)

    # Define a meter with multiple dimensions
    await engine.define_meter("llm_usage", [
        DimensionSpec("requests", "counter", "requests", "sum"),
        DimensionSpec("tokens_in", "counter", "tokens", "sum"),
        DimensionSpec("tokens_out", "counter", "tokens", "sum"),
        DimensionSpec("duration_ms", "gauge", "ms", "avg"),
    ])

    # Record a multi-dimensional event
    await engine.record("llm_usage", "acme_corp", {
        "requests": 1,
        "tokens_in": 1_000_000,
        "tokens_out": 2_000_000,
        "duration_ms": 4500,
    })

    # Query aggregated usage
    report = await engine.query_multi("llm_usage", "acme_corp",
        ["requests", "tokens_in"], period="monthly", start=start, end=end)
"""

import asyncio
import inspect
import math
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar

from hyperdjango._hyperdjango_native import _time_utc_datetime as _utc_now
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.civil import TruncUnit, add_months, utc_instant, utc_truncate
from hyperdjango.conf import METERING_BUCKETS, get_setting
from hyperdjango.constraints import Check
from hyperdjango.enums import Enum
from hyperdjango.exceptions import HTTPException
from hyperdjango.expressions import Q
from hyperdjango.extensions import require_sync_callable
from hyperdjango.generations import (
    AuthGeneration,
    raise_named_generation,
    read_named_generation,
)
from hyperdjango.hierarchy import HIERARCHY_MAX_DEPTH, AcyclicParent
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.keybuilder import injective_join
from hyperdjango.ledger import SHARD_ROWS_MAX, BufferedLedger, LedgerEntry, LedgerShard
from hyperdjango.limits import max_limit
from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import (
    IdentityEstablisher,
    MiddlewareOrder,
    TenantEstablisher,
)
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as ModelField
from hyperdjango.models import Index, Model
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.periodic import PeriodicPass
from hyperdjango.ratelimit_client import (
    QuotaPolicy,
    ServiceLimit,
    refusal_headers,
)
from hyperdjango.response import Response
from hyperdjango.signals import Signal, log_robust_responses
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKind, TenantRef, get_tenant, request_org_id
from hyperdjango.threadstate import thread_slot
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.validation.core.validator import refuse_number

# The native UTC clock: the same aware datetime, without libc's process-global
# calendar mutex. A metered API records an event on every billable request.
from hyperdjango.write_authority import WriteAuthority, authority_objects

if TYPE_CHECKING:
    # billing imports this module; the period-close hook only names its type.
    from hyperdjango.billing import PeriodClose

# One logging authority for the whole platform — see
# hyperdjango.logging. The stdlib bridge makes a getLogger() call work
# too, but going direct keeps one convention in the file.
_logger = logger

# ── Enums ─────────────────────────────────────────────────────────────────


class DimensionType(Enum):
    COUNTER = "counter"  # monotonically increasing, summed (requests, bytes)
    GAUGE = "gauge"  # point-in-time value (storage size, active seats)
    DISTRIBUTION = "distribution"  # for percentile analysis (latency, response time)


class AggregationFunc(Enum):
    SUM = "sum"
    COUNT = "count"
    LAST = "last"
    MAX = "max"
    MIN = "min"
    AVG = "avg"


class BucketSize(Enum):
    HOURLY = "hourly"
    DAILY = "daily"
    MONTHLY = "monthly"


class QuotaAction(Enum):
    WARN = "warn"
    REJECT = "reject"
    THROTTLE = "throttle"


class QuotaSource(Enum):
    """Who set a quota row, and so who may rewrite it.

    A plan binding projects its caps onto an organization's account
    (``orgs.plans.set_plan``) and rewrites them on every later binding; an
    application sets a cap directly (``MeterEngine.set_quota``) to hold
    whatever the plan says. The two share one row per (account, dimension,
    period), so the row says whose it is: a plan projection rewrites and bounds
    only rows it owns, and an application's row wins until the application
    changes it.
    """

    APP = "app"
    """Set by the application; no plan binding rewrites or bounds it."""

    PLAN = "plan"
    """Projected from a plan; the next binding rewrites it. Also what a row
    written before the owner was recorded is: every binding until then
    rewrote it, and it keeps that behaviour until an application sets it."""


class AccountType(Enum):
    USER = "user"
    ORG = "org"
    TEAM = "team"
    SERVICE = "service"


# ── Account identifiers ───────────────────────────────────────────────────

# The only place account id strings are built. They live in the core metering
# module, not in the organizations package, because the request resolver below
# is core and must not import an opt-in package: keeping the builders here is
# what lets `hyperdjango.orgs.metering` re-export them instead of restating the
# formats, so there is exactly one definition and no import cycle in either
# direction (orgs → metering only).
#
# An account id is a length-prefixed join (``hyperdjango.keybuilder``) of
# literal keys and ids, so it parses unambiguously back into the identity that
# produced it — see ``hyperdjango.orgs.metering.parse_account``, which decodes
# with the same authority.
#
# It is built with injective_join rather than an f-string because this string
# is the primary key of a shared table and the parent link a quota walk
# follows. Every component is an integer id today, so a hand-rolled join would
# be injective by luck; the day a component becomes a slug, a tenant name or an
# external reference, a hand-rolled one collides silently and the blast radius
# is billing. Ids are database primary keys — never slugs or names, which
# change.


def org_account(org_id: int) -> str:
    """The account id an organization's usage and quotas hang from."""
    return injective_join(("org", str(org_id)))


def member_account(user_id: int, org_id: int) -> str:
    """The account id one user's usage inside one organization records against.

    Its parent is :func:`org_account` for the same organization, so member
    usage rolls up and an organization quota binds it.
    """
    return injective_join(("user", str(user_id), "org", str(org_id)))


def user_account(user_id: int) -> str:
    """The account id a user with no organization records against."""
    return injective_join(("user", str(user_id)))


# ── Values ────────────────────────────────────────────────────────────────
#
# A dimension value is a quantity, and the quantities of counters are what a
# bill is computed from. So the columns that hold them are NUMERIC, not float8:
# a float8 total of a million 0.1s is not 100000, and the bill that reads it
# was computed through Decimal(str(float)) from a number that had already
# drifted. A value may be given as an int, a float or a Decimal; it is stored
# exactly as written (a float by its shortest round-trip spelling, which is
# the number the caller wrote), and every sum the database keeps is exact.
#
# What a value may be is declared once, here, and checked twice: by
# ``refuse_number`` in the validation engine when it is recorded — so a bad
# value is refused by name at the call, before it reaches a buffer — and by the
# CHECK constraints on the event and aggregate models, so no writer, the
# engine's or anyone else's, can store one.

MeterValue = int | float | Decimal

# The largest magnitude one recorded value may have. Far above any real
# quantity (10^20 tokens, bytes or requests), and it is what keeps a single
# value from making an aggregate's sum meaningless.
METER_VALUE_LIMIT = 10**20
# Decimal places a Decimal value may carry: the charge ledger's own scale, so
# nothing recorded is finer than what a charge can state.
METER_VALUE_MAX_PLACES = 18
# The magnitude an aggregate's sum may reach: 10^18 events of the largest
# value. A CHECK bound rather than a type bound — NUMERIC is unbounded — so it
# exists to refuse NaN and the infinities, which compare above every number.
METER_AGGREGATE_LIMIT = 10**38


class MeterValueError(ValueError):
    """A dimension value refused at record time, naming the meter, the
    dimension, the value and why."""


class MeterInactiveError(ValueError):
    """A record against a deactivated meter or account, refused by name.

    ``subject`` is ``"meter"`` or ``"account"``; ``name`` is the meter name or
    the account id that is deactivated.
    """

    def __init__(self, subject: str, name: str) -> None:
        self.subject = subject
        self.name = name
        super().__init__(
            f"{subject} {name!r} is deactivated and records no usage; "
            f"reactivate it to record against it again"
        )


@dataclass(frozen=True, slots=True)
class _StoredDimension:
    """A dimension row as :meth:`MeterEngine.add_dimensions` reads it back."""

    id: int
    name: str
    unit: str
    default_agg: str


class DimensionConflictError(ValueError):
    """A dimension :meth:`MeterEngine.add_dimensions` was asked to add under a
    name the meter already defines with another type. A dimension's type
    decides which values it takes and whether a correction may touch it, so
    adding never changes one; a redefinition is :meth:`MeterEngine.define_meter`'s."""


class MeterCorrectionError(ValueError):
    """A correction :meth:`MeterEngine.correct` refuses, naming why. Nothing
    of a refused correction is written."""


class CorrectionOnMeasureError(MeterCorrectionError):
    """A correction of a gauge or distribution dimension.

    A counter's total is a sum of quantities, and a signed delta to it means
    "this much of what was counted did not happen" (or did). A gauge is a
    reading and a distribution a sample set: the sum of their values is not a
    quantity anyone is billed for, and subtracting from it answers no
    question. A wrong reading is fixed by recording the right one.
    """


class CorrectionBelowZeroError(MeterCorrectionError):
    """A correction that would take a counter below zero: an event's own
    corrected value, or a bucket's corrected total. Counters count things
    that happened; fewer than none did not."""


class CorrectionTargetError(MeterCorrectionError):
    """A correction whose target is not there to correct: no event recorded
    under the key, or a window that is not one whole bucket."""


class CorrectionKeyConflictError(MeterCorrectionError):
    """An idempotency key already naming a DIFFERENT correction. A replay of
    the same correction is not an error (it is a no-op); a key reused for
    another target, other deltas or another reason is refused, because
    answering it with the first correction would silently drop the second."""


def _finite_check(name: str, column: str, limit: int) -> Check:
    """A CHECK that ``column`` is a finite number of magnitude below ``limit``.

    NUMERIC admits ``NaN`` and the infinities; each compares above every
    number (``-Infinity`` below), so a two-sided bound refuses all three and
    admits every real value. A NULL passes, as a CHECK always lets it.
    """
    return Check(name, Q(**{f"{column}__gt": -limit}) & Q(**{f"{column}__lt": limit}))


def _tenant_pair(name: str) -> Check:
    """A tenant is a kind AND an id or neither (``TenantColumns``): an
    organization's id and a plain tenant's are different id spaces."""
    return Check(
        name,
        Q(tenant_kind__isnull=True, tenant_id__isnull=True)
        | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
    )


class WindowNotSettledError(ValueError):
    """A read that must see every event of a window, asked too early.

    Events recorded in this process are flushed before the read, but another
    process's buffer cannot be: it is written on that process's own flush
    interval. A window whose end is closer to now than one flush interval plus
    the settle grace may still have usage in flight somewhere, and a bill read
    from it would be short.
    """


# ── Signals ───────────────────────────────────────────────────────────────

meter_event_recorded = Signal(name="meter_event_recorded")
meter_correction_recorded = Signal(name="meter_correction_recorded")
quota_exceeded = Signal(name="quota_exceeded")

# ── Dataclasses ───────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class DimensionSpec:
    """Defines a dimension on a meter."""

    name: str
    dimension_type: str  # "counter" | "gauge" | "distribution"
    unit: str  # "bytes" | "ms" | "requests" | "tokens" | "seats"
    default_agg: str  # "sum" | "count" | "last" | "max" | "min" | "avg"


@dataclass(slots=True, frozen=True)
class AggregateResult:
    """Aggregated value for a single dimension over a time period.

    ``value_sum`` and its siblings are floats for display, dashboards and
    quota arithmetic. ``exact_sum`` is the same total as the database holds it,
    exactly: it is the number a bill is computed from.
    """

    dimension_name: str
    unit: str
    value_sum: float
    value_count: int
    value_min: float | None
    value_max: float | None
    value_last: float | None
    exact_sum: Decimal

    @property
    def value_avg(self) -> float:
        return self.value_sum / self.value_count if self.value_count > 0 else 0.0


@dataclass(slots=True, frozen=True)
class AccountLineage:
    """Where one account sits in the account hierarchy.

    ``ancestors`` nearest first, not including the account; ``descendants``
    every account below it, in account-id order. Both stop at a cycle and at
    the hierarchy depth bound, as every subtree read does. ``root`` is the top
    of the account's tree: the one name every account in the tree shares.
    """

    account_id: str
    ancestors: tuple[str, ...]
    descendants: tuple[str, ...]

    @property
    def root(self) -> str:
        return self.ancestors[-1] if self.ancestors else self.account_id


@dataclass(slots=True, frozen=True)
class UsageReport:
    """Multi-dimensional usage report for an account over a period."""

    meter_name: str
    account_id: str
    period: str
    start: datetime
    end: datetime
    dimensions: dict[str, AggregateResult]


@dataclass(slots=True, frozen=True)
class QuotaDecision:
    """Result of a quota check."""

    allowed: bool
    remaining: float
    limit_value: float
    action: str
    dimension_name: str


@dataclass(slots=True, frozen=True)
class MeterHookContext:
    """Context passed to hooks on every recorded event.

    ``timestamp`` is when the event happened — the instant it was recorded,
    which is also the instant stored on its row and the one that decides its
    buckets — not when a batch carrying it was written.
    """

    meter_name: str
    account_id: str
    event_id: int
    dimensions: dict[str, MeterValue]
    #: The tenant the event was recorded in (None: none) — its kind with its
    #: id, since an organization's id and a plain tenant's are different id
    #: spaces.
    tenant: TenantRef | None
    timestamp: datetime


@dataclass(slots=True, frozen=True)
class CorrectsEvent:
    """A correction's target: the event recorded under ``idempotency_key``
    for the correction's account on its meter.

    The correction lands exactly where the event did — the hourly, daily and
    monthly buckets of the event's own timestamp — and no dimension of the
    event may be corrected below zero: its recorded value plus every
    correction of it stays at or above zero.
    """

    idempotency_key: str


@dataclass(slots=True, frozen=True)
class CorrectsWindow:
    """A correction's target: one whole bucket of an account's usage.

    ``period`` is the bucket size and ``start`` must be the start of one such
    bucket (UTC boundary, timezone-aware). The correction is a statement about
    that window as a whole, so it lands in that bucket and every coarser one
    containing it, and in none of the finer buckets inside it — spreading it
    over the hours would be inventing when it happened. A reader at the
    window's grain or coarser sees it; a close at a finer grain over a window
    containing it is refused (``hyperdjango.billing``) rather than billed
    without it.
    """

    period: BucketSize
    start: datetime


CorrectionTarget = CorrectsEvent | CorrectsWindow


@dataclass(slots=True, frozen=True)
class MeterCorrectionOutcome:
    """What :meth:`MeterEngine.correct` did.

    ``applied`` is False on an idempotent replay: the key named this very
    correction already, and nothing was written. ``deltas`` are exact, by
    dimension name. ``grain``/``applies_at`` name the buckets it landed in
    (``applies_at``'s bucket of ``grain`` and every coarser size).
    """

    correction_id: int
    applied: bool
    meter_name: str
    account_id: str
    target: CorrectionTarget
    deltas: dict[str, Decimal]
    reason: str
    grain: BucketSize
    applies_at: datetime
    corrects_event_id: int | None


@dataclass(slots=True, frozen=True)
class PeriodExport:
    """One account's usage for a window, every dimension of one meter —
    provider-agnostic, for a caller that reports or syncs usage itself.
    Returned by :meth:`MeterEngine.export_period`, which closes nothing: the
    period close is :func:`hyperdjango.billing.close_period`."""

    meter_name: str
    account_id: str
    period_start: datetime
    period_end: datetime
    dimensions: dict[str, AggregateResult]


# ── Model Classes ─────────────────────────────────────────────────────────
#
# These nine classes are the ONLY description of the metering schema. There is
# no second copy in literal SQL: `hyper setup` reads the models, and
# `MeterEngine.ensure_tables()` below builds the same tables from the same
# models, so an application gets one schema whichever way it provisions.


class _MeteredRow(TimestampMixin, Model):
    """``TimestampMixin`` whose stamps survive the engine's batched raw writes.

    The metering engine writes these tables with multi-row
    ``INSERT ... SELECT ... FROM unnest(...)`` statements rather than through
    ``save()`` — that is the whole point of the write-behind buffer: one round
    trip per flush instead of one per request. A statement that never names
    ``created_at``/``updated_at`` cannot stamp them, so the columns carry a
    database-side default and PostgreSQL stamps the row instead of leaving the
    pair of NULLs that makes "when was this written" unanswerable.
    """

    class Meta:
        abstract = True

    created_at: datetime = ModelField(default="now()")
    updated_at: datetime = ModelField(default="now()")


class Meter(_MeteredRow):
    class Meta:
        table = "hyper_meters"
        # Whether a meter records is the engine's to change: the change has to
        # raise the metering generation in the same transaction, or every
        # process keeps recording against the meter from its cached state.
        write_authority = WriteAuthority(
            services=("hyperdjango.metering.MeterEngine",),
            columns=frozenset({"is_active"}),
            verbs=(("is_active", "MeterEngine.set_meter_active"),),
        )

    id: int = ModelField(primary_key=True, auto=True)
    name: str = ModelField(unique=True)
    description: str = ModelField(default="")
    # Set through MeterEngine.set_meter_active. A deactivated meter keeps its
    # history and answers every read; record and record_buffered refuse it.
    is_active: bool = ModelField(default=True, editable=False)
    # The earliest instant this meter's raw events are still held from.
    # ``cleanup`` moves it forward when it deletes events; ``reaggregate``
    # refuses a range starting before it, because rebuilding aggregates from
    # events that are gone deletes billed usage and puts nothing back.
    events_retained_from: datetime | None = ModelField(default=None)


class MeterDimension(_MeteredRow):
    class Meta:
        table = "hyper_meter_dimensions"
        # Defined through MeterEngine.define_meter.
        write_authority = "hyperdjango.metering.MeterEngine"
        unique_together = [("meter_id", "name")]

    id: int = ModelField(primary_key=True, auto=True)
    # A dimension belongs to its meter and means nothing without it, so the
    # cascade is the shape of the data, not a convenience: dropping a meter
    # must not leave dimensions pointing at a row that is gone.
    meter_id: int = ModelField(foreign_key=Meter, on_delete="CASCADE")
    name: str = ModelField()
    dimension_type: DimensionType = ModelField(default=DimensionType.COUNTER)
    unit: str = ModelField(default="events")
    default_agg: AggregationFunc = ModelField(default=AggregationFunc.SUM)
    sort_order: int = ModelField(default=0)


class MeterEvent(_MeteredRow):
    """One billable occurrence. Append-only, one row per metered request.

    The primary key is BIGSERIAL: this is the highest-volume table the platform
    writes, and a 32-bit sequence on it is a deployment that stops recording
    usage after two billion events.
    """

    class Meta:
        table = "hyper_meter_events"
        # What ``ON CONFLICT (meter_id, account_id, idempotency_key) DO
        # NOTHING`` infers, and what makes recording idempotent: a key names
        # one event of one account on one meter. Scoped rather than global so
        # a key another account happens to use cannot silently drop this
        # account's event.
        unique_together = [("meter_id", "account_id", "idempotency_key")]
        indexes = [
            Index(fields=("account_id", "-timestamp"), name="idx_me_acct_ts"),
            Index(fields=("meter_id", "-timestamp"), name="idx_me_meter_ts"),
            Index(
                fields=("tenant_kind", "tenant_id"),
                where="tenant_id IS NOT NULL",
                name="idx_me_tenant",
            ),
        ]
        constraints = [_tenant_pair("hyper_me_tenant_pair")]

    id: int = ModelField(primary_key=True, auto=True, big=True)
    meter_id: int = ModelField(foreign_key=Meter, on_delete="CASCADE")
    account_id: str = ModelField()
    # The tenant the event was recorded in: the active one, or the
    # ``tenant=`` a caller named. Its kind beside its id, NULL together.
    tenant_kind: TenantKind | None = ModelField(default=None)
    tenant_id: int | None = ModelField(default=None)
    # Every event has one: the caller's, or one the engine's ledger assigned
    # when the event was recorded. It is what lets a flush that failed after
    # its COMMIT be retried without counting the usage twice.
    idempotency_key: str = ModelField()
    # When the event happened — the instant it was recorded, written by the
    # engine, never the instant a batch carrying it reached the database. It
    # is the one input to every bucket the event is aggregated into, so a
    # rebuild from events reproduces exactly the aggregates that were billed.
    timestamp: datetime = ModelField(default="now()")


class MeterEventValue(_MeteredRow):
    """One dimension's value on one event — several rows per event."""

    class Meta:
        table = "hyper_meter_event_values"
        indexes = [
            Index(fields=("event_id",), name="idx_mev_event"),
            Index(fields=("dimension_id", "value"), name="idx_mev_dim"),
        ]
        constraints = [
            _finite_check("hyper_mev_value_finite", "value", METER_VALUE_LIMIT),
            Check("hyper_mev_counter_nonneg", Q(counter=False) | Q(value__gte=0)),
        ]

    id: int = ModelField(primary_key=True, auto=True, big=True)
    # BIGINT, derived from the parent's BIGSERIAL key: an FK narrower than the
    # column it points at cannot hold every parent id.
    event_id: int = ModelField(foreign_key=MeterEvent, on_delete="CASCADE")
    dimension_id: int = ModelField(foreign_key=MeterDimension, on_delete="CASCADE")
    value: Decimal = ModelField()
    # Whether the dimension is a counter, carried on the row so the database
    # can hold a counter's value non-negative: a CHECK sees only its own row.
    counter: bool = ModelField()


class MeterAggregate(_MeteredRow):
    """A running total for one (meter, dimension, account, bucket)."""

    class Meta:
        table = "hyper_meter_aggregates"
        # Derived by the engine's flush; never edited.
        write_authority = "hyperdjango.metering.MeterEngine"
        unique_together = [
            ("meter_id", "dimension_id", "account_id", "bucket_size", "bucket_start")
        ]
        indexes = [
            Index(
                fields=("account_id", "bucket_size", "-bucket_start"),
                name="idx_ma_acct",
            ),
            Index(
                fields=("meter_id", "bucket_size", "-bucket_start"),
                name="idx_ma_meter",
            ),
            Index(
                fields=("tenant_kind", "tenant_id"),
                where="tenant_id IS NOT NULL",
                name="idx_ma_tenant",
            ),
        ]
        constraints = [
            _finite_check("hyper_ma_sum_finite", "value_sum", METER_AGGREGATE_LIMIT),
            _finite_check("hyper_ma_min_finite", "value_min", METER_VALUE_LIMIT),
            _finite_check("hyper_ma_max_finite", "value_max", METER_VALUE_LIMIT),
            _finite_check("hyper_ma_last_finite", "value_last", METER_VALUE_LIMIT),
            Check(
                "hyper_ma_counter_nonneg",
                Q(counter=False) | (Q(value_sum__gte=0) & Q(value_min__gte=0)),
            ),
            _tenant_pair("hyper_ma_tenant_pair"),
        ]

    id: int = ModelField(primary_key=True, auto=True, big=True)
    meter_id: int = ModelField(foreign_key=Meter, on_delete="CASCADE")
    dimension_id: int = ModelField(foreign_key=MeterDimension, on_delete="CASCADE")
    account_id: str = ModelField()
    bucket_size: BucketSize = ModelField()
    # NOT NULL and no default: it is part of the conflict target, and SQL
    # treats NULLs as distinct, so a NULL bucket would never match an existing
    # row and every increment would insert a new one instead of adding to it.
    # Always a UTC boundary (``date_trunc(unit, ts, 'UTC')``), whatever the
    # session TimeZone of the connection that wrote it.
    bucket_start: datetime = ModelField()
    value_sum: Decimal = ModelField(default=Decimal(0))
    # BIGINT: a bucket's count is the number of events that landed in it, so it
    # outgrows a 32-bit column before the event table's own key does.
    value_count: int = ModelField(default=0, db_type="BIGINT")
    value_min: Decimal | None = ModelField(default=None)
    value_max: Decimal | None = ModelField(default=None)
    value_last: Decimal | None = ModelField(default=None)
    # The latest event's tenant (like value_last), kind beside id.
    tenant_kind: TenantKind | None = ModelField(default=None)
    tenant_id: int | None = ModelField(default=None)
    # The dimension is a counter: its sum and minimum are held non-negative.
    counter: bool = ModelField(default=False)


class MeterAccount(_MeteredRow):
    class Meta:
        table = "hyper_meter_accounts"
        # Opened and closed by the engine.
        # (An installed organization layer adds itself as a writer:
        # hyperdjango.write_authority.extend_write_authority.)
        write_authority = "hyperdjango.metering.MeterEngine"
        # An account names its parent by account id. The table refuses a
        # parent loop from any writer: a loop would count a subtree's usage
        # once per trip around it, and bill it that many times over.
        acyclic_parent = AcyclicParent("parent_account_id", key="account_id")
        indexes = [
            Index(
                fields=("parent_account_id",),
                where="parent_account_id IS NOT NULL",
                name="idx_mac_parent",
            ),
            Index(fields=("account_type",), name="idx_mac_type"),
            Index(fields=("tier",), name="idx_mac_tier"),
        ]

    id: int = ModelField(primary_key=True, auto=True)
    # Unique: an account id names exactly one account, which is what makes
    # provisioning an insert-or-update rather than a read-then-insert race.
    account_id: str = ModelField(unique=True)
    display_name: str = ModelField(default="")
    # The default is a member of the enum this column holds. The empty string
    # the literal DDL defaulted to is not one, so a row inserted without an
    # account type could not be loaded back through the model at all.
    account_type: AccountType = ModelField(default=AccountType.USER)
    tier: str = ModelField(default="")
    parent_account_id: str | None = ModelField(default=None)
    # A deactivated account keeps its rows and history; record and
    # record_buffered refuse it. Every writer that changes it raises the
    # metering generation in the same transaction
    # (bump_metering_generation), which is how every process's cached
    # account state learns of the change.
    is_active: bool = ModelField(default=True)
    # Always an ORGANIZATION id, by construction: the one writer that sets it
    # is the organizations layer's provisioning
    # (hyperdjango.orgs.metering._upsert_account), for an organization's
    # account and its members' accounts; the engine never writes it, and an
    # account it did not provision carries NULL. One id space, so no kind.
    tenant_id: int | None = ModelField(default=None)


class MeterQuota(_MeteredRow):
    """One account's cap on one (dimension, period), and what it becomes at a boundary.

    ``limit_value``/``action`` hold until ``valid_until`` (always, when it is
    NULL); from that instant ``next_limit_value``/``next_action`` hold. The
    pair is how a cap decided for a bounded time — a plan bound for a
    subscription period that ends, a trial — gives way to the cap that follows
    it at the instant the period ends, with no job to run and no extra read:
    :meth:`MeterEngine.check_quota` reads both from the same row and picks by
    the clock. The next pair is present whenever a boundary is (the CHECK),
    so a boundary can be moved (:func:`move_quota_boundary`) without knowing
    what follows it.

    ``source`` says whose row it is (:class:`QuotaSource`): a plan binding
    rewrites and bounds only the rows it projected, never a cap the
    application set.
    """

    class Meta:
        table = "hyper_meter_quotas"
        # Set through MeterEngine.set_quota.
        write_authority = "hyperdjango.metering.MeterEngine"
        unique_together = [("account_id", "dimension_id", "period")]
        indexes = [Index(fields=("account_id",), name="idx_mq_acct")]
        constraints = [
            Check(
                "hyper_mq_next_pair",
                (Q(next_limit_value__isnull=True) & Q(next_action__isnull=True))
                | (Q(next_limit_value__isnull=False) & Q(next_action__isnull=False)),
            ),
            Check(
                "hyper_mq_boundary_has_next",
                Q(valid_until__isnull=True) | Q(next_limit_value__isnull=False),
            ),
        ]

    id: int = ModelField(primary_key=True, auto=True)
    account_id: str = ModelField()
    dimension_id: int = ModelField(foreign_key=MeterDimension, on_delete="CASCADE")
    period: BucketSize = ModelField()
    limit_value: float = ModelField(default=0.0)
    action: QuotaAction = ModelField(default=QuotaAction.WARN)
    is_active: bool = ModelField(default=True)
    valid_until: datetime | None = ModelField(default=None)
    next_limit_value: float | None = ModelField(default=None)
    next_action: QuotaAction | None = ModelField(default=None)
    # PLAN as the column default: a row written before the owner was recorded
    # was rewritten by every plan binding, and keeps that until an application
    # sets it. Every write through set_quota names its source explicitly.
    source: QuotaSource = ModelField(default=QuotaSource.PLAN)


class MeterCorrection(_MeteredRow):
    """A signed correction of recorded usage: what it corrects, and why.

    Usage is append-only: an event, once recorded, is never edited, and a
    counter never records a negative value. A correction is how recorded
    usage is LOWERED (an accepted dispute, a provider's report below what was
    recorded) or raised after the fact, and it is its own record rather than a
    negative ordinary event, so the event log still says what was observed and
    this table says what was decided about it, by whom, and when.

    It names its target one of two ways (:class:`CorrectsEvent`,
    :class:`CorrectsWindow`):

    - an event, by the idempotency key it was recorded under —
      ``corrects_event_id``/``corrects_event_key`` set, ``grain`` hourly and
      ``applies_at`` the event's own timestamp, so the correction lands in
      exactly the buckets the event did;
    - a window, one bucket of an account's usage (``grain`` the bucket size,
      ``applies_at`` its start): it lands in that bucket and every coarser one
      containing it, never in the finer buckets inside it.

    Append-only at the database tier (``Meta.append_only``), like the charge
    ledger a correction may end up adjusting: what was corrected cannot be
    un-corrected by an edit, only by another correction. Idempotent by
    ``(meter_id, account_id, idempotency_key)``, the event table's own rule.
    """

    class Meta:
        table = "hyper_meter_corrections"
        # Applied through MeterEngine.correct, which folds the deltas into the
        # aggregates in the same transaction.
        write_authority = "hyperdjango.metering.MeterEngine"
        append_only = True
        unique_together = [("meter_id", "account_id", "idempotency_key")]
        indexes = [
            Index(fields=("account_id", "applies_at"), name="idx_mc_acct_at"),
            Index(fields=("meter_id", "applies_at"), name="idx_mc_meter_at"),
            Index(
                fields=("corrects_event_id",),
                where="corrects_event_id IS NOT NULL",
                name="idx_mc_event",
            ),
        ]
        constraints = [
            Check(
                "hyper_mc_event_pair",
                (Q(corrects_event_id__isnull=True) & Q(corrects_event_key__isnull=True))
                | (
                    Q(corrects_event_id__isnull=False)
                    & Q(corrects_event_key__isnull=False)
                ),
            ),
            _tenant_pair("hyper_mc_tenant_pair"),
        ]

    id: int = ModelField(primary_key=True, auto=True, big=True)
    # RESTRICT, not the cascade the usage tables carry: a correction is
    # billing history, and a meter whose usage was corrected is not deleted
    # out from under it (the append-only trigger would refuse the cascade
    # anyway; RESTRICT names the reason first).
    meter_id: int = ModelField(foreign_key=Meter, on_delete="RESTRICT")
    account_id: str = ModelField()
    # The corrected event's tenant, else the caller's or the active one;
    # kind beside id, NULL together.
    tenant_kind: TenantKind | None = ModelField(default=None)
    tenant_id: int | None = ModelField(default=None)
    idempotency_key: str = ModelField()
    reason: str = ModelField()
    grain: BucketSize = ModelField()
    applies_at: datetime = ModelField()
    # The corrected event, when the target is one. No foreign key: events are
    # deleted by retention (``cleanup``), and the correction outlives them.
    corrects_event_id: int | None = ModelField(default=None, db_type="BIGINT")
    corrects_event_key: str | None = ModelField(default=None)


class MeterCorrectionValue(_MeteredRow):
    """One dimension's signed delta on one correction."""

    class Meta:
        table = "hyper_meter_correction_values"
        write_authority = "hyperdjango.metering.MeterEngine"
        append_only = True
        unique_together = [("correction_id", "dimension_id")]
        constraints = [
            _finite_check("hyper_mcv_delta_finite", "delta", METER_VALUE_LIMIT),
            Check("hyper_mcv_delta_nonzero", ~Q(delta=0)),
        ]

    id: int = ModelField(primary_key=True, auto=True, big=True)
    correction_id: int = ModelField(foreign_key=MeterCorrection, on_delete="RESTRICT")
    dimension_id: int = ModelField(foreign_key=MeterDimension, on_delete="RESTRICT")
    delta: Decimal = ModelField()


async def move_quota_boundary(
    account_id: str, valid_until: datetime | None, *, db=None
) -> int:
    """Move the boundary of every plan-projected ``account_id`` quota.

    The caps themselves stay; only the instant they give way to their next
    pair moves — a subscription period's end changing (a trial converted, a
    cancellation, dunning with a new end) without the plan changing. Only the
    rows a plan projected (:attr:`QuotaSource.PLAN`) follow the period: a cap
    the application set is not the subscription's to bound. Returns how many
    rows moved. ``db`` is the transaction that decided it.
    """
    # The quota table's writer is the metering engine; this is one of its
    # verbs, so it writes through the engine's handle.
    return await (
        authority_objects(MeterQuota, MeterEngine)
        .using(db)
        .filter(
            account_id=account_id,
            source=QuotaSource.PLAN,
            next_limit_value__isnull=False,
        )
        .update(valid_until=valid_until)
    )


# The nine, in an order a foreign key can be created in: parents first.
METERING_MODELS: tuple[type[Model], ...] = (
    Meter,
    MeterDimension,
    MeterEvent,
    MeterEventValue,
    MeterAggregate,
    MeterAccount,
    MeterQuota,
    MeterCorrection,
    MeterCorrectionValue,
)


# ── Recording state across processes ──────────────────────────────────────
#
# Every engine caches, per process, the meter row a name resolves to and the
# accounts it has seen active: record_buffered runs on every metered request,
# and a read per request for a flag that changes a few times a month is what
# the write-behind buffer exists to avoid. A cache is only correct if it hears
# of the change, so every change that can make a cached answer wrong — any
# change of Meter.is_active, a deactivation of a MeterAccount — raises one
# aggregate generation (the row ``"metering"`` in the shared generation table
# the policy and organization generations already live in) in the transaction
# that makes the change. After COMMIT the new value is published to every
# engine in this process, which drops its cached states at once; every other
# process reads the row at most once per METERING_STATE_TTL_SECONDS on its record path
# and drops them when it has moved. An account is never cached as deactivated,
# so re-activating one needs no generation.

#: The name of the metering generation row in ``hyper_auth_generations``.
METERING_GENERATION = "metering"

#: Accounts one engine (and one thread's front of it) remembers as active.
#: Past it the account remembered first is forgotten (FIFO): a remembered
#: account costs an entry; a forgotten one costs one read on its next record.
_ACCOUNT_STATE_CACHE_MAX = 65_536


def _active_accounts_map() -> BoundedMap[str, bool]:
    """Accounts known active (the value is always True), bounded.

    The engine's is written under its ``_state_lock`` and read with no lock;
    a thread's front's is that thread's own.
    """
    return BoundedMap(_ACCOUNT_STATE_CACHE_MAX)


#: The engines built in this process, which a committed generation reaches.
#: Weak, because an engine is the application's to drop; an engine that is gone
#: has no cache to invalidate.
_live_engines: weakref.WeakSet[MeterEngine] = weakref.WeakSet()
_live_engines_lock = threading.Lock()


def publish_metering_generation(value: int) -> None:
    """Adopt a committed metering generation in every engine of this process.

    What :func:`bump_metering_generation` runs after COMMIT. Public for a
    process told of another's change out of band. Forward only: a value at or
    below what an engine holds changes nothing.
    """
    with _live_engines_lock:
        engines = list(_live_engines)
    for engine in engines:
        engine.adopt_generation(value)


async def bump_metering_generation(db) -> int:
    """Raise the metering generation on ``db``, publishing it after COMMIT.

    Called by every writer that changes ``Meter.is_active`` or deactivates a
    ``MeterAccount``, in the transaction that changes the flag, so a change
    that rolls back announces nothing and a process that sees the new value
    can only re-read committed rows. Returns the new value.
    """
    value = await raise_named_generation(db, METERING_GENERATION)
    await db.defer_effect(lambda: publish_metering_generation(value))
    return value


@dataclass(slots=True, frozen=True)
class _MeterRef:
    """A meter as one engine remembers it: its id and whether it records."""

    id: int
    is_active: bool


#: This thread's :class:`_EngineFront` per engine it has recorded through: a
#: plain dict keyed by the engine, which no other thread reads.
_ENGINE_FRONT_SLOT: int = thread_slot("metering.engine_front")


#: (meter, dimension, account) triples one thread's front keeps keys for in an
#: hour. Past it the triple stored first gives way (FIFO); a key it no longer
#: holds is rebuilt, equal to the one it replaces.
_FRONT_KEYS_MAX = 1024


def _front_keys_map() -> BoundedMap[tuple[int, int, str], tuple[_PendingKey, ...]]:
    """One thread's pending-usage keys for its hour, bounded."""
    return BoundedMap(_FRONT_KEYS_MAX)


@dataclass(slots=True, eq=False)
class _EngineFront:
    """One thread's copy of what an engine's record path reads.

    A record resolves its meter, its dimensions and whether its account is
    active from the engine's caches, and checks whether the metering
    generation is due for a re-read. Every one of those is a shared object —
    the recheck instant, the meter table and the refs in it, the active-account
    set, the dimension table — and on 3.14t a read of a shared object writes
    its reference count, so twenty-four threads recording read them at 4-25 %
    of the machine's control. The front holds this thread's own copies: its
    own float for the recheck instant, its own dicts and set, and its own ids
    (``+ 0`` builds an int no other thread references).

    ``epoch`` is the engine's ``_state_epoch`` the copies belong to. The engine
    moves it whenever a cached answer may have changed — a generation adopted,
    a meter defined — and a record whose front names another epoch starts the
    front over, so a front is never more stale than the engine's own caches.
    The epoch is pinned whenever it moves, so reading it per record is a read
    of an immortal int.
    """

    epoch: int
    # This thread's shard of the engine's ledger (None: the ledger is not
    # sharded), and its own copy of the backpressure depth.
    shard: LedgerShard[_PendingEvent] | None
    buffer_max: int
    recheck_monotonic: float = 0.0
    meters: dict[str, _MeterRef] = field(default_factory=dict)
    accounts: BoundedMap[str, bool] = field(default_factory=_active_accounts_map)
    dimensions: dict[tuple[int, str], tuple[int, bool]] = field(default_factory=dict)
    # The bucket starts of the UTC hour [starts_from, starts_until), built by
    # this thread and reused by every event it records in that hour (see
    # :func:`_front_bucket_starts`).
    starts_from: datetime | None = None
    starts_until: datetime | None = None
    starts: tuple[tuple[str, datetime], ...] = ()
    # The pending-usage keys of that hour per (meter, dimension, account),
    # one per bucket (see :func:`_front_pending_keys`).
    keys: BoundedMap[tuple[int, int, str], tuple[_PendingKey, ...]] = field(
        default_factory=_front_keys_map
    )


# ── Hook System ───────────────────────────────────────────────────────────


async def announce_to_hook(
    hook: MeterHook,
    call: Callable[[], Awaitable[None]],
    what: str,
) -> bool:
    """Run one hook callback, reporting its failure instead of hiding it.

    Every hook call announces something that has already happened: an event
    that is committed, a quota decision that is made, a period that is closed.
    A failing hook must therefore not abort the announcement to the others, and
    must not abort the caller. That much was always true here.

    What was missing is the other half. These calls were wrapped in a bare
    ``suppress(Exception)``, three lines from the signal dispatch for the SAME
    event, which logs a failing receiver loudly and with its traceback — two
    extension points for one event, with opposite error disciplines. The silent
    one is where the framework's own quota enforcement lives, so a quota check
    that raised (a missing quota row, a database blip, a bug in a plan
    projection) was indistinguishable from "under quota": a silent ALLOW, with
    nothing logged and no counter anywhere to notice it.

    The failure is now logged with the hook's name and its traceback, and
    counted, before the dispatch moves on. Returns whether the hook succeeded,
    for a caller that wants to know.
    """
    try:
        await call()
        return True
    # blind-except: an announcement of something that already happened. One
    # consumer's failure must not abort the others or the caller — but it is
    # reported and counted, never swallowed.
    except Exception:
        hook_name = type(hook).__name__
        _meter_hook_failures.inc_tuple((hook_name,))
        _logger.exception(
            "meter hook {hook} failed during {what}",
            hook=hook_name,
            what=what,
        )
        return False


class MeterHook:
    """Base class for meter event consumers. Override methods you care about."""

    async def on_event(self, ctx: MeterHookContext) -> None:
        """Called for every recorded event."""

    async def on_events(self, contexts: list[MeterHookContext]) -> None:
        """Called once per committed batch with every event in it, in order.

        The engine calls this, never ``on_event`` directly. The default hands
        each event to :meth:`on_event`, each one isolated and reported like any
        other hook call. A hook whose work is per ACCOUNT rather than per event
        (a quota check) overrides this to do it once per batch.
        """
        for ctx in contexts:
            await announce_to_hook(self, lambda c=ctx: self.on_event(c), "on_event")

    async def on_quota_exceeded(
        self, ctx: MeterHookContext, decision: QuotaDecision
    ) -> None:
        """Called when a quota check fails."""

    async def on_correction(self, outcome: MeterCorrectionOutcome) -> None:
        """Called once per applied correction, after it commits.

        A replay that wrote nothing is not announced. A consumer that bills
        re-closes the window the correction landed in here (or on its own
        sweep): a closed window's bill is corrected by the ADJUSTMENT line
        that close writes, never by an edit of a posted line.
        """

    async def on_period_close(self, close: PeriodClose) -> None:
        """Called when a billing period close writes to the charge ledger.

        ``close`` is the :class:`~hyperdjango.billing.PeriodClose` that
        :func:`~hyperdjango.billing.close_period` returns: its ``charges`` are
        the whole bill for the window and its ``records`` the ledger rows this
        close wrote — only adjustment lines, on a re-close that found late
        usage. Announced after the ledger write commits, once per close that
        wrote at least one row, so a consumer that invoices or syncs a
        provider acts on each new line once.
        """


class QuotaEnforcementHook(MeterHook):
    """Check quotas after events are recorded, and announce breaches.

    Once per (account, meter, dimension) per batch, not once per event: a
    quota is a property of the account's total, and a flush of a thousand
    events from one account used to run two thousand quota queries against
    the same number. The context announced with a breach is the latest event
    that carried the dimension.

    A breach is announced once, when it begins — not again on every batch that
    finds the account still over. An account past its cap keeps sending usage
    (a warn limit lets it through by design), and each flush found it over and
    announced again, so a listener that pages someone or emails the customer
    did so once per flush interval for the rest of the period. The latch is
    re-armed the first time a check finds the account within its limit again
    — a new period, a raised limit — so the next breach is announced.
    """

    def __init__(self, engine: MeterEngine):
        self._engine = engine
        # (account, meter, dimension) whose current breach has been announced.
        # An entry lives while that breach lasts; hooks run on the flusher's
        # thread and on a caller's inline flush, hence the lock.
        self._breached: set[tuple[str, str, str]] = set()
        self._breached_lock = threading.Lock()

    def _latch(self, key: tuple[str, str, str], over: bool) -> bool:
        """Whether a breach of ``key`` is new, recording what the check found."""
        with self._breached_lock:
            if not over:
                self._breached.discard(key)
                return False
            if key in self._breached:
                return False
            self._breached.add(key)
            return True

    async def on_event(self, ctx: MeterHookContext) -> None:
        await self.on_events([ctx])

    async def on_events(self, contexts: list[MeterHookContext]) -> None:
        latest: dict[tuple[str, str, str], MeterHookContext] = {}
        for ctx in contexts:
            for dim_name in ctx.dimensions:
                latest[(ctx.account_id, ctx.meter_name, dim_name)] = ctx
        for key, ctx in latest.items():
            account_id, meter_name, dim_name = key
            decision = await self._engine.check_quota(
                account_id, meter_name, dim_name, "monthly"
            )
            if self._latch(key, not decision.allowed):
                # Notification of an already-made decision: a failing listener
                # must not abort event processing. Robust dispatch + loud log.
                responses = await quota_exceeded.send_robust(
                    sender=self, ctx=ctx, decision=decision
                )
                log_robust_responses(responses, "quota_exceeded")
                # Also fire the documented MeterHook.on_quota_exceeded override
                # on every registered hook (in addition to the signal), so
                # subclasses that override it actually run. Same discipline as
                # every other hook dispatch: a failing hook must not abort
                # event processing, and must not go unreported either.
                for hook in self._engine._hooks:
                    await announce_to_hook(
                        hook,
                        lambda h=hook: h.on_quota_exceeded(ctx, decision),
                        "on_quota_exceeded",
                    )


class AlertHook(MeterHook):
    """Fire callback when dimension values cross thresholds."""

    def __init__(self, thresholds: dict[str, float], callback: Callable):
        self._thresholds = thresholds
        self._callback = callback

    async def on_event(self, ctx: MeterHookContext) -> None:
        for dim_name, value in ctx.dimensions.items():
            threshold = self._thresholds.get(dim_name)
            if threshold is not None and value > threshold:
                if inspect.iscoroutinefunction(self._callback):
                    await self._callback(ctx, dim_name, value, threshold)
                else:
                    self._callback(ctx, dim_name, value, threshold)


# ── Bucket Helpers ────────────────────────────────────────────────────────

_BUCKET_TRUNCATE = frozendict(
    {
        "hourly": "hour",
        "daily": "day",
        "monthly": "month",
    }
)

# ── Metrics ───────────────────────────────────────────────────────────────
#
# The buffer is the one part of metering an operator has to be able to see:
# depth answers "is it keeping up", the failure counter answers "is it writing
# at all", and the coalescing ratio (events flushed over aggregates written)
# answers "is buffering actually helping" — which is the claim that justifies
# the durability trade.

_meter_events_buffered = _tel_metrics.Counter(
    "hyperdjango_meter_events_buffered_total",
    "Usage events accepted into the write-behind buffer",
)
_meter_events_flushed = _tel_metrics.Counter(
    "hyperdjango_meter_events_flushed_total",
    "Usage events written to the database by the flusher",
)
_meter_aggregates_written = _tel_metrics.Counter(
    "hyperdjango_meter_aggregates_written_total",
    "Coalesced aggregate rows upserted; far below events_flushed means "
    "coalescing is working",
)
_meter_flush_failures = _tel_metrics.Counter(
    "hyperdjango_meter_flush_failures_total",
    "Flushes that raised; the events stay buffered and are retried",
)
_quota_decisions_total = _tel_metrics.CounterVec(
    "hyperdjango_quota_decisions_total",
    "Quota decisions made by the enforcing middleware and enforce_quota, by "
    "outcome. All-allow "
    "while a REJECT cap is declared means the enforcement half is not wired",
    label_names=("result",),
)

_meter_backpressure_total = _tel_metrics.Counter(
    "hyperdjango_meter_backpressure_total",
    "Times a caller had to flush inline because the buffer hit its cap",
)
_meter_pending_overdrawn = _tel_metrics.Counter(
    "hyperdjango_meter_pending_overdrawn_total",
    "Reads of the buffered-usage view that found it taking out usage it never "
    "took in (more events folded out of a cell than into it, or a counter's "
    "buffered usage below zero). The read did not subtract it; non-zero is a "
    "ledger defect",
)

# Usage events the buffer dropped at its hard bound: billable usage that will
# never be written. The ledger logs one line per outage, not one per drop, so
# this is the series that says how much was lost.
_meter_dropped = _tel_metrics.Counter(
    "hyperdjango_metering_dropped_total",
    "Usage events dropped because the write-behind buffer reached its hard "
    "bound (METERING_BUFFER_MAX_EVENTS x 10). Non-zero means billable usage "
    "was lost",
)

# Hook failures, by hook class. The label set is the registered hook classes —
# decided by the application at boot, not by traffic — so it is bounded. This
# is the series that makes a quota enforcer failing on every event visible as a
# rate rather than as a suspiciously high allow rate.
_meter_hook_failures = _tel_metrics.CounterVec(
    "hyperdjango_meter_hook_failures_total",
    "Meter hook callbacks that raised. A non-zero rate on the quota "
    "enforcement hook means quota checks are failing open",
    label_names=("hook",),
)

# Corrections by outcome. ``applied`` wrote a correction and moved the
# aggregates; ``replayed`` found the key already naming the same correction and
# wrote nothing; ``refused`` raised a MeterCorrectionError (below zero, a
# gauge, no such event, a key naming another correction). A closed enum.
_meter_corrections_total = _tel_metrics.CounterVec(
    "hyperdjango_meter_corrections_total",
    "Usage corrections by outcome: applied, replayed (idempotent no-op) or "
    "refused. Applied corrections into closed billing windows surface as "
    "ADJUSTMENT lines on the next close",
    label_names=("result",),
)
_CORRECTION_APPLIED = immortal(("applied",))
_CORRECTION_REPLAYED = immortal(("replayed",))
_CORRECTION_REFUSED = immortal(("refused",))

# Requests the metering middleware served but could not record, because their
# meter or account is deactivated. ``subject`` is "meter" or "account".
_meter_records_refused = _tel_metrics.CounterVec(
    "hyperdjango_meter_records_refused_total",
    "Metered requests served whose usage was refused because the meter or the "
    "account is deactivated",
    label_names=("subject",),
)


# Events written per flush statement. Bounds both the time one flush holds its
# connection and the size of the parameter arrays it builds.
_FLUSH_BATCH_EVENTS = 2000

# Backpressure. Past ``METERING_BUFFER_MAX_EVENTS`` a recording caller helps:
# it flushes inline if no flush is running, or waits for the running one in
# short slices — a bounded number of them, so a slow flush cannot stall the
# request path indefinitely. Past ``_HARD_CAP_FACTOR`` times that depth the
# ledger drops the oldest events, counted in
# ``hyperdjango_ledger_rows_dropped_total{ledger="meter"}`` and logged; that
# happens only when the database has refused every flush for long enough to
# fill it, and it is the one way buffered usage is ever lost.
_BACKPRESSURE_YIELD_SECONDS = 0.002
_BACKPRESSURE_MAX_YIELDS = 50
_HARD_CAP_FACTOR = 10

# One recording thread's shard of the buffer holds at most this fraction of
# ``METERING_BUFFER_MAX_EVENTS`` (and at most ``SHARD_ROWS_MAX``) before it
# spills into the shared list, where the soft limit and the hard bound apply.
_SHARD_SOFT_FRACTION = 64

# A quota decision reads the database total, then the buffered usage. A flush
# that commits and settles between the two leaves its events in neither, so
# the decision is re-read; past this many rounds of flushes landing inside the
# read, the last round waits for the flush lock instead, and no flush can land.
_QUOTA_SETTLE_ROUNDS = 4

# A caller that needs the buffer written (shutdown, a test, a billing read)
# waits for a flush already running in slices, never by blocking its thread —
# the running flush may be on the same event loop — and not forever.
_FLUSH_LOCK_POLL_SECONDS = 0.002
_FLUSH_LOCK_WAIT_SECONDS = 30.0


# ── Buckets: one UTC authority ────────────────────────────────────────────
#
# A bucket is a UTC boundary, always. The database computes an event's buckets
# with ``date_trunc(unit, ts, 'UTC')`` from the event's own ``timestamp`` — the
# instant it was recorded — in the flush, in ``record()`` and in
# ``reaggregate``, which are one SQL builder (``_aggregate_upsert``). Python
# names the CURRENT bucket for a quota read with :func:`_bucket_start` over the
# native UTC clock. The two agree by construction: both truncate a UTC instant
# in UTC, and neither reads the session TimeZone or the time a batch was
# written.


#: A bucket size's name -> the UTC unit civil.utc_truncate floors to.
_BUCKET_UNITS: frozendict[str, TruncUnit] = frozendict(
    {"hourly": TruncUnit.HOUR, "daily": TruncUnit.DAY, "monthly": TruncUnit.MONTH}
)


def _bucket_start(ts: datetime, bucket_size: str) -> datetime:
    """The start of the UTC bucket instant ``ts`` falls in.

    Matches ``date_trunc(unit, ts, 'UTC')``, the expression every aggregate
    write uses: :func:`hyperdjango.civil.utc_truncate`, the one truncation.
    """
    return utc_truncate(ts, _BUCKET_UNITS[bucket_size])


def _front_bucket_starts(
    front: _EngineFront, at: datetime
) -> tuple[tuple[str, datetime], ...]:
    """Every bucket start of the UTC instant ``at``, kept on this thread's
    front for the rest of ``at``'s hour.

    The starts are dictionary keys: every event folds its pending usage into
    its shard's view under ``(meter, dimension, account, bucket, start)``, and
    the flush folds it back out under the same key. Hashing an aware datetime
    asks its zone for the offset through a method looked up by a name built
    from a C string, and on the free-threaded build that lookup queues on a
    reference count every thread shares — so three fresh starts per event
    serialised the recording threads, and the flush that hashed them again
    under each shard's lock held the owner out of its own append. A datetime
    keeps its hash once computed, so this thread's three objects, reused for
    an hour, are hashed once.

    The hour is the shortest bucket: every start of an instant is the same for
    every instant of its UTC hour.
    """
    hour = _bucket_start(at, "hourly")
    starts = tuple((bucket, _bucket_start(at, bucket)) for bucket in METERING_BUCKETS)
    front.starts = starts
    front.keys = _front_keys_map()
    front.starts_until = hour + _ONE_HOUR
    front.starts_from = hour
    return starts


_ONE_HOUR = timedelta(hours=1)


def _front_pending_keys(
    front: _EngineFront,
    ident: tuple[int, int, str],
    starts: tuple[tuple[str, datetime], ...],
) -> tuple[_PendingKey, ...]:
    """The pending-usage keys of ``ident`` in the front's hour, one per
    bucket, kept for the rest of the hour.

    The same key OBJECTS for every event of the hour: the shard's view finds
    its cell by identity before it compares anything, both where the owner
    folds an event in under its shard lock and where the flush folds it out
    under the same lock — so the lock is held for a lookup rather than a
    five-field tuple comparison, and the owner's append and the flush wait on
    each other for less.
    """
    meter_id, dim_id, account_id = ident
    keys = tuple(
        (meter_id, dim_id, account_id, bucket, start) for bucket, start in starts
    )
    front.keys[ident] = keys
    return keys


def _next_bucket(start: datetime, bucket_size: str) -> datetime:
    """The start of the bucket after the one beginning at ``start``."""
    if bucket_size == "hourly":
        return start + timedelta(hours=1)
    if bucket_size == "daily":
        return start + timedelta(days=1)
    following = add_months(start.date(), 1)
    return datetime(following.year, following.month, 1, tzinfo=start.tzinfo)


def is_bucket_aligned(ts: datetime, bucket_size: str) -> bool:
    """Whether the UTC instant ``ts`` is the start of a ``bucket_size`` bucket."""
    return _bucket_start(ts, bucket_size) == ts


# ── Write-behind buffer ───────────────────────────────────────────────────


_PendingKey = tuple[int, int, str, str, datetime]


@dataclass(slots=True, init=False)
class _PendingEvent:
    """One recorded event, waiting to be written.

    ``dimensions`` is ``(dimension_id, value, is_counter)`` per dimension,
    sorted by id. ``recorded_at`` is UTC and is the event's time everywhere
    after this: its row's ``timestamp`` and every bucket it lands in.
    ``pending`` is what the event adds to the pending-usage view: one
    ``(meter, dimension, account, bucket size, bucket start)`` key per
    dimension and bucket size, with the amount — named once, when the event is
    prepared, so folding it in and out is dict arithmetic under a shard lock.

    Built once per metered request, so the constructor is written rather than
    generated (``tests/test_hot_dataclass_shape.py``).
    """

    meter_id: int
    account_id: str
    tenant: TenantRef | None
    dimensions: tuple[tuple[int, MeterValue, bool], ...]
    meter_name: str
    dimension_names: dict[str, MeterValue]
    recorded_at: datetime
    pending: tuple[tuple[_PendingKey, float], ...]

    def __init__(
        self,
        meter_id: int,
        account_id: str,
        tenant: TenantRef | None,
        dimensions: tuple[tuple[int, MeterValue, bool], ...],
        meter_name: str,
        dimension_names: dict[str, MeterValue],
        recorded_at: datetime,
        pending: tuple[tuple[_PendingKey, float], ...],
    ) -> None:
        self.meter_id = meter_id
        self.account_id = account_id
        self.tenant = tenant
        self.dimensions = dimensions
        self.meter_name = meter_name
        self.dimension_names = dimension_names
        self.recorded_at = recorded_at
        self.pending = pending


@dataclass(slots=True, init=False)
class _PendingCell:
    total: float
    count: int

    def __init__(self, total: float, count: int) -> None:
        self.total = total
        self.count = count


#: What a view cell has taken in or given out before anything has: the
#: (total, count) every side starts from. One pinned tuple, never written.
_NOTHING: tuple[float, int] = (0.0, 0)

#: How many of a view's cells may pile up before its owner asks for a
#: compaction; after one, twice what survived it.
_VIEW_COMPACT_MIN = 256

#: Times a reader re-reads a cell whose out side moved while it read the in
#: side. The out side moves once per settled batch, so a second read is rare
#: and a third is not seen.
_VIEW_READ_TRIES = 8


@dataclass(slots=True, init=False)
class _ViewCell:
    """One key's usage in one shard's view: everything folded in, and
    everything folded out, each a ``(total, count)`` tuple replaced whole.

    ``inn`` is written only by the shard's owner, under its append lock, and
    ``out`` only under the shard's out lock, by a settle or a drop. Nothing
    writes both, so a flush folding out never waits on the recording thread
    and the recording thread never waits on the flush. Each side is one
    tuple, so a reader sees a total and its count from the same moment.
    """

    inn: tuple[float, int]
    out: tuple[float, int]

    def __init__(self, inn: tuple[float, int]) -> None:
        self.inn = inn
        self.out = _NOTHING


@dataclass(slots=True, eq=False)
class _PendingView:
    """The usage buffered through ONE ledger shard and not yet durable, per
    (meter, dimension, account, bucket) — one thread's part of what a quota
    read adds to the database's number.

    The ledger folds an event in when it enters the shard and out when its
    write commits or it is dropped at the bound, never when a failed write
    puts it back — so a retried event is counted once, and a committed one
    stops being counted the moment the database starts counting it. The two
    folds run under different locks (see :mod:`hyperdjango.ledger`) and write
    different sides of a :class:`_ViewCell`; a key's pending usage is its in
    side less its out side, and nothing when the counts agree. A cell whose
    counts agree is removed by :meth:`compact`, which the ledger runs under
    both locks when the owner has added enough cells to ask for it — without
    it every account and hour a thread ever recorded would stay. :meth:`pending`
    reads without a lock (see :class:`_PendingUsage`).
    """

    _cells: dict[_PendingKey, _ViewCell] = field(default_factory=dict)
    _compact_rows: int = _VIEW_COMPACT_MIN

    def fold_in(self, event: _PendingEvent) -> bool:
        cells = self._cells
        grew = False
        for key, amount in event.pending:
            cell = cells.get(key)
            if cell is None:
                cells[key] = _ViewCell((amount, 1))
                grew = True
            else:
                total, count = cell.inn
                cell.inn = (total + amount, count + 1)
        return grew and len(cells) >= self._compact_rows

    def fold_out(self, events: list[_PendingEvent]) -> None:
        # Summed per key first, so each cell is written once from here, not
        # once per event.
        leaving: dict[_PendingKey, _PendingCell] = {}
        for event in events:
            for key, amount in event.pending:
                out = leaving.get(key)
                if out is None:
                    leaving[key] = _PendingCell(amount, 1)
                else:
                    out.total += amount
                    out.count += 1
        cells = self._cells
        for key, out in leaving.items():
            cell = cells.get(key)
            if cell is None:
                continue
            total, count = cell.out
            cell.out = (total + out.total, count + out.count)

    def compact(self) -> None:
        cells = self._cells
        settled = [key for key, cell in cells.items() if cell.inn[1] == cell.out[1]]
        for key in settled:
            del cells[key]
        self._compact_rows = max(_VIEW_COMPACT_MIN, 2 * len(cells))

    def pending(self, key: _PendingKey) -> float:
        cell = self._cells.get(key)
        if cell is None:
            return 0.0
        # The out side is read on both sides of the in side: if it did not
        # move, the pair is what the cell held at the moment the in side was
        # read. Every out is preceded by its in, so a count that agrees means
        # nothing is pending. When it moved, the in side is read again AFTER
        # the out side it is paired with — on every round, the last included:
        # an out read after the in side may hold an event whose in came after
        # that read, and would cancel usage the in side does not hold. An out
        # read first holds only events already in, so a pair that never
        # settles still counts no less than was pending when it was read.
        out = cell.out
        inn = cell.inn
        for _ in range(_VIEW_READ_TRIES - 1):
            again = cell.out
            if again is out:
                break
            out = again
            inn = cell.inn
        if inn[1] == out[1]:
            return 0.0
        if out[1] > inn[1]:
            # More events out than in: the out side holds an event this view
            # never took in, which the ledger's ordering rules out (a row is
            # folded in under its shard's lock before it can leave the
            # shard). Its usage is either written — counted by the database
            # already — or dropped; either way the view never added it, so it
            # may not take it away. Nothing out is applied: everything taken
            # in counts as pending, the side the design already errs to (a
            # unit counted twice for an instant, never nowhere). Counted,
            # because it is a defect to find, not a state to live with.
            _meter_pending_overdrawn.inc()
            return inn[0]
        return inn[0] - out[0]


@dataclass(slots=True)
class _PendingUsage:
    """What a quota read adds to the database's number: the usage buffered
    and not yet durable, summed over every shard's :class:`_PendingView`, and
    the headroom held by requests that passed their check and have not
    recorded yet.

    The views are summed INSIDE ``_lock``, the lock every reservation is taken
    and released under, and that is what keeps the last unit of a cap exact
    without a shared lock on the record path. A request records its event (the
    +1, under its own shard's lock) BEFORE it releases its reservation (under
    this lock), so a decide that holds this lock either still sees the
    reservation or comes after the release — and then after the +1, which it
    sees. There is no instant at which the unit is counted nowhere.
    """

    ledger: BufferedLedger[_PendingEvent]
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Quota headroom held by requests that passed their check and have not
    # recorded yet, keyed by every account in the checked chain — a request
    # under an organization spends the organization's limit while it runs.
    _reserved: dict[_PendingKey, _PendingCell] = field(default_factory=dict)

    def pending(self, key: _PendingKey) -> float:
        """Usage buffered for ``key`` across every shard (diagnostics)."""
        with self._lock:
            return self._pending_locked(key)

    def _pending_locked(self, key: _PendingKey) -> float:
        total = 0.0
        for view in self.ledger.views():
            total += view.pending(key)
        return total

    def decide(
        self,
        pending_key: _PendingKey,
        chain: list[_QuotaRow],
        amount: float,
        dimension_name: str,
        reserve: bool,
        settled: int | None,
        counter: bool,
    ) -> tuple[QuotaDecision, QuotaReservation | None] | None:
        """The binding decision over ``chain``, and — with ``reserve`` — the
        headroom taken for it, in one step under the lock.

        Each row's usage is its database total plus this account's buffered
        usage plus every reservation held against that row's account. Deciding
        and reserving under one lock is what makes the last unit of a cap go to
        exactly one of K concurrent requests: the second to arrive sees the
        first one's reservation.

        ``settled`` is the ledger's settle count read BEFORE the database
        totals in ``chain`` were (``None``: the caller holds the flush lock and
        no batch can settle). If a batch has settled since, an event may
        have been written after that read and folded out of the views before
        this one — counted nowhere — so ``None`` is returned and the caller
        reads the database again. (The settle count moves before the fold, so
        a view that no longer holds an event always comes with a moved count.)

        A reservation is taken whenever the caller will go on to record — the
        decision allows it, or its action is not ``reject`` (a warn limit is
        breached on purpose, and the usage it lets through still counts).

        ``counter``: the dimension is a counter, whose every recorded value is
        refused below zero (:meth:`MeterEngine._prepare_event`), so its
        buffered usage — a sum of those values — is never below zero. A sum
        that reads below zero is cancelling usage the views never held, which
        the database already counts; it is read as zero, the nearest value
        not below the truth, and counted. A measure may record a negative
        value, so its sum is taken as read.
        """
        with self._lock:
            pending_here = self._pending_locked(pending_key)
            if settled is not None and self.ledger.settled() != settled:
                return None
            if counter and pending_here < 0.0:
                _meter_pending_overdrawn.inc()
                pending_here = 0.0
            binding: QuotaDecision | None = None
            for row in chain:
                held = self._reserved.get(row.key)
                current = row.used + pending_here + (held.total if held else 0.0)
                # Allowed while the event the caller is about to record still
                # fits. ``remaining`` stays the headroom as it is NOW, which is
                # what a caller reports to a client and what a Retry-After
                # decision reads; the event is part of the allow/deny question,
                # not of the balance.
                decision = QuotaDecision(
                    allowed=current + amount <= row.limit_value,
                    remaining=max(0.0, row.limit_value - current),
                    limit_value=row.limit_value,
                    action=row.action,
                    dimension_name=dimension_name,
                )
                if binding is None or (decision.remaining, decision.allowed) < (
                    binding.remaining,
                    binding.allowed,
                ):
                    binding = decision
            if not reserve or (not binding.allowed and binding.action == "reject"):
                return binding, None
            keys = tuple(row.key for row in chain)
            for key in keys:
                held = self._reserved.get(key)
                if held is None:
                    self._reserved[key] = _PendingCell(amount, 1)
                else:
                    held.total += amount
                    held.count += 1
            return binding, QuotaReservation(keys, amount)

    def release(self, reservation: QuotaReservation) -> None:
        """Give back what :meth:`decide` reserved. Called exactly once."""
        with self._lock:
            for key in reservation.keys:
                held = self._reserved.get(key)
                if held is None:
                    continue
                held.total -= reservation.amount
                held.count -= 1
                if held.count <= 0:
                    del self._reserved[key]

    def reserved(self, key: _PendingKey) -> float:
        """Headroom currently held against ``key`` by in-flight requests."""
        with self._lock:
            held = self._reserved.get(key)
            return held.total if held is not None else 0.0


@dataclass(slots=True, frozen=True)
class _QuotaRow:
    """One quota in an account's chain, with the usage it is measured against."""

    key: _PendingKey
    used: float
    limit_value: float
    action: str


@dataclass(slots=True, frozen=True)
class QuotaReservation:
    """Quota headroom held for a request between its check and its record.

    Returned by :meth:`MeterEngine.reserve_headroom`; hand it back to
    :meth:`MeterEngine.release_headroom` once the usage it stood for is recorded
    (or the request failed), exactly once.
    """

    keys: tuple[_PendingKey, ...]
    amount: float


# Instances of these are built per metered request (an event, its cells, its
# ledger entry); an allocation of an ordinary heap type writes the type's
# shared reference count.
pin_class(_PendingEvent)
pin_class(_PendingCell)
pin_class(_ViewCell)


def _value_text(value: MeterValue) -> str:
    """The exact decimal spelling a NUMERIC column parses back to ``value``.

    A float by ``repr`` — its shortest round-trip form, which is the number the
    caller wrote — an int and a Decimal by ``str``.
    """
    if isinstance(value, float):
        return repr(value)
    return str(value)


_BUCKET_VALUES = ", ".join(
    f"('{bucket}', '{_BUCKET_TRUNCATE[bucket]}')" for bucket in METERING_BUCKETS
)


def _aggregate_upsert(source: str) -> str:
    """The one statement that folds event values into aggregate buckets.

    ``source`` is a SELECT yielding ``meter_id, dimension_id, account_id,
    tenant_kind, tenant_id, ts, event_id, value, counter`` — the events just
    inserted by a flush, or every stored event in a range for a rebuild.
    Grouped by the conflict target only, so a batch whose events carry
    different tenants still touches each aggregate row once; the tenant, kind
    and id, like ``value_last``, is the latest event's (both taken by the same
    ordering, so they name one event's tenant). Rows are produced in
    conflict-key order so any two writers take the aggregate row locks in the
    same order.
    """
    return (
        "INSERT INTO hyper_meter_aggregates "
        "(meter_id, dimension_id, account_id, bucket_size, bucket_start, "
        "value_sum, value_count, value_min, value_max, value_last, tenant_kind, "
        "tenant_id, counter) "
        "SELECT s.meter_id, s.dimension_id, s.account_id, b.size, "
        "date_trunc(b.unit, s.ts, 'UTC'), "
        "SUM(s.value), COUNT(*), MIN(s.value), MAX(s.value), "
        "(ARRAY_AGG(s.value ORDER BY s.ts DESC, s.event_id DESC))[1], "
        "(ARRAY_AGG(s.tenant_kind ORDER BY s.ts DESC, s.event_id DESC))[1], "
        "(ARRAY_AGG(s.tenant_id ORDER BY s.ts DESC, s.event_id DESC))[1], "
        "bool_or(s.counter) "
        f"FROM ({source}) AS s CROSS JOIN (VALUES {_BUCKET_VALUES}) AS b(size, unit) "
        "GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5 "
        "ON CONFLICT (meter_id, dimension_id, account_id, bucket_size, "
        "bucket_start) DO UPDATE SET "
        "value_sum = hyper_meter_aggregates.value_sum + EXCLUDED.value_sum, "
        "value_count = hyper_meter_aggregates.value_count + EXCLUDED.value_count, "
        "value_min = LEAST(hyper_meter_aggregates.value_min, EXCLUDED.value_min), "
        "value_max = GREATEST(hyper_meter_aggregates.value_max, EXCLUDED.value_max), "
        "value_last = EXCLUDED.value_last, tenant_kind = EXCLUDED.tenant_kind, "
        "tenant_id = EXCLUDED.tenant_id, "
        "updated_at = NOW()"
    )


# One statement writes a batch of events: the events (skipping any whose key
# already exists — a retry of a batch that committed), their values, and the
# aggregates of exactly the events that were inserted. A retried event adds
# nothing anywhere, because the aggregates are computed from the RETURNING of
# the event insert, not from what the caller sent.
#
# $1-$5: per event meter_id, account_id, tenant_id, key, timestamp.
# $6-$9: per value the event's position (1-based), dimension_id, value (exact
# decimal text), counter.
# $10: per event tenant_kind (a TenantKind value, NULL exactly when tenant_id is).
_WRITE_EVENTS_SQL = (
    "WITH src AS ("
    "SELECT * FROM unnest($1::int[], $2::text[], $10::text[], $3::bigint[], "
    "$4::text[], $5::timestamptz[]) WITH ORDINALITY "
    "AS u(meter_id, account_id, tenant_kind, tenant_id, key, ts, n)), "
    "ev AS ("
    "INSERT INTO hyper_meter_events (meter_id, account_id, tenant_kind, tenant_id, "
    'idempotency_key, "timestamp") '
    "SELECT meter_id, account_id, tenant_kind, tenant_id, key, ts FROM src ORDER BY n "
    "ON CONFLICT (meter_id, account_id, idempotency_key) DO NOTHING "
    "RETURNING id, meter_id, account_id, tenant_kind, tenant_id, idempotency_key, "
    '"timestamp"), '
    "evn AS ("
    "SELECT ev.id, ev.meter_id, ev.account_id, ev.tenant_kind, ev.tenant_id, "
    'ev."timestamp" AS ts, src.n '
    "FROM ev JOIN src ON src.meter_id = ev.meter_id "
    "AND src.account_id = ev.account_id AND src.key = ev.idempotency_key), "
    "vals AS ("
    "INSERT INTO hyper_meter_event_values (event_id, dimension_id, value, counter) "
    "SELECT evn.id, w.dimension_id, w.value, w.counter "
    "FROM unnest($6::bigint[], $7::int[], $8::numeric[], $9::bool[]) "
    "AS w(n, dimension_id, value, counter) JOIN evn ON evn.n = w.n "
    "ORDER BY evn.n, w.dimension_id "
    "RETURNING event_id, dimension_id, value, counter), "
    "agg AS ("
    + _aggregate_upsert(
        "SELECT evn.meter_id, vals.dimension_id, evn.account_id, evn.tenant_kind, "
        "evn.tenant_id, evn.ts, evn.id AS event_id, vals.value, vals.counter "
        "FROM vals JOIN evn ON evn.id = vals.event_id"
    )
    + " RETURNING 1) "
    "SELECT evn.n, evn.id, (SELECT count(*) FROM agg) AS aggregates "
    "FROM evn ORDER BY evn.n"
)


# ── Corrections into aggregates ───────────────────────────────────────────
#
# A correction lands in the bucket of its grain that ``applies_at`` falls in
# and in every coarser bucket containing it. The bucket sizes, finest first,
# carry their rank; a correction's grain is ranked by the same table.

_BUCKET_RANKS = ", ".join(
    f"('{bucket}', '{_BUCKET_TRUNCATE[bucket]}', {rank})"
    for rank, bucket in enumerate(METERING_BUCKETS)
)


def _correction_buckets(source: str) -> str:
    """Every aggregate bucket a set of corrections lands in, with its net delta.

    ``source`` is a SELECT yielding ``meter_id, dimension_id, account_id,
    tenant_kind, tenant_id, grain, applies_at, delta``. One row per conflict
    key of the aggregate table, in that key's order — the order the flush
    takes the same row locks in. The tenant's kind and id are two aggregates
    with no ORDER BY of their own, so both are advanced over the group's rows
    in one pass and their first elements are one correction's tenant (an
    ORDER BY per aggregate sorts each input separately, and ties could pair
    one row's kind with another's id).
    """
    return (
        "SELECT s.meter_id, s.dimension_id, s.account_id, b.size AS bucket_size, "
        "date_trunc(b.unit, s.applies_at, 'UTC') AS bucket_start, "
        "SUM(s.delta) AS delta, (ARRAY_AGG(s.tenant_kind))[1] AS tenant_kind, "
        "(ARRAY_AGG(s.tenant_id))[1] AS tenant_id "
        f"FROM ({source}) AS s "
        f"JOIN (VALUES {_BUCKET_RANKS}) AS g(size, unit, rank) ON g.size = s.grain "
        f"JOIN (VALUES {_BUCKET_RANKS}) AS b(size, unit, rank) ON b.rank >= g.rank "
        "GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5"
    )


# A correction moves an aggregate in two statements, not the single upsert an
# event uses: PostgreSQL checks a proposed INSERT row against the table's
# CHECK constraints before it looks for the conflicting row, so a negative
# delta proposed as ``value_sum`` fails ``hyper_ma_counter_nonneg`` even when
# the row it would be added to holds far more. The first statement makes
# every target bucket exist (a new one at zero, with a count of zero — a
# correction is not an event) and, with ``lock``, takes every target row's
# lock in the flush's key order and returns what each holds; the second adds
# the deltas to rows that all exist. Only ``value_sum`` moves: the count,
# minimum, maximum and last value describe the events, and stay as the events
# made them.


def _correction_rows(buckets: str, *, lock: bool) -> str:
    """Make every bucket of ``buckets`` exist; with ``lock``, lock them all in
    key order and return each one's current total."""
    conflict = (
        "DO UPDATE SET value_sum = hyper_meter_aggregates.value_sum "
        "RETURNING dimension_id, bucket_size, bucket_start, value_sum"
        if lock
        else "DO NOTHING"
    )
    return (
        "INSERT INTO hyper_meter_aggregates "
        "(meter_id, dimension_id, account_id, bucket_size, bucket_start, "
        "value_sum, value_count, tenant_kind, tenant_id, counter) "
        "SELECT c.meter_id, c.dimension_id, c.account_id, c.bucket_size, "
        f"c.bucket_start, 0, 0, c.tenant_kind, c.tenant_id, TRUE FROM ({buckets}) AS c "
        "ORDER BY 1, 2, 3, 4, 5 "
        "ON CONFLICT (meter_id, dimension_id, account_id, bucket_size, "
        f"bucket_start) {conflict}"
    )


def _correction_apply(buckets: str) -> str:
    """Add each bucket's net delta to its (existing) aggregate row."""
    return (
        "UPDATE hyper_meter_aggregates a "
        "SET value_sum = a.value_sum + c.delta, updated_at = NOW() "
        f"FROM ({buckets}) AS c "
        "WHERE a.meter_id = c.meter_id AND a.dimension_id = c.dimension_id "
        "AND a.account_id = c.account_id AND a.bucket_size = c.bucket_size "
        "AND a.bucket_start = c.bucket_start"
    )


# One correction's buckets. $1 meter, $2 account, $3 tenant id, $4 grain,
# $5 applies_at, $6 dimension ids, $7 deltas (exact text), $8 tenant kind.
_ONE_CORRECTION_BUCKETS = _correction_buckets(
    "SELECT $1::int AS meter_id, d.dimension_id, $2::text AS account_id, "
    "$8::text AS tenant_kind, $3::bigint AS tenant_id, $4::text AS grain, "
    "$5::timestamptz AS applies_at, "
    "d.delta FROM unnest($6::int[], $7::numeric[]) AS d(dimension_id, delta)"
)
_LOCK_CORRECTED_BUCKETS_SQL = _correction_rows(_ONE_CORRECTION_BUCKETS, lock=True)
_APPLY_CORRECTION_SQL = _correction_apply(_ONE_CORRECTION_BUCKETS)

# Every correction of one meter applying in [$2, $3) — what a rebuild folds
# back in after it has rebuilt the range from events.
_RANGE_CORRECTION_BUCKETS = _correction_buckets(
    "SELECT c.meter_id, cv.dimension_id, c.account_id, c.tenant_kind, "
    "c.tenant_id, c.grain, c.applies_at, cv.delta "
    "FROM hyper_meter_corrections c "
    "JOIN hyper_meter_correction_values cv ON cv.correction_id = c.id "
    "WHERE c.meter_id = $1 AND c.applies_at >= $2 AND c.applies_at < $3"
)

# What one event stands at per dimension: its recorded value plus every
# correction of it. $1 event id, $2 dimension ids.
_EVENT_STANDING_SQL = (
    "SELECT d.dimension_id, "
    "COALESCE((SELECT v.value FROM hyper_meter_event_values v "
    "WHERE v.event_id = $1 AND v.dimension_id = d.dimension_id), 0) "
    "+ COALESCE((SELECT SUM(cv.delta) FROM hyper_meter_corrections c "
    "JOIN hyper_meter_correction_values cv ON cv.correction_id = c.id "
    "WHERE c.corrects_event_id = $1 AND cv.dimension_id = d.dimension_id), 0) "
    "AS standing "
    "FROM unnest($2::int[]) AS d(dimension_id)"
)


# ── Account tree walks ────────────────────────────────────────────────────

# Both recursive walks over hyper_meter_accounts are bounded twice over. The
# table refuses a parent_account_id loop (``Meta.acyclic_parent``), but a loop
# written before that guard existed, or with triggers disabled, must still not
# spin: ``CYCLE`` stops each walk at the first account already on its path and
# marks that row ``is_cycle`` — the readers leave marked rows out, so a loop
# is never counted twice — and the depth predicate stops a merely very long
# chain at the platform's hierarchy bound, the one the guard refuses writes
# past. Real account trees are org → team → user, far below it.
_MAX_ACCOUNT_DEPTH = HIERARCHY_MAX_DEPTH

# One descending walk, shared by every subtree read: hierarchy reports,
# per-child breakdowns, and quota usage. Rows carry the root they were reached
# from, so a single query sums several subtrees at once — including nested ones
# (an org and one of its members both appear as roots when both hold a quota).
# $1 is the text[] of root account ids.
_SUBTREE_CTE = (
    "WITH RECURSIVE subtree(root_account_id, account_id, depth) AS ("
    "  SELECT r, r, 0 FROM unnest($1::text[]) AS t(r) "
    "  UNION ALL "
    "  SELECT s.root_account_id, ma.account_id, s.depth + 1 "
    "  FROM hyper_meter_accounts ma "
    "  JOIN subtree s ON ma.parent_account_id = s.account_id "
    f"  WHERE s.depth < {_MAX_ACCOUNT_DEPTH - 1}"
    ") CYCLE account_id SET is_cycle USING cycle_path "
)

# Ascending walk: the account itself plus every ancestor, nearest first. The
# seed is the literal account id rather than a hyper_meter_accounts row, so an
# account that was never provisioned as a MeterAccount still evaluates its own
# quota (it simply has no ancestors). $1 account id.
_ANCESTOR_CTE = (
    "WITH RECURSIVE chain(account_id, parent_account_id, depth) AS ("
    "  SELECT $1::text, "
    "    (SELECT parent_account_id FROM hyper_meter_accounts WHERE account_id = $1), 0 "
    "  UNION ALL "
    "  SELECT ma.account_id, ma.parent_account_id, c.depth + 1 "
    "  FROM hyper_meter_accounts ma "
    "  JOIN chain c ON ma.account_id = c.parent_account_id "
    f"  WHERE c.depth < {_MAX_ACCOUNT_DEPTH - 1}"
    ") CYCLE account_id SET is_cycle USING cycle_path "
)

# ── MeterEngine ───────────────────────────────────────────────────────────


@dataclass(slots=True)
class _MeterFlusher:
    """Writes the buffer on an interval, on a thread of its own -- a
    :class:`~hyperdjango.periodic.PeriodicPass`.

    Its own thread with its own event loop, rather than a task on a request
    loop, for two reasons. Each native worker thread owns a loop that exists
    only while that worker is serving, so a task on one would stop running
    whenever that worker went idle. And the flush holds a database connection
    for the length of a batch write; on its own thread it takes a connection of
    its own instead of competing for the one a request is using.

    A failed flush is counted (``_meter_flush_failures``), logged and retried
    on the next tick. The ledger has put the failed batch back, keys
    unchanged, so a database blip costs latency on the aggregates, not usage
    data -- and a write that committed before its failure was reported is a
    no-op when it is retried. A tick is not complete (a shard whose thread is
    appending right now spills by itself or is taken next tick); the final
    pass after a stop is, so a stop between ticks still writes what is
    pending -- every shard's rows, waiting for a busy one's lock.
    """

    engine: MeterEngine
    interval: float
    _runner: PeriodicPass = field(init=False)

    def __post_init__(self) -> None:
        self._runner = PeriodicPass(
            name="hyper-meter-flush",
            run=self._tick,
            interval_seconds=self.interval,
            failures=_meter_flush_failures,
            wait_first=True,
            final=self._final,
        )

    def start(self) -> None:
        self._runner.start()

    def stop(self, timeout: float) -> None:
        self._runner.stop(timeout)

    async def _tick(self) -> None:
        await self.engine.flush_buffer(complete=False)

    async def _final(self) -> None:
        await self.engine.flush_buffer(complete=True)


#: Every dimension of one meter ($1) with one account's ($2) usage summed over
#: the ``bucket_size`` ($3) buckets starting in [$4, $5), in dimension order.
#: LEFT JOIN, so a dimension with no usage is a row whose totals are NULL.
_EXPORT_PERIOD_SQL = (
    "SELECT d.name, d.unit, "
    "SUM(a.value_sum) AS total_sum, SUM(a.value_count) AS total_count, "
    "MIN(a.value_min) AS total_min, MAX(a.value_max) AS total_max, "
    "(ARRAY_AGG(a.value_last ORDER BY a.bucket_start DESC))[1] AS total_last "
    "FROM hyper_meter_dimensions d "
    "LEFT JOIN hyper_meter_aggregates a ON a.meter_id = d.meter_id "
    "AND a.dimension_id = d.id AND a.account_id = $2 AND a.bucket_size = $3 "
    "AND a.bucket_start >= $4 AND a.bucket_start < $5 "
    "WHERE d.meter_id = $1 "
    "GROUP BY d.id, d.name, d.unit, d.sort_order "
    "ORDER BY d.sort_order, d.id"
)


def _aggregate_from_totals(
    dimension_name: str, unit: str, row: dict | None
) -> AggregateResult:
    """Build an AggregateResult from one `_subtree_totals` row."""
    if row is None or row["total_sum"] is None:
        return AggregateResult(
            dimension_name, unit, 0.0, 0, None, None, None, Decimal(0)
        )
    return AggregateResult(
        dimension_name=dimension_name,
        unit=unit,
        value_sum=float(row["total_sum"]),
        value_count=int(row["total_count"] or 0),
        value_min=float(row["total_min"]) if row["total_min"] is not None else None,
        value_max=float(row["total_max"]) if row["total_max"] is not None else None,
        value_last=float(row["total_last"]) if row["total_last"] is not None else None,
        exact_sum=row["total_sum"],
    )


def _hook_context(event: _PendingEvent, event_id: int) -> MeterHookContext:
    """What hooks and the signal are told about one committed event."""
    return MeterHookContext(
        meter_name=event.meter_name,
        account_id=event.account_id,
        event_id=event_id,
        dimensions=event.dimension_names,
        tenant=event.tenant,
        timestamp=event.recorded_at,
    )


@dataclass(slots=True)
class _FlushOutcome:
    """What one flush wrote, and the error that stopped it, if one did."""

    written: int = 0
    contexts: list[MeterHookContext] = field(default_factory=list)
    error: BaseException | None = None


class MeterEngine:
    """Multi-dimensional usage metering engine.

    Records events, incrementally aggregates into time buckets,
    and provides query/report/quota APIs.
    """

    def __init__(self, db):
        self.db = db
        # name → the meter row it resolves to, and the accounts known to be
        # active. Both are dropped whole when the metering generation moves
        # (adopt_generation); ``_state_epoch`` counts the drops, so a read
        # that started before one does not put a stale answer back after it.
        self._meter_cache: dict[str, _MeterRef] = {}
        self._account_active: BoundedMap[str, bool] = _active_accounts_map()
        self._state_lock = threading.Lock()
        self._state_epoch = 0
        self._generation = 0
        self._generation_recheck_monotonic = 0.0
        self._state_ttl = float(get_setting("METERING_STATE_TTL_SECONDS"))
        self._dim_cache: dict[
            tuple[int, str], int
        ] = {}  # (meter_id, dim_name) → dim_id
        self._dim_specs: dict[int, DimensionSpec] = {}  # dim_id → spec
        # dim_id → whether it is a counter; decides the value check.
        self._dim_counter: dict[int, bool] = {}
        self._hooks: list[MeterHook] = []
        self._lock = threading.Lock()
        self._buffer_max_events = int(get_setting("METERING_BUFFER_MAX_EVENTS"))
        self._flush_interval = float(get_setting("METERING_FLUSH_INTERVAL_SECONDS"))
        self._settle_grace = float(get_setting("METERING_SETTLE_GRACE_SECONDS"))
        # Every recording thread buffers into a shard of its own (see
        # hyperdjango.ledger), spilling into the shared list once per
        # ``shard_rows`` events. A shard's rows reach the depth backpressure
        # reads at its next spill, so a shard is kept to a sixty-fourth of the
        # soft limit; a limit under 64 events is not sharded at all, and every
        # append then reports the exact depth.
        self._ledger: BufferedLedger[_PendingEvent] = BufferedLedger(
            "meter",
            max_rows=self._buffer_max_events * _HARD_CAP_FACTOR,
            view_factory=_PendingView,
            shard_rows=min(
                SHARD_ROWS_MAX, self._buffer_max_events // _SHARD_SOFT_FRACTION
            ),
            on_dropped=_meter_dropped.inc,
        )
        self._pending = _PendingUsage(self._ledger)
        self._flusher: _MeterFlusher | None = None
        # Whether a flusher exists: the record path reads this bool (an
        # immortal object) rather than the flusher, whose reference count every
        # recording thread would otherwise write.
        self._flusher_started = False
        self._flusher_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        # After a failed flush, an inline backpressure flush is not attempted
        # again until this monotonic instant: a database that is down would
        # otherwise be hit by every request past the soft limit.
        self._inline_flush_after = 0.0
        with _live_engines_lock:
            _live_engines.add(self)

    @property
    def flush_interval(self) -> float:
        """Seconds between background flushes (``METERING_FLUSH_INTERVAL_SECONDS``)."""
        return self._flush_interval

    def pin_process_lifetime(self) -> None:
        """Declare this engine the process's own, and pin it.

        Every metered request calls a method of the one installed engine, and
        a call binds the engine as ``self`` in a new frame — a reference taken
        and dropped on the engine's count, which every recording thread shares:
        ``record_buffered`` awaits ``_front`` and ``_prepare_event`` beneath it,
        and a caller that reads the engine from a module global or a
        middleware attribute takes one more. Measured on a warm engine at
        twenty-four threads, the front lookup alone read at 26-33 % of the
        machine's control with the engine ordinary and 101 % pinned; the whole
        buffered record, 59 % and 92 %.

        Called by what INSTALLS an engine — :func:`set_meter_engine` and
        ``install_organizations`` — never by the constructor, so an engine a
        test builds and drops is freed like any other object. An installed
        engine that is later replaced stays in memory, once per installation.
        Idempotent.
        """
        immortal(self)

    def _ensure_flusher(self) -> _MeterFlusher:
        """Start the background flusher on first buffered event.

        Lazily, so an engine that only ever calls ``record`` — or one built in a
        test that never records — costs no thread.
        """
        with self._flusher_lock:
            flusher = self._flusher
            if flusher is None:
                flusher = self._flusher = _MeterFlusher(self, self._flush_interval)
                flusher.start()
            self._flusher_started = True
            return flusher

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop the flusher, writing whatever is still buffered.

        Register with ``app.on_shutdown(engine.shutdown, after_task_drain=True)``
        — after the task drain, so events a draining task records are in the
        last flush; ``install_organizations`` does it for you. Without it, everything buffered at exit is lost — which is the
        difference between a crash losing up to one flush interval and every
        deployment doing so.
        """
        with self._flusher_lock:
            flusher = self._flusher
            if flusher is None:
                return
            self._flusher = None
            self._flusher_started = False
        flusher.stop(timeout)

    def buffer_depth(self) -> int:
        """Events buffered and not yet written. For tests and diagnostics."""
        return self._ledger.depth()

    async def ensure_tables(self) -> None:
        """Create all metering tables and indexes, from the models.

        A convenience entry point onto the SAME authority ``hyper setup`` uses,
        not a second one: an application that provisions this way and an
        application that runs ``hyper setup`` get identical schemas, because
        both read :data:`METERING_MODELS`.

        Index creation is not swallowed. An index that fails to be created is
        an invariant the database does not have — the idempotency key's
        uniqueness, the tenant partials, the time-ordered scans — and a
        provisioning step that hides that failure leaves the operator believing
        in a schema they do not have.
        """
        # The shared generation table the metering generation is a row of
        # (METERING_GENERATION) comes with them. The auth layer provisions it
        # too; provisioning it here lets an application that meters without
        # sessions record. A table created before a model gained a column —
        # the quota's boundary pair — is repaired additively, before the
        # indexes over it are asked for, rather than left failing on the first
        # quota check that reads it (provision_tables).
        await provision_tables(self.db, [*METERING_MODELS, AuthGeneration])

    def register_hook(self, hook: MeterHook) -> None:
        """Register a downstream hook consumer."""
        with self._lock:
            self._hooks.append(hook)

    # ── Meter Definition ──────────────────────────────────────────────────

    async def define_meter(
        self,
        name: str,
        dimensions: list[DimensionSpec],
        description: str = "",
    ) -> int:
        """Define a meter with its dimensions. Returns meter_id.

        Idempotent: if meter already exists, updates dimensions. A dimension
        type that is not a :class:`DimensionType` is refused here, before
        anything is written: it decides which values the dimension accepts.
        """
        kinds = [DimensionType(dim.dimension_type) for dim in dimensions]
        epoch = self._state_epoch
        # Redefining a meter never changes whether it records: that is
        # set_meter_active's, which raises the metering generation.
        row = await self.db.query_one(
            "INSERT INTO hyper_meters (name, description) VALUES ($1, $2) "
            "ON CONFLICT (name) DO UPDATE SET description = $2, updated_at = NOW() "
            "RETURNING id, is_active",
            name,
            description,
        )
        meter_id = row["id"]
        self._remember_meter(name, _MeterRef(meter_id, row["is_active"]), epoch)

        retyped = False
        for i, (dim, kind) in enumerate(zip(dimensions, kinds, strict=True)):
            # ``was`` is the type the dimension had before this statement (the
            # CTE reads the snapshot the INSERT starts from), None for a new one.
            dim_row = await self.db.query_one(
                "WITH old AS (SELECT dimension_type FROM hyper_meter_dimensions "
                "WHERE meter_id = $1 AND name = $2) "
                "INSERT INTO hyper_meter_dimensions "
                "(meter_id, name, dimension_type, unit, default_agg, sort_order) "
                "VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (meter_id, name) DO UPDATE SET "
                "dimension_type = $3, unit = $4, default_agg = $5, sort_order = $6 "
                "RETURNING id, (SELECT dimension_type FROM old) AS was",
                meter_id,
                dim.name,
                kind.value,
                dim.unit,
                dim.default_agg,
                i,
            )
            dim_id = dim_row["id"]
            if dim_row["was"] is not None and dim_row["was"] != kind.value:
                retyped = True
            self._dim_cache[(meter_id, dim.name)] = dim_id
            self._dim_specs[dim_id] = dim
            self._dim_counter[dim_id] = kind is DimensionType.COUNTER

        # A redefinition can change a dimension from counter to measure; every
        # thread's front copied the old kind, so every front starts over.
        with self._state_lock:
            self._state_epoch = immortal(self._state_epoch + 1)
        if retyped:
            # And every OTHER process's engine holds the old kind too: the
            # metering generation tells them to drop what they resolved.
            await bump_metering_generation(self.db)
        return meter_id

    async def add_dimensions(
        self,
        meter_name: str,
        dimensions: Sequence[DimensionSpec],
    ) -> tuple[str, ...]:
        """Add ``dimensions`` to the defined meter ``meter_name``; the names
        this call added, in the order given.

        For a meter whose dimensions follow a set that grows while the
        service runs — a metric catalog extended by a row, where each new
        code becomes a dimension the first time it is recorded. Only what is
        missing is written: a name this engine has already resolved costs no
        statement, and every other one is ONE insert (``ON CONFLICT DO
        NOTHING``), appended after the meter's last dimension, so two
        processes adding the same name leave one row. Nothing already defined
        moves — its type, unit, aggregation and order stay as they are — so,
        unlike :meth:`define_meter` (a declaration that restates every
        dimension), no thread's cached front is dropped: the dimensions it
        already resolved mean what they meant.

        A name the meter defines with another type is refused
        (:class:`DimensionConflictError`), as is a name given twice or a type
        that is not a :class:`DimensionType`, with nothing written. A meter
        that is not defined is refused (``ValueError``): a meter is declared
        by :meth:`define_meter`, once.

        Inside a transaction open on the engine's database (the usual place:
        the one recording the usage) the addition joins it, and commits or
        rolls back with it. The engine's shared cache learns the new ids only
        after the COMMIT: until then only that transaction sees the rows (its
        own records resolve them from the database), and another thread's
        record finds the dimension undefined rather than taking an id whose
        row it cannot see. On a rollback nothing was published.
        """
        kinds = [DimensionType(dim.dimension_type) for dim in dimensions]
        names = [dim.name for dim in dimensions]
        if len(set(names)) != len(names):
            raise ValueError(
                f"meter {meter_name!r}: a dimension is named twice in one addition"
            )
        meter_id = await self._resolve_meter(meter_name)
        wanted: list[tuple[DimensionSpec, DimensionType]] = []
        for dim, kind in zip(dimensions, kinds, strict=True):
            known_id = self._dim_cache.get((meter_id, dim.name))
            known = None if known_id is None else self._dim_specs.get(known_id)
            if known is None:
                # Not resolved here, or resolved without its type: read it.
                wanted.append((dim, kind))
                continue
            held = DimensionType(known.dimension_type)
            if held is not kind:
                raise DimensionConflictError(
                    f"meter {meter_name!r} already defines dimension "
                    f"{dim.name!r} as a {held.value}, not a {kind.value}; "
                    "adding a dimension never changes one (define_meter "
                    "redefines)"
                )
        if not wanted:
            return ()
        by_name = {dim.name: (dim, kind) for dim, kind in wanted}
        added, stored = await self._write_dimensions(
            meter_name, meter_id, wanted, by_name
        )
        # Published to the engine's shared cache only once the rows are
        # visible to everyone: inside a caller's transaction, after its
        # COMMIT (a rollback drops the publication with the rows). Published
        # before, another thread's record would take an id whose row it
        # cannot see — blocking on the foreign key until the COMMIT, and
        # after a rollback carrying a dead id in its buffered batch forever.
        published = tuple(
            (
                row,
                DimensionSpec(
                    row.name,
                    by_name[row.name][1].value,
                    row.unit,
                    row.default_agg,
                ),
            )
            for row in stored
        )
        await self.db.defer_effect(
            lambda: self._publish_dimensions(meter_id, published)
        )
        return tuple(name for name in names if name in added)

    def _publish_dimensions(
        self,
        meter_id: int,
        stored: tuple[tuple[_StoredDimension, DimensionSpec], ...],
    ) -> None:
        """Put committed dimensions in what every thread of this engine
        resolves from. Each is the dimension as STORED (a name that was
        already defined keeps its own unit and aggregation, whatever the
        adding call asked for)."""
        for row, spec in stored:
            self._dim_cache[(meter_id, row.name)] = row.id
            self._dim_counter[row.id] = (
                DimensionType(spec.dimension_type) is DimensionType.COUNTER
            )
            self._dim_specs[row.id] = spec

    async def _write_dimensions(
        self,
        meter_name: str,
        meter_id: int,
        wanted: list[tuple[DimensionSpec, DimensionType]],
        by_name: dict[str, tuple[DimensionSpec, DimensionType]],
    ) -> tuple[frozenset[str], tuple[_StoredDimension, ...]]:
        """:meth:`add_dimensions`' write: the missing names inserted and every
        wanted name read back — the names this call inserted, and each wanted
        dimension as stored — in one transaction of its own: a conflict read
        back after the insert (a racer that added the name with another type
        first) rolls the whole addition back, so a refused call leaves nothing
        written."""
        conn = self.db
        async with conn.transaction():
            added_rows = await conn.query(
                "INSERT INTO hyper_meter_dimensions "
                "(meter_id, name, dimension_type, unit, default_agg, sort_order) "
                "SELECT $1, d.name, d.kind, d.unit, d.agg, "
                "COALESCE((SELECT MAX(sort_order) FROM hyper_meter_dimensions "
                "WHERE meter_id = $1), -1) + d.ord "
                "FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) "
                "WITH ORDINALITY AS d(name, kind, unit, agg, ord) "
                "ON CONFLICT (meter_id, name) DO NOTHING RETURNING name",
                meter_id,
                [dim.name for dim, _ in wanted],
                [kind.value for _, kind in wanted],
                [dim.unit for dim, _ in wanted],
                [dim.default_agg for dim, _ in wanted],
            )
            stored = await conn.query(
                "SELECT id, name, dimension_type, unit, default_agg "
                "FROM hyper_meter_dimensions "
                "WHERE meter_id = $1 AND name = ANY($2::text[])",
                meter_id,
                [dim.name for dim, _ in wanted],
            )
            for row in stored:
                dim, kind = by_name[row["name"]]
                held = DimensionType(row["dimension_type"])
                if held is not kind:
                    raise DimensionConflictError(
                        f"meter {meter_name!r} already defines dimension "
                        f"{dim.name!r} as a {held.value}, not a {kind.value}; "
                        "adding a dimension never changes one (define_meter "
                        "redefines)"
                    )
        return (
            frozenset(row["name"] for row in added_rows),
            tuple(
                _StoredDimension(
                    row["id"], row["name"], row["unit"], row["default_agg"]
                )
                for row in stored
            ),
        )

    async def _resolve_meter(self, meter_name: str) -> int:
        """Get meter_id, using cache or DB lookup."""
        return (await self._meter_ref(meter_name)).id

    async def _meter_ref(self, meter_name: str) -> _MeterRef:
        """The meter ``meter_name`` names — id and whether it records — from
        this engine's cache, or read once and remembered."""
        ref = self._meter_cache.get(meter_name)
        if ref is not None:
            return ref
        epoch = self._state_epoch
        row = await self.db.query_one(
            "SELECT id, is_active FROM hyper_meters WHERE name = $1", meter_name
        )
        if row is None:
            raise ValueError(f"Meter not found: {meter_name}")
        ref = _MeterRef(row["id"], row["is_active"])
        self._remember_meter(meter_name, ref, epoch)
        return ref

    def _remember_meter(self, meter_name: str, ref: _MeterRef, epoch: int) -> None:
        """Cache ``ref`` unless the cached states were dropped since ``epoch``
        — a row read before a generation moved may describe the old state."""
        with self._state_lock:
            if self._state_epoch == epoch:
                self._meter_cache[meter_name] = ref

    async def _account_is_active(self, account_id: str) -> bool:
        """Whether ``account_id`` may record, from this engine's cache or read.

        An account that was never provisioned is active: recording does not
        require a registry row. Only "active" is remembered. A deactivated
        account is read again on each record it is refused — which keeps
        re-activation free: provisioning an account back is the one-statement
        upsert every organization write makes, and an engine holding no
        cached "deactivated" needs no generation to hear of it. Deactivation
        is what raises the generation, to drop the cached "active".
        """
        if account_id in self._account_active:
            return True
        epoch = self._state_epoch
        value = await self.db.query_val(
            "SELECT is_active FROM hyper_meter_accounts WHERE account_id = $1",
            account_id,
        )
        if value is False:
            return False
        with self._state_lock:
            if self._state_epoch == epoch:
                self._account_active[account_id] = True
        return True

    def adopt_generation(self, value: int) -> None:
        """Adopt a committed metering generation: past the one this engine
        holds, every cached meter, account and dimension state is dropped and
        re-read on its next use (a dimension another process redefined from
        counter to gauge must not keep its old kind here). Forward only."""
        with self._state_lock:
            if value <= self._generation:
                return
            self._generation = value
            # Pinned: every record compares its thread's front against it.
            self._state_epoch = immortal(self._state_epoch + 1)
            self._meter_cache = {}
            self._account_active = _active_accounts_map()
            self._dim_cache = {}
            self._dim_specs = {}
            self._dim_counter = {}

    async def _refresh_generation(self) -> None:
        """Read the shared metering generation, at most once per
        ``METERING_STATE_TTL_SECONDS``, and adopt it.

        The bound on how long a change made in another process goes unseen
        here. A failed read keeps the states this engine holds until the next
        window rather than failing the record: a buffered record needs no
        database, and an outage must not turn every metered request into an
        error.
        """
        now = time.monotonic()
        if now < self._generation_recheck_monotonic:
            return
        self._generation_recheck_monotonic = now + self._state_ttl
        try:
            value = await read_named_generation(self.db, METERING_GENERATION)
        # blind-except: the read only refreshes a cache. A database that cannot
        # answer leaves the cached states in force for one more window, logged;
        # the record itself does not depend on the database.
        except Exception:
            _logger.exception("metering generation read failed; keeping cached states")
            return
        self.adopt_generation(value)

    async def set_meter_active(self, meter_name: str, active: bool) -> None:
        """Activate or deactivate a meter, in every process.

        A deactivated meter keeps its dimensions, events and aggregates and
        answers every read; ``record`` and ``record_buffered`` refuse it with
        :class:`MeterInactiveError`. The flag and the metering generation are
        written in one transaction, so this process stops recording as soon
        as it commits and every other within ``METERING_STATE_TTL_SECONDS``.
        """
        async with self.db.transaction():
            changed = await (
                authority_objects(Meter, MeterEngine)
                .using(self.db)
                .filter(name=meter_name, is_active=not active)
                .update(is_active=active)
            )
            if changed:
                await bump_metering_generation(self.db)
            elif (
                not await Meter.objects.using(self.db).filter(name=meter_name).exists()
            ):
                raise ValueError(f"Meter not found: {meter_name}")

    async def set_account_active(self, account_id: str, active: bool) -> None:
        """Activate or deactivate a provisioned account, in every process.

        The account's rows and history stay; ``record`` and
        ``record_buffered`` refuse a deactivated account with
        :class:`MeterInactiveError`. Written with the metering generation in
        one transaction, like :meth:`set_meter_active`. An account id with no
        registry row is refused: there is nothing to deactivate.
        """
        async with self.db.transaction():
            changed = await (
                authority_objects(MeterAccount, MeterEngine)
                .using(self.db)
                .filter(account_id=account_id, is_active=not active)
                .update(is_active=active)
            )
            if changed:
                await bump_metering_generation(self.db)
            elif (
                not await MeterAccount.objects.using(self.db)
                .filter(account_id=account_id)
                .exists()
            ):
                raise ValueError(f"Meter account not provisioned: {account_id}")

    async def _resolve_dimension(self, meter_id: int, dim_name: str) -> int:
        """Get dimension_id, using cache or DB lookup."""
        dim_id, _ = await self._resolve_dimension_kind(meter_id, dim_name)
        return dim_id

    async def _resolve_dimension_kind(
        self, meter_id: int, dim_name: str
    ) -> tuple[int, bool]:
        """A dimension's id and whether it is a counter, from the shared cache
        or the database."""
        key = (meter_id, dim_name)
        cached = self._dim_cache.get(key)
        # Two reads: a generation adopted between them (adopt_generation
        # replaces both maps) leaves the kind unknown, and it is read again.
        counter = None if cached is None else self._dim_counter.get(cached)
        if cached is not None and counter is not None:
            return cached, counter
        row = await self.db.query_one(
            "SELECT id, dimension_type FROM hyper_meter_dimensions "
            "WHERE meter_id = $1 AND name = $2",
            meter_id,
            dim_name,
        )
        if row is None:
            raise ValueError(f"Dimension not found: {dim_name} on meter {meter_id}")
        dim_id = row["id"]
        counter = DimensionType(row["dimension_type"]) is DimensionType.COUNTER
        # Read inside a transaction, the row may be that transaction's own and
        # not yet committed (an add_dimensions earlier in it): the shared
        # cache learns it after the COMMIT, never before.
        await self.db.defer_effect(lambda: self._cache_dimension(key, dim_id, counter))
        return dim_id, counter

    def _cache_dimension(
        self, key: tuple[int, str], dim_id: int, counter: bool
    ) -> None:
        self._dim_counter[dim_id] = counter
        self._dim_cache[key] = dim_id

    # ── This thread's front ───────────────────────────────────────────────

    async def _front(self) -> _EngineFront:
        """This thread's front of this engine, current.

        Current means: it belongs to the engine's epoch, and the metering
        generation's re-read is not yet due. The common record touches only
        this thread's objects and one pinned int.
        """
        fronts = _tls_get(_ENGINE_FRONT_SLOT)
        front = fronts.get(self) if fronts is not None else None
        if (
            front is not None
            and front.epoch == self._state_epoch
            and time.monotonic() < front.recheck_monotonic
        ):
            return front
        return await self._renew_front(fronts, front)

    async def _renew_front(
        self,
        fronts: dict[MeterEngine, _EngineFront] | None,
        front: _EngineFront | None,
    ) -> _EngineFront:
        """Re-read the generation when it is due (once per window for the
        whole engine, as before), then start this thread's front over if the
        engine's epoch moved, and take the engine's next re-read instant."""
        await self._refresh_generation()
        epoch = self._state_epoch
        if fronts is None:
            fronts = {}
            _tls_set(_ENGINE_FRONT_SLOT, fronts)
        if front is None or front.epoch != epoch:
            front = _EngineFront(
                epoch, self._ledger.shard(), self._buffer_max_events + 0
            )
            fronts[self] = front
        # `+ 0.0`: this thread's own float, compared on every record.
        front.recheck_monotonic = self._generation_recheck_monotonic + 0.0
        return front

    async def _front_meter(self, front: _EngineFront, meter_name: str) -> _MeterRef:
        """Resolve a meter through the engine and keep this thread's copy.

        Kept only if the engine's epoch did not move while it was resolved: a
        resolution that straddles a drop may describe the old state, and a
        front labelled with the new epoch would serve it until the next drop.
        """
        epoch = self._state_epoch
        ref = await self._meter_ref(meter_name)
        own = _MeterRef(ref.id + 0, ref.is_active)
        if front.epoch == epoch and self._state_epoch == epoch:
            front.meters[meter_name] = own
        return own

    async def _front_account(self, front: _EngineFront, account_id: str) -> bool:
        """Whether the account may record, through the engine; an active
        answer is kept in this thread's front (bounded like the engine's)."""
        epoch = self._state_epoch
        if not await self._account_is_active(account_id):
            return False
        if front.epoch == epoch and self._state_epoch == epoch:
            front.accounts[account_id] = True
        return True

    async def _front_dimension(
        self, front: _EngineFront, meter_id: int, dim_name: str
    ) -> tuple[int, bool]:
        """A dimension's id and whether it is a counter, through the engine,
        kept in this thread's front."""
        epoch = self._state_epoch
        dim_id, counter = await self._resolve_dimension_kind(meter_id, dim_name)
        known = (dim_id + 0, counter)
        # Kept in the front only once published to the shared cache — i.e.
        # committed; a row read inside an open transaction may yet roll back.
        if (
            front.epoch == epoch
            and self._state_epoch == epoch
            and (meter_id, dim_name) in self._dim_cache
        ):
            front.dimensions[(meter_id, dim_name)] = known
        return known

    # ── Event Recording ───────────────────────────────────────────────────

    async def _prepare_event(
        self,
        meter_name: str,
        account_id: str,
        dimensions: dict[str, MeterValue],
        tenant: TenantRef | None,
        recorded_at: datetime | None,
        front: _EngineFront | None = None,
    ) -> _PendingEvent:
        """Resolve, validate and stamp one event. Nothing is buffered or
        written until every value has passed.

        Each value is checked by the validation engine against what its
        dimension is: finite, within :data:`METER_VALUE_LIMIT`, at most
        :data:`METER_VALUE_MAX_PLACES` decimal places, and — for a counter —
        not negative. A counter that could go negative would reduce a bill;
        one NaN would make every sum it reached NaN for good, and a NaN total
        compares false against every quota limit.

        A deactivated meter or account is refused first, by name
        (:class:`MeterInactiveError`), from the states this engine caches —
        which the metering generation keeps current across processes.

        The tenant is ``tenant`` when the caller named one, else the active
        one (None outside every tenant) — kept as the reference, its kind
        with its id.
        """
        if tenant is None:
            tenant = get_tenant()
        at = (
            _utc_now()
            if recorded_at is None
            else utc_instant(recorded_at, "recorded_at")
        )

        if front is None:
            front = await self._front()
        meter = front.meters.get(meter_name)
        if meter is None:
            meter = await self._front_meter(front, meter_name)
        if not meter.is_active:
            raise MeterInactiveError("meter", meter_name)
        if account_id not in front.accounts and not await self._front_account(
            front, account_id
        ):
            raise MeterInactiveError("account", account_id)
        meter_id = meter.id
        resolved: list[tuple[int, MeterValue, bool]] = []
        for dim_name, value in dimensions.items():
            known = front.dimensions.get((meter_id, dim_name))
            if known is None:
                known = await self._front_dimension(front, meter_id, dim_name)
            dim_id, counter = known
            refusal = refuse_number(
                value,
                ge=0 if counter else None,
                abs_lt=METER_VALUE_LIMIT,
                max_places=METER_VALUE_MAX_PLACES,
            )
            if refusal is not None:
                kind = "counter" if counter else "measure"
                raise MeterValueError(
                    f"meter {meter_name!r} {kind} dimension {dim_name!r} refuses "
                    f"{value!r}: {refusal.message}"
                )
            resolved.append((dim_id, value, counter))
        # Sorted by dimension id so every writer inserts values, and so takes
        # locks, in one order.
        resolved.sort(key=lambda p: p[0])
        # The pending-usage keys, named here, outside any lock: the bucket
        # starts are the same for every dimension of the event, and for every
        # event this thread records in the same UTC hour.
        starts_from = front.starts_from
        if starts_from is not None and starts_from <= at < front.starts_until:
            starts = front.starts
        else:
            starts = _front_bucket_starts(front, at)
        known_keys = front.keys
        pending_list: list[tuple[_PendingKey, float]] = []
        for dim_id, value, _counter in resolved:
            ident = (meter_id, dim_id, account_id)
            keys = known_keys.get(ident)
            if keys is None:
                keys = _front_pending_keys(front, ident, starts)
            amount = float(value)
            for key in keys:
                pending_list.append((key, amount))
        pending = tuple(pending_list)
        return _PendingEvent(
            meter_id,
            account_id,
            tenant,
            tuple(resolved),
            meter_name,
            dict(dimensions),
            at,
            pending,
        )

    async def _write_events(
        self, entries: list[LedgerEntry[_PendingEvent]]
    ) -> tuple[list[tuple[LedgerEntry[_PendingEvent], int]], int]:
        """Write a batch in one statement. Returns the entries actually
        inserted with their event ids, and the aggregate rows touched.

        An entry whose key is already stored — a retry of a batch that
        committed, or a caller's key used twice — is not in the result and
        contributed nothing to any aggregate.
        """
        seen: set[tuple[int, str, str]] = set()
        unique: list[LedgerEntry[_PendingEvent]] = []
        for entry in entries:
            ident = (entry.row.meter_id, entry.row.account_id, entry.key)
            if ident not in seen:
                seen.add(ident)
                unique.append(entry)

        positions: list[int] = []
        dim_ids: list[int] = []
        values: list[str] = []
        counters: list[bool] = []
        for n, entry in enumerate(unique, start=1):
            for dim_id, value, counter in entry.row.dimensions:
                positions.append(n)
                dim_ids.append(dim_id)
                values.append(_value_text(value))
                counters.append(counter)

        rows = await self.db.query(
            _WRITE_EVENTS_SQL,
            [e.row.meter_id for e in unique],
            [e.row.account_id for e in unique],
            [None if e.row.tenant is None else e.row.tenant.tenant_id for e in unique],
            [e.key for e in unique],
            [e.row.recorded_at for e in unique],
            positions,
            dim_ids,
            values,
            counters,
            [None if e.row.tenant is None else e.row.tenant.kind.value for e in unique],
        )
        inserted = [(unique[row["n"] - 1], row["id"]) for row in rows]
        aggregates = int(rows[0]["aggregates"]) if rows else 0
        return inserted, aggregates

    async def _announce(self, contexts: list[MeterHookContext]) -> None:
        """Hooks and the signal, for committed events, in order.

        Never under the flush lock: a hook may query (the quota hook does), and
        a slow consumer must not stall the next flush.
        """
        if not contexts:
            return
        for hook in self._hooks:
            await announce_to_hook(
                hook, lambda h=hook: h.on_events(contexts), "on_events"
            )
        for ctx in contexts:
            responses = await meter_event_recorded.send_robust(sender=self, ctx=ctx)
            log_robust_responses(responses, "meter_event_recorded")

    async def record(
        self,
        meter_name: str,
        account_id: str,
        dimensions: dict[str, MeterValue],
        tenant: TenantRef | None = None,
        idempotency_key: str | None = None,
        recorded_at: datetime | None = None,
    ) -> int | None:
        """Record a multi-dimensional event now. Returns the new event_id.

        One statement inserts the event, its dimension values and every bucket
        aggregate, so the whole record lands or none of it does. It is the same
        statement the buffered flush runs, for a batch of one.

        Returns ``None`` when ``idempotency_key`` matches an event already
        recorded for this account on this meter (the duplicate is a no-op).
        Callers can distinguish "recorded" from "deduplicated" with
        ``if event_id is not None:`` — the result is never a sentinel like
        ``-1`` that would read as a truthy, usable id. Without a key the engine
        assigns one, so every stored event has one.

        ``recorded_at`` is when the usage happened, timezone-aware; now by
        default. It decides the event's buckets, so usage reported late lands in
        the period it belongs to.

        Raises :class:`MeterValueError` for a value its dimension refuses, and
        :class:`MeterInactiveError` for a deactivated meter or account.

        Inside a caller's transaction the write joins that transaction, and the
        hooks and ``meter_event_recorded`` wait for its COMMIT (they are
        dropped with a rollback): an announcement of an event that was then
        rolled back would describe usage that never existed.
        """
        event = await self._prepare_event(
            meter_name, account_id, dimensions, tenant, recorded_at
        )
        key = idempotency_key or self._ledger.new_key()
        inserted, aggregates = await self._write_events([LedgerEntry(key, event)])
        if not inserted:
            return None
        _meter_aggregates_written.inc(aggregates)
        event_id = inserted[0][1]
        contexts = [_hook_context(event, event_id)]
        await self.db.defer_effect(lambda: self._announce(contexts))
        return event_id

    # ── Write-behind recording ────────────────────────────────────────────

    async def record_buffered(
        self,
        meter_name: str,
        account_id: str,
        dimensions: dict[str, MeterValue],
        tenant: TenantRef | None = None,
        idempotency_key: str | None = None,
        recorded_at: datetime | None = None,
    ) -> None:
        """Record an event without writing it yet.

        The per-request counterpart to :meth:`record`. It returns as soon as the
        event is in memory; a background flusher writes batches of events, and
        each batch touches every aggregate row once however many of its events
        landed there — so the row that every request from one account contends
        for is updated once per flush instead of once per request.

        Every buffered event carries an idempotency key — ``idempotency_key``
        when given, otherwise one the engine's ledger assigns — and keeps it
        until it is written. A flush that fails puts its events back; a flush
        that committed but reported a failure is retried and finds every key
        already stored, so the usage is counted exactly once either way.

        Values are validated here, before anything is buffered; a refused value
        raises :class:`MeterValueError` at the call, not later in a flush where
        it would fail a batch of other accounts' usage. A deactivated meter or
        account raises :class:`MeterInactiveError` here too.

        Hooks and the ``meter_event_recorded`` signal fire after the flush that
        wrote the event commits, once per event, outside the flush lock.

        The durability trade is explicit: an event buffered when the process
        dies is lost. It is bounded by ``METERING_FLUSH_INTERVAL_SECONDS``, and the
        shutdown hook flushes, so the exposure is a crash rather than a
        deployment. An application that cannot accept it uses :meth:`record`.

        Backpressure: past ``METERING_BUFFER_MAX_EVENTS`` the caller helps drain
        — it flushes inline when no flush is running, or waits a bounded time
        for the running one. Past ten times that depth (only reachable when the
        database has refused every flush for that long) the oldest events are
        dropped and counted in ``hyperdjango_metering_dropped_total``; the log
        says so once per outage.
        """
        # Everything the common record reads is this thread's: its front, its
        # shard of the ledger, its copy of the backpressure depth.
        front = await self._front()
        event = await self._prepare_event(
            meter_name, account_id, dimensions, tenant, recorded_at, front
        )
        shard = front.shard
        if shard is not None:
            depth = shard.append(event, idempotency_key or None)
        else:
            depth = self._ledger.append(event, idempotency_key or None)
        _meter_events_buffered.inc()
        if not self._flusher_started:
            self._ensure_flusher()
        if depth >= front.buffer_max:
            _meter_backpressure_total.inc()
            await self._relieve_backpressure()

    async def _relieve_backpressure(self) -> None:
        """Help the buffer drain, for a bounded time. Never raises.

        Not inside a caller's transaction: a flush there would ride that
        transaction, and a rollback of it would destroy a batch the ledger had
        already settled as written.
        """
        if self.db.in_transaction():
            return
        for _ in range(_BACKPRESSURE_MAX_YIELDS):
            if time.monotonic() < self._inline_flush_after:
                return
            if self._flush_lock.acquire(blocking=False):
                try:
                    outcome = await self._flush_locked(complete=False)
                finally:
                    self._flush_lock.release()
                await self._announce(outcome.contexts)
                if outcome.error is not None:
                    _meter_flush_failures.inc()
                    _logger.error(
                        "inline meter flush failed ({err}); the events stay "
                        "buffered for the background flusher",
                        err=outcome.error,
                    )
                return
            await asyncio.sleep(_BACKPRESSURE_YIELD_SECONDS)
            if self._ledger.depth() < self._buffer_max_events:
                return

    async def _acquire_flush_lock(self) -> None:
        """Take the flush lock without blocking the event loop, or raise.

        The running flush may be a coroutine on this very loop, so blocking
        the thread on the lock would stop the flush that holds it.
        """
        deadline = time.monotonic() + _FLUSH_LOCK_WAIT_SECONDS
        while not self._flush_lock.acquire(blocking=False):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"meter flush lock not released within "
                    f"{_FLUSH_LOCK_WAIT_SECONDS}s; a flush is stuck"
                )
            await asyncio.sleep(_FLUSH_LOCK_POLL_SECONDS)

    async def flush_buffer(self, *, wait: bool = True, complete: bool = True) -> int:
        """Write everything buffered. Returns the number of events written.

        ``complete=False`` (the background flusher's tick) leaves the rows of a
        thread that is appending at that instant in its shard, for its own
        spill or the next flush, rather than waiting for its lock; the default
        writes every event recorded before the call.

        Only one flush runs at a time: two batch writers against the same
        aggregate rows contend for exactly the locks this design exists to stop
        contending on. With ``wait=False`` a caller that finds a flush running
        returns 0 and lets it do the work; ``wait=True``, the default, waits for
        it (bounded) and then flushes, so the buffer is empty when this returns.

        A write that fails leaves its events buffered (the ledger puts them
        back) and the exception propagates after the batches that did commit
        are announced. Refused inside a caller's transaction, for the reason
        :meth:`_relieve_backpressure` gives.
        """
        if self.db.in_transaction():
            raise RuntimeError(
                "flush_buffer inside a transaction: a rollback of that "
                "transaction would destroy events the flush reported written"
            )
        if wait:
            await self._acquire_flush_lock()
        elif not self._flush_lock.acquire(blocking=False):
            return 0
        try:
            outcome = await self._flush_locked(complete=complete)
        finally:
            self._flush_lock.release()
        await self._announce(outcome.contexts)
        if outcome.error is not None:
            raise outcome.error
        return outcome.written

    async def _flush_locked(self, *, complete: bool = True) -> _FlushOutcome:
        """The flush itself. Caller holds ``_flush_lock``. ``complete`` is
        :meth:`BufferedLedger.take`'s.

        Writes batches of up to ``_FLUSH_BATCH_EVENTS`` until the buffer is
        empty or a write fails. Each batch is one statement: events, values and
        the aggregates of the events actually inserted.
        """
        outcome = _FlushOutcome()

        async def persist(entries: list[LedgerEntry[_PendingEvent]]) -> None:
            inserted, aggregates = await self._write_events(entries)
            _meter_events_flushed.inc(len(inserted))
            _meter_aggregates_written.inc(aggregates)
            outcome.written += len(inserted)
            outcome.contexts.extend(
                _hook_context(entry.row, event_id) for entry, event_id in inserted
            )

        # As many batches as the buffer held when the flush began, plus one:
        # a flush that chased events recorded while it ran would never finish
        # under sustained load. Those events are the next flush's.
        rounds = self._ledger.depth() // _FLUSH_BATCH_EVENTS + 1
        for _ in range(rounds):
            try:
                batch = await self._ledger.flush(
                    persist, limit=_FLUSH_BATCH_EVENTS, complete=complete
                )
            # blind-except: not swallowed — the ledger has put the batch back,
            # and the error is returned to the caller, which raises it (a flush
            # someone waits on) or logs and counts it (backpressure). Caught
            # here only so the batches that DID commit are still announced.
            except Exception as exc:
                self._inline_flush_after = time.monotonic() + self._flush_interval
                outcome.error = exc
                return outcome
            if not batch:
                break
        return outcome

    async def flush_before_read(self, window_end: datetime) -> None:
        """Make every event of a window durable before it is read, or refuse.

        For a read whose answer is final — a period close. Two parts:

        - The window must be settled: its end at least one flush interval plus
          ``METERING_SETTLE_GRACE_SECONDS`` in the past. Events recorded in THIS
          process are flushed below, but another process's buffer is written on
          that process's own interval and cannot be reached from here; a window
          that ends later than the horizon may still have usage in flight, so
          it is refused with :class:`WindowNotSettledError` rather than read
          short.
        - This process's buffer is flushed, waiting for a running flush; a
          failed flush raises and the read does not happen.

        Usage that still arrives for a settled window — a process whose flushes
        failed for longer than the grace — lands in the aggregates like any
        other; a re-close of the window finds it and bills the difference as
        an adjustment line.
        """
        end = utc_instant(window_end, "window_end")
        horizon = _utc_now() - timedelta(
            seconds=self._flush_interval + self._settle_grace
        )
        if end > horizon:
            raise WindowNotSettledError(
                f"window ending {end.isoformat()} is not settled: usage for it "
                f"may still be buffered; windows ending at or before "
                f"{horizon.isoformat()} can be read (one flush interval of "
                f"{self._flush_interval}s plus METERING_SETTLE_GRACE_SECONDS of "
                f"{self._settle_grace}s)"
            )
        await self.flush_buffer()

    # ── Querying ──────────────────────────────────────────────────────────

    async def query(
        self,
        meter_name: str,
        account_id: str,
        dimension_name: str,
        period: str,
        start: datetime,
        end: datetime,
    ) -> AggregateResult:
        """Query aggregated usage for a single dimension."""
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)

        row = await self.db.query_one(
            "SELECT SUM(value_sum) AS s, SUM(value_count) AS c, "
            "MIN(value_min) AS mn, MAX(value_max) AS mx, "
            "(ARRAY_AGG(value_last ORDER BY bucket_start DESC))[1] AS lst "
            "FROM hyper_meter_aggregates "
            "WHERE meter_id = $1 AND dimension_id = $2 AND account_id = $3 "
            "AND bucket_size = $4 AND bucket_start >= $5 AND bucket_start < $6",
            meter_id,
            dim_id,
            account_id,
            period,
            start,
            end,
        )

        # Get unit from dim spec or DB
        spec = self._dim_specs.get(dim_id)
        unit = spec.unit if spec else ""

        if row is None or row["s"] is None:
            return AggregateResult(
                dimension_name, unit, 0.0, 0, None, None, None, Decimal(0)
            )

        return AggregateResult(
            dimension_name=dimension_name,
            unit=unit,
            value_sum=float(row["s"]),
            value_count=int(row["c"] or 0),
            value_min=float(row["mn"]) if row["mn"] is not None else None,
            value_max=float(row["mx"]) if row["mx"] is not None else None,
            value_last=float(row["lst"]) if row["lst"] is not None else None,
            exact_sum=row["s"],
        )

    async def query_multi(
        self,
        meter_name: str,
        account_id: str,
        dimension_names: list[str],
        period: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, AggregateResult]:
        """Query aggregated usage for multiple dimensions."""
        results: dict[str, AggregateResult] = {}
        for dim_name in dimension_names:
            results[dim_name] = await self.query(
                meter_name, account_id, dim_name, period, start, end
            )
        return results

    def _unit_for(self, dim_id: int) -> str:
        spec = self._dim_specs.get(dim_id)
        return spec.unit if spec else ""

    async def dimension_unit(self, meter_name: str, dimension_name: str) -> str:
        """The unit a dimension was declared with (``"tokens"``, ``"bytes"``).

        From the definition this process made when it has one, else from the
        dimension's row: a process that caps a meter another process declared
        still names the unit its quota is counted in.
        """
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)
        spec = self._dim_specs.get(dim_id)
        if spec is not None:
            return spec.unit
        row = await self.db.query_one(
            "SELECT unit FROM hyper_meter_dimensions WHERE id = $1", dim_id
        )
        return "" if row is None else row["unit"]

    async def _subtree_totals(
        self,
        meter_id: int,
        dim_id: int,
        roots: list[str],
        period: str,
        bucket_filter: str,
        *bucket_params,
    ) -> dict[str, dict]:
        """Sum one dimension over each root's entire subtree, in ONE query.

        The only place a subtree usage number is read: hierarchy reports,
        per-child breakdowns, and quota evaluation all land here, so there is a
        single definition of "usage for this account and everything under it".

        ``bucket_filter`` is a SQL predicate over the ``a.bucket_start`` column
        (parameters continue at ``$5``). It is built from module constants and
        the whitelisted ``_BUCKET_TRUNCATE`` mapping — never from caller text.

        Returns ``{root_account_id: row}`` for the roots that have any usage;
        a root with no rows is absent.
        """
        if not roots:
            return {}
        rows = await self.db.query(
            _SUBTREE_CTE + "SELECT s.root_account_id AS root, "
            "SUM(a.value_sum) AS total_sum, SUM(a.value_count) AS total_count, "
            "MIN(a.value_min) AS total_min, MAX(a.value_max) AS total_max, "
            "(ARRAY_AGG(a.value_last ORDER BY a.bucket_start DESC))[1] AS total_last "
            "FROM hyper_meter_aggregates a "
            "JOIN subtree s ON s.account_id = a.account_id AND NOT s.is_cycle "
            "WHERE a.meter_id = $2 AND a.dimension_id = $3 AND a.bucket_size = $4 "
            f"AND {bucket_filter} "
            "GROUP BY s.root_account_id",
            roots,
            meter_id,
            dim_id,
            period,
            *bucket_params,
        )
        return {row["root"]: row for row in rows}

    async def account_lineage(self, account_id: str) -> AccountLineage:
        """The accounts above and below ``account_id`` — two queries over the
        same walks the quota chain and the subtree sums use."""
        up = await self.db.query(
            _ANCESTOR_CTE + "SELECT account_id FROM chain "
            "WHERE depth > 0 AND NOT is_cycle ORDER BY depth",
            account_id,
        )
        down = await self.db.query(
            _SUBTREE_CTE + "SELECT account_id FROM subtree "
            "WHERE depth > 0 AND NOT is_cycle ORDER BY account_id",
            [account_id],
        )
        return AccountLineage(
            account_id=account_id,
            ancestors=tuple(row["account_id"] for row in up),
            descendants=tuple(row["account_id"] for row in down),
        )

    async def query_hierarchy(
        self,
        meter_name: str,
        root_account_id: str,
        dimension_name: str,
        period: str,
        start: datetime,
        end: datetime,
    ) -> AggregateResult:
        """Query aggregated usage across an account hierarchy (recursive CTE).

        One query (plus cached meter/dimension resolution).
        """
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)

        totals = await self._subtree_totals(
            meter_id,
            dim_id,
            [root_account_id],
            period,
            "a.bucket_start >= $5 AND a.bucket_start < $6",
            start,
            end,
        )
        return _aggregate_from_totals(
            dimension_name, self._unit_for(dim_id), totals.get(root_account_id)
        )

    async def query_children(
        self,
        meter_name: str,
        parent_account_id: str,
        dimension_name: str,
        period: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, AggregateResult]:
        """Per-direct-child usage breakdown under one parent account.

        Each direct child of ``parent_account_id`` maps to the sum over that
        child's OWN subtree, so a member row in an organization dashboard
        includes anything nested below that member. The parent's own directly
        recorded usage is not included — ``query_hierarchy`` gives that total.
        Children with no usage in the window are present with a zero result.

        Two queries: the direct-child list, then one grouped subtree sum for
        all children at once (one query when the parent has no children).

        The child list is one bounded read: a parent with more direct children
        than ``REQUEST_MAX_LIMIT`` is refused with ``ListingTooLargeError``
        naming the parent, never answered with a partial breakdown that looks
        complete — and never read whole, which let one large organization
        decide how much memory a dashboard request takes.
        """
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)

        child_rows = await (
            MeterAccount.objects.using(self.db)
            .filter(parent_account_id=parent_account_id)
            .order_by("account_id")
            .values("account_id")
            .all_within(
                max_limit(), what=f"the children of meter account {parent_account_id!r}"
            )
        )
        children = [row["account_id"] for row in child_rows]
        totals = await self._subtree_totals(
            meter_id,
            dim_id,
            children,
            period,
            "a.bucket_start >= $5 AND a.bucket_start < $6",
            start,
            end,
        )
        unit = self._unit_for(dim_id)
        return {
            child: _aggregate_from_totals(dimension_name, unit, totals.get(child))
            for child in children
        }

    # ── Quotas ────────────────────────────────────────────────────────────

    async def set_quota(
        self,
        account_id: str,
        meter_name: str,
        dimension_name: str,
        period: str,
        limit_value: float,
        action: str = "warn",
        *,
        valid_until: datetime | None = None,
        next_limit_value: float | None = None,
        next_action: str | None = None,
        db=None,
        source: QuotaSource = QuotaSource.APP,
    ) -> bool:
        """Set a usage quota for an account on a specific dimension.

        ``limit_value``/``action`` hold until ``valid_until`` (for good when it
        is None); from that instant ``next_limit_value``/``next_action`` hold
        instead — the cap that follows a bounded decision, applied by
        :meth:`check_quota` at the boundary itself, with no job. The next pair
        is given together or not at all, and a boundary needs one. Every call
        replaces all of it: a quota set without a boundary has none.

        ``source`` records whose row it is. An application's call (the
        default, :attr:`QuotaSource.APP`) always writes, and takes the row
        over: from then on no plan binding rewrites or bounds it. A plan
        projection (:attr:`QuotaSource.PLAN`) writes a row that does not exist
        or that a plan projected, and leaves an application's row exactly as
        it is. Returns whether the row was written — False only for a plan
        projection an application's row outranked.

        ``db`` writes the quota on a caller's open transaction — the one that
        decided the quota (a plan binding) — so it commits or rolls back with
        that decision instead of standing on the engine's own connection after
        the decision was undone. The meter and dimension are resolved on the
        engine's database: they are definitions, already committed.

        Raises:
            ValueError: half a next pair, or a boundary with nothing after it.
        """
        if (next_limit_value is None) != (next_action is None):
            raise ValueError(
                "next_limit_value and next_action are given together or not at all"
            )
        if valid_until is not None and next_limit_value is None:
            raise ValueError(
                "a quota with valid_until needs next_limit_value and next_action: "
                "what holds after the boundary"
            )
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)
        # A plan projection updates only a row a plan owns; the WHERE on the
        # conflict arm is decided under the row lock the upsert already takes,
        # so an application's concurrent set_quota cannot be overwritten
        # between a read and the write.
        owned = (
            " WHERE hyper_meter_quotas.source = 'plan'"
            if source is QuotaSource.PLAN
            else ""
        )
        written = await (self.db if db is None else db).query(
            "INSERT INTO hyper_meter_quotas (account_id, dimension_id, period, "
            "limit_value, action, valid_until, next_limit_value, next_action, "
            "source) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
            "ON CONFLICT (account_id, dimension_id, period) "
            "DO UPDATE SET limit_value = $4, action = $5, valid_until = $6, "
            f"next_limit_value = $7, next_action = $8, source = $9{owned} "
            "RETURNING id",
            account_id,
            dim_id,
            period,
            limit_value,
            action,
            valid_until,
            next_limit_value,
            next_action,
            source.value,
        )
        return bool(written)

    async def release_quota(
        self,
        account_id: str,
        meter_name: str,
        dimension_name: str,
        period: str,
        *,
        db=None,
    ) -> bool:
        """Hand an application-set quota back to the plan.

        The row keeps its cap until the next plan binding, which rewrites it
        as its own (:attr:`QuotaSource.PLAN`) from then on. Returns whether
        there was an application-set row to hand back.
        """
        meter_id = await self._resolve_meter(meter_name)
        dim_id = await self._resolve_dimension(meter_id, dimension_name)
        released = await (self.db if db is None else db).query(
            "UPDATE hyper_meter_quotas SET source = $4 "
            "WHERE account_id = $1 AND dimension_id = $2 AND period = $3 "
            "AND source = $5 RETURNING id",
            account_id,
            dim_id,
            period,
            QuotaSource.PLAN.value,
            QuotaSource.APP.value,
        )
        return bool(released)

    async def _quota_chain(
        self, account_id: str, dim_id: int, period: str
    ) -> list[dict]:
        """Active quota rows on the account and every ancestor, nearest first.

        One query: the upward walk and the quota join are the same statement.
        """
        return await self.db.query(
            _ANCESTOR_CTE + "SELECT c.account_id, q.limit_value, q.action, "
            "q.valid_until, q.next_limit_value, q.next_action "
            "FROM chain c "
            "JOIN hyper_meter_quotas q ON q.account_id = c.account_id "
            "WHERE q.dimension_id = $2 AND q.period = $3 AND q.is_active = TRUE "
            "AND NOT c.is_cycle "
            "ORDER BY c.depth",
            account_id,
            dim_id,
            period,
        )

    async def check_quota(
        self,
        account_id: str,
        meter_name: str,
        dimension_name: str,
        period: str,
        amount: float = 1.0,
    ) -> QuotaDecision:
        """Check the account and every ancestor against their quotas.

        ``amount`` is the size of the event the caller is ABOUT to record, and
        it is part of the decision: the check asks whether recording it would
        put the account past the cap, not whether it is already past. Without
        that, a single 1000-unit event against a limit of 5 is allowed, because
        the usage it would create has not been recorded yet — the cap is only
        noticed by the NEXT caller, one event too late. The default of 1.0 is
        the one-unit event a per-request counter records.

        A quota binds the whole subtree beneath the account that carries it: an
        organization limit counts the usage of every member under it, so one
        member cannot spend past the shared limit and a member's own tighter
        limit still binds first. The account itself is evaluated the same way,
        so an account with no parent and no children keeps exactly the
        single-account behaviour.

        Every account in the chain that holds an active quota for
        (dimension, period) contributes a decision, computed against the sum
        over that account's entire subtree for the current bucket. The tightest
        one — smallest ``remaining``, denial winning a tie — is returned, with
        the ``action`` of the row that bound. No quota anywhere in the chain is
        allowed with infinite headroom.

        Usage still in the write-behind buffer is added to what the database
        reports, so an event binds as soon as it is recorded rather than after
        the next flush. Without that the limit would have a hole exactly one
        flush interval wide.

        What is added is THIS account's buffered usage, counted against every
        account in the chain, which is correct because a member's usage is
        spent against the organization's limit as well as their own. Two
        residuals remain, both bounded and both stated rather than hidden:

        - Another account's usage buffered concurrently under a shared
          ancestor: that ancestor's total can lag by up to one flush interval
          times the other accounts' rate. Closing it completely would mean
          resolving the ancestry of every buffered account on the request path.
        - The check and the record are two steps, so two callers that only
          CHECK can both be told "allowed" for the same last unit before either
          records. ``amount`` closes the single-large-event half of that; a
          caller that will record afterwards closes the concurrent half with
          :meth:`reserve_headroom`, whose held headroom every check counts (the
          middleware does). Across processes the reservation is not visible.

        Set ``METERING_FLUSH_INTERVAL_SECONDS`` lower where a shared limit must be
        exact under concurrent members, or record through :meth:`record`,
        which writes before it returns.

        A flush that commits between the database read and the buffered-usage
        read would leave its events counted in neither; the ledger's settle
        count says when one did, and the subtree sum is read again (the last of
        ``_QUOTA_SETTLE_ROUNDS`` rounds holds the flush lock, so it cannot
        happen there).

        Cost: two queries — one for the ancestor chain joined to its quota rows,
        one grouped subtree sum covering every quota-bearing ancestor at once —
        plus one lock acquire and one dict lookup per recording thread's shard
        of the buffer; a flush landing mid-read costs the sum again. A chain
        with no quota row at all
        costs one query. Meter and dimension resolution are process-cached, so
        they are usually zero round-trips. Nothing is cached: a quota change and
        freshly recorded usage both bind on the very next check.

        A period that is not a bucket size is refused: it used to be read as
        "monthly", so a typo in a quota check evaluated a different limit than
        the one asked about.
        """
        decision, _ = await self._decide_quota(
            account_id, meter_name, dimension_name, period, amount, reserve=False
        )
        return decision

    async def reserve_headroom(
        self,
        account_id: str,
        meter_name: str,
        dimension_name: str,
        period: str,
        amount: float = 1.0,
    ) -> tuple[QuotaDecision, QuotaReservation | None]:
        """:meth:`check_quota`, and hold ``amount`` of headroom if it proceeds.

        The check and the record of a request are separated by the whole
        handler, and until the record the usage is invisible to every other
        check — so K concurrent requests all passed the last unit of a
        ``reject`` cap. A reservation closes that: it is counted by every check
        against every account in the chain from the moment it is taken, and
        deciding and taking it are one step, so of K concurrent requests for
        the last unit exactly one is allowed.

        Returns the decision and the reservation, or ``None`` when nothing was
        reserved (no quota applies, or the request is refused). Release it with
        :meth:`release_headroom` AFTER recording the usage, so there is no instant
        at which the unit is counted nowhere; for that instant it is counted
        twice, which errs toward the limit.

        Bounded by the process: reservations are held in memory, so they bind
        the requests one engine serves. Checks from other processes see a
        request's usage from its flush, as before.
        """
        return await self._decide_quota(
            account_id, meter_name, dimension_name, period, amount, reserve=True
        )

    def release_headroom(self, reservation: QuotaReservation) -> None:
        """Return the headroom :meth:`reserve_headroom` held. Call once."""
        self._pending.release(reservation)

    async def _decide_quota(
        self,
        account_id: str,
        meter_name: str,
        dimension_name: str,
        period: str,
        amount: float,
        reserve: bool,
    ) -> tuple[QuotaDecision, QuotaReservation | None]:
        if period not in _BUCKET_TRUNCATE:
            raise ValueError(
                f"unknown quota period {period!r}; one of {sorted(_BUCKET_TRUNCATE)}"
            )
        meter_id = await self._resolve_meter(meter_name)
        dim_id, counter = await self._resolve_dimension_kind(meter_id, dimension_name)

        chain = await self._quota_chain(account_id, dim_id, period)
        if not chain:
            return QuotaDecision(True, float("inf"), 0, "warn", dimension_name), None

        # A flush that commits and settles between the database read and the
        # buffered-usage read leaves its events counted in neither; the settle
        # count, read before the database, says whether one did, and the
        # decision is then taken again. The last round holds the flush lock,
        # under which no flush of this engine can settle.
        for _ in range(_QUOTA_SETTLE_ROUNDS - 1):
            decided = await self._decide_once(
                meter_id,
                dim_id,
                chain,
                account_id,
                period,
                amount,
                dimension_name,
                reserve,
                check_settled=True,
                counter=counter,
            )
            if decided is not None:
                return decided
        await self._acquire_flush_lock()
        try:
            decided = await self._decide_once(
                meter_id,
                dim_id,
                chain,
                account_id,
                period,
                amount,
                dimension_name,
                reserve,
                check_settled=False,
                counter=counter,
            )
        finally:
            self._flush_lock.release()
        if decided is None:
            raise RuntimeError(
                "a quota decision taken without the settle check returned none"
            )
        return decided

    async def _decide_once(
        self,
        meter_id: int,
        dim_id: int,
        chain: list[dict],
        account_id: str,
        period: str,
        amount: float,
        dimension_name: str,
        reserve: bool,
        *,
        check_settled: bool,
        counter: bool,
    ) -> tuple[QuotaDecision, QuotaReservation | None] | None:
        """One read of the database totals and one decision against them.

        ``None`` when ``check_settled`` and a flush settled during the read.
        ``counter`` is :meth:`_PendingUsage.decide`'s.
        """
        settled = self._ledger.settled() if check_settled else None
        # The current bucket, named once from the UTC clock and handed to both
        # the database read and the pending-usage lookup, so the two cannot
        # disagree about which bucket "now" is.
        now = _utc_now()
        bucket = _bucket_start(now, period)
        totals = await self._subtree_totals(
            meter_id,
            dim_id,
            [row["account_id"] for row in chain],
            period,
            "a.bucket_start = $5",
            bucket,
        )

        rows: list[_QuotaRow] = []
        for row in chain:
            # The cap holding NOW: the row's own until its boundary, the one
            # it names for afterwards from the boundary on — read from the
            # same row, so a period ending changes the cap at that instant.
            until = row["valid_until"]
            if until is not None and now >= until:
                limit_val = float(row["next_limit_value"])
                action = row["next_action"]
            else:
                limit_val = float(row["limit_value"])
                action = row["action"]
            usage = totals.get(row["account_id"])
            used = (
                float(usage["total_sum"])
                if usage is not None and usage["total_sum"] is not None
                else 0.0
            )
            rows.append(
                _QuotaRow(
                    (meter_id, dim_id, row["account_id"], period, bucket),
                    used,
                    limit_val,
                    action,
                )
            )

        # Usage this account has recorded but not yet written counts, against
        # every account in the chain — a quota binds a subtree, so a member
        # spends the organization's limit as well as their own. Without it the
        # limit would have a hole one flush interval wide. Headroom reserved by
        # requests still in flight counts the same way (``reserve_headroom``).
        return self._pending.decide(
            (meter_id, dim_id, account_id, period, bucket),
            rows,
            amount,
            dimension_name,
            reserve,
            settled,
            counter,
        )

    # ── Export ────────────────────────────────────────────────────────────

    async def export_period(
        self,
        meter_name: str,
        account_id: str,
        period_start: datetime,
        period_end: datetime,
    ) -> PeriodExport:
        """Export aggregated usage for a billing period. Provider-agnostic.

        A read: it closes nothing and announces nothing. ``on_period_close``
        belongs to the period close that writes the charge ledger
        (:func:`hyperdjango.billing.close_period`); an export can be taken any
        number of times, of any window, and was never a close.
        """
        meter_id = await self._resolve_meter(meter_name)
        # One grouped read for every dimension of the meter: each dimension
        # left-joined to its monthly buckets in the window and summed, so a
        # dimension with no usage comes back as a row of NULLs (a zero
        # result). It was a dimension listing and then a whole query() per
        # dimension — one round trip per dimension, plus a dimension lookup
        # each on a cold cache.
        rows = await self.db.query(
            _EXPORT_PERIOD_SQL,
            meter_id,
            account_id,
            "monthly",
            period_start,
            period_end,
        )
        dims = {
            row["name"]: _aggregate_from_totals(row["name"], row["unit"], row)
            for row in rows
        }
        return PeriodExport(
            meter_name=meter_name,
            account_id=account_id,
            period_start=period_start,
            period_end=period_end,
            dimensions=dims,
        )

    async def announce_period_close(self, close: PeriodClose) -> None:
        """Tell every registered hook that a period close wrote to the ledger.

        Called by :func:`hyperdjango.billing.close_period` after its ledger
        write commits — the one real period close. Same discipline as every
        other hook dispatch: a failing hook is reported and counted and does
        not stop the others.
        """
        for hook in self._hooks:
            await announce_to_hook(
                hook, lambda h=hook: h.on_period_close(close), "on_period_close"
            )

    # ── Corrections ───────────────────────────────────────────────────────

    async def correct(
        self,
        meter_name: str,
        account_id: str,
        target: CorrectionTarget,
        deltas: dict[str, MeterValue],
        *,
        idempotency_key: str,
        reason: str,
        tenant: TenantRef | None = None,
        db=None,
    ) -> MeterCorrectionOutcome:
        """Correct recorded usage by a signed delta per counter dimension.

        The correction is its own append-only record (:class:`MeterCorrection`)
        naming ``target`` — an event by its idempotency key
        (:class:`CorrectsEvent`) or one whole bucket (:class:`CorrectsWindow`)
        — and, in the same transaction, its deltas are added to the aggregate
        buckets it lands in. Every reader reads those buckets: ``query``,
        ``query_hierarchy``/``query_children`` (so a member's correction rolls
        up to its organization), ``export_period``, quota decisions and the
        organizations ``usage_report`` all see the corrected total from the
        commit on.

        Idempotent: ``idempotency_key`` names one correction of this account on
        this meter. A replay of the same correction writes nothing and returns
        the stored one with ``applied=False``; the key reused for a different
        target, deltas or reason is refused (:class:`CorrectionKeyConflictError`).

        Refused by name, with nothing written:

        - a dimension that is not a counter (:class:`CorrectionOnMeasureError`);
        - a delta that would take the corrected event's value, or any bucket's
          total, below zero (:class:`CorrectionBelowZeroError`);
        - an event key with no recorded event (:class:`CorrectionTargetError`).
          Outside a transaction this process's buffer is flushed and the event
          looked up again before refusing. Inside one (``db=`` a caller's open
          transaction) nothing is flushed — a flush would write every buffered
          event into the caller's transaction, to be lost with its rollback —
          so a caller correcting an event it just recorded calls
          :meth:`flush_buffer` before opening the transaction. An event still
          buffered in ANOTHER process is not reachable either way; a caller
          retries after that process's flush. A correction already stored
          under ``idempotency_key`` is a replay whether or not its event is
          still there (retention may have deleted it).
        - a window that is not one whole bucket, a zero or non-finite delta,
          an empty reason.

        A deactivated meter or account is corrected like any other: the
        correction is about usage already recorded, not new usage.

        What a correction does NOT do, by design:

        - edit billing. A window already closed keeps its posted lines; the
          next close of that window (:func:`hyperdjango.billing.close_period`)
          finds the corrected total and writes the difference as an
          ``ADJUSTMENT`` line — negative for a lowering. :meth:`MeterHook.on_correction`
          is where a consumer that bills re-closes it.
        - enforce retroactively. A request a quota refused stays refused and a
          breach announced stays announced; a correction to the current period
          changes the ``remaining`` of the next check, and one to a past
          period changes that period's totals and nothing that enforces.

        ``db`` joins a caller's transaction (the one accepting the dispute), so
        the correction commits or rolls back with that decision; hooks and
        ``meter_correction_recorded`` wait for the COMMIT.

        Counted in ``hyperdjango_meter_corrections_total{result}``.
        """
        try:
            outcome = await self._correct(
                meter_name,
                account_id,
                target,
                deltas,
                idempotency_key=idempotency_key,
                reason=reason,
                tenant=tenant,
                db=self.db if db is None else db,
            )
        except MeterCorrectionError:
            _meter_corrections_total.inc_tuple(_CORRECTION_REFUSED)
            raise
        _meter_corrections_total.inc_tuple(
            _CORRECTION_APPLIED if outcome.applied else _CORRECTION_REPLAYED
        )
        return outcome

    async def _correct(
        self,
        meter_name: str,
        account_id: str,
        target: CorrectionTarget,
        deltas: dict[str, MeterValue],
        *,
        idempotency_key: str,
        reason: str,
        tenant: TenantRef | None,
        db,
    ) -> MeterCorrectionOutcome:
        if not idempotency_key:
            raise MeterCorrectionError(
                f"a correction of {meter_name!r} for {account_id!r} needs an "
                "idempotency key: it is what makes a retried correction count once"
            )
        if not reason.strip():
            raise MeterCorrectionError(
                f"correction {idempotency_key!r} of {meter_name!r} for "
                f"{account_id!r} needs a reason: it is the record of why usage moved"
            )
        if not deltas:
            raise MeterCorrectionError(
                f"correction {idempotency_key!r} of {meter_name!r} corrects no dimension"
            )
        meter_id = await self._resolve_meter(meter_name)
        exact: dict[str, Decimal] = {}
        dim_ids: dict[str, int] = {}
        for dim_name, value in deltas.items():
            dim_id, counter = await self._resolve_dimension_kind(meter_id, dim_name)
            if not counter:
                kind = await self.db.query_val(
                    "SELECT dimension_type FROM hyper_meter_dimensions WHERE id = $1",
                    dim_id,
                )
                raise CorrectionOnMeasureError(
                    f"correction {idempotency_key!r}: meter {meter_name!r} dimension "
                    f"{dim_name!r} is a {kind}, not a counter; a {kind}'s values are "
                    "readings, not quantities, and a delta to their sum means "
                    "nothing — record the right reading instead"
                )
            refusal = refuse_number(
                value, abs_lt=METER_VALUE_LIMIT, max_places=METER_VALUE_MAX_PLACES
            )
            if refusal is not None:
                raise MeterCorrectionError(
                    f"correction {idempotency_key!r}: meter {meter_name!r} dimension "
                    f"{dim_name!r} refuses delta {value!r}: {refusal.message}"
                )
            delta = Decimal(_value_text(value))
            if not delta:
                raise MeterCorrectionError(
                    f"correction {idempotency_key!r}: meter {meter_name!r} dimension "
                    f"{dim_name!r} has a zero delta, which corrects nothing"
                )
            exact[dim_name] = delta
            dim_ids[dim_name] = dim_id

        event_id: int | None = None
        event_key: str | None = None
        # The correction's tenant as stored: kind value and id, NULL together.
        tenant_kind: str | None = None
        tenant_id: int | None = None
        if isinstance(target, CorrectsEvent):
            event_key = target.idempotency_key
            # A correction already stored under this key is a replay, answered
            # from what was stored — before the event is looked up, since
            # retention may since have deleted the event it corrected, and a
            # retried correction must still count once, not be refused.
            if await db.query_val(
                "SELECT EXISTS (SELECT 1 FROM hyper_meter_corrections "
                "WHERE meter_id = $1 AND account_id = $2 AND idempotency_key = $3)",
                meter_id,
                account_id,
                idempotency_key,
            ):
                return await self._replayed(
                    db,
                    meter_id,
                    meter_name,
                    account_id,
                    target,
                    exact,
                    reason,
                    idempotency_key,
                    dim_ids,
                )
            event = await self._corrected_event(db, meter_id, account_id, event_key)
            if event is None:
                raise CorrectionTargetError(
                    f"correction {idempotency_key!r}: no event of meter "
                    f"{meter_name!r} for {account_id!r} is recorded under key "
                    f"{event_key!r} (an event still buffered in another process "
                    "is not visible until that process flushes)"
                )
            event_id = event["id"]
            grain = BucketSize.HOURLY
            applies_at = event["timestamp"]
            if tenant is None:
                # The corrected event's tenant, kind and id as it stored them.
                tenant_kind, tenant_id = event["tenant_kind"], event["tenant_id"]
        else:
            grain = BucketSize(target.period)
            try:
                applies_at = utc_instant(target.start, "start")
            except ValueError as exc:
                raise CorrectionTargetError(
                    f"correction {idempotency_key!r}: {exc}"
                ) from exc
            if not is_bucket_aligned(applies_at, grain.value):
                raise CorrectionTargetError(
                    f"correction {idempotency_key!r}: {applies_at.isoformat()} is "
                    f"not the start of a {grain.value} bucket; a window correction "
                    "names one whole bucket"
                )
        if tenant_id is None:
            if tenant is None:
                tenant = get_tenant()
            if tenant is not None:
                tenant_kind, tenant_id = tenant.kind.value, tenant.tenant_id

        ordered = sorted(exact, key=lambda name: dim_ids[name])
        ids = [dim_ids[name] for name in ordered]
        texts = [str(exact[name]) for name in ordered]
        async with db.transaction():
            # Held against a rebuild (reaggregate takes SHARE ROW EXCLUSIVE):
            # it either finishes before this correction touches a bucket, or
            # starts after it commits and rebuilds it in. Flushes and other
            # corrections share this mode and are not held up.
            await db.execute("LOCK TABLE hyper_meter_aggregates IN ROW EXCLUSIVE MODE")
            # The key is claimed first: a concurrent correction under the
            # same key waits here for this one to commit or roll back.
            claimed = await db.query_val(
                "INSERT INTO hyper_meter_corrections (meter_id, account_id, "
                "tenant_id, idempotency_key, reason, grain, applies_at, "
                "corrects_event_id, corrects_event_key, tenant_kind) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) "
                "ON CONFLICT (meter_id, account_id, idempotency_key) DO NOTHING "
                "RETURNING id",
                meter_id,
                account_id,
                tenant_id,
                idempotency_key,
                reason,
                grain.value,
                applies_at,
                event_id,
                event_key,
                tenant_kind,
            )
            if claimed is None:
                return await self._replayed(
                    db,
                    meter_id,
                    meter_name,
                    account_id,
                    target,
                    exact,
                    reason,
                    idempotency_key,
                    dim_ids,
                )
            if event_id is not None:
                await self._refuse_event_below_zero(
                    db, meter_name, account_id, event_id, event_key, exact, dim_ids
                )
            buckets = (
                meter_id,
                account_id,
                tenant_id,
                grain.value,
                applies_at,
                ids,
                texts,
                tenant_kind,
            )
            await self._refuse_buckets_below_zero(
                db, meter_name, account_id, grain, applies_at, exact, dim_ids, buckets
            )
            await db.execute(
                "INSERT INTO hyper_meter_correction_values "
                "(correction_id, dimension_id, delta) "
                "SELECT $1, d.dimension_id, d.delta "
                "FROM unnest($2::int[], $3::numeric[]) AS d(dimension_id, delta)",
                claimed,
                ids,
                texts,
            )
            await db.execute(_APPLY_CORRECTION_SQL, *buckets)
            outcome = MeterCorrectionOutcome(
                correction_id=claimed,
                applied=True,
                meter_name=meter_name,
                account_id=account_id,
                target=target,
                deltas=exact,
                reason=reason,
                grain=grain,
                applies_at=applies_at,
                corrects_event_id=event_id,
            )
            await db.defer_effect(lambda: self._announce_correction(outcome))
        return outcome

    async def _corrected_event(
        self, db, meter_id: int, account_id: str, event_key: str
    ) -> dict | None:
        """The event a correction names, or None. On a miss outside a
        transaction this process's buffer is flushed and the event looked up
        once more: a correction of an event this process recorded moments ago
        must not be refused because its flush had not run."""
        sql = (
            'SELECT id, "timestamp", tenant_kind, tenant_id FROM hyper_meter_events '
            "WHERE meter_id = $1 AND account_id = $2 AND idempotency_key = $3"
        )
        row = await db.query_one(sql, meter_id, account_id, event_key)
        if row is None and not db.in_transaction() and self._ledger.depth():
            await self.flush_buffer()
            row = await db.query_one(sql, meter_id, account_id, event_key)
        return row

    async def _refuse_event_below_zero(
        self,
        db,
        meter_name: str,
        account_id: str,
        event_id: int,
        event_key: str,
        exact: dict[str, Decimal],
        dim_ids: dict[str, int],
    ) -> None:
        """Refuse a delta that would take the event's own value below zero.

        The event row is locked first, so two corrections of one event are
        decided one after the other and cannot each spend the same value.
        """
        await db.execute(
            "SELECT id FROM hyper_meter_events WHERE id = $1 FOR NO KEY UPDATE",
            event_id,
        )
        by_id = {dim_ids[name]: name for name in exact}
        rows = await db.query(_EVENT_STANDING_SQL, event_id, list(by_id))
        for row in rows:
            name = by_id[row["dimension_id"]]
            standing: Decimal = row["standing"]
            if standing < exact[name].copy_negate():
                raise CorrectionBelowZeroError(
                    f"meter {meter_name!r} dimension {name!r}: event {event_key!r} "
                    f"of {account_id!r} stands at {standing}; a delta of "
                    f"{exact[name]} would take it below zero"
                )

    async def _refuse_buckets_below_zero(
        self,
        db,
        meter_name: str,
        account_id: str,
        grain: BucketSize,
        applies_at: datetime,
        exact: dict[str, Decimal],
        dim_ids: dict[str, int],
        buckets: tuple[
            int, str, int | None, str, datetime, list[int], list[str], str | None
        ],
    ) -> None:
        """Refuse a delta that would take any bucket it lands in below zero.

        Every target bucket is made to exist and locked, in the flush's key
        order, in one statement (``buckets`` are its parameters), and held to
        COMMIT: a concurrent flush adds its events before or after this
        correction, never between the check and the write, and cannot hold one
        of the rows while waiting for another this correction holds. The
        table's own CHECK (``hyper_ma_counter_nonneg``) holds the floor for
        every writer; this is the refusal that names the dimension and the
        bucket.
        """
        rows = await db.query(_LOCK_CORRECTED_BUCKETS_SQL, *buckets)
        held: dict[tuple[int, str, datetime], Decimal] = {
            (row["dimension_id"], str(row["bucket_size"]), row["bucket_start"]): row[
                "value_sum"
            ]
            for row in rows
        }
        rank = METERING_BUCKETS.index(grain.value)
        for name, delta in exact.items():
            if delta > 0:
                continue
            for bucket in METERING_BUCKETS[rank:]:
                start = _bucket_start(applies_at, bucket)
                total = held.get((dim_ids[name], bucket, start), Decimal(0))
                if total < delta.copy_negate():
                    raise CorrectionBelowZeroError(
                        f"meter {meter_name!r} dimension {name!r}: {account_id!r} "
                        f"holds {total} in the {bucket} bucket starting "
                        f"{start.isoformat()}; a delta of {delta} would take it "
                        "below zero"
                    )

    async def _replayed(
        self,
        db,
        meter_id: int,
        meter_name: str,
        account_id: str,
        target: CorrectionTarget,
        exact: dict[str, Decimal],
        reason: str,
        idempotency_key: str,
        dim_ids: dict[str, int],
    ) -> MeterCorrectionOutcome:
        """The stored correction a key already names, if it is this one."""
        stored = await db.query_one(
            "SELECT id, reason, grain, applies_at, corrects_event_id, "
            "corrects_event_key FROM hyper_meter_corrections "
            "WHERE meter_id = $1 AND account_id = $2 AND idempotency_key = $3",
            meter_id,
            account_id,
            idempotency_key,
        )
        values = await db.query(
            "SELECT dimension_id, delta FROM hyper_meter_correction_values "
            "WHERE correction_id = $1",
            stored["id"],
        )
        stored_deltas = {row["dimension_id"]: row["delta"] for row in values}
        asked = {dim_ids[name]: delta for name, delta in exact.items()}
        grain = BucketSize(stored["grain"])
        same_target = (
            stored["corrects_event_key"] == target.idempotency_key
            if isinstance(target, CorrectsEvent)
            else (
                stored["corrects_event_key"] is None
                and grain is BucketSize(target.period)
                and stored["applies_at"] == utc_instant(target.start, "start")
            )
        )
        if not same_target or stored_deltas != asked or stored["reason"] != reason:
            raise CorrectionKeyConflictError(
                f"correction key {idempotency_key!r} of meter {meter_name!r} for "
                f"{account_id!r} already names a different correction "
                f"(stored reason {stored['reason']!r}); a key names one correction"
            )
        return MeterCorrectionOutcome(
            correction_id=stored["id"],
            applied=False,
            meter_name=meter_name,
            account_id=account_id,
            target=target,
            deltas=exact,
            reason=reason,
            grain=grain,
            applies_at=stored["applies_at"],
            corrects_event_id=stored["corrects_event_id"],
        )

    async def _announce_correction(self, outcome: MeterCorrectionOutcome) -> None:
        """Hooks and the signal, for one committed correction."""
        for hook in self._hooks:
            await announce_to_hook(
                hook, lambda h=hook: h.on_correction(outcome), "on_correction"
            )
        responses = await meter_correction_recorded.send_robust(
            sender=self, outcome=outcome
        )
        log_robust_responses(responses, "meter_correction_recorded")

    async def corrections_coarser_than(
        self,
        meter_name: str,
        account_ids: list[str],
        period: str,
        start: datetime,
        end: datetime,
    ) -> int:
        """How many corrections of ``account_ids`` on ``meter_name`` a read at
        ``period`` over ``[start, end)`` cannot see: window corrections of a
        coarser grain whose bucket overlaps the range. Zero at the coarsest
        bucket size, which sees every correction.

        A billing close at a fine grain asks this and refuses a window a
        coarser correction touches, rather than billing it without the
        correction (``hyperdjango.billing``).
        """
        rank = METERING_BUCKETS.index(period)
        coarser = METERING_BUCKETS[rank + 1 :]
        if not coarser or not account_ids:
            return 0
        meter_id = await self._resolve_meter(meter_name)
        found = 0
        for bucket in coarser:
            found += await self.db.query_val(
                "SELECT count(*) FROM hyper_meter_corrections "
                "WHERE meter_id = $1 AND account_id = ANY($2::text[]) "
                "AND grain = $3 AND applies_at >= $4 AND applies_at < $5",
                meter_id,
                account_ids,
                bucket,
                _bucket_start(start, bucket),
                end,
            )
        return found

    # ── Maintenance ───────────────────────────────────────────────────────

    async def reaggregate(
        self,
        meter_name: str,
        start: datetime,
        end: datetime,
    ) -> int:
        """Rebuild one meter's aggregates in ``[start, end)`` from its raw events.

        Returns the number of aggregate rows written. Refused, before anything
        is touched, when:

        - a bound is naive, or not the start of a bucket of EVERY size — the
          delete removes whole buckets by their start, so an unaligned range
          would delete a month and rebuild only the part of it inside the range;
        - the range starts before the meter's raw events are retained from
          (``cleanup`` records that instant): the rebuild would delete billed
          aggregates and have nothing to rebuild them from.

        One transaction, holding the aggregate table against concurrent
        writers (a flush or a ``record()`` waits for it), so the rebuild sees
        every committed event and no increment lands between the delete and
        the insert to be lost or counted twice. The rebuild uses the same
        aggregate statement the writes use, so it produces exactly the buckets
        and sums the events were billed from — and then folds every correction
        applying in the range back in with the statement that applied it, so a
        rebuild keeps what was corrected (a correction holds a lock mode that
        conflicts with this one, so none lands half inside a rebuild).
        """
        start = utc_instant(start, "start")
        end = utc_instant(end, "end")
        if end <= start:
            raise ValueError(
                f"reaggregate range is empty: end {end.isoformat()} is not after "
                f"start {start.isoformat()}"
            )
        for bucket in METERING_BUCKETS:
            for bound, label in ((start, "start"), (end, "end")):
                if not is_bucket_aligned(bound, bucket):
                    raise ValueError(
                        f"reaggregate {label} {bound.isoformat()} is not the start "
                        f"of a {bucket} bucket; the range must be whole buckets of "
                        f"every size ({', '.join(METERING_BUCKETS)})"
                    )
        meter_id = await self._resolve_meter(meter_name)

        async with self.db.transaction():
            await self.db.execute(
                "LOCK TABLE hyper_meter_aggregates IN SHARE ROW EXCLUSIVE MODE"
            )
            retained_from = await self.db.query_val(
                "SELECT events_retained_from FROM hyper_meters WHERE id = $1",
                meter_id,
            )
            if retained_from is not None and start < retained_from:
                raise ValueError(
                    f"reaggregate start {start.isoformat()} is before "
                    f"{retained_from.isoformat()}, from which meter "
                    f"{meter_name!r} still holds raw events; aggregates before "
                    "it cannot be rebuilt and are left as billed"
                )
            await self.db.execute(
                "DELETE FROM hyper_meter_aggregates "
                "WHERE meter_id = $1 AND bucket_start >= $2 AND bucket_start < $3",
                meter_id,
                start,
                end,
            )
            await self.db.execute(
                _aggregate_upsert(
                    "SELECT e.meter_id, v.dimension_id, e.account_id, e.tenant_kind, "
                    'e.tenant_id, e."timestamp" AS ts, e.id AS event_id, v.value, '
                    "v.counter "
                    "FROM hyper_meter_events e "
                    "JOIN hyper_meter_event_values v ON v.event_id = e.id "
                    'WHERE e.meter_id = $1 AND e."timestamp" >= $2 '
                    'AND e."timestamp" < $3'
                ),
                meter_id,
                start,
                end,
            )
            # Every correction in the range is folded back in by the statement
            # that applied it: the range is whole buckets of every size, so a
            # correction applying inside it lands wholly inside it.
            for statement in (
                _correction_rows(_RANGE_CORRECTION_BUCKETS, lock=False),
                _correction_apply(_RANGE_CORRECTION_BUCKETS),
            ):
                await self.db.execute(statement, meter_id, start, end)
            return await self.db.query_val(
                "SELECT count(*) FROM hyper_meter_aggregates "
                "WHERE meter_id = $1 AND bucket_start >= $2 AND bucket_start < $3",
                meter_id,
                start,
                end,
            )

    async def cleanup(
        self,
        retain_events_days: int = 90,
        retain_aggregates_days: int = 730,
    ) -> int:
        """Delete old events and aggregates. Returns total rows deleted.

        Moves every meter's ``events_retained_from`` forward to the event
        cutoff in the same transaction as the delete, so ``reaggregate`` knows
        where the raw events it would rebuild from stop.

        Corrections are not deleted: they are append-only billing history, and
        an event correction keeps naming its event by key after the event
        itself is gone. A correction of an event past retention is refused (no
        event to correct); a window correction still applies.
        """
        now = _utc_now()
        event_cutoff = now - timedelta(days=retain_events_days)
        aggregate_cutoff = now - timedelta(days=retain_aggregates_days)
        deleted = 0
        async with self.db.transaction():
            await (
                Meter.objects.using(self.db)
                .filter(
                    Q(events_retained_from__isnull=True)
                    | Q(events_retained_from__lt=event_cutoff)
                )
                .update(events_retained_from=event_cutoff)
            )
            deleted += await self.db.execute(
                'DELETE FROM hyper_meter_events WHERE "timestamp" < $1',
                event_cutoff,
            )
            deleted += await self.db.execute(
                "DELETE FROM hyper_meter_aggregates WHERE bucket_start < $1",
                aggregate_cutoff,
            )
        return deleted


# ── Periods and quota refusals ────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class PeriodWindow:
    """The UTC bucket one moment falls in: ``start`` inclusive, ``end`` exclusive.

    ``end`` is the next bucket's start. So ``[start, end)`` selects exactly the
    aggregate rows a usage query over the period reads, and ``end`` is the
    instant a quota counted over the period resets.
    """

    period: BucketSize
    start: datetime
    end: datetime

    def seconds_until_end(self, now: datetime) -> int:
        """Whole seconds from ``now`` until the period ends, at least one —
        what a refused caller should wait before the cap lifts."""
        return max(1, math.ceil(delta_seconds(self.end - now)))

    @property
    def length_seconds(self) -> int:
        """How long the period is. A month is 28 to 31 days."""
        return int(delta_seconds(self.end - self.start))


def period_window(
    period: BucketSize | str, now: datetime | None = None
) -> PeriodWindow:
    """The billing period ``now`` (default: this instant) falls in.

    Periods are the metering buckets, and a bucket is a UTC boundary always:
    every aggregate row is written under ``date_trunc(unit, ts, 'UTC')``. An
    aware ``now`` in any zone names the same instant and so the same period; a
    naive one names no instant and is refused rather than read as local time.
    An unknown period is refused naming the valid ones.
    """
    size = BucketSize(period)
    moment = _utc_now() if now is None else utc_instant(now, "now")
    start = _bucket_start(moment, size.value)
    return PeriodWindow(size, start, _next_bucket(start, size.value))


class QuotaExceeded(HTTPException):
    """A rejecting quota refused usage the caller was about to record.

    Answered with 429 (or the status the enforcing call names — 413 for a
    payload that does not fit what is left), and with the headers that tell a
    client what to do about it: ``Retry-After`` is the time until the period
    resets, since a periodic cap lifts at a knowable moment rather than after
    a guessed backoff, and the IETF ``RateLimit-Policy`` / ``RateLimit`` pair
    names the capped dimension, its limit per period, what is left and when
    it resets.
    """

    def __init__(
        self,
        *,
        meter: str,
        dimension: str,
        unit: str,
        window: PeriodWindow,
        limit_value: float,
        remaining: float,
        retry_after: int,
        status: int = 429,
    ) -> None:
        self.meter = meter
        self.dimension = dimension
        self.window = window
        self.limit_value = limit_value
        self.remaining = remaining
        self.retry_after = retry_after
        policy_name = f"{meter}.{dimension}"
        # The one writer of a refusal's limit headers (lower-case names,
        # ``retry-after`` at least one second — the rules are stated there).
        headers = refusal_headers(
            QuotaPolicy(
                name=policy_name,
                quota=math.floor(limit_value),
                window_seconds=window.length_seconds,
                quota_unit=unit or "requests",
            ),
            ServiceLimit(
                policy_name=policy_name,
                remaining=max(0, math.floor(remaining)),
                reset=retry_after,
            ),
            retry_after,
        )
        # The base is named rather than reached through a zero-argument
        # ``super()``, for the reason HTTPException gives: the ``__class__``
        # cell is one object every thread constructing a refusal shares.
        HTTPException.__init__(
            self,
            status,
            f"Quota exceeded: {dimension} is at its limit of {limit_value:g} for "
            f"this {window.period.value} period. It resets at "
            f"{window.end.isoformat()}.",
            headers=headers,
        )

    def to_response(self) -> Response:
        """The refusal as a response, for a caller that returns rather than
        raises (a middleware short-circuiting the chain)."""
        response = Response.error(self.status_code, self.detail)
        for name, value in self.headers.items():
            response.headers[name] = value
        return response


async def quota_refusal(
    engine: MeterEngine,
    decision: QuotaDecision,
    *,
    meter: str,
    period: BucketSize | str,
    status: int = 429,
) -> QuotaExceeded:
    """The :class:`QuotaExceeded` a refused ``decision`` is answered with."""
    now = _utc_now()
    window = period_window(period, now)
    return QuotaExceeded(
        meter=meter,
        dimension=decision.dimension_name,
        unit=await engine.dimension_unit(meter, decision.dimension_name),
        window=window,
        limit_value=decision.limit_value,
        remaining=decision.remaining,
        retry_after=window.seconds_until_end(now),
        status=status,
    )


async def enforce_quota(
    engine: MeterEngine,
    account_id: str,
    meter: str,
    dimension: str,
    period: BucketSize | str = BucketSize.MONTHLY,
    *,
    amount: float = 1.0,
    status: int = 429,
) -> QuotaDecision:
    """Refuse the usage about to be recorded if a rejecting quota forbids it.

    The one quota decision a handler makes before work whose size it knows:
    ``amount`` is that size (the tokens of a prompt, the bytes of an upload),
    and the check asks whether recording it would cross the cap, counting the
    account and every ancestor, exactly as :meth:`MeterEngine.check_quota`
    does. A ``reject`` quota that would be crossed raises
    :class:`QuotaExceeded`; a ``warn`` or ``throttle`` one is let through and
    counted, since the breach is the point of those. Returns the decision so a
    caller can show the headroom.

    This checks and does not hold headroom: two concurrent callers can both be
    allowed the last unit before either records. Where that matters, the
    reservation form is :meth:`MeterEngine.reserve_headroom`, which
    :class:`MeteringMiddleware` uses.
    """
    size = BucketSize(period)
    decision = await engine.check_quota(
        account_id, meter, dimension, size.value, amount
    )
    if decision.allowed:
        _quota_decisions_total.inc_tuple(("allow",))
        return decision
    if decision.action != QuotaAction.REJECT.value:
        _quota_decisions_total.inc_tuple((decision.action or "warn",))
        return decision
    _quota_decisions_total.inc_tuple(("reject",))
    raise await quota_refusal(engine, decision, meter=meter, period=size, status=status)


# ── MeteringMiddleware ────────────────────────────────────────────────────


@dataclass
class MeteringMiddleware:
    """Middleware that records multi-dimensional usage events per request.

    The dimension_extractor function extracts dimensions from request+response:
        def extract(request, response) -> dict[str, float]:
            return {"requests": 1, "bytes_out": len(response.body)}

    ``quota_amount`` is how many units of ``quota_dimension`` one request
    records, and it is what the pre-request quota check is made against, so a
    request that would cross the cap is refused rather than allowed and
    noticed by the next one. It is a number rather than a callable because the
    check runs BEFORE the handler and ``dimension_extractor`` cannot: an
    extractor reads the response. An application whose per-request amount is
    genuinely response-dependent — tokens generated, bytes streamed — checks
    the quota itself inside the handler, where the amount is known, and leaves
    ``quota_enforced`` off.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher, TenantEstablisher}),
        reason=(
            "Every account_resolver names the caller or the tenant they are "
            "acting in — a user id, an organization account. Installed outside "
            "either, the resolver sees an anonymous, unscoped request and the "
            "usage is recorded against the wrong account or none at all, which "
            "looks like a working meter until somebody reads the bill."
        ),
    )

    engine: MeterEngine
    meter_name: str = "http_requests"
    account_resolver: Callable | None = None
    dimension_extractor: Callable | None = None
    quota_enforced: bool = False
    quota_dimension: str = "requests"
    quota_amount: float = 1.0

    def __post_init__(self) -> None:
        # Neither callable is awaited on the request path. An async one would
        # return a coroutine object that is then used as an account id or a
        # dimensions mapping — both truthy, so nothing would report an error.
        require_sync_callable(
            self.account_resolver,
            owner="MeteringMiddleware",
            param="account_resolver",
        )
        require_sync_callable(
            self.dimension_extractor,
            owner="MeteringMiddleware",
            param="dimension_extractor",
        )

    async def __call__(self, request, call_next):

        account_id = (
            self.account_resolver(request)
            if self.account_resolver
            else resolve_account(request)
        )
        if account_id is None:
            return await call_next(request)

        # Pre-request quota check. The headroom this request will spend is
        # reserved in the same step, so every other request checked while this
        # one runs counts it — without that, K concurrent requests all passed
        # the last unit of a rejecting cap, since none had recorded yet.
        reservation: QuotaReservation | None = None
        if self.quota_enforced:
            decision, reservation = await self.engine.reserve_headroom(
                account_id,
                self.meter_name,
                self.quota_dimension,
                "monthly",
                amount=self.quota_amount,
            )
            if decision.allowed:
                _quota_decisions_total.inc_tuple(("allow",))
            elif decision.action == "reject":
                _quota_decisions_total.inc_tuple(("reject",))
                _logger.info(
                    "quota reached for {account}: {dim} at limit {limit}, "
                    "rejecting until the next period",
                    account=account_id,
                    dim=decision.dimension_name,
                    limit=decision.limit_value,
                )
                # The refusal enforce_quota raises: a quota is periodic, so
                # "when can I try again" has a real answer (Retry-After), and
                # the IETF headers name the cap that bound.
                refusal = await quota_refusal(
                    self.engine,
                    decision,
                    meter=self.meter_name,
                    period=BucketSize.MONTHLY,
                )
                return refusal.to_response()
            else:
                # Over the cap but not a rejecting one — the breach is the
                # point of a WARN limit, so it is counted rather than silent.
                _quota_decisions_total.inc_tuple((decision.action or "warn",))

        try:
            response = await call_next(request)

            # Extract dimensions and record
            if self.dimension_extractor:
                dims = self.dimension_extractor(request, response)
            else:
                dims = {"requests": 1}

            # Buffered: the per-request write is what made this middleware cost
            # 93% of throughput and put a hard per-account ceiling on it. The
            # flusher writes batches with the aggregates coalesced.
            try:
                await self.engine.record_buffered(self.meter_name, account_id, dims)
            except MeterInactiveError as exc:
                # The response is already made; a deactivated meter or account
                # records nothing, and turning a served request into a 500
                # would not un-serve it. Counted, so a meter left off by
                # mistake shows as a rate.
                _meter_records_refused.inc_tuple((exc.subject,))
        finally:
            # Released after the record, so the unit is never counted nowhere;
            # released on a failed request too, whose usage was never recorded.
            if reservation is not None:
                self.engine.release_headroom(reservation)
        return response


def resolve_account(request) -> str | None:
    """The account a request meters against, or None when it meters nothing.

    The single resolution authority: ``MeteringMiddleware`` uses it unless the
    application supplies its own ``account_resolver``, and the organizations
    package re-exports it so an organization-aware application and a plain one
    resolve identically.

    Precedence, most specific first:

    1. An organization-owned API key (``request.api_principal``) meters against
       its creating member inside that organization, or against the
       organization itself when the key has no creating user.
    2. An authenticated session user acting inside an organization meters
       against its membership account in THAT organization — the one the
       request resolved to, not necessarily the session's active one — which
       rolls up to the organization.
    3. Any other authenticated user meters against its own account.
    4. An anonymous request meters nothing.

    Every attribute read here is a declared field on ``Request`` and on every
    user type (``User``, ``SessionUser``, ``AnonymousUser``), so no dynamic
    attribute probing is involved and an application that never installs the
    organizations package resolves at step 3 or 4 at no extra cost.
    """
    principal = request.api_principal
    if principal is not None:
        if principal.user_id is not None:
            return member_account(principal.user_id, principal.org_id)
        return org_account(principal.org_id)
    user = request.user
    if user is None or not user.is_authenticated or user.id is None:
        return None
    org_id = request_org_id(request)
    if org_id is not None:
        return member_account(user.id, org_id)
    return user_account(user.id)


# ── Admin Registration ────────────────────────────────────────────────────


def register_metering_admin(admin) -> None:
    """Register all metering models with HyperAdmin."""
    admin.register(
        Meter,
        list_display=["name", "description", "is_active"],
        search_fields=["name", "description"],
        list_filter=["is_active"],
    )
    admin.register(
        MeterDimension,
        list_display=[
            "meter_id",
            "name",
            "dimension_type",
            "unit",
            "default_agg",
            "sort_order",
        ],
        list_filter=["dimension_type", "default_agg"],
    )
    admin.register(
        MeterAccount,
        list_display=[
            "account_id",
            "display_name",
            "account_type",
            "tier",
            "is_active",
        ],
        search_fields=["account_id", "display_name"],
        list_filter=["account_type", "tier", "is_active"],
    )
    admin.register(
        MeterQuota,
        list_display=[
            "account_id",
            "dimension_id",
            "period",
            "limit_value",
            "action",
            "is_active",
        ],
        list_filter=["period", "action", "is_active"],
    )
    admin.register(
        MeterAggregate,
        list_display=[
            "meter_id",
            "dimension_id",
            "account_id",
            "bucket_size",
            "bucket_start",
            "value_sum",
            "value_count",
        ],
        readonly_fields=["id", "updated_at"],
        list_filter=["bucket_size"],
    )
    admin.register(
        MeterCorrection,
        list_display=[
            "meter_id",
            "account_id",
            "grain",
            "applies_at",
            "corrects_event_key",
            "reason",
            "created_at",
        ],
        search_fields=["account_id", "idempotency_key", "corrects_event_key"],
        list_filter=["grain"],
    )


# ── Global Singleton ──────────────────────────────────────────────────────

_meter_engine: MeterEngine | None = None


def get_meter_engine() -> MeterEngine | None:
    """Get the global meter engine, or None if not configured."""
    return _meter_engine


def set_meter_engine(engine: MeterEngine | None) -> None:
    """Install ``engine`` as the process's meter engine (``None`` clears it).

    An installed engine is pinned (:meth:`MeterEngine.pin_process_lifetime`):
    every metered request reads it from here and calls it.
    """
    global _meter_engine
    if engine is not None:
        engine.pin_process_lifetime()
    _meter_engine = engine
