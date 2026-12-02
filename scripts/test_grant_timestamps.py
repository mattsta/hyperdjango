"""A permission grant records when it was made, whichever way it was written.

CLAUDE.md says "TimestampMixin on ALL models. No exceptions." Nineteen concrete
models did not carry it, and seven of them were the RBAC tables — the permission
catalogue, the three grant junctions, the per-object and per-field grants and the
conditional rules. Those are exactly the rows a compliance review asks about:
when was this user put in this group, when was this permission granted, when was
the grant last touched. The columns holding the answers did not exist, so the
questions could not be answered from the database at all.

Adding the mixin was necessary but not sufficient. Every grant in this layer is
written by a raw ``INSERT ... ON CONFLICT DO NOTHING`` that names only the keys —
it has to be, because that is what makes granting idempotent — and a statement
that never names a column cannot stamp it. So the mixin's columns carry a
database-side ``now()``: the row is stamped by PostgreSQL regardless of which
writer produced it.

These checks go through the real granting API, then read the stored rows and
assert they hold a time. They assert on what the row HOLDS rather than on the
column merely existing, because a column that exists and is always NULL answers
nothing.

Run: uv run hyper-test grant_timestamps
"""

# hyper-test: db_isolated

import asyncio
from datetime import datetime

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

# The tables the convention was missing from, and what each one records.
GRANT_TABLES = (
    ("hyper_permissions", "the permission catalogue"),
    ("hyper_user_groups", "a user's membership of a group"),
    ("hyper_user_permissions", "a permission granted straight to a user"),
    ("hyper_group_permissions", "a permission granted to a group"),
    ("hyper_object_permissions", "a grant over one specific row"),
    ("hyper_field_permissions", "a field-level access rule"),
    ("hyper_permission_rules", "a conditional rule on a permission"),
)


async def stamped(db: Database, table: str) -> tuple[int, int]:
    """(rows, rows whose created_at and updated_at are both set)."""
    total = await db.query_val(f"SELECT count(*) FROM {table}")  # noqa: S608
    stamped_rows = await db.query_val(
        f"SELECT count(*) FROM {table} "  # noqa: S608
        "WHERE created_at IS NOT NULL AND updated_at IS NOT NULL"
    )
    return int(total), int(stamped_rows)


async def make_grants(db: Database) -> None:
    """Exercise every write path, through the API an application uses."""
    checker = PermissionChecker(db)
    user = await checker.create_user(
        "grant-stamp", password="quartz-meadow-lantern-41", email="gs@example.test"
    )
    group = await checker.create_group("stamp-role")

    await checker.create_default_permissions("widget", "Widget")
    await checker.grant_user_perm(user.id, "add_widget", "widget")
    await checker.grant_group_perm(group.id, "change_widget", "widget")
    await checker.add_user_to_group(user.id, group.id)
    await checker.grant_object_perm("view_widget", "widget", "7", user_id=user.id)
    await checker.set_field_access("widget", "secret", "hidden", group_id=group.id)
    await checker.add_rule("change_widget", "widget", "is_owner", {})


async def test_every_grant_row_is_stamped(db: Database) -> None:
    for table, what in GRANT_TABLES:
        total, ok = await stamped(db, table)
        check(
            f"{table} has the rows the grants wrote ({what})",
            total > 0,
            f"rows={total}",
        )
        check(
            f"and every {table} row records when it was written",
            total > 0 and ok == total,
            f"{ok} of {total} rows carry both timestamps — a NULL here is the "
            "question 'when was this granted' going unanswered",
        )


async def test_a_grant_is_stamped_at_the_time_it_was_made(db: Database) -> None:
    """Not merely non-NULL: the stamp is the moment the row was written."""
    checker = PermissionChecker(db)
    before = await db.query_val("SELECT now()")

    user = await checker.create_user(
        "grant-stamp-2", password="quartz-meadow-lantern-42", email="gs2@example.test"
    )
    await checker.grant_user_perm(user.id, "delete_widget", "widget")

    row = await db.query_one(
        "SELECT up.created_at, up.updated_at FROM hyper_user_permissions up "
        "WHERE up.user_id = $1",
        user.id,
    )
    check(
        "the new grant has a creation time",
        row is not None and isinstance(row["created_at"], datetime),
        f"created_at={None if row is None else row['created_at']!r}",
    )
    check(
        "at or after the moment the grant was asked for",
        row is not None and row["created_at"] >= before,
        f"created_at={None if row is None else row['created_at']!r} before={before!r}",
    )
    check(
        "and a last-touched time to go with it",
        row is not None and isinstance(row["updated_at"], datetime),
        f"updated_at={None if row is None else row['updated_at']!r}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await make_grants(db)

        print("\n── every grant row records when it was written ──")
        await test_every_grant_row_is_stamped(db)

        print("\n── and the stamp is the moment it happened ──")
        await test_a_grant_is_stamped_at_the_time_it_was_made(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
