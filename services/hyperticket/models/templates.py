"""
Ticket template and canned response models.

TicketTemplate pre-fills ticket fields for common request types.
CannedResponse is in comments.py (co-located with Comment model).
"""

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantMixin
from hyperdjango.types import JSONValue


class TicketTemplate(TenantMixin, TimestampMixin, Model):
    """Pre-filled ticket template for common request types."""

    class Meta:
        table = "ht_ticket_templates"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    ticket_type_id: int = Field(default=0)  # FK to TicketTypeConfig
    priority_id: int = Field(default=0)  # FK to PriorityConfig
    default_title: str = Field(default="")
    default_body: str = Field(default="")
    default_tags: list[int] = Field(default_factory=list)  # Tag ids
    default_team_id: int = Field(default=0)  # FK to Team
    # Custom field values a ticket made from the template starts with.
    custom_fields: dict[str, JSONValue] = Field(default_factory=dict)
