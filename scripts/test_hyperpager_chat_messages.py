#!/usr/bin/env python3
# hyper-test: unit
"""Chat messages, purely (plan row C13, ``services.hyperpager.chat``):

* a deployment with no public address puts no button in a message
  (``links_for`` is empty), for every state;
* Slack: a resolved incident's message has no actions block; a title whose
  escaping passes ``TITLE_BUDGET`` (1024 ``&`` is 5120 escaped) is cut
  between whole entities with an ellipsis, the section under Slack's 3000;
  ``&``, ``<``, ``>`` are escaped in the text and the notification line,
  nothing else;
* Teams: backslash, emphasis, code and link characters are escaped (a
  summary cannot become markup), a host name reads as sent; a card with no
  links has an empty actions list; the body is the Workflows wrapper.

Peak RSS: 200 MB measured (pure).
"""

from datetime import UTC, datetime

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.native import fast_json_loads
from hyperdjango.testkit import check, finish, run_main
from services.hyperpager.bus import Subject, Transition
from services.hyperpager.chat import (
    TITLE_BUDGET,
    links_for,
    message_of,
    slack_message,
    teams_message,
)
from services.hyperpager.models.chat import ChatKind
from services.hyperpager.models.incidents import Incident, IncidentState, Urgency

AT = datetime(2026, 3, 1, tzinfo=UTC)


def _incident(state: IncidentState, title: str) -> Incident:
    return Incident(
        id=12,
        service_id=1,
        title=title,
        urgency=Urgency.HIGH,
        state=state,
        triggered_at=AT,
        alert_count=1,
    )


def _move(kind: str) -> Transition:
    return Transition(
        Subject.INCIDENT, 12, 2, kind, AT, Actor(None, ActorVia.SERVICE), 1, 1
    )


def _cut_ok(section: str) -> bool:
    """A 1024-``&`` title (5120 escaped) cut to the budget between whole
    entities, the section under Slack's 3000."""
    title = section.removeprefix("*Triggered:* ").split("\n")[0]
    return (
        title.endswith("&amp;…")
        and len(title) <= TITLE_BUDGET
        and title[:-1] == "&amp;" * (len(title[:-1]) // 5)
        and len(section) < 3000
    )


def main() -> bool:
    every = [_incident(s, "x") for s in IncidentState]
    check(
        "no public address: no button, whatever the state",
        all(links_for(i, "acme") == [] for i in every),
    )
    resolved = slack_message(
        _move("resolved"), _incident(IncidentState.RESOLVED, "a & b"), "Pay", []
    )
    long = slack_message(
        _move("triggered"),
        _incident(IncidentState.TRIGGERED, "&" * 1024),
        "Pay",
        [],
    )
    escaped = slack_message(
        _move("triggered"),
        _incident(IncidentState.TRIGGERED, "<@U1> *bold* & more"),
        "A<B",
        [("Acknowledge", "https://p.example/a")],
    )
    text = escaped["blocks"][0]["text"]["text"]
    check(
        "Slack: no actions without links; a long title is cut; &, <, > escaped "
        "and nothing else",
        [b["type"] for b in resolved["blocks"]] == ["section"]
        and resolved["text"] == "Resolved: a &amp; b (Pay)"
        and _cut_ok(long["blocks"][0]["text"]["text"])
        and "&lt;@U1&gt; *bold* &amp; more" in text
        and "A&lt;B" in text
        and escaped["blocks"][1]["elements"][0]["url"] == "https://p.example/a",
        repr(escaped),
    )
    card = teams_message(
        _move("acknowledged"),
        _incident(IncidentState.ACKNOWLEDGED, r"db-1.internal *x* `y` \ [l](u)"),
        "Pay",
        [],
    )
    body = fast_json_loads(
        message_of(
            ChatKind.TEAMS,
            _move("acknowledged"),
            _incident(IncidentState.ACKNOWLEDGED, "t"),
            "Pay",
            [],
        )
    )
    content = card["attachments"][0]["content"]
    check(
        "Teams: markup characters escaped, a host name as sent; no links, no "
        "actions; the Workflows wrapper",
        content["body"][0]["text"]
        == r"Acknowledged: db-1.internal \*x\* \`y\` \\ \[l\]\(u\)"
        and content["actions"] == []
        and body["type"] == "message"
        and body["attachments"][0]["contentType"]
        == "application/vnd.microsoft.card.adaptive",
        repr(content["body"][0]),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
