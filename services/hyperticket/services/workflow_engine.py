"""
Workflow Engine — condition matching + action dispatch.

Evaluates WorkflowRule conditions against ticket state and dispatches
configured actions. Triggered by post_save signals on Ticket and Comment.

Conditions JSON format:
    {"field": "priority_id", "op": "eq", "value": 1}
    {"field": "ticket_type_id", "op": "in", "value": [1, 2]}
    {"all": [cond1, cond2]}
    {"any": [cond1, cond2]}

Actions JSON format:
    [{"type": "assign_team", "team_id": 5},
     {"type": "assign_agent", "user_id": 7},
     {"type": "add_tag", "tag_id": 3},
     {"type": "change_priority", "priority_id": 1},
     {"type": "set_state", "state_id": 2}]

A rule names people and configuration rows by id and fires long after it was
written, so every id it writes is checked when it fires by the verbs the routes
use (``ticket_fields``): an assignment goes through ``assign`` (the staff
roster, the organization's teams), a priority or tag through ``priority_in`` /
``tag_in``, and a state move through ``check_system_transition`` and
``write_state_move`` — along a transition the organization's state machine has
from the ticket's state, asking no comment or approval, recorded on the
ticket's history as the system's. A rule's actions apply together or not at all:
when one target is refused the rule is skipped, the ticket is left as it was,
and the ticket's history records which rule and why. The same checks refuse
such a rule when it is saved (:func:`check_rule_actions`).
"""

from hyperdjango import HTTPException
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.types import JSONValue

from ..models import (
    Ticket,
    TicketTag,
    WorkflowRule,
    WorkflowTrigger,
)
from .ticket_fields import (
    RuleRef,
    RuleTargets,
    assign,
    check_system_transition,
    check_targets,
    priority_in,
    record_rule_skipped,
    state_config_in,
    tag_in,
    write_state_move,
)

#: The actions that write an id onto the ticket: the key the id is stored
#: under in the action, and the ticket field it is written to.
_TARGET_ACTIONS: frozendict[str, tuple[str, str]] = frozendict(
    {
        "assign_team": ("team_id", "team_id"),
        "assign_agent": ("user_id", "assignee_id"),
        "change_priority": ("priority_id", "priority_id"),
        "set_state": ("state_id", "state_id"),
        "add_tag": ("tag_id", "tag_id"),
        "remove_tag": ("tag_id", "tag_id"),
    }
)


def action_targets(action: dict[str, JSONValue]) -> RuleTargets:
    """The ids ``action`` writes onto a ticket; refused when one is not an id."""
    action_type = action.get("type", "")
    spec = _TARGET_ACTIONS.get(action_type) if isinstance(action_type, str) else None
    if spec is None:
        return RuleTargets()
    key, field = spec
    value = action.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(400, f"{action_type} {key} {value!r} is not an id")
    if field == "assignee_id":
        return RuleTargets(assignee_id=value)
    if field == "team_id":
        return RuleTargets(team_id=value)
    if field == "priority_id":
        return RuleTargets(priority_id=value)
    if field == "tag_id":
        return RuleTargets(tag_id=value)
    return RuleTargets(state_id=value)


async def check_rule_actions(org_id: int, actions: list[dict[str, JSONValue]]) -> None:
    """Refuse, by field and id, an action list naming a target ``org_id`` lacks."""
    for action in actions:
        await check_targets(org_id, action_targets(action))


def _match_condition(
    condition: dict[str, object], ticket_data: dict[str, object]
) -> bool:
    """Evaluate a single condition or nested condition tree against ticket data."""
    # Nested AND
    if "all" in condition:
        return all(_match_condition(c, ticket_data) for c in condition["all"])

    # Nested OR
    if "any" in condition:
        return any(_match_condition(c, ticket_data) for c in condition["any"])

    field = condition.get("field", "")
    op = condition.get("op", "eq")
    expected = condition.get("value")

    actual = ticket_data.get(field)

    if op == "eq":
        return actual == expected
    if op == "ne":
        return actual != expected
    if op == "gt":
        return actual is not None and actual > expected
    if op == "gte":
        return actual is not None and actual >= expected
    if op == "lt":
        return actual is not None and actual < expected
    if op == "lte":
        return actual is not None and actual <= expected
    if op == "in":
        return actual in (expected or [])
    if op == "not_in":
        return actual not in (expected or [])
    if op == "contains":
        return (
            isinstance(actual, str) and isinstance(expected, str) and expected in actual
        )
    if op == "is_empty":
        return not actual
    if op == "is_not_empty":
        return bool(actual)

    return False


