"""Runbook actions — a URL a service's incidents call on their moves (row C4).

An operator registers, per service, a URL to call when an incident of it
triggers, is acknowledged or is resolved: a remediation script, an
automation that restarts a host. Each call is the platform's outbound call
(``hyperdjango.outcalls``), signed with the action's secret, its answer
recorded; an action that ``may_resolve`` resolves the incident when its
answer says ``{"remediated": true}``.
"""

from typing import ClassVar

from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.outcalls import URL_MAX
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.catalog import PagerService

RUNBOOK_WRITER = "services.hyperpager.runbooks"
RUNBOOK_NAME_MAX = 64


class RunbookAction(TenantMixin, TimestampMixin, Model):
    """One URL a service's incidents call on some of their moves."""

    class Meta:
        table = "hp_runbook_actions"
        write_authority = RUNBOOK_WRITER
        unique_together = [("service_id", "name")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    name: str = Field(min_length=1, max_length=RUNBOOK_NAME_MAX)
    url: str = Field(min_length=1, max_length=URL_MAX)
    event_types: list[str] = Field(default_factory=list)
    """The incident moves it is called on (``pager.incident.triggered`` …)."""
    enabled: bool = Field(default=True)
    may_resolve: bool = Field(default=False)
    """An answer ``{"remediated": true}`` resolves the incident (unless it
    resolves by a person only)."""
    secret: str = create_field(EncryptedField(), exclude=True)
    """Signs every call (``Hyper-Signature``, as webhooks are signed)."""


__all__ = ["RUNBOOK_NAME_MAX", "RUNBOOK_WRITER", "RunbookAction"]
