"""
Workflow automation and approval models.

WorkflowRule defines condition→action automation triggered by post_save signals.
Approval gates state transitions that require sign-off.
"""

from datetime import datetime

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantMixin
from hyperdjango.types import JSONValue

from .tickets import Ticket
from .workflow_config import TicketStateConfig


class WorkflowTrigger(Enum):
    TICKET_CREATED = "ticket_created"
    TICKET_UPDATED = "ticket_updated"
    STATE_CHANGED = "state_changed"
    PRIORITY_CHANGED = "priority_changed"
    ASSIGNED = "assigned"
    COMMENT_ADDED = "comment_added"
    SLA_BREACHED = "sla_breached"


class ApprovalState(Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class WorkflowRule(TenantMixin, TimestampMixin, Model):
    """Condition→action automation rule.

    conditions: a JSONB condition tree, {"field": "priority_id", "op": "eq", "value": 1}
    actions: a JSONB action list, [{"type": "assign_team", "team_id": 5}, ...]

    Both are documents, never JSON text: a rule reads back as it was written.
    """

    class Meta:
        table = "ht_workflow_rules"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    trigger_event: WorkflowTrigger = Field(default=WorkflowTrigger.TICKET_CREATED)
    conditions: dict[str, JSONValue] = Field(default_factory=dict)
    actions: list[dict[str, JSONValue]] = Field(default_factory=list, db_type="JSONB")
    is_active: bool = Field(default=True)
    execution_order: int = Field(default=0)  # lower = runs first


class Approval(TenantMixin, TimestampMixin, Model):
    """Sign-off on moving one ticket to one state.

    A transition marked ``requires_approval`` is refused until an approver
    approves the move; approving it is what carries the move out. The state
    it moves to is part of the approval, so a sign-off to close is not a
    sign-off for any other move.
    """

    class Meta:
        table = "ht_approvals"

    id: int = Field(primary_key=True, auto=True)
    ticket_id: int = Field(foreign_key=Ticket)
    to_state_id: int = Field(foreign_key=TicketStateConfig)
    requested_by_id: int = Field(foreign_key=User, on_delete="CASCADE")
    approver_id: int = Field(default=0)  # member user id (0 = not yet decided)
    state: ApprovalState = Field(default=ApprovalState.PENDING)
    comment: str = Field(default="")
    decided_at: datetime | None = Field(default=None)
