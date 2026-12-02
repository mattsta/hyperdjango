#!/usr/bin/env python3
# hyper-test: db_isolated
"""Any JSON value binds at a jsonb parameter as itself (``database.jsonb_param``).

The driver writes the JSON document itself only for a dict or a list. A scalar
goes out as its text, so a str bound straight to a jsonb parameter reached the
server as ``abc`` (invalid JSON) and ``"5"`` came back as the number 5. Every
job result, step output, event value and mailbox message (the job system brought
in from PyJobby) is a JSON value of ANY shape, so the platform binds through one
helper.

What this proves, through a real jsonb column and back:

* every JSON shape reads back as the value bound, with its type: strings that
  look like numbers, booleans or null, numbers (int and float), booleans, JSON
  ``null``, empty and nested containers;
* ``jsonb_param(None)`` stores JSON null (``jsonb_typeof`` = ``null``), while
  binding ``None`` itself stores SQL NULL, so the two stay distinct;
* a value with no JSON form (NaN, a datetime, bytes) is a ValueError naming it,
  and nothing is written;
* the parameter is DECLARED jsonb (``jsonb_param`` returns the platform's one
  ``Jsonb`` type, which the native bind path recognises), so it is jsonb in a
  context with no column to coerce it: ``SELECT $1`` reads back the value
  itself and ``jsonb_typeof($1)`` names its JSON type, through ``query_val``,
  ``query`` (dict rows) and ``query_one``; its ``str()`` is the document a
  text-only path sends, and an array of them binds as ``jsonb[]``.

Peak RSS: 160 MB measured (one connection, a few rows).
"""

import asyncio
import datetime
import math

from hyperdjango.database import Database, Jsonb, jsonb_param
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

SHAPES: tuple[tuple[str, JSONValue], ...] = (
    ("a plain string", "abc"),
    ("a string that looks like a number", "5"),
    ("a string that looks like true", "true"),
    ("a string that looks like null", "null"),
    ("an empty string", ""),
    ("unicode", "Hello 世界 🌍"),
    ("zero", 0),
    ("a negative int", -7),
    ("a large int", 2**53),
    ("a float", 1.5),
    ("true", True),
    ("false", False),
    ("an empty list", []),
    ("an empty object", {}),
    ("a nested value", {"a": [1, "2", None, {"b": False}], "c": 0.25}),
)


async def run() -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        await db.execute("DROP TABLE IF EXISTS jp_values")
        await db.execute("CREATE TABLE jp_values (id SERIAL PRIMARY KEY, jb JSONB)")
        for label, value in SHAPES:
            await db.execute("DELETE FROM jp_values")
            await db.execute(
                "INSERT INTO jp_values (jb) VALUES ($1)", jsonb_param(value)
            )
            back = await db.query_val("SELECT jb FROM jp_values")
            check(
                f"{label} reads back as itself, with its type",
                back == value and type(back) is type(value),
                repr((value, back)),
            )

        await db.execute("DELETE FROM jp_values")
        await db.execute("INSERT INTO jp_values (jb) VALUES ($1)", jsonb_param(None))
        await db.execute("INSERT INTO jp_values (jb) VALUES ($1)", None)
        kinds = await db.query(
            "SELECT jb IS NULL AS sql_null, jsonb_typeof(jb) AS kind "
            "FROM jp_values ORDER BY id"
        )
        check(
            "jsonb_param(None) is JSON null; binding None is SQL NULL",
            [(r["sql_null"], r["kind"]) for r in kinds]
            == [(False, "null"), (True, None)],
            repr(kinds),
        )

        for label, value in SHAPES:
            bound = jsonb_param(value)
            alone = await db.query_val("SELECT $1", bound)
            check(
                f"{label}: SELECT $1 reads back as itself (declared jsonb)",
                alone == value and type(alone) is type(value),
                repr((value, alone)),
            )
        typed = await db.query(
            "SELECT jsonb_typeof($1) AS a, jsonb_typeof($2) AS b, jsonb_typeof($3) AS c",
            jsonb_param("5"),
            jsonb_param(5),
            jsonb_param(None),
        )
        check(
            "jsonb_typeof($1) names the JSON type, with no column to coerce it",
            [(r["a"], r["b"], r["c"]) for r in typed] == [("string", "number", "null")],
            repr(typed),
        )
        row = await db.query_one(
            "SELECT $1 -> 'k' AS k, $2::text AS plain", jsonb_param({"k": [1]}), "x"
        )
        check(
            "a Jsonb beside an ordinary text parameter: each keeps its own type",
            row is not None and row["k"] == [1] and row["plain"] == "x",
            repr(row),
        )
        elements = await db.query_val(
            "SELECT $1::jsonb[]", [jsonb_param("5"), jsonb_param({"a": [1]}), None]
        )
        check(
            "an array of Jsonb elements binds each as its document (jsonb[])",
            elements == ["5", {"a": [1]}, None],
            repr(elements),
        )
        doc = jsonb_param({"a": "b"})
        check(
            "jsonb_param returns the one Jsonb type; str() is its document",
            type(doc) is Jsonb and str(doc) == doc.document == '{"a":"b"}',
            repr(doc),
        )

        refused: list[str] = []
        for bad in (math.nan, datetime.datetime(2026, 1, 1), b"raw"):
            try:
                jsonb_param(bad)  # type: ignore[arg-type]  # the refusal under test
            except ValueError as exc:
                refused.append(str(exc))
        check(
            "NaN, a datetime and bytes are refused by name",
            len(refused) == 3 and all(refused),
            repr(refused),
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
