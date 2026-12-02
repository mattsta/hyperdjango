"""The values a ticket's fields may take, checked in one place.

A request names a ticket's assignee, team, priority and state by id, and an id
is only a number: a user id is a global identity, and nothing about it says the
account works here. Every route that writes one of these fields asks the verb
below, so the ticket page, the bulk form and the create form give the same
answer for the same id, and none of them writes an id the organization does not
own.

- :func:`staff_member_in` — a user id is an agent of this organization (the
  staff roster's rule: an active membership holding the agent role);
  :func:`is_agent_of` asks the same question without refusing.
- :func:`team_in`, :func:`priority_in`, :func:`state_in`,
  :func:`ticket_type_in`, :func:`tag_in` — a configuration row of this
  organization. Those models are tenant-scoped, so another organization's row
  is simply not found.
- :func:`tickets_in_scope` — the tickets a bulk request names, all of them in
  this organization or none of the request is carried out.

:func:`assign` is the one assignment: it checks the assignee and team, writes
them, records the activity and tells a new assignee — from the ticket page, the
bulk form, a workflow rule and an SLA escalation alike, inside one transaction.
:func:`check_transition` is the one state move: refused unless the
organization's state machine has a transition from each ticket's state to the
new one, the actor holds the role that transition requires, a comment is given
where it requires one, and an approver has signed off where it requires
approval — for the ticket page's one ticket and the bulk form's many alike, for
an approver carrying out an approved move and for a merge closing its source
ticket. :func:`closing_state` is the close: the organization's terminal
state, through that same check. :func:`check_system_transition` is the move a
workflow rule makes, along a transition row that asks nothing the rule cannot
give. :func:`write_state_move` writes an allowed move with its history. No
route an agent takes, and no rule, writes a ticket's state without asking one
of them. :func:`template_fields` is what applying a template writes, each id
through its verb.

A rule is stored configuration that names people and teams by id, applied later
by a machine with nobody to refuse it to, so its targets are checked by the same
verbs twice: when the rule is saved (:func:`check_targets` refuses by name) and
every time it fires (the rule is skipped, its ticket left as it was, and
:func:`record_rule_skipped` writes the reason onto the ticket's history). A rule
saved while somebody was on staff stops handing them tickets the day they leave.

A refusal is the service's usual 400 (404 for a ticket), with the field and the
id named.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from hyperdjango import HTTPException
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.orgs import role_holders
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.types import JSONValue

from ..metering import record_ticket_resolved
from ..models import (
    AGENT_ROLE,
    ActivityAction,
    Approval,
    ApprovalState,
    AuthorType,
    Comment,
    PriorityConfig,
    StateTransition,
    Tag,
    Team,
    Ticket,
    TicketStateConfig,
    TicketTemplate,
    TicketTypeConfig,
    log_ticket_activity,
)
from ..models.activity import SYSTEM_ROLE
from ..notifications import notify_assigned


@dataclass(frozen=True, slots=True)
class RuleRef:
    """The stored rule a machine write is made for: which kind, which row."""

    kind: str  # "workflow" or "escalation"
    id: int
    name: str

    def as_detail(self) -> dict[str, JSONValue]:
        return {"kind": self.kind, "id": self.id, "name": self.name}


@dataclass(frozen=True, slots=True)
class RuleTargets:
    """The ids a stored rule writes onto a ticket; 0 is "this rule sets none"."""

    assignee_id: int = 0
    team_id: int = 0
    priority_id: int = 0
    state_id: int = 0
    tag_id: int = 0


async def is_agent_of(org_id: int, user_id: int) -> bool:
    """Whether ``user_id`` is an agent of ``org_id`` right now."""
    return user_id in await role_holders(get_db(), org_id, AGENT_ROLE)


async def staff_member_in(org_id: int, user_id: int, field: str) -> int:
    """``user_id`` when it is an agent of ``org_id``; refused otherwise."""
    if not await is_agent_of(org_id, user_id):
        raise HTTPException(
            400, f"{field} {user_id} is not a member of staff in this organization"
        )
    return user_id


async def team_in(team_id: int) -> int:
    """``team_id`` when it is a team of the active organization."""
    if await Team.objects.filter(id=team_id).first() is None:
        raise HTTPException(
            400, f"team_id {team_id} is not a team in this organization"
        )
    return team_id


async def priority_in(priority_id: int) -> int:
    """``priority_id`` when it is a priority of the active organization."""
    if await PriorityConfig.objects.filter(id=priority_id).first() is None:
        raise HTTPException(
            400, f"priority_id {priority_id} is not a priority in this organization"
        )
    return priority_id


async def state_config_in(state_id: int) -> TicketStateConfig:
    """The state ``state_id`` names, when it is one of the active organization."""
    state = await TicketStateConfig.objects.filter(id=state_id).first()
    if state is None:
        raise HTTPException(
            400, f"state_id {state_id} is not a state in this organization"
        )
    return state


async def state_in(state_id: int) -> int:
    """``state_id`` when it is a state of the active organization."""
    return (await state_config_in(state_id)).id


async def ticket_type_in(ticket_type_id: int) -> int:
    """``ticket_type_id`` when it is a ticket type of the active organization."""
    if await TicketTypeConfig.objects.filter(id=ticket_type_id).first() is None:
        raise HTTPException(
            400,
            f"ticket_type_id {ticket_type_id} is not a ticket type in this organization",
        )
    return ticket_type_id


async def tag_in(tag_id: int) -> int:
    """``tag_id`` when it is a tag of the active organization."""
    if await Tag.objects.filter(id=tag_id).first() is None:
        raise HTTPException(400, f"tag_id {tag_id} is not a tag in this organization")
    return tag_id


async def tickets_in_scope(ids: list[int]) -> list[Ticket]:
    """The live tickets ``ids`` names, every one of them in this organization.

    The ticket queryset is scoped to the active organization, so an id from
    another one is not found — and a request naming it is refused whole rather
    than carried out on the part that was found, the same 404 the ticket page
    gives for that id.
    """
    tickets = await Ticket.objects.filter(id__in=ids).order_by("id").all()
    missing = sorted(set(ids) - {t.id for t in tickets})
    if missing:
        raise HTTPException(
            404, f"Ticket not found: {', '.join(str(i) for i in missing)}"
        )
    return tickets


async def check_targets(org_id: int, targets: RuleTargets) -> None:
    """Refuse, naming the field and the id, a target ``org_id`` does not own.

    The verbs every route asks: the assignee against the staff roster, the
    team, priority, state and tag against the active organization's rows —
    and a state against the transitions a rule may take into it
    (:func:`check_system_target`), since a rule moves a ticket only along one.
    """
    if targets.assignee_id:
        await staff_member_in(org_id, targets.assignee_id, "assignee_id")
    if targets.team_id:
        await team_in(targets.team_id)
    if targets.priority_id:
        await priority_in(targets.priority_id)
    if targets.state_id:
        await check_system_target(targets.state_id)
    if targets.tag_id:
        await tag_in(targets.tag_id)


async def record_rule_skipped(ticket_id: int, rule: RuleRef, reason: str) -> None:
    """Write onto ticket ``ticket_id``'s history that ``rule`` was not applied, and why."""
    await log_ticket_activity(
        ticket_id,
        ActivityAction.RULE_SKIPPED,
        detail={"rule": rule.as_detail(), "reason": reason},
    )


