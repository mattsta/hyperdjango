"""A permission change inside a tenant lands in that tenant's audit trail.

# hyper-test: db_isolated

Run: uv run hyper-test rbac_audit_tenant

What was wrong
--------------
The activity trail's ``tenant_id`` is what makes one organization's trail an indexed
range read rather than a scan of every row's JSON detail — the operator reads,
the organization's own audit listing and the per-organization send limits all
read by it. The role grants passed their tenant; the permission grants did not.
Granting or revoking a permission on a group an organization owns (its roles)
wrote a row with ``tenant_id`` NULL, so the change vanished from the
organization's trail and appeared as a site-wide one; ``grant_tenant_perm`` and
``revoke_tenant_perm`` carried the tenant only inside the JSON detail.

What this proves
----------------
Granting and revoking a permission on a group owned by tenant 7 writes rows
whose ``tenant_id`` is 7, and on a site-wide group rows whose ``tenant_id`` is
NULL; a user's tenant-scoped grant and revoke in tenant 7 write rows whose
``tenant_id`` is 7. Each is read back by the column, the way the trail is read.

Peak RSS: 140 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TENANT = 7


async def _tenants(db: Database, action: str, target_type: str) -> list[int | None]:
    rows = (
        await ActivityEvent.objects.using(db)
        .filter(verb=action, target_type=target_type)
        .order_by("id")
        .values_list("tenant_id", flat=True)
        .all()
    )
    return list(rows)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        checker = PermissionChecker(db)
        await checker.create_default_permissions("widget", "Widget")
        owned = await checker.create_group("helpdesk", tenant=TenantKey.plain(TENANT))
        site = await checker.create_group("auditors")
        user = await checker.create_user("audit_tenant_user", "pw-audit-tenant-1")

        print("\n── group permission changes carry the group's tenant ──")
        await checker.grant_group_perm(owned.id, "view_widget", "widget")
        await checker.grant_group_perm(site.id, "view_widget", "widget")
        await checker.revoke_group_perm(owned.id, "view_widget", "widget")
        await checker.revoke_group_perm(site.id, "view_widget", "widget")
        granted = await _tenants(db, "grant_perm", "group")
        revoked = await _tenants(db, "revoke_perm", "group")
        check(
            "a grant on the tenant's group is in the tenant's trail, a grant on "
            "a site-wide group in none",
            granted == [TENANT, None],
            repr(granted),
        )
        check(
            "and likewise the revokes",
            revoked == [TENANT, None],
            repr(revoked),
        )

        print("\n── a user's tenant-scoped grant carries the tenant ──")
        await checker.grant_tenant_perm(
            user.id, "view_widget", "widget", TenantKey.plain(TENANT)
        )
        await checker.revoke_tenant_perm(
            user.id, "view_widget", "widget", TenantKey.plain(TENANT)
        )
        check(
            "grant_tenant_perm writes the tenant on the row",
            await _tenants(db, "grant_tenant_perm", "user") == [TENANT],
        )
        check(
            "revoke_tenant_perm writes the tenant on the row",
            await _tenants(db, "revoke_tenant_perm", "user") == [TENANT],
        )
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
