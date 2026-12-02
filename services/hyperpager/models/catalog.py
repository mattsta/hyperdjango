"""The service catalog — the things an organization's alerts are about.

A ``PagerService`` is what monitoring reports on and what an incident belongs
to: "Payments API", "Primary database". Events arrive for a service (through
its integration keys, row B1), are grouped into its incidents, and are routed
by its escalation policy (row B4, ``escalation_policy_id``).
"""

from typing import ClassVar

from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.teams import CATALOG_WRITER, Team

SERVICE_NAME_MAX = 100
SERVICE_DESCRIPTION_MAX = 2000
GROUPING_WINDOW_MAX_SECONDS = 24 * 3600
"""The longest grouping window — and the oldest incident a rolling window
still groups into."""
GROUPING_FIELDS_MAX = 8
GROUPING_FIELD_MAX = 128
ACK_TIMEOUT_MAX_MINUTES = 24 * 60
AUTO_RESOLVE_MAX_MINUTES = 30 * 24 * 60


class Grouping(Enum):
    """How a service's new alerts become incidents."""

    PER_ALERT = "per_alert"
    """Every new alert is an incident of its own."""
    WINDOW = "window"
    """A new alert joins the service's open incident triggered within
    ``grouping_window_seconds``; otherwise it opens one."""
    CONTENT = "content"
    """A new alert joins the service's open incident whose grouping key —
    the values of the service's ``grouping_fields``, every one equal — is
    the alert's, last grouped into within ``grouping_window_seconds`` (the
    window rolls); otherwise it opens one (row C12)."""
    SIMILAR = "similar"
    """A new alert joins the service's most similar open incident (Jaccard
    of their token sets at least ``grouping_similarity_percent``), last
    grouped into within ``grouping_window_seconds`` (the window rolls);
    otherwise it opens one (row C12)."""


class UrgencyRule(Enum):
    """How a service's incident urgency is decided."""

    HIGH = "high"
    LOW = "low"
    BY_SEVERITY = "by_severity"
    """critical and error are high; warning and info are low."""


class ResolutionRule(Enum):
    """When a service's incident resolves on its own (plan §3, I9)."""

    ALL_ALERTS = "all_alerts"
    """When every alert of the incident is resolved by its source."""
    ANY_ALERT = "any_alert"
    """When any one of its alerts is resolved by its source."""
    HUMAN_ONLY = "human_only"
    """Never from its alerts: a person resolves it (or the auto-resolve)."""


class PagerService(TenantMixin, TimestampMixin, Model):
    """One thing an organization is paged about."""

    class Meta:
        table = "hp_services"
        write_authority = CATALOG_WRITER
        unique_together = [("tenant_id", "name")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(min_length=1, max_length=SERVICE_NAME_MAX)
    description: str = Field(default="", max_length=SERVICE_DESCRIPTION_MAX)
    team_id: int | None = Field(
        default=None, foreign_key=Team, on_delete="SET NULL", index=True
    )
    grouping: Grouping = Field(default=Grouping.PER_ALERT)
    grouping_window_seconds: int = Field(
        default=0, ge=0, le=GROUPING_WINDOW_MAX_SECONDS
    )
    grouping_fields: list[str] = Field(default_factory=list)
    """What ``content`` grouping compares: event fields and labels by the
    rules' names (``event.component``, ``labels.cluster``,
    ``event.details.region`` …), at most ``GROUPING_FIELDS_MAX``."""
    grouping_similarity_percent: int = Field(default=60, ge=1, le=100)
    """How alike ``similar`` grouping wants an alert and an incident."""
    urgency_rule: UrgencyRule = Field(default=UrgencyRule.BY_SEVERITY)
    resolution_rule: ResolutionRule = Field(default=ResolutionRule.ALL_ALERTS)
    auto_resolve_minutes: int = Field(default=0, ge=0, le=AUTO_RESOLVE_MAX_MINUTES)
    """An incident still open this long after it was (last) triggered is
    resolved (0: never)."""
    ack_timeout_minutes: int = Field(default=0, ge=0, le=ACK_TIMEOUT_MAX_MINUTES)
    """An acknowledged incident nobody resolved in this long triggers again
    (0: never)."""
    # Who its incidents page (row B4); None: a service nobody is paged for
    # yet — the doctor names it. A policy in use cannot be deleted.
    escalation_policy_id: int | None = Field(
        default=None, foreign_key=EscalationPolicy, on_delete="RESTRICT", index=True
    )
