"""Organization roles are groups of their own, and never reach the site scope.

What was wrong, first. The organization role templates (``owner``, ``admin``,
``billing``, ``member``) were global groups stored under those bare names, the
same names a deployment may already use for platform groups — ``admin`` is the
platform's own convention for a site administrator (``Require.role("admin")``).
``ensure_org_roles`` resolved the clash by CONVERTING an existing platform group
of a template's name in place: it wrote ``org_rank`` onto the site's ``admin``
group, after which every site-wide grant of it counted nowhere (the role-tree
seeds leave site-wide grants of organization roles out). Installing
organizations therefore silently revoked every site administrator, with a log
warning as the only trace.

What was wrong, second. The role-tree seeds excluded a site-wide grant OF an
organization role, but not a platform group that INHERITS from one: the
recursive walk followed ``parent_id`` wherever it led. A platform group whose
parent (or any ancestor) was an organization template carried the template's
organization permissions — ``membership.remove`` and the rest — into the
site-wide scope and into every organization its holders joined.

What the fix is. An organization role is stored under its own group name,
``org:<role>`` (``role_group_name``), tied to ``org_rank`` by a table CHECK, so
the site's ``admin`` and the organization ``admin`` are two rows and no
conversion exists; clients still see ``admin``. Inside an organization a
catalog name means the organization role only (``org_role_set``). A platform
group may not have an organization role as ancestor: ``set_group_parent`` and
``create_group`` refuse the edge (``GroupKindError``), and every role-tree walk
stops where a platform group's parent is an organization role, so an edge
written any other way grants nothing.

What this proves, on a real database: a deployment with a platform ``admin``
group, a site-wide grant of it and a site-wide permission on it installs
organizations and its site admin still holds the ``admin`` group, the
permission, and passes ``Require.role("admin")``, while the organization's
``admin`` is a different group; an organization admin holds that role inside
their organization (``Require.org_role("admin")`` passes there) but gains no
site-admin group, no site permission and fails ``Require.role("admin")`` even
with their organization active; the site admin, as a plain member, does not
pass ``Require.org_role("admin")``; a platform group named into the
organization namespace is refused by the table; a platform group parented under
an organization template is refused by both writers and nothing is written; an
existing such edge inserted raw grants none of the template's permissions
site-wide, inside an organization, in the role tree or in the explanation; and
ordinary inheritance — platform under platform, an organization role under a
platform group — still works.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import GroupKindError, PermissionChecker
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import (
    Group,
    SessionUser,
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardContext
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import role_group_name, roles_in_org
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.request import Request
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

# The site's own permission, held through the platform "admin" group.
SITE_PERM = "view_site"
SITE_MODEL = "site"


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def session_user(db, user: User) -> SessionUser:
    """The user's session exactly as a login materializes it."""
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    return SessionUser(session)


def request_for(user: SessionUser) -> Request:
    request = Request(method="GET", path="/", headers={})
    request.user = user
    request.api_principal = None
    return request


async def allows(requirement, user: SessionUser, org_id: int | None) -> bool:
    """Whether the real guard requirement passes for this user."""
    ctx = GuardContext()
    if org_id is None:
        return await requirement.evaluate_fn(request_for(user), ctx) is None
    with org_context(org_id):
        return await requirement.evaluate_fn(request_for(user), ctx) is None


async def refused(coro, error: type[Exception]) -> bool:
    try:
        await coro
    except error:
        return True
    return False


