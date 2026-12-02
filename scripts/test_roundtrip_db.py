"""Round-trip audit, database family: a value written through every write path reads back as itself.

# hyper-test: e2e

Run: uv run hyper-test roundtrip_db

What this holds
---------------
Every corpus value (``hyperdjango.testkit.roundtrip``) is written into the
PostgreSQL column type that holds its kind and read back through the object
path, once per WRITE path the platform owns:

* a bind parameter (``Database.execute`` → the native parameter encoder),
* the ORM (``Model.save()`` and ``QuerySet.bulk_create`` → ``_prepare_insert_values``,
  read back through ``objects.get`` → ``from_record``),
* COPY (``Database.copy_from`` → ``encode_copy_row``),
* the Django bridge's client-side literal (``_pg_quote_literal``),
* a one-dimensional array of the value and a NULL.

And through both native READ paths that answer without Python: the value bound
into a column is read back through ``Database.query_json`` and through the
native auto-CRUD routes (``add_db_route`` ``select_one`` and ``select_list``,
served by ``handleDbRoute`` in a real native server). Each route's value is
read with the same typed reader as ``query_json``'s, must be the same BYTES
``query_json`` writes for that row, and must be the row the request named.

The key a route's path names is a binding too: ``{id}`` text becomes a value
of the key column's type. Integer, bigint, uuid and text keys are requested in
every spelling that names a row (percent-encoded text, a UUID in upper case,
without hyphens, in braces) and in spellings that name none (a word for an
integer key, one past the column's range, NUL, invalid UTF-8, sixteen
characters for a uuid key — which were bound as sixteen RAW bytes and read
another row). A key that names a row reads exactly that row; one that cannot
is a 404 in the unified error shape, never a 500 and never a different row.
A list route's ``limit``/``offset`` are matched by whole name and must be
non-negative integers, or the request is a 400.

Each path either gives back the value that went in or refuses it by name. A
column type states its own value space, and that is the only normalisation
allowed, written out in ``_column_expect`` with the reason: ``numeric`` has no
negative zero and no positive exponent, ``timestamptz`` stores an instant and
reads it back at the session's UTC. Anything else that changes is a failure.

Peak RSS: under 250 MB — one pool of four connections and one native server
child; the largest value is 64 KiB.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import enum
import http.client
import os
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    DatabaseError,
    _pg_quote_literal,
)
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model, create_table_for_model  # noqa: E402
from hyperdjango.native import fast_json_loads  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.roundtrip import (  # noqa: E402
    CORPUS,
    Codec,
    Colour,
    Kind,
    Level,
    Sample,
    Value,
    difference,
    jsonb_value_space,
    lift_untyped,
    run_audit,
)
from hyperdjango.testkit.tablereset import (  # noqa: E402
    reset_named_tables,
    reset_tables,
)
from hyperdjango.validation.core import ValidationErrors  # noqa: E402
from hyperdjango.validation.core.coercion import parse_duration  # noqa: E402

DB_URL = isolated_database_url()

# ── The column type that holds each kind ────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Column:
    table: str
    sql_type: str


_COLUMN_BY_KIND: dict[Kind, Column] = {
    Kind.NONE: Column("rt_text", "text"),
    Kind.BOOL: Column("rt_bool", "boolean"),
    Kind.INT: Column("rt_int8", "bigint"),
    Kind.INT64: Column("rt_int8", "bigint"),
    Kind.BIGINT: Column("rt_numeric", "numeric"),
    Kind.FLOAT: Column("rt_float8", "double precision"),
    Kind.NONFINITE: Column("rt_float8", "double precision"),
    Kind.STR: Column("rt_text", "text"),
    Kind.STR_NUL: Column("rt_text", "text"),
    Kind.STR_CONTROL: Column("rt_text", "text"),
    Kind.STR_LARGE: Column("rt_text", "text"),
    Kind.SURROGATE: Column("rt_text", "text"),
    Kind.BYTES: Column("rt_bytea", "bytea"),
    Kind.DECIMAL: Column("rt_numeric", "numeric"),
    Kind.DECIMAL_SPECIAL: Column("rt_numeric", "numeric"),
    Kind.DATETIME: Column("rt_timestamp", "timestamp"),
    Kind.DATETIME_AWARE: Column("rt_timestamptz", "timestamptz"),
    Kind.DATETIME_ZONED: Column("rt_timestamptz", "timestamptz"),
    Kind.DATE: Column("rt_date", "date"),
    Kind.TIME: Column("rt_time", "time"),
    Kind.TIME_AWARE: Column("rt_timetz", "timetz"),
    Kind.TIMEDELTA: Column("rt_interval", "interval"),
    Kind.UUID: Column("rt_uuid", "uuid"),
    Kind.IP: Column("rt_inet", "inet"),
    Kind.NETWORK: Column("rt_cidr", "cidr"),
    Kind.INTERFACE: Column("rt_inet", "inet"),
    Kind.LIST: Column("rt_jsonb", "jsonb"),
    Kind.NONFINITE_NESTED: Column("rt_jsonb", "jsonb"),
    Kind.TUPLE: Column("rt_jsonb", "jsonb"),
    Kind.FROZENDICT: Column("rt_jsonb", "jsonb"),
    Kind.DICT: Column("rt_jsonb", "jsonb"),
    Kind.DICT_NONSTR_KEY: Column("rt_jsonb", "jsonb"),
}

_ARRAY_KINDS = frozenset(
    {
        Kind.BOOL,
        Kind.INT,
        Kind.INT64,
        Kind.FLOAT,
        Kind.NONFINITE,
        Kind.STR,
        Kind.STR_CONTROL,
        Kind.BYTES,
        Kind.DECIMAL,
        Kind.DECIMAL_SPECIAL,
        Kind.DATETIME,
        Kind.DATETIME_AWARE,
        Kind.DATE,
        Kind.TIME,
        Kind.TIME_AWARE,
        Kind.TIMEDELTA,
        Kind.UUID,
        Kind.IP,
        Kind.NETWORK,
        Kind.INTERFACE,
    }
)


def _column(sample: Sample) -> Column:
    if sample.kind is Kind.ENUM:
        return (
            Column("rt_int8", "bigint")
            if isinstance(sample.value, enum.IntEnum)
            else Column("rt_text", "text")
        )
    return _COLUMN_BY_KIND[sample.kind]


# numeric holds up to 131072 digits before the point; quantizing a large
# positive exponent needs a context that wide, not the default 28 digits.
_WIDE = decimal.Context(prec=131072 + 16383)


def _numeric_value_space(value: decimal.Decimal) -> decimal.Decimal:
    """What a ``numeric`` column holds for ``value``: PostgreSQL's numeric has no
    negative zero and no positive exponent (it stores digits and a display
    scale), so ``-0`` reads ``0`` and ``1E+30`` reads its thirty-one digits.
    Both are equal to the value written; nothing else about it may change."""
    if not value.is_finite():
        return value
    if value.as_tuple().exponent > 0:
        value = value.quantize(decimal.Decimal(1), context=_WIDE)
    if value.is_zero():
        value = value.copy_abs()
    return value


def _column_expect(sample: Sample) -> Value:
    """The value the column type holds for the sample — its value space, and
    nothing else."""
    value = sample.value
    match sample.kind:
        case Kind.BIGINT:
            assert isinstance(value, int)
            return decimal.Decimal(value)
        case Kind.DECIMAL | Kind.DECIMAL_SPECIAL:
            assert isinstance(value, decimal.Decimal)
            return _numeric_value_space(value)
        case Kind.DATETIME_AWARE | Kind.DATETIME_ZONED:
            # timestamptz stores the instant; the session reads it at UTC.
            assert isinstance(value, dt.datetime)
            return value.astimezone(dt.UTC)
        case Kind.ENUM:
            assert isinstance(value, enum.Enum)
            return value.value
        case Kind.LIST | Kind.DICT:
            return jsonb_value_space(value)
    return value


# ── Codecs ──────────────────────────────────────────────────────────────────

_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
    DatabaseError,
    ValidationErrors,
)


@dataclass(slots=True)
class _Harness:
    """The event loop and database every codec's trip runs against."""

    loop: asyncio.AbstractEventLoop
    db: Database

    def run[T](self, coro: Awaitable[T]) -> T:
        return self.loop.run_until_complete(coro)


