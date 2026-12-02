"""An API key acts only within its scopes, and mints nothing wider than itself.

What was wrong. Every organization route resolved its actor through
``_actor(request)``, which turned an API-key principal into its creator's
``User`` row, and the service authorized that row — so a key's ``scopes`` never
reached any decision on ``/orgs/**``. The only scope check in the layer was
``"*" in scopes`` inside ``org_permission``, which no route used. A key minted
``scopes="read"`` for a dashboard therefore minted a new ``"*"`` key (201),
added and removed members (201/204) — its creator's whole authority, including
producing an unrestricted key that survives the narrow one's revocation. The
scope column, the one thing a key listing shows an operator to reason about
exposure, was false.

What the fix is. Every organization route declares its scope with
``Require.org_scope(...)`` (``orgs.read``, ``orgs.members``, ``orgs.keys``,
``orgs.billing``, ``orgs.settings``); a key acting outside its scopes is a 403
with the unified error body, a session passes. ``OrgService.create_api_key``
takes the minting key's scopes as ``within`` and refuses anything wider,
``"*"`` included. A session principal's scopes are ``{"*"}``, so one
``has_scope`` answers for both callers, and its permissions stay the session's.

What this proves, over HTTP: a key scoped ``orgs.read`` — whose creator is an
admin and could do all of it — is refused minting a key, adding a member,
removing a member, changing roles and inviting, with every row unchanged, and
is served the roster; a key scoped with a word outside the vocabulary gets
nothing; a key scoped ``orgs.keys`` mints a key within its own scopes and is
refused ``"*"`` and a scope it does not hold; a ``"*"`` key adds a member; the
refusal is the unified body; and a session's projected principal carries
``{"*"}`` with the session's own permissions. A scope is ``<area>.<verb>``
platform-wide: a scope written with ``:`` is refused where it is declared
(``Require.org_scope``) and where it is minted (400 naming ``scopes``,
nothing written).

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.context import current_principal
from hyperdjango.orgs.guard import org_scope
from hyperdjango.orgs.models import (
    Membership,
    OrgInvite,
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

KEY_TABLE = "orgs_key_scopes_keys"
POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
)


class ScopeKey(OrgAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-key-scopes-secret-0123456789ab", version=1)]
        key_display_prefix = "sk_ks_"

    id: int = Field(primary_key=True, auto=True)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


def bearer(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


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
        await create_table_for_model(ScopeKey, db=db)
        await ensure_org_roles(db)
        await MeterEngine(db).ensure_tables()

        app = HyperApp(title="key-scopes", debug=False, database=DB_URL)
        auth = SessionAuth(secret="orgs-key-scopes-session-secret-01234567")
        app.use(auth)
        service = install_organizations(
            app, policy=POLICY, api_key_model=ScopeKey, routes_prefix="/api"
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

        @app.get("/_principal")
        @guard(Require.org_member())
        async def principal_view(request):
            principal = current_principal(request)
            return Response.json(
                {
                    "via": principal.via,
                    "scopes": sorted(principal.scopes),
                    "view": principal.has_org_perm("organization.view"),
                    "delete": principal.has_org_perm("organization.delete"),
                }
            )

        owner = await make_user("owner")
        admin = await make_user("admin_user")
        victim = await make_user("victim")
        newcomer = await make_user("newcomer")
        org = await service.create_org(owner, "acme", "Acme")
        await service.add_member(owner, org, admin, roles=("admin",))
        await service.add_member(owner, org, victim, roles=("member",))

        _k, read_key = await service.create_api_key(
            admin, org, name="dash", scopes="orgs.read"
        )
        _k, word_key = await service.create_api_key(
            admin, org, name="legacy", scopes="read"
        )
        _k, keys_key = await service.create_api_key(
            admin, org, name="rotator", scopes="orgs.keys,orgs.read"
        )
        _k, full_key = await service.create_api_key(admin, org, name="ops")

        client = TestClient(app)

        async def key_count() -> int:
            return await ScopeKey.objects.using(db).filter(org_id=org.id).count()

        async def is_member(user_id: int) -> bool:
            return (
                await Membership.objects.using(db)
                .filter(org_id=org.id, user_id=user_id)
                .first()
                is not None
            )

        print("\n── A read-scoped key reads, and does nothing else ──")
        keys_before = await key_count()
        response = client.post(
            "/api/orgs/acme/keys",
            json={"name": "escalated", "scopes": "*"},
            headers=bearer(read_key),
        )
        check(
            "a read-scoped key minting a key is refused",
            response.status == 403,
            f"{response.status} {response.text()[:160]}",
        )
        body = response.json()
        check(
            "…with the unified error body",
            body.get("status") == 403 and "orgs.keys" in body.get("detail", ""),
            str(body),
        )
        check("…and no key was minted", await key_count() == keys_before)
        response = client.post(
            "/api/orgs/acme/members",
            json={"user_id": newcomer.id, "roles": ["member"]},
            headers=bearer(read_key),
        )
        check(
            "a read-scoped key adding a member is refused",
            response.status == 403 and not await is_member(newcomer.id),
            str(response.status),
        )
        response = client.delete(
            f"/api/orgs/acme/members/{victim.id}", headers=bearer(read_key)
        )
        check(
            "a read-scoped key removing a member is refused",
            response.status == 403 and await is_member(victim.id),
            str(response.status),
        )
        response = client.patch(
            f"/api/orgs/acme/members/{victim.id}/roles",
            json={"roles": ["admin"]},
            headers=bearer(read_key),
        )
        check(
            "a read-scoped key changing roles is refused",
            response.status == 403,
            str(response.status),
        )
        invites_before = await OrgInvite.objects.using(db).count()
        response = client.post(
            "/api/orgs/acme/invites",
            json={"email": "x@example.test"},
            headers=bearer(read_key),
        )
        check(
            "a read-scoped key inviting is refused",
            response.status == 403
            and await OrgInvite.objects.using(db).count() == invites_before,
            str(response.status),
        )
        response = client.get("/api/orgs/acme/members", headers=bearer(read_key))
        check(
            "…and is served the roster",
            response.status == 200,
            str(response.status),
        )
        response = client.get("/api/orgs/acme/members", headers=bearer(word_key))
        check(
            "a key scoped outside the vocabulary is served nothing",
            response.status == 403,
            str(response.status),
        )

        print("\n── A key mints nothing wider than itself ──")
        response = client.post(
            "/api/orgs/acme/keys",
            json={"name": "child", "scopes": "orgs.read"},
            headers=bearer(keys_key),
        )
        check(
            "a keys-scoped key mints a key within its own scopes",
            response.status == 201,
            f"{response.status} {response.text()[:160]}",
        )
        keys_before = await key_count()
        response = client.post(
            "/api/orgs/acme/keys",
            json={"name": "wild", "scopes": "*"},
            headers=bearer(keys_key),
        )
        check(
            "…and is refused a '*' key",
            response.status == 403 and await key_count() == keys_before,
            str(response.status),
        )
        response = client.post(
            "/api/orgs/acme/keys",
            json={"name": "wider", "scopes": "orgs.members"},
            headers=bearer(keys_key),
        )
        check(
            "…and a key with a scope it does not hold",
            response.status == 403 and await key_count() == keys_before,
            str(response.status),
        )

        print("\n── One scope separator, platform-wide ──")
        try:
            org_scope("orgs:read")
            check("a ':' scope is refused where a route declares it", False)
        except ValueError as exc:
            check(
                "a ':' scope is refused where a route declares it",
                "separated by '.'" in str(exc),
                str(exc),
            )
        keys_before = await key_count()
        response = client.post(
            "/api/orgs/acme/keys",
            json={"name": "colon", "scopes": "orgs:read"},
            headers=bearer(full_key),
        )
        check(
            "a ':' scope is refused at minting, by name, nothing written",
            response.status == 400
            and "scopes" in response.text()
            and await key_count() == keys_before,
            f"{response.status} {response.text()[:200]}",
        )

        print("\n── A full key keeps its creator's authority ──")
        response = client.post(
            "/api/orgs/acme/members",
            json={"user_id": newcomer.id, "roles": ["member"]},
            headers=bearer(full_key),
        )
        check(
            "a '*' key adds a member",
            response.status == 201 and await is_member(newcomer.id),
            f"{response.status} {response.text()[:160]}",
        )

        print("\n── A session is not scope-limited ──")
        person = TestClient(app)
        person.post("/_login", json={"username": "admin_user"})
        seen = person.get("/_principal").json()
        check(
            "a session's principal carries the '*' scope",
            seen["via"] == "session" and seen["scopes"] == ["*"],
            str(seen),
        )
        check(
            "…and exactly the session's permissions",
            seen["view"] is True and seen["delete"] is False,
            str(seen),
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
