"""System and network types render as their text on every path, one renderer per type.

# hyper-test: e2e

Run: uv run hyper-test render_arms

What was wrong
--------------
**The system types had no arm on any path.** ``oid``, ``xid``, ``cid``,
``xid8``, ``tid`` and the ``reg*`` types (``regclass``, ``regtype``,
``regproc``, …) are sent in binary as an unsigned integer (a ``tid`` as a block
number and a line pointer), and every renderer handed their wire bytes to its
fallback: ``576463425::oid`` read ``"\\"A`` (its four bytes as characters) and
``4294967295::oid`` read ``\\xffffffff``, on the object path, in
``_db_query_json`` and through a native auto-CRUD route alike. ``oid[]``, the
one array of them with an arm, read its elements as a SIGNED int4, so
``4294967295`` came back as ``-1``.

**The auto-CRUD writer lacked arms ``_db_query_json`` had.** The renderers for
``inet``, ``cidr``, ``interval``, ``money``, ``macaddr``, ``macaddr8``,
``timetz``, ``bit``, ``varbit`` and ``pg_lsn`` lived outside the ``pg`` module,
where the auto-CRUD row writer could not reach them, so a native route answered
those columns as their wire bytes (quoted, or as a ``\\x`` hex string) while
``_db_query_json`` answered the address, the duration or the digits.

Why it mattered
---------------
Each is a wrong value answered as success: an OID as four characters of
garbage, a transaction id as hex, a negative oid, an address as hex — well-formed
JSON and well-formed Python that a caller cannot tell from the value.

What this proves
----------------
One table holds every listed type, served three ways: ``_db_query_dicts`` (the
object path), ``_db_query_json``, and a native auto-CRUD route on the Zig
server.

* **System types** — ``oid`` (including 4294967295 and the ``"\\"A`` bytes),
  ``xid``, ``cid``, ``xid8`` at its top value, ``tid``, every ``reg*`` type, and
  ``oid[]``, ``xid[]``, ``tid[]``, ``regclass[]``: all three paths answer what
  the server's own ``x::text`` says — the number for ``oid``/``xid``/``cid``/
  ``xid8``, ``(block,offset)`` for ``tid``. For a ``reg*`` type the number is
  the OID (``x::oid::text``), not the name its ``::text`` prints: the binary
  form carries only the OID, and the driver renders it on every path.
* **Network and time types** — the auto-CRUD route answers exactly what
  ``_db_query_json`` answers, which is the server's text output for inet, cidr,
  macaddr, macaddr8, bit, varbit and pg_lsn and the documented form for
  interval, money and timetz; the object path's values agree with both.

Measured peak RSS: 138 MB from the run summary — this process, one native
pool of two connections and one native server child; every input is a few
bytes.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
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
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["render_arms"]
DB_URL = isolated_database_url()
CHILD_ENV = "HYPER_TEST_RENDER_ARMS_CHILD"
TABLE = "ra_items"

app = HyperApp(title="RenderArmsFixture", database=DB_URL)

if os.environ.get(CHILD_ENV) == "1":
    app.add_db_route(
        "GET",
        "/ra/item/{id}",
        table=TABLE,
        op="select_one",
        pk_column="id",
        pk_param="id",
    )


@dataclass(frozen=True, slots=True)
class SystemColumn:
    """A column of a type whose text form is a number (``number``) or text.

    ``text_sql`` is what the server says the value is: ``x::text``, or for a
    reg* type ``x::oid::text`` — the number, which is the decision.
    """

    name: str
    sql_type: str
    literal: str
    number: bool
    text_sql: str


def system(name: str, sql_type: str, literal: str, *, number: bool) -> SystemColumn:
    return SystemColumn(name, sql_type, literal, number, f"{name}::text")


def system_array(
    name: str, sql_type: str, literal: str, *, number: bool
) -> SystemColumn:
    return SystemColumn(name, sql_type, literal, number, f"{name}::text[]")


def reg(name: str, sql_type: str, literal: str) -> SystemColumn:
    return SystemColumn(name, sql_type, literal, True, f"{name}::oid::text")


def reg_array(name: str, sql_type: str, literal: str) -> SystemColumn:
    return SystemColumn(name, sql_type, literal, True, f"{name}::oid[]::text[]")


SYSTEM_COLUMNS: tuple[SystemColumn, ...] = (
    # 0x225C2241: the four bytes `"\"A` the fallback used to hand back.
    system("o_quote", "oid", "576463425", number=True),
    system("o_top", "oid", "4294967295", number=True),
    system("x", "xid", "'4294967295'", number=True),
    system("c", "cid", "'4294967295'", number=True),
    system("x8", "xid8", "'18446744073709551615'", number=True),
    system("t", "tid", "'(4294967295,65535)'", number=False),
    reg("rc", "regclass", "'pg_class'"),
    reg("rt", "regtype", "'integer'"),
    reg("rp", "regproc", "'now'"),
    reg("rpd", "regprocedure", "'now()'"),
    # 551 is int4pl's `+`; a bare `+` names several operators.
    reg("ro", "regoper", "551"),
    reg("rod", "regoperator", "'+(integer,integer)'"),
    reg("rn", "regnamespace", "'pg_catalog'"),
    reg("rr", "regrole", "current_user::text::regrole"),
    reg("rcl", "regcollation", "'\"C\"'"),
    reg("rcf", "regconfig", "'simple'"),
    reg("rd", "regdictionary", "'simple'"),
    system_array("oa", "oid[]", "'{1,4294967295}'", number=True),
    system_array("xa", "xid[]", "'{7,4294967295}'", number=True),
    system_array("ta", "tid[]", '\'{"(0,1)","(7,65535)"}\'', number=False),
    reg_array("rca", "regclass[]", "ARRAY['pg_class'::regclass, 'pg_type'::regclass]"),
)


@dataclass(frozen=True, slots=True)
class NetworkColumn:
    """A column whose JSON form ``_db_query_json`` already rendered.

    ``json_value`` is the documented rendering; ``matches_text`` says it is the
    server's text output (``format('%s', x)``) as well.
    """

    name: str
    sql_type: str
    literal: str
    json_value: str
    matches_text: bool


NETWORK_COLUMNS: tuple[NetworkColumn, ...] = (
    NetworkColumn("ip", "inet", "'192.0.2.1'", "192.0.2.1", True),
    NetworkColumn("cn", "cidr", "'10.0.0.0/8'", "10.0.0.0/8", True),
    NetworkColumn("iv", "interval", "'1 day 02:03:04.5'", "P1DT2H3M4.500000S", False),
    NetworkColumn("m", "money", "'-0.50'", "-0.50", False),
    NetworkColumn("mac", "macaddr", "'08:00:2b:01:02:03'", "08:00:2b:01:02:03", True),
    NetworkColumn(
        "mac8", "macaddr8", "'08:00:2b:01:02:03:04:05'", "08:00:2b:01:02:03:04:05", True
    ),
    NetworkColumn("tz", "timetz", "'12:00:00-07'", "12:00:00-07:00", False),
    NetworkColumn("b", "bit(10)", "B'1011001101'", "1011001101", True),
    NetworkColumn("vb", "varbit", "B'101'", "101", True),
    NetworkColumn("lsn", "pg_lsn", "'16/B374D848'", "16/B374D848", True),
)


def provision(handle: int) -> None:
    columns = [f"{c.name} {c.sql_type}" for c in SYSTEM_COLUMNS]
    columns += [f"{c.name} {c.sql_type}" for c in NETWORK_COLUMNS]
    literals = [c.literal for c in SYSTEM_COLUMNS] + [
        c.literal for c in NETWORK_COLUMNS
    ]
    _db_query(handle, f"DROP TABLE IF EXISTS {TABLE}", ())
    _db_query(
        handle, f"CREATE TABLE {TABLE} (id int PRIMARY KEY, {', '.join(columns)})", ()
    )
    _db_query(handle, f"INSERT INTO {TABLE} VALUES (1, {', '.join(literals)})", ())


def server_value(
    column: SystemColumn, text: str | list[str]
) -> int | str | list[int] | list[str]:
    """What the server's text says the value is, as a caller should read it."""
    if isinstance(text, list):
        return [int(t) for t in text] if column.number else list(text)
    return int(text) if column.number else text


