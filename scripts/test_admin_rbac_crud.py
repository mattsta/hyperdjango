"""
Tests for RBAC admin CRUD: object permissions, permission rules, field permissions.

Validates that all 3 new RBAC entity types are registered in admin with
correct list_display, fieldsets, and CRUD operations via the admin interface.

Tables are created once and emptied between cases with the suite's row-level
reset (``reset_tables``). The one exception is the audit-isolation case, which
drops the audit table on purpose: a missing table is its subject.
"""

# hyper-test: db_isolated

import asyncio
import inspect
import sys
from dataclasses import dataclass, field

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import RBAC_MODELS, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.tenancy import TenantKey, TenantMixin, tenant_context
from hyperdjango.testkit import isolated_database_url
from hyperdjango.testkit.tablereset import reset_tables

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"

# This file creates, drops and re-creates its tables and asserts on rows at
# known primary keys, so it needs the database of its own that its db_isolated
# marker asks the runner for. Taking the shared development database when no
# locator is set is what let two runs destroy each other's fixtures.
DB_URL = isolated_database_url()


async def _fresh_rbac(db: Database) -> None:
    """Empty RBAC tables for the next test, with identities starting over.

    The tables are created the first time and emptied after that, by row
    operations (``reset_tables``): a TRUNCATE gave every table, index, TOAST
    relation and identity sequence a new file on every test — ~80 files — and
    under a full suite's filesystem and catalogue load one such TRUNCATE ran
    21 s, taking this file past its time limit while exercising nothing the
    tests are about. A lock another transaction holds on the tables ends the
    reset with the holder named instead of waiting for the file's timeout.
    """
    await ensure_rbac_tables(db)
    await reset_tables(db, RBAC_MODELS)


results = []
test_funcs = []


def test(name):
    def decorator(func):
        test_funcs.append((name, func))
        return func

    return decorator


def check(label, condition):
    results.append((label, condition))
    symbol = "✓" if condition else "✗"
    print(f"  {symbol} {label}")


