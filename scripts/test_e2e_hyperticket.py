"""
HyperTicket — full lifecycle E2E tests.

Tests the complete user journey against a live server:
  - Agent login → dashboard → create ticket → assign → comment → close
  - Customer register → submit ticket → track → comment → rate
  - Multi-tenant isolation (org1 + org2 simultaneously)
  - Admin panel access
  - Search, export, analytics pages

Usage:
    uv run hyper-test e2e_hyperticket
"""

# hyper-test: e2e

import json
import os
import re
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from e2e_helper import (
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    http_get,
    hyper_setup,
)

from hyperdjango.accrual import (
    CalendarMonth,
    Instrument,
    Schedule,
    Window,
    fraction_to_decimal,
)
from hyperdjango.intervals import Holding
from hyperdjango.pricing import quantize_for_ledger
from hyperdjango.testkit import hyper_setup, wait_for_port_free
from hyperdjango.testkit.reads import (
    JSONObject,
    field,
    nullable_obj,
    obj,
    objs,
    optional,
    strs,
)

#: What the server keeps in its own memory instead of reaching outside the
#: test: attachments (the storage the settings name) and notification mail
#: (the backend the mail worker sends through — there is no mail server on
#: localhost:25, and a refused connection would be retried and logged).
SERVER_ENV = {
    "HYPER_DEFAULT_FILE_STORAGE": "memory",
    "HYPER_EMAIL_BACKEND": "memory",
}

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name, response, expected_status=200):
    global PASS, FAIL
    if response.status == expected_status:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected_status}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:200]}")
    return False


