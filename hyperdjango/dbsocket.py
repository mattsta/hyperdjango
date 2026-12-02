"""The settings → native bridge for the database transport.

The native driver applies TCP keepalive to every database socket it opens —
pool connections, their replacements, the LISTEN connection — at connect time,
from one process-wide value. This module is the one place that value is read
from the settings, and the DRIVER pulls it: the native ``_db_configure`` (a
pool) and ``_db_listen`` (a LISTEN connection) call ``native_socket_settings()``
before they open anything, so a setting changed in Django settings, a
``HYPER_*`` variable, ``.env`` or a test override reaches the next socket
opened whoever opens it, and no caller has a publish step to forget. Sockets
already open keep what they were opened with; a connect below the Python layer
(a pool's replacement connection) uses the value last pulled, which starts as
the settings' shipped defaults.

The pool's acquire wait (``DB_POOL_ACQUIRE_TIMEOUT_MS``) takes the same route:
``_db_configure`` pulls ``native_pool_acquire_timeout_ms()`` at each open.

Why keepalive: a connection whose peer vanished without a FIN or RST (network
partition, crashed database host, NAT/firewall drop) is half-open, and a query
read on it — which runs with no receive timeout, since a long query is
legitimate — would wait forever, holding the worker thread that pins that
connection. The peer's kernel answers keepalive probes even while the server is
busy, so the probes find a dead peer without bounding any query.
"""

from __future__ import annotations

from dataclasses import dataclass

from hyperdjango._hyperdjango_native import _db_set_tcp_keepalive, _db_tcp_keepalive
from hyperdjango.conf import get_setting

__all__ = [
    "DbTcpKeepalive",
    "db_tcp_keepalive_settings",
    "native_pool_acquire_timeout_ms",
    "native_socket_settings",
    "publish_db_socket_settings",
    "native_db_tcp_keepalive",
]


@dataclass(frozen=True, slots=True)
class DbTcpKeepalive:
    """The TCP keepalive every database socket carries."""

    enabled: bool
    idle_s: int
    interval_s: int
    count: int
    user_timeout_ms: int


def db_tcp_keepalive_settings() -> DbTcpKeepalive:
    """The keepalive the settings ask for."""
    return DbTcpKeepalive(
        enabled=bool(get_setting("DB_TCP_KEEPALIVE")),
        idle_s=int(get_setting("DB_TCP_KEEPALIVE_IDLE_SECONDS")),
        interval_s=int(get_setting("DB_TCP_KEEPALIVE_INTERVAL_SECONDS")),
        count=int(get_setting("DB_TCP_KEEPALIVE_COUNT")),
        user_timeout_ms=int(get_setting("DB_TCP_USER_TIMEOUT_MS")),
    )


def native_socket_settings() -> tuple[bool, int, int, int, int]:
    """The settings' keepalive in the shape the native driver pulls.

    Called by the native ``_db_configure`` / ``_db_listen`` before each open —
    the one route the values take into the driver. The native side refuses
    (ValueError) a value outside what every supported kernel accepts, failing
    the open and leaving the previous value in place.
    """
    wanted = db_tcp_keepalive_settings()
    return (
        wanted.enabled,
        wanted.idle_s,
        wanted.interval_s,
        wanted.count,
        wanted.user_timeout_ms,
    )


def native_pool_acquire_timeout_ms() -> int:
    """How long a pool opened now lets a thread wait for a connection, in ms.

    Pulled by the native ``_db_configure`` at each pool open, the same route
    the keepalive takes, so ``DB_POOL_ACQUIRE_TIMEOUT_MS`` reaches every pool
    whoever opens it. A budget of its own: ``CONNECT_TIMEOUT_MS`` (passed to
    ``_db_configure`` by its callers) bounds a connect, this bounds the wait
    for a connection another thread holds. The native side refuses
    (ValueError) a value outside 1..3600000.
    """
    return int(get_setting("DB_POOL_ACQUIRE_TIMEOUT_MS"))


def publish_db_socket_settings() -> DbTcpKeepalive:
    """Hand the settings' keepalive to the native driver now; return what was sent.

    Not needed before opening a pool or a listener — the driver pulls
    ``native_socket_settings()`` itself at each open. This remains for a
    caller that wants the value applied without opening anything.
    """
    wanted = db_tcp_keepalive_settings()
    _db_set_tcp_keepalive(
        wanted.enabled,
        wanted.idle_s,
        wanted.interval_s,
        wanted.count,
        wanted.user_timeout_ms,
    )
    return wanted


def native_db_tcp_keepalive() -> DbTcpKeepalive:
    """The keepalive the native driver will apply to its next connect."""
    held = _db_tcp_keepalive()
    return DbTcpKeepalive(
        enabled=bool(held["enabled"]),
        idle_s=int(held["idle_s"]),
        interval_s=int(held["interval_s"]),
        count=int(held["count"]),
        user_timeout_ms=int(held["user_timeout_ms"]),
    )
