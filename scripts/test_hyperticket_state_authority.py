"""HyperTicket — a rule, an approval gate and a template write only what the routes allow.

What was wrong, three ways around the checks every agent route asks:

- A workflow rule's ``set_state`` action wrote any of the organization's
  states straight onto the ticket (``Ticket.objects.update(state_id=...)``)
  without asking the state machine: a rule moved tickets along transitions the
  organization never declared, past transitions that require a comment, with
  no ``state_changed`` history entry and no resolution metered.
- ``StateTransition.requires_approval`` was stored and editable in the admin
  but never read: a transition an organization marked as needing sign-off was
  taken by any agent holding its role.
- Applying a ticket template wrote the template's ``ticket_type_id``,
  ``priority_id`` and ``default_team_id`` onto the ticket unchecked, so a
  template naming another organization's priority or team wrote it onto this
  organization's ticket; nothing refused such a template when it was saved.

What this proves, on the seeded database:

- A rule whose ``set_state`` target has no transition from the ticket's state
  is skipped when it fires — the ticket keeps its state, and the priority the
  same rule changed first — with ``rule_skipped`` naming the refusal; along a
  declared transition it moves the ticket, recorded as the system's
  ``state_changed`` naming the rule; a transition that requires a comment is
  refused to a rule when it fires and when the rule is saved.
- A close along a transition marked ``requires_approval`` is refused, naming a
  pending approval of that move it requests (the same one when asked again);
  without a requester (a merge) nothing is requested; a pending approval, or
  an approved one for another move, does not open it; the approved approval of
  that very move does.
- ``template_fields`` — what applying a template writes — refuses another
  organization's priority and team by field and id, and returns this
  organization's; the template save hook refuses and accepts the same.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HTTPException
from hyperdjango.admin.fields import AdminWriteRefused
from hyperdjango.auth.user import User
from hyperdjango.database import Database, set_db
from hyperdjango.orgs import Organization, org_context
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperticket.models import (
    Approval,
    ApprovalState,
    PriorityConfig,
    StateTransition,
    Team,
    Ticket,
    TicketStateConfig,
    TicketTemplate,
    TicketTypeConfig,
    WorkflowRule,
    WorkflowTrigger,
    ticket_history,
)
from services.hyperticket.services.rule_admin import (
    ticket_template_save_hook,
    workflow_rule_save_hook,
)
from services.hyperticket.services.ticket_fields import (
    check_transition,
    closing_state,
    template_fields,
)
from services.hyperticket.services.workflow_engine import evaluate_rules

DB_URL = isolated_database_url()


async def _refusal(hook, values: dict[str, object]) -> str:
    """The message a save hook refuses ``values`` with; "" when it accepts."""
    try:
        await hook(None, values, False, None)
    except AdminWriteRefused as exc:
        return exc.message
    return ""


async def _refused(call) -> str:
    """An awaited verb's refusal as "status detail"; "" when it allows."""
    try:
        await call
    except HTTPException as exc:
        return f"{exc.status_code} {exc.detail}"
    return ""


async def _latest(ticket_id: int, verb: str):
    """The newest ``verb`` event on the ticket's history, or None."""
    for event in await ticket_history(ticket_id, limit=50):
        if event.verb == verb:
            return event
    return None


async def _fresh(ticket_id: int) -> Ticket:
    return await Ticket.objects.filter(id=ticket_id).first()


async def _fire(rule: WorkflowRule, ticket_id: int) -> int:
    """Fire the TICKET_UPDATED rules on the ticket, with only ``rule`` active."""
    await WorkflowRule.objects.filter(is_active=True).update(is_active=False)
    await WorkflowRule.objects.filter(id=rule.id).update(is_active=True)
    return await evaluate_rules(await _fresh(ticket_id), WorkflowTrigger.TICKET_UPDATED)