def check_system(
    label: str, row: dict[str, object], expected: dict[str, object]
) -> None:
    for column in SYSTEM_COLUMNS:
        got = row.get(column.name)
        want = expected[column.name]
        check(
            f"{label}: {column.sql_type} {column.name} is {want!r}",
            got == want and type(got) is type(want),
            f"got {got!r}",
        )


def main() -> bool:
    pool = isolated_native_pool(2)
    try:
        provision(pool)
        text_sql = ", ".join(f"{c.text_sql} AS {c.name}" for c in SYSTEM_COLUMNS)
        text_sql += ", " + ", ".join(
            # format('%s') is the type's output function; inet's ::text cast
            # adds a /32 its output does not print.
            f"format('%s', {c.name}) AS {c.name}"
            for c in NETWORK_COLUMNS
        )
        text_row = _db_query_dicts(
            pool, f"SELECT {text_sql} FROM {TABLE} WHERE id = 1", []
        )[0]
        expected = {c.name: server_value(c, text_row[c.name]) for c in SYSTEM_COLUMNS}
        check(
            "the server's own text for oid 576463425 is the number",
            expected["o_quote"] == 576463425,
            repr(text_row["o_quote"]),
        )

        select = f"SELECT * FROM {TABLE} WHERE id = 1"
        obj_row = _db_query_dicts(pool, select, [])[0]
        check_system("object path", obj_row, expected)
        json_row = json.loads(_db_query_json(pool, select, ()).decode("utf-8"))[0]
        check_system("_db_query_json", json_row, expected)

        for column in NETWORK_COLUMNS:
            check(
                f"_db_query_json: {column.sql_type} renders {column.json_value!r}",
                json_row[column.name] == column.json_value,
                f"got {json_row[column.name]!r}",
            )
            if column.matches_text:
                check(
                    f"{column.sql_type}: the rendering is the server's text output",
                    column.json_value == text_row[column.name],
                    f"server {text_row[column.name]!r}",
                )
        # The object path's values are the same values.
        obj_checks = (
            ("inet", str(obj_row["ip"]) == "192.0.2.1"),
            ("cidr", str(obj_row["cn"]) == "10.0.0.0/8"),
            (
                "interval",
                obj_row["iv"] == timedelta(days=1, hours=2, minutes=3, seconds=4.5),
            ),
            ("money", obj_row["m"] == Decimal("-0.50")),
            ("macaddr", obj_row["mac"] == "08:00:2b:01:02:03"),
            ("macaddr8", obj_row["mac8"] == "08:00:2b:01:02:03:04:05"),
            ("timetz", obj_row["tz"].isoformat() == "12:00:00-07:00"),
            ("bit", obj_row["b"] == int("1011001101", 2)),
            ("varbit", obj_row["vb"] == 0b101),
            ("pg_lsn", obj_row["lsn"] == "16/B374D848"),
        )
        for name, ok in obj_checks:
            check(
                f"object path: {name} is the value the JSON paths render",
                ok,
                repr(obj_row),
            )
    finally:
        _db_close_pool(pool)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    env = {
        "PYTHONPATH": scripts_dir + (os.pathsep + existing if existing else ""),
        "DATABASE_URL": DB_URL,
        CHILD_ENV: "1",
    }
    with AppRunner(f"{Path(__file__).stem}:app", port=PORT, env=env):
        response = http_get(f"http://127.0.0.1:{PORT}/ra/item/1")
    check(
        "the auto-CRUD route answers 200",
        response.status == 200,
        f"{response.status}: {response.body[:300]!r}",
    )
    if response.status == 200:
        # A select_one route answers the row as one JSON object.
        crud_row = response.expect(200)
        check_system("auto-CRUD", crud_row, expected)
        for column in NETWORK_COLUMNS:
            rendered = field(crud_row, column.name, str)
            check(
                f"auto-CRUD: {column.sql_type} is what _db_query_json renders",
                rendered == json_row[column.name],
                f"auto-CRUD {rendered!r}, query_json {json_row[column.name]!r}",
            )
    return finish()


if __name__ == "__main__":
    run_main(main)
