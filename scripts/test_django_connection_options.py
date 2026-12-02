"""A Django DATABASES entry's OPTIONS are honoured or refused by name — never ignored.

What was wrong: the Django backend (``hyperdjango.db.base.DatabaseWrapper.
get_new_connection``) read four keys out of ``OPTIONS`` — ``isolation_level``,
``cursor_factory``, ``server_side_binding``, ``assume_role`` — and built the
native connection from host, port, name, user and password alone. Every other
key was dropped without a word: ``sslmode="require"`` connected in clear text,
``options="-c search_path=…"`` and ``search_path`` left names resolving in the
process's schema, ``application_name`` never reached the server. It was the
settings-dict twin of the connection URL that dropped its query string.

Why it mattered: a DATABASES entry is the operator's statement of the
connection they want; one that silently differs answers with the wrong rows (a
same-named table in another schema) or without the encryption asked for.

What these checks prove, each against that mechanism, through Django's own
``ConnectionHandler`` and a real connection:

- ``options`` with ``-c lock_timeout`` and ``application_name`` reach the
  session;
- ``search_path`` in OPTIONS names the schema this connection reads, winning
  over the process's configured locator (the runner's, which names this file's
  schema): OPTIONS ``search_path=public`` reads ``public``'s decoy table;
- ``sslmode="disable"`` connects; an sslmode that is not one and
  ``connect_timeout`` are refused naming the parameter (the native parser's
  refusal); ``sslmode="require"`` reaches the driver, which refuses this
  TLS-less server by name rather than connect in clear text; ``pool=True`` is refused naming the key (it asks for a
  Python-side pool this backend would never draw from);
- ``server_side_binding=True`` and a ``cursor_factory`` are refused naming the
  key: the backend binds every parameter client-side and its cursors are the
  native driver's own, so either one used to be accepted and never applied;
  ``server_side_binding=False`` (what the backend does) connects;
- ``isolation_level`` stays the backend's own key and reaches the connection
  a query runs on. It used to be a ``SET`` issued once, on the one pooled
  connection pinned for it, so a query landing on another pooled connection
  ran at ``read committed``; it is now a ``-c default_transaction_isolation``
  startup parameter, which every connection of the pool is opened with.

Peak RSS from the run JSON: 82 MB (Django imported); one pool at a time, single-row
tables; the file finishes inside a few sampler ticks.

Run: uv run hyper-test django_connection_options
"""

# hyper-test: db_isolated

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit, urlunsplit

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.utils import ConnectionHandler
from hyperdjango._hyperdjango_native import (
    DbError,
    _db_close_pool,
    _db_configure,
    _db_execute,
)

from hyperdjango.conf import fill_url_auth, split_search_path
from hyperdjango.db.dbapi import IsolationLevel
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.pgwire import clear_text_server

settings.configure(USE_TZ=True, INSTALLED_APPS=[], DATABASES={})
django.setup()

TABLE = f"djopt_probe_{os.getpid()}"
CONNECT_TIMEOUT_MS = 10_000


def _settings_dict(
    url: str, options: dict[str, str | int]
) -> dict[str, str | dict[str, str | int]]:
    parts = urlsplit(url)
    return {
        "ENGINE": "hyperdjango.db",
        "NAME": unquote(parts.path.lstrip("/")),
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname or "localhost",
        "PORT": str(parts.port or 5432),
        "OPTIONS": options,
    }


def _fetch(url: str, options: dict[str, str | int], sql: str) -> str:
    """One value read through a Django connection built from ``options``."""
    handler = ConnectionHandler({"default": _settings_dict(url, options)})
    connection = handler["default"]
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return str(cursor.fetchone()[0])
    finally:
        connection.close()


def _refusal(url: str, options: dict[str, str | int]) -> str:
    """The message a refused OPTIONS produces, or a marker when it connected."""
    try:
        return "<connected> " + _fetch(url, options, "SELECT 1")
    except (ValueError, ImproperlyConfigured, DbError) as exc:
        return str(exc)


def _rotation_reaches_django(url: str) -> None:
    """POOL_MAX_QUERIES reaches a Django connection's pool, as it reaches a
    platform Database's: past the limit the session is replaced, so a
    switchover reaches Django's connections too. The backend passed no
    rotation limits before, so one session served every statement."""
    with override_setting("POOL_MAX_QUERIES", 2):
        handler = ConnectionHandler({"default": _settings_dict(url, {})})
        connection = handler["default"]
        try:
            pids: set[str] = set()
            for _ in range(8):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pids.add(str(cursor.fetchone()[0]))
        finally:
            connection.close()
    check(
        "POOL_MAX_QUERIES rotates a Django connection's session",
        len(pids) > 1,
        sorted(pids),
    )


