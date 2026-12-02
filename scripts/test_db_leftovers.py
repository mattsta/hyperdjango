"""The native driver's JSON path, zero-column results, extension registration and encoding changes.

# hyper-test: db_isolated
# hyper-test-isolation: database  # installs pgvector and hstore in schemas of its own

Run: uv run hyper-test db_leftovers
     uv run hyper-test db_leftovers --build=debug

What was wrong
--------------
Five places in ``zig/src/db.zig`` and ``zig/src/pg/`` answered something other
than what the query said.

**A value the JSON path could not render was rendered anyway.** The object path
fails a query whose column it cannot decode; the JSON renderers beside it did
not. ``Vector.decode`` collapsed a truncated payload into dimension 0 and
``writeJson`` rendered that — and a real dimension-0 payload — as ``[]``, a
value pgvector refuses to store. ``_db_query_json`` had no vector arm at all: a
real vector went out as its binary header and floats escaped into a JSON
STRING. Every other malformed scalar on both JSON paths was ``null``.

**A result with no columns** — a NoData statement, ``SELECT FROM t`` — raised
"Failed to intern column keys" on the dict path and "Failed to create JSON keys"
on the JSON path, where the tuple path answers ``[]`` and one ``()`` per row.

**Extension types were found by name.** ``_db_register_vector`` and
``_db_register_hstore`` took the first ``pg_type`` row named ``vector``/``hstore``
in ANY schema, so a decoy registered in place of the extension's type and every
real vector came back as text; and a catalogue read that FAILED was answered as
0, "not installed".

**The statement cache kept column names across a change of client_encoding.**
A statement prepared under LATIN1 kept its LATIN1 column names after ``RESET
client_encoding`` and went on failing on the same connection; the JSON path's
key-fragment cache had no stale-shape check at all, and copied names into the
document without JSON-escaping them.

**A failed column-cache put leaked the reference taken for the cache**, and a
row the tuple/dict loops could not allocate was skipped, answering a result one
row short.

What this proves
----------------
Against a real PostgreSQL through the native pool, under whichever build the run
selected, with no hook into the driver:

* a real pgvector renders on the JSON path as the same floats the object path
  answers; two impostor types made members of the pgvector extension — an empty
  composite (dimension 0 on the wire) and an enum (a length its dimension cannot
  hold) — fail ``_db_query_json`` naming the column and OID, with the object
  path's ``ValueError`` as context, tally one decode failure, and leave the
  connection answering;
* a NoData statement and ``SELECT FROM generate_series(1, 2)``, each run twice,
  answer ``[]`` / two empty rows on the tuple path, the dict path (shared cache
  and registered query) and the JSON path;
* with a ``vector`` and an ``hstore`` domain in a schema created BEFORE the
  extensions (so a lookup by name finds the decoy first — checked), both
  registrations answer the extension's own type and real values decode; inside
  a transaction PostgreSQL has aborted, both registrations RAISE;
* a ``U&"\\00E9"`` alias under LATIN1 fails (as it must), and after ``RESET
  client_encoding`` the SAME SQL on the SAME connection answers and names the
  column ``é`` on the tuple, dict and JSON paths; an alias with a quote and a
  backslash is a JSON key.

The column-cache put failure and the row-allocation failure are not something a
test can arrange against a real server, so those checks read ``db.zig`` itself
and assert the swallowing shapes are gone — a SOURCE-SHAPE assertion, stated as
such.

Reverting any one fix fails its checks: the JSON checks with the vector
rendered as a string and the impostors answered; the zero-column checks with
"Failed to intern column keys" / "Failed to create JSON keys"; the registration
checks with the decoy's OID, the vector as text and 0 from the aborted
transaction; the encoding checks with the stale LATIN1 name; the source checks
with the ``catch {}`` / ``continue`` shapes back.

Measured peak RSS: 70 MB from the run summary — one interpreter, a few pools of
four connections opened one at a time; nothing larger than a two-row result is
built.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_get_last_columns,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_hstore,
    _db_register_query,
    _db_register_vector,
    _metric_registry_write_prometheus,
)

# Imported for its import-time effect: the decode path's pinned classes.
import hyperdjango.database  # noqa: F401
from hyperdjango.native import build_mode, fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Connections this file needs: it is single-threaded, and pg.zig pins one per
#: calling thread — which is what keeps a session setting (client_encoding, an
#: open transaction) on the connection every query below runs on.
POOL_SIZE = 4

#: `int4` as PostgreSQL numbers it.
INT4_OID = 23

#: The metric every decode failure tallies.
COUNTER_NAME = "hyperdjango_native_decode_failures_total"

#: A column alias of `é`, spelled in ASCII so the SQL text itself is the same
#: bytes in any client encoding. Under LATIN1 the server sends it as 0xE9.
E_ACUTE_ALIAS = 'U&"\\00E9"'

#: Where the real extensions live, where the impostor vectors live, and the
#: schema created FIRST whose same-named domains a lookup by name finds.
EXT_SCHEMA = "ext"
IMPOSTOR_SCHEMA = "impostor"
DECOY_SCHEMA = "decoy"

#: The driver source the source-shape checks read.
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"


@dataclass(frozen=True, slots=True)
class Failure:
    """What one refused call raised."""

    raised: BaseException
    message: str


def counter_value() -> int:
    """The decode-failure tally, read out of the native Prometheus exposition."""
    text = _metric_registry_write_prometheus().decode("utf-8")
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        name, _, value = line.partition(" ")
        if name == COUNTER_NAME:
            return int(float(value))
    return 0


def refuse(fn: Callable[..., object], *args: object) -> Failure | None:
    """Run a call that must fail, and answer what it raised."""
    try:
        fn(*args)
    except BaseException as exc:  # noqa: BLE001 — the raised type IS the assertion
        return Failure(raised=exc, message=str(exc))
    return None


def outcome(call: Callable[[], object]) -> str:
    """What a call answered, as its repr — or what it raised, spelled so."""
    try:
        return repr(call())
    except (RuntimeError, ValueError) as exc:
        return f"raised {type(exc).__name__}: {exc}"


def one_value(handle: int, sql: str) -> int:
    """The single integer a catalogue query answers."""
    rows = _db_query(handle, sql, ())
    return int(rows[0][0])


def type_oid(handle: int, qualified: str) -> int:
    """The OID of a schema-qualified type, looked up when the query RUNS.

    ``to_regtype`` rather than a ``'x'::regtype`` literal: the literal is
    resolved when the statement is prepared, and the driver's statement cache
    would answer a type dropped and re-created under the same name with the
    old one's OID.
    """
    return one_value(handle, f"SELECT to_regtype('{qualified}')::oid::integer")


def check_connection_answers(handle: int, where: str) -> None:
    """Nothing is left pending, and the thread's connection is not mid-query."""
    check(f"{where}: no exception in flight", sys.exc_info() == (None, None, None))
    check(
        f"{where}: the JSON codec still answers",
        fast_json_dumps({"a": 1}) == b'{"a":1}',
    )
    busy = refuse(_db_query, handle, "SELECT 42", ())
    check(
        f"{where}: the same connection still answers",
        busy is None,
        "" if busy is None else f"{type(busy.raised).__name__}: {busy.message}",
    )


