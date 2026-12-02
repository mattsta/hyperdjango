#!/usr/bin/env python3
# hyper-test: e2e
"""The ingest ceiling, on the native server (plan row B14, I13).

With ``HYPERPAGER_INGEST_CEILING_PER_MINUTE=5``:

* a service's first five events are accepted (202) and the sixth is the
  unified 429 with ``Retry-After`` — refused, not silently dropped;
* another service's key is unaffected by the first's ceiling;
* every event answered 202 is in the alert's history, and the refused one is
  in no alert (I13: accepted means recorded, refused means not).

Same-instant repeats counted on their stored twin, and compaction bounding
the history of a storm, are proved in process
(``scripts/test_hyperpager_storm.py``).

Usage:
    uv run hyper-test e2e_hyperpager_storm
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
from hyperdjango.testkit.reads import field, objs  # noqa: E402

PORT = TEST_PORTS["hyperpager_storm"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
CEILING = 5


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def tour(base: str) -> None:
    lead = Session(base)
    lead.get("/login")
    signed = lead.post("/login", {"username": "maya", "password": SEED_PASSWORD})
    if not check("maya signs in", signed.status == 200, signed.body[:200]):
        return
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    first, second = (field(s, "id", int) for s in services[:2])
    keys = [
        field(
            lead.post(
                f"/api/services/{sid}/keys", {"name": "storm"}, headers=IN_ACME
            ).expect(201),
            "key",
            str,
        )
        for sid in (first, second)
    ]

    def send(key: str, n: int):
        return Session(base).post(
            "/v2/enqueue",
            {
                "routing_key": key,
                "event_action": "trigger",
                "dedup_key": "storm",
                "payload": {
                    "summary": f"storm {n}",
                    "source": "probe",
                    "severity": "error",
                },
            },
        )

    answers = [send(keys[0], n) for n in range(CEILING + 1)]
    accepted = [a.status for a in answers[:CEILING]]
    refused = answers[CEILING]
    check(
        f"the first {CEILING} are accepted",
        accepted == [202] * CEILING,
        str(accepted),
    )
    check(
        "the next is the unified 429 with Retry-After",
        is_unified(refused, 429) and int(refused.headers.get("retry-after", "0")) >= 1,
        f"{refused.status} {refused.headers}",
    )
    other = send(keys[1], 0)
    check("another service is unaffected", other.status == 202, other.body[:200])
    alerts = objs(lead.get("/api/alerts", IN_ACME).expect(200), "results")
    mine = [a for a in alerts if field(a, "service_id", int) == first]
    check(
        "every accepted event is in the alert's history; the refused one in none",
        len(mine) == 1 and field(mine[0], "event_count", int) == CEILING,
        str(mine),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — ingest ceiling")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPERPAGER_INGEST_CEILING_PER_MINUTE": str(CEILING)},
    ) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
