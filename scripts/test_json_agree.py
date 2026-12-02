"""Both native JSON paths write a float and a json/jsonb value one way — the platform encoder's.

# hyper-test: e2e

Run: uv run hyper-test json_agree

What was wrong
--------------
``_db_query_json`` (``writeJsonScalar`` in ``zig/src/db.zig``) and the native
auto-CRUD row writer (``writeJsonDatum`` in ``zig/src/pg/result.zig``) each had
their own arms for float4, float8, json and jsonb, and they disagreed:

* **NaN / ±Infinity** — ``_db_query_json`` wrote ``null``, deleting the value;
  the auto-CRUD route wrote the strings ``"NaN"`` / ``"Infinity"`` /
  ``"-Infinity"``, a str where the object path holds a float. Both lose data.
* **Finite floats** — ``_db_query_json`` widened a float4 to a double and
  printed its decimal (``0.1::float4`` read ``0.10000000149011612``), appending
  ``.0`` to an integral value; the auto-CRUD route printed the float4 at its
  width but with no ``.0`` (``1``, not ``1.0``). Neither used the scientific
  form Python's ``repr`` does, so ``1e300`` came out as 301 digits.
* **json / jsonb** — ``_db_query_json`` removed the whitespace outside strings;
  the auto-CRUD route passed PostgreSQL's spaced jsonb text through
  (``{"a": 1}``).

And the object path decoded a binary float4 to the widened double, while the
text protocol's decode parses PostgreSQL's float4 text (``0.1``) — two values
for one column depending on the result format.

Why it mattered
---------------
One row read through a native route and through ``query_json`` gave two
documents: a client could not compare them, cache one for the other, or rely
on a float field's type. A float4 printed widened reports digits the column
never held.

What this proves
----------------
Tables of float4, float8, json and jsonb values — NaN, ±Infinity, -0.0, zero,
integral values, the extremes of each width, values on both sides of the
positional/scientific switch, and json/jsonb documents with whitespace outside
and inside strings, escapes and non-ASCII text — are read three ways:
``_db_query_dicts`` (the object path), ``_db_query_json`` and a native
auto-CRUD route. For every value the two native renderings are the same BYTES,
and those bytes are ``fast_json_dumps`` of the object path's Python value (the
bare ``NaN`` / ``Infinity`` / ``-Infinity`` token for a non-finite float, which
``json.loads`` reads back as that float). A float4 renders as its shortest text at its
own width (the server's ``::text``; ``0.1`` for ``0.1::float4``) and the object
path's float is the double nearest that text.

Measured peak RSS: 132 MB from the run summary — this process, one native
pool of two connections and one native server child; every input is a few
bytes.
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_query,
    _db_query_dicts,
    _db_query_json,
)

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.native import fast_json_dumps  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402

PORT = TEST_PORTS["json_agree"]
DB_URL = isolated_database_url()
CHILD_ENV = "HYPER_TEST_JSON_AGREE_CHILD"


@dataclass(frozen=True, slots=True)
class Case:
    """One table of one type, and the SQL literals of its rows (id = position + 1)."""

    table: str
    sql_type: str
    literals: tuple[str, ...]


FLOAT8_LITERALS: tuple[str, ...] = (
    "'NaN'",
    "'Infinity'",
    "'-Infinity'",
    "'-0'",
    "'0'",
    "'1'",
    "'100'",
    "'-2.5'",
    "'0.1'",
    "'0.0001'",
    "'1e-05'",
    "'1e15'",
    "'1e16'",
    "'1e22'",
    "'123456.789'",
    "'1.7976931348623157e308'",
    "'5e-324'",
    "'2.2250738585072014e-308'",
)

FLOAT4_LITERALS: tuple[str, ...] = (
    "'NaN'",
    "'Infinity'",
    "'-Infinity'",
    "'-0'",
    "'1'",
    "'0.1'",
    "'123.456'",
    "'16777216'",
    "'0.0001'",
    "'1e-05'",
    "'1e16'",
    "'3.4028235e38'",
    "'1e-45'",
    "'1.17549435e-38'",
)

JSON_DOCUMENTS: tuple[str, ...] = (
    '{"a" : [1, 2,  {"b": "x  y"}], "é": "日本 🎉"}',
    '{\n\t"k": [ true, null, false ] ,\r\n "s": "tab\\there, quote \\" and \\\\ back"\n}',
    '[ "ünïcödé  spaced" , -7 , 0 , {"nested" : { "deep" : [ ] } } ]',
    '"a string , with : separators"',
    "  42  ",
)


def sql_text(document: str) -> str:
    return "'" + document.replace("'", "''") + "'"


CASES: tuple[Case, ...] = (
    Case("jag_f8", "double precision", FLOAT8_LITERALS),
    Case("jag_f4", "real", FLOAT4_LITERALS),
    Case("jag_j", "json", tuple(sql_text(d) for d in JSON_DOCUMENTS)),
    Case("jag_jb", "jsonb", tuple(sql_text(d) for d in JSON_DOCUMENTS)),
)

app = HyperApp(title="JsonAgreeFixture", database=DB_URL)

if os.environ.get(CHILD_ENV) == "1":
    for _case in CASES:
        app.add_db_route(
            "GET",
            f"/jag/{_case.table}/{{id}}",
            table=_case.table,
            op="select_one",
            pk_column="id",
            pk_param="id",
        )


def provision(handle: int) -> None:
    for case in CASES:
        _db_query(handle, f"DROP TABLE IF EXISTS {case.table}", ())
        _db_query(
            handle,
            f"CREATE TABLE {case.table} (id int PRIMARY KEY, v {case.sql_type})",
            (),
        )
        rows = ", ".join(
            f"({i + 1}, {literal}::{case.sql_type})"
            for i, literal in enumerate(case.literals)
        )
        _db_query(handle, f"INSERT INTO {case.table} VALUES {rows}", ())


def value_bytes(body: bytes) -> bytes:
    """The raw JSON bytes of column ``v`` in a one-row ``{"id":N,"v":...}``
    document (bare or inside a one-element array). ``id`` is written first, so
    the first ``"v":`` is the key."""
    start = body.index(b'"v":') + 4
    if body.endswith(b"}]"):
        return body[start:-2]
    return body[start:-1]


def main() -> bool:
    pool = isolated_native_pool(2)
    expected: dict[str, list[bytes]] = {}
    via_query_json: dict[str, list[bytes]] = {}
    try:
        provision(pool)
        for case in CASES:
            rows = _db_query_dicts(
                pool, f"SELECT id, v, v::text AS t FROM {case.table} ORDER BY id", []
            )
            expected[case.table] = [fast_json_dumps(row["v"]) for row in rows]
            via_query_json[case.table] = []
            for i, row in enumerate(rows):
                body = _db_query_json(
                    pool, f"SELECT id, v FROM {case.table} WHERE id = {i + 1}", ()
                )
                via_query_json[case.table].append(value_bytes(body))
            if case.sql_type in ("real", "double precision"):
                for row in rows:
                    value = row["v"]
                    server = float(row["t"])
                    same = (math.isnan(value) and math.isnan(server)) or (
                        value == server
                        and math.copysign(1.0, value) == math.copysign(1.0, server)
                    )
                    check(
                        f"object path: {case.sql_type} {row['t']} is the double "
                        f"nearest the server's text",
                        same,
                        f"object path {value!r}, server text {row['t']!r}",
                    )
        f4 = _db_query_dicts(pool, "SELECT 0.1::float4 AS v", [])[0]["v"]
        check("object path: 0.1::float4 is the float 0.1", f4 == 0.1, repr(f4))
        f4_json = _db_query_json(pool, "SELECT 1 AS id, 0.1::float4 AS v", ())
        check(
            "_db_query_json: 0.1::float4 renders 0.1",
            value_bytes(f4_json) == b"0.1",
            repr(f4_json),
        )
    finally:
        _db_close_pool(pool)

    for case in CASES:
        for i, (want, got) in enumerate(
            zip(expected[case.table], via_query_json[case.table], strict=True)
        ):
            check(
                f"_db_query_json: {case.sql_type} {case.literals[i]} is the "
                f"platform encoder's {want!r}",
                got == want,
                f"got {got!r}",
            )
    for label, table, index, want in (
        ("float8 NaN", "jag_f8", 0, b"NaN"),
        ("float8 Infinity", "jag_f8", 1, b"Infinity"),
        ("float8 -Infinity", "jag_f8", 2, b"-Infinity"),
        ("float8 -0", "jag_f8", 3, b"-0.0"),
        ("float8 1", "jag_f8", 5, b"1.0"),
        ("float8 1e16", "jag_f8", 12, b"1e+16"),
        ("float4 NaN", "jag_f4", 0, b"NaN"),
        ("float4 0.1", "jag_f4", 5, b"0.1"),
        ("float4 1e-45", "jag_f4", 12, b"1e-45"),
    ):
        check(
            f"the platform encoder renders {label} as {want!r}",
            expected[table][index] == want,
            f"got {expected[table][index]!r}",
        )

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    env = {
        "PYTHONPATH": scripts_dir + (os.pathsep + existing if existing else ""),
        "DATABASE_URL": DB_URL,
        CHILD_ENV: "1",
    }
    with AppRunner(f"{Path(__file__).stem}:app", port=PORT, env=env):
        for case in CASES:
            for i, literal in enumerate(case.literals):
                response = http_get(f"http://127.0.0.1:{PORT}/jag/{case.table}/{i + 1}")
                if response.status != 200:
                    check(
                        f"auto-CRUD: {case.sql_type} {literal} answers 200",
                        False,
                        f"{response.status}: {response.body[:300]!r}",
                    )
                    continue
                # The body arrives decoded as UTF-8; it was UTF-8 on the wire.
                got = value_bytes(response.body.encode("utf-8"))
                check(
                    f"auto-CRUD: {case.sql_type} {literal} is the bytes "
                    f"_db_query_json writes",
                    got == via_query_json[case.table][i]
                    and got == expected[case.table][i],
                    f"auto-CRUD {got!r}, _db_query_json "
                    f"{via_query_json[case.table][i]!r}, encoder "
                    f"{expected[case.table][i]!r}",
                )
    return finish()


if __name__ == "__main__":
    run_main(main)
