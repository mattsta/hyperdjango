#!/usr/bin/env python3
# hyper-test: e2e
"""A person's own paging settings end to end, on the native server (row B7).

What this proves over the wire (mail on the memory backend):

* tom adds an email contact method (201, unverified); an address the channel
  cannot use and a channel nobody registered are the unified 400; the list
  shows only his own;
* asking for a code is a 202 (the code goes by email); a wrong code is the
  unified 400 and leaves it unverified;
* a rule naming an unverified contact is the unified 400; with no verified
  contact his rules read empty;
* quiet hours round-trip (zone and spans), an unknown zone is the unified
  400, and no spans clears them;
* another account's contact method is the 404 a missing one is.

The deliveries themselves — rules, delays, quiet hours, acknowledgement —
are proved in process, where the fake provider can be scripted
(``scripts/test_hyperpager_paging.py``).

Usage:
    uv run hyper-test e2e_hyperpager_paging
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

PORT = TEST_PORTS["hyperpager_paging"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def login(base: str, username: str) -> Session | None:
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": SEED_PASSWORD})
    if not check(f"{username} signs in", resp.status == 200, resp.body[:200]):
        return None
    return client


def tour(base: str) -> None:
    tom = login(base, "tom")
    maya = login(base, "maya")
    if tom is None or maya is None:
        return

    print("\n── Contact methods ──")
    made = tom.post(
        "/api/me/contacts",
        {"channel": "email", "address": "tom.pager@example.test", "label": "work"},
        headers=IN_ACME,
    )
    contact = obj(made.expect(201))
    contact_id = field(contact, "id", int)
    check(
        "an email contact is added, unverified",
        field(contact, "verified", bool) is False
        and field(contact, "address", str) == "tom.pager@example.test",
        str(contact),
    )
    bad = tom.post(
        "/api/me/contacts", {"channel": "email", "address": "nope"}, headers=IN_ACME
    )
    unknown = tom.post(
        "/api/me/contacts", {"channel": "pigeon", "address": "x"}, headers=IN_ACME
    )
    check(
        "an address the channel cannot use, a channel nobody registered: 400",
        is_unified(bad, 400) and is_unified(unknown, 400),
        f"{bad.status} {unknown.status}",
    )
    mine = objs(tom.get("/api/me/contacts", IN_ACME).expect(200), "results")
    check("the list is his own", [field(c, "id", int) for c in mine] == [contact_id])

    print("\n── Verification ──")
    sent = tom.post(f"/api/me/contacts/{contact_id}/verify", {}, headers=IN_ACME)
    check("a code is sent: 202", sent.status == 202, sent.body[:200])
    wrong = tom.post(
        f"/api/me/contacts/{contact_id}/confirm", {"code": "000000"}, headers=IN_ACME
    )
    still = objs(tom.get("/api/me/contacts", IN_ACME).expect(200), "results")
    check(
        "a wrong code: 400, still unverified",
        is_unified(wrong, 400) and field(still[0], "verified", bool) is False,
        wrong.body[:200],
    )

    print("\n── Rules ──")
    refused = tom.put(
        "/api/me/page-rules",
        {"high": [{"contact_method_id": contact_id, "delay_minutes": 0}]},
        headers=IN_ACME,
    )
    check("a rule naming an unverified contact: 400", is_unified(refused, 400))
    rules = obj(tom.get("/api/me/page-rules", IN_ACME).expect(200))
    check(
        "with no verified contact his rules read empty",
        objs(rules, "high") == [] and objs(rules, "low") == [],
        str(rules),
    )

    print("\n── Quiet hours ──")
    quiet = {"zone": "Europe/Berlin", "spans": [{"start_minute": 0, "end_minute": 480}]}
    put = obj(tom.put("/api/me/quiet-hours", quiet, headers=IN_ACME).expect(200))
    check(
        "quiet hours round-trip",
        field(put, "zone", str) == "Europe/Berlin"
        and objs(put, "spans") == quiet["spans"],
        str(put),
    )
    nowhere = tom.put(
        "/api/me/quiet-hours",
        {"zone": "Mars/Olympus", "spans": [{"start_minute": 0, "end_minute": 60}]},
        headers=IN_ACME,
    )
    check("an unknown zone: 400", is_unified(nowhere, 400), nowhere.body[:200])
    cleared = obj(
        tom.put(
            "/api/me/quiet-hours", {"zone": "UTC", "spans": []}, headers=IN_ACME
        ).expect(200)
    )
    check("no spans clears them", objs(cleared, "spans") == [], str(cleared))

    print("\n── Someone else's ──")
    foreign = maya.post(f"/api/me/contacts/{contact_id}/verify", {}, headers=IN_ACME)
    check(
        "another account's contact method: 404",
        is_unified(foreign, 404),
        f"{foreign.status} {foreign.body[:200]}",
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — paging settings")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(
        APP, port=PORT, readiness_path="/health", env={"HYPER_EMAIL_BACKEND": "memory"}
    ) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
