"""
pg.zig connection and cursor — PEP 249 compatible interface for Django.

Wraps the _hyperdjango_native Zig PostgreSQL driver to provide the
connection/cursor interface that Django's ORM expects.
"""

import datetime
import decimal
import ipaddress
import math as _math
import re
import threading
import uuid as _uuid
from collections import namedtuple
from collections.abc import Buffer
from contextlib import suppress
from dataclasses import dataclass, field

from hyperdjango.conf import get_setting, resolve_database_url, split_search_path
from hyperdjango.connparams import connection_url
from hyperdjango.logging import logger
from hyperdjango.native import json_dumps_bind
from hyperdjango.poolprobe import SOURCE_DJANGO
from hyperdjango.poolprobe import arm as _arm_pool_probe
from hyperdjango.poolsize import resolve_pool_capacity
from hyperdjango.sqlstatement import is_ddl_statement
from hyperdjango.types import JSONValue


def _fast_json_serialize(value):
    """The jsonb document a literal carries for ``value``, by the bind writer's rules.

    The literal is stored and read back untyped, exactly as a bound parameter
    is, so it takes JSON's own values only: a Decimal, a datetime, a UUID, an
    enum member, a tuple or a set inside it is refused naming the value and
    where it sits, as is NaN — never written as text that reads back as a str.
    """
    return json_dumps_bind(value).decode("utf-8")


# PEP 249 cursor.description column descriptor: the seven DB-API fields, then
# ``type_display``, the type's name where the driver knows one (None here; the
# native driver reports the type OID in ``type_code``).
Column = namedtuple(
    "Column",
    "name type_code display_size internal_size precision scale null_ok type_display",
)


@dataclass(frozen=True, slots=True)
class Jsonb:
    """A jsonb parameter: the JSON document text, already serialized.

    The platform's ONE jsonb parameter type, on both paths. A JSON value
    cannot be told from other parameters by its Python type — a list is also
    an array parameter and a str is also a text one — so it is serialized and
    wrapped here: by :meth:`of` (``database.jsonb_param``) for a
    :class:`~hyperdjango.database.Database` bind, by the Django backend's
    ``adapt_json_value`` with the field's encoder. The native bind path sends
    the document declared jsonb, and ``_pg_quote_literal`` writes it as a
    ``'…'::jsonb`` literal, so either way it is jsonb in every SQL context —
    ``SELECT $1``, ``jsonb_typeof($1)`` — not only where a column would coerce
    it. ``str()`` is the document, which is what any text-only bind path
    sends.
    """

    document: str

    @classmethod
    def of(cls, value: JSONValue) -> Jsonb:
        """``value`` — any JSON value, ``None`` as JSON ``null`` — as its
        document. A value with no JSON form (NaN, bytes, a datetime, a non-str
        key) is a ``ValueError`` naming it, never a stand-in."""
        return cls(json_dumps_bind(value).decode("utf-8"))

    def __str__(self) -> str:
        return self.document


def Binary(value: bytes | bytearray | memoryview) -> bytes:
    """The DB-API 2.0 constructor for a binary (bytea) parameter.

    Django's ``BinaryField`` builds its bound value through this. The literal
    writer takes ``bytes`` as bytea, so the value is copied into ``bytes``.
    """
    return bytes(value)


# The DB-API 2.0 (PEP 249) error hierarchy, this driver's own:
#
#   Error
#   ├── InterfaceError
#   └── DatabaseError
#       ├── DataError ── InvalidParameterValue
#       ├── OperationalError ── TransactionRollback
#       ├── IntegrityError
#       ├── InternalError
#       ├── ProgrammingError ── DuplicateDatabase, DuplicateTable
#       └── NotSupportedError
#
# A server error is raised as the class its SQLSTATE maps to (the table below
# `_SQLSTATE_CLASS_EXCEPTIONS`), so `except DatabaseError` catches every
# database error the driver raises and a specific class narrows by code. The
# Django backend (``hyperdjango.db.dbapi``) exposes this same hierarchy as its
# ``Database`` module, so Django's DatabaseErrorWrapper re-raises each one as
# the Django class of the same name.
#
# Every instance carries `sqlstate` — the five-character SQLSTATE the error was
# classified by ("" for an error no code was attached to) — and
# `constraint_name`, the constraint the server named ("" when it named none).
# The narrowing predicates below (`is_unique_violation`, `is_undefined_table`,
# `is_already_exists`) read these, never the message.
class Error(Exception):
    sqlstate: str
    constraint_name: str
    #: The server's own message — or, for a failure the server never
    #: answered, the driver's explanation — without the driver's prefix and
    #: SQL excerpt. "" when the error did not come from the database.
    server_message: str

    def __init__(
        self,
        *args: str,
        sqlstate: str = "",
        constraint_name: str = "",
        server_message: str = "",
    ) -> None:
        super().__init__(*args)
        self.sqlstate = sqlstate
        self.constraint_name = constraint_name
        self.server_message = server_message

    def operator_message(self, what: str) -> str:
        """What an operator reads: ``what`` failed, with the server's message
        and its SQLSTATE — ``"claiming jobs: relation \"jorb\" does not exist
        (SQLSTATE 42P01)"`` — never the driver's bookkeeping or the SQL."""
        said = self.server_message or (str(self.args[0]) if self.args else "")
        code = f" (SQLSTATE {self.sqlstate})" if self.sqlstate else ""
        return f"{what}: {said}{code}"


class InterfaceError(Error):
    pass


class DatabaseError(Error):
    pass


class OperationalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


class IntegrityError(DatabaseError):
    pass


class InternalError(DatabaseError):
    pass


class NotSupportedError(DatabaseError):
    pass


class DataError(DatabaseError):
    pass


class DuplicateDatabase(ProgrammingError):
    pass


class DuplicateTable(ProgrammingError):
    pass


class TransactionRollback(OperationalError):
    """SQLSTATE class 40: the server rolled the transaction back (serialization
    failure 40001, deadlock 40P01) — the one class a caller retries whole."""


#: SQLSTATE 57014 query_canceled: the server stopped the statement — its
#: ``statement_timeout`` passed (``Database.transaction(statement_timeout_seconds=)``,
#: ``Database.set_statement_timeout``) or another backend cancelled it.
QUERY_CANCELED_SQLSTATE = "57014"


class QueryCanceled(OperationalError):
    """SQLSTATE 57014: the server cancelled the statement before it finished.

    Raised when a statement outlives the ``statement_timeout`` in force (the
    message then reads "canceling statement due to statement timeout") or when
    ``pg_cancel_backend`` cancels it. The transaction it ran in is aborted and
    rolls back. An HTTP handler that lets it escape answers 503: the server
    could not finish the work in the time it allows, and the request may
    succeed when retried.
    """


#: SQLSTATE 08H01, an implementation-defined subclass of class 08 (connection
#: exception): the connection a transaction block was open on is gone.
TRANSACTION_CONNECTION_LOST_SQLSTATE = "08H01"


