"""Registering straight into an organization: one transaction, one password hash, no re-verification.

# hyper-test: db_isolated

Run: uv run hyper-test register_joins_organization

What was wrong
--------------
A portal that admits a customer at registration (hyperticket's customer
register form) called ``register(sign_in=False, on_created=<profile>)``, then
``orgs.add_member(...)``, then ``sign_in(...)`` to get a session scoped to the
organization. ``add_member`` opened a transaction of its own on the service's
database, after the account's had committed; a refusal there (seats, policy,
permission) left an account that was meant to be a member and was not, and a
retry of the form met "Email already registered". And ``sign_in`` verified the
password the account had been created from a moment before — a second argon2
operation per registration, spent to learn nothing.

What the fix is
---------------
``OrgService.add_member(..., within=tx)`` runs the add inside the caller's
open transaction as a savepoint: it sees the account the transaction created,
and its refusal rolls that account back. ``register(..., session=builder)``
signs the new account in with the session the builder makes (an organization,
a role) after the commit, without verifying the password again.

What this proves
----------------
Registering with ``on_created`` joining through ``within=tx`` and a session
builder: the account exists and is an active member of the organization, the
builder saw the membership, the session is issued for the account, and across
the whole registration the password was hashed exactly once and verified zero
times. A join the organization refuses (an actor without the permission) makes
``register`` raise that refusal and leaves no account and no membership behind.
A builder that returns no session for the account it was handed raises.

Measured peak RSS: under 170 MB (the orgs and auth models imported).
"""

import asyncio
from unittest import mock

from hyperdjango.auth import permissions as permissions_module
from hyperdjango.auth import user as user_module
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.signin import SignInOutcome, register
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "register-joins-org-secret-5c81d2e7"
PASSWORD = "amber-lighthouse-quiver-62"
POLICY = OrgPolicy(
    membership=MembershipMode.MULTI, signup=SignupMode.OPEN, direct_add=True
)


def _request(ip: str) -> Request:
    return Request(
        method="POST", path="/register", headers={}, scope={"client": (ip, 1)}
    )


async def _raised(coro) -> BaseException | None:
    try:
        await coro
    except Exception as exc:  # noqa: BLE001 - the exception is the result
        return exc
    return None


async def test_one_transaction_one_hash(db: Database, service: OrgService) -> None:
    print("\n=== registering into an organization ===")
    owner = await permissions_module.PermissionChecker(db).create_user(
        "rj-owner", PASSWORD, email="owner@rj.test"
    )
    org = await service.create_org(owner, "rj-desk", "Desk")
    auth = SessionAuth(secret=SECRET)
    saw_membership: list[bool] = []

    async def join(user: User, tx) -> None:
        await service.add_member(owner, org, user, roles=("member",), within=tx)

    async def into_desk(user: User, session_db) -> dict[str, object] | None:
        joined = await (
            Membership.objects.using(session_db)
            .filter(user_id=user.id, org_id=org.id, state=MembershipState.ACTIVE)
            .exists()
        )
        saw_membership.append(joined)
        if not joined:
            return None
        return await build_session_data(user.id, session_db, username=user.username)

    hashes: list[str] = []
    verifies: list[str] = []
    real_hash = user_module.hash_chosen_password
    real_verify_perm = permissions_module.verify_password
    real_verify_user = user_module.verify_password

    def counting_hash(raw: str, user: User) -> str:
        hashes.append("hash")
        return real_hash(raw, user)

    def counting_verify_perm(raw: str, stored: str) -> bool:
        verifies.append("verify_credentials")
        return real_verify_perm(raw, stored)

    def counting_verify_user(raw: str, stored: str) -> bool:
        verifies.append("check_password")
        return real_verify_user(raw, stored)

    with (
        mock.patch.object(user_module, "hash_chosen_password", counting_hash),
        mock.patch.object(permissions_module, "verify_password", counting_verify_perm),
        mock.patch.object(user_module, "verify_password", counting_verify_user),
    ):
        result = await register(
            _request("10.9.0.1"),
            "rj-cust",
            PASSWORD,
            auth=auth,
            email="cust@rj.test",
            on_created=join,
            session=into_desk,
            db=db,
        )
    check("the registration is OK", result.outcome is SignInOutcome.OK)
    check(
        "the password was hashed exactly once and verified zero times",
        hashes == ["hash"] and verifies == [],
        f"hashes={hashes} verifies={verifies}",
    )
    user = await User.objects.using(db).filter(username="rj-cust").first()
    member = (
        None
        if user is None
        else await Membership.objects.using(db)
        .filter(user_id=user.id, org_id=org.id)
        .first()
    )
    check(
        "the account is an active member of the organization",
        member is not None and member.state is MembershipState.ACTIVE,
        f"{member}",
    )
    check(
        "the session builder ran after the commit and saw the membership",
        saw_membership == [True],
        f"{saw_membership}",
    )
    check(
        "a session was issued for the new account",
        result.session is not None and user is not None and result.user.id == user.id,
        f"{result}",
    )


async def test_a_refused_join_leaves_no_account(
    db: Database, service: OrgService
) -> None:
    print("\n=== a join the organization refuses ===")
    owner = await User.objects.using(db).filter(username="rj-owner").first()
    assert owner is not None
    org = await service.create_org(owner, "rj-closed", "Closed")
    stranger = await permissions_module.PermissionChecker(db).create_user(
        "rj-stranger", PASSWORD, email="stranger@rj.test"
    )
    auth = SessionAuth(secret=SECRET)

    async def join_as_stranger(user: User, tx) -> None:
        await service.add_member(stranger, org, user, roles=("member",), within=tx)

    raised = await _raised(
        register(
            _request("10.9.0.2"),
            "rj-orphan",
            PASSWORD,
            auth=auth,
            email="orphan@rj.test",
            on_created=join_as_stranger,
            db=db,
        )
    )
    check(
        "register raises the organization's refusal",
        isinstance(raised, OrgAuthorizationError),
        repr(raised),
    )
    left = await User.objects.using(db).filter(username="rj-orphan").exists()
    check("and no account was left behind", left is False, f"exists={left}")
    joined = await Membership.objects.using(db).filter(org_id=org.id).count()
    check(
        "nor any membership but the owner's",
        joined == 1,
        f"{joined} membership(s)",
    )

    async def no_session(_user: User, _db) -> dict[str, object] | None:
        return None

    raised = await _raised(
        register(
            _request("10.9.0.3"),
            "rj-unsessioned",
            PASSWORD,
            auth=auth,
            session=no_session,
            db=db,
        )
    )
    check(
        "a builder that makes no session for the new account raises",
        isinstance(raised, ValueError) and "built no session" in str(raised),
        repr(raised),
    )


async def _main() -> bool:
    db = Database(DB_URL, max_size=6)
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
        await test_one_transaction_one_hash(db, service)
        await test_a_refused_join_leaves_no_account(db, service)
    finally:
        await db.disconnect()
        set_db(None)
    return finish()


def main() -> bool:
    return asyncio.run(_main())


if __name__ == "__main__":
    run_main(main)
