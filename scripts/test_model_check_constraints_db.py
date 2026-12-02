"""The database refuses what a model's CHECK constraints forbid, from any writer.

What was wrong: no model could declare a CHECK constraint and none was ever
created, so PostgreSQL accepted every row the column types allowed — a
membership status ``'banana'`` (after which the ORM's enum coercion made the
organization's whole member list raise ``ValueError``), ``seats = -5``, an
invitation both accepted AND revoked. Invariants enforced only by Python are
not enforced against a psql session, a COPY, another service or a raw UPDATE.

The fix is ``Meta.constraints = [Check(name, Q(...))]`` plus a CHECK derived
for every enum-annotated column, created by ``create_table_for_model`` /
``hyper setup``, read back by the migration introspector, diffed by name, and
added by ``SchemaRepairer`` to a table that predates them. A migration adding
one over rows that violate it fails naming the constraint, the table and the
row count. The repair adds it ``NOT VALID`` and validates it separately: over
violating rows it used to fail part-way through the repair (abandoning the
rest of that table and every table after it); now the constraint stays in
place binding new writes and the repair refuses by name — table, constraint,
count, and up to five rows by primary key — and validates it on the run after
the rows are fixed. A check declared ``validate=False`` stays ``NOT VALID``.

What this proves, against a real table in this file's own schema:

- raw INSERT/UPDATE of an out-of-enum value, a negative count, a double
  outcome, a slug outside its grammar, is refused and the error names the
  constraint; the ORM's own writes — including an int enum stored in a TEXT
  column — are accepted, and a NULL in a nullable enum column passes;
- the introspector reads every check back with its definition and the diff
  of the freshly created table is empty;
- a table stripped of its checks is repaired: the plan lists them, the repair
  adds them, a second plan is clean, and the database refuses again;
- a repair over violating rows raises ``SchemaRepairRefused`` naming the
  table, each constraint, the count and the rows by key, leaves each
  constraint NOT VALID refusing new violating writes, and validates it once
  the rows are fixed; a migration's AddCheckConstraint refuses over the rows
  naming the count; a ``validate=False`` check is added NOT VALID over them
  and still holds new writes;
- a stale derived enum check (the enum's members changed) is dropped by the
  repair and reported by the differ, while a user check the model does not
  declare is left to the differ, which drops it reversibly.

Peak RSS from the run JSON: 75 MB (the interpreter and the native
module; the file writes a few dozen rows).

Each case recreates the tables rather than emptying them with
``reset_tables``: the subject is the constraints' DDL, and the cases strip,
add, repair and replace CHECK constraints on the table itself.

Run: uv run hyper-test model_check_constraints_db
"""

# hyper-test: db_isolated

import asyncio
import enum
from datetime import UTC, datetime

