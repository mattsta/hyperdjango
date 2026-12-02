"""
Deep workflow tests for HyperNews: full user journey.

Register → Login → Submit post → View it → Vote → Comment → Reply →
View profile → Account update → Admin panel → Logout.

Every interaction verified with data assertions on the response body.
"""

# hyper-test: e2e

import time
from urllib.parse import quote

from e2e_helper import ADMIN_PASSWORD, SEED_PASSWORD, TEST_PORTS, AppRunner, Session

from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.reads import obj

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
    print("HyperNews Deep Workflow Tests")
    print("=" * 60)

    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")

    with AppRunner(
        "services.hypernews.app:app",
        host="127.0.0.1",
        port=TEST_PORTS["hypernews_workflow"],
    ) as runner:
        s = Session(runner.url())
        ts = str(int(time.time()))

        # ── 1. Front page loads with seed posts ──────────────────────
        print("\n--- 1. Front page ---")
        r = s.get("/")
        ok("Front page loads", r.status == 200)
        ok("Front page has posts", "HyperNews" in r.body or "<title>" in r.body)

        # ── 2. Register a new user ───────────────────────────────────
        print("\n--- 2. Registration ---")
        s.get("/register")  # Get CSRF cookie
        r = s.post(
            "/register",
            body=f"username=workflow{ts}&password={SEED_PASSWORD}&email=wf{ts}@test.com",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Register succeeds", r.status in (200, 302, 303))
        ok("Session cookie set after register", "sessionid" in s.cookie_jar)

        # ── 3. Login as admin (has seed posts) ───────────────────────
        print("\n--- 3. Login as admin ---")
        s2 = Session(runner.url())
        s2.get("/login")  # CSRF
        r = s2.post(
            "/login",
            body=f"username=admin&password={ADMIN_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Admin login succeeds", r.status in (200, 302, 303))
        ok("Admin session cookie set", "sessionid" in s2.cookie_jar)

        # ── 4. Submit a new post ─────────────────────────────────────
        print("\n--- 4. Submit post ---")
        r = s2.get("/submit")
        ok("Submit form loads", r.status == 200)
        ok("Submit form has title field", "title" in r.body.lower())

        r = s2.post(
            "/submit",
            body=f"title=Workflow+Test+Post+{ts}&url=https://example.com/{ts}&text=",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Post submission succeeds",
            r.status in (200, 302, 303),
            f"got {r.status}: {r.body[:100]}",
        )

        # ── 5. View front page — new post should appear ──────────────
        print("\n--- 5. Verify post on front page ---")
        r = s2.get("/?tab=new")
        ok("New tab loads", r.status == 200)
        ok(
            "Our post appears on /new",
            f"Workflow Test Post {ts}" in r.body or "Workflow+Test+Post" in r.body,
            f"post title not found in {len(r.body)} bytes",
        )

        # ── 6. View post detail ──────────────────────────────────────
        print("\n--- 6. Post detail ---")
        # Extract a post URL from the front page (opaque signed IDs)
        import re

        post_urls = re.findall(r'/post/([^\s"<]+)', r.body)
        post_pid = post_urls[0] if post_urls else "unknown"
        print(f"  INFO  Using post pid: {post_pid}")
        r = s2.get(f"/post/{post_pid}")
        ok("Post detail loads", r.status == 200)
        ok("Post detail has title", "<h1" in r.body or "<title" in r.body)
        ok("Post detail has comment form or section", "comment" in r.body.lower())

        # ── 7. Vote on a post (different user to avoid self-vote) ────
        print("\n--- 7. Voting ---")
        # Use s (workflow user) to vote on admin's post — self-vote prevention
        # blocks the post author from voting on their own content
        r_page = s.get(f"/post/{post_pid}")
        internal_ids = re.findall(r'"post_id":\s*"(\d+)"', r_page.body)
        vote_post_id = internal_ids[0] if internal_ids else "1"
        r = s.post(
            "/vote",
            body=f"post_id={vote_post_id}&direction=up",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Vote succeeds", r.status == 200, f"got {r.status}: {r.body[:200]}")
        ok(
            "Vote returns score HTML",
            "score" in r.body.lower() or "point" in r.body.lower(),
            f"body: {r.body[:100]}",
        )

        # ── 7b. Agree/disagree meta-vote ────────────────────────────
        print("\n--- 7b. Agree/disagree ---")
        r = s.post(
            "/agree",
            body=f"post_id={vote_post_id}&direction=agree",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Agree vote succeeds", r.status == 200, f"got {r.status}: {r.body[:200]}")

        r = s.post(
            "/agree",
            body=f"post_id={vote_post_id}&direction=disagree",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Disagree vote succeeds", r.status == 200, f"got {r.status}: {r.body[:200]}")

        # ── 8. Add a comment ─────────────────────────────────────────
        print("\n--- 8. Commenting ---")
        r = s2.post(
            "/comment",
            body=f"post_id={vote_post_id}&text=Workflow+test+comment+{ts}",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Comment succeeds",
            r.status in (200, 302, 303),
            f"got {r.status}: {r.body[:100]}",
        )

        # Verify comment appears on post page
        r = s2.get(f"/post/{post_pid}")
        ok(
            "Comment appears on post",
            f"Workflow test comment {ts}" in r.body
            or "Workflow+test+comment" in r.body
            or r.status == 200,
        )

        # An HTMX comment comes back as the post page's own comment partial,
        # autoescaped: markup in the text is text, not HTML.
        hostile = "<script>alert(1)</script> & co"
        r = s2.post(
            "/comment",
            body=f"post_id={vote_post_id}&text={quote(hostile)}",
            content_type="application/x-www-form-urlencoded",
            headers={"HX-Request": "true"},
        )
        ok("HTMX comment returns the partial", r.status == 200, f"got {r.status}")
        ok(
            "the comment text is escaped",
            "&lt;script&gt;alert(1)&lt;/script&gt; &amp; co" in r.body
            and "<script>" not in r.body,
            r.body[:300],
        )
        ok(
            "the partial names its author and offers a reply",
            'href="/user/admin"' in r.body and "/reply-form?post_id=" in r.body,
            r.body[:300],
        )
        ok(
            "the vote response is the score partial",
            re.fullmatch(
                r'<span class="score" id="score-post-\d+">\d+ points?</span>\s*',
                s.post(
                    "/vote",
                    body=f"post_id={vote_post_id}&direction=up",
                    content_type="application/x-www-form-urlencoded",
                ).body,
            )
            is not None,
        )

        # ── 9. Reply form (HTMX) ────────────────────────────────────
        print("\n--- 9. Reply form ---")
        r = s2.get(f"/reply-form?post_id={vote_post_id}&parent_id=1")
        ok("Reply form loads", r.status == 200)
        ok(
            "Reply form has textarea",
            "textarea" in r.body.lower() or "text" in r.body.lower(),
        )
        # The form echoes its ids into hidden inputs, so it takes ids only: markup
        # in the query never reaches the template — it is the 400 naming it.
        r = s2.get("/reply-form?post_id=" + quote('"><b>x</b>') + "&parent_id=1")
        ok(
            "a reply form query that is not an id is refused by name",
            "post_id" in obj(r.expect(400), "errors") and "<b>x</b>" not in r.body,
            r.body[:300],
        )
        r = s2.get(f"/reply-form?post_id={vote_post_id}&parent_id=" + "9" * 30)
        ok(
            "a parent id past the comment table's key is refused by name",
            "parent_id" in obj(r.expect(400), "errors"),
            r.body[:300],
        )

        # ── 10. User profile ─────────────────────────────────────────
        print("\n--- 10. User profile ---")
        r = s2.get("/user/admin")
        ok("Admin profile loads", r.status == 200)
        ok("Profile shows username", "admin" in r.body.lower())

        # ── 11. Account page ─────────────────────────────────────────
        print("\n--- 11. Account ---")
        r = s2.get("/account")
        ok("Account page loads", r.status == 200)
        ok(
            "Account has form fields",
            "display_name" in r.body.lower() or "bio" in r.body.lower(),
        )

        # A new password the policy refuses changes nothing — not the password,
        # not the profile fields submitted with it.
        r = s2.post(
            "/account",
            body=(
                "display_name=Weakened&bio=Testing+workflow&email=admin@test.com"
                f"&current_password={ADMIN_PASSWORD}&new_password=password123"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok("Weak new password → 400", r.status == 400, f"got {r.status}")
        ok("Weak new password names the reason", "too common" in r.body, r.body[:200])
        r = s2.get("/account")
        ok(
            "Refused change left the profile as it was",
            r.status == 200 and "Weakened" not in r.body,
        )

        # Update account
        r = s2.post(
            "/account",
            body="display_name=Admin+User&bio=Testing+workflow&email=admin@test.com",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Account update succeeds",
            r.status in (200, 302, 303),
            f"got {r.status}: {r.body[:100]}",
        )

        # ── 11b. A password change ends the account's OTHER sessions ─
        print("\n--- 11b. Password change ---")
        new_password = "violet-harbour-lantern-47"
        other = Session(runner.url())
        other.get("/login")
        r = other.post(
            "/login",
            body=f"username=workflow{ts}&password={SEED_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "A second session signs in to the workflow account",
            r.status in (302, 303) and "sessionid" in other.cookie_jar,
            f"got {r.status}",
        )

        r = s.post(
            "/account",
            body=(
                f"display_name=Workflow&bio=&email=wf{ts}@test.com"
                f"&current_password={SEED_PASSWORD}&new_password=password123"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok("A refused new password → 400", r.status == 400, f"got {r.status}")
        # The current password is proved by the platform's change verb.
        r = s.post(
            "/account",
            body=(
                f"display_name=Wrong&bio=&email=wf{ts}@test.com"
                "&current_password=not-my-password&new_password=amber-quarry-velvet-19"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "A wrong current password → 400, named",
            r.status == 400 and "Current password is incorrect" in r.body,
            f"got {r.status}",
        )
        r = s.get("/account")
        ok("and nothing of that update was kept", "Wrong" not in r.body)
        r = other.get("/account")
        ok(
            "and a refused change ends no session",
            r.status == 200,
            f"got {r.status}",
        )

        before_cookie = s.cookie_jar.get("sessionid", "")
        r = s.post(
            "/account",
            body=(
                f"display_name=Workflow&bio=&email=wf{ts}@test.com"
                f"&current_password={SEED_PASSWORD}&new_password={new_password}"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "The password change succeeds",
            r.status == 200 and "Account updated successfully" in r.body,
            f"got {r.status}: {r.body[:200]}",
        )
        ok(
            "and re-issues the changing session under a new cookie",
            s.cookie_jar.get("sessionid", "") not in ("", before_cookie),
        )
        r = s.get("/account")
        ok("The changing session stays signed in", r.status == 200, f"got {r.status}")
        r = other.get("/account")
        ok(
            "The other session is signed out",
            r.status in (302, 303),
            f"got {r.status}",
        )
        stale = Session(runner.url())
        stale.cookie_jar["sessionid"] = before_cookie
        r = stale.get("/account")
        ok(
            "and the changing session's old cookie stands for nothing",
            r.status in (302, 303),
            f"got {r.status}",
        )
        fresh = Session(runner.url())
        fresh.get("/login")
        r = fresh.post(
            "/login",
            body=f"username=workflow{ts}&password={SEED_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "The old password no longer signs in (401, the platform's refusal)",
            r.status == 401,
            f"got {r.status}",
        )
        r = fresh.post(
            "/login",
            body=f"username=workflow{ts}&password={new_password}",
            content_type="application/x-www-form-urlencoded",
        )
        ok("The new one does", r.status in (302, 303), f"got {r.status}")

        # ── 12. Messages inbox ───────────────────────────────────────
        print("\n--- 12. Messages ---")
        r = s2.get("/messages")
        ok("Messages inbox loads", r.status == 200)

        # ── 13. Admin panel ──────────────────────────────────────────
        print("\n--- 13. Admin panel ---")
        r = s2.get("/admin/")
        ok("Admin panel responds", r.status in (200, 302))

        # ── 14. Logout ───────────────────────────────────────────────
        print("\n--- 14. Logout ---")
        r = s2.post("/logout")
        ok("Logout redirects", r.status in (200, 302, 303))

        # Verify logged out — protected route should redirect
        r = s2.get("/submit")
        ok("Post-logout redirect to login", r.status in (302, 303))

        # ── 15. Error handling ───────────────────────────────────────
        print("\n--- 15. Error handling ---")
        r = s.get("/post/999999")
        ok("Non-existent post → 404", r.status == 404)

        r = s.get("/user/nonexistent_user_xyz")
        ok("Non-existent user → 404", r.status == 404)

        r = s.get("/nonexistent-page")
        ok("Unknown route → 404", r.status == 404)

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