class TransactionConnectionLost(OperationalError):
    """SQLSTATE 08H01: the connection a transaction was open on failed or was
    ended by the server, and this statement was refused without being sent.

    The server rolled the transaction back when the session ended. The driver
    does not reconnect under an open transaction: a statement run on a fresh
    connection would run outside it, autocommitted, and the transaction's
    COMMIT would then report success for work the server had already rolled
    back. So every statement on the transaction's connection is refused with
    this error (the COMMIT included) until a ROLLBACK ends the transaction;
    the ROLLBACK succeeds without being sent, and the next statement runs on a
    fresh connection. ``Database.transaction()`` does that ROLLBACK on its way
    out. Outside a transaction a failed connection is replaced on the next
    statement as before. Retry the whole transaction, never one statement of
    it; an HTTP handler that lets it escape answers 503.
    """


_POS_INF = float("inf")
_NEG_INF = float("-inf")


def _pg_quote_literal(value):
    """Quote a Python value as a PostgreSQL literal for client-side binding.

    It produces a safely-escaped SQL literal that can be embedded directly in
    the query — the same client-side "mogrify" technique a client cursor uses.
    """
    if value is None:
        return "NULL"
    elif isinstance(value, bool):
        return "true" if value else "false"
    elif isinstance(value, int):
        return str(value)
    elif isinstance(value, float):
        # Non-finite doubles have no bare SQL literal — repr() yields the tokens
        # inf/-inf/nan, which parse as (nonexistent) column names. Emit the
        # PG-parseable quoted forms instead (mirrors the native extractParams
        # path); repr() is shortest-round-trip for every finite value.
        if value != value:
            return "'NaN'::float8"
        elif value == _POS_INF:
            return "'Infinity'::float8"
        elif value == _NEG_INF:
            return "'-Infinity'::float8"
        elif value == 0.0 and _math.copysign(1.0, value) < 0:
            # A bare `-0.0` is unary minus applied to the NUMERIC constant 0.0,
            # and numeric has no negative zero: the value arrives as 0. Quoted,
            # it is a float8 constant and keeps its sign bit.
            return "'-0'::float8"
        return repr(value)
    elif isinstance(value, str):
        # Standard SQL escaping with standard_conforming_strings=on (PostgreSQL default).
        # Only single quotes need escaping — backslash is a regular character.
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    elif isinstance(value, bytes):
        # bytea hex format
        return f"'\\x{value.hex()}'::bytea"
    elif isinstance(value, Jsonb):
        # An already-serialized jsonb document (the Django backend's
        # adapt_json_value, which applied the field's encoder).
        escaped = value.document.replace("'", "''")
        return f"'{escaped}'::jsonb"
    elif isinstance(value, (dict, frozendict)):
        # Plain dict → JSON/JSONB — use native SIMD serializer. A frozendict
        # comes here too, so the bind writer refuses it by name (a stored
        # document reads back as a dict); the str() fallback below wrote its
        # repr.
        json_str = _fast_json_serialize(value)
        escaped = json_str.replace("'", "''")
        return f"'{escaped}'::jsonb"
    elif isinstance(value, (list, tuple)):
        # Check if this is a JSON structure (contains dicts/lists) vs PG array
        if value and any(isinstance(x, (dict, frozendict, list)) for x in value):
            json_str = _fast_json_serialize(value)
            escaped = json_str.replace("'", "''")
            return f"'{escaped}'::jsonb"
        # PostgreSQL array literal (flat values only)
        return "ARRAY[{}]".format(",".join(_pg_quote_literal(x) for x in value))
    elif isinstance(value, memoryview):
        return f"'\\x{bytes(value).hex()}'::bytea"
    elif isinstance(value, Buffer):
        # Any other buffer-protocol object (bytearray, array.array, ...).
        return f"'\\x{bytes(memoryview(value)).hex()}'::bytea"
    elif isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return f"'{value}'::inet"
    else:
        # datetime, date, time, Decimal, UUID — use str representation
        if isinstance(value, datetime.datetime):
            return f"'{value.isoformat()}'::timestamptz"
        elif isinstance(value, datetime.date):
            return f"'{value.isoformat()}'::date"
        elif isinstance(value, datetime.time):
            # A tz-aware time must cast to timetz: isoformat() carries the
            # offset, but ::time would strip it and reinterpret the clock in the
            # session tz (silent tz loss). Naive times stay ::time.
            cast = "timetz" if value.tzinfo is not None else "time"
            return f"'{value.isoformat()}'::{cast}"
        elif isinstance(value, datetime.timedelta):
            # Emit the exact normalized components — total_seconds() is a float
            # and loses microsecond precision for large intervals (silent
            # corruption). PG interval fields are additive, so the component
            # form round-trips negative timedeltas correctly too.
            return (
                f"'{value.days} days {value.seconds} seconds "
                f"{value.microseconds} microseconds'::interval"
            )
        elif isinstance(value, decimal.Decimal):
            return f"'{value}'::numeric"
        elif isinstance(value, _uuid.UUID):
            return f"'{value}'::uuid"
        else:
            # Fallback — str() and quote
            escaped = str(value).replace("'", "''")
            return f"'{escaped}'"


def _mogrify(sql, params):
    """Substitute parameters into SQL string (client-side binding).

    Parameters are escaped by ``_pg_quote_literal`` and embedded into the SQL
    string, which is then sent with no parameter placeholders, so the server
    never has to infer a placeholder's type from an ambiguous context.

    Handles both positional (%s) and named (%(name)s) parameter styles.
    """
    if params is None:
        return sql

    if isinstance(params, dict):
        # Named params: %(name)s
        quoted = {k: _pg_quote_literal(v) for k, v in params.items()}
        return sql % quoted
    else:
        # Positional params: %s
        quoted = tuple(_pg_quote_literal(p) for p in params)
        return sql % quoted


def _pg_array_literal(items):
    """Convert a Python list to a PostgreSQL array literal string.

    [1, 2, 3] → '{1,2,3}'
    ['hello', 'world'] → '{hello,world}'
    ['has "quotes"'] → '{"has \\"quotes\\"}'
    """
    parts = []
    for item in items:
        if item is None:
            parts.append("NULL")
        elif isinstance(item, str):
            # Escape backslashes and double quotes, wrap in double quotes
            escaped = item.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'"{escaped}"')
        elif isinstance(item, bool):
            parts.append("true" if item else "false")
        elif isinstance(item, (int, float)):
            parts.append(str(item))
        elif isinstance(item, (list, tuple)):
            # Nested array
            parts.append(_pg_array_literal(item))
        else:
            parts.append(f'"{item}"')
    return "{" + ",".join(parts) + "}"


class InvalidParameterValue(DataError):
    """SQLSTATE 22023: a parameter value the server refused (``SET ROLE`` to a
    role that does not exist, an out-of-range setting). A data exception, so
    it is filed under ``DataError`` with the rest of class 22."""


#: The SQLSTATEs a hierarchy guard raises (``Meta.acyclic_parent``, see
#: :mod:`hyperdjango.hierarchy`). Class 23, integrity constraint violation, with
#: implementation-defined subclasses: the write would violate the invariant the
#: table declares, exactly as a CHECK violation does, and ``constraint_name``
#: carries the name of the table's no-self-parent CHECK — the invariant's name.
HIERARCHY_CYCLE_SQLSTATE = "23H01"
HIERARCHY_DEPTH_SQLSTATE = "23H02"