async def rules(acme: Organization) -> None:
    """A rule's state move goes along the state machine, as the system."""
    states = {s.slug: s for s in await TicketStateConfig.objects.all()}
    ticket = (await Ticket.objects.order_by("id").all())[0]
    priorities = await PriorityConfig.objects.order_by("id").all()
    other_priority = next(p.id for p in priorities if p.id != ticket.priority_id)

    resolve = [
        {"type": "change_priority", "priority_id": other_priority},
        {"type": "set_state", "state_id": states["resolved"].id},
    ]
    check(
        "a rule moving tickets to a state a transition leads into saves",
        await _refusal(workflow_rule_save_hook, {"actions": resolve}) == "",
    )
    rule = WorkflowRule(
        tenant_id=acme.id,
        name="Resolve on update",
        trigger_event=WorkflowTrigger.TICKET_UPDATED,
        actions=resolve,
    )
    await rule.save()

    # open -> resolved is no transition.
    await Ticket.objects.filter(id=ticket.id).update(state_id=states["open"].id)
    fired = await _fire(rule, ticket.id)
    after = await _fresh(ticket.id)
    check("a move with no transition does not fire", fired == 0, f"{fired}")
    check(
        "the ticket keeps its state and the priority the rule changed first",
        (after.state_id, after.priority_id) == (states["open"].id, ticket.priority_id),
        f"{after.state_id} {after.priority_id}",
    )
    skipped = await _latest(ticket.id, "rule_skipped")
    check(
        "the history names the rule and the missing transition",
        skipped is not None
        and skipped.detail["rule"]["id"] == rule.id
        and skipped.detail["reason"]
        == f"Cannot move to Resolved from current state: {ticket.ticket_number}",
        f"{skipped.detail if skipped else None}",
    )

    # in_progress -> resolved is one, and asks nothing a rule cannot give.
    await Ticket.objects.filter(id=ticket.id).update(state_id=states["in_progress"].id)
    fired = await _fire(rule, ticket.id)
    after = await _fresh(ticket.id)
    check(
        "along a declared transition the rule moves the ticket",
        fired == 1 and after.state_id == states["resolved"].id,
        f"{fired} {after.state_id}",
    )
    moved = await _latest(ticket.id, "state_changed")
    check(
        "recorded as the system's state change, naming the rule",
        moved is not None
        and moved.actor_id is None
        and moved.actor_role == "system"
        and moved.detail["new_state_id"] == states["resolved"].id
        and moved.detail["old_state_id"] == states["in_progress"].id
        and moved.detail["rule"]["id"] == rule.id,
        f"{moved.detail if moved else None}",
    )

    # The only transition into on_hold requires a comment.
    hold = [{"type": "set_state", "state_id": states["on_hold"].id}]
    check(
        "a rule moving tickets where every transition needs a comment is refused",
        await _refusal(workflow_rule_save_hook, {"actions": hold})
        == f"state_id {states['on_hold'].id} (On Hold) has no transition into it "
        "a rule may take (every one requires a comment or an approval, or there "
        "is none)",
        await _refusal(workflow_rule_save_hook, {"actions": hold}),
    )
    hold_rule = WorkflowRule(
        tenant_id=acme.id,
        name="Hold on update",
        trigger_event=WorkflowTrigger.TICKET_UPDATED,
        actions=hold,
    )
    await hold_rule.save()
    await Ticket.objects.filter(id=ticket.id).update(state_id=states["in_progress"].id)
    fired = await _fire(hold_rule, ticket.id)
    after = await _fresh(ticket.id)
    skipped = await _latest(ticket.id, "rule_skipped")
    check(
        "and such a rule stored anyway is skipped, naming the comment",
        fired == 0
        and after.state_id == states["in_progress"].id
        and skipped is not None
        and skipped.detail["rule"]["id"] == hold_rule.id
        and skipped.detail["reason"]
        == f"Cannot move to On Hold {ticket.ticket_number}: the transition "
        "requires a comment, which a rule cannot give",
        f"{fired} {after.state_id} {skipped.detail if skipped else None}",
    )
    await WorkflowRule.objects.filter(is_active=True).update(is_active=False)


