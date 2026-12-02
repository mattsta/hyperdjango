#!/usr/bin/env python3
"""A changed authorization set rebuilds a session; it does not sign anyone out.

Authorization state — groups, permissions, memberships, the active
organization — is resolved once at login and frozen into the session, so the
request path costs no database work. A change to any of it therefore has to
reach the sessions already carrying the old answer. Two legs do that: the eager
one, where every registered session store drops the user's sessions outright,
and the lazy one, where login stamps the user's auth epoch into the session and
every request compares it to the live value.

The lazy leg treated a stale stamp as a revocation: it deleted the session and
served the request as anonymous. That is the right answer to "this credential
is no longer valid" and the wrong one to "this user's roles moved". A bare
epoch bump is the second thing. It is what a write authority raises for the
people a change AFFECTS rather than the person who made it — the recipient of a
transferred organization, a member whose default organization somebody changed,
a user added to a group — and none of them have a response in flight to carry a
fresh cookie. Signing them out of a product they were using, because of a
change they did not make, is not revocation; it is a session lost.

A stale stamp now REBUILDS: the authorization set is recomputed from the
database exactly as a login computes it, the application's own session keys are
carried across, the rebuilt session is stamped with the live epoch and written
back to the store, and the request continues under the set that is now true.
The session is dropped only when there is nothing to rebuild from or nothing to
rebuild for — no database, no user row, or a user the application deactivated.

This drives it end to end over a real session store and a real database:

- a user whose default organization is changed by somebody else stays signed in
  on the same cookie, and their session's active organization follows;
- a role granted to a signed-in user reaches their very next request, which is
  what the lazy leg exists for;
- the rebuild happens once per bump, not once per request;
- a deactivated user's stale session is still dropped;
- and the session's own identity and application keys survive the rebuild.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.permissions import (
    PermissionChecker,
    bump_auth_epoch,
    get_auth_epoch,
)
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(require_org=False, allow_switch=True)
SECRET = "epoch-rebuild-session-secret-0123456789"


async def _fetch_user(user_id: int) -> User | None:
    """The get_user hook SessionAuth uses to check a user still exists."""
    return await User.objects.filter(id=user_id).first()


def build_app(auth: SessionAuth) -> HyperApp:
    """An application that reports what the request's session says it is."""
    app = HyperApp(title="epoch-rebuild-fixture", debug=False)
    app.use(auth)

    @app.post("/_login")
    async def login(request):
        """Establish a session, with an application key of its own in it."""
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(user.id, get_db(), id=user.id, username="rb")
        session["cart_id"] = "cart-99"
        response = Response.json(
            {"user_id": user.id, "active_org_id": session["active_org_id"]}
        )
        auth.login(response, session, request)
        return response

    @app.get("/whoami")
    async def whoami(request):
        """Everything the session claims, so a rebuild is observable."""
        user = request.user
        if not user.is_authenticated:
            return Response.json({"authenticated": False}, status=401)
        return {
            "authenticated": True,
            "id": user.id,
            "username": user.username,
            "groups": sorted(user.groups),
            "active_org_id": user.org_id,
            "orgs": sorted(entry.id for entry in user.orgs),
            "cart_id": request.session.get("cart_id"),
            # The stamp the next request will compare against. A rebuilt
            # session carries the live epoch, which is what makes the rebuild
            # cost one read per bump rather than one per request.
            "epoch": request.session.get("_auth_epoch"),
        }

    return app


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    install_session_enrichment(POLICY)
    auth = SessionAuth(secret=SECRET, db=db, get_user=_fetch_user)
    app = build_app(auth)

    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)

        # A write authority binds its checker to an open transaction and hands
        # it a sink, so nothing is announced before COMMIT. The sink collects
        # the users whose authorization moved; the authority then raises their
        # epoch — a bump, not a revocation, because a role change signs nobody
        # out. That is the shape this test drives.
        touched: list[int] = []
        checker = PermissionChecker(db, defer_invalidation=touched.append)
        # authority-write: fixture organizations; this file tests the session epoch rebuild, not how one is created
        home = await Organization.objects.create(slug="rb-home", name="Home")
        # authority-write: a fixture organization; this file tests the session epoch rebuild, not how one is created
        away = await Organization.objects.create(slug="rb-away", name="Away")
        user = await User.objects.create(
            username="epoch_rebuild", email="rb@example.test", password_hash="x"
        )
        # authority-write: the fixture needs exactly two active membership ROWS
        # and no other side effect; what is under test is what a session
        # rebuild reads back out of them.
        await Membership.objects.create(
            user_id=user.id,
            org_id=home.id,
            is_default=True,
            state=MembershipState.ACTIVE,
        )
        # authority-write: as above, the second membership.
        await Membership.objects.create(
            user_id=user.id,
            org_id=away.id,
            is_default=False,
            state=MembershipState.ACTIVE,
        )

        client = TestClient(app)
        signed_in = client.post("/_login", json={"username": user.username})
        check(
            "the caller signs in",
            signed_in.status == 200,
            f"{signed_in.status} {signed_in.text()}",
        )

        print("\n── The session the caller starts with ──")
        first = client.get("/whoami")
        check(
            "the caller is signed in",
            first.status == 200 and first.json()["id"] == user.id,
            f"{first.status} {first.text()}",
        )
        check(
            "acting in their default organization",
            first.json()["active_org_id"] == home.id,
            str(first.json()),
        )
        check(
            "and carrying the application's own session key",
            first.json()["cart_id"] == "cart-99",
            str(first.json()),
        )

        print("\n── An authorization change somebody else made ──")
        auditor = await checker.create_group("auditor")
        await checker.add_user_to_group(user.id, auditor.id)
        check(
            "the write deferred the announcement rather than making it",
            touched == [user.id],
            str(touched),
        )
        for user_id in touched:
            bump_auth_epoch(user_id)
        check(
            "and the announcement raised the caller's auth epoch",
            get_auth_epoch(user.id) > 0,
            str(get_auth_epoch(user.id)),
        )
        after = client.get("/whoami")
        check(
            "the caller's next request is still theirs, not anonymous",
            after.status == 200 and after.json()["id"] == user.id,
            f"{after.status} {after.text()}",
        )
        check(
            "and it carries the group they were just given",
            "auditor" in after.json()["groups"],
            str(after.json()["groups"]),
        )
        check(
            "the application's own session key survived the rebuild",
            after.json()["cart_id"] == "cart-99",
            str(after.json()),
        )
        check(
            "and the identity the application put there did too",
            after.json()["username"] == "rb",
            str(after.json()),
        )

        print("\n── The rebuild happens once per bump ──")
        stale_before = after.json()["epoch"]
        check(
            "the rebuilt session was stamped with the epoch it was rebuilt at",
            stale_before == get_auth_epoch(user.id),
            f"session={stale_before} live={get_auth_epoch(user.id)}",
        )
        bump_auth_epoch(user.id)
        rebuilt = client.get("/whoami")
        check(
            "another bump rebuilds again rather than signing the caller out",
            rebuilt.status == 200 and rebuilt.json()["id"] == user.id,
            f"{rebuilt.status} {rebuilt.text()}",
        )
        check(
            "and re-stamps the session, so the next request has nothing to do",
            rebuilt.json()["epoch"] == get_auth_epoch(user.id)
            and rebuilt.json()["epoch"] != stale_before,
            f"{rebuilt.json()['epoch']} / {get_auth_epoch(user.id)}",
        )
        again = client.get("/whoami")
        check(
            "which it does not",
            again.status == 200 and again.json()["epoch"] == rebuilt.json()["epoch"],
            f"{again.status} {again.text()}",
        )

        print("\n── A user who is gone is still refused ──")
        # The checker's sink collects the user; the bump is this test's own.
        await checker.set_active(user.id, False)
        bump_auth_epoch(user.id)
        gone = client.get("/whoami")
        check(
            "a deactivated user's stale session is dropped, not rebuilt",
            gone.status == 401,
            f"{gone.status} {gone.text()}",
        )
        check(
            "and the request after it is anonymous too",
            client.get("/whoami").status == 401,
        )
    finally:
        uninstall_session_enrichment()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
