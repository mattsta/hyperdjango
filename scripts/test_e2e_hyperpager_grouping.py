#!/usr/bin/env python3
# hyper-test: e2e
"""Alert grouping over the wire (plan row C12).

Against the running service, as Acme's lead, a member and a monitoring
source:

* a service's grouping reads as its setting; a member who is not an admin
  cannot change it (403); content grouping with no field is a 400, a field
  that is not one a 400;
* the lead sets content grouping on ``event.component`` for 10 minutes; two
  events of one component (two dedup keys) are one incident, another
  component's its own;
* the preview of a per-alert candidate over the service's alerts is one
  incident per alert and no reduction, and the setting in force agrees with
  what happened exactly;
* a responder merges the other component's incident into the first (it
  resolves) and splits its alert back out (an incident of its own, row
  C20); the corpus export is a JSON line per alert, its truth the incident
  it is in now, the moved one ``corrected``;
* a stranger's organization reaches none of it (404 — before its body is
  judged: an invalid setting from it is a 404 too, not a 400).

The modes at their edges and the replay's parity with the intake are
proven in-process (scripts/test_hyperpager_grouping.py,
scripts/test_hyperpager_grouping_intake.py).

Usage:
    uv run hyper-test e2e_hyperpager_grouping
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
from hyperdjango.testkit.reads import (  # noqa: E402
    field,
    obj,
    objs,
    parse_json_object,
)

PORT = TEST_PORTS["hyperpager_grouping"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
CONTENT = {"mode": "content", "window_seconds": 600, "fields": ["event.component"]}


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    path = f"/api/services/{service_id}/grouping"
    before = obj(lead.get(path, IN_ACME).expect(200))
    check(
        "a service's grouping reads as its setting",
        before["mode"] in ("per_alert", "window", "content", "similar")
        and isinstance(before["fields"], list),
        repr(before),
    )
    check(
        "a member cannot change it; content with no field, or a field that is "
        "not one, is a 400",
        is_unified(member.put(path, CONTENT, headers=IN_ACME), 403)
        and is_unified(lead.put(path, {**CONTENT, "fields": []}, headers=IN_ACME), 400)
        and is_unified(
            lead.put(path, {**CONTENT, "fields": ["service.name"]}, headers=IN_ACME),
            400,
        ),
    )
    saved = obj(lead.put(path, CONTENT, headers=IN_ACME).expect(200))
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "grp"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    source = Session(base)
    for dedup, component in (("g-1", "db-1"), ("g-2", "db-1"), ("g-3", "api-1")):
        source.post(
            "/v2/enqueue",
            {
                "routing_key": key,
                "event_action": "trigger",
                "dedup_key": dedup,
                "payload": {
                    "summary": f"{component} trouble",
                    "source": "probe",
                    "severity": "error",
                    "component": component,
                },
            },
        ).expect(202)

    def incident(dedup: str) -> int | None:
        return objs(
            lead.get(f"/api/alerts?dedup_key={dedup}", IN_ACME).expect(200), "results"
        )[0]["incident_id"]

    one, two, three = incident("g-1"), incident("g-2"), incident("g-3")
    check(
        "content on the component: its two alerts one incident, another "
        "component's its own",
        saved == {**CONTENT, "similarity_percent": 60}
        and one is not None
        and one == two
        and three not in (None, one),
        repr((saved, one, two, three)),
    )
    preview = obj(
        lead.post(
            f"{path}/preview", {"mode": "per_alert", "days": 1}, headers=IN_ACME
        ).expect(200)
    )
    candidate, current = preview["candidate"], preview["current"]
    check(
        "the preview: per-alert is an incident per alert, no reduction; the "
        "setting in force agrees with what happened",
        preview["alerts"] >= 3
        and candidate["incidents"] == preview["alerts"]
        and candidate["reduction"] == 0
        and current["precision"] == 1
        and current["recall"] == 1,
        repr(preview),
    )
    alert_of_three = objs(
        lead.get("/api/alerts?dedup_key=g-3", IN_ACME).expect(200), "results"
    )[0]
    merged = obj(
        member.post(
            f"/api/incidents/{one}/merge", {"incidents": [three]}, headers=IN_ACME
        ).expect(200)
    )
    gone = obj(lead.get(f"/api/incidents/{three}", IN_ACME).expect(200))
    split = obj(
        member.post(
            f"/api/alerts/{field(alert_of_three, 'id', int)}/move",
            {"incident_id": None},
            headers=IN_ACME,
        ).expect(200)
    )
    check(
        "a responder merges the other component's incident in (it resolves), "
        "then splits its alert back out into an incident of its own",
        merged["alert_count"] == 3
        and gone["state"] == "resolved"
        and split["id"] not in (one, three)
        and split["state"] == "triggered"
        and split["alert_count"] == 1,
        repr((merged, gone["state"], split)),
    )
    corpus = lead.get(f"{path}/corpus?days=1", IN_ACME)
    lines = (
        [parse_json_object(line) for line in corpus.body.splitlines() if line]
        if corpus.status == 200
        else []
    )
    by_key = {line["dedup_key"]: line for line in lines}
    content_type = {k.lower(): v for k, v in corpus.headers.items()}["content-type"]
    check(
        "the corpus: a JSON line per alert, its truth the incident it is in "
        "now, the moved one corrected",
        content_type.startswith("application/x-ndjson")
        and set(by_key) == {"g-1", "g-2", "g-3"}
        and by_key["g-3"]["incident"] == str(split["id"])
        and by_key["g-3"]["corrected"] is True
        and by_key["g-1"]["corrected"] is False,
        corpus.body[:500],
    )
    stranger = Session(base)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "grouping-of-strangers-7"}
    )
    check(
        "a stranger reaches none of Acme's grouping",
        is_unified(stranger.get(path), 404)
        and is_unified(stranger.put(path, {**CONTENT, "fields": []}), 404)
        and is_unified(stranger.post(f"{path}/preview", {"mode": "window"}), 404)
        and is_unified(stranger.get(f"{path}/corpus"), 404)
        and is_unified(
            stranger.post(f"/api/incidents/{one}/merge", {"incidents": [three]}), 404
        )
        and is_unified(
            stranger.post(
                f"/api/alerts/{field(alert_of_three, 'id', int)}/move",
                {"incident_id": one},
            ),
            404,
        ),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — alert grouping")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
