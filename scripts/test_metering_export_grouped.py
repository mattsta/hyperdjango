# hyper-test: db_isolated
"""``export_period`` reads every dimension of a meter in one grouped query.

What was wrong: ``MeterEngine.export_period`` listed the meter's dimensions and
then called ``query()`` once per dimension — one aggregate round trip per
dimension, and on a cold cache one dimension lookup each as well. A meter with
a dozen dimensions cost a dozen-plus sequential reads for one export, and the
unit on each result came from a spec cache only ``define_meter`` in the same
process fills, so an export from any other process reported every unit as "".

What the test proves, through what a caller gets back and what reached the
database:

- once the meter is resolved, an export of a six-dimension meter issues ONE
  query, however many dimensions it has;
- every dimension is in the export, in definition order, with its exact sum,
  count, min, max and last, and a dimension nobody used reads zero;
- units come from the dimension rows, in an engine that never defined the
  meter.

Run: uv run hyper-test metering_export_grouped
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "export_grouped"
ACCOUNT = "export-acct"
DIMS = (
    DimensionSpec("requests", "counter", "requests", "sum"),
    DimensionSpec("bytes_in", "counter", "bytes", "sum"),
    DimensionSpec("bytes_out", "counter", "bytes", "sum"),
    DimensionSpec("tokens", "counter", "tokens", "sum"),
    DimensionSpec("latency", "gauge", "ms", "avg"),
    DimensionSpec("unused", "counter", "things", "sum"),
)

_MONTH = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
START = (_MONTH - timedelta(days=1)).replace(day=1)
END = _MONTH
USED_AT = START + timedelta(days=3)


class _CountingDB:
    """The engine's database, counting every statement handed to it."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self.statements = 0

    async def query(self, sql: str, *params):
        self.statements += 1
        return await self._db.query(sql, *params)

    async def query_one(self, sql: str, *params):
        self.statements += 1
        return await self._db.query_one(sql, *params)

    async def query_val(self, sql: str, *params):
        self.statements += 1
        return await self._db.query_val(sql, *params)


async def run_checks(db: Database) -> None:
    writer = MeterEngine(db)
    await writer.ensure_tables()
    await writer.define_meter(METER, list(DIMS))
    await writer.record(
        METER,
        ACCOUNT,
        {"requests": 1, "bytes_in": 100, "bytes_out": 300, "tokens": 7, "latency": 40},
        recorded_at=USED_AT,
    )
    await writer.record(
        METER,
        ACCOUNT,
        {"requests": 2, "bytes_in": 50, "tokens": 3, "latency": 20},
        recorded_at=USED_AT + timedelta(hours=1),
    )

    counting = _CountingDB(db)
    reader = MeterEngine(counting)
    await reader._resolve_meter(METER)
    counting.statements = 0
    export = await reader.export_period(METER, ACCOUNT, START, END)
    check(
        "an export of a six-dimension meter is one query",
        counting.statements == 1,
        f"{counting.statements} statements",
    )
    check(
        "every dimension is in it, in definition order",
        list(export.dimensions) == [d.name for d in DIMS],
        repr(list(export.dimensions)),
    )
    got = export.dimensions
    check(
        "sums are the exact totals",
        [got[n].exact_sum for n in ("requests", "bytes_in", "bytes_out", "tokens")]
        == [Decimal(3), Decimal(150), Decimal(300), Decimal(10)],
        repr({n: got[n].exact_sum for n in got}),
    )
    check(
        "a gauge keeps its count, min, max and last",
        (
            got["latency"].value_count,
            got["latency"].value_min,
            got["latency"].value_max,
            got["latency"].value_last,
        )
        == (2, 20.0, 40.0, 20.0),
        repr(got["latency"]),
    )
    check(
        "a dimension nobody used reads zero",
        got["unused"].exact_sum == 0 and got["unused"].value_count == 0,
        repr(got["unused"]),
    )
    check(
        "units come from the dimension rows in an engine that never defined the meter",
        [got[d.name].unit for d in DIMS] == [d.unit for d in DIMS],
        repr([got[d.name].unit for d in DIMS]),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── export_period ──")
        await run_checks(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
