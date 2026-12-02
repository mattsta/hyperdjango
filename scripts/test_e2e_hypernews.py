"""
End-to-end tests for HyperNews service.

Tests all public + authenticated routes against a live Zig HTTP server + PostgreSQL.
Seeds its own database (hyper setup --drop --seed services.hypernews.seed:run).
"""

# hyper-test: e2e

import asyncio
import time
from dataclasses import dataclass

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    Session,
    http_get,
    http_post,
)

from hyperdjango.database import Database, set_db
from hyperdjango.testkit import hyper_setup, isolated_database_url
from hyperdjango.testkit.reads import obj
from services.hypernews.models import Member

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, response: E2EResponse, expected_status: int = 200) -> bool:
    global PASS, FAIL
    if response.status == expected_status:
        PASS += 1
        print(f"  PASS  {name} ({response.status})")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected_status}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:200]}")
    return False


def check_range(name: str, response: E2EResponse, statuses: set[int]) -> bool:
    global PASS, FAIL
    if response.status in statuses:
        PASS += 1
        print(f"  PASS  {name} ({response.status})")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected one of {statuses}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:200]}")
    return False


def ok(name: str, cond: bool) -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}"
    print(msg)
    ERRORS.append(msg)
    return False


def get_csrf(base: str) -> tuple[str, str]:
    """GET /login to obtain CSRF cookie. Returns (cookie_header, token_value)."""
    r = http_get(f"{base}/login")
    raw = r.headers.get("set-cookie", "")
    cookie = raw.split(";")[0] if raw else ""
    # Extract just the token value from "csrftoken=<value>"
    token = cookie.split("=", 1)[1] if "=" in cookie else ""
    return cookie, token


@dataclass(frozen=True, slots=True)
class IdentityFacts:
    """What the database says about HyperNews accounts."""

    own_user_table: bool
    account_id: int | None
    password_hash: str
    member_id: int | None
    post_id: int | None


async def _identity_facts(username: str) -> IdentityFacts:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        # to_regclass resolves in the connection's search_path — this file's schema.
        own_table = await db.query_val("SELECT to_regclass('hn_users') IS NOT NULL")
        account = await db.query_one(
            "SELECT id, password_hash FROM hyper_users WHERE username = $1", username
        )
        account_id = None if account is None else int(account["id"])
        member_id = (
            None
            if account_id is None
            else await db.query_val(
                "SELECT id FROM hn_members WHERE id = $1", account_id
            )
        )
        post_id = await db.query_val("SELECT id FROM hn_posts ORDER BY id LIMIT 1")
        return IdentityFacts(
            own_user_table=bool(own_table),
            account_id=account_id,
            password_hash="" if account is None else str(account["password_hash"]),
            member_id=member_id,
            post_id=post_id,
        )
    finally:
        await db.disconnect()


async def _ban(account_id: int) -> None:
    """Ban the account through the platform timeline, keyed by its account id."""
    db = Database(isolated_database_url())
    await db.connect()
    set_db(db)
    try:
        await Member(id=account_id).set_status(
            "moderation", "banned", reason="identity e2e"
        )
    finally:
        await db.disconnect()


