"""Taking an organization out of service is one write, whatever its size.

What was wrong. ``OrgService.set_org_active`` read every membership row of the
organization inside its locked transaction, queued each member for an
auth-epoch bump through a list whose membership test made N touches cost N²/2
comparisons, and after COMMIT awaited one epoch publish per member — a
50 000-member organization spent seconds in its transaction and then N serial
store round trips on the request that asked.

What the fix is. The write raises the organization's generation — one upserted row in
the same transaction, published to this process after COMMIT — which every
session's freshness check already compares on each request. No member is
named, no member's epoch moves, and every live session holding the
organization rebuilds itself on its next request.

What this proves: a member's session built before deactivation is reported
stale afterwards and rebuilds without the organization; the member's own
epoch did not move; a deactivation that rolls back leaves the generation
where it was; reactivation brings the organization back to a rebuilt session.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import (
    get_auth_epoch,
    org_generation,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import install_session_enrichment
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


class FailsAfterDeactivation(OrgService):
    """A deactivation whose transaction fails after the generation row."""

    def _checker(self, tx, actor, effects):
        raise RuntimeError("fail inside the transaction")


async def session_orgs(db, user: User) -> tuple[dict[str, object], set[int]]:
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    return session, {entry["id"] for entry in session["orgs"]}


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    install_session_enrichment(POLICY)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY)
        owner = await User.objects.create(
            username="gen_owner", email="gen_owner@example.test", password_hash="x"
        )
        member = await User.objects.create(
            username="gen_member", email="gen_member@example.test", password_hash="x"
        )
        org = await service.create_org(owner, "gen", "Gen")
        await service.add_member(owner, org, member)

        before, held = await session_orgs(db, member)
        check("the member's session holds the organization", org.id in held)
        check(
            "…and is fresh",
            await stale_authorization_stamp(before, member.id) is None,
        )
        epoch = get_auth_epoch(member.id)
        generation = org_generation(org.id)

        print("\n── A deactivation that rolls back moves nothing ──")
        failed = False
        try:
            await FailsAfterDeactivation(db, POLICY).set_org_active(owner, org, False)
        except RuntimeError:
            failed = True
        check("the write failed inside its transaction", failed)
        check("the generation did not move", org_generation(org.id) == generation)

        print("\n── Deactivation is one generation, not one epoch per member ──")
        await service.set_org_active(owner, org, False)
        check("the generation moved once", org_generation(org.id) == generation + 1)
        check("the member's own epoch did not move", get_auth_epoch(member.id) == epoch)
        check(
            "the member's existing session is reported stale",
            await stale_authorization_stamp(before, member.id) is not None,
        )
        _after, held = await session_orgs(db, member)
        check("a rebuilt session no longer holds the organization", org.id not in held)

        print("\n── Reactivation reaches the rebuilt session too ──")
        await service.set_org_active(owner, org, True)
        _again, held = await session_orgs(db, member)
        check("the organization is back", org.id in held)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