async def _reset(db: Database, column: Column) -> None:
    await reset_named_tables(db, [column.table])


def _bind(h: _Harness) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        column = _column(sample)
        await _reset(h.db, column)
        await h.db.execute(f"INSERT INTO {column.table} (v) VALUES ($1)", sample.value)
        return (await h.db.query_one(f"SELECT v FROM {column.table}"))["v"]

    return _expecting(h, trip)


def _typed_json(column: Column, sample: Sample, text: Value) -> Value:
    """A column value from a native JSON writer, read by the typed reader for
    the text that column type renders: numeric its decimal string, bytea its
    ``\\x`` hex, interval its ISO 8601 duration, addresses and times their
    ISO text."""
    if column.sql_type == "bytea" and isinstance(text, str):
        return bytes.fromhex(text[2:])
    if column.sql_type == "interval" and isinstance(text, str):
        return parse_duration(text)
    if column.sql_type == "numeric" and isinstance(text, str):
        return decimal.Decimal(text)
    return lift_untyped(sample, text)


def _json_read(h: _Harness) -> Callable[[Sample], Value]:
    """Bind, then read the row back through ``_db_query_json``."""

    async def trip(sample: Sample) -> Value:
        column = _column(sample)
        await _reset(h.db, column)
        await h.db.execute(f"INSERT INTO {column.table} (v) VALUES ($1)", sample.value)
        body = await h.db.query_json(f"SELECT v FROM {column.table}")
        return _typed_json(column, sample, fast_json_loads(body)[0]["v"])

    return _expecting(h, trip)


