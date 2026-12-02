"""Schema repair converts a column whose declared type changed, or refuses by name.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_types

What was wrong
--------------
``SchemaRepairer`` — what ``ensure_rbac_tables``, ``ensure_org_tables``,
``MeterEngine.ensure_tables`` (and now ``hyper setup``) run over a table that
already exists — only ever ADDED things: a missing column, a missing index. A
column whose declared TYPE had changed kept the type it was created with,
forever. The case that shipped: ``SignedAPIKeyMixin.expires_at`` became a
TIMESTAMPTZ, and every API-key table created before that kept a TEXT expiry, so
minting a key (which binds a datetime) and the SQL expiry comparisons failed on
exactly the databases in service longest, until an operator ran an ALTER the
doctor printed. Nullability tightened on the model and DEFAULT changes were
never applied either. The table and the model silently disagreed while the app
booted.

What this proves
----------------
A key table created with a TEXT ``expires_at`` holding an empty string (the
old "no expiry"), an ISO instant with an offset, a zone-less time and NULL is
repaired to TIMESTAMPTZ: the empty string becomes NULL, the offset instant is
the same instant, the zone-less time is read as UTC (how the platform always
read it; the driver's sessions are UTC by construction), and the repaired table
plans no further drift. The same table holding a value that does not parse is
refused, naming the table, the column and the row count, and the column is
left TEXT with every value intact. On a second table: an INTEGER widened to
BIGINT and text holding integers converted to INTEGER keep their values, a
column tightened to NOT NULL is tightened when no row is NULL, a loosened one
is loosened and a changed DEFAULT is set — all in one repair; text holding a
non-integer, NULLs under a tightened column, and a boolean declared a timestamp
(a pair the platform has no conversion for) are each refused by name with
their counts, while the changes not refused are made.

Peak RSS: 67 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from hyperdjango.database import Database, set_db
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.signing import SignedAPIKeyMixin, SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
KEY_TABLE = "repair_types_keys"
WIDGETS = "repair_types_widgets"


class RepairTypesKey(SignedAPIKeyMixin, TimestampMixin, Model):
    """A key table: its expiry column is the mixin's TIMESTAMPTZ."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="repair-types-secret-0123456789abcdef", version=1)]
        key_display_prefix = "sk_rt_"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(default=0)
    name: str = Field(default="")


class RepairWidget(TimestampMixin, Model):
    """The model now; the test shapes the table as an older release had it."""

    class Meta:
        table = WIDGETS

    id: int = Field(primary_key=True, auto=True)
    hits: int = Field(default=0, db_type="BIGINT")
    rank: int = Field(default=0)
    label: str = Field(default="")
    note: str | None = Field(default=None)
    tier: str = Field(default="gold")
    since: datetime | None = Field(default=None)


async def _column_type(db: Database, table: str, column: str) -> str:
    value = await db.query_val(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 "
        "AND column_name = $2",
        table,
        column,
    )
    return "" if value is None else str(value)


async def _column_facts(db: Database, table: str, column: str) -> tuple[bool, str]:
    """(nullable, default expression) for one column."""
    row = await db.query_one(
        "SELECT is_nullable = 'YES' AS nullable, "
        "COALESCE(column_default, '') AS default_expr "
        "FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = $1 AND column_name = $2",
        table,
        column,
    )
    assert row is not None
    return bool(row["nullable"]), str(row["default_expr"])


async def _old_key_table(db: Database, expiries: list[str | None]) -> None:
    """The key table as a release with a TEXT expiry created it."""
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    await create_table_for_model(RepairTypesKey, db=db)
    await db.execute(
        f"ALTER TABLE {KEY_TABLE} ALTER COLUMN expires_at TYPE text "
        "USING expires_at::text"
    )
    for n, expiry in enumerate(expiries):
        await db.execute(
            f"INSERT INTO {KEY_TABLE} (key_hash, key_prefix, is_active, expires_at, "  # noqa: S608 — test-owned table
            "scopes, user_id, name, created_at, updated_at) "
            "VALUES ($1, '', TRUE, $2, '*', 0, $3, now(), now())",
            f"hash-{n}",
            expiry,
            f"key-{n}",
        )


