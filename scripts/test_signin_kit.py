"""One platform sign-in path: lockout first, one verification, audited, rotated.

# hyper-test: db_isolated

What was wrong
--------------
Every service with accounts wrote its own register / login / logout /
password-change handlers out of the same platform calls, and each got a
different subset of them right. Two had no brute-force lockout at all; the rest
called the in-process lockout's synchronous verbs, so a deployment of several
server processes allowed each its own set of guesses, and most checked the
lockout BEFORE the password and counted the failure AFTER it, so N guesses
racing one slow verification all passed a check none of them had counted. One
looked an account up by email first and answered an unknown address without
verifying anything, so the time a refusal took said whether the address had an
account. Only one wrote ``LOGIN_FAILED`` to the security log, and three still
carried a password length rule of their own beside the configured policy.

What the fix is
---------------
``hyperdjango.auth.signin``: ``sign_in`` counts the attempt with
``SessionAuth.aadmit_login_attempt`` before anything is verified, verifies
through ``PermissionChecker.verify_credentials`` (username, email, or either;
exactly one password verification on every path), records the outcome in the
security log, and issues the session through ``SessionAuth.issue_session``,
which rotates out the id presented in the request's cookie. ``register`` is
``create_user`` (the policy is the only password rule) with a 409 for a taken
name; ``change_own_password`` proves the current password under the same
lockout and hands the new one to ``change_password``;
``mount_account_routes`` serves all of it as JSON and as form pages.

What this proves, by outcome
----------------------------
The lockout is asked before the password is verified, and a locked address
gets no verification at all (a 429 with Retry-After). An unknown account, an
inactive one, a wrong password, an empty name and an email two accounts share
each cost exactly one password verification and each answer the same 401. A
unique email signs in by ``LoginField.EMAIL``. ``LOGIN_FAILED``,
``RATE_LIMIT_HIT`` and ``LOGIN_SUCCESS`` rows are written. The session id the
request presented is gone from the store after sign-in and the new cookie
resolves to the account. The JSON routes answer register 201 / 409 / 400
``errors.password`` (exactly the policy's messages), login 200 / 401,
password 400 ``errors.current_password`` / 200 with the other session ended,
logout 200. The form routes render the default pages, re-render with errors,
and redirect (303, ``HX-Redirect`` for htmx) to a safe ``next`` only; a
service's own ``auth/login.html`` replaces the default page. The JSON routes'
bodies are typed parameters, documented in the OpenAPI spec. A sign-in given
a ``session`` builder issues the session it builds for the verified account;
the builder never runs for a wrong password, and its refusal answers the same
401 as one, counts against the lockout and is recorded as a failed sign-in; a
built session naming another account is refused.

Measured peak RSS: 165 MB (run JSON ``peak_rss_mb``).
"""

import asyncio
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from hyperdjango.app import HyperApp
from hyperdjango.auth import permissions as permissions_module
from hyperdjango.auth.passwords import verify_password
from hyperdjango.auth.permissions import LoginField, PermissionChecker
from hyperdjango.auth.sessions import (
    InProcessLoginLockout,
    SessionAuth,
    build_session_data,
)
from hyperdjango.auth.signin import (
    SignInOutcome,
    mount_account_routes,
    register,
    sign_in,
    sign_out,
)
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.auth.validators import PasswordSubject, validate_password
from hyperdjango.database import Database, set_db
from hyperdjango.openapi import generate_openapi
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import SecurityEvent, SecurityLog, set_security_log
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "signin-kit-secret-6f2d19a4"
GOOD = "violet-harbour-lantern-47"
OTHER = "quartz-meadow-signal-83"


