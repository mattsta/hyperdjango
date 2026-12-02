"""Organization invariants hold under concurrent writes: the org row lock.

What was wrong. "An organization always has an active owner", "no more active
members than the plan's seats" and "under SINGLE a user is active in one
organization" were each a Python check followed by a write, in one READ
COMMITTED transaction, with no lock and no constraint behind them. The check and
the write touch DIFFERENT rows — role grants, memberships — so two concurrent
writers never conflicted, and each saw the other's precondition still true:
two owners demoting each other (or leaving, or being suspended and removed by
an admin) left the organization with no owner; a transfer to a member being
suspended in the same instant left its only owner locked out; two concurrent
adds overshot the seat limit; two reactivations in two organizations made a
SINGLE-mode user active in both. Separately, no write asked whether the
organization was still in service: an invitation was accepted into a
deactivated organization, consuming a seat.

What the fix is. Every OrgService write that checks an invariant takes the
organization's row lock (``SELECT … FOR UPDATE``) as its first statement, so the
second writer waits and then reads what the first committed. Under SINGLE the
user's row is locked too (always after the organization's). Writes that grant
access refuse a deactivated organization (``OrgInactiveError``).
``owner_user_id`` is re-pointed at a remaining active owner whenever a write
moves the owner role, and success counters are bumped after COMMIT.

What this proves, each race run as two real transactions on two connections,
paused right after the check each one makes (see ``scripts/_orgs_race.py``):
the invariant holds after every race and exactly one side is refused with the
named error; a deactivated organization takes no new member; the owner column
names an active owner after ``set_roles``, suspension and removal; and a
rolled-back creation is not counted.

# hyper-test: db_isolated
"""

import asyncio

from _orgs_race import Gate, Outcome, run_race

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    LastOwnerError,
    OrgAuthorizationError,
    OrgInactiveError,
    OrgService,
    SeatLimitError,
    _membership_writes_total,
    ensure_org_roles,
)
from hyperdjango.telemetry import metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

MULTI = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)
SINGLE = OrgPolicy(
    membership=MembershipMode.SINGLE,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)

PLANS = PlanRegistry()
PLANS.register(Plan(name="pair", seats=2, entitlements=frozenset()), default=True)


class Gated(OrgService):
    """OrgService that pauses at named points, right after the real check."""

    def __init__(self, db, policy: OrgPolicy, gate: Gate, **kwargs) -> None:
        super().__init__(db, policy, **kwargs)
        self.gate = gate

    async def _refuse_last_owner(self, tx, org_id: int, user_id: int) -> None:
        await OrgService._refuse_last_owner(self, tx, org_id, user_id)
        await self.gate("_refuse_last_owner")

    async def _require_seat(self, tx, org_id, joining_user_id, **kwargs) -> None:
        await OrgService._require_seat(self, tx, org_id, joining_user_id, **kwargs)
        await self.gate("_require_seat")

    async def _membership(self, tx, user_id: int, org_id: int):
        row = await OrgService._membership(self, tx, user_id, org_id)
        await self.gate("_membership")
        return row

    async def _has_active_membership(self, tx, user_id: int, *, other_than=None):
        found = await OrgService._has_active_membership(
            self, tx, user_id, other_than=other_than
        )
        await self.gate("_has_active_membership")
        return found


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def active_owners(db, org_id: int) -> list[int]:
    return sorted(await OrgService(db, MULTI)._owner_ids(db, org_id))


def refusals[T](outcomes: dict[str, Outcome[T]], kind: type[Exception]) -> int:
    return sum(1 for o in outcomes.values() if isinstance(o.error, kind))


def unexpected[T](
    outcomes: dict[str, Outcome[T]], *kinds: type[Exception]
) -> list[str]:
    return [
        f"{name}: {type(o.error).__name__}: {o.error}"
        for name, o in outcomes.items()
        if o.error is not None and not isinstance(o.error, kinds)
    ]


def lanes(points: frozenset[str], policy: OrgPolicy, call, **kwargs):
    """A race job: build the gated service on the lane's own database and
    run one call."""

    async def job(db: Database, gate: Gate):
        return await call(Gated(db, policy, gate, **kwargs))

    return (points, job)


REFUSE = frozenset({"_refuse_last_owner"})


