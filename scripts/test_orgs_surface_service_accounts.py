"""Service accounts act through the API as a bounded role, and keys rotate
with an overlap window.

What was wrong. An organization-owned key (``created_by_user_id=None``,
``org_owned=True``) was representable, but ``create_api_key`` always stamped
the actor as creator, so none could be minted; one that existed passed no
permission, and every management route answered it 401 because
``_acting_user_id`` only knew users. There was no rotation: replacing a key
meant revoking it and breaking every deployment that still held it, or minting
a second one and remembering to revoke the first.

What the fix is. ``create_api_key(..., service_role=)`` mints a service account
on ``apikey.manage``: an organization-owned key acting as an organization role
the minter could grant a person (never ``owner``). The key middleware resolves
that role's permissions in the organization; the routes act as a
``ServiceActor`` whose authority is those permissions, after the route's scope
check — its own organization only, never an operator, never an owner, and it
mints no keys and defines no roles. ``rotate_api_key(actor, org, key_id,
overlap=)`` mints a successor with the same name, scopes and owner and bounds
the old key's ``expires_at`` to ``now + overlap``: an interval, after which the
old key stops by itself.

What this proves: a member cannot mint a service account and an admin cannot
mint one as owner or as a role ranked above them; an admin-role service
account invites through the route, the invitation and the audit row naming the
service, not a person; a member-role service account is refused the same call;
a service account cannot mint a key or re-role anyone above its own rank; an
organization key without a role acts as nobody (403); a rotated key keeps
working within its overlap beside its successor, a key rotated with no
overlap stops at once, and a superseded key cannot be rotated again.

# hyper-test: db_isolated
"""

import asyncio
import sys
from datetime import timedelta
from pathlib import Path

from hyperdjango.audit import ActivityEvent
from hyperdjango.orgs.models import OrgInvite
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.principal import ServiceActor
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgPolicyError,
    OrgValidationError,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    SurfaceKey,
    build_surface,
    close_database,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)


