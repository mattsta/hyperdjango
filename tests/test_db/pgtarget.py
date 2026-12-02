"""Where a tests/test_db file's tables live: the locator the runner handed it.

Every file in this directory used to find its own database. Most named a fixed
``hyperdjango_test`` — one database shared by every run on the host and by the
developer's own shell — and several ran ``createdb``/``dropdb`` themselves, a
few once PER TEST from function-scoped fixtures, with no timeout. CREATE and
DROP DATABASE copy and remove a whole catalogue and largely serialize against
each other, so under a loaded server each call waited behind every other
file's; the directory's run time grew from 20 s to past its runner budget and
it was killed inside a ``dropdb`` teardown.

The runner now provisions each file's tables the way it provisions every
``db_isolated`` script's: a schema inside the run's one database (or a database
of its own for a file declaring ``# hyper-test-isolation: database``), created
in the runner's own batch before the file starts and dropped with the run. The
file reads it back through :func:`hyperdjango.testkit.isolated_database_url`,
which refuses to proceed without one rather than falling back to a shared
database. Nothing in this directory creates or drops a database.

The helpers here turn that one locator into what each client in the directory
takes: the native driver's connection string plus its search path, and the
host/port/name/user that ``PgZigConnection`` is built from. ``PgZigConnection``
reads the search path from the process's configured locator itself, which the
runner sets to the same string, so both clients land in the same schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urlsplit, urlunsplit

from hyperdjango._hyperdjango_native import _db_configure

from hyperdjango.conf import fill_url_auth, split_search_path
from hyperdjango.db.pgzig_connection import PgZigConnection
from hyperdjango.testkit import isolated_database_url

#: Connect budget for a test pool, in milliseconds — the native default.
_CONNECT_TIMEOUT_MS = 10_000


@dataclass(frozen=True, slots=True)
class PgTarget:
    """One file's tables, spelled for every client that reaches them."""

    #: The full locator, schema included — what ``Database(...)`` takes.
    url: str
    #: The same locator without its query, for ``_db_configure``.
    conn_str: str
    #: The schema path, empty when the file owns a whole database.
    search_path: str
    host: str
    port: int
    dbname: str
    user: str
    password: str


def pg_target() -> PgTarget:
    """This file's tables. Raises when the runner provided none."""
    url = fill_url_auth(isolated_database_url())
    located = split_search_path(url)
    parts = urlsplit(url)
    return PgTarget(
        url=url,
        conn_str=urlunsplit(parts._replace(query="", fragment="")),
        search_path=located.search_path,
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        dbname=unquote(parts.path.lstrip("/")),
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
    )


def configure_pool(size: int) -> int:
    """A native pool of ``size`` connections on this file's tables."""
    target = pg_target()
    return _db_configure(
        target.conn_str,
        size,
        _CONNECT_TIMEOUT_MS,
        0,
        None,
        None,
        0,
        target.search_path or None,
    )


def pg_connection() -> PgZigConnection:
    """An unconnected ``PgZigConnection`` on this file's tables."""
    target = pg_target()
    return PgZigConnection(
        host=target.host,
        port=target.port,
        dbname=target.dbname,
        user=target.user,
        password=target.password,
    )
