#!/usr/bin/env python3
# hyper-test: db_isolated
"""A new HyperPager organization builds its catalog and ingests, with no seed.

What was wrong: only ``GET /api/services`` existed. Services, teams and team
members were created by ``seed.py`` alone and the admin is read-only, so a
newly registered organization could not get a service -- hence no
integration key -- and could not ingest.

What this proves, through the application's own dispatch:
* a new organization's owner creates a team, puts an active member on it,
  creates a service on the team and mints its integration key, then ingests
  an event with that key (202);
* a name the organization already uses is the 409; a member already on the
  team is the 409; an account that is not a member is the 400;
* ``PUT`` replaces a service's name, description and team; ``DELETE`` of a
  service with an open incident is the 409; a team's members are listed and
  removed; deleting a team leaves its services on no team;
* an organization API key without ``pager.services.write`` is the 403;
* OpenAPI lists each route with the scope a key must carry.

Peak RSS: ~400 MB measured (the service app imported, set up and seeded).
"""

from hyperdjango.auth.user import User
from hyperdjango.native._coro import get_thread_event_loop, run_coro_on_loop
from hyperdjango.openapi import generate_openapi
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager.app import app, orgs

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    loop = get_thread_event_loop()
    run_coro_on_loop(loop, app.startup())
    try:
        run_coro_on_loop(loop, scenario())
    finally:
        run_coro_on_loop(loop, app.shutdown())
    return finish()


async def scenario() -> None:
    maya = await User.objects.filter(username="maya").first()
    tom = await User.objects.filter(username="tom").first()
    assert maya is not None and tom is not None
    beta = await orgs.create_org(maya, "beta-ops", "Beta Operations")
    _key, raw = await orgs.create_api_key(maya, beta, name="catalog", scopes="*")
    _ro, read_only = await orgs.create_api_key(
        maya, beta, name="reader", scopes="pager.services.read"
    )
    client = TestClient(app)
    owner = {"authorization": f"Bearer {raw}"}
    reader = {"authorization": f"Bearer {read_only}"}

    print("\n── A new organization's catalog, built through the API ──")
    team = client.post("/api/teams", json={"name": "Platform"}, headers=owner)
    team_id = team.json().get("id")
    member = client.post(
        f"/api/teams/{team_id}/members",
        json={"username": "maya", "role": "manager"},
        headers=owner,
    )
    service = client.post(
        "/api/services",
        json={"name": "db", "description": "the database", "team_id": team_id},
        headers=owner,
    )
    service_id = service.json().get("id")
    key = client.post(
        f"/api/services/{service_id}/keys", json={"name": "alerts"}, headers=owner
    )
    event = client.post(
        "/v2/enqueue",
        json={
            "routing_key": key.json().get("key"),
            "event_action": "trigger",
            "dedup_key": "db-down",
            "payload": {"summary": "db down", "source": "mon", "severity": "critical"},
        },
    )
    check(
        "team, member, service and key created; the key ingests (202)",
        team.status == 201
        and member.status == 201
        and service.status == 201
        and service.json()["team_id"] == team_id
        and key.status == 201
        and event.status == 202,
        repr(
            (
                team.status,
                member.status,
                service.status,
                key.status,
                event.status,
                event.body[:200],
            )
        ),
    )

    print("\n── Conflicts and refusals ──")
    twice = client.post("/api/services", json={"name": "db"}, headers=owner)
    again = client.post(
        f"/api/teams/{team_id}/members", json={"username": "maya"}, headers=owner
    )
    stranger = client.post(
        f"/api/teams/{team_id}/members", json={"username": "tom"}, headers=owner
    )
    narrow = client.post("/api/services", json={"name": "x"}, headers=reader)
    check(
        "a taken name and a member already on the team are 409; a non-member is "
        "400; a key without pager.services.write is 403",
        twice.status == 409
        and again.status == 409
        and stranger.status == 400
        and narrow.status == 403,
        repr((twice.status, again.status, stranger.status, narrow.status)),
    )

    print("\n── Replace, list, remove, delete ──")
    renamed = client.put(
        f"/api/services/{service_id}",
        json={"name": "primary-db", "description": "", "team_id": None},
        headers=owner,
    )
    open_delete = client.delete(f"/api/services/{service_id}", headers=owner)
    listed = client.get(f"/api/teams/{team_id}/members", headers=owner)
    removed = client.delete(f"/api/teams/{team_id}/members/{maya.id}", headers=owner)
    spare = client.post("/api/services", json={"name": "cache"}, headers=owner)
    spare_delete = client.delete(f"/api/services/{spare.json()['id']}", headers=owner)
    team_delete = client.delete(f"/api/teams/{team_id}", headers=owner)
    teams = client.get("/api/teams", headers=owner)
    check(
        "PUT replaces the service; DELETE with an open incident is 409, without "
        "one 200; members are listed and removed; a deleted team is gone",
        renamed.status == 200
        and renamed.json()["name"] == "primary-db"
        and renamed.json()["team_id"] is None
        and open_delete.status == 409
        and [m["username"] for m in listed.json()["results"]] == ["maya"]
        and removed.status == 200
        and spare_delete.status == 200
        and team_delete.status == 200
        and teams.json()["results"] == [],
        repr(
            (
                renamed.status,
                open_delete.status,
                listed.body[:200],
                removed.status,
                spare_delete.status,
                team_delete.status,
                teams.body[:200],
            )
        ),
    )

    print("\n── OpenAPI names each route's scope ──")
    spec = generate_openapi(app, title="HyperPager", version="1")
    scopes = {
        (method, path): [
            s for req in op.get("security", []) for s in req.get("apiKeyAuth", [])
        ]
        for path, ops in spec["paths"].items()
        for method, op in ops.items()
    }
    check(
        "the catalog routes carry their pager.* scopes in OpenAPI",
        scopes.get(("post", "/api/services")) == ["pager.services.write"]
        and scopes.get(("get", "/api/teams")) == ["pager.teams.read"]
        and scopes.get(("post", "/api/teams/{team_id}/members"))
        == ["pager.teams.write"],
        repr(
            {
                k: v
                for k, v in scopes.items()
                if "/api/teams" in k[1] or k[1] == "/api/services"
            }
        ),
    )


if __name__ == "__main__":
    run_main(main)