def _copy(h: _Harness) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        column = _column(sample)
        await _reset(h.db, column)
        await h.db.copy_from(column.table, ["v"], [[sample.value]])
        return (await h.db.query_one(f"SELECT v FROM {column.table}"))["v"]

    return _expecting(h, trip)


def _literal(h: _Harness) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        column = _column(sample)
        literal = _pg_quote_literal(sample.value)
        return (await h.db.query_one(f"SELECT ({literal})::{column.sql_type} AS v"))[
            "v"
        ]

    return _expecting(h, trip)


def _array(h: _Harness) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        column = _column(sample)
        row = await h.db.query_one(
            f"SELECT $1::{column.sql_type}[] AS v", [sample.value, None]
        )
        got = row["v"]
        assert isinstance(got, list) and len(got) == 2 and got[1] is None, repr(got)
        return got[0]

    return _expecting(h, trip)


def _expecting(
    h: _Harness, trip: Callable[[Sample], Awaitable[Value]]
) -> Callable[[Sample], Value]:
    """Run ``trip`` and hand back what it read, mapped so the audit compares it
    with the sample itself: a value the column's own value space changed is
    accepted only when it equals ``_column_expect``."""

    def run(sample: Sample) -> Value:
        got = h.run(trip(sample))
        want = _column_expect(sample)
        return sample.value if _same_value(want, got) else got

    return run


def _same_value(want: Value, got: Value) -> bool:
    return difference(want, got) is None


# ── The ORM: one nullable field per kind the ORM maps to a column ───────────


class RtRow(TimestampMixin, Model):
    class Meta:
        table = "rt_orm_row"

    id: int = Field(primary_key=True, auto=True)
    b: bool | None = Field(default=None)
    i: int | None = Field(default=None)
    n: decimal.Decimal | None = Field(default=None)
    f: float | None = Field(default=None)
    s: str | None = Field(default=None)
    by: bytes | None = Field(default=None)
    ts: dt.datetime | None = Field(default=None)
    d: dt.date | None = Field(default=None)
    t: dt.time | None = Field(default=None)
    td: dt.timedelta | None = Field(default=None)
    u: uuid.UUID | None = Field(default=None)
    j: dict | None = Field(default=None)
    # A sequence is a JSONB column: a list reads back as the document's list,
    # a tuple as a tuple (the column gives a list; the field's coercer reads
    # it back as the tuple it was).
    seq: list | None = Field(default=None)
    tu: tuple | None = Field(default=None)
    # A frozendict is a JSONB object: the column gives a dict, and the
    # field's own reader (`frozendict[K, V]`) reads it back as the frozendict.
    fd: frozendict[str, int | str] | None = Field(default=None)
    # An enum column holds its members' values in their own type: the
    # int-valued one an integer column (bigint — a member passes 32 bits),
    # the str-valued one text; both read back as the member.
    el: Level | None = Field(default=None)
    ec: Colour | None = Field(default=None)


_ORM_FIELD: dict[Kind, str] = {
    Kind.BOOL: "b",
    Kind.INT: "i",
    Kind.INT64: "i",
    Kind.BIGINT: "i",
    Kind.FLOAT: "f",
    Kind.NONFINITE: "f",
    Kind.STR: "s",
    Kind.STR_NUL: "s",
    Kind.STR_CONTROL: "s",
    Kind.STR_LARGE: "s",
    Kind.SURROGATE: "s",
    Kind.BYTES: "by",
    Kind.DECIMAL: "n",
    Kind.DECIMAL_SPECIAL: "n",
    Kind.DATETIME: "ts",
    Kind.DATETIME_AWARE: "ts",
    Kind.DATETIME_ZONED: "ts",
    Kind.DATE: "d",
    Kind.TIME: "t",
    Kind.TIME_AWARE: "t",
    Kind.TIMEDELTA: "td",
    Kind.UUID: "u",
    Kind.DICT: "j",
    Kind.DICT_NONSTR_KEY: "j",
    Kind.LIST: "seq",
    Kind.TUPLE: "tu",
    Kind.FROZENDICT: "fd",
    Kind.NONFINITE_NESTED: "seq",
    Kind.ENUM: "ec",
}


