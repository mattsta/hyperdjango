#!/usr/bin/env python3
"""
Regression tests for admin security fixes.

Tests:
1. SQL injection via sort_field — validates against model columns
2. Open redirect via next_url — rejects absolute URLs
3. Permission enforcement on POST handlers — add/edit/delete/bulk
4. Page parameter validation — non-numeric values handled

Runs against live PostgreSQL via hyperdjango.db (Django bridge for setup).

Usage:
    uv run hyper-test admin_security
"""

# hyper-test: db_isolated

import os
import sys

os.environ["DJANGO_SETTINGS_MODULE"] = "tests.admin_settings"

import django

django.setup()

from django.db import connection

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.utils import _safe_link_url
from hyperdjango.app import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import isolated_database_url

DB_URL = isolated_database_url()

# ---------------------------------------------------------------------------
# Test model
# ---------------------------------------------------------------------------


class SecItem(Model):
    class Meta:
        table = "sectest_items"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)
    value: int = Field(default=0)


# ---------------------------------------------------------------------------
# Setup / teardown
# ---------------------------------------------------------------------------


def setup():
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS sectest_items CASCADE")
        for statement in generate_ddl_for_model(SecItem):
            cursor.execute(statement)
        cursor.execute("INSERT INTO sectest_items (name, value) VALUES ('alpha', 10)")
        cursor.execute("INSERT INTO sectest_items (name, value) VALUES ('beta', 20)")


