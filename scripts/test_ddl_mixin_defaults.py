"""A column an abstract mixin declares keeps its default in the concrete table.

``generate_ddl_for_model`` is the platform's one schema authority. It resolved a
column's TYPE down the MRO — so a mixin could contribute a column — but read the
column's DECLARATION from ``model_cls.__dict__`` alone, so everything else the
declaration carried was dropped on the way to the table: the DEFAULT, the
``db_type`` override, the Python literal that makes a NOT NULL column writable.

The result was a column that is NOT NULL (the annotation says so) with no
DEFAULT (the declaration was not read), which is a column no INSERT can omit.
Every mixin in that position shipped one: ``SoftDeleteMixin.is_deleted``, the
signed API key mixin's ``key_prefix``/``scopes``/``name``/``is_active``,
``VersionedMixin.version``/``is_current``. Any writer that did not name them —
a batched multi-row INSERT, a fixture, a hand-written backfill — failed, and a
mixin could not express "let the database fill this in" at all.

The declaration is now resolved down the MRO exactly as the annotation already
was, nearest class last so a concrete model's redeclaration still wins.

These checks build a table from a mixin the ordinary way and then INSERT naming
only the one column the writer cares about, which is the thing that was
impossible. They assert on what the stored row HOLDS, because a default that is
present but wrong raises nothing.

Run: uv run hyper-test ddl_mixin_defaults
"""

# hyper-test: db_isolated

import asyncio
from datetime import datetime

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import SoftDeleteMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class StampedRows(Model):
    """An abstract mixin that declares columns a raw writer never names."""

    class Meta:
        abstract = True

    stamped_at: datetime = Field(default="now()")
    flag: bool = Field(default=False)
    label: str = Field(default="unset")
    counter: int = Field(default=0, db_type="BIGINT")


class MixinDefaultRow(StampedRows):
    class Meta:
        table = "ddl_mixin_default_rows"

    id: int = Field(primary_key=True, auto=True)
    payload: str = Field()


class MixinOverrideRow(StampedRows):
    """The same mixin, with one column redeclared by the concrete model."""

    class Meta:
        table = "ddl_mixin_override_rows"

    id: int = Field(primary_key=True, auto=True)
    payload: str = Field()
    label: str = Field(default="concrete")


class SoftRow(SoftDeleteMixin):
    """A shipped mixin, not a test-only one: its column had the same hole."""

    class Meta:
        table = "ddl_mixin_soft_rows"

    id: int = Field(primary_key=True, auto=True)
    payload: str = Field()


async def insert_naming_only(db: Database, table: str, returning: str):
    """INSERT one row naming only ``payload``, returning ``returning``.

    A refusal is recorded as the answer rather than raised, so the remaining
    checks still run and the report names every column that lost its default
    instead of stopping at the first.
    """
    try:
        return await db.query_one(
            f"INSERT INTO {table} (payload) VALUES ($1) RETURNING {returning}",  # noqa: S608
            "batched",
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the finding
        print(f"        (refused: {exc})")
        return None


async def test_mixin_columns_are_writable_without_naming_them(db: Database) -> None:
    """The INSERT that could not be written before: only the writer's column."""
    row = await insert_naming_only(
        db, "ddl_mixin_default_rows", "id, stamped_at, flag, label, counter"
    )
    check(
        "a row can be inserted naming only the column the writer cares about",
        row is not None,
        "the mixin's columns are NOT NULL with no DEFAULT, so the INSERT is refused",
    )
    if row is None:
        check("the mixin's now() default stamped the row", False, "no row")
        check("the mixin's boolean default reached the column", False, "no row")
        check("the mixin's string default reached the column", False, "no row")
        check("the mixin's integer default reached the column", False, "no row")
        return

    check(
        "the mixin's now() default stamped the row",
        isinstance(row["stamped_at"], datetime),
        f"stamped_at={row['stamped_at']!r}",
    )
    check("the mixin's boolean default reached the column", row["flag"] is False)
    check(
        "the mixin's string default reached the column",
        row["label"] == "unset",
        f"label={row['label']!r}",
    )
    check("the mixin's integer default reached the column", row["counter"] == 0)


async def test_mixin_db_type_reaches_the_column(db: Database) -> None:
    """``db_type`` is read from the same declaration, so it travelled too."""
    row = await db.query_one(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'ddl_mixin_default_rows' AND column_name = 'counter'"
    )
    check(
        "the mixin's db_type override reached the column",
        row is not None and row["data_type"] == "bigint",
        f"data_type={None if row is None else row['data_type']!r}",
    )


async def test_a_concrete_redeclaration_still_wins(db: Database) -> None:
    """Nearest class last: the model's own declaration beats the mixin's."""
    row = await insert_naming_only(db, "ddl_mixin_override_rows", "label")
    check(
        "a concrete model's redeclared default overrides the mixin's",
        row is not None and row["label"] == "concrete",
        f"label={None if row is None else row['label']!r}",
    )


async def test_soft_delete_rows_can_be_inserted(db: Database) -> None:
    """The shipped mixin, on the path that actually broke."""
    row = await insert_naming_only(db, "ddl_mixin_soft_rows", "is_deleted, deleted_at")
    check(
        "a SoftDeleteMixin row can be inserted without naming is_deleted",
        row is not None,
        "is_deleted is NOT NULL with no DEFAULT, so every such INSERT is refused",
    )
    check(
        "and it is born not deleted",
        row is not None and row["is_deleted"] is False,
        "no row",
    )
    check(
        "with no deletion time",
        row is not None and row["deleted_at"] is None,
        "no row",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        for model_cls in (MixinDefaultRow, MixinOverrideRow, SoftRow):
            await create_table_for_model(model_cls, db=db, drop=True)

        print("\n── a mixin's declaration reaches the table ──")
        await test_mixin_columns_are_writable_without_naming_them(db)
        await test_mixin_db_type_reaches_the_column(db)

        print("\n── without taking the concrete model's own away ──")
        await test_a_concrete_redeclaration_still_wins(db)

        print("\n── and the shipped mixins get the same ──")
        await test_soft_delete_rows_can_be_inserted(db)

        for model_cls in (MixinDefaultRow, MixinOverrideRow, SoftRow):
            await db.execute(
                f"DROP TABLE IF EXISTS {model_cls._meta.table} CASCADE"  # noqa: S608
            )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
