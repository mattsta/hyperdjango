"""Shared fixtures for database integration tests.

Provides db_pool fixture that configures a pool on this file's own tables and
returns wrapper functions with the pool handle baked in. The tables are the
ones the test runner provisioned for the file (see ``pgtarget``); nothing here
creates a database.
"""

import pytest
from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_execute,
    _db_query,
)

from tests.test_db.pgtarget import configure_pool


class DbPool:
    """Wraps a native pool handle, provides query/execute with handle baked in."""

    def __init__(self, handle):
        self.handle = handle

    def query(self, sql, params=None):
        return _db_query(self.handle, sql, params or [])

    def execute(self, sql, params=None):
        return _db_execute(self.handle, sql, params or [])

    def close(self):
        _db_close_pool(self.handle)


@pytest.fixture(scope="module")
def db_pool():
    """Configure a native pool and return a DbPool wrapper.

    All tests should use db_pool.query() and db_pool.execute()
    instead of calling _db_query/_db_execute directly.
    """
    pool = DbPool(configure_pool(5))
    yield pool
    pool.close()