async def _transitions(
    tickets: list[Ticket], to_state: TicketStateConfig, verb: str
) -> dict[int, StateTransition]:
    """Each ticket's state → its transition row to ``to_state``.

    Refused (400), naming the tickets, when any ticket's state has no row.
    """
    rows = await StateTransition.objects.filter(
        from_state_id__in=sorted({t.state_id for t in tickets}),
        to_state_id=to_state.id,
    ).all()
    by_from = {row.from_state_id: row for row in rows}
    stuck = [t.ticket_number for t in tickets if t.state_id not in by_from]
    if stuck:
        raise HTTPException(
            400, f"Cannot {verb} from current state: {', '.join(stuck)}"
        )
    return by_from


def _approves(
    approval: Approval | None, ticket: Ticket, to_state: TicketStateConfig
) -> bool:
    """Whether ``approval`` is an approved sign-off on this very move."""
    return (
        approval is not None
        and approval.state is ApprovalState.APPROVED
        and approval.ticket_id == ticket.id
        and approval.to_state_id == to_state.id
    )


async def _pending_approvals(
    tickets: list[Ticket],
    to_state: TicketStateConfig,
    *,
    requester_id: int,
    comment: str,
) -> list[int]:
    """The pending approval for moving each ticket to ``to_state``, by ticket.

    One already pending for the move is the one named again, so asking twice
    does not queue the approver two sign-offs for one move.
    """
    ids: list[int] = []
    for ticket in tickets:
        pending = await Approval.objects.filter(
            ticket_id=ticket.id,
            to_state_id=to_state.id,
            state=ApprovalState.PENDING.value,
        ).first()
        if pending is None:
            pending = Approval(
                tenant_id=ticket.tenant_id,
                ticket_id=ticket.id,
                to_state_id=to_state.id,
                requested_by_id=requester_id,
                comment=comment,
            )
            await pending.save()
        ids.append(pending.id)
    return ids


