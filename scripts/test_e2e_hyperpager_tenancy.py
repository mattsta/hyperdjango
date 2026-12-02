#!/usr/bin/env python3
# hyper-test: e2e
"""Tenancy matrix: every HyperPager surface against every kind of caller
(plan row B12, I11 — no event, schedule or incident of one organization is
visible or actionable by another).

Acme's resources — a service and its integration key, an alert, an incident,
a schedule, an escalation policy, the service's routing rules — are each reached through every route that
names them, by:

* a stranger acting in their own personal organization: every route that
  names an Acme resource is the 404 a missing one is, and every list is
  empty of Acme's rows;
* the same stranger claiming Acme (``x-org-id: acme``, not a member): 403;
* nobody (no session, no key): 401;
* an Acme organization key presented with the stranger's ``x-org-id``: it
  acts in Acme, its own organization, whatever the header says;
* an Acme key holding only the read scopes: every read answers, every write
  is 403 and nothing moves;
* an Acme key holding every scope, on the browser pages, the dashboard's
  stream and bulk verbs, a service's test event and a person's own
  ``/api/me/*`` settings: 403 everywhere and nothing moves (those are a
  signed-in person's);

and the stranger's own schedule and policy are the 404 a missing one is to
Acme's lead.

Usage:
    uv run hyper-test e2e_hyperpager_tenancy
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
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402

PORT = TEST_PORTS["hyperpager_tenancy"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
STRANGER = "zed"
IN_ACME = {"x-org-id": ACME}
READ_SCOPES = ",".join(
    (
        "pager.services.read",
        "pager.integrations.read",
        "pager.alerts.read",
        "pager.incidents.read",
        "pager.schedules.read",
        "pager.policies.read",
        "pager.rules.read",
    )
)


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def login(base: str, username: str) -> Session | None:
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": SEED_PASSWORD})
    if not check(f"{username} signs in", resp.status == 200, resp.body[:200]):
        return None
    return client


def call(client: Session, method: str, path: str, body: dict | None, headers: dict):
    if method == "GET":
        return client.get(path, headers)
    if method == "POST":
        return client.post(path, body or {}, headers=headers)
    if method == "PUT":
        return client.put(path, body or {}, headers=headers)
    return client.delete(path, headers)


def tour(base: str) -> None:
    lead = login(base, "maya")
    if lead is None:
        return
    maya_id = field(lead.get("/api/me", IN_ACME).expect(200), "id", int)
    service = field(
        objs(lead.get("/api/services", IN_ACME).expect(200), "results")[0], "id", int
    )
    made = obj(
        lead.post(
            f"/api/services/{service}/keys", {"name": "matrix"}, headers=IN_ACME
        ).expect(201)
    )
    integration_key, key_id = field(made, "key", str), field(made, "id", int)
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": integration_key,
            "event_action": "trigger",
            "dedup_key": "matrix",
            "payload": {"summary": "matrix", "source": "probe", "severity": "error"},
        },
    ).expect(202)
    incident = field(
        objs(lead.get("/api/incidents", IN_ACME).expect(200), "results")[0], "id", int
    )
    alert = field(
        objs(lead.get("/api/alerts", IN_ACME).expect(200), "results")[0], "id", int
    )
    schedule = field(
        objs(lead.get("/api/schedules", IN_ACME).expect(200), "results")[0], "id", int
    )
    policy = field(
        objs(lead.get("/api/escalation-policies", IN_ACME).expect(200), "results")[0],
        "id",
        int,
    )
    policy_body = obj(
        lead.get(f"/api/escalation-policies/{policy}", IN_ACME).expect(200)
    )
    put_policy = {
        "name": field(policy_body, "name", str),
        "levels": objs(policy_body, "levels"),
        "fallback": objs(policy_body, "fallback"),
    }

    # (method, path, body, writes) for every route that names an Acme resource.
    named: tuple[tuple[str, str, dict | None, bool], ...] = (
        ("GET", f"/api/services/{service}/keys", None, False),
        ("POST", f"/api/services/{service}/keys", {"name": "x"}, True),
        (
            "POST",
            f"/api/services/{service}/keys/{key_id}/rotate",
            {"overlap_seconds": 60},
            True,
        ),
        ("DELETE", f"/api/services/{service}/keys/{key_id}", None, True),
        (
            "PUT",
            f"/api/services/{service}/escalation-policy",
            {"policy_id": policy},
            True,
        ),
        ("GET", f"/api/alerts/{alert}", None, False),
        ("GET", f"/api/incidents/{incident}", None, False),
        ("GET", f"/api/incidents/{incident}/explain", None, False),
        ("POST", f"/api/incidents/{incident}/acknowledge", None, True),
        ("POST", f"/api/incidents/{incident}/snooze", {"minutes": 5}, True),
        ("POST", f"/api/incidents/{incident}/reassign", {"user_id": maya_id}, True),
        ("POST", f"/api/incidents/{incident}/resolve", None, True),
        ("GET", f"/api/schedules/{schedule}", None, False),
        ("GET", f"/api/schedules/{schedule}/oncall", None, False),
        ("GET", f"/api/schedules/{schedule}/coverage", None, False),
        ("GET", f"/api/schedules/{schedule}/materialize", None, False),
        ("GET", f"/api/schedules/{schedule}/overrides", None, False),
        ("POST", f"/api/schedules/{schedule}/publish", {"coverage_days": 0}, True),
        ("DELETE", f"/api/schedules/{schedule}/layers/0", None, True),
        ("GET", f"/api/escalation-policies/{policy}", None, False),
        ("GET", f"/api/escalation-policies/{policy}/reachability", None, False),
        ("PUT", f"/api/escalation-policies/{policy}", put_policy, True),
        ("DELETE", f"/api/escalation-policies/{policy}", None, True),
        ("GET", f"/api/oncall?service_id={service}", None, False),
        ("GET", f"/api/rules/service/{service}", None, False),
        ("POST", f"/api/rules/service/{service}/check", {"text": ""}, False),
        ("GET", f"/api/rules/service/{service}/versions", None, False),
        (
            "POST",
            f"/api/rules/service/{service}/simulate",
            {
                "stage": "event",
                "facts": {},
                "text": "on event:\n  when always then suppress\n",
                "service_id": service,
            },
            False,
        ),
        (
            "POST",
            f"/api/rules/service/{service}/backtest",
            {"text": "on event:\n  when always then suppress\n"},
            False,
        ),
        ("PUT", f"/api/rules/service/{service}/draft", {"text": ""}, True),
        (
            "POST",
            f"/api/rules/service/{service}/publish",
            {"base_version": 0, "draft": "0" * 64},
            True,
        ),
    )
    lists = (
        "/api/services",
        "/api/alerts",
        "/api/incidents",
        "/api/schedules",
        "/api/escalation-policies",
    )

    print("\n── A stranger in their own organization ──")
    stranger = Session(base)
    stranger.get("/register")
    joined = stranger.post(
        "/register", {"username": STRANGER, "password": "matrix-of-tenants-proof-17"}
    )
    check("a stranger registers", joined.status == 201, joined.body[:200])
    leaked = [
        f"{m} {p} → {r.status}"
        for m, p, b, _w in named
        if not is_unified(r := call(stranger, m, p, b, {}), 404)
    ]
    check(
        f"all {len(named)} routes naming an Acme resource are 404",
        leaked == [],
        "\n".join(leaked),
    )
    seen = [p for p in lists if objs(stranger.get(p).expect(200), "results")]
    check("every list is empty of Acme's rows", seen == [], str(seen))

    print("\n── The stranger claiming Acme, and nobody ──")
    claimed = [
        f"{m} {p} → {r.status}"
        for m, p, b, _w in named
        if not is_unified(r := call(stranger, m, p, b, IN_ACME), 403)
    ]
    check(
        "claiming Acme without membership: every route 403",
        claimed == [],
        "\n".join(claimed),
    )
    anonymous = Session(base)
    nobody = [
        f"{m} {p} → {r.status}"
        for m, p, b, _w in named
        if not is_unified(r := call(anonymous, m, p, b, {}), 401)
    ]
    check("nobody: every route 401", nobody == [], "\n".join(nobody))

    print("\n── Acme's keys ──")
    full = field(
        lead.post(f"/api/orgs/{ACME}/keys", {"name": "all", "scopes": "*"}).expect(201),
        "key",
        str,
    )
    machine = Session(base)
    moved = machine.get(
        f"/api/incidents/{incident}",
        {"authorization": f"Bearer {full}", "x-org-id": STRANGER},
    )
    check(
        "an Acme key with the stranger's x-org-id still acts in Acme",
        moved.status == 200 and field(obj(moved.expect(200)), "id", int) == incident,
        f"{moved.status} {moved.body[:200]}",
    )
    reader = field(
        lead.post(
            f"/api/orgs/{ACME}/keys", {"name": "reader", "scopes": READ_SCOPES}
        ).expect(201),
        "key",
        str,
    )
    bearer = {"authorization": f"Bearer {reader}"}
    reads = [
        f"{m} {p} → {r.status}"
        for m, p, b, w in named
        if not w and (r := call(Session(base), m, p, b, bearer)).status != 200
    ]
    writes = [
        f"{m} {p} → {r.status}"
        for m, p, b, w in named
        if w and not is_unified(r := call(Session(base), m, p, b, bearer), 403)
    ]
    check("a read-scoped key: every read answers", reads == [], "\n".join(reads))
    check("…and every write is 403", writes == [], "\n".join(writes))
    still = obj(lead.get(f"/api/incidents/{incident}", IN_ACME).expect(200))
    keys_left = objs(
        lead.get(f"/api/services/{service}/keys", IN_ACME).expect(200), "results"
    )
    check(
        "…and nothing moved: the incident still triggered, the key still there",
        field(still, "state", str) == "triggered"
        and key_id in [field(k, "id", int) for k in keys_left],
        str(still),
    )

    print("\n── A key on the browser pages and a person's own settings ──")
    # Pages, the dashboard's stream and bulk verbs, the service test event
    # and /api/me/* are a signed-in person's: even a key holding every scope
    # is refused there (no scope stands in for "act as my creator's browser"
    # or "rewrite how my creator is paged").
    full_bearer = {"authorization": f"Bearer {full}"}
    personal: tuple[tuple[str, str, dict | None], ...] = (
        ("GET", "/", None),
        ("GET", "/incidents", None),
        ("GET", "/incidents/rows", None),
        ("GET", "/incidents/events", None),
        ("POST", "/incidents/bulk", {"action": "resolve", "incident_ids": [incident]}),
        ("GET", f"/incidents/{incident}", None),
        ("GET", f"/incidents/{incident}/postmortem", None),
        ("GET", "/oncall", None),
        ("GET", "/schedules", None),
        ("GET", "/policies", None),
        ("GET", "/analytics", None),
        ("GET", "/services", None),
        ("POST", f"/services/{service}/test", {}),
        ("GET", "/api/me/contacts", None),
        ("POST", "/api/me/contacts", {"channel": "email", "address": "k@x.test"}),
        ("GET", "/api/me/page-rules", None),
        ("GET", "/api/me/quiet-hours", None),
        ("GET", "/api/me/rules", None),
        ("PUT", "/api/me/rules/draft", {"text": ""}),
    )
    admitted = [
        f"{m} {p} → {r.status}"
        for m, p, b in personal
        if not is_unified(r := call(Session(base), m, p, b, full_bearer), 403)
    ]
    after = obj(lead.get(f"/api/incidents/{incident}", IN_ACME).expect(200))
    check(
        "a key holding every scope: every page, stream, bulk verb, test event "
        "and /api/me route is 403, and the incident did not move",
        admitted == [] and field(after, "state", str) == "triggered",
        "\n".join(admitted) + f" state={field(after, 'state', str)}",
    )

    print("\n── The stranger's own, from Acme ──")
    own_schedule = field(
        stranger.post("/api/schedules", {"name": "Zed's", "zone": "UTC"}).expect(201),
        "id",
        int,
    )
    zed_id = field(stranger.get("/api/me").expect(200), "id", int)
    own_policy = field(
        stranger.post(
            "/api/escalation-policies",
            {
                "name": "Zed's",
                "levels": [
                    {"timeout_minutes": 5, "targets": [{"kind": "user", "id": zed_id}]}
                ],
                "fallback": [{"kind": "user", "id": zed_id}],
            },
        ).expect(201),
        "id",
        int,
    )
    check(
        "the stranger's schedule and policy are 404 to Acme's lead",
        is_unified(lead.get(f"/api/schedules/{own_schedule}", IN_ACME), 404)
        and is_unified(
            lead.get(f"/api/escalation-policies/{own_policy}", IN_ACME), 404
        ),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — tenancy matrix")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
