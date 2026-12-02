"""A schema repair over rows that break a constraint refuses by name; it never fails part-way.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_names_offending_rows

What was wrong
--------------
``SchemaRepairer.apply`` added a missing CHECK with the one statement a
migration uses — a block that counts the violating rows and raises, then an
``ADD CONSTRAINT`` that scans the table. On a database in service that is the
normal case: ``chk_hyper_users_email_address`` was added to ``hyper_users`` by
the additive repair at startup, one existing account held an address the rule
refuses, and the ``DatabaseError`` escaped ``apply`` after the columns and
indexes but before the guards and triggers — abandoning the rest of that
table's repair and every table ``repair_all`` had not reached yet, with a
message naming a count but no row. A write between the plan and the apply
(the plan counted nothing) raised the same way. An EXCLUDE constraint, which
has no ``NOT VALID`` form, failed identically. A NOT NULL tightening was
refused at plan time, but named only a count.

Why it mattered
---------------
A startup that provisions through ``repair_all`` stopped with a raw database
error, later tables left behind, and no way to find the rows short of writing
the query oneself — while the constraint that would have held NEW writes to the
rule was not in place at all.

What this proves
----------------
Against real tables in this file's schema, including the platform ``User``:
an existing account with an address the rule refuses makes ``repair_all`` raise
``SchemaRepairRefused`` naming ``hyper_users.chk_hyper_users_email_address``,
one row, and that row by primary key; the constraint is in place ``NOT VALID``
and refuses a new bad address; the table repaired AFTER it in the same call got
its missing column; once the row is fixed the next repair validates the
constraint and a further plan is clean. A violating write landing between the
plan and the apply comes back as a refusal on the returned repair, not a raise.
A NOT NULL refusal names its rows by key; an exclusion constraint over
overlapping rows is refused naming the pair and is not added.

Measured peak RSS: under 80 MB — a handful of rows in four small tables.
"""

import asyncio

from hyperdjango.auth.user import User
from hyperdjango.constraints import Exclude
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
EMAIL_CHECK = "chk_hyper_users_email_address"


class SrnLater(TimestampMixin, Model):
    """A table ``repair_all`` reaches AFTER the one that refuses."""

    class Meta:
        table = "srn_later"

    id: int = Field(primary_key=True, auto=True)
    note: str = Field(default="")


class SrnRow(TimestampMixin, Model):
    class Meta:
        table = "srn_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field()


class SrnSlot(TimestampMixin, Model):
    class Meta:
        table = "srn_slots"
        constraints = [Exclude("srn_slots_room_once", expressions=[("room", "=")])]

    id: int = Field(primary_key=True, auto=True)
    room: str = Field()


async def _constraints(db: Database, table: str) -> dict[str, bool]:
    """CHECK/EXCLUDE constraint name -> validated, on ``table``."""
    rows = await db.query(
        "SELECT conname, convalidated FROM pg_catalog.pg_constraint "
        "WHERE conrelid = to_regclass($1) AND contype IN ('c', 'x')",
        table,
    )
    return {row["conname"]: row["convalidated"] for row in rows}


async def _refusal_of(db: Database, sql: str, *params: str | int) -> str:
    try:
        await db.execute(sql, *params)
    except DatabaseError as exc:
        return str(exc)
    return ""


async def _repair_refused(
    db: Database, models: list[type]
) -> SchemaRepairRefused | None:
    try:
        await SchemaRepairer.repair_all(db, models)
    except SchemaRepairRefused as exc:
        return exc
    return None


async def test_email_check_over_an_existing_bad_address(db: Database) -> None:
    print("\n=== chk_hyper_users_email_address over an existing bad address ===")
    await create_table_for_model(User, db=db, drop=True)
    await create_table_for_model(SrnLater, db=db, drop=True)
    alice = User(username="srn-alice", email="alice@example.com")
    await alice.save()
    bob = User(username="srn-bob", email="bob@example.com")
    await bob.save()
    await db.execute(f'ALTER TABLE hyper_users DROP CONSTRAINT "{EMAIL_CHECK}"')
    await db.execute(
        "UPDATE hyper_users SET email = $1 WHERE id = $2", "not an address", alice.id
    )
    await db.execute("ALTER TABLE srn_later DROP COLUMN note")

    refused = await _repair_refused(db, [User, SrnLater])
    mine = (
        []
        if refused is None
        else [r for r in refused.refusals if r.subject == EMAIL_CHECK]
    )
    check(
        "repair_all refuses by name instead of failing part-way",
        refused is not None and len(mine) == 1,
        "no refusal" if refused is None else str(refused),
    )
    check(
        "the refusal names the table, the constraint, one row and that row by key",
        len(mine) == 1
        and mine[0].table == "hyper_users"
        and mine[0].rows == 1
        and mine[0].examples == (f"({alice.id})",)
        and f"hyper_users.{EMAIL_CHECK}" in str(refused)
        and f"(1 row(s)), e.g. ({alice.id})" in str(refused),
        str(refused),
    )
    live = await _constraints(db, "hyper_users")
    check(
        "the constraint is in place NOT VALID",
        live.get(EMAIL_CHECK) is False,
        f"{live}",
    )
    message = await _refusal_of(
        db, "UPDATE hyper_users SET email = $1 WHERE id = $2", "bad\r\nBcc: x", bob.id
    )
    check(
        "and refuses a new bad address while the old row waits",
        EMAIL_CHECK in message,
        message or "accepted",
    )
    later_has_note = await db.query_val(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'srn_later' "
        "AND column_name = 'note'"
    )
    check(
        "the table after the refusing one was still repaired",
        later_has_note == 1,
        f"note columns: {later_has_note}",
    )

    await db.execute(
        "UPDATE hyper_users SET email = $1 WHERE id = $2", "alice@example.com", alice.id
    )
    (repair, _later) = await SchemaRepairer.repair_all(db, [User, SrnLater])
    live = await _constraints(db, "hyper_users")
    check(
        "once the row is fixed the next repair validates it",
        EMAIL_CHECK in repair.validated_constraints and live.get(EMAIL_CHECK) is True,
        f"{repair} {live}",
    )
    again = await SchemaRepairer.plan(db, User)
    check("and a further plan is clean", not again.has_drift, f"{again.describe()}")


