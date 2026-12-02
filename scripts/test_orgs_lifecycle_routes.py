# hyper-test: db_isolated
"""The lifecycle routes: leaving, the invitation verbs, settings, and the seat.

The JSON API could create an organization, add members and invite people, and
then stopped. A member could not leave — removal needs ``membership.remove``,
which an ordinary member does not hold. An invitation, once sent, could not be
listed, withdrawn or resent, so an address typed wrong stayed a live bearer
credential until it expired. ``Organization.settings`` had no route at all, so
the only way to write the column the guide advertises was to reach past the
write authority into the framework's table. And the seat limit was enforced
only inside the service, which means a full organization answered a 402 out of
a handler rather than a counted, logged denial on the guard path — the
``Require.seat_available()`` requirement the layer ships had no production site
in the framework's own routes.

What this proves, in process, against a real database:

- ``POST /orgs/{slug}/leave`` ends the caller's own membership and hands back a
  session that no longer carries the organization — so the very next request
  from that client is signed in and outside;
- it refuses the last owner with the status a client can act on, and refuses an
  organization the caller is not scoped to;
- ``GET /orgs/{slug}/invites`` lists live invitations and never a token or a
  hash, ``DELETE`` withdraws one (and the withdrawn token is then refused by
  the accept route), and ``POST .../resend`` returns a working token while the
  previous one stops working;
- ``PATCH /orgs/{slug}/settings`` merges keys, removes one sent as null, and
  refuses a body that is not an object with per-field errors;
- ``POST /orgs/{slug}/members`` on a full plan is refused on the GUARD path,
  before the handler, and succeeds once a seat is free.

Reverting any of the routes fails its own checks; reverting the seat
requirement leaves the refusal as a 402 from inside the service rather than a
guard denial, which the seat check here distinguishes.

Run: uv run hyper-test orgs_lifecycle_routes
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.routes import orgs_router
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey, TokenEngine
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

ENGINE = TokenEngine(
    keys=[SigningKey(secret="orgs-lifecycle-routes-secret-0123456789", version=1)]
)


def build_app(service: OrgService) -> HyperApp:
    """The application under test: auth, org tenancy, and the router."""
    app = HyperApp(title="orgs-lifecycle-routes-fixture", debug=False)
    auth = SessionAuth(secret="orgs-lifecycle-routes-session-0123456789")
    app.use(auth)
    app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))

    @app.post("/_login")
    async def login(request):
        """Establish a session for the named user."""
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, service.db, id=user.id, username=user.username
        )
        response = Response.json({"orgs": len(session["orgs"])})
        auth.login(response, session, request)
        return response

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
    engine = MeterEngine(db)
    install_session_enrichment(POLICY)
    register_org_requirements()

    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        invalidate_plan_cache()

        registry = PlanRegistry()
        registry.register(
            Plan(name="duo", seats=2, entitlements=frozenset()), default=True
        )
        registry.register(Plan(name="team", seats=10, entitlements=frozenset()))
        service = OrgService(
            db, POLICY, registry=registry, engine=engine, invite_engine=ENGINE
        )
        app = build_app(service)

        owner = await make_user("lifecycle-owner")
        leaver = await make_user("lifecycle-leaver")
        third = await make_user("lifecycle-third")
        outsider = await make_user("lifecycle-outsider")

        org = await service.create_org(owner, "lifecycle-org", "Lifecycle Org")
        await service.set_plan(owner, org, "team")
        await service.add_member(owner, org, leaver, roles=("member",))

        owner_client = TestClient(app)
        owner_client.post("/_login", json={"username": owner.username})
        leaver_client = TestClient(app)
        leaver_client.post("/_login", json={"username": leaver.username})

        print("\n── settings ──")
        resp = owner_client.patch(
            "/orgs/lifecycle-org/settings",
            json={"settings": {"locale": "fr", "retention": 30}},
        )
        check(
            "PATCH settings merges and returns the whole map",
            resp.status == 200
            and resp.json()["settings"] == {"locale": "fr", "retention": 30},
            f"{resp.status} {resp.text()}",
        )
        resp = owner_client.patch(
            "/orgs/lifecycle-org/settings",
            json={"settings": {"locale": None, "theme": "dark"}},
        )
        check(
            "a null value removes a key and the rest merges",
            resp.status == 200
            and resp.json()["settings"] == {"retention": 30, "theme": "dark"},
            f"{resp.status} {resp.text()}",
        )
        resp = owner_client.patch(
            "/orgs/lifecycle-org/settings", json={"settings": ["not", "an", "object"]}
        )
        check(
            "a settings patch that is not an object is a per-field 400",
            resp.status == 400 and "settings" in resp.json().get("errors", {}),
            f"{resp.status} {resp.text()}",
        )
        resp = leaver_client.patch(
            "/orgs/lifecycle-org/settings", json={"settings": {"locale": "es"}}
        )
        check(
            "a plain member may not write settings",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )

        print("\n── invitations ──")
        resp = owner_client.post(
            "/orgs/lifecycle-org/invites", json={"email": third.email}
        )
        check(
            "POST invites returns the token once",
            resp.status == 201 and resp.json()["token"],
            f"{resp.status} {resp.text()}",
        )
        invite_id = resp.json()["id"]
        first_token = resp.json()["token"]

        resp = owner_client.get("/orgs/lifecycle-org/invites")
        body = resp.json()
        check(
            "GET invites lists the live one",
            resp.status == 200
            and [i["id"] for i in body["results"]] == [invite_id]
            and body["results"][0]["state"] == "pending",
            f"{resp.status} {resp.text()}",
        )
        check(
            "and renders neither the token nor its hash",
            "token" not in body["results"][0]
            and "token_hash" not in body["results"][0]
            and "token_hash" not in resp.text(),
            str(sorted(body["results"][0])),
        )

        resp = owner_client.post(
            f"/orgs/lifecycle-org/invites/{invite_id}/resend", json={}
        )
        check(
            "POST resend returns a different token for the same address",
            resp.status == 200
            and resp.json()["token"] != first_token
            and resp.json()["email"] == third.email,
            f"{resp.status} {resp.text()}",
        )
        second_token = resp.json()["token"]

        third_client = TestClient(app)
        third_client.post("/_login", json={"username": third.username})
        resp = third_client.post("/invites/accept", json={"token": first_token})
        check(
            "the token the resend replaced no longer works",
            resp.status == 400,
            f"{resp.status} {resp.text()}",
        )

        resp = owner_client.delete(f"/orgs/lifecycle-org/invites/{invite_id}")
        check("DELETE withdraws the invitation", resp.status == 204, str(resp.status))
        resp = third_client.post("/invites/accept", json={"token": second_token})
        check(
            "and the live token it had issued is refused as gone",
            resp.status == 410,
            f"{resp.status} {resp.text()}",
        )

        resp = owner_client.get("/orgs/lifecycle-org/invites")
        check(
            "the withdrawn invitation drops out of the live listing",
            resp.status == 200 and resp.json()["results"] == [],
            f"{resp.status} {resp.text()}",
        )
        resp = owner_client.get("/orgs/lifecycle-org/invites?include_finished=1")
        check(
            "include_finished shows it, as revoked",
            resp.status == 200
            and [i["state"] for i in resp.json()["results"]] == ["revoked"],
            f"{resp.status} {resp.text()}",
        )

        resp = leaver_client.delete(f"/orgs/lifecycle-org/invites/{invite_id}")
        check(
            "a plain member may not withdraw an invitation",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )

        print("\n── the seat limit on the guard path ──")
        small = await service.create_org(third, "lifecycle-small", "Small Org")
        small_client = TestClient(app)
        small_client.post("/_login", json={"username": third.username})
        small_client.post("/orgs/lifecycle-small/switch", json={})
        first_extra = await make_user("lifecycle-extra-one")
        second_extra = await make_user("lifecycle-extra-two")

        resp = small_client.post(
            "/orgs/lifecycle-small/members", json={"user_id": first_extra.id}
        )
        check(
            "the second seat of a two-seat plan is admitted",
            resp.status == 201,
            f"{resp.status} {resp.text()}",
        )
        resp = small_client.post(
            "/orgs/lifecycle-small/members", json={"user_id": second_extra.id}
        )
        check(
            "the third is refused as a guard denial, not a service conflict",
            resp.status == 403 and "seat" in resp.text().lower(),
            f"{resp.status} {resp.text()}",
        )
        row = (
            await Membership.objects.using(db)
            .filter(user_id=second_extra.id, org_id=small.id)
            .first()
        )
        check("and no membership was written", row is None, str(row))

        await service.set_plan(third, small, "team")
        invalidate_plan_cache()
        resp = small_client.post(
            "/orgs/lifecycle-small/members", json={"user_id": second_extra.id}
        )
        check(
            "a plan with room admits them",
            resp.status == 201,
            f"{resp.status} {resp.text()}",
        )

        print("\n── leaving ──")
        resp = leaver_client.get("/orgs/")
        check(
            "the leaver's session carries the organization to begin with",
            resp.status == 200
            and "lifecycle-org" in [o["slug"] for o in resp.json()["orgs"]],
            f"{resp.status} {resp.text()}",
        )
        resp = leaver_client.post("/orgs/lifecycle-org/leave", json={})
        check(
            "POST leave names the organization left and what is left over",
            resp.status == 200
            and resp.json()["left_slug"] == "lifecycle-org"
            and resp.json()["orgs"] == [],
            f"{resp.status} {resp.text()}",
        )

        row = (
            await Membership.objects.using(db)
            .filter(user_id=leaver.id, org_id=org.id)
            .first()
        )
        check("the membership is gone", row is None, str(row))

        resp = leaver_client.get("/orgs/")
        check(
            "and the re-issued session no longer carries it",
            resp.status == 200
            and "lifecycle-org" not in [o["slug"] for o in resp.json()["orgs"]],
            f"{resp.status} {resp.text()}",
        )

        resp = owner_client.post("/orgs/lifecycle-org/leave", json={})
        check(
            "the last owner is refused, with the conflict status",
            resp.status == 409 and "owner" in resp.text().lower(),
            f"{resp.status} {resp.text()}",
        )
        row = (
            await Membership.objects.using(db)
            .filter(user_id=owner.id, org_id=org.id)
            .first()
        )
        check("and keeps their membership", row is not None, str(row))

        outsider_client = TestClient(app)
        outsider_client.post("/_login", json={"username": outsider.username})
        resp = outsider_client.post("/orgs/lifecycle-org/leave", json={})
        check(
            "somebody who is not a member cannot leave it",
            resp.status in (403, 404),
            f"{resp.status} {resp.text()}",
        )

        record = await Organization.objects.using(db).filter(id=org.id).first()
        check(
            "and the organization's settings came through all of it unchanged",
            record.settings == {"retention": 30, "theme": "dark"},
            str(record.settings),
        )
    finally:
        uninstall_session_enrichment()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
