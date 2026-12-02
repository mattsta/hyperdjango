"""Models declare CHECK constraints, and enum columns get one derived for them.

What was wrong: the model layer had no way to state an invariant the database
must hold. ``generate_ddl_for_model`` emitted no CHECK at all, so every rule —
an enum-valued text column, a non-negative count, two timestamps that must not
both be set — lived only in Python, and any writer that was not the ORM (a
psql session, a bulk COPY, another service, a bug in a raw UPDATE) could store
a row the ORM then could not read: one membership row with status
``'banana'`` made a whole organization's member list raise ``ValueError``.
The one service that wanted CHECKs (hypernews) added them by hand-written
``ALTER TABLE`` in a startup hook, which ``hyper setup`` and the migration
differ never saw.

The fix: ``Meta.constraints = [Check(name, Q(...))]``. The condition is a ``Q``
over the model's own columns, compiled through the ORM's lookup machinery with
every value written by ``render_sql_literal`` — the one place a Python value
becomes DDL text, which spells each accepted type exactly and refuses the rest
by name. Every enum-annotated column gets a derived
``CHECK (col = ANY (ARRAY[...]))`` named ``<table>_<col>_enum_<digest>``, the
digest covering the accepted values so a change of members is a change of name.

What this proves, without a database: the CREATE TABLE text carries each
declared and derived clause exactly; the literal renderer's spelling of every
accepted type and its refusal of every other; negative numbers cannot form a
comment; names are bare identifiers within 63 bytes, derived names stay within
63 bytes deterministically and ignore member order; a condition naming a
missing column, a relation span, a subquery, an aggregate or a Flag enum is
refused or skipped as stated; shared-table models cannot declare checks;
abstract mixins pass theirs on; and the migration differ and extractor carry
the same checks the CREATE TABLE does — add, drop, and the guarded ADD block.
The database side is ``scripts/test_model_check_constraints_db.py``.

Run: uv run hyper-test model_check_constraints
"""

# hyper-test: unit

import datetime
import decimal
import enum
import uuid
from zoneinfo import ZoneInfo

from hyperdjango.constraints import (
    Check,
    CompiledCheck,
    ConstraintDefinitionError,
    add_check_sql,
    enum_check,
    is_derived_check_name,
    render_sql_literal,
)
from hyperdjango.expressions import Count
from hyperdjango.migrations import (
    AddCheckConstraint,
    DbConstraint,
    DbTable,
    DropConstraint,
    ModelExtractor,
    SchemaDiffer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    F,
    Field,
    Model,
    Q,
    generate_ddl_for_model,
    model_check_constraints,
)
from hyperdjango.sqlident import IdentifierError
from hyperdjango.testkit import check, finish, run_main


