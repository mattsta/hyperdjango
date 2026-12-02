#!/usr/bin/env python3
"""Round-trip audit, policy family: an exported RBAC policy imports back as itself.

# hyper-test: db_isolated

Run: uv run hyper-test roundtrip_policy

What this holds
---------------
``PermissionChecker.export_policy`` / ``PermissionChecker.import_policy`` are a
codec: a policy written out and read back — into this database or another —
must be the same policy, or the import refuses by name and writes nothing.

What was wrong
--------------
The export referenced everything by THIS database's row ids — a grant was
``{"group_id": 3, "permission_id": 7}``, a membership ``{"user_id": 12}`` — so
importing into any database whose ids differ (a backup restored elsewhere, a
staging policy copied to production) bound grants to whichever rows carried
those numbers there. ``group_permissions`` and ``user_permissions`` dropped
their ``tenant_id``, so an organization-scoped grant came back global, and
every group lost its ``rate_limit_tier``. The import ran row by row with no
transaction: ``clear_existing`` emptied the eight tables first (an empty policy
visible to every reader), each failing row was swallowed into an error list
while the rest committed, nothing validated rule types, access levels or the
hierarchy, and nothing told a live session the policy had moved.

Now every reference is a natural key (group name + scope, permission codename
+ model, username), every column travels, the whole document is validated —
shape, rule types and configs, access levels, references, an acyclic
hierarchy — before anything is written, and the write is ONE transaction that
raises the policy generation.

This proves: a seeded policy (hierarchy, tiers, org roles, tenant-scoped roles
and grants, object/rule/field grants) exported, imported into a database whose
group, permission and user ids all differ, and exported again is equal to the
original; the document survives JSON; a merge of the same document twice adds
nothing; each malformed document is refused by name with nothing written; a
database-level refusal rolls the whole import back; and an import raises the
policy generation exactly once.

Peak RSS: under 160 MB — one small pool, a policy of a few dozen rows.
"""

import asyncio
import json

