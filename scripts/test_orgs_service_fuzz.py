"""Property tests for the organization write authority under random sequences.

Two invariants must survive ANY order of membership mutations, including orders
no application would write on purpose — that is what makes them invariants
rather than properties of the happy path:

1. **An organization is never left without an owner.** Every sequence of adds,
   removals, role changes, suspensions and ownership transfers ends with at
   least one active member holding the ``owner`` role.
2. **A ``SINGLE`` policy never admits a second active membership.** However the
   sequence interleaves joins across two organizations, no user ends up active
   in more than one.

Refusals are expected and are part of the property: an operation that would
break a rule raises ``OrgPolicyError`` (an authorization failure, a seat limit,
a last-owner refusal are all subclasses) and the sequence continues. Anything
else escaping is a genuine failure.

Each example runs against the real database on one shared event loop, so the
transaction and signal machinery under test is the production one.

# hyper-test: db_isolated
"""

import asyncio

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.roles import roles_in_org
from hyperdjango.orgs.service import OWNER_ROLE, OrgService, ensure_org_roles
from hyperdjango.testkit import finish, isolated_database_url, run_main
from hyperdjango.testkit.property import run_property

DB_URL = isolated_database_url()

MULTI = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)
SINGLE = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.SINGLE,
    signup=SignupMode.OPEN,
    allow_switch=False,
)

ROLES = ["owner", "admin", "member", "billing"]

operations = st.lists(
    st.tuples(
        st.sampled_from(
            ["add", "remove", "roles", "suspend", "reactivate", "transfer"]
        ),
        st.integers(min_value=0, max_value=2),
        st.sampled_from(ROLES),
        st.integers(min_value=0, max_value=1),
    ),
    min_size=1,
    max_size=10,
)

# One connection and one event loop for every example: Hypothesis drives a
# synchronous property, and re-entering asyncio per example would tear the pool
# down under the database it is testing.
_loop: asyncio.AbstractEventLoop | None = None
_db: Database | None = None
_seq = 0


def _next(prefix: str) -> str:
    global _seq
    _seq += 1
    return f"{prefix}_{_seq}"


async def _setup_world(policy: OrgPolicy, org_count: int):
    """A founder, three candidate members and ``org_count`` organizations."""
    service = OrgService(_db, policy)
    founders = []
    orgs = []
    for _ in range(org_count):
        founder = await User.objects.create(
            username=_next("fuzz_founder"),
            email=f"{_next('fuzz_founder')}@example.test",
            password_hash="x",
        )
        founders.append(founder)
        orgs.append(await service.create_org(founder, _next("fuzz-org"), "Fuzz"))
    members = [
        await User.objects.create(
            username=_next("fuzz_member"),
            email=f"{_next('fuzz_member')}@example.test",
            password_hash="x",
        )
        for _ in range(3)
    ]
    return service, founders, orgs, members


async def _apply(service: OrgService, founders, orgs, members, ops) -> None:
    """Run the generated operations, letting every policy refusal through."""
    actors = list(founders)
    for kind, who, role, where in ops:
        org_index = where % len(orgs)
        org = orgs[org_index]
        actor = actors[org_index]
        user = members[who % len(members)]
        try:
            match kind:
                case "add":
                    await service.add_member(actor, org, user, roles=(role,))
                case "remove":
                    await service.remove_member(actor, org, user)
                case "roles":
                    await service.set_roles(actor, org, user, (role,))
                case "suspend":
                    await service.suspend_member(actor, org, user)
                case "reactivate":
                    await service.unsuspend_member(actor, org, user)
                case "transfer":
                    await service.transfer_ownership(actor, org, user)
                    actors[org_index] = user
        except OrgPolicyError:
            # A refusal is the authority doing its job; the sequence continues.
            continue


async def _owner_count(org_id: int) -> int:
    """Active members of an organization holding the owner role, read through
    the RBAC authority exactly as the service's own invariant does."""
    checker = PermissionChecker(_db)
    active = await Membership.objects.filter(
        org_id=org_id, state=MembershipState.ACTIVE
    ).all()
    owners = 0
    for membership in active:
        names = await roles_in_org(checker, membership.user_id, org_id)
        if OWNER_ROLE in names:
            owners += 1
    return owners


async def _active_membership_counts(user_ids: list[int]) -> dict[int, int]:
    counts = {}
    for user_id in user_ids:
        counts[user_id] = await Membership.objects.filter(
            user_id=user_id, state=MembershipState.ACTIVE
        ).count()
    return counts


async def _scenario_owner_survives(ops) -> None:
    service, founders, orgs, members = await _setup_world(MULTI, 2)
    await _apply(service, founders, orgs, members, ops)
    for org in orgs:
        owners = await _owner_count(org.id)
        assert owners >= 1, (
            f"organization {org.id} was left with {owners} owners after {ops}"
        )


async def _scenario_single_holds(ops) -> None:
    service, founders, orgs, members = await _setup_world(SINGLE, 2)
    await _apply(service, founders, orgs, members, ops)
    everyone = [u.id for u in members] + [f.id for f in founders]
    counts = await _active_membership_counts(everyone)
    offenders = {uid: n for uid, n in counts.items() if n > 1}
    assert not offenders, (
        f"SINGLE policy left users active in several organizations: "
        f"{offenders} after {ops}"
    )


@given(ops=operations)
@settings(max_examples=25, deadline=None)
def property_an_organization_always_keeps_an_owner(ops):
    """No sequence of membership mutations can orphan an organization."""
    _loop.run_until_complete(_scenario_owner_survives(ops))


@given(ops=operations)
@settings(max_examples=25, deadline=None)
def property_single_membership_is_never_violated(ops):
    """Under SINGLE, no sequence gets a user into two organizations at once."""
    _loop.run_until_complete(_scenario_single_holds(ops))


def main() -> bool:
    global _loop, _db
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    _db = Database(DB_URL, max_size=4)
    _loop.run_until_complete(_db.connect())
    set_db(_db)
    try:
        _loop.run_until_complete(drop_org_tables(_db))
        _loop.run_until_complete(drop_rbac_tables(_db))
        _loop.run_until_complete(ensure_rbac_tables(_db))
        _loop.run_until_complete(ensure_org_tables(_db))
        # Meter accounts are provisioned by every create_org / add_member, so
        # the metering tables are part of this world.
        _loop.run_until_complete(MeterEngine(_db).ensure_tables())
        _loop.run_until_complete(ensure_org_roles(_db))

        run_property(property_an_organization_always_keeps_an_owner)
        run_property(property_single_membership_is_never_violated)
    finally:
        _loop.run_until_complete(drop_org_tables(_db))
        _loop.run_until_complete(drop_rbac_tables(_db))
        _loop.run_until_complete(_db.disconnect())
        _loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
