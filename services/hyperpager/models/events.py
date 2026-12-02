"""Integration keys and the events they bring in (plan row B1).

An ``Alert`` is one lifetime of what a ``(service, dedup_key)`` names, folded
from its events (row B2).

An ``IntegrationKey`` is one pager service's routing key: an organization's
resource key (:mod:`hyperdjango.orgs.resource_keys`) naming the service, sent
in an event's body (``routing_key``, PagerDuty Events v2), as Alertmanager's
Basic password, or in ``X-Routing-Key``. A ``PagerEvent`` is one event as it
was received — written before the ``202`` answers (claim I13), so an event
the caller was told was accepted is never lost; the alert it opens or updates
is row B2's.
"""

from datetime import datetime, timedelta
from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.orgs.resource_keys import TenantSignedKeyMixin
from hyperdjango.retention import Retention
from hyperdjango.tenancy import TenantKind, TenantMixin
from hyperdjango.types import JSONValue
from services.hyperpager.models.catalog import (
    GROUPING_WINDOW_MAX_SECONDS,
    Grouping,
    PagerService,
)
from services.hyperpager.models.incidents import (
    ACTOR_VIA_MAX,
    INCIDENTS_WRITER,
    Incident,
    Urgency,
)

EVENTS_WRITER = "services.hyperpager.events"
"""The one module that writes events (plan §5.1)."""

INTEGRATION_KEY_PREFIX = "hp_int_"
DEDUP_KEY_MAX = 255
SUMMARY_MAX = 1024
SHORT_TEXT_MAX = 255
REFUSAL_MAX = 500
ORIGIN_IDS_MAX = 16
"""The longest origin chain an event may state (``Hyper-Origin``)."""
ORIGIN_ID_MAX = 128
"""The longest one id of a chain (the webhook event-id alphabet's bound)."""

EVENT_RETENTION = timedelta(days=30)
"""How long an event is kept once it has settled (``PagerEvent.settles_at``)."""


class EventAction(Enum):
    """What an event asks of its alert (Events v2 ``event_action``)."""

    TRIGGER = "trigger"
    ACKNOWLEDGE = "acknowledge"
    RESOLVE = "resolve"


class Severity(Enum):
    """How bad the source says it is (Events v2 ``payload.severity``)."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class IntegrationKey(TenantSignedKeyMixin, TimestampMixin, Model):
    """One pager service's routing key (shown once; rotatable; revocable)."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION
    max_active_per_tenant: ClassVar[int] = 500

    class Meta:
        table = "hp_integration_keys"

    class TokenConfig:
        key_display_prefix = INTEGRATION_KEY_PREFIX

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    mapping: dict[str, JSONValue] | None = Field(default=None)
    """How a source's own JSON posted to ``/v2/webhook`` with this key becomes
    events (``services.hyperpager.mapping``; validated when it is set). None:
    the key speaks Events v2 and Alertmanager only."""
    last_refused_at: datetime | None = Field(default=None)
    """When this key's source last sent something ingest refused (row C33)."""
    last_refusal: str = Field(default="", max_length=REFUSAL_MAX)
    """What that answer said."""


