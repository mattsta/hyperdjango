"""Who may confer which role inside an organization, and which roles exist there.

What was wrong. Every membership verb authorized on a permission alone —
``membership.change_roles`` for ``set_roles``, ``membership.add`` for
``add_member`` and ``invite``, ``membership.remove`` for removal and
suspension — and every one of those is held by ``admin``. Nothing compared the
role being conferred, or the member being acted on, with the actor's own
standing. An administrator therefore granted themselves ``owner`` in one call,
then demoted the founder (whom the last-owner rule no longer protected, since
the administrator was now an owner too), invited an outsider as owner, added a
member as owner, and removed or suspended other owners. The two owner-only
verbs, transfer and deactivation, were one call away for every admin.

Separately, the role vocabulary was every group in the deployment: a role name
fell back to ANY global group, so an organization admin granted ``staff`` or
``superuser`` scoped to their organization, and the group's global permissions
then applied to that member inside it. And the organization templates were
the platform's own global groups by name — ``admin`` is also the platform's
convention for a site administrator — so a site-wide ``admin`` grant carried
``membership.add``/``remove``/``change_roles`` into every organization its
holder joined, where they administered it as a plain member.

What the fix is. Organization roles are a catalog (``hyperdjango.orgs.roles``)
with a rank each; their groups carry ``org_rank`` and live under their own
``org:`` group names, apart from every platform group. An actor confers or
withdraws only roles at or below their own highest rank, and acts only on
members who do not outrank them; ``owner`` holds the top rank alone. Only a
group carrying ``org_rank`` resolves inside an organization. A site-wide grant
of an organization role grants nothing — the permission checker's role-tree
seeds leave it out — and the checker refuses to write one.

What this proves, on a real database: every escalation path the audit probed
is refused AND leaves the rows as they were; the legitimate grants at or below
the actor's rank still work; a platform group and an unregistered global group
are refused by name inside an organization while a registered application role
is granted; a deployment's pre-existing site-wide ``admin`` group stays a
separate platform group whose holder gets neither the organization role's name
nor its permissions inside an organization; and the policy export carries
``org_rank`` so an import cannot demote a template back into a platform group.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import OrgRoleScopeError, PermissionChecker
from hyperdjango.auth.user import (
    Group,
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.roles import (
    display_role,
    org_role,
    register_org_role,
    role_group_name,
    roles_in_org,
)
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

# An application role, declared the way a product declares one.
APP_ROLE = "reviewer_role_ceiling"
register_org_role(APP_ROLE, rank=30)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def scoped_roles(db, user_id: int, org_id: int) -> list[str]:
    """The role names granted inside the organization itself."""
    rows = (
        await UserGroup.objects.using(db)
        .select_related("group_id")
        .filter(user_id=user_id, tenant_id=org_id)
        .all()
    )
    return sorted(
        display_role(row.group_id.name) for row in rows if row.group_id is not None
    )


async def refused(coro, error: type[Exception]) -> bool:
    """True when the awaited call raised exactly the refusal expected."""
    try:
        await coro
    except error:
        return True
    return False


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()

        # A deployment that already used "admin" as its site-administrator
        # group before installing organizations.
        checker = PermissionChecker(db)
        preexisting = await checker.create_group("admin")
        site_admin = await make_user("siteadmin")
        await checker.add_user_to_group(site_admin.id, preexisting.id)

        roles = await ensure_org_roles(db)
        check(
            "ensure_org_roles writes each template's rank onto its group",
            {name: group.org_rank for name, group in roles.items()}
            == {"owner": 100, "admin": 50, "billing": 20, "member": 10, APP_ROLE: 30},
            str({name: group.org_rank for name, group in roles.items()}),
        )
        untouched = await Group.objects.using(db).filter(id=preexisting.id).first()
        check(
            "a pre-existing platform group named like a template is left alone: "
            "the template is a group of its own",
            roles["admin"].id != preexisting.id
            and roles["admin"].name == role_group_name("admin")
            and untouched.name == "admin"
            and untouched.org_rank is None,
            f"template={roles['admin'].name!r} platform={untouched.name!r}",
        )

        service = OrgService(db, POLICY)
        founder = await make_user("founder")
        admin = await make_user("admin_user")
        carol = await make_user("carol")
        dave = await make_user("dave")
        erin = await make_user("erin")
        co_owner = await make_user("co_owner")
        org = await service.create_org(founder, "acme", "Acme")
        await service.add_member(founder, org, admin, roles=("admin",))
        await service.add_member(founder, org, carol, roles=("member",))
        await service.add_member(founder, org, co_owner, roles=("owner",))

        print("\n── An admin cannot reach ownership ──")
        check(
            "an admin granting themselves owner is refused",
            await refused(
                service.set_roles(admin, org, admin, ["admin", "owner"]),
                OrgAuthorizationError,
            ),
        )
        check(
            "…and their roles are unchanged",
            await scoped_roles(db, admin.id, org.id) == ["admin"],
            str(await scoped_roles(db, admin.id, org.id)),
        )
        check(
            "an admin demoting the founder is refused",
            await refused(
                service.set_roles(admin, org, founder, ["member"]),
                OrgAuthorizationError,
            ),
        )
        check(
            "…and the founder is still the owner",
            await scoped_roles(db, founder.id, org.id) == ["owner"],
        )
        invites_before = await OrgInvite.objects.using(db).filter(org_id=org.id).count()
        check(
            "an admin inviting someone as owner is refused",
            await refused(
                service.invite(admin, org, "x@example.test", roles=("owner",)),
                OrgAuthorizationError,
            ),
        )
        check(
            "…and no invitation row was written",
            await OrgInvite.objects.using(db).filter(org_id=org.id).count()
            == invites_before,
        )
        check(
            "an admin adding a member as owner is refused",
            await refused(
                service.add_member(admin, org, dave, roles=("owner",)),
                OrgAuthorizationError,
            ),
        )
        check(
            "…and no membership row was written",
            await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=dave.id)
            .first()
            is None,
        )
        check(
            "an admin removing an owner (not the last) is refused",
            await refused(
                service.remove_member(admin, org, co_owner), OrgAuthorizationError
            ),
        )
        check(
            "an admin suspending an owner is refused",
            await refused(
                service.suspend_member(admin, org, co_owner), OrgAuthorizationError
            ),
        )
        held = (
            await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=co_owner.id)
            .first()
        )
        check(
            "…and the co-owner is still an active owner",
            held is not None
            and held.state is MembershipState.ACTIVE
            and await scoped_roles(db, co_owner.id, org.id) == ["owner"],
        )

        print("\n── Grants at or below the actor's rank still work ──")
        check(
            "an admin makes a member an admin (their own rank)",
            await service.set_roles(admin, org, carol, ["admin"]) == ["admin"],
        )
        await service.set_roles(admin, org, carol, ["member"])
        await service.add_member(admin, org, dave, roles=(APP_ROLE,))
        check(
            "an admin grants a registered application role ranked below them",
            await scoped_roles(db, dave.id, org.id) == [APP_ROLE],
        )
        owner_invite, _token = await service.invite(
            founder, org, "heir@example.test", roles=("owner",)
        )
        check("an owner may invite an owner", owner_invite.id is not None)
        check(
            "an admin may not resend an owner invitation (it hands out a fresh "
            "owner credential)",
            await refused(
                service.resend_invite(admin, org, owner_invite.id),
                OrgAuthorizationError,
            ),
        )
        check(
            "an admin may not withdraw an owner invitation",
            await refused(
                service.revoke_invite(admin, org, owner_invite.id),
                OrgAuthorizationError,
            ),
        )
        await service.set_roles(founder, org, carol, ["owner"])
        check(
            "an owner grants owner",
            await scoped_roles(db, carol.id, org.id) == ["owner"],
        )
        await service.set_roles(founder, org, carol, ["member"])

        print("\n── Only organization roles exist inside an organization ──")
        await checker.ensure_group("staff")
        await checker.ensure_group("superuser")
        await checker.ensure_group("support")
        for name in ("staff", "superuser", "support"):
            check(
                f"granting the platform group {name!r} inside the org is refused",
                await refused(
                    service.set_roles(admin, org, carol, ["member", name]),
                    OrgPolicyError,
                ),
            )
        check(
            "…and carol still holds only member",
            await scoped_roles(db, carol.id, org.id) == ["member"],
        )
        check(
            "adding a member with a platform group is refused",
            await refused(
                service.add_member(admin, org, erin, roles=("staff",)), OrgPolicyError
            ),
        )
        check(
            "the registered application role is in the catalog at its rank",
            org_role(APP_ROLE) is not None and org_role(APP_ROLE).rank == 30,
        )

        print("\n── A site-wide grant of an organization role grants nothing ──")
        await service.add_member(founder, org, site_admin, roles=("member",))
        victim = await make_user("victim")
        await service.add_member(founder, org, victim, roles=("member",))
        check(
            "a site-wide 'admin' holder who is a plain member cannot remove members",
            await refused(
                service.remove_member(site_admin, org, victim), OrgAuthorizationError
            ),
        )
        check(
            "…and the victim is still a member",
            await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=victim.id)
            .first()
            is not None,
        )
        fresh = await User.objects.using(db).filter(id=site_admin.id).first()
        with org_context(org.id):
            in_org = await PermissionChecker(db).has_perm(fresh, "membership.remove")
        names = await roles_in_org(PermissionChecker(db), site_admin.id, org.id)
        check(
            "the site-wide grant gives no organization permission inside the org",
            in_org is False,
        )
        check(
            "…and the site's own 'admin' group does not surface as the "
            "organization's 'admin' role there",
            "admin" not in names,
            str(names),
        )
        check(
            "the checker refuses to write a new site-wide grant of an org role",
            await refused(
                checker.grant_role(victim.id, role_group_name("admin"), tenant=None),
                OrgRoleScopeError,
            )
            and await refused(
                checker.add_user_to_group(victim.id, roles["owner"].id),
                OrgRoleScopeError,
            ),
        )
        check(
            "…and wrote no row",
            await UserGroup.objects.using(db)
            .filter(user_id=victim.id, tenant_id=None)
            .count()
            == 0,
        )

        print("\n── The rank survives a policy round trip ──")
        exported = await checker.export_policy()
        admin_row = next(
            g for g in exported["groups"] if g["name"] == role_group_name("admin")
        )
        check(
            "the policy export carries org_rank",
            admin_row["org_rank"] == 50,
            str(admin_row),
        )
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
