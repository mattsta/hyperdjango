"""The PostgreSQL type each Python type is stored and bound as.

One table, ``PG_TYPES``, answers the question for the whole ORM. The column a
model's annotation declares (``price: Decimal`` is ``NUMERIC``) and the cast a
literal takes where nothing beside it types it (``Value(Decimal("1.5"))`` in a
SELECT list is ``$1::NUMERIC``) are two readings of that one table; when they
were two tables — one in the migration engine, one beside the expression
classes, kept apart because each module imports the other's neighbours — a
type added to one was silently missing from the other.

This module imports nothing from the ORM, so every module that has to map a
Python type can import it at the top without a cycle. The gate
``tests/test_one_pg_type_authority.py`` refuses a second such table anywhere
in the package.

The two readings differ where a literal and a column genuinely differ, and
only there (see ``literal_pg_type``): an ``int`` literal has no declared width,
a ``datetime`` or ``time`` literal is zoned or not by its own value, and a
``str`` literal is left to the server's reading.
"""

import datetime
import decimal
import enum
import uuid

from hyperdjango.immortal import pin_constants

__all__ = [
    "COLUMN_TYPES_BY_NAME",
    "INTEGER_COLUMN_RANGES",
    "PG_TYPES",
    "enum_column_type",
    "literal_pg_type",
    "operand_pg_type",
]

#: Python type → the PostgreSQL type a column declared with it holds.
PG_TYPES: frozendict[type, str] = frozendict(
    {
        int: "INTEGER",
        float: "DOUBLE PRECISION",
        str: "TEXT",
        bool: "BOOLEAN",
        dict: "JSONB",
        bytes: "BYTEA",
        datetime.datetime: "TIMESTAMPTZ",
        datetime.date: "DATE",
        datetime.time: "TIME",
        datetime.timedelta: "INTERVAL",
        uuid.UUID: "UUID",
        decimal.Decimal: "NUMERIC",
    }
)

#: The same table keyed by the name an annotation resolves to (``"int"``,
#: ``"Decimal"``, ``"datetime"``), which is what the DDL generator reads — an
#: annotation may be a string under PEP 563. Two names have no class of their
#: own here: ``uuid`` (a string annotation spelled after the module) and
#: ``vector`` (pgvector's type; its dimension comes from ``VectorField``).
#:
#: A sequence — ``list``, ``tuple``, ``set``, ``frozenset``, bare or
#: parameterised — is a ``JSONB`` column, as a ``dict`` is (and a
#: ``frozendict``, read back as one by its field's own reader): one JSON document
#: holds any element type the validation engine reads (members, Decimals,
#: dates and models through their JSON form, read back by the field's own
#: container coercer), where a PostgreSQL array holds one scalar type and no
#: nesting of uneven length. A native array is asked for by naming its type
#: (``Field(db_type="integer[]")``, the type ``postgres.ArrayField`` spells).
#: The sequences are column types only, not literal types: a bound list has two
#: spellings until the server names the parameter's type (see ``extractParams``
#: in ``zig/src/db.zig``), so ``PG_TYPES`` casts none.
COLUMN_TYPES_BY_NAME: frozendict[str, str] = frozendict(
    {
        **{kind.__name__: pg_type for kind, pg_type in PG_TYPES.items()},
        "uuid": PG_TYPES[uuid.UUID],
        "vector": "VECTOR",
        **{
            kind.__name__: PG_TYPES[dict]
            for kind in (list, tuple, set, frozenset, frozendict)
        },
    }
)

_BIGINT_MIN = -(2**63)
_BIGINT_MAX = 2**63 - 1
_INTEGER_MIN = -(2**31)
_INTEGER_MAX = 2**31 - 1

#: The values each PostgreSQL integer column type holds, inclusive, under every
#: spelling a model or the catalogue gives it. A serial is its integer type with
#: a sequence as its default, so it holds the same range: the default auto
#: primary key is SERIAL, a 32-bit column, and an id past 2**31 - 1 names no row
#: of it — bound against it as a parameter, it is an "out of range" error.
INTEGER_COLUMN_RANGES: frozendict[str, tuple[int, int]] = frozendict(
    {
        **dict.fromkeys(("SMALLINT", "INT2", "SMALLSERIAL"), (-(2**15), 2**15 - 1)),
        **dict.fromkeys(
            ("INTEGER", "INT", "INT4", "SERIAL"), (_INTEGER_MIN, _INTEGER_MAX)
        ),
        **dict.fromkeys(("BIGINT", "INT8", "BIGSERIAL"), (_BIGINT_MIN, _BIGINT_MAX)),
    }
)

pin_constants(
    globals(),
    (
        "PG_TYPES",
        "COLUMN_TYPES_BY_NAME",
        "INTEGER_COLUMN_RANGES",
        "_BIGINT_MIN",
        "_BIGINT_MAX",
        "_INTEGER_MIN",
        "_INTEGER_MAX",
    ),
)