def _orm_field(sample: Sample) -> str:
    """The RtRow field a sample is written into: its kind's, and for an enum
    the field annotated with the sample's own enum."""
    if sample.kind is Kind.ENUM and isinstance(sample.value, Level):
        return "el"
    if sample.kind is Kind.NONFINITE_NESTED and isinstance(sample.value, dict):
        return "j"
    return _ORM_FIELD[sample.kind]


def _orm_expect(sample: Sample) -> Value:
    """The ORM reads a column back as the field's type: the column value space
    applies (numeric, timestamptz), and nothing else."""
    value = sample.value
    match sample.kind:
        case Kind.DECIMAL | Kind.DECIMAL_SPECIAL:
            assert isinstance(value, decimal.Decimal)
            return _numeric_value_space(value)
        case Kind.DATETIME_AWARE | Kind.DATETIME_ZONED:
            assert isinstance(value, dt.datetime)
            return value.astimezone(dt.UTC)
        case Kind.LIST:
            return jsonb_value_space(value)
    return value


def _orm(h: _Harness, bulk: bool) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        name = _orm_field(sample)
        await reset_tables(h.db, [RtRow])
        row = RtRow(**{name: sample.value})
        if bulk:
            await RtRow.objects.bulk_create([row])
        else:
            await row.save()
        back = await RtRow.objects.get()
        return back.__dict__[name]

    def run(sample: Sample) -> Value:
        got = h.run(trip(sample))
        return sample.value if _same_value(_orm_expect(sample), got) else got

    return run


async def _unsigned_array(db: Database) -> None:
    """An oid[] reads back as the unsigned numbers it holds. The object path
    had no arm for the array type (only for its element), so the column fell
    through to the text fallback."""
    row = await db.query_one("SELECT ARRAY[1, 4294967295]::oid[] AS v")
    check(
        "oid[] reads back as the unsigned ints it holds",
        row["v"] == [1, 4294967295],
        repr(row["v"]),
    )


# ── Setup and the audit ─────────────────────────────────────────────────────


async def _create_tables(db: Database) -> None:
    columns = {c.table: c.sql_type for c in _COLUMN_BY_KIND.values()}
    for table, sql_type in columns.items():
        await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.execute(f"CREATE TABLE {table} (v {sql_type})")
    await create_table_for_model(RtRow, db=db, drop=True)


_BIND = "bind → column → object path"
_COPY = "COPY → column → object path"
_JSON_READ = "bind → column → _db_query_json"
_LITERAL = "Django-bridge literal → column → object path"
_ARRAY = "bind array [v, NULL] → object path"
_SAVE = "ORM save → get"
_BULK = "ORM bulk_create → get"

# Values a PostgreSQL column cannot hold, refused by name on every path: a lone
# surrogate and U+0000 are not text PostgreSQL stores, jsonb has no NaN, a
# JSON object key is a str, and a jsonb document holds JSON's own values only —
# a tuple would read back as a list and a frozendict as a dict, so the bind
# writer refuses both.
_NOT_STORABLE = frozenset(
    {
        Kind.SURROGATE,
        Kind.STR_NUL,
        Kind.NONFINITE_NESTED,
        Kind.DICT_NONSTR_KEY,
        Kind.TUPLE,
        Kind.FROZENDICT,
    }
)

# The ORM maps ``dt.time`` to a ``time`` column, which holds no offset: an
# aware time is refused by name there (PostgreSQL's time input would drop the
# offset silently). It maps ``dt.datetime`` to ``timestamptz``, which holds an
# instant: a naive datetime names none and is refused by name. A tuple and a
# frozendict, which a bare jsonb bind refuses, are carried: the field is
# declared a tuple (a frozendict), so the ORM reads the column's list (object)
# back as one.
_ORM_CARRIES = (
    frozenset(_ORM_FIELD)
    - (_NOT_STORABLE - {Kind.TUPLE, Kind.FROZENDICT})
    - {
        Kind.INT64,
        Kind.BIGINT,
        Kind.TIME_AWARE,
        Kind.DATETIME,
        Kind.STR_CONTROL,
    }
)


