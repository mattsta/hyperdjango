"""Strict RFC 6455 server-side hardening tests.

# hyper-test: e2e

Unlike test_websocket_frame_fuzz (which passes if the server merely doesn't
crash), these assert the server actively REJECTS protocol violations by
closing the connection — the behavior a hardened, production server must
have. Guards against a regression that silently starts accepting
non-conformant frames.

  - §5.1: client→server frames MUST be masked → unmasked frame rejected.
  - §5.5: control frames MUST be ≤125 bytes and unfragmented → oversized or
    fragmented ping/pong/close rejected.
  - Sanity: a well-formed masked frame is still processed normally.

Runs against the minimal native echo app (no DB required).
"""

import base64
import os
import socket
import struct
import sys

from e2e_helper import TEST_PORTS, AppRunner

from hyperdjango.websocket import validate_close

HOST = "127.0.0.1"
PORT = TEST_PORTS["websocket_rfc_hardening"]
GATE_PORT = TEST_PORTS["ws_upgrade_gate"]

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


def _handshake(s: socket.socket) -> bool:
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(
        (
            f"GET /ws/echo HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            return False
        resp += chunk
    return b"101" in resp


def _frame(opcode: int, payload: bytes, mask: bool = True, fin: bool = True) -> bytes:
    b = bytearray([(0x80 if fin else 0x00) | opcode])
    ln = len(payload)
    mb = 0x80 if mask else 0x00
    if ln < 126:
        b.append(mb | ln)
    elif ln < 65536:
        b.append(mb | 126)
        b += struct.pack("!H", ln)
    else:
        b.append(mb | 127)
        b += struct.pack("!Q", ln)
    if mask:
        k = os.urandom(4)
        b += k
        b += bytes(c ^ k[i % 4] for i, c in enumerate(payload))
    else:
        b += payload
    return bytes(b)


def _rejects(send_bytes: bytes) -> bool:
    """True if the server closes the connection after receiving send_bytes."""
    s = socket.create_connection((HOST, PORT), timeout=3)
    s.settimeout(3)
    try:
        if not _handshake(s):
            return False
        s.sendall(send_bytes)
        try:
            data = s.recv(4096)
        except TimeoutError, ConnectionResetError, OSError:
            return True  # reset/closed = rejected
        # Empty read = peer closed; a close-frame opcode (0x8) = rejected.
        return data == b"" or (len(data) >= 1 and (data[0] & 0x0F) == 0x8)
    finally:
        s.close()


def _echoes(payload: bytes) -> bool:
    s = socket.create_connection((HOST, PORT), timeout=3)
    s.settimeout(3)
    try:
        if not _handshake(s):
            return False
        s.sendall(_frame(0x1, payload, mask=True))
        data = s.recv(4096)
        return payload in data
    finally:
        s.close()


def _raw_upgrade(
    request_line: str,
    *,
    key: str | None = None,
    extra: str = "",
    port: int = PORT,
) -> bytes:
    """Send one hand-built upgrade request and return the raw response bytes.

    Raw sockets (not a WebSocket client) are the only way to observe what the
    server writes BEFORE it would switch protocols — the whole point of the
    pre-handshake gate is that a rejection is still an ordinary HTTP response.
    """
    if key is None:
        key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection((HOST, port), timeout=3)
    s.settimeout(3)
    try:
        s.sendall(
            (
                f"{request_line}\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n{extra}\r\n"
            ).encode()
        )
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


def _status_is(resp: bytes, status: int) -> bool:
    """Response carries exactly `status` and never completed the upgrade."""
    return resp.startswith(f"HTTP/1.1 {status} ".encode()) and b"101" not in resp


def _gate_handshake(s: socket.socket) -> bool:
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(
        (
            f"GET /ws/echo HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            return False
        resp += chunk
    return b"101" in resp


def _close_code(chunks: list[bytes]) -> int | None:
    """Send frames to the gate fixture and return the close code it answers with.

    None means the server dropped the connection without a close frame — which
    is precisely the behavior these cases exist to forbid. The gate fixture runs
    the default shared-loop receive path, so this measures what production uses.
    """
    s = socket.create_connection((HOST, GATE_PORT), timeout=5)
    s.settimeout(5)
    try:
        if not _gate_handshake(s):
            return None
        for chunk in chunks:
            s.sendall(chunk)
        data = b""
        while len(data) < 4:
            try:
                more = s.recv(4096)
            except TimeoutError, ConnectionResetError, OSError:
                break
            if not more:
                break
            data += more
        if len(data) < 4 or (data[0] & 0x0F) != 0x8:
            return None
        return struct.unpack("!H", data[2:4])[0]
    finally:
        s.close()


def _oversize_header(payload_len: int) -> bytes:
    """A masked text-frame header claiming `payload_len` bytes, plus a few of them.

    The length is refused before the payload is read, so there is no need to
    actually push megabytes at the server to exercise the limit.
    """
    b = bytearray([0x81])
    if payload_len < 65536:
        b.append(0x80 | 126)
        b += struct.pack("!H", payload_len)
    else:
        b.append(0x80 | 127)
        b += struct.pack("!Q", payload_len)
    b += b"\x00\x00\x00\x00"  # mask key (all zeroes — payload is never read)
    b += b"abcd"
    return bytes(b)


def _fragment(opcode: int, payload: bytes, fin: bool) -> bytes:
    return _frame(opcode, payload, mask=True, fin=fin)


def _read_close_frame(path: str) -> bytes | None:
    """Upgrade to `path` and return the raw close frame the server sends."""
    key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection((HOST, GATE_PORT), timeout=5)
    s.settimeout(5)
    try:
        s.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                return None
            data += chunk
        if b"101" not in data:
            return None
        rest = data.split(b"\r\n\r\n", 1)[1]
        while len(rest) < 2 or len(rest) < 2 + (rest[1] & 0x7F):
            try:
                more = s.recv(4096)
            except TimeoutError, ConnectionResetError, OSError:
                break
            if not more:
                break
            rest += more
        if len(rest) < 2 or (rest[0] & 0x0F) != 0x8:
            return None
        return rest[: 2 + (rest[1] & 0x7F)]
    finally:
        s.close()


def main() -> int:
    # AppRunner handles stale-port cleanup + readiness polling + clean
    # teardown (the established e2e pattern), avoiding hand-rolled subprocess
    # management and fixed-port collisions.
    runner = AppRunner(
        "benchmarks.websocket.apps.native_echo:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
    )
    runner.start()
    try:
        print("=" * 60)
        print("WebSocket RFC 6455 hardening")
        print("=" * 60)
        ok(
            "§5.1 unmasked client frame rejected",
            _rejects(_frame(0x1, b"hello", mask=False)),
        )
        ok(
            "§5.5 oversized ping (>125B) rejected",
            _rejects(_frame(0x9, b"x" * 200, mask=True)),
        )
        ok(
            "§5.5 fragmented control frame rejected",
            _rejects(_frame(0x9, b"hi", mask=True, fin=False)),
        )
        ok("well-formed masked frame still echoes", _echoes(b"rfc-ok"))

        print("-" * 60)
        print("Pre-handshake gate (no 101 is ever written)")
        print("-" * 60)
        ok(
            "§4.1 POST upgrade → 405, no handshake",
            _status_is(_raw_upgrade("POST /ws/echo HTTP/1.1"), 405),
        )
        ok(
            "§4.1 HTTP/1.0 upgrade → 400, no handshake",
            _status_is(_raw_upgrade("GET /ws/echo HTTP/1.0"), 400),
        )
        ok(
            "§4.1 short Sec-WebSocket-Key → 400, no handshake",
            _status_is(_raw_upgrade("GET /ws/echo HTTP/1.1", key="tooshort"), 400),
        )
        ok(
            "§4.1 non-base64 24-char key → 400, no handshake",
            _status_is(_raw_upgrade("GET /ws/echo HTTP/1.1", key="!" * 24), 400),
        )
        ok(
            "duplicate Sec-WebSocket-Key → 400, no handshake",
            _status_is(
                _raw_upgrade(
                    "GET /ws/echo HTTP/1.1",
                    extra=f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n",
                ),
                400,
            ),
        )
        ok(
            "duplicate Origin → 400, no handshake",
            _status_is(
                _raw_upgrade(
                    "GET /ws/echo HTTP/1.1",
                    extra=f"Origin: http://{HOST}\r\nOrigin: http://evil.example\r\n",
                ),
                400,
            ),
        )
        ok(
            "valid upgrade still reaches 101",
            b"101" in _raw_upgrade("GET /ws/echo HTTP/1.1"),
        )
    finally:
        runner.stop()

    # Route lookup + per-route upgrade guards need a second app: routes that
    # deny, a route that raises, and a route that admits.
    gate = AppRunner(
        "scripts._ws_gate_fixture:app",
        host=HOST,
        port=GATE_PORT,
        readiness_path="/health",
    )
    gate.start()
    try:
        print("-" * 60)
        print("Route lookup and upgrade guards (pre-101)")
        print("-" * 60)

        def gate_upgrade(path: str, extra: str = "") -> bytes:
            return _raw_upgrade(f"GET {path} HTTP/1.1", extra=extra, port=GATE_PORT)

        ok(
            "unregistered path → 404, no handshake",
            _status_is(gate_upgrade("/ws/nope"), 404),
        )
        ok(
            "guard denying 403 → 403, no handshake",
            _status_is(gate_upgrade("/ws/denied-403"), 403),
        )
        ok(
            "guard denying 429 → 429, no handshake",
            _status_is(gate_upgrade("/ws/denied-429"), 429),
        )
        ok(
            "guard denying 503 → 503, no handshake",
            _status_is(gate_upgrade("/ws/denied-503"), 503),
        )
        ok(
            "guard denying an unsupported status → 403",
            _status_is(gate_upgrade("/ws/denied-418"), 403),
        )
        ok(
            "guard raising → 403 fail-closed",
            _status_is(gate_upgrade("/ws/raises"), 403),
        )
        ok(
            "guard returning a non-int → 403 fail-closed",
            _status_is(gate_upgrade("/ws/garbage"), 403),
        )
        ok(
            "async guard → 403 fail-closed (cannot be awaited pre-upgrade)",
            _status_is(gate_upgrade("/ws/async-guard"), 403),
        )
        ok(
            "guard returning None admits → 101",
            b"101" in gate_upgrade("/ws/admitted"),
        )
        ok(
            "header-inspecting guard refuses without the token → 401",
            _status_is(gate_upgrade("/ws/token"), 401),
        )
        ok(
            "header-inspecting guard admits with the token → 101",
            b"101"
            in gate_upgrade("/ws/token", extra="Authorization: Bearer let-me-in\r\n"),
        )
        ok(
            "unguarded route on the same app still upgrades",
            b"101" in gate_upgrade("/ws/echo"),
        )

        print("-" * 60)
        print("Close codes on the default (shared-loop) receive path")
        print("-" * 60)
        # 64 KiB ceiling, set by the fixture app.
        limit = 64 * 1024
        ok(
            "§7.4.1 single over-limit frame closes 1009",
            _close_code([_oversize_header(limit * 2)]) == 1009,
        )
        # 32 KiB + 32 KiB is exactly at the limit; the third fragment crosses it.
        chunk = b"x" * (32 * 1024)
        ok(
            "§7.4.1 reassembled message over the limit closes 1009",
            _close_code(
                [
                    _fragment(0x1, chunk, fin=False),
                    _fragment(0x0, chunk, fin=False),
                    _fragment(0x0, chunk, fin=True),
                ]
            )
            == 1009,
        )
        rsv = bytearray(_frame(0x1, b"hi", mask=True))
        rsv[0] |= 0x40  # RSV1 — no extension is negotiated
        ok(
            "§5.2 reserved bit set closes 1002",
            _close_code([bytes(rsv)]) == 1002,
        )
        ok(
            "§5.1 unmasked client frame closes 1002",
            _close_code([_frame(0x1, b"hello", mask=False)]) == 1002,
        )
        ok(
            "§5.5 over-limit control frame closes 1002",
            _close_code([_frame(0x9, b"x" * 200, mask=True)]) == 1002,
        )

        print("-" * 60)
        print("Close frame construction")
        print("-" * 60)
        frame = _read_close_frame("/ws/long-reason")
        ok("close frame is emitted for a long reason", frame is not None)
        if frame is not None:
            payload_len = frame[1] & 0x7F
            ok(
                f"§5.5 close payload fits the control limit ({payload_len} ≤ 125)",
                payload_len <= 125 and len(frame) == 2 + payload_len,
            )
            ok(
                "§5.5 close uses the 7-bit length form",
                payload_len < 126,
            )
            ok(
                "close code survives the truncation",
                struct.unpack("!H", frame[2:4])[0] == 1000,
            )
            reason_bytes = frame[4 : 2 + payload_len]
            try:
                reason_bytes.decode("utf-8")
                valid_utf8 = True
            except UnicodeDecodeError:
                valid_utf8 = False
            ok("§8.1 truncated reason is still valid UTF-8", valid_utf8)

        print("-" * 60)
        print("Close code validation (Python API)")
        print("-" * 60)
        try:
            validate_close(99999, "")
            ok("ws.close(99999) raises ValueError", False)
        except ValueError:
            ok("ws.close(99999) raises ValueError", True)
        for bad in (1004, 1005, 1006, 1015, 0, -1, 2999, 5000):
            try:
                validate_close(bad, "")
                ok(f"ws.close({bad}) raises ValueError", False)
            except ValueError:
                ok(f"ws.close({bad}) raises ValueError", True)
        for good in (1000, 1001, 1011, 1013, 3000, 4403, 4999):
            try:
                validate_close(good, "ok")
                ok(f"ws.close({good}) is accepted", True)
            except ValueError:
                ok(f"ws.close({good}) is accepted", False)
        ok(
            "a long reason is truncated to 123 bytes on a character boundary",
            len(validate_close(1000, "é" * 200).encode("utf-8")) <= 123,
        )
        ok(
            "a short reason is passed through untouched",
            validate_close(1000, "bye") == "bye",
        )
    finally:
        gate.stop()

    print(f"\nResults: {PASS}/{PASS + FAIL} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
