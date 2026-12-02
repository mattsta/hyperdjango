"""Types a database numbers for itself decode as that database says, on every path.

# hyper-test: e2e
# hyper-test-databases: other

Run: uv run hyper-test enum_registry

What was wrong
--------------
**The enum registry was the process's, keyed by OID.** An enum's OID is the
number ITS database assigned when the type was created, so two pools on two
databases can give the same number to unrelated types, and an enum registered
on one pool was the only one any pool knew: another database's enum of the
same name, never registered there, fell to the fallback for types the driver
does not know.

**The registry was read per value.** ``_db_query_json`` asked it — a shared
read lock and a linear scan — for every non-array column of every row, and the
object path for every column with no arm.

**The fallback answered escaped text.** The object path rendered a value with
no arm through the JSON writer and took the quotes back off, so a value holding
``"`` or ``\\`` came back with JSON's escapes in it (``a\\"b``), and bytes that
were not UTF-8 came back as None, which reads as a NULL.

**Text-bearing types that were not registered reached the hex fallback.** An
unregistered enum, and an extension's string type such as citext, under a
session whose client_encoding is not UTF8 went out as a ``\\x`` hex string a
reader takes for the value's text.

**The auto-CRUD renderer had no array reader for arrays it did not list.** An
enum array or a ``"char"[]`` went out as the hex of its binary form.

Why it mattered
---------------
Every one of these is a wrong value answered as success: a label with its
escapes left in, a hex string standing in for text, an array as an opaque
string, and a database whose enums decode only if some other pool registered
them.

What this proves
----------------
Against two real databases through native pools, and through a native
auto-CRUD route served by the Zig server:

* **Two databases, one enum name.** ``er_mood`` has different OIDs and labels
  in each; it is registered on the first pool only. Both pools decode their
  own labels — including a quote and a backslash — as scalars and as arrays,
  on the object path and in ``_db_query_json`` rows.
* **The fallback answers the raw text.** A ``point`` (a type with no arm)
  whose sixteen bytes are ``"\\"AAAAA`` twice decodes to exactly those
  characters, and one whose bytes are not UTF-8 to the ``\\x`` hex string,
  never None.
* **citext and an unregistered enum under LATIN1** render as text: ASCII
  reads back, and ``é`` fails both paths naming the column, as ``text`` does.
* **Auto-CRUD** answers an enum array and a ``"char"[]`` as JSON arrays of
  their labels and characters, and the object path reads the ``"char"[]`` as a
  list of str.

Measured peak RSS: 130 MB from the run summary — this process, two native
pools of two connections and one native server child; no input is larger
than a few bytes.
"""

from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_query,
    _db_query_json,
    _db_register_enum,
)

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402

PORT = TEST_PORTS["enum_registry"]
DB_URL = isolated_database_url()
CHILD_ENV = "HYPER_TEST_ENUM_REGISTRY_CHILD"

#: The labels each database gives `er_mood`. The first database's hold a quote
#: and a backslash, which the fallback used to hand back escaped.
MAIN_LABELS = ("calm", 'say "hi"', "back\\slash")
OTHER_LABELS = ("b-one", 'b "two"')
LATIN1_E_ACUTE = "U&'caf\\00E9'"

app = HyperApp(title="EnumRegistryFixture", database=DB_URL)

if os.environ.get(CHILD_ENV) == "1":
    app.add_db_route(
        "GET",
        "/er/item/{id}",
        table="er_items",
        op="select_one",
        pk_column="id",
        pk_param="id",
    )


def sql_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def labels_sql(labels: tuple[str, ...]) -> str:
    return ", ".join(sql_literal(label) for label in labels)


def json_rows(handle: int, sql: str) -> list[dict[str, object]]:
    return json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))


def outcome(handle: int, sql: str, *, json_path: bool) -> str:
    """What the JSON or the object path answered: its rows, or the refusal's text."""
    try:
        answer = (
            _db_query_json(handle, sql, ()) if json_path else _db_query(handle, sql, ())
        )
    # blind-except: the refusal IS the outcome this check reads, whatever type the native layer raises it as
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return f"answered {answer!r}"


def type_oid(handle: int, name: str) -> int:
    return _db_query(handle, f"SELECT '{name}'::regtype::oid::bigint", ())[0][0]


# ── Two databases, one enum name ────────────────────────────────────────────


def check_enum_per_database(main: int, other: int) -> None:
    _db_query(main, "DROP TYPE IF EXISTS er_mood CASCADE", ())
    _db_query(main, f"CREATE TYPE er_mood AS ENUM ({labels_sql(MAIN_LABELS)})", ())
    _db_query(other, "DROP TYPE IF EXISTS er_mood CASCADE", ())
    _db_query(other, f"CREATE TYPE er_mood AS ENUM ({labels_sql(OTHER_LABELS)})", ())
    check(
        "the two databases gave er_mood different OIDs",
        type_oid(main, "er_mood") != type_oid(other, "er_mood"),
        f"{type_oid(main, 'er_mood')} / {type_oid(other, 'er_mood')}",
    )
    # Registered on the first pool only: the second must not need it.
    check("er_mood registers on the first pool", _db_register_enum(main, "er_mood") > 0)

    for name, handle, labels in (
        ("main", main, MAIN_LABELS),
        ("other", other, OTHER_LABELS),
    ):
        sql = (
            f"SELECT {sql_literal(labels[1])}::er_mood AS m, "
            f"ARRAY[{labels_sql(labels)}]::er_mood[] AS ms, "
            f"ARRAY[{sql_literal(labels[0])}, NULL]::er_mood[] AS partial"
        )
        rows = _db_query(handle, sql, ())
        check(
            f"{name}: the object path decodes its own database's labels",
            rows == [(labels[1], list(labels), [labels[0], None])],
            repr(rows),
        )
        doc = json_rows(handle, sql)
        check(
            f"{name}: _db_query_json rows carry the same labels",
            doc == [{"m": labels[1], "ms": list(labels), "partial": [labels[0], None]}],
            repr(doc),
        )