@dataclass(slots=True)
class OrderedLockout:
    """The in-process lockout, recording when it was asked."""

    inner: InProcessLoginLockout = field(default_factory=InProcessLoginLockout)
    trail: list[str] = field(default_factory=list)
    is_process_shared: bool = False
    is_async: bool = False

    async def ablocked(self, key: str, limit: int, window: float) -> bool:
        return self.inner.blocked(key, limit, window)

    async def arecord(self, key: str, window: float) -> None:
        self.inner.record(key, window)

    async def aadmit(self, key: str, limit: int, window: float) -> bool:
        self.trail.append("admit")
        return self.inner.admit(key, limit, window)

    async def aclear(self, key: str) -> None:
        self.inner.clear(key)


def _request(ip: str, cookie: str = "") -> Request:
    headers = {"cookie": cookie} if cookie else {}
    return Request(
        method="POST", path="/auth/login", headers=headers, scope={"client": (ip, 1)}
    )


async def _drain() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _account(
    db: Database, username: str, email: str = "", active: bool = True
) -> User:
    user = await PermissionChecker(db).create_user(username, GOOD, email=email)
    if not active:
        await PermissionChecker(db).set_active(user.id, False)
    return user


async def _lockout_first(db: Database, log: SecurityLog) -> None:
    lockout = OrderedLockout()
    auth = SessionAuth(secret=SECRET, max_login_attempts=2, login_lockout=lockout)
    await _account(db, "lk_amy")
    real = permissions_module.verify_password

    def recording(password: str, stored: str) -> bool:
        lockout.trail.append("verify")
        return real(password, stored)

    with mock.patch.object(permissions_module, "verify_password", recording):
        first = await sign_in(_request("10.1.0.1"), "lk_amy", "wrong", auth=auth)
        check("a wrong password is INVALID", first.outcome is SignInOutcome.INVALID)
        check(
            "the attempt is admitted before the password is verified",
            lockout.trail == ["admit", "verify"],
            str(lockout.trail),
        )
        await sign_in(_request("10.1.0.1"), "lk_amy", "wrong", auth=auth)
        lockout.trail.clear()
        locked = await sign_in(_request("10.1.0.1"), "lk_amy", GOOD, auth=auth)
    check("the third attempt is LOCKED", locked.outcome is SignInOutcome.LOCKED)
    check(
        "a locked address gets no password verification",
        lockout.trail == ["admit"],
        str(lockout.trail),
    )
    refusal = locked.refusal()
    check("LOCKED answers 429", refusal.status == 429, str(refusal.status))
    check(
        "with the lockout window as Retry-After",
        refusal.headers.get("retry-after") == "300",
        str(refusal.headers),
    )
    other = await sign_in(_request("10.1.0.2"), "lk_amy", GOOD, auth=auth)
    check("another address is not locked", other.ok)
    await _drain()
    hits = await log.get_by_event(SecurityEvent.RATE_LIMIT_HIT)
    check(
        "the lockout refusal is in the security log",
        any(r["ip_address"] == "10.1.0.1" for r in hits),
        str(hits),
    )
    failed = await log.get_by_event(SecurityEvent.LOGIN_FAILED)
    check(
        "both failures are in the security log",
        len([r for r in failed if r["ip_address"] == "10.1.0.1"]) == 2,
        str(failed),
    )


