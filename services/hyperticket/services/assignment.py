"""
Assignment Service — round-robin + skill-based ticket routing.

Round-robin: balances across the team's active members by current load.
Skill-based: matches ticket tags against AgentSkill.skill_tag weighted by
proficiency.

"Active member" is not a flag this service maintains. It is the organization's
staff roster — an active membership with an agent role — so somebody who was
suspended or removed stops receiving tickets the moment their membership
changes, with no lifecycle timeline to keep in step.
"""

from hyperdjango.logging import logger
from hyperdjango.tenancy import get_tenant

from ..members import staff_roster
from ..models import (
    AgentSkill,
    AssignmentStrategy,
    OrgSettings,
    Tag,
    TeamMembership,
    Ticket,
    TicketTag,
)
from ..notifications import notify_assigned


async def assign_round_robin(ticket: Ticket, team_id: int) -> int | None:
    """Assign a ticket to the least loaded active member of a team.

    Returns the assigned member's user id, or None when the team has nobody
    who can take it.
    """
    tenant = get_tenant()
    tenant_id = tenant.tenant_id if tenant else 0

    memberships = await TeamMembership.objects.filter(team_id=team_id).all()
    if not memberships:
        return None

    on_team = {m.user_id for m in memberships}
    active_ids = [m.id for m in await staff_roster(tenant_id) if m.id in on_team]
    if not active_ids:
        return None

    # Build load map: count open tickets per agent
    load_map: dict[int, int] = {}
    for aid in active_ids:
        cnt = await Ticket.objects.filter(
            tenant_id=tenant_id,
            assignee_id=aid,
            is_deleted=False,
            is_current=True,
        ).count()
        if cnt > 0:
            load_map[aid] = cnt

    # Pick agent with lowest load; ties broken by ID (deterministic)
    best_agent_id = min(active_ids, key=lambda aid: (load_map.get(aid, 0), aid))

    # Assign
    await Ticket.objects.filter(id=ticket.id).update(
        assignee_id=best_agent_id, team_id=team_id
    )
    logger.info(
        "Round-robin assigned ticket {tid} to agent {aid}",
        tid=ticket.id,
        aid=best_agent_id,
    )
    return best_agent_id


async def assign_skill_based(ticket: Ticket) -> int | None:
    """Assign a ticket to the best-skilled member with capacity.

    Matches ticket tags against AgentSkill.skill_tag, sums proficiency scores
    per member, and picks the highest-scoring active member still under their
    concurrent-ticket ceiling. Returns their user id, or None.
    """
    tenant = get_tenant()
    if tenant is None:
        return None

    # Get ticket's tags
    ticket_tags = await TicketTag.objects.filter(ticket_id=ticket.id).all()
    if not ticket_tags:
        return None

    tag_ids = [tt.tag_id for tt in ticket_tags]
    tags = await Tag.objects.filter(id__in=tag_ids).all()
    tag_names = [t.name for t in tags]

    if not tag_names:
        return None

    # Find agents with matching skills
    skills = await AgentSkill.objects.filter(skill_tag__in=tag_names).all()
    if not skills:
        return None

    # Score members by total proficiency across matching skills
    agent_scores: dict[int, int] = {}
    for skill in skills:
        agent_scores[skill.user_id] = (
            agent_scores.get(skill.user_id, 0) + skill.proficiency
        )

    active_agents = [
        m for m in await staff_roster(tenant.tenant_id) if m.id in agent_scores
    ]
    if not active_agents:
        return None

    # Check capacity (max_concurrent_tickets)
    for agent in sorted(active_agents, key=lambda a: -agent_scores.get(a.id, 0)):
        current_count = await Ticket.objects.filter(
            tenant_id=tenant.tenant_id,
            assignee_id=agent.id,
            is_deleted=False,
            is_current=True,
        ).count()
        if current_count < agent.max_concurrent_tickets:
            await Ticket.objects.filter(id=ticket.id).update(assignee_id=agent.id)
            logger.info(
                "Skill-based assigned ticket {tid} to agent {aid} (score={score})",
                tid=ticket.id,
                aid=agent.id,
                score=agent_scores[agent.id],
            )
            return agent.id

    return None


async def auto_assign(ticket: Ticket) -> int | None:
    """Auto-assign a ticket using the organization's configured strategy.

    The member it lands on is told (a platform notification). Returns the
    assigned member's user id, or None.
    """
    assignee = await _pick(ticket)
    if assignee is not None:
        await notify_assigned(ticket, assignee)
    return assignee


async def _pick(ticket: Ticket) -> int | None:
    """Assign by the organization's strategy; the assignee's id, or None."""
    settings = await OrgSettings.objects.first()
    if settings is None:
        return None

    strategy = settings.auto_assignment_strategy

    if strategy == AssignmentStrategy.MANUAL.value:
        return None

    if strategy == AssignmentStrategy.ROUND_ROBIN.value:
        if ticket.team_id:
            return await assign_round_robin(ticket, ticket.team_id)
        return None

    if strategy == AssignmentStrategy.SKILL_BASED.value:
        return await assign_skill_based(ticket)

    return None
