"""A float written to a JSON column keeps its type, or is refused by name.

What was wrong. The ORM binds a JSON column through ``stored_container_value``:
a str as its JSON text, anything else handed to the driver. The driver's JSON
writer refuses NaN and ±Infinity inside a dict or list, naming where it sits,
but a BARE float reaches the jsonb parameter as its text — ``NaN``,
``Infinity`` — and PostgreSQL rejects that as "invalid input syntax for type
json", naming neither the column nor the value, from inside whatever statement
carried it.

Why it mattered. A JSON value column (``JSONValue``) admits a float, so the
bare non-finite float is an ordinary input, and the failure said nothing a
caller could act on; a store that expected the platform's named refusal (the
database-backed cache refuses what its column cannot give back) got a
database error instead.

The same bare-float path lost a float's TYPE: the driver sent ``0.0`` as
``0``, so a float with an integral value (``0.0``, ``-0.0``, ``2.0**53``) was
stored as a JSON integer and read back as ``int``. Every scalar a JSON column
takes is now bound as its JSON text by the bind writer, which keeps a float a
float and refuses a non-finite one. (The sign of a zero is the one thing a
jsonb number cannot carry: PostgreSQL's numeric has no negative zero, so
``-0.0`` reads back as the float ``0.0``, equal and of the same type.)

What this proves. For NaN, Infinity and -Infinity, through ``save()``,
``bulk_create``, ``update()`` and ``bulk_update``, the write raises ValueError
naming the column, and no row changes; and floats with integral values, plus
an int and a bool beside them, read back as exactly the type and value
written through each of the four paths.

Run: uv run hyper-test json_column_nonfinite_float
"""

# hyper-test: db_isolated

import asyncio
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

NONFINITE: tuple[float, ...] = (float("nan"), float("inf"), float("-inf"))
KEEPS_TYPE: tuple[JSONValue, ...] = (0.0, -0.0, 2.0**53, 3.0, 1.5, 7, True)


class NfDoc(TimestampMixin, Model):
    class Meta:
        table = "nf_docs"

    id: int = Field(primary_key=True, auto=True)
    payload: JSONValue = Field(default=None, db_type="JSONB")


async def _refused(label: str, write: Callable[[], Awaitable[object]]) -> None:
    before = await NfDoc.objects.order_by("id").values_list("payload", flat=True).all()
    try:
        await write()
        outcome = "written"
    except ValueError as exc:
        outcome = f"refused: {exc}"
    after = await NfDoc.objects.order_by("id").values_list("payload", flat=True).all()
    check(
        f"{label}: refused by name, nothing changed",
        outcome.startswith("refused") and "payload" in outcome and before == after,
        f"{outcome}; {before!r} -> {after!r}",
    )


def _same(want: JSONValue, got: JSONValue) -> bool:
    return type(want) is type(got) and want == got


async def _read(row_id: int) -> JSONValue:
    return (await NfDoc.objects.get(id=row_id)).payload


async def _keeps_type(anchor_id: int) -> None:
    for value in KEEPS_TYPE:
        row = NfDoc(payload=value)
        await row.save()
        got = await _read(row.id)
        check(f"save() {value!r} reads back as itself", _same(value, got), f"{got!r}")
        (made,) = await NfDoc.objects.bulk_create([NfDoc(payload=value)])
        got = await _read(made.id)
        check(
            f"bulk_create {value!r} reads back as itself", _same(value, got), f"{got!r}"
        )
        await NfDoc.objects.filter(id=anchor_id).update(payload=value)
        got = await _read(anchor_id)
        check(f"update() {value!r} reads back as itself", _same(value, got), f"{got!r}")
        await NfDoc.objects.filter(id=anchor_id).update(payload=None)
        anchor = await NfDoc.objects.get(id=anchor_id)
        anchor.payload = value
        await NfDoc.objects.bulk_update([anchor], ["payload"])
        got = await _read(anchor_id)
        check(
            f"bulk_update {value!r} reads back as itself", _same(value, got), f"{got!r}"
        )
    await NfDoc.objects.filter(id=anchor_id).update(payload=1.5)


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(NfDoc, db=db, drop=True)
        anchor = NfDoc(payload=1.5)
        await anchor.save()
        await _keeps_type(anchor.id)
        for value in NONFINITE:
            await _refused(f"save() {value!r}", NfDoc(payload=value).save)
            await _refused(
                f"bulk_create {value!r}",
                lambda v=value: NfDoc.objects.bulk_create([NfDoc(payload=v)]),
            )
            await _refused(
                f"update() {value!r}",
                lambda v=value: NfDoc.objects.filter(id=anchor.id).update(payload=v),
            )
            anchor.payload = value
            await _refused(
                f"bulk_update {value!r}",
                lambda: NfDoc.objects.bulk_update([anchor], ["payload"]),
            )
            anchor.payload = 1.5
    finally:
        await db.execute("DROP TABLE IF EXISTS nf_docs CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