def check_true(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL  {name}"
    if detail:
        msg += f": {detail}"
    print(msg)
    ERRORS.append(msg)
    return False


def form_encode(data: dict[str, str]) -> str:
    return urllib.parse.urlencode(data)


class HelpdeskSession(Session):
    """A browser session with CSRF-carrying form posts.

    Nothing here names an organization. Under the organization-first shape the
    policy refuses a client-selected organization outright, and the resolver
    scopes every request to the membership the session established at sign-in —
    so there is no header a test could send, and none it needs to.
    """

    def form_post(self, path: str, data: dict[str, str]):
        csrf = self.cookie_jar.get("csrftoken", "")
        if csrf:
            data["_csrf_token"] = csrf
        return self.post(
            path,
            body=form_encode(data),
            content_type="application/x-www-form-urlencoded",
        )

    def ensure_csrf(self, path: str = "/auth/agent/login"):
        if "csrftoken" not in self.cookie_jar:
            self.get(path)


def first_option(html: str, name: str) -> str | None:
    """The first option value of the form's ``<select name=...>``."""
    match = re.search(rf'name="{name}"[^>]*>\s*<option value="(\d+)"', html)
    return match.group(1) if match else None


def api_tickets(session: HelpdeskSession) -> dict[int, JSONObject]:
    """The organization's tickets by id, as the JSON API reports them: a
    refused or malformed answer raises naming it, never reads as no tickets."""
    body = session.get("/api/tickets").expect(200)
    return {field(t, "id", int): t for t in objs(body, "tickets")}


def unread_count(session: HelpdeskSession) -> int:
    """The signed-in member's unread notification count, required."""
    return field(session.get("/notifications/unread").expect(200), "unread", int)


def state_moved_to(entry: JSONObject) -> int | None:
    """The state a timeline entry moved its ticket to. An entry's ``detail``
    is its verb's own document (null for a verb that records none), and only
    a state move carries ``new_state_id`` — so it is read as optional."""
    detail = nullable_obj(entry, "detail")
    return None if detail is None else optional(detail, "new_state_id", int)


def ticket_target(tid: int) -> JSONObject:
    """A notification's target naming ticket ``tid``."""
    return {"type": "ticket", "id": tid}


def detail_of(response) -> str:
    """The ``detail`` of a unified error body, or the raw body."""
    try:
        return str(json.loads(response.body)["detail"])
    except ValueError, KeyError, TypeError:
        return response.body


def user_id_of(session: HelpdeskSession) -> int | None:
    """The signed-in member's user id, as their socket greets them."""
    live = session.websocket("/ws/connect")
    hello = live.recv_json()
    live.close()
    return hello.get("user_id") if isinstance(hello, dict) else None


def check_ticket_field_authority(
    acme: HelpdeskSession, globex: HelpdeskSession, bob: HelpdeskSession
) -> None:
    """Every write naming a person, a team or a ticket by id checks the id.

    An id is only a number: a user id is a global identity, and nothing in it
    says the account works at this organization. The bulk form used to write
    whatever assignee id it was given onto the ticket ids it was given —
    another organization's agent included — while the ticket page checked the
    same id against the staff roster. The routes now share one verb, so the
    bulk form refuses what the ticket page refuses, with the same answer, and a
    request naming a ticket outside the organization is refused whole with
    nothing written.
    """
    print("\n--- Ticket Field Authority ---")
    acme_admin_id = user_id_of(acme)
    globex_admin_id = user_id_of(globex)
    bob_id = user_id_of(bob)
    check_true(
        "every member's user id is known",
        all(isinstance(i, int) for i in (acme_admin_id, globex_admin_id, bob_id)),
        f"{acme_admin_id} {globex_admin_id} {bob_id}",
    )

    acme_before = api_tickets(acme)
    globex_before = api_tickets(globex)
    # Two tickets that are not bob's yet, so assigning them to him is news.
    acme_ids = sorted(
        t for t in acme_before if acme_before[t]["assignee_id"] != bob_id
    )[:2]
    globex_id = min(globex_before) if globex_before else 0
    check_true("two acme tickets and a globex ticket", len(acme_ids) == 2 and globex_id)
    if len(acme_ids) != 2 or not globex_id:
        return
    t1, t2 = acme_ids
    outsider = f"assignee_id {globex_admin_id} is not a member of staff"

    # The ticket page and the bulk form: one answer for the same outsider.
    single = acme.form_post(
        f"/tickets/{t1}/assign", {"assignee_id": str(globex_admin_id)}
    )
    check("the ticket page refuses another organization's agent", single, 400)
    check_true("naming the field and the id", outsider in detail_of(single))
    bulk = acme.form_post(
        "/tickets/bulk-update",
        {"ticket_ids": f"{t1},{t2}", "action": "assign", "value": str(globex_admin_id)},
    )
    check("the bulk form refuses the same outsider", bulk, 400)
    check_true(
        "with the same answer as the ticket page",
        detail_of(bulk) == detail_of(single),
        f"{detail_of(bulk)!r} != {detail_of(single)!r}",
    )
    after = api_tickets(acme)
    check_true(
        "and neither wrote the assignee",
        all(after[t]["assignee_id"] == acme_before[t]["assignee_id"] for t in (t1, t2)),
        f"{[after[t] for t in (t1, t2)]}",
    )

    # A request naming a ticket of the other organization is refused whole:
    # neither that ticket nor this organization's ticket beside it is touched.
    for action, value in (
        ("assign", acme_admin_id),
        ("change_state", after[t1]["state_id"]),
        ("close", 0),
    ):
        r = acme.form_post(
            "/tickets/bulk-update",
            {"ticket_ids": f"{t1},{globex_id}", "action": action, "value": str(value)},
        )
        check(f"bulk {action} naming another organization's ticket is refused", r, 404)
        check_true(
            f"bulk {action} names the ticket it cannot see",
            f"Ticket not found: {globex_id}" == detail_of(r),
            detail_of(r),
        )
    acme_now, globex_now = api_tickets(acme), api_tickets(globex)
    check_true(
        "this organization's ticket in the refused request is untouched",
        acme_now[t1] == acme_before[t1],
        f"{acme_now[t1]} != {acme_before[t1]}",
    )
    check_true(
        "the other organization's ticket is untouched",
        globex_now[globex_id] == globex_before[globex_id],
        f"{globex_now[globex_id]} != {globex_before[globex_id]}",
    )

    # Configuration ids are this organization's too.
    globex_state = globex_before[globex_id]["state_id"]
    r = acme.form_post(
        "/tickets/bulk-update",
        {"ticket_ids": str(t1), "action": "change_state", "value": str(globex_state)},
    )
    check("bulk change_state to another organization's state is refused", r, 400)
    check_true(
        "naming state_id",
        f"state_id {globex_state} is not a state" in detail_of(r),
        detail_of(r),
    )
    globex_priority = first_option(globex.get("/tickets/new").body, "priority_id")
    r = acme.form_post(
        "/tickets/bulk-update",
        {
            "ticket_ids": str(t1),
            "action": "change_priority",
            "value": str(globex_priority),
        },
    )
    check("bulk change_priority to another organization's priority is refused", r, 400)
    check_true(
        "naming priority_id",
        f"priority_id {globex_priority} is not a priority" in detail_of(r),
        detail_of(r),
    )
    check_true(
        "and the ticket keeps its state", api_tickets(acme)[t1] == acme_before[t1]
    )

    # A ticket created with an assignee, and a team's lead, are checked too.
    acme_form = acme.get("/tickets/new").body
    r = acme.form_post(
        "/tickets/new",
        {
            "title": "Handed to an outsider",
            "priority_id": str(first_option(acme_form, "priority_id")),
            "ticket_type_id": str(first_option(acme_form, "ticket_type_id")),
            "customer_id": str(first_option(acme_form, "customer_id")),
            "assignee_id": str(globex_admin_id),
        },
    )
    check("a ticket created for another organization's agent is refused", r, 400)
    check_true("with the assignment's answer", outsider in detail_of(r), detail_of(r))
    check_true("and no ticket is created", len(api_tickets(acme)) == len(acme_before))
    r = acme.form_post(
        "/teams/new",
        {
            "name": "Outsourced",
            "slug": "outsourced",
            "lead_user_id": str(globex_admin_id),
        },
    )
    check("a team led by another organization's agent is refused", r, 400)
    check_true(
        "naming lead_user_id",
        f"lead_user_id {globex_admin_id} is not a member of staff" in detail_of(r),
        detail_of(r),
    )

    # The bulk form assigns to a member of staff exactly as the ticket page
    # does: the write, and the assignee told about each ticket newly theirs.
    unread_before = unread_count(bob)
    r = acme.form_post(
        "/tickets/bulk-update",
        {"ticket_ids": f"{t1},{t2}", "action": "assign", "value": str(bob_id)},
    )
    check("bulk assign to a member of staff", r, 302)
    after = api_tickets(acme)
    check_true(
        "both tickets are bob's",
        all(after[t]["assignee_id"] == bob_id for t in (t1, t2)),
        f"{[after[t] for t in (t1, t2)]}",
    )
    newly = {t1, t2}
    listed = bob.get("/notifications").expect(200)
    unread_now = field(listed, "unread", int)
    told = {
        field(n, "target.id", int)
        for n in objs(listed, "results")
        if field(n, "kind", str) == "hyperticket.ticket_assigned"
        and not field(n, "read", bool)
    }
    check_true(
        "bob is told about each ticket newly his, from the same verb",
        newly <= told and unread_now == unread_before + len(newly),
        f"newly={newly} told={told} unread={unread_now} before={unread_before}",
    )


def check_bulk_close_transitions(acme: HelpdeskSession) -> None:
    """The bulk form's close asks the state transitions the ticket page asks.

    The ticket page refuses to close a ticket whose state has no transition
    to the terminal one; the bulk form used to write the terminal state onto
    every ticket named. Both now ask the same verb, and the bulk request is
    refused whole, naming the ticket that may not close.

    A transition row also states what the move requires — a comment (the
    seeded open → closed does) and a role. Neither route asked: a ticket closed
    from open without a word. Both now refuse the move without its comment,
    with one answer, and carry it out with one, writing the comment onto the
    ticket.
    """
    print("\n--- Bulk Close Transitions ---")
    by_title = {t["title"]: t for t in api_tickets(acme).values()}
    stuck = by_title.get("Billing discrepancy on invoice #1234")  # in progress
    free = by_title.get("Cannot login to portal")  # open
    check_true("the seeded in-progress and open tickets", stuck and free)
    if not stuck or not free:
        return
    r = acme.form_post(f"/tickets/{stuck['id']}/close", {})
    check("the ticket page refuses to close an in-progress ticket", r, 400)
    r = acme.form_post(
        "/tickets/bulk-update",
        {"ticket_ids": f"{free['id']},{stuck['id']}", "action": "close", "value": "0"},
    )
    check("the bulk form refuses the same close", r, 400)
    check_true(
        "naming the ticket that may not close",
        detail_of(r) == f"Cannot close from current state: {stuck['ticket_number']}",
        detail_of(r),
    )
    after = api_tickets(acme)
    check_true(
        "and neither ticket's state moves",
        after[stuck["id"]]["state_id"] == stuck["state_id"]
        and after[free["id"]]["state_id"] == free["state_id"],
        f"{after[stuck['id']]} {after[free['id']]}",
    )

    uncommented = (
        f"Cannot close {free['ticket_number']}: the transition requires a comment"
    )
    single = acme.form_post(f"/tickets/{free['id']}/close", {})
    check("the ticket page refuses a close that requires a comment", single, 400)
    check_true(
        "naming the ticket and the missing comment",
        detail_of(single) == uncommented,
        detail_of(single),
    )
    bulk = acme.form_post(
        "/tickets/bulk-update",
        {"ticket_ids": str(free["id"]), "action": "close", "value": "0"},
    )
    check("the bulk form refuses the same close", bulk, 400)
    check_true(
        "with the ticket page's answer",
        detail_of(bulk) == uncommented,
        detail_of(bulk),
    )
    check_true(
        "and the ticket is still open",
        api_tickets(acme)[free["id"]]["state_id"] == free["state_id"],
    )
    r = acme.form_post(
        "/tickets/bulk-update",
        {
            "ticket_ids": str(free["id"]),
            "action": "close",
            "value": "0",
            "comment": "Resolved on the phone",
        },
    )
    check("the bulk close with its comment is carried out", r, 302)
    check_true(
        "the ticket has moved to the terminal state",
        api_tickets(acme)[free["id"]]["state_id"] != free["state_id"],
    )
    page = acme.get(f"/tickets/{free['id']}")
    check_true(
        "and its comment is on the ticket",
        "Resolved on the phone" in page.body,
    )


#: One state button of the ticket page: the form posting to the transition
#: route, the state it moves to, whether it asks for a comment, its label.
_TRANSITION_FORM = re.compile(
    r'<form method="post" action="/tickets/\d+/transition"[^>]*>(.*?)</form>',
    re.DOTALL,
)


def state_buttons(page_html: str) -> dict[str, tuple[int, bool]]:
    """The ticket page's state buttons: label -> (state id, asks a comment)."""
    buttons: dict[str, tuple[int, bool]] = {}
    for form in _TRANSITION_FORM.findall(page_html):
        state = re.search(r'name="state_id" value="(\d+)"', form)
        label = re.search(r'<button type="submit"[^>]*>\s*([^<]+?)\s*</button>', form)
        if state and label and 'name="_csrf_token"' in form:
            buttons[label.group(1)] = (int(state.group(1)), 'name="comment"' in form)
    return buttons


def pending_approvals(session: HelpdeskSession) -> set[int]:
    """The ids of the approvals the approvals page lists as pending."""
    page = session.get("/approvals/")
    return {int(i) for i in re.findall(r"/approvals/(\d+)/approve", page.body)}


def request_approval(session: HelpdeskSession, ticket_id: int, comment: str) -> int:
    """Ask for approval to close ``ticket_id``; the new approval's id (0 if none)."""
    before = pending_approvals(session)
    session.form_post(f"/tickets/{ticket_id}/request-approval", {"comment": comment})
    new = pending_approvals(session) - before
    return new.pop() if len(new) == 1 else 0


def check_state_moves(acme: HelpdeskSession, bob: HelpdeskSession) -> None:
    """Every state move an agent makes asks the organization's state machine.

    The ticket page listed the states a ticket could move to as forms with
    no button, posting ``state_id`` to the edit route, which ignores it — no
    state move could be made from the page. The transition route is the
    one the buttons post to now, one per transition the agent may take, and
    it refuses what the state machine refuses: no transition, the role it
    requires, the comment it requires.

    Approving a requested close and merging a ticket both wrote the terminal
    state straight onto the ticket, from any state, without the role or the
    comment the transition requires. Both now make the close every route
    makes, as the approver and the merger, and refuse it by the same rules.
    """
    print("\n--- State Moves ---")
    by_title = {t["title"]: t for t in api_tickets(acme).values()}
    moving = by_title.get("Mobile app crashes on iOS 18")  # in progress
    stuck = by_title.get("Billing discrepancy on invoice #1234")  # in progress
    merged = by_title.get("Integration with Slack")  # open
    kept = by_title.get("Request: export to CSV")  # open
    uncommented = by_title.get("Feature: dark mode support")  # open
    resolved = by_title.get("How to reset API key?")  # resolved
    wanted = (moving, stuck, merged, kept, uncommented, resolved)
    check_true("the seeded tickets for the state moves", None not in wanted)
    if None in wanted:
        return
    bob_id = user_id_of(bob)

    # -- the ticket page's buttons and the transition route --
    buttons = state_buttons(acme.get(f"/tickets/{moving['id']}").body)
    check_true(
        "the ticket page offers a button for each transition out of its state",
        set(buttons) == {"Waiting on Customer", "On Hold", "Resolved"},
        f"{buttons}",
    )
    check_true(
        "and asks for a comment on the one that requires it",
        buttons.get("On Hold", (0, False))[1]
        and not buttons.get("Resolved", (0, True))[1],
        f"{buttons}",
    )
    on_hold = buttons.get("On Hold", (0, False))[0]
    resolved_id = buttons.get("Resolved", (0, False))[0]
    number = moving["ticket_number"]
    r = acme.form_post(
        f"/tickets/{moving['id']}/transition", {"state_id": str(on_hold)}
    )
    check("a move that requires a comment is refused without one", r, 400)
    check_true(
        "naming the ticket and the comment",
        detail_of(r) == f"Cannot move to On Hold {number}: the transition requires "
        "a comment",
        detail_of(r),
    )
    check_true(
        "and the ticket does not move",
        api_tickets(acme)[moving["id"]]["state_id"] == moving["state_id"],
    )
    r = acme.form_post(
        f"/tickets/{moving['id']}/transition",
        {"state_id": str(on_hold), "comment": "Waiting on the vendor fix"},
    )
    check("the move with its comment is carried out", r, 302)
    check_true(
        "the ticket is on hold",
        api_tickets(acme)[moving["id"]]["state_id"] == on_hold,
    )
    page = acme.get(f"/tickets/{moving['id']}").body
    check_true("its comment is on the ticket", "Waiting on the vendor fix" in page)
    held = state_buttons(page)
    check_true(
        "a team lead is offered the on-hold ticket's close",
        set(held) == {"In Progress", "Closed"},
        f"{held}",
    )
    closed = held.get("Closed", (0, False))[0]

    check(
        "the ticket is handed to an agent",
        acme.form_post(f"/tickets/{moving['id']}/assign", {"assignee_id": str(bob_id)}),
        302,
    )
    offered = state_buttons(bob.get(f"/tickets/{moving['id']}").body)
    check_true(
        "an agent is not offered a move whose transition requires team_lead",
        set(offered) == {"In Progress"},
        f"{offered}",
    )
    r = bob.form_post(
        f"/tickets/{moving['id']}/transition",
        {"state_id": str(closed), "comment": "Closing it myself"},
    )
    check("and the route refuses it to them", r, 403)
    check_true(
        "naming the ticket and the role",
        detail_of(r) == f"Cannot move to Closed {number}: the transition requires "
        "the team_lead role",
        detail_of(r),
    )
    r = acme.form_post(
        f"/tickets/{moving['id']}/transition", {"state_id": str(resolved_id)}
    )
    check("a move with no transition from the ticket's state is refused", r, 400)
    check_true(
        "naming the ticket",
        detail_of(r) == f"Cannot move to Resolved from current state: {number}",
        detail_of(r),
    )
    check_true(
        "and the ticket is still on hold",
        api_tickets(acme)[moving["id"]]["state_id"] == on_hold,
    )
    r = acme.form_post(
        f"/tickets/{moving['id']}/transition",
        {"state_id": str(closed), "comment": "Fixed upstream"},
    )
    check("the team lead's close with its comment is carried out", r, 302)
    check_true(
        "the ticket is closed",
        api_tickets(acme)[moving["id"]]["state_id"] == closed,
    )

    # -- merge --
    r = acme.form_post(
        f"/tickets/{stuck['id']}/merge", {"target_ticket_id": str(kept["id"])}
    )
    check("a merge whose source may not close from its state is refused", r, 400)
    check_true(
        "naming the source",
        detail_of(r) == f"Cannot merge from current state: {stuck['ticket_number']}",
        detail_of(r),
    )
    r = acme.form_post(
        f"/tickets/{merged['id']}/merge", {"target_ticket_id": str(kept["id"])}
    )
    check("a merge whose close requires a comment is refused without one", r, 400)
    check_true(
        "naming the source and the comment",
        detail_of(r) == f"Cannot merge {merged['ticket_number']}: the transition "
        "requires a comment",
        detail_of(r),
    )
    after = api_tickets(acme)
    check_true(
        "and neither source moves",
        after[stuck["id"]]["state_id"] == stuck["state_id"]
        and after[merged["id"]]["state_id"] == merged["state_id"],
    )
    r = acme.form_post(
        f"/tickets/{merged['id']}/merge",
        {"target_ticket_id": str(kept["id"]), "comment": "Same ask as the export"},
    )
    check("the merge with its comment is carried out", r, 302)
    check_true(
        "and closes the source",
        api_tickets(acme)[merged["id"]]["state_id"] == closed,
    )

    # -- approvals --
    blocked = request_approval(acme, stuck["id"], "Please close this")
    check_true("an approval is requested", blocked > 0)
    r = acme.form_post(f"/approvals/{blocked}/approve", {})
    check("approving a close the state machine refuses is refused", r, 400)
    check_true(
        "naming the ticket",
        detail_of(r) == f"Cannot close from current state: {stuck['ticket_number']}",
        detail_of(r),
    )
    check_true(
        "the approval is still pending and the ticket unmoved",
        blocked in pending_approvals(acme)
        and api_tickets(acme)[stuck["id"]]["state_id"] == stuck["state_id"],
    )
    silent = request_approval(acme, uncommented["id"], "")
    r = acme.form_post(f"/approvals/{silent}/approve", {})
    check("approving a close that requires a comment is refused without one", r, 400)
    check_true(
        "naming the ticket and the comment",
        detail_of(r) == f"Cannot close {uncommented['ticket_number']}: the "
        "transition requires a comment",
        detail_of(r),
    )
    check_true("the approval is still pending", silent in pending_approvals(acme))
    r = acme.form_post(f"/approvals/{silent}/approve", {"comment": "Shipped in 2.0"})
    check("the approver's comment carries the close", r, 302)
    check_true(
        "the ticket is closed and the approval decided",
        api_tickets(acme)[uncommented["id"]]["state_id"] == closed
        and silent not in pending_approvals(acme),
    )
    plain = request_approval(acme, resolved["id"], "Answered")
    r = acme.form_post(f"/approvals/{plain}/approve", {})
    check("approving an allowed close is carried out", r, 302)
    check_true(
        "the resolved ticket is closed",
        api_tickets(acme)[resolved["id"]]["state_id"] == closed,
    )

    # -- reopen --
    # A reopen is the state move every route makes: asked of the state
    # machine (closed -> reopened requires a comment) and written with its
    # comment and its history entry, recorded as a reopen naming both
    # states.
    r = acme.form_post(f"/tickets/{moving['id']}/reopen", {})
    check("a reopen the transition requires a comment for is refused without", r, 400)
    check_true(
        "naming the ticket and the comment",
        detail_of(r) == f"Cannot reopen {number}: the transition requires a comment",
        detail_of(r),
    )
    check_true(
        "and the ticket stays closed",
        api_tickets(acme)[moving["id"]]["state_id"] == closed,
    )
    r = acme.form_post(
        f"/tickets/{moving['id']}/reopen", {"reason": "The crash is back on 18.1"}
    )
    check("the reopen with its reason is carried out", r, 302)
    reopened = api_tickets(acme)[moving["id"]]["state_id"]
    check_true("the ticket has left the terminal state", reopened != closed)
    check_true(
        "its reason is on the ticket",
        "The crash is back on 18.1" in acme.get(f"/tickets/{moving['id']}").body,
    )
    timeline = objs(
        acme.get(f"/tickets/{moving['id']}/timeline").expect(200), "timeline"
    )

    moves = [
        e
        for e in timeline
        if field(e, "verb", str) in ("reopened", "state_changed")
        and state_moved_to(e) == reopened
    ]
    check_true(
        "the history records one reopen, from closed to the reopened state",
        len(moves) == 1
        and field(moves[0], "verb", str) == "reopened"
        and field(moves[0], "actor_role", str) == "agent"
        and field(obj(moves[0], "detail"), "old_state_id", int) == closed,
        f"{moves}",
    )


def find_ticket_id(html: str) -> str | None:
    """Extract first ticket ID from /tickets/N link in HTML."""
    match = re.search(r"/tickets/(\d+)", html)
    return match.group(1) if match else None


@dataclass(frozen=True, slots=True)
class BillLine:
    plan: str
    kind: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Bill:
    """``GET /billing/`` as the test reads it."""

    month: Window
    periods: tuple[Holding, ...]
    lines: tuple[BillLine, ...]
    total: Decimal

    def billed(self, plan: str) -> Decimal:
        return sum(
            (line.amount for line in self.lines if line.plan == plan), Decimal(0)
        )


def read_bill(session: HelpdeskSession) -> Bill | None:
    r = session.get("/billing/")
    if not check("the bill page answers", r, 200):
        return None
    doc = json.loads(r.body)
    return Bill(
        month=Window(
            datetime.fromisoformat(doc["month_start"]),
            datetime.fromisoformat(doc["month_end"]),
        ),
        periods=tuple(
            Holding(
                p["plan"],
                datetime.fromisoformat(p["start"]),
                None if p["end"] is None else datetime.fromisoformat(p["end"]),
            )
            for p in doc["periods"]
        ),
        lines=tuple(
            BillLine(line["plan"], line["kind"], Decimal(line["amount"]))
            for line in doc["lines"]
        ),
        total=Decimal(doc["total"]),
    )


def expected_share(bill: Bill, plan: str, price: Decimal) -> Decimal:
    """What ``plan`` owes this month, computed here from the bill's periods.

    Independently of the server: the plan's price as an accrual instrument on
    a calendar month, forecast over each period it held, quantized the way
    the ledger stores an amount.
    """
    one = Schedule("USD", (Instrument(plan, price, CalendarMonth()),))
    owed = Fraction(0)
    for held in bill.periods:
        if held.label != plan:
            continue
        lo = max(held.start, bill.month.start)
        hi = bill.month.end if held.end is None else min(held.end, bill.month.end)
        if hi > lo:
            owed -= one.forecast(lo, hi).total
    return quantize_for_ledger(fraction_to_decimal(owed))


def check_bill_needs_view_permission(
    acme: HelpdeskSession, bob: HelpdeskSession, bob_id: int | None
) -> None:
    """Reading the bill takes ``subscription.view``, not the right to change it.

    An agent holds neither and is refused; granted the ``billing`` role on top
    of ``agent`` (an accountant's role: it may read the bill), the same agent
    reads it; the roles are then put back.
    """
    print("\n--- Reading the bill ---")
    check("an agent may not read the bill", bob.get("/billing/"), 403)
    if bob_id is None:
        return
    roles = f"/api/orgs/acme/members/{bob_id}/roles"
    if not check(
        "the owner grants bob the billing role",
        acme.patch(roles, body={"roles": ["agent", "billing"]}),
        200,
    ):
        return
    check("holding subscription.view, bob reads the bill", bob.get("/billing/"), 200)
    check(
        "the owner puts bob's roles back",
        acme.patch(roles, body={"roles": ["agent"]}),
        200,
    )


def check_prorated_plan_change(acme: HelpdeskSession) -> None:
    """Upgrade Acme mid-month and read back a bill prorated to the microsecond.

    The seed put Acme on Professional; the upgrade to Enterprise goes through
    the organizations layer's own route, and the service bills the change as it
    commits. The posted Professional line stays; an ADJUSTMENT credits the part
    of the month Professional no longer holds; Enterprise bills the rest. Every
    expected amount is computed here from the plan prices on ``/plans/`` and
    the periods on the bill.
    """
    print("\n--- Plan change, prorated ---")
    r = acme.get("/plans/")
    if not check("plan page", r, 200):
        return
    prices = {
        plan["name"]: Decimal(plan["price"]) for plan in json.loads(r.body)["plans"]
    }

    before = read_bill(acme)
    if before is None:
        return
    check_true(
        "the month Acme is on bills Professional, and nothing else",
        [(line.plan, line.kind) for line in before.lines]
        == [("professional", "period")],
        str(before.lines),
    )
    check_true(
        "Professional bills exactly its price over the days it held",
        before.billed("professional")
        == expected_share(before, "professional", prices["professional"]),
        f"{before.billed('professional')} vs {before.periods}",
    )

    r = acme.put("/api/orgs/acme/plan", body={"plan": "enterprise"})
    if not check("the owner upgrades Acme to Enterprise", r, 200):
        return
    changed_at = datetime.fromisoformat(json.loads(r.body)["valid_from"])

    after = read_bill(acme)
    if after is None:
        return
    check_true(
        "the change is billed when it commits: a credit and a new line",
        sorted((line.plan, line.kind) for line in after.lines)
        == [
            ("enterprise", "period"),
            ("professional", "adjustment"),
            ("professional", "period"),
        ],
        str(after.lines),
    )
    check_true(
        "the posted Professional line is untouched",
        after.lines[:1] == before.lines[:1],
    )
    check_true(
        "the adjustment is a credit",
        all(line.amount < 0 for line in after.lines if line.kind == "adjustment"),
        str(after.lines),
    )
    check_true(
        "Enterprise holds from the instant of the change",
        any(
            held.label == "enterprise" and held.start == changed_at
            for held in after.periods
        ),
        str(after.periods),
    )
    for plan in ("professional", "enterprise"):
        check_true(
            f"{plan} bills exactly its price over the part of the month it held",
            after.billed(plan) == expected_share(after, plan, prices[plan]),
            f"{after.billed(plan)} vs {expected_share(after, plan, prices[plan])}",
        )
    check_true(
        "the total is the sum of the lines",
        after.total == sum((line.amount for line in after.lines), Decimal(0)),
    )

    r = acme.put("/api/orgs/acme/plan", body={"plan": "enterprise"})
    check("choosing the plan already held", r, 200)
    again = read_bill(acme)
    check_true(
        "bills nothing new: the plan's share of the month has not changed",
        again is not None and again.lines == after.lines,
        "" if again is None else str(again.lines),
    )


def run_multi_shape(port: int) -> None:
    """The multi-membership shape: one account contracted to two helpdesks.

    Re-seeds the same database with ``HYPERTICKET_MEMBERSHIP=multi`` and runs a
    second server on the port the first one has finished with, so the two shapes
    are exercised by one file without a second port.

    The claim being tested is the layer's headline one: Bob has one account, is
    a plain agent at Acme and a team lead at Globex, and in each organization he
    sees that organization's tickets and holds that organization's rights — with
    no application code aware that either is true.
    """
    env = {**SERVER_ENV, "HYPERTICKET_MEMBERSHIP": "multi"}
    print("\n\n--- Membership Shape: multi ---")
    # The first server has exited, but the kernel may not have released its
    # listening socket yet — under full-suite pressure the bind that follows
    # can lose that race and fail. Waiting for the port to accept a bind is the
    # condition this actually depends on; a fixed sleep would be a guess about
    # how loaded the machine is.
    if not wait_for_port_free(port):
        check_true("the multi-shape server can bind", False, f"port {port} still held")
        return
    try:
        hyper_setup(
            "services.hyperticket.app:app",
            seed="services.hyperticket.seed:run",
            env={**os.environ, **env},
        )
    except HyperSetupError as exc:
        check_true("multi-shape seed", False, str(exc))
        return

    with AppRunner(
        "services.hyperticket.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
        env=env,
    ) as runner:
        base = runner.url()

        at_acme = HelpdeskSession(base)
        at_acme.ensure_csrf()
        r = at_acme.form_post(
            "/auth/agent/login",
            {
                "email": "bob@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("the contractor signs in at acme", r, 302)

        r = at_acme.get("/tickets/")
        check("acme ticket list", r, 200)
        check_true("sees acme's tickets", "ACME-" in r.body)
        check_true("and only acme's", "GLOBEX-" not in r.body)

        # A plain agent at Acme: the team-lead queue is refused.
        r = at_acme.get("/approvals/")
        check("a plain agent at acme is refused the team-lead queue", r, 403)

        # The SAME account, signing in at the other helpdesk.
        at_globex = HelpdeskSession(base)
        at_globex.ensure_csrf()
        r = at_globex.form_post(
            "/auth/agent/login",
            {
                "email": "bob@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "globex",
            },
        )
        check("the same account signs in at globex", r, 302)

        r = at_globex.get("/tickets/")
        check("globex ticket list", r, 200)
        check_true("sees globex's tickets", "GLOBEX-" in r.body)
        check_true("and only globex's", "ACME-" not in r.body)

        # A team lead at Globex: the same route, the same account, admitted.
        r = at_globex.get("/approvals/")
        check("a team lead at globex reaches the team-lead queue", r, 200)

        # The first session is untouched by the second: each session carries the
        # organization it was built under, so signing in elsewhere does not move
        # an open session.
        r = at_acme.get("/tickets/")
        check("the acme session still acts at acme", r, 200)
        check_true("still only acme's tickets", "GLOBEX-" not in r.body)

        # An account with no membership at an organization cannot sign in there,
        # however good its credentials are.
        stranger = HelpdeskSession(base)
        stranger.ensure_csrf()
        r = stranger.form_post(
            "/auth/agent/login",
            {
                "email": "carol@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "globex",
            },
        )
        check("a non-member is refused at the door", r, 401)
        check_true(
            "with the one message a wrong password gets",
            "Invalid credentials" in r.body,
        )


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperTicket — full lifecycle E2E tests")
    print("=" * 60)

    port = TEST_PORTS["hyperticket"]

    # Setup
    print("\nSetting up database...")
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    print("Setup complete.")

    with AppRunner(
        "services.hyperticket.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
        env=SERVER_ENV,
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ==============================================================
        # 1. Health check
        # ==============================================================
        print("--- Health ---")
        r = http_get(f"{base}/health")
        check("health", r, 200)
        ready = http_get(f"{base}/ready")
        check("ready", ready, 200)
        ready_checks = obj(json.loads(ready.body), "checks")
        check_true(
            "readiness reports each job queue and its two halves by name",
            # Readiness names hold dots: compared as keys, not field() paths.
            {
                f"{queue}{half}": "ok"
                for queue in ("hyperticket.maintenance", "hyperticket.messages")
                for half in ("", ".workers", ".housekeeping")
            }.items()
            <= ready_checks.items()
            and "task_queue" not in ready_checks,
            str(ready_checks),
        )

        # ==============================================================
        # 2. Agent login flow — Acme admin
        # ==============================================================
        print("\n--- Agent Login Flow ---")
        acme = HelpdeskSession(base)
        acme.ensure_csrf()

        r = acme.get("/auth/agent/login")
        check("login page renders", r, 200)
        check_true("login page has form", "email" in r.body and "password" in r.body)

        r = acme.form_post(
            "/auth/agent/login",
            {
                "email": "admin@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("login → redirect to dashboard", r, 302)

        r = acme.get("/dashboard/")
        check("dashboard page", r, 200)
        check_true(
            "dashboard has stats",
            "Total Tickets" in r.body or "total_tickets" in r.body.lower(),
        )

        # The page context is the platform's processor (the signed-in user, the
        # CSRF token the forms echo) plus the helpdesk's (the caller's roles in
        # this organization); the handler passes only its own values.
        csrf_cookie = acme.cookie_jar.get("csrftoken", "")
        check_true(
            "the logout form echoes the CSRF cookie the processor read",
            bool(csrf_cookie) and f'name="_csrf_token" value="{csrf_cookie}"' in r.body,
        )
        check_true(
            "the signed-in user's session display name is shown",
            "<span>Admin</span>" in r.body,
        )
        check_true(
            "an organization admin is offered the admin-only pages",
            'href="/agents/"' in r.body and 'href="/manage/settings/"' in r.body,
        )
        check_true(
            "staff get the agent navigation, not the portal's",
            'href="/tickets/"' in r.body and 'href="/portal/tickets/"' not in r.body,
        )

        # ==============================================================
        # 3. Ticket list + create
        # ==============================================================
        print("\n--- Ticket CRUD ---")
        r = acme.get("/tickets/")
        check("ticket list", r, 200)
        check_true("list has seeded tickets", "ACME-" in r.body)
        # One URL, two answers (the page, and the rows htmx swaps in): both
        # say so, so a cache keyed by URL never serves one for the other.
        fragment = acme.get("/tickets/", headers={"HX-Request": "true"})
        varies = [
            {tok.strip().lower() for tok in resp.headers.get("vary", "").split(",")}
            for resp in (r, fragment)
        ]
        check_true(
            "the ticket list page and its htmx fragment both vary by HX-Request",
            all("hx-request" in v for v in varies),
            f"{varies}",
        )

        # The list filters are a typed query: a value that is not a row id is
        # the 400 naming the filter, where int() used to answer a 500 and an
        # oversized id overflowed the INT4 bind.
        for bad, name in (
            ("state_id=x", "state_id"),
            ("priority_id=1.5", "priority_id"),
            ("assignee_id=-1", "assignee_id"),
            ("team_id=" + "9" * 30, "team_id"),
            (f"state_id={2**31}", "state_id"),
            ("state_id=1&state_id=2", "state_id"),
        ):
            r = acme.get(f"/tickets/?{bad}")
            check_true(
                f"ticket list ?{bad[:24]} is the 400 naming {name}",
                name in obj(r.expect(400), "errors"),
            )
        r = acme.get("/tickets/?state_id=&team_id=0")
        check("an empty filter is no filter; team 0 is a value", r, 200)

        r = acme.get("/tickets/new")
        check("create form", r, 200)
        check_true("form has title field", "title" in r.body)

        # The ticket adapters run on create: AI triage tags a ticket by the
        # words in it, after it is saved.
        new_form = r.body
        r = acme.form_post(
            "/tickets/new",
            {
                "title": "Cannot login since the update",
                "priority_id": str(first_option(new_form, "priority_id")),
                "ticket_type_id": str(first_option(new_form, "ticket_type_id")),
                "customer_id": str(first_option(new_form, "customer_id")),
            },
        )
        check("a ticket is created", r, 302)
        r = acme.get(r.headers["location"])
        check_true(
            "the triage adapter tagged it by its words (login)",
            ">login</span>" in r.body,
            r.body[:300],
        )

        # Find a ticket to interact with
        r = acme.get("/tickets/")
        tid = find_ticket_id(r.body)
        check_true("found a ticket ID", tid is not None)

        if tid:
            r = acme.get(f"/tickets/{tid}")
            check("ticket detail", r, 200)
            check_true("detail has ticket number", "ACME-" in r.body)
            check_true("detail has comments section", "Comments" in r.body)
            check_true("detail has actions", "Close" in r.body or "Lock" in r.body)

            # The agent socket: notifications + dashboard + the ticket named in
            # the query, delivered by the platform bridge.
            live = acme.websocket(f"/ws/connect?ticket_id={tid}")
            check_true("agent socket upgrades", live.connected, f"{live.status_code}")
            hello = live.recv_json()
            check_true(
                "agent socket reports its three subscriptions",
                isinstance(hello, dict)
                and hello.get("type") == "connected"
                and hello.get("subscriptions") == 3,
                f"{hello}",
            )
            live.send_json({"type": "subscribe_ticket", "ticket_id": "7"})
            refused = live.recv_json()
            check_true(
                "a subscribe_ticket whose id is not an integer is refused by name",
                isinstance(refused, dict)
                and refused.get("type") == "error"
                and "ticket_id" in str(refused.get("detail")),
                f"{refused}",
            )

            # Add comment
            r = acme.form_post(
                f"/tickets/{tid}/comments",
                {
                    "body": "E2E agent comment on ticket",
                },
            )
            check("add comment", r, 302)

            pushed = live.recv_until(
                lambda f: (
                    isinstance(f, dict)
                    and f.get("type") == "ticket.commented"
                    and f["data"]["ticket_id"] == int(tid)
                ),
                timeout=5.0,
            )
            check_true(
                "the comment reaches the agent socket as ticket.commented",
                pushed is not None,
            )
            admin_id = hello.get("user_id") if isinstance(hello, dict) else None
            live.close()

            # Notifications are the platform's: assigning a ticket to Bob
            # reaches his socket after the write commits, lands in his inbox,
            # and he chooses per kind how the next one reaches him.
            print("\n--- Notifications ---")
            bob = HelpdeskSession(base)
            bob.ensure_csrf()
            r = bob.form_post(
                "/auth/agent/login",
                {
                    "email": "bob@acme.com",
                    "password": SEED_PASSWORD,
                    "org_slug": "acme",
                },
            )
            check("bob signs in", r, 302)
            bob_live = bob.websocket("/ws/connect")
            bob_hello = bob_live.recv_json()
            bob_id = bob_hello.get("user_id") if isinstance(bob_hello, dict) else None
            check_true("bob's socket connects", isinstance(bob_id, int), f"{bob_hello}")
            check_bill_needs_view_permission(acme, bob, bob_id)
            unread_before = unread_count(bob)

            # Hand the ticket to the admin first (no notification: the actor is
            # never told about their own action), then to Bob.
            check(
                "assign the ticket to its assigner",
                acme.form_post(
                    f"/tickets/{tid}/assign", {"assignee_id": str(admin_id)}
                ),
                302,
            )
            check(
                "assign the ticket to bob",
                acme.form_post(f"/tickets/{tid}/assign", {"assignee_id": str(bob_id)}),
                302,
            )
            pushed = bob_live.recv_until(
                lambda f: (
                    isinstance(f, dict)
                    and f.get("type") == "notification"
                    and f["notification"]["kind"] == "hyperticket.ticket_assigned"
                ),
                timeout=5.0,
            )
            check_true(
                "the assignment reaches bob's socket as a platform notification",
                pushed is not None
                and pushed["notification"]["target"]
                == {"type": "ticket", "id": int(tid)},
                f"{pushed}",
            )
            bob_live.close()

            listed = bob.get("/notifications").expect(200)
            check_true(
                "the assignment is in bob's inbox, unread",
                field(listed, "unread", int) == unread_before + 1
                and any(
                    field(n, "kind", str) == "hyperticket.ticket_assigned"
                    and nullable_obj(n, "target") == ticket_target(int(tid))
                    and not field(n, "read", bool)
                    for n in objs(listed, "results")
                ),
                f"{listed}",
            )
            r = acme.get("/notifications")
            check_true(
                "the assigner's inbox does not hold it",
                r.status == 200
                and not any(
                    nullable_obj(n, "target") == ticket_target(int(tid))
                    and field(n, "kind", str) == "hyperticket.ticket_assigned"
                    and n["actor_id"] == admin_id
                    for n in objs(r.expect(200), "results")
                ),
            )
            r = bob.post("/notifications/read")
            check("POST /notifications/read", r)
            check_true("mark-all leaves nothing unread", unread_count(bob) == 0)
            prefs = {
                field(p, "kind", str): p
                for p in objs(
                    bob.get("/notifications/preferences").expect(200), "preferences"
                )
            }
            check_true(
                "assignments default to in-app, socket and email, all offered",
                "hyperticket.ticket_assigned" in prefs
                and field(prefs["hyperticket.ticket_assigned"], "in_app", bool)
                and field(prefs["hyperticket.ticket_assigned"], "realtime", bool)
                and field(prefs["hyperticket.ticket_assigned"], "email", bool)
                and strs(prefs["hyperticket.ticket_assigned"], "offered")
                == ["email", "in_app", "realtime"]
                and "hyperticket.mention" in prefs,
                f"{prefs}",
            )
            r = bob.post(
                "/notifications/preferences",
                body={
                    "kind": "hyperticket.ticket_assigned",
                    "in_app": True,
                    "email": False,
                    "realtime": False,
                },
            )
            check_true(
                "bob turns assignment email and pushes off",
                r.status == 200
                and field(r.expect(200), "email", bool) is False
                and field(r.expect(200), "chosen", bool) is True,
                r.body[:200],
            )

            bad = acme.websocket("/ws/connect?ticket_id=abc")
            bad_frame = bad.recv_json()
            bad.recv_json()
            check_true(
                "an unparsable ticket_id is refused, not skipped",
                isinstance(bad_frame, dict)
                and bad_frame.get("type") == "error"
                and bad.close_code == 1008,
                f"{bad_frame} close={bad.close_code}",
            )
            bad.close()

            anonymous = HelpdeskSession(acme.base_url).websocket("/ws/connect")
            check_true(
                "an anonymous socket is refused before the upgrade (401), never "
                "accepted and then closed",
                anonymous.status_code == 401 and not anonymous.connected,
                f"status={anonymous.status_code}",
            )
            anonymous.close()

            # Add internal note
            r = acme.form_post(
                f"/tickets/{tid}/comments",
                {
                    "body": "Internal agent note - should not show on portal",
                    "is_internal": "on",
                },
            )
            check("add internal note", r, 302)

            # Lock
            r = acme.form_post(f"/tickets/{tid}/lock", {})
            check("lock ticket", r, 302)

            # Unlock (toggle)
            r = acme.form_post(f"/tickets/{tid}/lock", {})
            check("unlock ticket", r, 302)

            # Timeline
            r = acme.get(f"/tickets/{tid}/timeline")
            check("timeline", r, 200)
            check_true("timeline has entries", "timeline" in r.body)

            # An attachment is served as the type its extension names, never
            # the one the uploader declared, and always as a download: a .txt
            # part declared text/html must not come back as a page this
            # origin renders.
            print("\n--- Attachment Download ---")
            r = acme.post_multipart(
                f"/tickets/{tid}/attachments/",
                {
                    "file": (
                        "notes.txt",
                        b"<script>alert(document.cookie)</script>",
                        "text/html",
                    )
                },
            )
            check("attachment upload", r, 302)
            r = acme.get(f"/tickets/{tid}/attachments/")
            check("attachment list", r, 200)
            uploaded = [
                a for a in r.json["attachments"] if a["filename"] == "notes.txt"
            ]
            check_true(
                "the stored type is the extension's, not the declared one",
                bool(uploaded)
                and uploaded[0]["content_type"] == "text/plain; charset=utf-8",
                str(uploaded),
            )
            if uploaded:
                r = acme.get(f"/tickets/{tid}/attachments/{uploaded[0]['id']}/download")
                check("attachment download", r, 200)
                check_true(
                    "served as text/plain",
                    r.headers.get("content-type", "").startswith("text/plain"),
                    r.headers.get("content-type", ""),
                )
                check_true(
                    "the browser may not sniff another type",
                    r.headers.get("x-content-type-options", "") == "nosniff",
                )
                check_true(
                    "it is a download, never rendered inline",
                    r.headers.get("content-disposition", "").startswith("attachment;"),
                    r.headers.get("content-disposition", ""),
                )
                check_true(
                    "and the bytes are the uploaded ones",
                    r.body == "<script>alert(document.cookie)</script>",
                )
            # The upload policy checks a binary type's signature: markup named
            # as an image is refused, never stored as one.
            r = acme.post_multipart(
                f"/tickets/{tid}/attachments/",
                {"file": ("photo.png", b"<svg onload=alert(1)>", "image/png")},
            )
            check("markup named .png is refused", r, 400)

        # ==============================================================
        # 4. Search
        # ==============================================================
        print("\n--- Search ---")
        r = acme.get("/search/")
        check("search page (empty)", r, 200)
        check_true("search has input", "Search" in r.body)

        r = acme.get("/search/?q=login")
        check("search with query", r, 200)
        check_true("search has results", "login" in r.body.lower() or "ACME-" in r.body)

        # The ticket's Meta.search has a fuzzy part on the title: a misspelt
        # word still finds the ticket, and nothing unrelated comes with it.
        r = acme.get("/search/?q=dashbord")
        check("misspelt search", r, 200)
        check_true(
            "a misspelt title word finds its ticket",
            "Performance degradation on dashboard" in r.body,
        )
        check_true(
            "and nothing unrelated",
            "Billing discrepancy" not in r.body and "Cannot login" not in r.body,
        )
        # A comment is its own search document, listed with its ticket number.
        r = acme.get("/search/?q=portal")
        check("comment search", r, 200)
        check_true(
            "a comment body is found through Comment's Meta.search",
            "Comments (" in r.body
            and "I need help with: Cannot login to portal" in r.body,
        )

        # ==============================================================
        # 5. Teams + Tags + Agents pages
        # ==============================================================
        print("\n--- Navigation Pages ---")
        r = acme.get("/teams/")
        check("teams page", r, 200)
        check_true("teams rendered", "Engineering" in r.body or "Billing" in r.body)

        r = acme.get("/tags/")
        check("tags page", r, 200)
        check_true("tags rendered", "billing" in r.body or "login" in r.body)

        r = acme.get("/agents/")
        check("agents page (admin)", r, 200)
        check_true("agents rendered", "admin@acme.com" in r.body or "Admin" in r.body)

        # ==============================================================
        # 5b. Agent seat quota — the plan's agent seats bind creation
        # ==============================================================
        print("\n--- Agent Seat Quota ---")
        # Acme is on Professional: 25 seats, reject enforcement, 4 seeded.
        seat_limit = 25
        seeded_agents = 4
        rejected_at = 0
        for n in range(seeded_agents, seat_limit + 1):
            r = acme.form_post(
                "/agents/new",
                {
                    "email": f"seat{n}@acme.com",
                    "display_name": f"Seat {n}",
                    "password": "seatpass1234",
                    "role": "agent",
                },
            )
            if r.status == 429:
                rejected_at = n
                break
            if r.status not in (200, 302):
                check("agent create within seats", r, 302)
                break
        check_true(
            "agent creation rejected at the plan's seat limit",
            rejected_at == seat_limit,
            f"rejected at {rejected_at}, expected {seat_limit}",
        )

        # ==============================================================
        # 6. Org settings (admin)
        # ==============================================================
        print("\n--- Org Settings ---")
        r = acme.get("/manage/settings/")
        check("org settings page", r, 200)
        check_true(
            "settings has timezone", "America/New_York" in r.body or "UTC" in r.body
        )

        # ==============================================================
        # 7. Export
        # ==============================================================
        print("\n--- Export ---")
        r = acme.get("/tickets/export/?format=csv")
        check("CSV export", r, 200)
        check_true("CSV has header", "ticket_number" in r.body)
        check_true("CSV has data", "ACME-" in r.body)

        r = acme.get("/tickets/export/?format=json")
        check("JSON export", r, 200)
        check_true("JSON has tickets", "tickets" in r.body)

        r = acme.get("/tickets/export/?format=xml")
        check_true(
            "an unknown export format is the 400 naming it, not a CSV",
            "format" in obj(r.expect(400), "errors"),
        )

        # ==============================================================
        # 8. Admin panel
        # ==============================================================
        print("\n--- Admin Panel ---")
        r = acme.get("/admin/")
        check_true("admin responds", r.status in (200, 302))

        # ==============================================================
        # 9. Customer flow — register + login + portal
        # ==============================================================
        print("\n--- Customer Flow ---")
        cust = HelpdeskSession(base)
        cust.ensure_csrf("/auth/customer/login")

        r = cust.get("/auth/customer/register")
        check("register page", r, 200)

        r = cust.get("/auth/customer/login")
        check("customer login page", r, 200)

        # Login as seeded customer
        r = cust.form_post(
            "/auth/customer/login",
            {
                "email": "cust1@example.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("customer login", r, 302)

        r = cust.get("/portal/")
        check("portal dashboard", r, 200)
        check_true(
            "a customer gets the portal navigation, not the agent's",
            'href="/portal/tickets/"' in r.body and 'href="/tickets/"' not in r.body,
        )
        check_true(
            "and the customer's profile name from the session",
            "<span>Dana White</span>" in r.body,
        )

        r = cust.get("/portal/tickets/")
        check("portal ticket list", r, 200)

        r = cust.get("/portal/tickets/new")
        check("portal new ticket form", r, 200)

        # Find a portal ticket
        r = cust.get("/portal/tickets/")
        portal_tid = find_ticket_id(r.body.replace("/portal/tickets/", "/tickets/"))
        if not portal_tid:
            # Try different pattern
            match = re.search(r"/portal/tickets/(\d+)", r.body)
            portal_tid = match.group(1) if match else None

        if portal_tid:
            r = cust.get(f"/portal/tickets/{portal_tid}")
            check("portal ticket detail", r, 200)

            # Internal notes should NOT be visible
            check_true(
                "internal notes hidden from portal", "Internal agent note" not in r.body
            )

            # Customer adds comment
            r = cust.form_post(
                f"/portal/tickets/{portal_tid}/comment",
                {
                    "body": "Customer reply from E2E test",
                },
            )
            check("portal add comment", r, 302)

            # The comment adapters run on every comment: content moderation
            # marks a customer's comment that carries a flagged word before it
            # is saved.
            r = cust.form_post(
                f"/portal/tickets/{portal_tid}/comment",
                {"body": "This looks like a spam offer"},
            )
            check("a flagged portal comment is accepted", r, 302)
            r = cust.get(f"/portal/tickets/{portal_tid}")
            check_true(
                "…and stored marked for review",
                "[Flagged for review] This looks like a spam offer" in r.body,
                r.body[-400:],
            )

            # CSAT rating
            r = cust.form_post(
                f"/portal/tickets/{portal_tid}/rate",
                {
                    "score": "5",
                    "comment": "Great support!",
                },
            )
            check("CSAT rating", r, 302)

        # ==============================================================
        # 10. Customer isolation — can't access agent routes
        # ==============================================================
        print("\n--- Customer Isolation ---")
        r = cust.get("/tickets/")
        check_true("customer blocked from agent tickets", r.status in (302, 403, 404))

        r = cust.get("/dashboard/")
        check_true("customer blocked from dashboard", r.status in (302, 403, 404))

        r = cust.get("/agents/")
        check_true("customer blocked from agents", r.status in (302, 403, 404))

        r = cust.get("/api/tickets")
        check_true("customer blocked from the staff JSON API", r.status in (401, 403))

        # ==============================================================
        # 10b. Portal isolation — one customer never sees another's ticket
        # ==============================================================
        # Two isolations, and they are independent. The organization's is the
        # resolver's; this one is the product's, INSIDE one organization, and
        # the tenant scope cannot express it. A foreign ticket answers 404 so
        # the portal does not confirm that somebody else's ticket exists.
        print("\n--- Portal Customer Isolation ---")
        other = HelpdeskSession(base)
        other.ensure_csrf("/auth/customer/login")
        r = other.form_post(
            "/auth/customer/login",
            {
                "email": "cust2@example.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("second customer login", r, 302)

        r = other.get("/portal/tickets/")
        check("second customer's portal list", r, 200)
        other_ids = set(re.findall(r"/portal/tickets/(\d+)", r.body))
        check_true("second customer has tickets of their own", bool(other_ids))
        if portal_tid:
            check_true(
                "the two customers' ticket sets are disjoint",
                portal_tid not in other_ids,
                f"{portal_tid} appeared in {sorted(other_ids)}",
            )
            r = other.get(f"/portal/tickets/{portal_tid}")
            check("another customer's ticket is not found", r, 404)
            r = other.form_post(
                f"/portal/tickets/{portal_tid}/comment", {"body": "not mine"}
            )
            check("nor can it be commented on", r, 404)

        # A customer registering from the portal becomes a member of the
        # organization they named, with the customer role and nothing more.
        fresh = HelpdeskSession(base)
        fresh.ensure_csrf("/auth/customer/register")
        r = fresh.form_post(
            "/auth/customer/register",
            {
                "email": "newcomer@example.com",
                "display_name": "New Comer",
                "password": "portal-password-1234",
                "org_slug": "acme",
            },
        )
        check("portal self-registration", r, 302)
        r = fresh.get("/portal/tickets/")
        check("a new customer reaches the portal", r, 200)
        check_true(
            "and starts with no tickets at all",
            not re.search(r"/portal/tickets/\d+", r.body),
        )
        r = fresh.get("/tickets/")
        check_true("a new customer is not staff", r.status in (302, 403, 404))
        r = fresh.get("/portal/")
        check_true(
            "the new customer's profile name is the one they registered with",
            "<span>New Comer</span>" in r.body,
        )

        # The address is an account already: the account layer's UNIQUE key
        # decides it, and the form says so.
        again = HelpdeskSession(base)
        again.ensure_csrf("/auth/customer/register")
        r = again.form_post(
            "/auth/customer/register",
            {
                "email": "newcomer@example.com",
                "display_name": "Second Comer",
                "password": "portal-password-1234",
                "org_slug": "acme",
            },
        )
        check("registering a taken address is refused", r, 409)
        check_true("naming why", "Email already registered" in r.body)

        # Signing out through the platform verb ends the session.
        r = fresh.form_post("/auth/customer/logout", {})
        check("customer sign-out", r, 302)
        r = fresh.get("/portal/")
        check("a signed-out customer is sent to sign in", r, 302)

        # ==============================================================
        # 11. Multi-tenant isolation
        # ==============================================================
        print("\n--- Tenant Isolation ---")
        globex = HelpdeskSession(base)
        globex.ensure_csrf()
        r = globex.form_post(
            "/auth/agent/login",
            {
                "email": "admin@globex.com",
                "password": SEED_PASSWORD,
                "org_slug": "globex",
            },
        )
        check("globex agent login", r, 302)

        r = globex.get("/tickets/")
        check("globex ticket list", r, 200)
        check_true("globex sees GLOBEX tickets", "GLOBEX-" in r.body)
        check_true("globex does NOT see ACME tickets", "ACME-" not in r.body)

        r = globex.get("/dashboard/")
        check("globex dashboard", r, 200)

        # Acme agent can't see globex data
        r = acme.get("/tickets/")
        check_true("acme does NOT see GLOBEX tickets", "GLOBEX-" not in r.body)

        field_bob = HelpdeskSession(base)
        field_bob.ensure_csrf()
        r = field_bob.form_post(
            "/auth/agent/login",
            {"email": "bob@acme.com", "password": SEED_PASSWORD, "org_slug": "acme"},
        )
        check("bob signs in for the field checks", r, 302)
        check_ticket_field_authority(acme, globex, field_bob)
        check_bulk_close_transitions(acme)
        check_state_moves(acme, field_bob)

        # ==============================================================
        # 12. Role enforcement
        # ==============================================================
        print("\n--- Role Enforcement ---")
        regular = HelpdeskSession(base)
        regular.ensure_csrf()
        r = regular.form_post(
            "/auth/agent/login",
            {
                "email": "bob@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("regular agent login", r, 302)

        r = regular.get("/tickets/")
        check("regular agent sees tickets", r, 200)

        r = regular.get("/agents/")
        check("regular agent blocked from agents list", r, 403)

        # ==============================================================
        # 13. Auth enforcement — bad credentials
        # ==============================================================
        print("\n--- Auth Enforcement ---")
        bad = HelpdeskSession(base)
        bad.ensure_csrf()
        r = bad.form_post(
            "/auth/agent/login",
            {
                "email": "admin@acme.com",
                "password": "wrong",
                "org_slug": "acme",
            },
        )
        check("bad password rejected", r, 401)
        check_true("error in response", "Invalid credentials" in r.body)
        check_true(
            "a refused sign-in issues no session",
            "sessionid" not in r.cookies,
            str(r.cookies),
        )

        # Where the account signs in is part of the credential check: an
        # organization that does not exist, and a portal customer at the staff
        # door, are refused exactly as a wrong password is — the form does not
        # say which organizations exist or who belongs where.
        r = bad.form_post(
            "/auth/agent/login",
            {
                "email": "admin@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "no-such-helpdesk",
            },
        )
        check("an unknown organization is refused", r, 401)
        check_true("as invalid credentials", "Invalid credentials" in r.body)
        r = bad.form_post(
            "/auth/agent/login",
            {
                "email": "cust1@example.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("a portal customer is refused at the staff door", r, 401)
        check_true("as invalid credentials too", "Invalid credentials" in r.body)

        r = bad.form_post(
            "/auth/agent/login",
            {
                "email": "",
                "password": "test",
                "org_slug": "acme",
            },
        )
        check("empty email rejected", r, 400)

        # ==============================================================
        # 14. Unauthenticated access
        # ==============================================================
        print("\n--- Unauthenticated ---")
        unauth = HelpdeskSession(base)
        r = unauth.get("/tickets/")
        check("unauthed tickets → redirect", r, 302)
        r = unauth.get("/portal/")
        check("unauthed portal → redirect", r, 302)
        r = unauth.get("/dashboard/")
        check("unauthed dashboard → redirect", r, 302)
        r = unauth.get("/billing/")
        check("unauthed bill → redirect", r, 302)

        # ==============================================================
        # 14b. A mid-month plan change, billed exactly (last: it moves
        #      Acme off the plan the sections above rely on)
        # ==============================================================
        check_prorated_plan_change(acme)

    # ==================================================================
    # 15. The other membership shape: one account, two helpdesks
    # ==================================================================
    run_multi_shape(port)

    # Summary
    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"HyperTicket E2E: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print(f"{'=' * 60}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
