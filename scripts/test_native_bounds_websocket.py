"""The WebSocket handshake echoes the subprotocol the client offered, or refuses.

``sendHandshakeEx`` built the 101 response by memcpy-ing into a 512-byte stack
array, and the one part of it the client controls — the ``Sec-WebSocket-Protocol``
token echoed back — was clamped to what was left::

    const plen = @min(proto.len, buf.len - pos - 4);
    @memcpy(buf[pos..][0..plen], proto[0..plen]);

Two things were wrong with that. The visible one: a subprotocol longer than the
remaining space was echoed TRUNCATED, so the server named a subprotocol the
client never offered — which RFC 6455 §4.1 requires the client to fail the
connection over, after the server had already sent a 101 and taken an admission
slot. The latent one: the clamp reserved four bytes for the two CRLFs and
nothing for the ``Sec-WebSocket-Extensions`` line, so a long subprotocol plus a
negotiated extension wrote about a hundred bytes past the end of a stack array.
Only the fact that this build never negotiates ``permessage-deflate`` kept that
from being reachable from the wire; nothing in the function said so, and the
flag is a parameter.

The handshake is now composed with ``bounds.Builder``, which refuses rather
than writing a prefix, and the subprotocol is echoed EXACTLY or the upgrade is
refused before the 101 — on the pre-upgrade ladder, where a status code still
exists. A subprotocol name is an IANA-registered token; ``MAX_SUBPROTOCOL_LEN``
is 256 bytes, far above any real one.

The same file covers ``buildHeadersDict``, which lowercased the header NAME into
a 256-byte stack array clamped with ``@min`` — so a longer header name reached
the WebSocket handler as a key the client never sent, and any two long names
sharing a 256-byte prefix arrived as one key. A name that does not fit the stack
buffer is now lowercased into an allocation instead of clamped.

What this proves, over raw sockets against a live native server:

  * a 4 KiB ``Sec-WebSocket-Protocol`` is refused with a 400 before the 101,
    not answered with a 101 naming a 342-byte prefix of it;
  * an ordinary subprotocol is still echoed back verbatim, so the refusal is
    about the length and not about the feature;
  * a 1 KiB header name reaches the handler as itself, and two 1 KiB names
    sharing a long prefix arrive as two distinct keys;
  * the server is still serving afterwards.

# hyper-test: e2e
"""

import base64
import json
import os
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import contextlib

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.websocket import WebSocketDisconnect  # noqa: E402

HOST = "127.0.0.1"
PORT = TEST_PORTS["native_bounds_websocket"]

app = HyperApp(title="native-bounds-websocket-fixture")


@app.get("/health")
async def health(request):
    return Response.text("ok")


async def _echo(ws) -> None:
    await ws.accept()
    try:
        while True:
            msg = await ws.receive()
            if isinstance(msg, bytes):
                await ws.send_bytes(msg)
            else:
                await ws.send_text(msg)
    except WebSocketDisconnect:
        pass


async def _report_headers(ws) -> None:
    """Send back the header keys the native scope builder produced."""
    await ws.accept()
    headers = ws.headers
    keys = sorted(k for k in headers if k.startswith("x-long-"))
    await ws.send_text(json.dumps({"keys": keys, "count": len(headers)}))
    with contextlib.suppress(WebSocketDisconnect):
        await ws.receive()


app.websocket("/ws/echo")(_echo)
app.websocket("/ws/headers")(_report_headers)


# ── wire helpers ─────────────────────────────────────────────────────────────


def _upgrade(path: str, extra_headers: str = "", timeout: float = 5.0) -> bytes:
    """Send one upgrade request; return the response head (through CRLFCRLF)."""
    key = base64.b64encode(os.urandom(16)).decode()
    wire = (
        f"GET {path} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"{extra_headers}\r\n"
    ).encode("latin-1")
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(wire)
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 262144:
                try:
                    chunk = s.recv(65536)
                except TimeoutError, OSError:
                    break
                if not chunk:
                    break
                head += chunk
            return head
    except OSError:
        return b""


