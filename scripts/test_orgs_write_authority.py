"""A grant held outside an organization does not reach into it.

``OrgService`` is the advertised single write authority for memberships, roles,
invitations and ownership. Its permission check ran under the organization's
tenant context — and a tenant context deliberately returns that tenant's grants
PLUS every global grant, because a platform operator's site-wide role has to
work everywhere. It never asked whether the actor was a member, so a site-wide
``membership.add`` made a stranger an administrator of every organization in the
deployment.

The HTTP routes happen to sit behind ``Require.org_member()``, so the exposure
was the in-process API, the admin actions and any service code. That is the
wrong thing to rely on: the write authority is what has to be safe, not the
routes in front of it.

Membership is now required first, with one exemption — a site superuser, the
same exemption ``_require_owner`` already documents, because operating the
platform includes administering any organization on it.

Run: uv run hyper-test orgs_write_authority
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    Membership,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str, **fields) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
        **fields,
    )


async def member_count(org_id: int) -> int:
    return await Membership.objects.filter(org_id=org_id).count()


async def test_a_global_grant_does_not_reach_into_an_organization(
    service: OrgService, checker: PermissionChecker, org, victim: User
) -> None:
    """The hole: a stranger with a site-wide grant administering someone else's org."""
    stranger = await make_user(unique("stranger"))
    await checker.grant_user_perm(stranger.id, "add", "membership")

    check(
        "the stranger is not a member",
        await Membership.objects.filter(user_id=stranger.id, org_id=org.id).first()
        is None,
    )
    check(
        "and their global grant does answer True under the org's context",
        await checker.has_tenant_perm(
            stranger, "membership.add", tenant=TenantKey.org(org.id)
        ),
        "the premise of this test is gone; a global grant no longer reaches "
        "the tenant context at all, which is a different change",
    )

    before = await member_count(org.id)
    refused = ""
    try:
        await service.add_member(stranger, org, victim)
    except OrgAuthorizationError as exc:
        refused = str(exc)
    check(
        "a non-member holding a global grant may NOT add a member",
        bool(refused),
        f"the organization went from {before} to {await member_count(org.id)} "
        "memberships at the hands of a stranger",
    )
    check(
        "and the refusal says membership is what is missing",
        "not an active member" in refused,
        refused,
    )
    check(
        "no membership was written",
        await member_count(org.id) == before,
    )


async def test_a_suspended_member_cannot_write(
    service: OrgService, checker: PermissionChecker, org, owner: User
) -> None:
    """Membership must be ACTIVE — a suspended admin is not an administrator."""
    suspended = await make_user(unique("suspended"))
    await service.add_member(owner, org, suspended, roles=("admin",))
    await service.suspend_member(owner, org, suspended)

    newcomer = await make_user(unique("newcomer"))
    before = await member_count(org.id)
    refused = ""
    try:
        await service.add_member(suspended, org, newcomer)
    except OrgAuthorizationError as exc:
        refused = str(exc)
    check(
        "a suspended admin may not write",
        bool(refused),
        "suspension is supposed to stop them acting, not just stop them being listed",
    )
    check("no membership was written", await member_count(org.id) == before)


async def test_a_member_with_the_permission_still_works(
    service: OrgService, org, owner: User
) -> None:
    """The requirement must not break the ordinary path it guards."""
    admin = await make_user(unique("admin"))
    await service.add_member(owner, org, admin, roles=("admin",))
    newcomer = await make_user(unique("recruit"))
    membership = await service.add_member(admin, org, newcomer)
    check(
        "an active admin of the organization may add a member",
        membership is not None,
        "the membership requirement is refusing the case it exists to allow",
    )


async def test_a_superuser_is_the_one_exemption(
    service: OrgService, org, owner: User
) -> None:
    """Operating the platform includes administering any organization on it."""
    root = await make_user(unique("root"), is_superuser=True)
    check(
        "the superuser is not a member either",
        await Membership.objects.filter(user_id=root.id, org_id=org.id).first() is None,
    )
    newcomer = await make_user(unique("byroot"))
    membership = await service.add_member(root, org, newcomer)
    check(
        "a site superuser may administer an organization they do not belong to",
        membership is not None,
    )


async def test_is_staff_does_not_authorize_creation(db: Database) -> None:
    """A boolean column is not a second authorization authority."""
    gated = OrgService(
        db,
        OrgPolicy(
            direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.INVITE
        ),
    )
    staffer = await make_user(unique("staffer"), is_staff=True)
    refused = ""
    try:
        await gated.create_org(staffer, unique("staffco"), "Staff Co")
    except OrgAuthorizationError as exc:
        refused = str(exc)
    check(
        "the is_staff flag alone does not authorize organization creation",
        bool(refused),
        "the flag and the permission are two authorities that can disagree "
        "about the same user",
    )
    check(
        "and the refusal names the permission to grant",
        "organization.create" in refused,
        refused,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine)
        checker = PermissionChecker(db)

        owner = await make_user(unique("owner"))
        org = await service.create_org(owner, "Acme", "Acme")
        victim = await make_user(unique("victim"))

        print("\n── a grant from outside does not reach in ──")
        await test_a_global_grant_does_not_reach_into_an_organization(
            service, checker, org, victim
        )
        await test_a_suspended_member_cannot_write(service, checker, org, owner)

        print("\n── and the ordinary paths still work ──")
        await test_a_member_with_the_permission_still_works(service, org, owner)
        await test_a_superuser_is_the_one_exemption(service, org, owner)

        print("\n── creation has one authority ──")
        await test_is_staff_does_not_authorize_creation(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
