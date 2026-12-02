#!/usr/bin/env python3
"""Setting staff through any surface yields one answer from every reader.

What was wrong. "Is this caller staff" had two writable authorities — the
``hyper_users.is_staff`` column and membership of the ``staff`` RBAC role — and
the admin panel wrote them from two surfaces with no synchronisation: the user
form's Permissions checkbox wrote the column, the "add to staff group" bulk
action wrote the role. Both creation paths set them together and nothing kept
them equal afterwards.

Why it mattered. De-escalation was unreliable in both directions, and which
direction won depended on which gate a handler author had reached for. A
superuser unchecking is_staff on Bob's form dropped Bob's sessions; Bob logged
back in, ``build_session_data`` read his groups, which still contained
``staff``, and wrote ``is_staff: True`` into the new session. Bob passed
``Require.staff()``, ``rest.IsAdminUser`` and every application's
``require_staff`` again, and was refused only by the admin panel's own login
gate, which read the column. Removing the role instead left the column, with
the opposite split.

What this proves. The role is the one authority — ``SessionUser.is_staff`` is
derived from it, so every guard and template flag already read it — and
``PermissionChecker.set_global_role`` is the one writer, projecting the role
onto the column in the same call. Setting staff through each surface in turn
(``create_user``, the admin's user form, the admin's bulk action) is followed by
asking every reader: the role membership, the column, ``SessionUser.is_staff``
built from the roles, and the admin panel's login gate. All four agree, on the
grant and on the revoke.

Reverting create_user to write only the column, or the form hook to write only
the column, leaves the readers disagreeing and fails those checks.

# hyper-test: db_isolated

Usage:
    uv run hyper-test staff_authority
"""

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth.permissions import GLOBAL_ROLE_COLUMNS, PermissionChecker
from hyperdjango.auth.user import SessionUser, User, drop_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# env-boundary: the suite-local database locator every db_isolated file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

PASSWORD = "staff-authority-detector-password"


class _FakeRequest:
    """Carries just the signed-in administrator a bulk action gates on."""

    def __init__(self, admin_user: dict[str, object]) -> None:
        self._admin_user = admin_user


async def _readers(db, checker, user_id: int) -> dict[str, bool]:
    """Ask every authority the same question, four different ways."""
    roles = frozenset(await checker.get_user_group_names(user_id))
    row = await User.objects.using(db).filter(id=user_id).first()
    session_user = SessionUser(
        {
            "id": user_id,
            "username": row.username,
            "is_authenticated": True,
            "groups": sorted(roles),
            "permissions": [],
        }
    )
    return {
        "role": "staff" in roles,
        "column": bool(row.is_staff),
        "session_user": session_user.is_staff,
        "admin_login_gate": bool(roles & frozenset(GLOBAL_ROLE_COLUMNS)),
    }


def _agree(answers: dict[str, bool], expected: bool) -> bool:
    return all(value is expected for value in answers.values())


def _find_action(admin, slug: str):
    config = admin._models["users"]
    for action in config.actions:
        if action.name == slug:
            return config, action
    raise AssertionError(f"admin action {slug!r} is not registered")


def _find_hook(admin, db):
    """The user form's privilege writer: the registration's authority writer
    for the owned flag columns, called as the edit form calls it — with the
    row as stored."""
    writer = admin._models["users"].authority_writer
    assert writer is not None and writer.columns is not None, (
        "the user registration routes no privilege columns"
    )

    async def hook(request, owned, user_id):
        stored = await db.query_one("SELECT * FROM hyper_users WHERE id = $1", user_id)
        await writer.columns(request, user_id, owned, dict(stored))

    return hook


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        checker = PermissionChecker(db)
        await checker.ensure_tables()

        admin = HyperAdmin(HyperApp(title="staff-authority"), prefix="/admin")
        admin.register_auth_models()
        superuser_request = _FakeRequest({"id": 1, "is_superuser": True})

        # ── Surface 1: create_user(is_staff=True) ────────────────────────
        created = await checker.create_user(
            "authority-created", PASSWORD, is_staff=True
        )
        answers = await _readers(db, checker, created.id)
        check(
            "create_user(is_staff=True): every reader says staff",
            _agree(answers, True),
            str(answers),
        )

        plain = await checker.create_user("authority-plain", PASSWORD)
        answers = await _readers(db, checker, plain.id)
        check(
            "create_user(): every reader says not staff",
            _agree(answers, False),
            str(answers),
        )

        # ── Surface 2: the admin's user form ─────────────────────────────
        hook = _find_hook(admin, db)
        await hook(superuser_request, {"is_staff": True}, plain.id)
        answers = await _readers(db, checker, plain.id)
        check(
            "the admin form granting staff: every reader says staff",
            _agree(answers, True),
            str(answers),
        )

        await hook(superuser_request, {"is_staff": False}, plain.id)
        answers = await _readers(db, checker, plain.id)
        check(
            "the admin form revoking staff: every reader says not staff",
            _agree(answers, False),
            str(answers),
        )
        check(
            "revoking through the form really removed the role, not just the box",
            not await checker.is_in_group(plain.id, "staff"),
        )

        # ── Surface 3: the admin's bulk action ───────────────────────────
        bulk_target = await checker.create_user("authority-bulk", PASSWORD)
        config, action = _find_action(admin, "add_to_staff")
        message = await action.handler(config, superuser_request, [str(bulk_target.id)])
        check(
            "the bulk action reports the grant",
            "Added 1 user(s)" in message,
            message,
        )
        answers = await _readers(db, checker, bulk_target.id)
        check(
            "the admin bulk action: every reader says staff",
            _agree(answers, True),
            str(answers),
        )

        # ── The sequence the finding described, end to end ───────────────
        bob = await checker.create_user("authority-bob", PASSWORD, is_staff=True)
        await hook(superuser_request, {"is_staff": False}, bob.id)
        roles_after = frozenset(await checker.get_user_group_names(bob.id))
        check(
            "unchecking the box does not leave the role behind",
            "staff" not in roles_after,
            str(sorted(roles_after)),
        )
        relogin = SessionUser(
            {
                "id": bob.id,
                "username": "authority-bob",
                "is_authenticated": True,
                "groups": sorted(roles_after),
                "permissions": [],
            }
        )
        check(
            "so the session built at his next login is not staff either",
            relogin.is_staff is False,
        )

        # ── The superuser role projects onto its own column the same way ──
        await checker.set_global_role(bob.id, "superuser", True)
        row = await User.objects.using(db).filter(id=bob.id).first()
        check(
            "granting superuser writes both the role and its column",
            row.is_superuser and await checker.is_in_group(bob.id, "superuser"),
            f"column={row.is_superuser}",
        )
        await checker.set_global_role(bob.id, "superuser", False)
        row = await User.objects.using(db).filter(id=bob.id).first()
        check(
            "revoking superuser clears both",
            not row.is_superuser and not await checker.is_in_group(bob.id, "superuser"),
            f"column={row.is_superuser}",
        )
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> int:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
