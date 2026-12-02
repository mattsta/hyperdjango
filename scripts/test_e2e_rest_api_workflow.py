"""
Deep workflow tests for REST API: full CRUD + edge cases.

Register → Login → Profile → Create posts → List → Get → Update → Verify →
Delete → Verify gone → Ownership → Error responses → Admin API (a key minted
through the API by the seeded staff admin) → Password change (the other
sessions end, the changing one is kept) → Logout.
"""

# hyper-test: e2e

import time

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_get,
)

from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.reads import field, obj, objs, strs

PASS = 0
FAIL = 0
ERRORS: list[str] = []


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


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("REST API Deep Workflow Tests")
    print("=" * 60)

    hyper_setup("services.rest_api.app:app", seed="services.rest_api.seed:run")

    with AppRunner(
        "services.rest_api.app:app",
        host="127.0.0.1",
        port=TEST_PORTS["rest_api_workflow"],
    ) as runner:
        base = runner.url()
        ts = str(int(time.time()))

        # ── 1. Register user A ───────────────────────────────────────
        print("\n--- 1. Register user A ---")
        s1 = Session(base)
        r = s1.post(
            "/auth/register",
            body={
                "username": f"userA{ts}",
                "email": f"a{ts}@test.com",
                "password": SEED_PASSWORD,
            },
        )
        ok("User A registration", r.status == 201)
        ok("Registration returns username", f"userA{ts}" in r.body)

        # Login user A
        r = s1.post(
            "/auth/login",
            body={
                "username": f"userA{ts}",
                "password": SEED_PASSWORD,
            },
        )
        ok("User A login", r.status == 200)
        ok("Login sets session cookie", "sessionid" in s1.cookie_jar)

        # ── 2. Register user B ───────────────────────────────────────
        print("\n--- 2. Register user B ---")
        s2 = Session(base)
        r = s2.post(
            "/auth/register",
            body={
                "username": f"userB{ts}",
                "email": f"b{ts}@test.com",
                "password": SEED_PASSWORD,
            },
        )
        ok("User B registration", r.status == 201)
        r = s2.post(
            "/auth/login",
            body={
                "username": f"userB{ts}",
                "password": SEED_PASSWORD,
            },
        )
        ok("User B login", r.status == 200)

        # ── 2b. Profile: the platform account plus the blog's profile ─
        print("\n--- 2b. Profile ---")
        r = s1.get("/api/me")
        me = r.expect(200)
        ok("me.username is the account", field(me, "username", str) == f"userA{ts}")
        ok("me.email is the account's", field(me, "email", str) == f"a{ts}@test.com")
        ok(
            "profile display name starts as the username",
            field(me, "display_name", str) == f"userA{ts}",
        )
        r = s1.put("/api/me", body={"display_name": "Author A", "bio": "Writes."})
        ok("PUT /api/me", r.status == 200, f"got {r.status}: {r.body[:200]}")
        me = s1.get("/api/me").expect(200)
        ok(
            "profile update persisted",
            field(me, "display_name", str) == "Author A"
            and field(me, "bio", str) == "Writes.",
        )
        r = s1.put("/api/me", body={"username": "renamed"})
        ok("profile refuses account fields → 400", r.status == 400)

        # ── 3. User A creates posts ──────────────────────────────────
        print("\n--- 3. Create posts (user A) ---")
        r = s1.post(
            "/api/posts",
            body={
                "title": f"First Post {ts}",
                "body": "This is the body of the first post.",
            },
        )
        post1 = r.expect(201)
        post1_id = field(post1, "id", str)
        ok("Post 1 has an opaque id", post1_id != "")
        ok("Post 1 title correct", field(post1, "title", str) == f"First Post {ts}")

        r = s1.post(
            "/api/posts",
            body={
                "title": f"Second Post {ts}",
                "body": "Body of second post.",
            },
        )
        post2_id = field(r.expect(201), "id", str)
        ok("Create post 2", post2_id != "")

        # ── 4. List posts ────────────────────────────────────────────
        print("\n--- 4. List posts ---")
        r = s1.get("/api/posts")
        posts = objs(r.expect(200), "results")
        listed = {field(p, "id", str) for p in posts}
        ok("Posts has our entries", {post1_id, post2_id} <= listed, str(listed))

        # ── 5. Get single post ───────────────────────────────────────
        print("\n--- 5. Get single post ---")
        r = s1.get(f"/api/posts/{post1_id}")
        data = r.expect(200)
        ok(
            "Post data has correct title",
            field(data, "title", str) == f"First Post {ts}",
        )
        ok(
            "Post data has body",
            field(data, "body", str) == "This is the body of the first post.",
        )
        ok("Post data has author_id", field(data, "author_id", int) > 0)

        # ── 6. Update post ───────────────────────────────────────────
        print("\n--- 6. Update post (owner) ---")
        r = s1.put(
            f"/api/posts/{post1_id}",
            body={
                "title": f"Updated First Post {ts}",
                "body": "Updated body content.",
            },
        )
        ok("Update response confirms", field(r.expect(200), "updated", bool) is True)

        # Verify update persisted
        data = s1.get(f"/api/posts/{post1_id}").expect(200)
        ok(
            "Updated title persisted",
            field(data, "title", str) == f"Updated First Post {ts}",
        )
        ok(
            "Updated body persisted",
            field(data, "body", str) == "Updated body content.",
        )

        # ── 7. Ownership enforcement ─────────────────────────────────
        print("\n--- 7. Ownership checks ---")
        # User B tries to update user A's post
        r = s2.put(
            f"/api/posts/{post1_id}",
            body={
                "title": "Hacked!",
            },
        )
        ok("Non-owner cannot update", r.status == 404, f"got {r.status}")

        # User B tries to delete user A's post
        r = s2.delete(f"/api/posts/{post1_id}")
        ok("Non-owner cannot delete", r.status == 404, f"got {r.status}")

        # Verify post still exists and unchanged
        r = s1.get(f"/api/posts/{post1_id}")
        ok(
            "Post survives unauthorized delete; title unchanged",
            field(r.expect(200), "title", str) == f"Updated First Post {ts}",
        )

        # ── 8. Delete post ───────────────────────────────────────────
        print("\n--- 8. Delete post (owner) ---")
        r = s1.delete(f"/api/posts/{post2_id}")
        ok("Delete post 2 succeeds", r.status == 204 or r.status == 200)

        # Verify deletion
        r = s1.get(f"/api/posts/{post2_id}")
        ok("Deleted post returns 404", r.status == 404)

        # ── 9. Validation errors ─────────────────────────────────────
        print("\n--- 9. Validation ---")
        r = s1.post("/api/posts", body={"title": "", "body": ""})
        ok("Empty title/body → 400", r.status == 400)

        r = s1.post("/api/posts", body={})
        ok("Missing fields → 400", r.status == 400)

        r = s1.post(
            "/api/posts",
            body={"title": "t", "body": "b", "author_id": 1, "published": True},
        )
        ok(
            "Fields the author does not own are refused by name → 400",
            r.status == 400
            and {"author_id", "published"} <= set(obj(r.object(), "errors")),
            r.body[:200],
        )

        # ── 10. Non-existent resources ───────────────────────────────
        print("\n--- 10. Not found ---")
        r = s1.get("/api/posts/INVALID_OPAQUE_ID")
        ok(
            "Non-existent post → 404",
            r.status == 404,
            f"got {r.status}: {r.body[:100]}",
        )

        r = s1.put("/api/posts/INVALID_OPAQUE_ID", body={"title": "x"})
        ok(
            "Update non-existent → 404",
            r.status == 404,
            f"got {r.status}: {r.body[:100]}",
        )

        r = s1.delete("/api/posts/INVALID_OPAQUE_ID")
        ok(
            "Delete non-existent → 404",
            r.status == 404,
            f"got {r.status}: {r.body[:100]}",
        )

        # ── 11. Admin API key endpoints ──────────────────────────────
        print("\n--- 11. Admin API endpoints ---")
        admin = Session(base)
        r = admin.post(
            "/auth/login", body={"username": "admin", "password": ADMIN_PASSWORD}
        )
        ok("Staff admin login", r.status == 200, f"got {r.status}")
        r = admin.post("/api/admin/keys", body={"name": "workflow"})
        admin_h = {"X-API-Key": field(r.expect(201), "key", str)}
        stats = http_get(f"{base}/api/admin/stats", headers=admin_h).expect(200)
        # The seeded admin + users A and B at least; post 1 survives.
        ok("Stats counts the users", field(stats, "user_count", int) >= 3)
        ok("Stats counts the posts", field(stats, "post_count", int) >= 1)

        r = http_get(f"{base}/api/admin/users", headers=admin_h)
        usernames = {field(u, "username", str) for u in objs(r.expect(200), "results")}
        ok(
            "User list has our users",
            {f"userA{ts}", f"userB{ts}"} <= usernames,
            str(usernames),
        )

        # ── 11b. Password change ─────────────────────────────────────
        print("\n--- 11b. Password change ---")
        new_password = f"{SEED_PASSWORD}-rotated-{ts}"
        other = Session(base)
        r = other.post(
            "/auth/login", body={"username": f"userA{ts}", "password": SEED_PASSWORD}
        )
        ok("User A second session", r.status == 200)

        r = s1.post(
            "/auth/password",
            body={"current_password": "not-the-password", "new_password": new_password},
        )
        ok(
            "Wrong current password → 400 naming current_password",
            r.status == 400 and "current_password" in obj(r.object(), "errors"),
            r.body[:200],
        )
        r = s1.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": "password123"},
        )
        ok(
            "Weak new password → 400 naming password",
            r.status == 400 and len(strs(r.object(), "errors.password")) > 0,
            r.body[:200],
        )
        r = s1.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": new_password},
        )
        ok(
            "Password change succeeds",
            r.status == 200,
            f"got {r.status}: {r.body[:200]}",
        )

        r = s1.get("/api/me")
        ok("Changing session is kept", r.status == 200, f"got {r.status}")
        r = other.get("/api/me")
        ok("Other session ended by the change", r.status == 401, f"got {r.status}")
        r = Session(base).post(
            "/auth/login", body={"username": f"userA{ts}", "password": SEED_PASSWORD}
        )
        ok("Old password no longer signs in", r.status == 401, f"got {r.status}")
        r = Session(base).post(
            "/auth/login", body={"username": f"userA{ts}", "password": new_password}
        )
        ok("New password signs in", r.status == 200, f"got {r.status}")

        # ── 12. Logout ───────────────────────────────────────────────
        print("\n--- 12. Logout ---")
        r = s1.post("/auth/logout")
        ok("Logout succeeds", r.status == 200)

        # Post-logout should fail
        r = s1.post("/api/posts", body={"title": "x", "body": "x"})
        ok("Post after logout → 401", r.status == 401)

        # ── 13. OpenAPI spec ─────────────────────────────────────────
        print("\n--- 13. OpenAPI ---")
        r = http_get(f"{base}/openapi.json")
        spec = r.expect(200)
        ok("Spec has info.title", field(spec, "info.title", str) == "Blog API")
        ok("Spec has paths", len(obj(spec, "paths")) >= 5)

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
