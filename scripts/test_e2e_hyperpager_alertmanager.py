#!/usr/bin/env python3
# hyper-test: e2e
"""Prometheus Alertmanager over the wire (plan row C5).

Against the running service, as Alertmanager posts — webhook payload
version 4 to ``/v2/alertmanager``:

* the integration key as HTTP Basic password (``basic_auth``) and as a
  bearer token (``authorization``) both verify; no key, a forged key and an
  organization API key presented as the bearer are 401;
* a firing notification of two alerts is 202 with two events: two alerts,
  each keyed ``am.<fingerprint>``, each with an incident, summarised from
  its annotation;
* the same notification again (Alertmanager's repeat interval) opens
  nothing new — each alert counts the repeat;
* the group's resolved notification resolves both alerts and their
  incidents;
* a payload that is not a notification (an unknown status) is a 400.

Usage:
    uv run hyper-test e2e_hyperpager_alertmanager
"""

import base64
import json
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
from hyperdjango.types import JSONObject  # noqa: E402

PORT = TEST_PORTS["hyperpager_alertmanager"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
PATH = "/v2/alertmanager"


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def _alert(fingerprint: str, instance: str, status: str) -> JSONObject:
    return {
        "status": status,
        "labels": {
            "alertname": "HighLatency",
            "instance": instance,
            "job": "api",
            "severity": "critical",
        },
        "annotations": {"summary": f"p99 latency over 2s on {instance}"},
        "startsAt": "2026-11-02T10:00:00+00:00",
        "endsAt": "2026-11-02T10:20:00+00:00"
        if status == "resolved"
        else "0001-01-01T00:00:00+00:00",
        "generatorURL": "http://prometheus:9090/graph",
        "fingerprint": fingerprint,
    }


def _notification(status: str) -> str:
    return json.dumps(
        {
            "version": "4",
            "groupKey": '{}:{alertname="HighLatency"}',
            "status": status,
            "receiver": "hyperpager",
            "groupLabels": {"alertname": "HighLatency"},
            "externalURL": "http://alertmanager:9093",
            "alerts": [
                _alert("1a2b3c4d5e6f7081", "api-1:8080", status),
                _alert("1a2b3c4d5e6f7082", "api-2:8080", status),
            ],
        }
    )


def _basic(key: str) -> dict[str, str]:
    token = base64.b64encode(f"alertmanager:{key}".encode()).decode()
    return {"authorization": f"Basic {token}"}


def _bearer(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


def _alerts(lead: Session, fingerprint: str) -> list[JSONObject]:
    return objs(
        lead.get(f"/api/alerts?dedup_key=am.{fingerprint}", IN_ACME).expect(200),
        "results",
    )


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "am"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    org_key = field(
        obj(
            lead.post(
                "/api/orgs/acme/keys", {"name": "ops", "scopes": "*"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    firing = _notification("firing")
    nobody = Session(base)
    no_key = nobody.post(PATH, firing)
    forged = nobody.post(PATH, firing, headers=_bearer("hpk_" + "A" * 40))
    as_org_key = nobody.post(PATH, firing, headers=_bearer(org_key))
    check(
        "no key, a forged key, an organization key as the bearer: 401",
        is_unified(no_key, 401)
        and is_unified(forged, 401)
        and is_unified(as_org_key, 401),
        f"{no_key.status} {forged.status} {as_org_key.status}",
    )

    by_basic = nobody.post(PATH, firing, headers=_basic(key))
    body = obj(by_basic.expect(202))
    first = _alerts(lead, "1a2b3c4d5e6f7081")
    second = _alerts(lead, "1a2b3c4d5e6f7082")
    check(
        "Basic: a notification of two alerts is two events, two alerts, two incidents",
        field(body, "events", int) == 2
        and len(first) == 1
        and len(second) == 1
        and first[0]["incident_id"] is not None
        and second[0]["incident_id"] is not None
        and first[0]["incident_id"] != second[0]["incident_id"]
        and field(first[0], "summary", str) == "p99 latency over 2s on api-1:8080",
        repr((body, first, second)),
    )
    by_bearer = nobody.post(PATH, firing, headers=_bearer(key))
    again = _alerts(lead, "1a2b3c4d5e6f7081")
    check(
        "a bearer token verifies; the repeated notification opens nothing new",
        by_bearer.status == 202
        and len(again) == 1
        and field(again[0], "event_count", int) == 2
        and again[0]["incident_id"] == first[0]["incident_id"],
        repr((by_bearer.status, again)),
    )

    nobody.post(PATH, _notification("resolved"), headers=_basic(key)).expect(202)
    closed = [_alerts(lead, f)[0] for f in ("1a2b3c4d5e6f7081", "1a2b3c4d5e6f7082")]
    incidents = [
        field(
            obj(lead.get(f"/api/incidents/{a['incident_id']}", IN_ACME).expect(200)),
            "state",
            str,
        )
        for a in closed
    ]
    check(
        "the group's resolved notification resolves both alerts and their incidents",
        [field(a, "state", str) for a in closed] == ["resolved", "resolved"]
        and incidents == ["resolved", "resolved"],
        repr((closed, incidents)),
    )
    bad = nobody.post(
        PATH,
        json.dumps({"status": "exploded", "alerts": []}),
        headers=_basic(key),
    )
    check("an unknown status is a 400", is_unified(bad, 400), bad.body[:200])


def main() -> bool:
    print("=" * 64)
    print("hyperpager — Prometheus Alertmanager")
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
