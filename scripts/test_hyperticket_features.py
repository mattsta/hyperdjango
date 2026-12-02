"""
HyperTicket — feature route E2E tests.

Tests attachments, templates, canned responses, saved views,
board, bulk ops, approvals, API keys, custom fields, tag management.

Usage:
    uv run hyper-test hyperticket_features
"""

# hyper-test: e2e

import re
import sys
import urllib.parse

from e2e_helper import (
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_post,
)

from hyperdjango.testkit import hyper_setup

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name, response, expected_status=200):
    global PASS, FAIL
    if response.status == expected_status:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected_status}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:200]}")
    return False


def check_true(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL  {name}"
    if detail:
        msg += f": {detail}"
    print(msg)
    ERRORS.append(msg)
    return False


def form_encode(data: dict[str, str]) -> str:
    return urllib.parse.urlencode(data)


class HelpdeskSession(Session):
    """A browser session with CSRF-carrying form posts.

    No organization header: the organization a request acts in comes from the
    membership materialized in the session at sign-in, and under the default
    organization-first shape the policy refuses a client-named organization
    outright. There is nothing for a test to send.
    """

    def form_post(self, path: str, data: dict[str, str]):
        csrf = self.cookie_jar.get("csrftoken", "")
        if csrf:
            data["_csrf_token"] = csrf
        return self.post(
            path,
            body=form_encode(data),
            content_type="application/x-www-form-urlencoded",
        )

    def ensure_csrf(self, path: str = "/auth/agent/login"):
        if "csrftoken" not in self.cookie_jar:
            self.get(path)


def find_ticket_id(html: str) -> str | None:
    match = re.search(r"/tickets/(\d+)", html)
    return match.group(1) if match else None


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperTicket — Feature Routes E2E Tests")
    print("=" * 60)

    # Its own reserved port, not the one scripts/test_e2e_hyperticket.py binds.
    # Both files boot the same application, so sharing a port meant that under
    # the parallel runner the second client talked to the FIRST file's server
    # — and therefore to the first file's database, whose seed it had just
    # dropped and rebuilt underneath. Every authenticated page 302'd to the
    # login form and this file reported dozens of failures that were nothing
    # to do with its own subject.
    port = TEST_PORTS["hyperticket_features"]

    print("\nSetting up database...")
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    print("Setup complete.")

    with AppRunner(
        "services.hyperticket.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # Login as admin
        admin = HelpdeskSession(base)
        admin.ensure_csrf()
        r = admin.form_post(
            "/auth/agent/login",
            {
                "email": "admin@acme.com",
                "password": SEED_PASSWORD,
                "org_slug": "acme",
            },
        )
        check("admin login", r, 302)

        # Find a ticket ID
        r = admin.get("/tickets/")
        tid = find_ticket_id(r.body)
        check_true("found ticket", tid is not None)

        # ── Templates ────────────────────────────────────────
        print("\n--- Templates ---")
        r = admin.get("/templates/")
        check("templates page", r, 200)

        # ── Canned Responses ─────────────────────────────────
        print("\n--- Canned Responses ---")
        r = admin.get("/canned-responses/")
        check("canned responses page", r, 200)

        # ── Saved Views ──────────────────────────────────────
        print("\n--- Saved Views ---")
        r = admin.get("/saved-views/")
        check("saved views page", r, 200)

        # Create a saved view
        r = admin.form_post(
            "/saved-views/new",
            {
                "name": "My Open Tickets",
                "filter_criteria": '{"state": "open"}',
                "sort_order": "-created_at",
            },
        )
        check("create saved view", r, 302)

        r = admin.get("/saved-views/")
        check_true("saved view appears", "My Open Tickets" in r.body)

        # The view's filter is a JSON object; text that is not one is refused
        # at the form, never stored.
        for bad in ("state=open", "[1, 2]"):
            r = admin.form_post(
                "/saved-views/new",
                {"name": "Bad filter", "filter_criteria": bad},
            )
            check(f"a filter of {bad!r} is refused", r, 400)

        # ── Kanban Board ─────────────────────────────────────
        print("\n--- Board ---")
        r = admin.get("/board/")
        check("board page", r, 200)
        check_true("board has state columns", "Open" in r.body or "ACME-" in r.body)

        # ── Approvals ────────────────────────────────────────
        print("\n--- Approvals ---")
        r = admin.get("/approvals/")
        check("approvals page", r, 200)

        # Request approval on a ticket
        if tid:
            r = admin.form_post(
                f"/tickets/{tid}/request-approval",
                {
                    "comment": "Please review before closing",
                },
            )
            check("request approval", r, 302)

            # Check approval appears
            r = admin.get("/approvals/")
            check_true(
                "approval in list", "review" in r.body.lower() or "Approve" in r.body
            )

        # ── API Keys ─────────────────────────────────────────
        print("\n--- API Keys ---")
        r = admin.get("/manage/api-keys/")
        check("api keys page", r, 200)

        r = admin.form_post(
            "/manage/api-keys/new",
            {
                "name": "E2E Test Key",
            },
        )
        check("create api key", r, 200)
        check_true("key shown once", "sk_org_" in r.body)
        # Capture the raw key from the page that shows it ONCE, before any
        # later response can shadow it with a truncated prefix.
        match = re.search(r"sk_org_[A-Za-z0-9_.\-]+", r.body)
        raw_key = match.group(0) if match else ""

        r = admin.get("/manage/api-keys/")
        check_true("key in list", "E2E Test Key" in r.body)

        # ── API key verification on the API ──────────────────
        # Minting a key was all this service ever did with one. What is tested
        # here is the half that was missing: a presented key AUTHENTICATES the
        # request and scopes it to its own organization.
        print("\n--- API Key Verification ---")
        check_true("minted key captured", bool(raw_key))

        if raw_key:
            machine = Session(base)
            r = machine.get(
                "/api/tickets", headers={"Authorization": f"Bearer {raw_key}"}
            )
            check("a verified key reaches the API", r, 200)
            check_true(
                "the request was authenticated by the key", '"api_key"' in r.body
            )
            check_true(
                "the key acts inside its own organization", '"org_id":1' in r.body
            )
            check_true("the key sees its organization's tickets", "ACME-" in r.body)
            check_true("and no other organization's", "GLOBEX-" not in r.body)

            r = machine.get(
                "/api/tickets",
                headers={"Authorization": "Bearer sk_org_forged-nonsense"},
            )
            check("a forged key is refused", r, 401)

            r = Session(base).get("/api/tickets")
            check("no key and no session is refused", r, 401)

            # ── CSRF on /api/ and /auth/ ─────────────────────────
            # The session cookie is ambient: a cross-site page can make the
            # signed-in admin's browser send it with any write. So a
            # cookie-carrying write under /api/ or /auth/ without the token is
            # refused by CSRF; the same write echoing the token is served; and a
            # caller presenting only its key needs no token at all.
            print("\n--- CSRF on /api/ and /auth/ ---")
            cookies = "; ".join(f"{k}={v}" for k, v in admin.cookie_jar.items())
            r = http_post(
                f"{base}/api/orgs/acme/keys",
                body={"name": "cross-site key"},
                headers={"Cookie": cookies},
            )
            check("a cookie-carrying /api/ write without the token is refused", r, 403)
            check_true("refused by CSRF", "CSRF" in r.body, r.body[:200])
            r = admin.post("/api/orgs/acme/keys", {"name": "Token-echoing key"})
            check("the same write echoing the token is served", r, 201)
            r = admin.get("/manage/api-keys/")
            check_true(
                "and only the token-echoing write minted a key",
                "Token-echoing key" in r.body and "cross-site key" not in r.body,
            )

            r = http_post(
                f"{base}/auth/agent/logout", body="", headers={"Cookie": cookies}
            )
            check("a cookie-carrying /auth/ write without the token is refused", r, 403)
            r = admin.get("/dashboard/")
            check("and the forged sign-out ended nothing", r, 200)

            # The helpdesk's own management pages are outside the admin panel's
            # exemption, so a forged key mint from a cross-site form is refused.
            r = http_post(
                f"{base}/manage/api-keys/new",
                body="name=forged",
                headers={"Cookie": cookies},
                content_type="application/x-www-form-urlencoded",
            )
            check("a forged /manage/ form post is refused", r, 403)

            r = http_post(
                f"{base}/api/orgs/acme/keys",
                body={"name": "Key-minted key"},
                headers={"Authorization": f"Bearer {raw_key}"},
            )
            check("a key-only /api/ write needs no token", r, 201)
            check_true(
                "and mints under the key's organization",
                r.status == 201 and r.json["key"].startswith("sk_org_"),
                r.body[:200],
            )

            # Revoking the key cuts its access on the very next request.
            key_id = re.search(
                r"E2E Test Key</td>.*?/manage/api-keys/([^/\"]+)/revoke",
                admin.get("/manage/api-keys/").body,
                re.DOTALL,
            )
            check_true("the minted key's revoke link is listed", key_id is not None)
            if key_id:
                admin.form_post(f"/manage/api-keys/{key_id.group(1)}/revoke", {})
                r = Session(base).get(
                    "/api/tickets", headers={"Authorization": f"Bearer {raw_key}"}
                )
                check("a revoked key is refused", r, 401)

        # ── Custom Fields ────────────────────────────────────
        print("\n--- Custom Fields ---")
        r = admin.get("/manage/custom-fields/")
        check("custom fields page", r, 200)

        r = admin.form_post(
            "/manage/custom-fields/",
            {
                "schema_json": '[{"name": "department", "type": "text", "required": false}]',
            },
        )
        check("update custom fields schema", r, 302)

        r = admin.get("/manage/custom-fields/")
        check_true("schema persisted", "department" in r.body)

        # The schema is a JSON array of field objects; anything else is refused.
        for bad in ("not json", "5", '["department"]'):
            r = admin.form_post("/manage/custom-fields/", {"schema_json": bad})
            check(f"a schema of {bad!r} is refused", r, 400)

        # The professional plan caps custom fields at 50; a schema past the cap
        # is refused by the plan, not by a number written into this handler.
        oversize = ",".join(f'{{"name": "f{n}", "type": "text"}}' for n in range(60))
        r = admin.form_post("/manage/custom-fields/", {"schema_json": f"[{oversize}]"})
        check("a schema past the plan's cap is refused", r, 409)

        # ── Tags on Tickets ──────────────────────────────────
        print("\n--- Tag Management ---")
        r = admin.get("/tags/")
        check("tags page", r, 200)
        check_true("tags rendered", "billing" in r.body or "login" in r.body)

        # ── Search ───────────────────────────────────────────
        print("\n--- Search ---")
        r = admin.get("/search/?q=login")
        check("search with results", r, 200)
        check_true("search results page", "Search" in r.body)

        # ── Export ───────────────────────────────────────────
        print("\n--- Export ---")
        r = admin.get("/tickets/export/?format=csv")
        check("CSV export", r, 200)
        check_true("CSV has data", "ACME-" in r.body)

        r = admin.get("/tickets/export/?format=json")
        check("JSON export", r, 200)
        check_true("JSON has tickets", "tickets" in r.body)

        # ── Org Settings ─────────────────────────────────────
        print("\n--- Org Settings ---")
        r = admin.get("/manage/settings/")
        check("settings page", r, 200)
        check_true("settings has timezone", "America/New_York" in r.body)

        # ── Analytics ────────────────────────────────────────
        print("\n--- Analytics ---")
        r = admin.get("/dashboard/")
        check("dashboard page", r, 200)
        check_true("dashboard has stats", "Total Tickets" in r.body)

        r = admin.get("/analytics/agents/")
        check("agent stats partial", r, 200)

        r = admin.get("/analytics/teams/")
        check("team stats partial", r, 200)

        r = admin.get("/analytics/volume/")
        check("volume trends partial", r, 200)

        # ── Attachment routes exist ──────────────────────────
        print("\n--- Attachments ---")
        if tid:
            r = admin.get(f"/tickets/{tid}/attachments/")
            check("attachment list", r, 200)

        # ── Bulk ops (team_lead required, admin has it) ──────
        print("\n--- Bulk Operations ---")
        if tid:
            r = admin.form_post(
                "/tickets/bulk-update",
                {
                    "ticket_ids": tid,
                    "action": "change_priority",
                    "value": "1",
                },
            )
            check("bulk update", r, 302)

    # Summary
    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"HyperTicket Features: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print(f"{'=' * 60}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
