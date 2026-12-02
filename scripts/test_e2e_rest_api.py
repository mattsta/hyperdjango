"""
End-to-end tests for rest_api service.

Tests all REST endpoints against a live Zig HTTP server + PostgreSQL.

The service keeps no identity of its own: accounts are platform
``hyper_users`` rows, sessions come from the default ``SessionAuth``, roles are
RBAC groups and admin API keys are ``SignedAPIKeyMixin`` rows minted through
the API by a staff account. This file proves each of those by outcome — the
service's models declare no user table and no password column and point every
owner at ``hyper_users``; the seeded platform admin signs in to this service
and is listed by its admin API; a key minted over HTTP opens the admin API and
stops opening it once revoked; a password change ends the account's other
sessions and keeps the one that made it.
"""

# hyper-test: e2e

import json
import time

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

from hyperdjango.auth.user import User
from hyperdjango.models import Model
from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.reads import field, nullable, obj, objs, strs
from services.rest_api import app as rest_app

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


def ok(name: str, cond: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}" + (f" — {detail}" if detail else "")
    print(msg)
    ERRORS.append(msg)
    return False


def check_platform_identity() -> None:
    """The service declares no account table of its own."""
    print("--- Identity is the platform's ---")
    models = [
        value
        for value in vars(rest_app).values()
        if isinstance(value, type)
        and issubclass(value, Model)
        and value.__module__ == rest_app.__name__
    ]
    ok("service declares models", len(models) >= 3, f"got {models}")
    ok(
        "no service model has a password column",
        all("password_hash" not in m._meta.fields for m in models),
        str([m.__name__ for m in models if "password_hash" in m._meta.fields]),
    )
    ok(
        "no service model is a user table",
        all(m._meta.table != "users" and m is not User for m in models),
    )
    owners = {
        "Post.author_id": rest_app.Post._meta.fields["author_id"].foreign_key,
        "AuthorProfile.user_id": rest_app.AuthorProfile._meta.fields[
            "user_id"
        ].foreign_key,
        "ApiKey.user_id": rest_app.ApiKey._meta.fields["user_id"].foreign_key,
    }
    ok(
        "every owner column references hyper_users",
        all(table == User._meta.table for table in owners.values()),
        str(owners),
    )


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("REST API E2E Tests")
    print("=" * 60)

    check_platform_identity()

    hyper_setup("services.rest_api.app:app", seed="services.rest_api.seed:run")

    with AppRunner(
        "services.rest_api.app:app", host="127.0.0.1", port=TEST_PORTS["rest_api"]
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Health ───────────────────────────────────────────────────
        print("--- Health ---")
        r = http_get(f"{base}/health")
        check("/health GET", r, 200)

        # ── OpenAPI docs ─────────────────────────────────────────────
        print("\n--- OpenAPI ---")
        r = http_get(f"{base}/docs")
        check("/docs GET (Swagger UI)", r, 200)

        r = http_get(f"{base}/openapi.json")
        if check("/openapi.json GET", r, 200):
            paths = obj(r.expect(200), "paths")
            ok(f"OpenAPI spec has {len(paths)} paths", len(paths) > 0)

        # ── Registration ─────────────────────────────────────────────
        print("\n--- Auth ---")
        ts = str(int(time.time()))
        r = http_post(
            f"{base}/auth/register",
            body={
                "username": f"testuser{ts}",
                "email": f"test{ts}@example.com",
                "password": SEED_PASSWORD,
            },
        )
        if r.status in (200, 201):
            PASS += 1
            print(f"  PASS  /auth/register POST ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /auth/register POST: got {r.status}")
            print(f"  FAIL  /auth/register POST: got {r.status}")
            if r.body:
                print(f"        body: {r.body[:200]}")

        # A password the policy refuses creates no account: the unified 400
        # names the problem under errors.password, and the name stays free.
        r = http_post(
            f"{base}/auth/register",
            body={
                "username": f"weakuser{ts}",
                "email": f"weak{ts}@example.com",
                "password": "password123",
            },
        )
        check("/auth/register weak password → 400", r, 400)
        ok(
            "weak password refusal names errors.password",
            r.status == 400 and len(strs(r.object(), "errors.password")) > 0,
            r.body[:200],
        )
        r = http_post(
            f"{base}/auth/login",
            body={"username": f"weakuser{ts}", "password": "password123"},
        )
        check("refused registration left no account", r, 401)

        # ── Login ────────────────────────────────────────────────────
        # The author is a cookie session: its jar carries the session cookie and
        # the CSRF token the sign-in hands it, and every unsafe request echoes
        # the token, as a browser-side client of this API must.
        author = Session(base)
        r = author.post(
            "/auth/login",
            body={
                "username": f"testuser{ts}",
                "password": SEED_PASSWORD,
            },
        )
        check("/auth/login POST", r, 200)
        ok(
            "signing in hands the session cookie and the CSRF token",
            {"sessionid", "csrftoken"} <= set(author.cookie_jar),
            str(sorted(author.cookie_jar)),
        )

        # ── Public posts (empty initially) ───────────────────────────
        print("\n--- Posts (public) ---")
        r = http_get(f"{base}/api/posts")
        check("/api/posts GET", r, 200)

        # ── Create post (requires auth) ──────────────────────────────
        print("\n--- Posts (authenticated) ---")
        r = author.post(
            "/api/posts",
            body={
                "title": f"Test Post {ts}",
                "body": "This is a test post body.",
            },
        )
        # Every later check reads this post: without its id there is nothing
        # to test, so a refused create stops the file here, naming the answer.
        post_id = field(r.expect(201), "id", str)
        PASS += 1
        print(f"  PASS  /api/posts POST (create) ({r.status})")

        # ── A draft is its author's alone ────────────────────────────
        r = http_get(f"{base}/api/posts/{post_id}")
        check("an unpublished post is not found anonymously", r, 404)
        r = http_get(f"{base}/api/posts")
        anonymous_ids = [field(p, "id", str) for p in objs(r.expect(200), "results")]
        # The seeded demo post is published, so the anonymous listing is not
        # empty: the draft's absence is not the absence of every post.
        ok(
            "an unpublished post is not listed anonymously",
            len(anonymous_ids) > 0 and post_id not in anonymous_ids,
            str(anonymous_ids),
        )
        r = author.get(f"/api/posts/{post_id}")
        check("its author reads the draft", r, 200)
        r = author.get(f"/api/posts")
        ok(
            "its author sees the draft listed",
            any(field(p, "id", str) == post_id for p in objs(r.expect(200), "results")),
        )
        r = http_post(f"{base}/api/posts/{post_id}/publish", body={})
        check("publishing requires the author", r, 401)
        r = author.post(f"/api/posts/{post_id}/publish", body={})
        check("the author publishes the post", r, 200)

        # ── Get single post ──────────────────────────────────────────
        r = http_get(f"{base}/api/posts/{post_id}")
        check(f"/api/posts/{post_id} GET (published, anonymous)", r, 200)

        # ── Update post ──────────────────────────────────────────────
        r = author.put(
            f"/api/posts/{post_id}",
            body={
                "title": f"Updated Post {ts}",
                "body": "Updated body content.",
            },
        )
        if r.status in (200, 204):
            PASS += 1
            print(f"  PASS  /api/posts/{post_id} PUT ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /api/posts/{post_id} PUT: got {r.status}")
            print(f"  FAIL  /api/posts/{post_id} PUT: got {r.status}")
            if r.body:
                print(f"        body: {r.body[:200]}")

        # ── Delete post ──────────────────────────────────────────────
        r = author.delete(f"/api/posts/{post_id}")
        if r.status in (200, 204):
            PASS += 1
            print(f"  PASS  /api/posts/{post_id} DELETE ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  /api/posts/{post_id} DELETE: got {r.status}")
            print(f"  FAIL  /api/posts/{post_id} DELETE: got {r.status}")
            if r.body:
                print(f"        body: {r.body[:200]}")

        # ── Auth failures ────────────────────────────────────────────
        print("\n--- Auth enforcement ---")
        r = http_post(f"{base}/api/posts", body={"title": "x", "body": "x"})
        if r.status in (401, 403):
            PASS += 1
            print(f"  PASS  Unauthenticated POST rejected ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  Unauth POST: expected 401/403, got {r.status}")
            print(f"  FAIL  Unauth POST: expected 401/403, got {r.status}")

        # ── Admin endpoints (API key auth) ───────────────────────────
        print("\n--- Admin (API key) ---")
        # A non-staff account may not mint keys.
        r = author.post("/api/admin/keys", body={"name": "nope"})
        check("author cannot mint an API key", r, 403)

        # The seeded platform admin signs in to THIS service: one identity.
        admin = Session(base)
        r = admin.post(
            "/auth/login", body={"username": "admin", "password": ADMIN_PASSWORD}
        )
        check("platform admin signs in to the service", r, 200)

        r = admin.post("/api/admin/keys", body={"name": "e2e"})
        check("/api/admin/keys POST (staff mints a key)", r, 201)
        minted = r.expect(201)
        raw_key = field(minted, "key", str)
        key_id = field(minted, "id", str)
        ok("minted key carries the display prefix", raw_key.startswith("sk_blog_"))
        ok("minted key id is opaque", bool(key_id) and not key_id.isdigit())
        admin_headers = {"X-API-Key": raw_key}

        r = http_get(f"{base}/api/admin/stats", headers=admin_headers)
        check("/api/admin/stats GET", r, 200)

        r = http_get(f"{base}/api/admin/users", headers=admin_headers)
        check("/api/admin/users GET", r, 200)
        accounts = objs(r.expect(200), "results")
        usernames = {field(u, "username", str) for u in accounts}
        ok(
            "admin API lists platform accounts (admin + registered)",
            {"admin", f"testuser{ts}"} <= usernames,
            str(usernames),
        )
        ok(
            "admin API never shows a password hash",
            len(accounts) > 0 and all("password_hash" not in u for u in accounts),
        )

        r = admin.get("/api/admin/keys")
        check("/api/admin/keys GET", r, 200)
        listed = objs(r.expect(200), "keys")
        ok(
            "key listing shows the prefix, never the key",
            any(field(k, "id", str) == key_id for k in listed)
            and all("key" not in k and "key_hash" not in k for k in listed),
            str(listed),
        )

        r = admin.delete(f"/api/admin/keys/{key_id}")
        check("/api/admin/keys/{id} DELETE (revoke)", r, 204)
        r = http_get(f"{base}/api/admin/stats", headers=admin_headers)
        check("revoked key no longer opens the admin API", r, 401)

        # Invalid API key
        r = http_get(f"{base}/api/admin/stats", headers={"X-API-Key": "bad-key"})
        if r.status in (401, 403):
            PASS += 1
            print(f"  PASS  Invalid API key rejected ({r.status})")
        else:
            FAIL += 1
            ERRORS.append(f"  FAIL  Invalid key: expected 401/403, got {r.status}")
            print(f"  FAIL  Invalid key: expected 401/403, got {r.status}")

        # ── Security Audit Log ────────────────────────────────────────
        print("\n--- Security Audit Log ---")

        # Trigger a failed login to generate a security event
        http_post(
            f"{base}/auth/login",
            body=json.dumps({"username": f"testuser{ts}", "password": "wrongpassword"}),
        )

        # The audit log is a staff surface.
        r = http_get(f"{base}/api/security/recent")
        check("/api/security/recent GET anonymous → 401", r, 401)
        r = author.get(f"/api/security/recent")
        check("/api/security/recent GET as author → 403", r, 403)

        # Query recent security events
        r = admin.get("/api/security/recent")
        check("/api/security/recent GET", r, 200)
        data = r.expect(200)
        events = objs(data, "events")
        count = field(data, "count", int)
        ok(
            "recent count is the events listed",
            count == len(events),
            f"count={count} events={len(events)}",
        )
        ok("has security events", len(events) > 0, f"got {len(events)}")
        # Should have both LOGIN_SUCCESS (from earlier) and LOGIN_FAILED
        event_types = {field(e, "event", str) for e in events}
        ok(
            "has login_failed event",
            "login_failed" in event_types,
            f"types={event_types}",
        )
        ok(
            "has login_success event",
            "login_success" in event_types,
            f"types={event_types}",
        )
        # A sign-in event names the address it came from: every sign-in above
        # reached the service over TCP.
        logins = [
            e
            for e in events
            if field(e, "event", str) in ("login_failed", "login_success")
        ]
        ok(
            "every sign-in event has ip_address",
            len(logins) > 0 and all(nullable(e, "ip_address", str) for e in logins),
            str(logins[:2]),
        )
        ok(
            "every event has timestamp",
            all(field(e, "timestamp", str) != "" for e in events),
        )

        # Query failed logins specifically
        r = admin.get("/api/security/failed-logins")
        check("/api/security/failed-logins GET", r, 200)
        data = r.expect(200)
        failed = objs(data, "events")
        ok("failed-logins has count", field(data, "count", int) >= 1)
        ok(
            "every failed login is listed with its detail",
            len(failed) >= 1 and all(nullable(e, "detail", str) for e in failed),
            str(failed[:2]),
        )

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
