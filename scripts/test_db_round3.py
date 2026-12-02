"""The native driver's tsquery text, and the auto-CRUD routes' SQL, insert values and encodings.

# hyper-test: e2e
# hyper-test-isolation: database  # the second database's default client_encoding is altered
# hyper-test-databases: latin1

Run: uv run hyper-test db_round3

What was wrong
--------------
**tsquery text was not PostgreSQL's.** The server sends a tsquery as its nodes
in stored order: an operator, then its RIGHT operand, then its LEFT. The
renderer in ``zig/src/pg/types/tsearch.zig`` printed the first operand it read
as the left one, never parenthesised, spelled every phrase distance ``<->`` and
copied a lexeme's quotes and backslashes as they were. ``'a' <3> 'b'`` came back
as ``'b' <-> 'a'`` — a different query — on the object path, the JSON path and
every auto-CRUD route that returned one.

**A ``select_list`` route with the default arguments failed every request.**
``add_db_route`` defaulted ``pk_column`` to ``"id"``, and the native builder
chose its SELECT by whether a key column was given, not by the op: the route
held ``SELECT * FROM t WHERE id = $1`` and bound the page's limit and offset to
it. It now chooses by op, and arguments that contradict the op (a key on a
list, no key on a row op, no columns on an insert) are refused when the route
is registered, in Python and in the native entry point.

**An insert bound ``""`` for a value it did not render.** A JSON number too
large for i64 and any array or object became the empty string, and so did an
integer or float whose text could not be allocated (never freed when it could).
The number now binds its own text, an array or object is a 400, and an
allocation failure is a 500 — never a row the caller did not send.

**Auto-CRUD rows were not checked under a non-UTF8 session.** ``_db_query_json``
refuses a rendered value that is not UTF-8 when the session's
``client_encoding`` is not UTF8; the auto-CRUD row writer did not, and a LATIN1
``text`` value fell through to the hex fallback and was answered 200 as the
string ``"\\x636166e9"``. It now fails the request naming the column.

What the test proves
--------------------
For a corpus of tsqueries, the object path's str and the JSON path's string
are byte-for-byte the server's own ``q::text``, and so is an auto-CRUD custom
query's. A default ``select_list`` route answers its page; contradictory routes
are refused at registration. A 30-digit integer is inserted exactly; an array
value is a 400 and inserts nothing. On a database whose sessions are LATIN1, an
auto-CRUD row holding non-ASCII text is a 500 naming its column while an ASCII
row still answers 200.

The two native mechanisms no server can be made to exhibit — a prepared-
statement name counter past 2**32 and an hstore payload cut off mid-pair — are
Zig unit tests in ``zig/src/db.zig`` beside the code.

Measured peak RSS: 125 MB from the run summary — one interpreter, a two-connection
native pool per database and a native server at a time; the largest input is
the twenty-one-query UNION, a few KB.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_add_route,
    _db_close_pool,
    _db_query,
    _db_query_json,
)

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get, http_post  # noqa: E402
from hyperdjango.testkit.isolation import database_name  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["db_round3"]
LATIN1_PORT = TEST_PORTS["db_round3_latin1"]
DB_URL = isolated_database_url()
LATIN1_URL = isolated_database_url(alias="latin1")

ITEMS_TABLE = "r3_items"
ITEMS_ROWS = 3
NUMS_TABLE = "r3_nums"
TEXT_TABLE = "r3_text"
BIG_INTEGER = 123456789012345678901234567890


def tsquery_literal(text: str) -> str:
    """``text`` as an SQL string literal cast to tsquery."""
    return "'" + text.replace("'", "''") + "'::tsquery"


#: tsquery INPUT texts: operator order, every priority pairing, phrase
#: distances, weights and prefix, and lexemes holding a quote and a backslash.
TSQUERY_INPUTS = (
    "a & b",
    "a | b & c",
    "(a | b) & c",
    "!(a | b)",
    "!a & !b | c",
    "!!a",
    "a <-> b",
    "a <3> b",
    "a <0> b",
    "a <-> (b <-> c)",
    "(a <-> b) <-> c",
    "(a | b) <-> c",
    "a <2> (b & c)",
    "a & (b | (c & !d)) <2> e",
    "fat & rat & !(cat | dog)",
    "a:*AB & b:C | c:D & d:A",
    "'it''s' & 'x'",
    "'a\\\\b' | c",
)

#: SQL expressions yielding a tsquery: the casts above plus what the parsers
#: build.
TSQUERY_EXPRESSIONS = tuple(tsquery_literal(t) for t in TSQUERY_INPUTS) + (
    "phraseto_tsquery('english', 'the quick brown fox')",
    "to_tsquery('english', 'supernovae:*A & !(stars <2> galaxy)')",
    "websearch_to_tsquery('english', '\"sad cat\" or fat -rat')",
)

SERVED_SQL = " UNION ALL ".join(
    f"SELECT {i} AS i, {expr} AS q, ({expr})::text AS t"
    for i, expr in enumerate(TSQUERY_EXPRESSIONS)
)


# ── the served fixtures ──────────────────────────────────────────────────────

app = HyperApp(title="DbRound3Fixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {ITEMS_TABLE}")
    await db.execute(f"CREATE TABLE {ITEMS_TABLE} (id int primary key, label text)")
    await db.execute(
        f"INSERT INTO {ITEMS_TABLE} (id, label) "
        f"SELECT g, 'item ' || g FROM generate_series(1, {ITEMS_ROWS}) AS g"
    )
    await db.execute(f"DROP TABLE IF EXISTS {NUMS_TABLE}")
    await db.execute(f"CREATE TABLE {NUMS_TABLE} (id int primary key, n numeric)")


# The defaults: no key column, no key parameter.
app.add_db_route("GET", "/items", table=ITEMS_TABLE, op="select_list")
app.add_db_route("POST", "/nums", table=NUMS_TABLE, op="insert", columns="id,n")
app.add_db_route("GET", "/nums/{id}", table=NUMS_TABLE, op="select_one")
app.add_db_route(
    "GET", "/tsquery", table=SERVED_SQL, op="custom_query", pk_column="", pk_param=""
)

latin1_app = HyperApp(title="DbRound3Latin1Fixture", database=LATIN1_URL)
latin1_app.add_db_route("GET", "/text/{id}", table=TEXT_TABLE, op="select_one")
latin1_app.add_db_route("GET", "/text", table=TEXT_TABLE, op="select_list")


def url(port: int, path: str) -> str:
    return f"http://127.0.0.1:{port}{path}"


# ── tsquery text ─────────────────────────────────────────────────────────────


def check_tsquery_text(handle: int) -> None:
    """Object path and JSON path each answer the server's own ``q::text``."""
    for expr in TSQUERY_EXPRESSIONS:
        sql = f"SELECT {expr} AS q, ({expr})::text AS t"
        ((obj_q, server_text),) = _db_query(handle, sql, ())
        check(
            f"object path: {expr}",
            obj_q == server_text,
            f"{obj_q!r} != {server_text!r}",
        )
        (doc,) = json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))
        check(
            f"JSON path: {expr}",
            doc["q"] == doc["t"] == server_text,
            f"{doc['q']!r} != {server_text!r}",
        )


