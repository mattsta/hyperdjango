"""
pg.zig database backend for Django.

A PostgreSQL backend on the native Zig PostgreSQL driver (pg.zig), built on
Django's base backend classes. Its DB-API module is ``hyperdjango.db.dbapi``.

Usage:
    DATABASES = {
        'default': {
            'ENGINE': 'hyperdjango.db',
            'NAME': 'mydb',
            'USER': 'myuser',
            'PASSWORD': 'mypass',
            'HOST': 'localhost',
            'PORT': '5432',
        }
    }
"""

from hyperdjango.db.pgzig_connection import (
    DatabaseError,
    DataError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
    QueryCanceled,
    TransactionConnectionLost,
    is_unique_violation,
)

__all__ = [
    "DataError",
    "DatabaseError",
    "IntegrityError",
    "OperationalError",
    "ProgrammingError",
    "QueryCanceled",
    "TransactionConnectionLost",
    "is_unique_violation",
]
