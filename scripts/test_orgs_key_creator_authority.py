"""An API key acts as its creator — as the creator stands NOW — narrowed by its scopes.

What was wrong. A key principal's permission check was ``"*" in
principal.scopes``, with no reference to what the member who created it may do,
and keys default to ``"*"``. So a plain member's default key passed
``Require.org_permission`` for ``membership.remove``, ``organization.delete``
and ``subscription.change`` — every application route gated on an organization
permission was open to any member's key. Suspending a member left their keys
authenticating with their full roles (suspension bumped the session epoch and
told the key middleware nothing; key verification never read membership). And
deleting a member's account nulled ``created_by_user_id`` through the foreign
key, which the verifier read as "an organization-owned key": the key lived on
with ``"*"`` and no one's authority behind it.

What the fix is. On the verification miss that already read the creator's
roles, the key middleware reads the creator's membership and their permissions
in the organization (one statement for roles and permissions, the same read a
login makes) and caches them with the roles. A key whose creator is not an
ACTIVE member is refused (403); otherwise the principal carries the creator's
permissions, and ``has_org_perm`` passes only a permission the creator holds
AND the key's scopes grant (``"*"`` or the permission named as a scope).
Suspension and reactivation drop the cache at commit. Keys now record
``org_owned`` at minting, so a member's key whose creator was deleted is refused
by name rather than mistaken for the organization's own key.

What this proves, over HTTP through the installed middleware: a member's
default key is refused an owner-only permission and allowed one the member
holds; an admin's key is allowed an admin permission, and a key scoped to one
permission gets that one and nothing else; suspending the admin stops their
already-cached key on the next request while the key row stays active, and
reactivating restores it; demoting the admin narrows their key on the next
request; a key whose creator's account is deleted is refused; an
organization-owned key authenticates but passes no permission check.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import ensure_org_roles
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_creator_authority_keys"
POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
)


class CreatorKey(OrgAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-creator-authority-secret-012345", version=1)]
        key_display_prefix = "sk_ca_"

    id: int = Field(primary_key=True, auto=True)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


def bearer(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    app = None
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(CreatorKey, db=db)
        await ensure_org_roles(db)
        await MeterEngine(db).ensure_tables()

        app = HyperApp(title="creator-authority", debug=False, database=DB_URL)
        app.use(SessionAuth(secret="orgs-creator-authority-session-secret-01"))
        service = install_organizations(
            app, policy=POLICY, api_key_model=CreatorKey, mount_routes=False
        )

        @app.get("/perm/remove")
        @guard(Require.org_member(), Require.org_permission("membership.remove"))
        async def perm_remove(request):
            return Response.json({"ok": True})

        @app.get("/perm/delete")
        @guard(Require.org_member(), Require.org_permission("organization.delete"))
        async def perm_delete(request):
            return Response.json({"ok": True})

        @app.get("/perm/view")
        @guard(Require.org_member(), Require.org_permission("organization.view"))
        async def perm_view(request):
            return Response.json({"ok": True})

        @app.get("/role/admin")
        @guard(Require.org_member(), Require.org_role("admin"))
        async def role_admin(request):
            return Response.json({"ok": True})

        @app.get("/member")
        @guard(Require.org_member())
        async def member_only(request):
            return Response.json({"ok": True})

        owner = await make_user("owner")
        admin = await make_user("admin_user")
        carol = await make_user("carol")
        leaver = await make_user("leaver")
        org = await service.create_org(owner, "acme", "Acme")
        await service.add_member(owner, org, admin, roles=("admin",))
        await service.add_member(owner, org, carol, roles=("member",))
        await service.add_member(owner, org, leaver, roles=("admin",))

        _k, carol_key = await service.create_api_key(carol, org, name="laptop")
        admin_row, admin_key = await service.create_api_key(admin, org, name="deploy")
        _k, narrow_key = await service.create_api_key(
            admin, org, name="remover", scopes="membership.remove"
        )
        _k, read_key = await service.create_api_key(
            admin, org, name="reader", scopes="read"
        )
        _k, leaver_key = await service.create_api_key(leaver, org, name="old")
        org_owned = await CreatorKey.generate(
            org_id=org.id, created_by_user_id=None, name="svc"
        )

        client = TestClient(app)

        print("\n── A key never exceeds its creator ──")
        check(
            "a member's default key is refused an owner-only permission",
            client.get("/perm/delete", headers=bearer(carol_key)).status == 403,
        )
        check(
            "…and a permission an admin holds",
            client.get("/perm/remove", headers=bearer(carol_key)).status == 403,
        )
        check(
            "…and allowed one the member holds",
            client.get("/perm/view", headers=bearer(carol_key)).status == 200,
        )
        check(
            "an admin's key is allowed an admin permission",
            client.get("/perm/remove", headers=bearer(admin_key)).status == 200,
        )
        check(
            "…but not the owner's",
            client.get("/perm/delete", headers=bearer(admin_key)).status == 403,
        )

        print("\n── Scopes narrow it further ──")
        check(
            "a key scoped to one permission gets that permission",
            client.get("/perm/remove", headers=bearer(narrow_key)).status == 200,
        )
        check(
            "…and no other its creator holds",
            client.get("/perm/view", headers=bearer(narrow_key)).status == 403,
        )
        check(
            "a key whose scopes name no permission passes no permission check",
            client.get("/perm/view", headers=bearer(read_key)).status == 403,
        )

        print("\n── Suspension reaches the key at once ──")
        check(
            "the admin's key passes the admin role check (and is now cached)",
            client.get("/role/admin", headers=bearer(admin_key)).status == 200,
        )
        await service.suspend_member(owner, org, admin)
        response = client.get("/member", headers=bearer(admin_key))
        check(
            "after suspension the same key is refused on the next request",
            response.status == 403,
            f"{response.status} {response.text()[:120]}",
        )
        stored = await CreatorKey.objects.using(db).filter(id=admin_row.id).first()
        check("…while the key row itself stays active", stored.is_active is True)
        await service.unsuspend_member(owner, org, admin)
        check(
            "reactivation restores the key",
            client.get("/role/admin", headers=bearer(admin_key)).status == 200,
        )

        print("\n── Demotion narrows the key at once ──")
        await service.set_roles(owner, org, admin, ["member"])
        check(
            "after demotion the key loses the admin permission",
            client.get("/perm/remove", headers=bearer(admin_key)).status == 403,
        )
        check(
            "…and the admin role",
            client.get("/role/admin", headers=bearer(admin_key)).status == 403,
        )

        print("\n── A deleted creator's key stops ──")
        await User.objects.using(db).filter(id=leaver.id).delete()
        response = client.get("/member", headers=bearer(leaver_key))
        check(
            "a key whose creator's account was deleted is refused",
            response.status == 401,
            f"{response.status} {response.text()[:120]}",
        )

        print("\n── An organization-owned key acts by membership, not permission ──")
        check(
            "an organization-owned key authenticates",
            client.get("/member", headers=bearer(org_owned.raw_key)).status == 200,
        )
        check(
            "…and passes no permission check",
            client.get("/perm/view", headers=bearer(org_owned.raw_key)).status == 403,
        )
        check(
            "keys record at minting whether the organization owns them",
            org_owned.instance.org_owned is True and admin_row.org_owned is False,
        )
    finally:
        if app is not None:
            uninstall_organizations(app)
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
