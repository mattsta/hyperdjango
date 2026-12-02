"""An invitation is consumed exactly once, and withdrawal is never erased.

What was wrong. ``accept_invite`` read the invitation without a lock, checked
it, joined, then saved the WHOLE row back. An acceptance racing a withdrawal
wrote back the ``revoked_at`` it had read before the withdrawal committed: the
withdrawal returned success, the member joined anyway, and the row lost the
record that it had ever been withdrawn. Two accounts sharing the invited
address accepted one single-use token at once and both joined, because the
only constraint behind "used once" was per (user, organization). A suspended
member accepting a pending invitation was flipped back to active by the join,
undoing their own suspension. Invitations to ``bob@EXAMPLE.test`` refused the
account ``bob@example.test``, and any number of live invitations to one
address could be issued.

What the fix is. Every invitation write takes the organization's row lock
first, and CONSUMES the invitation with one conditional statement
(``UPDATE … WHERE accepted_at IS NULL AND revoked_at IS NULL AND expires_at >
now() RETURNING id``) that writes only the columns it owns — so one acceptance,
or one withdrawal, wins, and the loser is told the invitation is no longer
live. Joining refuses an existing (suspended) membership, and suspending a
member withdraws the invitations they could accept. Addresses are stored with
the domain case-folded; a second live invitation to one address is refused,
naming resend; ``invites_reserve_seats`` makes a live invitation hold a seat.

What this proves: accept-vs-withdraw and double-accept, each as two real
concurrent transactions, end with exactly one winner and a row that agrees
with it; a suspended member cannot accept their way back; the domain's case
does not matter and the local part's does; duplicates and over-reserving are
refused.

# hyper-test: db_isolated
"""

import asyncio

from _orgs_race import Gate, Outcome, run_race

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
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.service import (
    InviteConsumedError,
    InviteRecipientError,
    OrgService,
    SeatLimitError,
    ensure_org_roles,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)
RESERVING = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
    invites_reserve_seats=True,
)

PLANS = PlanRegistry()
PLANS.register(Plan(name="pair", seats=2, entitlements=frozenset()), default=True)


class Gated(OrgService):
    """Pauses after the invitation checks each side makes."""

    def __init__(self, db, policy: OrgPolicy, gate: Gate) -> None:
        super().__init__(db, policy)
        self.gate = gate

    async def _require_user(self, tx, user_id: int) -> None:
        await OrgService._require_user(self, tx, user_id)
        await self.gate("_require_user")

    async def _require_invite_rank(self, tx, actor, org_id: int, invite) -> None:
        await OrgService._require_invite_rank(self, tx, actor, org_id, invite)
        await self.gate("_require_invite_rank")


def job(points: frozenset[str], call):
    async def run(db: Database, gate: Gate):
        return await call(Gated(db, POLICY, gate))

    return (points, run)


async def make_user(name: str, email: str = "") -> User:
    return await User.objects.create(
        username=name, email=email or f"{name}@example.test", password_hash="x"
    )


def raised[T](outcome: Outcome[T], kind: type[Exception]) -> bool:
    return isinstance(outcome.error, kind)