def main() -> int:
    url = fill_url_auth(isolated_database_url())
    schema = split_search_path(url).search_path.split(",")[0]
    check("the runner's locator names a schema", bool(schema), url)
    if not schema:
        return finish()
    bare = urlunsplit(urlsplit(url)._replace(query=""))

    admin = _db_configure(bare, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    try:
        _db_execute(admin, f"DROP TABLE IF EXISTS public.{TABLE}", [])
        _db_execute(admin, f"DROP TABLE IF EXISTS {schema}.{TABLE}", [])
        _db_execute(admin, f"CREATE TABLE public.{TABLE} (tag text)", [])
        _db_execute(admin, f"CREATE TABLE {schema}.{TABLE} (tag text)", [])
        _db_execute(admin, f"INSERT INTO public.{TABLE} VALUES ('decoy')", [])
        _db_execute(admin, f"INSERT INTO {schema}.{TABLE} VALUES ('schema')", [])

        with_settings: dict[str, str | int] = {
            "options": f"-c search_path={schema},public -c lock_timeout=4321",
            "application_name": "djopt_probe",
        }
        got = _fetch(bare, with_settings, "SELECT current_setting('lock_timeout')")
        check("OPTIONS options: a -c setting reaches the session", got == "4321ms", got)
        got = _fetch(bare, with_settings, "SELECT current_setting('application_name')")
        check("OPTIONS application_name reaches the session", got == "djopt_probe", got)
        got = _fetch(bare, with_settings, f"SELECT tag FROM {TABLE}")
        check("OPTIONS options: its search_path is the one read", got == "schema", got)

        got = _fetch(bare, {"search_path": "public"}, f"SELECT tag FROM {TABLE}")
        check(
            "OPTIONS search_path wins over the process locator's schema",
            got == "decoy",
            got,
        )

        got = _refusal(bare, {"sslmode": "disable"})
        check("OPTIONS sslmode=disable connects", got.startswith("<connected>"), got)
        got = _refusal(bare, {"sslmode": "fastest"})
        check(
            "OPTIONS sslmode that is not one is refused by name",
            "connection URL parameter 'sslmode'" in got,
            got,
        )
        # Against a server KNOWN to have no TLS -- a stand-in that answers the
        # SSLRequest 'N' -- not the host's PostgreSQL (CI's has TLS on).
        with clear_text_server() as plain_port:
            plain_parts = urlsplit(bare)
            userinfo = plain_parts.netloc.rpartition("@")[0]
            plain = urlunsplit(
                plain_parts._replace(
                    netloc=f"{userinfo}@127.0.0.1:{plain_port}"
                    if userinfo
                    else f"127.0.0.1:{plain_port}"
                )
            )
            got = _refusal(plain, {"sslmode": "require"})
        check(
            "OPTIONS sslmode=require reaches the driver: a server without TLS "
            "is refused, naming it",
            "TlsRefusedByServer" in got,
            got,
        )
        got = _refusal(bare, {"connect_timeout": 5})
        check(
            "OPTIONS connect_timeout is refused by name, saying where the budget lives",
            "parameter 'connect_timeout'" in got
            and "CONNECT_TIMEOUT_MS" in got
            and "HYPER_CONNECT_TIMEOUT_MS" in got,
            got,
        )
        got = _refusal(bare, {"pool": True})
        check("OPTIONS pool is refused by name", "OPTIONS['pool']" in got, got)
        got = _refusal(bare, {"server_side_binding": True})
        check(
            "OPTIONS server_side_binding=True is refused by name",
            "OPTIONS['server_side_binding']" in got,
            got,
        )
        got = _refusal(bare, {"server_side_binding": False})
        check(
            "OPTIONS server_side_binding=False connects",
            got.startswith("<connected>"),
            got,
        )
        got = _refusal(bare, {"cursor_factory": "myapp.Cursor"})
        check(
            "OPTIONS cursor_factory is refused by name",
            "OPTIONS['cursor_factory']" in got,
            got,
        )

        got = _fetch(
            bare,
            {"isolation_level": IsolationLevel.SERIALIZABLE},
            "SELECT current_setting('default_transaction_isolation')",
        )
        check(
            "OPTIONS isolation_level is applied, not sent as a URL parameter",
            got == "serializable",
            got,
        )
        _rotation_reaches_django(bare)
    finally:
        _db_execute(admin, f"DROP TABLE IF EXISTS public.{TABLE}", [])
        _db_execute(admin, f"DROP TABLE IF EXISTS {schema}.{TABLE}", [])
        _db_close_pool(admin)
    return finish()


if __name__ == "__main__":
    run_main(main)
