"""Every database socket carries TCP keepalive, and a dead connection is replaced.

What was wrong: the native driver opened its database sockets
(``zig/src/pg/stream.zig`` ``connectFirst``) with no SO_KEEPALIVE and no
TCP-level keepalive or user timeout, and an ordinary query read runs with the
receive timeout cleared (``QueryOpts.timeout = null`` → ``startFlow(null)``;
QUERY_TIMEOUT_MS defaults to None, no limit). A connection whose peer vanished without a FIN
or RST — a network partition, a crashed database host, a NAT or firewall that
dropped the flow — therefore left the reading thread parked forever. Worker
threads pin their connection, so enough of them took the server down.

Second half of the same failure: a thread-owned connection whose wire failed
was never given back. ``tryThreadOwned`` (``zig/src/db.zig``) returned it to
its thread again, every later query's ``canQuery`` tried a ROLLBACK on the dead
socket, failed, and answered ConnectionBusy — so even a dead peer that WAS
detected cost that thread its database for the life of the process.

What this proves:

- the native keepalive held before anything publishes is the settings' shipped
  defaults (the two copies agree);
- with the settings overridden, every TCP socket in this process connected to
  the database — several pool connections opened on demand by concurrent
  threads, and the LISTEN connection a ``PgChannelLayer`` opens — carries
  SO_KEEPALIVE and exactly the configured idle/interval/count and user timeout,
  read back from the kernel with Python's own ``socket`` constants (Linux
  TCP_KEEPIDLE/TCP_KEEPINTVL/TCP_KEEPCNT/TCP_USER_TIMEOUT; macOS TCP_KEEPALIVE/
  TCP_KEEPINTVL/TCP_KEEPCNT and TCP_RXT_CONNDROPTIME=0x80, which Python does not
  name, in whole seconds);
- a value outside what the kernels accept is refused by name natively;
- against a loopback PostgreSQL stand-in: a connection whose server side is
  aborted while it sits idle is found dead before the next query is written,
  and that query — on the SAME thread — is answered on a new connection (the
  stand-in accepts exactly one more); a connection whose server side is
  aborted while a statement is in flight fails that statement with the
  connection's error named, and the query after that — on the same thread —
  succeeds on a replacement connection (it used to answer ConnectionBusy
  forever), which also carries keepalive.

What loopback cannot show: keepalive expiry itself. While the peer socket
exists, the loopback kernel answers every probe, and making it stop needs a
packet filter (root). The ETIMEDOUT → ConnectionTimedOut mapping that expiry
produces is held by the Zig unit tests in ``stream.zig``, and it takes the same
reader-error path (connection marked failed, replaced) the reset exercises here.

Peak RSS: ~90 MB; a few loopback sockets and one-row queries.

Run: uv run hyper-test db_tcp_keepalive
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg_standin import PgStandIn  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_query,
    _db_set_tcp_keepalive,
)

from hyperdjango.channels import PgChannelLayer  # noqa: E402
from hyperdjango.conf import DEFAULTS  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.dbsocket import (  # noqa: E402
    DbTcpKeepalive,
    native_db_tcp_keepalive,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
    wait_until,
)

DB_URL = isolated_database_url()
WANT = DbTcpKeepalive(
    enabled=True, idle_s=13, interval_s=4, count=5, user_timeout_ms=17_000
)
THREADS = 4
LISTEN_WAIT_S = 10.0
#: How long the client side may take to see an RST the stand-in sent.
RESET_SEEN_WAIT_S = 10.0

if sys.platform == "darwin":
    IDLE_OPT = socket.TCP_KEEPALIVE
    USER_TIMEOUT_OPT = 0x80  # TCP_RXT_CONNDROPTIME, seconds; Python has no name for it
    USER_TIMEOUT_READ = (WANT.user_timeout_ms + 999) // 1000
else:
    IDLE_OPT = socket.TCP_KEEPIDLE
    USER_TIMEOUT_OPT = socket.TCP_USER_TIMEOUT
    USER_TIMEOUT_READ = WANT.user_timeout_ms


def _peer_sockets(port: int) -> list[socket.socket]:
    """Duplicates of every TCP socket in this process connected to ``port``."""
    found: list[socket.socket] = []
    for entry in Path("/dev/fd").iterdir():
        try:
            dup = os.dup(int(entry.name))
        except OSError:
            continue
        try:
            sock = socket.socket(fileno=dup)
        except OSError:
            os.close(dup)
            continue
        try:
            is_tcp = sock.family in (socket.AF_INET, socket.AF_INET6) and (
                sock.type == socket.SOCK_STREAM
            )
            if is_tcp and sock.getpeername()[1] == port:
                found.append(sock)
                continue
        except OSError:
            pass
        sock.close()
    return found


def _options(sock: socket.socket) -> DbTcpKeepalive:
    return DbTcpKeepalive(
        enabled=sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0,
        idle_s=sock.getsockopt(socket.IPPROTO_TCP, IDLE_OPT),
        interval_s=sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL),
        count=sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT),
        user_timeout_ms=sock.getsockopt(socket.IPPROTO_TCP, USER_TIMEOUT_OPT),
    )


EXPECTED_READ = DbTcpKeepalive(
    enabled=True,
    idle_s=WANT.idle_s,
    interval_s=WANT.interval_s,
    count=WANT.count,
    user_timeout_ms=USER_TIMEOUT_READ,
)


def _sees_reset(sock: socket.socket) -> bool:
    """The client socket has the peer's abort pending (or already read)."""
    try:
        return sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


def _all_carry(port: int) -> tuple[int, list[DbTcpKeepalive]]:
    """How many sockets reach ``port``, and the readings that differ from WANT."""
    socks = _peer_sockets(port)
    try:
        wrong = [r for r in (_options(s) for s in socks) if r != EXPECTED_READ]
        return len(socks), wrong
    finally:
        for s in socks:
            s.close()


