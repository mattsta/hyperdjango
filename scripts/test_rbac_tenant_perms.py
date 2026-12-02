"""Tenant-scoped RBAC grants: visibility, isolation, caching, and audit.

Covers ``PermissionChecker.grant_tenant_perm`` / ``revoke_tenant_perm`` /
``has_tenant_perm`` and the tenant behaviour of ``_get_all_permissions``:

- a grant made in one tenant is invisible in another tenant,
- a global grant (``tenant_kind`` and ``tenant_id`` NULL) applies in every tenant and with no
  tenant context at all,
- the per-tenant permission cache stashed on the user object is keyed by tenant
  so switching context re-resolves instead of reusing the previous answer,
- revoking removes the grant,
- group grants carrying ``GroupPermission.tenant_id`` reach the user through
  group membership with the same isolation,
- every grant and revoke writes an RBAC audit entry.
- a tenant is its kind AND its id: organization 7 and plain tenant 7 share a
  number and nothing else, so a grant in one — direct, by membership, by a
  group's scoped grant, inherited up the role tree, an object permission or a
  field rule through that tree — is not held in the other, in the explain API,
  the session's one-statement read and the memo alike; global grants hold in
  both; revoke and purge reach one kind; the audit row records the kind.
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    GroupPermission,
    Permission,
    drop_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.tenancy import clear_tenant, tenant_context
from hyperdjango.tenantref import TenantKey, TenantKind
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"

DB_URL = isolated_database_url()

TENANT_A = 42
TENANT_B = 99


class PermUser:
    """Minimal permission subject.

    A plain object (not a Model) because the permission cache is memoized onto
    the subject's ``__dict__`` under a per-tenant key, which is exactly what the
    cache-isolation checks below inspect.
    """

    def __init__(self, user_id: int):
        self.id = user_id
        self.is_active = True
        self.is_staff = False
        self.is_superuser = False


async def setup():
    """Connect, reset the RBAC schema, and seed the ``post`` permissions."""
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await drop_rbac_tables(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.create_default_permissions("post", "Post")
    return db, checker


async def teardown(db):
    clear_tenant()
    await drop_rbac_tables(db)
    await db.disconnect()


async def audit_actions(db, action: str) -> list[dict]:
    """Audit entries recorded for one action name."""
    entries = await ActivityEvent.objects.using(db).filter(verb=action).all()
    return [e.detail for e in entries]


async def run_tests() -> None:
    db, checker = await setup()
    try:
        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        bob = await checker.create_user("bob", FIXTURE_PASSWORD)

        # ── per-tenant grant is visible only in its own tenant ──────────────
        await checker.grant_tenant_perm(
            alice.id, "change_post", "post", TenantKey.plain(TENANT_A)
        )

        user = PermUser(alice.id)
        with tenant_context(TENANT_A):
            in_a = await checker.has_perm(user, "change_post", "post")
        check("tenant grant visible in granting tenant", in_a)

        with tenant_context(TENANT_B):
            in_b = await checker.has_perm(user, "change_post", "post")
        check("tenant grant invisible in other tenant", in_b is False)

        # The same user object served both answers from two different cache
        # slots: no clear_cache() in between, and both answers stayed correct.
        cached_a = checker.cached_permissions(user, TenantKey.plain(TENANT_A))
        cached_b = checker.cached_permissions(user, TenantKey.plain(TENANT_B))
        check(
            "per-tenant memo entries coexist for one subject",
            cached_a is not None and cached_b is not None,
        )
        check(
            "cached sets differ per tenant",
            "post.change_post" in cached_a and "post.change_post" not in cached_b,
        )

        # ── has_tenant_perm with an explicit tenant ignores ambient context ─
        fresh = PermUser(alice.id)
        with tenant_context(TENANT_B):
            explicit_a = await checker.has_tenant_perm(
                fresh, "change_post", "post", tenant=TenantKey.plain(TENANT_A)
            )
        check("has_tenant_perm honours an explicit tenant_id", explicit_a)

        fresh = PermUser(alice.id)
        with tenant_context(TENANT_A):
            ctx_a = await checker.has_tenant_perm(fresh, "change_post", "post")
        check("has_tenant_perm falls back to the ambient tenant", ctx_a)

        fresh = PermUser(alice.id)
        denied_b = await checker.has_tenant_perm(
            fresh, "change_post", "post", tenant=TenantKey.plain(TENANT_B)
        )
        check("has_tenant_perm denies in a foreign tenant", denied_b is False)

        # ── a global grant reaches every tenant and the no-context path ─────
        await checker.grant_user_perm(alice.id, "view_post", "post")

        fresh = PermUser(alice.id)
        with tenant_context(TENANT_A):
            g_a = await checker.has_perm(fresh, "view_post", "post")
        with tenant_context(TENANT_B):
            g_b = await checker.has_perm(fresh, "view_post", "post")
        clear_tenant()
        g_none = await checker.has_perm(fresh, "view_post", "post")
        check("global grant visible in tenant A", g_a)
        check("global grant visible in tenant B", g_b)
        check("global grant visible with no tenant context", g_none)

        # ── revoke removes the tenant grant ─────────────────────────────────
        await checker.revoke_tenant_perm(
            alice.id, "change_post", "post", TenantKey.plain(TENANT_A)
        )

        # ``user`` was warmed under TENANT_A before the revoke. The revoke
        # settles the change itself — it drops the memo for that user — so a
        # subject warmed before it cannot keep answering yes afterwards.
        warmed = user
        with tenant_context(TENANT_A):
            after_revoke = await checker.has_perm(warmed, "change_post", "post")
        check("a revoke drops the memo it invalidates", after_revoke is False)

        checker.clear_cache(warmed)
        with tenant_context(TENANT_A):
            after_clear = await checker.has_perm(warmed, "change_post", "post")
        check("and clearing again changes nothing", after_clear is False)

        after_user = PermUser(alice.id)
        with tenant_context(TENANT_A):
            after_fresh = await checker.has_perm(after_user, "change_post", "post")
        check("revoked tenant grant is gone for a fresh subject", after_fresh is False)
        with tenant_context(TENANT_A):
            still_global = await checker.has_perm(after_user, "view_post", "post")
        check("revoke left the global grant intact", still_global)

        # ── group grants carrying a tenant behave the same way ──────────────
        editors = await checker.create_group("editors")
        await checker.add_user_to_group(bob.id, editors.id)
        delete_post = (
            await Permission.objects.using(db)
            .filter(codename="delete_post", model_name="post")
            .first()
        )
        check("seeded delete_post permission exists", delete_post is not None)
        await GroupPermission(
            group_id=editors.id,
            permission_id=delete_post.id,
            tenant_kind=TenantKind.TENANT,
            tenant_id=TENANT_A,
        ).save(db=db)

        member = PermUser(bob.id)
        with tenant_context(TENANT_A):
            grp_a = await checker.has_perm(member, "delete_post", "post")
        with tenant_context(TENANT_B):
            grp_b = await checker.has_perm(member, "delete_post", "post")
        check("group tenant grant reaches the member in its tenant", grp_a)
        check("group tenant grant does not reach another tenant", grp_b is False)

        non_member = PermUser(alice.id)
        with tenant_context(TENANT_A):
            outsider = await checker.has_perm(non_member, "delete_post", "post")
        check("group tenant grant needs group membership", outsider is False)

        # ── audit trail ─────────────────────────────────────────────────────
        grants = await audit_actions(db, "grant_tenant_perm")
        revokes = await audit_actions(db, "revoke_tenant_perm")
        check(
            "grant_tenant_perm wrote an audit entry",
            any(
                d.get("codename") == "change_post"
                and d.get("tenant_id") == TENANT_A
                and d.get("tenant_kind") == "tenant"
                for d in grants
            ),
        )
        check(
            "revoke_tenant_perm wrote an audit entry",
            any(
                d.get("codename") == "change_post"
                and d.get("tenant_id") == TENANT_A
                and d.get("tenant_kind") == "tenant"
                for d in revokes
            ),
        )
    finally:
        await teardown(db)


#: One number, two tenants: organization 7 and plain tenant 7 share the id and
#: nothing else.
SHARED_ID = 7


async def _holds(
    checker: PermissionChecker,
    user_id: int,
    perm: str,
    model: str,
    kind: TenantKind,
) -> bool:
    with tenant_context(SHARED_ID, kind=kind):
        return await checker.has_perm(PermUser(user_id), perm, model)


async def run_kind_tests() -> None:
    """A grant made in organization 7 is not held in plain tenant 7, nor the
    reverse — for every path a grant reaches a user by: a direct permission, a
    membership, a group's tenant-scoped grant, a role inherited up the role
    tree, an object permission and a field rule through that tree, the
    explain API, the session's one-statement read, and the memo. Global grants
    still hold in both."""
    db, checker = await setup()
    org = TenantKey.org(SHARED_ID)
    plain = TenantKey.plain(SHARED_ID)
    ORG = TenantKind.ORGANIZATION
    PLAIN = TenantKind.TENANT
    try:
        await checker.create_default_permissions("invoice", "Invoice")
        direct = await checker.create_user("kind_direct", FIXTURE_PASSWORD)
        member = await checker.create_user("kind_member", FIXTURE_PASSWORD)
        inherit = await checker.create_user("kind_inherit", FIXTURE_PASSWORD)
        reverse = await checker.create_user("kind_reverse", FIXTURE_PASSWORD)
        everywhere = await checker.create_user("kind_global", FIXTURE_PASSWORD)

        # A direct permission, granted inside organization 7.
        await checker.grant_tenant_perm(direct.id, "change_post", "post", org)
        # A membership of a global group, granted inside organization 7.
        editors = await checker.create_group("kind_editors")
        await checker.grant_group_perm(editors.id, "delete_post", "post")
        await checker.grant_role(member.id, editors, tenant=org)
        # A group's grant scoped to organization 7, held through a GLOBAL
        # membership.
        writers = await checker.create_group("kind_writers")
        await checker.add_user_to_group(member.id, writers.id)
        add_post = await checker._resolve_perm("add_post", "post")
        await GroupPermission(
            group_id=writers.id,
            permission_id=add_post.id,
            tenant_kind=ORG,
            tenant_id=SHARED_ID,
        ).save(db=db)
        # A role organization 7 owns, inheriting a global parent's permission,
        # and the object permission and field rule that role carries.
        base = await checker.create_group("kind_base")
        await checker.grant_group_perm(base.id, "view_invoice", "invoice")
        lead = await checker.create_group("kind_lead", parent_id=base.id, tenant=org)
        await checker.grant_role(inherit.id, lead, tenant=org)
        await checker.grant_object_perm(
            "change_invoice", "invoice", "1001", group_id=lead.id
        )
        await checker.set_field_access("invoice", "total", "hidden", group_id=lead.id)
        # The reverse: a grant made inside PLAIN tenant 7.
        await checker.grant_tenant_perm(reverse.id, "change_invoice", "invoice", plain)
        # A global grant holds everywhere.
        await checker.grant_user_perm(everywhere.id, "view_post", "post")

        print("\n── organization 7 is not plain tenant 7 ──")
        fresh = PermissionChecker(db)
        check(
            "a direct grant in organization 7 holds there",
            await _holds(fresh, direct.id, "change_post", "post", ORG),
        )
        check(
            "and is not held in plain tenant 7",
            not await _holds(
                PermissionChecker(db), direct.id, "change_post", "post", PLAIN
            ),
        )
        check(
            "a direct grant in plain tenant 7 holds there",
            await _holds(
                PermissionChecker(db), reverse.id, "change_invoice", "invoice", PLAIN
            ),
        )
        check(
            "and is not held in organization 7",
            not await _holds(
                PermissionChecker(db), reverse.id, "change_invoice", "invoice", ORG
            ),
        )
        check(
            "a membership granted in organization 7 confers its group's permission there",
            await _holds(PermissionChecker(db), member.id, "delete_post", "post", ORG),
        )
        check(
            "and not in plain tenant 7",
            not await _holds(
                PermissionChecker(db), member.id, "delete_post", "post", PLAIN
            ),
        )
        check(
            "a group grant scoped to organization 7 reaches a global member there",
            await _holds(PermissionChecker(db), member.id, "add_post", "post", ORG),
        )
        check(
            "and not in plain tenant 7",
            not await _holds(
                PermissionChecker(db), member.id, "add_post", "post", PLAIN
            ),
        )
        check(
            "a role inherited up the tree inside organization 7 holds there",
            await _holds(
                PermissionChecker(db), inherit.id, "view_invoice", "invoice", ORG
            ),
        )
        check(
            "and not in plain tenant 7",
            not await _holds(
                PermissionChecker(db), inherit.id, "view_invoice", "invoice", PLAIN
            ),
        )
        for kind in (ORG, PLAIN):
            check(
                f"a global grant holds in {kind.value} 7",
                await _holds(
                    PermissionChecker(db), everywhere.id, "view_post", "post", kind
                ),
            )
        check(
            "and with no tenant at all",
            await PermissionChecker(db).has_perm(
                PermUser(everywhere.id), "view_post", "post"
            ),
        )

        print("\n── object permissions and field rules through the role tree ──")
        with tenant_context(SHARED_ID, kind=ORG):
            in_org = await PermissionChecker(db).has_object_perm(
                PermUser(inherit.id), "change_invoice", "invoice", "1001"
            )
            org_fields = await PermissionChecker(db).get_field_access(
                PermUser(inherit.id), "invoice"
            )
        with tenant_context(SHARED_ID, kind=PLAIN):
            in_plain = await PermissionChecker(db).has_object_perm(
                PermUser(inherit.id), "change_invoice", "invoice", "1001"
            )
            plain_fields = await PermissionChecker(db).get_field_access(
                PermUser(inherit.id), "invoice"
            )
        check("an object permission via organization 7's role holds there", in_org)
        check("and not in plain tenant 7", in_plain is False)
        check(
            "a field rule via organization 7's role applies there",
            org_fields.get("total") == "hidden",
            str(org_fields),
        )
        check(
            "and not in plain tenant 7", "total" not in plain_fields, str(plain_fields)
        )

        print("\n── the memo is keyed by kind and id ──")
        shared = PermissionChecker(db)
        actor = PermUser(direct.id)
        with tenant_context(SHARED_ID, kind=ORG):
            warmed = await shared.has_perm(actor, "change_post", "post")
        with tenant_context(SHARED_ID, kind=PLAIN):
            asked = await shared.has_perm(actor, "change_post", "post")
        check("warmed in organization 7", warmed)
        check(
            "the same checker asked in plain tenant 7 answers for plain 7",
            asked is False,
        )
        check(
            "two memo entries, one per kind",
            shared.cached_permissions(actor, org) is not None
            and shared.cached_permissions(actor, plain) is not None
            and shared.cached_permissions(actor, org)
            != shared.cached_permissions(actor, plain),
        )
        role_actor = PermUser(inherit.id)
        with tenant_context(SHARED_ID, kind=ORG):
            tree_warmed = await shared.has_object_perm(
                role_actor, "change_invoice", "invoice", "1001"
            )
        with tenant_context(SHARED_ID, kind=PLAIN):
            tree_asked = await shared.has_object_perm(
                role_actor, "change_invoice", "invoice", "1001"
            )
        check(
            "a role tree cached in organization 7 is not served in plain tenant 7",
            tree_warmed and tree_asked is False,
        )

        print("\n── the explain API resolves the same scope ──")
        with tenant_context(SHARED_ID, kind=ORG):
            org_explained = await PermissionChecker(db).explain_effective_permissions(
                member.id
            )
        with tenant_context(SHARED_ID, kind=PLAIN):
            plain_explained = await PermissionChecker(db).explain_effective_permissions(
                member.id
            )
        org_groups = {g["name"] for g in org_explained["groups"]}
        plain_groups = {g["name"] for g in plain_explained["groups"]}
        check(
            "organization 7's explanation shows the role granted there",
            "kind_editors" in org_groups,
            str(org_groups),
        )
        check(
            "plain tenant 7's does not",
            "kind_editors" not in plain_groups and "kind_writers" in plain_groups,
            str(plain_groups),
        )
        org_inherited = {p["codename"] for p in org_explained["inherited_permissions"]}
        plain_inherited = {
            p["codename"] for p in plain_explained["inherited_permissions"]
        }
        check(
            "organization 7's explanation carries its scoped grants",
            {"delete_post", "add_post"} <= org_inherited,
            str(org_inherited),
        )
        check(
            "plain tenant 7's carries neither",
            not ({"delete_post", "add_post"} & plain_inherited),
            str(plain_inherited),
        )

        print("\n── role reads and the session's one-statement read ──")
        check(
            "get_user_group_names in organization 7 includes the role",
            "kind_editors" in await checker.get_user_group_names(member.id, tenant=org),
        )
        check(
            "and in plain tenant 7 does not",
            "kind_editors"
            not in await checker.get_user_group_names(member.id, tenant=plain),
        )
        check(
            "is_in_group answers per kind",
            await checker.is_in_group(member.id, "kind_editors", tenant=org)
            and not await checker.is_in_group(member.id, "kind_editors", tenant=plain),
        )
        by_scope = await checker.get_user_roles_by_tenant(member.id)
        check(
            "roles by tenant key the scope by kind and id",
            by_scope.get(org) == ["kind_editors"] and plain not in by_scope,
            str(by_scope),
        )
        in_org_auth = await checker.roles_and_scoped_permissions(
            member.id, permissions_in=org
        )
        in_plain_auth = await checker.roles_and_scoped_permissions(
            member.id, permissions_in=plain
        )
        check(
            "the session read inside organization 7 carries its permissions",
            {"post.delete_post", "post.add_post"} <= in_org_auth.permissions,
            str(in_org_auth.permissions),
        )
        check(
            "and inside plain tenant 7 none of them",
            not ({"post.delete_post", "post.add_post"} & in_plain_auth.permissions),
            str(in_plain_auth.permissions),
        )
        check(
            "has_tenant_perm activates the kind it is given",
            await checker.has_tenant_perm(
                PermUser(direct.id), "change_post", "post", tenant=org
            )
            and not await checker.has_tenant_perm(
                PermUser(direct.id), "change_post", "post", tenant=plain
            ),
        )

        print("\n── revoking and purging reach one kind ──")
        await checker.grant_tenant_perm(direct.id, "change_post", "post", plain)
        await checker.revoke_tenant_perm(direct.id, "change_post", "post", org)
        check(
            "revoking organization 7's grant leaves plain tenant 7's",
            await _holds(PermissionChecker(db), direct.id, "change_post", "post", PLAIN)
            and not await _holds(
                PermissionChecker(db), direct.id, "change_post", "post", ORG
            ),
        )
        await checker.purge_tenant(org)
        check(
            "purging organization 7 removes its role",
            await checker.get_group_by_name("kind_lead", tenant=org) is None,
        )
        check(
            "and leaves plain tenant 7's grants",
            await _holds(
                PermissionChecker(db), reverse.id, "change_invoice", "invoice", PLAIN
            )
            and await _holds(
                PermissionChecker(db), direct.id, "change_post", "post", PLAIN
            ),
        )

        print("\n── the audit trail records the kind ──")
        kinds = {
            (entry.verb, entry.tenant_kind, entry.tenant_id)
            for entry in await ActivityEvent.objects.using(db)
            .filter(tenant_id=SHARED_ID)
            .all()
        }
        check(
            "a grant in organization 7 is recorded as organization 7's",
            ("grant_tenant_perm", ORG, SHARED_ID) in kinds
            and ("grant_role", ORG, SHARED_ID) in kinds,
            str(kinds),
        )
        check(
            "a grant in plain tenant 7 is recorded as plain tenant 7's",
            ("grant_tenant_perm", PLAIN, SHARED_ID) in kinds,
            str(kinds),
        )
        check(
            "the purge is recorded in organization 7's trail",
            ("purge_tenant", ORG, SHARED_ID) in kinds,
            str(kinds),
        )
        check(
            "the pair CHECK refuses a tenant id with no kind",
            await _refused_half_pair(db, editors.id),
        )
    finally:
        await teardown(db)


async def _refused_half_pair(db: Database, group_id: int) -> bool:
    try:
        # authority-write: the row is the half-set scope the TABLE must refuse;
        # the permission checker never writes a tenant id without its kind.
        await db.execute(
            "INSERT INTO hyper_user_groups (user_id, group_id, tenant_id) "
            "SELECT id, $1, $2 FROM hyper_users LIMIT 1",
            group_id,
            SHARED_ID,
        )
    except IntegrityError as exc:
        return "tenant_pair" in str(exc)
    return False


def main() -> bool:
    asyncio.run(run_tests())
    asyncio.run(run_kind_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
