"""HyperTicket — a stored rule writes only people and teams the organization has.

What was wrong: every HTTP route that assigns a ticket asks one verb
(``services/hyperticket/services/ticket_fields.py``) whether the assignee is an
agent of this organization and the team one of its teams, but two machine paths
wrote assignment straight from stored configuration. A workflow rule's
``assign_agent`` / ``assign_team`` action wrote the id in its JSON, and an SLA
escalation wrote ``escalate_to_user_id`` / ``escalate_to_team_id`` as stored.

Why it mattered: a rule saved while somebody was on staff kept handing them
tickets after they left the organization (and told them so), and a rule naming
another organization's team wrote that team onto this organization's tickets.
Nothing refused such a rule when it was saved either. Separately, the bulk
form's close wrote the terminal state onto every ticket named, where the ticket
page refuses a close the organization's state transitions do not allow.

What this proves, on the seeded database:

- A workflow rule naming an agent who has since left, and one naming another
  organization's team, fire without writing anything: the ticket keeps its
  assignee, team AND the priority the same rule changed first (its actions
  apply together or not at all), and the ticket's history holds a
  ``rule_skipped`` event naming the rule and the refusal.
- A rule naming a current agent still assigns, through the one verb: the
  history's ``assigned`` event names the rule and the system as the actor.
- An SLA escalation naming the ex-agent or the foreign team is skipped the same
  way, and one naming a current agent and team escalates.
- Saving either kind of rule through the admin hooks refuses those targets by
  field and id (and an id that is not an integer), and accepts valid ones.
- ``closing_state`` — the close verb the ticket page and the bulk form share —
  refuses a set containing a ticket whose state has no transition to the
  terminal one, naming that ticket, and accepts a set that may all close.

And the rest of what a rule or a close names:

- The admin form saves a workflow rule from its actions' JSON text (a list
  JSON column the admin used to refuse as a string), through the save hook,
  and the row holds the list.
- An ``add_tag`` / ``remove_tag`` action naming another organization's tag is
  refused when the rule is saved and skipped, with ``rule_skipped``, when it
  fires; one naming this organization's tag tags the ticket.
- A close's transition row states a role and a comment it requires, and the
  close verb asks both: a close from ``open`` needs a comment, one from
  ``on_hold`` the ``team_lead`` role, each refused by name without it.
"""

# hyper-test: db_isolated

import asyncio
from datetime import UTC, datetime, timedelta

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
from services.hyperticket.app import admin, orgs
from services.hyperticket.models import (
    EscalationRule,
    PriorityConfig,
    SLAInstance,
    Tag,
    Team,
    Ticket,
    TicketStateConfig,
    TicketTag,
    WorkflowRule,
    WorkflowTrigger,
    ticket_history,
)
from services.hyperticket.services.rule_admin import (
    escalation_rule_save_hook,
    workflow_rule_save_hook,
)
from services.hyperticket.services.ticket_fields import closing_state
from services.hyperticket.services.workflow_engine import evaluate_rules
from services.hyperticket.tasks.sla import check_sla_breaches

DB_URL = isolated_database_url()


async def _refusal(hook, values: dict[str, object]) -> str:
    """The message a save hook refuses ``values`` with; "" when it accepts."""
    try:
        await hook(None, values, False, None)
    except AdminWriteRefused as exc:
        return exc.message
    return ""


