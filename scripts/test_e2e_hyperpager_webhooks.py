#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's outbound webhooks, end to end (plan row C2).

Against the running service, with a receiver on loopback
(``hyperdjango.testkit.webhook_receiver``), as Acme's lead:

* the event types are the bus's transitions; a member who is not an admin
  cannot list or register endpoints (403);
* two endpoints: NARROW — incident events of one service, high urgency —
  and WIDE — every event; each answer carries its secret once, never cached;
* a critical trigger on that service: WIDE receives the alert's, the
  incident's and the escalation's transitions; NARROW the incident's
  ``triggered`` only. Every delivery verifies with the endpoint's secret
  (the platform's ``WebhookVerifier``), its id is the transition's
  (``pager.incident.<id>.1``) and its data (envelope schema 2) carries the
  service, the urgency and an empty origin (a monitor sent the event);
* a low-urgency trigger reaches WIDE and not NARROW; acknowledging sends
  NARROW the incident's ``acknowledged`` (seq 2);
* a redelivered delivery arrives again with the SAME id (the receiver
  dedupes on it); changing NARROW's filters to the other service stops it;
* a stranger's organization lists no endpoints and reaches none of Acme's
  (404).

Usage:
    uv run hyper-test e2e_hyperpager_webhooks
"""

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
from hyperdjango.testkit.reads import field, obj, objs, parse_json_object  # noqa: E402
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Received,
    Receiver,
)
from hyperdjango.types import JSONObject  # noqa: E402
from hyperdjango.webhooks import WebhookVerifier  # noqa: E402

PORT = TEST_PORTS["hyperpager_webhooks"]
RECEIVER_PORT = TEST_PORTS["hyperpager_webhooks_receiver"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}

# timing-window: the longest the server's webhook queue may take to claim a
# delivery task and make its attempt; each wait ends at the first request the
# receiver records that satisfies it.
DELIVERY_WAIT_SECONDS = 30.0


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def _envelope(hit: Received) -> JSONObject:
    return parse_json_object(hit.body.decode("utf-8"))


def _types(hits: list[Received]) -> list[str]:
    return [field(_envelope(h), "type", str) for h in hits]


def _data(hit: Received) -> JSONObject:
    return obj(_envelope(hit), "data")


def _wait(receiver: Receiver, path: str, wanted: str, count: int = 1) -> list[Received]:
    def enough() -> bool:
        return _types(receiver.at(path)).count(wanted) >= count

    wait_until(enough, DELIVERY_WAIT_SECONDS, desc=f"{wanted} at {path}")
    return receiver.at(path)


def _trigger(base: str, key: str, dedup: str, severity: str) -> None:
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": dedup,
            "payload": {"summary": dedup, "source": "probe", "severity": severity},
        },
    ).expect(202)


def tour(base: str, receiver: Receiver) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    listed = obj(lead.get("/api/webhooks", IN_ACME).expect(200))
    names = [field(e, "name", str) for e in objs(listed, "events")]
    check(
        "the event types are the bus's transitions",
        "pager.incident.triggered" in names
        and "pager.escalation.paged" in names
        and len(names) == 8,
        str(names),
    )
    check(
        "a member who is not an admin cannot list endpoints",
        is_unified(member.get("/api/webhooks", IN_ACME), 403),
    )

    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    one, other = (field(s, "id", int) for s in services[:2])
    created = lead.post(
        "/api/webhooks",
        {
            "url": receiver.url("/narrow"),
            "event_types": ["pager.incident.triggered", "pager.incident.acknowledged"],
            "service_ids": [one],
            "urgencies": ["high"],
        },
        headers=IN_ACME,
    )
    narrow = obj(created.expect(201))
    check(
        "an endpoint's answer carries its secret once, never cached",
        field(narrow, "secret", str).startswith("whsec_")
        and "no-store" in created.headers.get("cache-control", ""),
        str(created.headers),
    )
    wide = obj(
        lead.post(
            "/api/webhooks", {"url": receiver.url("/wide")}, headers=IN_ACME
        ).expect(201)
    )
    secrets = {
        "/narrow": field(narrow, "secret", str),
        "/wide": field(wide, "secret", str),
    }

    key = field(
        obj(
            lead.post(
                f"/api/services/{one}/keys", {"name": "hooks"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    _trigger(base, key, "hook-1", "critical")
    narrow_hits = _wait(receiver, "/narrow", "pager.incident.triggered")
    # Deliveries are independent tasks with no order between them: wait for
    # every type the check names, not the one expected last.
    wanted = {
        "pager.alert.triggered",
        "pager.incident.triggered",
        "pager.escalation.paged",
    }
    wait_until(
        lambda: wanted <= set(_types(receiver.at("/wide"))),
        DELIVERY_WAIT_SECONDS,
        desc="the trigger's three transitions at /wide",
    )
    wide_hits = receiver.at("/wide")
    check(
        "WIDE receives the alert's, the incident's and the escalation's transitions",
        wanted <= set(_types(wide_hits)),
        str(_types(wide_hits)),
    )
    check(
        "NARROW receives the incident's triggered only",
        _types(narrow_hits) == ["pager.incident.triggered"],
        str(_types(narrow_hits)),
    )
    verified = []
    for path, hits in (("/narrow", narrow_hits), ("/wide", wide_hits)):
        verifier = WebhookVerifier(secrets=(secrets[path],))
        for hit in hits:
            delivery = verifier.verify(hit.body, hit.headers["hyper-signature"])
            verified.append(delivery.event_id == hit.headers["hyper-webhook-id"])
    incident_data = _data(narrow_hits[0])
    incident_id = field(obj(incident_data, "subject"), "id", int)
    check(
        "every delivery verifies with its endpoint's secret; the id is the transition's; "
        "the data names the service and the urgency",
        all(verified)
        and narrow_hits[0].headers["hyper-webhook-id"]
        == f"pager.incident.{incident_id}.1"
        and field(incident_data, "service_id", int) == one
        and field(incident_data, "urgency", str) == "high"
        and field(incident_data, "schema", int) == 2
        and incident_data["origin"] == [],
        repr((verified, incident_data)),
    )

    _trigger(base, key, "hook-2", "info")
    wide_hits = _wait(receiver, "/wide", "pager.incident.triggered", count=2)
    check(
        "a low-urgency incident reaches WIDE, not NARROW",
        _types(receiver.at("/narrow")).count("pager.incident.triggered") == 1,
        str(_types(receiver.at("/narrow"))),
    )
    lead.post(f"/api/incidents/{incident_id}/acknowledge", headers=IN_ACME).expect(200)
    narrow_hits = _wait(receiver, "/narrow", "pager.incident.acknowledged")
    acked = next(
        h
        for h in narrow_hits
        if field(_envelope(h), "type", str) == "pager.incident.acknowledged"
    )
    check(
        "acknowledging sends NARROW the incident's acknowledged, seq 2",
        acked.headers["hyper-webhook-id"] == f"pager.incident.{incident_id}.2",
        acked.headers["hyper-webhook-id"],
    )

    narrow_id = field(narrow, "id", int)
    deliveries = objs(
        lead.get(f"/api/webhooks/{narrow_id}/deliveries", IN_ACME).expect(200),
        "results",
    )
    first = next(
        d
        for d in deliveries
        if field(d, "event_type", str) == "pager.incident.triggered"
    )
    lead.post(
        f"/api/webhooks/deliveries/{field(first, 'id', int)}/redeliver", headers=IN_ACME
    ).expect(200)
    again = _wait(receiver, "/narrow", "pager.incident.triggered", count=2)
    ids = [
        h.headers["hyper-webhook-id"]
        for h in again
        if field(_envelope(h), "type", str) == "pager.incident.triggered"
    ]
    check(
        "a redelivery arrives again with the same id",
        len(ids) == 2 and ids[0] == ids[1],
        str(ids),
    )

    lead.put(
        f"/api/webhooks/{narrow_id}/filters",
        {"service_ids": [other], "urgencies": ["high"]},
        headers=IN_ACME,
    ).expect(200)
    before = len(receiver.at("/narrow"))
    _trigger(base, key, "hook-3", "critical")
    _wait(receiver, "/wide", "pager.incident.triggered", count=3)
    check(
        "filters moved to the other service: NARROW no longer receives this one's",
        len(receiver.at("/narrow")) == before,
    )

    stranger = Session(base)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "webhooks-of-strangers-7"}
    )
    mine = obj(stranger.get("/api/webhooks").expect(200))
    check(
        "a stranger's organization lists none of Acme's endpoints, and reaches none",
        objs(mine, "endpoints") == []
        and is_unified(stranger.delete(f"/api/webhooks/{narrow_id}"), 404)
        and is_unified(stranger.get(f"/api/webhooks/{narrow_id}/deliveries"), 404),
    )
    bad = lead.post(
        "/api/webhooks",
        {"url": receiver.url("/x"), "service_ids": [999999]},
        headers=IN_ACME,
    )
    check(
        "a filter naming a service the organization lacks: 400",
        is_unified(bad, 400),
        bad.body[:200],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — outbound webhooks")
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
        # Development target settings: the receiver is on loopback.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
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