async def test_a_write_between_plan_and_apply(db: Database) -> None:
    print("\n=== a violating write between the plan and the apply ===")
    await db.execute(f'ALTER TABLE hyper_users DROP CONSTRAINT "{EMAIL_CHECK}"')
    plan = await SchemaRepairer.plan(db, User)
    check(
        "the plan found nothing to refuse",
        EMAIL_CHECK in plan.check_names and not plan.refusals,
        f"{plan.describe()}",
    )
    carol = User(username="srn-carol", email="carol@example.com")
    await carol.save()
    await db.execute(
        "UPDATE hyper_users SET email = $1 WHERE id = $2", "carol at home", carol.id
    )
    repair = None
    raised = ""
    try:
        repair = await SchemaRepairer.apply(db, plan)
    except DatabaseError as exc:
        raised = str(exc)
    check("the apply does not raise", raised == "", raised)
    refusals = () if repair is None else repair.refused
    check(
        "the row comes back as a refusal naming it by key",
        len(refusals) == 1
        and refusals[0].subject == EMAIL_CHECK
        and refusals[0].examples == (f"({carol.id})",),
        f"{refusals}",
    )
    live = await _constraints(db, "hyper_users")
    check(
        "and the constraint is in place NOT VALID",
        live.get(EMAIL_CHECK) is False,
        f"{live}",
    )


async def test_not_null_refusal_names_rows(db: Database) -> None:
    print("\n=== a NOT NULL refusal names its rows ===")
    await create_table_for_model(SrnRow, db=db, drop=True)
    await db.execute("ALTER TABLE srn_rows ALTER COLUMN label DROP NOT NULL")
    for label in (None, "kept", None):
        await db.execute("INSERT INTO srn_rows (label) VALUES ($1)", label)
    plan = await SchemaRepairer.plan(db, SrnRow)
    refusal = next((r for r in plan.refusals if r.subject == "label"), None)
    check(
        "the refusal names the two NULL rows by key",
        refusal is not None
        and refusal.rows == 2
        and refusal.examples == ("(1)", "(3)"),
        f"{plan.refusals}",
    )


async def test_exclusion_over_overlapping_rows(db: Database) -> None:
    print("\n=== an exclusion constraint over rows that violate it ===")
    await create_table_for_model(SrnSlot, db=db, drop=True)
    await db.execute('ALTER TABLE srn_slots DROP CONSTRAINT "srn_slots_room_once"')
    for room in ("a", "a", "b"):
        await db.execute("INSERT INTO srn_slots (room) VALUES ($1)", room)
    refused = await _repair_refused(db, [SrnSlot])
    mine = (
        []
        if refused is None
        else [r for r in refused.refusals if r.subject == "srn_slots_room_once"]
    )
    check(
        "the repair refuses naming the pair of rows",
        len(mine) == 1
        and mine[0].rows == 1
        and len(mine[0].examples) == 1
        and "(1)" in mine[0].examples[0]
        and "(2)" in mine[0].examples[0],
        "no refusal" if refused is None else str(refused),
    )
    live = await _constraints(db, "srn_slots")
    check(
        "and the exclusion constraint is not added",
        "srn_slots_room_once" not in live,
        f"{live}",
    )


async def _main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await test_email_check_over_an_existing_bad_address(db)
        await test_a_write_between_plan_and_apply(db)
        await test_not_null_refusal_names_rows(db)
        await test_exclusion_over_overlapping_rows(db)
    finally:
        for table in ("srn_slots", "srn_rows", "srn_later", "hyper_users"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(_main())


if __name__ == "__main__":
    run_main(main)
