"""The DB-API 2.0 (PEP 249) module of the pg.zig Django backend.

Django reaches a backend's driver through ``DatabaseWrapper.Database``: its
``DatabaseErrorWrapper`` looks each of Django's own exception classes up BY
NAME on this module and re-raises a driver error as the Django class it is a
subclass of, and ``BinaryField`` builds its bound value with
``Database.Binary``. This module is that surface, and nothing else: the
exception hierarchy is the one ``pgzig_connection`` raises (classified by
SQLSTATE there), so an error the native driver raises is exactly the class
Django's wrapper finds here.
"""

from hyperdjango.db.pgzig_connection import (
    Binary,
    DatabaseError,
    DataError,
    DuplicateDatabase,
    DuplicateTable,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    InvalidParameterValue,
    Jsonb,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    QueryCanceled,
    TransactionConnectionLost,
    TransactionRollback,
)
from hyperdjango.enums import IntEnum

__all__ = [
    "Binary",
    "DataError",
    "DatabaseError",
    "DuplicateDatabase",
    "DuplicateTable",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "InvalidParameterValue",
    "IsolationLevel",
    "Jsonb",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "QueryCanceled",
    "TransactionConnectionLost",
    "TransactionRollback",
    "apilevel",
    "paramstyle",
    "threadsafety",
]

# PEP 249 module globals. Parameters are written ``%s`` / ``%(name)s``; a
# connection may be shared between threads only through the native pool, which
# hands each thread its own server connection.
apilevel = "2.0"
threadsafety = 1
paramstyle = "pyformat"


class IsolationLevel(IntEnum):
    """The transaction isolation levels a DATABASES ``isolation_level`` names.

    The integer values are the SQL standard's order, weakest first. Each is
    applied as the ``default_transaction_isolation`` startup parameter of every
    connection the native pool opens (``ISOLATION_NAMES`` is its spelling).
    """

    READ_UNCOMMITTED = 1
    READ_COMMITTED = 2
    REPEATABLE_READ = 3
    SERIALIZABLE = 4


# PostgreSQL's spelling of each isolation level, as
# ``default_transaction_isolation`` takes it.
ISOLATION_NAMES: frozendict[IsolationLevel, str] = frozendict(
    {
        IsolationLevel.READ_UNCOMMITTED: "read uncommitted",
        IsolationLevel.READ_COMMITTED: "read committed",
        IsolationLevel.REPEATABLE_READ: "repeatable read",
        IsolationLevel.SERIALIZABLE: "serializable",
    }
)
