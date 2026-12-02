"""OPTIONS ``assume_role`` holds on every connection of the pool, not just one.

What was wrong: the Django backend applied ``OPTIONS["assume_role"]`` as a
``SET ROLE '<role>'`` issued after connect — once in ``get_new_connection``
with the name interpolated into a quoted literal, and again in
``_configure_role`` from ``init_connection_state``. Each statement ran on the
single pooled connection the calling thread happened to hold. The native pool
opens further connections on demand (another thread, a pinned transaction, a
replacement for a rotated connection), and every one of those ran as the LOGIN
role.

Why it mattered: ``assume_role`` is how a deployment drops from a privileged
login role to a restricted one. A query landing on any other pooled connection
ran with the login role's privileges — the privilege the operator configured
away.

What this proves, through Django's own ``ConnectionHandler`` and a real
connection: with a scratch NOLOGIN role granted to the login role, the Django
cursor's session reports ``current_user`` = that role, and so do two further
connections pinned out of the same native pool at the same time (distinct
backend pids, so neither is the connection Django's cursor used); and a role
that is not a bare identifier is refused naming ``assume_role`` before any
connection is opened.

Peak RSS: ~80 MB (Django imported); a handful of single-row queries.

Run: uv run hyper-test django_assume_role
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
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_release,
    _db_execute,
    _db_query,
)

from hyperdjango.conf import fill_url_auth
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

settings.configure(USE_TZ=True, INSTALLED_APPS=[], DATABASES={})
django.setup()

ROLE = f"hd_assume_{os.getpid()}"
CONNECT_TIMEOUT_MS = 10_000
WHO = "SELECT current_user::text, session_user::text, pg_backend_pid()"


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


def main() -> int:
    url = fill_url_auth(isolated_database_url())
    bare = urlunsplit(urlsplit(url)._replace(query=""))
    login = unquote(urlsplit(url).username or "")

    admin = _db_configure(bare, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    _db_execute(admin, f"DROP ROLE IF EXISTS {ROLE}", [])
    _db_execute(admin, f"CREATE ROLE {ROLE} NOLOGIN", [])
    _db_execute(admin, f"GRANT {ROLE} TO CURRENT_USER", [])
    try:
        _check_role(bare, login)
    finally:
        _db_execute(admin, f"DROP ROLE IF EXISTS {ROLE}", [])
        _db_close_pool(admin)
    return finish()


def _check_role(bare: str, login: str) -> None:
    handler = ConnectionHandler(
        {"default": _settings_dict(bare, {"assume_role": ROLE})}
    )
    connection = handler["default"]
    try:
        with connection.cursor() as cursor:
            cursor.execute(WHO)
            current, session, django_pid = cursor.fetchone()
        check("the Django cursor runs as the assumed role", current == ROLE, current)
        check("the session user is still the login role", session == login, session)

        # Two connections pinned out of the Django connection's own native
        # pool, held at once, each queried through the pinned handle itself.
        pool = connection.connection._pool_handle
        first = _db_conn_acquire(pool)
        second = _db_conn_acquire(pool)
        try:
            a = _db_query(first, WHO, [])[0]
            b = _db_query(second, WHO, [])[0]
        finally:
            _db_conn_release(first)
            _db_conn_release(second)
        check(
            "two more pooled connections are distinct backends",
            len({django_pid, a[2], b[2]}) == 3,
            (django_pid, a[2], b[2]),
        )
        check("a second pooled connection runs as the assumed role", a[0] == ROLE, a)
        check("a third pooled connection runs as the assumed role", b[0] == ROLE, b)
    finally:
        connection.close()

    bad = ConnectionHandler(
        {"default": _settings_dict(bare, {"assume_role": "x'; RESET ROLE; --"})}
    )["default"]
    try:
        with bad.cursor() as cursor:
            cursor.execute("SELECT 1")
        refused = "<connected>"
    except ImproperlyConfigured as exc:
        refused = str(exc)
    finally:
        bad.close()
    check(
        "a role that is not an identifier is refused naming assume_role",
        "assume_role" in refused and "not a bare identifier" in refused,
        refused,
    )


if __name__ == "__main__":
    run_main(main)
