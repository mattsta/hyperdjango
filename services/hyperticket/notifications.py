"""What the help desk tells its members, as platform notifications.

Two kinds: a ticket assigned to you (in-app, on your socket and by email
unless you turn any of them off) and a mention of you in a ticket comment
(in-app and on your socket). Each member chooses per kind, per organization,
at ``/notifications/preferences``; the inbox is ``/notifications``. The
deliveries are the platform's: the row, the push on the member's
``notification_channel`` (which the agent socket subscribes to) after the
write commits, and the email as a job — never sent on the request.

Recipients are organization members by construction: an assignee is checked
against the staff roster before it is written, and a mention resolves against
this organization's members only.
"""

import re

from hyperdjango.audit import EntityRef
from hyperdjango.immortal_compat import immortal
from hyperdjango.notifications import (
    Delivery,
    NotificationKind,
    notify,
    register_kind,
)

from .members import member_named
from .models import Ticket

ASSIGNED = register_kind(
    NotificationKind(
        "hyperticket.ticket_assigned",
        "Tickets assigned to you",
        defaults=frozenset({Delivery.IN_APP, Delivery.REALTIME, Delivery.EMAIL}),
    )
)
MENTIONED = register_kind(
    NotificationKind(
        "hyperticket.mention",
        "Mentions of you in ticket comments",
        defaults=frozenset({Delivery.IN_APP, Delivery.REALTIME}),
    )
)

_MENTION = immortal(re.compile(r"@(\w+)"))


async def notify_assigned(
    ticket: Ticket, assignee_id: int, *, actor_id: int | None = None
) -> None:
    """Tell ``assignee_id`` that ``ticket`` is theirs now."""
    await notify(
        assignee_id,
        ASSIGNED.name,
        actor_id=actor_id,
        target=EntityRef("ticket", ticket.id),
        message=f"Ticket {ticket.ticket_number} assigned to you: {ticket.title}",
        data={"ticket_number": ticket.ticket_number},
        subject=f"Ticket assigned: {ticket.ticket_number} — {ticket.title}",
        body=(
            f"You have been assigned ticket {ticket.ticket_number}.\n\n"
            f"{ticket.title}\n\n{ticket.description}"
        ),
    )


async def notify_mentions(
    body: str, ticket: Ticket, *, actor_id: int, tenant_id: int
) -> list[int]:
    """Tell the members ``body`` mentions; return their user ids.

    A name resolves against this organization's members only, so a name that
    belongs to another help desk's agent never becomes a notification.
    """
    mentioned: list[int] = []
    for name in sorted(set(_MENTION.findall(body))):
        member = await member_named(tenant_id, name)
        if member is not None and member.id != actor_id:
            mentioned.append(member.id)
    if mentioned:
        await notify(
            mentioned,
            MENTIONED.name,
            actor_id=actor_id,
            target=EntityRef("ticket", ticket.id),
            message=f"You were mentioned in a comment on ticket {ticket.ticket_number}",
            data={"ticket_number": ticket.ticket_number},
        )
    return mentioned