def make_admin():
    """Create a HyperAdmin with all auth models registered."""
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.app import HyperApp

    app = HyperApp(title="RBAC Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=False)
    admin.register_auth_models()
    return admin


# ═══════════════════════════════════════════════════════════════════════════
# Registration Tests
# ═══════════════════════════════════════════════════════════════════════════


@test("registration: all RBAC models registered in admin")
async def test_registration():
    admin = make_admin()
    check("object-permissions registered", "object-permissions" in admin._models)
    check("permission-rules registered", "permission-rules" in admin._models)
    check("field-permissions registered", "field-permissions" in admin._models)


@test("registration: object-permissions config correct")
async def test_objperm_config():
    admin = make_admin()
    cfg = admin._models["object-permissions"]
    check("list_display has object_model", "object_model" in cfg.list_display)
    check("list_display has object_id", "object_id" in cfg.list_display)
    check("list_display has user_id", "user_id" in cfg.list_display)
    check("list_display has group_id", "group_id" in cfg.list_display)
    check("has fieldsets", len(cfg.fieldsets) == 3)
    check("fieldset 0 title=Target", cfg.fieldsets[0].title == "Target")
    check("fieldset 1 title=Permission", cfg.fieldsets[1].title == "Permission")
    check("fieldset 2 title=Grant To", cfg.fieldsets[2].title == "Grant To")


@test("registration: permission-rules config correct")
async def test_rule_config():
    admin = make_admin()
    cfg = admin._models["permission-rules"]
    check("list_display has rule_type", "rule_type" in cfg.list_display)
    check("list_display has is_deny", "is_deny" in cfg.list_display)
    check("list_display has priority", "priority" in cfg.list_display)
    check("has 4 fieldsets (Rule, Config, Scope, Behavior)", len(cfg.fieldsets) == 4)
    check("fieldset 0 title=Rule", cfg.fieldsets[0].title == "Rule")
    check(
        "fieldset 1 title=Rule Configuration",
        cfg.fieldsets[1].title == "Rule Configuration",
    )
    check(
        "structured fields: _rc_owner_field",
        "_rc_owner_field" in cfg.fieldsets[1].fields,
    )
    check("structured fields: _rc_start", "_rc_start" in cfg.fieldsets[1].fields)
    check("structured fields: _rc_ranges", "_rc_ranges" in cfg.fieldsets[1].fields)
    check("rule_config excluded from form", "rule_config" in (cfg.exclude_fields or []))


@test("registration: field-permissions config correct")
async def test_fieldperm_config():
    admin = make_admin()
    cfg = admin._models["field-permissions"]
    check("list_display has model_name", "model_name" in cfg.list_display)
    check("list_display has field_name", "field_name" in cfg.list_display)
    check("list_display has access", "access" in cfg.list_display)
    check("has fieldsets", len(cfg.fieldsets) == 3)
    check("access in Access fieldset", "access" in cfg.fieldsets[1].fields)


@test("registration: group shows hierarchy fields")
async def test_group_hierarchy_fields():
    admin = make_admin()
    cfg = admin._models["groups"]
    check("group list_display has parent_id", "parent_id" in cfg.list_display)
    check("group list_display has priority", "priority" in cfg.list_display)
    check(
        "group has Hierarchy fieldset",
        any(fs.title == "Hierarchy" for fs in cfg.fieldsets),
    )
    hierarchy_fs = next(fs for fs in cfg.fieldsets if fs.title == "Hierarchy")
    check("parent_id in Hierarchy", "parent_id" in hierarchy_fs.fields)
    check("priority in Hierarchy", "priority" in hierarchy_fs.fields)


# ═══════════════════════════════════════════════════════════════════════════
# CRUD Tests (with real DB)
# ═══════════════════════════════════════════════════════════════════════════


@test("crud: object permission create and list")
async def test_objperm_crud():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Create test data
    alice = await checker.create_user("alice", FIXTURE_PASSWORD, is_staff=True)
    await checker.create_default_permissions("post", "Post")

    # Grant object permission
    await checker.grant_object_perm("change_post", "post", "42", user_id=alice.id)

    # Verify via direct query
    rows = await db.query(
        "SELECT * FROM hyper_object_permissions WHERE user_id = $1 AND object_id = $2",
        alice.id,
        "42",
    )
    check("object perm row created in DB", len(rows) >= 1)

    # Revoke
    await checker.revoke_object_perm("change_post", "post", "42", user_id=alice.id)
    rows_after = await db.query(
        "SELECT * FROM hyper_object_permissions WHERE user_id = $1 AND object_id = $2",
        alice.id,
        "42",
    )
    check("object perm row deleted after revoke", len(rows_after) == 0)

    await db.disconnect()


@test("crud: permission rule create and query")
async def test_rule_crud():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    bob = await checker.create_user("bob", FIXTURE_PASSWORD, is_staff=True)
    await checker.create_default_permissions("post", "Post")
    editors = await checker.create_group("editors")

    # Add rule
    await checker.add_rule(
        "change_post",
        "post",
        "is_owner",
        {"owner_field": "author_id"},
        group_id=editors.id,
    )

    rows = await db.query("SELECT * FROM hyper_permission_rules")
    check("rule row created", len(rows) >= 1)
    row = rows[0]
    rule_type = row["rule_type"] if isinstance(row, dict) else row[2]
    check("rule_type is is_owner", rule_type == "is_owner")

    await db.disconnect()


@test("crud: field permission create and query")
async def test_fieldperm_crud():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    viewers = await checker.create_group("viewers")

    # Set field access
    await checker.set_field_access(
        "employee", "salary", access="hidden", group_id=viewers.id
    )
    await checker.set_field_access(
        "employee", "ssn", access="readonly", group_id=viewers.id
    )

    rows = await db.query(
        "SELECT * FROM hyper_field_permissions WHERE group_id = $1", viewers.id
    )
    check("2 field permission rows created", len(rows) == 2)

    await db.disconnect()


@test("admin hierarchy: _load_user_permissions uses CTE for inherited perms")
async def test_admin_hierarchy_perms():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Create hierarchy: viewer → editor → admin
    viewer = await checker.create_group("viewer")
    editor = await checker.create_group("editor", parent_id=viewer.id)
    admin_group = await checker.create_group("admin", parent_id=editor.id)

    await checker.create_default_permissions("post", "Post")
    await checker.grant_group_perm(viewer.id, "view_post", "post")
    await checker.grant_group_perm(editor.id, "change_post", "post")
    await checker.grant_group_perm(admin_group.id, "delete_post", "post")

    hieradmin = await checker.create_user("hieradmin", FIXTURE_PASSWORD, is_staff=True)
    await checker.add_user_to_group(hieradmin.id, admin_group.id)

    # Simulate admin's _load_user_permissions
    admin = make_admin()
    admin._db = db
    user_dict = {"id": hieradmin.id, "is_superuser": False, "is_staff": True}
    await admin._load_user_permissions(user_dict)

    perms = user_dict.get("_permissions", set())
    check("admin CTE: has view_post (from viewer)", "view_post" in perms)
    check("admin CTE: has change_post (from editor)", "change_post" in perms)
    check("admin CTE: has delete_post (from admin)", "delete_post" in perms)
    check("admin CTE: does NOT have add_post", "add_post" not in perms)

    await db.disconnect()


# ═══════════════════════════════════════════════════════════════════════════
# Inline, Choices, and Explain Tests
# ═══════════════════════════════════════════════════════════════════════════


@test("inlines: User has group membership inline")
async def test_user_inline():
    admin = make_admin()
    cfg = admin._models["users"]
    check("users has inlines", len(cfg.inlines) >= 1)
    inline = cfg.inlines[0]
    check("inline model is UserGroup", inline.model_class.__name__ == "UserGroup")
    check("inline shows group_id field", "group_id" in inline.fields)


@test("inlines: Group has permission inline")
async def test_group_inline():
    admin = make_admin()
    cfg = admin._models["groups"]
    check("groups has inlines", len(cfg.inlines) >= 1)
    inline = cfg.inlines[0]
    check(
        "inline model is GroupPermission",
        inline.model_class.__name__ == "GroupPermission",
    )
    check("inline shows permission_id field", "permission_id" in inline.fields)


@test("choices: rule_type is a select widget")
async def test_rule_type_select():
    admin = make_admin()
    cfg = admin._models["permission-rules"]
    rule_type_field = next(f for f in cfg.fields if f.name == "rule_type")
    check("rule_type widget is select", rule_type_field.widget == "select")
    check("rule_type has choices", rule_type_field.choices is not None)
    check(
        "choices include is_owner",
        any(c[0] == "is_owner" for c in rule_type_field.choices),
    )
    check(
        "choices include time_window",
        any(c[0] == "time_window" for c in rule_type_field.choices),
    )
    check(
        "choices include ip_range",
        any(c[0] == "ip_range" for c in rule_type_field.choices),
    )


@test("choices: access is a select widget")
async def test_access_select():
    admin = make_admin()
    cfg = admin._models["field-permissions"]
    access_field = next(f for f in cfg.fields if f.name == "access")
    check("access widget is select", access_field.widget == "select")
    check("access has choices", access_field.choices is not None)
    check("choices include hidden", any(c[0] == "hidden" for c in access_field.choices))
    check(
        "choices include readonly",
        any(c[0] == "readonly" for c in access_field.choices),
    )
    check(
        "choices include writable",
        any(c[0] == "writable" for c in access_field.choices),
    )


@test("explain: effective permissions returns full picture")
async def test_explain_effective():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Setup hierarchy
    viewer = await checker.create_group("viewer")
    editor = await checker.create_group("editor", parent_id=viewer.id)
    await checker.create_default_permissions("post", "Post")
    await checker.grant_group_perm(viewer.id, "view_post", "post")
    await checker.grant_group_perm(editor.id, "change_post", "post")

    explainme = await checker.create_user("explainme", FIXTURE_PASSWORD, is_staff=True)
    await checker.add_user_to_group(explainme.id, editor.id)
    await checker.grant_user_perm(explainme.id, "add_post", "post")
    await checker.grant_object_perm("delete_post", "post", "42", user_id=explainme.id)
    await checker.set_field_access(
        "post", "secret", access="hidden", group_id=viewer.id
    )

    result = await checker.explain_effective_permissions(explainme.id)
    check("explain: user info present", result["user"] is not None)
    check("explain: groups present", len(result["groups"]) >= 1)
    check(
        "explain: direct perm (add_post)",
        any(p["codename"] == "add_post" for p in result["direct_permissions"]),
    )
    check(
        "explain: inherited perm (view_post)",
        any(p["codename"] == "view_post" for p in result["inherited_permissions"]),
    )
    check(
        "explain: inherited perm (change_post)",
        any(p["codename"] == "change_post" for p in result["inherited_permissions"]),
    )
    check(
        "explain: object perm (delete post 42)",
        any(p["object_id"] == "42" for p in result["object_permissions"]),
    )
    check(
        "explain: field access (secret hidden)",
        any(f["field_name"] == "secret" for f in result["field_access"]),
    )

    # Source attribution
    view_perm = next(
        p for p in result["inherited_permissions"] if p["codename"] == "view_post"
    )
    check("explain: source attribution present", "source" in view_perm)
    check("explain: via chain present", "via" in view_perm)

    await db.disconnect()


@test("explain: permission decision chain shows steps")
async def test_explain_decision():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    decisionuser = await checker.create_user(
        "decisionuser", FIXTURE_PASSWORD, is_staff=True
    )
    await checker.create_default_permissions("post", "Post")
    await checker.grant_user_perm(decisionuser.id, "change_post", "post")

    class U:
        id = decisionuser.id
        is_active = True
        is_superuser = False

    user = U()
    result = await checker.explain_permission_decision(user, "change_post", "post")

    check("decision: allowed", result["allowed"] is True)
    check("decision: has steps", len(result["steps"]) >= 3)
    check(
        "decision: is_active step",
        any(s["check"] == "is_active" for s in result["steps"]),
    )
    check(
        "decision: is_superuser step",
        any(s["check"] == "is_superuser" for s in result["steps"]),
    )
    check(
        "decision: model_perm step",
        any(s["check"] == "model_perm" for s in result["steps"]),
    )

    # Test denied case
    result2 = await checker.explain_permission_decision(user, "delete_post", "post")
    check("decision: denied for missing perm", result2["allowed"] is False)

    await db.disconnect()


@test("explain: decision with deny rule shows rule evaluation")
async def test_explain_deny_rule():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    denydecision = await checker.create_user(
        "denydecision", FIXTURE_PASSWORD, is_staff=True
    )
    await checker.create_default_permissions("post", "Post")
    await checker.grant_user_perm(denydecision.id, "delete_post", "post")

    # Add deny rule for published posts
    await checker.add_rule(
        "delete_post",
        "post",
        "field_match",
        {"field": "status", "values": ["published"]},
        user_id=denydecision.id,
        is_deny=True,
    )

    class U:
        id = denydecision.id
        is_active = True
        is_superuser = False

    user = U()
    published = {"id": 1, "status": "published"}
    result = await checker.explain_permission_decision(
        user, "delete_post", "post", obj=published
    )

    check("decision: denied by rule", result["allowed"] is False)
    deny_steps = [s for s in result["steps"] if "deny_rule" in s["check"]]
    check("decision: deny rule step present", len(deny_steps) >= 1)
    check("decision: deny rule matched", deny_steps[0]["result"] is True)

    await db.disconnect()


# ═══════════════════════════════════════════════════════════════════════════
# Live UI Endpoint Tests (routes actually registered + renderable)
# ═══════════════════════════════════════════════════════════════════════════


@test("management: User has direct permission inline (UserPermission)")
async def test_user_perm_inline():
    admin = make_admin()
    cfg = admin._models["users"]
    check("users has 2 inlines", len(cfg.inlines) == 2)
    group_inline = cfg.inlines[0]
    perm_inline = cfg.inlines[1]
    check("first inline is UserGroup", group_inline.model_class.__name__ == "UserGroup")
    check(
        "second inline is UserPermission",
        perm_inline.model_class.__name__ == "UserPermission",
    )
    check("perm inline shows permission_id", "permission_id" in perm_inline.fields)


@test("management: form template has extra_links slot")
async def test_extra_links_template():
    from hyperdjango.admin.templates import TEMPLATE_FORM

    check("template has extra_links", "extra_links" in TEMPLATE_FORM)
    check("template renders link url", "link.url" in TEMPLATE_FORM)
    check("template renders link label", "link.label" in TEMPLATE_FORM)


@test("management: full user permission workflow via DB")
async def test_full_user_perm_workflow():
    """Simulate the full admin workflow: create user, assign group, grant direct perm, verify."""
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Step 1: Create user (like admin add form)
    workflow_user = await checker.create_user(
        "workflow_user", FIXTURE_PASSWORD, is_staff=True
    )
    check("workflow: user created", workflow_user is not None)

    # Step 2: Create groups with hierarchy (like admin group form)
    viewer = await checker.create_group("viewer")
    editor = await checker.create_group("editor", parent_id=viewer.id)
    check("workflow: groups created", editor is not None)

    # Step 3: Create permissions (auto-created on model register)
    await checker.create_default_permissions("article", "Article")

    # Step 4: Grant perms to groups (like group form inline)
    await checker.grant_group_perm(viewer.id, "view_article", "article")
    await checker.grant_group_perm(editor.id, "change_article", "article")

    # Step 5: Assign user to editor group (like user form inline)
    await checker.add_user_to_group(workflow_user.id, editor.id)

    # Step 6: Grant direct permission (like user form UserPermission inline)
    await checker.grant_user_perm(workflow_user.id, "delete_article", "article")

    # Step 7: Set object permission (like object-permissions form)
    await checker.grant_object_perm(
        "add_article", "article", "special-draft", user_id=workflow_user.id
    )

    # Step 8: Add conditional rule (like permission-rules form)
    await checker.add_rule(
        "change_article",
        "article",
        "is_owner",
        {"owner_field": "author_id"},
        group_id=editor.id,
    )

    # Step 9: Set field access (like field-permissions form)
    await checker.set_field_access(
        "article", "internal_notes", access="hidden", group_id=viewer.id
    )
    await checker.set_field_access(
        "article", "internal_notes", access="readonly", group_id=editor.id
    )

    # Step 10: Verify effective permissions
    result = await checker.explain_effective_permissions(workflow_user.id)
    check("workflow: user info", result["user"]["username"] == "workflow_user")
    check(
        "workflow: in editor group",
        any(g["name"] == "editor" for g in result["groups"]),
    )

    # Direct perms
    direct_codes = {p["codename"] for p in result["direct_permissions"]}
    check("workflow: has direct delete_article", "delete_article" in direct_codes)

    # Inherited perms
    inherited_codes = {p["codename"] for p in result["inherited_permissions"]}
    check(
        "workflow: inherits view_article (from viewer)",
        "view_article" in inherited_codes,
    )
    check(
        "workflow: inherits change_article (from editor)",
        "change_article" in inherited_codes,
    )

    # Object perms
    check(
        "workflow: has object perm on special-draft",
        any(p["object_id"] == "special-draft" for p in result["object_permissions"]),
    )

    # Rules
    check(
        "workflow: has is_owner rule",
        any(r["rule_type"] == "is_owner" for r in result["rules"]),
    )

    # Field access
    check(
        "workflow: internal_notes field restricted",
        any(f["field_name"] == "internal_notes" for f in result["field_access"]),
    )

    # Step 11: Test decision chain
    class U:
        id = workflow_user.id
        is_active = True
        is_superuser = False

    user = U()
    own_article = {"id": 1, "author_id": workflow_user.id}
    decision = await checker.explain_permission_decision(
        user, "change_article", "article", obj=own_article
    )
    check("workflow: change own article allowed", decision["allowed"] is True)

    other_article = {"id": 2, "author_id": 999}
    decision2 = await checker.explain_permission_decision(
        user, "change_article", "article", obj=other_article
    )
    check("workflow: change other's article denied", decision2["allowed"] is False)

    await db.disconnect()


@test("ui routes: group tree route registered")
async def test_group_tree_route():
    admin = make_admin()
    result = admin.app.router.resolve("GET", "/admin/groups/tree/")
    check("group tree route exists", result is not None)


@test("ui templates: group tree template has hierarchy sections")
async def test_group_tree_template():
    from hyperdjango.admin.templates import TEMPLATE_GROUP_TREE

    check(
        "tree template has Group Hierarchy title",
        "Group Hierarchy" in TEMPLATE_GROUP_TREE,
    )
    check("tree template has depth indentation", "depth" in TEMPLATE_GROUP_TREE)
    check("tree template has perm_count", "perm_count" in TEMPLATE_GROUP_TREE)
    check("tree template has member_count", "member_count" in TEMPLATE_GROUP_TREE)
    check(
        "tree template has root/inherits labels",
        "root" in TEMPLATE_GROUP_TREE and "inherits" in TEMPLATE_GROUP_TREE,
    )
    check("tree template has edit links", "Edit" in TEMPLATE_GROUP_TREE)


@test("ui routes: dashboard has role hierarchy link")
async def test_dashboard_tree_link():
    from hyperdjango.admin.templates import TEMPLATE_DASHBOARD

    check("dashboard has groups/tree link", "groups/tree" in TEMPLATE_DASHBOARD)


@test("audit: RBAC mutations generate audit log entries")
async def test_rbac_audit_log():
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    await _fresh_rbac(db)

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Create group (should log)
    audited_group = await checker.create_group("audited_group")
    await checker.create_default_permissions("doc", "Document")

    # Grant perm (should log)
    await checker.grant_group_perm(audited_group.id, "view_doc", "doc")

    # Create user and add to group (should log)
    audituser = await checker.create_user("audituser", FIXTURE_PASSWORD, is_staff=True)
    await checker.add_user_to_group(audituser.id, audited_group.id)

    # Grant direct perm (should log)
    await checker.grant_user_perm(audituser.id, "add_doc", "doc")

    # Add rule (should log)
    await checker.add_rule(
        "view_doc",
        "doc",
        "is_owner",
        {"owner_field": "user_id"},
        group_id=audited_group.id,
    )

    # Set field access (should log)
    await checker.set_field_access(
        "doc", "secret", access="hidden", group_id=audited_group.id
    )

    # Read the activity trail
    entries = await ActivityEvent.objects.using(db).order_by("-id").limit(20).all()
    actions = [e.verb for e in entries]

    check("audit: create_group logged", "create_group" in actions)
    check("audit: grant_perm (group) logged", actions.count("grant_perm") >= 1)
    check("audit: add_to_group logged", "add_to_group" in actions)
    check("audit: add_rule logged", "add_rule" in actions)
    check("audit: set_field_access logged", "set_field_access" in actions)
    check("audit: entries have timestamps", all(e.created_at for e in entries))

    await db.disconnect()


@test("audit: RBAC audit route registered")
async def test_rbac_audit_route():
    admin = make_admin()
    result = admin.app.router.resolve("GET", "/admin/rbac-audit/")
    check("rbac-audit route exists", result is not None)


@test("audit: dashboard has RBAC audit link")
async def test_dashboard_audit_link():
    from hyperdjango.admin.templates import TEMPLATE_DASHBOARD

    check("dashboard has rbac-audit link", "rbac-audit" in TEMPLATE_DASHBOARD)


@test("ui routes: effective-permissions route registered")
async def test_effective_perms_route():
    admin = make_admin()
    app = admin.app
    # Check the route exists
    result = app.router.resolve("GET", "/admin/users/1/effective-permissions/")
    check("effective-permissions route exists", result is not None)


@test("ui routes: permission-check GET route registered")
async def test_perm_check_route_get():
    admin = make_admin()
    result = admin.app.router.resolve("GET", "/admin/permission-check/")
    check("permission-check GET route exists", result is not None)


@test("ui routes: permission-check POST route registered")
async def test_perm_check_route_post():
    admin = make_admin()
    result = admin.app.router.resolve("POST", "/admin/permission-check/")
    check("permission-check POST route exists", result is not None)


@test("ui routes: dashboard has permission checker link")
async def test_dashboard_perm_link():
    from hyperdjango.admin.templates import TEMPLATE_DASHBOARD

    check(
        "dashboard template mentions permission-check",
        "permission-check" in TEMPLATE_DASHBOARD,
    )


@test("ui templates: effective perms template has all sections")
async def test_effective_perms_template():
    from hyperdjango.admin.templates import TEMPLATE_EFFECTIVE_PERMS

    check(
        "template has Direct Permissions section",
        "Direct Permissions" in TEMPLATE_EFFECTIVE_PERMS,
    )
    check(
        "template has Inherited Permissions section",
        "Inherited Permissions" in TEMPLATE_EFFECTIVE_PERMS,
    )
    check(
        "template has Object-Level section", "Object-Level" in TEMPLATE_EFFECTIVE_PERMS
    )
    check(
        "template has Conditional Rules section",
        "Conditional Rules" in TEMPLATE_EFFECTIVE_PERMS,
    )
    check(
        "template has Field-Level Access section",
        "Field-Level Access" in TEMPLATE_EFFECTIVE_PERMS,
    )
    check(
        "template has DENY/ALLOW badges",
        "DENY" in TEMPLATE_EFFECTIVE_PERMS and "ALLOW" in TEMPLATE_EFFECTIVE_PERMS,
    )


@test("ui templates: perm check template has decision chain")
async def test_perm_check_template():
    from hyperdjango.admin.templates import TEMPLATE_PERM_CHECK

    check("template has form inputs", "user_id" in TEMPLATE_PERM_CHECK)
    check("template has perm input", 'name="perm"' in TEMPLATE_PERM_CHECK)
    check("template has model_name input", 'name="model_name"' in TEMPLATE_PERM_CHECK)
    check("template has Decision Chain", "Decision Chain" in TEMPLATE_PERM_CHECK)
    check(
        "template has ALLOWED/DENIED",
        "ALLOWED" in TEMPLATE_PERM_CHECK and "DENIED" in TEMPLATE_PERM_CHECK,
    )
    check(
        "template has PASS/FAIL",
        "PASS" in TEMPLATE_PERM_CHECK and "FAIL" in TEMPLATE_PERM_CHECK,
    )


# ═══════════════════════════════════════════════════════════════════════════
# "Save as new" permission gate
#
# The save-as-new branch of the edit handler INSERTs a brand-new row, so it is
# an add operation reached through an edit URL. It must require can_add, not
# just the can_change that let the request into the handler.
# ═══════════════════════════════════════════════════════════════════════════


class SaveAsDoc(TimestampMixin, Model):
    class Meta:
        table = "saveas_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)


class SaveAsTenantDoc(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "saveas_tenant_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)


class SaveAsRequest:
    """Minimal authenticated admin POST request for the save-as branch.

    ``_permissions`` is pre-seeded so ``_load_user_permissions`` short-circuits
    and ``_user_has_perm`` consults the explicit set instead of falling back to
    "staff implies everything".
    """

    def __init__(
        self,
        admin,
        pk: str,
        form: dict[str, list[str]],
        perms: set[str],
        tenant_id: int | None = None,
    ):
        self.method = "POST"
        self.path = "/admin/saveasdoc/"
        self.GET = {}
        self.headers = {}
        self.cookies = {}
        self.body = b""
        self.path_params = {"id": pk}
        self._admin_user = {
            "id": 1,
            "user_id": 1,
            "username": "tester",
            "is_staff": True,
            "is_superuser": False,
            "_permissions": perms,
            # The scope the set was resolved for. Under a tenant context the
            # admin re-resolves a set stamped for any other scope.
            "_permissions_tenant": (
                None if tenant_id is None else TenantKey.plain(tenant_id)
            ),
        }
        self._form = dict(form)
        self._form["_csrf_token"] = [admin._generate_csrf_token(self)]

    async def form(self):
        return self._form


@dataclass(slots=True)
class SaveAsTables:
    """The save-as tables this file has created: each once, then emptied."""

    created: set[str] = field(default_factory=set)


SAVEAS_TABLES = SaveAsTables()


async def _saveas_setup(db, model_class):
    """An empty ``model_class`` table (identity restarted) and audit log.

    The table is created the first time a case asks for it — dropping what an
    earlier run left — and emptied by row operations after that
    (``reset_tables``), never dropped and recreated per case.
    """
    if model_class._meta.table not in SAVEAS_TABLES.created:
        await create_table_for_model(model_class, db=db, drop=True)
        SAVEAS_TABLES.created.add(model_class._meta.table)
    # Real deployments get this table from `hyper setup`; create it here, from
    # its model, so the audit rows these tests assert on are actually persisted.
    # A table already there is not touched.
    await create_table_for_model(ActivityEvent, db=db)
    await reset_tables(db, [model_class, ActivityEvent])


@test("save_as: change-only user cannot duplicate a row")
async def test_save_as_requires_add_permission():
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.app import HyperApp
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await _saveas_setup(db, SaveAsDoc)
    await SaveAsDoc(title="original").save()

    app = HyperApp(title="SaveAs Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=True)
    config = admin.register(SaveAsDoc, save_as=True)
    handler = admin._make_edit_handler(config)

    before = await db.query_val("SELECT COUNT(*) FROM saveas_docs")

    change_only = {f"change_{config.slug}", f"view_{config.slug}"}
    req = SaveAsRequest(admin, "1", {"title": ["copy"], "_save_as": ["1"]}, change_only)
    resp = await handler(req)
    check(f"change-only save_as → 403 (got {resp.status})", resp.status == 403)

    after = await db.query_val("SELECT COUNT(*) FROM saveas_docs")
    check(f"change-only save_as inserted no row ({before}→{after})", after == before)

    with_add = change_only | {f"add_{config.slug}"}
    req2 = SaveAsRequest(admin, "1", {"title": ["copy"], "_save_as": ["1"]}, with_add)
    resp2 = await handler(req2)
    check(f"add-permitted save_as → 302 (got {resp2.status})", resp2.status == 302)

    final = await db.query_val("SELECT COUNT(*) FROM saveas_docs")
    check(f"add-permitted save_as inserted one row (now {final})", final == before + 1)

    await db.disconnect()


@test("save_as: button hidden when the user cannot add")
async def test_save_as_button_hidden_without_add_perm():
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.app import HyperApp
    from hyperdjango.database import Database, set_db

    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await _saveas_setup(db, SaveAsDoc)
    await SaveAsDoc(title="original").save()

    app = HyperApp(title="SaveAs Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=True)
    config = admin.register(SaveAsDoc, save_as=True)
    view = admin._make_edit_view(config)

    change_only = {f"change_{config.slug}", f"view_{config.slug}"}
    req = SaveAsRequest(admin, "1", {}, change_only)
    html = (await view(req)).body.decode()
    check('no "Save as new" button without can_add', 'name="_save_as"' not in html)

    req2 = SaveAsRequest(admin, "1", {}, change_only | {f"add_{config.slug}"})
    html2 = (await view(req2)).body.decode()
    check('"Save as new" button shown with can_add', 'name="_save_as"' in html2)

    await db.disconnect()


@test("save_as: forged tenant_id cannot move the duplicate to another tenant")
async def test_save_as_forced_tenant_column():
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.app import HyperApp
    from hyperdjango.database import Database, set_db
    from hyperdjango.tenancy import tenant_context

    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await _saveas_setup(db, SaveAsTenantDoc)
    await db.execute(
        "INSERT INTO saveas_tenant_docs (tenant_id, title, created_at, updated_at) "
        "VALUES (1, 'original', NOW(), NOW())"
    )

    app = HyperApp(title="SaveAs Tenant Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=True)
    config = admin.register(SaveAsTenantDoc, save_as=True)
    handler = admin._make_edit_handler(config)

    perms = {f"add_{config.slug}", f"change_{config.slug}", f"view_{config.slug}"}
    req = SaveAsRequest(
        admin,
        "1",
        {"title": ["copy"], "tenant_id": ["999"], "_save_as": ["1"]},
        perms,
        tenant_id=1,
    )
    with tenant_context(1):
        resp = await handler(req)
    check(f"tenant save_as → 302 (got {resp.status})", resp.status == 302)

    escaped = await db.query_val(
        "SELECT COUNT(*) FROM saveas_tenant_docs WHERE tenant_id = 999"
    )
    check("forged tenant_id did not create a cross-tenant row", escaped == 0)
    owned = await db.query_val(
        "SELECT COUNT(*) FROM saveas_tenant_docs WHERE tenant_id = 1"
    )
    check(f"duplicate stayed in the active tenant (got {owned})", owned == 2)

    await db.disconnect()


@test("edit: forged tenant_id cannot move an existing row to another tenant")
async def test_update_row_forced_tenant_column():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await _saveas_setup(db, SaveAsTenantDoc)
    await db.execute(
        "INSERT INTO saveas_tenant_docs (tenant_id, title, created_at, updated_at) "
        "VALUES (1, 'mine', NOW(), NOW())"
    )

    app = HyperApp(title="Edit Tenant Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=True)
    config = admin.register(SaveAsTenantDoc)
    handler = admin._make_edit_handler(config)

    perms = {f"change_{config.slug}", f"view_{config.slug}"}
    req = SaveAsRequest(
        admin, "1", {"title": ["renamed"], "tenant_id": ["999"]}, perms, tenant_id=1
    )
    with tenant_context(1):
        resp = await handler(req)
    check(f"tenant edit → 302 (got {resp.status})", resp.status == 302)

    escaped = await db.query_val(
        "SELECT COUNT(*) FROM saveas_tenant_docs WHERE tenant_id = 999"
    )
    check("forged tenant_id did not move the row out of the tenant", escaped == 0)
    row = await db.query_one(
        "SELECT tenant_id, title FROM saveas_tenant_docs WHERE id = 1"
    )
    check(f"row stayed in tenant 1 (got {row['tenant_id']})", row["tenant_id"] == 1)
    check(
        f"the legitimate edit still applied (got {row['title']!r})",
        row["title"] == "renamed",
    )

    await db.disconnect()


# ═══════════════════════════════════════════════════════════════════════════
# Audit-log isolation
# ═══════════════════════════════════════════════════════════════════════════
# The audit write happens inside the same transaction as the row it records.
# A failing audit INSERT aborts that PostgreSQL transaction, so unless the audit
# write is scoped to its own savepoint the enclosing COMMIT degrades to a
# ROLLBACK and the admin returns a success redirect having discarded the row.
# ═══════════════════════════════════════════════════════════════════════════


class AuditFreeDoc(TimestampMixin, Model):
    class Meta:
        table = "audit_free_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)


class AdminPostRequest:
    """Minimal authenticated admin POST request with every permission granted."""

    def __init__(self, admin, form: dict[str, list[str]], pk: str = ""):
        self.method = "POST"
        self.path = "/admin/auditfreedoc/add/"
        self.GET = {}
        self.headers = {}
        self.cookies = {}
        self.body = b""
        self.path_params = {"id": pk} if pk else {}
        self._admin_user = {
            "id": 1,
            "user_id": 1,
            "username": "tester",
            "is_staff": True,
            "is_superuser": True,
        }
        self._form = dict(form)
        self._form["_csrf_token"] = [admin._generate_csrf_token(self)]

    async def form(self):
        return self._form


@test("add: a missing audit table does not roll back the saved row")
async def test_audit_failure_does_not_discard_row():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await create_table_for_model(AuditFreeDoc, db=db, drop=True)
    # The audit table is the thing that is missing in this scenario.
    await db.execute("DROP TABLE IF EXISTS hyper_activity_events CASCADE")

    app = HyperApp(title="Audit Isolation Test")
    admin = HyperAdmin(app, prefix="/admin", require_auth=True)
    config = admin.register(AuditFreeDoc)
    handler = admin._make_add_handler(config)

    req = AdminPostRequest(admin, {"title": ["kept"]})
    resp = await handler(req)
    check(f"add with no audit table → 302 (got {resp.status})", resp.status == 302)

    saved = await db.query_val(
        "SELECT COUNT(*) FROM audit_free_docs WHERE title = 'kept'"
    )
    check(f"the added row survived the failed audit write (got {saved})", saved == 1)

    # With the audit table present the same handler both saves and audits.
    await create_table_for_model(ActivityEvent, db=db)
    req2 = AdminPostRequest(admin, {"title": ["audited"]})
    resp2 = await handler(req2)
    check(f"add with audit table → 302 (got {resp2.status})", resp2.status == 302)
    audited = await db.query_val(
        "SELECT COUNT(*) FROM hyper_activity_events "
        "WHERE target_type = $1 AND verb = 'add'",
        config.slug,
    )
    check(f"the audit row was written when possible (got {audited})", audited == 1)
    still_there = await db.query_val("SELECT COUNT(*) FROM audit_free_docs")
    check(f"both rows are committed (got {still_there})", still_there == 2)

    await db.execute("DROP TABLE IF EXISTS audit_free_docs CASCADE")
    await db.disconnect()


# ═══════════════════════════════════════════════════════════════════════════
# Runner
# ═══════════════════════════════════════════════════════════════════════════


async def main():
    print(f"\nAdmin RBAC CRUD Tests ({len(test_funcs)} tests)")
    print("=" * 60)
    for name, func in test_funcs:
        try:
            if inspect.iscoroutinefunction(func):
                await func()
            else:
                func()
        except Exception as e:
            results.append((name, False))
            print(f"  ✗ {name}: {e}")
            import traceback

            traceback.print_exc()

    passed = sum(1 for _, ok in results if ok)
    failed = sum(1 for _, ok in results if not ok)
    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed")

    if failed:
        print("\nFailures:")
        for label, ok in results:
            if not ok:
                print(f"  - {label}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