def with_pool(run: Callable[[int], None]) -> None:
    """Run checks on a fresh pool, closed afterwards."""
    handle = isolated_native_pool(POOL_SIZE)
    try:
        run(handle)
    finally:
        _db_close_pool(handle)


# ── extension registration ───────────────────────────────────────────────────


def check_registration(handle: int) -> None:
    """The extension's own type is registered, never a same-named decoy."""
    # The decoys first, so their schema's OID — and so their pg_type rows in the
    # (typname, typnamespace) index a lookup by name reads — sort before the
    # extensions' own.
    _db_query(handle, f"CREATE SCHEMA {DECOY_SCHEMA}", ())
    _db_query(handle, f"CREATE DOMAIN {DECOY_SCHEMA}.vector AS integer", ())
    _db_query(handle, f"CREATE DOMAIN {DECOY_SCHEMA}.hstore AS text", ())
    _db_query(handle, f"CREATE SCHEMA {EXT_SCHEMA}", ())
    _db_query(handle, f"CREATE EXTENSION vector SCHEMA {EXT_SCHEMA}", ())
    _db_query(handle, f"CREATE EXTENSION hstore SCHEMA {EXT_SCHEMA}", ())

    for type_name, register, sample, decoded in (
        ("vector", _db_register_vector, "'[1,2]'", [1.0, 2.0]),
        ("hstore", _db_register_hstore, "'a=>1'", {"a": "1"}),
    ):
        real = type_oid(handle, f"{EXT_SCHEMA}.{type_name}")
        decoy = type_oid(handle, f"{DECOY_SCHEMA}.{type_name}")
        by_name = one_value(
            handle,
            f"SELECT oid::integer FROM pg_type WHERE typname = '{type_name}' LIMIT 1",
        )
        check(
            f"{type_name}: the forcing route is in place (a lookup by name finds the decoy)",
            by_name == decoy,
            f"by name {by_name}, decoy {decoy}, real {real}",
        )
        oid = register(handle)
        check(
            f"{type_name}: registered the extension's own type",
            oid == real,
            f"registered {oid}, extension's {real}, decoy {decoy}",
        )
        rows = _db_query(handle, f"SELECT {sample}::{EXT_SCHEMA}.{type_name} AS v", ())
        check(
            f"{type_name}: a real value decodes",
            rows == [(decoded,)],
            repr(rows),
        )
    check_connection_answers(handle, "registration")


