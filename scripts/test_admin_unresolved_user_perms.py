#!/usr/bin/env python3
"""An admin session the checker cannot resolve holds no permissions.

``_load_user_permissions`` resolves a staff session's permission set into
``user["_permissions"]``, and ``_user_has_perm`` treats an UNSET set as "RBAC
is not installed here" and answers with ``is_staff`` — every permission. A
session carrying no user id returned from the loader before setting anything,
so it fell straight into that fallback: the one session the checker could not
resolve to a user was the one granted every model permission.

The loader now records an empty set for it. This proves a staff-flagged
session with no user id is refused every model permission, and that the set it
was given is the empty one rather than nothing.

# hyper-test: unit
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.testkit import check, finish, run_main

SECRET = "admin-unresolved-user-secret-0123456789"


async def run_tests() -> None:
    admin = HyperAdmin(HyperApp(title="admin-unresolved"), secret_key=SECRET)
    session: dict[str, object] = {"is_staff": True, "username": "ghost"}
    await admin._load_user_permissions(session)
    check(
        "a session with no user id is given an empty permission set",
        session.get("_permissions") == set(),
        str(session.get("_permissions")),
    )
    for codename in ("view_widget", "add_widget", "change_widget", "delete_widget"):
        check(
            f"and is refused {codename}",
            admin._user_has_perm(session, codename) is False,
        )


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
