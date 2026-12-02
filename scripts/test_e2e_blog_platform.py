"""
Blog Platform E2E tests — sitemaps, syndication, i18n.

Tests sitemap.xml, RSS/Atom feeds, i18n-aware endpoints, REST API, admin.

# hyper-test: e2e
"""

import sys

from e2e_helper import (
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    detail,
    http_get,
    http_post,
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
    print("Blog Platform E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["blog_platform"]

    hyper_setup(
        "services.blog_platform.app:app",
        seed="services.blog_platform.seed:run",
    )

    with AppRunner(
        "services.blog_platform.app:app",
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

        # ── Index (i18n-aware) ──
        print("\n--- Index ---")
        r = http_get(f"{base}/")
        ok("index 200", r.status == 200, f"got {r.status}: {r.body[:200]}")
        body = r.expect(200)
        posts = objs(body, "posts")
        ok("index has posts", len(posts) > 0)
        ok("index has language", field(body, "language", str) != "")
        ok("index count matches posts", field(body, "count", int) == len(posts))
        # Newest publication first, and the instant is a timestamp, not text.
        ok(
            "index lists the newest post first, its publication an instant",
            field(posts[0], "slug", str) == "deploying-production-systemd"
            and field(posts[0], "published_at", str).startswith("2026-04-10T16:00:00"),
            str(posts[0]),
        )

        # ── Post detail ──
        print("\n--- Post Detail ---")
        r = http_get(f"{base}/post/getting-started-hyperdjango")
        ok("post detail 200", r.status == 200)
        body = r.expect(200)
        ok("post title correct", "Getting Started" in field(body, "title", str))

        # French post
        r = http_get(f"{base}/post/premiers-pas-hyperdjango")
        ok("french post 200", r.status == 200)
        ok("french post title", "Premiers" in field(r.expect(200), "title", str))

        # Non-existent post
        r = http_get(f"{base}/post/nonexistent-slug")
        ok("missing post 404", r.status == 404)

        # ── Category ──
        print("\n--- Categories ---")
        r = http_get(f"{base}/category/python")
        ok("category python 200", r.status == 200)
        body = r.expect(200)
        ok("category has posts", len(objs(body, "posts")) > 0)
        ok("category obj is python", field(body, "category.slug", str) == "python")

        r = http_get(f"{base}/category/nonexistent")
        ok("missing category 404", r.status == 404)

        # ── Sitemap ──
        print("\n--- Sitemap ---")
        r = http_get(f"{base}/sitemap.xml")
        ok("sitemap 200", r.status == 200)
        ok(
            "sitemap is XML",
            "xml" in r.headers.get("content-type", "").lower()
            or "<?xml" in r.body
            or "<urlset" in r.body
            or "<sitemapindex" in r.body,
        )

        # ── RSS Feed ──
        print("\n--- RSS Feed ---")
        r = http_get(f"{base}/feed/rss")
        ok("rss 200", r.status == 200, f"got {r.status}: {r.body[:300]}")
        ok(
            "rss has xml/rss content",
            "<rss" in r.body or "xml" in r.headers.get("content-type", "").lower(),
        )
        ok("rss has channel", "<channel" in r.body)
        ok("rss has item", "<item" in r.body)
        ok("rss items carry their publication date", "10 Apr 2026" in r.body)

        # ── Atom Feed ──
        print("\n--- Atom Feed ---")
        r = http_get(f"{base}/feed/atom")
        ok("atom 200", r.status == 200)
        ok(
            "atom has feed tag",
            "<feed" in r.body,
            f"bodylen={len(r.body)} feed_at={r.body.find('<feed')}",
        )
        ok("atom has entry", "<entry" in r.body)
        ok("atom entries carry their publication", "<published>2026-04-10" in r.body)

        # ── REST API ──
        print("\n--- REST API ---")
        r = http_get(f"{base}/api/posts")
        ok("api posts 200", r.status == 200)
        body = r.expect(200)
        ok("api results non-empty", len(objs(body, "results")) > 0)

        # ── Swagger UI ──
        print("\n--- Swagger UI ---")
        r = http_get(f"{base}/docs/")
        ok("swagger 200", r.status == 200)
        ok("swagger has html", "<html" in r.body.lower() or "swagger" in r.body.lower())

        # ── Admin ──
        print("\n--- Admin ---")
        r = http_get(f"{base}/admin/")
        ok("admin redirects to login", r.status in (200, 302))

        # ── CSRF (browser profile) ──
        # The session cookie rides every request a signed-in browser makes, so
        # a cross-site form posting to the API would write as that user
        # unless the double-submit token is required.
        print("\n--- CSRF ---")
        browser = Session(base)
        browser.get("/")
        ok(
            "a first visit is issued the CSRF cookie",
            "csrftoken" in browser.cookie_jar,
            str(browser.cookie_jar),
        )
        r = http_post(
            f"{base}/api/posts",
            body="title=forged&slug=forged",
            content_type="application/x-www-form-urlencoded",
            headers={"Cookie": f"csrftoken={browser.cookie_jar.get('csrftoken', '')}"},
        )
        ok(
            "a browser form without the CSRF token is refused",
            is_unified(r, 403) and detail(r) == "CSRF token missing",
            f"{r.status} {r.body[:200]}",
        )
        r = browser.post("/api/posts", body={"title": "t", "slug": "t"})
        ok(
            "the same post carrying the token passes the CSRF check",
            "CSRF" not in r.body,
            f"{r.status} {r.body[:200]}",
        )

        # Posts are written by editors and drafts read only by them: the
        # ViewSet inherited AllowAny, so the post above was CREATED and every
        # draft listed.
        print("\n--- Posts: who writes, who reads drafts ---")
        ok(
            "an anonymous write is refused by permission, not created",
            r.status == 403 and "Permission denied" in r.body,
            f"{r.status} {r.body[:200]}",
        )
        draft = "draft-upcoming-features"
        listed = {
            field(p, "slug", str)
            for p in objs(browser.get("/api/posts").expect(200), "results")
        }
        ok("the public list holds no draft", draft not in listed, str(sorted(listed)))
        r = browser.get(f"/post/{draft}")
        ok("an anonymous read of a draft is the 404", r.status == 404, f"{r.status}")
        editor = Session(base)
        editor.get("/")  # a browser loads a page, and with it the CSRF cookie
        r = editor.post(
            "/auth/login", body={"username": "editor", "password": SEED_PASSWORD}
        )
        ok("the seeded editor signs in", r.status == 200, f"{r.status} {r.body[:200]}")
        seen = editor.get(f"/post/{draft}")
        ok(
            "an editor reads the draft",
            seen.status == 200,
            f"{seen.status} {seen.body[:160]}",
        )
        r = editor.post(
            "/api/posts",
            body={
                "title": "Editor post",
                "slug": "editor-post",
                "author_id": 1,
                "published": False,
            },
        )
        ok("an editor writes a post", r.status == 201, f"{r.status} {r.body[:200]}")

    print("\n" + "=" * 60)
    total = PASS + FAIL
    print(f"Blog Platform: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("FAILURES:")
        for e in ERRORS:
            print(f"  {e}")
    return 1 if FAIL > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
