#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager announces every transition to a HyperManager hub (plan row C3).

Two services on one database: the hub (``services/hypermanager``, its seed
minting ``producer:hyperpager`` with a publish grant on ``pager/`` and
``service:pager-automation`` with a subscribe grant on it) and HyperPager,
configured with the hub's URL and producer token. A second service — this
test, through the platform's ``ChangeFeedWatcher`` with the automation
identity — subscribes to ``pager/``:

* a critical trigger reaches it as the alert's, the incident's and the
  escalation's records, under ``pager/<org>/<subject>/<id>``, kinds
  ``triggered``, ``triggered``, ``paged``;
* a record's metadata is ids and state only — the transition id, its
  sequence, the service, the urgency — never the event's summary;
* acknowledging adds the incident's ``acknowledged`` (seq 2) and the
  escalation's ``stopped``;
* every record of the organization is under one ``pager/<org>/`` prefix —
  the grant a subscriber is given for one organization.

Usage:
    uv run hyper-test e2e_hyperpager_changefeed
"""

import json
import os
import shutil
import sys
import threading
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.serviceclient import ChangeFeedWatcher, ServiceClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
    scratch_dir,
)
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from hyperdjango.types import JSONObject  # noqa: E402

PORT = TEST_PORTS["hyperpager_changefeed"]
MANAGER_PORT = TEST_PORTS["hyperpager_changefeed_manager"]
MANAGER_BASE = f"http://127.0.0.1:{MANAGER_PORT}"
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")
MANAGER_APP = service_app("hypermanager")
MANAGER_SEED = service_seed("hypermanager")
SCRATCH = scratch_dir("hyperpager_changefeed")
MANAGER_DEMO = SCRATCH / "manager_demo"

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
ADMIN_SECRET = "test-admin-secret-for-the-hyperpager-changefeed-e2e-0123"
SUMMARY = "disk full on db-7 — a summary the feed must never carry"

# timing-window: the longest the outbound queue may take to claim the post
# task and the hub to push the record; each wait ends at the first snapshot
# that satisfies it.
RECORD_WAIT_SECONDS = 30.0


class Subscriber:
    """The second service: a live-feed subscription through the platform's
    ``ChangeFeedWatcher``, collecting every record pushed to it."""

    def __init__(self, token: str, prefixes: tuple[str, ...]) -> None:
        self._records: list[JSONObject] = []
        self._lock = threading.Lock()
        ws_path = "/ws/feed?" + urllib.parse.urlencode({"prefixes": ",".join(prefixes)})
        self._watcher = ChangeFeedWatcher(
            client=ServiceClient(MANAGER_BASE, token=token),
            ws_path=ws_path,
            on_event=self._record,
            prefixes=list(prefixes),
        ).start()

    def _record(self, event: JSONObject) -> None:
        with self._lock:
            self._records.append(event)

    def connected(self) -> bool:
        return self._watcher.wait_connected(RECORD_WAIT_SECONDS)

    def records(self) -> list[JSONObject]:
        with self._lock:
            return list(self._records)

    def stop(self) -> None:
        self._watcher.stop()


def _of(records: list[JSONObject], piece: str) -> list[tuple[str, str]]:
    """(subject, kind) of the records whose subject has ``/<piece>/``."""
    return [
        (field(r, "subject", str), field(r, "kind", str))
        for r in records
        if f"/{piece}/" in field(r, "subject", str)
    ]


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def tour(base: str, subscriber: Subscriber) -> None:
    check("the subscriber is connected to the hub's live feed", subscriber.connected())
    lead = sign_in(base, "maya")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "feed"}, headers=IN_ACME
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
            "dedup_key": "feed-1",
            "payload": {"summary": SUMMARY, "source": "probe", "severity": "critical"},
        },
    ).expect(202)

    def triggered() -> bool:
        records = subscriber.records()
        return bool(_of(records, "incident")) and bool(_of(records, "escalation"))

    wait_until(triggered, RECORD_WAIT_SECONDS, desc="the trigger's records")
    records = subscriber.records()
    incident_subject, incident_kind = _of(records, "incident")[0]
    org = incident_subject.split("/")[1]
    incident_id = int(incident_subject.rsplit("/", 1)[1])
    check(
        "a trigger: the alert's, the incident's and the escalation's records",
        [k for _, k in _of(records, "alert")] == ["triggered"]
        and incident_kind == "triggered"
        and [k for _, k in _of(records, "escalation")] == ["paged"],
        repr([(field(r, "subject", str), field(r, "kind", str)) for r in records]),
    )
    incident = next(r for r in records if field(r, "subject", str) == incident_subject)
    metadata = obj(incident, "metadata")
    check(
        "a record's metadata is ids and state: transition id, seq, service, urgency",
        metadata
        == {
            "id": f"pager.incident.{incident_id}.1",
            "seq": 1,
            "service_id": service_id,
            "urgency": "high",
        },
        repr(metadata),
    )
    check(
        "no record carries the event's summary",
        all(SUMMARY not in json.dumps(r) for r in records),
    )

    lead.post(f"/api/incidents/{incident_id}/acknowledge", headers=IN_ACME).expect(200)

    def acknowledged() -> bool:
        kinds = [k for _, k in _of(subscriber.records(), "incident")]
        stops = [k for _, k in _of(subscriber.records(), "escalation")]
        return "acknowledged" in kinds and "stopped" in stops

    wait_until(acknowledged, RECORD_WAIT_SECONDS, desc="the acknowledgement's records")
    acked = next(
        r
        for r in subscriber.records()
        if field(r, "subject", str) == incident_subject
        and field(r, "kind", str) == "acknowledged"
    )
    check(
        "acknowledging: the incident's acknowledged (seq 2), the escalation's stopped",
        field(obj(acked, "metadata"), "seq", int) == 2,
        repr(acked),
    )
    check(
        "every record of the organization is under its one pager/<org>/ prefix",
        all(
            field(r, "subject", str).startswith(f"pager/{org}/")
            for r in subscriber.records()
        ),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — change records to a HyperManager hub")
    print("=" * 64)
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPERMANAGER_DEMO_DIR": str(MANAGER_DEMO),
        # The hub require_setting()s an ADMIN_SECRET of at least 32 characters
        # and has no default; the runner exports a shorter one for other apps.
        "HYPER_ADMIN_SECRET": ADMIN_SECRET,
    }
    try:
        hyper_setup(MANAGER_APP, seed=MANAGER_SEED, env={**os.environ, **env})
        hyper_setup(APP, seed=SEED, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("databases set up and seeded", False, str(exc)[:500])
        return finish()
    tokens = json.loads((MANAGER_DEMO / "tokens.json").read_text(encoding="utf-8"))
    pager_env = {
        **env,
        "HYPERPAGER_MANAGER_URL": MANAGER_BASE,
        "HYPERPAGER_MANAGER_TOKEN": tokens["producer:hyperpager"],
    }
    with (
        AppRunner(MANAGER_APP, port=MANAGER_PORT, readiness_path="/ready", env=env),
        AppRunner(APP, port=PORT, readiness_path="/health", env=pager_env) as runner,
    ):
        subscriber = Subscriber(tokens["service:pager-automation"], ("pager/",))
        try:
            tour(runner.url(), subscriber)
        finally:
            subscriber.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