async def test_text_expiry_becomes_an_instant(db: Database) -> None:
    await _old_key_table(
        db, ["", "2030-01-01T08:00:00+09:00", "2030-06-01 12:00:00", None]
    )
    plan = await SchemaRepairer.plan(db, RepairTypesKey)
    check(
        "the plan converts expires_at and refuses nothing",
        any("expires_at" in op.description() for op in plan.alter_columns)
        and not plan.refusals,
        repr(plan.describe()),
    )
    repair = await SchemaRepairer.repair(db, RepairTypesKey)
    check(
        "the repair reports the conversion",
        any("expires_at" in action for action in repair.altered_columns),
        repr(repair),
    )
    check(
        "expires_at is now timestamp with time zone",
        await _column_type(db, KEY_TABLE, "expires_at") == "timestamp with time zone",
    )
    rows = await db.query(
        f"SELECT name, expires_at FROM {KEY_TABLE} ORDER BY id"  # noqa: S608 — test-owned table
    )
    by_name = {str(r["name"]): r["expires_at"] for r in rows}
    check("the empty string (no expiry) is NULL", by_name["key-0"] is None, repr(rows))
    check(
        "the offset instant is the same instant",
        by_name["key-1"] == datetime(2029, 12, 31, 23, 0, tzinfo=UTC),
        repr(by_name["key-1"]),
    )
    check(
        "the zone-less time is read as UTC, not as the session's zone",
        by_name["key-2"] == datetime(2030, 6, 1, 12, 0, tzinfo=UTC),
        repr(by_name["key-2"]),
    )
    check("NULL stays NULL", by_name["key-3"] is None, repr(rows))
    again = await SchemaRepairer.plan(db, RepairTypesKey)
    check("the repaired table plans no drift", not again.has_drift, repr(again))


async def test_unparseable_expiry_is_refused(db: Database) -> None:
    await _old_key_table(db, ["2030-01-01T00:00:00+00:00", "next tuesday", ""])
    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, RepairTypesKey)
    except SchemaRepairRefused as exc:
        raised = exc
    check("the repair refuses", raised is not None)
    refusal = raised.refusals[0] if raised is not None else None
    check(
        "naming the table, the column and the one row that does not parse",
        refusal is not None
        and refusal.table == KEY_TABLE
        and refusal.subject == "expires_at"
        and refusal.rows == 1
        and f"{KEY_TABLE}.expires_at" in str(raised),
        repr(raised),
    )
    check(
        "the column is left TEXT",
        await _column_type(db, KEY_TABLE, "expires_at") == "text",
    )
    values = await db.query(
        f"SELECT expires_at FROM {KEY_TABLE} ORDER BY id"  # noqa: S608 — test-owned table
    )
    check(
        "with every value as it was",
        [r["expires_at"] for r in values]
        == ["2030-01-01T00:00:00+00:00", "next tuesday", ""],
        repr(values),
    )
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")


async def _old_widgets(db: Database) -> None:
    """The widget table as an older release created it."""
    await db.execute(f"DROP TABLE IF EXISTS {WIDGETS} CASCADE")
    await create_table_for_model(RepairWidget, db=db)
    for alteration in (
        "ALTER COLUMN hits TYPE integer",
        "ALTER COLUMN rank DROP DEFAULT",
        "ALTER COLUMN rank TYPE text USING rank::text",
        "ALTER COLUMN rank SET DEFAULT '0'",
        "ALTER COLUMN label DROP NOT NULL",
        "ALTER COLUMN note SET DEFAULT ''",
        "ALTER COLUMN note SET NOT NULL",
        "ALTER COLUMN tier SET DEFAULT 'silver'",
        "ALTER COLUMN since TYPE timestamp",
    ):
        await db.execute(f"ALTER TABLE {WIDGETS} {alteration}")


async def _widget(db: Database, hits: int, rank: str, label: str | None) -> None:
    await db.execute(
        f"INSERT INTO {WIDGETS} (hits, rank, label, note, since) "  # noqa: S608 — test-owned table
        "VALUES ($1, $2, $3, 'n', '2030-01-02 03:04:05')",
        hits,
        rank,
        label,
    )


