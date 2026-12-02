"""The driver pulls the database transport settings itself, at every open.

What was wrong: the DB_TCP_KEEPALIVE* settings reached the native driver only
when a Python caller remembered to call ``publish_db_socket_settings()`` before
opening a pool or a listener — six separate call sites (``database._acquire_pool``,
the Django backend's ``_create_pool``, ``PgChannelLayer``'s and ``HyperApp``'s
listeners, the testkit pool, the doctor's connect check). A seventh opener, or
a direct ``_db_configure`` / ``_db_listen``, opened its sockets with whatever
value some earlier caller had last pushed, and one authority for the value was
six copies of one line.

The fix: the native ``_db_configure`` and ``_db_listen`` call
``hyperdjango.dbsocket.native_socket_settings()`` before they open anything, so
the value the settings resolve to at that moment is the value every socket of
that open carries, whoever the caller is. The scattered publish calls are gone.

What this proves: with no Python publish anywhere, each opener in turn — a
``Database`` pool, the Django backend's pool, the testkit pool, the doctor's
connect check, a ``PgChannelLayer`` LISTEN, and a bare ``_db_configure`` —
opened under its own overridden ``DB_TCP_KEEPALIVE_IDLE_SECONDS`` leaves the driver
holding exactly that configuration, so the sockets it opened carry it
(``scripts/test_db_tcp_keepalive.py`` reads those back from the kernel); and a
setting outside what the kernels accept fails the open by name instead of
opening sockets with a stale value.

Peak RSS: ~146 MB (Django imported); a few small pools and one LISTEN.

Run: uv run hyper-test db_socket_settings_pull
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from contextlib import ExitStack
from urllib.parse import unquote, urlsplit, urlunsplit

import django
from django.conf import settings
from django.db.utils import ConnectionHandler
from hyperdjango._hyperdjango_native import _db_close_pool, _db_configure

from hyperdjango.channels import PgChannelLayer
from hyperdjango.conf import fill_url_auth
from hyperdjango.database import Database
from hyperdjango.dbsocket import DbTcpKeepalive, native_db_tcp_keepalive
from hyperdjango.doctor._checks_database import check_db_connect
from hyperdjango.doctor._registry import DoctorContext
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.nativepool import isolated_native_pool

settings.configure(USE_TZ=True, INSTALLED_APPS=[], DATABASES={})
django.setup()

DB_URL = isolated_database_url()
CONNECT_TIMEOUT_MS = 10_000


def _want(idle_s: int) -> DbTcpKeepalive:
    return DbTcpKeepalive(
        enabled=True, idle_s=idle_s, interval_s=4, count=5, user_timeout_ms=17_000
    )


def _overrides(want: DbTcpKeepalive) -> list[override_setting]:
    return [
        override_setting("DB_TCP_KEEPALIVE", want.enabled),
        override_setting("DB_TCP_KEEPALIVE_IDLE_SECONDS", want.idle_s),
        override_setting("DB_TCP_KEEPALIVE_INTERVAL_SECONDS", want.interval_s),
        override_setting("DB_TCP_KEEPALIVE_COUNT", want.count),
        override_setting("DB_TCP_USER_TIMEOUT_MS", want.user_timeout_ms),
    ]


def _open_database() -> None:
    db = Database(DB_URL)
    db.open_pool()
    asyncio.run(db.disconnect())


def _open_django() -> None:
    url = fill_url_auth(DB_URL)
    parts = urlsplit(urlunsplit(urlsplit(url)._replace(query="")))
    connection = ConnectionHandler(
        {
            "default": {
                "ENGINE": "hyperdjango.db",
                "NAME": unquote(parts.path.lstrip("/")),
                "USER": unquote(parts.username or ""),
                "PASSWORD": unquote(parts.password or ""),
                "HOST": parts.hostname or "localhost",
                "PORT": str(parts.port or 5432),
                "OPTIONS": {},
            }
        }
    )["default"]
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    finally:
        connection.close()


def _open_testkit_pool() -> None:
    _db_close_pool(isolated_native_pool(1))


def _open_doctor() -> None:
    ctx = DoctorContext(database_url=DB_URL)
    results = check_db_connect(ctx)
    check("the doctor connected", results[0].status.name == "PASS", results)
    if ctx.db_handle >= 0:
        _db_close_pool(ctx.db_handle)


def _open_listener() -> None:
    layer = PgChannelLayer(database_url=DB_URL)
    asyncio.run(layer.connect())
    # A layer LISTENs on a channel while it is live: a subscriber makes it so.
    layer.channel(f"socket_pull_{os.getpid()}").subscribe(lambda _msg: None)
    asyncio.run(layer.disconnect())


def _open_bare() -> None:
    handle = _db_configure(fill_url_auth(DB_URL), 1, CONNECT_TIMEOUT_MS)
    _db_close_pool(handle)


#: Each opener, with the idle it is opened under — all different, so each
#: reading can only have come from that opener's own pull.
OPENERS: tuple[tuple[str, int, Callable[[], None]], ...] = (
    ("a Database pool", 21, _open_database),
    ("the Django backend's pool", 22, _open_django),
    ("the testkit pool", 23, _open_testkit_pool),
    ("the doctor's connect check", 24, _open_doctor),
    ("a PgChannelLayer LISTEN", 25, _open_listener),
    ("a bare _db_configure", 26, _open_bare),
)


def main() -> int:
    for name, idle_s, opener in OPENERS:
        want = _want(idle_s)
        with ExitStack() as stack:
            for override in _overrides(want):
                stack.enter_context(override)
            opener()
        held = native_db_tcp_keepalive()
        check(f"{name} opened under the configured keepalive", held == want, held)

    before = native_db_tcp_keepalive()
    with ExitStack() as stack:
        for override in _overrides(_want(0)):
            stack.enter_context(override)
        try:
            _db_configure(fill_url_auth(DB_URL), 1, CONNECT_TIMEOUT_MS)
            refused = "<opened>"
        except ValueError as exc:
            refused = str(exc)
    check("a refused idle fails the open by name", "idle must be" in refused, refused)
    check(
        "and changes nothing",
        native_db_tcp_keepalive() == before,
        native_db_tcp_keepalive(),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