def check_registration_failure(handle: int) -> None:
    """A catalogue read that fails raises; it is never answered as 'not installed'."""
    _db_query(handle, "BEGIN", ())
    aborted = refuse(_db_query, handle, "SELECT 1/0", ())
    check("the transaction is aborted (forcing route in place)", aborted is not None)
    for name, register in (
        ("register_vector", _db_register_vector),
        ("register_hstore", _db_register_hstore),
    ):
        try:
            answered: int | None = register(handle)
            failure = None
        except RuntimeError as exc:
            answered = None
            failure = exc
        check(
            f"{name}: a failed catalogue read raises instead of answering",
            failure is not None,
            f"answered {answered!r}",
        )
        if failure is not None:
            check(
                f"{name}: the raise names the function",
                name in str(failure),
                str(failure),
            )
    _db_query(handle, "ROLLBACK", ())
    rows = _db_query(handle, f"SELECT '[3]'::{EXT_SCHEMA}.vector AS v", ())
    check("the registration survives the failed read", rows == [([3.0],)], repr(rows))
    check_connection_answers(handle, "registration failure")


# ── the JSON path ────────────────────────────────────────────────────────────


def check_json_vector(handle: int) -> None:
    """A real vector renders as the same floats the object path answers."""
    for literal in ("'[1,2.5]'", "'[0.1,-3,1e-7]'"):
        sql = f"SELECT {literal}::{EXT_SCHEMA}.vector AS v"
        objects = _db_query(handle, sql, ())
        raw = refuse(_db_query_json, handle, sql, ())
        check(
            f"json vector {literal}: answers",
            raw is None,
            "" if raw is None else f"{type(raw.raised).__name__}: {raw.message}",
        )
        if raw is not None:
            continue
        document = json.loads(_db_query_json(handle, sql, ()))
        check(
            f"json vector {literal}: the object path's floats, as a JSON array",
            document == [{"v": objects[0][0]}],
            f"json {document!r}, objects {objects!r}",
        )


