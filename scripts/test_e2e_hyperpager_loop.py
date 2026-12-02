#!/usr/bin/env python3
# hyper-test: e2e
"""An automation loop ends at the hop bound (plan row C18, I15).

Against the running service (``HYPERPAGER_ORIGIN_HOPS_MAX`` at its default,
3), as Acme's lead, with a webhook endpoint on a loopback receiver
subscribed to ``pager.incident.triggered``. This test is the automation: on
every incident webhook it calls ingest back with a new event, stating
``Hyper-Origin`` = the webhook's ``origin`` + its ``id`` — the worst
automation there is, one that pages on every page:

* the chain grows by one per round trip: the incidents' webhooks carry
  origins of 0, 1 and 2 ids, each the previous ones plus the last webhook's
  id;
* the third call-back's event, three moves deep, is the end of the loop: it
  is recorded (its alert exists, its origin is the whole chain) and it is
  looped and suppressed — its alert opened no incident;
* the endpoint holds exactly three incident deliveries: every delivery is
  written in its transition's transaction, before the 202, so a fourth
  would already be there;
* a malformed ``Hyper-Origin`` is a 400 naming ``origin``.

Usage:
    uv run hyper-test e2e_hyperpager_loop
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

PORT = TEST_PORTS["hyperpager_loop"]
RECEIVER_PORT = TEST_PORTS["hyperpager_loop_receiver"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
HOPS_MAX = 3
"""The service's default ``origin_hops_max``."""
ORIGIN = "Hyper-Origin"
HOOK = "/automation"

# timing-window: the longest the server's outbound queue may take to claim a
# delivery and make its attempt; each wait ends at the first delivery that
# satisfies it.
DELIVERY_WAIT_SECONDS = 30.0


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def _data(hit: Received) -> JSONObject:
    return obj(parse_json_object(hit.body.decode("utf-8")), "data")


def _incident_hooks(receiver: Receiver) -> list[JSONObject]:
    return [
        _data(h)
        for h in receiver.at(HOOK)
        if field(_data(h), "type", str) == "pager.incident.triggered"
    ]


def _trigger(base: str, key: str, dedup: str, origin: list[str]) -> None:
    headers = {ORIGIN: ",".join(origin)} if origin else {}
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": dedup,
            "payload": {
                "summary": dedup,
                "source": "automation",
                "severity": "critical",
            },
        },
        headers=headers,
    ).expect(202)


def tour(base: str, receiver: Receiver) -> None:
    lead = sign_in(base, "maya")
    endpoint = obj(
        lead.post(
            "/api/webhooks",
            {"url": receiver.url(HOOK), "event_types": ["pager.incident.triggered"]},
            headers=IN_ACME,
        ).expect(201)
    )
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "loop"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )

    _trigger(base, key, "loop-0", [])
    sent: list[list[str]] = [[]]
    # The automation: answer each incident webhook with an event one move
    # deeper. Bounded by the test, never by trust in the bound under test.
    for round_trip in range(1, HOPS_MAX + 1):
        wait_until(
            lambda n=round_trip: len(_incident_hooks(receiver)) >= n,
            DELIVERY_WAIT_SECONDS,
            desc=f"incident webhook {round_trip}",
        )
        hook = _incident_hooks(receiver)[round_trip - 1]
        chain = [str(i) for i in hook["origin"]] + [field(hook, "id", str)]
        sent.append(chain)
        _trigger(base, key, f"loop-{round_trip}", chain)

    hooks = _incident_hooks(receiver)
    origins = [[str(i) for i in h["origin"]] for h in hooks]
    check(
        "the chain grows by one per round trip: the incidents carry 0, 1 and 2 ids",
        origins == sent[:HOPS_MAX],
        repr((origins, sent)),
    )

    alerts = objs(
        lead.get(f"/api/alerts?dedup_key=loop-{HOPS_MAX}", IN_ACME).expect(200),
        "results",
    )
    alert = obj(
        lead.get(f"/api/alerts/{field(alerts[0], 'id', int)}", IN_ACME).expect(200)
    )
    event = objs(alert, "events")[-1]
    check(
        "three moves deep: recorded with its whole chain, looped and suppressed, no incident",
        alert["incident_id"] is None
        and event["looped"] is True
        and event["suppressed"] is True
        and [str(i) for i in event["origin"]] == sent[HOPS_MAX],
        repr((alert["incident_id"], event)),
    )
    deliveries = objs(
        lead.get(
            f"/api/webhooks/{field(endpoint, 'id', int)}/deliveries", IN_ACME
        ).expect(200),
        "results",
    )
    check(
        "the endpoint holds exactly the three incident deliveries — the loop ended",
        len(deliveries) == HOPS_MAX,
        str(len(deliveries)),
    )
    bad = Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "loop-bad",
            "payload": {"summary": "x", "source": "automation", "severity": "info"},
        },
        headers={ORIGIN: "not an id!"},
    )
    check(
        "a malformed Hyper-Origin is a 400 naming origin",
        is_unified(bad, 400) and "origin" in bad.body,
        bad.body[:300],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — an automation loop ends at the hop bound")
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
