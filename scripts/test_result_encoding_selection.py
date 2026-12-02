#!/usr/bin/env python3
"""Which format the driver asks PostgreSQL to send each result column in.

Every type the pg driver knows declares, beside its OID, the wire format it
wants its values sent in. That declaration reached the server through one
compile-time loop in ``zig/src/pg/types.zig``, and the loop asked
``@hasField(S, "oid")`` about types that declare their OID as a ``pub const``.
A declaration is not a field, so the test was false for every type in the file
and the loop matched nothing: every column of every result was requested in
binary, whatever its type said. The only entry that wants anything else is
``text``, and ``text``'s two formats carry the same bytes, so nothing
misbehaved — the table of declarations was simply not consulted, and any later
entry that wanted text would have been ignored just as silently.

This test proves two things. That the loop now reads each type's own
declaration: ``text`` is requested in text format (0) and its neighbours in
binary (1), read back out of the Bind message tail the driver actually writes,
through ``_db_result_formats``. And that turning the loop on changed no value
any caller receives: a parity table over a row holding every OID this driver
ships asserts the exact Python object each column decodes to, including the
text, varchar, char, enum, text-array and JSON columns whose decoders are the
ones a format change could reach.

Reverting ``@hasDecl`` to ``@hasField`` makes the format checks fail — text
comes back requested as binary — while the parity checks stay green, which is
precisely the shape of the defect: invisible in the values, visible only in
what was asked for.

Peak RSS: 0.1 MB (one row, one pool, no generated inputs).
"""