def check_json_malformed_vector(
    handle: int, where: str, definition: str, value: str, reason: str
) -> None:
    """An impostor the extension owns sends a payload that is not a vector."""
    _db_query(handle, f"CREATE SCHEMA IF NOT EXISTS {IMPOSTOR_SCHEMA}", ())
    _db_query(handle, f"CREATE TYPE {IMPOSTOR_SCHEMA}.vector AS {definition}", ())
    _db_query(handle, f"ALTER EXTENSION vector DROP TYPE {EXT_SCHEMA}.vector", ())
    _db_query(handle, f"ALTER EXTENSION vector ADD TYPE {IMPOSTOR_SCHEMA}.vector", ())
    try:
        oid = _db_register_vector(handle)
        impostor = type_oid(handle, f"{IMPOSTOR_SCHEMA}.vector")
        check(
            f"{where}: the impostor is registered as the vector type",
            oid == impostor,
            f"registered {oid}, impostor {impostor}",
        )
        before = counter_value()
        failure = refuse(
            _db_query_json, handle, f"SELECT {value}::{IMPOSTOR_SCHEMA}.vector AS v", ()
        )
        if failure is None:
            check(f"{where}: the JSON query failed instead of answering", False)
        else:
            check(
                f"{where}: raised the driver's RuntimeError",
                type(failure.raised) is RuntimeError,
                f"{type(failure.raised).__name__}: {failure.message}",
            )
            check(
                f"{where}: names the column and its type",
                "result column 0 (v)" in failure.message
                and f"OID {oid}" in failure.message,
                failure.message,
            )
            context = failure.raised.__context__
            check(
                f"{where}: the decoder says why",
                isinstance(context, ValueError) and reason in str(context),
                repr(context),
            )
            check(f"{where}: one failure tallied", counter_value() == before + 1)
        check_connection_answers(handle, where)
    finally:
        _db_query(
            handle, f"ALTER EXTENSION vector DROP TYPE {IMPOSTOR_SCHEMA}.vector", ()
        )
        _db_query(handle, f"ALTER EXTENSION vector ADD TYPE {EXT_SCHEMA}.vector", ())
        _db_query(handle, f"DROP TYPE {IMPOSTOR_SCHEMA}.vector", ())
        _db_register_vector(handle)


def check_json_path(handle: int) -> None:
    """Real vectors render; malformed ones fail the query."""
    check_json_vector(handle)
    check_json_malformed_vector(
        handle, "json zero dimension", "()", "ROW()", "dimension 0"
    )
    check_json_malformed_vector(
        handle, "json wrong length", "ENUM ('abcd')", "'abcd'", "not the"
    )
    check_json_vector(handle)


# ── zero-column results ──────────────────────────────────────────────────────


def check_zero_columns(handle: int) -> None:
    """No columns is an answer on every path, not a failure."""
    for sql, rows in (
        ("SET client_min_messages TO 'warning'", 0),
        ("SELECT FROM generate_series(1, 2)", 2),
    ):
        query_handle = _db_register_query(sql)
        for run in ("first run", "cached run"):
            where = f"{sql!r}, {run}"
            tuples = outcome(lambda: _db_query(handle, sql, ()))  # noqa: B023 — called at once
            dicts = outcome(lambda: _db_query_dicts(handle, sql, ()))  # noqa: B023 — called at once
            registered = outcome(
                lambda: _db_query_dicts(handle, sql, (), query_handle)  # noqa: B023 — called at once
            )
            document = outcome(lambda: json.loads(_db_query_json(handle, sql, ())))  # noqa: B023 — called at once
            check(f"{where}: tuple path", tuples == repr([()] * rows), tuples)
            check(f"{where}: dict path", dicts == repr([{}] * rows), dicts)
            check(
                f"{where}: registered dict path",
                registered == repr([{}] * rows),
                registered,
            )
            check(f"{where}: json path", document == repr([{}] * rows), document)
    check_connection_answers(handle, "zero columns")


# ── client_encoding changes ──────────────────────────────────────────────────