def _codecs(h: _Harness) -> tuple[Codec, ...]:
    everything = frozenset(Kind)
    return (
        Codec(
            name=_BIND,
            trip=_bind(h),
            carries=everything - _NOT_STORABLE,
            covers=(
                "zig/src/db.zig:extractParams",
                "zig/src/pg/types.zig:bindSlice",
                "hyperdjango/database.py:Database.execute",
                "hyperdjango/database.py:Database.query_one",
            ),
            refusals=_REFUSALS,
        ),
        Codec(
            name=_JSON_READ,
            trip=_json_read(h),
            carries=everything - _NOT_STORABLE,
            covers=(
                "zig/src/db.zig:db_query_json",
                "zig/src/pg/types/render.zig:jsonText",
            ),
            refusals=_REFUSALS,
        ),
        Codec(
            name=_COPY,
            trip=_copy(h),
            carries=everything - _NOT_STORABLE,
            covers=(
                "hyperdjango/database.py:Database.copy_from",
                "hyperdjango/database.py:encode_copy_row",
            ),
            refusals=_REFUSALS,
        ),
        Codec(
            name=_LITERAL,
            trip=_literal(h),
            carries=everything - _NOT_STORABLE,
            covers=("hyperdjango/db/pgzig_connection.py:_pg_quote_literal",),
            refusals=_REFUSALS,
            kinds=frozenset(Kind) - {Kind.LIST, Kind.TUPLE},
        ),
        Codec(
            name=_ARRAY,
            trip=_array(h),
            carries=_ARRAY_KINDS,
            covers=("zig/src/db.zig:pyListToPgArray",),
            refusals=_REFUSALS,
            kinds=_ARRAY_KINDS,
        ),
        Codec(
            name=_SAVE,
            trip=_orm(h, bulk=False),
            carries=_ORM_CARRIES,
            covers=(
                "hyperdjango/models.py:Model.save",
                "hyperdjango/models.py:Model._prepare_insert_values",
                "hyperdjango/models.py:Model.from_record",
                "hyperdjango/validation/core/model.py:stored_container_value",
                "hyperdjango/validation/core/model.py:serialize_for_json",
            ),
            refusals=_REFUSALS,
            kinds=frozenset(_ORM_FIELD),
        ),
        Codec(
            name=_BULK,
            trip=_orm(h, bulk=True),
            carries=_ORM_CARRIES,
            covers=("hyperdjango/query.py:QuerySet.bulk_create",),
            refusals=_REFUSALS,
            kinds=frozenset(_ORM_FIELD),
        ),
    )


# ── The native auto-CRUD routes ─────────────────────────────────────────────
#
# A route answers from the PostgreSQL wire straight into its response without
# entering Python, so its only reader is the client: the value a route writes
# is what a client parses. Each corpus value is bound into its column type in
# a table of its own (id = its position in the corpus + 1), read once through
# `query_json` before the server starts, and then through both routes.

ROUTE_PORT = TEST_PORTS["roundtrip_db"]
CHILD_ENV = "HYPER_TEST_ROUNDTRIP_DB_CHILD"


def _route_table(column: Column) -> str:
    return "rr" + column.table.removeprefix("rt")


_ROUTE_COLUMNS: dict[str, str] = {
    _route_table(c): c.sql_type for c in _COLUMN_BY_KIND.values()
}


@dataclass(frozen=True, slots=True)
class KeyTable:
    """A table whose primary key is one column type, addressed by the path."""

    name: str
    table: str
    sql_type: str
    rows: tuple[tuple[str, str], ...]  # (the key as PostgreSQL input, label)


_UUID = uuid.UUID("7d444840-9dc0-11d1-b245-5ffdce74fad2")
# The UUID whose sixteen bytes are the characters of `abcdefghijklmnop`: the
# row a sixteen-character key was bound to as raw bytes.
_RAW16_UUID = uuid.UUID(bytes=b"abcdefghijklmnop")

_KEY_TABLES: tuple[KeyTable, ...] = (
    KeyTable(
        "int",
        "rk_int",
        "integer",
        (("1", "one"), ("2147483647", "max"), ("-5", "negative")),
    ),
    KeyTable("big", "rk_big", "bigint", (("9223372036854775807", "max"),)),
    KeyTable(
        "uuid",
        "rk_uuid",
        "uuid",
        ((str(_UUID), "canonical"), (str(_RAW16_UUID), "raw sixteen")),
    ),
    KeyTable(
        "text",
        "rk_text",
        "text",
        (
            ("a b", "space"),
            ("plus+sign", "plus"),
            ("é", "e-acute"),
            ("100%", "percent"),
            ("a/b", "slash"),
            ("abcdefghijklmnop", "sixteen"),
        ),
    ),
)