def _settings() -> list[override_setting]:
    return [
        override_setting("DB_TCP_KEEPALIVE", WANT.enabled),
        override_setting("DB_TCP_KEEPALIVE_IDLE_SECONDS", WANT.idle_s),
        override_setting("DB_TCP_KEEPALIVE_INTERVAL_SECONDS", WANT.interval_s),
        override_setting("DB_TCP_KEEPALIVE_COUNT", WANT.count),
        override_setting("DB_TCP_USER_TIMEOUT_MS", WANT.user_timeout_ms),
    ]


def _real_database() -> None:
    port = urlsplit(DB_URL).port or 5432
    db = Database(DB_URL)
    db.open_pool()
    handle = db._pool_handle
    errors: list[str] = []
    gate = threading.Barrier(THREADS)

    def worker() -> None:
        gate.wait()
        try:
            _db_query(handle, "SELECT pg_sleep(0.2)", [])
        except RuntimeError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("concurrent queries ran", not errors, errors)

    layer = PgChannelLayer(database_url=DB_URL)
    asyncio.run(layer.connect())
    before, _ = _all_carry(port)
    # A layer LISTENs on a channel while it is live: a subscriber makes it so.
    layer.channel(f"keepalive_{os.getpid()}").subscribe(lambda _msg: None)
    deadline = time.monotonic() + LISTEN_WAIT_S
    count, wrong = _all_carry(port)
    while count <= before and time.monotonic() < deadline:
        time.sleep(0.05)
        count, wrong = _all_carry(port)
    check(
        "the pool's on-demand connections and the LISTEN connection are all found",
        count >= THREADS + 1 and count > before,
        (before, count),
    )
    check("every database socket carries the configured keepalive", not wrong, wrong)
    asyncio.run(layer.disconnect())
    asyncio.run(db.disconnect())


def _dead_peer() -> None:
    server = PgStandIn(row=(7,))
    handle = _db_configure(server.url(), 2, 2000, 0, None, None, 0, None)
    try:
        first = _db_query(handle, "SELECT 1", [])
        check("the stand-in answers", first == [(7,)], first)
        count, wrong = _all_carry(server.port)
        check(
            "the stand-in's connections carry keepalive",
            count >= 1 and not wrong,
            (count, wrong),
        )

        accepted = server.accepted
        client_side = _peer_sockets(server.port)
        try:
            reset = server.reset_connections()
            # The server's close sends the RST, but loopback delivery is not
            # synchronous with it (macOS hands it to the interface's input
            # thread): the claim is about a connection the client's kernel
            # knows is aborted, so the query waits until it does.
            wait_until(
                lambda: all(_sees_reset(sock) for sock in client_side),
                RESET_SEEN_WAIT_S,
                desc="the client side sees every abort",
            )
        finally:
            for sock in client_side:
                sock.close()
        check("the server side of every idle connection is aborted", reset >= 1, reset)
        try:
            idle_next: object = _db_query(handle, "SELECT 1", [])
        except RuntimeError as exc:
            idle_next = str(exc)
        check(
            "a connection aborted while idle is replaced before the next query: "
            "it is answered on a new connection",
            idle_next == [(7,)] and server.accepted == accepted + 1,
            (idle_next, accepted, server.accepted),
        )

        accepted = server.accepted
        server.abort_next_execute.set()
        try:
            got = repr(_db_query(handle, "SELECT 1", []))
        except RuntimeError as exc:
            got = str(exc)
        named = any(
            name in got
            for name in (
                "ConnectionResetByPeer",
                "BrokenPipe",
                "EndOfStream",
                "NotConnected",
            )
        )
        check(
            "a query whose connection is aborted while it is in flight fails naming why",
            named and not server.abort_next_execute.is_set(),
            got,
        )

        try:
            again = _db_query(handle, "SELECT 1", [])
        except RuntimeError as exc:
            again = str(exc)
        check(
            "the next query on the same thread runs on a replacement connection",
            again == [(7,)] and server.accepted == accepted + 1,
            (again, accepted, server.accepted),
        )
        count, wrong = _all_carry(server.port)
        check(
            "the replacement connection carries keepalive",
            count >= 1 and not wrong,
            (count, wrong),
        )
    finally:
        _db_close_pool(handle)
        server.close()


def main() -> int:
    shipped = DbTcpKeepalive(
        enabled=bool(DEFAULTS["DB_TCP_KEEPALIVE"]),
        idle_s=int(DEFAULTS["DB_TCP_KEEPALIVE_IDLE_SECONDS"]),
        interval_s=int(DEFAULTS["DB_TCP_KEEPALIVE_INTERVAL_SECONDS"]),
        count=int(DEFAULTS["DB_TCP_KEEPALIVE_COUNT"]),
        user_timeout_ms=int(DEFAULTS["DB_TCP_USER_TIMEOUT_MS"]),
    )
    held = native_db_tcp_keepalive()
    check(
        "before any publish the native keepalive is the shipped default",
        held == shipped,
        (held, shipped),
    )

    try:
        _db_set_tcp_keepalive(True, 0, 5, 3, 0)
        refused = "<accepted>"
    except ValueError as exc:
        refused = str(exc)
    check("an idle of 0 seconds is refused by name", "idle must be" in refused, refused)
    check(
        "a refused value changes nothing",
        native_db_tcp_keepalive() == shipped,
        native_db_tcp_keepalive(),
    )

    with ExitStack() as stack:
        for override in _settings():
            stack.enter_context(override)
        _real_database()
        _dead_peer()
    return finish()


if __name__ == "__main__":
    run_main(main)
