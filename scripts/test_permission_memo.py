"""The permission memo lives on the checker, so any actor shape works.

``PermissionChecker`` used to memoize its results by setting attributes on the
actor. A ``SessionUser`` is a slotted dataclass, so a session-authenticated
caller acting as itself — ``service.add_member(request.user, ...)`` — raised
``AttributeError`` instead of doing the work. The memo now belongs to the
checker, keyed by (user primary key, scope):

- a ``SessionUser`` actor resolves permissions, scoped per organization,
- a second call is served from the memo without touching the database,
- a grant or revoke drops the memo, so a stale answer cannot survive it,
- ``OrgService`` accepts a ``SessionUser`` actor end to end,
- a ``User`` model actor and the admin's identity adapter behave the same.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.tenancy import tenant_context
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ORG_A = 8101
ORG_B = 8102


class CountingDatabase(Database):
    """A database that reports how many queries were run through it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.queries = 0

    async def query(self, sql, *params, **kwargs):
        self.queries += 1
        return await super().query(sql, *params, **kwargs)


class AdminIdentity:
    """The shape the admin hands the checker: an id, and the active flag
    every permission check reads."""

    def __init__(self, user_id: int):
        self.id = user_id
        self.is_active = True
        self.is_superuser = False


async def run_tests() -> None:
    db = CountingDatabase(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)

        checker = PermissionChecker(db)
        # The permissions the grants below name have to exist first.
        await checker.create_default_permissions("post", "Post")
        alice = await User.objects.create(
            username="memo-alice", email="memo-alice@example.test", password_hash="x"
        )

        # A session user is what a request handler holds: slotted, no __dict__.
        session_actor = SessionUser({"id": alice.id, "username": alice.username})
        check(
            "a session user has no instance dictionary to stash a memo on",
            not hasattr(session_actor, "__dict__"),
        )

        await checker.grant_tenant_perm(
            alice.id, "change_post", "post", TenantKey.plain(ORG_A)
        )

        print("\n── a session user resolves permissions per organization ──")
        with tenant_context(ORG_A):
            in_a = await checker.has_perm(session_actor, "change_post", "post")
        with tenant_context(ORG_B):
            in_b = await checker.has_perm(session_actor, "change_post", "post")
        check("the grant applies in its own organization", in_a)
        check("and nowhere else", in_b is False)

        print("\n── the memo answers the second call ──")
        with tenant_context(ORG_A):
            before = db.queries
            again = await checker.has_perm(session_actor, "change_post", "post")
            after = db.queries
        check("the memoized answer is the same", again)
        check("and costs no query", after == before, f"{before} → {after}")
        check(
            "the memo is readable per scope",
            checker.cached_permissions(session_actor, TenantKey.plain(ORG_A))
            is not None
            and checker.cached_permissions(session_actor, TenantKey.plain(ORG_B))
            is not None,
        )

        print("\n── a revoke drops the memo ──")
        await checker.revoke_tenant_perm(
            alice.id, "change_post", "post", TenantKey.plain(ORG_A)
        )
        check(
            "revoking clears the memoized set",
            checker.cached_permissions(session_actor, TenantKey.plain(ORG_A)) is None,
        )
        with tenant_context(ORG_A):
            revoked = await checker.has_perm(session_actor, "change_post", "post")
        check("and the next answer reflects the revoke", revoked is False)

        print("\n── every actor shape resolves the same ──")
        await checker.grant_tenant_perm(
            alice.id, "view_post", "post", TenantKey.plain(ORG_A)
        )
        with tenant_context(ORG_A):
            by_session = await checker.has_perm(session_actor, "view_post", "post")
            by_model = await checker.has_perm(alice, "view_post", "post")
            by_adapter = await checker.has_perm(
                AdminIdentity(alice.id), "view_post", "post"
            )
        check(
            "a session user, a model row and an id adapter agree",
            by_session and by_model and by_adapter,
        )

        print("\n── OrgService accepts a session-user actor ──")
        policy = OrgPolicy(
            direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
        )
        service = OrgService(db, policy)
        founder = await User.objects.create(
            username="memo-founder",
            email="memo-founder@example.test",
            password_hash="x",
        )
        org = await service.create_org(founder, "memo-org", "Memo Org")
        founder_session = SessionUser({"id": founder.id, "username": founder.username})
        teammate = await User.objects.create(
            username="memo-teammate",
            email="memo-teammate@example.test",
            password_hash="x",
        )
        membership = await service.add_member(
            founder_session, org, teammate, roles=("member",)
        )
        check(
            "a session-user actor can add a member",
            membership.user_id == teammate.id and membership.org_id == org.id,
        )

        print("\n── clear_all drops everything ──")
        checker.clear_all()
        check(
            "no scope survives clear_all",
            checker.cached_permissions(session_actor, TenantKey.plain(ORG_A)) is None,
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