class Status(enum.Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    QUOTED = "o'brien"


class StatusReordered(enum.Enum):
    QUOTED = "o'brien"
    SUSPENDED = "suspended"
    ACTIVE = "active"


class StatusGrown(enum.Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    QUOTED = "o'brien"
    ARCHIVED = "archived"


class Level(enum.IntEnum):
    LOW = 0
    HIGH = 20


class Perm(enum.Flag):
    READ = 1
    WRITE = 2


class CcInvite(TimestampMixin, Model):
    class Meta:
        table = "cc_invites"
        constraints = [
            Check("cc_seats_nonneg", Q(seats__gte=0)),
            Check(
                "cc_one_outcome",
                ~(Q(accepted_at__isnull=False) & Q(revoked_at__isnull=False)),
            ),
            Check("cc_slug_grammar", Q(slug__regex=r"^[a-z0-9]+(-[a-z0-9]+)*$")),
            Check("cc_seats_within", Q(seats__lte=F("max_seats") - -1)),
        ]

    id: int = Field(primary_key=True, auto=True)
    seats: int = Field(default=0)
    max_seats: int = Field(default=10)
    slug: str = Field(default="x")
    status: Status = Field(default=Status.ACTIVE)
    maybe: Status | None = Field(default=None)
    level: Level = Field(default=Level.LOW)
    level_int: Level = Field(default=Level.LOW, db_type="INTEGER")
    pg_typed: Status = Field(default=Status.ACTIVE, db_type="cc_status_type")
    perms: Perm = Field(default=Perm.READ, db_type="INTEGER")
    accepted_at: datetime.datetime | None = Field(default=None)
    revoked_at: datetime.datetime | None = Field(default=None)


class CcBoundedMixin(Model):
    class Meta:
        abstract = True
        constraints = [Check("cc_quota_nonneg", Q(quota__gte=0))]

    quota: int = Field(default=0)


class CcBounded(CcBoundedMixin, TimestampMixin):
    class Meta:
        table = "cc_bounded"

    id: int = Field(primary_key=True, auto=True)


def _raises(fn, exc_type: type[BaseException]) -> str:
    """Call ``fn``; return the message of the ``exc_type`` it raised, or ''."""
    try:
        fn()
    except exc_type as exc:
        return str(exc) or type(exc).__name__
    return ""


def _checks_by_name(model_cls) -> dict[str, CompiledCheck]:
    return {c.name: c for c in model_check_constraints(model_cls)}


def test_declared_clauses_in_create_table() -> None:
    print("\n=== declared CHECKs in the CREATE TABLE ===")
    create = generate_ddl_for_model(CcInvite)[0]
    for clause in (
        'CONSTRAINT "cc_seats_nonneg" CHECK ("seats" >= 0)',
        'CONSTRAINT "cc_one_outcome" CHECK (NOT (("accepted_at" IS NOT NULL) '
        'AND ("revoked_at" IS NOT NULL)))',
        'CONSTRAINT "cc_slug_grammar" CHECK ("slug" ~ \'^[a-z0-9]+(-[a-z0-9]+)*$\')',
        'CONSTRAINT "cc_seats_within" CHECK ("seats" <= ("max_seats" - (-1)))',
    ):
        check(f"CREATE TABLE carries {clause[:40]}...", clause in create, create)
    bounded = generate_ddl_for_model(CcBounded)[0]
    check(
        "an abstract mixin's Meta.constraints reach the concrete table",
        'CONSTRAINT "cc_quota_nonneg" CHECK ("quota" >= 0)' in bounded,
        bounded,
    )


def test_enum_derived_checks() -> None:
    print("\n=== enum-derived CHECKs ===")
    checks = _checks_by_name(CcInvite)
    derived = {c.name.rsplit("_enum_", 1)[0]: c for c in checks.values() if c.derived}
    check(
        "a str enum on TEXT accepts exactly its values, sorted, quote doubled",
        derived["cc_invites_status"].condition_sql
        == "\"status\" = ANY(ARRAY['active', 'o''brien', 'suspended'])",
        derived["cc_invites_status"].condition_sql,
    )
    check(
        "a nullable enum column gets the same check (NULL passes a CHECK)",
        derived["cc_invites_maybe"].condition_sql
        == "\"maybe\" = ANY(ARRAY['active', 'o''brien', 'suspended'])",
        derived["cc_invites_maybe"].condition_sql,
    )
    check(
        "an int enum's own column is an integer column and its check holds integers",
        derived["cc_invites_level"].condition_sql == '"level" = ANY(ARRAY[0, 20])',
        derived["cc_invites_level"].condition_sql,
    )
    check(
        "an int enum on an INTEGER column accepts integers",
        derived["cc_invites_level_int"].condition_sql
        == '"level_int" = ANY(ARRAY[0, 20])',
        derived["cc_invites_level_int"].condition_sql,
    )
    check(
        "a column of a PostgreSQL enum type and a Flag get no derived check",
        "cc_invites_pg_typed" not in derived and "cc_invites_perms" not in derived,
        sorted(derived),
    )
    for name in (c.name for c in checks.values() if c.derived):
        check(
            f"derived name {name} has the derived shape",
            is_derived_check_name(name),
        )
    check(
        "a declared name is never mistaken for a derived one",
        not is_derived_check_name("cc_seats_nonneg"),
    )


def test_enum_names_follow_the_values() -> None:
    print("\n=== derived names: deterministic, order-free, member-sensitive ===")
    base = enum_check("t", "status", Status, "TEXT")
    again = enum_check("t", "status", Status, "TEXT")
    reordered = enum_check("t", "status", StatusReordered, "TEXT")
    grown = enum_check("t", "status", StatusGrown, "TEXT")
    check("the same enum derives the same name twice", base.name == again.name)
    check(
        "declaring the members in another order does not change the check",
        base.name == reordered.name and base.condition_sql == reordered.condition_sql,
        f"{base.name} vs {reordered.name}",
    )
    check(
        "adding a member changes the name, so a diff sees the change",
        base.name != grown.name and "'archived'" in grown.condition_sql,
        f"{base.name} vs {grown.name}",
    )
    long_table = "t" * 60
    long_one = enum_check(long_table, "status_column_x", Status, "TEXT")
    long_two = enum_check(long_table, "status_column_y", Status, "TEXT")
    check(
        "a derived name over a long table stays within 63 bytes",
        len(long_one.name.encode()) <= 63 and len(long_two.name.encode()) <= 63,
        f"{len(long_one.name)} / {len(long_two.name)}",
    )
    check(
        "two columns truncated to the same stem still get distinct names",
        long_one.name != long_two.name,
        f"{long_one.name} / {long_two.name}",
    )
    check(
        "the truncated name keeps its derived shape",
        is_derived_check_name(long_one.name),
        long_one.name,
    )
    refused = _raises(
        lambda: enum_check("t", "status", Status, "INTEGER"), ConstraintDefinitionError
    )
    check(
        "a str enum on an INTEGER column is refused by name",
        "'active'" in refused and "INTEGER" in refused,
        refused,
    )
    refused = _raises(
        lambda: enum_check("t", "level", Level, "TEXT"), ConstraintDefinitionError
    )
    check(
        "an int enum on a TEXT column is refused by name (its text reads back as no member)",
        "0" in refused and "TEXT" in refused and "not text" in refused,
        refused,
    )
    check(
        "a column type that is neither text nor integer derives nothing",
        enum_check("t", "status", Status, "UUID") is None,
    )


def test_literal_rendering() -> None:
    print("\n=== render_sql_literal: exact spellings ===")
    zone = ZoneInfo("America/New_York")
    cases: list[tuple[str, object, str]] = [
        ("None", None, "NULL"),
        ("True", True, "TRUE"),
        ("False", False, "FALSE"),
        ("positive int", 42, "42"),
        ("negative int", -5, "(-5)"),
        ("big int", 2**80, str(2**80)),
        ("float", 0.1, "0.1"),
        ("negative float", -2.5, "(-2.5)"),
        ("negative zero", -0.0, "(-0.0)"),
        ("Decimal", decimal.Decimal("1.50"), "1.50"),
        ("negative Decimal", decimal.Decimal(-3), "(-3)"),
        ("plain string", "ab", "'ab'"),
        ("quote", "o'b", "'o''b'"),
        ("backslash", "a\\d", "E'a\\\\d'"),
        ("backslash and quote", "\\'", "E'\\\\'''"),
        ("str enum member", Status.ACTIVE, "'active'"),
        ("int enum member", Level.HIGH, "20"),
        (
            "aware datetime",
            datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
            "'2026-01-02T03:04:05+00:00'::timestamptz",
        ),
        (
            "zoned datetime keeps its instant",
            datetime.datetime(2026, 7, 1, 12, 0, tzinfo=zone),
            "'2026-07-01T12:00:00-04:00'::timestamptz",
        ),
        ("date", datetime.date(2026, 2, 3), "'2026-02-03'::date"),
        (
            "duration: whole seconds, never days (a DST day is not 24 h)",
            datetime.timedelta(days=1, seconds=1, microseconds=5),
            "(interval '86401 seconds 5 microseconds')",
        ),
        (
            "negative duration",
            datetime.timedelta(seconds=-90),
            "(interval '-90 seconds 0 microseconds')",
        ),
        (
            "UUID",
            uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "'12345678-1234-5678-1234-567812345678'::uuid",
        ),
        ("list", [1, -2, 3], "ARRAY[1, (-2), 3]"),
        ("tuple of strings", ("a", "b"), "ARRAY['a', 'b']"),
        ("list with a NULL", ["a", None], "ARRAY['a', NULL]"),
    ]
    for label, value, expected in cases:
        got = render_sql_literal(value)
        check(f"{label} renders as {expected}", got == expected, got)

    print("\n=== render_sql_literal: refusals ===")
    refusals: list[tuple[str, object, str]] = [
        ("NaN float", float("nan"), "non-finite"),
        ("infinite float", float("inf"), "non-finite"),
        ("NaN Decimal", decimal.Decimal("NaN"), "non-finite"),
        ("infinite Decimal", decimal.Decimal("-Infinity"), "non-finite"),
        ("NUL in a string", "a\x00b", "NUL"),
        ("naive datetime", datetime.datetime(2026, 1, 1), "naive"),
        ("empty list", [], "empty"),
        ("all-NULL list", [None, None], "all-NULL"),
        ("bytes", b"x", "bytes"),
        ("dict", {"a": 1}, "dict"),
        ("set", {1, 2}, "set"),
        ("time", datetime.time(1, 2), "time"),
        ("arbitrary object", object(), "object"),
    ]
    for label, value, word in refusals:
        message = _raises(
            lambda value=value: render_sql_literal(value), ConstraintDefinitionError
        )
        check(f"{label} is refused by name", word in message, message or "not refused")


def test_names() -> None:
    print("\n=== constraint names ===")
    for bad in ("", "has space", 'quo"te', "9lead", "semi;colon", "x" * 64):
        message = _raises(lambda bad=bad: Check(bad, Q(a=1)), IdentifierError)
        check(f"name {bad[:20]!r} is refused", bool(message), "accepted")
    check(
        "a 63-byte name is accepted",
        Check("x" * 63, Q(a=1)).name == "x" * 63,
    )
    message = _raises(lambda: Check("ok", "seats >= 0"), ConstraintDefinitionError)
    check("a raw SQL string condition is refused", "must be a Q" in message, message)
    message = _raises(lambda: Check("ok", Q()), ConstraintDefinitionError)
    check("an empty Q is refused", "empty" in message, message)


def _declare(table: str, condition: Q) -> str:
    """Define a model whose one check has ``condition``; return the refusal."""

    def build() -> None:
        type(
            f"Cc_{table}",
            (TimestampMixin, Model),
            {
                "__module__": __name__,
                "__annotations__": {"id": int, "seats": int, "owner_id": int},
                "Meta": type(
                    "Meta",
                    (),
                    {"table": table, "constraints": [Check(f"{table}_c", condition)]},
                ),
                "id": Field(primary_key=True, auto=True),
                "seats": Field(default=0),
                "owner_id": Field(default=0),
            },
        )

    return _raises(build, ConstraintDefinitionError)


def test_conditions_refused_at_class_creation() -> None:
    print("\n=== conditions a CHECK cannot hold are refused at import ===")
    # Q() itself refuses an XOR connector; a tree whose connector was replaced
    # after construction must still be refused by the CHECK compiler.
    xor = Q(Q(seats=1), Q(seats=2))
    xor.connector = "XOR"
    cases: list[tuple[str, Q, str]] = [
        ("an unknown column", Q(sets__gte=0), "'sets' is not a column"),
        ("a relation span", Q(owner__name="x"), "spans a relation"),
        ("an F() to an unknown column", Q(seats__lte=F("max")), "F('max')"),
        ("an aggregate", Q(seats__lte=Count("id")), "Count"),
        ("an XOR connector", xor, "XOR"),
        ("a value with no literal", Q(seats__in=[b"x"]), "bytes"),
        ("a naive datetime value", Q(seats=datetime.datetime(2026, 1, 1)), "naive"),
    ]
    for index, (label, condition, word) in enumerate(cases):
        message = _declare(f"cc_refuse_{index}", condition)
        check(f"{label} is refused", word in message, message or "accepted")
    message = _declare("cc_refuse_ok", Q(seats__in=[1, 2]) | Q(owner_id=None))
    check("a well-formed condition is accepted", message == "", message)


def test_meta_shape_refusals() -> None:
    print("\n=== Meta.constraints shape ===")

    def not_a_check() -> None:
        class CcNotACheck(TimestampMixin, Model):
            class Meta:
                table = "cc_not_a_check"
                constraints = ["seats >= 0"]

            id: int = Field(primary_key=True, auto=True)

    message = _raises(not_a_check, TypeError)
    check(
        "a Meta.constraints entry that is not a Check is refused",
        "Check(" in message,
        message,
    )

    def duplicate() -> None:
        class CcDuplicate(TimestampMixin, Model):
            class Meta:
                table = "cc_duplicate"
                constraints = [
                    Check("cc_dup", Q(seats__gte=0)),
                    Check("cc_dup", Q(seats__lte=9)),
                ]

            id: int = Field(primary_key=True, auto=True)
            seats: int = Field(default=0)

    message = _raises(duplicate, ConstraintDefinitionError)
    check("two checks with one name are refused", "twice" in message, message)

    def on_proxy() -> None:
        class CcProxy(CcBounded):
            class Meta:
                proxy = True
                constraints = [Check("cc_proxy", Q(quota__lte=5))]

    message = _raises(on_proxy, TypeError)
    check(
        "a proxy cannot declare constraints on its parent's table",
        "cannot declare Meta.constraints" in message,
        message,
    )


def test_migration_side() -> None:
    print("\n=== the migration extractor and differ carry the same checks ===")
    schema = ModelExtractor.extract(CcInvite)
    check(
        "the extractor's checks are the CREATE TABLE's checks",
        [c.name for c in schema.checks]
        == [c.name for c in model_check_constraints(CcInvite)],
    )
    create_op = SchemaDiffer._create_table_op(schema)
    create_sql = create_op.up_sql()
    check(
        "a CreateTable op for a new table carries every check inline",
        all(c.clause() in create_sql for c in schema.checks),
        create_sql,
    )

    live = DbTable(name="cc_invites")
    ops = SchemaDiffer._diff_constraints(schema, live)
    added = [op.check.name for op in ops if isinstance(op, AddCheckConstraint)]
    check(
        "a table with none of the checks gets one AddCheckConstraint per check",
        sorted(added) == sorted(c.name for c in schema.checks),
        added,
    )

    present = DbTable(
        name="cc_invites",
        constraints=[
            DbConstraint(name=c.name, type="c", columns=[], definition="CHECK (x)")
            for c in schema.checks
        ]
        + [
            DbConstraint(
                name="legacy_rule",
                type="c",
                columns=["seats"],
                definition="CHECK ((seats < 100))",
            )
        ],
    )
    ops = SchemaDiffer._diff_constraints(schema, present)
    check(
        "a CHECK the model does not declare is dropped, reversibly",
        len(ops) == 1
        and isinstance(ops[0], DropConstraint)
        and ops[0].name == "legacy_rule"
        and "CHECK ((seats < 100))" in ops[0].down_sql(),
        [op.description() for op in ops],
    )

    stale_name = "cc_invites_status_enum_00000000"
    aged = DbTable(
        name="cc_invites",
        constraints=[
            DbConstraint(name=stale_name, type="c", columns=["status"]),
            DbConstraint(name="legacy_rule", type="c", columns=["seats"]),
        ],
    )
    additive = SchemaDiffer.additive_ops(schema, aged)
    check(
        "the additive repair drops only a stale DERIVED check, never a user one",
        [op.name for op in additive.stale_checks] == [stale_name],
        [op.name for op in additive.stale_checks],
    )
    check(
        "and adds every check the table lacks",
        sorted(op.check.name for op in additive.checks)
        == sorted(c.name for c in schema.checks),
    )


def test_add_check_sql() -> None:
    print("\n=== adding a check to an existing table ===")
    compiled = _checks_by_name(CcInvite)["cc_seats_nonneg"]
    sql = add_check_sql(compiled)
    check(
        "a validated check counts the violating rows first",
        'SELECT count(*) FROM "cc_invites" WHERE ("seats" >= 0) IS FALSE' in sql,
        sql,
    )
    check(
        "and raises naming the constraint, the table and the count",
        "RAISE EXCEPTION 'check constraint % cannot be added to table %: "
        "% existing row(s) violate it', 'cc_seats_nonneg', 'cc_invites', "
        "hyper_violating" in sql,
        sql,
    )
    check(
        "a column named like the block's variable stays a column",
        "#variable_conflict use_column" in sql,
    )
    check("it is never NOT VALID when validated", "NOT VALID" not in sql)
    unvalidated = CompiledCheck(
        table="cc_invites",
        name="cc_later",
        condition_sql='"seats" >= 0',
        validate=False,
    )
    check(
        "validate=False is the one way to add it NOT VALID",
        add_check_sql(unvalidated)
        == 'ALTER TABLE "cc_invites" ADD CONSTRAINT "cc_later" '
        'CHECK ("seats" >= 0) NOT VALID;',
        add_check_sql(unvalidated),
    )


def main() -> bool:
    test_declared_clauses_in_create_table()
    test_enum_derived_checks()
    test_enum_names_follow_the_values()
    test_literal_rendering()
    test_names()
    test_conditions_refused_at_class_creation()
    test_meta_shape_refusals()
    test_migration_side()
    test_add_check_sql()
    return finish()


if __name__ == "__main__":
    run_main(main)