def check_served_tsquery() -> None:
    """An auto-CRUD custom query renders every tsquery as the server does."""
    response = http_get(url(PORT, "/tsquery"))
    check("tsquery route: 200", response.status == 200, str(response.status))
    rows = response.json if response.status == 200 else []
    check(
        "tsquery route: every row",
        len(rows) == len(TSQUERY_EXPRESSIONS),
        f"{len(rows)} rows",
    )
    wrong = [row for row in rows if row["q"] != row["t"]]
    check("tsquery route: each q is the server's q::text", not wrong, repr(wrong))


# ── route registration ───────────────────────────────────────────────────────


def refused(label: str, register: Callable[[], None]) -> None:
    """``register()`` raises ValueError at registration."""
    try:
        register()
        outcome = "registered"
    except ValueError as exc:
        outcome = f"ValueError: {exc}"
    check(label, outcome.startswith("ValueError"), outcome)


def check_registration() -> None:
    probe = HyperApp(title="DbRound3Probe")
    refused(
        "select_list with a pk_column is refused",
        lambda: probe.add_db_route(
            "GET", "/p", table=ITEMS_TABLE, op="select_list", pk_column="id"
        ),
    )
    refused(
        "select_list with a pk_param is refused",
        lambda: probe.add_db_route(
            "GET", "/p", table=ITEMS_TABLE, op="select_list", pk_param="id"
        ),
    )
    refused(
        "select_one with no key column is refused",
        lambda: probe.add_db_route(
            "GET", "/p/{id}", table=ITEMS_TABLE, op="select_one", pk_column=""
        ),
    )
    refused(
        "insert with no columns is refused",
        lambda: probe.add_db_route("POST", "/p", table=ITEMS_TABLE, op="insert"),
    )
    refused(
        "an unknown op is refused",
        lambda: probe.add_db_route("GET", "/p", table=ITEMS_TABLE, op="select_all"),
    )
    check(
        "the refused routes left nothing registered",
        probe._db_routes == [],
        repr(probe._db_routes),
    )
    refused(
        "native entry point: select_list with a pk column is refused",
        lambda: _db_add_route(
            "GET", "/native-list", "select_list", ITEMS_TABLE, "id", "", "", -1
        ),
    )
    refused(
        "native entry point: delete with no key column is refused",
        lambda: _db_add_route(
            "DELETE", "/native-del/{id}", "delete", ITEMS_TABLE, "", "id", "", -1
        ),
    )


