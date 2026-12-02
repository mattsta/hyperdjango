"""A column whose name or value the driver cannot build fails the query.

# hyper-test: db_isolated
# hyper-test-isolation: database  # defines a type named `vector` and installs pgvector

Run: uv run hyper-test column_metadata_failure
     uv run hyper-test column_metadata_failure --build=debug

What was wrong
--------------
Two places in ``db.zig`` still answered a failure as ``None`` after the row
decoders stopped doing so.

**The column metadata.** The ``(name, oid)`` pairs ``_db_get_last_columns``
answers — what ``cursor.description`` is built from — were built as
``newString(name) orelse None`` and ``PyTuple_Pack(...) orelse None``. A column
name that is not UTF-8 (a session whose ``client_encoding`` is LATIN1 sends
``é`` as the single byte 0xE9) cannot become a Python string, so the pair became
``(None, oid)``, the ``UnicodeDecodeError`` stayed pending behind it, and the
list was CACHED under the SQL text. Three failures followed from one:

* the failing query raised a bare ``UnicodeDecodeError`` from the trailing
  sweep, naming no column, instead of the driver's error;
* ``_db_get_last_columns()`` then answered a pair whose name is ``None``;
* the poisoned cache entry outlived the session: the SAME SQL run later on a
  healthy UTF-8 session read the cached ``None`` name, tripped a ``TypeError``
  in the stale-shape check, and failed a query that had nothing wrong with it.

The dict path's interned keys replaced the pending exception with a bare
"Failed to intern column keys" and returned without reading the result, which
left the thread's connection mid-query; the JSON path swallowed the failure and
answered its bytes with the exception still set, which CPython reports as a
``SystemError``.

**The pgvector decoder** answered a ``vector`` whose payload is not one — a
dimension of zero, or a length that is not exactly the 4-byte header plus four
bytes per dimension — as ``None``, which reads exactly like SQL NULL.

What the fix is
---------------
Column metadata is built through one helper, and a pair or key that cannot be
built raises through ``raiseColumnMetadataFailure``: the query fails with the
driver's error naming the column's position and type OID, the failed call's
exception kept as ``__context__``, tallied on
``hyperdjango_native_decode_failures_total``. Nothing is cached, the result is
drained so the connection stays idle, and ``last_columns`` is cleared.

The vector decision: pgvector has no zero-dimension vector — ``'[]'::vector`` is
refused by the server, and the ORM's bind path writes an empty list as ``'[]'``,
so no write can store one. The decoder agrees with the write side: a zero
dimension, or a payload of the wrong length, is a decode FAILURE (neither
``None`` nor ``[]``).

What this proves
----------------
Against a real PostgreSQL, through the native pool, under whichever build the
run selected. No hook: a LATIN1 session and a ``U&"\\00E9"`` alias make the
server send a column name that is not UTF-8, and a type named ``vector`` that
is not pgvector — an empty composite (binary form: four zero bytes, dimension
0) and an enum (binary form: its label, a dimension its length cannot hold) —
registered as the vector OID makes the server send each malformed payload.
The driver registers the ``vector`` type the pgvector extension OWNS, so each
impostor is made a member of the extension (``ALTER EXTENSION vector ADD
TYPE``) in place of the real one for as long as its check runs.

Reverting the fix fails the metadata checks (a ``UnicodeDecodeError`` or
``SystemError`` in place of the driver's error, a ``None`` name from
``_db_get_last_columns``, the healthy re-run failing on the poisoned cache with
a ``TypeError``, both dict paths losing the context and leaving the connection
busy for the next query) and the vector checks (``None`` answered for both
malformed payloads): 23 checks.

One more check covers the statement cache under all of this: a statement that
returns nothing, run twice on one connection, describes no columns both times.
The cached description of such a statement used to be the connection's shared
result state, whose capacity was read back as its column count; with that
reverted the second run describes a list of phantom ``('', 0)`` columns in
ReleaseFast, and the Debug build aborts building their names.

Measured peak RSS: 72 MB from the run summary — one interpreter, a few pools of
four connections opened one at a time;
nothing larger than a one-row result is built.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_get_last_columns,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_query,
    _db_register_vector,
    _metric_registry_write_prometheus,
)

# Imported for its import-time effect: the decode path's pinned classes.
import hyperdjango.database  # noqa: F401
from hyperdjango.models import _format_vector
from hyperdjango.native import build_mode, fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Connections this file needs: it is single-threaded, and pg.zig pins one per
#: calling thread — which is what keeps the session's client_encoding on the
#: connection every query below runs on.
POOL_SIZE = 4

#: `int4` as PostgreSQL numbers it: every forced-name column below is one.
INT4_OID = 23

#: The metric both failure paths tally.
COUNTER_NAME = "hyperdjango_native_decode_failures_total"

#: A column alias of `é`, spelled in ASCII so the SQL text itself is the same
#: bytes in any client encoding. Under LATIN1 the server sends it as 0xE9.
E_ACUTE_ALIAS = 'U&"\\00E9"'


@dataclass(frozen=True, slots=True)
class Failure:
    """What one refused query answered."""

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


def refuse(fn, *args: object) -> Failure | None:
    """Run a call that must fail, and answer what it raised."""
    try:
        fn(*args)
    except BaseException as exc:  # noqa: BLE001 — the raised type IS the assertion
        return Failure(raised=exc, message=str(exc))
    return None


def check_no_stale_exception(handle: int, where: str) -> None:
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


def check_session_encoding(handle: int, where: str, expected: str) -> None:
    """The forcing route is in place: this thread's session sends `expected`."""
    try:
        rows = _db_query(handle, "SHOW client_encoding", ())
    except RuntimeError as exc:
        rows = [(f"refused: {exc}",)]
    check(
        f"{where}: the session's client_encoding is {expected}",
        rows == [(expected,)],
        repr(rows),
    )


