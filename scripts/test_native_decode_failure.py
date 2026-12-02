"""A column the driver cannot decode fails the query. It never becomes None.

# hyper-test: db_isolated

Run: uv run hyper-test native_decode_failure
     uv run hyper-test native_decode_failure --build=debug

What was wrong
--------------
Every row-decode call site in ``db.zig`` swallowed a decoder's null return as
``orelse py.pyNone()``. A decoder answers null when it could not build the
Python object the column holds — a constructor that raised, a failed
allocation, a JSON document past the parser's nesting limit — and it leaves
that exception pending when it does. Swallowing the null produced two failures
at once, and both of them are quiet:

* **The row was torn but stayed well formed.** The column read as ``None``,
  which is exactly what a column the server sent as SQL NULL reads as, so
  nothing downstream could tell the two apart. A caller storing that row, or
  comparing it, or serialising it, had no signal at all.
* **The exception stayed pending behind it.** The next unrelated C-API call on
  that thread is the one that sees it: in the best case CPython raises
  ``SystemError: returned a result with an exception set`` against a call that
  had nothing to do with the column, and in the worst case a real error is
  reported against the wrong operation entirely.

``db_query`` and ``db_query_dicts`` each ended with a ``PyErr_Occurred`` sweep
that turned the second failure into a bare ``ValueError`` with no column named,
so the symptom there was a confusing error rather than a lost one.
``_db_pipeline`` had no such sweep: it answered a list, with the raw text in
place of the value and the parser's exception still pending.

What the fix is
---------------
Null is now the decode FAILURE answer and nothing else, all the way down —
the column decoders, the array element decoder and the array builder included.
A type the driver deliberately does not model, and a value outside what the
Python type can hold, answer the VALUE ``None`` instead, so a null return is
unambiguous. Every row loop routes it through one helper, ``raiseDecodeFailure``,
which tallies ``hyperdjango_native_decode_failures_total``, raises an error
naming the column's position, its name and its PostgreSQL type OID, and keeps
whatever the decoder raised as that error's ``__context__`` rather than
dropping it.

What this proves
----------------
Against a real PostgreSQL, through the native pool, under whichever build the
run selected. The forced failure is a genuine one and needs no hook: a ``json``
value nested deeper than the parser's limit is refused by the parser with a
``ValueError`` set, which is the exact shape the swallow used to hide.

* **The query fails, and the error names the column.** Its index, its name and
  its type OID are all in the message, through both the tuple path and the dict
  path, and the parser's own ``ValueError`` is the cause.
* **No stale exception is left behind.** After the failure ``sys.exc_info()``
  is clean and the next native call — the JSON codec, then another query on the
  same connection — returns its result instead of a ``SystemError``.
* **The connection is not poisoned.** A healthy query on the same pool
  immediately after the failure answers normally.
* **The counter moves by exactly one per failed query**, read back out of the
  native metric registry's own Prometheus exposition.
* **A SQL NULL in the same column type still decodes as None**, and moves no
  counter — the null-on-wire path and the decode-failure path are distinct.
* **An array whose element fails takes the array with it** rather than putting
  a ``None`` among the elements, where it would read as a NULL element.
* **The pipeline path raises too** instead of answering a torn row.
* **The error reaches callers as the driver's typed ``DatabaseError``**, the
  same as any other query failure.
* **Well-formed values of the same types are unaffected.**

Reverting the fix fails this file on the stale-exception checks (the pipeline
answers a row and the following call raises ``SystemError``), on the
silent-None checks (the failing column comes back as ``None`` or as raw text),
on the column-naming checks and on the counter.

Measured peak RSS: 53 MB from the run summary — one interpreter, one native pool
of four connections. The largest input built is the deep JSON document, whose
size is stated by ``DEEP_NESTING`` below: two bytes per level, ~3 KB.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_pipeline,
    _db_query,
    _db_query_dicts,
    _metric_registry_write_prometheus,
)

# Imported for its import-time effect: the decode path's pinned classes.
import hyperdjango.database  # noqa: F401
from hyperdjango.db.pgzig_connection import DatabaseError, _classify_pg_error
from hyperdjango.native import build_mode, fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Connections this file needs: it is single-threaded, and pg.zig pins one per
#: calling thread.
POOL_SIZE = 4

#: How deep the forced-failure document nests. The parser's own limit is 1000
#: (CPython's recursion limit); a document past it is refused with a ValueError
#: set, which is the decoder failure this file needs and the platform's own
#: bound rather than a number invented here. Two bytes per level: ~3 KB.
DEEP_NESTING = 1500

#: The failing value, as PostgreSQL builds it server-side. Nothing this large
#: is built in Python.
DEEP_JSON = f"(repeat('[', {DEEP_NESTING}) || repeat(']', {DEEP_NESTING}))::json"

#: `json`, and the array of it, as PostgreSQL numbers them.
JSON_OID = 114
JSON_ARRAY_OID = 199

#: The metric the failure path tallies.
COUNTER_NAME = "hyperdjango_native_decode_failures_total"

#: The decoder under test, for the one bound no driver can reach.
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"

#: The longest column name PostgreSQL itself can send: NAMEDATALEN - 1. Every
#: identifier, including an output alias, is truncated to this by the server.
PG_MAX_IDENTIFIER_BYTES = 63


@dataclass(frozen=True, slots=True)
class Failure:
    """What one refused query answered."""

    raised: BaseException
    message: str


def counter_value() -> int:
    """The decode-failure tally, read out of the native Prometheus exposition.

    Absent before the first failure — the series registers when it first has
    something to say — which reads as zero.
    """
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
    """Nothing is left pending for the next call to trip over.

    ``sys.exc_info()`` outside a handler is the interpreter's view, and the two
    native calls are the practical one: CPython turns a returned result with an
    exception still set into a ``SystemError`` at the call site, so a call that
    answers its own result is a call that found the error state clean.
    """
    check(f"{where}: no exception in flight", sys.exc_info() == (None, None, None))
    check(
        f"{where}: the JSON codec still answers",
        fast_json_dumps({"a": 1}) == b'{"a":1}',
    )
    rows = _db_query(handle, "SELECT 42", ())
    check(f"{where}: the same connection still answers", rows == [(42,)], repr(rows))


def check_names_the_column(
    failure: Failure | None, where: str, index: int, name: str, oid: int
) -> None:
    """The message says which column, by position, by name and by type."""
    if failure is None:
        check(f"{where}: the query failed instead of answering a torn row", False)
        return
    check(
        f"{where}: raised RuntimeError",
        isinstance(failure.raised, RuntimeError),
        type(failure.raised).__name__,
    )
    check(
        f"{where}: names the column position",
        f"column {index}" in failure.message,
        failure.message,
    )
    check(f"{where}: names the column", f"({name})" in failure.message, failure.message)
    check(
        f"{where}: names the type OID", f"OID {oid}" in failure.message, failure.message
    )


def check_tuple_path(handle: int) -> None:
    """The list[tuple] path: the query fails, names the column, keeps the cause."""
    before = counter_value()
    failure = refuse(_db_query, handle, f"SELECT 1 AS ok, {DEEP_JSON} AS deep", ())
    check_names_the_column(failure, "tuple path", 1, "deep", JSON_OID)
    if failure is not None:
        cause = failure.raised.__context__
        check(
            "tuple path: the parser's error is the cause",
            isinstance(cause, ValueError),
            repr(cause),
        )
        check(
            "tuple path: the cause says why", "nesting depth" in str(cause), str(cause)
        )
    check("tuple path: one failure tallied", counter_value() == before + 1)
    check_no_stale_exception(handle, "tuple path")


def check_dict_path(handle: int) -> None:
    """The list[dict] path decodes through the same helper and fails the same."""
    before = counter_value()
    failure = refuse(
        _db_query_dicts, handle, f"SELECT 1 AS ok, {DEEP_JSON} AS deep", ()
    )
    check_names_the_column(failure, "dict path", 1, "deep", JSON_OID)
    check("dict path: one failure tallied", counter_value() == before + 1)
    check_no_stale_exception(handle, "dict path")


def check_array_element(handle: int) -> None:
    """An element that cannot be decoded takes its array with it.

    Appending None for it would put a value among the elements that reads
    exactly like an element the server sent as NULL.
    """
    before = counter_value()
    failure = refuse(_db_query, handle, f"SELECT ARRAY[{DEEP_JSON}] AS deep_arr", ())
    check_names_the_column(failure, "array path", 0, "deep_arr", JSON_ARRAY_OID)
    check("array path: one failure tallied", counter_value() == before + 1)
    check_no_stale_exception(handle, "array path")


def check_pipeline_path(handle: int) -> None:
    """The pipeline had no trailing sweep at all: it answered the torn row.

    This is the check that fails loudest with the fix reverted — the call
    answered a list, and the exception the parser had raised then surfaced as a
    ``SystemError`` against whatever ran next.
    """
    before = counter_value()
    failure = refuse(_db_pipeline, handle, [f"SELECT {DEEP_JSON} AS deep"])
    if failure is None:
        check("pipeline path: the call failed instead of answering a torn row", False)
    else:
        check(
            "pipeline path: the decode failure is what raised",
            isinstance(failure.raised, RuntimeError) and "decode" in failure.message,
            f"{type(failure.raised).__name__}: {failure.message}",
        )
    check("pipeline path: one failure tallied", counter_value() == before + 1)
    check_no_stale_exception(handle, "pipeline path")


def check_null_is_still_none(handle: int) -> None:
    """A SQL NULL of the very same type is a VALUE, and tallies nothing."""
    before = counter_value()
    rows = _db_query(handle, "SELECT NULL::json AS j, NULL::json[] AS a, 7 AS n", ())
    check("NULL json decodes as None", rows == [(None, None, 7)], repr(rows))
    dicts = _db_query_dicts(handle, "SELECT NULL::json AS j, 7 AS n", ())
    check(
        "NULL json decodes as None through dicts",
        dicts == [{"j": None, "n": 7}],
        repr(dicts),
    )
    check("a NULL column tallies no decode failure", counter_value() == before)


def check_well_formed_values(handle: int) -> None:
    """Values of the same types that DO decode are untouched by the change."""
    before = counter_value()
    rows = _db_query(
        handle,
        "SELECT '{\"k\": [1, 2]}'::json AS j, '{\"k\": 1}'::jsonb AS b, ARRAY['[1]'::json] AS a",
        (),
    )
    check(
        "well-formed json, jsonb and json[] decode as before",
        rows == [({"k": [1, 2]}, {"k": 1}, [[1]])],
        repr(rows),
    )
    check("a healthy query tallies no decode failure", counter_value() == before)


def check_reaches_callers_typed() -> None:
    """The message classifies as the driver's own DatabaseError.

    The native layer raises ``RuntimeError`` and the driver turns every one of
    them into its typed hierarchy; a decode failure must land in it like any
    other query failure rather than falling out as something a caller catching
    the driver's errors would miss.
    """
    classified = _classify_pg_error(
        RuntimeError(
            "Failed to decode result column 1 (deep) of PostgreSQL type OID 114"
        )
    )
    check(
        "classified as a DatabaseError",
        isinstance(classified, DatabaseError),
        type(classified).__name__,
    )


def check_the_quoted_name_is_bounded() -> None:
    """The name the message quotes is cut at a stated ceiling.

    No PostgreSQL can send a column name past its own identifier limit, and
    there is no entry point on this side that forges one — the names come with
    the result. So the bound is asserted where it is, the way an unreachable
    branch always has to be, and it is asserted to sit ABOVE the limit that
    makes it unreachable, which is what makes a real column name never quoted
    in part.
    """
    source = DB_ZIG.read_text()
    check(
        "the quoted-name ceiling is a named constant",
        "const MAX_NAMED_COLUMN_BYTES: usize = 128;" in source,
        "MAX_NAMED_COLUMN_BYTES is not declared",
    )
    check(
        "the message quotes the name through it",
        "const name = full[0..@min(full.len, MAX_NAMED_COLUMN_BYTES)];" in source,
        "raiseDecodeFailure does not bound the name it quotes",
    )
    check(
        "the ceiling is above what a server can send",
        PG_MAX_IDENTIFIER_BYTES < 128,
        f"{PG_MAX_IDENTIFIER_BYTES} is not below the ceiling",
    )


def main() -> bool:
    print(f"native build: {build_mode}")
    handle = isolated_native_pool(POOL_SIZE)
    try:
        check_well_formed_values(handle)
        check_null_is_still_none(handle)
        check_tuple_path(handle)
        check_dict_path(handle)
        check_array_element(handle)
        check_pipeline_path(handle)
        check_reaches_callers_typed()
        check_the_quoted_name_is_bounded()
        # Everything above ran on one pool: the last word is that the pool is
        # still usable after four deliberate failures on it.
        check_no_stale_exception(handle, "after every failure")
    finally:
        _db_close_pool(handle)
    return finish()


if __name__ == "__main__":
    run_main(main)
