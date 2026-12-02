#!/usr/bin/env python3
# hyper-test: e2e
"""Runbook actions, end to end (plan row C4).

Against the running service, a target on loopback (the deployment's own
development pair, ``PAGER_RUNBOOK_*``, lets it through) and Acme's lead:

* a member who is not an admin cannot list actions (403); an action on a
  move that is not an incident's, or at a cloud metadata address, is a 400;
  a new action's answer carries its secret once, never cached;
* a trigger on the action's service calls it: the call verifies with the
  action's secret (the platform's ``WebhookVerifier``), names the
  transition (``pager.incident.<id>.1``) and is attempt 1;
* the action may resolve, and answered ``{"remediated": true}``: the
  incident is resolved, its last move's cause ``remediated``, by a service;
  ``runbook-calls`` shows the call succeeded with the answer exactly and
  ``remediated`` true;
* an action that may not resolve, answered 503 then ``remediated``: retried,
  succeeded on attempt 2, and the incident stays triggered;
* a disabled action is not called: the next incident has no calls (they
  are written before the 202);
* a dead call (a 404 answer): a member may not re-arm it (403), an admin
  does (`POST /api/calls/{id}/retry`) and it is sent again and succeeds;
  re-arming a live call is a 409;
* a stranger's organization reaches none of Acme's actions or calls: its
  calls and a re-arm are the 404 a missing one is, and changing an action is
  refused before any lookup — its free plan lacks ``automation`` (403).

Usage:
    uv run hyper-test e2e_hyperpager_runbooks
"""

import base64
import os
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
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Answer,
    Receiver,
)
from hyperdjango.types import JSONObject  # noqa: E402
from hyperdjango.webhooks import WebhookVerifier  # noqa: E402

PORT = TEST_PORTS["hyperpager_runbooks"]
RECEIVER_PORT = TEST_PORTS["hyperpager_runbooks_receiver"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
REMEDIATED = b'{"remediated": true, "note": "restarted db-7"}'

# timing-window: the longest the outbound queue may take to claim a call and
# make its attempts (one retry after the platform's 5 s first backoff); each
# wait ends at the first state that satisfies it.
CALL_WAIT_SECONDS = 45.0


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def _key(lead: Session, service_id: int) -> str:
    return field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "rb"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )


def _trigger(base: str, key: str, dedup: str) -> None:
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": dedup,
            "payload": {"summary": dedup, "source": "probe", "severity": "critical"},
        },
    ).expect(202)


def _incident_of(lead: Session, dedup: str) -> int:
    alerts = objs(
        lead.get(f"/api/alerts?dedup_key={dedup}", IN_ACME).expect(200), "results"
    )
    return field(alerts[0], "incident_id", int)


def _calls(lead: Session, incident_id: int) -> list[JSONObject]:
    return objs(
        lead.get(f"/api/incidents/{incident_id}/runbook-calls", IN_ACME).expect(200),
        "results",
    )


