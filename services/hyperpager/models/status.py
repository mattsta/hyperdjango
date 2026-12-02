"""Status pages — what an organization tells the public about its services
(row C19).

A :class:`StatusPage` names, under public names, some of the organization's
services (:class:`StatusComponent`). A component's status is derived from its
service's open incidents — never typed in — and every change of it is a
:class:`StatusChange` row, appended by the incident moves that cause it: the
read model the public page and its feeds are answered from. No incident's
title, id or detail is in any of it.
"""

from datetime import datetime
from typing import ClassVar

from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.catalog import PagerService

STATUS_WRITER = "services.hyperpager.status"
SLUG_MAX = 64
TITLE_MAX = 200
DESCRIPTION_MAX = 1000
COMPONENT_NAME_MAX = 100


class ComponentStatus(Enum):
    """What the public is told about a component."""

    OPERATIONAL = "operational"
    """No open incident."""
    DEGRADED = "degraded"
    """An open low-urgency incident."""
    MAJOR_OUTAGE = "major_outage"
    """An open high-urgency incident."""
    MAINTENANCE = "maintenance"
    """Operational, inside a maintenance window (answered, never stored)."""


class StatusPage(TenantMixin, TimestampMixin, Model):
    """A public page of some of the organization's services."""

    class Meta:
        table = "hp_status_pages"
        write_authority = STATUS_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    slug: str = Field(min_length=1, max_length=SLUG_MAX, unique=True)
    """Its public address, ``/status/<slug>`` — unique across organizations."""
    title: str = Field(min_length=1, max_length=TITLE_MAX)
    description: str = Field(default="", max_length=DESCRIPTION_MAX)
    enabled: bool = Field(default=True)


class StatusComponent(TenantMixin, TimestampMixin, Model):
    """One service on a page, under its public name."""

    class Meta:
        table = "hp_status_components"
        write_authority = STATUS_WRITER
        # A page names each service once; its names are distinct because the
        # one writer states the whole set, checked, under the page's lock —
        # not a constraint, so two components may swap names in one write.
        unique_together = [("page_id", "service_id")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    page_id: int = Field(foreign_key=StatusPage, on_delete="CASCADE")
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    name: str = Field(min_length=1, max_length=COMPONENT_NAME_MAX)
    position: int = Field(default=0, ge=0)
    status: ComponentStatus = Field(default=ComponentStatus.OPERATIONAL)
    """Its status now — the last of its changes, written with each one (so a
    reading never looks for the newest change)."""
    since: datetime | None = Field(default=None)
    """When its last change came (None: none yet)."""


class StatusChange(TenantMixin, TimestampMixin, Model):
    """A component's status from ``at`` on (until its next change)."""

    class Meta:
        table = "hp_status_changes"
        write_authority = STATUS_WRITER
        indexes = [
            Index(fields=("component_id", "at"), name="idx_hp_status_changes_component")
        ]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    component_id: int = Field(foreign_key=StatusComponent, on_delete="CASCADE")
    status: ComponentStatus = Field()
    at: datetime = Field()


__all__ = [
    "COMPONENT_NAME_MAX",
    "DESCRIPTION_MAX",
    "SLUG_MAX",
    "STATUS_WRITER",
    "TITLE_MAX",
    "ComponentStatus",
    "StatusChange",
    "StatusComponent",
    "StatusPage",
]