async def _one_verification_every_path(db: Database) -> None:
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    await _account(db, "cv_bea", email="bea@signin.test")
    await _account(db, "cv_cal", email="shared@signin.test")
    await _account(db, "cv_dee", email="shared@signin.test")
    await _account(db, "cv_eve", active=False)
    cases = [
        ("unknown username", "cv_nobody", GOOD, LoginField.USERNAME),
        ("wrong password", "cv_bea", "wrong", LoginField.USERNAME),
        ("inactive account", "cv_eve", GOOD, LoginField.USERNAME),
        ("empty name", "", GOOD, LoginField.USERNAME_OR_EMAIL),
        ("unknown email", "nobody@signin.test", GOOD, LoginField.EMAIL),
        ("email two accounts share", "shared@signin.test", GOOD, LoginField.EMAIL),
    ]
    for label, login, password, by in cases:
        calls: list[str] = []

        def counting(pw: str, stored: str, calls: list[str] = calls) -> bool:
            calls.append(stored)
            return verify_password(pw, stored)

        with mock.patch.object(permissions_module, "verify_password", counting):
            result = await sign_in(
                _request("10.2.0.1"), login, password, auth=auth, by=by
            )
        check(f"{label}: INVALID", result.outcome is SignInOutcome.INVALID)
        check(f"{label}: exactly one verification", len(calls) == 1, str(len(calls)))
        check(f"{label}: 401", result.refusal().status == 401)
    by_email = await sign_in(
        _request("10.2.0.1"), "bea@signin.test", GOOD, auth=auth, by=LoginField.EMAIL
    )
    check(
        "a unique email signs in",
        by_email.ok
        and by_email.user is not None
        and by_email.user.username == "cv_bea",
    )
    either = await sign_in(
        _request("10.2.0.1"), "cv_bea", GOOD, auth=auth, by=LoginField.USERNAME_OR_EMAIL
    )
    check("USERNAME_OR_EMAIL takes a username", either.ok)
    by_name_only = await sign_in(
        _request("10.2.0.1"), "bea@signin.test", GOOD, auth=auth
    )
    check("an email is not a username", by_name_only.outcome is SignInOutcome.INVALID)


async def _session_rotation(db: Database, log: SecurityLog) -> None:
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    user = await _account(db, "rot_fay")
    planted = auth.store.create({"planted": True})
    cookie = f"{auth.cookie_name}={auth._sign_session_id(planted)}"
    request = _request("10.3.0.1", cookie)
    result = await sign_in(request, "rot_fay", GOOD, auth=auth)
    check("signed in", result.ok and result.session is not None)
    check("the presented session is gone", auth.store.get(planted) is None)
    check(
        "the new session is another id",
        result.session is not None and result.session.session_id != planted,
    )
    response = result.apply(Response.json({}))
    set_cookie = response.headers.get("set-cookie", "")
    check(
        "the cookie is set",
        result.session is not None and result.session.cookie in set_cookie,
    )
    stored = auth.store.get(result.session.session_id) if result.session else None
    check(
        "the session names the account",
        stored is not None and stored["id"] == user.id,
    )
    check("the request is the account", request.user.id == user.id)
    signed_out = await sign_out(request, auth=auth)
    check("sign_out ended the session", signed_out.ended)
    check(
        "and the store no longer has it",
        result.session is not None
        and auth.store.get(result.session.session_id) is None,
    )
    await _drain()
    ok = await log.get_by_event(SecurityEvent.LOGIN_SUCCESS)
    check(
        "LOGIN_SUCCESS is in the security log", any(r["user_id"] == user.id for r in ok)
    )
    refused = await sign_in(_request("10.3.0.2"), "rot_fay", "wrong", auth=auth)
    try:
        refused.apply(Response.json({}))
        applied = True
    except ValueError:
        applied = False
    check("a refusal has no session to apply", not applied)


