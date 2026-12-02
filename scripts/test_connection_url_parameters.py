"""A connection URL's parameters are honoured or refused by name — never ignored.

What was wrong: the native URL reader in ``_db_configure`` (and its copy for the
dedicated LISTEN connection) took host, port, user, password and database off
the URL and dropped the whole query string. The runner's schema-isolation
locator is ``postgres://…/hd_run_N?options=-csearch_path%3D<schema>,public``, so
any caller that handed that locator to the native pool directly — instead of
splitting the schema off first, as ``Database`` and the doctor happen to — got a
pool on the right database in the WRONG schema: unqualified names resolved in
``public``, and a same-named table there answered in place of the file's own.
Nothing raised. The same drop silently discarded ``sslmode=require`` (a
clear-text connection where encryption was demanded), ``application_name``,
and the ``?statement_timeout=`` / ``?pool_size=`` the deployment docs told
readers to use. The address itself was never percent-decoded either, so a
password containing ``@`` or ``%`` could not be expressed.

Why it mattered: a connection that silently differs from the one asked for is
the worst failure a driver can have — the rows come back, they are just the
wrong rows.

What these checks prove, each against the stated mechanism:

- the runner's locator, handed WHOLE to ``_db_configure`` with no explicit
  schema, reads the file's schema table and not ``public``'s same-named decoy;
- the framework's own ``?search_path=`` spelling does the same;
- an explicit ``search_path`` argument wins over the URL (``public`` → decoy);
- other ``-c`` settings in ``options`` and ``application_name`` reach the
  session as startup parameters;
- a percent-encoded database name is decoded;
- an sslmode that is not one, an unknown parameter, a libpq parameter the
  driver refuses (``requirepeer``), ``connect_timeout``, a ``-c user=``
  smuggled through ``options``, a non-UTC ``timezone`` and a
  ``statement_timeout`` contradicting the caller's query timeout are each
  refused with the parameter's name — and so is a refused parameter on the
  LISTEN connection's URL;
- ``sslmode=require`` against this (TLS-less) server is refused by the
  connect, by name, and ``sslmode=prefer`` connects in clear text (what each
  TLS mode does against a TLS server is
  ``scripts/test_db_connect_tls_socket_failover.py``'s).

Peak RSS from the run JSON: 0.0 MB — the file finishes in ~300 ms, inside a
single sampler tick, so it is never measured; it opens one-connection pools one
at a time and holds single-row tables.

Run: uv run hyper-test connection_url_parameters
"""

# hyper-test: db_isolated

from __future__ import annotations

import os
from urllib.parse import quote, urlsplit, urlunsplit

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_execute,
    _db_listen,
    _db_query,
)

from hyperdjango.conf import split_search_path
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgwire import clear_text_server

#: One name for both tables: the point is which of the two an unqualified
#: name resolves to. The pid keeps it apart from any other run in the same
#: database's `public`.
TABLE = f"urlp_probe_{os.getpid()}"

CONNECT_TIMEOUT_MS = 10_000


def _with_query(url: str, query: str) -> str:
    return urlunsplit(urlsplit(url)._replace(query=query))


def _append(url: str, extra: str) -> str:
    parts = urlsplit(url)
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit(parts._replace(query=query))


def _read_tag(url: str, search_path: str | None = None) -> str:
    handle = _db_configure(url, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, search_path)
    try:
        rows = _db_query(handle, f"SELECT tag FROM {TABLE}", [])
        return str(rows[0][0])
    finally:
        _db_close_pool(handle)