async def test_widget_columns_converge(db: Database) -> None:
    await _old_widgets(db)
    await _widget(db, 2_000_000_000, "7", "a")
    await _widget(db, 5, "-12", "b")
    repair = await SchemaRepairer.repair(db, RepairWidget)
    check(
        "the repair refuses nothing and changes columns", bool(repair.altered_columns)
    )
    check(
        "hits is widened to bigint",
        await _column_type(db, WIDGETS, "hits") == "bigint",
    )
    check(
        "rank is converted to integer",
        await _column_type(db, WIDGETS, "rank") == "integer",
    )
    check(
        "since is converted to timestamp with time zone",
        await _column_type(db, WIDGETS, "since") == "timestamp with time zone",
    )
    rows = await db.query(
        f"SELECT hits, rank, label, since FROM {WIDGETS} ORDER BY id"  # noqa: S608 — test-owned table
    )
    check(
        "every value is kept",
        [(r["hits"], r["rank"], r["label"]) for r in rows]
        == [(2_000_000_000, 7, "a"), (5, -12, "b")]
        and rows[0]["since"] == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC),
        repr(rows),
    )
    label_nullable, _ = await _column_facts(db, WIDGETS, "label")
    note_nullable, _ = await _column_facts(db, WIDGETS, "note")
    _, tier_default = await _column_facts(db, WIDGETS, "tier")
    check("label, declared str, is tightened to NOT NULL", not label_nullable)
    check("note, declared str | None, is loosened", note_nullable)
    check("tier's DEFAULT is the model's", "gold" in tier_default, tier_default)
    again = await SchemaRepairer.plan(db, RepairWidget)
    check("the repaired table plans no drift", not again.has_drift, repr(again))


async def test_widget_refusals(db: Database) -> None:
    await _old_widgets(db)
    await db.execute(
        f"ALTER TABLE {WIDGETS} ALTER COLUMN since TYPE boolean USING NULL"
    )
    await _widget_row(db, "7", None)
    await _widget_row(db, "seven", None)
    await _widget_row(db, "8", "c")
    await db.execute(f"UPDATE {WIDGETS} SET since = TRUE")
    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, RepairWidget)
    except SchemaRepairRefused as exc:
        raised = exc
    found = {} if raised is None else {r.subject: r for r in raised.refusals}
    check(
        "text that is not an integer is refused with its count",
        "rank" in found and found["rank"].rows == 1,
        repr(raised),
    )
    check(
        "NULLs under a tightened column are refused with their count",
        "label" in found and found["label"].rows == 2,
        repr(raised),
    )
    check(
        "a boolean declared a timestamp has no conversion and is refused",
        "since" in found and "no conversion" in found["since"].reason,
        repr(raised),
    )
    check("exactly those three", set(found) == {"rank", "label", "since"}, repr(found))
    check(
        "rank is left text and since boolean",
        await _column_type(db, WIDGETS, "rank") == "text"
        and await _column_type(db, WIDGETS, "since") == "boolean",
    )
    label_nullable, _ = await _column_facts(db, WIDGETS, "label")
    check("label is left nullable", label_nullable)
    check(
        "while the changes not refused are made (hits widened)",
        await _column_type(db, WIDGETS, "hits") == "bigint",
    )
    await db.execute(f"DROP TABLE IF EXISTS {WIDGETS} CASCADE")


async def _widget_row(db: Database, rank: str, label: str | None) -> None:
    await db.execute(
        f"INSERT INTO {WIDGETS} (hits, rank, label, note) VALUES (1, $1, $2, 'n')",  # noqa: S608 — test-owned table
        rank,
        label,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── a TEXT expiry becomes the instant it named ──")
        await test_text_expiry_becomes_an_instant(db)
        print("\n── an expiry that does not parse is refused by name ──")
        await test_unparseable_expiry_is_refused(db)
        print("\n── widened, parsed, tightened, loosened, defaulted ──")
        await test_widget_columns_converge(db)
        print("\n── what does not convert is refused, the rest is done ──")
        await test_widget_refusals(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await db.execute(f"DROP TABLE IF EXISTS {WIDGETS} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
