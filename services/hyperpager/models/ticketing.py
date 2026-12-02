"""Ticketing — opening a HyperTicket ticket for an incident (row C14).

No table is shared with the helpdesk (plan D2): an organization configures
the helpdesk's address and an organization key the helpdesk minted (with
``hyperticket.tickets.write``), and the pager opens a ticket through the
helpdesk's API — an outbound call — and records, on its own side, which
ticket an incident got.
"""

from typing import ClassVar

from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.outcalls import URL_MAX
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.incidents import Incident, Urgency

TICKETING_WRITER = "services.hyperpager.ticketing"
TICKET_TYPE_MAX = 64
TICKET_NUMBER_MAX = 64


class TicketIntegration(TenantMixin, TimestampMixin, Model):
    """An organization's helpdesk: where tickets are opened, with what key,
    and which incidents open one on their own."""

    class Meta:
        table = "hp_ticket_integrations"
        write_authority = TICKETING_WRITER
        unique_together = [("tenant_id",)]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    base_url: str = Field(min_length=1, max_length=URL_MAX)
    """The helpdesk's address (``https://help.example``)."""
    api_key: str = create_field(EncryptedField(), exclude=True)
    """The helpdesk's organization key — sent per attempt, never stored with
    a call, never answered."""
    ticket_type: str = Field(default="incident", max_length=TICKET_TYPE_MAX)
    auto_urgency: Urgency | None = Field(default=None)
    """An incident of this urgency opens a ticket when it triggers (None:
    only a person opens one)."""
    enabled: bool = Field(default=True)


class IncidentTicket(TenantMixin, TimestampMixin, Model):
    """The helpdesk ticket an incident got — the back-link's other end."""

    class Meta:
        table = "hp_incident_tickets"
        write_authority = TICKETING_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE", unique=True)
    ticket_id: int = Field(ge=1)
    ticket_number: str = Field(default="", max_length=TICKET_NUMBER_MAX)
    ticket_url: str = Field(default="", max_length=URL_MAX)
    """The ticket's page at the helpdesk."""


__all__ = [
    "TICKETING_WRITER",
    "IncidentTicket",
    "TicketIntegration",
]
