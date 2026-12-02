#!/usr/bin/env python3
"""WebSocket routing in the native Zig server.

# hyper-test: e2e

WebSocket patterns resolve through the same radix trie the HTTP routes use, so
``/ws/room/{rid:int}`` matches a real request path and captures ``rid``. A
pattern used to be the literal key of an exact-match hash map, which meant a
parameterized route could only ever match the fifteen characters
``/ws/chat/{room}`` — every real room missed.

What these assert:

  - a parameterized pattern matches a real path and reaches the 101;
  - a static sibling still wins over the parameter segment;
  - a captured segment that fails its declared converter is a 404 written
    BEFORE the handshake, not a completed upgrade followed by a close frame;
  - a wildcard pattern captures the remainder of the path;
  - the handler receives ``path_params`` (converted), ``query_params``,
    ``cookies`` and a ``client_ip`` resolved by the trusted-proxy policy;
  - an upgrade guard can decide on the captured parameters.

The client below keeps every byte its handshake read took past the 101: a
handler that sends on connect can have that frame arrive in the same read, and
this file once threw those bytes away and then timed out waiting for them.

Run: uv run hyper-test websocket_native
"""

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass, field

from e2e_helper import TEST_PORTS, AppRunner

from hyperdjango.testkit import file_budget_seconds

HOST = "127.0.0.1"
PORT = TEST_PORTS["ws_native_routing"]

# Socket read ceiling. Derived from the budget the runner publishes for this
# file rather than written as a literal: a 5-second constant is a claim about
# how fast the machine is, and inside a full parallel run the server can take
# longer than that to answer while being entirely correct. Every read here is
# waiting for a response the server always sends, so this is a last-resort
# bound on a hang, never a latency assertion.
SOCKET_TIMEOUT_S = min(file_budget_seconds() * 0.1, 30.0)

PASS = 0
FAIL = 0


def ok(name: str, condition: bool) -> bool:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")
    return bool(condition)


# ── Raw WebSocket client primitives ─────────────────────────────────────────
#
# Hand-built frames (not a WebSocket library) because the interesting part is
# what the server writes BEFORE it would switch protocols: a route that does
# not match must produce an ordinary HTTP status, and only a raw socket can
# observe that.


def _upgrade_request(path: str, extra: str = "") -> tuple[bytes, str]:
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n{extra}\r\n"
    ).encode()
    return request, key


def raw_upgrade(path: str, extra: str = "") -> bytes:
    """Send one upgrade request, return the raw response head."""
    request, _ = _upgrade_request(path, extra)
    s = socket.create_connection((HOST, PORT), timeout=SOCKET_TIMEOUT_S)
    s.settimeout(SOCKET_TIMEOUT_S)
    try:
        s.sendall(request)
        resp = b""
        while b"\r\n\r\n" not in resp:
            try:
                chunk = s.recv(4096)
            except TimeoutError, ConnectionResetError, OSError:
                break
            if not chunk:
                break
            resp += chunk
        return resp
    finally:
        s.close()


def status_is(resp: bytes, status: int) -> bool:
    """Response carries exactly `status` and never completed the upgrade."""
    return resp.startswith(f"HTTP/1.1 {status} ".encode()) and b"101" not in resp


@dataclass(slots=True)
class WsClient:
    """A completed handshake: the socket and every byte read past the 101.

    The handshake is read in 4 KiB chunks until the blank line that ends the
    response head, and one chunk can carry MORE than the head: a handler that
    sends on connect (the metadata routes here) can have its first frame in
    the client's receive buffer before the client's first read, and then that
    read returns the 101 and the frame together. The bytes after the head are
    the start of the frame stream, so they are kept here and consumed before
    anything else is read from the socket. Dropping them — what this client
    used to do — made the frame reader wait for a frame it had already thrown
    away, and the file failed with a read timeout whenever a loaded machine let
    the server's send overtake the client's read.
    """

    sock: socket.socket
    pending: bytearray = field(default_factory=bytearray)

    def recv_exact(self, n: int) -> bytes:
        while len(self.pending) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Connection closed")
            self.pending += chunk
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data

    def close(self) -> None:
        self.sock.close()


def read_frame(client: WsClient) -> tuple[int, bytes]:
    header = client.recv_exact(2)
    opcode = header[0] & 0x0F
    length = header[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", client.recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", client.recv_exact(8))[0]
    payload = client.recv_exact(length) if length else b""
    return opcode, payload


