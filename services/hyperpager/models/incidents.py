"""Incidents and their transitions (plan row B3).

An ``Incident`` is what people are paged about: one or more alerts of one
service, grouped by the service's rule, with an urgency from its rule. Its
state moves only through :mod:`services.hyperpager.incidents` (the machine),
one compare-and-set per transition; every transition is an
``IncidentTransition`` row with its ``seq`` (what an outbound event's id is
built from, plan D15), its cause and its actor, and an activity event.

The transition log is not ``Meta.append_only``: that trigger refuses every
DELETE, and an organization's purge removes its rows through the cascade
from its services. One writer — the machine, the table's whole-table write
authority — and a unique ``(incident_id, seq)`` are what keep it a log.
"""

from datetime import datetime
from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from hyperdjango.types import JSONValue
from services.hyperpager.models.catalog import (
    ACK_TIMEOUT_MAX_MINUTES,
    AUTO_RESOLVE_MAX_MINUTES,
    PagerService,
    ResolutionRule,
)
from services.hyperpager.models.escalation import EscalationPolicy

INCIDENTS_WRITER = "services.hyperpager.incidents"
"""The one module that writes incidents and their transitions."""

INCIDENT_TITLE_MAX = 1024
GROUPING_KEY_MAX = 64
"""A grouping key is a SHA-256 hex digest."""
ACTOR_VIA_MAX = 16
NOTE_MAX = 4000
"""The longest note a responder writes on an incident."""
POSTMORTEM_MAX = 100_000
"""The longest postmortem text kept for an incident."""


class IncidentState(Enum):
    TRIGGERED = "triggered"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


_OPEN_SQL = (
    f"state IN ('{IncidentState.TRIGGERED.value}', "
    f"'{IncidentState.ACKNOWLEDGED.value}')"
)
"""An open incident, as an index predicate."""


class Urgency(Enum):
    HIGH = "high"
    LOW = "low"


class TransitionCause(Enum):
    """Why an incident moved."""

    ALERT_TRIGGERED = "alert_triggered"
    """An alert was grouped into a new incident."""
    ALERT_ACKNOWLEDGED = "alert_acknowledged"
    """The source acknowledged one of its alerts."""
    ALERTS_RESOLVED = "alerts_resolved"
    """Every alert of the incident resolved."""
    ACKNOWLEDGED = "acknowledged"
    """A person (or a key acting for one) acknowledged it."""
    RESOLVED = "resolved"
    """A person resolved it."""
    ACK_TIMEOUT = "ack_timeout"
    """Acknowledged, and nobody resolved it within the service's ack timeout."""
    SNOOZE_ENDED = "snooze_ended"
    """A snooze ran out with the incident still acknowledged."""
    REASSIGNED = "reassigned"
    """A person handed it to someone else, who is paged now."""
    AUTO_RESOLVED = "auto_resolved"
    """Open for the service's auto-resolve time since it was last triggered."""
    ALERT_RESOLVED = "alert_resolved"
    """One of its alerts resolved, and the service resolves on any one."""
    REMEDIATED = "remediated"
    """A runbook action that may resolve reported it remediated (row C4)."""
    MERGED = "merged"
    """A person moved its alerts into another incident (row C20)."""


