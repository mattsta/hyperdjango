# hyper-test: db_isolated
"""The organization JSON API, in process, against a real database.

Boots an application wired the way an organization-aware product is —
``SessionAuth`` → ``TenantMiddleware(make_org_resolver(policy))`` → the mounted
``orgs_router`` — and drives every route through ``TestClient``:

- each route's happy path, and its denial for a caller who may not use it,
- the slug/tenant rule: a slug naming another organization the caller belongs
  to but did not claim is a 403, and one they do not belong to is a 404 —
  neither silently re-scopes the request,
- switching re-issues a session whose active organization actually changed,
- a raw API key is returned exactly once and never appears in a listing,
- service refusals surface as their registered statuses (403/409).

Run: uv run hyper-test orgs_routes
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.metering import deactivate_member_account, member_account
from hyperdjango.orgs.models import (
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
from hyperdjango.orgs.signals import api_key_created
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_routes_test_keys"
METER = "orgs_routes_requests"

# require_org=False so a user with no membership yet can still reach
# POST /orgs/ to create their first one.
POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
    # This file exercises the routes' shapes around an existing member; the
    # consent flow (202 + account invitation) is exercised in e2e_org_saas.
    direct_add=True,
)


class RoutesKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-routes-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_routes_"

    id: int = Field(primary_key=True, auto=True)


def build_app(service: OrgService, engine: MeterEngine) -> tuple[HyperApp, SessionAuth]:
    """The application under test: auth, org tenancy, and the router."""
    # debug=False: the framework's debug traceback page bypasses the registered
    # exception statuses, so a 409/403 would arrive as a 500 HTML page. The
    # production path is what these checks are about.
    app = HyperApp(title="orgs-routes-fixture", debug=False)
    auth = SessionAuth(secret="orgs-routes-session-secret-0123456789")
    app.use(auth)

    from hyperdjango.tenancy import TenantMiddleware

    app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))

    @app.post("/_login")
    async def login(request):
        """Establish a session for the named user."""
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, service.db, id=user.id, username=user.username
        )
        response = Response.json(
            {"user_id": user.id, "active_org_id": session["active_org_id"]}
        )
        auth.login(response, session, request)
        return response

    app.router.include("", orgs_router(service, api_key_model=RoutesKey, engine=engine))
    return app, auth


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
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(RoutesKey, db=db)
        await ensure_org_roles(db)
        await engine.define_meter(
            METER, [DimensionSpec("requests", "counter", "req", "sum")]
        )
        invalidate_plan_cache()

        registry = PlanRegistry()
        registry.register(Plan(name="team", seats=10, entitlements=frozenset()))
        registry.register(Plan(name="solo", seats=1, entitlements=frozenset()))
        service = OrgService(
            db, POLICY, registry=registry, engine=engine, api_key_model=RoutesKey
        )
        app, _auth = build_app(service, engine)

        owner = await make_user("routes-owner")
        invitee = await make_user("routes-invitee")
        outsider = await make_user("routes-outsider")

        print("\n── unauthenticated ──")
        anon = TestClient(app)
        for method, path in (
            ("GET", "/orgs/"),
            ("POST", "/orgs/"),
            ("GET", "/orgs/acme"),
            ("POST", "/orgs/acme/switch"),
            ("GET", "/orgs/acme/members"),
            ("POST", "/orgs/acme/members"),
            ("DELETE", "/orgs/acme/members/1"),
            ("PATCH", "/orgs/acme/members/1/roles"),
            ("POST", "/orgs/acme/invites"),
            ("POST", "/invites/accept"),
            ("POST", "/orgs/acme/transfer"),
            ("GET", "/orgs/acme/keys"),
            ("POST", "/orgs/acme/keys"),
            ("DELETE", "/orgs/acme/keys/1"),
            ("GET", "/orgs/acme/usage"),
            ("GET", "/orgs/acme/plan"),
            ("PUT", "/orgs/acme/plan"),
        ):
            resp = anon.request(method, path, json={})
            check(
                f"{method} {path} denies an unauthenticated caller",
                resp.status in (401, 403),
                f"{resp.status} {resp.text()}",
            )

        print("\n── create and list ──")
        client = TestClient(app)
        client.post("/_login", json={"username": owner.username})

        resp = client.post("/orgs/", json={"slug": "Acme Inc!", "name": "Acme Inc"})
        check(
            "POST /orgs/ creates an organization",
            resp.status == 201 and resp.json()["slug"] == "acme-inc",
            f"{resp.status} {resp.text()}",
        )
        acme_id = resp.json()["id"]

        resp = client.post("/orgs/", json={"slug": "globex", "name": "Globex"})
        globex_id = resp.json()["id"]
        check("a second organization is allowed under MULTI", resp.status == 201)

        # Re-login so the session materializes both memberships.
        login = client.post("/_login", json={"username": owner.username})
        active_id = login.json()["active_org_id"]
        check(
            "the first organization is the session's default",
            active_id == acme_id,
            f"{active_id} != {acme_id}",
        )

        resp = client.get("/orgs/")
        body = resp.json()
        check(
            "GET /orgs/ lists both memberships from the session",
            resp.status == 200
            and sorted(e["id"] for e in body["orgs"]) == sorted([acme_id, globex_id]),
            resp.text(),
        )
        check(
            "GET /orgs/ reports the active organization",
            body["active_org_id"] == acme_id,
            resp.text(),
        )

        resp = client.get("/orgs/acme-inc")
        check(
            "GET /orgs/{slug} returns the active organization",
            resp.status == 200 and resp.json()["id"] == acme_id,
            f"{resp.status} {resp.text()}",
        )

        print("\n── the slug/tenant rule ──")
        resp = client.get("/orgs/globex")
        check(
            "a slug the caller belongs to but did not claim is 403",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/orgs/nonexistent")
        check(
            "an unknown slug is 404",
            resp.status == 404,
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/orgs/globex", headers={"x-org-id": "globex"})
        check(
            "claiming the organization explicitly makes the same slug work",
            resp.status == 200 and resp.json()["id"] == globex_id,
            f"{resp.status} {resp.text()}",
        )

        stranger = TestClient(app)
        stranger.post("/_login", json={"username": outsider.username})
        resp = stranger.get("/orgs/acme-inc")
        check(
            "a caller with no organization at all is denied by the guard",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )
        stranger.post("/orgs/", json={"slug": "initech", "name": "Initech"})
        stranger.post("/_login", json={"username": outsider.username})
        resp = stranger.get("/orgs/acme-inc")
        check(
            "a non-member gets 404, not 403 — existence is not disclosed",
            resp.status == 404,
            f"{resp.status} {resp.text()}",
        )

        print("\n── switch ──")
        resp = client.post("/orgs/globex/switch")
        check(
            "POST switch re-issues a session with the new active organization",
            resp.status == 200 and resp.json()["active_org_id"] == globex_id,
            f"{resp.status} {resp.text()}",
        )
        resp = client.get("/orgs/")
        check(
            "the re-issued session cookie carries the switched organization",
            resp.json()["active_org_id"] == globex_id,
            resp.text(),
        )
        resp = client.get("/orgs/globex")
        check(
            "the switched-into slug now passes the slug/tenant rule",
            resp.status == 200,
            f"{resp.status} {resp.text()}",
        )
        resp = client.post("/orgs/nonexistent/switch")
        check("switching into an unknown organization is 404", resp.status == 404)

        # Back to acme for the remaining checks.
        client.post("/orgs/acme-inc/switch")

        print("\n── members ──")
        resp = client.get("/orgs/acme-inc/members")
        body = resp.json()
        check(
            "GET members lists the owner with the owner role",
            resp.status == 200
            and len(body["results"]) == 1
            and body["results"][0]["roles"] == ["owner"],
            resp.text(),
        )
        check(
            "GET members answers with the roster page envelope",
            set(body) == {"org_id", "results", "next_cursor"},
            str(sorted(body)),
        )

        resp = client.post(
            "/orgs/acme-inc/members", json={"user_id": invitee.id, "roles": ["member"]}
        )
        check(
            "POST members adds a member",
            resp.status == 201 and resp.json()["roles"] == ["member"],
            f"{resp.status} {resp.text()}",
        )

        resp = client.patch(
            f"/orgs/acme-inc/members/{invitee.id}/roles", json={"roles": ["admin"]}
        )
        check(
            "PATCH roles replaces the member's roles",
            resp.status == 200 and resp.json()["roles"] == ["admin"],
            f"{resp.status} {resp.text()}",
        )

        member_client = TestClient(app)
        member_client.post("/_login", json={"username": invitee.username})
        resp = member_client.post(
            "/orgs/acme-inc/members", json={"user_id": outsider.id}
        )
        check(
            "an admin member may add members",
            resp.status == 201,
            f"{resp.status} {resp.text()}",
        )
        resp = member_client.post(
            "/orgs/acme-inc/transfer", json={"user_id": invitee.id}
        )
        check(
            "a non-owner may not transfer ownership",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )

        resp = client.delete(f"/orgs/acme-inc/members/{outsider.id}")
        check("DELETE member removes them", resp.status == 204, str(resp.status))

        resp = client.delete(f"/orgs/acme-inc/members/{owner.id}")
        check(
            "removing the last owner is refused as a conflict",
            resp.status == 409,
            f"{resp.status} {resp.text()}",
        )

        print("\n── invitations ──")
        resp = client.post(
            "/orgs/acme-inc/invites",
            json={"email": outsider.email, "roles": ["member"]},
        )
        check(
            "POST invites returns the raw token exactly once",
            resp.status == 201 and resp.json()["token"],
            f"{resp.status} {resp.text()}",
        )
        token = resp.json()["token"]

        # Removing the outsider from acme-inc above raised their auth epoch, so
        # the session this client holds re-materializes without the membership
        # it lost — and accepts the invitation on the session it already had,
        # rather than needing to sign in again.
        resp = stranger.post("/invites/accept", json={"token": token})
        check(
            "the invitee accepts and becomes a member",
            resp.status == 201 and resp.json()["roles"] == ["member"],
            f"{resp.status} {resp.text()}",
        )
        resp = stranger.post("/invites/accept", json={"token": token})
        check(
            "a used invitation is refused",
            resp.status == 410,
            f"{resp.status} {resp.text()}",
        )

        print("\n── ownership ──")
        resp = client.post("/orgs/acme-inc/transfer", json={"user_id": invitee.id})
        check(
            "the owner transfers ownership to an active member",
            resp.status == 200 and resp.json()["owner_user_id"] == invitee.id,
            f"{resp.status} {resp.text()}",
        )
        # The transfer re-issues the session of the caller whose OWN roles it
        # changed, so the outgoing owner is still signed in on the same client.
        # Asserted, not papered over with a re-login: a re-login here is what
        # hid the missing re-issue for as long as it was missing.
        resp = client.get("/orgs/acme-inc")
        check(
            "the outgoing owner keeps the session the transfer re-issued",
            resp.status == 200,
            f"{resp.status} {resp.text()}",
        )

        # The RECIPIENT is a third party to that request: nothing of theirs was
        # in flight to carry a fresh cookie, and they were signed in long
        # before it. The transfer raises their auth epoch, so the session they
        # already hold re-materializes on its next request and carries on —
        # same client, same cookie, now holding the role the transfer gave
        # them. No re-login here, deliberately: a re-login is exactly what
        # would hide it if the recipient were being signed out of a product
        # they were using because of a change somebody else made.
        resp = member_client.get("/orgs/acme-inc")
        check(
            "the recipient is still signed in on the session they already had",
            resp.status == 200,
            f"{resp.status} {resp.text()}",
        )
        resp = member_client.post("/orgs/acme-inc/transfer", json={"user_id": owner.id})
        check(
            "and that session carries the ownership it was just given",
            resp.status == 200 and resp.json()["owner_user_id"] == owner.id,
            f"{resp.status} {resp.text()}",
        )
        # And the same for the owner, who is the third party to the transfer
        # back: their old session re-materializes with the ownership returned
        # to them, which the API-key checks below exercise.
        resp = client.get("/orgs/acme-inc")
        check(
            "the previous owner's session re-materialized with ownership back",
            resp.status == 200,
            f"{resp.status} {resp.text()}",
        )

        print("\n── API keys ──")
        minted: list[tuple[object, dict[str, object]]] = []

        async def record_key(sender, **kwargs) -> None:
            minted.append((sender, kwargs))

        api_key_created.connect(record_key)
        resp = client.post("/orgs/acme-inc/keys", json={"name": "ci", "scopes": "read"})
        check(
            "POST keys returns the raw key once",
            resp.status == 201 and resp.json()["key"].startswith("sk_routes_"),
            f"{resp.status} {resp.text()}",
        )
        check(
            "the route mints through the service, so api_key_created fires",
            len(minted) == 1
            and minted[0][0] == acme_id
            and minted[0][1]["name"] == "ci"
            and minted[0][1]["actor_user_id"] == owner.id,
            str(minted),
        )
        api_key_created.disconnect(record_key)
        created = resp.json()
        check("the created key never carries its hash", "key_hash" not in created)

        resp = client.get("/orgs/acme-inc/keys")
        listed = resp.json()["results"]
        check(
            "GET keys lists the key without the raw secret or the hash",
            resp.status == 200
            and len(listed) == 1
            and "key" not in listed[0]
            and "key_hash" not in listed[0]
            and listed[0]["key_prefix"],
            resp.text(),
        )

        resp = client.delete(f"/orgs/acme-inc/keys/{created['id']}")
        check("DELETE key revokes it", resp.status == 204, str(resp.status))
        resp = client.delete(f"/orgs/acme-inc/keys/{created['id']}")
        check("revoking an already revoked key is 404", resp.status == 404)

        print("\n── usage ──")
        await engine.record(METER, member_account(owner.id, acme_id), {"requests": 4})
        await engine.record(METER, member_account(invitee.id, acme_id), {"requests": 6})
        resp = client.get(
            "/orgs/acme-inc/usage?meter=" + METER + "&dimension=requests&period=monthly"
        )
        body = resp.json()
        check(
            "GET usage rolls member events up to the organization",
            resp.status == 200 and body["total"]["sum"] == 10.0,
            f"{resp.status} {resp.text()}",
        )
        check(
            "GET usage breaks usage down per member",
            body["members"][str(owner.id)]["sum"] == 4.0
            and body["members"][str(invitee.id)]["sum"] == 6.0,
            resp.text(),
        )
        await deactivate_member_account(invitee.id, acme_id, db=db)
        resp = client.get(
            "/orgs/acme-inc/usage?meter=" + METER + "&dimension=requests&period=monthly"
        )
        body = resp.json()
        check(
            "GET usage lists only the members who are still here",
            str(invitee.id) not in body["members"]
            and body["members"][str(owner.id)]["sum"] == 4.0,
            resp.text(),
        )
        check(
            "the organization total still counts the departed member",
            body["total"]["sum"] == 10.0,
            resp.text(),
        )
        resp = client.get(
            "/orgs/acme-inc/usage?meter="
            + METER
            + "&dimension=requests&period=monthly&include_inactive=1"
        )
        check(
            "include_inactive brings the departed member's row back",
            resp.json()["members"][str(invitee.id)]["sum"] == 6.0,
            resp.text(),
        )

        resp = client.get("/orgs/acme-inc/usage")
        check(
            "usage without a meter is a 400",
            resp.status == 400,
            f"{resp.status} {resp.text()}",
        )

        print("\n── plan ──")
        resp = client.get("/orgs/acme-inc/plan")
        check(
            "GET plan reports the default plan and its seats",
            resp.status == 200 and resp.json()["plan"] == "team",
            f"{resp.status} {resp.text()}",
        )
        resp = client.put("/orgs/acme-inc/plan", json={"plan": "solo"})
        check(
            "PUT plan changes the plan",
            resp.status == 200 and resp.json()["plan"] == "solo",
            f"{resp.status} {resp.text()}",
        )
        resp = client.put("/orgs/acme-inc/plan", json={"plan": "nope"})
        check(
            "an unknown plan name is refused as a bad field, not a 500",
            resp.status == 400,
            f"{resp.status} {resp.text()}",
        )
        member_client.post("/_login", json={"username": invitee.username})
        resp = member_client.put("/orgs/acme-inc/plan", json={"plan": "team"})
        check(
            "a member without subscription.change may not set the plan",
            resp.status == 403,
            f"{resp.status} {resp.text()}",
        )

        print("\n── routes with no dependency are not registered ──")
        bare_service = OrgService(db, POLICY)
        bare = orgs_router(bare_service)
        patterns = {r.pattern for r in bare.routes()}
        check(
            "no api_key_model means no /keys routes",
            not any("/keys" in p for p in patterns),
            str(sorted(patterns)),
        )
        check(
            "no engine means no /usage route",
            not any("/usage" in p for p in patterns),
            str(sorted(patterns)),
        )
        check(
            "no plan registry means no /plan routes",
            not any("/plan" in p for p in patterns),
            str(sorted(patterns)),
        )

        print("\n── OpenAPI ──")
        from hyperdjango.openapi import generate_openapi

        spec = generate_openapi(app)
        paths = spec["paths"]
        check(
            "the organization routes appear in the OpenAPI document",
            "/orgs/" in paths and "/orgs/{slug}/switch" in paths,
            str(sorted(paths)),
        )
        operation = paths["/orgs/{slug}/switch"]["post"]
        check(
            "each operation carries a summary and the orgs tag",
            operation["summary"] == "Switch the active organization."
            and operation["tags"] == ["orgs"],
            str(operation.get("summary")) + " " + str(operation.get("tags")),
        )
    finally:
        uninstall_session_enrichment()
        invalidate_plan_cache()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