def literal_pg_type(value: object) -> str | None:
    """The type a literal binds as where nothing beside it types it; None = untyped.

    A bound parameter reaches the server untyped, and the server infers its
    type from where it stands: beside a column it takes the column's type, but
    in a CASE branch, a COALESCE of literals, a bare SELECT item or arithmetic
    over a column of another type it has nothing to go on, and it is read as
    text or as the other operand's type. There it is cast to what this returns:
    the column type ``PG_TYPES`` names, except where a literal differs from a
    column.

    Decided by the exact type, so an ``int`` subclass such as an ``IntEnum``
    member — whose bound form is the driver's to choose — is left untyped. An
    ``int`` is ``BIGINT`` (``NUMERIC`` past 64 bits) rather than the
    ``INTEGER`` a column declares, because a literal has no declared width and
    a 32-bit cast would refuse a value Python holds exactly. A ``datetime`` or
    ``time`` is the zoned type when it carries a zone and the plain type when
    it does not: a naive value read back through ``TIMESTAMPTZ`` would come
    back zoned. A ``str`` is left untyped: the server's own reading of an
    untyped literal is text, and a cast would stop it comparing against a
    varchar, citext or enum column.
    """
    kind = type(value)
    if kind is int:
        return "BIGINT" if _BIGINT_MIN <= value <= _BIGINT_MAX else "NUMERIC"
    if kind is datetime.datetime:
        return "TIMESTAMP" if value.tzinfo is None else "TIMESTAMPTZ"
    if kind is datetime.time:
        return "TIME" if value.tzinfo is None else "TIMETZ"
    if kind is str:
        return None
    return PG_TYPES.get(kind)


def operand_pg_type(value: object) -> str | None:
    """The type a literal binds as beside a column in arithmetic; None = untyped.

    Left untyped there, a parameter takes the type the server infers from the
    column, and that inference fails both ways: ``"price" + $1`` over an
    integer column reads ``1.5`` as an integer and refuses it, and
    ``"pub" + $1`` over a date column matches several operators (a date plus
    days, an interval, a time) and is refused as ambiguous. So a literal there
    is cast to its own type (``literal_pg_type``), with one difference: an
    ``int`` that fits 32 bits is ``INTEGER`` — the type an ``int`` column
    declares, and the one date arithmetic takes (a ``BIGINT`` leaves
    ``date + bigint``, which has no operator); beside a wider column it widens
    as any integer does. A ``str`` stays untyped, read as text as it always
    was.
    """
    if type(value) is int and _INTEGER_MIN <= value <= _INTEGER_MAX:
        return PG_TYPES[int]
    return literal_pg_type(value)


def enum_column_type(enum_cls: type[enum.Enum]) -> str:
    """The column type an enum-annotated field is stored as: its VALUES' type.

    A member is stored as its ``.value`` and read back by calling the enum on
    what the column returns, so the column must hold the values' own type: an
    int-valued enum (``IntEnum``, ``IntFlag``, or a plain ``Enum`` of ints) is
    an integer column — ``INTEGER`` when every value, and for a ``Flag`` every
    combination of its members, fits 32 bits, else ``BIGINT`` — and a
    str-valued one is ``TEXT``. Any other single value type takes the column
    ``PG_TYPES`` names for it. Stored as text, an int-valued member read back
    as ``'20'`` and ``TaskPriority('20')`` raised: the row could be written and
    never read.

    Refused by name, since no one column holds its values: an enum whose
    members' values are of more than one type, a value type no column holds,
    an int past 64 bits, and an enum with no members.
    """
    values = [member.value for member in enum_cls]
    if not values:
        raise TypeError(
            f"enum {enum_cls.__qualname__} has no members, so no column type holds its values"
        )
    kinds = {type(value) for value in values}
    if len(kinds) != 1:
        names = ", ".join(sorted(kind.__name__ for kind in kinds))
        raise TypeError(
            f"enum {enum_cls.__qualname__} mixes value types ({names}); "
            "a column holds one type, so its members' values must share one"
        )
    kind = kinds.pop()
    if kind is int:
        span = list(values)
        if issubclass(enum_cls, enum.Flag):
            combined = 0
            for value in values:
                combined |= value
            span.append(combined)
        low, high = min(span), max(span)
        if low >= _INTEGER_MIN and high <= _INTEGER_MAX:
            return PG_TYPES[int]
        if low >= _BIGINT_MIN and high <= _BIGINT_MAX:
            return "BIGINT"
        raise TypeError(
            f"enum {enum_cls.__qualname__} has a value past 64 bits, "
            "which no integer column holds"
        )
    pg_type = PG_TYPES.get(kind)
    if pg_type is None:
        raise TypeError(
            f"enum {enum_cls.__qualname__} has {kind.__name__} values, "
            "which no column type holds"
        )
    return pg_type