# (key table, the path segment as sent, the label of the row it names — None
# for a key that names no row and must be refused 404).
_KEY_CASES: tuple[tuple[str, str, str | None], ...] = (
    ("int", "1", "one"),
    ("int", "2147483647", "max"),
    ("int", "-5", "negative"),
    ("int", "7", None),
    ("int", "abc", None),
    ("int", "1.5", None),
    ("int", "2147483648", None),
    ("int", "99999999999999999999", None),
    ("int", "%00", None),
    ("int", "%FF", None),
    ("big", "9223372036854775807", "max"),
    ("big", "9223372036854775808", None),
    ("uuid", str(_UUID), "canonical"),
    ("uuid", str(_UUID).upper(), "canonical"),
    ("uuid", _UUID.hex, "canonical"),
    ("uuid", "%7B" + str(_UUID) + "%7D", "canonical"),
    ("uuid", str(_RAW16_UUID), "raw sixteen"),
    ("uuid", "abcdefghijklmnop", None),
    ("uuid", "nope", None),
    ("text", "a%20b", "space"),
    ("text", "plus+sign", "plus"),
    ("text", "%C3%A9", "e-acute"),
    ("text", "100%25", "percent"),
    ("text", "a%2Fb", "slash"),
    ("text", "abcdefghijklmnop", "sixteen"),
    ("text", "a+b", None),
    ("text", "zzz", None),
    ("text", "a%00b", None),
    ("text", "%FF", None),
)

# (query string on the text key table's list route, status, rows expected).
_PAGE_CASES: tuple[tuple[str, int, int], ...] = (
    ("", 200, 6),
    ("?limit=2", 200, 2),
    ("?limit=%32", 200, 2),
    ("?limit=02", 200, 2),
    ("?limit=2&offset=5", 200, 1),
    ("?xlimit=1", 200, 6),
    ("?q=limit=1", 200, 6),
    ("?limit=abc", 400, 0),
    ("?limit=-1", 400, 0),
    ("?offset=-1", 400, 0),
    ("?limit=", 400, 0),
    ("?limit=1.5", 400, 0),
    ("?limit=99999999999999999999", 400, 0),
)

app = HyperApp(title="RoundtripDbRouteFixture", database=DB_URL)

if os.environ.get(CHILD_ENV) == "1":
    for _table in _ROUTE_COLUMNS:
        app.add_db_route("GET", f"/rr/{_table}/{{id}}", table=_table, op="select_one")
        app.add_db_route("GET", f"/rrl/{_table}", table=_table, op="select_list")
    for _kt in _KEY_TABLES:
        app.add_db_route("GET", f"/rk/{_kt.name}/{{id}}", table=_kt.table)
        app.add_db_route(
            "DELETE", f"/rk/{_kt.name}/{{id}}", table=_kt.table, op="delete"
        )
    app.add_db_route("GET", "/rkl/text", table="rk_text", op="select_list")
    app.add_db_route(
        "GET",
        "/rkq/{id}",
        table="SELECT id, label FROM rk_text WHERE id = $1",
        op="custom_query_single",
        pk_column="id",
    )
    # The same query with its parameter read from the query string.
    app.add_db_route(
        "GET",
        "/rkqq",
        table="SELECT id, label FROM rk_text WHERE id = $1",
        op="custom_query_single",
        pk_column="id",
    )


@dataclass(slots=True)
class _Stored:
    """Where a sample's row lives, and what `query_json` wrote for it."""

    table: str
    row_id: int
    offset: int  # the row's position in its table's insertion order
    refusal: BaseException | None
    query_json_value: bytes


@dataclass(frozen=True, slots=True)
class _Answer:
    status: int
    body: bytes


def _value_bytes(body: bytes) -> bytes:
    """The raw JSON bytes of column ``v`` in ``{"id":N,"v":...}``, bare or as a
    one-element array. ``id`` is an integer written first, so the first
    ``"v":`` is the key."""
    start = body.index(b'"v":') + 4
    return body[start:-2] if body.endswith(b"}]") else body[start:-1]


async def _store_for_routes(db: Database) -> dict[int, _Stored]:
    for table, sql_type in _ROUTE_COLUMNS.items():
        await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.execute(f"CREATE TABLE {table} (id integer PRIMARY KEY, v {sql_type})")
    for kt in _KEY_TABLES:
        await db.execute(f"DROP TABLE IF EXISTS {kt.table}")
        await db.execute(
            f"CREATE TABLE {kt.table} (id {kt.sql_type} PRIMARY KEY, label text)"
        )
        for key, label in kt.rows:
            await db.execute(
                f"INSERT INTO {kt.table} (id, label) VALUES ($1::{kt.sql_type}, $2)",
                key,
                label,
            )
    offsets: dict[str, int] = {}
    stored: dict[int, _Stored] = {}
    for row_id, sample in enumerate(CORPUS, start=1):
        table = _route_table(_column(sample))
        try:
            await db.execute(
                f"INSERT INTO {table} (id, v) VALUES ($1, $2)", row_id, sample.value
            )
        # blind-except: a refusal is the bind path's answer, replayed by the route's trip
        except _REFUSALS as exc:
            stored[id(sample)] = _Stored(table, row_id, -1, exc, b"")
            continue
        body = await db.query_json(f"SELECT id, v FROM {table} WHERE id = $1", row_id)
        offset = offsets.get(table, 0)
        offsets[table] = offset + 1
        stored[id(sample)] = _Stored(table, row_id, offset, None, _value_bytes(body))
    return stored


