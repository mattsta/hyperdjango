#!/usr/bin/env python3
# hyper-test: e2e
"""The plan's entitlements are checked where they are used (``entitlements``).

Against the running service, Acme on the ``team`` plan (the seed's) and a
stranger who registered — their own organization on ``free``, its owner:

* every gated route is refused to the free organization with the platform's
  403 naming its plan and the feature it lacks — the analytics API and page
  (``analytics``), and every route that changes what fires on an incident's
  moves: registering, rotating, switching and filtering a webhook endpoint,
  redelivering, registering, changing and rotating a runbook action,
  registering and changing a chat channel (``automation``);
* nothing was written: its webhook list is still empty, and Acme's endpoint,
  action and channel the stranger named are as they were;
* what ``automation`` does not cover still answers: the lists, a removal (the
  404 a missing one is) and a re-arm of a dead call;
* Acme, on the plan that has both, is served each of them.

Usage:
    uv run hyper-test e2e_hyperpager_entitlements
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
from hyperdjango.testkit.e2e import E2EResponse  # noqa: E402
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from hyperdjango.testkit.webhook_receiver import LOOPBACK_NETWORK  # noqa: E402
from hyperdjango.types import JSONObject  # noqa: E402

PORT = TEST_PORTS["hyperpager_entitlements"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
# Never called: nothing here moves an incident. On loopback, which the
# deployment's development target settings below admit.
TARGET = "http://127.0.0.1:9"


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    service = field(
        objs(lead.get("/api/services", IN_ACME).expect(200), "results")[0], "id", int
    )

    print("\n── Acme, on the team plan, is served ──")
    served = {
        "GET /api/analytics/incidents": lead.get("/api/analytics/incidents", IN_ACME),
        "GET /api/analytics/load": lead.get("/api/analytics/load", IN_ACME),
        "GET /analytics": lead.get("/analytics", IN_ACME),
    }
    endpoint = obj(
        lead.post("/api/webhooks", {"url": f"{TARGET}/hook"}, headers=IN_ACME).expect(
            201
        )
    )
    hook = field(endpoint, "id", int)
    served["POST /api/webhooks/{id}/rotate"] = lead.post(
        f"/api/webhooks/{hook}/rotate", headers=IN_ACME
    )
    served["PUT /api/webhooks/{id}/active"] = lead.put(
        f"/api/webhooks/{hook}/active", {"active": False}, headers=IN_ACME
    )
    served["PUT /api/webhooks/{id}/filters"] = lead.put(
        f"/api/webhooks/{hook}/filters", {"urgencies": ["high"]}, headers=IN_ACME
    )
    action = field(
        obj(
            lead.post(
                f"/api/services/{service}/runbooks",
                {
                    "name": "restart",
                    "url": f"{TARGET}/runbook",
                    "event_types": ["pager.incident.triggered"],
                },
                headers=IN_ACME,
            ).expect(201)
        ),
        "id",
        int,
    )
    served["PUT /api/runbooks/{id}"] = lead.put(
        f"/api/runbooks/{action}", {"enabled": False}, headers=IN_ACME
    )
    served["POST /api/runbooks/{id}/rotate"] = lead.post(
        f"/api/runbooks/{action}/rotate", headers=IN_ACME
    )
    channel = field(
        obj(
            lead.post(
                f"/api/services/{service}/chat-channels",
                {
                    "name": "ops",
                    "kind": "slack",
                    "url": f"{TARGET}/slack/T1/B1/s3cret",
                    "event_types": ["pager.incident.triggered"],
                },
                headers=IN_ACME,
            ).expect(201)
        ),
        "id",
        int,
    )
    served["PUT /api/chat-channels/{id}"] = lead.put(
        f"/api/chat-channels/{channel}", {"enabled": False}, headers=IN_ACME
    )
    refused_acme = {k: r.status for k, r in served.items() if r.status != 200}
    check(
        "Acme registers an endpoint, an action and a channel (201), and every "
        "other gated route answers it",
        refused_acme == {},
        repr(refused_acme),
    )

    print("\n── A stranger's free organization ──")
    stranger = Session(base)
    stranger.get("/register")
    joined = stranger.post(
        "/register", {"username": "zed", "password": "plans-of-strangers-11"}
    )
    check("a stranger registers", joined.status == 201, joined.body[:200])
    plan = field(obj(stranger.get("/api/me").expect(200)), "plan", str)
    gated: tuple[tuple[str, str, str, JSONObject | None], ...] = (
        ("analytics", "GET", "/api/analytics/incidents", None),
        ("analytics", "GET", "/api/analytics/load", None),
        ("analytics", "GET", "/analytics", None),
        ("automation", "POST", "/api/webhooks", {"url": f"{TARGET}/zed"}),
        ("automation", "POST", f"/api/webhooks/{hook}/rotate", None),
        ("automation", "PUT", f"/api/webhooks/{hook}/active", {"active": True}),
        ("automation", "PUT", f"/api/webhooks/{hook}/filters", {"urgencies": []}),
        ("automation", "POST", "/api/webhooks/deliveries/1/redeliver", None),
        (
            "automation",
            "POST",
            f"/api/services/{service}/runbooks",
            {
                "name": "zed",
                "url": f"{TARGET}/zed",
                "event_types": ["pager.incident.triggered"],
            },
        ),
        ("automation", "PUT", f"/api/runbooks/{action}", {"enabled": True}),
        ("automation", "POST", f"/api/runbooks/{action}/rotate", None),
        (
            "automation",
            "POST",
            f"/api/services/{service}/chat-channels",
            {
                "name": "zed",
                "kind": "slack",
                "url": f"{TARGET}/slack/T9/B9/zed",
                "event_types": ["pager.incident.triggered"],
            },
        ),
        ("automation", "PUT", f"/api/chat-channels/{channel}", {"enabled": True}),
    )

    def call(method: str, path: str, body: JSONObject | None) -> E2EResponse:
        if method == "GET":
            return stranger.get(path)
        if method == "PUT":
            return stranger.put(path, body or {})
        return stranger.post(path, body or {})

    admitted = []
    for feature, method, path, body in gated:
        answer = call(method, path, body)
        named = f"The {plan!r} plan does not include {feature!r}"
        if not (answer.status == 403 and named in answer.body):
            admitted.append(f"{method} {path} → {answer.status} {answer.body[:120]}")
    check(
        f"on the {plan!r} plan every one of the {len(gated)} gated routes is the "
        "platform's 403 naming the plan and the feature",
        plan == "free" and admitted == [],
        "\n".join(admitted),
    )
    endpoints = objs(stranger.get("/api/webhooks").expect(200), "endpoints")
    acme_hook = next(
        e
        for e in objs(lead.get("/api/webhooks", IN_ACME).expect(200), "endpoints")
        if field(e, "id", int) == hook
    )
    acme_action = next(
        a
        for a in objs(
            lead.get(f"/api/services/{service}/runbooks", IN_ACME).expect(200),
            "results",
        )
        if field(a, "id", int) == action
    )
    acme_channels = objs(
        lead.get(f"/api/services/{service}/chat-channels", IN_ACME).expect(200),
        "results",
    )
    check(
        "nothing was written: the stranger has no endpoint, and Acme's endpoint, "
        "action and channel are as Acme left them (off, one of each)",
        endpoints == []
        and acme_hook["active"] is False
        and acme_action["enabled"] is False
        and [field(c, "id", int) for c in acme_channels] == [channel]
        and acme_channels[0]["enabled"] is False,
        repr((endpoints, acme_hook, acme_action, acme_channels)),
    )
    check(
        "what automation does not cover still answers: a removal reaches the "
        "lookup (the 404 a missing one is), and so does a re-arm",
        is_unified(stranger.delete(f"/api/webhooks/{hook}"), 404)
        and is_unified(stranger.delete(f"/api/runbooks/{action}"), 404)
        and is_unified(stranger.delete(f"/api/chat-channels/{channel}"), 404)
        and is_unified(stranger.post("/api/calls/1/retry", {}), 404),
    )

    print("\n── Acme removes what it registered ──")
    check(
        "removal answers Acme too",
        lead.delete(f"/api/webhooks/{hook}", IN_ACME).status == 200
        and lead.delete(f"/api/runbooks/{action}", IN_ACME).status == 200
        and lead.delete(f"/api/chat-channels/{channel}", IN_ACME).status == 200,
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — plan entitlements")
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
        # Development target settings: the targets named are on loopback.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
        "HYPER_PAGER_RUNBOOK_ALLOW_HTTP": "1",
        "HYPER_PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
        "HYPER_PAGER_CHAT_ALLOW_HTTP": "1",
        "HYPER_PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
    }
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
