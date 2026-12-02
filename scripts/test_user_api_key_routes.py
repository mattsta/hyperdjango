"""The platform mints, lists and revokes a user's API keys; no service writes them.

# hyper-test: db_isolated

What was wrong
--------------
Two services (rest_api, bookstore_api) each hand-wrote the three routes an
account manages its ``UserAPIKeyMixin`` keys through: ``Model.generate(...)``
in a handler, the plaintext key put into a response dict by hand, a list
route, a revoke route. Each copy decided the same security questions again,
and neither decided most of them: a key never expired, an account could mint
without limit (a script in a loop, or a stolen session, fills the table and
the listing), a key could mint another key that outlived its own revocation,
the declared scope set was whatever string the body carried, and nothing
recorded a minting or a revocation in the security log. Bookstore's revoke
took the row id.

What the fix is
---------------
``hyperdjango.auth.key_routes``: ``mint_user_api_key`` (scopes held to a
declared set, lifetime to ``USER_API_KEY_MAX_LIFETIME_SECONDS`` — every key expires —
live keys to ``USER_API_KEY_MAX_ACTIVE`` under a lock on the owner's row),
``revoke_user_api_key`` (by public id; the caller's own key, anyone's when
staff manage others), ``list_user_api_keys``, and
``mount_user_api_key_routes`` over them with a typed body and documented
responses; ``API_KEY_CREATED`` / ``API_KEY_REVOKED`` security events. Both
services mount it and their routes are gone (``tests/test_no_service_user_key_minting.py``).

What this proves, over HTTP through the installed middleware
------------------------------------------------------------
The mount refuses a model without public ids and an unusable scope set. A
staff session mints a key: 201, the plaintext key once with its opaque public
id, the declared scopes and an expiry at the configured maximum, and the key
opens a key-guarded route as its owner. The listing shows the prefix, scopes
and expiry and never the key or its hash. An undeclared scope and a lifetime
past the maximum are each refused by field name; an asked-for lifetime is
honoured. A key caller cannot mint. The live-key cap refuses the mint past it
with 409. Revoking another account's key is 404 and it keeps working; the
owner's revoke is 204 and the key is refused on the next request; a garbled id
is 404. With ``staff_manage_others`` staff list and revoke another account's
key and a non-staff caller naming another account is 403. The security log
holds a creation and a revocation naming the public id, never the key. The
OpenAPI document carries the typed body and both response shapes.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango import HyperApp
from hyperdjango.auth.key_routes import (
    mount_user_api_key_routes,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.auth.user_api_keys import UserAPIKeyAuth, UserAPIKeyMixin
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.openapi import generate_openapi
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.response import Response
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    get_security_log,
    set_security_log,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

KEY_TABLE = "user_api_key_routes_keys"
MAX_LIFETIME = 31536000


class RouteKey(UserAPIKeyMixin, IDMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="user-api-key-routes-secret-0123456789", version=1)]
        key_display_prefix = "sk_rt_"

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "4cXVWqPrJ37wjhRCFM9v68gH5fGpmQx2"
        hmac_keys = ["user-api-key-routes-id-key-0123456789"]

    id: int = Field(primary_key=True, auto=True)


class PlainKey(UserAPIKeyMixin, TimestampMixin):
    """A user key with no public ids: a revocation could only name its row."""

    class Meta:
        table = "user_api_key_routes_plain"

    class TokenConfig:
        keys = [SigningKey(secret="user-api-key-routes-plain-0123456789", version=1)]

    id: int = Field(primary_key=True, auto=True)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def session_cookie(auth: SessionAuth, user: User, db: Database) -> str:
    issued = Response.empty()
    auth.login(issued, await build_session_data(user.id, db, username=user.username))
    return next(
        value.split(";", 1)[0]
        for name, value in issued.headers.items()
        if name.lower() == "set-cookie"
    )


def refused(build) -> str:
    try:
        build()
    except (TypeError, ValueError) as exc:
        return str(exc)
    return ""


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    previous_log = get_security_log()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await create_table_for_model(RouteKey, db=db)
        log = SecurityLog(db)
        await log.ensure_table()
        await db.execute("DELETE FROM hyper_security_log")
        set_security_log(log)

        checker = PermissionChecker(db)
        staff_group = await checker.ensure_group("staff")
        ops = await make_user("ops")
        writer = await make_user("writer")
        await checker.grant_role(ops.id, staff_group)

        app = HyperApp(title="user-api-key-routes", debug=False, database=DB_URL)
        auth = SessionAuth(secret="user-api-key-routes-session-secret-0123")
        app.use(auth)
        app.use(UserAPIKeyAuth(model=RouteKey, cache_ttl_seconds=0.0))

        print("\n── The mount refuses what it cannot serve ──")
        message = refused(
            lambda: mount_user_api_key_routes(app, model=PlainKey, prefix="/plain")
        )
        check(
            "a key model without public ids is refused by name",
            "IDMixin" in message and "PlainKey" in message,
            message,
        )
        message = refused(
            lambda: mount_user_api_key_routes(
                app, model=RouteKey, prefix="/bad", scopes=("read,write",)
            )
        )
        check("a scope holding a comma is refused", "not usable" in message, message)
        message = refused(
            lambda: mount_user_api_key_routes(
                app, model=RouteKey, prefix="/colon", scopes=("reports:read",)
            )
        )
        check(
            "a scope separated by ':' is refused: '.' is the one separator",
            "separated by '.'" in message,
            message,
        )

        routes = mount_user_api_key_routes(
            app,
            model=RouteKey,
            prefix="/keys",
            guard=Require.staff(),
            scopes=("*", "reports.read"),
        )
        mount_user_api_key_routes(
            app, model=RouteKey, prefix="/managed", staff_manage_others=True
        )
        check(
            "the mount says where it put the routes",
            routes.collection == "/keys" and routes.item == "/keys/{kid}",
        )

        @app.get("/whoami")
        @guard(Require.api_key(), Require.authenticated())
        async def whoami(request):
            return Response.json({"username": request.user.username})

        client = TestClient(app)
        ops_cookie = {"Cookie": await session_cookie(auth, ops, db)}
        writer_cookie = {"Cookie": await session_cookie(auth, writer, db)}

        print("\n── Minting ──")
        check("an anonymous mint is 401", client.post("/keys", json={}).status == 401)
        check(
            "the route's guard holds: a non-staff session is 403",
            client.post("/keys", json={}, headers=writer_cookie).status == 403,
        )
        before = datetime.now(UTC)
        response = client.post("/keys", json={"name": "ci"}, headers=ops_cookie)
        minted = response.json() if response.status == 201 else {}
        check(
            "a staff session mints a key: 201", response.status == 201, response.text()
        )
        raw = minted.get("key", "")
        check("the plaintext key is in the response", raw.startswith("sk_rt_"))
        public_id = minted.get("id", "")
        check(
            "the key is named by an opaque public id",
            bool(public_id) and not public_id.isdigit(),
            public_id,
        )
        check(
            "no scopes asked means every declared one",
            minted.get("scopes")
            == [
                "*",
                "reports.read",
            ],
            repr(minted.get("scopes")),
        )
        expires = datetime.fromisoformat(
            minted.get("expires_at", "1970-01-01T00:00:00+00:00")
        )
        check(
            "a key that asks for no lifetime expires at USER_API_KEY_MAX_LIFETIME_SECONDS",
            before + timedelta(seconds=MAX_LIFETIME - 60)
            <= expires
            <= datetime.now(UTC) + timedelta(seconds=MAX_LIFETIME + 60),
            repr(expires),
        )
        response = client.get("/whoami", headers={"X-API-Key": raw})
        check(
            "the minted key acts as its owner",
            response.status == 200 and response.json()["username"] == "ops",
            f"{response.status} {response.text()[:120]}",
        )

        print("\n── Listing ──")
        response = client.get("/keys", headers=ops_cookie)
        listed = response.json().get("keys", []) if response.status == 200 else []
        check("the listing is 200", response.status == 200, response.text()[:200])
        mine = [k for k in listed if k.get("id") == public_id]
        check(
            "the listing names the key by its public id, prefix, scopes and expiry",
            len(mine) == 1
            and mine[0]["key_prefix"] == raw[:16]
            and mine[0]["scopes"] == ["*", "reports.read"]
            and mine[0]["expires_at"] is not None,
            repr(listed),
        )
        check(
            "the listing never carries the key or its hash",
            raw not in response.text()
            and all("key" not in k and "key_hash" not in k for k in listed),
        )

        print("\n── Scopes and lifetime are held to the declaration ──")
        response = client.post(
            "/keys", json={"scopes": ["reports.write"]}, headers=ops_cookie
        )
        check(
            "an undeclared scope is refused by field",
            response.status == 400 and "scopes" in response.json().get("errors", {}),
            response.text()[:200],
        )
        response = client.post(
            "/keys", json={"expires_in_seconds": MAX_LIFETIME + 1}, headers=ops_cookie
        )
        check(
            "a lifetime past the maximum is refused by field",
            response.status == 400
            and "expires_in_seconds" in response.json().get("errors", {}),
            response.text()[:200],
        )
        response = client.post(
            "/keys",
            json={
                "name": "short",
                "scopes": ["reports.read"],
                "expires_in_seconds": 120,
            },
            headers=ops_cookie,
        )
        short = response.json() if response.status == 201 else {}
        short_expiry = datetime.fromisoformat(
            short.get("expires_at", "1970-01-01T00:00:00+00:00")
        )
        check(
            "an asked-for lifetime and scope are honoured",
            response.status == 201
            and short.get("scopes") == ["reports.read"]
            and short_expiry <= datetime.now(UTC) + timedelta(seconds=180),
            response.text()[:200],
        )

        print("\n── A key does not mint a key ──")
        response = client.post("/keys", json={}, headers={"X-API-Key": raw})
        check(
            "a key caller's mint is 403", response.status == 403, response.text()[:200]
        )

        print("\n── The live-key cap ──")
        with override_setting("USER_API_KEY_MAX_ACTIVE", 3):
            third = client.post("/keys", json={"name": "third"}, headers=ops_cookie)
            fourth = client.post("/keys", json={"name": "fourth"}, headers=ops_cookie)
        check(
            "the mint up to the cap succeeds", third.status == 201, third.text()[:200]
        )
        check(
            "the mint past it is refused with 409",
            fourth.status == 409 and "USER_API_KEY_MAX_ACTIVE" in fourth.text(),
            f"{fourth.status} {fourth.text()[:200]}",
        )
        live = await RouteKey.objects.filter(user_id=ops.id, is_active=True).count()
        check("and wrote no key", live == 3, str(live))

        print("\n── Revocation ──")
        writer_minted = client.post(
            "/managed", json={"name": "w"}, headers=writer_cookie
        ).json()
        writer_raw = writer_minted.get("key", "")
        response = client.delete(f"/keys/{writer_minted.get('id')}", headers=ops_cookie)
        check(
            "revoking another account's key through the owner-only route is 404",
            response.status == 404,
        )
        check(
            "…and it keeps working",
            client.get("/whoami", headers={"X-API-Key": writer_raw}).status == 200,
        )
        response = client.delete(f"/keys/{public_id}", headers=ops_cookie)
        check("the owner revokes their key: 204", response.status == 204)
        check(
            "the revoked key is refused on the next request",
            client.get("/whoami", headers={"X-API-Key": raw}).status == 401,
        )
        check(
            "revoking it again is 404",
            client.delete(f"/keys/{public_id}", headers=ops_cookie).status == 404,
        )
        check(
            "a garbled public id is 404",
            client.delete("/keys/not-a-key-id", headers=ops_cookie).status == 404,
        )

        print("\n── Staff managing others ──")
        response = client.get(f"/managed?user_id={ops.id}", headers=writer_cookie)
        check(
            "a non-staff caller naming another account is 403", response.status == 403
        )
        response = client.get(f"/managed?user_id={writer.id}", headers=ops_cookie)
        check(
            "staff list another account's keys",
            response.status == 200
            and [k["id"] for k in response.json()["keys"]] == [writer_minted["id"]],
            response.text()[:200],
        )
        response = client.delete(f"/managed/{writer_minted['id']}", headers=ops_cookie)
        check("staff revoke another account's key", response.status == 204)
        check(
            "…which is refused on the next request",
            client.get("/whoami", headers={"X-API-Key": writer_raw}).status == 401,
        )

        print("\n── The security log ──")
        created = await log.get_by_event(SecurityEvent.API_KEY_CREATED)
        revoked = await log.get_by_event(SecurityEvent.API_KEY_REVOKED)
        check(
            "every minting is recorded with the key's public id",
            len(created) == 4
            and any(public_id in (r["detail"] or "") for r in created),
            repr([r["detail"] for r in created]),
        )
        check(
            "every revocation is recorded with the key's public id",
            len(revoked) == 2
            and any(public_id in (r["detail"] or "") for r in revoked),
            repr([r["detail"] for r in revoked]),
        )
        check(
            "no record carries a key",
            all(raw not in (r["detail"] or "") for r in created + revoked),
        )

        print("\n── OpenAPI ──")
        spec = generate_openapi(app)
        mint_op = spec["paths"]["/keys"]["post"]
        schemas = spec["components"]["schemas"]
        body_ref = mint_op["requestBody"]["content"]["application/json"]["schema"]
        body = schemas[body_ref["$ref"].rsplit("/", 1)[-1]]
        check(
            "the mint body is documented with its fields",
            {"name", "scopes", "expires_in_seconds"} <= set(body["properties"]),
            repr(body),
        )
        out_ref = mint_op["responses"]["201"]["content"]["application/json"]["schema"]
        minted_schema = schemas[out_ref["$ref"].rsplit("/", 1)[-1]]
        check(
            "the minted key's response is documented",
            {"key", "id", "key_prefix", "scopes", "expires_at"}
            <= set(minted_schema["properties"]),
            repr(minted_schema),
        )
        list_ref = spec["paths"]["/keys"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        list_schema = schemas[list_ref["$ref"].rsplit("/", 1)[-1]]
        check(
            "the listing's response is documented",
            "keys" in list_schema["properties"],
            repr(list_schema),
        )
    finally:
        set_security_log(previous_log)
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> int:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