class HierarchyError(IntegrityError):
    """A write refused because it would break a declared hierarchy.

    Raised by the database — the guard trigger ``Meta.acyclic_parent`` installs
    refuses the row whichever writer sent it — and by the platform's own
    re-parenting verbs, which check before they write.
    """


class HierarchyCycleError(HierarchyError):
    """SQLSTATE 23H01: the row would be its own ancestor (a parent cycle)."""


class HierarchyDepthError(HierarchyError):
    """SQLSTATE 23H02: the row's parent chain would pass the depth bound."""


#: The SQLSTATE the trigger ``Meta.immutable_columns`` / ``Meta.mutable_columns``
#: installs raises when an UPDATE would change a column fixed at insert (see
#: :mod:`hyperdjango.immutable_columns`). Class 23: the write would break an
#: invariant the table declares.
IMMUTABLE_COLUMN_SQLSTATE = "23H03"

#: The SQLSTATE the deferred constraint trigger ``Meta.balanced_by`` installs
#: raises at COMMIT when a journal group's debits and credits differ (see
#: :mod:`hyperdjango.journal`).
JOURNAL_UNBALANCED_SQLSTATE = "23H04"


class ImmutableColumnError(IntegrityError):
    """SQLSTATE 23H03: a write would change a column fixed once the row exists.

    Raised by the database — the trigger ``hyper setup`` installs refuses the
    UPDATE whichever writer sent it — and by the ORM, which refuses the same
    write before it is sent (``save()``, ``update()``, ``bulk_update()``, an
    upsert), so both layers raise the one class.
    """


class UnbalancedJournalError(IntegrityError):
    """SQLSTATE 23H04: a journal group's debits and credits differ at COMMIT."""


# The exception class for one SQLSTATE, where the code has a class of its own.
# Consulted before the class table below.
_SQLSTATE_EXCEPTIONS: frozendict[str, type[DatabaseError]] = frozendict(
    {
        HIERARCHY_CYCLE_SQLSTATE: HierarchyCycleError,
        HIERARCHY_DEPTH_SQLSTATE: HierarchyDepthError,
        IMMUTABLE_COLUMN_SQLSTATE: ImmutableColumnError,
        JOURNAL_UNBALANCED_SQLSTATE: UnbalancedJournalError,
        "22023": InvalidParameterValue,  # invalid_parameter_value (SET ROLE <missing>)
        QUERY_CANCELED_SQLSTATE: QueryCanceled,  # query_canceled (statement_timeout)
        TRANSACTION_CONNECTION_LOST_SQLSTATE: TransactionConnectionLost,
        "42P04": DuplicateDatabase,  # duplicate_database
        "42P07": DuplicateTable,  # duplicate_table (relation or index)
    }
)

# The exception class for each SQLSTATE CLASS (its first two characters, then
# its first one). PEP 249 names the categories; the SQL standard and PostgreSQL
# define what each class of code means (Appendix A of the PostgreSQL manual),
# and each class goes to the category that meaning belongs to: a data
# exception is a DataError, a constraint violation an IntegrityError, a
# connection or resource failure an OperationalError, an invalid statement or
# object a ProgrammingError, a state the server should not have reached an
# InternalError.
_SQLSTATE_CLASS_EXCEPTIONS: frozendict[str, type[DatabaseError]] = frozendict(
    {
        "08": OperationalError,  # connection exception
        "0A": NotSupportedError,  # feature not supported
        "10": ProgrammingError,  # XQuery error
        "20": ProgrammingError,  # case not found
        "21": ProgrammingError,  # cardinality violation
        "22": DataError,  # data exception
        "23": IntegrityError,  # integrity constraint violation
        "24": InternalError,  # invalid cursor state
        "25": InternalError,  # invalid transaction state
        "26": ProgrammingError,  # invalid SQL statement name
        "27": OperationalError,  # triggered data change violation
        "28": OperationalError,  # invalid authorization specification
        "2B": InternalError,  # dependent privilege descriptors still exist
        "2D": InternalError,  # invalid transaction termination
        "2F": OperationalError,  # SQL routine exception
        "34": ProgrammingError,  # invalid cursor name
        "38": OperationalError,  # external routine exception
        "39": OperationalError,  # external routine invocation exception
        "3B": OperationalError,  # savepoint exception
        "3D": ProgrammingError,  # invalid catalog name
        "3F": ProgrammingError,  # invalid schema name
        "40": TransactionRollback,  # transaction rollback
        "42": ProgrammingError,  # syntax error or access rule violation
        "44": ProgrammingError,  # WITH CHECK OPTION violation
        "53": OperationalError,  # insufficient resources
        "54": OperationalError,  # program limit exceeded
        "55": OperationalError,  # object not in prerequisite state
        "57": OperationalError,  # operator intervention
        "58": OperationalError,  # system error
        "F": OperationalError,  # configuration file error
        "H": OperationalError,  # foreign data wrapper error
        "P": ProgrammingError,  # PL/pgSQL error
        "X": InternalError,  # internal error
    }
)


def _exception_class_for(sqlstate: str) -> type[DatabaseError]:
    """The typed class a SQLSTATE is raised as; ``DatabaseError`` for no code."""
    exact = _SQLSTATE_EXCEPTIONS.get(sqlstate)
    if exact is not None:
        return exact
    by_class = _SQLSTATE_CLASS_EXCEPTIONS.get(sqlstate[:2])
    if by_class is not None:
        return by_class
    return _SQLSTATE_CLASS_EXCEPTIONS.get(sqlstate[:1], DatabaseError)


def _classify_pg_error(exc: RuntimeError) -> DatabaseError:
    """The typed error a native database failure is raised as.

    The native driver raises ``DbError`` carrying the SQLSTATE — the server's,
    or the SQL standard's client code for a failure the server never answered
    (08001 could not connect and no server answered, 08003 no connection,
    08006 connection failed mid-statement, 22000 a parameter the encoder
    refused, 53xxx resources) — and the constraint the server named. The class
    is chosen by that code alone, but for one case: a connection the server
    REFUSED (``ConnectRefused``) carries the server's code (3D000, 28P01, ...)
    and is an ``OperationalError``, the connect having failed whatever that
    code's class. The message quotes identifiers, values and ``RAISE EXCEPTION``
    text, so classifying by its words filed a division by zero (22012, whose
    message names none of them) as a bare ``DatabaseError`` and would file a
    user's ``RAISE EXCEPTION 'duplicate key'`` as an ``IntegrityError``.

    Any other ``RuntimeError`` from a native database entry point (a result it
    could not decode) carries no code and is a ``DatabaseError``.
    """
    if isinstance(exc, _NativeConnectRefused):
        # PostgreSQL refused a new connection: the code is the server's
        # (3D000 unknown database, 28P01 bad password, ...), the class says
        # the connect failed whatever that code's class is.
        return OperationalError(
            str(exc),
            sqlstate=exc.sqlstate,
            constraint_name="",
            server_message=exc.server_message,
        )
    if isinstance(exc, _NativeDbError):
        sqlstate: str = exc.sqlstate
        constraint_name: str = exc.constraint_name
        server_message: str = exc.server_message
    else:
        sqlstate = ""
        constraint_name = ""
        server_message = ""
    return _exception_class_for(sqlstate)(
        str(exc),
        sqlstate=sqlstate,
        constraint_name=constraint_name,
        server_message=server_message,
    )