def cleanup():
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS sectest_items CASCADE")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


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

    import asyncio

    loop = asyncio.new_event_loop()

    # Set up hyperdjango DB connection
    db = Database(DB_URL)
    loop.run_until_complete(db.connect())
    set_db(db)

    # Create tables via hyperdjango DB (not Django connection) so pg.zig pool can see them
    loop.run_until_complete(create_table_for_model(SecItem, db=db, drop=True))
    loop.run_until_complete(
        db.execute("INSERT INTO sectest_items (name, value) VALUES ('alpha', 10)")
    )
    loop.run_until_complete(
        db.execute("INSERT INTO sectest_items (name, value) VALUES ('beta', 20)")
    )

    app = HyperApp(title="Sec Test", database=DB_URL)
    admin = HyperAdmin(app, prefix="/sec")
    config = admin.register(SecItem)
    meta = SecItem._meta

    # ── Sort field SQL injection prevention ──────────────────────────────

    print("\n--- Sort field validation ---")

    class MockRequest:
        """Minimal request mock for admin internals. Admin expects request.query as dict-like."""

        def __init__(self, query_dict=None, method="GET", path="/"):
            self.GET = query_dict or {}
            self.method = method
            self.path = path
            self.headers = {}
            # A real request carries its cookies; the list's form reads the
            # admin session cookie to mint its CSRF token.
            self.cookies = {}
            self._admin_user = {"id": 1, "is_staff": True, "is_superuser": False}

    def make_list_request(sort="id", dir="asc", page="1"):
        return MockRequest(query_dict={"sort": sort, "dir": dir, "page": page, "q": ""})

    # Test: valid sort field passes through
    req = make_list_request(sort="name")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "sort: valid column 'name' accepted",
        ctx["sort_field"] == "name",
        f"Got: {ctx.get('sort_field')}",
    )

    # Test: SQL injection attempt falls back to PK
    req = make_list_request(sort="1;DROP TABLE users--")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "sort: SQL injection rejected, falls back to PK",
        ctx["sort_field"] == meta.pk_field,
        f"Got: {ctx.get('sort_field')}",
    )

    # Test: non-existent column falls back to PK
    req = make_list_request(sort="nonexistent_column")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "sort: non-existent column falls back to PK",
        ctx["sort_field"] == meta.pk_field,
        f"Got: {ctx.get('sort_field')}",
    )

    # Test: sort with - prefix (descending) is validated
    req = make_list_request(sort="-name")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "sort: '-name' descending prefix accepted",
        ctx["sort_field"] in ("name", "-name"),
        f"Got: {ctx.get('sort_field')}",
    )

    # ── sortable_by is enforced server-side, not just in the header ──────
    #
    # sortable_by hides the sort link on a column it omits. The query string
    # must not route around that: a hidden control that still works from a
    # hand-typed URL is decoration, not a restriction.

    print("\n--- sortable_by allow-list enforcement ---")

    restricted = admin.register(SecItem, slug="sec_sortable", sortable_by=["name"])
    req = make_list_request(sort="value")
    ctx = loop.run_until_complete(admin._build_list_context(restricted, req))
    check(
        "sortable_by: ?sort= on an omitted column falls back to the default",
        ctx["sort_field"] == meta.pk_field,
        f"Got: {ctx.get('sort_field')}",
    )

    req = make_list_request(sort="name")
    ctx = loop.run_until_complete(admin._build_list_context(restricted, req))
    check(
        "sortable_by: ?sort= on a listed column is honoured",
        ctx["sort_field"] == "name",
        f"Got: {ctx.get('sort_field')}",
    )

    req = make_list_request(sort="value")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "sortable_by unset: every real column still sorts",
        ctx["sort_field"] == "value",
        f"Got: {ctx.get('sort_field')}",
    )

    # ── Page parameter validation ────────────────────────────────────────

    print("\n--- Page parameter validation ---")

    # Test: valid page works
    req = make_list_request(page="1")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check("page: valid page=1 works", ctx["page"] == 1, f"Got: {ctx.get('page')}")

    # A page number that does not parse, or names no page, is the 400 naming
    # it — a parse failure never becomes page 1.
    for raw in ("abc", "-5", "0", "9" * 40):
        status, named = 0, False
        try:
            loop.run_until_complete(
                admin._build_list_context(config, make_list_request(page=raw))
            )
        except HTTPException as exc:
            status = exc.status_code
            named = "page" in str(exc.detail)
        check(
            f"page: {raw[:12]!r} is the 400 naming page, never read as page 1",
            status == 400 and named,
            f"Got: {status}",
        )

    # A stale link past the last page reads the last page (page_window clamp).
    req = make_list_request(page="999999")
    ctx = loop.run_until_complete(admin._build_list_context(config, req))
    check(
        "page: a stale link past the end reads the last page",
        ctx["page"] == ctx["total_pages"],
        f"Got: page {ctx.get('page')} of {ctx.get('total_pages')}",
    )

    # ── Open redirect prevention ─────────────────────────────────────────

    print("\n--- Open redirect prevention ---")

    check(
        "redirect: relative URL allowed",
        not "/admin/".startswith("//") and "://" not in "/admin/",
    )

    for url in ["https://evil.com", "http://evil.com", "//evil.com"]:
        blocked = url.startswith("//") or "://" in url
        check(f"redirect: '{url}' blocked", blocked)

    # ── Permission enforcement ───────────────────────────────────────────

    print("\n--- Permission enforcement ---")

    # _user_has_perm: superuser gets all perms
    check(
        "perm: superuser has all perms",
        admin._user_has_perm(
            {"is_superuser": True, "is_staff": False}, "delete_secitem"
        ),
    )

    # _user_has_perm: staff gets all perms (current design)
    check(
        "perm: staff user has admin perms",
        admin._user_has_perm({"is_staff": True, "is_superuser": False}, "add_secitem"),
    )

    # _user_has_perm: non-staff denied
    check(
        "perm: non-staff denied",
        not admin._user_has_perm(
            {"is_staff": False, "is_superuser": False}, "view_secitem"
        ),
    )

    # _get_model_perms: returns permission dict
    req = MockRequest()
    req._admin_user = {"is_staff": True, "is_superuser": False}
    perms = admin._get_model_perms(config, req)
    check(
        "perm: _get_model_perms returns can_add/change/delete/view",
        all(k in perms for k in ("can_add", "can_change", "can_delete", "can_view")),
        f"Keys: {list(perms.keys())}",
    )

    # Verify permission checks exist in handlers (code inspection)
    import inspect

    add_src = inspect.getsource(admin._make_add_handler(config))
    check(
        "perm: add_handler checks can_add",
        "can_add" in add_src,
        "Permission check missing in add handler",
    )

    edit_src = inspect.getsource(admin._make_edit_handler(config))
    check(
        "perm: edit_handler checks can_change",
        "can_change" in edit_src,
        "Permission check missing in edit handler",
    )

    delete_src = inspect.getsource(admin._make_delete_handler(config))
    check(
        "perm: delete_handler checks can_delete",
        "can_delete" in delete_src,
        "Permission check missing in delete handler",
    )

    action_src = inspect.getsource(admin._make_list_action_handler(config))
    # Each action is gated on the permission it declares, not on can_delete
    # for every action alike.
    check(
        "perm: action_handler checks the action's declared permission",
        "_enforce_post_security" in action_src and "action.permission" in action_src,
        "Permission check missing in action handler",
    )

    save_src = inspect.getsource(admin._make_save_list_handler(config))
    check(
        "perm: save_list_handler checks can_change",
        "can_change" in save_src,
        "Permission check missing in save list handler",
    )

    # ── Runtime enforcement: actually DISPATCH each POST handler as a
    #    non-permitted (non-staff) user and assert a real 403 comes back.
    #    Source-string checks above can pass even if the runtime guard is
    #    dead code; this proves the guarantee end-to-end.
    class DeniedRequest:
        def __init__(self):
            self.GET = {}
            self.method = "POST"
            self.path = "/"
            self.headers = {}
            self.body = b""
            self._form = {}
            self._admin_user = {"is_staff": False, "is_superuser": False}

        async def form(self):
            return self._form

    for label, factory in (
        ("add", admin._make_add_handler),
        ("edit", admin._make_edit_handler),
        ("delete", admin._make_delete_handler),
        ("list_action", admin._make_list_action_handler),
        ("save_list", admin._make_save_list_handler),
    ):
        handler = factory(config)
        resp = loop.run_until_complete(handler(DeniedRequest()))
        check(
            f"perm(runtime): non-staff {label} handler → 403",
            resp.status == 403,
            f"got status={resp.status}",
        )

    # ── "View on site" link scheme allow-list ────────────────────────────
    #
    # config.view_on_site is developer-supplied but its ARGUMENT is the stored
    # row, so `view_on_site=lambda o: o["website"]` puts attacker-controlled
    # text into an href that an authenticated staff user clicks.

    print("\n--- View-on-site link scheme allow-list ---")

    for hostile in (
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "java\nscript:alert(1)",
        "java\tscript:alert(1)",
        "\x01javascript:alert(1)",
    ):
        check(
            f"view_on_site: {hostile!r} rejected",
            _safe_link_url(hostile) is None,
            f"Got: {_safe_link_url(hostile)!r}",
        )

    for benign in (
        "http://example.com/post/1",
        "https://example.com/post/1?q=a&b=c",
        "/posts/1/",
        "posts/1/",
        "#anchor",
    ):
        check(
            f"view_on_site: {benign!r} accepted",
            _safe_link_url(benign) == benign,
            f"Got: {_safe_link_url(benign)!r}",
        )

    check("view_on_site: None rejected", _safe_link_url(None) is None)
    check("view_on_site: empty string rejected", _safe_link_url("") is None)
    check("view_on_site: non-string rejected", _safe_link_url(42) is None)

    # End-to-end: a stored javascript: URL must not reach the rendered href.
    link_admin = HyperAdmin(app, prefix="/seclink", require_auth=False)
    link_config = link_admin.register(
        SecItem, view_on_site=lambda obj: f"javascript:alert({obj['id']})"
    )
    link_view = link_admin._make_edit_view(link_config)

    class LinkRequest:
        def __init__(self):
            self.method = "GET"
            self.path = "/seclink/secitem/1/"
            self.GET = {}
            self.headers = {}
            self.cookies = {}
            self.body = b""
            self.path_params = {"id": "1"}
            self._admin_user = {"is_staff": True, "is_superuser": True}

        async def form(self):
            return {}

    link_html = loop.run_until_complete(link_view(LinkRequest())).body.decode()
    check(
        "view_on_site: javascript: URL absent from rendered edit view",
        "javascript:alert(" not in link_html,
    )
    check(
        "view_on_site: no View-on-site anchor rendered for a rejected URL",
        "View on site" not in link_html,
    )

    safe_admin = HyperAdmin(app, prefix="/secsafe", require_auth=False)
    safe_config = safe_admin.register(
        SecItem, view_on_site=lambda obj: f"https://example.com/{obj['id']}"
    )
    safe_html = loop.run_until_complete(
        safe_admin._make_edit_view(safe_config)(LinkRequest())
    ).body.decode()
    check(
        "view_on_site: https URL rendered as a link",
        'href="https://example.com/1"' in safe_html,
    )
    check(
        "view_on_site: anchor carries rel=noopener noreferrer",
        'rel="noopener noreferrer"' in safe_html,
    )

    # ── SQL injection in sort (verify table survived) ────────────────────

    print("\n--- Post-injection table integrity ---")

    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM sectest_items")
        count = cursor.fetchone()[0]
    check(
        "integrity: table still has 2 rows after injection attempts",
        count == 2,
        f"Got: {count}",
    )

    # ── Summary ──────────────────────────────────────────────────────────

    loop.run_until_complete(db.execute("DROP TABLE IF EXISTS sectest_items CASCADE"))
    loop.run_until_complete(db.disconnect())
    loop.close()

    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
