"""A list parameter's elements reach the column as themselves, or not at all.

What was wrong
--------------
``pyListToPgArray`` (the native encoder that turns a flat Python list or tuple
into a PostgreSQL array literal) handled ``None``, ``str`` and a nested
sequence, then fell through to ``pyObjToText``, whose own fallback is
``PyObject_Str``. For any other element type the column therefore received the
Python REPR of the value.

``[b"\\x01\\x02"]`` bound to a ``bytea[]`` column — a type ``TYPE_SUPPORT.md``
documents as ``list[bytes]`` — was written as the seven characters ``b'\\x01\\x02'``
and read back as ``[b"b'x01x02'"]``: the array parser then ate the backslashes,
so the original bytes are not recoverable from what was stored. No error, no
warning. An ``enum`` member in a list reached a ``text[]`` column as
``"Colour.RED"`` rather than ``"red"``, though the scalar path unwraps it. An
object of any other type arrived as ``<x object at 0x…>``.

The scalar bind path has had the right answer since it was fixed: a ``bytes``
parameter is bound as a raw slice and sent by the bytea encoder. Only the array
element path was still substituting a repr.

Why it mattered
---------------
Silent, unrecoverable corruption of a documented supported type, on a write
that reports success. A row holding a repr is well-formed, so nothing
downstream — no constraint, no read, no test that only checks for an exception
— can tell it from data.

The fix
-------
``writePgArrayElement`` is now a ladder over the types the encoder can actually
render: ``None`` → ``NULL``; ``str`` → quoted and escaped; ``bytes`` /
``bytearray`` → the quoted ``bytea`` hex literal, which is the array
counterpart of the scalar branch; a nested sequence → recursed into, bounded by
PostgreSQL's own six-dimension maximum; ``bool``/``int``/``float`` → the bare
token; ``dict`` → quoted JSON; an enum member → its value, the same unwrap the
scalar path performs; and the types whose ``str()`` IS the PostgreSQL text form
(Decimal, date/time/datetime/timedelta, UUID, IP address and network) → that
text. Anything else is a ``TypeError`` naming the element's index and type.

What this proves
----------------
Every check asserts on the value read back out of the column, because the
defect always produced a well-formed row.

  * ``bytea[]`` with ``[b"\\x01\\x02", b""]`` reads back equal, including a
    value carrying NULs, high bytes, a quote, a brace, a comma and a backslash;
  * a ``bytearray`` element reads back as the same bytes;
  * an enum member in a list is stored as its value, and an IntEnum as its int;
  * each unencodable element type — a plain object, a set, an app class, a
    complex number — is refused by a ``TypeError`` naming the type and the
    element's index, and writes NOTHING;
  * the existing ``text[]``, ``integer[]``, ``bigint[]``, ``boolean[]``,
    ``double precision[]``, ``numeric[]``, ``uuid[]``, ``timestamp[]``,
    ``date[]`` and empty-array shapes are unchanged, including a ``text[]``
    element that is the literal word NULL, an empty string, and one carrying
    quotes, braces, commas and backslashes;
  * ``inet[]``, ``cidr[]`` and ``interval[]`` — array OIDs the native row
    DECODER does not know, so they are read back as text — hold the values
    PostgreSQL parsed, not a repr.

Reverting only the fix — restoring the ``pyObjToText`` fall-through for every
non-str, non-None, non-sequence element — fails the bytea, bytearray and enum
checks with a repr in the column and the refusal checks with no exception.

Run:  uv run hyper-test array_element_encoding

Measured peak RSS: 39 MB (the runner's "Heaviest" table; the file finishes in
well under a second, so the run JSON's sampler records no sample of its own).
"""

# hyper-test: db_isolated

import asyncio
import datetime
import decimal
import enum
import ipaddress
import uuid

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

# A FRESH table per case. The native prepared-statement cache is keyed by SQL
# TEXT alone, so reusing one table name would make every later case bind against
# the FIRST case's pinned parameter types.
TABLE_PREFIX = "test_array_elem"
_table_seq = 0


