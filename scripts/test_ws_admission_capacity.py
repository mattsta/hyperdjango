"""WebSocket admission control: a bounded server sheds instead of going silent.

# hyper-test: e2e

Nothing used to bound live WebSocket connections. In "thread" concurrency each
one pins an accept worker for its lifetime, so a client could open exactly
THREAD_POOL_SIZE sockets and the HTTP server would stop answering with no 503
and no log line — the server was simply gone.

Admission now takes a slot BEFORE the 101, so an upgrade past the cap is
refused with a 503 the client can act on, HTTP workers stay reserved, and the
slot comes back on every way a connection can end.

Two layers are covered: the Python-side derivation that decides the effective
cap, and the live server enforcing it.
"""

import base64
import os
import socket
import struct
import sys
import time
from unittest.mock import patch

from e2e_helper import TEST_PORTS, AppRunner

from hyperdjango.app import resolve_ws_max_connections
from hyperdjango.conf import DEFAULTS

HOST = "127.0.0.1"
PORT = TEST_PORTS["ws_admission_capacity"]

# 16 workers, 8 held back for HTTP → an effective cap of 8 WebSockets.
THREAD_POOL = 16
HTTP_RESERVE = 8
CAP = THREAD_POOL - HTTP_RESERVE

PASS = 0
FAIL = 0


def ok(name, condition):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")
    return condition


# ── Cap derivation ──────────────────────────────────────────────────────────


def test_cap_derivation() -> None:
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "shared",
            "WEBSOCKET_MAX_CONNECTIONS": 5000,
            "THREAD_POOL_SIZE": 24,
            "WEBSOCKET_HTTP_WORKER_RESERVE": 4,
        },
    ):
        ok(
            "shared mode uses the configured cap unchanged",
            resolve_ws_max_connections() == 5000,
        )
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "shared",
            "WEBSOCKET_MAX_CONNECTIONS": None,
            "THREAD_POOL_SIZE": 24,
        },
    ):
        ok(
            "shared mode: `none` (no limit) is the native reader's 0",
            resolve_ws_max_connections() == 0,
        )
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "thread",
            "WEBSOCKET_MAX_CONNECTIONS": 10000,
            "THREAD_POOL_SIZE": 24,
            "WEBSOCKET_HTTP_WORKER_RESERVE": 4,
        },
    ):
        ok(
            "thread mode reserves HTTP workers (24 - 4 = 20)",
            resolve_ws_max_connections() == 20,
        )
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "thread",
            "WEBSOCKET_MAX_CONNECTIONS": 5,
            "THREAD_POOL_SIZE": 24,
            "WEBSOCKET_HTTP_WORKER_RESERVE": 4,
        },
    ):
        ok(
            "thread mode honors a configured cap below the derived one",
            resolve_ws_max_connections() == 5,
        )
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "thread",
            "WEBSOCKET_MAX_CONNECTIONS": None,
            "THREAD_POOL_SIZE": 24,
            "WEBSOCKET_HTTP_WORKER_RESERVE": 4,
        },
    ):
        ok(
            "thread mode derives a cap even when no limit is configured",
            resolve_ws_max_connections() == 20,
        )
    with patch.dict(
        DEFAULTS,
        {
            "WEBSOCKET_CONCURRENCY": "thread",
            "WEBSOCKET_MAX_CONNECTIONS": 10000,
            "THREAD_POOL_SIZE": 4,
            "WEBSOCKET_HTTP_WORKER_RESERVE": 8,
        },
    ):
        ok(
            "a reserve larger than the pool still admits one connection",
            resolve_ws_max_connections() == 1,
        )


# ── Live enforcement ────────────────────────────────────────────────────────


def _open_ws() -> tuple[socket.socket, bytes]:
    """Open a socket, send an upgrade, return it with the response bytes."""
    key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(5)
    s.sendall(
        (
            f"GET /ws/echo HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        try:
            chunk = s.recv(4096)
        except TimeoutError, OSError:
            break
        if not chunk:
            break
        resp += chunk
    return s, resp


def _upgraded(resp: bytes) -> bool:
    return resp.startswith(b"HTTP/1.1 101")


def _close_frame() -> bytes:
    k = os.urandom(4)
    payload = struct.pack("!H", 1000)
    return bytes(
        bytearray([0x88, 0x80 | len(payload)])
        + k
        + bytes(ch ^ k[i % 4] for i, ch in enumerate(payload))
    )


def _health() -> bytes:
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(5)
    try:
        s.sendall(f"GET /health HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode())
        return s.recv(4096)
    finally:
        s.close()


def _wait_for_free_slot(timeout: float = 5.0) -> socket.socket | None:
    """Poll for an admission slot, returning the upgraded socket once one frees.

    Release is driven by the handler unwinding on the server, so it is not
    instantaneous; a bounded poll asserts "the slot comes back" without
    asserting anything about how fast.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s, resp = _open_ws()
        if _upgraded(resp):
            return s
        s.close()
        time.sleep(0.05)
    return None


def test_live_enforcement() -> None:
    held: list[socket.socket] = []
    try:
        for i in range(CAP):
            s, resp = _open_ws()
            held.append(s)
            if not ok(f"connection {i + 1}/{CAP} admitted", _upgraded(resp)):
                return

        extra, resp = _open_ws()
        try:
            ok(
                "the connection past the cap is refused with 503",
                resp.startswith(b"HTTP/1.1 503") and b"101" not in resp,
            )
        finally:
            extra.close()

        ok(
            "HTTP still answers while every slot is held",
            _health().startswith(b"HTTP/1.1 200"),
        )

        # A clean close returns the slot.
        closing = held.pop()
        closing.sendall(_close_frame())
        closing.close()
        replacement = _wait_for_free_slot()
        ok("a clean close returns its slot", replacement is not None)
        if replacement is not None:
            held.append(replacement)

        # An abrupt RST (SO_LINGER 0) must return the slot too — the common
        # real-world disconnect, and the one a release path is most likely to
        # miss.
        reset = held.pop()
        reset.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        reset.close()
        replacement = _wait_for_free_slot()
        ok("an abrupt TCP reset returns its slot", replacement is not None)
        if replacement is not None:
            held.append(replacement)

        ok("the cap still holds after slots are recycled", not _upgraded(_open_ws()[1]))
    finally:
        for s in held:
            s.close()


def main() -> int:
    print("=" * 60)
    print("WebSocket admission capacity")
    print("=" * 60)
    test_cap_derivation()

    print("-" * 60)
    print(
        f"Live: thread mode, {THREAD_POOL} workers, {HTTP_RESERVE} reserved → cap {CAP}"
    )
    print("-" * 60)
    runner = AppRunner(
        "scripts._ws_gate_fixture:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
        env={
            "HYPER_WEBSOCKET_CONCURRENCY": "thread",
            "HYPER_THREAD_POOL_SIZE": str(THREAD_POOL),
            "HYPER_WEBSOCKET_HTTP_WORKER_RESERVE": str(HTTP_RESERVE),
            "HYPER_CPU_BUDGET": str(THREAD_POOL),
        },
    )
    runner.start()
    try:
        test_live_enforcement()
    finally:
        runner.stop()

    print(f"\nResults: {PASS}/{PASS + FAIL} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
