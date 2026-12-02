"""
Ticket merge service — move comments/tags from source to target, close source.
"""

from hyperdjango.database import get_db
from hyperdjango.logging import logger

from ..models import (
    ActivityAction,
    Comment,
    Ticket,
    TicketStateConfig,
    TicketTag,
    log_ticket_activity,
)


async def merge_tickets(
    source: Ticket,
    target: Ticket,
    actor_id: int,
    tenant_id: int,
) -> None:
    """Merge source ticket into target.

    Moves all comments and tags from source to target.
    Closes source with merged_into_id set.
    """
    db = get_db()
    async with db.transaction():
        # Move comments
        await Comment.objects.filter(ticket_id=source.id).update(ticket_id=target.id)

        # Move tags (skip duplicates via checking existence)
        source_tags = await TicketTag.objects.filter(ticket_id=source.id).all()
        for st in source_tags:
            existing = await TicketTag.objects.filter(
                ticket_id=target.id, tag_id=st.tag_id
            ).first()
            if not existing:
                await TicketTag(
                    tenant_id=tenant_id,
                    ticket_id=target.id,
                    tag_id=st.tag_id,
                ).save()
        # Remove source tags
        await TicketTag.objects.filter(ticket_id=source.id).delete()

        # Close source
        closed_state = await TicketStateConfig.objects.filter(is_terminal=True).first()
        closed_id = closed_state.id if closed_state else source.state_id
        await Ticket.objects.filter(id=source.id).update(
            merged_into_id=target.id,
            state_id=closed_id,
        )

    # Activity log
    await log_ticket_activity(
        source.id,
        ActivityAction.MERGED,
        actor_id=actor_id,
        actor_role="agent",
        detail={"target_ticket_id": target.id, "target_number": target.ticket_number},
    )

    logger.info(
        "Merged ticket {src} into {tgt}",
        src=source.ticket_number,
        tgt=target.ticket_number,
    )