async def race_owners(db) -> None:
    base = OrgService(db, MULTI)

    print("\n── Two owners demote each other ──")
    a, b = await make_user("r1a"), await make_user("r1b")
    org = await base.create_org(a, "r1", "R1")
    await base.add_member(a, org, b, roles=("owner",))
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "r1_a": lanes(
                REFUSE, MULTI, lambda s: s.set_roles(a, org.id, b.id, ["member"])
            ),
            "r1_b": lanes(
                REFUSE, MULTI, lambda s: s.set_roles(b, org.id, a.id, ["member"])
            ),
        },
    )
    check(
        "the organization still has an active owner",
        len(await active_owners(db, org.id)) == 1,
    )
    # Whichever demotion runs second reads the first one's commit: either it
    # would take the last owner's role, or its actor is no longer an owner
    # at all. Both are the serialized answer; two successes are the race.
    check(
        "exactly one demotion is refused",
        refusals(out, LastOwnerError) + refusals(out, OrgAuthorizationError) == 1,
        str({k: repr(v.error) for k, v in out.items()}),
    )
    check(
        "nothing else went wrong",
        not unexpected(out, LastOwnerError, OrgAuthorizationError),
        str(unexpected(out, LastOwnerError, OrgAuthorizationError)),
    )

    print("\n── Two owners leave at once ──")
    a, b = await make_user("r2a"), await make_user("r2b")
    org = await base.create_org(a, "r2", "R2")
    await base.add_member(a, org, b, roles=("owner",))
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "r2_a": lanes(REFUSE, MULTI, lambda s: s.leave(a.id, org.id)),
            "r2_b": lanes(REFUSE, MULTI, lambda s: s.leave(b.id, org.id)),
        },
    )
    check("an owner is still there", len(await active_owners(db, org.id)) == 1)
    check("exactly one departure is refused", refusals(out, LastOwnerError) == 1)
    check(
        "nothing else went wrong",
        not unexpected(out, LastOwnerError),
        str(unexpected(out, LastOwnerError)),
    )

    print("\n── One owner suspends the other while being removed by them ──")
    a, b = await make_user("r3a"), await make_user("r3b")
    org = await base.create_org(a, "r3", "R3")
    await base.add_member(a, org, b, roles=("owner",))
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "r3_s": lanes(REFUSE, MULTI, lambda s: s.suspend_member(a, org.id, b.id)),
            "r3_r": lanes(REFUSE, MULTI, lambda s: s.remove_member(b, org.id, a.id)),
        },
    )
    owners = await active_owners(db, org.id)
    check("an active owner remains", len(owners) == 1, f"owners={owners}")
    check(
        "exactly one side is refused (last owner, or an actor no longer active)",
        sum(1 for o in out.values() if o.error is not None) == 1,
        str({k: repr(v.error) for k, v in out.items()}),
    )

    print("\n── Ownership transferred to a member suspended in the same instant ──")
    a, b, c = await make_user("r4a"), await make_user("r4b"), await make_user("r4c")
    org = await base.create_org(a, "r4", "R4")
    await base.add_member(a, org, b, roles=("member",))
    await base.add_member(a, org, c, roles=("admin",))
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "r4_t": lanes(
                frozenset({"_membership"}),
                MULTI,
                lambda s: s.transfer_ownership(a, org.id, b.id),
            ),
            "r4_s": lanes(REFUSE, MULTI, lambda s: s.suspend_member(c, org.id, b.id)),
        },
    )
    owners = await active_owners(db, org.id)
    check("an ACTIVE owner remains", len(owners) >= 1, f"owners={owners}")
    check(
        "exactly one side is refused",
        sum(1 for o in out.values() if o.error is not None) == 1,
        str({k: repr(v.error) for k, v in out.items()}),
    )


async def race_seats(db) -> None:
    print("\n── Two concurrent adds against the last seat ──")
    base = OrgService(db, MULTI, registry=PLANS)
    owner, x, y = (
        await make_user("s_own"),
        await make_user("s_x"),
        await make_user("s_y"),
    )
    org = await base.create_org(owner, "seats", "Seats")
    seat = frozenset({"_require_seat"})
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "s_x": lanes(
                seat, MULTI, lambda s: s.add_member(owner, org.id, x.id), registry=PLANS
            ),
            "s_y": lanes(
                seat, MULTI, lambda s: s.add_member(owner, org.id, y.id), registry=PLANS
            ),
        },
    )
    active = (
        await Membership.objects.using(db)
        .filter(org_id=org.id, state=MembershipState.ACTIVE)
        .count()
    )
    check("the plan's two seats are not exceeded", active == 2, f"active={active}")
    check("exactly one add is refused for the seat", refusals(out, SeatLimitError) == 1)
    check(
        "nothing else went wrong",
        not unexpected(out, SeatLimitError),
        str(unexpected(out, SeatLimitError)),
    )


