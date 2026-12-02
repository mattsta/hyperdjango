"""A native connection pool on the database a test was given.

Separate from :mod:`hyperdjango.testkit.isolation` for one reason: importing the
compiled extension. The test runner imports the testkit package, and the runner
has to work on a checkout where no extension has been built yet — it is what
`hyper-build` runs through — so nothing the package imports eagerly may reach
for `_hyperdjango_native`. A test that wants a raw pool is already a test of the
native layer, and imports this module by name.
"""

from __future__ import annotations

from hyperdjango._hyperdjango_native import _db_configure

from .isolation import isolated_database_locator

__all__ = ["isolated_native_pool"]


def isolated_native_pool(
    pool_size: int,
    connect_timeout_ms: int = 10_000,
    query_timeout_ms: int = 0,
    max_queries_per_conn: int | None = None,
    max_conn_lifetime_s: int | None = None,
    connect_on_init: int = 0,
    alias: str = "",
) -> int:
    """A raw pg.zig pool handle on THIS file's database AND schema.

    The shape every test of the native database layer wants: no URL of its own
    to build, no PG* environment to re-resolve, and the file's schema carried
    through to the connection's startup parameters. The defaults are
    ``_db_configure``'s own, so a call passing only a size behaves as a call
    passing only a size always did — except that its tables now land where the
    runner said they would.
    """
    locator = isolated_database_locator(alias)
    return _db_configure(
        locator.url,
        pool_size,
        connect_timeout_ms,
        query_timeout_ms,
        max_queries_per_conn,
        max_conn_lifetime_s,
        connect_on_init,
        locator.search_path or None,
    )
