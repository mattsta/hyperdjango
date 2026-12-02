"""The slug in ``/orgs/{slug}/...`` is the request's organization claim.

What was wrong. The mounted router refuses a slug that is not the
organization the request resolved to, and with the default policy the only
claim source was the ``x-org-id`` header. A signed-in member of two
organizations calling ``GET /api/orgs/globex/members`` while their session's
active organization was ``acme`` got 403 "Select it with the organization
header" — a client managing several organizations had to send every
organization twice, in the path and in the header, and keep them in step.

What the fix is. ``install_organizations`` declares the router's prefix a
claim path (``OrgPolicy.claim_paths``); the resolver reads the segment after
it as the claim, exactly as it reads the header — one ``startswith`` and a
split, no database work. A segment naming no membership of the caller selects
nothing (the request resolves as if it named none, and the route answers its
404, the same for an organization that exists and one that does not); the
``switch`` route claims nothing; a header, when present, still wins, and a
disagreeing slug is refused.

What this proves: the member reads globex's roster and detail by URL alone
(200, the globex roster); an existing organization they are not in and a
nonexistent one are both the same 404; a header naming acme on a globex URL
is 403; a key cannot reach another organization by URL (404); under
``allow_switch=False`` a URL naming the non-active membership is refused while
the switch route reaches the service (its own 409) rather than being refused
as a claim; and a path-claimed request issues the same number of statements as
the header-claimed one.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

from hyperdjango import performance as perf_module
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    Statements,
    build_surface,
    close_database,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()


def statements_of(call) -> tuple[int, object]:
    """Statements issued by a synchronous ``TestClient`` call."""
    counter = Statements()
    perf_module._perf_middleware = counter
    try:
        result = call()
    finally:
        perf_module._perf_middleware = None
    return len(counter.sql), result


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, OrgPolicy(require_org=True, direct_add=True))
        service = surface.service
        alice = await make_user("claim-alice")
        bob = await make_user("claim-bob")
        acme = await service.create_org(alice, "acme", "Acme")
        globex = await service.create_org(bob, "globex", "Globex")
        await service.create_org(bob, "initech", "Initech")
        root = await make_user("claim-root", superuser=True)
        await service.add_member(root, globex, alice)
        client = surface.client(alice.username)
        whoami = client.post("/_login", json={"username": alice.username}).json()
        check(
            "alice's active organization is acme",
            whoami["active_org_id"] == acme.id,
            str(whoami),
        )

        print("\n── The URL alone selects the organization ──")
        resp = client.get("/api/orgs/globex/members")
        members = {row["user_id"] for row in resp.json().get("results", [])}
        check(
            "GET /api/orgs/globex/members answers without a header",
            resp.status == 200 and members == {alice.id, bob.id},
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/api/orgs/globex")
        check(
            "GET /api/orgs/globex answers globex",
            resp.status == 200 and resp.json()["id"] == globex.id,
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/api/orgs/acme")
        check("the active organization still answers by URL", resp.status == 200)

        print("\n── Organizations the caller cannot see are one 404 ──")
        seen = client.get("/api/orgs/initech")
        unseen = client.get("/api/orgs/no-such-org")
        check(
            "an existing organization alice is not in is 404",
            seen.status == 404,
            str(seen.status),
        )
        check(
            "a nonexistent organization is the same 404",
            unseen.status == 404 and unseen.json() == seen.json(),
            f"{unseen.status} {unseen.text()} vs {seen.text()}",
        )

        print("\n── A header still wins, and must agree ──")
        resp = client.get("/api/orgs/globex/members", headers={"x-org-id": "acme"})
        check(
            "a header naming acme on a globex URL is refused",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/api/orgs/globex/members", headers={"x-org-id": "globex"})
        check("a header agreeing with the URL is served", resp.status == 200)

        print("\n── A key cannot move by URL ──")
        _key, raw = await service.create_api_key(alice, acme, name="ci", scopes="*")
        machine = surface.key_client(raw)
        resp = machine.get("/api/orgs/globex/members")
        check(
            "an acme key on a globex URL is 404", resp.status == 404, str(resp.status)
        )
        resp = machine.get("/api/orgs/acme/members")
        check("the key reads its own organization by URL", resp.status == 200)

        print("\n── No extra database work for a path claim ──")
        by_path, first = statements_of(lambda: client.get("/api/orgs/globex"))
        by_header, second = statements_of(
            lambda: client.get("/api/orgs/globex", headers={"x-org-id": "globex"})
        )
        check(
            "a path claim costs what a header claim costs",
            by_path == by_header and first.status == second.status == 200,
            f"{by_path} vs {by_header}",
        )
        surface.close()

        print("\n── Switching disabled: the URL is a claim, switch is not ──")
        pinned = build_surface(
            db, OrgPolicy(require_org=True, allow_switch=False, direct_add=True)
        )
        pinned_client = pinned.client(alice.username)
        resp = pinned_client.get("/api/orgs/globex/members")
        check(
            "a URL naming the non-active membership is refused",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )
        resp = pinned_client.get("/api/orgs/acme/members")
        check("the active organization's URL is served", resp.status == 200)
        resp = pinned_client.post("/api/orgs/globex/switch")
        check(
            "the switch route is not a claim: it reaches the service, whose "
            "policy refusal (409) is the answer, not the resolver's 403",
            resp.status == 409 and "allow_switch" in resp.json()["detail"],
            f"{resp.status} {resp.text()}",
        )
        pinned.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
