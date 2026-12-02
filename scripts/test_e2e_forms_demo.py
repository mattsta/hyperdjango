"""
End-to-end tests for Forms Demo example.

# hyper-test: e2e

The demo used to keep its own ``forms_users`` table with a ``password_hash``
column its registration form filled by hashing the password itself: a second
identity authority beside ``hyper_users`` that nothing else on the platform —
sign-in, RBAC, the admin, the password policy's other callers — could see.
Its accounts are platform users now: the registration form creates one with
``hyperdjango.auth.signin.register`` and signs it in, sign-in / sign-out /
password change are ``mount_account_routes``, and the ticket queue and
attachment deletion are staff routes read from the session's RBAC groups.

Tests:
  - The schema holds no service user table and no password column outside
    ``hyper_users``; a ticket's author is a foreign key to ``hyper_users``
  - Health + readiness
  - Contact form: render, valid submit, field validation errors, cross-field validation
  - Register form: render, valid submit (an argon2id ``hyper_users`` row,
    signed in), weak password, password mismatch, duplicate username (409)
  - Staff routes: the ticket queue and attachment deletion refuse a plain
    session with 403 and serve an admin
  - Password change: a wrong current password is a 400 naming the field
  - Ticket ModelForm: render, valid submit, field validation
  - JSON validation API, uploads, FileField lifecycle
"""

import asyncio
import json
import sys
import time
from dataclasses import dataclass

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
from hyperdjango.testkit.reads import JSONObject, field, nullable, obj, objs, strs