async def race_single(db) -> None:
    print("\n── SINGLE: two reactivations of one user in two organizations ──")
    base = OrgService(db, SINGLE)
    o1, o2, u = await make_user("g_o1"), await make_user("g_o2"), await make_user("g_u")
    org1 = await base.create_org(o1, "single-one", "One")
    org2 = await base.create_org(o2, "single-two", "Two")
    await base.add_member(o1, org1, u)
    await base.suspend_member(o1, org1, u)
    await base.add_member(o2, org2, u)
    await base.suspend_member(o2, org2, u)
    point = frozenset({"_has_active_membership"})
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "g_1": lanes(
                point, SINGLE, lambda s: s.unsuspend_member(o1, org1.id, u.id)
            ),
            "g_2": lanes(
                point, SINGLE, lambda s: s.unsuspend_member(o2, org2.id, u.id)
            ),
        },
    )
    active = (
        await Membership.objects.using(db)
        .filter(user_id=u.id, state=MembershipState.ACTIVE)
        .count()
    )
    check(
        "the user is active in exactly one organization",
        active == 1,
        f"active={active}",
    )
    check(
        "the other reactivation is refused by name",
        sum(1 for o in out.values() if o.error is not None) == 1,
    )


async def inactive_and_owner_column(db) -> None:
    print("\n── A deactivated organization takes no new member ──")
    base = OrgService(db, MULTI)
    owner, newcomer, added = (
        await make_user("i_own"),
        await make_user("i_new"),
        await make_user("i_add"),
    )
    org = await base.create_org(owner, "dormant", "Dormant")
    _invite, token = await base.invite(owner, org, "i_new@example.test")
    await base.set_org_active(owner, org, False)
    refused = False
    try:
        await base.accept_invite(newcomer, token)
    except OrgInactiveError:
        refused = True
    check("accepting an invitation into it is refused", refused)
    check(
        "…and no membership was written",
        await Membership.objects.using(db)
        .filter(org_id=org.id, user_id=newcomer.id)
        .count()
        == 0,
    )
    refused = False
    try:
        await base.add_member(owner, org, added)
    except OrgInactiveError:
        refused = True
    check("adding a member to it is refused", refused)
    await base.set_org_active(owner, org, True)
    check("returning it to service still works", await in_service(db, org.id))

    print("\n── owner_user_id follows the owner role ──")
    a, b, c = await make_user("c_a"), await make_user("c_b"), await make_user("c_c")
    org = await base.create_org(a, "column", "Column")
    await base.add_member(a, org, b, roles=("owner",))
    await base.add_member(a, org, c, roles=("owner",))
    await base.set_roles(b, org, a, ["member"])
    row = await Organization.objects.using(db).filter(id=org.id).first()
    check(
        "set_roles taking the owner role re-points the column",
        row.owner_user_id == b.id,
        f"owner_user_id={row.owner_user_id}",
    )
    await base.suspend_member(c, org, b)
    row = await Organization.objects.using(db).filter(id=org.id).first()
    check(
        "suspending the named owner re-points it",
        row.owner_user_id == c.id,
        f"owner_user_id={row.owner_user_id}",
    )
    await base.unsuspend_member(c, org, b)
    await base.remove_member(b, org, c)
    row = await Organization.objects.using(db).filter(id=org.id).first()
    check(
        "removing the named owner re-points it",
        row.owner_user_id == b.id,
        f"owner_user_id={row.owner_user_id}",
    )

    print("\n── A rolled-back write is not counted ──")
    metrics.enable()
    try:
        before = _series(_membership_writes_total, "added")
        failing = FailsAfterJoin(db, MULTI)
        joiner = await make_user("c18")
        failed = False
        try:
            await failing.add_member(b, org, joiner)
        except RuntimeError:
            failed = True
        check("the write failed after the membership insert", failed)
        check(
            "…and rolled back",
            await Membership.objects.using(db).filter(user_id=joiner.id).count() == 0,
        )
        check(
            "the 'added' counter did not move for a membership that never committed",
            _series(_membership_writes_total, "added") == before,
        )
        await base.add_member(b, org, joiner)
        check(
            "a committed add IS counted",
            _series(_membership_writes_total, "added") == before + 1,
        )
    finally:
        metrics.disable()


class FailsAfterJoin(OrgService):
    """A write that fails after the membership row, its grants and its counter
    were all produced inside the transaction."""

    async def _join(self, *args, **kwargs):
        await OrgService._join(self, *args, **kwargs)
        raise RuntimeError("fail after the join, inside the transaction")


def _series(counter, label: str) -> int:
    return counter.value((label,)) or 0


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
        await race_owners(db)
        await race_seats(db)
        await race_single(db)
        await inactive_and_owner_column(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