from hyperdjango.constraints import Check
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import (
    AddCheckConstraint,
    DatabaseIntrospector,
    DropConstraint,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    Q,
    create_table_for_model,
    model_check_constraints,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.where import BindValue

DB_URL = isolated_database_url()


class CcdStatus(enum.Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class CcdLevel(enum.IntEnum):
    LOW = 0
    HIGH = 20


class CcdOrg(TimestampMixin, Model):
    class Meta:
        table = "ccd_orgs"
        constraints = [
            Check("ccd_seats_nonneg", Q(seats__gte=0)),
            Check(
                "ccd_one_outcome",
                ~(Q(accepted_at__isnull=False) & Q(revoked_at__isnull=False)),
            ),
            Check("ccd_slug_grammar", Q(slug__regex=r"^[a-z0-9]+(-[a-z0-9]+)*$")),
        ]

    id: int = Field(primary_key=True, auto=True)
    slug: str = Field()
    seats: int = Field(default=0)
    status: CcdStatus = Field(default=CcdStatus.ACTIVE)
    previous: CcdStatus | None = Field(default=None)
    level: CcdLevel = Field(default=CcdLevel.LOW)
    accepted_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)


class CcdLater(TimestampMixin, Model):
    class Meta:
        table = "ccd_later"
        constraints = [Check("ccd_later_nonneg", Q(n__gte=0), validate=False)]

    id: int = Field(primary_key=True, auto=True)
    n: int = Field(default=0)


MODELS = [CcdOrg, CcdLater]


def _enum_check_name(column: str) -> str:
    (name,) = [
        c.name
        for c in model_check_constraints(CcdOrg)
        if c.derived and c.name.startswith(f"ccd_orgs_{column}_enum_")
    ]
    return name


async def refused_by(db: Database, sql: str, *params: BindValue) -> str:
    """Run a write; return the database's refusal message, or '' if it landed."""
    try:
        await db.execute(sql, *params)
    except DatabaseError as exc:
        return str(exc)
    return ""


async def live_checks(db: Database, table: str) -> dict[str, bool]:
    """CHECK constraint name -> whether it is validated, on ``table``."""
    rows = await db.query(
        "SELECT conname, convalidated FROM pg_catalog.pg_constraint "
        "WHERE conrelid = to_regclass($1) AND contype = 'c'",
        table,
    )
    return {row["conname"]: row["convalidated"] for row in rows}


async def strip_checks(db: Database, table: str) -> None:
    """Rewind a table to the shape it had before it declared any CHECK."""
    for name in await live_checks(db, table):
        await db.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')


async def fresh(db: Database) -> None:
    for model in MODELS:
        await create_table_for_model(model, db=db, drop=True)


async def test_writes_are_held_to_the_checks(db: Database) -> None:
    print("\n=== the database refuses what the checks forbid ===")
    await fresh(db)
    org = CcdOrg(slug="acme", seats=3, level=CcdLevel.HIGH)
    await org.save()
    stored = await db.query_one(
        "SELECT status, level, previous FROM ccd_orgs WHERE id = $1", org.id
    )
    check(
        "the ORM's own write lands, an int enum stored as its integer value",
        stored is not None
        and stored["status"] == "active"
        and stored["level"] == 20
        and stored["previous"] is None,
        f"{stored}",
    )

    status_check = _enum_check_name("status")
    cases: list[tuple[str, str, str, tuple[BindValue, ...]]] = [
        (
            "status 'banana'",
            status_check,
            "INSERT INTO ccd_orgs (slug, status, level) VALUES ($1, $2, $3)",
            ("banana-co", "banana", 0),
        ),
        (
            "seats = -5",
            "ccd_seats_nonneg",
            "INSERT INTO ccd_orgs (slug, seats, status, level) VALUES ($1, $2, $3, $4)",
            ("neg", -5, "active", 0),
        ),
        (
            "accepted AND revoked",
            "ccd_one_outcome",
            "INSERT INTO ccd_orgs (slug, status, level, accepted_at, revoked_at) "
            "VALUES ($1, $2, $3, $4, $4)",
            ("both", "active", 0, datetime(2026, 1, 1, tzinfo=UTC)),
        ),
        (
            "slug 'Acme' outside the grammar",
            "ccd_slug_grammar",
            "INSERT INTO ccd_orgs (slug, status, level) VALUES ($1, $2, $3)",
            ("Acme", "active", 0),
        ),
        (
            "an int enum value outside the enum",
            _enum_check_name("level"),
            "INSERT INTO ccd_orgs (slug, status, level) VALUES ($1, $2, $3)",
            ("lvl", "active", 7),
        ),
        (
            "a nullable enum column given a value outside the enum",
            _enum_check_name("previous"),
            "INSERT INTO ccd_orgs (slug, status, level, previous) "
            "VALUES ($1, $2, $3, $4)",
            ("prev", "active", 0, "banana"),
        ),
        (
            "UPDATE of an existing row to 'banana'",
            status_check,
            "UPDATE ccd_orgs SET status = $1 WHERE id = $2",
            ("banana", org.id),
        ),
    ]
    for label, name, sql, params in cases:
        message = await refused_by(db, sql, *params)
        check(
            f"{label} is refused, naming {name}",
            name in message,
            message or "the database accepted it",
        )
    count = await db.query_val("SELECT count(*) FROM ccd_orgs")
    status = await db.query_val("SELECT status FROM ccd_orgs WHERE id = $1", org.id)
    check(
        "nothing refused was stored",
        count == 1 and status == "active",
        f"{count} {status}",
    )


async def test_introspection_round_trip(db: Database) -> None:
    print("\n=== introspection reads the checks back; the diff is empty ===")
    await fresh(db)
    tables = frozenset(model._meta.table for model in MODELS)
    snapshot = await DatabaseIntrospector.introspect(db, only_tables=tables)
    live = {c.name: c for c in snapshot.tables["ccd_orgs"].get_check_constraints()}
    declared = [c.name for c in model_check_constraints(CcdOrg)]
    check(
        "every declared and derived check is read back by name",
        sorted(live) == sorted(declared),
        f"live={sorted(live)} declared={sorted(declared)}",
    )
    check(
        "each carries its definition",
        all((c.definition or "").startswith("CHECK (") for c in live.values()),
        [c.definition for c in live.values()],
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(m) for m in MODELS], snapshot)
    check(
        "a table created from the model has nothing to migrate",
        not ops,
        [op.description() for op in ops],
    )


