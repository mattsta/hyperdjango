#!/usr/bin/env python3
"""A column with a negative default is not drift.

PostgreSQL does not store every numeric default the way it was written. A
positive one comes back as written (``DEFAULT 5`` → ``5``); a NEGATIVE one comes
back as a quoted literal wearing a cast (``DEFAULT -1`` → ``'-1'::integer``,
``DEFAULT -2.5`` → ``'-2.5'::numeric``). The model side writes ``-1`` either way,
so the drift comparison read a quoted string against a bare number and called
them different — on every column with a negative default, on every run.

What that produced was an ``ALTER COLUMN ... SET DEFAULT -1`` on a column whose
default was already ``-1``: a migration that is generated, applied, and then
generated again the next time, because applying it changes nothing that the
comparison was looking at. Three columns of the shipped services carried one
(``hn_trust_tiers.max_karma``, ``ht_sla_instances.first_response_met`` and
``.resolution_met``, each a ``-1`` sentinel), so ``makemigrations`` never came
back clean on a schema that was exactly right.

The normalization drops the quotes around a value that is a bare numeric
literal. It runs on both sides of every comparison, so it can only make a
matching pair match; a genuinely different number still differs, and a string
default that happens to look like a number is compared as the same text on both
sides either way. The tests below assert both halves: the pair that used to
differ now matches, and the pairs that must still differ still do.

Reverting the normalization fails this file at "a fresh table with negative
defaults has nothing to migrate", naming the SET DEFAULT operations.
"""

# hyper-test: db_isolated

import asyncio
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    _normalize_default,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Model,
    create_table_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class NdSentinel(TimestampMixin, Model):
    """Negative sentinels of every numeric column type, as services use them."""

    class Meta:
        table = "nd_sentinel"

    id: int = Field(primary_key=True, auto=True)
    pending: int = Field(default=-1)
    offset_big: int = Field(db_type="BIGINT", default=-9999999999)
    ratio: float = Field(default=-0.5)
    # Declared database-side because a Python ``Decimal`` default is dropped by
    # the DDL generator's literal conversion; this column is here for the
    # NUMERIC storage shape, and the database-side spelling reaches it.
    amount: Decimal = Field(
        max_digits=12, decimal_places=2, db_default=DatabaseDefault("-2.50")
    )
    # The positive counterparts, which never drifted — a fix that only ever
    # widened equality would still have to leave these alone.
    ready: int = Field(default=1)
    label: str = Field(default="-1")


def test_normalization() -> None:
    print("\n=== Default normalization ===")
    for stored, written, why in (
        ("'-1'::integer", "-1", "a negative integer default"),
        ("'-2.5'::numeric", "-2.5", "a negative numeric default"),
        ("'-0.5'::double precision", "-0.5", "a negative float default"),
        ("5", "5", "a positive integer default"),
        ("'-1'::text", "'-1'", "a text default that looks like a number"),
        ("'x'::text", "'x'", "a text default"),
        ("true", "TRUE", "a boolean default"),
    ):
        check(
            f"{why} compares equal to itself",
            _normalize_default(stored) == _normalize_default(written),
            f"{stored!r} → {_normalize_default(stored)!r} vs "
            f"{written!r} → {_normalize_default(written)!r}",
        )

    for left, right, why in (
        ("'-1'::integer", "1", "a negative and a positive of the same digits"),
        ("'-1'::integer", "-2", "two different negative numbers"),
        ("'-1'::integer", "'-1x'::text", "a number and a string containing it"),
        ("'1e3'::text", "'1000'::text", "two spellings that are not the same text"),
    ):
        check(
            f"{why} still differ",
            _normalize_default(left) != _normalize_default(right),
            f"both normalized to {_normalize_default(left)!r}",
        )


async def test_no_drift_on_a_fresh_table(db: Database) -> None:
    print("\n=== A freshly created table with negative defaults ===")
    await db.execute("DROP TABLE IF EXISTS nd_sentinel CASCADE")
    await create_table_for_model(NdSentinel, db=db)

    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"nd_sentinel"})
    )
    schema = ModelExtractor.extract(NdSentinel)
    ops = [
        op for op in SchemaDiffer.diff([schema], snapshot) if op.table == "nd_sentinel"
    ]
    check(
        "a fresh table with negative defaults has nothing to migrate",
        not ops,
        f"{len(ops)} operation(s): " + "; ".join(op.description() for op in ops),
    )

    # And the columns really do hold the sentinel — the comparison agreeing is
    # only worth something if the value it agreed about is the right one.
    await db.execute("INSERT INTO nd_sentinel (id) VALUES (DEFAULT)")
    row = await db.query_one(
        "SELECT pending, offset_big, ratio, amount, ready, label FROM nd_sentinel"
    )
    check("the integer sentinel is -1", row["pending"] == -1, f"got {row['pending']!r}")
    check(
        "the bigint sentinel is -9999999999",
        row["offset_big"] == -9999999999,
        f"got {row['offset_big']!r}",
    )
    check("the float sentinel is -0.5", row["ratio"] == -0.5, f"got {row['ratio']!r}")
    check(
        "the numeric sentinel is -2.50",
        row["amount"] == Decimal("-2.50"),
        f"got {row['amount']!r}",
    )
    check("the positive default is 1", row["ready"] == 1, f"got {row['ready']!r}")
    check("the text default is '-1'", row["label"] == "-1", f"got {row['label']!r}")

    await db.execute("DROP TABLE IF EXISTS nd_sentinel CASCADE")


async def run() -> int:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        test_normalization()
        await test_no_drift_on_a_fresh_table(db)
    finally:
        await db.disconnect()
    return finish()


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
