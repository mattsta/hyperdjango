"""
Maintenance tasks — auto-close resolved tickets + cleanup.

Scheduled via TaskScheduler cron:
  - auto_close_resolved: daily 2AM — close tickets resolved >7 days ago
  - cleanup_old_activity: weekly — prune each organization's activity log to
    the retention window its plan allows

Every job here concerns every organization, and every row it touches belongs
to one. Each runs through ``for_each_tenant(kind=ORG_TENANT_TYPE)``: the work
for one organization happens inside that organization's context, so its reads
are scoped to it, the rows it writes land in it, and a failure in one
organization is logged without stopping the others. Run them with no tenant
active — a scheduled or enqueued task with ``tenant=None``.
"""

from datetime import datetime, timedelta

from hyperdjango.audit import ActivityEvent
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.expressions import Q
from hyperdjango.logging import logger
from hyperdjango.orgs import ORG_TENANT_TYPE, check_limit
from hyperdjango.retention import purge
from hyperdjango.tenancy import TenantRef, for_each_tenant

from ..models import ActivityAction, Ticket, TicketStateConfig, log_ticket_activity
from ..plans import PLANS


async def _auto_close_in_org(org: TenantRef, cutoff: datetime) -> int:
    """Close this organization's tickets resolved before ``cutoff``."""
    resolved_ids = await (
        TicketStateConfig.objects.filter(category="solved", is_terminal=False)
        .values_list("id", flat=True)
        .all()
    )
    if not resolved_ids:
        return 0
    closed_state = await TicketStateConfig.objects.filter(is_terminal=True).first()
    if closed_state is None:
        return 0

    tickets = await Ticket.objects.filter(
        state_id__in=resolved_ids,
        is_deleted=False,
        updated_at__lt=cutoff,
    ).all()

    closed = 0
    for ticket in tickets:
        await Ticket.objects.filter(id=ticket.id).update(state_id=closed_state.id)
        await log_ticket_activity(
            ticket.id,
            ActivityAction.STATE_CHANGED,
            detail={
                "auto_close": True,
                "old_state_id": ticket.state_id,
                "new_state_id": closed_state.id,
            },
        )
        closed += 1
    return closed


async def auto_close_resolved(days_threshold: int = 7) -> int:
    """Close tickets that have been in 'resolved' state for N days.

    Returns the number of tickets auto-closed across every organization.
    """
    cutoff = utc_now() - timedelta(days=days_threshold)

    async def close(org: TenantRef) -> int:
        return await _auto_close_in_org(org, cutoff)

    sweep = await for_each_tenant(close, kind=ORG_TENANT_TYPE)
    closed_count = sum(sweep.results.values())
    if closed_count:
        logger.info("Auto-closed {n} resolved tickets", n=closed_count)
    return closed_count


async def cleanup_old_activity(retention_days: int | None = None) -> int:
    """Purge activity log entries past each organization's retention window.

    How long a helpdesk keeps its audit trail is a plan cap
    (``audit_retention_days``), so the window is read per organization from the
    plan registry rather than assumed here: an enterprise helpdesk keeps
    everything (``-1``), a starter one keeps thirty days. Pass
    ``retention_days`` to override every organization's window, which is what an
    operator running a one-off purge wants.

    Returns the total number of entries removed.
    """
    db = get_db()

    async def purge_org(org: TenantRef) -> int:
        window = retention_days
        if window is None:
            _allowed, remaining, _mode = await check_limit(
                org.tenant_id, "audit_retention_days", 0, PLANS, db=db
            )
            if remaining == float("inf"):
                return 0  # Unlimited retention: nothing to purge.
            window = int(remaining)
        if window < 0:
            return 0
        cutoff = utc_now() - timedelta(days=window)
        return await purge(
            ActivityEvent,
            before=cutoff,
            where=Q(tenant_kind=org.kind, tenant_id=org.tenant_id),
            db=db,
        )

    sweep = await for_each_tenant(purge_org, kind=ORG_TENANT_TYPE)
    removed = sum(sweep.results.values())
    logger.info("Purged {n} activity log entries past retention", n=removed)
    return removed