def _sqlstate_of(exc: BaseException) -> str:
    """The SQLSTATE a typed database error carries; "" for anything else."""
    return exc.sqlstate if isinstance(exc, Error) else ""


# SQLSTATE 23505 unique_violation.
_UNIQUE_VIOLATION = "23505"

# SQLSTATE 42P01 undefined_table.
_UNDEFINED_TABLE = "42P01"


def is_undefined_table(exc: BaseException) -> bool:
    """Whether ``exc`` is specifically a PostgreSQL undefined-table error (42P01).

    Both dispatch paths surface a missing relation as a typed
    :class:`ProgrammingError`, but that class also covers syntax errors and
    undefined columns/functions. This predicate NARROWS to the missing-TABLE
    case by its SQLSTATE. Callers that treat "table not provisioned yet" as a
    benign not-configured state (e.g. guard timeline checks) use this to
    distinguish it from real DB errors that must fail closed.
    """
    return _sqlstate_of(exc) == _UNDEFINED_TABLE


# SQLSTATE 23514 check_violation and 23P01 exclusion_violation: rows already in
# a table refused a CHECK or EXCLUDE constraint being added or validated.
_ROW_CONSTRAINT_VIOLATIONS = frozenset({"23514", "23P01"})


def is_row_constraint_violation(exc: BaseException) -> bool:
    """Whether ``exc`` is a CHECK or EXCLUDE constraint refusing existing rows.

    Narrower than ``IntegrityError``, which also covers unique, foreign-key
    and not-null violations: this is the answer a ``VALIDATE CONSTRAINT`` or
    an ``ADD CONSTRAINT`` gives when rows already in the table break it.
    """
    return _sqlstate_of(exc) in _ROW_CONSTRAINT_VIOLATIONS


# The SQLSTATEs that say the object a DDL statement creates is already there:
# duplicate_column (ALTER TABLE ADD COLUMN), duplicate_database,
# duplicate_schema, duplicate_table (relation or index), duplicate_object
# (constraint, trigger, type, extension), duplicate_function.
_ALREADY_EXISTS_SQLSTATES = frozenset(
    {"42701", "42P04", "42P06", "42P07", "42710", "42723"}
)

# The catalog unique indexes a LOSING concurrent ``CREATE ... IF NOT EXISTS``
# trips instead of a clean 42P07: two backends both pass the existence check,
# both insert into pg_class / pg_type / pg_constraint, and the loser gets a
# 23505 naming one of these indexes as its constraint. That is the same
# "someone already did this" outcome, so it belongs to the already-exists
# class. Read from the constraint name the server attaches, so an application
# constraint the message merely mentions cannot be mistaken for one.
_CATALOG_UNIQUE_INDEX_PREFIXES = (
    "pg_class_",
    "pg_type_",
    "pg_constraint_",
    "pg_trigger_",
    "pg_proc_",
    "pg_namespace_",
    "pg_extension_",
)


def is_already_exists(exc: BaseException) -> bool:
    """Whether ``exc`` says the object a DDL statement creates is already there.

    This is the ONLY class of DDL failure that is safe to treat as success:
    re-running a ``CREATE`` someone else already ran leaves the schema in exactly
    the state the caller asked for, which is what makes model DDL idempotent
    under concurrency. Every OTHER refusal — a syntax error, an undefined type,
    a DEFAULT expression PostgreSQL will not parse, an index over a column that
    does not resolve — means the object the caller asked for does NOT exist, and
    treating it as success reports a schema that was never created.

    Keyed off the duplicate-object SQLSTATEs plus a 23505 whose constraint is a
    catalog unique index.
    """
    sqlstate = _sqlstate_of(exc)
    if sqlstate in _ALREADY_EXISTS_SQLSTATES:
        return True
    if sqlstate != _UNIQUE_VIOLATION or not isinstance(exc, Error):
        return False
    return exc.constraint_name.startswith(_CATALOG_UNIQUE_INDEX_PREFIXES)


def is_unique_violation(exc: BaseException) -> bool:
    """Whether ``exc`` is specifically a PostgreSQL UNIQUE / duplicate-key violation.

    Every constraint violation on BOTH dispatch paths surfaces as a typed
    :class:`IntegrityError` (the native direct-SQL / ORM path classifies at the
    FFI boundary, exactly like the Django backend's cursor path), so a bare
    ``isinstance(exc, IntegrityError)`` does not single out a duplicate key —
    it also matches foreign-key, not-null, and check violations. This predicate
    NARROWS to the unique case by SQLSTATE 23505. That is the ergonomic
    distinction ``get_or_create`` / ``update_or_create`` need to turn a lost
    insert race into a clean re-read while re-raising every OTHER IntegrityError.
    """
    return _sqlstate_of(exc) == _UNIQUE_VIOLATION


# Native pg.zig — always available
from hyperdjango._hyperdjango_native import ConnectRefused as _NativeConnectRefused
from hyperdjango._hyperdjango_native import DbError as _NativeDbError
from hyperdjango._hyperdjango_native import (
    _db_clear_stmt_cache,
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_copy_from,
    _db_copy_to,
    _db_execute,
    _db_get_last_columns,
    _db_list_enums,
    _db_query,
    _db_register_enum,
    _db_release_thread_conn,
    _db_reset_stmt_cache_stats,
    _db_stmt_cache_stats,
)


