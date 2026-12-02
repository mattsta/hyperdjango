#!/usr/bin/env python3
# hyper-test: e2e
"""Maintenance windows over the wire (plan row C11).

Against the running service, as Acme's lead and a monitoring source:

* a member who is not an admin cannot open one (403); a window of neither
  ``ends_at`` nor ``duration_minutes`` is a 400;
* the lead opens one for 60 minutes; an error event on the service during
  it is 202 and its alert has no incident;
* ending it now releases what it held: the alert gets its incident (the
  server's own sweeper fires the end within its interval);
* a stranger's organization reaches none of Acme's windows (404).

The instants of a window's natural end are proven in-process
(scripts/test_hyperpager_maintenance.py).

Usage:
    uv run hyper-test e2e_hyperpager_maintenance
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
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402

PORT = TEST_PORTS["hyperpager_maintenance"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
# timing-window: the longest the server's deadline sweeper may take to fire
# the window's end; the wait ends at the first read that shows the incident.
RELEASE_WAIT_SECONDS = 30.0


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
    path = f"/api/services/{service_id}/maintenance"
    window = {"duration_minutes": 60, "reason": "database upgrade"}
    check(
        "a member who is not an admin cannot open a window; neither end nor "
        "duration is a 400",
        is_unified(member.post(path, window, headers=IN_ACME), 403)
        and is_unified(lead.post(path, {"reason": "x"}, headers=IN_ACME), 400),
    )
    opened = obj(lead.post(path, window, headers=IN_ACME).expect(201))
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "mw"}, headers=IN_ACME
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
            "dedup_key": "mw-e2e",
            "payload": {
                "summary": "migration lag",
                "source": "db",
                "severity": "error",
            },
        },
    ).expect(202)

    def the_alert() -> dict:
        return objs(
            lead.get("/api/alerts?dedup_key=mw-e2e", IN_ACME).expect(200), "results"
        )[0]

    check(
        "during the window: the event is 202 and its alert has no incident",
        the_alert()["incident_id"] is None,
        repr(the_alert()),
    )
    window_id = field(opened, "id", int)
    lead.post(f"/api/maintenance/{window_id}/end", headers=IN_ACME).expect(200)
    wait_until(
        lambda: the_alert()["incident_id"] is not None,
        RELEASE_WAIT_SECONDS,
        desc="the window's end releases the alert",
    )
    listed = objs(lead.get(path, IN_ACME).expect(200), "results")
    check(
        "ended now: the alert it held gets its incident; the window is released",
        the_alert()["incident_id"] is not None and listed[0]["released_at"] is not None,
        repr(listed),
    )
    stranger = Session(base)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "maintenance-of-strangers-7"}
    )
    check(
        "a stranger reaches none of Acme's windows",
        is_unified(stranger.post(f"/api/maintenance/{window_id}/end"), 404)
        and is_unified(stranger.get(path), 404),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — maintenance windows")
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
