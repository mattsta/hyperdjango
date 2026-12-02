#!/usr/bin/env python3
# hyper-test: e2e
"""Chat channels over the wire (plan row C13).

Against the running service (its public address its own, its chat targets
opened to loopback by the deployment's development pair) and a loopback
receiver standing in for Slack and Teams:

* a member who is not an admin cannot register a channel (403); a move
  that is not an incident's is a 400; the lead registers a Slack channel
  (triggered and acknowledged) and a Teams channel (triggered); the list
  answers each channel's host, never its URL;
* an event opens an incident: Slack gets ``text`` and blocks — the title
  escaped as Slack asks (``&``, ``<``, ``>``), Acknowledge and Resolve
  buttons to the service's own button page; Teams gets one Adaptive Card,
  the title's link syntax escaped, the same two ``Action.OpenUrl`` buttons;
  the incident's posts are listed with the channel's host only, succeeded;
* the button: no session is sent to sign in and back (303); a stranger
  signed in meets a 404; the member confirms and the incident is
  acknowledged as them; Slack then gets the acknowledgement with only a
  Resolve button, Teams nothing (it did not ask);
* a stranger's organization reaches no channel and no post (404).

Usage:
    uv run hyper-test e2e_hyperpager_chat
"""

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    is_unified,
    service_app,
    service_seed,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    field,
    obj,
    objs,
    parse_json_object,
)
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Receiver,
)