def send_text(client: WsClient, message: str) -> None:
    payload = message.encode("utf-8")
    mask = os.urandom(4)
    frame = bytearray([0x81])
    if len(payload) < 126:
        frame.append(0x80 | len(payload))
    elif len(payload) <= 65535:
        frame.append(0x80 | 126)
        frame += struct.pack(">H", len(payload))
    else:
        frame.append(0x80 | 127)
        frame += struct.pack(">Q", len(payload))
    frame += mask
    frame += bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    client.sock.sendall(bytes(frame))


def _await_head_and_first_frame(s: socket.socket) -> None:
    """Hold the handshake read until the server's first frame is queued too.

    Peeks (never consumes) until the receive buffer holds the whole response
    head and at least a frame header past it, so the read that follows is
    GUARANTEED to return the 101 and the start of the first frame in one
    chunk — the interleaving a loaded machine produces by chance.
    """
    deadline = time.monotonic() + SOCKET_TIMEOUT_S
    while True:
        peeked = s.recv(4096, socket.MSG_PEEK)
        if not peeked:
            raise ConnectionError("closed during handshake")
        end = peeked.find(b"\r\n\r\n")
        if end != -1 and len(peeked) >= end + 4 + 2:
            return
        # The socket stays readable while the head sits unread, so waiting on
        # readability would spin; give the server's send a moment instead,
        # under the same last-resort bound every other read here has.
        if time.monotonic() > deadline:
            raise TimeoutError("the server's first frame never followed the 101")
        time.sleep(0.005)


def connect(path: str, extra: str = "", *, coalesce: bool = False) -> WsClient:
    """Complete a handshake against `path`, verifying the accept key.

    ``coalesce`` holds the handshake read until the server's first frame has
    arrived as well (for routes whose handler sends on connect), so the case of
    a frame arriving in the same read as the 101 is exercised every run rather
    than only when load happens to produce it.
    """
    request, key = _upgrade_request(path, extra)
    s = socket.create_connection((HOST, PORT), timeout=SOCKET_TIMEOUT_S)
    s.settimeout(SOCKET_TIMEOUT_S)
    resp = b""
    try:
        s.sendall(request)
        if coalesce:
            _await_head_and_first_frame(s)
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            resp += chunk
    except BaseException:
        s.close()
        raise
    head, _, rest = resp.partition(b"\r\n\r\n")
    first_line = head.split(b"\r\n")[0]
    if b"101" not in first_line:
        s.close()
        raise ConnectionError(f"no 101 for {path}: {first_line!r}")
    expected = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    )
    if expected not in head:
        s.close()
        raise ConnectionError("Sec-WebSocket-Accept mismatch")
    return WsClient(sock=s, pending=bytearray(rest))


def echoes(path: str, message: str) -> bool:
    client = connect(path)
    try:
        send_text(client, message)
        opcode, payload = read_frame(client)
        return opcode == 0x1 and payload.decode("utf-8") == message
    finally:
        client.close()


def metadata(
    path: str, extra: str = "", *, coalesce: bool = False
) -> dict[str, object]:
    """Connect to a metadata route and read the JSON it sends on connect."""
    client = connect(path, extra, coalesce=coalesce)
    try:
        opcode, payload = read_frame(client)
        if opcode != 0x1:
            raise ConnectionError(f"expected a text frame, got opcode {opcode}")
        return json.loads(payload.decode("utf-8"))
    finally:
        client.close()


def test_first_frame_in_the_handshake_read() -> None:
    """A frame that arrives in the same read as the 101 is still delivered.

    The handshake read is held until the server's on-connect frame is queued
    behind the 101, so one recv returns both. The metadata must still come
    back whole: it did not, and the file timed out on a loaded machine.
    """
    meta = metadata("/ws/meta-tail/a/b/c", coalesce=True)
    ok(
        "a first frame read together with the 101 is not lost",
        meta["path_params"] == {"rest": "a/b/c"},
    )


# ── Routing ─────────────────────────────────────────────────────────────────