def _read_setting(url: str, name: str) -> str:
    handle = _db_configure(url, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    try:
        rows = _db_query(handle, f"SELECT current_setting('{name}')", [])
        return str(rows[0][0])
    finally:
        _db_close_pool(handle)


def _refusal(url: str, query_timeout_ms: int = 0) -> str:
    """The message a refused URL produces, or a marker when it connected."""
    try:
        handle = _db_configure(
            url, 1, CONNECT_TIMEOUT_MS, query_timeout_ms, None, None, 0, None
        )
    except ValueError as exc:
        return str(exc)
    _db_close_pool(handle)
    return "<connected>"


def _connect_failure(url: str) -> str:
    """The message a URL that parses but cannot connect produces."""
    try:
        handle = _db_configure(url, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    except (ValueError, RuntimeError) as exc:
        return str(exc)
    _db_close_pool(handle)
    return "<connected>"


def _check_refused(label: str, url: str, name: str, query_timeout_ms: int = 0) -> None:
    message = _refusal(url, query_timeout_ms)
    check(
        f"refused by name: {label}",
        f"connection URL parameter '{name}'" in message,
        message,
    )


def main() -> int:
    url = isolated_database_url()
    schema = split_search_path(url).search_path.split(",")[0]
    check("the runner's locator names a schema", bool(schema), url)
    if not schema:
        return finish()

    admin = _db_configure(
        _with_query(url, ""), 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None
    )
    try:
        _db_execute(admin, f"DROP TABLE IF EXISTS public.{TABLE}", [])
        _db_execute(admin, f"DROP TABLE IF EXISTS {schema}.{TABLE}", [])
        _db_execute(admin, f"CREATE TABLE public.{TABLE} (tag text)", [])
        _db_execute(admin, f"CREATE TABLE {schema}.{TABLE} (tag text)", [])
        _db_execute(admin, f"INSERT INTO public.{TABLE} VALUES ('decoy')", [])
        _db_execute(admin, f"INSERT INTO {schema}.{TABLE} VALUES ('schema')", [])

        got = _read_tag(url)
        check(
            "the whole locator reads the schema's table, not public's decoy",
            got == "schema",
            got,
        )
        own = _with_query(url, f"search_path={quote(schema + ',public', safe='')}")
        got = _read_tag(own)
        check(
            "the ?search_path= spelling reads the schema's table", got == "schema", got
        )
        got = _read_tag(url, "public")
        check("an explicit search_path argument wins over the URL", got == "decoy", got)

        with_settings = _with_query(
            url,
            "options="
            + quote(f"-csearch_path={schema},public -c lock_timeout=4321", safe="")
            + "&application_name=urlp_probe",
        )
        got = _read_setting(with_settings, "lock_timeout")
        check(
            "a second -c setting in options reaches the session", got == "4321ms", got
        )
        got = _read_setting(with_settings, "application_name")
        check("application_name reaches the session", got == "urlp_probe", got)
        got = _read_setting(with_settings, "TimeZone")
        check("the session timezone stays UTC", got == "UTC", got)

        parts = urlsplit(url)
        dbname = parts.path.lstrip("/")
        encoded = f"/%{ord(dbname[0]):02x}{dbname[1:]}"
        got = _read_tag(urlunsplit(parts._replace(path=encoded)))
        check("a percent-encoded database name is decoded", got == "schema", got)

        _check_refused(
            "an sslmode that is not one", _append(url, "sslmode=fastest"), "sslmode"
        )
        # A server without TLS: an sslmode demanding it is refused by the
        # connect, by name, never answered with a clear-text session. A
        # stand-in that answers the SSLRequest 'N', not the host's PostgreSQL,
        # whose TLS is the host's choice (CI's has it on).
        with clear_text_server() as plain_port:
            userinfo = parts.netloc.rpartition("@")[0]
            plain = urlunsplit(
                parts._replace(
                    netloc=f"{userinfo}@127.0.0.1:{plain_port}"
                    if userinfo
                    else f"127.0.0.1:{plain_port}"
                )
            )
            demanded = _connect_failure(_append(plain, "sslmode=require"))
        check(
            "sslmode=require against a server without TLS is refused by name",
            "TlsRefusedByServer" in demanded,
            demanded,
        )
        _check_refused(
            "an unknown parameter",
            _append(url, "no_such_parameter=1"),
            "no_such_parameter",
        )
        _check_refused(
            "a libpq parameter this driver refuses",
            _append(url, "requirepeer=postgres"),
            "requirepeer",
        )
        _check_refused(
            "connect_timeout", _append(url, "connect_timeout=5"), "connect_timeout"
        )
        _check_refused("pool_size", _append(url, "pool_size=20"), "pool_size")
        _check_refused(
            "a role smuggled through options",
            _with_query(url, "options=" + quote("-c user=postgres", safe="")),
            "user",
        )
        _check_refused(
            "a non-UTC timezone",
            _with_query(url, "options=" + quote("-c timezone=Europe/Paris", safe="")),
            "timezone",
        )
        _check_refused(
            "a statement_timeout contradicting the query timeout",
            _with_query(url, "options=" + quote("-c statement_timeout=5", safe="")),
            "statement_timeout",
            query_timeout_ms=10,
        )
        prefer = _refusal(_append(url, "sslmode=prefer"))
        check(
            "sslmode=prefer connects in clear text to a server without TLS",
            prefer == "<connected>",
            prefer,
        )

        listen_message = "<registered>"
        try:
            _db_listen(_append(url, "sslmode=fastest"), f"{TABLE}_ch", lambda *_: None)
        except ValueError as exc:
            listen_message = str(exc)
        check(
            "the LISTEN connection refuses the same parameter by name",
            "connection URL parameter 'sslmode'" in listen_message,
            listen_message,
        )
    finally:
        _db_execute(admin, f"DROP TABLE IF EXISTS public.{TABLE}", [])
        _db_execute(admin, f"DROP TABLE IF EXISTS {schema}.{TABLE}", [])
        _db_close_pool(admin)
    return finish()


if __name__ == "__main__":
    run_main(main)
