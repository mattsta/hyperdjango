"""
Ticket split service — create a child ticket from a parent.
"""

from hyperdjango.logging import logger

from ..models import (
    ActivityAction,
    Ticket,
    TicketStateConfig,
    log_ticket_activity,
)
from .ticket_numbers import next_ticket_number


async def split_ticket(
    parent: Ticket,
    title: str,
    description: str,
    actor_id: int,
    tenant_id: int,
    assignee_id: int = 0,
    team_id: int = 0,
) -> Ticket:
    """Create a child ticket split from a parent.

    Inherits priority, type, customer, and source from parent.
    Uses default state for the new ticket.
    """
    default_state = await TicketStateConfig.objects.filter(is_default=True).first()
    state_id = default_state.id if default_state else parent.state_id

    child_number = await next_ticket_number(tenant_id)

    child = Ticket(
        tenant_id=tenant_id,
        ticket_number=child_number,
        title=title,
        description=description,
        state_id=state_id,
        priority_id=parent.priority_id,
        ticket_type_id=parent.ticket_type_id,
        customer_id=parent.customer_id,
        assignee_id=assignee_id or parent.assignee_id,
        team_id=team_id or parent.team_id,
        parent_ticket_id=parent.id,
        source=parent.source,
    )
    await child.save()

    # Activity log on parent
    await log_ticket_activity(
        parent.id,
        ActivityAction.SPLIT,
        actor_id=actor_id,
        actor_role="agent",
        detail={"child_ticket_id": child.id, "child_number": child_number},
    )

    logger.info(
        "Split ticket {parent} → {child}",
        parent=parent.ticket_number,
        child=child_number,
    )

    return child
