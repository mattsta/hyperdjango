#!/usr/bin/env python3
# hyper-test: e2e
"""A source's own JSON through a declared mapping, over the wire (row C9).

Against the running service, as Acme's lead and as a monitoring source:

* ``/api/mappings/presets`` names the presets; ``/api/mappings/preview``
  maps a payload without writing anything — and answers a payload it cannot
  map with a 400 naming the event and field;
* a key with no mapping: ``/v2/webhook`` is a 400 saying so;
* a mapping that is wrong is refused with every wrong place named (and the
  key keeps none);
* a valid mapping is set on the key; the source's JSON — two checks of its
  own shape, key in ``X-Routing-Key`` — is 202 with their dedup keys, and
  the alerts exist with the mapped summary; the source's "ok" for one of
  them resolves that alert;
* a member who is not an admin cannot set a mapping (403); clearing it
  makes the key Events v2 only again;
* presets by name: ``grafana`` (row C6) takes a unified-alerting contact
  point's payload with the key as a bearer; ``datadog`` (row C7) takes the
  README's webhook template with the key in ``X-Routing-Key`` — Triggered
  then Recovered is one alert, resolved.

Usage:
    uv run hyper-test e2e_hyperpager_mapping
"""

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

PORT = TEST_PORTS["hyperpager_mapping"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}

MAPPING: JSONObject = {
    "events": "/checks",
    "action": [{"from": "/status", "map": {"down": "trigger", "up": "resolve"}}],
    "dedup_key": [{"template": "uptime.{#/site}.{/name}"}],
    "summary": [{"template": "{/name} is down on {#/site}"}],
    "source": [{"from": "#/site"}],
    "severity": [{"from": "/tier", "map": {"gold": "critical"}, "default": "warning"}],
    "timestamp": [{"from": "/since", "format": "unix_s"}],
    "details": "",
}