async def test_repair_adds_missing_checks(db: Database) -> None:
    print("\n=== an existing table without its checks is repaired ===")
    await fresh(db)
    await strip_checks(db, "ccd_orgs")
    plan = await SchemaRepairer.plan(db, CcdOrg)
    expected = sorted(c.name for c in model_check_constraints(CcdOrg))
    check(
        "the plan names every missing check",
        sorted(plan.check_names) == expected and plan.has_drift,
        f"{plan.check_names}",
    )
    repair = await SchemaRepairer.repair(db, CcdOrg)
    check(
        "the repair adds them",
        sorted(repair.added_checks) == expected,
        f"{repair.added_checks}",
    )
    live = await live_checks(db, "ccd_orgs")
    check(
        "they exist, validated",
        sorted(live) == expected and all(live.values()),
        f"{live}",
    )
    again = await SchemaRepairer.plan(db, CcdOrg)
    check("a second plan finds nothing to do", not again.has_drift, f"{again}")
    message = await refused_by(
        db,
        "INSERT INTO ccd_orgs (slug, status, level) VALUES ($1, $2, $3)",
        "x",
        "banana",
        0,
    )
    check(
        "and the repaired table refuses 'banana' again",
        _enum_check_name("status") in message,
        message or "accepted",
    )


async def test_violating_rows_fail_loudly(db: Database) -> None:
    print("\n=== adding a check over violating rows fails, naming the count ===")
    await fresh(db)
    await strip_checks(db, "ccd_orgs")
    for slug, seats, status in (
        ("a", -1, "active"),
        ("b", -2, "active"),
        ("c", 1, "banana"),
    ):
        await db.execute(
            "INSERT INTO ccd_orgs (slug, seats, status, level) VALUES ($1, $2, $3, $4)",
            slug,
            seats,
            status,
            0,
        )
    message = ""
    try:
        await SchemaRepairer.repair(db, CcdOrg)
    except SchemaRepairRefused as exc:
        message = str(exc)
    check(
        "the repair refuses by name: the table, the constraint, 2 rows by key",
        "ccd_orgs.ccd_seats_nonneg" in message
        and "(2 row(s)), e.g. (1), (2)" in message,
        message or "the repair did not refuse",
    )
    check(
        "and the enum check over the 'banana' row the same way, row (3)",
        f"ccd_orgs.{_enum_check_name('status')}" in message
        and "(1 row(s)), e.g. (3)" in message,
        message,
    )
    live = await live_checks(db, "ccd_orgs")
    check(
        "the refused check is in place NOT VALID, holding new writes",
        live.get("ccd_seats_nonneg") is False,
        f"{live}",
    )
    message = await refused_by(
        db,
        "INSERT INTO ccd_orgs (slug, seats, status, level) VALUES ($1, $2, $3, $4)",
        "d",
        -3,
        "active",
        0,
    )
    check(
        "a new violating write is refused while the old rows wait",
        "ccd_seats_nonneg" in message,
        message or "accepted",
    )

    status_check = next(
        c
        for c in model_check_constraints(CcdOrg)
        if c.name == _enum_check_name("status")
    )
    await db.execute(f'ALTER TABLE ccd_orgs DROP CONSTRAINT "{status_check.name}"')
    message = await refused_by(db, AddCheckConstraint(check=status_check).up_sql())
    check(
        "a migration's AddCheckConstraint refuses over the row, 1 row",
        status_check.name in message and "1 existing row(s)" in message,
        message or "added",
    )

    # The operator fixes the rows; the next repair adds what is missing and
    # validates what it left NOT VALID.
    await db.execute("UPDATE ccd_orgs SET seats = 0 WHERE seats < 0")
    await db.execute("UPDATE ccd_orgs SET status = 'active' WHERE status = 'banana'")
    repair = await SchemaRepairer.repair(db, CcdOrg)
    live = await live_checks(db, "ccd_orgs")
    check(
        "once the rows are fixed the repair validates the NOT VALID check",
        "ccd_seats_nonneg" in repair.validated_constraints
        and status_check.name in repair.added_checks
        and live.get("ccd_seats_nonneg") is True
        and live.get(status_check.name) is True,
        f"{repair} {live}",
    )
    again = await SchemaRepairer.plan(db, CcdOrg)
    check("and a second plan finds nothing to do", not again.has_drift, f"{again}")

    await strip_checks(db, "ccd_later")
    await db.execute("INSERT INTO ccd_later (n) VALUES ($1)", -9)
    repair = await SchemaRepairer.repair(db, CcdLater)
    live = await live_checks(db, "ccd_later")
    check(
        "a check declared validate=False is added NOT VALID over the old row",
        repair.added_checks == ("ccd_later_nonneg",)
        and live == {"ccd_later_nonneg": False},
        f"{repair} {live}",
    )
    message = await refused_by(db, "INSERT INTO ccd_later (n) VALUES ($1)", -1)
    check(
        "and it still refuses a new violating write",
        "ccd_later_nonneg" in message,
        message or "accepted",
    )


