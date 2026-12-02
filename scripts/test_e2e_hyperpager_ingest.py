#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's event ingest end to end, on the native server (plan row B1).

What this proves over the wire:

* an owner mints an integration key for one of the organization's services;
  the key is in that answer and in no listing;
* the key authenticates ingest from each transport a monitoring system uses —
  the ``routing_key`` of a PagerDuty Events v2 body, Alertmanager's Basic
  password, ``X-Routing-Key`` — and the answer is Events v2's ``202`` with the
  ``dedup_key`` (given one when a trigger states none);
* ingest takes no ambient authority: no key, a forged key, a member's session
  cookie (which is NOT met by a CSRF 403 — the path is exempt — but by the
  key requirement's 401), an organization API key: all 401;
* events become alerts: a trigger then an acknowledge is one acknowledged
  alert, a trigger then a resolve one resolved alert whose history is both,
  and a resolve that overtook its trigger (each stating its ``timestamp``)
  still closes it;
* every malformed event is the unified 400 naming its field;
* ``Idempotency-Key``: a retry under one key is the first answer replayed;
  the same key value under ANOTHER service's integration key is a different
  caller and records its own event;
* rotation keeps the old key working through the overlap; revocation stops a
  key at once;
* a plain member cannot mint, and another organization's service is the 404
  a missing one is.

Usage:
    uv run hyper-test e2e_hyperpager_ingest
"""

import base64
import os
import sys
from datetime import UTC, datetime, timedelta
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

PORT = TEST_PORTS["hyperpager_ingest"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
IN_ACME = {"x-org-id": ACME}
TRIGGER = {
    "event_action": "trigger",
    "payload": {
        "summary": "payments p99 over 2s",
        "source": "prometheus-eu-1",
        "severity": "critical",
        "class": "latency",
        "custom_details": {"p99_ms": 2311, "region": "eu"},
    },
    "links": [{"href": "https://grafana.example/d/1"}],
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


def mint(lead: Session, service_id: int, name: str) -> str:
    made = lead.post(
        f"/api/services/{service_id}/keys", {"name": name}, headers=IN_ACME
    )
    return field(made.expect(201), "key", str)


def enqueue(base: str, body: dict, headers: dict[str, str] | None = None):
    return Session(base).post("/v2/enqueue", body, headers=headers)


def tour(base: str) -> None:
    lead = login(base, "maya")
    if lead is None:
        return
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    if not check("Acme's two services are listed", len(services) == 2, str(services)):
        return
    payments, database = (field(s, "id", int) for s in services[:2])

    print("\n── An owner mints a key; it is shown once ──")
    made = lead.post(
        f"/api/services/{payments}/keys", {"name": "prometheus"}, headers=IN_ACME
    )
    minted = made.expect(201)
    raw = field(minted, "key", str)
    check(
        "the key is in the mint answer, with its prefix",
        raw.startswith("hp_int_") and field(minted, "key_prefix", str) == raw[:16],
        str(minted)[:200],
    )
    listed = objs(
        lead.get(f"/api/services/{payments}/keys", IN_ACME).expect(200), "results"
    )
    check(
        "…and in no listing",
        len(listed) == 1 and "key" not in listed[0],
        str(listed),
    )

    print("\n── Each transport, Events v2's answer ──")
    by_body = enqueue(base, {**TRIGGER, "routing_key": raw})
    body = by_body.expect(202)
    generated = field(body, "dedup_key", str)
    check(
        "routing_key in the body: 202, status success, a dedup_key given",
        field(body, "status", str) == "success" and len(generated) >= 16,
        str(body),
    )
    basic = base64.b64encode(f"alertmanager:{raw}".encode()).decode()
    by_basic = enqueue(
        base,
        {**TRIGGER, "dedup_key": "disk-full-db1"},
        {"authorization": f"Basic {basic}"},
    )
    check(
        "Alertmanager's Basic password: 202, the stated dedup_key echoed",
        by_basic.status == 202
        and field(by_basic.expect(202), "dedup_key", str) == "disk-full-db1",
        by_basic.body[:200],
    )
    by_header = enqueue(
        base,
        {"event_action": "acknowledge", "dedup_key": "disk-full-db1"},
        {"x-routing-key": raw},
    )
    check(
        "X-Routing-Key, an acknowledge: 202",
        by_header.status == 202,
        by_header.body[:200],
    )
    resolved = enqueue(
        base, {"event_action": "resolve", "dedup_key": generated, "routing_key": raw}
    )
    check("a resolve naming the trigger's dedup_key: 202", resolved.status == 202)

    print("\n── Events become alerts ──")

    def alerts_of(dedup: str) -> list:
        return objs(
            lead.get(f"/api/alerts?dedup_key={dedup}", IN_ACME).expect(200), "results"
        )

    acked = alerts_of("disk-full-db1")
    check(
        "a trigger then an acknowledge: one acknowledged alert",
        len(acked) == 1 and field(acked[0], "state", str) == "acknowledged",
        str(acked),
    )
    done = alerts_of(generated)
    check(
        "a trigger then a resolve naming its dedup_key: one resolved alert",
        len(done) == 1 and field(done[0], "state", str) == "resolved",
        str(done),
    )
    detail = lead.get(f"/api/alerts/{field(done[0], 'id', int)}", IN_ACME).expect(200)
    check(
        "…whose history is its two events, in order",
        [field(e, "action", str) for e in objs(detail, "events")]
        == ["trigger", "resolve"],
        str(detail)[:300],
    )
    instant = datetime.now(UTC).replace(microsecond=0)
    enqueue(
        base,
        {
            "event_action": "resolve",
            "dedup_key": "overtaken",
            "timestamp": (instant + timedelta(seconds=2)).isoformat(),
            "routing_key": raw,
        },
    ).expect(202)
    enqueue(
        base,
        {
            **TRIGGER,
            "dedup_key": "overtaken",
            "payload": {
                **TRIGGER["payload"],
                "timestamp": (instant + timedelta(seconds=1)).isoformat(),
            },
            "routing_key": raw,
        },
    ).expect(202)
    overtaken = alerts_of("overtaken")
    check(
        "a resolve that overtook its trigger still closes it",
        len(overtaken) == 1 and field(overtaken[0], "state", str) == "resolved",
        str(overtaken),
    )

    print("\n── No ambient authority ──")
    check("no key: 401", is_unified(enqueue(base, TRIGGER), 401))
    check(
        "a forged key: 401",
        is_unified(
            enqueue(base, {**TRIGGER, "routing_key": "hp_int_" + "A" * 40}), 401
        ),
    )
    by_cookie = lead.post("/v2/enqueue", TRIGGER)
    check(
        "a member's session cookie and no key: 401 (not a CSRF 403)",
        is_unified(by_cookie, 401),
        f"{by_cookie.status} {by_cookie.body[:200]}",
    )
    org_key = field(
        lead.post(f"/api/orgs/{ACME}/keys", {"name": "ops", "scopes": "*"}).expect(201),
        "key",
        str,
    )
    check(
        "an organization API key: 401",
        is_unified(enqueue(base, TRIGGER, {"authorization": f"Bearer {org_key}"}), 401),
    )

    print("\n── Malformed events: the unified 400 naming the field ──")
    for what, event, named in (
        ("a trigger with no payload", {"event_action": "trigger"}, "payload"),
        (
            "an acknowledge with no dedup_key",
            {"event_action": "acknowledge"},
            "dedup_key",
        ),
        ("an unknown event_action", {**TRIGGER, "event_action": "explode"}, None),
        (
            "an unknown severity",
            {**TRIGGER, "payload": {**TRIGGER["payload"], "severity": "dire"}},
            None,
        ),
        (
            "a summary past 1024 characters",
            {**TRIGGER, "payload": {**TRIGGER["payload"], "summary": "x" * 1025}},
            None,
        ),
        ("a dedup_key past 255 characters", {**TRIGGER, "dedup_key": "k" * 256}, None),
    ):
        resp = enqueue(base, {**event, "routing_key": raw})
        ok = is_unified(resp, 400)
        if ok and named is not None:
            ok = named in obj(resp.object(), "errors")
        check(f"{what}: 400", ok, f"{resp.status} {resp.body[:200]}")

    print("\n── Idempotency-Key, per caller ──")
    retry = {"idempotency-key": '"evt-0001"'}
    first = enqueue(base, {**TRIGGER, "routing_key": raw}, retry)
    again = enqueue(base, {**TRIGGER, "routing_key": raw}, retry)
    check(
        "a retry under the same key is the first answer, replayed",
        first.status == 202
        and again.status == 202
        and again.headers.get("idempotent-replayed") == "true"
        and field(again.expect(202), "dedup_key", str)
        == field(first.expect(202), "dedup_key", str),
        f"{again.headers}",
    )
    other = mint(lead, database, "db-exporter")
    elsewhere = enqueue(base, {**TRIGGER, "routing_key": other}, retry)
    check(
        "the same Idempotency-Key under another service's key is its own event",
        elsewhere.status == 202
        and elsewhere.headers.get("idempotent-replayed") is None
        and field(elsewhere.expect(202), "dedup_key", str)
        != field(first.expect(202), "dedup_key", str),
        f"{elsewhere.headers}",
    )

    print("\n── Rotation and revocation ──")
    key_id = field(listed[0], "id", int)
    rotated = lead.post(
        f"/api/services/{payments}/keys/{key_id}/rotate",
        {"overlap_seconds": 3600},
        headers=IN_ACME,
    ).expect(200)
    new_raw = field(rotated, "key", str)
    check(
        "inside the overlap the old and the new key both ingest",
        enqueue(base, {**TRIGGER, "routing_key": raw}).status == 202
        and enqueue(base, {**TRIGGER, "routing_key": new_raw}).status == 202,
    )
    lead.delete(f"/api/services/{payments}/keys/{key_id}", IN_ACME).expect(200)
    check(
        "a revoked key is refused at once",
        is_unified(enqueue(base, {**TRIGGER, "routing_key": new_raw}), 401),
    )

    print("\n── Who may mint, and whose services ──")
    tom = login(base, "tom")
    if tom is not None:
        denied = tom.post(
            f"/api/services/{payments}/keys", {"name": "x"}, headers=IN_ACME
        )
        check(
            "a plain member cannot mint: 403",
            is_unified(denied, 403),
            denied.body[:200],
        )
    stranger = Session(base)
    stranger.get("/register")
    joined = stranger.post(
        "/register",
        {"username": "ivo_stranger", "password": "hyperpager-e2e-ingest-stranger"},
    )
    check("a stranger registers", joined.status == 201, joined.body[:200])
    foreign = stranger.get(f"/api/services/{payments}/keys")
    check(
        "another organization's service: 404",
        is_unified(foreign, 404),
        f"{foreign.status} {foreign.body[:200]}",
    )
    paths = obj(Session(base).get("/openapi.json").expect(200), "paths")
    check(
        "the OpenAPI document names ingest and the key routes",
        "/v2/enqueue" in paths and "/api/services/{service_id}/keys" in paths,
        str(sorted(p for p in paths if "v2" in p or "services" in p)),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — event ingest")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
