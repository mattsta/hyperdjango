"""Key and invitation listings carry what a client displays.

What was wrong. ``GET /orgs/{slug}/keys`` rendered no ``expires_at`` although
every key row has one, so a client could not show which integrations were
about to stop working; and the route always passed ``include_revoked=True``,
so the listing mixed dead keys into "what authenticates against us" with no
way to ask for either set. The invitation listings (``GET
/orgs/{slug}/invites``, ``GET /invites/pending`` and the 202 body of an
account invitation) rendered ``role_group_id`` — an RBAC row id no client can
display or act on — instead of the role the invitee receives.

What the fix is. ``APIKeySerializer.expires_at`` renders the stored expiry as
the instant it names (null for never; unreadable text as stored, never as
null). The key route lists live keys by default and takes
``?include_revoked=1``. The invitation serializers carry ``role`` by catalog
name, read for a whole page in one statement
(``OrgService.invite_role_names``).

What this proves: a revoked key is absent by default and present with
``include_revoked=1``; an expiring key's ``expires_at`` is the instant it was
minted with and a non-expiring key's is null; the invite listing, the pending
listing and the 202 body name the role (``admin``, ``member``) and carry no
``role_group_id``; the role names of a 3-invite page and a 25-invite page cost
the same one statement.

# hyper-test: db_isolated
"""

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyperdjango.orgs.models import OrgInvite
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    counted,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False)


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY)
        service = surface.service
        owner = await make_user("list-owner")
        guest = await make_user("list-guest")
        org = await service.create_org(owner, "listed", "Listed")
        client = surface.client(owner.username)

        print("\n── Keys: expiry rendered, revoked ones on request ──")
        expiry = datetime.now(UTC) + timedelta(days=3)
        expiring, _ = await service.create_api_key(
            owner, org, name="expiring", expires_at=expiry
        )
        forever, _ = await service.create_api_key(owner, org, name="forever")
        dead, _ = await service.create_api_key(owner, org, name="dead")
        await service.revoke_api_key(owner, org, dead.id)

        resp = client.get("/api/orgs/listed/keys")
        keys = {row["name"]: row for row in resp.json()["results"]}
        check("the key listing answers", resp.status == 200, resp.text())
        check(
            "a revoked key is absent by default",
            set(keys) == {"expiring", "forever"},
            str(sorted(keys)),
        )
        rendered = keys["expiring"]["expires_at"]
        check(
            "an expiring key carries the instant it was minted with",
            rendered is not None and datetime.fromisoformat(rendered) == expiry,
            str(rendered),
        )
        check(
            "a key that never expires renders null",
            keys["forever"]["expires_at"] is None,
        )
        resp = client.get("/api/orgs/listed/keys?include_revoked=1")
        every = {row["name"]: row for row in resp.json()["results"]}
        check(
            "include_revoked=1 adds the revoked key, marked inactive",
            set(every) == {"expiring", "forever", "dead"}
            and every["dead"]["is_active"] is False,
            str(sorted(every)),
        )
        check(
            "the keys were the ones minted",
            expiring.id in {r["id"] for r in every.values()} and forever.id > 0,
        )

        print("\n── Invitations name the role ──")
        await service.invite(owner, org, "alice@example.test", roles=("admin",))
        await service.invite(owner, org, "bob@example.test")
        resp = client.get("/api/orgs/listed/invites")
        listed = {row["email"]: row for row in resp.json()["results"]}
        check(
            "the listing names each invitation's role",
            listed["alice@example.test"]["role"] == "admin"
            and listed["bob@example.test"]["role"] == "member",
            resp.text(),
        )
        check(
            "…and renders no RBAC group id",
            all("role_group_id" not in row for row in listed.values()),
        )
        resp = client.post(
            "/api/orgs/listed/members", json={"user_id": guest.id, "roles": ["admin"]}
        )
        check(
            "an account invitation's 202 body names the role",
            resp.status == 202 and resp.json()["role"] == "admin",
            f"{resp.status} {resp.text()}",
        )
        guest_client = surface.client(guest.username)
        resp = guest_client.get("/api/invites/pending")
        pending = resp.json()["invites"]
        check(
            "the invitee's pending listing names the role",
            len(pending) == 1 and pending[0]["role"] == "admin",
            resp.text(),
        )

        print("\n── One statement for a page's role names, whatever its size ──")
        for n in range(22):
            await service.invite(owner, org, f"bulk{n}@example.test", roles=("admin",))
        small = (
            await OrgInvite.objects.using(db)
            .filter(org_id=org.id)
            .order_by("id")
            .limit(3)
            .all()
        )
        large = await OrgInvite.objects.using(db).filter(org_id=org.id).all()
        small_n, small_names = await counted(lambda: service.invite_role_names(small))
        large_n, large_names = await counted(lambda: service.invite_role_names(large))
        check(
            f"3 invitations and {len(large)} invitations cost the same statements",
            small_n == large_n == 1,
            f"{small_n} vs {large_n}",
        )
        check(
            "every invitation of the large page is named",
            set(large_names) == {i.id for i in large} and len(small_names) == 3,
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
