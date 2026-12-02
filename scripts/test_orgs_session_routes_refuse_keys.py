"""No organization route exchanges an API key for a session.

What was wrong. ``POST /orgs/{slug}/switch`` was guarded by
``Require.authenticated()``, which an organization API key's principal
satisfies, and it rebuilt a session for ``request.user.id`` — the key's
creator — switched into the organization named in the path, then set it as a
cookie. A key presented alone therefore bought an interactive login as its
creator, active in ANY organization they belong to, carrying every site-wide
group they hold, for the session's lifetime and past the key's revocation. The
same exchange sat behind creating an organization, accepting an invitation,
leaving and transferring ownership: each rebuilds the caller's session.

What the fix is. Every route that issues or rebuilds a session declares
``Require.session()``, which refuses a request that presented a key — one
declared requirement rather than a branch in five handlers.

What this proves, over HTTP with a narrow key belonging to organization A whose
creator also belongs to organization B: switching into B is 403 with no cookie
set and, with the cookie jar as the key left it, nothing in B is reachable;
creating an organization, accepting an invitation, leaving and transferring are
each 403 with the database unchanged; and the same creator's own session still
switches.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import ensure_org_roles
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_session_routes_keys"
POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)


class SessionRoutesKey(OrgAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-session-routes-secret-0123456789", version=1)]
        key_display_prefix = "sk_sr_"

    id: int = Field(primary_key=True, auto=True)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


def set_cookie(response) -> str:
    return response.headers.get("set-cookie", "")


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    app = None
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(SessionRoutesKey, db=db)
        await ensure_org_roles(db)
        await MeterEngine(db).ensure_tables()

        app = HyperApp(title="session-routes", debug=False, database=DB_URL)
        auth = SessionAuth(secret="orgs-session-routes-session-secret-01234")
        app.use(auth)
        service = install_organizations(
            app, policy=POLICY, api_key_model=SessionRoutesKey, routes_prefix="/api"
        )

        @app.post("/_login")
        async def login(request):
            body = await request.json()
            user = await User.objects.filter(username=body["username"]).first()
            session = await build_session_data(
                user.id, db, id=user.id, username=user.username
            )
            response = Response.json({"active_org_id": session["active_org_id"]})
            auth.login(response, session, request)
            return response

        alice = await make_user("alice")
        heir = await make_user("heir")
        acme = await service.create_org(alice, "acme", "Acme")
        globex = await service.create_org(alice, "globex", "Globex")
        await service.add_member(alice, acme, heir, roles=("member",))
        _invite, invite_token = await service.invite(
            alice, globex, "alice@example.test", roles=("member",)
        )
        _key, raw_key = await service.create_api_key(
            alice, acme, name="ci", scopes="read"
        )
        headers = {"Authorization": f"Bearer {raw_key}"}

        client = TestClient(app)
        print("\n── A key does not buy a session ──")
        response = client.post("/api/orgs/globex/switch", headers=headers)
        check(
            "a key switching into another organization is refused",
            response.status == 403,
            f"{response.status} {response.text()[:160]}",
        )
        check("…and no session cookie is set", set_cookie(response) == "")
        response = client.get("/api/orgs/globex")
        check(
            "with only what the key left behind, the other organization is not reachable",
            response.status in (401, 403, 404),
            str(response.status),
        )

        orgs_before = await Organization.objects.using(db).count()
        response = client.post(
            "/api/orgs/", json={"slug": "keymade", "name": "Key Made"}, headers=headers
        )
        check(
            "a key creating an organization is refused",
            response.status == 403 and set_cookie(response) == "",
            str(response.status),
        )
        check(
            "…and no organization was written",
            await Organization.objects.using(db).count() == orgs_before,
        )

        response = client.post(
            "/api/invites/accept", json={"token": invite_token}, headers=headers
        )
        check(
            "a key accepting an invitation is refused",
            response.status == 403 and set_cookie(response) == "",
            str(response.status),
        )

        response = client.post("/api/orgs/acme/leave", headers=headers)
        check(
            "a key leaving the organization is refused",
            response.status == 403,
            str(response.status),
        )
        check(
            "…and the creator is still a member",
            await Membership.objects.using(db)
            .filter(org_id=acme.id, user_id=alice.id)
            .first()
            is not None,
        )

        response = client.post(
            "/api/orgs/acme/transfer", json={"user_id": heir.id}, headers=headers
        )
        check(
            "a key transferring ownership is refused",
            response.status == 403,
            str(response.status),
        )
        check(
            "…and the organization's owner is unchanged",
            (
                await Organization.objects.using(db).filter(id=acme.id).first()
            ).owner_user_id
            == alice.id,
        )

        print("\n── A person's session still switches ──")
        person = TestClient(app)
        person.post("/_login", json={"username": "alice"})
        response = person.post("/api/orgs/globex/switch")
        check(
            "the creator's own session switches into the other organization",
            response.status == 200 and set_cookie(response) != "",
            str(response.status),
        )
    finally:
        if app is not None:
            uninstall_organizations(app)
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