async def check_transition(
    tickets: list[Ticket],
    to_state: TicketStateConfig,
    *,
    roles: frozenset[str],
    comment: str,
    verb: str,
    requester_id: int = 0,
    approval: Approval | None = None,
) -> None:
    """Refuse moving ``tickets`` to ``to_state`` unless every move is allowed.

    The organization's state machine is its ``StateTransition`` rows: a move
    from a state with no row to ``to_state`` is refused (400), a move whose
    row names a role the actor (``roles``, the organization roles the session
    holds — seniority is granted, so a team lead holds ``agent`` too) does not
    hold is refused (403), a move whose row requires a comment is refused
    without one (400), and a move whose row requires approval is refused (403)
    unless ``approval`` is the approved sign-off on it — which is how the
    approver's approve carries the move out. Each refusal names the tickets it
    refuses, and a bulk request is refused whole rather than carried out on
    the rest. ``verb`` is what the refusal calls the move ("close", "reopen",
    "move to Resolved").

    ``requester_id`` is the account asking for the move. When a move it asks
    for needs approval, the refusal is also the request: a pending approval of
    that move is written (or the one already pending found) and named, for an
    approver to decide. A caller asks outside its own write transaction, so
    the request is not rolled back with the refusal; with no requester (a
    merge, whose approval could only close the ticket, not merge it) nothing
    is written.
    """
    by_from = await _transitions(tickets, to_state, verb)
    lacking = sorted({by_from[t.state_id].requires_role for t in tickets} - roles)
    if lacking:
        refused = [
            t.ticket_number
            for t in tickets
            if by_from[t.state_id].requires_role not in roles
        ]
        raise HTTPException(
            403,
            f"Cannot {verb} {', '.join(refused)}: the transition requires the "
            f"{' or '.join(lacking)} role",
        )
    if not comment.strip():
        uncommented = [
            t.ticket_number for t in tickets if by_from[t.state_id].requires_comment
        ]
        if uncommented:
            raise HTTPException(
                400,
                f"Cannot {verb} {', '.join(uncommented)}: the transition requires a "
                "comment",
            )
    gated = [
        t
        for t in tickets
        if by_from[t.state_id].requires_approval
        and not _approves(approval, t, to_state)
    ]
    if gated:
        refused = ", ".join(t.ticket_number for t in gated)
        if not requester_id:
            raise HTTPException(
                403, f"Cannot {verb} {refused}: the transition requires approval"
            )
        pending = await _pending_approvals(
            gated, to_state, requester_id=requester_id, comment=comment
        )
        raise HTTPException(
            403,
            f"Cannot {verb} {refused}: the transition requires approval; "
            f"approval {', '.join(f'#{i}' for i in pending)} is pending",
        )