async def _session_builder(db: Database, log: SecurityLog) -> None:
    """A sign-in INTO something: the caller's builder decides the session."""
    lockout = OrderedLockout()
    auth = SessionAuth(secret=SECRET, max_login_attempts=5, login_lockout=lockout)
    user = await _account(db, "sb_hal")
    built_for: list[int] = []

    async def into_desk(account: User, conn: Database) -> dict[str, object]:
        built_for.append(account.id)
        return await build_session_data(
            account.id, conn, username=account.username, desk="blue"
        )

    async def not_here(account: User, conn: Database) -> None:
        built_for.append(account.id)
        return None

    async def someone_else(account: User, conn: Database) -> dict[str, object]:
        return await build_session_data(account.id + 1000, conn, username="x")

    result = await sign_in(
        _request("10.5.0.1"), "sb_hal", GOOD, auth=auth, session=into_desk
    )
    stored = auth.store.get(result.session.session_id) if result.session else None
    check(
        "the builder's session is the one issued",
        result.ok and stored is not None and stored["desk"] == "blue",
        str(stored),
    )
    check("it was built for the verified account", built_for == [user.id])

    refused = await sign_in(
        _request("10.5.0.2"), "sb_hal", GOOD, auth=auth, session=not_here
    )
    check(
        "a builder's None refuses exactly as a wrong password does",
        refused.outcome is SignInOutcome.INVALID
        and refused.session is None
        and refused.status() == 401
        and refused.detail() == "Invalid credentials",
    )
    wrong = await sign_in(
        _request("10.5.0.3"), "sb_hal", "wrong", auth=auth, session=not_here
    )
    check(
        "and a wrong password never reaches the builder",
        wrong.outcome is SignInOutcome.INVALID and built_for == [user.id, user.id],
        str(built_for),
    )
    for _ in range(4):
        await sign_in(_request("10.5.0.2"), "sb_hal", GOOD, auth=auth, session=not_here)
    locked = await sign_in(
        _request("10.5.0.2"), "sb_hal", GOOD, auth=auth, session=into_desk
    )
    check(
        "the builder's refusals count against the lockout",
        locked.outcome is SignInOutcome.LOCKED,
        str(locked.outcome),
    )
    await _drain()
    failed = await log.get_by_event(SecurityEvent.LOGIN_FAILED)
    check(
        "and are recorded as failed sign-ins",
        any(r["detail"] == "account may not sign in here" for r in failed),
    )
    try:
        await sign_in(
            _request("10.5.0.4"), "sb_hal", GOOD, auth=auth, session=someone_else
        )
        mismatched = ""
    except ValueError as exc:
        mismatched = str(exc)
    check(
        "a builder's session for another account is refused",
        "built a session for account" in mismatched,
        mismatched,
    )


async def _register_policy_only(db: Database) -> None:
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    result = await register(
        _request("10.4.0.1"), "reg_gus", GOOD, auth=auth, sign_in=False
    )
    check("registered without a session", result.ok and result.session is None)
    check("the account exists", await User.objects.filter(username="reg_gus").exists())


def _json_routes(db: Database) -> None:
    app = HyperApp(title="signin-kit")
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    app.use(auth)
    routes = mount_account_routes(app, auth=auth)
    check("routes are mounted under the prefix", routes.login == "/auth/login")
    spec = generate_openapi(app)
    for path, schema in (
        ("/auth/login", "SignInBody"),
        ("/auth/register", "RegisterBody"),
        ("/auth/password", "PasswordChangeBody"),
    ):
        body = spec["paths"][path]["post"].get("requestBody", {})
        check(
            f"{path} documents its body",
            schema in str(body),
            str(body)[:300],
        )
    client = TestClient(app)
    r = client.post("/auth/register", json={"username": "js_hal", "password": GOOD})
    check("register 201", r.status == 201, r.body[:200])
    check("register names the account", r.json().get("username") == "js_hal")
    r = TestClient(app).post(
        "/auth/register", json={"username": "js_hal", "password": GOOD}
    )
    check("a taken name is 409", r.status == 409, str(r.status))
    weak = "password123"
    expected = validate_password(weak, PasswordSubject(username="js_ivy"))
    r = TestClient(app).post(
        "/auth/register", json={"username": "js_ivy", "password": weak}
    )
    check(
        "a weak password is refused with exactly the policy's messages",
        r.status == 400 and r.json().get("errors", {}).get("password") == expected,
        r.body[:300],
    )
    r = TestClient(app).post("/auth/register", json={"password": GOOD})
    check(
        "a missing username is errors.username",
        r.status == 400 and "username" in r.json().get("errors", {}),
        r.body[:200],
    )
    r = TestClient(app).post(
        "/auth/login", json={"username": "js_hal", "password": "x"}
    )
    check("bad login 401", r.status == 401, str(r.status))
    other = TestClient(app)
    r = other.post("/auth/login", json={"username": "js_hal", "password": GOOD})
    check(
        "login 200",
        r.status == 200 and r.json().get("username") == "js_hal",
        r.body[:200],
    )
    r = client.post(
        "/auth/password", json={"current_password": "wrong", "new_password": OTHER}
    )
    check(
        "a wrong current password is errors.current_password",
        r.status == 400 and "current_password" in r.json().get("errors", {}),
        r.body[:200],
    )
    r = client.post(
        "/auth/password", json={"current_password": GOOD, "new_password": OTHER}
    )
    check("password change 200", r.status == 200, r.body[:200])
    r = other.post(
        "/auth/password", json={"current_password": OTHER, "new_password": GOOD}
    )
    check("the account's other session ended", r.status == 401, str(r.status))
    r = client.post(
        "/auth/password", json={"current_password": OTHER, "new_password": GOOD}
    )
    check("the changing session was kept", r.status == 200, r.body[:200])
    r = TestClient(app).post(
        "/auth/password", json={"current_password": GOOD, "new_password": OTHER}
    )
    check("anonymous password change 401", r.status == 401, str(r.status))
    r = client.post("/auth/logout", json={})
    check("logout 200", r.status == 200, str(r.status))
    r = client.post(
        "/auth/password", json={"current_password": GOOD, "new_password": OTHER}
    )
    check("a signed-out client is anonymous", r.status == 401, str(r.status))