def check_metadata_failure(
    failure: Failure | None, where: str, before: int, *, cause: type[BaseException]
) -> None:
    """The driver's error, naming the column by position and type, with a cause."""
    if failure is None:
        check(f"{where}: the query failed instead of answering", False)
        return
    check(
        f"{where}: raised the driver's RuntimeError",
        type(failure.raised) is RuntimeError,
        f"{type(failure.raised).__name__}: {failure.message}",
    )
    check(
        f"{where}: names the column position",
        "result column 0" in failure.message,
        failure.message,
    )
    check(
        f"{where}: names the type OID",
        f"OID {INT4_OID}" in failure.message,
        failure.message,
    )
    context = failure.raised.__context__
    check(
        f"{where}: the failed call's exception is the context",
        isinstance(context, cause),
        repr(context),
    )
    check(f"{where}: one failure tallied", counter_value() == before + 1)


def check_tuple_path(handle: int, sql: str) -> None:
    """The list[tuple] path, and the `(name, oid)` list cursor.description reads."""
    check_session_encoding(handle, "tuple path", "LATIN1")
    before = counter_value()
    failure = refuse(_db_query, handle, sql, ())
    check_metadata_failure(failure, "tuple path", before, cause=UnicodeDecodeError)
    columns = _db_get_last_columns()
    check(
        "tuple path: no column is described by a None name",
        all(name is not None for name, _oid in columns),
        repr(columns),
    )
    check_no_stale_exception(handle, "tuple path")


def check_dict_path(handle: int, sql: str) -> None:
    """The list[dict] path through the shared locked key cache."""
    check_session_encoding(handle, "dict path", "LATIN1")
    before = counter_value()
    failure = refuse(_db_query_dicts, handle, sql, ())
    check_metadata_failure(failure, "dict path", before, cause=UnicodeDecodeError)
    check_no_stale_exception(handle, "dict path")


def check_registered_dict_path(handle: int, sql: str, query_handle: int) -> None:
    """The list[dict] path through a registered query's lock-free keys."""
    check_session_encoding(handle, "registered dict path", "LATIN1")
    before = counter_value()
    failure = refuse(_db_query_dicts, handle, sql, (), query_handle)
    check_metadata_failure(
        failure, "registered dict path", before, cause=UnicodeDecodeError
    )
    check_no_stale_exception(handle, "registered dict path")


def check_json_path(handle: int, sql: str) -> None:
    """The JSON path fails too, rather than answering with an exception set."""
    check_session_encoding(handle, "json path", "LATIN1")
    before = counter_value()
    failure = refuse(_db_query_json, handle, sql, ())
    check_metadata_failure(failure, "json path", before, cause=UnicodeDecodeError)
    check_no_stale_exception(handle, "json path")