async def check_system_transition(
    tickets: list[Ticket], to_state: TicketStateConfig, *, verb: str
) -> None:
    """Refuse a machine's move of ``tickets`` to ``to_state`` the rows don't allow.

    A workflow rule acts as no account, so the role a transition names is not
    asked of it — the rule was saved by an administrator of the organization,
    through the save check below. The transition row is: a move with no row
    is refused as it is to an agent. A move whose row requires a comment or an
    approval is refused too, because the rule has nobody to write the one or
    to ask for the other.
    """
    by_from = await _transitions(tickets, to_state, verb)
    for need, wanted in (
        ("a comment", [t for t in tickets if by_from[t.state_id].requires_comment]),
        ("approval", [t for t in tickets if by_from[t.state_id].requires_approval]),
    ):
        if wanted:
            raise HTTPException(
                400,
                f"Cannot {verb} {', '.join(t.ticket_number for t in wanted)}: the "
                f"transition requires {need}, which a rule cannot give",
            )


async def check_system_target(state_id: int) -> None:
    """Refuse a rule's ``set_state`` target no transition lets a rule take.

    Checked when the rule is saved: the state is one of this organization's,
    and at least one transition into it requires neither a comment nor an
    approval, or the rule could never move a ticket there.
    """
    state = await state_config_in(state_id)
    takeable = await StateTransition.objects.filter(
        to_state_id=state.id, requires_comment=False, requires_approval=False
    ).first()
    if takeable is None:
        raise HTTPException(
            400,
            f"state_id {state_id} ({state.label}) has no transition into it a "
            "rule may take (every one requires a comment or an approval, or "
            "there is none)",
        )


async def terminal_state() -> TicketStateConfig:
    """The organization's terminal state, the one a close moves a ticket to."""
    closed = await TicketStateConfig.objects.filter(is_terminal=True).first()
    if closed is None:
        raise HTTPException(500, "No terminal state configured")
    return closed


async def closing_state(
    tickets: list[Ticket],
    *,
    roles: frozenset[str],
    comment: str,
    verb: str = "close",
    requester_id: int = 0,
) -> TicketStateConfig:
    """The terminal state ``tickets`` close into, when every one of them may.

    A close is a state transition like any other (:func:`check_transition`):
    refused unless the organization allows the move from each ticket's state
    to the terminal one, by this actor, with the comment and the approval the
    move requires — for the ticket page's one ticket, the bulk form's many and
    a merged ticket alike. ``verb`` is what a refusal calls the move ("close",
    "merge"); ``requester_id`` is the account a needed approval is requested
    for.
    """
    closed = await terminal_state()
    await check_transition(
        tickets,
        closed,
        roles=roles,
        comment=comment,
        verb=verb,
        requester_id=requester_id,
    )
    return closed


def elapsed_ms(since: datetime | None) -> float:
    """Milliseconds from ``since`` until now; 0 when there is no start time.

    Naive timestamps are read as UTC, which is what the database stores.
    """
    if since is None:
        return 0.0
    start = since if since.tzinfo is not None else since.replace(tzinfo=UTC)
    return max(0.0, delta_seconds(utc_now() - start) * 1000.0)