class AlertState(Enum):
    """Where one alert lifetime stands (derived by the fold, stored for
    queries)."""

    TRIGGERED = "triggered"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class Alert(TenantMixin, IntervalLedgerMixin, TimestampMixin, Model):
    """One lifetime of the alert a ``(service, dedup_key)`` names:
    ``[valid_from, valid_until)`` in the events' effective instants, open
    while unresolved. The ledger's exclusion constraint is claim I4 — never
    two alerts of one key at one instant — held by the database for every
    writer. Folded from the key's events (:mod:`services.hyperpager.alert_fold`)
    by the event intake, the one writer.

    ``opened_by_event_id`` is the alert's identity: its earliest-received
    trigger, which no later event changes. A plain integer, not a foreign key
    — the events reference their alert, and a key each way would be a cycle.
    """

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_alerts"
        # The intake folds lifetimes; the incident machine links them to
        # their incident.
        write_authority = (EVENTS_WRITER, INCIDENTS_WRITER)
        indexes = [
            # The open alerts (a heartbeat's, a window's release, the gauge).
            Index(
                fields=("service_id", "dedup_key"),
                where=(
                    f"state IN ('{AlertState.TRIGGERED.value}', "
                    f"'{AlertState.ACKNOWLEDGED.value}')"
                ),
                name="idx_hp_alerts_open",
            ),
            # The grouping corpus: a service's newest alerts with an incident.
            Index(
                fields=("service_id", "-valid_from", "-id"),
                where="incident_id IS NOT NULL",
                name="idx_hp_alerts_grouped",
            ),
        ]

    class LedgerConfig:
        key = ("service_id", "dedup_key")

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE")
    dedup_key: str = Field(min_length=1, max_length=DEDUP_KEY_MAX)
    opened_by_event_id: int = Field(unique=True)
    state: AlertState = Field(default=AlertState.TRIGGERED)
    acknowledged_at: datetime | None = Field(default=None)
    summary: str = Field(default="", max_length=SUMMARY_MAX)
    source: str = Field(default="", max_length=SHORT_TEXT_MAX)
    severity: Severity | None = Field(default=None)
    event_count: int = Field(default=0, ge=0)
    coalesced_count: int = Field(default=0, ge=0)
    """Events counted in ``event_count`` but not stored as rows: the
    identical same-instant repeats counted on its stored events
    (``PagerEvent.repeats``, row B14), and the settled events a compaction
    deleted once the stored history passed ``events.ALERT_HISTORY_MAX`` (with
    their repeats)."""
    last_event_at: datetime = Field()
    compacted_before: datetime | None = Field(default=None)
    """The horizon of the alert's last compaction (None: never compacted).
    Its events before it are the ones a compaction kept — its identity, its
    earliest trigger, its newest trigger and acknowledgement before it, its
    first acknowledgement, the event its incident was decided from — the rest
    are counted in ``coalesced_count``. The intake orders an event that would
    land inside ``[valid_from, compacted_before)`` at ``compacted_before``, so
    no fold ever reads the history that is gone."""
    compacted_min_id: int | None = Field(default=None)
    compacted_max_id: int | None = Field(default=None)
    """The smallest and largest id a compaction of this alert deleted: an
    explanation asked for an event of the alert in that range answers that it
    was compacted, not that it never was."""
    incident_id: int | None = Field(
        default=None, foreign_key=Incident, on_delete="SET NULL", index=True
    )