async def test_stale_and_undeclared_checks(db: Database) -> None:
    print("\n=== stale derived checks and undeclared checks ===")
    await fresh(db)
    stale = "ccd_orgs_status_enum_00000000"
    await db.execute(
        f'ALTER TABLE ccd_orgs DROP CONSTRAINT "{_enum_check_name("status")}"'
    )
    await db.execute(
        f"ALTER TABLE ccd_orgs ADD CONSTRAINT {stale} CHECK (status IN ('active'))"
    )
    await db.execute(
        "ALTER TABLE ccd_orgs ADD CONSTRAINT legacy_rule CHECK (seats < 1000)"
    )
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"ccd_orgs"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(CcdOrg)], snapshot)
    drops = {op.name: op for op in ops if isinstance(op, DropConstraint)}
    adds = [op.check.name for op in ops if isinstance(op, AddCheckConstraint)]
    check(
        "the differ drops the stale derived check and the undeclared one",
        sorted(drops) == sorted([stale, "legacy_rule"]),
        [op.description() for op in ops],
    )
    check(
        "and adds the current derived check",
        adds == [_enum_check_name("status")],
        adds,
    )
    check(
        "a dropped user check can be put back by the migration's reverse",
        "CHECK ((seats < 1000))" in drops["legacy_rule"].down_sql(),
        drops["legacy_rule"].down_sql(),
    )

    repair = await SchemaRepairer.repair(db, CcdOrg)
    live = await live_checks(db, "ccd_orgs")
    check(
        "the repair drops the stale derived check and adds the current one",
        repair.dropped_checks == (stale,)
        and repair.added_checks == (_enum_check_name("status"),),
        f"{repair}",
    )
    check(
        "but leaves a user's undeclared check to the migration",
        "legacy_rule" in live and stale not in live,
        f"{sorted(live)}",
    )
    message = await refused_by(
        db,
        "INSERT INTO ccd_orgs (slug, status, level) VALUES ($1, $2, $3)",
        "susp",
        "suspended",
        0,
    )
    check(
        "a value the enum has and the stale check refused is accepted again",
        message == "",
        message,
    )


async def run() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await test_writes_are_held_to_the_checks(db)
        await test_introspection_round_trip(db)
        await test_repair_adds_missing_checks(db)
        await test_violating_rows_fail_loudly(db)
        await test_stale_and_undeclared_checks(db)
    finally:
        for model in MODELS:
            await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
