"""A personal organization is the platform's, has one member, and exists once per user.

What was wrong. ``is_personal`` had no contract. ``POST /orgs/`` accepted
``"personal": true`` from any client (``OrgCreateRequest.personal``, passed
straight to ``create_org``), so the flag meant only "the caller said so"; a
personal organization accepted members, invitations and ownership transfers
like any other; and nothing stopped one user from having several — each a
"personal" workspace, none of them the one the product means.

What the fix is. The flag is set by the service only: the create request no
longer carries it (a body naming it is refused as an unknown field) and only
the personal-organization hook passes ``personal=True``. A personal
organization refuses ``add_member``, ``invite`` (and so ``invite_many`` and an
account invitation) and ``transfer_ownership`` with ``OrgPolicyError`` naming
why. A user has at most one: the service checks under the slug lock and the
database holds it with a partial unique index on ``owner_user_id WHERE
is_personal`` (``idx_org_personal_owner``), whose violation maps to the same
refusal.

What this proves: the hook creates a personal organization owned by the new
user; adding a member, inviting an address, a bulk invitation and transferring
it are each refused and change nothing; a second personal organization for the
same user is refused by the service and by the database; a team organization
still takes members; and over HTTP a create body naming ``personal`` is refused
by name (400).

Peak RSS from the run JSON: 158 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgPolicyError,
    OrgService,
    ensure_org_roles,
    install_personal_org_hook,
    uninstall_personal_org_hook,
)
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
    personal_org=True,
)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def refused(coro) -> str:
    try:
        await coro
    except OrgPolicyError as exc:
        return str(exc)
    return ""


async def test_contract(db: Database, service: OrgService) -> None:
    print("\n── The personal organization ──")
    install_personal_org_hook(service)
    try:
        alice = await make_user("alice")
    finally:
        uninstall_personal_org_hook()
    bob = await make_user("bob")
    personal = (
        await Organization.objects.using(db)
        .filter(owner_user_id=alice.id, is_personal=True)
        .first()
    )
    check(
        "the hook creates one personal organization owned by the new user",
        personal is not None,
    )
    members_before = (
        await Membership.objects.using(db).filter(org_id=personal.id).count()
    )

    reason = await refused(service.add_member(alice, personal, bob))
    check("adding a member is refused, saying why", "personal" in reason, reason)
    reason = await refused(service.invite(alice, personal, "carol@example.test"))
    check("inviting an address is refused", "personal" in reason, reason)
    results = await service.invite_many(alice, personal, ["dan@example.test"])
    check(
        "a bulk invitation reports the refusal for its address",
        len(results) == 1
        and results[0].invite is None
        and "personal" in results[0].error,
        results,
    )
    reason = await refused(service.transfer_ownership(alice, personal, bob))
    check("transferring it is refused", "personal" in reason, reason)
    check(
        "and nothing changed: one member, no invitation, the same owner",
        await Membership.objects.using(db).filter(org_id=personal.id).count()
        == members_before
        and await OrgInvite.objects.using(db).filter(org_id=personal.id).count() == 0
        and (
            await Organization.objects.using(db).filter(id=personal.id).first()
        ).owner_user_id
        == alice.id,
    )

    reason = await refused(
        service.create_org(alice, "alice-2", "Alice Again", personal=True)
    )
    check("a second personal organization is refused", "personal" in reason, reason)
    database_refused = False
    try:
        # A write around the service: the database holds the rule too.
        # authority-write: a write around the service is how the database's own refusal is proven
        await Organization.objects.using(db).create(
            slug="alice-3", name="Alice Three", owner_user_id=alice.id, is_personal=True
        )
    except IntegrityError:
        database_refused = True
    check("and the database refuses one written around it", database_refused)

    team = await service.create_org(alice, "alice-team", "Alice's Team")
    check(
        "a team organization still takes members",
        isinstance(await service.add_member(alice, team, bob), Membership),
    )


async def test_http(db: Database) -> None:
    print("\n── Over HTTP ──")
    app = HyperApp(title="org-personal", debug=False, database=DB_URL)
    auth = SessionAuth(secret="org-personal-session-secret-0123456789abcd")
    app.use(auth)
    install_organizations(
        app,
        policy=OrgPolicy(
            membership=MembershipMode.MULTI, signup=SignupMode.OPEN, require_org=False
        ),
        routes_prefix="/api",
    )

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        response = Response.json({"ok": True})
        auth.login(response, session, request)
        return response

    try:
        await make_user("h_user")
        client = TestClient(app)
        client.post("/_login", json={"username": "h_user"})
        response = client.post(
            "/api/orgs/", json={"slug": "mine", "name": "Mine", "personal": True}
        )
        check(
            "a create body naming personal is refused by name",
            response.status == 400 and "personal" in response.json().get("errors", {}),
            f"{response.status} {response.text()[:200]}",
        )
        check(
            "and no organization was created",
            await Organization.objects.using(db).filter(slug="mine").first() is None,
        )
    finally:
        uninstall_organizations(app)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY)
        await test_contract(db, service)
        await test_http(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
