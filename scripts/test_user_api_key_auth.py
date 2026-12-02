"""A user-owned API key is its owner: the guard asks it what it asks the owner.

What was wrong. A platform API key owned by a user could not establish who the
caller was. ``APIKeyAuth`` set ``request.api_key_valid`` and nothing else, so
the request stayed anonymous: ``Require.staff()``, ``Require.role()`` and
``Require.permission()`` refused every key caller, and an application that
needed "this key acts for a staff account" wrote it again itself — the REST
example read the key, the account and its staff membership in its own
``validate_func`` on every request (three queries, no cache), and its admin
routes could only ask "is some valid key present". Only the organizations
layer's ``OrgAPIKeyAuth`` made a key a principal, and only inside an
organization.

What the fix is. ``UserAPIKeyAuth`` (``hyperdjango.auth.user_api_keys``), for
any ``UserAPIKeyMixin`` model: a verified key sets ``request.user`` to a
``UserKeyPrincipal`` carrying the owner's platform groups and effective
permissions — read by the statements a login reads them with — and the key's
scopes, which narrow ``has_perm`` and never widen it. An inactive owner
authenticates no key. Verification, the per-thread front, the TTL maps and
revocation are the ONE implementation ``OrgAPIKeyAuth`` now specialises
(``hyperdjango.auth.key_auth``). An RBAC change drops the owner's cached
authority through the platform's invalidation hook, and
``UserAPIKeyMixin.deactivate`` drops the key's cached verification at commit.

What this proves, over HTTP through the installed middleware: no key passes
through anonymous; a forged key and an unknown key are 401; a staff owner's key
is the owner (``request.user.username``) and passes ``Require.staff`` and
``Require.role``, a non-staff owner's key is authenticated and refused both; a
granted permission passes ``Require.permission`` for a ``*`` key and is refused
to a key whose scopes do not name it; revoking the permission, and revoking the
staff role, reach an already-cached key on the next request; deactivating the
key (through the mixin) and deactivating the owner (through the platform verb)
each make it 401 on the next request, with no manual invalidation; a request
that also carries a session keeps the human as its identity; a WebSocket
upgrade guard handed the middleware (``websocket_upgrade_guard(...,
identities=)``) admits a key from ``Authorization: Bearer`` or ``X-API-Key``
before the 101 naming its owner, refuses a forged key 401 and a key whose
owner lacks the role 403, never reads one from the query string, and
satisfies ``Require.api_key()``; and the middleware
refuses a model that is not a ``UserAPIKeyMixin``.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.auth.user_api_keys import (
    UserAPIKeyAuth,
    UserAPIKeyMixin,
    UserKeyPrincipal,
)
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.guard.websocket import websocket_upgrade_guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.response import Response
from hyperdjango.signing import SignedAPIKeyMixin, SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.websocket import UpgradeAdmission

DB_URL = isolated_database_url()

KEY_TABLE = "user_api_key_auth_keys"


class OwnedKey(UserAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="user-api-key-auth-secret-0123456789", version=1)]
        key_display_prefix = "sk_uk_"

    id: int = Field(primary_key=True, auto=True)


class BareKey(SignedAPIKeyMixin, TimestampMixin):
    """A signed key with no owner: not something a user key middleware reads."""

    class Meta:
        table = "user_api_key_auth_bare"

    class TokenConfig:
        keys = [SigningKey(secret="user-api-key-auth-bare-0123456789", version=1)]

    id: int = Field(primary_key=True, auto=True)


def bearer(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


def principal_rules() -> None:
    print("\n── The principal's own answers ──")
    staff = UserKeyPrincipal(
        user_id=5,
        user_name="ops",
        user_email="ops@example.test",
        groups=frozenset({"staff"}),
        permissions=frozenset({"post.publish_post", "publish_post"}),
        scopes=frozenset({"*"}),
        key_id=9,
    )
    check("it is the owner", staff.id == 5 and staff.username == "ops")
    check("its groups are the owner's", staff.is_staff and staff.in_group("staff"))
    check("a wildcard key has the owner's permission", staff.has_perm("publish_post"))
    check("…and not one the owner lacks", not staff.has_perm("delete_post"))
    narrow = UserKeyPrincipal(
        user_id=5,
        user_name="ops",
        user_email="",
        groups=frozenset({"superuser"}),
        permissions=frozenset(),
        scopes=frozenset({"read"}),
        key_id=10,
    )
    check(
        "scopes narrow even a superuser owner's key",
        not narrow.has_perm("publish_post") and narrow.has_perm("read"),
    )
    check("a user key acts in no organization", staff.org_id is None and not staff.orgs)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    middleware: UserAPIKeyAuth | None = None
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await create_table_for_model(OwnedKey, db=db)

        checker = PermissionChecker(db)
        staff_group = await checker.ensure_group("staff")
        await checker.create_permission("publish_post", "post")

        ops = await make_user("ops")
        writer = await make_user("writer")
        await checker.grant_role(ops.id, staff_group)
        await checker.grant_user_perm(ops.id, "publish_post", "post")

        app = HyperApp(title="user-api-keys", debug=False, database=DB_URL)
        session_auth = SessionAuth(secret="user-api-key-auth-session-secret-0123")
        app.use(session_auth)
        # A long cache so every cache drop below is the invalidation's work,
        # never a lifetime running out.
        middleware = UserAPIKeyAuth(
            model=OwnedKey, cache_ttl_seconds=300.0, roles_ttl_seconds=300.0
        )
        app.use(middleware)

        @app.get("/who")
        @guard(Require.authenticated())
        async def who(request):
            return Response.json({"username": request.user.username})

        @app.get("/staff")
        @guard(Require.api_key(), Require.staff())
        async def staff_only(request):
            return Response.json({"ok": True})

        @app.get("/role")
        @guard(Require.role("staff"))
        async def role_only(request):
            return Response.json({"ok": True})

        @app.get("/publish")
        @guard(Require.permission("publish_post"))
        async def publish(request):
            return Response.json({"ok": True})

        ops_key = await OwnedKey.generate(user_id=ops.id, name="ops-ci")
        narrow_key = await OwnedKey.generate(user_id=ops.id, name="ro", scopes="read")
        writer_key = await OwnedKey.generate(user_id=writer.id, name="writer")

        client = TestClient(app)

        print("\n── No key, a forged key, an unknown key ──")
        check("no key passes through anonymous", client.get("/who").status == 401)
        forged = "sk_uk_" + "A" * 40
        check(
            "a forged key is refused",
            client.get("/who", headers=bearer(forged)).status == 401,
        )
        other = OwnedKey.token_engine().encode_ref("never-minted-reference")
        check(
            "a well-signed key naming no row is refused",
            client.get("/who", headers=bearer(f"sk_uk_{other}")).status == 401,
        )

        print("\n── A key admits a WebSocket upgrade, before the 101 ──")
        upgrade = websocket_upgrade_guard(
            session_auth,
            Require.authenticated(),
            Require.role("staff"),
            identities=(middleware,),
        )
        keyed = websocket_upgrade_guard(
            session_auth, Require.api_key(), identities=(middleware,)
        )

        def handshake(
            headers: dict[str, str], query: str = "", guard_fn=upgrade
        ) -> int | UpgradeAdmission | None:
            # The guard drives its chain on a loop of its own, as the native
            # accept worker does: called off this test's loop.
            return guard_fn("/ws", query, {"host": "testserver", **headers}, {})

        admitted = await asyncio.to_thread(
            handshake, {"authorization": f"Bearer {ops_key.raw_key}"}
        )
        check(
            "a staff owner's key is admitted, naming the owner as the socket's user",
            isinstance(admitted, UpgradeAdmission)
            and admitted.user is not None
            and admitted.user.username == "ops",
            repr(admitted),
        )
        via_header = await asyncio.to_thread(handshake, {"x-api-key": ops_key.raw_key})
        check(
            "X-API-Key is read too",
            isinstance(via_header, UpgradeAdmission),
            repr(via_header),
        )
        check(
            "no session and no key is 401",
            await asyncio.to_thread(handshake, {}) == 401,
        )
        check(
            "a forged key is 401, never anonymous",
            await asyncio.to_thread(handshake, {"authorization": f"Bearer {forged}"})
            == 401,
        )
        check(
            "a key whose owner lacks the role is 403",
            await asyncio.to_thread(
                handshake, {"authorization": f"Bearer {writer_key.raw_key}"}
            )
            == 403,
        )
        check(
            "a key in the query string is not read",
            await asyncio.to_thread(handshake, {}, f"api_key={ops_key.raw_key}") == 401,
        )
        check(
            "Require.api_key() holds for a key-admitted handshake",
            isinstance(
                await asyncio.to_thread(
                    handshake,
                    {"authorization": f"Bearer {writer_key.raw_key}"},
                    "",
                    keyed,
                ),
                UpgradeAdmission,
            ),
        )

        print("\n── The key is its owner ──")
        response = client.get("/who", headers=bearer(ops_key.raw_key))
        check(
            "request.user is the owner",
            response.status == 200 and response.json()["username"] == "ops",
            f"{response.status} {response.text()[:120]}",
        )
        check(
            "the X-API-Key header works the same",
            client.get("/staff", headers={"X-API-Key": ops_key.raw_key}).status == 200,
        )
        check(
            "a staff owner's key passes Require.staff",
            client.get("/staff", headers=bearer(ops_key.raw_key)).status == 200,
        )
        check(
            "…and Require.role",
            client.get("/role", headers=bearer(ops_key.raw_key)).status == 200,
        )
        check(
            "a non-staff owner's key is authenticated",
            client.get("/who", headers=bearer(writer_key.raw_key)).status == 200,
        )
        check(
            "…and refused the staff surface",
            client.get("/staff", headers=bearer(writer_key.raw_key)).status == 403,
        )

        print("\n── Permissions, narrowed by scopes ──")
        check(
            "a wildcard key has its owner's permission",
            client.get("/publish", headers=bearer(ops_key.raw_key)).status == 200,
        )
        check(
            "a key whose scopes do not name it is refused",
            client.get("/publish", headers=bearer(narrow_key.raw_key)).status == 403,
        )

        print("\n── Authorization changes reach a cached key ──")
        await checker.revoke_user_perm(ops.id, "publish_post", "post")
        check(
            "revoking the permission refuses the key on the next request",
            client.get("/publish", headers=bearer(ops_key.raw_key)).status == 403,
        )
        await checker.revoke_role(ops.id, staff_group)
        check(
            "revoking the staff role refuses the staff surface on the next request",
            client.get("/staff", headers=bearer(ops_key.raw_key)).status == 403,
        )
        await checker.grant_role(ops.id, staff_group)
        check(
            "granting it back restores it",
            client.get("/staff", headers=bearer(ops_key.raw_key)).status == 200,
        )

        print("\n── Revocation ──")
        revoked = await OwnedKey.deactivate(ops_key.instance.id, user_id=writer.id)
        check("another user cannot revoke the key", revoked is False)
        check(
            "…which still works",
            client.get("/who", headers=bearer(ops_key.raw_key)).status == 200,
        )
        revoked = await OwnedKey.deactivate(ops_key.instance.id, user_id=ops.id)
        check("the owner revokes it", revoked is True)
        check(
            "a revoked key is refused on the next request, no manual invalidation",
            client.get("/who", headers=bearer(ops_key.raw_key)).status == 401,
        )

        print("\n── An inactive owner authenticates no key ──")
        check(
            "the writer's key works (and is cached)",
            client.get("/who", headers=bearer(writer_key.raw_key)).status == 200,
        )
        await checker.set_active(writer.id, False)
        check(
            "after the owner is deactivated the key is refused",
            client.get("/who", headers=bearer(writer_key.raw_key)).status == 401,
        )

        print("\n── A session keeps the human as the identity ──")
        fresh = await OwnedKey.generate(user_id=ops.id, name="fresh")
        human = await make_user("human")
        issued = Response.empty()
        session_auth.login(
            issued, await build_session_data(human.id, db, username="human")
        )
        cookie = next(
            value.split(";", 1)[0]
            for name, value in issued.headers.items()
            if name.lower() == "set-cookie"
        )
        response = client.get(
            "/who", headers={**bearer(fresh.raw_key), "Cookie": cookie}
        )
        check(
            "a signed-in human stays request.user when a key is also presented",
            response.status == 200 and response.json()["username"] == "human",
            f"{response.status} {response.text()[:120]}",
        )

        print("\n── The middleware reads only an owned key ──")
        try:
            UserAPIKeyAuth(model=BareKey)
            check("a key model with no owner is refused", False)
        except TypeError as exc:
            check(
                "a key model with no owner is refused, naming the mixin",
                "UserAPIKeyMixin" in str(exc),
                str(exc),
            )
    finally:
        if middleware is not None:
            middleware.close()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    principal_rules()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
