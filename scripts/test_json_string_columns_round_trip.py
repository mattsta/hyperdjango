"""A string stored in a JSON column reads back as that string, on every writer.

# hyper-test: db_isolated

What was wrong. A model column of JSON type that a ``str`` may reach — a
``JSONValue`` document, a ``str`` declared ``db_type="JSONB"`` — was bound
exactly as the value was: the native driver hands a ``str`` to a JSON
parameter verbatim, as the document's own text. The text ``done`` is not
JSON, so the write failed with "invalid input syntax for type json"; worse,
the text ``12`` or ``[1]`` or ``true`` IS JSON, so it was stored as a number,
an array or a boolean and read back as one — a different value and type with
no error. Only dict and list values round-tripped, because the driver
serializes those itself; a task log recording a task's string result, and the
platform cache model's own ``value`` column written through the ORM, hit it.

What the platform does now. Such a column is written through the JSON
writer every ORM writer shares (``stored_container_value``), which binds a
string as its JSON text.

What this proves, against a live database, for ``save()``, ``bulk_create``,
the set-based ``update()`` and ``bulk_update``: every value — strings that
are not JSON, strings that are JSON text of another type, the empty string,
numbers, booleans, a dict, a list and NULL — reads back equal and of the same
type, from a ``JSONValue`` column and from a ``str`` column declared JSONB.
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

VALUES: tuple[JSONValue, ...] = (
    "done",
    "12",
    "[1]",
    "true",
    "null",
    "",
    'say "hi"\n',
    12,
    1.5,
    True,
    {"state": "done", "n": 3},
    ["a", 1, None],
    None,
)
STRINGS = tuple(v for v in VALUES if type(v) is str)


class JsDoc(TimestampMixin, Model):
    class Meta:
        table = "js_docs"

    id: int = Field(primary_key=True, auto=True)
    payload: JSONValue = Field(default=None, db_type="JSONB")


class JsText(TimestampMixin, Model):
    class Meta:
        table = "js_texts"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(db_type="JSONB")


def _same(want: JSONValue, got: JSONValue) -> bool:
    return type(want) is type(got) and want == got


async def _check_rows(label: str, ids: list[int], want: tuple[JSONValue, ...]) -> None:
    rows = {r.id: r.payload for r in await JsDoc.objects.filter(id__in=ids).all()}
    got = tuple(rows[i] for i in ids)
    check(
        f"{label}: every value reads back as itself",
        all(_same(w, g) for w, g in zip(want, got, strict=True)),
        f"want={want!r} got={got!r}",
    )


async def _documents() -> None:
    ids: list[int] = []
    for value in VALUES:
        row = JsDoc(payload=value)
        await row.save()
        ids.append(row.id)
    await _check_rows("save()", ids, VALUES)

    created = await JsDoc.objects.bulk_create([JsDoc(payload=v) for v in VALUES])
    await _check_rows("bulk_create", [r.id for r in created], VALUES)

    for row_id, value in zip(ids, reversed(VALUES), strict=True):
        await JsDoc.objects.filter(id=row_id).update(payload=value)
    await _check_rows("update()", ids, tuple(reversed(VALUES)))

    rows = await JsDoc.objects.filter(id__in=ids).order_by("id").all()
    for row, value in zip(rows, VALUES, strict=True):
        row.payload = value
    await JsDoc.objects.bulk_update(rows, ["payload"])
    await _check_rows("bulk_update", [r.id for r in rows], VALUES)


async def _strings() -> None:
    ids: list[int] = []
    for value in STRINGS:
        row = JsText(label=value)
        await row.save()
        ids.append(row.id)
    rows = {r.id: r.label for r in await JsText.objects.filter(id__in=ids).all()}
    got = tuple(rows[i] for i in ids)
    check(
        "a str column declared JSONB reads each string back as itself",
        got == STRINGS and all(type(g) is str for g in got),
        f"got={got!r}",
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(JsDoc, db=db, drop=True)
        await create_table_for_model(JsText, db=db, drop=True)
        await _documents()
        await _strings()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
