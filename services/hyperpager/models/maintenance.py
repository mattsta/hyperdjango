"""Maintenance windows — a span in which a service's events page nobody
(row C11). ``services.hyperpager.maintenance_windows`` is the one writer."""

from datetime import datetime
from typing import ClassVar

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.catalog import PagerService

MAINTENANCE_WRITER = "services.hyperpager.maintenance_windows"
REASON_MAX = 500


class MaintenanceWindow(TenantMixin, TimestampMixin, Model):
    """``[starts_at, ends_at)`` on one service: its events are recorded and
    folded into their alerts but open no incident — but for the severities
    in ``pass_severities``, which page as ever. Its end re-evaluates the
    alerts it held still open."""

    class Meta:
        table = "hp_maintenance_windows"
        write_authority = MAINTENANCE_WRITER
        indexes = [
            Index(
                fields=("service_id", "ends_at"), name="idx_hp_maintenance_service_end"
            )
        ]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE")
    starts_at: datetime = Field()
    ends_at: datetime = Field()
    reason: str = Field(default="", max_length=REASON_MAX)
    pass_severities: list[str] = Field(default_factory=list)
    """Severities that page during the window (``critical`` …)."""
    created_by: int | None = Field(default=None)
    generation: int = Field(default=1, ge=1)
    """Raised by every change of its end: the seq of its end deadline."""
    released_at: datetime | None = Field(default=None)
    """When its end re-evaluated the alerts it held."""


__all__ = ["MAINTENANCE_WRITER", "REASON_MAX", "MaintenanceWindow"]