def _routes_session_builder(db: Database) -> None:
    """mount_account_routes(session=...): the builder decides every session the
    routes issue, and an account it refuses is refused as a wrong password."""
    app = HyperApp(title="signin-kit-builder")
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    app.use(auth)
    refused: set[int] = set()
    built_for: list[str] = []

    async def unless_refused(account: User, conn: Database) -> dict[str, object] | None:
        built_for.append(account.username)
        if account.id in refused:
            return None
        return await build_session_data(account.id, conn, username=account.username)

    mount_account_routes(app, auth=auth, session=unless_refused)
    r = TestClient(app).post(
        "/auth/register", json={"username": "rb_kit", "password": GOOD}
    )
    check(
        "registration's session comes from the builder",
        r.status == 201 and built_for == ["rb_kit"],
        f"{r.status} {built_for}",
    )
    r = TestClient(app).post(
        "/auth/login", json={"username": "rb_kit", "password": GOOD}
    )
    check(
        "a sign-in the builder allows is 200",
        r.status == 200 and built_for == ["rb_kit", "rb_kit"],
        f"{r.status} {built_for}",
    )
    refused.add(int(r.json()["id"]))
    wrong = TestClient(app).post(
        "/auth/login", json={"username": "rb_kit", "password": "not-it"}
    )
    barred = TestClient(app).post(
        "/auth/login", json={"username": "rb_kit", "password": GOOD}
    )
    check(
        "an account the builder refuses is answered exactly as a wrong password",
        barred.status == wrong.status == 401 and barred.body == wrong.body,
        f"{barred.status} {barred.body[:120]} vs {wrong.status} {wrong.body[:120]}",
    )


