"""Connection-lifecycle regression tests for the native server.

Covers behaviour that only exists in the real accept loop, so each server runs
as a subprocess and is talked to over a raw socket:

  - ``Connection: close`` is honoured (RFC 7230 §6.1): the response carries the
    header and the socket gets a prompt FIN instead of hanging until the idle
    timeout — in BOTH the reactor and threaded models.
  - An idle (zero-byte / slowloris) connection is reaped by the idle sweep; an
    active keep-alive connection is NOT.
  - The WebSocket receive path still echoes correctly, including a batch of
    frames sent in one write, which must drain without a fresh readiness event.

These tests asserted none of that for as long as they existed. The file started
its server with a hand-rolled launcher that did not set ``HYPER_DEBUG``, so the
app had no ``SECRET_KEY``, so ``_validate_settings`` refused to boot and the
process exited before it ever bound the port — and the launcher answered that by
calling ``pytest.skip``. Twelve tests reported "skipped" on every run, which
reads as "not applicable here" rather than "this gate has never run".

The server now comes up through the harness that already knows how: it reclaims
its reserved port from a stale server this checkout left behind, refuses the
port outright when another checkout holds it, waits for TCP and then for
``/_ready`` against a real deadline, and raises with the child's own output when
the child dies. Nothing in the path can turn a server that never started into a
test that passes — or into one that is skipped.
"""

import base64
import os
import socket
import struct
import sys
import time
from pathlib import Path

import pytest

# ``scripts/`` holds the reserved-port registry, which is suite-local by design
# and not importable as a package.
_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.testkit.lifecycle_server import (  # noqa: E402
    SERVER_MODELS,
    LifecycleServer,
)

TEST_HOST = "127.0.0.1"
PORTS = {mode: TEST_PORTS[f"connection_lifecycle_{mode}"] for mode in SERVER_MODELS}
LONG_IDLE_PORTS = {
    mode: TEST_PORTS[f"connection_lifecycle_long_idle_{mode}"] for mode in SERVER_MODELS
}

#: An idle timeout no test here outlives: on a server configured with it, the
#: idle sweep cannot close a connection while a test is reading from it, so a
#: FIN that arrives at all is the Connection: close path — proven by which
#: path COULD have sent it, not by how soon it came.
LONG_IDLE_TIMEOUT_MS = 120_000

#: How long a read waits for the close path's FIN before the test calls it
#: missing. Half the long idle timeout: a FIN inside it cannot be the sweep.
CLOSE_FIN_WAIT_S = LONG_IDLE_TIMEOUT_MS / 1000 / 2


@pytest.fixture(scope="module", params=list(SERVER_MODELS))
def server(request):
    """A running native server in one connection model.

    A server that does not come up raises out of the fixture, which is a test
    ERROR. It is deliberately not a skip: a lifecycle gate that cannot start
    its server has found something, and reporting that as "not applicable" is
    how this file spent its whole existence asserting nothing.
    """
    mode = request.param
    with LifecycleServer(mode=mode, port=PORTS[mode]) as running:
        yield running


@pytest.fixture(scope="module", params=list(SERVER_MODELS))
def long_idle_server(request):
    """The same server with an idle timeout no test outlives (see
    LONG_IDLE_TIMEOUT_MS) — so only the close path can FIN a connection."""
    mode = request.param
    with LifecycleServer(
        mode=mode, port=LONG_IDLE_PORTS[mode], idle_timeout_ms=LONG_IDLE_TIMEOUT_MS
    ) as running:
        yield running


