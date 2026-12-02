#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's escalation policies end to end, on the native server (row B4).

What this proves over the wire:

* the seeded policy is listed, reads back with its levels and fallback,
  reaches somebody at every instant of the next 14 days, and is the one both
  seeded services page; ``GET /api/oncall?service_id=`` names who level 1
  pages now (the schedule's on-call person);
* a definition is refused when it cannot be paged as stated (no fallback,
  a duplicate target — 400), names an account that is not a member (400),
  or reaches nobody (an empty draft schedule — 409 with
  ``errors.unreachable`` naming the level and the range); a second policy of
  one name is 409;
* PUT replaces the definition and raises the version; a policy a service
  pages for cannot be deleted (409) until the service is given another;
* reachability reads membership live: once a member is suspended, a level
  that only she reached reaches nobody, the seeded schedule's level has
  gaps where she is on call, and ``/api/oncall`` never names her;
* a plain member cannot write a policy (403); another organization's policy
  is the 404 a missing one is.

Usage:
    uv run hyper-test e2e_hyperpager_escalation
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
from hyperdjango.testkit.reads import field, obj, objs, strs  # noqa: E402

PORT = TEST_PORTS["hyperpager_escalation"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
IN_ACME = {"x-org-id": ACME}


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def login(base: str, username: str, password: str = SEED_PASSWORD) -> Session | None:
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": password})
    if not check(f"{username} signs in", resp.status == 200, resp.body[:200]):
        return None
    return client


def policy(name: str, levels: list[list[dict]], fallback: list[dict]) -> dict:
    return {
        "name": name,
        "levels": [{"timeout_minutes": 10, "targets": t} for t in levels],
        "fallback": fallback,
    }


def user(user_id: int) -> dict:
    return {"kind": "user", "id": user_id}


def tour(base: str) -> None:
    lead = login(base, "maya")
    tom = login(base, "tom")
    ines = login(base, "ines")
    if lead is None or tom is None or ines is None:
        return
    maya_id = field(lead.get("/api/me").expect(200), "id", int)
    ines_id = field(ines.get("/api/me").expect(200), "id", int)

    print("\n── The seeded policy ──")
    listed = objs(lead.get("/api/escalation-policies", IN_ACME).expect(200), "results")
    check("one policy is seeded", len(listed) == 1, str(listed))
    seeded = field(listed[0], "id", int)
    detail = obj(lead.get(f"/api/escalation-policies/{seeded}", IN_ACME).expect(200))
    levels = objs(detail, "levels")
    check(
        "it reads back: schedule, then team, then the lead as fallback",
        [field(objs(level, "targets")[0], "kind", str) for level in levels]
        == ["schedule", "team"]
        and objs(detail, "fallback") == [user(maya_id)]
        and field(detail, "repeat_count", int) == 1,
        str(detail),
    )
    reach = obj(
        lead.get(f"/api/escalation-policies/{seeded}/reachability", IN_ACME).expect(200)
    )
    check(
        "it reaches somebody at every instant of the next 14 days",
        field(reach, "reachable", bool),
        str(reach),
    )
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    payments = field(services[0], "id", int)
    now = obj(lead.get(f"/api/oncall?service_id={payments}", IN_ACME).expect(200))
    paged = objs(now, "paged")
    check(
        "/api/oncall: the service's policy, level 1 paging the schedule's on-call person",
        field(now, "policy_id", int) == seeded
        and len(paged) == 1
        and field(paged[0], "via", str) == "schedule",
        str(now),
    )

    print("\n── Refusals ──")
    no_fallback = lead.post(
        "/api/escalation-policies",
        {"name": "x", "levels": [{"timeout_minutes": 5, "targets": [user(maya_id)]}]},
        headers=IN_ACME,
    )
    twice = lead.post(
        "/api/escalation-policies",
        policy("x", [[user(maya_id), user(maya_id)]], [user(maya_id)]),
        headers=IN_ACME,
    )
    stranger_target = lead.post(
        "/api/escalation-policies",
        policy("x", [[user(10**6)]], [user(maya_id)]),
        headers=IN_ACME,
    )
    check(
        "no fallback, a target twice, a non-member: each the unified 400",
        is_unified(no_fallback, 400)
        and is_unified(twice, 400)
        and is_unified(stranger_target, 400),
        f"{no_fallback.status} {twice.status} {stranger_target.status}",
    )
    draft = field(
        lead.post(
            "/api/schedules",
            {"name": "Empty draft", "zone": "UTC"},
            headers=IN_ACME,
        ).expect(201),
        "id",
        int,
    )
    unreachable = lead.post(
        "/api/escalation-policies",
        policy("Draft only", [[{"kind": "schedule", "id": draft}]], [user(maya_id)]),
        headers=IN_ACME,
    )
    check(
        "a level of an empty schedule reaches nobody: 409 naming level 1",
        is_unified(unreachable, 409)
        and strs(unreachable.object(), "errors.unreachable")[:1] == ["1"],
        f"{unreachable.status} {unreachable.body[:300]}",
    )
    again = lead.post(
        "/api/escalation-policies",
        policy("Operations default", [[user(maya_id)]], [user(maya_id)]),
        headers=IN_ACME,
    )
    check("a second policy of one name: 409", is_unified(again, 409), again.body[:200])

    print("\n── Replace, assign, delete ──")
    made = obj(
        lead.post(
            "/api/escalation-policies",
            policy("Ines first", [[user(ines_id)]], [user(maya_id)]),
            headers=IN_ACME,
        ).expect(201)
    )
    mine = field(made, "id", int)
    replaced = obj(
        lead.put(
            f"/api/escalation-policies/{mine}",
            policy("Ines first", [[user(ines_id)], [user(maya_id)]], [user(maya_id)]),
            headers=IN_ACME,
        ).expect(200)
    )
    check(
        "PUT replaces the definition and raises the version",
        field(replaced, "version", int) == 2 and len(objs(replaced, "levels")) == 2,
        str(replaced),
    )
    lead.put(
        f"/api/services/{payments}/escalation-policy",
        {"policy_id": mine},
        headers=IN_ACME,
    ).expect(200)
    in_use = lead.delete(f"/api/escalation-policies/{seeded}", IN_ACME)
    check(
        "the seeded policy still pages for the other service: 409",
        is_unified(in_use, 409),
        in_use.body[:200],
    )
    paged_now = objs(
        obj(lead.get(f"/api/oncall?service_id={payments}", IN_ACME).expect(200)),
        "paged",
    )
    check(
        "/api/oncall follows the service's new policy",
        [(field(p, "user_id", int), field(p, "via", str)) for p in paged_now]
        == [(ines_id, "user")],
        str(paged_now),
    )

    print("\n── Membership is read live ──")
    lead.post(f"/api/orgs/{ACME}/members/{ines_id}/suspend", {}).expect(200)
    reach = obj(
        lead.get(f"/api/escalation-policies/{mine}/reachability", IN_ACME).expect(200)
    )
    first = objs(reach, "levels")[0]
    check(
        "a level that only a suspended member reached reaches nobody, throughout",
        not field(reach, "reachable", bool)
        and field(first, "position", int) == 1
        and len(objs(first, "unreachable")) == 1,
        str(reach),
    )
    seeded_reach = obj(
        lead.get(
            f"/api/escalation-policies/{seeded}/reachability?days=21", IN_ACME
        ).expect(200)
    )
    check(
        "the seeded schedule's level has gaps where she is on call",
        not field(seeded_reach, "reachable", bool)
        and len(objs(objs(seeded_reach, "levels")[0], "unreachable")) >= 1,
        str(seeded_reach),
    )
    check(
        "/api/oncall never names a suspended member",
        objs(
            obj(lead.get(f"/api/oncall?service_id={payments}", IN_ACME).expect(200)),
            "paged",
        )
        == [],
    )
    lead.post(f"/api/orgs/{ACME}/members/{ines_id}/unsuspend", {}).expect(200)
    lead.put(
        f"/api/services/{payments}/escalation-policy",
        {"policy_id": seeded},
        headers=IN_ACME,
    ).expect(200)
    gone = lead.delete(f"/api/escalation-policies/{mine}", IN_ACME)
    check("a policy no service uses is deleted", gone.status == 200, gone.body[:200])

    print("\n── Who may ──")
    denied = tom.post(
        "/api/escalation-policies",
        policy("Tom's", [[user(maya_id)]], [user(maya_id)]),
        headers=IN_ACME,
    )
    check("a plain member cannot write a policy: 403", is_unified(denied, 403))
    stranger = Session(base)
    stranger.get("/register")
    joined = stranger.post(
        "/register",
        {"username": "ivo_escalation", "password": "hyperpager-e2e-escalation-x"},
    )
    check("a stranger registers", joined.status == 201, joined.body[:200])
    foreign = stranger.get(f"/api/escalation-policies/{seeded}")
    check(
        "another organization's policy: 404",
        is_unified(foreign, 404),
        f"{foreign.status} {foreign.body[:200]}",
    )
    print("\n── The policy pages (row D6) ──")
    listing = lead.get("/policies", IN_ACME)
    editor = lead.get(f"/policies/{seeded}", IN_ACME)
    blank = lead.get("/policies/new", IN_ACME)
    shown = {
        "listed": listing.status == 200
        and f'href="/policies/{seeded}"' in listing.body,
        "editor": editor.status == 200 and 'id="policy-form"' in editor.body,
        "reach heading": "Reach over the next 14 days" in editor.body,
        "level 1 reach": "Level 1</strong>:" in editor.body
        and "reaches nobody" not in editor.body,
        "fallback reach": "Fallback</strong>:" in editor.body,
        "target choices": "Schedule: " in editor.body,
        "script": "/static/policy.js" in editor.body,
        "new is empty": blank.status == 200 and "Reach over" not in blank.body,
    }
    check(
        "/policies lists the policies; /policies/{id} is the editor with each "
        "level's reach (the engine's: every level reaches somebody here) and the "
        "definition the form is filled from; /policies/new is the empty editor",
        all(shown.values()),
        repr({k: v for k, v in shown.items() if not v}),
    )
    missing_policy = lead.get("/policies/999999999", IN_ACME)
    their_policy = stranger.get(f"/policies/{seeded}")
    check(
        "a policy that does not exist, and another organization's, are the 404",
        is_unified(missing_policy, 404) and is_unified(their_policy, 404),
        f"{missing_policy.status} {their_policy.status}",
    )
    paths = obj(Session(base).get("/openapi.json").expect(200), "paths")
    check(
        "the OpenAPI document names the policy routes",
        "/api/escalation-policies" in paths and "/api/oncall" in paths,
        str(sorted(p for p in paths if "escalation" in p or "oncall" in p)),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — escalation policies")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
