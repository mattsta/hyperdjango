"""
Ticket model — the core entity of HyperTicket.

Uses all major platform mixins: TenantMixin (multi-tenancy), TimestampMixin (auto-timestamps),
SoftDeleteMixin (soft delete), VersionedMixin (every change keeps the version it replaced), IDMixin (opaque IDs).

State, priority, and type reference DB-driven config models (not hardcoded enums).
"""

from datetime import datetime

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Index
from hyperdjango.postgres import SearchSpec
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.tenancy import TenantMixin
from hyperdjango.timeline import StatusTimelineMixin
from hyperdjango.types import JSONValue

from .workflow_config import (
    PriorityConfig,
    TicketStateConfig,
    TicketTypeConfig,
)

#: The rows a ticket list reads: live, current versions. A ticket's history
#: rows (VersionedMixin) stay out of the list indexes, so they grow with the
#: tickets, not with the number of changes made to them.
_LIVE_CURRENT = "is_deleted = FALSE AND is_current = TRUE"
EXTERNAL_REF_MAX = 200
"""The longest reference another system names a ticket by."""


class TicketSource(Enum):
    WEB = "web"
    EMAIL = "email"
    API = "api"
    PORTAL = "portal"


class Ticket(
    TenantMixin,
    StatusTimelineMixin,
    TimestampMixin,
    SoftDeleteMixin,
    VersionedMixin,
    IDMixin,
):
    """Support ticket — the central entity.

    References DB-driven workflow configs for state/priority/type.
    Supports parent/child (split) and merge relationships.

    Status categories (via StatusTimelineMixin):
    - moderation: locked, muted — enforced via has_status("moderation", "locked")
      / ("moderation", "muted")
    """

    class Meta:
        table = "ht_tickets"
        indexes = [
            Index(fields=("tenant_id", "state_id"), where=_LIVE_CURRENT),
            Index(fields=("tenant_id", "assignee_id"), where=_LIVE_CURRENT),
            Index(fields=("tenant_id", "team_id"), where=_LIVE_CURRENT),
            Index(fields=("tenant_id", "-created_at"), where=_LIVE_CURRENT),
            Index(fields=("tenant_id", "priority_id"), where=_LIVE_CURRENT),
            # A history row repeats its ticket's number, so the number is unique
            # among current versions.
            Index(
                fields=("tenant_id", "ticket_number"),
                unique=True,
                where="is_current = TRUE",
            ),
            # One current ticket per external reference: the API's
            # idempotency (a caller retrying its create finds the first).
            Index(
                fields=("tenant_id", "external_ref"),
                unique=True,
                where="is_current = TRUE AND external_ref <> ''",
            ),
        ]
        # The search document and its fuzzy title part, declared once:
        # hyper setup creates the full-text and trigram indexes from this, and
        # Ticket.objects.search() matches with the same expressions.
        search = SearchSpec(
            fields=("title", "description"),
            weights={"title": "A"},
            trigram=("title",),
        )

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "5kXvF3Rp7xhYZcW4jm8nGrTBqC2Ds6NQ"
        offset = 30000

    class TimelineConfig:
        entity_type = "ticket"
        categories = {"moderation": ["locked", "muted"]}

    id: int = Field(primary_key=True, auto=True)
    ticket_number: str = Field()  # org-prefixed sequential: "ACME-0042"
    title: str = Field()
    description: str = Field(default="")  # plain text
    body_html: str = Field(default="")  # rendered HTML
    # Configurable workflow FKs (DB-driven, per-org)
    state_id: int = Field(foreign_key=TicketStateConfig)
    priority_id: int = Field(foreign_key=PriorityConfig)
    ticket_type_id: int = Field(foreign_key=TicketTypeConfig)
    # Assignment. Both are user ids — an agent is a member of the organization,
    # so the identity a ticket points at is the framework account, not a
    # per-product user row.
    assignee_id: int = Field(default=0)  # member user id (0 = unassigned)
    team_id: int = Field(default=0)  # FK to Team (0 = no team)
    customer_id: int = Field(foreign_key=User, on_delete="CASCADE")
    source: TicketSource = Field(default=TicketSource.WEB)
    # SLA tracking
    sla_policy_id: int = Field(default=0)  # FK to SLAPolicy (0 = default)
    first_response_due: datetime | None = Field(default=None)
    resolution_due: datetime | None = Field(default=None)
    first_responded_at: datetime | None = Field(default=None)
    resolved_at: datetime | None = Field(default=None)
    # Relationships
    parent_ticket_id: int = Field(default=0)  # FK self — child from split
    merged_into_id: int = Field(default=0)  # FK self — merged target
    # Extensibility
    # Values for the organization's custom fields, by field name.
    custom_fields: dict[str, JSONValue] = Field(default_factory=dict)
    external_ref: str = Field(default="", max_length=EXTERNAL_REF_MAX)
    """What another system calls the thing this ticket is about (an incident
    it opened the ticket for); empty for a ticket a person opened."""
    external_url: str = Field(default="", max_length=2000)
    """The other system's page for it — the ticket's back-link."""