PORT = TEST_PORTS["hyperpager_chat"]
RECEIVER_PORT = TEST_PORTS["hyperpager_chat_receiver"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
PUBLIC = f"http://127.0.0.1:{PORT}"
"""The service's public address — the runner's own (its buttons point here)."""
# timing-window: the longest a post may take through the outbound queue;
# each wait ends at the first read that shows it.
POST_WAIT_SECONDS = 30.0
TITLE = "db <primary> & [click](http://evil.example) down"
_CSRF = re.compile(r'name="_csrf_token" value="([^"]+)"')


def sign_in(base: str, username: str, password: str = SEED_PASSWORD) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": password}).expect(200)
    return client


def _body(receiver: Receiver, path: str, n: int) -> dict:
    return parse_json_object(receiver.at(path)[n].body.decode("utf-8"))


def tour(base: str, receiver: Receiver) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    path = f"/api/services/{service_id}/chat-channels"
    slack = {
        "name": "ops",
        "kind": "slack",
        "url": receiver.url("/slack/T1/B1/s3cret"),
        "event_types": ["pager.incident.triggered", "pager.incident.acknowledged"],
    }
    check(
        "a member cannot register a channel; a move that is not an incident's is a 400",
        is_unified(member.post(path, slack, headers=IN_ACME), 403)
        and is_unified(
            lead.post(
                path,
                {**slack, "event_types": ["pager.alert.triggered"]},
                headers=IN_ACME,
            ),
            400,
        ),
    )
    lead.post(path, slack, headers=IN_ACME).expect(201)
    lead.post(
        path,
        {
            "name": "teams-ops",
            "kind": "teams",
            "url": receiver.url("/teams/wf/s3cret"),
            "event_types": ["pager.incident.triggered"],
        },
        headers=IN_ACME,
    ).expect(201)
    listed = objs(lead.get(path, IN_ACME).expect(200), "results")
    check(
        "the list answers each channel's host, never its URL",
        len(listed) == 2
        and all(c["host"] == "127.0.0.1" and "url" not in c for c in listed),
        repr(listed),
    )
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "chat"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "chat-1",
            "payload": {"summary": TITLE, "source": "db-1", "severity": "critical"},
        },
    ).expect(202)
    wait_until(
        lambda: bool(
            receiver.at("/slack/T1/B1/s3cret") and receiver.at("/teams/wf/s3cret")
        ),
        POST_WAIT_SECONDS,
        desc="both channels posted",
    )
    incident_id = objs(
        lead.get("/api/alerts?dedup_key=chat-1", IN_ACME).expect(200), "results"
    )[0]["incident_id"]
    button = f"{PUBLIC}/chat/acme/incidents/{incident_id}"
    posted = _body(receiver, "/slack/T1/B1/s3cret", 0)
    section = posted["blocks"][0]["text"]["text"]
    buttons = [(e["text"]["text"], e["url"]) for e in posted["blocks"][1]["elements"]]
    check(
        "Slack: text and blocks, the title escaped as Slack asks, Acknowledge and "
        "Resolve to the button page",
        "db &lt;primary&gt; &amp; [click]" in section
        and section.startswith("*Triggered:*")
        and posted["text"].startswith("Triggered:")
        and buttons
        == [("Acknowledge", f"{button}/ack"), ("Resolve", f"{button}/resolve")],
        repr(posted),
    )
    card = _body(receiver, "/teams/wf/s3cret", 0)["attachments"][0]
    content = card["content"]
    check(
        "Teams: one Adaptive Card, its link syntax escaped, the same two buttons",
        card["contentType"] == "application/vnd.microsoft.card.adaptive"
        and content["type"] == "AdaptiveCard"
        and "\\[click\\]\\(http://evil.example\\)" in content["body"][0]["text"]
        and [(a["type"], a["title"], a["url"]) for a in content["actions"]]
        == [
            ("Action.OpenUrl", "Acknowledge", f"{button}/ack"),
            ("Action.OpenUrl", "Resolve", f"{button}/resolve"),
        ],
        repr(card),
    )
    posts_path = f"/api/incidents/{incident_id}/chat-posts"
    wait_until(
        lambda: all(
            p["state"] == "succeeded"
            for p in objs(lead.get(posts_path, IN_ACME).expect(200), "results")
        ),
        POST_WAIT_SECONDS,
        desc="the posts settled",
    )
    posts = objs(lead.get(posts_path, IN_ACME).expect(200), "results")
    check(
        "the incident's posts: the channel's host only, succeeded",
        len(posts) == 2
        and all(p["url"] == "https://127.0.0.1/" for p in posts)
        and all("s3cret" not in str(p) for p in posts),
        repr(posts),
    )

    ack = f"/chat/acme/incidents/{incident_id}/ack"
    bare = Session(base).get(ack)
    stranger = Session(base)
    stranger.get("/register")
    stranger.post("/register", {"username": "zed", "password": "chat-of-strangers-7"})
    shown = member.get(ack)
    token = _CSRF.search(shown.body)
    done = member.submit_form(ack, {"_csrf_token": token.group(1) if token else ""})
    incident = obj(lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200))
    acked_by = [t for t in incident["transitions"] if t["to"] == "acknowledged"]
    check(
        "the button: no session is sent to sign in and back; a stranger meets a "
        "404; the member confirms and the incident is acknowledged as them",
        bare.status == 303
        and bare.headers.get("location", bare.headers.get("Location", ""))
        == f"/login?next={ack}"
        and stranger.get(ack).status == 404
        and shown.status == 200
        and token is not None
        and done.status == 200
        and incident["state"] == "acknowledged"
        and incident["acknowledged_by"] is not None
        and [t["actor_via"] for t in acked_by] == ["session"]
        and acked_by[0]["actor_id"] == incident["acknowledged_by"],
        repr((bare.status, shown.status, done.status, incident)),
    )
    wait_until(
        lambda: len(receiver.at("/slack/T1/B1/s3cret")) >= 2,
        POST_WAIT_SECONDS,
        desc="the acknowledgement posted",
    )
    acked = _body(receiver, "/slack/T1/B1/s3cret", 1)
    check(
        "Slack gets the acknowledgement with only a Resolve button; Teams nothing",
        acked["text"].startswith("Acknowledged:")
        and [e["text"]["text"] for e in acked["blocks"][1]["elements"]] == ["Resolve"]
        and len(receiver.at("/teams/wf/s3cret")) == 1,
        repr(acked),
    )
    check(
        "a stranger's organization reaches no channel and no post",
        is_unified(stranger.get(path), 404)
        and is_unified(stranger.get(posts_path), 404),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — chat channels")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    receiver = Receiver(RECEIVER_PORT)
    receiver.start()
    try:
        with AppRunner(
            APP,
            port=PORT,
            readiness_path="/health",
            env={
                **env,
                "HYPERPAGER_PUBLIC_URL": PUBLIC,
                # The deployment's own chat pair: the target is on loopback.
                "HYPER_PAGER_CHAT_ALLOW_HTTP": "1",
                "HYPER_PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
            },
        ) as runner:
            tour(runner.url(), receiver)
    finally:
        receiver.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