def _request(conn: http.client.HTTPConnection, method: str, path: str) -> _Answer:
    conn.request(method, path)
    response = conn.getresponse()
    return _Answer(response.status, response.read())


def _unified(answer: _Answer, status: int) -> bool:
    """The platform's unified error body: a detail string and the status."""
    if answer.status != status:
        return False
    body = fast_json_loads(answer.body)
    return (
        isinstance(body, dict)
        and isinstance(body.get("detail"), str)
        and body.get("status") == status
    )


def _route_trip(
    stored: dict[int, _Stored], answers: dict[int, _Answer], listed: bool
) -> Callable[[Sample], Value]:
    def run(sample: Sample) -> Value:
        where = stored[id(sample)]
        if where.refusal is not None:
            raise where.refusal
        answer = answers[id(sample)]
        if answer.status != 200:
            raise RuntimeError(
                f"the route answered {answer.status}: {answer.body[:200]!r}"
            )
        document = fast_json_loads(answer.body)
        row = document[0] if listed else document
        if row["id"] != where.row_id:
            raise RuntimeError(
                f"the route answered row {row['id']}, not {where.row_id}"
            )
        got = _typed_json(_column(sample), sample, row["v"])
        return sample.value if _same_value(_column_expect(sample), got) else got

    return run


_ROUTE_ONE = "bind → column → native auto-CRUD select_one"
_ROUTE_LIST = "bind → column → native auto-CRUD select_list"


def _route_codecs(
    stored: dict[int, _Stored], one: dict[int, _Answer], listed: dict[int, _Answer]
) -> tuple[Codec, ...]:
    everything = frozenset(Kind)
    covers = (
        "zig/src/db.zig:handleDbRoute",
        "zig/src/pg/result.zig:writeJsonRow",
        "hyperdjango/app.py:HyperApp.add_db_route",
    )
    return (
        Codec(
            name=_ROUTE_ONE,
            trip=_route_trip(stored, one, listed=False),
            carries=everything - _NOT_STORABLE,
            covers=covers,
            refusals=_REFUSALS,
        ),
        Codec(
            name=_ROUTE_LIST,
            trip=_route_trip(stored, listed, listed=True),
            carries=everything - _NOT_STORABLE,
            covers=covers,
            refusals=_REFUSALS,
        ),
    )


def _check_same_bytes(
    label: str, stored: dict[int, _Stored], answers: dict[int, _Answer]
) -> None:
    """Each route writes a value as exactly the bytes `query_json` writes."""
    differ: list[str] = []
    for sample in CORPUS:
        where = stored[id(sample)]
        answer = answers.get(id(sample))
        if where.refusal is not None or answer is None or answer.status != 200:
            continue
        got = _value_bytes(answer.body)
        if got != where.query_json_value:
            differ.append(
                f"{sample.kind} {sample.label}: route {got[:80]!r}, "
                f"query_json {where.query_json_value[:80]!r}"
            )
    check(
        f"{label} writes every value as the bytes _db_query_json writes",
        not differ,
        "; ".join(differ[:6]),
    )