async def table_refuses(coro, constraint: str) -> str:
    """The database's refusal message when it names ``constraint``, else ''."""
    try:
        await coro
    # blind-except: the driver's constraint error has no narrower public type;
    # the message is checked for the constraint's name, and anything else is
    # reported as the failure it is.
    except Exception as exc:
        text = str(exc)
        return text if constraint in text else f"<other error: {text}>"
    return ""


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    register_org_requirements()
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        checker = PermissionChecker(db)

        # A deployment that already runs a site-administrator group named
        # "admin", with a site permission on it, before organizations exist.
        site_group = await checker.create_group("admin")
        await checker.create_default_permissions(SITE_MODEL, "Site")
        await checker.grant_group_perm(site_group.id, SITE_PERM, SITE_MODEL)
        site_admin = await make_user("identity_site_admin")
        await checker.add_user_to_group(site_admin.id, site_group.id)

        print("\n── Installing organizations leaves the site's admin alone ──")
        roles = await ensure_org_roles(db)
        platform = await Group.objects.using(db).filter(id=site_group.id).first()
        check(
            "the platform 'admin' group is untouched (same row, no rank)",
            platform.name == "admin" and platform.org_rank is None,
            f"name={platform.name!r} org_rank={platform.org_rank!r}",
        )
        check(
            "the organization 'admin' template is a different group, in its "
            "own namespace",
            roles["admin"].id != site_group.id
            and roles["admin"].name == role_group_name("admin")
            and roles["admin"].org_rank == 50,
            f"id={roles['admin'].id} name={roles['admin'].name!r}",
        )
        check(
            "the site-wide grant still counts: the site admin holds 'admin'",
            "admin" in await checker.get_user_group_names(site_admin.id),
            str(await checker.get_user_group_names(site_admin.id)),
        )
        fresh = await User.objects.using(db).filter(id=site_admin.id).first()
        check(
            "and still has the site permission site-wide",
            await PermissionChecker(db).has_perm(fresh, f"{SITE_MODEL}.{SITE_PERM}"),
        )

        install_session_enrichment(POLICY)
        service = OrgService(db, POLICY)
        founder = await make_user("identity_founder")
        org_admin = await make_user("identity_org_admin")
        org_a = await service.create_org(founder, "identity-a", "Identity A")
        org_b = await service.create_org(founder, "identity-b", "Identity B")
        await service.add_member(founder, org_a, org_admin, roles=("admin",))
        await service.add_member(founder, org_a, site_admin, roles=("member",))

        site_session = await session_user(db, site_admin)
        check(
            "the site admin passes Require.role('admin') after installation",
            await allows(Require.role("admin"), site_session, None),
            str(sorted(site_session.groups)),
        )
        check(
            "and their session carries the site permission",
            site_session.has_perm(f"{SITE_MODEL}.{SITE_PERM}"),
        )

        grants = (
            await UserGroup.objects.using(db)
            .filter(user_id=org_admin.id, tenant_id=org_a.id)
            .all()
        )
        check(
            "the organization admin grant names the template, not the site group",
            [g.group_id for g in grants] == [roles["admin"].id],
            str([g.group_id for g in grants]),
        )

        print("\n── An organization admin has no site-admin power ──")
        admin_session = await session_user(db, org_admin)
        check(
            "the org admin's session is acting in organization A",
            admin_session.org_id == org_a.id,
            str(admin_session.org_id),
        )
        check(
            "…and holds 'admin' there by its catalog name",
            await allows(Require.org_role("admin"), admin_session, org_a.id),
            str(sorted(admin_session.org_roles)),
        )
        check(
            "the org admin's site-wide groups do not include 'admin'",
            "admin" not in admin_session.groups,
            str(sorted(admin_session.groups)),
        )
        check(
            "Require.role('admin') refuses the org admin, even with org A active",
            not await allows(Require.role("admin"), admin_session, org_a.id)
            and not await allows(Require.role("admin"), admin_session, None),
        )
        admin_user = await User.objects.using(db).filter(id=org_admin.id).first()
        site_wide = await PermissionChecker(db).has_perm(
            admin_user, f"{SITE_MODEL}.{SITE_PERM}"
        )
        with org_context(org_a.id):
            inside = await PermissionChecker(db).has_perm(
                admin_user, f"{SITE_MODEL}.{SITE_PERM}"
            )
            org_power = await PermissionChecker(db).has_perm(
                admin_user, "membership.remove"
            )
        check(
            "the org admin has no site permission, site-wide or inside org A",
            site_wide is False and inside is False,
        )
        check(
            "…while holding the organization's own permission inside it",
            org_power is True,
        )
        check(
            "the RBAC name inside org A is the namespaced group, never 'admin'",
            "admin"
            not in await checker.get_user_group_names(
                org_admin.id, tenant=TenantKey.org(org_a.id)
            ),
            str(
                await checker.get_user_group_names(
                    org_admin.id, tenant=TenantKey.org(org_a.id)
                )
            ),
        )
        check(
            "the org admin holds nothing in organization B",
            not await allows(Require.org_role("admin"), admin_session, org_b.id),
        )

        print("\n── The site admin is not the organization's admin ──")
        site_session = await session_user(db, site_admin)
        check(
            "a site admin who is a plain member does not pass "
            "Require.org_role('admin') in that organization",
            not await allows(Require.org_role("admin"), site_session, org_a.id),
            str(sorted(site_session.org_roles)),
        )
        check(
            "…and the roles read back from the database say the same",
            await roles_in_org(checker, site_admin.id, org_a.id) == {"member"},
            str(sorted(await roles_in_org(checker, site_admin.id, org_a.id))),
        )

        print("\n── A platform group cannot carry an organization name ──")
        refusal = await table_refuses(
            Group(name=role_group_name("impostor")).save(db=db),
            "chk_hyper_groups_org_role_namespace",
        )
        check(
            "a platform group named into the organization namespace is refused "
            "by the table",
            refusal.startswith("<") is False and refusal != "",
            refusal,
        )
        refusal = await table_refuses(
            Group(name="unscoped_rank", org_rank=30).save(db=db),
            "chk_hyper_groups_org_role_namespace",
        )
        check(
            "an organization role outside the namespace is refused by the table",
            refusal.startswith("<") is False and refusal != "",
            refusal,
        )

        print("\n── A platform group may not inherit from an organization role ──")
        auditors = await checker.create_group("identity_auditors")
        check(
            "set_group_parent refuses a platform group under an org template",
            await refused(
                checker.set_group_parent(auditors.id, roles["admin"].id),
                GroupKindError,
            ),
        )
        reread = await Group.objects.using(db).filter(id=auditors.id).first()
        check("…and wrote no parent", reread.parent_id is None, str(reread.parent_id))
        # A platform group that already sits under the template (written raw,
        # the way an import or a hand-written UPDATE would).
        bridge = await checker.create_group("identity_bridge")
        await db.execute(
            "UPDATE hyper_groups SET parent_id = $1 WHERE id = $2",
            roles["admin"].id,
            bridge.id,
        )
        check(
            "…nor under a platform group that descends from one",
            await refused(
                checker.set_group_parent(auditors.id, bridge.id), GroupKindError
            ),
        )
        before = await Group.objects.using(db).filter(name="identity_child").count()
        check(
            "create_group refuses a platform group whose parent is an org template",
            await refused(
                checker.create_group("identity_child", parent_id=roles["owner"].id),
                GroupKindError,
            ),
        )
        check(
            "…and created no row",
            await Group.objects.using(db).filter(name="identity_child").count()
            == before,
        )

        print("\n── An edge written anyway grants nothing site-wide ──")
        await db.execute(
            "UPDATE hyper_groups SET parent_id = $1 WHERE id = $2",
            roles["admin"].id,
            auditors.id,
        )
        auditor = await make_user("identity_auditor")
        await checker.add_user_to_group(auditor.id, auditors.id)
        await service.add_member(founder, org_a, auditor, roles=("member",))
        auditor_user = await User.objects.using(db).filter(id=auditor.id).first()
        site_perms = await PermissionChecker(db)._get_all_permissions(auditor_user)
        with org_context(org_a.id):
            org_perms = await PermissionChecker(db)._get_all_permissions(auditor_user)
            tree = await PermissionChecker(db)._get_role_tree(auditor_user)
        global_tree = await PermissionChecker(db)._get_role_tree_by_id(auditor.id)
        check(
            "the raw edge carries no organization permission site-wide",
            "membership.remove" not in site_perms
            and "membership.change_roles" not in site_perms,
            str(sorted(site_perms)),
        )
        check(
            "…nor inside an organization the auditor merely belongs to",
            "membership.remove" not in org_perms,
            str(sorted(org_perms)),
        )
        check(
            "the role tree stops at the platform group, in both scopes",
            roles["admin"].id not in tree and roles["admin"].id not in global_tree,
            f"tree={tree} global={global_tree}",
        )
        scoped = await checker.roles_and_scoped_permissions(
            auditor.id, permissions_in=TenantKey.org(org_a.id)
        )
        check(
            "the login read agrees: no organization admin permission",
            "membership.remove" not in scoped.permissions,
            str(sorted(scoped.permissions)),
        )
        explained = await checker.explain_effective_permissions(auditor.id)
        check(
            "and the explanation shows none either",
            not any(
                p["codename"] == "remove" and p["model_name"] == "membership"
                for p in explained["inherited_permissions"]
            ),
            str(explained["inherited_permissions"]),
        )
        auditor_session = await session_user(db, auditor)
        check(
            "the auditor's session has no organization admin power in org A",
            not auditor_session.org_permissions.intersection(
                {"membership.remove", "remove"}
            )
            and not await allows(Require.org_role("admin"), auditor_session, org_a.id),
            str(sorted(auditor_session.org_permissions)),
        )

        print("\n── Ordinary inheritance still works ──")
        await checker.create_default_permissions("report", "Report")
        viewer = await checker.create_group("identity_viewer")
        await checker.grant_group_perm(viewer.id, "view_report", "report")
        editor = await checker.create_group("identity_editor", parent_id=viewer.id)
        writer = await make_user("identity_writer")
        await checker.add_user_to_group(writer.id, editor.id)
        writer_user = await User.objects.using(db).filter(id=writer.id).first()
        check(
            "a platform group inherits from its platform parent",
            await PermissionChecker(db).has_perm(writer_user, "report.view_report"),
        )
        analyst = await checker.create_group(
            role_group_name("identity_analyst"),
            tenant=TenantKey.org(org_a.id),
            org_rank=15,
            parent_id=viewer.id,
        )
        await checker.grant_role(auditor.id, analyst, tenant=TenantKey.org(org_a.id))
        with org_context(org_a.id):
            in_org = await PermissionChecker(db).has_perm(
                auditor_user, "report.view_report"
            )
        outside = await PermissionChecker(db).has_perm(
            auditor_user, "report.view_report"
        )
        check(
            "an organization role inherits from a platform group inside its "
            "organization, and only there",
            in_org is True and outside is False,
            f"in_org={in_org} outside={outside}",
        )
    finally:
        uninstall_session_enrichment()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