def _read_http_response(sock: socket.socket) -> bytes:
    """Read one HTTP response (headers + Content-Length body)."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return buf
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    clen = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            clen = int(line.split(b":", 1)[1].strip())
    while len(body) < clen:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk
    return buf


class TestConnectionClose:
    def test_close_request_gets_close_header_and_prompt_fin(self, long_idle_server):
        server = long_idle_server
        sock = socket.create_connection((TEST_HOST, server.port), timeout=5)
        sock.settimeout(CLOSE_FIN_WAIT_S)
        sock.sendall(b"GET /ping HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        resp = _read_http_response(sock)
        assert b"pong" in resp, resp
        assert b"connection: close" in resp.lower(), (
            f"[{server.mode}] expected Connection: close, got: {resp[:200]!r}"
        )
        # The server must FIN because the request said close, NOT leave the
        # socket to the idle sweep. This server's idle timeout is twice the read
        # below, so the sweep cannot have sent a FIN that arrives inside it: a
        # FIN at all is the close path. A missing one is the read's own
        # timeout, which names the defect.
        try:
            tail = sock.recv(4096)  # returns b"" on FIN
        except TimeoutError:
            pytest.fail(
                f"[{server.mode}] no FIN within {CLOSE_FIN_WAIT_S:.0f}s of a "
                "Connection: close response — the socket was left to the idle sweep"
            )
        assert tail == b"", f"[{server.mode}] expected FIN, got {tail!r}"
        sock.close()

    def test_keepalive_request_stays_open(self, server):
        sock = socket.create_connection((TEST_HOST, server.port), timeout=5)
        sock.settimeout(5)
        # Two requests on one keep-alive connection: the second only succeeds if
        # the first did NOT close the socket.
        for expect in (b"pong", b"pong"):
            sock.sendall(b"GET /ping HTTP/1.1\r\nHost: x\r\n\r\n")
            resp = _read_http_response(sock)
            assert expect in resp, f"[{server.mode}] {resp[:200]!r}"
            assert b"connection: keep-alive" in resp.lower(), resp[:200]
        sock.close()


class TestIdleReap:
    def test_silent_connection_is_reaped(self, server):
        # Connect and send NOTHING. A parked/blocked zero-byte connection must be
        # closed after the idle timeout in both modes (reactor sweep / threaded
        # SO_RCVTIMEO). Allow the timeout + the 1s sweep granularity + slack.
        sock = socket.create_connection((TEST_HOST, server.port), timeout=15)
        sock.settimeout(15)
        start = time.monotonic()
        tail = sock.recv(4096)  # blocks until the server FINs us
        elapsed = time.monotonic() - start
        assert tail == b"", f"[{server.mode}] expected idle FIN, got {tail!r}"
        assert elapsed >= server.idle_timeout_s * 0.5, (
            f"[{server.mode}] closed too early ({elapsed:.2f}s) — not the idle path"
        )
        # No upper bound on `elapsed`: a FIN (tail == b"") rather than the
        # socket's own 15 s receive timeout is the proof the server reaped the
        # connection, and how soon after the idle timeout that landed is the
        # host's load, not the reaper.
        sock.close()

    def test_active_keepalive_not_reaped(self, server):
        # Keep a connection ACTIVE by issuing a request every ~1s across a span
        # LONGER than the idle timeout. Each request resets the activity clock, so
        # the connection must survive the whole span (never idle-reaped).
        sock = socket.create_connection((TEST_HOST, server.port), timeout=5)
        sock.settimeout(5)
        span_deadline = time.monotonic() + server.idle_timeout_s * 2
        n = 0
        while time.monotonic() < span_deadline:
            sock.sendall(b"GET /ping HTTP/1.1\r\nHost: x\r\n\r\n")
            resp = _read_http_response(sock)
            assert b"pong" in resp, (
                f"[{server.mode}] reaped mid-activity: {resp[:120]!r}"
            )
            n += 1
            time.sleep(1.0)
        assert n >= 3, f"[{server.mode}] expected >=3 keepalive round-trips, got {n}"
        sock.close()


# ── Minimal RFC 6455 client for the WS receive-path checks ──────────────────


def _ws_handshake(sock, path="/ws"):
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET {path} HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        data = sock.recv(1024)
        if not data:
            raise ConnectionError("closed during handshake")
        resp += data
    assert b" 101 " in resp, resp[:120]


def _ws_text_frame(message: str) -> bytes:
    payload = message.encode()
    mask = os.urandom(4)
    frame = bytearray([0x81])
    if len(payload) < 126:
        frame.append(0x80 | len(payload))
    else:
        frame.append(0x80 | 126)
        frame.extend(struct.pack(">H", len(payload)))
    frame.extend(mask)
    frame.extend(bytes(payload[i] ^ mask[i % 4] for i in range(len(payload))))
    return bytes(frame)


def _ws_read_text(sock) -> str:
    sock.recv(1)  # FIN + opcode; the fixture only sends unfragmented text
    b1 = sock.recv(1)
    length = b1[0] & 0x7F
    if length == 126:
        length = struct.unpack(">H", sock.recv(2))[0]
    payload = b""
    while len(payload) < length:
        payload += sock.recv(length - len(payload))
    return payload.decode()


class TestWebSocketReceivePath:
    def test_echo_roundtrip(self, server):
        sock = socket.create_connection((TEST_HOST, server.port), timeout=5)
        sock.settimeout(5)
        _ws_handshake(sock)
        for i in range(20):
            msg = f"hello-{i}"
            sock.sendall(_ws_text_frame(msg))
            assert _ws_read_text(sock) == msg
        sock.close()

    def test_batched_frames_drain(self, server):
        # Three frames written in ONE send() land in the native recv buffer as a
        # batch. The _readable-gated receive loop must drain all three without
        # waiting on a fresh kernel readiness event.
        sock = socket.create_connection((TEST_HOST, server.port), timeout=5)
        sock.settimeout(5)
        _ws_handshake(sock)
        batch = _ws_text_frame("a") + _ws_text_frame("b") + _ws_text_frame("c")
        sock.sendall(batch)
        got = [_ws_read_text(sock) for _ in range(3)]
        assert got == ["a", "b", "c"], f"[{server.mode}] batched drain: {got}"
        sock.close()
