#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's incidents end to end, on the native server (plan row B3).

What this proves over the wire:

* a trigger sent to ``/v2/enqueue`` makes an incident of its service, listed
  under ``/api/incidents`` (filterable by service and state) with its urgency
  from the severity;
* the detail names the incident's alert and every transition with its cause
  and actor;
* any member acknowledges and resolves: the move is recorded with the person
  who made it, and a move the state does not allow is the unified 409 —
  nothing written;
* the source acknowledging or resolving its alert moves the incident it
  belongs to;
* snooze: a triggered incident is refused (409), an acknowledged one is held
  (``snoozed_until``); reassign triggers it again for the member and clears
  the snooze, and a resolved one is refused (409);
* an unknown state filter is the unified 400; an incident id past the key
  column's range, and another organization's incident, are the 404 a missing
  one is.

Usage:
    uv run hyper-test e2e_hyperpager_incidents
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
from hyperdjango.testkit.reads import field, nullable, obj, objs  # noqa: E402

PORT = TEST_PORTS["hyperpager_incidents"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
IN_ACME = {"x-org-id": ACME}


def trigger(dedup: str, severity: str) -> dict:
    return {
        "event_action": "trigger",
        "dedup_key": dedup,
        "payload": {
            "summary": f"{dedup} is failing",
            "source": "probe-1",
            "severity": severity,
        },
    }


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


def tour(base: str) -> None:
    lead = login(base, "maya")
    tom = login(base, "tom")
    if lead is None or tom is None:
        return
    me = field(lead.get("/api/me").expect(200), "id", int)
    tom_id = field(tom.get("/api/me").expect(200), "id", int)
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    payments = field(services[0], "id", int)
    made = lead.post(
        f"/api/services/{payments}/keys", {"name": "probe"}, headers=IN_ACME
    )
    key = field(made.expect(201), "key", str)

    def send(body: dict) -> None:
        Session(base).post("/v2/enqueue", {**body, "routing_key": key}).expect(202)

    print("\n── A trigger makes an incident ──")
    send(trigger("checkout", "critical"))
    send(trigger("search", "warning"))
    listed = objs(
        lead.get(f"/api/incidents?service_id={payments}", IN_ACME).expect(200),
        "results",
    )
    check(
        "two triggers of a per-alert service: two incidents, newest first",
        [field(i, "title", str) for i in listed]
        == ["search is failing", "checkout is failing"],
        str(listed),
    )
    search, checkout = (field(i, "id", int) for i in listed)
    check(
        "…urgency from severity: critical high, warning low",
        [field(i, "urgency", str) for i in listed] == ["low", "high"]
        and all(field(i, "state", str) == "triggered" for i in listed),
    )

    print("\n── The detail ──")
    detail = obj(lead.get(f"/api/incidents/{checkout}", IN_ACME).expect(200))
    alerts = objs(detail, "alerts")
    moves = objs(detail, "transitions")
    check(
        "it names its alert and its first transition",
        len(alerts) == 1
        and field(alerts[0], "dedup_key", str) == "checkout"
        and [
            (field(m, "seq", int), field(m, "to", str), field(m, "cause", str))
            for m in moves
        ]
        == [(1, "triggered", "alert_triggered")]
        and field(moves[0], "actor_via", str) == "service",
        str(detail),
    )

    print("\n── A person's moves ──")
    acked = lead.post(f"/api/incidents/{checkout}/acknowledge", {}, headers=IN_ACME)
    body = obj(acked.expect(200))
    check(
        "maya acknowledges: recorded as hers",
        field(body, "state", str) == "acknowledged"
        and field(body, "acknowledged_by", int) == me
        and field(body, "seq", int) == 2,
        str(body),
    )
    again = lead.post(f"/api/incidents/{checkout}/acknowledge", {}, headers=IN_ACME)
    check(
        "acknowledging it again is the unified 409",
        is_unified(again, 409),
        f"{again.status} {again.body[:200]}",
    )
    resolved = tom.post(f"/api/incidents/{checkout}/resolve", {}, headers=IN_ACME)
    body = obj(resolved.expect(200))
    check(
        "tom, a plain member, resolves it: recorded as his",
        field(body, "state", str) == "resolved"
        and field(body, "resolved_by", int) == tom_id,
        str(body),
    )
    late = lead.post(f"/api/incidents/{checkout}/resolve", {}, headers=IN_ACME)
    unchanged = obj(lead.get(f"/api/incidents/{checkout}", IN_ACME).expect(200))
    check(
        "resolving a resolved incident: 409, nothing written",
        is_unified(late, 409)
        and field(unchanged, "seq", int) == 3
        and len(objs(unchanged, "transitions")) == 3,
        str(unchanged),
    )

    print("\n── The source's moves ──")
    send({"event_action": "acknowledge", "dedup_key": "search"})
    acked = obj(lead.get(f"/api/incidents/{search}", IN_ACME).expect(200))
    send({"event_action": "resolve", "dedup_key": "search"})
    done = obj(lead.get(f"/api/incidents/{search}", IN_ACME).expect(200))
    check(
        "the source acknowledging its alert acknowledges the incident",
        field(acked, "state", str) == "acknowledged",
        str(acked),
    )
    check(
        "…and resolving it resolves the incident",
        field(done, "state", str) == "resolved"
        and [field(m, "cause", str) for m in objs(done, "transitions")]
        == ["alert_triggered", "alert_acknowledged", "alerts_resolved"],
        str(done),
    )
    open_now = objs(
        lead.get("/api/incidents?state=triggered", IN_ACME).expect(200), "results"
    )
    check(
        "the state filter: nothing is still triggered",
        open_now == [],
        str(open_now),
    )

    print("\n── Snooze and reassign ──")
    send(trigger("billing", "error"))
    billing = field(
        objs(
            lead.get("/api/incidents?state=triggered", IN_ACME).expect(200), "results"
        )[0],
        "id",
        int,
    )
    early = lead.post(
        f"/api/incidents/{billing}/snooze", {"minutes": 30}, headers=IN_ACME
    )
    check(
        "a triggered incident is not snoozed: 409",
        is_unified(early, 409),
        early.body[:200],
    )
    lead.post(f"/api/incidents/{billing}/acknowledge", {}, headers=IN_ACME).expect(200)
    snoozed = obj(
        lead.post(
            f"/api/incidents/{billing}/snooze", {"minutes": 30}, headers=IN_ACME
        ).expect(200)
    )
    check(
        "an acknowledged one is snoozed: snoozed_until set",
        field(snoozed, "state", str) == "acknowledged"
        and nullable(snoozed, "snoozed_until", str) is not None,
        str(snoozed),
    )
    handed = obj(
        lead.post(
            f"/api/incidents/{billing}/reassign", {"user_id": tom_id}, headers=IN_ACME
        ).expect(200)
    )
    check(
        "reassigned to tom: triggered again, the snooze gone",
        field(handed, "state", str) == "triggered"
        and nullable(handed, "snoozed_until", str) is None,
        str(handed),
    )
    closed = lead.post(
        f"/api/incidents/{checkout}/reassign", {"user_id": tom_id}, headers=IN_ACME
    )
    check("a resolved incident is not reassigned: 409", is_unified(closed, 409))

    print("\n── Refusals ──")
    bad = lead.get("/api/incidents?state=sleeping", IN_ACME)
    check(
        "an unknown state: unified 400",
        is_unified(bad, 400),
        f"{bad.status} {bad.body[:200]}",
    )
    huge = lead.get(f"/api/incidents/{2**40}", IN_ACME)
    check(
        "an id past the key column's range: 404",
        is_unified(huge, 404),
        f"{huge.status} {huge.body[:200]}",
    )
    stranger = Session(base)
    stranger.get("/register")
    joined = stranger.post(
        "/register",
        {"username": "ivo_incidents", "password": "hyperpager-e2e-incidents-x"},
    )
    check("a stranger registers", joined.status == 201, joined.body[:200])
    foreign = stranger.get(f"/api/incidents/{search}")
    moved = stranger.post(f"/api/incidents/{search}/acknowledge", {})
    check(
        "another organization's incident: 404 to read and to move",
        is_unified(foreign, 404) and is_unified(moved, 404),
        f"{foreign.status} {moved.status}",
    )
    paths = obj(Session(base).get("/openapi.json").expect(200), "paths")
    check(
        "the OpenAPI document names the incident routes",
        "/api/incidents" in paths
        and "/api/incidents/{incident_id}/acknowledge" in paths,
        str(sorted(p for p in paths if "incident" in p)),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — incidents")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