async def _ticket_to_dict(ticket: Ticket) -> dict[str, object]:
    """Extract ticket fields into a flat dict for condition matching.

    Uses active_statuses() for a single DB query instead of N has_status() calls.
    """
    statuses = await ticket.active_statuses()
    d = ticket.to_dict(
        include={
            "state_id",
            "priority_id",
            "ticket_type_id",
            "assignee_id",
            "team_id",
            "customer_id",
            "source",
            "title",
        }
    )
    d["is_locked"] = "locked" in statuses
    d["is_muted"] = "muted" in statuses
    return d


async def _execute_action(
    action: dict[str, JSONValue], ticket: Ticket, rule: RuleRef
) -> None:
    """Execute a single workflow action on a ticket.

    A target the organization does not own raises the route's refusal
    (``HTTPException``), which the caller turns into a skipped rule.
    """
    action_type = action.get("type", "")
    targets = action_targets(action)

    if action_type in ("assign_team", "assign_agent"):
        await assign(
            [ticket],
            org_id=ticket.tenant_id,
            actor_id=None,
            assignee_id=targets.assignee_id,
            team_id=targets.team_id,
            rule=rule,
        )

    elif action_type == "change_priority":
        if targets.priority_id:
            await Ticket.objects.filter(id=ticket.id).update(
                priority_id=await priority_in(targets.priority_id)
            )

    elif action_type == "set_state":
        if targets.state_id:
            # A state move along the organization's state machine, as the
            # system: a transition row from the ticket's state must allow it
            # and ask no comment or approval the rule cannot give.
            to_state = await state_config_in(targets.state_id)
            if to_state.id != ticket.state_id:
                await check_system_transition(
                    [ticket], to_state, verb=f"move to {to_state.label}"
                )
                await write_state_move(
                    ticket,
                    to_state,
                    tenant_id=ticket.tenant_id,
                    actor_id=None,
                    detail={"rule": rule.as_detail()},
                )

    elif action_type == "add_tag":
        if targets.tag_id:
            tag_id = await tag_in(targets.tag_id)
            existing = await TicketTag.objects.filter(
                ticket_id=ticket.id, tag_id=tag_id
            ).first()
            if not existing:
                await TicketTag(
                    tenant_id=ticket.tenant_id, ticket_id=ticket.id, tag_id=tag_id
                ).save()

    elif action_type == "remove_tag":
        if targets.tag_id:
            await TicketTag.objects.filter(
                ticket_id=ticket.id, tag_id=await tag_in(targets.tag_id)
            ).delete()

    else:
        logger.warning("Unknown workflow action type: {t}", t=action_type)


async def evaluate_rules(ticket: Ticket, trigger_event: WorkflowTrigger) -> int:
    """Evaluate all active workflow rules for a trigger event.

    Returns the number of rules that matched and executed.
    """
    rules = (
        await WorkflowRule.objects.filter(
            trigger_event=trigger_event.value,
            is_active=True,
        )
        .order_by("execution_order")
        .all()
    )

    if not rules:
        return 0

    ticket_data = await _ticket_to_dict(ticket)
    matched = 0

    for rule in rules:
        # Empty conditions = always match
        if rule.conditions and not _match_condition(rule.conditions, ticket_data):
            continue
        ref = RuleRef("workflow", rule.id, rule.name)
        held = (ticket.assignee_id, ticket.team_id, ticket.state_id)
        try:
            # All of the rule's actions or none: a refused target rolls back
            # the ones already written.
            async with get_db().transaction():
                for action in rule.actions:
                    await _execute_action(action, ticket, ref)
        except HTTPException as exc:
            # The in-memory ticket follows the rolled-back row.
            ticket.assignee_id, ticket.team_id, ticket.state_id = held
            await record_rule_skipped(ticket.id, ref, str(exc.detail))
            logger.warning(
                "Workflow rule '{name}' skipped for ticket {tid}: {why}",
                name=rule.name,
                tid=ticket.id,
                why=exc.detail,
            )
            continue

        matched += 1
        logger.info(
            "Workflow rule '{name}' fired for ticket {tid}",
            name=rule.name,
            tid=ticket.id,
        )

    return matched
