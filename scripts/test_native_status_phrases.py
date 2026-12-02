"""The native status line says what the status means, and closes when it closes.

What was wrong
--------------
Two separate defects on the same lines of ``server.zig``.

First, ``statusText`` was a nineteen-arm switch and every other status the
platform emits went on the wire as ``HTTP/1.1 <n> Unknown`` — 202 from the task
queue, 206 from every ranged download, 406/409/415 from the REST layer, 408, the
native static path's own 416, and every rung of the WebSocket version ladder's
426. The same application served over ASGI wrote the registered phrase, so one
product described one response two ways depending on which server answered it.

Second, ``_conn_close`` was assigned exactly once, from the client's own
``Connection`` header, and that assignment happens AFTER the WebSocket ladder
and is skipped entirely by the load-shed path, the 431 and the framing reject.
Every one of those writes a response advertising ``Connection: keep-alive`` and
then closes the socket — on the framing reject, whose own comment reads "never
keep-alive", and on the 503 whose block comment promises "Connection: close". A
pooling client or proxy that believes the header returns the connection to its
pool and discovers the FIN on its next request, turning one refusal into two.

The fix
-------
The phrases come from one list (``zig/src/http_status.zig``) covering the IANA
registry, with the class-generic phrase for anything outside it. Every terminal
exit goes through ``sendTerminalError`` / ``sendTerminalErrorWithHeaders`` /
``sendTerminalResponse``, which set ``_conn_close`` BEFORE the header is built.

What this proves
----------------
The whole native table is compared against Python's ``http.HTTPStatus``, code by
code, through ``_status_reason``; and the wire is read directly for the 431, the
framing 400, the framing 501, the WebSocket 405/400/426/404 rungs, plus a
non-terminal 404 to show the terminal helper did not simply make everything
close. Reverting the table brings back "Unknown"; reverting the helpers brings
back ``keep-alive`` on a socket that is about to be closed.

# hyper-test: e2e
"""

import http
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import _status_reason  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["native_status_phrases"]


def _raw(host: str, port: int, payload: bytes) -> bytes:
    """Send raw bytes, read until the header block is complete."""
    with socket.create_connection((host, port), timeout=5) as s:
        s.sendall(payload)
        s.settimeout(5)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            try:
                chunk = s.recv(4096)
            except TimeoutError:
                break
            if not chunk:
                break
            data += chunk
    return data


def _status_line(raw: bytes) -> str:
    return raw.split(b"\r\n", 1)[0].decode("latin-1") if raw else ""


def _connection_token(raw: bytes) -> str:
    head = raw.split(b"\r\n\r\n", 1)[0]
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"connection":
            return value.strip().decode("latin-1").lower()
    return ""


def _check_table() -> None:
    """Every registered status renders its registered phrase."""
    wrong: list[str] = []
    for status in http.HTTPStatus:
        got = _status_reason(int(status))
        if got != status.phrase:
            wrong.append(f"{int(status)}: native {got!r} != registry {status.phrase!r}")
    check(
        "every http.HTTPStatus code renders its registered phrase",
        not wrong,
        "; ".join(wrong[:12]),
    )
    # A code outside the registry gets its class, never "Unknown".
    check(
        "an unregistered 4xx gets the class-generic phrase",
        _status_reason(499) == "Client Error",
        f"got {_status_reason(499)!r}",
    )
    check(
        "an unregistered 2xx gets the class-generic phrase",
        _status_reason(299) == "Successful",
        f"got {_status_reason(299)!r}",
    )
    check(
        "a status outside every class is refused, not rendered",
        _status_reason(99) == "Unknown",
        f"got {_status_reason(99)!r}",
    )


def _check_wire(host: str, port: int) -> None:
    ws_head = (
        b"Host: t\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    )

    cases: list[tuple[str, bytes, str, str]] = [
        (
            "header block with no terminator",
            b"GET /echo HTTP/1.1\r\nHost: t\r\nX-Pad: " + b"a" * 9000,
            "HTTP/1.1 431 Request Header Fields Too Large",
            "close",
        ),
        (
            "duplicate Content-Length",
            b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: 5\r\n"
            b"Content-Length: 6\r\n\r\nhello",
            "HTTP/1.1 400 Bad Request",
            "close",
        ),
        (
            "Transfer-Encoding is not supported",
            b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            "HTTP/1.1 501 Not Implemented",
            "close",
        ),
        (
            "WebSocket upgrade over POST",
            b"POST /ws HTTP/1.1\r\n" + ws_head + b"Sec-WebSocket-Version: 13\r\n\r\n",
            "HTTP/1.1 405 Method Not Allowed",
            "close",
        ),
        (
            "WebSocket upgrade over HTTP/1.0",
            b"GET /ws HTTP/1.0\r\n" + ws_head + b"Sec-WebSocket-Version: 13\r\n\r\n",
            "HTTP/1.1 400 Bad Request",
            "close",
        ),
        (
            "WebSocket version other than 13",
            b"GET /ws HTTP/1.1\r\n" + ws_head + b"Sec-WebSocket-Version: 7\r\n\r\n",
            "HTTP/1.1 426 Upgrade Required",
            "close",
        ),
        (
            "WebSocket upgrade to an unrouted path",
            b"GET /nope HTTP/1.1\r\n" + ws_head + b"Sec-WebSocket-Version: 13\r\n\r\n",
            "HTTP/1.1 404 Not Found",
            "close",
        ),
        (
            "malformed Sec-WebSocket-Key",
            b"GET /ws HTTP/1.1\r\nHost: t\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Key: short\r\nSec-WebSocket-Version: 13\r\n\r\n",
            "HTTP/1.1 400 Bad Request",
            "close",
        ),
    ]

    for name, payload, want_line, want_conn in cases:
        raw = _raw(host, port, payload)
        check(
            f"{name}: status line",
            _status_line(raw) == want_line,
            f"got {_status_line(raw)!r}",
        )
        check(
            f"{name}: Connection token",
            _connection_token(raw) == want_conn,
            f"got {_connection_token(raw)!r}",
        )

    # An ordinary 404 is NOT terminal: the helper must not have turned every
    # error into a closing one.
    raw = _raw(host, port, b"GET /missing HTTP/1.1\r\nHost: t\r\n\r\n")
    check(
        "an ordinary 404 says Not Found",
        _status_line(raw) == "HTTP/1.1 404 Not Found",
        f"got {_status_line(raw)!r}",
    )
    check(
        "an ordinary 404 keeps the connection alive",
        _connection_token(raw) == "keep-alive",
        f"got {_connection_token(raw)!r}",
    )
    # …and a client asking to close still gets close.
    raw = _raw(
        host, port, b"GET /missing HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n"
    )
    check(
        "a client-requested close is still honoured",
        _connection_token(raw) == "close",
        f"got {_connection_token(raw)!r}",
    )


def main() -> bool:
    _check_table()
    with AppRunner(module_app="services._raw_http_fixture:app", port=PORT) as r:
        _check_wire(r.host, r.port)
    return finish()


if __name__ == "__main__":
    run_main(main)