def check_encoding_change(
    path: str, run_path: Callable[[int, str], object], expected: str, value: int
) -> None:
    """Fail under LATIN1, reset, and the same SQL on the same connection answers."""
    sql = f"SELECT {value} AS {E_ACUTE_ALIAS}"

    def run(handle: int) -> None:
        _db_query(handle, "SET client_encoding TO 'LATIN1'", ())
        latin1 = refuse(run_path, handle, sql)
        check(
            f"{path}: under LATIN1 the alias cannot be named (forcing route in place)",
            latin1 is not None,
        )
        _db_query(handle, "RESET client_encoding", ())
        encoding = _db_query(handle, "SHOW client_encoding", ())
        check(
            f"{path}: the session is UTF8 again",
            encoding == [("UTF8",)],
            repr(encoding),
        )
        answer = outcome(lambda: run_path(handle, sql))
        check(
            f"{path}: after RESET the same SQL answers on the same connection",
            answer == expected,
            answer,
        )
        check_connection_answers(handle, f"{path} after RESET")

    with_pool(run)


def tuple_with_columns(
    handle: int, sql: str
) -> tuple[list[tuple[int, ...]], tuple[tuple[str, int], ...]]:
    """The tuple path's rows and the column description built for them."""
    rows = _db_query(handle, sql, ())
    return rows, _db_get_last_columns()


def json_document(handle: int, sql: str) -> object:
    """The JSON path's document, which must be UTF-8 JSON."""
    return json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))


def check_encoding_changes() -> None:
    """Each path on its own pool, each with SQL text of its own."""
    check_encoding_change(
        "tuple path", tuple_with_columns, repr(([(5,)], (("é", INT4_OID),))), 5
    )
    check_encoding_change(
        "dict path",
        lambda h, s: _db_query_dicts(h, s, ()),
        repr([{"é": 6}]),
        6,
    )
    check_encoding_change("json path", json_document, repr([{"é": 7}]), 7)


def check_json_key_escaping(handle: int) -> None:
    """A column alias holding a quote or a backslash is still a JSON key."""
    sql = 'SELECT 1 AS "a""b", 2 AS "c\\d"'
    document = outcome(lambda: json_document(handle, sql))
    check(
        "json keys are escaped",
        document == repr([{'a"b': 1, "c\\d": 2}]),
        document,
    )


# ── the source-shape checks ──────────────────────────────────────────────────


def function_body(source: str, signature: str) -> str:
    """The text of one top-level Zig function: from its signature to the next."""
    start = source.index(signature)
    end = source.find("\npub fn ", start + len(signature))
    return source[start : end if end != -1 else len(source)]


def check_source_shapes() -> None:
    """SOURCE-SHAPE assertions: failures no test can force against a real server."""
    source = DB_ZIG.read_text(encoding="utf-8")
    check(
        "source: no column-cache put swallows its failure (the cache's reference would leak)",
        "cache.put(sql_hash, py_cols) catch {}" not in source,
    )
    check(
        "source: both column-cache puts hand the cache's reference back on failure",
        source.count("cache.put(sql_hash, py_cols) catch c.Py_DecRef(py_cols);") == 2,
    )
    for signature in ("pub fn db_query(", "pub fn db_query_dicts("):
        body = function_body(source, signature)
        check(
            f"source: {signature} does not skip a row it could not allocate",
            "orelse continue;" not in body,
        )
        check(
            f"source: {signature} does not skip a row the row buffer could not hold",
            "c.Py_DecRef(py_tuple);\n            continue;" not in body
            and "c.Py_DecRef(py_dict);\n            continue;" not in body,
        )


def main() -> bool:
    print(f"native build: {build_mode}")
    check_source_shapes()
    handle = isolated_native_pool(POOL_SIZE)
    try:
        check_registration(handle)
        check_registration_failure(handle)
        check_json_path(handle)
        check_zero_columns(handle)
        check_json_key_escaping(handle)
        check_connection_answers(handle, "after every check")
    finally:
        _db_close_pool(handle)
    check_encoding_changes()
    return finish()


if __name__ == "__main__":
    run_main(main)