def test_routing() -> None:
    ok("parameterized pattern matches a real path", echoes("/ws/room/7", "hi"))
    ok("a second value on the same pattern matches", echoes("/ws/room/12345", "hi"))
    ok(
        "a static sibling wins over the parameter segment",
        echoes("/ws/chat/lobby", "hi"),
    )
    ok("the parameter segment serves every other value", echoes("/ws/chat/rust", "hi"))
    ok("a wildcard pattern captures the remainder", echoes("/ws/tail/a/b/c", "hi"))
    ok("a static pattern still matches", echoes("/ws/echo", "hi"))

    ok(
        "a segment failing its :int converter → 404, no handshake",
        status_is(raw_upgrade("/ws/room/abc"), 404),
    )
    ok(
        "a value that is not entirely an int → 404",
        status_is(raw_upgrade("/ws/room/7x"), 404),
    )
    ok(
        "an extra segment past the pattern → 404",
        status_is(raw_upgrade("/ws/room/7/extra"), 404),
    )
    ok(
        "a missing parameter segment → 404",
        status_is(raw_upgrade("/ws/room"), 404),
    )
    ok(
        "an unregistered path is still a 404",
        status_is(raw_upgrade("/ws/nope"), 404),
    )


# ── Request metadata reaching the handler ───────────────────────────────────


def test_path_params() -> None:
    meta = metadata("/ws/meta/7")
    ok("path_params carries the captured parameter", meta["path_params"] == {"rid": 7})
    ok(
        "the :int converter produces an int, not a string",
        meta["path_params_types"] == {"rid": "int"},
    )

    meta = metadata("/ws/meta-str/lobby")
    ok(
        "an unannotated parameter stays a string",
        meta["path_params"] == {"room": "lobby"},
    )
    ok(
        "an unannotated parameter is typed str",
        meta["path_params_types"]["room"] == "str",
    )

    meta = metadata("/ws/meta-tail/a/b/c")
    ok(
        "a wildcard capture is the joined remainder",
        meta["path_params"] == {"rest": "a/b/c"},
    )


def test_query_and_cookies() -> None:
    meta = metadata("/ws/meta/7")
    ok(
        "a route with no query string has empty query_params",
        meta["query_params"] == {},
    )

    meta = metadata("/ws/meta/7?room=lobby&tag=a&tag=b&blank=")
    ok(
        "query_params keeps every repeated value and the blank one",
        meta["query_params"] == {"room": ["lobby"], "tag": ["a", "b"], "blank": [""]},
    )
    ok("query_string is still the raw text", meta["query_string"].startswith("room="))

    meta = metadata("/ws/meta/7", extra="Cookie: sid=abc123; theme=dark\r\n")
    ok(
        "cookies are parsed from the handshake Cookie header",
        meta["cookies"] == {"sid": "abc123", "theme": "dark"},
    )

    meta = metadata("/ws/meta/7")
    ok("no Cookie header yields an empty mapping", meta["cookies"] == {})


def test_client_ip() -> None:
    meta = metadata("/ws/meta/7")
    ok("client_ip is the socket peer by default", meta["client_ip"] == HOST)
    ok("peer_ip is the socket peer", meta["peer_ip"] == HOST)
    ok(
        "peer_port is the real ephemeral port",
        isinstance(meta["peer_port"], int) and meta["peer_port"] > 0,
    )

    meta = metadata("/ws/meta/7", extra="X-Forwarded-For: 203.0.113.9\r\n")
    ok(
        "an untrusted X-Forwarded-For does not move client_ip",
        meta["client_ip"] == HOST,
    )


def test_guard_sees_path_params() -> None:
    ok(
        "a guard denying on a captured parameter → 403, no handshake",
        status_is(raw_upgrade("/ws/guarded-room/13"), 403),
    )
    ok(
        "the same guard admits every other room",
        echoes("/ws/guarded-room/14", "hi"),
    )


def main() -> int:
    runner = AppRunner(
        "scripts._ws_gate_fixture:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
    )
    runner.start()
    try:
        print("=" * 60)
        print("WebSocket routing through the radix trie")
        print("=" * 60)
        test_routing()
        print("-" * 60)
        print("Request metadata on the connection object")
        print("-" * 60)
        test_path_params()
        test_first_frame_in_the_handshake_read()
        test_query_and_cookies()
        test_client_ip()
        test_guard_sees_path_params()
    finally:
        runner.stop()

    print()
    print("=" * 60)
    print(f"Results: {PASS} passed, {FAIL} failed")
    print("=" * 60)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
