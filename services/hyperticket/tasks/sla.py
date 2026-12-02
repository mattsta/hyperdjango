"""
SLA breach checking cron task.

Scans all non-breached SLA instances, checks deadlines, marks breached,
fires escalation rules. Scheduled every 1 minute via TaskScheduler.

Every SLA instance, ticket and escalation rule belongs to one organization, so
the scan runs once per organization inside its context
(``for_each_tenant(kind=ORG_TENANT_TYPE)``): an organization's breach is logged
in its own activity trail and escalated only by its own rules. Run it with no
tenant active — a scheduled or enqueued task with ``tenant=None``.
"""

from hyperdjango import HTTPException
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import ORG_TENANT_TYPE
from hyperdjango.tenancy import TenantRef, for_each_tenant

from ..models import (
    ActivityAction,
    EscalationRule,
    SLAInstance,
    Ticket,
    log_ticket_activity,
)
from ..services.sla_engine import sla_engine
from ..services.ticket_fields import RuleRef, assign, record_rule_skipped


async def _check_org_breaches(org: TenantRef) -> int:
    """Check this organization's open SLA instances; returns new breaches."""
    instances = await SLAInstance.objects.filter(breached=False).all()

    breached_count = 0
    for instance in instances:
        if not await sla_engine.check_breach(instance):
            continue
        breached_count += 1

        ticket = await Ticket.objects.filter(id=instance.ticket_id).first()
        if ticket is None:
            continue
        await log_ticket_activity(
            ticket.id,
            ActivityAction.SLA_BREACHED,
            detail={"sla_instance_id": instance.id},
        )

        for rule in await EscalationRule.objects.filter(is_active=True).all():
            await _escalate(org, ticket, rule)
    return breached_count


async def _escalate(org: TenantRef, ticket: Ticket, rule: EscalationRule) -> None:
    """Hand ``ticket`` to ``rule``'s person and team, or record why not.

    The assignment is the one every route makes (``ticket_fields.assign``): the
    person must be an agent of this organization now and the team one of its
    teams. A rule saved while somebody was on staff is skipped once they have
    left, the ticket keeps its assignee and team, and its history names the
    rule and the reason.
    """
    ref = RuleRef("escalation", rule.id, rule.name)
    held = (ticket.assignee_id, ticket.team_id)
    try:
        async with get_db().transaction():
            await assign(
                [ticket],
                org_id=org.tenant_id,
                actor_id=None,
                assignee_id=rule.escalate_to_user_id,
                team_id=rule.escalate_to_team_id,
                rule=ref,
            )
            await log_ticket_activity(
                ticket.id,
                ActivityAction.ESCALATED,
                detail={"escalation_rule_id": rule.id},
            )
    except HTTPException as exc:
        # The in-memory ticket follows the rolled-back row.
        ticket.assignee_id, ticket.team_id = held
        await record_rule_skipped(ticket.id, ref, str(exc.detail))
        logger.warning(
            "SLA: escalation rule '{name}' skipped for ticket {tid}: {why}",
            name=rule.name,
            tid=ticket.id,
            why=exc.detail,
        )


async def check_sla_breaches() -> int:
    """Scan every organization's active SLA instances for breaches.

    Returns the number of newly breached instances.
    """
    sweep = await for_each_tenant(_check_org_breaches, kind=ORG_TENANT_TYPE)
    breached_count = sum(sweep.results.values())
    if breached_count:
        logger.warning("SLA: {n} breach(es) detected", n=breached_count)
    return breached_count
