"""
HyperTicket models — the helpdesk domain, scoped to an organization.

The organization root, its members, their roles and its subscription are the
framework's (``hyperdjango.orgs``) and are imported from there, never
redeclared. Everything re-exported below is what a ticketing product actually
owns: tickets, comments, SLA, workflow, teams, tags — plus the per-organization
settings, theme and member profile that give one helpdesk its shape.

Usage:
    from hyperdjango.orgs import Organization
    from services.hyperticket.models import MemberProfile, Team, Ticket
"""

from .activity import ActivityAction, log_ticket_activity, ticket_history
from .comments import (
    Attachment,
    AuthorType,
    CannedResponse,
    Comment,
    SatisfactionRating,
)
from .org import (
    AssignmentStrategy,
    OrgSettings,
    TenantTheme,
)
from .relations import RelationType, TicketRelation
from .sla import EscalationRule, EscalationTrigger, SLAInstance, SLAPolicy
from .tags import Tag, TicketTag
from .teams import AgentSkill, Team, TeamMembership
from .templates import TicketTemplate
from .tickets import Ticket, TicketSource
from .users import (
    AGENT_ROLE,
    CUSTOMER_ROLE,
    ROLE_NAMES,
    ROLE_TEMPLATES,
    STAFF_ROLES,
    AgentRole,
    MemberProfile,
    role_of,
)
from .views import SavedView
from .workflow import Approval, ApprovalState, WorkflowRule, WorkflowTrigger
from .workflow_config import (
    PriorityConfig,
    StateCategory,
    StateTransition,
    TicketStateConfig,
    TicketTypeConfig,
)

__all__ = [
    # Per-organization configuration
    "AGENT_ROLE",
    "CUSTOMER_ROLE",
    "ROLE_NAMES",
    "ROLE_TEMPLATES",
    "STAFF_ROLES",
    "OrgSettings",
    "TenantTheme",
    "AssignmentStrategy",
    # Members
    "AgentRole",
    "MemberProfile",
    "role_of",
    # Teams
    "Team",
    "TeamMembership",
    "AgentSkill",
    # Workflow Config (DB-driven)
    "TicketStateConfig",
    "StateTransition",
    "PriorityConfig",
    "TicketTypeConfig",
    "StateCategory",
    # Tickets
    "Ticket",
    "TicketSource",
    "Tag",
    "TicketTag",
    "TicketRelation",
    "RelationType",
    # Communication
    "Comment",
    "Attachment",
    "CannedResponse",
    "SatisfactionRating",
    "AuthorType",
    # SLA
    "SLAPolicy",
    "SLAInstance",
    "EscalationRule",
    "EscalationTrigger",
    # Workflow & Approvals
    "WorkflowRule",
    "WorkflowTrigger",
    "Approval",
    "ApprovalState",
    # Templates & Views
    "TicketTemplate",
    "SavedView",
    # Activity
    "log_ticket_activity",
    "ticket_history",
    "ActivityAction",
]
