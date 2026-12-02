"""Tenant scoping of the admin's RBAC surface and the doctor's staff check.

A role granted inside one organization (``hyper_user_groups.tenant_id``) must
count only under that organization's context. Three call sites used to ignore
the predicate; this covers all three:

- ``HyperAdmin._load_user_permissions`` delegates to ``PermissionChecker``, so
  an org-scoped role's permissions appear only inside ``tenant_context`` and
  never on the global admin surface, while global roles keep working, and
  switching context mid-request re-resolves instead of reusing the other
  scope's answer.
- the admin's "add to staff/superuser group" bulk action writes GLOBAL rows and
  treats only global rows as existing membership, so an org-scoped membership
  of the same group neither suppresses the grant nor produces a duplicate; a
  second run is a no-op and every grant leaves an audit entry.
- the doctor's ``rbac_group_coverage`` check flags a user whose only ``staff``
  role is org-scoped, because ``is_staff`` is a site-wide flag.
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, UserGroup, drop_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_database import check_db_connect
from hyperdjango.doctor._checks_security import check_rbac_group_coverage
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.tenancy import clear_tenant, tenant_context
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import authority_objects

DB_URL = isolated_database_url()

ORG = 7101
OTHER_ORG = 7102


class FakeRequest:
    """Carries just the signed-in admin user a bulk action gates on."""

    def __init__(self, admin_user):
        self._admin_user = admin_user


async def setup():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    clear_tenant()
    await drop_rbac_tables(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.create_default_permissions("post", "Post")
    return db, checker


async def teardown(db):
    clear_tenant()
    await drop_rbac_tables(db)
    await db.disconnect()


def make_admin():
    admin = HyperAdmin(HyperApp(title="scope-test"), prefix="/admin")
    # The user/group bulk actions live on the self-managing auth registration.
    admin.register_auth_models()
    return admin


async def admin_perms(admin, user_id: int) -> set[str]:
    """Resolve the admin's permission set for a user in the active scope."""
    user = {"id": user_id, "is_staff": True}
    await admin._load_user_permissions(user)
    return user["_permissions"]


def find_action(admin, slug: str):
    config = admin._models["users"]
    for action in config.actions:
        if action.name == slug:
            return config, action
    raise AssertionError(f"admin action {slug!r} is not registered")


async def global_membership_count(db, user_id: int, group_id: int) -> int:
    rows = await (
        UserGroup.objects.using(db)
        .filter(user_id=user_id, group_id=group_id, tenant_id=None)
        .all()
    )
    return len(rows)


async def test_admin_permission_scope(db, checker, admin):
    """An org-scoped role reaches the admin only inside that org's context."""
    user = await checker.create_user("scoped-editor", "pw-scoped-12345")
    org_role = await checker.create_group("org_editor", tenant=TenantKey.plain(ORG))
    await checker.grant_group_perm(org_role.id, "change_post", "post")
    await checker.grant_role(user.id, org_role, tenant=TenantKey.plain(ORG))

    clear_tenant()
    check(
        "org-scoped role is invisible to the admin with no tenant context",
        "change_post" not in await admin_perms(admin, user.id),
    )
    with tenant_context(ORG):
        check(
            "org-scoped role resolves under its own tenant context",
            "change_post" in await admin_perms(admin, user.id),
        )
    with tenant_context(OTHER_ORG):
        check(
            "org-scoped role does not leak into another tenant",
            "change_post" not in await admin_perms(admin, user.id),
        )

    # A global role keeps its pre-existing behaviour on every surface.
    global_role = await checker.create_group("global_viewer")
    await checker.grant_group_perm(global_role.id, "view_post", "post")
    await checker.add_user_to_group(user.id, global_role.id)
    clear_tenant()
    check(
        "global role still resolves with no tenant context",
        "view_post" in await admin_perms(admin, user.id),
    )
    with tenant_context(ORG):
        check(
            "global role still resolves inside a tenant context",
            "view_post" in await admin_perms(admin, user.id),
        )

    # One user dict crossing a context boundary must re-resolve, not reuse.
    cached = {"id": user.id, "is_staff": True}
    clear_tenant()
    await admin._load_user_permissions(cached)
    check(
        "cached set starts without the org-scoped permission",
        "change_post" not in cached["_permissions"],
    )
    with tenant_context(ORG):
        await admin._load_user_permissions(cached)
        check(
            "cached set re-resolves when the scope changes",
            "change_post" in cached["_permissions"],
        )
    clear_tenant()


