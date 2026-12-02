"""A natural key is read back out of a fixture the way every other column is.

``loaddata`` reverses ``_serialize_value`` for the columns in a record's
``fields``: JSON carries no Python types, so a ``uuid`` column arrives as a
string, a ``NUMERIC`` as a string, a ``TIMESTAMPTZ`` as a string, an
``INTERVAL`` as its ISO 8601 duration and a ``BYTEA`` as base64 text, and the
statement on the way to PostgreSQL needs the real objects back.

The natural key skipped that. Its values went from the JSON document straight
into the lookup that decides whether the row already exists, and straight into
the INSERT that runs when it does not. Much of the time PostgreSQL covered for
it: a parameter of unspecified type is parsed by the column it meets, so
``"9f6a…"`` is read as a uuid, ``"19.99"`` as a numeric, an ISO string as a
timestamp and even a duration such as ``"PT1H30M"`` as an interval.

Base64 is where the cover ends, because base64 IS text and bytea takes text.
A bytea key was stored as the ASCII of its base64 rather than as the bytes it
spells, so the loaded row's key column held something that is not what was
dumped: the next load did not recognise the row, inserted another copy, and
every run after that doubled the copies — all of it silent, every statement
succeeding.

The fix routes a natural-key value through the same reversal the row's other
columns get, so a key column and an ordinary column of the same type cannot
disagree about what the fixture said. Two forms come out of it: the ORM lookup
wants the Python form, because the filter entry translates a custom field's
value into its column's form itself, and the raw INSERT and UPDATE want the
column's form.

The checks assert on OUTCOMES — how many rows a load created versus updated,
how many rows the table holds afterwards, and what the key column reads back
as — because a key that did not match raises nothing at all: it looks exactly
like a fixture describing a row that was not there yet. The uuid, numeric,
timestamp and interval keys are here as the coverage that the spellings
PostgreSQL parses for itself keep working; the bytea key is what fails with the
reversal reverted — a reload of four rows creating four more, the key column
reading back as ``b'3q2+7wA='`` rather than the bytes that spells, and the
table holding nine rows where five were dumped.

Peak RSS: 46 MB (one small table, a handful of rows).

# hyper-test: db_isolated
"""

import asyncio
import base64
import json as _stdlib_json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.fixtures import dumpdata_natural, loaddata
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core.coercion import format_duration

DB_URL = isolated_database_url()

_TABLE = "probe_fixture_natural_keys"

_REF = uuid.UUID("9f6a1c42-7b3e-4f8a-9d21-0c5e7a1b2d34")
_SECOND_REF = uuid.UUID("11112222-3333-4444-5555-666677778888")
_THIRD_REF = uuid.UUID("aaaabbbb-cccc-dddd-eeee-ffff00001111")
_FOURTH_REF = uuid.UUID("12340000-5678-4000-9000-abcdefabcdef")
_FIFTH_REF = uuid.UUID("99990000-1111-4222-8333-444455556666")

_ISSUED = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
_LATER = datetime(2026, 9, 10, 11, 12, 13, tzinfo=UTC)

_WINDOW = timedelta(hours=1, minutes=30)
_NEW_WINDOW = timedelta(hours=3)
_BLOB = b"\x00\x01\xfe\xff binary"
_NEW_BLOB = b"\xde\xad\xbe\xef\x00"


def _b64(raw: bytes) -> str:
    """A fixture's spelling of a bytea column."""
    return base64.b64encode(raw).decode("ascii")