def _upgrade_and_read_text(path: str, extra_headers: str = "") -> str:
    """Complete an upgrade and read one text frame the server sends first."""
    key = base64.b64encode(os.urandom(16)).decode()
    wire = (
        f"GET {path} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"{extra_headers}\r\n"
    ).encode("latin-1")
    with socket.create_connection((HOST, PORT), timeout=8.0) as s:
        s.settimeout(8.0)
        s.sendall(wire)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                return ""
            buf += chunk
        rest = buf.split(b"\r\n\r\n", 1)[1]
        while len(rest) < 2:
            chunk = s.recv(65536)
            if not chunk:
                return ""
            rest += chunk
        length = rest[1] & 0x7F
        offset = 2
        if length == 126:
            while len(rest) < 4:
                rest += s.recv(65536)
            length = int.from_bytes(rest[2:4], "big")
            offset = 4
        elif length == 127:
            while len(rest) < 10:
                rest += s.recv(65536)
            length = int.from_bytes(rest[2:10], "big")
            offset = 10
        while len(rest) < offset + length:
            chunk = s.recv(65536)
            if not chunk:
                break
            rest += chunk
        return rest[offset : offset + length].decode("utf-8", "replace")


def status_of(head: bytes) -> int:
    if not head.startswith(b"HTTP/"):
        return 0
    parts = head.split(b"\r\n", 1)[0].split(b" ")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


# ── checks ───────────────────────────────────────────────────────────────────


def check_subprotocol_is_echoed_or_refused() -> None:
    normal = _upgrade("/ws/echo", "Sec-WebSocket-Protocol: chat.v1\r\n")
    check(
        "an ordinary subprotocol still completes the upgrade",
        status_of(normal) == 101,
        f"status={status_of(normal)} head={normal[:120]!r}",
    )
    check(
        "and is echoed back exactly as offered",
        b"Sec-WebSocket-Protocol: chat.v1\r\n" in normal,
        repr(normal[:300]),
    )

    huge = "p" * 4096
    oversized = _upgrade("/ws/echo", f"Sec-WebSocket-Protocol: {huge}\r\n")
    check(
        "a 4 KiB subprotocol does not complete the upgrade",
        status_of(oversized) != 101,
        f"status={status_of(oversized)} head={oversized[:200]!r}",
    )
    check(
        "it is refused with a 400 while a status is still possible",
        status_of(oversized) == 400,
        f"status={status_of(oversized)}",
    )
    check(
        "no prefix of the offered subprotocol is echoed back",
        b"Sec-WebSocket-Protocol:" not in oversized,
        repr(oversized[:300]),
    )

    # Exactly at the ceiling: still a real subprotocol, still echoed whole.
    at_cap = "q" * 256
    capped = _upgrade("/ws/echo", f"Sec-WebSocket-Protocol: {at_cap}\r\n")
    check(
        "a subprotocol at the ceiling is echoed in full, not shortened",
        status_of(capped) == 101
        and f"Sec-WebSocket-Protocol: {at_cap}\r\n".encode("latin-1") in capped,
        f"status={status_of(capped)} len={len(capped)}",
    )


def check_long_header_names_are_not_clamped() -> None:
    name_a = "x-long-" + "a" * 1000
    name_b = "x-long-" + "a" * 990 + "b" * 10
    body = _upgrade_and_read_text(
        "/ws/headers",
        f"{name_a}: 1\r\n{name_b}: 2\r\n",
    )
    check("the header-reporting route answered", bool(body), repr(body[:80]))
    if not body:
        return
    payload = json.loads(body)
    keys = payload["keys"]
    check(
        "two long header names arrive as two distinct keys",
        len(keys) == 2,
        f"keys={[k[:24] + '…' for k in keys]}",
    )
    check(
        "a 1 KiB header name arrives at its full length, not clamped to 256",
        all(len(k) == len(name_a) for k in keys),
        f"lengths={[len(k) for k in keys]} expected {len(name_a)}",
    )
    check(
        "the names arrive as themselves, lowercased",
        sorted(keys) == sorted([name_a, name_b]),
        f"first={keys[0][:32]!r}",
    )


def check_server_survives() -> None:
    with socket.create_connection((HOST, PORT), timeout=5.0) as s:
        s.settimeout(5.0)
        s.sendall(
            f"GET /health HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode()
        )
        raw = s.recv(65536)
    check(
        "the server is still serving after every oversized handshake",
        raw.startswith(b"HTTP/1.1 200"),
        repr(raw[:80]),
    )


def run() -> None:
    check_subprotocol_is_echoed_or_refused()
    check_long_header_names_are_not_clamped()
    check_server_survives()


def main() -> bool:
    print("=" * 70)
    print("Native bounds: the handshake says what the client offered")
    print("=" * 70)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        f"{Path(__file__).stem}:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
        env={"PYTHONPATH": pythonpath},
    ):
        time.sleep(0.1)
        run()

    return finish()


if __name__ == "__main__":
    run_main(main)