class Incident(TenantMixin, TimestampMixin, Model):
    """One incident of one service."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_incidents"
        write_authority = INCIDENTS_WRITER
        # Every reading of the open work names the open states, so it reads
        # only the open incidents — never a service's whole history.
        indexes = [
            # The status-page sink (worst open urgency) and the open-work gauges
            # (open counts by state and urgency, index only).
            Index(
                fields=("service_id", "urgency"),
                include=("state",),
                where=_OPEN_SQL,
                name="idx_hp_incidents_open_urgency",
            ),
            # Window grouping: a service's newest open incident.
            Index(
                fields=("service_id", "-triggered_at", "-id"),
                where=_OPEN_SQL,
                name="idx_hp_incidents_open_triggered",
            ),
            # Similar grouping: the open incidents most recently grouped into.
            Index(
                fields=("service_id", "-grouped_at", "-id"),
                where=_OPEN_SQL,
                name="idx_hp_incidents_open_grouped",
            ),
            # Content grouping: a service's open incidents of one key.
            Index(
                fields=("service_id", "grouping_key", "-grouped_at"),
                where=_OPEN_SQL,
                name="idx_hp_incidents_open_grouping_key",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    title: str = Field(default="", max_length=INCIDENT_TITLE_MAX)
    urgency: Urgency = Field(default=Urgency.HIGH)
    state: IncidentState = Field(default=IncidentState.TRIGGERED)
    seq: int = Field(default=1, ge=1, big=True)
    """The number of the last transition — every transition raises it."""
    triggered_at: datetime = Field()
    acknowledged_at: datetime | None = Field(default=None)
    acknowledged_by: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    resolved_at: datetime | None = Field(default=None)
    resolved_by: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    alert_count: int = Field(default=0, ge=0)
    snoozed_until: datetime | None = Field(default=None)
    """While acknowledged: when it triggers again unless resolved first."""
    triggers: int = Field(default=1, ge=1)
    """How many times it was triggered (1 at open, +1 per re-trigger) — the
    seq of its auto-resolve deadline, so a re-trigger restarts the clock."""
    snoozes: int = Field(default=0, ge=0)
    """How many times it was snoozed — the seq of its snooze deadline, so
    only the latest snooze fires."""
    # What the incident-stage routing rules decided when it opened or last
    # triggered (plan D23, F5): read by its ack timeout, auto-resolve,
    # resolution and escalation, never the service's settings afterwards.
    priority: int | None = Field(default=None, ge=1, le=5)
    labels: dict[str, str] = Field(default_factory=dict)
    ack_timeout_seconds: int = Field(default=0, ge=0, le=ACK_TIMEOUT_MAX_MINUTES * 60)
    """Acknowledged this long and still open: it triggers again (0: never)."""
    auto_resolve_seconds: int = Field(default=0, ge=0, le=AUTO_RESOLVE_MAX_MINUTES * 60)
    """Open this long since it last triggered: it resolves (0: never)."""
    resolution: ResolutionRule = Field(default=ResolutionRule.ALL_ALERTS)
    policy_id: int | None = Field(
        default=None, foreign_key=EscalationPolicy, on_delete="SET NULL"
    )
    """The escalation policy it pages (None: nobody — unrouted)."""
    decision: dict[str, JSONValue] = Field(default_factory=dict)
    """The rule versions in force and the rule that decided each field."""
    # How later alerts find it (row C12): the opening alert's grouping key and
    # token set, and when an alert was last grouped into it (a rolling
    # window's anchor; its opening instant until then).
    grouping_key: str = Field(default="", max_length=GROUPING_KEY_MAX)
    grouping_tokens: list[str] = Field(default_factory=list)
    grouped_at: datetime | None = Field(default=None)


class IncidentTransition(TenantMixin, TimestampMixin, Model):
    """One move of one incident, in order."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_incident_transitions"
        write_authority = INCIDENTS_WRITER
        unique_together = [("incident_id", "seq")]

    id: int = Field(primary_key=True, auto=True)
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE")
    seq: int = Field(ge=1, big=True)
    from_state: IncidentState | None = Field(default=None)
    to_state: IncidentState = Field()
    cause: TransitionCause = Field()
    actor_id: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
    actor_via: str = Field(default="", max_length=ACTOR_VIA_MAX)
    at: datetime = Field()


class IncidentNote(TenantMixin, TimestampMixin, Model):
    """What a responder wrote on an incident (plan row D2): part of its
    timeline beside the moves and the pages. Deleted with its incident."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_incident_notes"
        write_authority = INCIDENTS_WRITER

    id: int = Field(primary_key=True, auto=True)
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE", index=True)
    author_id: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
    body: str = Field(min_length=1, max_length=NOTE_MAX)
    at: datetime = Field()


class IncidentPostmortem(TenantMixin, TimestampMixin, Model):
    """An incident's postmortem, once someone saved one (plan row D12) —
    until then it is a draft written from the timeline, stored nowhere.
    Deleted with its incident."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_incident_postmortems"
        write_authority = INCIDENTS_WRITER

    id: int = Field(primary_key=True, auto=True)
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE", unique=True)
    body: str = Field(min_length=1, max_length=POSTMORTEM_MAX)
    updated_by: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
