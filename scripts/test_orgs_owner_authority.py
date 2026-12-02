"""Owner-only verbs answer to an ACTIVE owner of THIS organization, and nobody else.

What was wrong. ``OrgService._require_owner`` — the gate on
``transfer_ownership`` and ``set_org_active`` — asked whether ``"owner"`` was
among ``get_user_group_names(actor, tenant=TenantKey.org(org))``. That call merges the
actor's site-wide grants into the organization's, and it never looks at the
membership. So a SUSPENDED co-owner (suspension keeps the role rows; it is the
verb that takes access away while keeping the record) still deactivated the
organization and handed it away, and a user who was not a member at all but
held an ``owner`` grant with no organization scope deactivated any
organization in the deployment. The permission gate beside it
(``_require_perm``) refused that same user, so the two authorities disagreed
about who the organization's owners are.

What the fix is. ``_require_owner`` asks the one question the last-owner rule
already answers: is the actor in ``_owner_ids`` — active members holding the
owner role granted inside this organization. A site superuser stays exempt.

What this proves: a suspended owner's deactivation and transfer are refused and
the organization's active flag and ``owner_user_id`` are unchanged; a
non-member holding a site-wide owner grant (written straight into the table,
since the checker now refuses to write one) and an owner of a DIFFERENT
organization are both refused; an active owner still deactivates, reactivates
and transfers.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.user import (
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import Organization, drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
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


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def refused(coro) -> bool:
    try:
        await coro
    except OrgAuthorizationError:
        return True
    return False


async def org_row(db, org_id: int) -> Organization:
    return await Organization.objects.using(db).filter(id=org_id).first()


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
        roles = await ensure_org_roles(db)

        service = OrgService(db, POLICY)
        founder = await make_user("founder")
        co_owner = await make_user("co_owner")
        member = await make_user("member")
        org = await service.create_org(founder, "acme", "Acme")
        await service.add_member(founder, org, co_owner, roles=("owner",))
        await service.add_member(founder, org, member, roles=("member",))

        print("\n── A suspended owner owns nothing ──")
        await service.suspend_member(founder, org, co_owner)
        check(
            "a suspended owner deactivating the organization is refused",
            await refused(service.set_org_active(co_owner, org, False)),
        )
        check(
            "…and the organization is still active",
            await in_service(db, org.id),
        )
        check(
            "a suspended owner transferring ownership is refused",
            await refused(service.transfer_ownership(co_owner, org, member)),
        )
        check(
            "…and owner_user_id is unchanged",
            (await org_row(db, org.id)).owner_user_id == founder.id,
        )

        print("\n── An owner grant held outside the organization owns nothing ──")
        outsider = await make_user("outsider")
        # The checker refuses to write a site-wide grant of an organization
        # role now; the row is written directly, as an import or a hand-written
        # statement would.
        await UserGroup.objects.using(db).create(
            user_id=outsider.id, group_id=roles["owner"].id, tenant_id=None
        )
        check(
            "a non-member with a site-wide owner grant deactivating is refused",
            await refused(service.set_org_active(outsider, org, False)),
        )
        other_owner = await make_user("other_owner")
        await service.create_org(other_owner, "globex", "Globex")
        check(
            "the owner of a different organization deactivating this one is refused",
            await refused(service.set_org_active(other_owner, org, False)),
        )
        check(
            "…and the organization is still active",
            await in_service(db, org.id),
        )

        print("\n── An active owner still acts ──")
        await service.set_org_active(founder, org, False)
        check("an active owner deactivates", not await in_service(db, org.id))
        await service.set_org_active(founder, org, True)
        check("…and reactivates", await in_service(db, org.id))
        await service.unsuspend_member(founder, org, co_owner)
        moved = await service.transfer_ownership(co_owner, org, member)
        check(
            "a reactivated owner transfers ownership again",
            moved.owner_user_id == member.id,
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
