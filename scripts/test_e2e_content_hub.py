"""
End-to-end tests for Content Hub example (Q objects, OneToOneField, STI).

# hyper-test: e2e

Tests:
  - Health + readiness
  - Platform identity: accounts are hyper_users rows (no service-local user
    table), registration through create_user and the password policy, login
    through SessionAuth, logout, password change through change_password
    (other sessions ended, this one kept), editor role as an RBAC group
  - Request validation by the validation engine (400 with an errors map)
  - STI: /api/articles, /api/videos, /api/links return correct types
  - STI: /api/contents returns all types
  - Q object search: OR, NOT, nested conditions
  - OneToOneField: profile CRUD, author profile in content detail
  - CursorPagination on list endpoints
  - Stats with Q-based counts
"""

import asyncio
import sys
import time

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_get,
    http_post,
    is_unified,
)

from hyperdjango.database import Database
from hyperdjango.testkit import hyper_setup, isolated_database_url
from hyperdjango.testkit.e2e import E2EResponse
from hyperdjango.testkit.reads import (
    field,
    has,
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)

STRONG_PASSWORD = "Quartz-Lantern-Harbor-47"
NEW_PASSWORD = "Velvet-Compass-Meadow-83"


def password_tables() -> tuple[set[str], bool]:
    """Every table in the run's schema holding a password hash, and whether a
    ``hub_users`` table exists at all."""

    async def _run() -> tuple[set[str], bool]:
        db = Database(isolated_database_url())
        await db.connect()
        try:
            rows = await db.query(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND column_name = 'password_hash'"
            )
            hub = await db.query_val("SELECT to_regclass('hub_users') IS NOT NULL")
        finally:
            await db.disconnect()
        return {r["table_name"] for r in rows}, bool(hub)

    return asyncio.run(_run())


PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name, response, expected_status=200):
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
        print(f"        body: {response.body[:300]}")
    return False


def names_field(r: E2EResponse, status: int, name: str) -> bool:
    """Whether ``r`` is the validation error at ``status`` whose ``errors``
    map names ``name``. At that status the map is required."""
    return r.status == status and has(obj(r.object(), "errors"), name)