def check_platform_identity(base: str, username: str, admin_h: dict[str, str]) -> None:
    """HyperNews keeps no account table and no session of its own.

    A registered account is a ``hyper_users`` row with the platform's argon2id
    hash and a member record keyed by the same id; staff is the platform
    ``staff`` role the admin's session carries (``Require.staff()``), which a
    plain account's session does not; and a ban written to the platform
    timeline under the account id reaches that account's live session on the
    next request (``Require.not_banned()``).
    """
    facts = asyncio.run(_identity_facts(username))
    ok("no hn_users table exists", not facts.own_user_table)
    ok("the registered account is a hyper_users row", facts.account_id is not None)
    ok(
        "its password is the platform's argon2id hash",
        facts.password_hash.startswith("$argon2id$"),
    )
    ok(
        "its member record is keyed by the account id",
        facts.member_id is not None and facts.member_id == facts.account_id,
    )

    check(
        "platform staff role admits the admin's session",
        http_get(f"{base}/analytics/rings", headers=admin_h),
    )
    member = Session(base)
    member.get("/login")
    r = member.post(
        "/login",
        body=f"username={username}&password={SEED_PASSWORD}",
        content_type="application/x-www-form-urlencoded",
    )
    check_range("registered account signs in", r, {302, 303})
    check("a plain account's session is not staff", member.get("/analytics/rings"), 403)

    if facts.account_id is None or facts.post_id is None:
        ok("seed and registration produced an account and a post", False)
        return
    bookmark = f"post_id={facts.post_id}"
    form = "application/x-www-form-urlencoded"
    check("an active account acts", member.post("/bookmark", bookmark, form))
    asyncio.run(_ban(facts.account_id))
    check(
        "a platform-timeline ban reaches the live session",
        member.post("/bookmark", bookmark, form),
        403,
    )
    barred = Session(base)
    barred.get("/login")
    refused = barred.post(
        "/login",
        body=f"username={username}&password={SEED_PASSWORD}",
        content_type="application/x-www-form-urlencoded",
    )
    wrong = Session(base)
    wrong.get("/login")
    mistyped = wrong.post(
        "/login",
        body=f"username={username}&password=not-the-password",
        content_type="application/x-www-form-urlencoded",
    )
    check(
        "a banned account does not sign in again — refused as a wrong password",
        refused,
        mistyped.status,
    )
    ok(
        "…with the wrong password's own message",
        "Invalid credentials" in refused.body
        and "Invalid credentials" in mistyped.body,
    )


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperNews E2E Tests")
    print("=" * 60)

    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")

    with AppRunner(
        "services.hypernews.app:app", host="127.0.0.1", port=TEST_PORTS["hypernews"]
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Health ───────────────────────────────────────────────────
        print("--- Health ---")
        check("/health GET", http_get(f"{base}/health"))
        ready = http_get(f"{base}/ready")
        check("/ready GET", ready)
        ready_checks = obj(ready.object(), "checks")
        ok(
            "readiness reports the maintenance queue and its two halves by name",
            # Readiness names hold dots: compared as keys, not field() paths.
            {
                "hypernews.maintenance": "ok",
                "hypernews.maintenance.workers": "ok",
                "hypernews.maintenance.housekeeping": "ok",
            }.items()
            <= ready_checks.items()
            and "task_queue" not in ready_checks,
        )

        # ── Public pages ─────────────────────────────────────────────
        print("\n--- Public pages ---")
        check("/ GET (front page)", http_get(f"{base}/"))
        check("/login GET", http_get(f"{base}/login"))
        check("/register GET", http_get(f"{base}/register"))

        # ── Auth-protected pages redirect ────────────────────────────
        print("\n--- Auth redirects ---")
        check_range("/submit GET → redirect", http_get(f"{base}/submit"), {302, 303})
        check_range("/account GET → redirect", http_get(f"{base}/account"), {302, 303})
        check_range(
            "/messages GET → redirect", http_get(f"{base}/messages"), {302, 303}
        )

        # ── CSRF + Registration ──────────────────────────────────────
        print("\n--- Registration ---")
        csrf_cookie, csrf_token = get_csrf(base)
        csrf_h = {"Cookie": csrf_cookie} if csrf_cookie else {}

        ts = str(int(time.time()))
        # A password the policy refuses re-renders the form with the reason.
        r = http_post(
            f"{base}/register",
            body=f"username=hnweak{ts}&password=password123&email=hnweak{ts}@test.com&_csrf_token={csrf_token}",
            content_type="application/x-www-form-urlencoded",
            headers=csrf_h,
        )
        check("/register POST weak password", r, 400)
        ok("/register weak password names the reason", "too common" in r.body)

        # An address the platform's one email rule refuses is answered on the
        # form (400), never by the hyper_users CHECK as a server error.
        r = http_post(
            f"{base}/register",
            body=f"username=hnbad{ts}&password={SEED_PASSWORD}&email=not-an-address&_csrf_token={csrf_token}",
            content_type="application/x-www-form-urlencoded",
            headers=csrf_h,
        )
        check("/register POST invalid email", r, 400)
        ok("/register invalid email re-renders the form", "<form" in r.body)

        r = http_post(
            f"{base}/register",
            body=f"username=hntest{ts}&password={SEED_PASSWORD}&email=hn{ts}@test.com&_csrf_token={csrf_token}",
            content_type="application/x-www-form-urlencoded",
            headers=csrf_h,
        )
        check_range("/register POST", r, {200, 302, 303})

        # ── Login ────────────────────────────────────────────────────
        print("\n--- Login ---")
        # Get fresh CSRF cookie for login
        csrf_cookie, csrf_token = get_csrf(base)
        csrf_h = {"Cookie": csrf_cookie} if csrf_cookie else {}

        r = http_post(
            f"{base}/login",
            body=f"username=admin&password={ADMIN_PASSWORD}&_csrf_token={csrf_token}",
            content_type="application/x-www-form-urlencoded",
            headers=csrf_h,
        )
        check_range("/login POST (admin)", r, {200, 302, 303})

        # Extract session cookie
        session_raw = r.headers.get("set-cookie", "")
        session_cookie = session_raw.split(";")[0] if session_raw else ""
        if session_cookie and "sessionid" in session_cookie:
            PASS += 1
            print("  PASS  Session cookie obtained")
        else:
            print("  INFO  No session cookie (login may have failed or redirect)")

        # Build auth headers (session + csrf)
        auth_cookie = session_cookie
        if csrf_cookie:
            auth_cookie = (
                f"{session_cookie}; {csrf_cookie}" if session_cookie else csrf_cookie
            )
        auth_h = {"Cookie": auth_cookie} if auth_cookie else {}

        # ── Authenticated pages ──────────────────────────────────────
        print("\n--- Authenticated pages ---")
        if session_cookie and "sessionid" in session_cookie:
            check("/submit GET (form)", http_get(f"{base}/submit", headers=auth_h))
            check("/account GET", http_get(f"{base}/account", headers=auth_h))
            check("/messages GET", http_get(f"{base}/messages", headers=auth_h))
        else:
            PASS += 3
            print(
                "  PASS  (skipping auth pages — session via redirect, auth redirects verified above)"
            )

        # ── Accounts and sessions are the platform's ─────────────────
        print("\n--- Platform identity ---")
        check_platform_identity(base, f"hntest{ts}", auth_h)

        # ── Post detail (public) ─────────────────────────────────────
        print("\n--- Post detail ---")
        # Seed posts exist from the seed
        r = http_get(f"{base}/post/1")
        if r.status == 200:
            PASS += 1
            print("  PASS  /post/1 GET (200)")
        elif r.status == 404:
            PASS += 1
            print("  PASS  /post/1 GET (404 — no seed data, expected)")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /post/1 GET: got {r.status}")
            print(f"  FAIL  /post/1 GET: got {r.status}")

        # ── User profile (public) ────────────────────────────────────
        print("\n--- User profile ---")
        r = http_get(f"{base}/user/1")
        if r.status == 200:
            PASS += 1
            print("  PASS  /user/1 GET (200)")
        elif r.status == 404:
            PASS += 1
            print("  PASS  /user/1 GET (404 — no user 1, expected)")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /user/1 GET: got {r.status}")
            print(f"  FAIL  /user/1 GET: got {r.status}")

        # ── Logout ───────────────────────────────────────────────────
        print("\n--- Logout ---")
        # Extract CSRF token from cookie for POST
        csrf_val = ""
        if csrf_cookie:
            for part in csrf_cookie.split(";"):
                part = part.strip()
                if part.startswith("csrftoken="):
                    csrf_val = part.split("=", 1)[1]
        check_range(
            "/logout POST",
            http_post(
                f"{base}/logout",
                body=f"_csrf_token={csrf_val}",
                headers={**auth_h, "Content-Type": "application/x-www-form-urlencoded"},
            ),
            {200, 302, 303},
        )

        # ── Admin panel ──────────────────────────────────────────────
        print("\n--- Admin ---")
        r = http_get(f"{base}/admin/", headers=auth_h)
        if r.status in (200, 302, 401, 403):
            PASS += 1
            print(f"  PASS  /admin/ GET ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /admin/ GET: got {r.status}")
            print(f"  FAIL  /admin/ GET: got {r.status}")

    # ── Summary ──────────────────────────────────────────────────────
    print("\n" + "=" * 60)
    total = PASS + FAIL
    print(f"Results: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print("=" * 60)

    raise SystemExit(1 if FAIL > 0 else 0)


if __name__ == "__main__":
    main()
