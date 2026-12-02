"""
CMS Lite E2E tests — redirects and flat pages.

Tests flat page serving, redirect resolution, auth-gated pages, API endpoints.

# hyper-test: e2e
"""

import sys

from e2e_helper import (
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_get,
    is_unified,
)

from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.reads import field, objs

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def ok(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        msg = f"  FAIL  {name}" + (f" — {detail}" if detail else "")
        print(msg)
        ERRORS.append(msg)
    return condition


def main():
    print("=" * 60)
    print("CMS Lite E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["cms_lite"]

    hyper_setup("services.cms_lite.app:app", seed="services.cms_lite.seed:run")

    with AppRunner(
        "services.cms_lite.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Health ──
        print("--- Health ---")
        r = http_get(f"{base}/health")
        ok("health endpoint", r.status == 200)

        # ── Flat Pages ──
        print("\n--- Flat Pages ---")
        r = http_get(f"{base}/")
        ok("homepage 200", r.status == 200)
        body = r.expect(200)
        ok("homepage title", "CMS Lite" in field(body, "title", str))

        r = http_get(f"{base}/about/")
        ok("about page 200", r.status == 200)
        ok("about has title", "About" in field(r.expect(200), "title", str))

        r = http_get(f"{base}/help/")
        ok("help page 200", r.status == 200)

        r = http_get(f"{base}/privacy/")
        ok("privacy page 200", r.status == 200)

        # ── Auth-gated page ──
        print("\n--- Auth-gated Page ---")
        # A sign-in-only page is, to anyone else, a page that is not there.
        r = http_get(f"{base}/terms/")
        ok("terms unauthenticated → the unified 404", is_unified(r, 404))

        # ── Redirects ──
        print("\n--- Redirects ---")
        # http_get does not follow redirects: each answer is the redirect itself.
        # Every one reaches RedirectMiddleware through the catch-all page route
        # — no route of its own — the /blog/* prefix redirect included.
        for old, status, target in (
            ("/old-about", 301, "/about/"),
            ("/old-terms", 301, "/terms/"),
            ("/info", 302, "/about/"),
            ("/blog/2026/hello", 301, "/api/pages"),
        ):
            r = http_get(f"{base}{old}")
            ok(
                f"{old} redirects {status} to {target}",
                r.status == status and r.headers.get("location") == target,
                f"got {r.status} location={r.headers.get('location')}",
            )
        r = http_get(f"{base}/no-such-page/")
        ok("a path that is neither page nor redirect is 404", r.status == 404)

        # ── API: List Pages ──
        print("\n--- API: Pages ---")
        r = http_get(f"{base}/api/pages")
        ok("api pages 200", r.status == 200)
        body = r.expect(200)
        listed = {field(p, "url", str) for p in objs(body, "pages")}
        ok(
            "anonymously, the 4 public pages — not the sign-in-only /terms/",
            field(body, "count", int) == 4 and "/terms/" not in listed,
            str(sorted(listed)),
        )
        member = Session(base)
        member.get("/")
        r = member.post(
            "/auth/login", body={"username": "admin", "password": ADMIN_PASSWORD}
        )
        ok("an account signs in", r.status == 200, f"{r.status} {r.body[:160]}")
        mine = member.get("/api/pages").expect(200)
        ok(
            "signed in, all 5 pages, /terms/ with them",
            field(mine, "count", int) == 5
            and "/terms/" in {field(p, "url", str) for p in objs(mine, "pages")},
        )
        ok("…and /terms/ itself is served", member.get("/terms/").status == 200)

        # ── API: List Redirects ──
        print("\n--- API: Redirects ---")
        r = http_get(f"{base}/api/redirects")
        ok("api redirects 200", r.status == 200)
        body = r.expect(200)
        ok("api redirects count=4", field(body, "count", int) == 4)
        redirects = objs(body, "redirects")
        ok("api redirects lists 4 redirects", len(redirects) == 4)

        # Verify redirect entries
        old_paths = [field(entry, "old_path", str) for entry in redirects]
        ok("api: /old-about in redirects", "/old-about" in old_paths)
        ok("api: /old-terms in redirects", "/old-terms" in old_paths)

        # ── Swagger UI ──
        print("\n--- Swagger UI ---")
        r = http_get(f"{base}/docs/")
        ok("swagger 200", r.status == 200)

        # ── Admin ──
        print("\n--- Admin ---")
        r = http_get(f"{base}/admin/")
        ok("admin redirects to login", r.status in (200, 302))

        # ── CSRF (browser profile) ──
        # A browser signed in to the admin carries its session cookie on every
        # request; the platform CSRF layer is installed, and the admin, which
        # checks its own token, still signs a browser in through it.
        print("\n--- CSRF ---")
        browser = Session(base)
        r = browser.get("/")
        ok(
            "a first visit is issued the CSRF cookie",
            "csrftoken" in browser.cookie_jar,
            str(browser.cookie_jar),
        )
        ok(
            "the response that mints it varies on Cookie",
            "cookie" in r.headers.get("vary", "").lower(),
            r.headers.get("vary", ""),
        )
        r = browser.post(
            "/admin/login/",
            body=f"username=admin&password={ADMIN_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "the admin signs a browser in",
            r.status in (200, 302),
            f"{r.status} {r.body[:200]}",
        )
        r = browser.get("/admin/")
        ok(
            "the signed-in browser reaches the dashboard",
            r.status == 200,
            f"{r.status}",
        )

    print("\n" + "=" * 60)
    total = PASS + FAIL
    print(f"CMS Lite: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("FAILURES:")
        for e in ERRORS:
            print(f"  {e}")
    return 1 if FAIL > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