def check_nothing_poisoned(
    handle: int, tuple_sql: str, dict_sql: str, reg_sql: str, query_handle: int
) -> None:
    """The same SQL on a fresh UTF-8 session answers, and describes its column truly.

    With the metadata swallowed, the failing run cached ``(None, 23)`` under
    ``tuple_sql`` — a process-wide cache keyed by the SQL text, which outlives
    the pool the failure happened on; this re-run read that entry, raised
    ``TypeError`` from the name comparison and failed a healthy query.

    ``handle`` is a NEW pool: a connection keeps the column names of a statement
    it prepared, so resetting the old session's encoding would still describe
    the column in LATIN1.
    """
    check_session_encoding(handle, "after reset", "UTF8")
    before = counter_value()
    rows = refuse(_db_query, handle, tuple_sql, ())
    check(
        "after reset: the same tuple SQL answers",
        rows is None,
        "" if rows is None else f"{type(rows.raised).__name__}: {rows.message}",
    )
    if rows is None:
        check(
            "after reset: the rows are right",
            _db_query(handle, tuple_sql, ()) == [(1,)],
        )
        columns = _db_get_last_columns()
        check(
            "after reset: the column is described by its real name",
            columns == (("é", INT4_OID),),
            repr(columns),
        )
    dicts = _db_query_dicts(handle, dict_sql, ())
    check("after reset: the dict SQL answers", dicts == [{"é": 2}], repr(dicts))
    reg = _db_query_dicts(handle, reg_sql, (), query_handle)
    check("after reset: the registered SQL answers", reg == [{"é": 3}], repr(reg))
    check("after reset: nothing tallied", counter_value() == before)
    check_no_stale_exception(handle, "after reset")


def on_latin1(run: Callable[[int], None]) -> None:
    """Run one path's checks on a fresh pool whose session sends LATIN1."""
    handle = isolated_native_pool(POOL_SIZE)
    try:
        _db_query(handle, "SET client_encoding TO 'LATIN1'", ())
        run(handle)
    finally:
        _db_close_pool(handle)


def check_column_metadata() -> None:
    """Every path's failure on a LATIN1 session, then the same SQL on a UTF-8 one."""
    tuple_sql = f"SELECT 1 AS {E_ACUTE_ALIAS}"
    dict_sql = f"SELECT 2 AS {E_ACUTE_ALIAS}"
    reg_sql = f"SELECT 3 AS {E_ACUTE_ALIAS}"
    json_sql = f"SELECT 4 AS {E_ACUTE_ALIAS}"
    query_handle = _db_register_query(reg_sql)
    check("the query registry handed out a handle", query_handle >= 0)
    # Each path on its own LATIN1 pool: a path that leaves its connection
    # mid-query must fail its own checks, not every path after it.
    on_latin1(lambda h: check_tuple_path(h, tuple_sql))
    on_latin1(lambda h: check_dict_path(h, dict_sql))
    on_latin1(lambda h: check_registered_dict_path(h, reg_sql, query_handle))
    on_latin1(lambda h: check_json_path(h, json_sql))
    utf8 = isolated_native_pool(POOL_SIZE)
    try:
        check_nothing_poisoned(utf8, tuple_sql, dict_sql, reg_sql, query_handle)
    finally:
        _db_close_pool(utf8)


def check_no_data_statement(handle: int) -> None:
    """A statement that returns nothing describes no columns, on every run.

    The second run comes from the connection's statement cache. The cached
    description of a statement with no result columns used to be the
    connection's SHARED result state, whose capacity (not zero) was then read
    back as the column count — so the second run described columns that do not
    exist, their names slices into memory earlier queries had freed. Building
    the metadata from those names is what the Debug build traps.
    """
    sql = "SET client_min_messages TO 'warning'"
    for run in ("first run", "cached run"):
        failure = refuse(_db_query, handle, sql, ())
        check(
            f"no-data statement, {run}: answers",
            failure is None,
            ""
            if failure is None
            else f"{type(failure.raised).__name__}: {failure.message}",
        )
        columns = _db_get_last_columns()
        check(
            f"no-data statement, {run}: describes no columns",
            columns == (),
            repr(columns)[:200],
        )


def check_vector_failure(
    handle: int, where: str, sql: str, oid: int, reason: str
) -> None:
    """A payload that is not a vector fails the query; it never reads as None."""
    before = counter_value()
    failure = refuse(_db_query, handle, sql, ())
    if failure is None:
        rows = _db_query(handle, sql, ())
        check(f"{where}: the query failed instead of answering", False, repr(rows))
        return
    check(
        f"{where}: raised the driver's RuntimeError",
        type(failure.raised) is RuntimeError,
        f"{type(failure.raised).__name__}: {failure.message}",
    )
    check(
        f"{where}: names the column and its type",
        "result column 0 (v)" in failure.message and f"OID {oid}" in failure.message,
        failure.message,
    )
    context = failure.raised.__context__
    check(
        f"{where}: the decoder says why",
        isinstance(context, ValueError) and reason in str(context),
        repr(context),
    )
    check(f"{where}: one failure tallied", counter_value() == before + 1)
    check_no_stale_exception(handle, where)


