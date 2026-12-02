#!/usr/bin/env python3
# hyper-test: e2e
"""Heartbeat monitors over the wire (plan row C10).

Against the running service, as Acme's lead and as a job holding the
service's integration key:

* a member who is not an admin cannot create one (403); an interval out of
  range is a 400;
* the lead creates one (201, state ``new``, due an interval and a grace on);
* the job pings it with the key (``POST /v2/heartbeats/{name}/ping``): 202,
  ``up``, due again from the ping; the list shows the ping;
* a ping of a name the service has not, or with no key, is 404 / 401;
* pausing it is ``paused`` with nothing expected; a stranger's organization
  reaches none of Acme's heartbeats (404).

The miss itself is time's, proven in-process with named instants
(scripts/test_hyperpager_heartbeats.py).

Usage:
    uv run hyper-test e2e_hyperpager_heartbeats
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

PORT = TEST_PORTS["hyperpager_heartbeats"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}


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
    path = f"/api/services/{service_id}/heartbeats"
    spec = {"name": "nightly-backup", "interval_seconds": 3600, "grace_seconds": 600}
    check(
        "a member who is not an admin cannot create a heartbeat; an interval out of "
        "range is a 400",
        is_unified(member.post(path, spec, headers=IN_ACME), 403)
        and is_unified(
            lead.post(path, {**spec, "interval_seconds": 10}, headers=IN_ACME), 400
        ),
    )
    created = obj(lead.post(path, spec, headers=IN_ACME).expect(201))
    check(
        "created: new, due an interval and a grace on",
        field(created, "state", str) == "new"
        and created["expected_by"] is not None
        and created["last_ping_at"] is None,
        repr(created),
    )
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "cron"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    job = Session(base)
    routed = {"x-routing-key": key}
    pinged = obj(
        job.post("/v2/heartbeats/nightly-backup/ping", "{}", headers=routed).expect(202)
    )
    listed = objs(lead.get(path, IN_ACME).expect(200), "results")
    check(
        "the job pings it with the key: 202, up, due again; the list shows the ping",
        field(pinged, "state", str) == "up"
        and len(listed) == 1
        and field(listed[0], "pings", int) == 1
        and listed[0]["last_ping_at"] is not None
        and field(listed[0], "expected_by", str) > field(created, "expected_by", str),
        repr((pinged, listed)),
    )
    unknown = job.post("/v2/heartbeats/no-such-job/ping", "{}", headers=routed)
    keyless = Session(base).post("/v2/heartbeats/nightly-backup/ping", "{}")
    check(
        "a ping of a name the service has not is 404; with no key 401",
        is_unified(unknown, 404) and is_unified(keyless, 401),
        f"{unknown.status} {keyless.status}",
    )
    heartbeat_id = field(created, "id", int)
    paused = obj(
        lead.put(
            f"/api/heartbeats/{heartbeat_id}", {"paused": True}, headers=IN_ACME
        ).expect(200)
    )
    stranger = Session(base)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "heartbeats-of-strangers-7"}
    )
    check(
        "paused: nothing expected; a stranger reaches none of Acme's heartbeats",
        field(paused, "state", str) == "paused"
        and paused["expected_by"] is None
        and is_unified(
            stranger.put(f"/api/heartbeats/{heartbeat_id}", {"paused": False}), 404
        )
        and is_unified(stranger.get(path), 404),
        repr(paused),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — heartbeat monitors")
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