# ── The fallback answers the raw text ───────────────────────────────────────


def check_fallback_text(main: int) -> None:
    # A point is two float8s and the driver has no arm for it. These eight
    # bytes, `"\"AAAAA`, are a finite double; a point of two of them is sixteen
    # bytes that happen to be UTF-8. -2.0 is 0xC000000000000000, not UTF-8.
    quoted = b'"\\"AAAAA'
    x = repr(struct.unpack(">d", quoted)[0])
    rows = _db_query(
        main,
        f"SELECT point({x}::float8, {x}::float8) AS o, point(-2, -2) AS hi",
        (),
    )
    check(
        "a point whose bytes are UTF-8 comes back as exactly those characters",
        rows[0][0] == quoted.decode() * 2,
        repr(rows),
    )
    check(
        "a point whose bytes are not UTF-8 comes back as the hex string, never None",
        rows[0][1] == "\\xc000000000000000c000000000000000",
        repr(rows),
    )
    doc = json_rows(main, f"SELECT point({x}::float8, {x}::float8) AS o")
    check(
        "the JSON path agrees with the object path",
        doc == [{"o": rows[0][0]}],
        repr(doc),
    )


# ── Text-bearing types under LATIN1 ─────────────────────────────────────────


def check_text_under_latin1(other: int) -> None:
    _db_query(other, "CREATE EXTENSION IF NOT EXISTS citext", ())
    _db_query(other, "DROP TABLE IF EXISTS er_ci", ())
    _db_query(
        other, "CREATE TABLE er_ci (id int PRIMARY KEY, name citext, m er_mood)", ()
    )
    _db_query(
        other,
        f"INSERT INTO er_ci VALUES (1, 'Plain', 'b-one'), (2, {LATIN1_E_ACUTE}, 'b-one')",
        (),
    )
    _db_query(other, f"ALTER TYPE er_mood ADD VALUE {LATIN1_E_ACUTE}", ())
    _db_query(other, f"INSERT INTO er_ci VALUES (3, 'x', {LATIN1_E_ACUTE})", ())

    _db_query(other, "SET client_encoding TO 'LATIN1'", ())
    try:
        doc = json_rows(other, "SELECT name, m FROM er_ci WHERE id = 1")
        check(
            "LATIN1: ASCII citext and an unregistered enum read back as text",
            doc == [{"name": "Plain", "m": "b-one"}],
            repr(doc),
        )
        for label, sql in (
            ("citext", "SELECT name FROM er_ci WHERE id = 2"),
            ("unregistered enum", "SELECT m AS name FROM er_ci WHERE id = 3"),
        ):
            for path, json_path in (("JSON", True), ("object", False)):
                answer = outcome(other, sql, json_path=json_path)
                check(
                    f"LATIN1 {label}: é fails the {path} path naming the column, never a hex string",
                    "column 0 (name)" in answer,
                    answer,
                )
    finally:
        _db_query(other, "RESET client_encoding", ())


# ── Arrays the auto-CRUD renderer did not list ──────────────────────────────


def provision_items(main: int) -> None:
    _db_query(main, "DROP TABLE IF EXISTS er_items", ())
    _db_query(
        main,
        'CREATE TABLE er_items (id int PRIMARY KEY, moods er_mood[], flags "char"[])',
        (),
    )
    _db_query(
        main,
        f"INSERT INTO er_items VALUES (1, ARRAY[{labels_sql(MAIN_LABELS[:2])}]::er_mood[], "
        "ARRAY['x', 'y']::\"char\"[])",
        (),
    )
    rows = _db_query(main, "SELECT flags FROM er_items WHERE id = 1", ())
    check(
        'the object path reads a "char"[] as a list of str',
        rows == [(["x", "y"],)],
        repr(rows),
    )


def check_auto_crud() -> None:
    response = http_get(f"http://127.0.0.1:{PORT}/er/item/1")
    check(
        "the auto-CRUD route answers 200",
        response.status == 200,
        f"{response.status}: {response.body[:300]!r}",
    )
    body = json.loads(response.body) if response.status == 200 else None
    expected = {"id": 1, "moods": list(MAIN_LABELS[:2]), "flags": ["x", "y"]}
    check(
        'auto-CRUD renders an enum array and a "char"[] as JSON arrays',
        body == expected or body == [expected],
        repr(body),
    )


def main() -> bool:
    main_pool = isolated_native_pool(2)
    other_pool = isolated_native_pool(2, alias="other")
    try:
        check_enum_per_database(main_pool, other_pool)
        check_fallback_text(main_pool)
        check_text_under_latin1(other_pool)
        provision_items(main_pool)
    finally:
        _db_close_pool(main_pool)
        _db_close_pool(other_pool)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    env = {
        "PYTHONPATH": scripts_dir + (os.pathsep + existing if existing else ""),
        "DATABASE_URL": DB_URL,
        CHILD_ENV: "1",
    }
    with AppRunner(f"{Path(__file__).stem}:app", port=PORT, env=env):
        check_auto_crud()
    return finish()


if __name__ == "__main__":
    run_main(main)