def _payload(statuses: dict[str, str]) -> str:
    return json.dumps(
        {
            "site": "shop.example",
            "checks": [
                {"name": name, "status": status, "tier": "gold", "since": 1767225600}
                for name, status in statuses.items()
            ],
        }
    )


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    presets = obj(lead.get("/api/mappings/presets", IN_ACME).expect(200))
    check(
        "the presets are named",
        "events_v2" in obj(presets, "presets"),
        str(presets)[:200],
    )
    shown = obj(
        lead.post(
            "/api/mappings/preview",
            {"mapping": MAPPING, "body": json.loads(_payload({"checkout": "down"}))},
            headers=IN_ACME,
        ).expect(200)
    )
    (event,) = objs(shown, "events")
    unmappable = lead.post(
        "/api/mappings/preview",
        {
            "mapping": MAPPING,
            "body": {"site": "s", "checks": [{"name": "n", "status": "sideways"}]},
        },
        headers=IN_ACME,
    )
    check(
        "a preview maps without writing; an unmappable payload names its event and field",
        field(event, "action", str) == "trigger"
        and field(event, "dedup_key", str) == "uptime.shop.example.checkout"
        and field(event, "severity", str) == "critical"
        and field(event, "timestamp", str).startswith("2026-01-01T00:00:00")
        and is_unified(unmappable, 400)
        and "events[0].action" in unmappable.body,
        repr((event, unmappable.body[:300])),
    )

    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    minted = obj(
        lead.post(
            f"/api/services/{service_id}/keys", {"name": "uptime"}, headers=IN_ACME
        ).expect(201)
    )
    key, key_id = field(minted, "key", str), field(minted, "id", int)
    source = Session(base)
    routed = {"x-routing-key": key}
    unmapped = source.post(
        "/v2/webhook", _payload({"checkout": "down"}), headers=routed
    )
    check(
        "a key with no mapping: /v2/webhook is a 400 saying so",
        is_unified(unmapped, 400) and "no mapping" in unmapped.body,
        unmapped.body[:200],
    )
    path = f"/api/services/{service_id}/keys/{key_id}/mapping"
    bad = lead.put(
        path,
        {
            "mapping": {
                **MAPPING,
                "summary": [{"from": "name"}],
                "severity": [{"value": "dire"}],
            }
        },
        headers=IN_ACME,
    )
    still = obj(lead.get(path, IN_ACME).expect(200))
    check(
        "a wrong mapping is refused with every wrong place named; the key keeps none",
        is_unified(bad, 400)
        and "summary[0]" in bad.body
        and "severity[0]" in bad.body
        and still["mapping"] is None,
        bad.body[:400],
    )
    check(
        "a member who is not an admin cannot set a mapping",
        is_unified(member.put(path, {"mapping": MAPPING}, headers=IN_ACME), 403),
    )
    lead.put(path, {"mapping": MAPPING}, headers=IN_ACME).expect(200)
    accepted = obj(
        source.post(
            "/v2/webhook",
            _payload({"checkout": "down", "search": "down"}),
            headers=routed,
        ).expect(202)
    )
    alerts = objs(
        lead.get("/api/alerts?dedup_key=uptime.shop.example.checkout", IN_ACME).expect(
            200
        ),
        "results",
    )
    check(
        "the source's JSON: 202 with its dedup keys; the alert has the mapped summary",
        field(accepted, "events", int) == 2
        and accepted["dedup_keys"]
        == ["uptime.shop.example.checkout", "uptime.shop.example.search"]
        and len(alerts) == 1
        and field(alerts[0], "summary", str) == "checkout is down on shop.example"
        and field(alerts[0], "severity", str) == "critical",
        repr((accepted, alerts)),
    )
    source.post("/v2/webhook", _payload({"checkout": "up"}), headers=routed).expect(202)
    after = objs(
        lead.get("/api/alerts?dedup_key=uptime.shop.example.checkout", IN_ACME).expect(
            200
        ),
        "results",
    )
    check(
        "the source's 'up' resolves that alert",
        field(after[0], "state", str) == "resolved",
        repr(after),
    )
    lead.put(path, {"mapping": None}, headers=IN_ACME).expect(200)
    cleared = source.post("/v2/webhook", _payload({"x": "down"}), headers=routed)
    check(
        "a cleared mapping makes the key Events v2 only again",
        is_unified(cleared, 400),
        cleared.body[:200],
    )

    # Presets (rows C6, C7): a key takes one by name.
    lead.put(path, {"preset": "grafana"}, headers=IN_ACME).expect(200)
    grafana = {
        "receiver": "hyperpager",
        "status": "firing",
        "groupKey": '{}:{alertname="HighCPU"}',
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "HighCPU", "instance": "web-3"},
                "annotations": {"summary": "CPU over 90% on web-3"},
                "startsAt": "2026-11-02T10:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": "8a2f1c0d9e3b4a75",
            }
        ],
    }
    source.post(
        "/v2/webhook", json.dumps(grafana), headers={"authorization": f"Bearer {key}"}
    ).expect(202)
    fired = objs(
        lead.get("/api/alerts?dedup_key=grafana.8a2f1c0d9e3b4a75", IN_ACME).expect(200),
        "results",
    )
    check(
        "the grafana preset: a contact point's payload, key as a bearer, is its alert",
        len(fired) == 1 and field(fired[0], "summary", str) == "CPU over 90% on web-3",
        repr(fired),
    )
    second = obj(
        lead.post(
            f"/api/services/{service_id}/keys", {"name": "datadog"}, headers=IN_ACME
        ).expect(201)
    )
    lead.put(
        f"/api/services/{service_id}/keys/{field(second, 'id', int)}/mapping",
        {"preset": "datadog"},
        headers=IN_ACME,
    ).expect(200)
    dd_headers = {"x-routing-key": field(second, "key", str)}

    def datadog(transition: str) -> str:
        return json.dumps(
            {
                "alert_id": "8842",
                "transition": transition,
                "title": "[P1] Error rate high on checkout",
                "priority": "P1",
                "type": "error",
                "date": "1762077600000",
                "scope": "service:checkout",
            }
        )

    source.post("/v2/webhook", datadog("Triggered"), headers=dd_headers).expect(202)
    source.post("/v2/webhook", datadog("Recovered"), headers=dd_headers).expect(202)
    dd = objs(
        lead.get("/api/alerts?dedup_key=datadog.8842.service:checkout", IN_ACME).expect(
            200
        ),
        "results",
    )
    check(
        "the datadog preset: Triggered then Recovered, key in X-Routing-Key, is one "
        "alert, resolved, critical",
        len(dd) == 1
        and field(dd[0], "state", str) == "resolved"
        and field(dd[0], "severity", str) == "critical",
        repr(dd),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — a source's own JSON through a declared mapping")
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