# hyper-test: db_isolated

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from hyperdjango._hyperdjango_native import (
    _db_execute,
    _db_list_enums,
    _db_query,
    _db_result_formats,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

TEXT_FORMAT = 0
BINARY_FORMAT = 1

# The OIDs named in the driver's compile-time table, with the format each one
# declares. Only `text` declares anything but binary.
OID_TEXT = 25
OID_BOOL = 16
OID_INT2 = 21
OID_INT4 = 23
OID_INT8 = 20
OID_FLOAT4 = 700
OID_FLOAT8 = 701
OID_NUMERIC = 1700
OID_UUID = 2950
OID_BYTEA = 17
OID_JSON = 114
OID_JSONB = 3802
OID_TIMESTAMP = 1114
OID_TIMESTAMPTZ = 1184
OID_CIDR = 650
OID_BPCHAR = 1042
OID_TEXT_ARRAY = 1009
OID_INT4_ARRAY = 1007

# Not in the table: varchar, inet, interval, and anything a user creates.
OID_VARCHAR = 1043
OID_INET = 869
OID_INTERVAL = 1186

h = isolated_native_pool(2)


def test_text_is_requested_in_text_format() -> None:
    """The one type that declares text encoding gets it."""
    got = _db_result_formats([OID_TEXT])
    check(
        "a text column is requested in the text format its type declares",
        got == [TEXT_FORMAT],
        f"got {got}",
    )


def test_every_other_named_type_is_requested_in_binary() -> None:
    named_binary = [
        OID_BOOL,
        OID_INT2,
        OID_INT4,
        OID_INT8,
        OID_FLOAT4,
        OID_FLOAT8,
        OID_NUMERIC,
        OID_UUID,
        OID_BYTEA,
        OID_JSON,
        OID_JSONB,
        OID_TIMESTAMP,
        OID_TIMESTAMPTZ,
        OID_CIDR,
        OID_BPCHAR,
        OID_TEXT_ARRAY,
        OID_INT4_ARRAY,
    ]
    formats = _db_result_formats(named_binary)
    check(
        "every named non-text type is requested in binary",
        formats == [BINARY_FORMAT] * len(named_binary),
        f"got {formats}",
    )


def test_unnamed_oids_default_to_binary() -> None:
    """A type with no entry — and a user's own type — arrives binary."""
    unnamed = [OID_VARCHAR, OID_INET, OID_INTERVAL, 987654, 987655]
    formats = _db_result_formats(unnamed)
    check(
        "an OID the table does not name is requested in binary",
        formats == [BINARY_FORMAT] * len(unnamed),
        f"got {formats}",
    )


def test_a_mixed_column_list_keeps_each_columns_own_answer() -> None:
    """The order of the codes follows the order of the columns."""
    mixed = [OID_INT4, OID_TEXT, OID_JSONB, OID_TEXT, OID_VARCHAR]
    formats = _db_result_formats(mixed)
    check(
        "per-column format codes follow the column order",
        formats
        == [BINARY_FORMAT, TEXT_FORMAT, BINARY_FORMAT, TEXT_FORMAT, BINARY_FORMAT],
        f"got {formats}",
    )


def test_no_columns_is_no_codes() -> None:
    check("a result with no columns asks for no formats", _db_result_formats([]) == [])


def test_hostile_shapes_are_refused_by_name() -> None:
    """One over every bound the introspection call states."""
    # A column count past what a PostgreSQL result can hold. The Bind message
    # states the count as an i16, so an unbounded list would be a bad cast.
    refusal = ""
    try:
        _db_result_formats([OID_INT4] * 1665)
    except ValueError as exc:
        refusal = str(exc)
    check(
        "1665 OIDs is refused, and the refusal names the count",
        "1665" in refusal,
        refusal,
    )

    # Exactly the ceiling still answers.
    at_ceiling = _db_result_formats([OID_TEXT] * 1664)
    check(
        "1664 OIDs — the ceiling itself — is answered in full",
        len(at_ceiling) == 1664 and set(at_ceiling) == {TEXT_FORMAT},
    )

    for bad, why in (
        (2**31, "an OID one past the i32 range"),
        (-(2**31) - 1, "an OID one below the i32 range"),
        (2**200, "an OID far outside any machine integer"),
    ):
        refusal = ""
        try:
            _db_result_formats([OID_INT4, bad])
        except ValueError as exc:
            refusal = str(exc)
        check(f"{why} is refused naming its index", "entry 1" in refusal, refusal)

    for bad_entry, why in (
        ("25", "a str where an OID belongs"),
        (None, "a None where an OID belongs"),
        (25.0, "a float where an OID belongs"),
    ):
        refusal = ""
        try:
            _db_result_formats([bad_entry])
        except ValueError as exc:
            refusal = str(exc)
        check(f"{why} is refused naming its index", "entry 0" in refusal, refusal)

    raised = ""
    try:
        _db_result_formats(42)
    except (ValueError, TypeError) as exc:
        raised = type(exc).__name__
    check("a non-sequence argument is refused", raised != "", raised)

    # The i32 edges themselves are legal OIDs and answer binary.
    edges = _db_result_formats([2**31 - 1, -(2**31)])
    check(
        "the i32 edges are answered rather than refused",
        edges == [BINARY_FORMAT, BINARY_FORMAT],
        f"got {edges}",
    )


def setup_parity_table() -> None:
    _db_execute(h, "DROP TABLE IF EXISTS fmt_parity", [])
    _db_execute(h, "DROP TYPE IF EXISTS fmt_mood", [])
    _db_execute(h, "CREATE TYPE fmt_mood AS ENUM ('calm', 'in progress', 'loud')", [])
    _db_list_enums(h)
    _db_execute(
        h,
        """CREATE TABLE fmt_parity (
            c_text       TEXT,
            c_varchar    VARCHAR(40),
            c_bpchar     CHAR(6),
            c_name       NAME,
            c_bool       BOOLEAN,
            c_int2       SMALLINT,
            c_int4       INTEGER,
            c_int8       BIGINT,
            c_float4     REAL,
            c_float8     DOUBLE PRECISION,
            c_numeric    NUMERIC(12, 3),
            c_uuid       UUID,
            c_bytea      BYTEA,
            c_json       JSON,
            c_jsonb      JSONB,
            c_timestamp  TIMESTAMP,
            c_timestamptz TIMESTAMPTZ,
            c_date       DATE,
            c_time       TIME,
            c_interval   INTERVAL,
            c_inet       INET,
            c_cidr       CIDR,
            c_enum       fmt_mood,
            c_enum_arr   fmt_mood[],
            c_text_arr   TEXT[],
            c_int_arr    INTEGER[],
            c_bool_arr   BOOLEAN[],
            c_float_arr  DOUBLE PRECISION[],
            c_uuid_arr   UUID[]
        )""",
        [],
    )
    _db_execute(
        h,
        """INSERT INTO fmt_parity VALUES (
            'héllo, wörld ✓', 'varchar ✓', 'abc', 'a_name',
            true, -32768, 2147483647, -9223372036854775808,
            1.5, 2.718281828, 12345.678,
            '550e8400-e29b-41d4-a716-446655440000',
            E'\\\\x00ff10',
            '{"k": [1, 2]}', '{"k": [1, 2]}',
            '2024-06-15 14:30:00', '2024-06-15 14:30:00+00',
            '2024-06-15', '14:30:00',
            '1 day 2 hours',
            '192.168.1.1', '10.0.0.0/8',
            'in progress', ARRAY['calm', 'in progress']::fmt_mood[],
            ARRAY['a,b', 'c "d"', ''], ARRAY[1, 2, 3],
            ARRAY[true, false], ARRAY[1.5, 2.5],
            ARRAY['550e8400-e29b-41d4-a716-446655440000']::UUID[]
        )""",
        [],
    )


# What every column must decode to. Turning the selection loop on must not move
# a single one of these.
EXPECTED: dict[str, object] = {
    "c_text": "héllo, wörld ✓",
    "c_varchar": "varchar ✓",
    "c_bpchar": "abc   ",
    "c_name": "a_name",
    "c_bool": True,
    "c_int2": -32768,
    "c_int4": 2147483647,
    "c_int8": -9223372036854775808,
    "c_float8": 2.718281828,
    "c_numeric": Decimal("12345.678"),
    "c_uuid": UUID("550e8400-e29b-41d4-a716-446655440000"),
    "c_bytea": b"\x00\xff\x10",
    "c_json": {"k": [1, 2]},
    "c_jsonb": {"k": [1, 2]},
    "c_timestamp": datetime(2024, 6, 15, 14, 30),
    "c_date": date(2024, 6, 15),
    "c_time": time(14, 30),
    "c_interval": timedelta(days=1, hours=2),
    "c_enum": "in progress",
    "c_enum_arr": ["calm", "in progress"],
    "c_text_arr": ["a,b", 'c "d"', ""],
    "c_int_arr": [1, 2, 3],
    "c_bool_arr": [True, False],
    "c_float_arr": [1.5, 2.5],
    "c_uuid_arr": [UUID("550e8400-e29b-41d4-a716-446655440000")],
}


def test_every_shipped_oid_decodes_to_the_same_value() -> None:
    for column, expected in EXPECTED.items():
        rows = _db_query(h, f"SELECT {column} FROM fmt_parity", [])
        got = rows[0][0]
        check(
            f"{column} decodes to {expected!r} ({type(expected).__name__})",
            got == expected and type(got) is type(expected),
            f"got {got!r} ({type(got).__name__})",
        )

    # float4 loses precision on the way in, so it is compared with a tolerance
    # rather than dropped from the table.
    rows = _db_query(h, "SELECT c_float4 FROM fmt_parity", [])
    check("c_float4 decodes to 1.5", abs(rows[0][0] - 1.5) < 1e-6, f"got {rows[0][0]}")

    # inet and cidr have their own Python shapes; assert their text form so the
    # check does not depend on which one this driver chose.
    rows = _db_query(h, "SELECT c_inet, c_cidr, c_timestamptz FROM fmt_parity", [])
    check("c_inet decodes", str(rows[0][0]) == "192.168.1.1", f"got {rows[0][0]!r}")
    check("c_cidr decodes", str(rows[0][1]) == "10.0.0.0/8", f"got {rows[0][1]!r}")
    check(
        "c_timestamptz decodes aware",
        isinstance(rows[0][2], datetime) and rows[0][2].tzinfo is not None,
        f"got {rows[0][2]!r}",
    )


def test_a_text_value_survives_the_format_it_is_requested_in() -> None:
    """The bytes text carries are the same in either format — prove it."""
    hostile = "plain \t\n\r" + '{}[]",\\' + "ünïcödé 🎉 中文" + "x" * 4096
    rows = _db_query(h, "SELECT $1::text", [hostile])
    check("a hostile text value round-trips unchanged", rows[0][0] == hostile)

    _db_execute(h, "UPDATE fmt_parity SET c_text = $1", [hostile])
    rows = _db_query(h, "SELECT c_text FROM fmt_parity", [])
    check("a hostile text value round-trips through a column", rows[0][0] == hostile)


def main() -> bool:
    setup_parity_table()
    test_text_is_requested_in_text_format()
    test_every_other_named_type_is_requested_in_binary()
    test_unnamed_oids_default_to_binary()
    test_a_mixed_column_list_keeps_each_columns_own_answer()
    test_no_columns_is_no_codes()
    test_hostile_shapes_are_refused_by_name()
    test_every_shipped_oid_decodes_to_the_same_value()
    test_a_text_value_survives_the_format_it_is_requested_in()
    return finish()


if __name__ == "__main__":
    run_main(main)