def _check_keys(conn: http.client.HTTPConnection) -> None:
    for name, segment, label in _KEY_CASES:
        answer = _request(conn, "GET", f"/rk/{name}/{segment}")
        if label is None:
            check(
                f"GET a {name} key {segment!r} that names no row is 404, unified",
                _unified(answer, 404),
                f"{answer.status}: {answer.body[:200]!r}",
            )
            deleted = _request(conn, "DELETE", f"/rk/{name}/{segment}")
            check(
                f"DELETE a {name} key {segment!r} that names no row is 404, unified",
                _unified(deleted, 404),
                f"{deleted.status}: {deleted.body[:200]!r}",
            )
            continue
        body = fast_json_loads(answer.body) if answer.status == 200 else {}
        check(
            f"GET a {name} key {segment!r} reads the row {label!r}",
            answer.status == 200 and body.get("label") == label,
            f"{answer.status}: {answer.body[:200]!r}",
        )
    for segment, label in (
        ("a%20b", "space"),
        ("plus+sign", "plus"),
        ("%C3%A9", "e-acute"),
    ):
        answer = _request(conn, "GET", f"/rkq/{segment}")
        body = fast_json_loads(answer.body) if answer.status == 200 else {}
        check(
            f"a custom query binds the path value {segment!r} decoded",
            answer.status == 200 and body.get("label") == label,
            f"{answer.status}: {answer.body[:200]!r}",
        )
    # A path value that decodes to bytes that are not UTF-8 names no row: the
    # unified 404, never a bind PostgreSQL refuses (which answered 500).
    answer = _request(conn, "GET", "/rkq/%FF")
    check(
        "a custom query's non-UTF-8 path value is 404, unified",
        _unified(answer, 404),
        f"{answer.status}: {answer.body[:200]!r}",
    )
    answer = _request(conn, "GET", "/rkqq?id=%C3%A9")
    body = fast_json_loads(answer.body) if answer.status == 200 else {}
    check(
        "a custom query binds the query value '%C3%A9' decoded",
        answer.status == 200 and body.get("label") == "e-acute",
        f"{answer.status}: {answer.body[:200]!r}",
    )
    # A query string that is not UTF-8 text is refused as Request.query_params
    # refuses it — the whole query judged, not only the pair the route binds.
    for query in ("?id=%FF", "?%FF=1&id=a%20b", "?id=a%20b&x=%C3"):
        answer = _request(conn, "GET", f"/rkqq{query}")
        detail = fast_json_loads(answer.body).get("detail", "") if answer.body else ""
        check(
            f"a custom query reading {query!r} is 400, unified, naming UTF-8",
            _unified(answer, 400) and "not valid UTF-8" in detail,
            f"{answer.status}: {answer.body[:200]!r}",
        )


def _check_pages(conn: http.client.HTTPConnection) -> None:
    for query, status, rows in _PAGE_CASES:
        answer = _request(conn, "GET", f"/rkl/text{query}")
        if status != 200:
            check(
                f"a list page {query!r} is refused {status}, unified",
                _unified(answer, status),
                f"{answer.status}: {answer.body[:200]!r}",
            )
            continue
        body = fast_json_loads(answer.body) if answer.status == 200 else []
        check(
            f"a list page {query!r} answers {rows} row(s)",
            answer.status == 200 and isinstance(body, list) and len(body) == rows,
            f"{answer.status}: {answer.body[:200]!r}",
        )


async def _uuid_text_binds(db: Database) -> None:
    """A str bound to a uuid parameter is read as the UUID's text, in every
    spelling PostgreSQL reads, and a text that is no UUID is refused — never
    taken as sixteen raw bytes."""
    for text in (_UUID.hex.upper(), "{" + str(_UUID) + "}", str(_UUID)):
        row = await db.query_one("SELECT $1::uuid AS v", text)
        check(f"the text {text!r} binds as its UUID", row["v"] == _UUID, repr(row["v"]))
    try:
        row = await db.query_one("SELECT $1::uuid AS v", "abcdefghijklmnop")
    except DatabaseError:
        check("sixteen characters bound as a uuid are refused by name", True)
    else:
        check(
            "sixteen characters bound as a uuid are refused by name",
            False,
            f"read {row['v']!r}",
        )


def _run_routes(stored: dict[int, _Stored]) -> None:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    env = {
        "PYTHONPATH": scripts_dir + (os.pathsep + existing if existing else ""),
        "DATABASE_URL": DB_URL,
        CHILD_ENV: "1",
    }
    one: dict[int, _Answer] = {}
    listed: dict[int, _Answer] = {}
    with AppRunner(f"{Path(__file__).stem}:app", port=ROUTE_PORT, env=env):
        conn = http.client.HTTPConnection("127.0.0.1", ROUTE_PORT, timeout=10)
        try:
            for sample in CORPUS:
                where = stored[id(sample)]
                if where.refusal is not None:
                    continue
                one[id(sample)] = _request(
                    conn, "GET", f"/rr/{where.table}/{where.row_id}"
                )
                listed[id(sample)] = _request(
                    conn,
                    "GET",
                    f"/rrl/{where.table}?limit=1&offset={where.offset}",
                )
            _check_keys(conn)
            _check_pages(conn)
        finally:
            conn.close()
    run_audit(_route_codecs(stored, one, listed), KNOWN_OPEN, CORPUS)
    _check_same_bytes("select_one", stored, one)
    _check_same_bytes("select_list", stored, listed)


# Failures owned by an open plan row (docs/internal/scale/ScaleOutPlan.md §0).
KNOWN_OPEN: dict[tuple[str, Kind], str] = {}


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(_create_tables(db))
        run_audit(_codecs(_Harness(loop, db)), KNOWN_OPEN, CORPUS)
        loop.run_until_complete(_unsigned_array(db))
        loop.run_until_complete(_uuid_text_binds(db))
        stored = loop.run_until_complete(_store_for_routes(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    _run_routes(stored)
    return finish()


if __name__ == "__main__":
    run_main(main)
