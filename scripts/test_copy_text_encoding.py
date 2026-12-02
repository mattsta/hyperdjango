"""A COPY row holds the row the caller passed, byte for byte.

What was wrong
--------------
``Database.copy_from`` built each line of the COPY wire protocol as
``"\\t".join(str(v) for v in row) + "\\n"`` and handed it to the server
verbatim. PostgreSQL's COPY *text* format is not tab-separated values: inside a
field a backslash introduces an escape, a tab ends the field, a newline ends the
ROW, and the two characters ``\\N`` are SQL NULL. None of that was escaped and
``None`` was stringified.

So one caller-supplied value decided how many rows landed in the table and what
was in them. ``"ok\\n999\\tinjected-by-a-value"`` written into a two-column
table produced TWO rows — one of which the caller never passed — with no error
and a reported rowcount of 2. ``C:\\new\\table`` was stored as
``C:`` + LF + ``ew`` + TAB + ``able``. The four characters ``\\N`` became SQL
NULL. ``None`` became the string ``"None"``. A value holding only a tab was a
``DatabaseError`` from the server, so the corruption was data-dependent: the
happy-path test passed and real data failed, or worse, did not.

Why it mattered
---------------
This is the bulk-import path the README advertises at "42.8x faster than
individual INSERTs" — the path a caller reaches for precisely when the data is
large enough that nobody reads it afterwards. It is the COPY equivalent of SQL
injection: a value chooses the row count and the row contents.

The fix
-------
One encoder. ``pg_text_of`` says what a Python value's PostgreSQL text form is —
the same text the bind-parameter path sends, so a COPY row equals the INSERT
row for the same value — ``encode_copy_field`` frames that text for the COPY
wire (escaping backslash, tab, newline, carriage return, and the other bytes
PostgreSQL's own COPY TO escapes; ``None`` is ``\\N``), and ``encode_copy_row``
joins the fields. A type the encoder does not know is a ``TypeError`` naming it
rather than its ``repr`` written into a column. ``decode_copy_row`` is the
inverse, for the lines ``copy_to`` returns.

What this proves
----------------
Every check asserts on the rows PostgreSQL ends up holding — the count and the
values — never on the absence of an exception, because the corruption was
always a well-formed row.

  * each meaningful byte (backslash, tab, LF, CR, the literal ``\\N``, the word
    "None", a NUL-free control character) round-trips through COPY equal to
    what the identical value INSERTs, one row per row passed;
  * the row-injection value adds exactly ONE row and that row holds the whole
    value, including its newline and tab;
  * ``None`` is SQL NULL, in a text column and in an integer column;
  * every type the ORM row path accepts — str, int, bool, float (including NaN
    and the infinities), bytes, Decimal, datetime/date/time/timedelta, UUID,
    IP address and network, dict, list — round-trips through COPY identically
    to the same value written with a bind parameter;
  * an enum member is stored as its value, as it is for a bind parameter;
  * a type the encoder cannot render is a ``TypeError`` naming the type, and
    NOTHING is written;
  * a COPY TO line reads back through ``decode_copy_row`` as the values that
    went in, tabs and newlines included.

Reverting only the fix — restoring the ``"\\t".join(str(v) ...)`` line in
``copy_from`` — fails the injection, escaping, None and type-parity checks with
the wrong row count or the wrong value.

Run:  uv run hyper-test copy_text_encoding

Measured peak RSS: 53 MB (the runner's "Heaviest" table; the file finishes in
well under a second, so the run JSON's sampler records no sample of its own).
"""

# hyper-test: db_isolated

import asyncio
import datetime
import decimal
import enum
import ipaddress
import uuid