async def refusal(call) -> str:
    try:
        await call()
    except (OrgAuthorizationError, OrgValidationError, OrgPolicyError) as exc:
        return type(exc).__name__
    return ""


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY)
        service = surface.service
        owner = await make_user("svc-owner")
        admin = await make_user("svc-admin")
        member = await make_user("svc-member")
        org = await service.create_org(owner, "servicing", "Servicing")
        await service.add_member(owner, org, admin, roles=("admin",))
        await service.add_member(owner, org, member, roles=("member",))
        await service.create_role(owner, org, "deputy", rank=90)

        print("\n── Who may mint a service account, as what ──")
        check(
            "a member (no apikey.manage) cannot",
            await refusal(
                lambda: service.create_api_key(
                    member, org, name="bot", service_role="member"
                )
            )
            == "OrgAuthorizationError",
        )
        check(
            "nobody mints one as owner",
            await refusal(
                lambda: service.create_api_key(
                    owner, org, name="bot", service_role="owner"
                )
            )
            == "OrgValidationError",
        )
        check(
            "an admin cannot mint one as a role ranked above them",
            await refusal(
                lambda: service.create_api_key(
                    admin, org, name="bot", service_role="deputy"
                )
            )
            == "OrgAuthorizationError",
        )
        admin_bot, admin_raw = await service.create_api_key(
            admin, org, name="provisioner", scopes="orgs.members", service_role="admin"
        )
        check(
            "an admin mints an admin-role service account the organization owns",
            admin_bot.org_owned
            and admin_bot.created_by_user_id is None
            and admin_bot.service_role == "admin",
        )
        member_bot, member_raw = await service.create_api_key(
            admin, org, name="reader", scopes="*", service_role="member"
        )

        print("\n── The service account acts through the routes, bounded ──")
        bot = surface.key_client(admin_raw)
        resp = bot.post("/api/orgs/servicing/invites", json={"email": "hire@x.test"})
        check("the admin-role service account invites", resp.status == 201, resp.text())
        invite = await OrgInvite.objects.using(db).filter(email="hire@x.test").first()
        check(
            "…the invitation names no person as its issuer",
            invite is not None and invite.invited_by_user_id is None,
        )
        audit = (
            await ActivityEvent.objects.using(db)
            .filter(tenant_id=org.id, verb="invite")
            .order_by("-id")
            .first()
        )
        check(
            "…and the audit row names the service account",
            audit is not None
            and audit.actor_id is None
            and audit.actor_username == f"service:org{org.id}:key{admin_bot.id}",
            "" if audit is None else audit.actor_username,
        )
        weak = surface.key_client(member_raw)
        resp = weak.post("/api/orgs/servicing/invites", json={"email": "x2@x.test"})
        check(
            "a member-role service account is refused the same call",
            resp.status == 403,
            resp.text(),
        )
        resp = weak.post("/api/orgs/servicing/keys", json={"name": "spawn"})
        check("a service account cannot mint keys", resp.status == 403, resp.text())

        actor = ServiceActor(
            org_id=org.id,
            key_id=admin_bot.id,
            role="admin",
            permissions=frozenset({"membership.change_roles", "membership.add"}),
        )
        check(
            "a service account cannot re-role anyone above its role's rank",
            await refusal(lambda: service.set_roles(actor, org, member, ["owner"]))
            == "OrgAuthorizationError",
        )
        check(
            "…nor act in another organization",
            await refusal(
                lambda: service.invite(
                    ServiceActor(
                        org_id=org.id + 999,
                        key_id=admin_bot.id,
                        role="admin",
                        permissions=actor.permissions,
                    ),
                    org,
                    "elsewhere@x.test",
                )
            )
            == "OrgAuthorizationError",
        )

        print("\n── An organization key without a role acts as nobody ──")
        minted = await SurfaceKey.generate(
            db=db, org_id=org.id, created_by_user_id=None, name="legacy", scopes="*"
        )
        bare, bare_raw = minted.instance, minted.raw_key
        resp = surface.key_client(bare_raw).post(
            "/api/orgs/servicing/invites", json={"email": "x3@x.test"}
        )
        check(
            "its management calls are 403, not acted on",
            resp.status == 403 and bare.org_owned,
            resp.text(),
        )

        print("\n── Rotation with an overlap window ──")
        old, old_raw = await service.create_api_key(member, org, name="ci")
        new, new_raw, retired = await service.rotate_api_key(
            member, org, old.id, overlap=timedelta(minutes=10)
        )
        check(
            "the successor carries the name, scopes and creator",
            new.name == "ci"
            and new.created_by_user_id == member.id
            and new.rotated_from_id == old.id
            and new.id != old.id,
        )
        check(
            "the replaced key is marked superseded", retired.superseded_at is not None
        )
        for label, raw in (("the old key", old_raw), ("the new key", new_raw)):
            resp = surface.key_client(raw).get("/api/orgs/servicing")
            check(f"{label} works inside the overlap", resp.status == 200, resp.text())
        check(
            "a superseded key cannot be rotated again",
            await refusal(
                lambda: service.rotate_api_key(
                    member, org, old.id, overlap=timedelta(0)
                )
            )
            == "OrgPolicyError",
        )
        _n2, n2_raw, _r = await service.rotate_api_key(
            member, org, new.id, overlap=timedelta(0)
        )
        resp = surface.key_client(new_raw).get("/api/orgs/servicing")
        check(
            "a key rotated with no overlap stops at once",
            resp.status == 401,
            str(resp.status),
        )
        resp = surface.key_client(n2_raw).get("/api/orgs/servicing")
        check("…and its successor works", resp.status == 200)
        check(
            "an overlap past the ceiling is refused",
            await refusal(
                lambda: service.rotate_api_key(
                    member, org, _n2.id, overlap=timedelta(days=365)
                )
            )
            == "OrgValidationError",
        )
        resp = surface.client(member.username).post(
            f"/api/orgs/servicing/keys/{_n2.id}/rotate", json={"overlap_seconds": 30}
        )
        body = resp.json()
        check(
            "the route rotates and says when the old key stops",
            resp.status == 201 and body["key"] and body["previous_expires_at"],
            resp.text(),
        )
        check(
            "a service account cannot rotate keys",
            await refusal(
                lambda: service.rotate_api_key(
                    actor, org, member_bot.id, overlap=timedelta(0)
                )
            )
            == "OrgAuthorizationError",
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