def check_default_list_route() -> None:
    response = http_get(url(PORT, "/items?limit=10&offset=0"))
    check(
        "default select_list: 200, not a 500 from the select-one SQL",
        response.status == 200,
        f"{response.status} {response.body[:200]!r}",
    )
    rows = response.json if response.status == 200 else []
    check(
        "default select_list: the page's rows",
        [row["id"] for row in rows] == list(range(1, ITEMS_ROWS + 1)),
        repr(rows),
    )


# ── insert values ────────────────────────────────────────────────────────────


def check_insert_values() -> None:
    response = http_post(url(PORT, "/nums"), {"id": 1, "n": BIG_INTEGER})
    check(
        "a 30-digit integer inserts",
        response.status == 201,
        f"{response.status} {response.body[:200]!r}",
    )
    stored = http_get(url(PORT, "/nums/1"))
    check(
        "the row holds the integer exactly",
        field(stored.expect(200), "n", str) == str(BIG_INTEGER),
        f"{stored.status} {stored.body[:200]!r}",
    )
    response = http_post(url(PORT, "/nums"), {"id": 2, "n": [1, 2]})
    check(
        "an array value is a 400",
        response.status == 400,
        f"{response.status} {response.body[:200]!r}",
    )
    check(
        "the refusal is the unified error body",
        field(response.expect(400), "status", int) == 400,
        response.body[:200],
    )
    stored = http_get(url(PORT, "/nums/2"))
    check("the refused insert wrote no row", stored.status == 404, str(stored.status))


# ── encodings ────────────────────────────────────────────────────────────────


def seed_latin1_database() -> None:
    """A text table, then every NEW session on the database is LATIN1."""
    handle = isolated_native_pool(2, alias="latin1")
    try:
        _db_query(handle, f"DROP TABLE IF EXISTS {TEXT_TABLE}", ())
        _db_query(handle, f"CREATE TABLE {TEXT_TABLE} (id int primary key, t text)", ())
        _db_query(
            handle,
            f"INSERT INTO {TEXT_TABLE} (id, t) VALUES (1, 'plain'), (2, U&'caf\\00E9')",
            (),
        )
        name = database_name(LATIN1_URL)
        _db_query(
            handle, f"ALTER DATABASE \"{name}\" SET client_encoding TO 'LATIN1'", ()
        )
    finally:
        _db_close_pool(handle)


def check_latin1_routes() -> None:
    plain = http_get(url(LATIN1_PORT, "/text/1"))
    check(
        "LATIN1: an ASCII row still answers 200",
        plain.status == 200 and plain.json == {"id": 1, "t": "plain"},
        f"{plain.status} {plain.body[:200]!r}",
    )
    for path in ("/text/2", "/text?limit=10&offset=0"):
        response = http_get(url(LATIN1_PORT, path))
        check(
            f"LATIN1 {path}: non-UTF-8 text is a 500, not a hex string",
            response.status == 500,
            f"{response.status} {response.body[:200]!r}",
        )
        check(
            f"LATIN1 {path}: the refusal names the column",
            "Failed to decode result column 1" in response.body,
            response.body[:200],
        )


def main() -> bool:
    check_registration()
    handle = isolated_native_pool(2)
    try:
        check_tsquery_text(handle)
    finally:
        _db_close_pool(handle)
    seed_latin1_database()

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL}
    with AppRunner(f"{module}:app", port=PORT, env=env):
        check_default_list_route()
        check_insert_values()
        check_served_tsquery()
    latin1_env = {"PYTHONPATH": pythonpath, "DATABASE_URL": LATIN1_URL}
    with AppRunner(f"{module}:latin1_app", port=LATIN1_PORT, env=latin1_env):
        check_latin1_routes()
    return finish()


if __name__ == "__main__":
    run_main(main)
