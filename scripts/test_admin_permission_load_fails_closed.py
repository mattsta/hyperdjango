"""The admin's permission load degrades only for missing RBAC tables.

# hyper-test: unit

Run: uv run hyper-test admin_permission_load_fails_closed

What was wrong
--------------
``HyperAdmin._load_user_permissions`` wrapped the permission resolution in a
bare ``except Exception: pass``, meant for one case: RBAC tables that do not
exist yet, where the admin falls back to plain ``is_staff`` access. It caught
everything else too:

* A database outage (any error at all) left a staff user with no permission
  set, so ``_user_has_perm`` fell back to "staff has every permission" — the
  admin failed OPEN exactly when it could not check.
* A set already on the user, resolved for another tenant scope, stayed there
  and was served as this scope's answer.

What this proves
----------------
With the resolution raising an undefined-table error the user falls back to
``is_staff`` and any stale set from another scope is removed; with it raising
any other database error the error propagates and nothing is granted; with it
succeeding the resolved set, stamped with this scope, is what is used.

Peak RSS: under 60 MB — no database; the checker is replaced.
"""

from __future__ import annotations

import asyncio

import hyperdjango.admin as admin_module
from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.db.pgzig_connection import OperationalError, ProgrammingError
from hyperdjango.tenancy import TenantKey, tenant_context
from hyperdjango.testkit import check, finish, run_main

_REAL_CHECKER = admin_module.PermissionChecker


def _checker_that(outcome: Exception | set[str]) -> type:
    """A stand-in PermissionChecker whose resolution raises or returns."""

    class _Checker:
        def __init__(self, db: object) -> None:
            self.db = db

        async def _get_all_permissions(self, user: object) -> set[str]:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    return _Checker


def _staff_user() -> dict[str, object]:
    return {
        "id": 7,
        "username": "staffer",
        "is_staff": True,
        "is_superuser": False,
        # A set resolved earlier for another scope (the global one).
        "_permissions": {"view_secret"},
        "_permissions_tenant": None,
    }


async def _load(admin: HyperAdmin, user: dict[str, object]) -> Exception | None:
    try:
        with tenant_context(1):
            await admin._load_user_permissions(user)
    except Exception as exc:  # noqa: BLE001 - the exception is the result
        return exc
    return None


async def run() -> None:
    admin = HyperAdmin(HyperApp(title="perm-load"), prefix="/admin", require_auth=True)
    admin._get_db = lambda: None  # the stand-in checker never uses it

    try:
        admin_module.PermissionChecker = _checker_that(
            ProgrammingError(
                'relation "hyper_user_groups" does not exist', sqlstate="42P01"
            )
        )
        user = _staff_user()
        raised = await _load(admin, user)
        check("missing RBAC tables do not raise", raised is None, repr(raised))
        check(
            "and the other scope's set is removed, not served for this scope",
            "_permissions" not in user,
            repr(user),
        )
        check(
            "so a staff user falls back to plain is_staff access",
            admin._user_has_perm(user, "change_anything"),
        )

        admin_module.PermissionChecker = _checker_that(
            OperationalError("Database connection unavailable")
        )
        user = _staff_user()
        raised = await _load(admin, user)
        check(
            "a database outage propagates instead of granting access",
            isinstance(raised, OperationalError),
            repr(raised),
        )

        admin_module.PermissionChecker = _checker_that(
            {"hyper.view_report", "hyper.change_report"}
        )
        user = _staff_user()
        raised = await _load(admin, user)
        check("a resolved set loads", raised is None, repr(raised))
        check(
            "the resolved set replaces the other scope's, stamped with this scope",
            user.get("_permissions") == {"view_report", "change_report"}
            and user.get("_permissions_tenant") == TenantKey.plain(1),
            repr(user),
        )
        check(
            "and it is what permission checks use",
            admin._user_has_perm(user, "view_report")
            and not admin._user_has_perm(user, "view_secret"),
        )
    finally:
        admin_module.PermissionChecker = _REAL_CHECKER


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
