"""The role catalog is readable, and an organization defines roles of its own
without anybody raising their own authority.

What was wrong. Organization-owned roles were representable (a group with the
organization's ``tenant_id`` and an ``org_rank``) and honoured by the grant
path, but no verb or route created, changed, listed or deleted them — an
application wrote RBAC rows by hand, with no rank or permission ceiling — and
no client could read which roles exist, what they carry and which the caller
may hand out.

What the fix is. ``GET /orgs/{slug}/roles`` (``OrgService.role_catalog``)
lists the catalog and the organization's own roles with rank, permissions
(read from the database) and ``assignable``. ``create_role``/``update_role``/
``delete_role`` (``POST``/``PATCH``/``DELETE /orgs/{slug}/roles``) require
``organization.change`` and hold the definer below themselves: the rank
strictly below the actor's own, every permission one the actor holds and that
exists, never an operator permission, a name no catalog role has; a role is
deleted only when nobody holds it and no live invitation confers it. Every
change is audited in the organization's trail; a permission change reaches
holders through the organization's generation.

What this proves: a member reads the catalog with the templates' ranks and
permissions and may assign only roles at or below their own; an admin defines
"agent" (rank 30) and grants it; a role at the admin's own rank, one above it,
one carrying a permission the admin lacks, an operator permission, an unknown
permission and a catalog name are each refused with no group written; an
update reaches the holder's permissions and raises the organization's generation; a
member cannot define roles; an admin cannot edit a role the owner ranked above
them; a held role is not deleted, an unheld one is.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker, org_generation
from hyperdjango.auth.user import Group
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.roles import role_group_name
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgPolicyError,
    OrgValidationError,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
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
        owner = await make_user("cat-owner")
        admin = await make_user("cat-admin")
        member = await make_user("cat-member")
        org = await service.create_org(owner, "cataloged", "Cataloged")
        await service.add_member(owner, org, admin, roles=("admin",))
        await service.add_member(owner, org, member, roles=("member",))

        print("\n── The catalog, as a member reads it ──")
        resp = surface.client(member.username).get("/api/orgs/cataloged/roles")
        roles = {row["name"]: row for row in resp.json()["roles"]}
        check(
            "the templates are listed with their ranks",
            resp.status == 200
            and {name: row["rank"] for name, row in roles.items()}
            == {"owner": 100, "admin": 50, "billing": 20, "member": 10},
            resp.text(),
        )
        check(
            "…and the permissions their groups carry",
            "organization.audit" in roles["admin"]["permissions"]
            and roles["member"]["permissions"]
            == ["apikey.create", "organization.view"],
            str(roles["member"]),
        )
        check(
            "a member may assign only roles at or below their own",
            [n for n, r in roles.items() if r["assignable"]] == ["member"],
        )

        print("\n── An admin defines a role below themselves ──")
        admin_client = surface.client(admin.username)
        resp = admin_client.post(
            "/api/orgs/cataloged/roles",
            json={
                "name": "agent",
                "rank": 30,
                "permissions": ["organization.view", "apikey.create"],
            },
        )
        check(
            "rank 30 with the admin's own permissions is created",
            resp.status == 201 and resp.json()["owned"] is True,
            resp.text(),
        )
        await service.set_roles(admin, org, member, ["member", "agent"])
        check(
            "…and granted like any organization role",
            (await service.member_roles(org, [member.id]))[member.id]
            == ["agent", "member"],
        )
        audited = (
            await ActivityEvent.objects.using(db)
            .filter(tenant_id=org.id, verb="create_role")
            .count()
        )
        check("the definition is in the organization's audit trail", audited == 1)

        print("\n── Nobody raises their own authority ──")
        groups_before = await Group.objects.using(db).filter(tenant_id=org.id).count()
        cases = (
            ("the admin's own rank", {"rank": 50}, "OrgAuthorizationError"),
            ("a rank above the admin", {"rank": 60}, "OrgAuthorizationError"),
            (
                "a permission the admin lacks",
                {"rank": 30, "permissions": ("subscription.change",)},
                "OrgAuthorizationError",
            ),
            (
                "an operator permission",
                {"rank": 30, "permissions": ("subscription.admin",)},
                "OrgValidationError",
            ),
            (
                "a permission that does not exist",
                {"rank": 30, "permissions": ("widget.frob",)},
                "OrgValidationError",
            ),
        )
        for label, kwargs, expected in cases:
            got = await refusal(
                lambda kwargs=kwargs: service.create_role(admin, org, "lead", **kwargs)
            )
            check(f"{label} is refused", got == expected, got)
        check(
            "a catalog name is refused",
            await refusal(lambda: service.create_role(admin, org, "billing", rank=5))
            == "OrgPolicyError",
        )
        check(
            "a taken name is refused",
            await refusal(lambda: service.create_role(admin, org, "agent", rank=5))
            == "OrgPolicyError",
        )
        check(
            "…and no group was written by any refusal",
            await Group.objects.using(db).filter(tenant_id=org.id).count()
            == groups_before,
        )
        check(
            "a member cannot define roles at all",
            await refusal(lambda: service.create_role(member, org, "helper", rank=5))
            == "OrgAuthorizationError",
        )

        print("\n── Updates reach the holders ──")
        before = org_generation(org.id)
        updated = await service.update_role(
            admin,
            org,
            "agent",
            permissions=["organization.view", "apikey.create", "membership.add"],
        )
        scoped = await PermissionChecker(db).roles_and_scoped_permissions(
            member.id, permissions_in=TenantKey.org(org.id)
        )
        check(
            "the holder now has the added permission",
            "membership.add" in scoped.permissions
            and "membership.add" in updated.permissions,
        )
        check(
            "the organization's generation was raised",
            org_generation(org.id) > before,
        )
        await service.create_role(owner, org, "deputy", rank=90)
        check(
            "an admin cannot edit a role the owner ranked above them",
            await refusal(lambda: service.update_role(admin, org, "deputy", rank=40))
            == "OrgAuthorizationError",
        )

        print("\n── Deletion ──")
        check(
            "a held role is not deleted",
            await refusal(lambda: service.delete_role(admin, org, "agent"))
            == "OrgPolicyError",
        )
        await service.set_roles(admin, org, member, ["member"])
        resp = admin_client.delete("/api/orgs/cataloged/roles/agent")
        check("an unheld role is deleted", resp.status == 204, resp.text())
        check(
            "…and its group is gone",
            not await Group.objects.using(db)
            .filter(name=role_group_name("agent"), tenant_id=org.id)
            .exists(),
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