async def write_state_move(
    ticket: Ticket,
    to_state: TicketStateConfig,
    *,
    tenant_id: int,
    actor_id: int | None,
    comment: str = "",
    comment_author_id: int = 0,
    detail: dict[str, JSONValue] | None = None,
    action: ActivityAction = ActivityAction.STATE_CHANGED,
) -> None:
    """Write a state move :func:`check_transition` has allowed, with its record.

    The state, the comment the move was made with (an internal comment by
    ``comment_author_id``, default the actor) and the history entry ride one
    transaction — nested in the caller's when it has one — so a ticket never
    changes state without its history saying so. ``action`` is the verb the
    history entry records the move as: ``state_changed``, or the route's own
    verb for a move it names (a reopen is ``reopened``); the entry carries the
    old and new state either way. A move into the terminal
    state is a resolution and is metered as one. ``actor_id`` None is the
    system (a workflow rule, allowed by :func:`check_system_transition`),
    recorded as such; the ``ticket`` passed in holds the new state afterwards.
    """
    async with get_db().transaction():
        await Ticket.objects.filter(id=ticket.id).update(state_id=to_state.id)
        if comment:
            await Comment(
                tenant_id=tenant_id,
                ticket_id=ticket.id,
                author_type=AuthorType.AGENT,
                author_id=comment_author_id or actor_id,
                body=comment,
                is_internal=True,
            ).save()
        await log_ticket_activity(
            ticket.id,
            action,
            actor_id=actor_id,
            actor_role="agent" if actor_id is not None else SYSTEM_ROLE,
            detail={
                "old_state_id": ticket.state_id,
                "new_state_id": to_state.id,
                **(detail or {}),
            },
        )
    ticket.state_id = to_state.id
    if to_state.is_terminal:
        await record_ticket_resolved(tenant_id, elapsed_ms(ticket.created_at))


async def template_fields(template: TicketTemplate) -> dict[str, str | int]:
    """The ticket fields ``template`` writes, each one checked by its verb.

    A template names a ticket type, a priority and a team by id, stored long
    before it is applied; applying it writes those ids onto a ticket, so they
    are asked the questions every route asks (:func:`ticket_type_in`,
    :func:`priority_in`, :func:`team_in`) and a template naming a row the
    organization does not have is refused by field and id rather than written.
    The same check runs when the template is saved.
    """
    fields: dict[str, str | int] = {}
    if template.default_title:
        fields["title"] = template.default_title
    if template.default_body:
        fields["description"] = template.default_body
    if template.ticket_type_id:
        fields["ticket_type_id"] = await ticket_type_in(template.ticket_type_id)
    if template.priority_id:
        fields["priority_id"] = await priority_in(template.priority_id)
    if template.default_team_id:
        fields["team_id"] = await team_in(template.default_team_id)
    return fields


async def assign(
    tickets: list[Ticket],
    *,
    org_id: int,
    actor_id: int | None,
    assignee_id: int = 0,
    team_id: int = 0,
    rule: RuleRef | None = None,
) -> None:
    """Give ``tickets`` to ``assignee_id`` and/or ``team_id``; 0 leaves it be.

    Both ids are checked before anything is written. The write, the activity
    record and the notification to a new assignee ride one transaction, so a
    ticket is never assigned without its history saying so, and nobody is told
    about an assignment that did not happen.

    ``actor_id`` None is the system (a workflow rule, an SLA escalation), which
    acts as no account; ``rule`` names the stored rule the assignment is made
    for, on the activity record. The ``tickets`` passed in hold the written
    values afterwards, so a caller applying several rules in turn compares the
    next one against what the ticket now holds.
    """
    updates: dict[str, int] = {}
    if assignee_id:
        updates["assignee_id"] = await staff_member_in(
            org_id, assignee_id, "assignee_id"
        )
    if team_id:
        updates["team_id"] = await team_in(team_id)
    if not updates or not tickets:
        return

    async with get_db().transaction():
        await Ticket.objects.filter(id__in=[t.id for t in tickets]).update(**updates)
        for ticket in tickets:
            detail: dict[str, JSONValue] = {
                "assignee_id": updates.get("assignee_id", ticket.assignee_id),
                "team_id": updates.get("team_id", ticket.team_id),
            }
            if rule is not None:
                detail["rule"] = rule.as_detail()
            await log_ticket_activity(
                ticket.id,
                ActivityAction.ASSIGNED,
                actor_id=actor_id,
                actor_role="agent" if actor_id is not None else SYSTEM_ROLE,
                detail=detail,
            )
            if assignee_id and assignee_id != ticket.assignee_id:
                await notify_assigned(ticket, assignee_id, actor_id=actor_id)
            if assignee_id:
                ticket.assignee_id = assignee_id
            if team_id:
                ticket.team_id = team_id