def tour(base: str, receiver: Receiver) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    one, other = (field(s, "id", int) for s in services[:2])
    check(
        "a member who is not an admin cannot list runbook actions",
        is_unified(member.get(f"/api/services/{one}/runbooks", IN_ACME), 403),
    )
    not_incident = lead.post(
        f"/api/services/{one}/runbooks",
        {
            "name": "x",
            "url": receiver.url("/x"),
            "event_types": ["pager.alert.triggered"],
        },
        headers=IN_ACME,
    )
    metadata = lead.post(
        f"/api/services/{one}/runbooks",
        {
            "name": "x",
            "url": "http://169.254.169.254/latest",
            "event_types": ["pager.incident.triggered"],
        },
        headers=IN_ACME,
    )
    check(
        "a move that is not an incident's, a cloud metadata address: 400",
        is_unified(not_incident, 400) and is_unified(metadata, 400),
        not_incident.body[:200] + " | " + metadata.body[:200],
    )
    created = lead.post(
        f"/api/services/{one}/runbooks",
        {
            "name": "restart",
            "url": receiver.url("/fix"),
            "event_types": ["pager.incident.triggered"],
            "may_resolve": True,
        },
        headers=IN_ACME,
    )
    fix = obj(created.expect(201))
    secret = field(fix, "secret", str)
    check(
        "a new action's answer carries its secret once, never cached",
        secret.startswith("rbsec_")
        and "no-store" in created.headers.get("cache-control", ""),
        str(created.headers),
    )

    receiver.script("/fix", Answer(200, REMEDIATED))
    key_one = _key(lead, one)
    _trigger(base, key_one, "rb-1")
    incident_id = _incident_of(lead, "rb-1")
    wait_until(lambda: bool(receiver.at("/fix")), CALL_WAIT_SECONDS, desc="the call")
    hit = receiver.at("/fix")[0]
    delivery = WebhookVerifier(secrets=(secret,)).verify(
        hit.body, hit.headers["hyper-signature"]
    )
    check(
        "the call verifies with the action's secret, names the transition, attempt 1",
        delivery.event_id == f"pager.incident.{incident_id}.1"
        and delivery.event_type == "pager.incident.triggered"
        and hit.headers["hyper-webhook-id"] == delivery.event_id
        and hit.headers["hyper-webhook-attempt"] == "1"
        and hit.method == "POST",
        repr(hit.headers),
    )

    def resolved() -> bool:
        detail = obj(lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200))
        return field(detail, "state", str) == "resolved"

    wait_until(resolved, CALL_WAIT_SECONDS, desc="the remediation resolves it")
    detail = obj(lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200))
    last = objs(detail, "transitions")[-1]
    calls = _calls(lead, incident_id)
    check(
        "remediated: resolved, cause remediated, by a service; the call succeeded "
        "with the answer exactly",
        field(last, "cause", str) == "remediated"
        and field(last, "actor_via", str) == "service"
        and len(calls) == 1
        and field(calls[0], "state", str) == "succeeded"
        and field(calls[0], "response_status", int) == 200
        and base64.b64decode(field(calls[0], "response_body_base64", str)) == REMEDIATED
        and calls[0]["remediated"] is True,
        repr((last, calls)),
    )

    receiver.script("/flaky", 503, Answer(200, REMEDIATED))
    obj(
        lead.post(
            f"/api/services/{other}/runbooks",
            {
                "name": "report",
                "url": receiver.url("/flaky"),
                "event_types": ["pager.incident.triggered"],
            },
            headers=IN_ACME,
        ).expect(201)
    )
    _trigger(base, _key(lead, other), "rb-2")
    flaky_incident = _incident_of(lead, "rb-2")

    def retried() -> bool:
        found = _calls(lead, flaky_incident)
        return bool(found) and field(found[0], "state", str) == "succeeded"

    wait_until(retried, CALL_WAIT_SECONDS, desc="the retried call succeeds")
    flaky = _calls(lead, flaky_incident)[0]
    state = field(
        obj(lead.get(f"/api/incidents/{flaky_incident}", IN_ACME).expect(200)),
        "state",
        str,
    )
    check(
        "an action that may not resolve: 503 retried, succeeded on attempt 2, the "
        "incident stays triggered",
        [field(a, "outcome", str) for a in objs(flaky, "attempts")]
        == ["retry_status", "success"]
        and flaky["remediated"] is True
        and state == "triggered",
        repr((flaky, state)),
    )

    lead.put(
        f"/api/runbooks/{field(fix, 'id', int)}", {"enabled": False}, headers=IN_ACME
    ).expect(200)
    _trigger(base, key_one, "rb-3")
    check(
        "a disabled action is not called: the next incident has no calls",
        _calls(lead, _incident_of(lead, "rb-3")) == [],
    )

    # Row C41: a dead call re-armed by an admin is sent again.
    receiver.script("/gone", 404, Answer(200, b"{}"))
    obj(
        lead.post(
            f"/api/services/{one}/runbooks",
            {
                "name": "probe",
                "url": receiver.url("/gone"),
                "event_types": ["pager.incident.triggered"],
            },
            headers=IN_ACME,
        ).expect(201)
    )
    _trigger(base, key_one, "rb-4")
    gone_incident = _incident_of(lead, "rb-4")

    def dead() -> bool:
        found = _calls(lead, gone_incident)
        return bool(found) and field(found[0], "state", str) == "dead_lettered"

    wait_until(dead, CALL_WAIT_SECONDS, desc="the 404 kills the call")
    gone_id = field(_calls(lead, gone_incident)[0], "id", int)
    by_member = member.post(f"/api/calls/{gone_id}/retry", {}, headers=IN_ACME)
    rearmed = obj(
        lead.post(f"/api/calls/{gone_id}/retry", {}, headers=IN_ACME).expect(200)
    )

    def sent_again() -> bool:
        found = _calls(lead, gone_incident)
        return field(found[0], "state", str) == "succeeded"

    wait_until(sent_again, CALL_WAIT_SECONDS, desc="the re-armed call succeeds")
    again = _calls(lead, gone_incident)[0]
    twice = lead.post(f"/api/calls/{gone_id}/retry", {}, headers=IN_ACME)
    check(
        "a dead call: a member may not re-arm it (403); an admin does, it is "
        "sent again and succeeds, its 404 kept; re-arming a live one is a 409",
        is_unified(by_member, 403)
        and rearmed["taken"] == [gone_id]
        and [field(a, "outcome", str) for a in objs(again, "attempts")]
        == ["rejected", "success"]
        and is_unified(twice, 409),
        repr((by_member.status, rearmed, again, twice.status)),
    )

    stranger = Session(base)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "runbooks-of-strangers-7"}
    )
    changed = stranger.put(f"/api/runbooks/{field(fix, 'id', int)}", {"enabled": True})
    check(
        "a stranger's organization reaches none of Acme's actions or calls: "
        "changing one is its plan's 403 (no automation), before any lookup",
        is_unified(changed, 403)
        and "automation" in changed.body
        and is_unified(stranger.get(f"/api/incidents/{incident_id}/runbook-calls"), 404)
        and is_unified(stranger.post(f"/api/calls/{gone_id}/retry", {}), 404),
        changed.body[:200],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — runbook actions")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    server_env = {
        **env,
        # The deployment's own runbook pair: the target is on loopback.
        "HYPER_PAGER_RUNBOOK_ALLOW_HTTP": "1",
        "HYPER_PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
    }
    receiver = Receiver(RECEIVER_PORT)
    receiver.start()
    try:
        with AppRunner(
            APP, port=PORT, readiness_path="/health", env=server_env
        ) as runner:
            tour(runner.url(), receiver)
    finally:
        receiver.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