class Colour(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 7


async def _fresh(db: Database, pg_type: str) -> str:
    global _table_seq
    _table_seq += 1
    table = f"{TABLE_PREFIX}_{_table_seq}"
    await db.execute(f"CREATE TABLE {table} (v {pg_type})")
    return table


async def _round_trip(
    db: Database, pg_type: str, value: object, col: str = "v"
) -> tuple[object, str]:
    """Write `value`, read it back, and report a server refusal as a value.

    A broken element encoding does not only produce a wrong array — for some
    values it produces a literal PostgreSQL will not parse at all. That is
    still this file's subject, so it has to be a FAILED CHECK naming the case,
    not an exception that ends the run before the remaining cases are tried.
    """
    table = await _fresh(db, pg_type)
    try:
        await db.execute(f"INSERT INTO {table} (v) VALUES ($1)", value)
    except BaseException as exc:  # noqa: BLE001 — reported as a failed check below
        return None, f"{type(exc).__name__}: {exc}"
    rows = await db.query(f"SELECT {col} AS got FROM {table}")
    return rows[0]["got"], ""


# (label, column type, value) — the shapes that were corrupt, and the shapes
# that must stay exactly as they were.
CASES: list[tuple[str, str, object]] = [
    ("bytea[] two values", "bytea[]", [b"\x01\x02", b""]),
    (
        "bytea[] hostile bytes",
        "bytea[]",
        [b"\x00\xff\xfe", b'quote"brace{comma,back\\slash', b"\n\t\r"],
    ),
    ("bytea[] single", "bytea[]", [b"\x01\x02"]),
    ("bytea[] with NULL", "bytea[]", [b"\x01", None, b"\x02"]),
    ("text[] plain", "text[]", ["a", "b"]),
    ("text[] punctuation", "text[]", ["a", 'b"c', "d\\e", "{f,g}", "", None]),
    ("text[] the word NULL", "text[]", ["NULL", "null"]),
    ("integer[]", "integer[]", [1, -2147483648, 3]),
    ("bigint[]", "bigint[]", [9223372036854775807, -9223372036854775808]),
    ("boolean[]", "boolean[]", [True, False]),
    ("double precision[]", "double precision[]", [0.1, 2.5, -0.0]),
    (
        "numeric[]",
        "numeric[]",
        [decimal.Decimal("1.50"), decimal.Decimal(2), decimal.Decimal("1E+20")],
    ),
    ("uuid[]", "uuid[]", [uuid.UUID(int=1), uuid.UUID(int=2)]),
    (
        "timestamp[]",
        "timestamp[]",
        [datetime.datetime(2020, 1, 1), datetime.datetime(1999, 12, 31, 23, 59, 59)],
    ),
    ("date[]", "date[]", [datetime.date(2020, 1, 1)]),
    ("empty integer[]", "integer[]", []),
]

# Array OIDs the native ROW DECODER does not know (it hands back the raw wire
# bytes as a hex string) but whose ENCODE side this file is about. Read as text
# so the check is about what PostgreSQL stored, which is the question here.
TEXT_RENDERED: list[tuple[str, str, object, str]] = [
    (
        "inet[]",
        "inet[]",
        [ipaddress.IPv4Address("192.0.2.1"), ipaddress.IPv6Address("2001:db8::1")],
        "{192.0.2.1,2001:db8::1}",
    ),
    (
        "cidr[]",
        "cidr[]",
        [ipaddress.IPv4Network("10.0.0.0/8")],
        "{10.0.0.0/8}",
    ),
    (
        "interval[]",
        "interval[]",
        [datetime.timedelta(days=2, seconds=5)],
        '{"2 days 00:00:05"}',
    ),
]

# Value → what the column must hold afterwards, where the two differ in type.
EXPECTED: dict[str, object] = {
    "bytearray[]": [b"\x00\xab"],
    "enum[] in text[]": ["red", "plain"],
    "IntEnum[] in integer[]": [7, 1],
}


async def check_documented_shapes(db: Database) -> None:
    for label, pg_type, value in CASES:
        got, refused = await _round_trip(db, pg_type, value)
        check(
            f"{label}: reads back equal",
            got == value,
            f"wrote={value!r} read={got!r}{' — ' + refused if refused else ''}",
        )


async def check_text_rendered_shapes(db: Database) -> None:
    for label, pg_type, value, expected in TEXT_RENDERED:
        got, refused = await _round_trip(db, pg_type, value, col="v::text")
        check(
            f"{label}: PostgreSQL stores the values, not their reprs",
            got == expected,
            f"wrote={value!r} stored={got!r} expected={expected!r}"
            f"{' — ' + refused if refused else ''}",
        )


async def check_bytearray_element(db: Database) -> None:
    got, refused = await _round_trip(db, "bytea[]", [bytearray(b"\x00\xab")])
    check(
        "a bytearray element reads back as the same bytes",
        got == EXPECTED["bytearray[]"],
        f"read={got!r}{' — ' + refused if refused else ''}",
    )


async def check_enum_elements(db: Database) -> None:
    got, refused = await _round_trip(db, "text[]", [Colour.RED, "plain"])
    check(
        "an enum member in a list is stored as its value, not 'Colour.RED'",
        got == EXPECTED["enum[] in text[]"],
        f"read={got!r}{' — ' + refused if refused else ''}",
    )
    got, refused = await _round_trip(db, "integer[]", [Level.HIGH, 1])
    check(
        "an IntEnum member in a list is stored as its int",
        got == EXPECTED["IntEnum[] in integer[]"],
        f"read={got!r}{' — ' + refused if refused else ''}",
    )


async def check_unencodable_elements_are_refused(db: Database) -> None:
    class Widget:
        pass

    for label, value in (
        ("a plain object", object()),
        ("a set", {1, 2}),
        ("an app class", Widget()),
        ("a complex number", complex(1, 2)),
    ):
        table = await _fresh(db, "text[]")
        raised: BaseException | None = None
        try:
            await db.execute(f"INSERT INTO {table} (v) VALUES ($1)", ["ok", value])
        except BaseException as exc:  # noqa: BLE001 — recorded, then asserted on
            raised = exc
        type_name = type(value).__name__
        check(
            f"{label} as an element is a TypeError naming {type_name!r}",
            isinstance(raised, TypeError) and type_name in str(raised),
            f"raised={raised!r}",
        )
        check(
            f"{label} as an element names which element it was",
            isinstance(raised, TypeError) and "element 1" in str(raised),
            f"raised={raised!r}",
        )
        rows = await db.query(f"SELECT v FROM {table}")
        check(
            f"{label} as an element writes nothing",
            rows == [],
            f"rows={rows!r}",
        )


async def main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await check_documented_shapes(db)
        await check_text_rendered_shapes(db)
        await check_bytearray_element(db)
        await check_enum_elements(db)
        await check_unencodable_elements_are_refused(db)
        for n in range(1, _table_seq + 1):
            await db.execute(f"DROP TABLE IF EXISTS {TABLE_PREFIX}_{n}")
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