@dataclass(slots=True)
class _OpenPools:
    """The pools this process's Django connections hold open. Each
    :class:`PgZigConnection` opens its own pool and closes it in ``close()``;
    the set is what the test runner's hang report reads
    (:mod:`hyperdjango.poolprobe`), beside the ``Database`` pools."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    handles: set[int] = field(default_factory=set)


_open_pools = _OpenPools()


def live_pool_handles() -> tuple[tuple[int, int], ...]:
    """Every pool a Django connection holds open, as ``(handle, refs)``: one
    connection per pool."""
    with _open_pools.lock:
        return tuple((handle, 1) for handle in sorted(_open_pools.handles))


@dataclass(slots=True)
class StmtCacheStats:
    """Snapshot of prepared statement cache statistics from pg.zig.

    All counters are cumulative since process start or last reset_stmt_cache_stats().
    """

    hits: int
    misses: int
    evictions: int
    entries: int
    max_entries: int

    @property
    def hit_rate(self) -> float:
        """Cache hit rate as a fraction [0.0, 1.0]. Returns 0.0 if no lookups."""
        total = self.hits + self.misses
        return self.hits / total if total > 0 else 0.0

    @property
    def total_lookups(self) -> int:
        """Total cache lookups (hits + misses)."""
        return self.hits + self.misses


def stmt_cache_stats() -> StmtCacheStats:
    """Get current prepared statement cache statistics from pg.zig.

    Returns a StmtCacheStats snapshot with hit/miss/eviction counters,
    current entry count, and max capacity.
    """
    raw = _db_stmt_cache_stats()
    return StmtCacheStats(
        hits=raw["hits"],
        misses=raw["misses"],
        evictions=raw["evictions"],
        entries=raw["entries"],
        max_entries=raw["max_entries"],
    )


def reset_stmt_cache_stats() -> None:
    """Reset prepared statement cache counters to zero. Does NOT clear cached statements."""
    _db_reset_stmt_cache_stats()


class PgZigConnection:
    """PEP 249-compatible connection wrapping pg.zig native driver.

    Provides the interface the Django backend (``hyperdjango.db.base``)
    drives:
    - cursor() → PgZigCursor (or PgZigServerCursor for a named cursor)
    - commit() / rollback()
    - autocommit property
    - close()
    """

    def __init__(
        self,
        host="localhost",
        port=5432,
        dbname="",
        user="",
        password="",
        url_parameters: dict[str, str] | None = None,
    ):
        self.host = host
        self.port = port
        self.dbname = dbname
        self.user = user
        self.password = password
        # Connection parameters (``sslmode``, ``options``, ``application_name``,
        # ``search_path``, ...) carried on the URL's query string, where the
        # native parser honours each one or refuses it by name.
        self.url_parameters: dict[str, str] = dict(url_parameters or {})
        self._autocommit = False
        self._closed = False
        self._native_conn = None
        self.isolation_level = None
        self._pinned_handle = None
        self._in_transaction = False
        self._pool_handle = None

    def _create_pool(self, conn_str: str) -> int:
        """Create a pg.zig pool from settings. Returns pool handle.

        Sized by the one resolver every pool in this process is sized by. It
        used to pass ``POOL_SIZE`` straight through — 0 unless an operator set
        it — and leave the native layer to pick a size, so a Django-integration
        process got its pool from one equation while the same settings under
        the native server produced a pool from another, and the doctor reported
        a third.

        The SCHEMA comes from the same place, for the same reason. Django hands
        this class a host, a port and a database name, so there is no locator
        here to carry a ``search_path`` — but a process whose configured
        database names one means it for every pool it opens, not only for the
        ones built from a URL. Reading it off ``resolve_database_url()`` keeps
        one process's Django connection and its native connection looking at the
        same tables; a process whose locator names no schema (the Django
        integration's usual shape, configured through ``PG*``) gets the server
        default exactly as before.
        """
        # A schema this connection's own settings name (OPTIONS ``search_path``,
        # or a ``-c search_path`` in OPTIONS ``options``) rides on its URL, and
        # the native parser lets an explicit argument win over the URL. The
        # DATABASES entry is the more specific statement, so the process-wide
        # schema is passed only when the entry names none.
        names_schema = "search_path" in self.url_parameters or (
            "search_path" in self.url_parameters.get("options", "")
        )
        process_schema = (
            None
            if names_schema
            else split_search_path(resolve_database_url()).search_path or None
        )
        handle = _db_configure(
            conn_str,
            resolve_pool_capacity().resolved,
            get_setting("CONNECT_TIMEOUT_MS"),
            # None is "no statement timeout"; the native call spells that 0.
            get_setting("QUERY_TIMEOUT_MS") or 0,
            # The same rotation limits a platform Database's pool reads: a
            # pooled connection (and a worker thread's own) is replaced past
            # them, so a switchover reaches Django's connections too.
            get_setting("POOL_MAX_QUERIES"),
            get_setting("POOL_MAX_LIFETIME_SECONDS"),
            0,
            process_schema,
        )
        with _open_pools.lock:
            _open_pools.handles.add(handle)
        # A process the test runner started answers its hang report with this
        # pool's counters too (hyperdjango.poolprobe); a no-op everywhere else.
        _arm_pool_probe(SOURCE_DJANGO, live_pool_handles)
        return handle

    def connect(self):
        """Establish the connection.

        If the database doesn't exist yet (common during Django test setup),
        stores the connection string for deferred connection. The pool will
        be created on first actual use via _ensure_pool().
        """
        # Use pg.zig via the native extension
        # Django hands over raw values; the native parser percent-decodes every
        # component as libpq does, so each is encoded here — a password with
        # an ``@``, a ``/`` or a ``%`` in it reaches the server as itself.
        # One builder for every connection URL made from parts
        # (`connparams.connection_url`): a HOST that is a Unix-socket
        # directory is percent-encoded into the authority, a comma-separated
        # HOST (with PORT one port or one each) becomes libpq's host/port
        # lists, and every OPTIONS parameter is checked by the native parser
        # before a pool is attempted. A HOST left empty beside OPTIONS
        # `service` leaves the address to the service section.
        self._conn_str = connection_url(
            host=self.host or None,
            port=self.port if self.host else None,
            dbname=self.dbname or None,
            user=self.user or None,
            password=self.password or None,
            params=self.url_parameters,
        )
        try:
            self._pool_handle = self._create_pool(self._conn_str)
        except RuntimeError:
            # Database may not exist yet (Django test infrastructure creates
            # the connection object before creating the test database).
            # Defer pool creation until first use.
            self._pool_handle = None
        self._native_conn = True

    @property
    def autocommit(self):
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value):
        old_value = self._autocommit
        self._autocommit = value
        if self._native_conn:
            if not value and old_value:
                # Entering non-autocommit: pin connection + BEGIN
                self._ensure_pinned()
            elif value and not old_value and self._pinned_handle is not None:
                # Leaving non-autocommit: COMMIT + release pinned
                try:
                    _db_conn_execute(self._pinned_handle, "COMMIT", [])
                except RuntimeError:
                    # COMMIT failed — ROLLBACK before releasing
                    with suppress(RuntimeError):
                        _db_conn_execute(self._pinned_handle, "ROLLBACK", [])
                self._in_transaction = False
                _db_conn_release(self._pinned_handle)
                self._pinned_handle = None

    def cursor(self, name=None):
        """Create a new cursor.

        If name is provided, creates a server-side cursor using
        DECLARE CURSOR for memory-efficient iteration over large result sets.
        """
        if self._native_conn:
            self._ensure_pool()
            if name:
                return PgZigServerCursor(name=name, connection=self)
            return PgZigCursor(self)
        raise InterfaceError("connection is not open")

    def commit(self):
        if self._native_conn and self._pinned_handle is not None:
            try:
                _db_conn_execute(self._pinned_handle, "COMMIT", [])
            except RuntimeError as e:
                # A COMMIT can genuinely fail at the server — e.g. a
                # DEFERRABLE INITIALLY DEFERRED constraint firing at commit
                # time. PostgreSQL has already rolled the transaction back and
                # the write is GONE. Swallowing this (the old
                # `with suppress(RuntimeError)`) reported success while
                # silently losing data — under Django ATOMIC_REQUESTS the
                # client gets 2xx for a write that never landed. Release the
                # pinned connection and surface the classified error so Django
                # returns 500.
                self._in_transaction = False
                _db_conn_release(self._pinned_handle)
                self._pinned_handle = None
                raise _classify_pg_error(e) from e
            self._in_transaction = False
            _db_conn_release(self._pinned_handle)
            self._pinned_handle = None

    def rollback(self):
        if self._native_conn and self._pinned_handle is not None:
            with suppress(RuntimeError):
                _db_conn_execute(self._pinned_handle, "ROLLBACK", [])
            self._in_transaction = False
            _db_conn_release(self._pinned_handle)
            self._pinned_handle = None

    def _ensure_pool(self):
        """Create the pool if it was deferred during connect().

        This is called before any operation that needs the pool.
        Raises RuntimeError if the database is still unreachable.
        """
        if (
            self._pool_handle is None
            and self._native_conn
            and hasattr(self, "_conn_str")
        ):
            self._pool_handle = self._create_pool(self._conn_str)

    def _ensure_pinned(self):
        """Acquire a pinned connection and start a transaction.

        pg.zig connections autocommit by default, so we must send BEGIN
        explicitly. The pinned handle is passed explicitly to each call
        via the negative-encoded handle — no global state mutation.
        """
        if self._pinned_handle is None:
            self._ensure_pool()
            # The acquire opens a session when the pool has none to hand out;
            # a server that is restarting refuses it with a SQLSTATE, which
            # reaches Django as the typed OperationalError, never the raw
            # native error no Django handler catches.
            try:
                self._pinned_handle = _db_conn_acquire(
                    self._pool_handle if self._pool_handle is not None else -1
                )
            except RuntimeError as e:
                raise _classify_pg_error(e) from e
        if not self._in_transaction and self._pinned_handle is not None:
            try:
                _db_conn_execute(self._pinned_handle, "BEGIN", [])
            except RuntimeError as e:
                # A session that would not begin is handed back, not kept
                # pinned to a connection outside any transaction.
                _db_conn_release(self._pinned_handle)
                self._pinned_handle = None
                raise _classify_pg_error(e) from e
            self._in_transaction = True
        return self._pinned_handle

    def close(self):
        """Close the connection and its pool.

        Each connect() creates a new pool via _db_configure, so we must
        close the pool here to avoid leaking PostgreSQL connections.
        Without this, each Django connection open/close cycle leaks 2
        PostgreSQL connections, quickly exhausting max_connections.
        """
        self._closed = True
        if self._native_conn:
            # Release pinned connection if held
            if self._pinned_handle is not None:
                try:
                    if self._in_transaction:
                        _db_conn_execute(self._pinned_handle, "ROLLBACK", [])
                except RuntimeError:
                    pass
                _db_conn_release(self._pinned_handle)
                self._pinned_handle = None
                self._in_transaction = False
            # Release thread-owned connection back to pool before closing
            if self._pool_handle is not None:
                with suppress(RuntimeError):
                    _db_release_thread_conn(self._pool_handle)
            # Close the pool — each connect() creates a new one
            if self._pool_handle is not None:
                with _open_pools.lock:
                    _open_pools.handles.discard(self._pool_handle)
                with suppress(RuntimeError):
                    _db_close_pool(self._pool_handle)
                self._pool_handle = None
        self._native_conn = None

    @property
    def closed(self):
        return self._closed

    # ── Custom enum type registration ──────────────────────────────────────

    # Maps Python enum classes to their PostgreSQL type names.
    # Populated by register_enum() — used by Python-side code to convert
    # raw string labels from pg.zig back to enum instances.
    _enum_map: dict[str, type] = {}

    def register_enum(self, type_name: str, enum_class=None):
        """Register a custom PostgreSQL enum type for native OID handling.

        After registration, queries returning this enum type will return
        string labels instead of raw bytes. If enum_class is provided,
        the labels will be automatically converted to Python enum instances.

        Args:
            type_name: PostgreSQL type name (e.g. 'mood')
            enum_class: Optional Python enum.Enum subclass for auto-conversion
        """
        self._ensure_pool()
        if self._pool_handle is not None:
            oid = _db_register_enum(self._pool_handle, type_name)
            if oid > 0 and enum_class is not None:
                PgZigConnection._enum_map[type_name] = enum_class
            return oid
        return 0

    def discover_enums(self):
        """Discover and auto-register all enum types in the database.

        Returns a dict mapping type names to their label lists:
        {'mood': ['happy', 'sad', 'neutral'], 'status': ['active', 'inactive']}
        """
        self._ensure_pool()
        if self._pool_handle is not None:
            return _db_list_enums(self._pool_handle)
        return {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class PgZigCursor:
    """PEP 249-compatible cursor over one PgZigConnection's native pool.

    Provides: execute(), fetchone(), fetchmany(), fetchall(),
    close(), description, rowcount.
    """

    def __init__(self, connection: PgZigConnection):
        self._connection = connection
        self.connection = connection  # Django expects cursor.connection
        self._description = None
        # Column metadata for THIS cursor's last row-returning statement, taken
        # at execute time. The native extension keeps the column names of the
        # last _db_query on a thread-local, which is shared by every cursor on
        # this thread — so reading it later, when `description` happens to be
        # asked for, answers with whatever statement ran most recently rather
        # than with this cursor's. Copying the reference at execute pins it.
        self._columns = None
        self._rowcount = -1
        self._results = None
        self._result_index = 0
        self._closed = False
        self.statusmessage = None  # Django checks this for some operations

    @staticmethod
    def _convert_params(sql, params):
        """Convert Django's %s/%%(name)s params to PostgreSQL's $1, $2... format.

        Positional: "SELECT * FROM t WHERE id = %s", [1] → "$1", [1]
        Named: "SELECT * FROM t WHERE id = %(id)s", {'id': 1} → "$1", [1]
        Lists: [1, 2, 3] → "{1,2,3}" (PostgreSQL array literal)
        """
        if params is None:
            return sql, []

        if isinstance(params, dict):
            # Named params: %(name)s → $1, $2, ... with ordered values
            ordered_params = []
            name_to_index = {}

            def replace_named(match):
                name = match.group(1)
                if name not in name_to_index:
                    name_to_index[name] = len(ordered_params) + 1
                    val = params[name]
                    if isinstance(val, (list, tuple)):
                        ordered_params.append(_pg_array_literal(val))
                    elif val is None:
                        ordered_params.append(None)
                    else:
                        ordered_params.append(val)
                return f"${name_to_index[name]}"

            converted_sql = re.sub(r"%\((\w+)\)s", replace_named, sql)
            return converted_sql, ordered_params
        else:
            # Positional params: %s → $1, $2, ...
            converted_params = []
            for p in params:
                if p is None:
                    converted_params.append(None)
                elif isinstance(p, (list, tuple)):
                    converted_params.append(_pg_array_literal(p))
                else:
                    converted_params.append(p)

            param_index = [0]

            def replace_placeholder(match):
                param_index[0] += 1
                return f"${param_index[0]}"

            converted_sql = re.sub(r"%s", replace_placeholder, sql)
            return converted_sql, list(converted_params)

    def execute(self, sql, params=None):
        """Execute a SQL statement.

        Uses client-side parameter binding: parameters are escaped by
        ``_pg_quote_literal`` and substituted into the SQL string Python-side,
        then sent as a plain query with no placeholders. This avoids PostgreSQL
        parameter type-ambiguity issues.
        """
        if self._closed:
            raise InterfaceError("cursor already closed")
        # Client-side binding: substitute params into SQL
        final_sql = _mogrify(sql, params) if params else sql

        # Determine if this returns rows or just a rowcount
        stripped = final_sql.strip().upper()
        has_returning = "RETURNING" in stripped
        is_query = (
            stripped.startswith(("SELECT", "SHOW", "WITH", "EXPLAIN")) or has_returning
        )
        # Detect DDL — must invalidate the prepared statement cache after
        # execution. The test lives in `sqlstatement` so this path and the
        # direct-SQL/ORM `Database.execute` path invalidate on the identical
        # set of statements; they previously disagreed, and the statement a
        # cache survives is the one that then fails until the process exits.
        is_ddl = is_ddl_statement(final_sql)

        try:
            # Get handle from connection — explicit per-call, no global state.
            # Pool handle >= 0: acquires from pool.
            # Pinned handle < -1: uses pinned connection (for transactions),
            # exactly as _db_conn_acquire returned it.
            conn = self._connection
            pool_h = conn._pool_handle

            # If in transaction, use pinned connection for ALL operations
            # (both SELECT and DML) to maintain transaction isolation.
            if not conn._autocommit:
                pinned = conn._ensure_pinned()

                if is_query:
                    self._results = _db_query(pinned, final_sql, [])
                    self._result_index = 0
                    self._rowcount = len(self._results)
                    self._description = None
                    self._columns = _db_get_last_columns()
                else:
                    rowcount = _db_conn_execute(pinned, final_sql, [])
                    self._results = None
                    self._rowcount = rowcount
                    self._description = None
                    self._columns = None
            else:
                # Autocommit mode: use pool directly
                if is_query:
                    self._results = _db_query(pool_h, final_sql, [])
                    self._result_index = 0
                    self._rowcount = len(self._results)
                    self._description = None
                    self._columns = _db_get_last_columns()
                else:
                    rowcount = _db_execute(pool_h, final_sql, [])
                    self._results = None
                    self._rowcount = rowcount
                    self._description = None
                    self._columns = None
            # After DDL, invalidate prepared statement cache
            if is_ddl:
                with suppress(Exception):
                    _db_clear_stmt_cache()
        except RuntimeError as e:
            raise _classify_pg_error(e) from e

    def executemany(self, sql, param_list):
        """Execute a SQL statement with multiple parameter sets.

        For INSERT statements, builds a single multi-row INSERT for one
        network roundtrip instead of N separate executions.
        """
        param_list = list(param_list)  # materialize iterators
        if not param_list:
            self._rowcount = 0
            return

        stripped = sql.strip().upper()
        # Optimize INSERT with VALUES — build single multi-row statement
        if (
            stripped.startswith("INSERT")
            and "VALUES" in stripped
            and len(param_list) > 1
        ):
            try:
                self._executemany_batch_insert(sql, param_list)
                return
            except ValueError:
                # SQL shape isn't batchable (no VALUES(...) pattern etc.).
                # This is the only legitimate reason to degrade — fall
                # through to row-by-row.
                pass
            except Exception:
                # A real execution failure (constraint/integrity/type
                # error). Row-by-row would hit the same error but only
                # AFTER partially applying rows outside a transaction —
                # silent partial writes. Don't hide it; re-raise.
                logger.opt(exception=True).warning(
                    "executemany batch insert failed; not degrading to "
                    "row-by-row (would partially apply)"
                )
                raise

        # Default: row-by-row execution
        total = 0
        for params in param_list:
            self.execute(sql, params)
            if self._rowcount > 0:
                total += self._rowcount
        self._rowcount = total

    def _executemany_batch_insert(self, sql, param_list):
        """Build a single multi-row INSERT from executemany params.

        INSERT INTO t (a, b) VALUES (%s, %s) with [[1,'a'], [2,'b']]
        becomes: INSERT INTO t (a, b) VALUES (1,'a'), (2,'b')
        """
        # Find the VALUES (...) pattern
        match = re.search(
            r"(.*VALUES\s*)\(([^)]+)\)(.*)", sql, re.IGNORECASE | re.DOTALL
        )
        if not match:
            raise ValueError("Cannot batch: no VALUES pattern found")

        prefix = match.group(1)  # "INSERT INTO t (a, b) VALUES "
        suffix = match.group(3)  # trailing (RETURNING, etc.)

        # Build multi-row values
        rows = []
        for params in param_list:
            quoted = [_pg_quote_literal(p) for p in params]
            rows.append("(" + ",".join(quoted) + ")")

        final_sql = prefix + ",".join(rows) + suffix
        self.execute(final_sql)
        self._rowcount = len(param_list)

    def fetchone(self):
        if self._results is not None and self._result_index < len(self._results):
            row = self._results[self._result_index]
            self._result_index += 1
            return row
        return None

    def fetchmany(self, size=None):
        if self._results is None:
            return []
        if size is None:
            size = 1
        end = min(self._result_index + size, len(self._results))
        rows = self._results[self._result_index : end]
        self._result_index = end
        return rows

    def fetchall(self):
        if self._results is None:
            return []
        rows = self._results[self._result_index :]
        self._result_index = len(self._results)
        return rows

    @property
    def description(self):
        # Built lazily from the column metadata this cursor's own execute()
        # captured — never from the thread-local, which by now may describe a
        # statement some other cursor ran. A statement that returned no rows at
        # all captured nothing, so there is nothing to describe, which is what
        # PEP 249 asks for.
        # Returns PEP 249 Column namedtuples.
        if self._description is None and self._results is not None:
            columns = self._columns
            if columns:
                self._description = [
                    Column(col[0], col[1], None, None, None, None, None, None)
                    if isinstance(col, tuple)
                    else Column(col, None, None, None, None, None, None, None)
                    for col in columns
                ]
        return self._description

    @property
    def rowcount(self):
        return self._rowcount

    @property
    def lastrowid(self):
        # PostgreSQL has no last-row id; an inserted key is read with RETURNING.
        return None

    @property
    def closed(self):
        return self._closed

    def close(self):
        self._closed = True

    def copy(self, sql):
        """Execute a COPY command via the PostgreSQL COPY protocol.

        COPY TO: returns a CopyResult with .rows (the server's COPY text lines)
        COPY FROM: returns a CopyWriter to send COPY text lines

        This is a raw-LINE interface: what is written is what goes on the wire. COPY's text format gives a meaning to a
        backslash, a tab, a newline and a carriage return inside a field, so
        build each line with ``hyperdjango.database.encode_copy_row`` and read
        one with its ``decode_copy_row`` rather than joining or splitting on a
        tab — otherwise a value carrying any of those bytes decides how many rows
        land in the table. (Named rather than imported: ``database`` imports this
        module, so the dependency runs one way only.)

        Usage:
            # COPY TO (export)
            with cursor.copy("COPY table TO STDOUT") as copy:
                for line in copy.rows():
                    col1, col2 = decode_copy_row(line)

            # COPY FROM (import)
            with cursor.copy("COPY table FROM STDIN") as copy:
                copy.write_row(encode_copy_row(["col1", "col2"]))
                copy.write_row(encode_copy_row(["val1", "val2"]))
        """
        return _CopyContext(self._connection, sql)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __iter__(self):
        return iter(self.fetchall())


class _CopyContext:
    """Context manager for PostgreSQL COPY protocol operations.

    A line in, a line out: encode one with
    ``hyperdjango.database.encode_copy_row`` and decode one with its
    ``decode_copy_row``, so a value holding a tab, a newline or a backslash
    stays one field of one row.

    Usage:
        # COPY TO (read rows from server)
        with cursor.copy("COPY table TO STDOUT") as copy:
            for line in copy.rows():
                process(decode_copy_row(line))

        # COPY FROM (write rows to server)
        with cursor.copy("COPY table FROM STDIN") as copy:
            copy.write_row(encode_copy_row(["col1", "col2"]))
    """

    def __init__(self, connection, sql):
        self._conn = connection
        self._sql = sql
        self._is_copy_from = "FROM STDIN" in sql.upper()
        self._pinned = None
        self._rows_buffer = []

    def __enter__(self):
        # Acquire a pinned connection for the COPY operation
        self._conn._ensure_pool()
        try:
            self._pinned = _db_conn_acquire(
                self._conn._pool_handle if self._conn._pool_handle is not None else -1
            )
        except RuntimeError as e:
            raise _classify_pg_error(e) from e
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Send the buffered COPY FROM rows, and say so when that fails.

        ``write_row`` only buffers; the whole COPY goes on the wire HERE, on
        the way out of the ``with`` block, which makes this the moment the rows
        either land or do not. The flush used to run under
        ``with suppress(Exception)``, so a COPY the server refused — a value
        the column will not take, a constraint violation, a lost connection —
        dropped every buffered row and the block exited normally. The caller
        saw a clean return from a write that stored nothing, which is the one
        shape a bulk import must never have: the data is large, nobody reads it
        back afterwards, and there was no error to notice.

        The error is raised instead: a COPY block either stores its rows or
        raises. A flush is only attempted when the block itself did not raise,
        so a failure here can never displace an exception already in flight.
        The pinned connection is released either way, in a ``finally``, because
        a refused COPY must not also leak the connection it was using.
        """
        if self._pinned is None:
            return False
        flush_error: Exception | None = None
        try:
            if self._is_copy_from and self._rows_buffer and exc_type is None:
                try:
                    _db_copy_from(self._pinned, self._sql, self._rows_buffer)
                # Held, not swallowed: it is raised below, once the pinned
                # connection has been released.
                # blind-except: the flush error is carried past the release and re-raised
                except Exception as exc:
                    flush_error = exc
        finally:
            _db_conn_release(self._pinned)
            self._pinned = None
        if flush_error is not None:
            raise flush_error
        return False

    def rows(self):
        """Read all COPY TO rows from the server. Returns an iterator."""
        if self._is_copy_from:
            raise ProgrammingError("Cannot read rows from COPY FROM")
        result = _db_copy_to(self._pinned, self._sql)
        return iter(result)

    def write_row(self, row):
        """Buffer one COPY text line for COPY FROM. Sent on context exit.

        The line is sent as written — build it with
        ``hyperdjango.database.encode_copy_row``.
        """
        if not self._is_copy_from:
            raise ProgrammingError("Cannot write rows to COPY TO")
        self._rows_buffer.append(row)

    def write_rows(self, rows):
        """Buffer several COPY text lines for COPY FROM (see ``write_row``)."""
        self._rows_buffer.extend(rows)


class PgZigServerCursor:
    """Server-side cursor using DECLARE CURSOR + FETCH for large result streaming.

    Uses O(1) memory regardless of result set size by fetching in chunks.

    Usage:
        cursor = conn.cursor(name="large_query")
        cursor.execute("SELECT * FROM big_table")
        for row in cursor:  # fetches in chunks of itersize
            process(row)
    """

    def __init__(self, name, connection, itersize=2000):
        self.name = name
        self._connection = connection
        self.itersize = itersize
        self._declared = False
        self._exhausted = False
        self._results = []
        self._result_index = 0
        self.rowcount = -1
        self._description = None
        self._closed = False

    def execute(self, sql, params=None):
        """Execute a query using a server-side cursor."""
        if params:
            sql = _mogrify(sql, params)

        # Ensure we're in a transaction (server-side cursors require one).
        # _ensure_pinned() already sends BEGIN when the pinned connection is
        # not yet in a transaction — issuing an extra explicit BEGIN here
        # produced a "there is already a transaction in progress" double-BEGIN.
        conn = self._connection
        conn._ensure_pinned()

        # Declare the cursor
        declare_sql = f'DECLARE "{self.name}" CURSOR FOR {sql}'
        _db_conn_execute(conn._pinned_handle, declare_sql, [])
        self._declared = True
        self._exhausted = False

    def fetchone(self):
        if self._result_index < len(self._results):
            row = self._results[self._result_index]
            self._result_index += 1
            return row
        if self._exhausted:
            return None
        self._fetch_chunk()
        if not self._results:
            return None
        self._result_index = 1
        return self._results[0]

    def fetchmany(self, size=None):
        size = size or self.itersize
        rows = []
        for _ in range(size):
            row = self.fetchone()
            if row is None:
                break
            rows.append(row)
        return rows

    def fetchall(self):
        rows = []
        while True:
            row = self.fetchone()
            if row is None:
                break
            rows.append(row)
        return rows

    def _fetch_chunk(self):
        """Fetch the next chunk of rows from the server."""
        if self._exhausted or not self._declared:
            self._results = []
            return

        conn = self._connection
        fetch_sql = f'FETCH {self.itersize} FROM "{self.name}"'
        try:
            self._results = _db_query(conn._pinned_handle, fetch_sql, [])
        except RuntimeError as e:
            # A FETCH failure (cursor already closed, aborted transaction,
            # connection error) must surface as an error — not be swallowed
            # into an empty result set that reads as normal exhaustion and
            # silently truncates the stream. Mark exhausted so we don't retry
            # a broken cursor, then raise the classified PG error.
            self._exhausted = True
            raise _classify_pg_error(e) from e
        self._result_index = 0

        if len(self._results) < self.itersize:
            self._exhausted = True

    @property
    def description(self):
        return self._description

    def close(self):
        if self._declared and not self._closed:
            try:
                conn = self._connection
                if conn._pinned_handle is not None:
                    _db_conn_execute(conn._pinned_handle, f'CLOSE "{self.name}"', [])
            # blind-except: best-effort server-side cursor CLOSE during teardown — a failed CLOSE must not mask the exception unwinding a `with` block; logged (not silently swallowed) so genuine problems stay visible.
            except Exception:
                # Best-effort cleanup: a failed CLOSE (already-closed cursor,
                # aborted tx) must not mask the real exception unwinding a
                # `with` block, but silently swallowing it hides genuine
                # problems. Log it instead of `pass`.
                logger.opt(exception=True).warning(
                    "failed to close server-side cursor {name!r}", name=self.name
                )
        self._closed = True

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
