"""``Model.objects.analyze()`` refreshes the planner statistics of the model's table.

What was missing. A seed or loader that bulk-writes rows and then queries them
through an index wants the planner to see the rows: semantic_search's seed ran
``db.execute("ANALYZE vs_articles")`` with its table name typed out, and the
platform's own benchmark seeder did the same four times. The ORM had no verb
for it, so the table name — which the model owns — was written again by hand.

What this proves: on a table that was never analyzed (``pg_class.reltuples``
is -1), ``Model.objects.analyze()`` leaves ``reltuples`` equal to the rows the
table holds; the catalogue is read through ``to_regclass``, so it answers
about this file's own schema.

Peak RSS: about 64 MB — forty rows.

Run: uv run hyper-test queryset_analyze
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
ROWS = 40


class Measured(TimestampMixin, Model):
    """A table whose statistics the test refreshes."""

    class Meta:
        table = "queryset_analyze_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field()


async def _reltuples(db: Database) -> float:
    return float(
        await db.query_val(
            "SELECT reltuples FROM pg_class WHERE oid = to_regclass($1)",
            Measured._meta.table,
        )
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(Measured, db=db, drop=True)
        await Measured.objects.bulk_create(
            [Measured(label=f"row {i}") for i in range(ROWS)]
        )
        check(
            "a freshly loaded table has never been analyzed",
            await _reltuples(db) == -1.0,
            str(await _reltuples(db)),
        )
        await Measured.objects.analyze()
        check(
            "after analyze() the planner knows the rows it holds",
            await _reltuples(db) == float(ROWS),
            str(await _reltuples(db)),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {Measured._meta.table}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