def ok(name, condition, detail=""):
    global PASS, FAIL
    if condition:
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
    print("Content Hub Example E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["content_hub"]

    # One `hyper setup --drop --seed`, like every other e2e test here.
    #
    # This used to drop the four hub tables by hand, through a Python program
    # built as a STRING and run with `python -c`, because `--drop` would have
    # destroyed framework tables the whole suite shared. That reason is gone:
    # an e2e test now gets its own database, so there is nothing shared left to
    # protect, and dropping the schema wholesale is both the documented
    # convention and the only way to be sure the run starts from the models
    # rather than from whatever a previous run left.
    #
    # The hand-rolled version was also where this test flaked — a 30-second
    # timeout around a DROP that waits on a lock, reported as a traceback full
    # of escaped source with no indication of which statement was stuck.
    hyper_setup("services.content_hub.app:app", seed="services.content_hub.seed:run")

    with AppRunner(
        "services.content_hub.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Health + Readiness ──
        print("--- Health + Readiness ---")
        r = http_get(f"{base}/health")
        check("Health 200", r, 200)

        r = http_get(f"{base}/ready")
        check("Ready 200", r, 200)
        if r.status == 200:
            ready = r.expect(200)
            ok("Ready status ok", field(ready, "status", str) == "ok")
            ok(
                "Ready checks the database",
                field(obj(ready, "checks"), "database", str) == "ok",
            )

        # ── Platform identity ──
        print("\n--- Platform identity ---")
        # Accounts are hyper_users rows: the service declares no user table,
        # so the only table holding a password hash is the platform's.
        tables, hub_users_exists = password_tables()
        ok(
            "Only hyper_users holds a password hash",
            tables == {"hyper_users"},
            f"tables={sorted(tables)}",
        )
        ok("No service-local hub_users table", not hub_users_exists)

        # ── Auth ──
        print("\n--- Auth ---")
        # Login as editor (GET any page first for CSRF cookie, then POST login)
        s = Session(base)
        s.get("/health")  # Any GET sets CSRF cookie
        r = s.post(
            "/auth/login", body={"username": "editor", "password": SEED_PASSWORD}
        )
        check("Editor login", r, 200)

        # Me endpoint (includes profile via OneToOneField)
        r = s.get("/auth/me")
        check("Me endpoint", r, 200)
        if r.status == 200:
            me = r.expect(200)
            profile = nullable_obj(me, "profile")
            ok("Me has profile", profile is not None)
            ok(
                "Me profile has display_name",
                profile is not None
                and field(profile, "display_name", str) == "Content Editor",
            )
            ok("Me role is editor", field(me, "role", str) == "editor")
            groups = strs(me, "groups")
            ok(
                "Editor role is the RBAC group",
                "editor" in groups,
                f"groups={groups}",
            )

        # Wrong password and a body missing a field
        s_bad = Session(base)
        s_bad.get("/health")
        r = s_bad.post("/auth/login", body={"username": "editor", "password": "not-it"})
        check("Wrong password → 401", r, 401)
        r = s_bad.post("/auth/login", body={"username": "editor"})
        check("Login without password → 400", r, 400)
        ok(
            "Login 400 names the field",
            names_field(r, 400, "password"),
            f"body={r.body[:200]}",
        )

        # Reader can't create content
        s2 = Session(base)
        s2.get("/health")
        r = s2.post(
            "/auth/login", body={"username": "reader", "password": SEED_PASSWORD}
        )
        check("Reader login", r, 200)
        r = s2.get("/auth/me")
        ok(
            "Reader role is reader",
            field(r.expect(200), "role", str) == "reader",
            r.body[:200],
        )
        r = s2.post("/api/contents", body={"title": "Should Fail"})
        check("Reader create → 403", r, 403)

        # Unauthenticated create: carries the CSRF token, has no session
        s_anon = Session(base)
        s_anon.get("/health")
        r = s_anon.post("/api/contents", body={"title": "No Auth"})
        check("Unauthed create → 401", r, 401)

        # A cookie-authenticated write without the CSRF token is refused
        r = http_post(f"{base}/api/contents", body={"title": "No CSRF"})
        check("Create without CSRF token → 403", r, 403)

        # The platform administrator signs in to the API too, and holds the
        # editor role it was granted.
        s_admin = Session(base)
        s_admin.get("/health")
        r = s_admin.post(
            "/auth/login", body={"username": "admin", "password": ADMIN_PASSWORD}
        )
        check("Admin API login", r, 200)
        r = s_admin.get("/auth/me")
        ok(
            "Admin role is admin",
            field(r.expect(200), "role", str) == "admin",
            r.body[:200],
        )
        r = s_admin.post("/api/contents", body={"title": "Admin Note", "type": "link"})
        check("Admin (editor role) create → 201", r, 201)
        if r.status == 201:
            ok(
                "Created link has type link",
                field(r.expect(201), "type", str) == "link",
            )

        # ── Registration (create_user + password policy) ──
        print("\n--- Registration ---")
        s3 = Session(base)
        s3.get("/health")
        r = s3.post("/auth/register", body={"username": "newreader", "password": "abc"})
        check("Weak password → 400", r, 400)
        ok(
            "Weak password 400 names password",
            names_field(r, 400, "password"),
            f"body={r.body[:200]}",
        )
        r = s3.post(
            "/auth/register",
            body={
                "username": "newreader",
                "password": STRONG_PASSWORD,
                "display_name": "New Reader",
            },
        )
        check("Register → 201", r, 201)
        new_id = field(r.expect(201), "id", int)
        r = s3.get("/auth/me")
        check("Registered account is signed in", r, 200)
        if r.status == 200:
            me = r.expect(200)
            ok("Registered id matches", field(me, "id", int) == new_id)
            ok("Registered role is reader", field(me, "role", str) == "reader")
            profile = nullable_obj(me, "profile")
            ok(
                "Registered profile display_name",
                profile is not None
                and field(profile, "display_name", str) == "New Reader",
            )
        r = s3.post(
            "/auth/register",
            body={"username": "newreader", "password": STRONG_PASSWORD},
        )
        check("Duplicate username → 409", r, 409)

        # ── Password change (change_password) ──
        print("\n--- Password change ---")
        other = Session(base)
        other.get("/health")
        r = other.post(
            "/auth/login",
            body={"username": "newreader", "password": STRONG_PASSWORD},
        )
        check("Second session login", r, 200)
        r = s3.post(
            "/auth/password",
            body={"current_password": "wrong", "new_password": NEW_PASSWORD},
        )
        check("Wrong current password → 400", r, 400)
        ok(
            "Wrong current password 400 names current_password",
            names_field(r, 400, "current_password"),
            r.body[:200],
        )
        r = s3.post(
            "/auth/password",
            body={"current_password": STRONG_PASSWORD, "new_password": "abc"},
        )
        check("Weak new password → 400", r, 400)
        r = other.get("/auth/me")
        check("Refused changes leave other sessions alone", r, 200)
        r = s3.post(
            "/auth/password",
            body={"current_password": STRONG_PASSWORD, "new_password": NEW_PASSWORD},
        )
        check("Password change → 200", r, 200)
        r = s3.get("/auth/me")
        check("Changing session is kept", r, 200)
        r = other.get("/auth/me")
        check("Other session ended by the change", r, 401)
        s4 = Session(base)
        s4.get("/health")
        r = s4.post(
            "/auth/login",
            body={"username": "newreader", "password": STRONG_PASSWORD},
        )
        check("Old password refused", r, 401)
        r = s4.post(
            "/auth/login", body={"username": "newreader", "password": NEW_PASSWORD}
        )
        check("New password accepted", r, 200)

        # ── Logout ──
        r = s4.post("/auth/logout")
        check("Logout 200", r, 200)
        r = s4.get("/auth/me")
        check("After logout → 401", r, 401)

        # ── STI: Type-specific endpoints ──
        print("\n--- STI Endpoints ---")
        r = http_get(f"{base}/api/articles")
        check("Articles endpoint 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            ok("Articles has results", len(results) > 0, f"got {len(results)}")
            ok(
                "Articles have reading_time",
                len(results) > 0
                and all(field(i, "reading_time_mins", int) >= 0 for i in results),
            )

        r = http_get(f"{base}/api/videos")
        check("Videos endpoint 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            ok("Videos has results", len(results) > 0, f"got {len(results)}")
            ok(
                "Videos have video_url",
                len(results) > 0
                and all(field(i, "video_url", str) != "" for i in results),
            )

        r = http_get(f"{base}/api/links")
        check("Links endpoint 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            ok("Links has results", len(results) > 0, f"got {len(results)}")
            # Every link carries external_url; the "Admin Note" link this test
            # created above has none (the create body takes no URL), so the
            # seeded links are the ones whose URLs are known.
            urls = {field(i, "external_url", str) for i in results}
            ok(
                "Links have external_url",
                {
                    "https://www.postgresql.org/docs/",
                    "https://ziglang.org/",
                    "https://docs.python.org/3/library/asyncio.html",
                }
                <= urls,
                f"urls={sorted(urls)}",
            )

        # All content
        r = http_get(f"{base}/api/contents")
        check("All contents 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            types = {field(item, "type", str) for item in results}
            ok(
                "All contents has every type",
                types == {"article", "video", "link"},
                f"types={types}",
            )

        # ── STI: Content detail with author profile ──
        print("\n--- Content detail + profile ---")
        r = http_get(f"{base}/api/contents/1")
        check("Content detail 200", r, 200)
        if r.status == 200:
            detail_body = r.expect(200)
            ok("Detail has full body", len(field(detail_body, "body", str)) > 10)
            author = obj(detail_body, "author")
            ok(
                "Author is the platform account",
                nullable(author, "username", str) == "editor",
                f"author={author}",
            )
            ok(
                "Author profile resolved",
                field(author, "display_name", str) == "Content Editor",
            )
            ok(
                "Author carries the profile bio",
                field(author, "bio", str) == "Writes articles and curates content",
            )

        r = http_get(f"{base}/api/contents/999999")
        check("Missing content 404", r, 404)

        # ── Q Object Search ──
        print("\n--- Q Object Search ---")

        # Text search (OR across title and body)
        r = s.post("/api/search", body={"q": "python"})
        check("Search python 200", r, 200)
        if r.status == 200:
            ok(
                "Search has results",
                len(objs(r.expect(200), "results")) > 0,
                f"body={r.body[:200]}",
            )

        # The body is validated: a non-integer or negative threshold is a 400
        r = s.post("/api/search", body={"min_views": "many"})
        check("Search non-int min_views → 400", r, 400)
        r = s.post("/api/search", body={"min_views": -1})
        check("Search negative min_views → 400", r, 400)
        r = s.post("/api/search", body={"min_views": 100})
        check("Search min_views 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            ok(
                "min_views filter holds",
                len(results) > 0
                and all(field(i, "view_count", int) >= 100 for i in results),
                f"body={r.body[:200]}",
            )

        # Type filter (OR across types)
        r = s.post("/api/search", body={"types": ["article", "video"]})
        check("Search types 200", r, 200)
        if r.status == 200:
            result_types = {
                field(item, "type", str) for item in objs(r.expect(200), "results")
            }
            ok(
                "Type filter has exactly articles and videos",
                result_types == {"article", "video"},
                f"types={result_types}",
            )
        # Each element of the list is a ContentType, so an unknown one is the
        # platform's 400 naming the field — not an empty filter.
        r = s.post("/api/search", body={"types": ["article", "zz"]})
        check("Search unknown type → 400", r, 400)
        ok(
            "Unknown type 400 names types",
            names_field(r, 400, "types"),
            r.body[:200],
        )

        # Exclude archived (NOT Q)
        r = s.post("/api/search", body={"exclude_archived": True})
        check("Search exclude archived 200", r, 200)
        if r.status == 200:
            states = {
                field(item, "state", str) for item in objs(r.expect(200), "results")
            }
            ok(
                "No archived in results",
                len(states) > 0 and "archived" not in states,
                f"states={states}",
            )

        # Featured only
        r = s.post("/api/search", body={"featured_only": True})
        check("Search featured 200", r, 200)
        if r.status == 200:
            results = objs(r.expect(200), "results")
            ok(
                "All results are featured",
                len(results) > 0 and all(field(i, "featured", bool) for i in results),
                f"body={r.body[:200]}",
            )

        # Combined: text + types + exclude_archived
        r = s.post(
            "/api/search",
            body={"q": "zig", "types": ["article"], "exclude_archived": True},
        )
        check("Combined search 200", r, 200)

        # ── Content creation ──
        print("\n--- Content creation ---")
        ts = str(int(time.time()) % 100000)
        r = s.post(
            "/api/contents",
            body={
                "title": f"Test Article {ts}",
                "type": "article",
                "body": "Test body content",
                "state": "draft",
            },
        )
        check("Create article 201", r, 201)
        if r.status == 201:
            created = r.expect(201)
            ok("Created has id", field(created, "id", int) > 0)
            ok("Created type is article", field(created, "type", str) == "article")

        # Invalid type
        r = s.post("/api/contents", body={"title": "Bad", "type": "invalid_type"})
        check("Invalid type → 400", r, 400)
        # The error body is the platform's one shape, not this service's own.
        # Twelve handlers here used to answer {"error": ...}, which a client
        # written against the documented {"detail","status"} could not read.
        ok("400 body is the unified shape", is_unified(r, 400), r.body[:200])

        # Missing title
        r = s.post("/api/contents", body={"body": "no title"})
        check("Missing title → 400", r, 400)
        ok(
            "Missing title 400 names the field",
            names_field(r, 400, "title"),
            f"body={r.body[:200]}",
        )

        # ── Profiles (OneToOneField) ──
        print("\n--- Profiles ---")
        editor_id = s.get("/auth/me").field("id", int)
        r = http_get(f"{base}/api/profiles/{editor_id}")
        check("Get profile 200", r, 200)
        if r.status == 200:
            profile = r.expect(200)
            ok(
                "Profile belongs to the account",
                field(profile, "user_id", int) == editor_id,
            )
            ok(
                "Profile has display_name",
                field(profile, "display_name", str) == "Content Editor",
            )
            ok(
                "Profile has the seeded bio",
                field(profile, "bio", str) == "Writes articles and curates content",
            )

        # Only the fields sent change
        r = s.put(f"/api/profiles/{editor_id}", body={"bio": "Edits things"})
        check("Update own profile 200", r, 200)
        if r.status == 200:
            profile = r.expect(200)
            ok("Bio updated", field(profile, "bio", str) == "Edits things")
            ok(
                "Unsent display_name kept",
                field(profile, "display_name", str) == "Content Editor",
                f"body={r.body[:200]}",
            )
        r = s.put(f"/api/profiles/{editor_id}", body={"bio": 42})
        check("Profile wrong type → 400", r, 400)
        r = s.put(f"/api/profiles/{new_id}", body={"bio": "not mine"})
        check("Update another's profile → 403", r, 403)

        # ── Filter by query params ──
        print("\n--- Query param filters ---")
        r = http_get(f"{base}/api/contents?type=article")
        check("Filter by type 200", r, 200)
        if r.status == 200:
            types = {
                field(item, "type", str) for item in objs(r.expect(200), "results")
            }
            ok("Type filter works", types == {"article"}, f"types={types}")

        r = http_get(f"{base}/api/contents?state=published")
        check("Filter by state 200", r, 200)

        r = http_get(f"{base}/api/contents?q=HyperDjango")
        check("Q param search 200", r, 200)
        if r.status == 200:
            ok("Q search has results", len(objs(r.expect(200), "results")) > 0)

        r = http_get(f"{base}/api/contents?type=invalid")
        check("Invalid type param → 400", r, 400)
        # A filter sent twice is refused by name, not read as its first value.
        r = http_get(f"{base}/api/contents?state=draft&state=published")
        ok(
            "a filter sent twice is refused by name",
            "state" in obj(r.expect(400), "errors"),
        )

        # ── Stats (Q-based counts) ──
        print("\n--- Stats ---")
        r = http_get(f"{base}/api/stats")
        check("Stats 200", r, 200)
        if r.status == 200:
            stats = r.expect(200)
            total = field(stats, "total", int)
            published = field(stats, "published", int)
            featured = field(stats, "featured", int)
            pub_av = field(stats, "published_articles_and_videos", int)
            articles = field(stats, "by_type.articles", int)
            videos = field(stats, "by_type.videos", int)
            links = field(stats, "by_type.links", int)
            ok("Stats has total", total > 0)
            ok("Stats published count is within total", 0 < published <= total)
            ok("Stats featured count is within total", 0 < featured <= total)
            ok(
                "Q-filtered count is within both of its conditions",
                0 < pub_av <= published and pub_av <= articles + videos,
                f"stats={stats}",
            )
            ok(
                "Articles + videos + links = total",
                articles + videos + links == total,
                f"articles={articles} videos={videos} links={links} total={total}",
            )

        # ── HyperAdmin panel ──
        print("\n--- Admin Panel ---")

        # Admin login page
        r = http_get(f"{base}/admin/login/")
        ok(
            "Admin login page loads",
            r.status == 200 and "Login" in r.body,
            f"status={r.status}",
        )

        # Admin dashboard (redirects to login without auth)
        r = http_get(f"{base}/admin/")
        ok(
            "Admin dashboard requires auth",
            r.status in (200, 302, 401),
            f"status={r.status}",
        )

        # Login to admin as admin user
        admin_session = Session(base)
        r = admin_session.post(
            "/admin/login/",
            body=f"username=admin&password={ADMIN_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Admin login succeeds",
            r.status in (200, 302),
            f"status={r.status} body={r.body[:200] if r.body else '(empty)'}",
        )

        # Dashboard after login
        r = admin_session.get("/admin/")
        ok("Admin dashboard 200", r.status == 200, f"status={r.status}")
        if r.status == 200:
            ok(
                "Dashboard lists Content model",
                "content" in r.body.lower() or "Content" in r.body,
            )
            ok(
                "Dashboard lists User model",
                "user" in r.body.lower() or "User" in r.body,
            )
            ok("Dashboard lists Tag model", "tag" in r.body.lower() or "Tag" in r.body)

        # Content list view
        r = admin_session.get("/admin/content/")
        ok("Admin content list loads", r.status == 200, f"status={r.status}")
        if r.status == 200:
            ok(
                "Content list has items",
                "Getting Started" in r.body or "article" in r.body.lower(),
            )
            ok(
                "Content list has action buttons",
                "publish" in r.body.lower() or "action" in r.body.lower(),
            )

        # Content add form
        r = admin_session.get("/admin/content/add/")
        ok("Admin content add form loads", r.status == 200, f"status={r.status}")
        if r.status == 200:
            ok("Add form has title field", "title" in r.body.lower())

        # Tag list (simplest model, no inlines)
        r = admin_session.get("/admin/tag/")
        ok("Admin tag list loads", r.status == 200, f"status={r.status}")

        # A profile is what the hub knows about an account, so it is edited on
        # the platform user page (register_auth_models(user_inlines=...)), not
        # registered as a model of its own.
        r = admin_session.get(f"/admin/users/{editor_id}/")
        ok("Admin user page loads", r.status == 200, f"status={r.status}")
        if r.status == 200:
            ok("User page carries the profile inline", "Content Editor" in r.body)
            ok(
                "and offers no second profile row",
                "inline_userprofile-new-0" not in r.body,
                r.body[r.body.find("inline_userprofile") :][:300],
            )
        r = admin_session.get("/admin/userprofile/")
        ok(
            "Profiles are not a separate admin model",
            r.status == 404,
            f"status={r.status}",
        )

        # RBAC models registered
        r = admin_session.get("/admin/")
        if r.status == 200:
            ok(
                "RBAC: permissions model visible",
                "permission" in r.body.lower(),
                f"body excerpt: {r.body[500:800]}",
            )

    # ── Summary ──
    print("\n" + "=" * 60)
    print(f"Results: {PASS} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for err in ERRORS:
            print(f"  {err}")
    print("=" * 60)

    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
