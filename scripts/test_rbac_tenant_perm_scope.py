"""A permission grant belongs to one scope, and scopes do not reach each other.

RBAC scopes a grant with ``tenant_id``: NULL means "in every tenant", a value
means "only inside that one". Roles got that right — ``UserGroup`` and ``Group``
carry ``tenant_id`` in their uniqueness key and a partial unique index for the
global half, because PostgreSQL treats NULLs in a UNIQUE constraint as distinct.

The two permission junctions beside them did not. Their key was
``(user_id, permission_id)``, with no scope in it, and two consequences
followed. Granting the same permission in a second organization collided with
the first row and was dropped by ``ON CONFLICT DO NOTHING`` — while the call
returned success and the audit log recorded a grant that did not exist. And a
global revoke deleted every row for that pair, reaching into every organization
the user belonged to.

These checks grant the same permission in two organizations and globally, then
revoke one scope at a time and assert the other two survive. A test that grants
each permission in exactly one tenant cannot see any of this, which is why the
existing suite passed throughout.

Run: uv run hyper-test rbac_tenant_perm_scope
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    Permission,
    User,
    UserPermission,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ORG_A = 101
ORG_B = 202

CODENAME = "change_post"
MODEL = "post"


async def grants(db: Database, user_id: int, perm_id: int) -> set[int | None]:
    """The scopes a user holds this permission in. None is the global scope."""
    rows = (
        await UserPermission.objects.using(db)
        .filter(user_id=user_id, permission_id=perm_id)
        .all()
    )
    return {r.tenant_id for r in rows}


async def test_two_organizations_can_hold_the_same_grant(
    db: Database, checker: PermissionChecker, user: User, perm: Permission
) -> None:
    """The collision: the second organization's grant used to vanish."""
    await checker.grant_tenant_perm(user.id, CODENAME, MODEL, TenantKey.plain(ORG_A))
    await checker.grant_tenant_perm(user.id, CODENAME, MODEL, TenantKey.plain(ORG_B))

    held = await grants(db, user.id, perm.id)
    check(
        "both organizations' grants exist",
        held == {ORG_A, ORG_B},
        f"scopes={sorted(held, key=lambda t: (t is None, t))} — the second "
        "grant hit ON CONFLICT DO NOTHING and was silently dropped",
    )

    check(
        "the permission answers True in the first organization",
        await checker.has_tenant_perm(
            user, CODENAME, MODEL, tenant=TenantKey.plain(ORG_A)
        ),
    )
    check(
        "and True in the second",
        await checker.has_tenant_perm(
            user, CODENAME, MODEL, tenant=TenantKey.plain(ORG_B)
        ),
        "the grant reported success but never landed",
    )


async def test_a_global_grant_is_a_third_scope(
    db: Database, checker: PermissionChecker, user: User, perm: Permission
) -> None:
    """Global and per-tenant grants coexist; neither absorbs the other."""
    await checker.grant_user_perm(user.id, CODENAME, MODEL)
    held = await grants(db, user.id, perm.id)
    check(
        "the global grant lands alongside both tenant grants",
        held == {None, ORG_A, ORG_B},
        f"scopes={sorted(held, key=lambda t: (t is None, t))} — an existing "
        "tenant grant was mistaken for a global one",
    )


async def test_a_global_revoke_leaves_tenant_grants_alone(
    db: Database, checker: PermissionChecker, user: User, perm: Permission
) -> None:
    """The blast radius: one call used to clear every organization."""
    await checker.revoke_user_perm(user.id, CODENAME, MODEL)
    held = await grants(db, user.id, perm.id)
    check(
        "only the global grant was removed",
        held == {ORG_A, ORG_B},
        f"scopes={sorted(held, key=lambda t: (t is None, t))} — a global "
        "revoke reached into every organization the user belongs to",
    )
    check(
        "the first organization's permission still answers True",
        await checker.has_tenant_perm(
            user, CODENAME, MODEL, tenant=TenantKey.plain(ORG_A)
        ),
    )


async def test_a_tenant_revoke_leaves_the_other_tenant_alone(
    db: Database, checker: PermissionChecker, user: User, perm: Permission
) -> None:
    """The inverse direction, which must be just as narrow."""
    await checker.revoke_tenant_perm(user.id, CODENAME, MODEL, TenantKey.plain(ORG_A))
    held = await grants(db, user.id, perm.id)
    check(
        "only the named organization's grant was removed",
        held == {ORG_B},
        f"scopes={sorted(held, key=lambda t: (t is None, t))}",
    )
    check(
        "the revoked organization now answers False",
        not await checker.has_tenant_perm(
            user, CODENAME, MODEL, tenant=TenantKey.plain(ORG_A)
        ),
    )
    check(
        "the untouched organization still answers True",
        await checker.has_tenant_perm(
            user, CODENAME, MODEL, tenant=TenantKey.plain(ORG_B)
        ),
    )


async def test_the_database_refuses_a_duplicate_within_one_scope(
    db: Database, user: User, perm: Permission
) -> None:
    """Uniqueness still binds inside a scope, in both halves.

    Scoping the key must not weaken it: one row per (user, permission, scope)
    is exactly what stops a grant being recorded twice, and the global half
    needs the partial index because NULLs compare distinct.
    """
    refused = ""
    try:
        await UserPermission.objects.using(db).create(
            user_id=user.id, permission_id=perm.id, tenant_id=ORG_B
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "a duplicate tenant-scoped grant is refused",
        bool(refused),
        "the composite UNIQUE is missing",
    )

    await UserPermission.objects.using(db).create(
        user_id=user.id, permission_id=perm.id, tenant_id=None
    )
    refused = ""
    try:
        await UserPermission.objects.using(db).create(
            user_id=user.id, permission_id=perm.id, tenant_id=None
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "a duplicate GLOBAL grant is refused too",
        bool(refused),
        "NULLs compare distinct in a UNIQUE constraint, so the global half "
        "needs its own partial unique index",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)

        user = await User.objects.using(db).create(
            username="scoped", email="s@example.test", password_hash="x"
        )
        perm = await Permission.objects.using(db).create(
            codename=CODENAME, model_name=MODEL, name="Change post"
        )
        checker = PermissionChecker(db)

        print("\n── two organizations, one permission ──")
        await test_two_organizations_can_hold_the_same_grant(db, checker, user, perm)
        await test_a_global_grant_is_a_third_scope(db, checker, user, perm)

        print("\n── revokes stay inside their scope ──")
        await test_a_global_revoke_leaves_tenant_grants_alone(db, checker, user, perm)
        await test_a_tenant_revoke_leaves_the_other_tenant_alone(
            db, checker, user, perm
        )

        print("\n── uniqueness still binds within a scope ──")
        await test_the_database_refuses_a_duplicate_within_one_scope(db, user, perm)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
