"""Heartbeat monitors — a job that must keep checking in (row C10).

``services.hyperpager.heartbeats`` is the one writer: a ping moves its
deadline, a missed deadline triggers the heartbeat's alert, the next ping
resolves it.
"""

from datetime import datetime
from typing import ClassVar

from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import Severity

HEARTBEAT_WRITER = "services.hyperpager.heartbeats"
HEARTBEAT_NAME_MAX = 64
INTERVAL_MIN_SECONDS = 60
INTERVAL_MAX_SECONDS = 7 * 24 * 3600
GRACE_MAX_SECONDS = 24 * 3600


class HeartbeatState(Enum):
    NEW = "new"
    """Never pinged; due from its creation."""
    UP = "up"
    DOWN = "down"
    """Missed: its alert is triggered until the next ping."""
    PAUSED = "paused"
    """Expects nothing until it pings again."""


class Heartbeat(TenantMixin, TimestampMixin, Model):
    """One job a service expects to ping at least every ``interval_seconds``
    (``grace_seconds`` allowed on top)."""

    class Meta:
        table = "hp_heartbeats"
        write_authority = HEARTBEAT_WRITER
        unique_together = [("service_id", "name")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    name: str = Field(min_length=1, max_length=HEARTBEAT_NAME_MAX)
    interval_seconds: int = Field(ge=INTERVAL_MIN_SECONDS, le=INTERVAL_MAX_SECONDS)
    grace_seconds: int = Field(default=0, ge=0, le=GRACE_MAX_SECONDS)
    severity: Severity = Field(default=Severity.CRITICAL)
    """What its alert says when it misses."""
    state: HeartbeatState = Field(default=HeartbeatState.NEW)
    pings: int = Field(default=0, ge=0)
    generation: int = Field(default=0, ge=0)
    """Raised by every reschedule (a ping, an unpause, an interval change):
    the seq of its one queued miss deadline, so a superseded one fires
    nothing."""
    last_ping_at: datetime | None = Field(default=None)
    expected_by: datetime | None = Field(default=None)
    """When its queued miss deadline is due (None while paused)."""


__all__ = [
    "GRACE_MAX_SECONDS",
    "HEARTBEAT_NAME_MAX",
    "HEARTBEAT_WRITER",
    "INTERVAL_MAX_SECONDS",
    "INTERVAL_MIN_SECONDS",
    "Heartbeat",
    "HeartbeatState",
]