class Ledger(TimestampMixin, Model):
    """A row identified by columns JSON cannot carry as themselves.

    Five shapes a fixture has to spell as text or a number: ``uuid``,
    ``NUMERIC``, ``TIMESTAMPTZ``, ``INTERVAL`` and ``BYTEA``.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    ref: uuid.UUID = Field()
    amount: Decimal = Field(max_digits=12, decimal_places=2)
    issued: datetime = Field()
    window: timedelta = Field()
    blob: bytes = Field()
    label: str = Field(max_length=64)


async def _rows(db) -> list[dict[str, object]]:
    return await db.query(f'SELECT * FROM "{_TABLE}" ORDER BY id')


async def _row_labelled(db, label: str) -> dict[str, object] | None:
    found = await db.query(f'SELECT * FROM "{_TABLE}" WHERE label = $1', label)
    return found[0] if found else None


async def _count(db) -> int:
    return await db.query_val(f'SELECT COUNT(*) FROM "{_TABLE}"')


async def _run_db() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(Ledger, db=db, drop=True)
        await Ledger(
            ref=_REF,
            amount=Decimal("19.99"),
            issued=_ISSUED,
            window=_WINDOW,
            blob=_BLOB,
            label="v1",
        ).save()

        # ── a uuid + numeric key: dumped as text, matched as itself ──────
        dumped = _stdlib_json.loads(await dumpdata_natural(Ledger, ["ref", "amount"]))
        check(
            "dump.the key is carried as the text JSON can hold",
            len(dumped) == 1 and dumped[0]["natural_key"] == [str(_REF), "19.99"],
            repr(dumped),
        )
        dumped[0]["fields"]["label"] = "v2"
        result = await loaddata(dumped, db=db)
        check(
            "uuid.a dump reloaded updates the row it describes",
            (result.created, result.updated, result.errors) == (0, 1, []),
            f"created={result.created} updated={result.updated} {result.errors!r}",
        )
        rows = await _rows(db)
        check(
            "uuid.and the table still holds exactly one row",
            len(rows) == 1 and rows[0]["label"] == "v2",
            repr([(r["id"], r["label"]) for r in rows]),
        )
        check(
            "uuid.whose key columns still hold typed values",
            len(rows) == 1
            and rows[0]["ref"] == _REF
            and rows[0]["amount"] == Decimal("19.99"),
            repr((rows[0]["ref"], rows[0]["amount"])) if rows else "no row",
        )

        dumped[0]["natural_key"] = [str(_SECOND_REF), "4.50"]
        dumped[0]["fields"]["label"] = "v3"
        dumped[0]["fields"]["window"] = format_duration(timedelta(minutes=45))
        dumped[0]["fields"]["blob"] = _b64(b"row-three")
        created = await loaddata(dumped, db=db)
        check(
            "uuid.a key naming no row inserts one",
            (created.created, created.updated, created.errors) == (1, 0, []),
            f"created={created.created} updated={created.updated} {created.errors!r}",
        )
        third = await _row_labelled(db, "v3")
        check(
            "uuid.and the inserted key columns are the column's own types",
            third is not None
            and third["ref"] == _SECOND_REF
            and third["amount"] == Decimal("4.50"),
            repr(third),
        )

        # ── a timestamp key ──────────────────────────────────────────────
        by_time = _stdlib_json.loads(await dumpdata_natural(Ledger, ["issued"]))
        check(
            "time.the key is carried as an ISO string",
            all(isinstance(r["natural_key"][0], str) for r in by_time),
            repr([r["natural_key"] for r in by_time]),
        )
        new_time = [dict(by_time[0])]
        new_time[0]["natural_key"] = [_LATER.isoformat()]
        new_time[0]["fields"] = dict(by_time[0]["fields"])
        new_time[0]["fields"]["label"] = "v4"
        new_time[0]["fields"]["ref"] = str(_THIRD_REF)
        new_time[0]["fields"]["window"] = format_duration(timedelta(minutes=20))
        new_time[0]["fields"]["blob"] = _b64(b"row-four")
        inserted = await loaddata(new_time, db=db)
        check(
            "time.a new timestamp key inserts a row",
            (inserted.created, inserted.errors) == (1, []),
            f"created={inserted.created} {inserted.errors!r}",
        )
        fourth = await _row_labelled(db, "v4")
        check(
            "time.whose timestamp column holds the instant, not its spelling",
            fourth is not None and fourth["issued"] == _LATER,
            repr(fourth["issued"]) if fourth else "no row",
        )

        # ── an interval key: JSON spells it as its ISO 8601 duration ─────
        # (a float count of seconds could not hold a long interval to the
        # microsecond, and rounded timedelta.max past what a timedelta holds)
        by_window = _stdlib_json.loads(await dumpdata_natural(Ledger, ["window"]))
        check(
            "interval.the key is carried as its ISO 8601 duration",
            all(
                isinstance(r["natural_key"][0], str)
                and r["natural_key"][0].startswith("P")
                for r in by_window
            ),
            repr([r["natural_key"] for r in by_window]),
        )
        reloaded = await loaddata(by_window, db=db)
        check(
            "interval.a dump reloaded recognises every row it came from",
            (reloaded.created, reloaded.updated, reloaded.errors)
            == (0, len(by_window), []),
            f"created={reloaded.created} updated={reloaded.updated} "
            f"{reloaded.errors!r}",
        )
        new_window = [dict(by_window[0])]
        new_window[0]["natural_key"] = [format_duration(_NEW_WINDOW)]
        new_window[0]["fields"] = dict(by_window[0]["fields"])
        new_window[0]["fields"]["label"] = "v5"
        new_window[0]["fields"]["ref"] = str(_FOURTH_REF)
        new_window[0]["fields"]["blob"] = _b64(b"row-five")
        window_insert = await loaddata(new_window, db=db)
        check(
            "interval.a new interval key inserts a row",
            (window_insert.created, window_insert.errors) == (1, []),
            f"created={window_insert.created} {window_insert.errors!r}",
        )
        fifth = await _row_labelled(db, "v5")
        check(
            "interval.whose interval column holds the duration",
            fifth is not None and fifth["window"] == _NEW_WINDOW,
            repr(fifth["window"]) if fifth else "no row",
        )

        # ── a bytea key: JSON spells it as base64 TEXT ───────────────────
        by_blob = _stdlib_json.loads(await dumpdata_natural(Ledger, ["blob"]))
        check(
            "bytea.the key is carried as base64 text",
            by_blob[0]["natural_key"] == [_b64(_BLOB)],
            repr([r["natural_key"] for r in by_blob]),
        )
        blob_reload = await loaddata(by_blob, db=db)
        check(
            "bytea.a dump reloaded recognises every row it came from",
            (blob_reload.created, blob_reload.updated, blob_reload.errors)
            == (0, len(by_blob), []),
            f"created={blob_reload.created} updated={blob_reload.updated} "
            f"{blob_reload.errors!r}",
        )
        new_blob = [dict(by_blob[0])]
        new_blob[0]["natural_key"] = [_b64(_NEW_BLOB)]
        new_blob[0]["fields"] = dict(by_blob[0]["fields"])
        new_blob[0]["fields"]["label"] = "v6"
        new_blob[0]["fields"]["ref"] = str(_FIFTH_REF)
        new_blob[0]["fields"]["window"] = format_duration(timedelta(minutes=5))
        blob_insert = await loaddata(new_blob, db=db)
        check(
            "bytea.a new bytea key inserts a row",
            (blob_insert.created, blob_insert.errors) == (1, []),
            f"created={blob_insert.created} {blob_insert.errors!r}",
        )
        sixth = await _row_labelled(db, "v6")
        check(
            "bytea.whose bytea column holds the bytes, not their base64 text",
            sixth is not None and sixth["blob"] == _NEW_BLOB,
            repr(sixth["blob"]) if sixth else "no row",
        )
        second_blob_load = await loaddata(new_blob, db=db)
        check(
            "bytea.and loading it again updates that row instead of copying it",
            (second_blob_load.created, second_blob_load.updated) == (0, 1),
            f"created={second_blob_load.created} "
            f"updated={second_blob_load.updated} {second_blob_load.errors!r}",
        )

        total = await _count(db)
        check(
            "total.no load duplicated a row it should have matched",
            total == 5,
            repr(total),
        )

        await db.execute(f'DROP TABLE IF EXISTS "{_TABLE}" CASCADE')
    finally:
        await db.disconnect()


def main() -> bool:
    print("\n── a natural key of typed columns, dumped and loaded ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
