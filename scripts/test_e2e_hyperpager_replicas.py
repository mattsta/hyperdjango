#!/usr/bin/env python3
# hyper-test: e2e
"""Two HyperPager replicas on one database never answer from a stale
schedule (plan row A5's acceptance).

Two native servers run the same application against the same database, as
two replicas behind a load balancer would. Each worker thread of each holds
the schedule definitions it read (``services.hyperpager.lookup``), and
nothing tells one replica what the other wrote — no channel, no message. What
this proves over the wire:

* replica B answers who is on call and keeps answering from what it holds;
* replica A writes an override (and then a layer); B's very next answer, for
  the same instant, is the new definition at the new version — no wait, no
  retry, no recheck interval;
* the same holds the other way round, B writing and A reading;
* the two replicas give the same answer for the same instant (I3 across
  processes: one definition, one rule, one zone database per host);
* a session signed in through replica A is served by replica B, and signing
  out through B ends it on A -- sessions live in the shared database, so a
  load balancer needs no stickiness (found by the H6 soak: a dashboard signed
  in on one replica was sent to the other's sign-in page).

The schedule callers are an organization key, the same credential on both.

Usage:
    uv run hyper-test e2e_hyperpager_replicas
"""

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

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

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, ints, nullable_obj, objs  # noqa: E402

PORT_A = TEST_PORTS["hyperpager_replica_a"]
PORT_B = TEST_PORTS["hyperpager_replica_b"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
PRIMARY = "Operations primary"


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def mint_key(base: str) -> str | None:
    """An Acme key with the schedule scopes, minted by its owner on ``base``."""
    lead = Session(base)
    lead.get("/login")
    signed_in = lead.post("/login", {"username": "maya", "password": SEED_PASSWORD})
    if not check("the lead signs in on replica A", signed_in.status == 200):
        return None
    minted = lead.post(
        f"/api/orgs/{ACME}/keys",
        {"name": "replicas", "scopes": "pager.schedules.read,pager.schedules.write"},
    )
    return field(minted.expect(201), "key", str)


def sessions_span_replicas(a: str, b: str) -> None:
    """A session is the deployment's, not one replica's."""
    lead = Session(a)
    lead.get("/login")
    lead.post("/login", {"username": "maya", "password": SEED_PASSWORD}).expect(200)
    on_a = lead.get("/api/me", {"x-org-id": ACME})
    lead.base_url = b.rstrip("/")
    on_b = lead.get("/api/me", {"x-org-id": ACME})
    check(
        "a session signed in through replica A is served by replica B",
        on_a.status == 200
        and on_b.status == 200
        and field(on_b.expect(200), "username", str) == "maya",
        f"A {on_a.status}, B {on_b.status} {on_b.body[:200]}",
    )
    held = dict(lead.cookie_jar)
    lead.post("/logout", {}).expect(200)
    # The cookie the browser held, presented again to the other replica: the
    # session itself must be gone, not only the cookie this client dropped.
    lead.cookie_jar.update(held)
    lead.base_url = a.rstrip("/")
    after = lead.get("/api/me", {"x-org-id": ACME})
    check(
        "signing out through replica B ends the session on replica A",
        after.status in (401, 403),
        f"{after.status} {after.body[:200]}",
    )


def ids(base: str, bearer: dict[str, str]) -> tuple[int, list[int]]:
    """The primary schedule's id and its layers' members, as a replica reads them."""
    listed = objs(Session(base).get("/api/schedules", bearer).expect(200), "results")
    primary = next(s for s in listed if field(s, "name", str) == PRIMARY)
    schedule_id = field(primary, "id", int)
    detail = Session(base).get(f"/api/schedules/{schedule_id}", bearer).expect(200)
    members = sorted(
        {m for layer in objs(detail, "layers") for m in ints(layer, "member_user_ids")}
    )
    return schedule_id, members


type Answer = tuple[int, tuple[int, str] | None]
"""``(version, (user id, kind) or None)`` — what a replica answered."""


def on_call_at(base: str, bearer: dict[str, str], schedule_id: int, at: str) -> Answer:
    resp = Session(base).get(
        f"/api/schedules/{schedule_id}/oncall?at={quote(at, safe='')}", bearer
    )
    body = resp.expect(200)
    who = nullable_obj(body, "on_call")
    return (
        field(body, "version", int),
        None if who is None else (field(who, "user_id", int), field(who, "kind", str)),
    )


def tour(a: str, b: str) -> None:
    raw = mint_key(a)
    if raw is None:
        return
    bearer = {"authorization": f"Bearer {raw}"}
    schedule_id, members = ids(b, bearer)
    if not check("the team has more than one member", len(members) > 1, str(members)):
        return
    instant = (datetime.now(UTC) + timedelta(minutes=2)).replace(microsecond=0)
    at = instant.isoformat()

    v0, first = on_call_at(b, bearer, schedule_id, at)
    held = [on_call_at(b, bearer, schedule_id, at) for _ in range(4)]
    check(
        "replica B answers, and answers the same while nothing changes",
        first is not None and all(h == (v0, first) for h in held),
        f"{first} {held}",
    )
    check(
        "replica A gives the same answer for the same instant",
        on_call_at(a, bearer, schedule_id, at) == (v0, first),
    )
    covering = next(m for m in members if first is None or m != first[0])
    wrote = Session(a).post(
        f"/api/schedules/{schedule_id}/overrides",
        {
            "user_id": covering,
            "valid_from": (instant - timedelta(minutes=1)).isoformat(),
            "valid_until": (instant + timedelta(minutes=30)).isoformat(),
        },
        headers=bearer,
    )
    if not check("replica A writes an override", wrote.status == 201, wrote.body[:200]):
        return
    v1, now_b = on_call_at(b, bearer, schedule_id, at)
    check(
        "replica B's very next answer is the override, at a higher version",
        v1 > v0 and now_b == (covering, "override"),
        f"v{v0}→v{v1} {now_b}",
    )

    # The other way round: B writes a layer at the top position, A reads it.
    # The override still wins at `at`; one instant past it the new top layer
    # answers on A at once.
    after = instant + timedelta(minutes=45)
    later = after.isoformat()
    v_before, _ = on_call_at(a, bearer, schedule_id, later)
    top = Session(b).put(
        f"/api/schedules/{schedule_id}/layers/5",
        {
            "zone": "UTC",
            "start_date": (instant - timedelta(days=1)).date().isoformat(),
            "handoff_minutes": [0],
            "member_user_ids": [first[0] if first else members[0]],
        },
        headers=bearer,
    )
    if not check(
        "replica B puts a layer at the top", top.status == 200, top.body[:200]
    ):
        return
    v2, now_a = on_call_at(a, bearer, schedule_id, later)
    check(
        "replica A's very next answer is the new top layer, at a higher version",
        v2 > v_before and now_a == (first[0] if first else members[0], "layer"),
        f"v{v_before}→v{v2} {now_a}",
    )
    check(
        "…and both replicas agree on it",
        on_call_at(b, bearer, schedule_id, later) == (v2, now_a),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — two replicas, one database, no stale answer")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with (
        AppRunner(APP, port=PORT_A, readiness_path="/health") as a,
        AppRunner(APP, port=PORT_B, readiness_path="/health") as b,
    ):
        tour(a.url(), b.url())
        sessions_span_replicas(a.url(), b.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