from hyperdjango.auth.permissions import (
    PermissionChecker,
    read_policy_generation,
    reset_auth_epoch_authority,
)
from hyperdjango.auth.user import (
    GroupPermission,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.tenantref import TenantKey, TenantKind
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"

DB_URL = isolated_database_url()
ORG = 7


def canonical(policy: dict[str, object]) -> dict[str, list[str]]:
    """The document with its timestamp dropped and every section order-free."""
    return {
        name: sorted(json.dumps(row, sort_keys=True) for row in rows)
        for name, rows in policy.items()
        if isinstance(rows, list)
    } | {"version": [str(policy["version"])]}


async def seed(checker: PermissionChecker, db: Database) -> None:
    alice = await checker.create_user("alice", FIXTURE_PASSWORD)
    bob = await checker.create_user("bob", FIXTURE_PASSWORD)
    await checker.create_default_permissions("post", "Post")
    viewer = await checker.create_group("viewer")
    editor = await checker.create_group("editor", parent_id=viewer.id, priority=5)
    await db.execute(
        "UPDATE hyper_groups SET rate_limit_tier = 'basic' WHERE id = $1", viewer.id
    )
    await db.execute(
        "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1", editor.id
    )
    tenant_admin = await checker.create_group(
        "admin", tenant=TenantKey.plain(ORG), priority=9
    )
    org_role = await checker.create_group("org:admin", org_rank=50)
    await checker.add_user_to_group(alice.id, editor.id)
    await checker.grant_role(bob.id, tenant_admin.id, tenant=TenantKey.plain(ORG))
    await checker.grant_role(bob.id, org_role.id, tenant=TenantKey.plain(ORG))
    await checker.grant_group_perm(viewer.id, "view_post", "post")
    change = await checker._resolve_perm("change_post", "post")
    await GroupPermission(
        group_id=tenant_admin.id,
        permission_id=change.id,
        tenant_kind=TenantKind.TENANT,
        tenant_id=ORG,
    ).save(db=db)
    await checker.grant_user_perm(alice.id, "add_post", "post")
    await checker.grant_tenant_perm(bob.id, "delete_post", "post", TenantKey.plain(ORG))
    # Organization 7 is not plain tenant 7: the same id, another tenant. Its
    # own role, a membership of it and a direct grant inside it must come back
    # as organization 7's, never merged into (or overwriting) plain 7's.
    org_owned = await checker.create_group(
        "org:admin", tenant=TenantKey.org(ORG), org_rank=50
    )
    await checker.grant_role(alice.id, org_owned.id, tenant=TenantKey.org(ORG))
    await checker.grant_tenant_perm(alice.id, "delete_post", "post", TenantKey.org(ORG))
    await checker.grant_object_perm("change_post", "post", "42", group_id=editor.id)
    await checker.grant_object_perm("view_post", "post", "7", user_id=bob.id)
    await checker.add_rule(
        "change_post",
        "post",
        "is_owner",
        {"owner_field": "author_id"},
        group_id=editor.id,
    )
    await checker.set_field_access("post", "body", "readonly", group_id=viewer.id)
    await checker.set_field_access("post", "title", "hidden", user_id=alice.id)


async def fresh_database_with_other_ids(
    checker: PermissionChecker, db: Database
) -> None:
    """A second database: same users and nothing else, every id shifted."""
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await checker.create_user("filler", FIXTURE_PASSWORD)
    await checker.create_user("filler2", FIXTURE_PASSWORD)
    await checker.create_user("bob", FIXTURE_PASSWORD)
    await checker.create_user("alice", FIXTURE_PASSWORD)
    await checker.create_default_permissions("filler", "Filler")
    await checker.create_group("filler-a")
    await checker.create_group("filler-b")


def minimal(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "version": 3,
        "groups": [],
        "permissions": [],
        "user_groups": [],
        "group_permissions": [],
        "user_permissions": [],
        "object_permissions": [],
        "permission_rules": [],
        "field_permissions": [],
    }
    document.update(overrides)
    return document


def group(name: str, parent: str | None = None, **extra: object) -> dict[str, object]:
    row: dict[str, object] = {
        "name": name,
        "tenant_kind": None,
        "tenant_id": None,
        "parent": None
        if parent is None
        else {"name": parent, "tenant_kind": None, "tenant_id": None},
        "priority": 0,
        "rate_limit_tier": "",
        "org_rank": None,
    }
    row.update(extra)
    return row


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    reset_auth_epoch_authority()
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    checker = PermissionChecker(db)

    print("\n── Export, import into other ids, export again ──")
    await seed(checker, db)
    original = await checker.export_policy()
    tiers = {g["name"]: g["rate_limit_tier"] for g in original["groups"]}
    check("the tier travels", tiers["viewer"] == "basic" and tiers["editor"] == "pro")
    check(
        "a tenant-scoped group grant keeps its scope",
        any(gp["tenant_id"] == ORG for gp in original["group_permissions"]),
    )
    check(
        "a tenant-scoped user grant keeps its scope",
        any(up["tenant_id"] == ORG for up in original["user_permissions"]),
    )
    check(
        "an organization and a plain tenant sharing an id export as two scopes",
        {
            (up["username"], up["tenant_kind"])
            for up in original["user_permissions"]
            if up["tenant_id"] == ORG
        }
        == {("bob", "tenant"), ("alice", "org")},
        str(original["user_permissions"]),
    )
    check(
        "each kind's own role is its own group",
        {
            (g["name"], g["tenant_kind"])
            for g in original["groups"]
            if g["tenant_id"] == ORG
        }
        == {("admin", "tenant"), ("org:admin", "org")},
        str(original["groups"]),
    )
    source_ids = {
        row["username"]: row["id"]
        for row in await db.query("SELECT id, username FROM hyper_users")
    }

    await fresh_database_with_other_ids(checker, db)
    target_ids = {
        row["username"]: row["id"]
        for row in await db.query("SELECT id, username FROM hyper_users")
    }
    check(
        "the second database gives the users other ids",
        source_ids["alice"] != target_ids["alice"]
        and source_ids["bob"] != target_ids["bob"],
        f"{source_ids} {target_ids}",
    )
    before = await read_policy_generation(db)
    result = await checker.import_policy(
        json.loads(json.dumps(original)), clear_existing=True
    )
    check("the import is accepted", result["errors"] == [], str(result["errors"]))
    check(
        "and raises the policy generation exactly once",
        await read_policy_generation(db) == before + 1,
    )
    restored = await checker.export_policy()
    check(
        "the re-export equals the original",
        canonical(restored) == canonical(original),
        json.dumps(
            {
                k: (canonical(restored)[k], canonical(original)[k])
                for k in canonical(original)
                if canonical(restored).get(k) != canonical(original)[k]
            }
        )[:2000],
    )
    alice_perm = await db.query_val(
        "SELECT count(*) FROM hyper_user_permissions up "
        "JOIN hyper_permissions p ON p.id = up.permission_id "
        "WHERE up.user_id = $1 AND p.codename = 'add_post'",
        target_ids["alice"],
    )
    check("alice's grant is bound to alice's id here", alice_perm == 1)
    restored_scopes = {
        (row["kind"], row["id"])
        for row in await db.query(
            "SELECT tenant_kind::text AS kind, tenant_id AS id "
            "FROM hyper_user_groups WHERE tenant_id IS NOT NULL"
        )
    }
    check(
        "the imported memberships keep their kind",
        restored_scopes == {("tenant", ORG), ("org", ORG)},
        str(restored_scopes),
    )

    print("\n── A merge of the same document adds nothing ──")
    again = await checker.import_policy(restored)
    check("the merge is accepted", again["errors"] == [], str(again["errors"]))
    check(
        "and the policy is unchanged",
        canonical(await checker.export_policy()) == canonical(original),
    )

    print("\n── Malformed documents are refused by name, nothing written ──")
    snapshot = canonical(await checker.export_policy())
    cases: list[tuple[str, dict[str, object], str]] = [
        ("an old version", {"version": 1}, "version"),
        (
            "an unregistered rule type",
            minimal(
                permission_rules=[
                    {
                        "permission": {"codename": "view_post", "model_name": "post"},
                        "rule_type": "no_such_rule",
                        "rule_config": {},
                        "group": None,
                        "username": None,
                        "priority": 0,
                        "is_deny": True,
                    }
                ]
            ),
            "no_such_rule",
        ),
        (
            "a hierarchy cycle",
            minimal(groups=[group("ring-a", "ring-b"), group("ring-b", "ring-a")]),
            "cycle",
        ),
        (
            "a boolean where a priority belongs",
            minimal(groups=[group("flagged", priority=True)]),
            "priority",
        ),
        (
            "an unknown access level",
            minimal(
                field_permissions=[
                    {
                        "model_name": "post",
                        "field_name": "body",
                        "group": {
                            "name": "viewer",
                            "tenant_kind": None,
                            "tenant_id": None,
                        },
                        "username": None,
                        "access": "writeable",
                    }
                ]
            ),
            "writeable",
        ),
        (
            "a grant naming a group nobody has",
            minimal(
                group_permissions=[
                    {
                        "group": {
                            "name": "ghost",
                            "tenant_kind": None,
                            "tenant_id": None,
                        },
                        "permission": {"codename": "view_post", "model_name": "post"},
                        "tenant_kind": None,
                        "tenant_id": None,
                    }
                ]
            ),
            "ghost",
        ),
        (
            "a scope with a kind and no id",
            minimal(
                user_permissions=[
                    {
                        "username": "bob",
                        "permission": {"codename": "view_post", "model_name": "post"},
                        "tenant_kind": "org",
                        "tenant_id": None,
                    }
                ]
            ),
            "tenant_kind",
        ),
        (
            "a scope with an id and no kind",
            minimal(
                user_permissions=[
                    {
                        "username": "bob",
                        "permission": {"codename": "view_post", "model_name": "post"},
                        "tenant_kind": None,
                        "tenant_id": ORG,
                    }
                ]
            ),
            "tenant_kind",
        ),
        (
            "a kind no tenant has",
            minimal(
                user_groups=[
                    {
                        "username": "bob",
                        "group": {
                            "name": "viewer",
                            "tenant_kind": None,
                            "tenant_id": None,
                        },
                        "tenant_kind": "galaxy",
                        "tenant_id": ORG,
                    }
                ]
            ),
            "tenant_kind",
        ),
        (
            "a membership naming a user nobody has",
            minimal(
                user_groups=[
                    {
                        "username": "mallory",
                        "group": {
                            "name": "viewer",
                            "tenant_kind": None,
                            "tenant_id": None,
                        },
                        "tenant_kind": None,
                        "tenant_id": None,
                    }
                ]
            ),
            "mallory",
        ),
    ]
    for label, document, named in cases:
        generation = await read_policy_generation(db)
        refused = await checker.import_policy(document, clear_existing=True)
        check(
            f"{label}: refused, naming {named!r}",
            refused["imported"] == {}
            and any(named in error for error in refused["errors"]),
            str(refused["errors"]),
        )
        check(
            f"{label}: nothing written",
            canonical(await checker.export_policy()) == snapshot,
        )
        check(
            f"{label}: no policy change announced",
            await read_policy_generation(db) == generation,
        )

    print("\n── A database refusal rolls the whole import back ──")
    generation = await read_policy_generation(db)
    # A platform group under the organization namespace violates the table's
    # CHECK; the rows before it in the same document must not survive.
    refused = await checker.import_policy(
        minimal(groups=[group("fine"), group("org:not-a-role")]), clear_existing=True
    )
    check(
        "the refusal is reported",
        refused["imported"] == {} and len(refused["errors"]) == 1,
        str(refused["errors"]),
    )
    check(
        "the earlier row and the clear were rolled back",
        canonical(await checker.export_policy()) == snapshot,
    )
    check(
        "and the generation did not move",
        await read_policy_generation(db) == generation,
    )
    check(
        "the users were never touched",
        await User.objects.using(db).count() == 4,
    )

    await drop_rbac_tables(db)
    await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