class PagerEvent(TenantMixin, TimestampMixin, Model):
    """One event as received, before anything is decided about it."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_events"
        # The intake writes events; the retention sweeper deletes the settled.
        write_authority = (EVENTS_WRITER, "hyperdjango.retention")
        retention = Retention.at_expiry("settles_at", grace=EVENT_RETENTION)
        indexes = [
            Index(
                fields=("service_id", "dedup_key", "effective_at"),
                name="idx_hp_events_service_dedup",
            ),
            Index(fields=("settles_at",), name="idx_hp_events_settles_at"),
            # An alert's events, newest last: a compaction's and a refold's
            # "latest trigger" is one backward step instead of a sort of the
            # alert's whole history (measured 0.95 ms → one index probe).
            # Its leading column serves the alert foreign key too.
            Index(
                fields=("alert_id", "action", "effective_at", "id"),
                name="idx_hp_events_alert_latest",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE")
    integration_key_id: int | None = Field(
        default=None, foreign_key=IntegrationKey, on_delete="SET NULL", index=True
    )
    action: EventAction = Field()
    dedup_key: str = Field(min_length=1, max_length=DEDUP_KEY_MAX)
    # When this platform received it — the instant deadlines are measured
    # from (D12) — and when the source says it happened (kept as data).
    received_at: datetime = Field()
    source_time: datetime | None = Field(default=None)
    # The instant the alert fold orders this event at
    # (alert_fold.effective_instant), and the alert lifetime it belongs to
    # (None: an acknowledge or resolve that found no open alert).
    effective_at: datetime = Field()
    alert_id: int | None = Field(default=None, foreign_key=Alert, on_delete="SET NULL")
    # The instant after which no fold reads this event again: its lifetime's
    # end (or, belonging to none, its own instant) plus the source skew bound
    # — every later event is ordered at or after now less that bound, so it
    # can only refold from a later lifetime. None while its alert is open.
    # Retention deletes it EVENT_RETENTION after that (row B2r).
    settles_at: datetime | None = Field(default=None)
    repeats: int = Field(default=0, ge=0)
    """Triggers received after this one stating exactly what it does AT ITS
    effective instant, counted here instead of stored (row B14): they tie
    with it on everything the fold orders by, so no later event can be
    ordered between them and it, and they travel with it to whatever
    lifetime a refold puts it in. Each is counted on that alert too
    (``event_count``, ``coalesced_count``)."""
    summary: str = Field(default="", max_length=SUMMARY_MAX)
    source: str = Field(default="", max_length=SHORT_TEXT_MAX)
    severity: Severity | None = Field(default=None)
    """The severity the routing rules decided (``set severity``), else the
    one the source stated (``stated_severity``)."""
    component: str = Field(default="", max_length=SHORT_TEXT_MAX)
    group: str = Field(default="", max_length=SHORT_TEXT_MAX)
    event_class: str = Field(default="", max_length=SHORT_TEXT_MAX)
    custom_details: dict[str, JSONValue] = Field(default_factory=dict)
    # What the event-stage routing rules decided about it (plan D23, F5).
    stated_severity: Severity | None = Field(default=None)
    """The severity as the source sent it."""
    urgency: Urgency | None = Field(default=None)
    """The urgency an incident it opens takes unless the incident stage
    decides another."""
    priority: int | None = Field(default=None, ge=1, le=5)
    labels: dict[str, str] = Field(default_factory=dict)
    suppressed: bool = Field(default=False)
    """Recorded and folded into its alert, but it moves no incident."""
    grouping: Grouping | None = Field(default=None)
    """How an alert it opens is grouped, when a rule decided it (``set
    grouping``); None: by the alert's service's setting (row C12)."""
    grouping_window_seconds: int | None = Field(
        default=None, ge=0, le=GROUPING_WINDOW_MAX_SECONDS
    )
    """The window a rule decided (``set grouping_window``); None: the
    service's."""
    origin: list[str] = Field(default_factory=list)
    """The moves that led to this event, oldest first, as the caller sent
    them in ``Hyper-Origin`` (at most ``ORIGIN_IDS_MAX``; empty: a monitor
    sent it). Its length is the event's hop count (row C18)."""
    maintenance_window_id: int | None = Field(default=None, index=True)
    """The maintenance window that suppressed it (row C11): its end
    re-evaluates the alert this event opened."""
    looped: bool = Field(default=False)
    """Its origin reached the deployment's hop bound: recorded and folded
    into its alert, suppressed, and nothing it did was published — the end
    of an automation loop."""
    routed_from_service_id: int | None = Field(default=None)
    """The integration key's service, when a rule routed the event to
    ``service_id`` instead."""
    decision: dict[str, JSONValue] = Field(default_factory=dict)
    """The rule versions in force and the rule that decided each field."""


class CorrectionKind(Enum):
    """How a person corrected an alert's grouping (row C20)."""

    MERGE = "merge"
    """Its incident was merged into another."""
    MOVE = "move"
    """It was moved into another open incident (or, holding none, into one)."""
    SPLIT = "split"
    """It was taken out into an incident of its own."""


class GroupingCorrection(TenantMixin, TimestampMixin, Model):
    """A person's correction of where one alert belongs — the human label
    that makes a service's history a labelled corpus for grouping's
    evaluation (row C20, research note R4 §4.5)."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_grouping_corrections"
        write_authority = INCIDENTS_WRITER
        indexes = [
            Index(
                fields=("service_id", "at"), name="idx_hp_grouping_corrections_service"
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE")
    alert_id: int = Field(foreign_key=Alert, on_delete="CASCADE", index=True)
    kind: CorrectionKind = Field()
    from_incident_id: int | None = Field(
        default=None, foreign_key=Incident, on_delete="SET NULL"
    )
    to_incident_id: int | None = Field(
        default=None, foreign_key=Incident, on_delete="SET NULL"
    )
    actor_id: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
    actor_via: str = Field(default="", max_length=ACTOR_VIA_MAX)
    at: datetime = Field()