async def test_bulk_add_to_group(db, checker, admin):
    """The bulk action grants global rows and counts only global membership."""
    staff_group = await checker.ensure_group("staff")
    already_org = await checker.create_user("org-staff-holder", "pw-org-12345")
    fresh = await checker.create_user("fresh-staff", "pw-fresh-12345")

    # An org-scoped membership of the SAME group must not read as "already a
    # member" of the site-wide role.
    await checker.grant_role(already_org.id, staff_group, tenant=TenantKey.plain(ORG))

    config, action = find_action(admin, "add_to_staff")
    request = FakeRequest({"id": 1, "is_superuser": True})
    ids = [str(already_org.id), str(fresh.id)]

    message = await action.handler(config, request, ids)
    check("bulk add grants both users the global role", "Added 2 user(s)" in message)
    check(
        "org-scoped holder gained exactly one global row",
        await global_membership_count(db, already_org.id, staff_group.id) == 1,
    )
    check(
        "fresh user gained exactly one global row",
        await global_membership_count(db, fresh.id, staff_group.id) == 1,
    )
    check(
        "the org-scoped membership is untouched",
        await checker.is_in_group(already_org.id, "staff", tenant=TenantKey.plain(ORG))
        is True,
    )

    repeat = await action.handler(config, request, ids)
    check("a second run adds nobody", "Added 0 user(s)" in repeat)
    check(
        "no duplicate global row after the repeat run",
        await global_membership_count(db, already_org.id, staff_group.id) == 1,
    )

    entries = await ActivityEvent.objects.using(db).filter(verb="add_to_group").all()
    granted = {e.target_id for e in entries}
    check(
        "the bulk grants are in the audit trail",
        str(already_org.id) in granted and str(fresh.id) in granted,
    )

    non_superuser = FakeRequest({"id": 2, "is_superuser": False})
    denied = await action.handler(config, non_superuser, ids)
    check(
        "non-superusers cannot run the escalation action", "Only superusers" in denied
    )


async def test_doctor_staff_scope(db, checker):
    """An org-scoped staff role does not back a site-wide is_staff flag."""
    staff_group = await checker.ensure_group("staff")
    # The orphan this doctor check exists to find, written deliberately: the
    # column set with no GLOBAL role behind it. create_user(is_staff=True) no
    # longer produces one — it grants the role the column projects — so the
    # fixture has to plant the column itself.
    org_only = await checker.create_user("org-only-staff", "pw-orgonly-12345")
    # authority-write: the fixture IS the corruption the doctor looks for; the
    # permission checker would never write the column without the role.
    await (
        authority_objects(User, PermissionChecker)
        .using(db)
        .filter(id=org_only.id)
        .update(is_staff=True)
    )
    await checker.grant_role(org_only.id, staff_group, tenant=TenantKey.plain(ORG))

    # The doctor's own connection check opens the handle, so the locator's
    # search path reaches the pool exactly as it does in `hyper doctor`: the
    # coverage query then reads this file's schema, not the server default.
    ctx = DoctorContext(database_url=DB_URL)
    connected = check_db_connect(ctx)
    check(
        "the doctor connected through the locator",
        connected[0].status is CheckStatus.PASS,
        connected[0].message,
    )
    results = check_rbac_group_coverage(ctx)
    coverage = [r for r in results if r.name == "rbac_group_coverage"]
    check("the doctor produced a coverage result", len(coverage) == 1)
    result = coverage[0]
    check(
        "an org-scoped staff role is flagged as uncovered",
        result.status is CheckStatus.WARN and "org-only-staff" in result.message,
    )

    # Granting the role globally satisfies the site-wide flag.
    await checker.add_user_to_group(org_only.id, staff_group.id)
    passed = [
        r
        for r in check_rbac_group_coverage(ctx)
        if r.name == "rbac_group_coverage" and r.status is CheckStatus.PASS
    ]
    check("a global staff role clears the check", len(passed) == 1)


async def run_tests() -> None:
    db, checker = await setup()
    try:
        admin = make_admin()
        await test_admin_permission_scope(db, checker, admin)
        await test_bulk_add_to_group(db, checker, admin)
        await test_doctor_staff_scope(db, checker)
    finally:
        await teardown(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