#: The schema the real pgvector is installed in, and the one its impostors
#: live in. The driver registers the `vector` type the pgvector EXTENSION owns,
#: never merely a type of that name, so an impostor is made a member of the
#: extension (and the real type taken out of it) for as long as it is needed.
PGVECTOR_SCHEMA = "pgv"
IMPOSTOR_SCHEMA = "impostor"


def check_real_pgvector(handle: int) -> None:
    """What pgvector itself permits, and what the bind path writes for []."""
    _db_query(handle, f"CREATE SCHEMA IF NOT EXISTS {PGVECTOR_SCHEMA}", ())
    _db_query(
        handle, f"CREATE EXTENSION IF NOT EXISTS vector SCHEMA {PGVECTOR_SCHEMA}", ()
    )
    oid = _db_register_vector(handle)
    check("pgvector registered", oid > 0, repr(oid))
    rows = _db_query(handle, f"SELECT '[1,2.5]'::{PGVECTOR_SCHEMA}.vector AS v", ())
    check("a real vector decodes as floats", rows == [([1.0, 2.5],)], repr(rows))
    empty_literal = _format_vector([])
    check("the bind path writes [] for an empty list", empty_literal == "[]")
    refused = refuse(
        _db_query,
        handle,
        f"SELECT $1::{PGVECTOR_SCHEMA}.vector AS v",
        (empty_literal,),
    )
    check(
        "pgvector refuses the bind path's empty vector",
        refused is not None and "at least 1 dimension" in refused.message,
        "accepted" if refused is None else refused.message,
    )
    check_no_stale_exception(handle, "real pgvector")


def register_impostor(handle: int, definition: str) -> int:
    """Make `impostor.vector` the type the pgvector extension owns, and register it."""
    _db_query(handle, f"CREATE SCHEMA IF NOT EXISTS {IMPOSTOR_SCHEMA}", ())
    _db_query(handle, f"CREATE TYPE {IMPOSTOR_SCHEMA}.vector AS {definition}", ())
    _db_query(handle, f"ALTER EXTENSION vector DROP TYPE {PGVECTOR_SCHEMA}.vector", ())
    _db_query(handle, f"ALTER EXTENSION vector ADD TYPE {IMPOSTOR_SCHEMA}.vector", ())
    return _db_register_vector(handle)


def restore_pgvector(handle: int) -> None:
    """Hand the extension its own type back, drop the impostor, re-register."""
    _db_query(handle, f"ALTER EXTENSION vector DROP TYPE {IMPOSTOR_SCHEMA}.vector", ())
    _db_query(handle, f"ALTER EXTENSION vector ADD TYPE {PGVECTOR_SCHEMA}.vector", ())
    _db_query(handle, f"DROP TYPE {IMPOSTOR_SCHEMA}.vector", ())
    _db_register_vector(handle)


def check_zero_dimension(handle: int) -> None:
    """An empty composite's binary form is four zero bytes: dimension 0."""
    oid = register_impostor(handle, "()")
    check("the empty composite is registered as the vector type", oid > 0)
    check_vector_failure(
        handle,
        "zero dimension",
        f"SELECT ROW()::{IMPOSTOR_SCHEMA}.vector AS v",
        oid,
        "dimension 0",
    )
    restore_pgvector(handle)


def check_wrong_length(handle: int) -> None:
    """An enum's binary form is its label: 'abcd' is four bytes whose first two claim dimension 0x6162."""
    oid = register_impostor(handle, "ENUM ('abcd')")
    check("the enum is registered as the vector type", oid > 0)
    check_vector_failure(
        handle,
        "wrong length",
        f"SELECT 'abcd'::{IMPOSTOR_SCHEMA}.vector AS v",
        oid,
        "not the",
    )
    restore_pgvector(handle)


def main() -> bool:
    print(f"native build: {build_mode}")
    check_column_metadata()
    handle = isolated_native_pool(POOL_SIZE)
    try:
        check_no_data_statement(handle)
        check_real_pgvector(handle)
        check_zero_dimension(handle)
        check_wrong_length(handle)
        check_no_stale_exception(handle, "after every failure")
    finally:
        _db_close_pool(handle)
    return finish()


if __name__ == "__main__":
    run_main(main)
