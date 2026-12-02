"""A session names a platform account, and is resolved in ``hyper_users`` only.

# hyper-test: db_isolated

What was wrong
--------------
A session names its account by one number. Bundled services once kept user
tables of their own (hypernews's ``hn_users`` and six more), whose ids collide
with ``hyper_users`` ids by construction, and ``build_session_data`` resolved
everything it derives by that number in the platform's tables — so an
own-table account N was rebuilt, on the first authorization change, with the
groups of platform account N (a superuser's, when N was the admin). The first
answer named each session's source (a ``SessionPrincipal`` per table, recorded
in the session) and resolved it there. Every service has since moved onto the
platform user with a profile keyed by it, so the per-table sources were a
second account authority nothing used: a seam through which an application
could again stand up a parallel user table with its own groups, password
column and session store.

The fix
-------
There is one account source, ``hyper_users``. ``SessionAuth`` takes no
principal and ``build_session_data`` no source: groups, permissions, field
access and organization membership come from the RBAC tables, the password
hash from the platform row, liveness from its ``is_active``. A session still
records its source under ``_principal`` — only ``build_session_data`` and
``login`` write it, so it is the marker that a sign-in built the session — and
``resolve`` serves a session only when it records the platform source: one
recording any other source, or naming somebody with no recorded source, is
anonymous. Sessions name their account by ``id`` only (``user_id``/``pk``
refused at write), and ``hyper_users.password_hash`` is owned by the password
verb.

What this proves (by outcome)
-----------------------------
- A platform login resolves the account's RBAC groups, records the platform
  source, and carries the platform row's session auth hash; an epoch bump
  rebuilds it in ``hyper_users`` with the live stamp.
- A stored session that records a foreign source — even one claiming the
  superuser's id and groups — is anonymous, over HTTP and through
  ``resolve``; so is one naming somebody with no recorded source.
- ``login`` refuses a session recording a foreign source, by name; the
  per-table ``principal=`` argument no longer exists.
- Deactivating the platform account ends its session at the rebuild.
- ``end_user_sessions`` reaches the application's own store.
- ``user_id``/``pk`` sessions are refused; a generic write of
  ``password_hash`` is refused while the verb and ``set_first_password`` write.
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth import (
    SessionAuth,
    build_session_data,
    change_password,
    get_session_auth_hash,
    hash_password,
    verify_password,
)
from hyperdjango.auth.password_change import ChosenPassword, set_first_password
from hyperdjango.auth.permissions import (
    PermissionChecker,
    bump_auth_epoch,
    end_user_sessions,
    get_auth_epoch,
)
from hyperdjango.auth.sessions import (
    PLATFORM_SESSION_SOURCE,
    PRINCIPAL_SESSION_KEY,
    InMemorySessionStore,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthorityError

DB_URL = isolated_database_url()
SECRET = "session-identity-secret-7f3c19ab"
PLATFORM_PASSWORD = "sapphire-glacier-anchor-58"
MEMBER_PASSWORD = "cobalt-prairie-lantern-24"
NEW_PASSWORD = "ember-canyon-quill-91"
FOREIGN_SOURCE = "si_accounts"


def _app(auth: SessionAuth) -> HyperApp:
    app = HyperApp(title="session-identity", debug=False)
    app.use(auth)

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        account = await User.objects.filter(id=body["id"]).first()
        session = await build_session_data(
            account.id, get_db(), username=account.username
        )
        response = Response.json({"ok": True})
        auth.login(response, session, request)
        return response

    @app.get("/whoami")
    async def whoami(request):
        user = request.user
        if not user.is_authenticated:
            return Response.json({"authenticated": False}, status=401)
        return {
            "id": user.id,
            "groups": sorted(user.groups),
            "is_superuser": user.is_superuser,
            "principal": request.session.get(PRINCIPAL_SESSION_KEY),
            "auth_hash": request.session.get("_session_auth_hash"),
            "epoch": request.session.get("_auth_epoch"),
        }

    return app


def _refusal(fn) -> str:
    try:
        fn()
    except (ValueError, TypeError) as exc:
        return str(exc)
    return ""


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)

    checker = PermissionChecker(db)
    admin = await checker.create_user(
        "si-platform-admin", PLATFORM_PASSWORD, is_superuser=True
    )
    member = await checker.create_user("si-member", MEMBER_PASSWORD)
    admin_row = await User.objects.filter(id=admin.id).first()

    auth = SessionAuth(secret=SECRET, db=db, store=InMemorySessionStore())
    client = TestClient(_app(auth))

    print("\n── A platform login resolves in hyper_users ──")
    client.post("/_login", json={"id": admin.id})
    me = client.get("/whoami")
    body = me.json()
    check("the platform account is signed in", me.status == 200, me.text())
    check("its RBAC groups resolve", body["is_superuser"] is True, str(body))
    check(
        "the session records the platform source",
        body["principal"] == PLATFORM_SESSION_SOURCE == "hyper_users",
        str(body),
    )
    check(
        "its session auth hash is the platform row's password",
        body["auth_hash"] == get_session_auth_hash(admin_row.password_hash, SECRET),
        str(body),
    )

    print("\n── An epoch bump rebuilds it in hyper_users ──")
    bump_auth_epoch(admin.id)
    rebuilt = client.get("/whoami")
    body = rebuilt.json()
    check("the rebuilt session is still served", rebuilt.status == 200, rebuilt.text())
    check(
        "stamped with the live epoch, still the superuser",
        body["epoch"] == get_auth_epoch(admin.id)
        and body["epoch"] > 0
        and body["is_superuser"] is True,
        str(body),
    )

    print("\n── A foreign source is anonymous ──")
    # A session the way a parallel account table would have written it:
    # claiming the superuser's id and groups, recorded under another source.
    foreign = auth.store.create(
        {
            "id": admin.id,
            "username": "forged",
            "groups": ["superuser"],
            "is_superuser": True,
            PRINCIPAL_SESSION_KEY: FOREIGN_SOURCE,
        }
    )
    outcome, _, data = await auth.resolve(auth.token_engine.encode_ref(foreign))
    check(
        "resolve refuses a session recording a foreign source",
        outcome == "unknown_principal" and data is None,
        outcome,
    )
    forged_client = TestClient(_app(auth))
    forged_client._cookies[auth.cookie_name] = auth.token_engine.encode_ref(foreign)
    forged = forged_client.get("/whoami")
    check(
        "and over HTTP it is no user at all",
        forged.status == 401,
        forged.text(),
    )
    sourceless = auth.store.create({"id": admin.id, "username": "forged"})
    outcome, _, data = await auth.resolve(auth.token_engine.encode_ref(sourceless))
    check(
        "a stored session naming somebody with no recorded source is anonymous",
        outcome == "unknown_principal" and data is None,
        outcome,
    )
    foreign_login = _refusal(
        lambda: auth.login(
            Response.json({}),
            {"id": member.id, PRINCIPAL_SESSION_KEY: FOREIGN_SOURCE},
        )
    )
    check(
        "login refuses a session recording a foreign source, by name",
        FOREIGN_SOURCE in foreign_login and "hyper_users" in foreign_login,
        foreign_login,
    )
    no_principal = _refusal(
        lambda: SessionAuth(secret=SECRET, principal=FOREIGN_SOURCE)
    )
    check(
        "SessionAuth names no per-table account source",
        "principal" in no_principal,
        no_principal,
    )

    print("\n── One session key ──")
    for key in ("user_id", "pk"):
        message = _refusal(
            lambda key=key: auth.login(
                Response.json({}), {key: member.id, "username": "u"}
            )
        )
        check(
            f"a session keyed {key!r} is refused at write, by name",
            repr(key) in message,
            message,
        )
    try:
        await build_session_data(member.id, db, pk=member.id)
        message = ""
    except ValueError as exc:
        message = str(exc)
    check("and build_session_data refuses one too", "'pk'" in message, message)

    print("\n── Liveness and ending are asked of hyper_users ──")
    member_client = TestClient(_app(auth))
    member_client.post("/_login", json={"id": member.id})
    check(
        "the member is signed in",
        member_client.get("/whoami").status == 200,
    )
    await checker.set_active(member.id, False)
    check(
        "deactivating the platform account ends its session",
        member_client.get("/whoami").status == 401,
    )
    await checker.set_active(member.id, True)
    member_client = TestClient(_app(auth))
    member_client.post("/_login", json={"id": member.id})
    await end_user_sessions(member.id)
    ended = member_client.get("/whoami")
    check(
        "end_user_sessions reaches the application's own store",
        ended.status == 401,
        ended.text(),
    )

    print("\n── hyper_users.password_hash has one writer ──")
    try:
        await User.objects.filter(id=admin.id).update(password_hash="plain")
        message = ""
    except WriteAuthorityError as exc:
        message = str(exc)
    check(
        "a generic update of the column is refused", "password_hash" in message, message
    )
    changed = await change_password(admin_row, NEW_PASSWORD, db=db)
    stored = await User.objects.filter(id=admin.id).first()
    check(
        "the verb writes through the authority",
        changed is True and verify_password(NEW_PASSWORD, stored.password_hash),
    )
    blank = User(username="si-blank")
    await blank.save(db=db)
    first = await set_first_password(
        blank.id, ChosenPassword(hash_password(MEMBER_PASSWORD)), db=db
    )
    again = await set_first_password(
        blank.id, ChosenPassword(hash_password(NEW_PASSWORD)), db=db
    )
    blank_row = await User.objects.filter(id=blank.id).first()
    check(
        "a first password is written to an account that has none, once",
        first is True
        and again is False
        and verify_password(MEMBER_PASSWORD, blank_row.password_hash),
    )

    auth.close()
    await drop_rbac_tables(db)
    await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
