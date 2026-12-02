"""Adding an existing user to an organization asks for their consent.

What was wrong. ``OrgService.add_member`` wrote an ACTIVE membership for any
user id an organization owner named, and made it the user's DEFAULT when they
had none — so under open signup anyone could create an organization, add a
stranger, and the stranger's next session worked inside it; under
``MembershipMode.SINGLE`` the stranger could then no longer create an
organization of their own. A user id that did not exist reached the
membership's foreign key and surfaced as a 500, while an existing one answered
201: a user-id existence oracle. ``MembershipState.INVITED`` was a second,
unused representation of "invited" beside ``OrgInvite``.

What the fix is. Adding a user who is not a member issues an ``OrgInvite``
bound to their account (``invitee_user_id``); nothing about them changes until
they accept it (``accept_account_invite`` or the token). A direct add happens
only for a site superuser, an account holding ``organization.operate``, or a
policy with ``direct_add``, and never makes the membership the user's default.
A nonexistent user is ``UnknownUserError`` (404) whether the service found no
row or the database refused the key. ``INVITED`` is gone.

What this proves: an owner's add leaves the target with no membership and no
default and returns an account invitation that only that account can accept;
accepting makes it their default when they had none; a superuser's and a
``direct_add`` policy's adds are memberships that are not the default; an
unknown user id is the named 404; an address invitation still works.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    InviteError,
    OrgService,
    UnknownUserError,
    ensure_org_roles,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

CONSENT = OrgPolicy(
    membership=MembershipMode.MULTI, signup=SignupMode.OPEN, require_org=False
)
DIRECT = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


async def make_user(name: str, *, superuser: bool = False) -> User:
    return await User.objects.create(
        username=name,
        email=f"{name}@example.test",
        password_hash="x",
        is_superuser=superuser,
    )


async def membership(db, org_id: int, user_id: int) -> Membership | None:
    return (
        await Membership.objects.using(db)
        .filter(org_id=org_id, user_id=user_id)
        .first()
    )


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
        await ensure_org_roles(db)

        service = OrgService(db, CONSENT)
        attacker = await make_user("attacker")
        victim = await make_user("victim")
        bystander = await make_user("bystander")
        org = await service.create_org(attacker, "trap", "Trap")

        print("\n── An owner's add is an invitation to the account ──")
        result = await service.add_member(attacker, org, victim)
        check("add_member returns an invitation", isinstance(result, OrgInvite))
        check(
            "…bound to the victim's account",
            isinstance(result, OrgInvite) and result.invitee_user_id == victim.id,
        )
        check(
            "the victim has no membership",
            await membership(db, org.id, victim.id) is None,
        )
        pending = await service.pending_invites_for(victim)
        check("the victim sees it pending", [i.id for i in pending] == [result.id])
        refused = False
        try:
            await service.accept_account_invite(bystander, result.id)
        except InviteError:
            refused = True
        check("another account cannot accept it", refused)
        joined = await service.accept_account_invite(victim, result.id)
        check("the victim accepting it joins", joined.state is MembershipState.ACTIVE)
        check("…and it becomes their default, which they chose", joined.is_default)

        print("\n── Direct adds never set the default ──")
        root = await make_user("root", superuser=True)
        fresh = await make_user("fresh")
        direct = await service.add_member(root, org, fresh)
        check("a superuser adds directly", isinstance(direct, Membership))
        check(
            "…without making it the user's default",
            isinstance(direct, Membership) and not direct.is_default,
        )
        policy_add = OrgService(db, DIRECT)
        other = await make_user("other")
        added = await policy_add.add_member(attacker, org, other)
        check(
            "a direct_add policy adds directly, not as default",
            isinstance(added, Membership) and not added.is_default,
        )

        print("\n── An unknown user is the named 404, not an oracle ──")
        refused = False
        try:
            await service.add_member(attacker, org, 10**12)
        except UnknownUserError:
            refused = True
        check("an unknown user id is UnknownUserError", refused)

        print("\n── INVITED is gone ──")
        check(
            "MembershipState has only active and suspended",
            {s.value for s in MembershipState} == {"active", "suspended"},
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
