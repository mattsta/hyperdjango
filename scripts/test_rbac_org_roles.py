#!/usr/bin/env python3
"""Tenant-scoped RBAC roles: one user, a different role in each organization.

``UserGroup`` and ``Group`` carry a ``tenant_id``: NULL is the global scope
(site staff and shared role templates), a tenant id scopes the row to that
organization. This file pins the guarantees that scoping has to provide:

- the same user resolves different permissions per tenant context, and none in
  a tenant where they hold no role;
- a global role still applies inside every tenant;
- an org-scoped role inherits from its parent chain, including a global parent;
- two organizations may each own a role named "admin" while the global "admin"
  name stays unique;
- object, field and rule permissions granted to an org-scoped role apply in
  that organization and nowhere else;
- grant/revoke write audit rows, and the per-tenant permission cache never
  serves one context's answer to another.

Usage:
    uv run hyper-test rbac_org_roles
    DATABASE_URL=... uv run python scripts/test_rbac_org_roles.py
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.tenancy import tenant_context
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import TestRun, isolated_database_url, run_main

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"

DB_URL = isolated_database_url()

ORG_A = 1
ORG_B = 2
ORG_C = 3


class _PermUser:
    """Minimal user shape the checker accepts (id + is_active + cache attrs)."""

    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.is_active = True
        self.is_superuser = False


async def setup():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await drop_rbac_tables(db)
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.create_default_permissions("post", "Post")
    await checker.create_default_permissions("invoice", "Invoice")
    return db, checker


async def teardown(db):
    await drop_rbac_tables(db)
    await db.disconnect()


async def main_async(run: TestRun) -> None:
    db, checker = await setup()
    try:
        user = await checker.create_user("orguser", FIXTURE_PASSWORD)
        other = await checker.create_user("staffer", FIXTURE_PASSWORD)

        # Each org owns a role named "admin"/"viewer"; a global "staff" role
        # and a global "admin" template exist alongside them.
        global_admin = await checker.create_group("admin")
        staff = await checker.create_group("staff")
        a_admin = await checker.create_group("admin", tenant=TenantKey.plain(ORG_A))
        b_viewer = await checker.create_group("viewer", tenant=TenantKey.plain(ORG_B))
        b_admin = await checker.create_group("admin", tenant=TenantKey.plain(ORG_B))

        run.check(
            "two orgs each own a role named 'admin'",
            a_admin.id != b_admin.id
            and a_admin.tenant_id == ORG_A
            and b_admin.tenant_id == ORG_B,
        )
        run.check(
            "the global 'admin' is a separate row from both org roles",
            global_admin.tenant_id is None
            and global_admin.id not in {a_admin.id, b_admin.id},
        )

        duplicate_global = None
        try:
            duplicate_global = await checker.create_group("admin")
        # A second global role with the same name must be refused by the
        # partial unique index; the driver's error type is not the point.
        # blind-except: asserting the constraint fires, whatever it raises as.
        except Exception:
            duplicate_global = None
        run.check("global role names stay unique", duplicate_global is None)

        run.check(
            "an org may reuse a name the global scope already has",
            a_admin.id is not None,
        )

        # Permission sets: admin in org A, viewer in org B, staff everywhere.
        await checker.grant_group_perm(a_admin.id, "change_post", "post")
        await checker.grant_group_perm(b_viewer.id, "view_post", "post")
        await checker.grant_group_perm(staff.id, "view_invoice", "invoice")

        await checker.grant_role(user.id, a_admin, tenant=TenantKey.plain(ORG_A))
        await checker.grant_role(user.id, "viewer", tenant=TenantKey.plain(ORG_B))
        await checker.add_user_to_group(user.id, staff.id)

        run.check(
            "grant_role resolves a group name inside its own scope",
            await checker.is_in_group(user.id, "viewer", tenant=TenantKey.plain(ORG_B)),
        )

        # ── permissions differ per context ────────────────────────────────
        u = _PermUser(user.id)
        with tenant_context(ORG_A):
            in_a = await checker._get_all_permissions(u)
        with tenant_context(ORG_B):
            in_b = await checker._get_all_permissions(u)
        with tenant_context(ORG_C):
            in_c = await checker._get_all_permissions(u)
        globally = await checker._get_all_permissions(_PermUser(user.id))

        run.check("org A grants the admin permission", "post.change_post" in in_a)
        run.check(
            "org A does not grant the viewer permission", "post.view_post" not in in_a
        )
        run.check("org B grants the viewer permission", "post.view_post" in in_b)
        run.check(
            "org B does not grant the admin permission", "post.change_post" not in in_b
        )
        run.check(
            "an org with no role grants only the global set",
            in_c == {"invoice.view_invoice"},
        )
        run.check(
            "the global staff role applies in org A", "invoice.view_invoice" in in_a
        )
        run.check(
            "the global staff role applies in org B", "invoice.view_invoice" in in_b
        )
        run.check(
            "org roles never widen the context-free permission set",
            globally == {"invoice.view_invoice"},
        )

        # ── a tenant-scoped grant is invisible without a context ──────────
        # Fail closed in both directions: a direct grant made inside one tenant
        # must not appear in the context-free permission set (which is what a
        # session built outside any context freezes), nor in another tenant.
        await checker.grant_tenant_perm(
            other.id, "add_invoice", "invoice", TenantKey.plain(ORG_A)
        )
        scoped_no_ctx = await checker._get_all_permissions(_PermUser(other.id))
        with tenant_context(ORG_A):
            scoped_in_a = await checker._get_all_permissions(_PermUser(other.id))
        with tenant_context(ORG_B):
            scoped_in_b = await checker._get_all_permissions(_PermUser(other.id))
        run.check(
            "a tenant-scoped direct grant applies inside its tenant",
            "invoice.add_invoice" in scoped_in_a,
        )
        run.check(
            "a tenant-scoped direct grant is invisible with no context",
            "invoice.add_invoice" not in scoped_no_ctx,
        )
        run.check(
            "a tenant-scoped direct grant is invisible in another tenant",
            "invoice.add_invoice" not in scoped_in_b,
        )

        # ── cache isolation ───────────────────────────────────────────────
        shared = _PermUser(user.id)
        with tenant_context(ORG_A):
            first = await checker._get_all_permissions(shared)
        with tenant_context(ORG_B):
            second = await checker._get_all_permissions(shared)
        run.check(
            "one user object caches each context separately",
            "post.change_post" in first and "post.change_post" not in second,
        )

        # ── inheritance through a parent chain ────────────────────────────
        base = await checker.create_group("reader")
        await checker.grant_group_perm(base.id, "view_invoice", "invoice")
        a_lead = await checker.create_group(
            "lead", parent_id=base.id, tenant=TenantKey.plain(ORG_A)
        )
        await checker.grant_group_perm(a_lead.id, "delete_post", "post")
        await checker.grant_role(other.id, a_lead, tenant=TenantKey.plain(ORG_A))

        o = _PermUser(other.id)
        with tenant_context(ORG_A):
            lead_a = await checker._get_all_permissions(o)
        with tenant_context(ORG_B):
            lead_b = await checker._get_all_permissions(_PermUser(other.id))
        run.check(
            "an org role grants its own permissions", "post.delete_post" in lead_a
        )
        run.check(
            "an org role inherits from a global parent template",
            "invoice.view_invoice" in lead_a,
        )
        run.check("neither reaches another org", lead_b == set())

        # ── object / field / rule permissions via an org-scoped role ──────
        await checker.grant_object_perm(
            "delete_post", "post", "77", group_id=a_admin.id
        )
        await checker.set_field_access(
            "post", "secret", access="hidden", group_id=a_admin.id
        )
        with tenant_context(ORG_A):
            obj_a = await checker.has_object_perm(
                _PermUser(user.id), "delete_post", "post", "77"
            )
            field_a = await checker.get_field_access(_PermUser(user.id), "post")
        with tenant_context(ORG_B):
            obj_b = await checker.has_object_perm(
                _PermUser(user.id), "delete_post", "post", "77"
            )
            field_b = await checker.get_field_access(_PermUser(user.id), "post")
        no_ctx_field = await checker.get_field_access(_PermUser(user.id), "post")

        run.check("object permission of an org role applies in that org", obj_a)
        run.check("object permission of an org role stops at the org edge", not obj_b)
        run.check(
            "field permission of an org role applies in that org",
            field_a.get("secret") == "hidden",
        )
        run.check("field permission stops at the org edge", field_b == {})
        run.check("field permission is absent with no context", no_ctx_field == {})

        await checker.add_rule(
            "change_post",
            "post",
            "field_match",
            {"field": "state", "values": ["draft"]},
            group_id=a_admin.id,
        )
        with tenant_context(ORG_A):
            rules_a = await checker._load_rules(
                _PermUser(user.id), "change_post", "post"
            )
        with tenant_context(ORG_B):
            rules_b = await checker._load_rules(
                _PermUser(user.id), "change_post", "post"
            )
        run.check("a rule bound to an org role loads in that org", len(rules_a) == 1)
        run.check("the same rule does not load in another org", rules_b == [])

        # ── session materialization shape ─────────────────────────────────
        names_global = await checker.get_user_group_names(user.id)
        names_a = await checker.get_user_group_names(
            user.id, tenant=TenantKey.plain(ORG_A)
        )
        names_b = await checker.get_user_group_names(
            user.id, tenant=TenantKey.plain(ORG_B)
        )
        names_c = await checker.get_user_group_names(
            user.id, tenant=TenantKey.plain(ORG_C)
        )
        run.check("global role names exclude org roles", names_global == ["staff"])
        run.check(
            "org A names are global plus the org role", names_a == ["admin", "staff"]
        )
        run.check(
            "org B names are global plus the org role", names_b == ["staff", "viewer"]
        )
        run.check("an org with no role sees only global names", names_c == ["staff"])

        by_tenant = await checker.get_user_roles_by_tenant(user.id)
        run.check(
            "get_user_roles_by_tenant keys every scope the user holds",
            set(by_tenant) == {None, TenantKey.plain(ORG_A), TenantKey.plain(ORG_B)},
        )
        run.check(
            "each scope lists only its own roles",
            by_tenant[None] == ["staff"]
            and by_tenant[TenantKey.plain(ORG_A)] == ["admin"]
            and by_tenant[TenantKey.plain(ORG_B)] == ["viewer"],
        )

        # ── explain agrees with the enforced answer ───────────────────────
        with tenant_context(ORG_B):
            explained = await checker.explain_effective_permissions(user.id)
        explained_names = {g["name"] for g in explained["groups"]}
        run.check(
            "explain shows the scope the check enforces",
            explained_names == {"staff", "viewer"},
        )

        # ── revoke is scoped, and both paths are audited ──────────────────
        await checker.revoke_role(user.id, "admin", tenant=TenantKey.plain(ORG_A))
        with tenant_context(ORG_A):
            after_revoke = await checker._get_all_permissions(_PermUser(user.id))
        with tenant_context(ORG_B):
            still_b = await checker._get_all_permissions(_PermUser(user.id))
        run.check(
            "revoking in one org drops only that org's permissions",
            "post.change_post" not in after_revoke,
        )
        run.check("the other org's role survives", "post.view_post" in still_b)
        run.check(
            "the global role survives the org revoke",
            "invoice.view_invoice" in after_revoke,
        )

        audit = await ActivityEvent.objects.using(db).order_by("-id").limit(200).all()
        grants = [
            e for e in audit if e.verb == "grant_role" and e.target_id == str(user.id)
        ]
        revokes = [
            e for e in audit if e.verb == "revoke_role" and e.target_id == str(user.id)
        ]
        run.check(
            "grant_role writes an audit row carrying the scope",
            any(e.detail.get("tenant_id") == ORG_A for e in grants),
        )
        run.check(
            "revoke_role writes an audit row carrying the scope",
            any(e.detail.get("tenant_id") == ORG_A for e in revokes),
        )

        # ── global membership helpers stay global ─────────────────────────
        await checker.grant_role(other.id, staff, tenant=TenantKey.plain(ORG_B))
        global_groups = await checker.get_user_groups(other.id)
        run.check(
            "get_user_groups reports global memberships only",
            [g.name for g in global_groups] == [],
        )
        run.check(
            "is_in_group defaults to the global scope",
            not await checker.is_in_group(other.id, "staff"),
        )
        run.check(
            "is_in_group finds the role when the scope is named",
            await checker.is_in_group(other.id, "staff", tenant=TenantKey.plain(ORG_B)),
        )

        # ── export/import round-trips the scope ───────────────────────────
        policy = await checker.export_policy()
        exported = {
            (g["name"], g["tenant_id"])
            for g in policy["groups"]
            if g["name"] == "admin"
        }
        run.check(
            "export_policy carries each role's scope",
            exported == {("admin", None), ("admin", ORG_A), ("admin", ORG_B)},
        )
        run.check(
            "export_policy carries each membership's scope",
            any(ug["tenant_id"] == ORG_B for ug in policy["user_groups"]),
        )
    finally:
        await teardown(db)


def main() -> bool:
    run = TestRun()
    asyncio.run(main_async(run))
    return run.finish()


if __name__ == "__main__":
    run_main(main)