async def approvals(bob: User) -> None:
    """A transition requiring approval is taken only with an approved sign-off."""
    states = {s.slug: s for s in await TicketStateConfig.objects.all()}
    closed = states["closed"]
    await StateTransition.objects.filter(
        from_state_id=states["resolved"].id, to_state_id=closed.id
    ).update(requires_approval=True)
    ticket = (await Ticket.objects.order_by("id").all())[1]
    await Ticket.objects.filter(id=ticket.id).update(state_id=states["resolved"].id)
    ticket = await _fresh(ticket.id)
    agent = frozenset({"agent"})
    before = await Approval.objects.filter(ticket_id=ticket.id).count()

    refusal = await _refused(
        closing_state([ticket], roles=agent, comment="", requester_id=bob.id)
    )
    requested = await Approval.objects.filter(ticket_id=ticket.id).order_by("-id").all()
    pending = requested[0] if requested else None
    check(
        "a close that requires approval requests one",
        pending is not None
        and len(requested) == before + 1
        and pending.state is ApprovalState.PENDING
        and pending.to_state_id == closed.id
        and pending.requested_by_id == bob.id,
        f"{[(a.id, a.state, a.to_state_id) for a in requested]}",
    )
    check(
        "and is refused, naming it",
        pending is not None
        and refusal
        == f"403 Cannot close {ticket.ticket_number}: the transition requires "
        f"approval; approval #{pending.id} is pending",
        refusal,
    )
    check(
        "the ticket does not move",
        (await _fresh(ticket.id)).state_id == states["resolved"].id,
    )
    again = await _refused(
        closing_state([ticket], roles=agent, comment="", requester_id=bob.id)
    )
    check(
        "asking again names the approval already pending",
        again == refusal
        and await Approval.objects.filter(ticket_id=ticket.id).count() == before + 1,
        again,
    )
    merge = await _refused(closing_state([ticket], roles=agent, comment=""))
    check(
        "with no requester (a merge) it is refused and nothing is requested",
        merge
        == f"403 Cannot close {ticket.ticket_number}: the transition requires approval"
        and await Approval.objects.filter(ticket_id=ticket.id).count() == before + 1,
        merge,
    )
    check(
        "a pending approval does not open the move",
        await _refused(
            check_transition(
                [ticket],
                closed,
                roles=agent,
                comment="",
                verb="close",
                approval=pending,
            )
        )
        == f"403 Cannot close {ticket.ticket_number}: the transition requires "
        "approval",
    )
    elsewhere = Approval(
        tenant_id=ticket.tenant_id,
        ticket_id=ticket.id,
        to_state_id=states["in_progress"].id,
        requested_by_id=bob.id,
        state=ApprovalState.APPROVED,
    )
    check(
        "nor does an approved sign-off on another move",
        await _refused(
            check_transition(
                [ticket],
                closed,
                roles=agent,
                comment="",
                verb="close",
                approval=elsewhere,
            )
        )
        != "",
    )
    pending.state = ApprovalState.APPROVED
    check(
        "the approved sign-off on this very move opens it",
        await _refused(
            check_transition(
                [ticket],
                closed,
                roles=agent,
                comment="",
                verb="close",
                approval=pending,
            )
        )
        == "",
    )


async def templates(acme: Organization, globex: Organization) -> None:
    """Applying a template writes only this organization's rows."""
    with org_context(globex.id):
        foreign_team = (await Team.objects.order_by("id").first()).id
        foreign_priority = (await PriorityConfig.objects.order_by("id").first()).id
    with org_context(acme.id):
        own_team = (await Team.objects.order_by("id").first()).id
        own_priority = (await PriorityConfig.objects.order_by("id").first()).id
        own_type = (await TicketTypeConfig.objects.order_by("id").first()).id
        foreign = TicketTemplate(
            tenant_id=acme.id,
            name="Partner escalation",
            priority_id=foreign_priority,
            default_team_id=own_team,
        )
        check(
            "a template naming another organization's priority is not applied",
            await _refused(template_fields(foreign))
            == f"400 priority_id {foreign_priority} is not a priority in this "
            "organization",
        )
        foreign_team_template = TicketTemplate(
            tenant_id=acme.id, name="Partner team", default_team_id=foreign_team
        )
        check(
            "nor one naming another organization's team",
            await _refused(template_fields(foreign_team_template))
            == f"400 team_id {foreign_team} is not a team in this organization",
        )
        own = TicketTemplate(
            tenant_id=acme.id,
            name="Billing question",
            default_title="Billing question",
            ticket_type_id=own_type,
            priority_id=own_priority,
            default_team_id=own_team,
        )
        check(
            "a template naming this organization's rows writes them",
            await template_fields(own)
            == {
                "title": "Billing question",
                "ticket_type_id": own_type,
                "priority_id": own_priority,
                "team_id": own_team,
            },
        )
        check(
            "saving a template naming another organization's team is refused",
            await _refusal(
                ticket_template_save_hook,
                {
                    "ticket_type_id": 0,
                    "priority_id": 0,
                    "default_team_id": foreign_team,
                },
            )
            == f"team_id {foreign_team} is not a team in this organization",
        )
        check(
            "saving one naming this organization's rows is accepted",
            await _refusal(
                ticket_template_save_hook,
                {
                    "ticket_type_id": own_type,
                    "priority_id": own_priority,
                    "default_team_id": own_team,
                },
            )
            == "",
        )


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    acme = await Organization.objects.filter(slug="acme").first()
    globex = await Organization.objects.filter(slug="globex").first()
    bob = await User.objects.filter(username="bob@acme.com").first()
    check("the seeded organizations and people exist", None not in (acme, globex, bob))
    with org_context(acme.id):
        await rules(acme)
        await approvals(bob)
    await templates(acme, globex)
    await db.disconnect()


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