from hyperdjango.database import (
    Database,
    decode_copy_row,
    encode_copy_field,
    encode_copy_row,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

# A FRESH table per case. The native prepared-statement cache is keyed by SQL
# TEXT alone, so reusing one table name would make every later case bind against
# the FIRST case's pinned parameter types.
TABLE_PREFIX = "test_copy_text"
_table_seq = 0


class Colour(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 7


# Values whose bytes mean something to the COPY text format. Each is an
# ordinary string a caller could hold; none is exotic.
MEANINGFUL: list[tuple[str, str]] = [
    ("plain", "hello"),
    ("windows path", "C:\\new\\table"),
    ("tab inside", "first\tsecond"),
    ("newline inside", "line one\nline two"),
    ("carriage return", "a\rb"),
    ("literal backslash-N", "\\N"),
    ("the word None", "None"),
    ("every meaningful byte", "a\\b\tc\nd\re\\Nf"),
    ("control characters", "\b\f\v"),
    ("unicode", "héllo ☃"),
    ("empty string", ""),
]


async def _fresh(db: Database, ddl: str) -> str:
    global _table_seq
    _table_seq += 1
    table = f"{TABLE_PREFIX}_{_table_seq}"
    await db.execute(f"CREATE TABLE {table} ({ddl})")
    return table


async def _values(db: Database, table: str, col: str = "v") -> list[object]:
    rows = await db.query(f"SELECT {col} FROM {table} ORDER BY id")
    return [r[col] for r in rows]


async def _copy(
    db: Database, table: str, cols: list[str], rows: list[list[object]]
) -> tuple[int, str]:
    """COPY, reporting a server refusal as a value rather than propagating it.

    A broken encoding does not only produce wrong rows — for some values it
    desynchronises the COPY stream and the server errors. That is still this
    file's subject, so it has to be a FAILED CHECK naming the case, not an
    exception that ends the run before the remaining cases are tried.
    """
    try:
        return await db.copy_from(table, cols, rows), ""
    except TypeError:
        raise
    except BaseException as exc:  # noqa: BLE001 — reported as a failed check below
        return -1, f"{type(exc).__name__}: {exc}"


async def check_meaningful_bytes(db: Database) -> None:
    """Each meaningful byte round-trips, one row per row passed."""
    for label, value in MEANINGFUL:
        table = await _fresh(db, "id integer, v text")
        await db.execute(f"INSERT INTO {table} (id, v) VALUES ($1, $2)", 1, value)
        copied, refused = await _copy(db, table, ["id", "v"], [[2, value]])
        stored = await _values(db, table)
        check(
            f"{label}: COPY writes exactly one row",
            copied == 1 and len(stored) == 2,
            f"copy_from returned {copied}{' — ' + refused if refused else ''}, "
            f"table holds {len(stored)} row(s): {stored!r}",
        )
        check(
            f"{label}: the COPY row equals the INSERT row",
            len(stored) == 2 and stored[0] == stored[1] == value,
            f"insert={stored[0] if stored else None!r} "
            f"copy={stored[1] if len(stored) > 1 else None!r} wrote={value!r}"
            f"{' — ' + refused if refused else ''}",
        )


async def check_row_injection(db: Database) -> None:
    """A value cannot decide how many rows land in the table."""
    hostile = "ok\n999\tinjected-by-a-value"
    table = await _fresh(db, "id integer, v text")
    copied, _refused = await _copy(db, table, ["id", "v"], [[2, hostile]])
    rows = await db.query(f"SELECT id, v FROM {table} ORDER BY id")
    check(
        "a value carrying a newline and a tab adds exactly one row",
        copied == 1 and len(rows) == 1,
        f"copy_from returned {copied}, table holds {len(rows)} row(s): "
        f"{[(r['id'], r['v']) for r in rows]!r}",
    )
    check(
        "the injected row's id is the caller's, not the value's",
        len(rows) == 1 and rows[0]["id"] == 2,
        f"rows={[(r['id'], r['v']) for r in rows]!r}",
    )
    check(
        "the whole hostile value is in the one column it was passed for",
        len(rows) == 1 and rows[0]["v"] == hostile,
        f"stored={rows[0]['v']!r} wrote={hostile!r}" if rows else "no rows",
    )

    # The same shape with more rows after it: a broken line would consume the
    # following row's fields and shift everything.
    table = await _fresh(db, "id integer, v text")
    copied, _refused = await _copy(
        db, table, ["id", "v"], [[1, hostile], [2, "second"], [3, "third"]]
    )
    rows = await db.query(f"SELECT id, v FROM {table} ORDER BY id")
    check(
        "a hostile row does not shift the rows after it",
        copied == 3
        and [(r["id"], r["v"]) for r in rows]
        == [(1, hostile), (2, "second"), (3, "third")],
        f"copied={copied} rows={[(r['id'], r['v']) for r in rows]!r}",
    )


async def check_none_is_null(db: Database) -> None:
    """None is SQL NULL, not the four characters "None"."""
    table = await _fresh(db, "id integer, v text")
    _copied, refused = await _copy(db, table, ["id", "v"], [[1, None]])
    stored = await _values(db, table)
    check(
        "None in a text column is SQL NULL",
        stored == [None],
        f"stored={stored!r}{' — ' + refused if refused else ''}",
    )

    table = await _fresh(db, "id integer, v integer")
    _copied, refused = await _copy(db, table, ["id", "v"], [[1, None]])
    stored = await _values(db, table)
    check(
        "None in an integer column is SQL NULL",
        stored == [None],
        f"stored={stored!r}{' — ' + refused if refused else ''}",
    )

    # The string "\N" must NOT become NULL.
    table = await _fresh(db, "id integer, v text")
    _copied, refused = await _copy(db, table, ["id", "v"], [[1, "\\N"], [2, None]])
    stored = await _values(db, table)
    check(
        "the two-character string backslash-N is text, and None beside it is NULL",
        stored == ["\\N", None],
        f"stored={stored!r}{' — ' + refused if refused else ''}",
    )


# (label, column type, value) — every type the ORM row path puts on the wire.
TYPE_CASES: list[tuple[str, str, object]] = [
    ("text", "text", "plain text"),
    ("int4", "integer", -2147483648),
    ("int8", "bigint", 9223372036854775807),
    ("bigint-beyond-i64", "numeric", 10**30),
    ("bool-true", "boolean", True),
    ("bool-false", "boolean", False),
    ("float8", "double precision", 0.1),
    ("float8-neg0", "double precision", -0.0),
    ("float8-tiny", "double precision", 5e-324),
    ("float8-huge", "double precision", 1.7976931348623157e308),
    ("float8-nan", "double precision", float("nan")),
    ("float8-inf", "double precision", float("inf")),
    ("float8-neg-inf", "double precision", float("-inf")),
    ("bytea", "bytea", b"\x00\x01\xff\xfe binary \n\t\\"),
    ("bytea-empty", "bytea", b""),
    ("bytearray", "bytea", bytearray(b"\x00\xab")),
    ("numeric", "numeric", decimal.Decimal("-12345678901234567890.0987654321")),
    ("numeric-exp", "numeric", decimal.Decimal("1E+20")),
    ("uuid", "uuid", uuid.UUID("2f1c2e7a-0000-4000-8000-1234567890ab")),
    ("timestamp", "timestamp", datetime.datetime(1999, 12, 31, 23, 59, 59, 123456)),
    (
        "timestamptz",
        "timestamptz",
        datetime.datetime(2026, 7, 1, 12, 0, 0, 500, tzinfo=datetime.UTC),
    ),
    ("date", "date", datetime.date(1999, 1, 2)),
    ("time", "time", datetime.time(23, 59, 59, 999999)),
    (
        "interval",
        "interval",
        datetime.timedelta(days=400, seconds=3661, microseconds=7),
    ),
    ("inet4", "inet", ipaddress.IPv4Address("192.0.2.1")),
    ("inet6", "inet", ipaddress.IPv6Address("2001:db8::1")),
    ("cidr", "cidr", ipaddress.IPv4Network("10.0.0.0/8")),
    ("jsonb", "jsonb", {"a": 1, "b": [1, 2, {"c": None}], "u": "☃"}),
    ("int4[]", "integer[]", [1, 2, 3]),
    ("text[]", "text[]", ["a", 'b"c', "d\\e", None]),
    ("text[]-hostile", "text[]", ["with\ttab", "with\nnewline", "{brace}", "NULL"]),
    ("bool[]", "boolean[]", [True, False]),
    ("enum-value", "text", Colour.RED),
    ("int-enum-value", "integer", Level.HIGH),
]


async def check_type_parity(db: Database) -> None:
    """Every type the row path accepts stores the same value through COPY as
    through a bind parameter."""
    for label, pg_type, value in TYPE_CASES:
        table = await _fresh(db, f"id integer, v {pg_type}")
        await db.execute(f"INSERT INTO {table} (id, v) VALUES ($1, $2)", 1, value)
        via_insert = (await _values(db, table))[0]
        copied, refused = await _copy(db, table, ["id", "v"], [[2, value]])
        stored = await _values(db, table)
        via_copy = stored[1] if len(stored) == 2 else None
        # NaN is not equal to itself; compare it the way the type demands.
        if isinstance(via_insert, float) and via_insert != via_insert:
            same = isinstance(via_copy, float) and via_copy != via_copy
        else:
            same = via_copy == via_insert
        check(
            f"{label}: COPY stores what INSERT stores",
            copied == 1 and len(stored) == 2 and same,
            f"insert={via_insert!r} copy={via_copy!r} wrote={value!r} "
            f"rows={len(stored)} copied={copied}{' — ' + refused if refused else ''}",
        )


async def check_unencodable_type_is_refused(db: Database) -> None:
    """A type with no encoding is a TypeError naming it, and nothing is
    written."""

    class Widget:
        pass

    for label, value in (
        ("a plain object", object()),
        ("a set", {1, 2}),
        ("an app class", Widget()),
        ("a complex number", complex(1, 2)),
    ):
        table = await _fresh(db, "id integer, v text")
        raised: BaseException | None = None
        try:
            await db.copy_from(table, ["id", "v"], [[1, value]])
        except TypeError as exc:
            raised = exc
        except BaseException as exc:  # noqa: BLE001 — recorded, then asserted on
            raised = exc
        type_name = type(value).__name__
        check(
            f"{label} is refused with a TypeError naming {type_name!r}",
            isinstance(raised, TypeError) and type_name in str(raised),
            f"raised={raised!r}",
        )
        stored = await _values(db, table)
        check(
            f"{label} leaves the table empty",
            stored == [],
            f"stored={stored!r}",
        )


async def check_copy_to_round_trip(db: Database) -> None:
    """A COPY TO line reads back as the values that went in."""
    values = ["a\tb", "c\nd", "e\\f", "plain", None]
    table = await _fresh(db, "id integer, v text")
    _copied, refused = await _copy(
        db, table, ["id", "v"], [[i, v] for i, v in enumerate(values)]
    )
    lines = await db.copy_to(f"COPY {table} (id, v) TO STDOUT")
    decoded = [decode_copy_row(line)[1] for line in lines]
    check(
        "decode_copy_row reads back every value COPY wrote",
        decoded == values,
        f"decoded={decoded!r} wrote={values!r}{' — ' + refused if refused else ''}",
    )
    naive = [line.split("\t")[1] if "\t" in line else None for line in lines]
    check(
        "splitting a COPY TO line on a tab is NOT the same answer",
        naive != values,
        f"naive={naive!r}",
    )


def check_encoder_in_isolation() -> None:
    """The encoder's own output, so the rule is visible without a server."""
    check(
        "None encodes as the COPY NULL marker",
        encode_copy_field(None) == "\\N",
        f"got {encode_copy_field(None)!r}",
    )
    check(
        "the string backslash-N is escaped so it is not NULL",
        encode_copy_field("\\N") == "\\\\N",
        f"got {encode_copy_field('\\N')!r}",
    )
    check(
        "a tab and a newline cannot end the field or the row",
        encode_copy_field("a\tb\nc") == "a\\tb\\nc",
        f"got {encode_copy_field('a\tb\nc')!r}",
    )
    row = encode_copy_row([1, "a\tb", None])
    check(
        "a row has exactly one newline, at its end, and one tab per separator",
        row.count("\n") == 1 and row.endswith("\n") and row.count("\t") == 2,
        f"got {row!r}",
    )
    check(
        "bytes encode as a bytea hex literal",
        encode_copy_field(b"\x01\x02") == "\\\\x0102",
        f"got {encode_copy_field(b'\x01\x02')!r}",
    )


async def main() -> bool:
    check_encoder_in_isolation()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await check_meaningful_bytes(db)
        await check_row_injection(db)
        await check_none_is_null(db)
        await check_type_parity(db)
        await check_unencodable_type_is_refused(db)
        await check_copy_to_round_trip(db)
        for n in range(1, _table_seq + 1):
            await db.execute(f"DROP TABLE IF EXISTS {TABLE_PREFIX}_{n}")
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
