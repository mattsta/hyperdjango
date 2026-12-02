"""Deleting the inviting account keeps the invitation and the membership it made.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_schema_inviter_fk

What was wrong
--------------
``Membership.invited_by_user_id`` was a bare integer: no foreign key. When the
inviting account was deleted the membership went on naming an id that no longer
existed — and, ids being reissued, would name whichever account received that
id next, so "who invited this member" answered with a stranger. The invitation
row's own inviter column is the history an audit of a mis-sent invitation reads
("who invited this address, and who took it back"), so it must survive its
inviter rather than be deleted with it.

What this proves
----------------
Through the service, an administrator invites an address and its owner
accepts: the invitation and the membership both record the administrator.
Deleting the administrator's account leaves the invitation (accepted, with its
address) and the membership in place, each with its inviter cleared to NULL —
nothing cascades, nothing dangles. Both columns are foreign keys to the user
table with ``ON DELETE SET NULL``, and a membership naming an account that does
not exist is refused by the database.

Peak RSS: 147 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    Membership,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import ADMIN_ROLE
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


async def _make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def _set_null_fk(db: Database, table: str, column: str) -> str:
    """The FK action on ``table.column`` referencing the user table, or ''."""
    value = await db.query_val(
        "SELECT c.confdeltype::text FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.conrelid = to_regclass($1) "
        "AND c.confrelid = to_regclass($2) AND a.attname = $3",
        table,
        User._meta.table,
        column,
    )
    return "" if value is None else str(value)


async def test_inviter_deletion(db: Database) -> None:
    service = OrgService(db, POLICY)
    owner = await _make_user("fk_owner")
    admin = await _make_user("fk_admin")
    invitee = await _make_user("fk_invitee")
    org = await service.create_org(owner, "fk-org", "FK")
    await service.add_member(owner, org, admin, roles=(ADMIN_ROLE,))
    invite, token = await service.invite(admin, org, "fk_invitee@example.test")
    membership = await service.accept_invite(invitee, token)

    check(
        "the invitation records its inviter",
        invite.invited_by_user_id == admin.id,
        repr(invite.invited_by_user_id),
    )
    check(
        "the membership accepted from it records the same inviter",
        membership.invited_by_user_id == admin.id,
        repr(membership.invited_by_user_id),
    )

    await User.objects.using(db).filter(id=admin.id).delete()

    kept_invite = await OrgInvite.objects.using(db).filter(id=invite.id).first()
    check(
        "the invitation survives its inviter's deletion",
        kept_invite is not None,
        "the invitation history was deleted with the account that issued it",
    )
    check(
        "it still says what happened and to whom",
        kept_invite is not None
        and kept_invite.accepted_at is not None
        and kept_invite.email == "fk_invitee@example.test",
        repr(kept_invite),
    )
    check(
        "its inviter is cleared, not left naming a deleted account",
        kept_invite is not None and kept_invite.invited_by_user_id is None,
        repr(kept_invite and kept_invite.invited_by_user_id),
    )
    kept_member = (
        await Membership.objects.using(db)
        .filter(user_id=invitee.id, org_id=org.id)
        .first()
    )
    check(
        "the membership survives its inviter's deletion",
        kept_member is not None,
    )
    check(
        "and its inviter is cleared, not dangling",
        kept_member is not None and kept_member.invited_by_user_id is None,
        repr(kept_member and kept_member.invited_by_user_id),
    )


async def test_declared_keys(db: Database) -> None:
    check(
        "Membership.invited_by_user_id is a foreign key ON DELETE SET NULL",
        await _set_null_fk(db, Membership._meta.table, "invited_by_user_id") == "n",
    )
    check(
        "OrgInvite.invited_by_user_id is a foreign key ON DELETE SET NULL",
        await _set_null_fk(db, OrgInvite._meta.table, "invited_by_user_id") == "n",
    )
    user = await _make_user("fk_dangle")
    org_id = await db.query_val("SELECT id FROM hyper_organizations LIMIT 1")
    refused = ""
    try:
        # authority-write: the foreign key is proven by writing the row the
        # service never would — one naming an account that does not exist
        await db.execute(
            f"INSERT INTO {Membership._meta.table} (user_id, org_id, state, "  # noqa: S608 — table name from the model
            "is_default, invited_by_user_id, created_at, updated_at) "
            "VALUES ($1, $2, 'active', FALSE, $3, now(), now())",
            user.id,
            org_id,
            2_000_000_000,
        )
    except DatabaseError as exc:
        refused = str(exc)
    check(
        "a membership naming an inviter that does not exist is refused",
        "foreign key" in refused,
        refused,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        print("\n── the inviter's account is deleted ──")
        await test_inviter_deletion(db)
        print("\n── the columns are foreign keys ──")
        await test_declared_keys(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
