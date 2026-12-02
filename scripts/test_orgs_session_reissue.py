# hyper-test: db_isolated
"""Handing the organization over does not hand over your own session.

What was wrong. ``transfer_ownership`` revokes the ``owner`` role from the
caller and bumps their auth epoch, because their own authorization changed.
``SessionAuth`` deletes any session whose stamped epoch differs from the live
one, so the caller's very next request arrived anonymous. Creating an
organization and accepting an invitation change the caller's own membership the
same way and their routes were fixed to re-issue the session in the same
response; the transfer route was not. The owner performed a normal
administrative action and was silently signed out.

The route test masked it exactly: it posted ``/_login`` again immediately after
each transfer, so the session that the transfer destroyed was never used.

Why it also mattered for what the session HELD. The re-issue path rebuilt from
``(id, username)`` alone, discarding every other key — an application's own
identity fields, a locale, a cart, a flash message — on create-organization,
accept-invitation, switch and now transfer. The rebuild is right; carrying
nothing forward is not.

What this proves, on the wire and without re-authenticating: after a transfer
the actor's next request is still authenticated, it now shows the roles they
have left (a second transfer is refused, because they are no longer the owner),
the response that performed the transfer carried a session cookie, and an
application key the session was built with is still there afterwards. The same
two properties are asserted across create-organization and switch.

Reverting the transfer route's re-issue makes the next request anonymous;
reverting the carry-forward loses the application key.
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.routes import orgs_router
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.tenancy import TenantMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)

# An application key the framework knows nothing about, set at login. It is
# what a product's own identity fields, a locale or a cart look like to the
# session layer, and a rebuild must carry it across.
APP_KEY = "storefront_locale"
APP_VALUE = "fr-CA"


def build_app(service: OrgService) -> HyperApp:
    """An organization-aware application: auth, tenancy, the router."""
    app = HyperApp(title="orgs-reissue-fixture", debug=False)
    auth = SessionAuth(secret="orgs-reissue-session-secret-0123456789")
    app.use(auth)
    app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id,
            service.db,
            id=user.id,
            username=user.username,
            **{APP_KEY: APP_VALUE},
        )
        response = Response.json({"user_id": user.id})
        auth.login(response, session, request)
        return response

    @app.get("/_whoami")
    async def whoami(request):
        """What the CURRENT session says, with no database read."""
        user = request.user
        if user is None or not user.is_authenticated:
            return Response.json({"authenticated": False}, status=401)
        return Response.json(
            {
                "authenticated": True,
                "user_id": user.id,
                "username": user.username,
                "active_org_id": user.org_id,
                "org_roles": sorted(user.org_roles),
                "app_key": request.session.get(APP_KEY),
            }
        )

    app.router.include("", orgs_router(service))
    return app


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        # create_org provisions a metering account for the new organization, so
        # the metering tables have to exist even though nothing here meters.
        await MeterEngine(db).ensure_tables()

        install_session_enrichment(POLICY)
        service = OrgService(db=db, policy=POLICY)
        app = build_app(service)

        owner = await make_user("reissue_owner")
        successor = await make_user("reissue_successor")

        org = await service.create_org(owner, "acme-inc", "Acme Inc")
        await service.add_member(owner, org, successor, roles=["admin"])

        client = TestClient(app)
        client.post("/_login", json={"username": owner.username})

        print("\n── the session the transfer is performed with ──")
        before = client.get("/_whoami")
        check(
            "the owner is signed in, inside the organization, holding owner",
            before.status == 200
            and before.json()["active_org_id"] == org.id
            and "owner" in before.json()["org_roles"],
            f"{before.status} {before.text()}",
        )
        check(
            "and the session carries the application's own key",
            before.json()["app_key"] == APP_VALUE,
            str(before.json().get("app_key")),
        )

        print("\n── the transfer ──")
        resp = client.post("/orgs/acme-inc/transfer", json={"user_id": successor.id})
        check(
            "ownership moves to the other member",
            resp.status == 200 and resp.json()["owner_user_id"] == successor.id,
            f"{resp.status} {resp.text()}",
        )
        check(
            "and the same response re-issues the actor's session",
            any(h.lower() == "set-cookie" for h in resp.headers),
            str(sorted(resp.headers)),
        )

        print("\n── the request after it, with no new login ──")
        after = client.get("/_whoami")
        check(
            "the actor is still authenticated",
            after.status == 200 and after.json()["authenticated"],
            f"{after.status} {after.text()}",
        )
        check(
            "as the same user, still inside the organization",
            after.status == 200
            and after.json()["user_id"] == owner.id
            and after.json()["active_org_id"] == org.id,
            after.text(),
        )
        check(
            "with the roles they have LEFT — no longer owner",
            after.status == 200 and "owner" not in after.json()["org_roles"],
            str(after.json().get("org_roles")),
        )
        check(
            "and the application's own key survived the rebuild",
            after.status == 200 and after.json()["app_key"] == APP_VALUE,
            str(after.json().get("app_key")),
        )

        print("\n── the new roles are enforced, not just reported ──")
        again = client.post("/orgs/acme-inc/transfer", json={"user_id": owner.id})
        check(
            "the former owner may not transfer the organization again",
            again.status == 403,
            f"{again.status} {again.text()}",
        )
        member_view = client.get("/orgs/acme-inc")
        check(
            "but they are still a member and may read it",
            member_view.status == 200,
            f"{member_view.status} {member_view.text()}",
        )

        print("\n── the other two rebuild paths keep the same promise ──")
        created = client.post(
            "/orgs/", json={"slug": "side-project", "name": "Side Project"}
        )
        check(
            "creating an organization succeeds",
            created.status == 201,
            f"{created.status} {created.text()}",
        )
        after_create = client.get("/_whoami")
        check(
            "the creator stays signed in with their application key",
            after_create.status == 200 and after_create.json()["app_key"] == APP_VALUE,
            f"{after_create.status} {after_create.text()}",
        )

        switched = client.post("/orgs/acme-inc/switch")
        check(
            "switching back succeeds",
            switched.status == 200 and switched.json()["active_org_id"] == org.id,
            f"{switched.status} {switched.text()}",
        )
        after_switch = client.get("/_whoami")
        check(
            "and the switch carried the application key too",
            after_switch.status == 200
            and after_switch.json()["app_key"] == APP_VALUE
            and after_switch.json()["active_org_id"] == org.id,
            f"{after_switch.status} {after_switch.text()}",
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