async def races(db) -> None:
    service = OrgService(db, POLICY)

    print("\n── An acceptance racing a withdrawal ──")
    owner = await make_user("w_owner")
    bob = await make_user("w_bob")
    org = await service.create_org(owner, "withdraw", "Withdraw")
    invite, token = await service.invite(owner, org, "w_bob@example.test")
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "w_accept": job(
                frozenset({"_require_user"}), lambda s: s.accept_invite(bob, token)
            ),
            "w_revoke": job(
                frozenset({"_require_invite_rank"}),
                lambda s: s.revoke_invite(owner, org.id, invite.id),
            ),
        },
    )
    row = await OrgInvite.objects.using(db).filter(id=invite.id).first()
    joined = (
        await Membership.objects.using(db).filter(org_id=org.id, user_id=bob.id).count()
    )
    accepted = out["w_accept"].error is None
    revoked = out["w_revoke"].error is None
    check(
        "exactly one of the two succeeds",
        accepted != revoked,
        str({k: repr(v.error) for k, v in out.items()}),
    )
    check(
        "the loser is told the invitation is no longer live",
        raised(out["w_revoke"], InviteConsumedError)
        or raised(out["w_accept"], InviteConsumedError),
    )
    check(
        "the row records the winner and only the winner",
        (row.accepted_at is not None) == accepted
        and (row.revoked_at is not None) == revoked,
        f"accepted_at={row.accepted_at} revoked_at={row.revoked_at}",
    )
    check(
        "a membership exists exactly when the acceptance won", (joined == 1) == accepted
    )

    print("\n── Two accounts sharing the address accept one token at once ──")
    first = await make_user("twin_one", "twin@example.test")
    second = await make_user("twin_two", "twin@example.test")
    org2 = await service.create_org(owner, "twins", "Twins")
    _invite, token = await service.invite(owner, org2, "twin@example.test")
    point = frozenset({"_require_user"})
    out = await asyncio.to_thread(
        run_race,
        DB_URL,
        {
            "t_one": job(point, lambda s: s.accept_invite(first, token)),
            "t_two": job(point, lambda s: s.accept_invite(second, token)),
        },
    )
    members = await Membership.objects.using(db).filter(org_id=org2.id).count()
    check(
        "the single-use token made exactly one member (plus the owner)",
        members == 2,
        f"members={members}",
    )
    check(
        "the other acceptance is refused as consumed",
        sum(1 for o in out.values() if raised(o, InviteConsumedError)) == 1,
        str({k: repr(v.error) for k, v in out.items()}),
    )


async def sequential(db) -> None:
    service = OrgService(db, POLICY)
    owner = await make_user("s_owner")
    org = await service.create_org(owner, "seq", "Seq")

    print("\n── A suspended member cannot accept their way back ──")
    mallory = await make_user("mallory")
    _invite, token = await service.invite(owner, org, "mallory@example.test")
    await service.add_member(owner, org, mallory)
    await service.suspend_member(owner, org, mallory)
    row = await OrgInvite.objects.using(db).filter(email="mallory@example.test").first()
    check(
        "suspending withdrew the invitation they could accept",
        row.revoked_at is not None,
    )
    refused = False
    try:
        await service.accept_invite(mallory, token)
    except InviteConsumedError:
        refused = True
    check("…so accepting it is refused", refused)
    membership = (
        await Membership.objects.using(db)
        .filter(org_id=org.id, user_id=mallory.id)
        .first()
    )
    check(
        "…and the membership is still suspended",
        membership.state is MembershipState.SUSPENDED,
    )

    carol = await make_user("carol")
    await service.add_member(owner, org, carol)
    await service.suspend_member(owner, org, carol)
    _invite, token = await service.invite(owner, org, "carol@example.test")
    refused = False
    try:
        await service.accept_invite(carol, token)
    except OrgPolicyError as exc:
        refused = "unsuspend_member" in str(exc)
    check("an invitation issued AFTER the suspension still cannot reactivate", refused)

    print("\n── The domain's case does not matter; the local part's does ──")
    dora = await make_user("dora", "dora@example.test")
    _invite, token = await service.invite(owner, org, "dora@EXAMPLE.Test")
    stored = await OrgInvite.objects.using(db).filter(email="dora@example.test").first()
    check("the address is stored with the domain folded", stored is not None)
    joined = await service.accept_invite(dora, token)
    check("the invitee is accepted", joined.user_id == dora.id)
    upper = await make_user("upper", "Eve@example.test")
    _invite, token = await service.invite(owner, org, "eve@example.test")
    refused = False
    try:
        await service.accept_invite(upper, token)
    except InviteRecipientError:
        refused = True
    check("a different local part is a different person", refused)

    print("\n── One live invitation per address ──")
    await service.invite(owner, org, "once@example.test")
    refused = False
    try:
        await service.invite(owner, org, "once@EXAMPLE.test")
    except OrgPolicyError as exc:
        refused = "resend" in str(exc)
    check("a second live invitation to the address is refused, naming resend", refused)

    print("\n── Invitations reserve seats when the policy says so ──")
    reserving = OrgService(db, RESERVING, registry=PLANS)
    boss = await make_user("r_boss")
    team = await reserving.create_org(boss, "reserve", "Reserve")
    await reserving.invite(boss, team, "one@example.test")
    refused = False
    try:
        await reserving.invite(boss, team, "two@example.test")
    except SeatLimitError:
        refused = True
    check("an invitation beyond the plan's seats is refused at issue", refused)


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
        await races(db)
        await sequential(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
