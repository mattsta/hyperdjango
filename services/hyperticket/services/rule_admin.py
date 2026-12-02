"""Saving a rule checks the people and rows it names, as the routes do.

A workflow rule and an escalation rule store ids — an assignee, a team, a
priority, a state — that a machine writes onto tickets later, with nobody to
refuse it to. The admin form that saves one runs these hooks first, and they ask
the verbs every route asks (``ticket_fields``): an assignee must be an agent of
this organization, a team, priority or state one of its rows. A rule naming
anything else is refused by field and id, and nothing is saved. A tag an
``add_tag`` / ``remove_tag`` action names is one of the organization's tags,
and a state a ``set_state`` action names is one a transition lets a rule
move a ticket into. A ticket template is stored configuration of the same kind
— a type, priority and team applied to tickets later — and is checked the same
way when it is saved.

The rule firing checks the same ids again (``workflow_engine``,
``tasks/sla.py``), because an agent on staff when the rule was saved may have
left since.
"""

from hyperdjango import HTTPException
from hyperdjango.admin.fields import AdminWriteRefused
from hyperdjango.orgs import require_org_id
from hyperdjango.types import JSONValue

from .ticket_fields import (
    RuleTargets,
    check_targets,
    priority_in,
    team_in,
    ticket_type_in,
)
from .workflow_engine import check_rule_actions


def _stored_id(values: dict[str, object], name: str) -> int:
    """The id the form holds under ``name``; refused when it is not one."""
    value = values.get(name, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AdminWriteRefused(f"{name} {value!r} is not an id", status=400)
    return value


def _actions_document(values: dict[str, object]) -> list[dict[str, JSONValue]]:
    """The rule's action list, as the admin form parsed it from its JSON text."""
    actions = values.get("actions", [])
    if not isinstance(actions, list) or not all(isinstance(a, dict) for a in actions):
        raise AdminWriteRefused("actions must be a JSON list of objects", status=400)
    return actions


async def workflow_rule_save_hook(
    request, values: dict[str, object], is_edit: bool, obj
) -> dict[str, object]:
    """Refuse a workflow rule whose actions name a target this org lacks."""
    try:
        await check_rule_actions(require_org_id(), _actions_document(values))
    except HTTPException as exc:
        raise AdminWriteRefused(str(exc.detail), status=exc.status_code) from exc
    return values


async def ticket_template_save_hook(
    request, values: dict[str, object], is_edit: bool, obj
) -> dict[str, object]:
    """Refuse a ticket template naming a type, priority or team this org lacks.

    Applying a template writes these ids onto a ticket (``template_fields``
    asks the same verbs then); refusing them here keeps a template that could
    never be applied from being saved.
    """
    try:
        if ticket_type_id := _stored_id(values, "ticket_type_id"):
            await ticket_type_in(ticket_type_id)
        if priority_id := _stored_id(values, "priority_id"):
            await priority_in(priority_id)
        if team_id := _stored_id(values, "default_team_id"):
            await team_in(team_id)
    except HTTPException as exc:
        raise AdminWriteRefused(str(exc.detail), status=exc.status_code) from exc
    return values


async def escalation_rule_save_hook(
    request, values: dict[str, object], is_edit: bool, obj
) -> dict[str, object]:
    """Refuse an escalation rule naming a person or team this org lacks."""
    targets = RuleTargets(
        assignee_id=_stored_id(values, "escalate_to_user_id"),
        team_id=_stored_id(values, "escalate_to_team_id"),
    )
    try:
        await check_targets(require_org_id(), targets)
    except HTTPException as exc:
        raise AdminWriteRefused(str(exc.detail), status=exc.status_code) from exc
    return values
