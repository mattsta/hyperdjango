"""Every pooled connection of the Django backend runs in UTC, not just most of them.

What was wrong: ``DatabaseWrapper._configure_timezone``
(``hyperdjango/db/base.py``) kept Django's stock PostgreSQL step — when Django's
``timezone_name`` (a DATABASES ``TIME_ZONE``, or ``TIME_ZONE`` with
``USE_TZ=False``) differed from the connection's, it ran ``SET TIME ZONE`` from
``init_connection_state``. That statement reached the one pooled connection the
calling thread held. The native pool opens every other connection with the
startup parameter ``timezone=UTC`` (``zig/src/dsn.zig`` sends it and refuses a
URL asking for another zone, because the TIMESTAMPTZ decoder labels what it
receives as UTC). So one connection of the pool ran in the configured zone and
the rest in UTC: ``now()::date``, a ``timestamptz``-to-text cast or a
``date_trunc`` answered differently depending on which connection a query
landed on, and the one odd connection ran in a zone the driver does not decode
for.

The fix: the timezone is a startup parameter like the role and the isolation
level, and it is always UTC — the backend issues no ``SET TIME ZONE``.
Conversions to a configured zone are Django's own ``AT TIME ZONE`` SQL.

What this proves, through Django's ``ConnectionHandler`` with a DATABASES
``TIME_ZONE`` of ``America/Chicago`` (so ``timezone_name`` is not UTC): the
Django cursor's session reports ``TimeZone`` = UTC, and so do two further
connections pinned out of the same native pool at once (distinct backend
pids) — one answer for every connection.

Peak RSS: ~120 MB (Django imported); a handful of single-row queries.

Run: uv run hyper-test django_session_timezone
"""

# hyper-test: db_isolated

from __future__ import annotations

from urllib.parse import unquote, urlsplit, urlunsplit

import django
from django.conf import settings
from django.db.utils import ConnectionHandler
from hyperdjango._hyperdjango_native import (
    _db_conn_acquire,
    _db_conn_release,
    _db_query,
)

from hyperdjango.conf import fill_url_auth
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

settings.configure(USE_TZ=True, INSTALLED_APPS=[], DATABASES={})
django.setup()

CONFIGURED_ZONE = "America/Chicago"
WHICH = "SELECT current_setting('TimeZone'), pg_backend_pid()"


def _settings_dict(url: str) -> dict[str, str | dict[str, str | int]]:
    parts = urlsplit(url)
    return {
        "ENGINE": "hyperdjango.db",
        "NAME": unquote(parts.path.lstrip("/")),
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname or "localhost",
        "PORT": str(parts.port or 5432),
        "TIME_ZONE": CONFIGURED_ZONE,
        "OPTIONS": {},
    }


def main() -> int:
    url = fill_url_auth(isolated_database_url())
    bare = urlunsplit(urlsplit(url)._replace(query=""))
    connection = ConnectionHandler({"default": _settings_dict(bare)})["default"]
    try:
        check(
            "Django's timezone_name is the configured zone",
            connection.timezone_name == CONFIGURED_ZONE,
            connection.timezone_name,
        )
        with connection.cursor() as cursor:
            cursor.execute(WHICH)
            django_zone, django_pid = cursor.fetchone()
        check("the Django cursor's session is UTC", django_zone == "UTC", django_zone)

        pool = connection.connection._pool_handle
        first = _db_conn_acquire(pool)
        second = _db_conn_acquire(pool)
        try:
            a = _db_query(first, WHICH, [])[0]
            b = _db_query(second, WHICH, [])[0]
        finally:
            _db_conn_release(first)
            _db_conn_release(second)
        check(
            "two more pooled connections are distinct backends",
            len({django_pid, a[1], b[1]}) == 3,
            (django_pid, a[1], b[1]),
        )
        check(
            "every pooled connection answers the same zone",
            a[0] == b[0] == django_zone == "UTC",
            (django_zone, a[0], b[0]),
        )
    finally:
        connection.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
