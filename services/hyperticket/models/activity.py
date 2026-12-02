"""
Ticket activity — the help-desk's verbs on the platform activity trail.

Every create, update, state change, assignment, comment, merge, split, SLA
breach and escalation of a ticket is an ``ActivityEvent`` about
``EntityRef("ticket", id)`` in the organization's scope, recorded through the
platform's one writer. The help-desk owns only its vocabulary (the verbs
below) and who acts in which capacity: an agent, a portal customer, or the
system (a scheduled job, a signal), which acts as no account.
"""

from hyperdjango.audit import (
    SYSTEM_ACTOR,
    ActivityEvent,
    Actor,
    ActorVia,
    EntityRef,
    activity_for,
    record_activity,
)
from hyperdjango.enums import Enum
from hyperdjango.types import JSONValue

#: The kind of thing every help-desk activity event is about.
TICKET = "ticket"


class ActivityAction(Enum):
    CREATED = "created"
    UPDATED = "updated"
    STATE_CHANGED = "state_changed"
    PRIORITY_CHANGED = "priority_changed"
    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    TEAM_CHANGED = "team_changed"
    COMMENT_ADDED = "comment_added"
    TAG_ADDED = "tag_added"
    TAG_REMOVED = "tag_removed"
    MERGED = "merged"
    SPLIT = "split"
    LOCKED = "locked"
    UNLOCKED = "unlocked"
    REOPENED = "reopened"
    DELETED = "deleted"
    RESTORED = "restored"
    SLA_BREACHED = "sla_breached"
    ESCALATED = "escalated"
    # A stored rule (a workflow rule or an escalation) matched but was not
    # applied: a target it names is not the organization's. The detail names
    # the rule and the reason.
    RULE_SKIPPED = "rule_skipped"


#: The capacity a system action is recorded in.
SYSTEM_ROLE = "system"


async def log_ticket_activity(
    ticket_id: int,
    action: ActivityAction,
    *,
    actor_id: int | None = None,
    actor_role: str = SYSTEM_ROLE,
    detail: dict[str, JSONValue] | None = None,
) -> ActivityEvent:
    """Record ``action`` on ticket ``ticket_id`` in the active organization.

    ``actor_id`` is the member's user id (an agent or a portal customer, whose
    session established it); None is the system, acting as no account.
    """
    actor = (
        SYSTEM_ACTOR if actor_id is None else Actor(id=actor_id, via=ActorVia.SESSION)
    )
    return await record_activity(
        action.value,
        EntityRef(TICKET, ticket_id),
        actor=actor,
        actor_role=actor_role,
        detail=detail,
    )


async def ticket_history(ticket_id: int, *, limit: int = 50) -> list[ActivityEvent]:
    """The newest ``limit`` events on ticket ``ticket_id``, newest first."""
    return await activity_for(EntityRef(TICKET, ticket_id), limit=limit)
