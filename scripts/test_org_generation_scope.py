"""A change to one organization rebuilds the sessions that carry it, no others.

What was wrong. Taking an organization out of service, suspending it, renaming
it or changing one of its own roles' permissions raised the PLATFORM-wide
policy generation (``OrgService._announce_lifecycle`` and ``rename`` called
``bump_policy_generation``; a role's permission change went through
``PermissionChecker._begin_policy_change``). Every live session on the
platform compares that one number, so every one of them — members of a
thousand unrelated organizations — rebuilt itself from the database on its
next request, once per change to any single organization.

What the fix is. Each organization has its own generation, a row
``org:<id>`` beside the policy generation, raised by the change's own
transaction and published after COMMIT. A session stamps the sum of the
generations of the organizations it carries (``_org_generation``) and
``stale_authorization_stamp`` compares it with the live sum over the same
entries; the counters only move forward, so the sum moves exactly when one of
the session's organizations did. Organization rows also record the value of a
shared counter (``org-changes``) whose row lock orders them to COMMIT, so a
process reading a shared store reads exactly the rows past the last counter
value it saw.

What this proves: deactivating organization A reports stale exactly the
sessions carrying A — a member only of A, and a member active in B who also
carries A — while a session of B alone stays fresh and the policy generation
does not move; the rebuilt sessions no longer hold A; a deactivation that
rolls back moves nothing; an organization-owned role's permission change and a
rename move A's generation only; a stamp written after an adoption it could
not have seen is ``-1`` (rebuilt once, never missed); and the shared store's
read returns an organization row exactly when it moved past the counter value
the reader saw, which is how a shared authority adopts a change another
process committed without being told of it.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.permissions import (
    _BUMP_ORG_GENERATION_SQL,
    ORG_CHANGES,
    ORG_GENERATION_PREFIX,
    ORG_GENERATION_SESSION_KEY,
    AuthorizationStamp,
    SharedAuthEpochs,
    org_generation,
    policy_generation,
    publish_org_generation,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import PERM_MEMBER_ADD
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import install_session_enrichment, switch_active_org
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


def org_ids(session: dict[str, object]) -> set[int]:
    return {entry["id"] for entry in session["orgs"]}


async def fresh(session: dict[str, object], user: User) -> bool:
    return await stale_authorization_stamp(session, user.id) is None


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
        await ensure_session_tables(db, drop=True)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY)

        async def user(name: str) -> User:
            return await User.objects.create(
                username=name, email=f"{name}@example.test", password_hash="x"
            )

        owner = await user("scope_owner")
        only_a = await user("scope_only_a")
        only_b = await user("scope_only_b")
        both = await user("scope_both")
        org_a = await service.create_org(owner, "scope-a", "A")
        org_b = await service.create_org(owner, "scope-b", "B")
        await service.add_member(owner, org_a, only_a)
        await service.add_member(owner, org_b, only_b)
        await service.add_member(owner, org_a, both)
        await service.add_member(owner, org_b, both)

        a_session = await build_session_data(only_a.id, db, id=only_a.id)
        b_session = await build_session_data(only_b.id, db, id=only_b.id)
        both_session = await switch_active_org(both.id, db, org_b.id, id=both.id)
        check("A's member carries A", org_ids(a_session) == {org_a.id})
        check("B's member carries B only", org_ids(b_session) == {org_b.id})
        check(
            "the two-organization member acts in B and carries A too",
            both_session["active_org_id"] == org_b.id
            and org_ids(both_session) == {org_a.id, org_b.id},
        )
        check(
            "every session is stamped with its organizations' generations",
            all(
                ORG_GENERATION_SESSION_KEY in s
                for s in (a_session, b_session, both_session)
            ),
        )
        for label, session, member in (
            ("A's member", a_session, only_a),
            ("B's member", b_session, only_b),
            ("the two-organization member", both_session, both),
        ):
            check(f"{label}'s session starts fresh", await fresh(session, member))

        platform = policy_generation()
        a_gen = org_generation(org_a.id)
        b_gen = org_generation(org_b.id)

        print("\n── A deactivation that rolls back moves nothing ──")
        failed = False
        try:
            await FailsAfterDeactivation(db, POLICY).set_org_active(owner, org_a, False)
        except RuntimeError:
            failed = True
        check("the write failed inside its transaction", failed)
        check("A's generation did not move", org_generation(org_a.id) == a_gen)
        check("A's member is still fresh", await fresh(a_session, only_a))

        print("\n── Deactivating A reaches exactly the sessions carrying A ──")
        await service.set_org_active(owner, org_a, False)
        check("A's generation moved once", org_generation(org_a.id) == a_gen + 1)
        check("B's generation did not move", org_generation(org_b.id) == b_gen)
        check("the policy generation did not move", policy_generation() == platform)
        check(
            "a session of B alone is NOT rebuilt",
            await fresh(b_session, only_b),
        )
        check(
            "A's member's session is reported stale",
            not await fresh(a_session, only_a),
        )
        check(
            "a session active in B that carries A is reported stale",
            not await fresh(both_session, both),
        )
        rebuilt_a = await build_session_data(only_a.id, db, id=only_a.id)
        rebuilt_both = await switch_active_org(both.id, db, org_b.id, id=both.id)
        check("A's member's rebuilt session holds no A", org_ids(rebuilt_a) == set())
        check(
            "the two-organization member's rebuilt session holds B only",
            org_ids(rebuilt_both) == {org_b.id},
        )
        check("the rebuilt sessions are fresh", await fresh(rebuilt_both, both))

        print("\n── Reactivation, a rename and an own role move A only ──")
        await service.set_org_active(owner, org_a, True)
        back = await build_session_data(only_a.id, db, id=only_a.id)
        check("A is back in its member's session", org_ids(back) == {org_a.id})
        check("…which is fresh", await fresh(back, only_a))
        await service.rename(owner, org_a, name="A renamed")
        check("a rename moved A's generation", org_generation(org_a.id) == a_gen + 3)
        check("…and not the policy generation", policy_generation() == platform)
        check("…and left B's member fresh", await fresh(b_session, only_b))
        check("…and reported A's member stale", not await fresh(back, only_a))

        back = await build_session_data(only_a.id, db, id=only_a.id)
        await service.create_role(owner, org_a, "reviewer", rank=20)
        before_role = org_generation(org_a.id)
        await service.update_role(
            owner, org_a, "reviewer", permissions=[PERM_MEMBER_ADD]
        )
        check(
            "an own role's permission change moved A's generation",
            org_generation(org_a.id) > before_role,
        )
        check("…and not the policy generation", policy_generation() == platform)
        check("…and left B's member fresh", await fresh(b_session, only_b))
        check("…and reported A's member stale", not await fresh(back, only_a))

        print("\n── A value adopted after the build's reads is stamped unseen ──")
        session = await build_session_data(only_b.id, db, id=only_b.id)
        stamp = AuthorizationStamp(
            session["_auth_epoch"], session["_policy_generation"], 0
        )
        publish_org_generation(org_b.id, org_generation(org_b.id) + 1)
        stamp.write(session)
        check(
            "a session built before the adoption is stamped -1",
            session[ORG_GENERATION_SESSION_KEY] == -1,
        )
        check("…so its next request rebuilds it", not await fresh(session, only_b))

        print("\n── The shared store returns exactly what moved ──")
        store = DatabaseSessionStore()
        first = await store.read_generation_changes(-1, ())
        check("a first read returns no organization rows", first.orgs == {})
        check("…and the counter it starts from", first.org_seq > 0)
        named = await store.read_generation_changes(
            -1, (f"{ORG_GENERATION_PREFIX}{org_a.id}",)
        )
        check(
            "an organization named outright is returned with its value",
            named.orgs == {org_a.id: org_generation(org_a.id)},
        )
        quiet = await store.read_generation_changes(first.org_seq, ())
        check("nothing moved, nothing returned", quiet.orgs == {})
        await service.set_org_active(owner, org_a, False)
        moved = await store.read_generation_changes(first.org_seq, ())
        check(
            "a change after the counter value is returned, and only it",
            moved.orgs == {org_a.id: org_generation(org_a.id)},
        )
        check("…with the counter advanced", moved.org_seq == first.org_seq + 1)
        check("…and the policy generation read beside it", moved.policy == platform)

        print("\n── A shared authority adopts another process's change ──")
        authority = SharedAuthEpochs(store=store, local_ttl_seconds=0.0)
        await authority.read(only_b.id)
        before_elsewhere = org_generation(org_b.id)
        # Another process's bump: the row moves in the database and nothing
        # is published to this one.
        elsewhere = await db.query_val(
            _BUMP_ORG_GENERATION_SQL,
            ORG_CHANGES,
            f"{ORG_GENERATION_PREFIX}{org_b.id}",
        )
        check(
            "this process has not heard of it yet",
            org_generation(org_b.id) == before_elsewhere,
        )
        await authority.read(only_b.id)
        check(
            "the next read of the window adopts it",
            org_generation(org_b.id) == elsewhere,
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
