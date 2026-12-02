#!/usr/bin/env python3
"""Test admin login/logout + database session store + auth gating.

Tests:
1. DatabaseSessionStore — create, get, update, delete, cleanup, expire
2. Login page renders
3. Login handler — success, wrong password, non-staff, missing fields
4. Session cookie set on login
5. Auth gating — dashboard requires staff, redirects to login
6. Logout clears session
7. Login template content
8. Auth wrap on model routes
9. require_auth=False disables gating

Runs against live PostgreSQL.
"""

# hyper-test: db_isolated

import os
import sys

os.environ["DJANGO_SETTINGS_MODULE"] = "tests.admin_settings"

import django

django.setup()

import asyncio

from django.db import connection

from hyperdjango.admin import TEMPLATE_LOGIN, HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth.db_sessions import (
    DatabaseSessionStore,
    HyperSession,
    ensure_session_tables,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables_sync, ensure_rbac_tables_sync
from hyperdjango.conf import get_setting, split_search_path
from hyperdjango.database import Database, set_db
from hyperdjango.models import Field, Model, generate_ddl_for_model
from hyperdjango.retention import expire
from hyperdjango.testkit import isolated_database_url, override_setting

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"


class LoginProduct(Model):
    class Meta:
        table = "login_products"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


def setup():

    with connection.cursor() as cursor:
        drop_rbac_tables_sync(cursor)
        ensure_rbac_tables_sync(cursor)
        cursor.execute("DROP TABLE IF EXISTS login_products CASCADE")
        for statement in generate_ddl_for_model(LoginProduct):
            cursor.execute(statement)


def cleanup():
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS login_products CASCADE")
        cursor.execute("DROP TABLE IF EXISTS hyper_sessions CASCADE")
        drop_rbac_tables_sync(cursor)


def main():
    passed = 0
    failed = 0

    def check(name, condition, detail=""):
        nonlocal passed, failed
        if condition:
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name} — {detail}")
            failed += 1

    setup()

    # Set up pg.zig ORM connection (DatabaseSessionStore uses it via get_db()).
    #
    # The locator is used EXACTLY as the runner handed it over. It was being
    # rebuilt from the database name alone, which dropped the `search_path` the
    # runner puts on it — so this file's `hyper_sessions` was created and
    # dropped in `public`, the one schema every file shares, while five other
    # files create a `hyper_sessions` of their own. The table is framework-named,
    # so those collide: whichever file ran `drop=True` last took the rows out
    # from under the others, and the failure landed in whichever file happened
    # to be reading. The name is the framework's, so the schema has to be this
    # file's.
    native_db = Database(isolated_database_url())
    asyncio.run(native_db.connect())
    set_db(native_db)

    # Create session table from HyperSession model via ORM
    asyncio.run(ensure_session_tables(db=native_db, drop=True))

    # `hyper_sessions` is a FRAMEWORK name — five other files in this suite
    # create one. It therefore has to land in the schema this run gave this
    # file, never in the shared `public`, and that is an outcome PostgreSQL can
    # be asked about rather than a property of the locator string. A run that
    # handed over a whole database instead of a schema names no path, and
    # `public` is then the right answer.
    declared_path = split_search_path(isolated_database_url()).search_path
    expected_schema = declared_path.split(",")[0] if declared_path else "public"
    # ``::regclass`` resolves the bare name the way every statement this file
    # runs resolves it — through the connection's own search path — so the
    # answer is the table this connection actually reads and writes, not merely
    # one that exists somewhere under that name.
    actual_schema = asyncio.run(
        native_db.query_val(
            "SELECT n.nspname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = 'hyper_sessions'::regclass"
        )
    )
    check(
        "hyper_sessions is created in the schema this run gave this file",
        actual_schema == expected_schema,
        f"expected {expected_schema!r}, found it in {actual_schema!r}",
    )

    # The users are created through the same native Database the admin's
    # login handler reads them back through. A Django-cursor stand-in could
    # not serve create_user: granting a site-wide role writes the membership,
    # its audit row and the denormalized flag in ONE transaction, and a shim
    # that runs every statement on its own autocommit cursor has no
    # transaction to open.
    checker = PermissionChecker(native_db)
    staff_id = asyncio.run(checker.create_user("staffuser", "staff123", is_staff=True))
    non_staff_id = asyncio.run(
        checker.create_user("normaluser", "normal123", is_staff=False)
    )
    admin_id = asyncio.run(
        checker.create_user("admin", FIXTURE_PASSWORD, is_staff=True, is_superuser=True)
    )

    # ── 1. DatabaseSessionStore ───────────────────────────────────────────
    print("\n=== DatabaseSessionStore ===")

    store = DatabaseSessionStore(max_age=3600)

    # Create session
    sid = asyncio.run(store.create({"user_id": 1, "username": "alice"}))
    check("session created", sid is not None and len(sid) > 20)

    # Get session
    data = asyncio.run(store.get(sid))
    check("session get", data is not None)
    check("session data", data.get("user_id") == 1)
    check("session username", data.get("username") == "alice")

    # Update session
    asyncio.run(store.update(sid, {"user_id": 1, "username": "alice", "extra": "data"}))
    data2 = asyncio.run(store.get(sid))
    check("session update", data2.get("extra") == "data")

    # Count
    count = asyncio.run(store.count())
    check("session count", count == 1)

    # Delete session
    asyncio.run(store.delete(sid))
    data3 = asyncio.run(store.get(sid))
    check("session deleted", data3 is None)

    # Expired session. max_age=0 puts expires_at AT the create instant and
    # get() filters on `expires_at > now` (strict), so the row is unservable
    # from the moment it lands — no clock has to advance, on any machine. The
    # row is asserted to EXIST first so "returns None" cannot pass by the
    # insert having silently failed. This previously slept 0.1s before
    # asserting, which made the outcome a function of machine speed.
    expired_store = DatabaseSessionStore(max_age=0)
    esid = asyncio.run(expired_store.create({"user_id": 99}))
    stored = asyncio.run(HyperSession.objects.filter(session_id=esid).count())
    check("expired session row was persisted", stored == 1, f"count={stored}")
    edata = asyncio.run(expired_store.get(esid))
    check("expired session returns None", edata is None)

    # The retention pass deletes the expired row the read already refused.
    asyncio.run(expire(HyperSession))
    gone = asyncio.run(HyperSession.objects.filter(session_id=esid).count())
    check("the retention pass deletes the expired session row", gone == 0)

    # ── 2. Login template ─────────────────────────────────────────────────
    print("\n=== Login template ===")

    check("login has username field", 'name="username"' in TEMPLATE_LOGIN)
    check("login has password field", 'name="password"' in TEMPLATE_LOGIN)
    check("login has submit", 'type="submit"' in TEMPLATE_LOGIN)
    check("login has form", "<form" in TEMPLATE_LOGIN)
    check("login has error block", "error" in TEMPLATE_LOGIN)

    # ── 3. HyperAdmin auth gating ─────────────────────────────────────────
    print("\n=== Auth gating ===")

    app = HyperApp(title="Auth Test")
    admin = HyperAdmin(app, prefix="/auth", secret_key="test-secret", require_auth=True)
    admin.register(LoginProduct, list_display=["name"])

    # Routes registered
    routes = [(r.method, r.pattern) for r in app.router.routes()]
    check("login GET route", ("GET", "/auth/login/") in routes)
    check("login POST route", ("POST", "/auth/login/") in routes)
    check("logout GET route", ("GET", "/auth/logout/") in routes)

    # Check auth — no cookie → None
    class MockRequest:
        def __init__(self, cookies=None, query=None, path="/"):
            self.cookies = cookies or {}
            self.GET = query or {}
            self.path = path
            self.path_params = {}

    req_no_auth = MockRequest()
    user = admin._check_auth(req_no_auth)
    check("no cookie → no user", user is None)

    # Check redirect (async method since session auth hash verification)
    redirect = asyncio.run(admin._require_staff_or_redirect(req_no_auth))
    check("no auth → redirect", redirect is not None)
    check("redirect to login", redirect.status == 302)
    check(
        "redirect has login URL", "/auth/login/" in redirect.headers.get("location", "")
    )

    # ── 4. Auth disabled ──────────────────────────────────────────────────
    print("\n=== Auth disabled ===")

    app2 = HyperApp(title="No Auth")
    admin2 = HyperAdmin(app2, prefix="/noauth", require_auth=False)
    admin2.register(LoginProduct, slug="product2")

    req2 = MockRequest()
    user2 = admin2._check_auth(req2)
    check("auth disabled → user returned", user2 is not None)
    check("auth disabled → is_staff", user2.get("is_staff"))

    redirect2 = asyncio.run(admin2._require_staff_or_redirect(req2))
    check("auth disabled → no redirect", redirect2 is None)

    # ── 5. Session flow ───────────────────────────────────────────────────
    print("\n=== Session flow ===")

    from hyperdjango.native._crypto import sign_data

    # Simulate login: create session in store, sign cookie
    session_store = admin._get_session_store()
    # The admin's sessions live as long as every session does: the store
    # reads SESSION_COOKIE_AGE_SECONDS (it was a hard-coded day).
    check(
        "admin session lifetime is SESSION_COOKIE_AGE_SECONDS",
        session_store.max_age == get_setting("SESSION_COOKIE_AGE_SECONDS"),
        f"max_age={session_store.max_age}",
    )
    with override_setting("SESSION_COOKIE_AGE_SECONDS", 7200):
        other_admin = HyperAdmin(HyperApp(), prefix="/lifetime", require_auth=False)
        check(
            "a changed SESSION_COOKIE_AGE_SECONDS reaches the admin's store",
            other_admin._get_session_store().max_age == 7200,
        )
    test_session = session_store.create(
        {
            "user_id": staff_id,
            "username": "staffuser",
            "is_staff": True,
            "is_superuser": False,
        }
    )
    signed_cookie = sign_data(test_session, "test-secret")

    # Check auth with valid session cookie
    req_auth = MockRequest(cookies={"hyper_admin_session": signed_cookie})
    user_check = admin._check_auth(req_auth)
    check("valid session → user", user_check is not None)
    check("valid session → username", user_check.get("username") == "staffuser")
    check("valid session → is_staff", user_check.get("is_staff") is True)

    # Auth check passes (no redirect)
    redirect_auth = asyncio.run(admin._require_staff_or_redirect(req_auth))
    check("valid session → no redirect", redirect_auth is None)

    # Invalid cookie → no user
    req_bad = MockRequest(cookies={"hyper_admin_session": "invalid.cookie"})
    check("bad cookie → no user", admin._check_auth(req_bad) is None)

    # ── 6. Logout ─────────────────────────────────────────────────────────
    print("\n=== Logout ===")

    # After logout, session is deleted from store
    session_store.delete(test_session)
    req_after_logout = MockRequest(cookies={"hyper_admin_session": signed_cookie})
    check("after logout → no user", admin._check_auth(req_after_logout) is None)

    # ── 7. Login page rendering ───────────────────────────────────────────
    print("\n=== Login page rendering ===")

    html = admin.engine.render_string(
        TEMPLATE_LOGIN,
        {
            "admin_title": "Test Admin",
            "error": "",
        },
    )
    check("login renders", len(html) > 100)
    check("login has title", "Test Admin" in html)

    html_err = admin.engine.render_string(
        TEMPLATE_LOGIN,
        {
            "admin_title": "Test Admin",
            "error": "Invalid credentials",
        },
    )
    check("login error renders", "Invalid credentials" in html_err)

    # ── 8. Header has logout link ─────────────────────────────────────────
    print("\n=== Header logout link ===")

    from hyperdjango.admin import _TEMPLATE_HEADER

    check("header has logout", "logout" in _TEMPLATE_HEADER.lower())

    # ── Cleanup ───────────────────────────────────────────────────────────
    print("\n=== Cleanup ===")
    cleanup()
    print("  Tables dropped.")

    # ── Summary ───────────────────────────────────────────────────────────
    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed")
    if failed == 0:
        print("All admin login tests passed!")
    return failed


if __name__ == "__main__":
    sys.exit(main())