async def _close_refusal(
    tickets: list[Ticket], roles: frozenset[str], comment: str
) -> str:
    """``closing_state``'s refusal as "status detail"; "" when it closes."""
    try:
        await closing_state(tickets, roles=roles, comment=comment)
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


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    acme = await Organization.objects.filter(slug="acme").first()
    globex = await Organization.objects.filter(slug="globex").first()
    founder = await User.objects.filter(username="admin@acme.com").first()
    carol = await User.objects.filter(username="carol@acme.com").first()
    bob = await User.objects.filter(username="bob@acme.com").first()
    check(
        "the seeded organizations and people exist",
        None not in (acme, globex, founder, carol, bob),
    )
    with org_context(globex.id):
        foreign_team = (await Team.objects.order_by("id").first()).id
        foreign_tag = (await Tag.objects.order_by("id").first()).id

    with org_context(acme.id):
        own_team = (await Team.objects.order_by("id").first()).id
        own_tag = (await Tag.objects.order_by("id").first()).id
        tickets = await Ticket.objects.order_by("id").all()
        subject = next(t for t in tickets if t.assignee_id not in (carol.id, bob.id))
        priorities = await PriorityConfig.objects.order_by("id").all()
        other_priority = next(p.id for p in priorities if p.id != subject.priority_id)

        # Saved while Carol is on staff: both kinds of rule are accepted.
        carol_actions = [
            {"type": "change_priority", "priority_id": other_priority},
            {"type": "assign_agent", "user_id": carol.id},
        ]
        check(
            "a workflow rule naming a current agent saves",
            await _refusal(workflow_rule_save_hook, {"actions": carol_actions}) == "",
        )
        check(
            "an escalation rule naming a current agent saves",
            await _refusal(
                escalation_rule_save_hook,
                {"escalate_to_user_id": carol.id, "escalate_to_team_id": own_team},
            )
            == "",
        )
        to_carol = WorkflowRule(
            tenant_id=acme.id,
            name="Route billing to Carol",
            trigger_event=WorkflowTrigger.TICKET_UPDATED,
            actions=carol_actions,
        )
        await to_carol.save()

    # Carol leaves Acme.
    await orgs.remove_member(founder, acme, carol)

    with org_context(acme.id):
        # ── Workflow: an ex-agent ───────────────────────────────────────
        before = await _fresh(subject.id)
        fired = await evaluate_rules(before, WorkflowTrigger.TICKET_UPDATED)
        after = await _fresh(subject.id)
        check("the rule naming a former agent does not fire", fired == 0, f"{fired}")
        check(
            "the ticket keeps its assignee, team and priority",
            (after.assignee_id, after.team_id, after.priority_id)
            == (subject.assignee_id, subject.team_id, subject.priority_id),
            f"{after.assignee_id} {after.team_id} {after.priority_id}",
        )
        skipped = await _latest(subject.id, "rule_skipped")
        check(
            "the history names the skipped rule and why",
            skipped is not None
            and skipped.detail["rule"]
            == {"kind": "workflow", "id": to_carol.id, "name": to_carol.name}
            and f"assignee_id {carol.id} is not a member of staff"
            in skipped.detail["reason"],
            f"{skipped.detail if skipped else None}",
        )
        check(
            "saving that rule now is refused, naming the field and the id",
            f"assignee_id {carol.id} is not a member of staff"
            in await _refusal(workflow_rule_save_hook, {"actions": carol_actions}),
        )
        check(
            "an action id that is not an integer is refused",
            "user_id '7' is not an id"
            in await _refusal(
                workflow_rule_save_hook,
                {"actions": [{"type": "assign_agent", "user_id": "7"}]},
            ),
        )
        await WorkflowRule.objects.filter(id=to_carol.id).update(is_active=False)

        # ── Workflow: another organization's team ───────────────────────
        foreign = WorkflowRule(
            tenant_id=acme.id,
            name="Route to the partner's support team",
            trigger_event=WorkflowTrigger.TICKET_UPDATED,
            actions=[{"type": "assign_team", "team_id": foreign_team}],
        )
        await foreign.save()
        fired = await evaluate_rules(
            await _fresh(subject.id), WorkflowTrigger.TICKET_UPDATED
        )
        after = await _fresh(subject.id)
        check("the rule naming a foreign team does not fire", fired == 0, f"{fired}")
        check(
            "the ticket keeps its team",
            after.team_id == subject.team_id,
            f"{after.team_id}",
        )
        skipped = await _latest(subject.id, "rule_skipped")
        check(
            "the history names that rule and the team refused",
            skipped is not None
            and skipped.detail["rule"]["id"] == foreign.id
            and f"team_id {foreign_team} is not a team" in skipped.detail["reason"],
            f"{skipped.detail if skipped else None}",
        )
        check(
            "saving a rule naming a foreign team is refused",
            f"team_id {foreign_team} is not a team"
            in await _refusal(
                workflow_rule_save_hook,
                {"actions": [{"type": "assign_team", "team_id": foreign_team}]},
            ),
        )
        await WorkflowRule.objects.filter(id=foreign.id).update(is_active=False)

        # ── Workflow: a current agent still assigns, through the one verb ─
        to_bob = WorkflowRule(
            tenant_id=acme.id,
            name="Route to Bob",
            trigger_event=WorkflowTrigger.TICKET_UPDATED,
            actions=[{"type": "assign_agent", "user_id": bob.id}],
        )
        await to_bob.save()
        fired = await evaluate_rules(
            await _fresh(subject.id), WorkflowTrigger.TICKET_UPDATED
        )
        after = await _fresh(subject.id)
        check("the rule naming a current agent fires", fired == 1, f"{fired}")
        check(
            "and the ticket is bob's",
            after.assignee_id == bob.id,
            f"{after.assignee_id}",
        )
        assigned = await _latest(subject.id, "assigned")
        check(
            "the assignment names the rule, made by the system",
            assigned is not None
            and assigned.detail.get("rule", {}).get("id") == to_bob.id
            and assigned.actor_role == "system"
            and assigned.actor_id is None,
            f"{assigned.detail if assigned else None}",
        )
        await WorkflowRule.objects.filter(id=to_bob.id).update(is_active=False)

        # ── The admin form saves a rule from its actions' JSON text ─────
        rule_admin = next(
            c for c in admin._models.values() if c.model_class is WorkflowRule
        )
        form = {
            "tenant_id": [str(acme.id)],
            "name": ["Tag and route to Bob"],
            "trigger_event": [WorkflowTrigger.TICKET_UPDATED.value],
            "conditions": ["{}"],
            "actions": [
                f'[{{"type": "assign_agent", "user_id": {bob.id}}}, '
                f'{{"type": "add_tag", "tag_id": {own_tag}}}]'
            ],
            "is_active": ["on"],
            "execution_order": ["0"],
        }
        values, error = admin._parse_form_data(rule_admin, form)
        check("the admin form parses the actions", error == "", error)
        values = await admin._run_save_hooks(rule_admin, None, values, False, None)
        # The admin's create is the model built from the form's values and
        # saved; the app's own database handle is not open in this process, so
        # the row is saved on the test's.
        created = WorkflowRule(**values)
        await created.save()
        saved_id = created.id
        saved = await WorkflowRule.objects.filter(id=saved_id).first()
        check(
            "the saved rule holds the action list, not its text",
            saved is not None
            and saved.actions
            == [
                {"type": "assign_agent", "user_id": bob.id},
                {"type": "add_tag", "tag_id": own_tag},
            ],
            f"{saved.actions if saved else None}",
        )
        foreign_form = dict(
            form,
            actions=[f'[{{"type": "add_tag", "tag_id": {foreign_tag}}}]'],
        )
        values, error = admin._parse_form_data(rule_admin, foreign_form)
        refusal = ""
        try:
            await admin._run_save_hooks(rule_admin, None, values, False, None)
        except AdminWriteRefused as exc:
            refusal = exc.message
        check(
            "the admin form refuses a rule tagging with another organization's tag",
            refusal == f"tag_id {foreign_tag} is not a tag in this organization",
            refusal,
        )
        await WorkflowRule.objects.filter(id=saved_id).update(is_active=False)

        # ── Tags: another organization's tag is not this one's ─────────
        for kind in ("add_tag", "remove_tag"):
            check(
                f"saving an {kind} rule naming a foreign tag is refused",
                await _refusal(
                    workflow_rule_save_hook,
                    {"actions": [{"type": kind, "tag_id": foreign_tag}]},
                )
                == f"tag_id {foreign_tag} is not a tag in this organization",
            )
        foreign_tagging = WorkflowRule(
            tenant_id=acme.id,
            name="Tag with the partner's tag",
            trigger_event=WorkflowTrigger.TICKET_UPDATED,
            actions=[{"type": "add_tag", "tag_id": foreign_tag}],
        )
        await foreign_tagging.save()
        fired = await evaluate_rules(
            await _fresh(subject.id), WorkflowTrigger.TICKET_UPDATED
        )
        tagged = (
            await TicketTag.objects.filter(ticket_id=subject.id)
            .values_list("tag_id", flat=True)
            .all()
        )
        check("the rule naming a foreign tag does not fire", fired == 0, f"{fired}")
        check(
            "the ticket carries no foreign tag",
            foreign_tag not in list(tagged),
            f"{list(tagged)}",
        )
        skipped = await _latest(subject.id, "rule_skipped")
        check(
            "the history names that rule and the tag refused",
            skipped is not None
            and skipped.detail["rule"]["id"] == foreign_tagging.id
            and f"tag_id {foreign_tag} is not a tag" in skipped.detail["reason"],
            f"{skipped.detail if skipped else None}",
        )
        await WorkflowRule.objects.filter(id=foreign_tagging.id).update(is_active=False)
        own_tagging = WorkflowRule(
            tenant_id=acme.id,
            name="Tag with our own tag",
            trigger_event=WorkflowTrigger.TICKET_UPDATED,
            actions=[{"type": "add_tag", "tag_id": own_tag}],
        )
        await own_tagging.save()
        fired = await evaluate_rules(
            await _fresh(subject.id), WorkflowTrigger.TICKET_UPDATED
        )
        tagged = (
            await TicketTag.objects.filter(ticket_id=subject.id)
            .values_list("tag_id", flat=True)
            .all()
        )
        check(
            "a rule naming this organization's tag tags the ticket",
            fired == 1 and own_tag in list(tagged),
            f"{fired} {list(tagged)}",
        )
        await WorkflowRule.objects.filter(id=own_tagging.id).update(is_active=False)

        # ── Escalation ──────────────────────────────────────────────────
        check(
            "saving an escalation to a former agent is refused",
            f"assignee_id {carol.id} is not a member of staff"
            in await _refusal(
                escalation_rule_save_hook,
                {"escalate_to_user_id": carol.id, "escalate_to_team_id": 0},
            ),
        )
        check(
            "saving an escalation to a foreign team is refused",
            f"team_id {foreign_team} is not a team"
            in await _refusal(
                escalation_rule_save_hook,
                {"escalate_to_user_id": 0, "escalate_to_team_id": foreign_team},
            ),
        )
        # Rules saved before the refusal existed (or before Carol left).
        await EscalationRule.objects.filter(is_active=True).update(is_active=False)
        to_carol_esc = EscalationRule(
            tenant_id=acme.id, name="Escalate to Carol", escalate_to_user_id=carol.id
        )
        await to_carol_esc.save()
        foreign_esc = EscalationRule(
            tenant_id=acme.id,
            name="Escalate to the partner",
            escalate_to_team_id=foreign_team,
        )
        await foreign_esc.save()

    # Only this test's SLA clocks may breach.
    for org in (acme, globex):
        with org_context(org.id):
            await SLAInstance.objects.filter(breached=False).update(breached=True)

    with org_context(acme.id):
        held = await _fresh(subject.id)
        past = datetime.now(UTC) - timedelta(hours=1)
        await SLAInstance(
            tenant_id=acme.id,
            ticket_id=subject.id,
            sla_policy_id=held.sla_policy_id,
            first_response_target=past,
        ).save()
    breached = await check_sla_breaches()
    with org_context(acme.id):
        after = await _fresh(subject.id)
        check("the breach is found", breached == 1, f"{breached}")
        check(
            "a stale escalation leaves the assignee and team as they were",
            (after.assignee_id, after.team_id) == (held.assignee_id, held.team_id),
            f"{after.assignee_id} {after.team_id}",
        )
        skipped_ids = {
            e.detail["rule"]["id"]: e.detail["reason"]
            for e in await ticket_history(subject.id, limit=50)
            if e.verb == "rule_skipped" and e.detail["rule"]["kind"] == "escalation"
        }
        check(
            "each stale escalation is on the history, with its reason",
            f"assignee_id {carol.id} is not a member of staff"
            in skipped_ids.get(to_carol_esc.id, "")
            and f"team_id {foreign_team} is not a team"
            in skipped_ids.get(foreign_esc.id, ""),
            f"{skipped_ids}",
        )

        # A current agent and team still escalate.
        await EscalationRule.objects.filter(is_active=True).update(is_active=False)
        to_bob_esc = EscalationRule(
            tenant_id=acme.id,
            name="Escalate to Bob",
            escalate_to_user_id=bob.id,
            escalate_to_team_id=own_team,
        )
        await to_bob_esc.save()
        other = next(t for t in tickets if t.id != subject.id)
        await SLAInstance(
            tenant_id=acme.id,
            ticket_id=other.id,
            sla_policy_id=other.sla_policy_id,
            first_response_target=past,
        ).save()
    breached = await check_sla_breaches()
    with org_context(acme.id):
        after = await _fresh(other.id)
        check(
            "an escalation to a current agent and team is written",
            breached == 1 and (after.assignee_id, after.team_id) == (bob.id, own_team),
            f"{breached} {after.assignee_id} {after.team_id}",
        )
        escalated = await _latest(other.id, "assigned")
        check(
            "and names its rule",
            escalated is not None
            and escalated.detail.get("rule", {}).get("id") == to_bob_esc.id,
        )

        # ── Close: the transition check the ticket page and bulk form share ─
        states = {s.slug: s for s in await TicketStateConfig.objects.all()}
        await Ticket.objects.filter(id=subject.id).update(
            state_id=states["in_progress"].id
        )
        await Ticket.objects.filter(id=other.id).update(state_id=states["open"].id)
        stuck, free = await _fresh(subject.id), await _fresh(other.id)
        agent = frozenset({"agent"})
        lead = frozenset({"agent", "team_lead"})
        check(
            "a set holding a ticket that may not close is refused, naming it",
            await _close_refusal([free, stuck], agent, "done")
            == f"400 Cannot close from current state: {stuck.ticket_number}",
        )
        check(
            "a close whose transition requires a comment is refused without one",
            await _close_refusal([free], lead, "  ")
            == f"400 Cannot close {free.ticket_number}: the transition requires "
            "a comment",
        )
        closed = await closing_state([free], roles=agent, comment="done")
        check(
            "a set that may all close, with its comment, gets the terminal state",
            closed.id == states["closed"].id and closed.is_terminal,
        )

        # on_hold -> closed requires the team_lead role.
        await Ticket.objects.filter(id=subject.id).update(state_id=states["on_hold"].id)
        held_back = await _fresh(subject.id)
        check(
            "a close whose transition requires a role is refused without it",
            await _close_refusal([held_back], agent, "done")
            == f"403 Cannot close {held_back.ticket_number}: the transition "
            "requires the team_lead role",
        )
        closed = await closing_state([held_back], roles=lead, comment="done")
        check(
            "and allowed to an agent holding it",
            closed.id == states["closed"].id,
        )

    await db.disconnect()


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