def _form_routes(db: Database) -> None:
    app = HyperApp(title="signin-kit-forms")
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    app.use(auth)
    mount_account_routes(app, auth=auth, templates=True, redirect_to="/home")
    client = TestClient(app)
    r = client.get("/auth/login")
    page = r.text()
    check(
        "the default login page renders",
        r.status == 200 and "<form" in page,
        page[:200],
    )
    check("it posts to the login route", 'action="/auth/login"' in page)
    r = client.post(
        "/auth/register", data={"username": "fm_jo", "password": "password123"}
    )
    check("a refused registration re-renders 400", r.status == 400, str(r.status))
    check("with the policy's message", "common" in r.text().lower(), r.text()[:400])
    check("never echoing the password", "password123" not in r.text())
    r = client.post("/auth/register", data={"username": "fm_jo", "password": GOOD})
    check("registration redirects 303", r.status == 303, str(r.status))
    check("to redirect_to", r.headers.get("location") == "/home", str(r.headers))
    r = TestClient(app).post(
        "/auth/login", data={"username": "fm_jo", "password": "bad"}
    )
    check("a refused form login re-renders 401", r.status == 401, str(r.status))
    check("naming the refusal", "Invalid credentials" in r.text())
    r = TestClient(app).post(
        "/auth/login",
        data={"username": "fm_jo", "password": GOOD, "next": "/deep/page"},
    )
    check("a safe next is honoured", r.headers.get("location") == "/deep/page")
    r = TestClient(app).post(
        "/auth/login",
        data={"username": "fm_jo", "password": GOOD, "next": "//evil.example/"},
    )
    check("an unsafe next is not", r.headers.get("location") == "/home", str(r.headers))
    r = TestClient(app).post(
        "/auth/login",
        data={"username": "fm_jo", "password": GOOD},
        headers={"hx-request": "true"},
    )
    check(
        "htmx gets HX-Redirect",
        r.status == 200 and r.headers.get("HX-Redirect") == "/home",
        str(r.headers),
    )
    anon = TestClient(app).get("/auth/password")
    check("the password page sends the anonymous to sign in", anon.status == 303)
    r = client.get("/auth/password")
    check(
        "the password page renders for the account",
        r.status == 200 and "current_password" in r.text(),
    )
    r = client.post("/auth/logout", data={})
    check(
        "form logout redirects to the login page",
        r.headers.get("location") == "/auth/login",
    )

    def home_of(request: Request) -> str:
        return f"/home/{request.user.username}"

    homed = HyperApp(title="signin-kit-home")
    homed_auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    homed.use(homed_auth)
    mount_account_routes(
        homed, auth=homed_auth, templates=True, json=False, redirect_to=home_of
    )
    r = TestClient(homed).post(
        "/auth/login", data={"username": "fm_jo", "password": GOOD}
    )
    check(
        "a callable redirect_to answers for the signed-in account",
        r.headers.get("location") == "/home/fm_jo",
        str(r.headers),
    )
    r = TestClient(homed).post("/auth/register", data={"username": "fm_kit"})
    check(
        "a page showing one message still names the missing field",
        r.status == 400 and "password" in r.text().lower(),
        r.text()[:300],
    )


def _service_page(tmp: Path) -> None:
    (tmp / "auth").mkdir()
    (tmp / "auth" / "login.html").write_text(
        "SERVICE LOGIN {{ urls.login }} {{ csrf_field }} {{ error }}"
    )
    app = HyperApp(title="signin-kit-override", templates=str(tmp))
    auth = SessionAuth(secret=SECRET, max_login_attempts=0)
    app.use(auth)
    mount_account_routes(app, auth=auth, templates=True)
    r = TestClient(app).get("/auth/login")
    check(
        "a service's auth/login.html replaces the default page",
        r.text().startswith("SERVICE LOGIN /auth/login _csrf_token"),
        r.text()[:200],
    )
    r = TestClient(app).post(
        "/auth/login", data={"username": "nobody", "password": "x"}
    )
    check(
        "and renders the refusal",
        r.status == 401 and "Invalid credentials" in r.text(),
        r.text()[:200],
    )
    r = TestClient(app).get("/auth/register")
    check("a page the service does not own is the default", "<form" in r.text())


async def main() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    log = SecurityLog(db)
    await log.ensure_table()
    set_security_log(log)
    try:
        await ensure_rbac_tables(db)
        await _lockout_first(db, log)
        await _one_verification_every_path(db)
        await _session_rotation(db, log)
        await _session_builder(db, log)
        await _register_policy_only(db)
        _json_routes(db)
        _routes_session_builder(db)
        _form_routes(db)
        with tempfile.TemporaryDirectory(prefix="signin_kit_") as tmp:
            _service_page(Path(tmp))
    finally:
        set_security_log(None)
        set_db(None)
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