DB_URL = isolated_database_url()
#: The service's uploads go to the storage the settings name; the test keeps
#: them in the server process's memory instead of on the host's disk.
STORAGE_ENV = {"HYPER_DEFAULT_FILE_STORAGE": "memory"}
NEW_PASSWORD = "quartz-meadow-lantern-83"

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


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the schema the service was set up in actually holds."""

    service_tables: tuple[str, ...]
    password_tables: tuple[str, ...]
    author_fk_target: str


async def _read_catalog() -> Catalog:
    db = Database(DB_URL)
    await db.connect()
    try:
        tables = await db.query(
            "SELECT c.relname AS name FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') "
            "AND c.relname LIKE 'forms%' ORDER BY 1"
        )
        password_tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        target = await db.query_val(
            "SELECT con.confrelid::regclass::text FROM pg_constraint con "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid "
            "AND a.attnum = con.conkey[1] "
            "WHERE con.conrelid = to_regclass('forms_tickets') "
            "AND con.contype = 'f' AND a.attname = 'author_id'"
        )
    finally:
        await db.disconnect()
    return Catalog(
        service_tables=tuple(row["name"] for row in tables),
        password_tables=tuple(row["name"] for row in password_tables),
        author_fk_target=str(target),
    )


async def _password_hash_of(username: str) -> str:
    db = Database(DB_URL)
    await db.connect()
    try:
        value = await db.query_val(
            "SELECT password_hash FROM hyper_users WHERE username = $1", username
        )
    finally:
        await db.disconnect()
    return "" if value is None else str(value)


def _signed_in(base: str, username: str, password: str) -> Session:
    session = Session(base)
    session.get("/auth/login")  # the CSRF cookie the JSON post echoes
    r = session.post("/auth/login", body={"username": username, "password": password})
    ok(f"{username} signs in", r.status == 200, f"{r.status} {r.body[:200]}")
    return session


def _uploads(s: Session) -> JSONObject:
    """The upload listing: ``count`` and the newest-first ``documents``."""
    return s.get("/api/uploads").expect(200)


def _upload_count(s: Session) -> int:
    return field(_uploads(s), "count", int)


def _document_named(s: Session, filename: str) -> JSONObject:
    """The one stored document named ``filename``."""
    rows = [
        d
        for d in objs(_uploads(s), "documents")
        if field(d, "filename", str) == filename
    ]
    if len(rows) != 1:
        raise AssertionError(f"expected one document {filename!r}, found {len(rows)}")
    return rows[0]


def _attachment_count(base: str) -> int:
    return field(http_get(f"{base}/api/attachments").expect(200), "count", int)


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("Forms Demo E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["forms_demo"]
    ts = str(int(time.time()) % 100000)

    hyper_setup("services.forms_demo.app:app", seed="services.forms_demo.seed:run")

    # ── One identity authority ──
    catalog = asyncio.run(_read_catalog())
    ok(
        "no service user table (only the demo's own content tables)",
        catalog.service_tables
        == ("forms_attachments", "forms_documents", "forms_tickets"),
        str(catalog.service_tables),
    )
    ok(
        "no password column outside hyper_users",
        catalog.password_tables == ("hyper_users",),
        str(catalog.password_tables),
    )
    ok(
        "a ticket's author is a hyper_users row",
        catalog.author_fk_target == "hyper_users",
        catalog.author_fk_target,
    )

    with AppRunner(
        "services.forms_demo.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
        env=STORAGE_ENV,
    ) as runner:
        base = runner.url()
        s = Session(base)
        print(f"\nServer running at {base}\n")

        # ── Health ──
        print("--- Health ---")
        r = http_get(f"{base}/health")
        check("Health 200", r, 200)
        r = http_get(f"{base}/ready")
        check("Ready 200", r, 200)
        ready = r.expect(200)
        ok("Ready status ok", field(ready, "status", str) == "ok")
        ok("Ready has checks", field(ready, "checks.database", str) == "ok")

        # ── Home ──
        print("\n--- Home ---")
        r = http_get(f"{base}/")
        check("Home 200", r, 200)
        ok("Home has links", "/contact" in r.body and "/register" in r.body)

        # ── Contact Form: render ──
        print("\n--- Contact Form ---")
        r = s.get("/contact")
        check("Contact page 200", r, 200)
        ok("Has form fields", "name" in r.body.lower() and "email" in r.body.lower())
        ok("Has priority select", "priority" in r.body.lower())
        ok("Has submit button", "Send Message" in r.body)

        # Contact: valid submit
        r = s.post(
            "/contact",
            body=(
                "name=Test+User&email=test@example.com&subject=Hello+World"
                "&message=This+is+a+test+message+with+enough+length"
                "&priority=normal&agree_terms=on"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Valid contact submit",
            r.status == 200 and "success" in r.body.lower(),
            f"status={r.status}",
        )

        # Contact: missing required field
        r = s.post(
            "/contact",
            body=(
                "name=&email=test@example.com&subject=Hi&message=Short&priority=normal"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Missing name shows error",
            r.status == 200
            and ("error" in r.body.lower() or "required" in r.body.lower()),
            f"status={r.status}",
        )

        # Contact: invalid email
        r = s.post(
            "/contact",
            body=(
                "name=Test&email=notanemail&subject=Hello+Test&message=Long+enough+message+here"
                "&priority=normal&agree_terms=on"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Invalid email shows error",
            r.status == 200 and "sent successfully" not in r.body.lower(),
            f"status={r.status} body_start={r.body[:200]!r}",
        )

        # Contact: cross-field (urgent without due_date)
        r = s.post(
            "/contact",
            body=(
                "name=Test+User&email=test@example.com&subject=Urgent+Request"
                "&message=This+is+urgent+please+help+us+quickly"
                "&priority=urgent&agree_terms=on"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Urgent without due_date shows error",
            r.status == 200 and "due" in r.body.lower(),
            f"status={r.status}",
        )

        # ── Register Form ──
        print("\n--- Register Form ---")
        r = s.get("/register")
        check("Register page 200", r, 200)
        ok("Has password fields", "password" in r.body.lower())

        # Valid registration
        r = s.post(
            "/register",
            body=(
                f"username=newuser_{ts}&email=new@example.com"
                f"&password={SEED_PASSWORD}&password_confirm={SEED_PASSWORD}"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Valid register succeeds",
            r.status == 200 and "signed in" in r.body.lower(),
            f"status={r.status}",
        )
        stored = asyncio.run(_password_hash_of(f"newuser_{ts}"))
        ok(
            "the account is an argon2id hyper_users row",
            stored.startswith("$argon2id$"),
            stored[:20],
        )
        r = s.get("/")
        ok(
            "registration signed the account in",
            f"newuser_{ts}" in r.body,
            r.body[:200],
        )

        # A password the policy refuses: the message beside the field, 400,
        # and the username stays free.
        r = s.post(
            "/register",
            body=(
                f"username=weak_{ts}&email=weak@example.com"
                "&password=password123&password_confirm=password123"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok("Weak password → 400", r.status == 400, f"status={r.status}")
        ok("Weak password names the reason", "too common" in r.body, r.body[:200])
        r = s.post(
            "/register",
            body=(
                f"username=weak_{ts}&email=weak@example.com"
                f"&password={SEED_PASSWORD}&password_confirm={SEED_PASSWORD}"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Refused registration left the username free",
            r.status == 200 and "signed in" in r.body.lower(),
            f"status={r.status}",
        )

        # Password mismatch
        r = s.post(
            "/register",
            body=(
                f"username=mismatch_{ts}&email=mis@example.com"
                f"&password={SEED_PASSWORD}&password_confirm=different456"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Password mismatch shows error",
            r.status == 200
            and ("match" in r.body.lower() or "error" in r.body.lower()),
        )

        # Duplicate username
        r = s.post(
            "/register",
            body=(
                f"username=newuser_{ts}&email=dup@example.com"
                f"&password={SEED_PASSWORD}&password_confirm={SEED_PASSWORD}"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Duplicate username → 409 beside the field",
            r.status == 409 and "taken" in r.body.lower(),
            f"status={r.status}",
        )

        # ── Staff routes and the password change ──
        print("\n--- Staff routes (RBAC) ---")
        member = _signed_in(base, f"newuser_{ts}", SEED_PASSWORD)
        admin = _signed_in(base, "admin", ADMIN_PASSWORD)
        r = Session(base).get("/tickets")
        ok(
            "anonymous ticket queue → sign-in redirect",
            r.status in (302, 303) and "/auth/login" in r.headers.get("location", ""),
            f"status={r.status}",
        )
        r = member.get("/tickets")
        check("plain session: ticket queue 403", r, 403)
        r = admin.get("/tickets")
        check("staff session: ticket queue 200", r, 200)

        print("\n--- Password change ---")
        r = member.post(
            "/auth/password",
            body={"current_password": "not-the-password", "new_password": NEW_PASSWORD},
        )
        ok(
            "wrong current password → 400 naming current_password",
            is_unified(r, 400) and bool(obj(r.object(), "errors")["current_password"]),
            f"{r.status} {r.body[:200]}",
        )
        r = member.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": NEW_PASSWORD},
        )
        check("right current password → 200", r, 200)
        stale = Session(base)
        stale.get("/auth/login")
        r = stale.post(
            "/auth/login",
            body={"username": f"newuser_{ts}", "password": SEED_PASSWORD},
        )
        check("the old password no longer signs in", r, 401)
        _signed_in(base, f"newuser_{ts}", NEW_PASSWORD)

        # ── Ticket ModelForm ──
        print("\n--- Ticket ModelForm ---")
        r = s.get("/tickets/new")
        check("Ticket form page 200", r, 200)
        ok(
            "Has ModelForm fields",
            "title" in r.body.lower() and "category" in r.body.lower(),
        )
        ok("Has Enum choices", "bug" in r.body.lower() or "feature" in r.body.lower())

        # Valid ticket
        r = s.post(
            "/tickets/new",
            body=(
                f"title=Test+Ticket+{ts}&description=A+test+ticket"
                f"&category=bug&priority=high&email=test@example.com"
                f"&budget=99.99&is_urgent=on"
            ),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Valid ticket created",
            r.status == 200 and "success" in r.body.lower(),
            f"status={r.status}",
        )

        # Ticket list shows new ticket
        r = admin.get("/tickets")
        check("Ticket list 200", r, 200)
        ok("Ticket list has the new ticket", f"Test Ticket {ts}" in r.body)

        # Missing required title
        r = s.post(
            "/tickets/new",
            body=("title=&description=No+title&category=bug&priority=normal"),
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Missing title shows error",
            r.status == 200
            and "created successfully" not in r.body.lower()
            and ("error" in r.body.lower() or "required" in r.body.lower()),
            f"status={r.status} body_start={r.body[:200]!r}",
        )

        # ── JSON Validation API ──
        print("\n--- JSON Validation ---")
        r = http_post(
            f"{base}/api/validate/contact",
            body=json.dumps(
                {
                    "name": "Test",
                    "email": "test@example.com",
                    "subject": "Hello World",
                    "message": "A sufficiently long message for validation",
                    "priority": "normal",
                    "agree_terms": "on",
                }
            ),
        )
        check("Validate API 200", r, 200)
        verdict = r.expect(200)
        ok("Valid form returns valid=true", field(verdict, "valid", bool))
        ok("a valid form carries no errors", obj(verdict, "errors") == {})

        r = http_post(
            f"{base}/api/validate/contact",
            body=json.dumps(
                {
                    "name": "",
                    "email": "bad",
                    "subject": "Hi",
                    "message": "Short",
                    "priority": "normal",
                }
            ),
        )
        check("Validate invalid 200", r, 200)
        verdict = r.expect(200)
        ok("Invalid form returns valid=false", not field(verdict, "valid", bool))
        ok("Has error details", len(obj(verdict, "errors")) > 0)

        # ── File Upload ────────────────────────────────────────
        print("\n--- File Upload ---")

        r = s.get("/upload")
        check("Upload page 200", r, 200)
        ok("Upload page has form", "file" in r.body)
        ok("Upload page shows allowed extensions", "csv" in r.body or "txt" in r.body)

        # Upload API list (should be empty initially)
        r = s.get("/api/uploads")
        check("Upload API 200", r, 200)
        initial_count = field(r.expect(200), "count", int)
        ok("Upload API count starts empty", initial_count == 0, str(initial_count))

        # Upload a valid .txt file via multipart
        r = s.post_multipart(
            "/upload",
            fields={
                "file": ("test_doc.txt", b"Hello from the E2E test!", "text/plain"),
            },
        )
        ok(
            "Upload valid file",
            r.status == 200 and "Uploaded" in r.body,
            f"got {r.status}",
        )

        # Verify file appears in API list
        listing = _uploads(s)
        count = field(listing, "count", int)
        ok(
            "Upload count increased by one",
            count == initial_count + 1,
            f"was {initial_count}, now {count}",
        )
        doc = objs(listing, "documents")[0]
        ok("Upload has filename", field(doc, "filename", str) == "test_doc.txt")
        ok("Upload has size", field(doc, "size", int) == 24)
        doc_id = field(doc, "id", int)

        # Download the uploaded file
        r = s.get(f"/upload/{doc_id}/download")
        check("Download uploaded file", r, 200)
        ok("Download has content", "Hello from the E2E test!" in r.body)
        ok(
            "Download has disposition header",
            "attachment" in r.headers.get("content-disposition", ""),
        )

        # The upload policy decides the stored type: markup sent as a .txt
        # declared text/html is stored and served as plain text, a download
        # the browser may not re-type.
        r = s.post_multipart(
            "/upload",
            fields={"file": ("page.txt", b"<script>alert(1)</script>", "text/html")},
        )
        ok("Upload markup as .txt", r.status == 200 and "Uploaded" in r.body)
        page = _document_named(s, "page.txt")
        ok(
            "the stored type is the policy's, not the declared one",
            field(page, "content_type", str) == "text/plain; charset=utf-8",
            repr(page),
        )
        r = s.get(f"/upload/{field(page, 'id', int)}/download")
        ok(
            "served as text/plain, nosniff, as a download",
            r.headers.get("content-type", "").startswith("text/plain")
            and r.headers.get("x-content-type-options") == "nosniff"
            and r.headers.get("content-disposition", "").startswith("attachment;"),
            repr(dict(r.headers)),
        )

        # An image the policy shows inline is served inline; markup named as
        # an image is refused by its signature.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        r = s.post_multipart("/upload", fields={"file": ("dot.png", png, "image/png")})
        ok("Upload a PNG", r.status == 200 and "Uploaded" in r.body)
        dot = _document_named(s, "dot.png")
        r = s.get(f"/upload/{field(dot, 'id', int)}/download")
        ok(
            "an inline-safe image is shown in place",
            r.headers.get("content-type") == "image/png"
            and r.headers.get("content-disposition", "").startswith("inline;"),
            repr(dict(r.headers)),
        )
        r = s.post_multipart(
            "/upload",
            fields={"file": ("fake.png", b"<svg onload=alert(1)>", "image/png")},
        )
        ok(
            "markup named .png is refused",
            r.status == 200 and "not a .png file" in r.body,
            f"got {r.status}",
        )

        # Upload a .csv file
        r = s.post_multipart(
            "/upload",
            fields={
                "file": ("data.csv", b"name,age\nalice,30\nbob,25", "text/csv"),
            },
        )
        ok("Upload CSV", r.status == 200 and "Uploaded" in r.body, f"got {r.status}")

        # Several files under one name — <input type=file multiple> — are all
        # stored; the parser used to keep only the last one.
        before = _upload_count(s)
        r = s.post_multipart(
            "/upload",
            fields={
                "file": [
                    ("one.txt", b"first file", "text/plain"),
                    ("two.txt", b"second file", "text/plain"),
                ],
            },
        )
        ok(
            "Upload two files at once",
            r.status == 200 and "one.txt" in r.body and "two.txt" in r.body,
            f"got {r.status}",
        )
        listing = _uploads(s)
        names = [field(d, "filename", str) for d in objs(listing, "documents")[:2]]
        ok(
            "both files of a multiple upload are stored",
            field(listing, "count", int) == before + 2
            and sorted(names) == ["one.txt", "two.txt"],
            repr(names),
        )

        # One bad file in a multiple upload refuses the upload: nothing stored.
        r = s.post_multipart(
            "/upload",
            fields={
                "file": [
                    ("fine.txt", b"ok", "text/plain"),
                    ("bad.exe", b"MZ", "application/octet-stream"),
                ],
            },
        )
        after = _upload_count(s)
        ok(
            "a multiple upload holding a disallowed file stores none of it",
            r.status == 200 and "not allowed" in r.body and after == before + 2,
            f"got {r.status}, count {after}",
        )

        # Reject disallowed extension
        r = s.post_multipart(
            "/upload",
            fields={
                "file": ("malware.exe", b"MZ\x90\x00", "application/octet-stream"),
            },
        )
        ok(
            "Reject .exe extension",
            r.status == 200 and "not allowed" in r.body,
            f"got {r.status}, body: {r.body[:200]}",
        )

        # Reject no file
        r = s.post(
            "/upload",
            body="",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "Reject empty upload",
            r.status == 200 and ("No file" in r.body or "error" in r.body.lower()),
        )

        # Download non-existent file → 404
        r = s.get("/upload/999999/download")
        check("Download non-existent 404", r, 404)

        # ── FileField Lifecycle (Attachment API) ───────────────
        print("\n--- FileField Lifecycle ---")

        # List attachments (empty)
        r = http_get(f"{base}/api/attachments")
        check("Attachments list 200", r, 200)
        listed = r.expect(200)
        ok(
            "attachments initially empty",
            field(listed, "count", int) == 0 and objs(listed, "attachments") == [],
        )

        # Upload attachment with FileField
        r = s.post_multipart(
            "/api/attachments",
            fields={
                "title": "E2E Test Doc",
                "document": ("report.txt", b"E2E FileField test content", "text/plain"),
            },
        )
        check("Create attachment 201", r, 201)
        created = r.expect(201)
        att_id = field(created, "id", int)
        ok("attachment has id", att_id > 0)
        ok("attachment has document_url", field(created, "document_url", str) != "")
        ok(
            "attachment without a thumbnail has a null thumbnail_url",
            nullable(created, "thumbnail_url", str) is None,
        )
        ok("attachment size correct", field(created, "size", int) == 26)

        # Download the attachment
        r = http_get(f"{base}/api/attachments/{att_id}/download")
        check("Download attachment 200", r, 200)
        ok("download content matches", "E2E FileField test content" in r.body)
        ok(
            "download has Content-Disposition",
            "attachment" in r.headers.get("content-disposition", ""),
        )

        # List attachments (should have 1)
        ok("attachments count 1", _attachment_count(base) == 1)

        # Upload with invalid image extension for thumbnail
        r = s.post_multipart(
            "/api/attachments",
            fields={
                "title": "Bad Thumb",
                "document": ("valid.txt", b"ok", "text/plain"),
                "thumbnail": ("bad.exe", b"nope", "application/octet-stream"),
            },
        )
        check("Invalid thumbnail extension 400", r, 400)

        # Delete attachment (cascade — removes files too): staff only
        r = member.delete(f"/api/attachments/{att_id}")
        check("plain session: delete attachment 403", r, 403)
        r = admin.delete(f"/api/attachments/{att_id}")
        check("Delete attachment 200", r, 200)
        deleted = r.expect(200)
        ok(
            "delete confirmed",
            field(deleted, "deleted", bool) and field(deleted, "id", int) == att_id,
        )

        # Verify download now 404
        r = http_get(f"{base}/api/attachments/{att_id}/download")
        check("Deleted attachment 404", r, 404)

        # Verify list now empty
        ok("attachments empty after delete", _attachment_count(base) == 0)

        # Delete non-existent attachment
        r = admin.delete("/api/attachments/99999")
        check("Delete non-existent 404", r, 404)

        # Upload without document → 400
        r = s.post_multipart(
            "/api/attachments",
            fields={"title": "No File"},
        )
        check("No document 400", r, 400)

        # Two documents for the one document field → 400 naming the field;
        # neither is kept as "the" document.
        r = s.post_multipart(
            "/api/attachments",
            fields={
                "title": "Two Docs",
                "document": [
                    ("a.txt", b"a", "text/plain"),
                    ("b.txt", b"b", "text/plain"),
                ],
            },
        )
        check("Two documents 400", r, 400)
        ok(
            "the refusal names the document field",
            is_unified(r, 400)
            and strs(r.object(), "errors.document") == ["Expected one file, got 2"],
            r.body[:300],
        )
        ok("a refused attachment stores nothing", _attachment_count(base) == 0)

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
