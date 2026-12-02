"""A plan's seats can be priced by role: only seat-role holders occupy one.

What was wrong. ``OrgService._require_seat`` counted every ACTIVE membership,
so a product whose members include people it serves — hyperticket's portal
customers — paid a seat for each of them, and kept a seat limit of its own
beside the framework's. A plan had no way to say which roles take a seat.

What the fix is. ``Plan.seat_roles: frozenset[str] | None`` (None = every
member, the previous behaviour). Seat checks count, in SQL, the active
members holding one of those roles (``roster.count_seat_holders``); a join,
reactivation or live invitation whose roles include none of them takes no
seat; ``set_roles`` granting a seat role to an active member who held none
re-checks the seat under the organization's row lock. ``OrgService.
seat_usage`` and ``GET /orgs/{slug}/plan`` report seats used by the same
count.

What this proves: with ``seat_roles={owner, admin}`` and two seats, a plain
member joins a full organization while a second admin is refused (402) with
no membership or grant written; re-roling the member to admin is refused and
leaves their roles as they were; freeing a seat lets it through; reactivating
a suspended admin needs a seat and a suspended plain member does not; under
``invites_reserve_seats`` only a seat-role invitation holds one; the plan
route reports the same count; a plan with no seat roles still counts every
member; the seat count costs the same statements for 3 members and for 33;
and an empty ``seat_roles`` is refused at declaration.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

from hyperdjango.auth.user import UserGroup
from hyperdjango.orgs.models import Membership
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.roster import count_seat_holders
from hyperdjango.orgs.service import OrgService, SeatLimitError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    counted,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)
SEATED = frozenset({"owner", "admin"})


def _plans() -> PlanRegistry:
    plans = PlanRegistry()
    plans.register(
        Plan(name="desk", seats=2, entitlements=frozenset(), seat_roles=SEATED),
        default=True,
    )
    plans.register(Plan(name="flat", seats=2, entitlements=frozenset()))
    return plans


async def refused(call) -> bool:
    try:
        await call()
    except SeatLimitError:
        return True
    return False


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        plans = _plans()
        surface = build_surface(db, POLICY, plans=plans)
        service = surface.service
        owner = await make_user("seat-owner")
        adam = await make_user("seat-adam")
        mia = await make_user("seat-mia")
        eve = await make_user("seat-eve")
        cust = await make_user("seat-cust")
        org = await service.create_org(owner, "desk", "Desk")
        await service.add_member(owner, org, adam, roles=("admin",))

        print("\n── Only seat-role holders occupy a seat ──")
        usage = await service.seat_usage(org)
        check(
            "owner and admin fill the two seats",
            usage.used == 2
            and not usage.available
            and usage.seat_roles == ("admin", "owner"),
            str(usage),
        )
        await service.add_member(owner, org, mia, roles=("member",))
        check(
            "a plain member joins a full organization",
            await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=mia.id)
            .exists(),
        )
        grants_before = (
            await UserGroup.objects.using(db).filter(tenant_id=org.id).count()
        )
        check(
            "a second admin is refused",
            await refused(
                lambda: service.add_member(owner, org, eve, roles=("admin",))
            ),
        )
        check(
            "…with no membership and no grant written",
            not await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=eve.id)
            .exists()
            and await UserGroup.objects.using(db).filter(tenant_id=org.id).count()
            == grants_before,
        )

        print("\n── Re-roling into a seat role takes a seat ──")
        check(
            "member → admin is refused while seats are full",
            await refused(lambda: service.set_roles(owner, org, mia, ["admin"])),
        )
        check(
            "…and leaves the member's roles as they were",
            await service.member_roles(org, [mia.id]) == {mia.id: ["member"]},
        )
        await service.suspend_member(owner, org, adam)
        roles = await service.set_roles(owner, org, mia, ["admin"])
        check("with a seat freed, member → admin goes through", roles == ["admin"])

        print("\n── Reactivation takes a seat only for a seat role ──")
        check(
            "reactivating the suspended admin needs a seat that is gone",
            await refused(lambda: service.unsuspend_member(owner, org, adam)),
        )
        await service.add_member(owner, org, cust, roles=("member",))
        await service.suspend_member(owner, org, cust)
        back = await service.unsuspend_member(owner, org, cust)
        check(
            "a suspended plain member comes back without a seat",
            back.state.value == "active",
        )

        print("\n── Invitations reserve only seat-role seats ──")
        reserving = OrgService(
            db, OrgPolicy(require_org=False, invites_reserve_seats=True), registry=plans
        )
        invite, _t = await reserving.invite(
            owner, org, "customer@x.test", roles=("member",)
        )
        check("a member invitation is issued into a full organization", invite.id > 0)
        check(
            "an admin invitation is refused (402) while seats are full",
            await refused(
                lambda: reserving.invite(owner, org, "agent@x.test", roles=("admin",))
            ),
        )

        print("\n── The plan route reports the same count ──")
        resp = surface.client(owner.username).get("/api/orgs/desk/plan")
        body = resp.json()
        check(
            "seats_used and seat_roles are the service's",
            resp.status == 200
            and body["seats_used"] == 2
            and body["seat_roles"] == ["admin", "owner"]
            and body["seat_available"] is False,
            resp.text(),
        )

        print("\n── No seat roles: every member counts ──")
        flat_owner = await make_user("flat-owner")
        flat = await service.create_org(flat_owner, "flat", "Flat", plan="flat")
        await service.add_member(flat_owner, flat, await make_user("flat-one"))
        check(
            "a third member of a two-seat flat plan is refused",
            await refused(
                lambda: service.add_member(flat_owner, flat, eve, roles=("member",))
            ),
        )

        print("\n── The count does not grow with the organization ──")
        small_n, small = await counted(lambda: count_seat_holders(db, org.id, SEATED))
        for n in range(30):
            await service.add_member(owner, org, await make_user(f"cust{n}"))
        large_n, large = await counted(lambda: count_seat_holders(db, org.id, SEATED))
        check(
            "3 and 33 members cost the same statements to count",
            small_n == large_n and small == large == 2,
            f"{small_n}/{small} vs {large_n}/{large}",
        )

        print("\n── Declaration ──")
        refusal = ""
        try:
            Plan(name="bad", seats=1, entitlements=frozenset(), seat_roles=frozenset())
        except ValueError as exc:
            refusal = str(exc)
        check("an empty seat_roles is refused", "seat_roles" in refusal, refusal)
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
