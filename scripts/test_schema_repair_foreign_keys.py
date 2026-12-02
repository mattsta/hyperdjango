"""Schema repair adds, replaces and validates declared foreign keys, or refuses by name.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_foreign_keys

What was wrong
--------------
``SchemaRepairer`` added missing columns and indexes and nothing else, so a
foreign key a model gained after its table was created never reached that
table. The case that shipped: ``Membership.invited_by_user_id`` became a
foreign key to the user table, ``ON DELETE SET NULL``, so that deleting an
inviter clears the column instead of leaving it naming an id the next new
account would be issued. On every organization database created before that,
the column stayed a bare integer — "who invited this member" could come to
name a stranger — while the model said otherwise and the app booted anyway.
A key whose ``ON DELETE`` action the model changed, and one left ``NOT VALID``,
were never brought to the declaration either.

What this proves
----------------
On ``hyper_memberships`` shaped as the older release had it (no foreign key on
the inviter), a membership naming an inviter that does not exist makes the
repair refuse, naming the table, the column and the one row, and nothing is
added; the doctor's ``database/schema_drift`` check reports the same refusal
as a FAIL before any startup meets it. With that row corrected, the repair
adds the key under the name a fresh table gives it, validated, ``ON DELETE SET
NULL`` — and deleting the inviter's account now clears the column while the
membership stays. On a second pair of tables, a key whose declared action
changed is replaced with the new action and a key left ``NOT VALID`` is
validated; each repaired table re-plans to no drift.

Peak RSS: 156 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_database import check_schema_drift
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
MEMBERSHIPS = Membership._meta.table
INVITER_FK = f"{MEMBERSHIPS}_invited_by_user_id_fkey"
PARENTS = "repair_fk_parents"
CHILDREN = "repair_fk_children"


class FkParent(TimestampMixin, Model):
    class Meta:
        table = PARENTS

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class FkChild(TimestampMixin, Model):
    """The model now: CASCADE on one key, and a second key to validate."""

    class Meta:
        table = CHILDREN

    id: int = Field(primary_key=True, auto=True)
    parent_id: int = Field(foreign_key=FkParent, on_delete="CASCADE")
    other_id: int | None = Field(default=None, foreign_key=FkParent)


async def _fk(db: Database, table: str, name: str) -> tuple[str, bool] | None:
    """(ON DELETE action letter, validated) for a named foreign key, or None."""
    row = await db.query_one(
        "SELECT confdeltype::text AS action, convalidated FROM pg_constraint "
        "WHERE conrelid = to_regclass($1) AND conname = $2 AND contype = 'f'",
        table,
        name,
    )
    if row is None:
        return None
    return str(row["action"]), bool(row["convalidated"])


async def _user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


def _doctor() -> tuple[CheckStatus, str]:
    (result,) = check_schema_drift(DoctorContext(database_url=DB_URL))
    return result.status, result.detail


async def test_membership_inviter_key(db: Database) -> None:
    await db.execute(f"ALTER TABLE {MEMBERSHIPS} DROP CONSTRAINT {INVITER_FK}")
    check(
        "the older shape has no inviter foreign key",
        await _fk(db, MEMBERSHIPS, INVITER_FK) is None,
    )
    owner = await _user("fk_owner")
    inviter = await _user("fk_inviter")
    member = await _user("fk_member")
    stray = await _user("fk_stray")
    # authority-write: fixture organization; this file tests the schema repair
    org = await Organization.objects.create(slug="fk-org", name="FK")
    for user_id, invited_by in (
        (owner.id, None),
        (member.id, inviter.id),
        (stray.id, inviter.id + 10_000),
    ):
        # authority-write: the orphaned inviter is only writable because the
        # older shape lacks the key; no service call can produce one
        await db.execute(
            f"INSERT INTO {MEMBERSHIPS} (user_id, org_id, state, is_default, "  # noqa: S608 — table name from the model
            "invited_by_user_id, created_at, updated_at) "
            "VALUES ($1, $2, 'active', FALSE, $3, now(), now())",
            user_id,
            org.id,
            invited_by,
        )

    status, detail = await asyncio.to_thread(_doctor)
    check(
        "the doctor FAILs, naming the refusal before a startup meets it",
        status is CheckStatus.FAIL
        and f"{MEMBERSHIPS}.invited_by_user_id" in detail
        and "REFUSED" in detail,
        f"{status}: {detail}",
    )

    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, Membership)
    except SchemaRepairRefused as exc:
        raised = exc
    refusal = raised.refusals[0] if raised is not None else None
    check(
        "the repair refuses, naming the table, the column and the one orphan",
        refusal is not None
        and refusal.table == MEMBERSHIPS
        and refusal.subject == "invited_by_user_id"
        and refusal.rows == 1,
        repr(raised),
    )
    check("and adds no key", await _fk(db, MEMBERSHIPS, INVITER_FK) is None)

    await db.execute(
        f"UPDATE {MEMBERSHIPS} SET invited_by_user_id = NULL WHERE user_id = $1",  # noqa: S608 — table name from the model
        stray.id,
    )
    repair = await SchemaRepairer.repair(db, Membership)
    check(
        "with the orphan corrected, the key is added",
        repair.added_foreign_keys == (INVITER_FK,),
        repr(repair),
    )
    check(
        "under the fresh table's name, ON DELETE SET NULL, validated",
        await _fk(db, MEMBERSHIPS, INVITER_FK) == ("n", True),
        repr(await _fk(db, MEMBERSHIPS, INVITER_FK)),
    )
    await User.objects.filter(id=inviter.id).delete()
    kept = await db.query_one(
        f"SELECT invited_by_user_id FROM {MEMBERSHIPS} WHERE user_id = $1",  # noqa: S608 — table name from the model
        member.id,
    )
    check(
        "deleting the inviter clears the column and keeps the membership",
        kept is not None and kept["invited_by_user_id"] is None,
        repr(kept),
    )
    again = await SchemaRepairer.plan(db, Membership)
    check(
        "the repaired table plans no foreign-key work",
        not again.add_foreign_keys and not again.refusals,
        repr(again.describe()),
    )


async def test_action_and_validation(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {CHILDREN} CASCADE")
    await db.execute(f"DROP TABLE IF EXISTS {PARENTS} CASCADE")
    await create_table_for_model(FkParent, db=db)
    await create_table_for_model(FkChild, db=db)
    parent_key = f"{CHILDREN}_parent_id_fkey"
    other_key = f"{CHILDREN}_other_id_fkey"
    # The older shape: the parent key without an action, the other key added
    # NOT VALID and never validated.
    await db.execute(f"ALTER TABLE {CHILDREN} DROP CONSTRAINT {parent_key}")
    await db.execute(
        f"ALTER TABLE {CHILDREN} ADD CONSTRAINT {parent_key} "
        f"FOREIGN KEY (parent_id) REFERENCES {PARENTS}(id)"
    )
    await db.execute(f"ALTER TABLE {CHILDREN} DROP CONSTRAINT {other_key}")
    await db.execute(
        f"ALTER TABLE {CHILDREN} ADD CONSTRAINT {other_key} "
        f"FOREIGN KEY (other_id) REFERENCES {PARENTS}(id) NOT VALID"
    )
    parent = await FkParent.objects.create(name="p")
    other = await FkParent.objects.create(name="o")
    await FkChild.objects.create(parent_id=parent.id, other_id=other.id)

    plan = await SchemaRepairer.plan(db, FkChild)
    check(
        "the plan replaces the parent key and validates the other",
        [op.name for op in plan.add_foreign_keys] == [parent_key]
        and plan.add_foreign_keys[0].replaces == parent_key
        and [op.name for op in plan.validate_constraints] == [other_key],
        repr(plan.describe()),
    )
    repair = await SchemaRepairer.repair(db, FkChild)
    check(
        "the repair reports both",
        repair.added_foreign_keys == (parent_key,)
        and repair.validated_constraints == (other_key,),
        repr(repair),
    )
    check(
        "the parent key now cascades, validated",
        await _fk(db, CHILDREN, parent_key) == ("c", True),
    )
    check(
        "the other key is validated",
        await _fk(db, CHILDREN, other_key) == ("a", True),
    )
    await FkParent.objects.filter(id=parent.id).delete()
    remaining = await db.query_val(f"SELECT count(*) FROM {CHILDREN}")  # noqa: S608 — test-owned table
    check("deleting the parent cascades to its child", remaining == 0, repr(remaining))
    again = await SchemaRepairer.plan(db, FkChild)
    check("the repaired table plans no drift", not again.has_drift, repr(again))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {CHILDREN} CASCADE")
        await db.execute(f"DROP TABLE IF EXISTS {PARENTS} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        print("\n── a membership's inviter key reaches an older table ──")
        await test_membership_inviter_key(db)
        print("\n── a changed action is replaced, an unvalidated key validated ──")
        await test_action_and_validation(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {CHILDREN} CASCADE")
        await db.execute(f"DROP TABLE IF EXISTS {PARENTS} CASCADE")
        await drop_org_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
