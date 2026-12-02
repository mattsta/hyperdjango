# hyper-test: e2e
"""The native server's own errors are the unified body, on the wire.

The framework promises ONE error body — {"detail","status"} — "no matter where
it is raised". The Zig HTTP server writes error bodies before any Python code
runs, so its shape is the first one a client sees, and 22 of its 50 error sites
did not keep the promise. A missing static file answered ``File not found`` as
text/plain while an unknown route on the same server answered
{"detail":"Not Found","status":404} as JSON; the admission-slot 503 answered
with no body and no content-type at all. A client that parses errors uniformly —
the entire reason the contract exists — could not.

Worse, the whole documented WebSocket pre-upgrade status ladder was off-contract.
That ladder exists so a refusal is an HTTP status a proxy or load balancer can
see instead of a completed 101 followed by a close frame nobody is watching for;
a status whose body is prose defeats half the point.

The gate that was supposed to prevent this judged only string literals that
already contained a "detail" key, so a text/plain body was not a violation — it
was invisible, and the gate reported zero. tests/test_error_contract.py now
judges the SITE and carries the planted-violation detectors for the gate itself.
This file is the other half: it proves the bytes on the wire, because a gate
reading source can be right about the source and wrong about the server.

What this proves: every reachable native refusal — the pre-upgrade ladder's 405,
400, 426 and 404, the 431 for an oversized header block, and the router's own
404 — arrives as application/json carrying {"detail","status"} with the status
in the body equal to the status on the status line. Reverting any site to
text/plain fails the check for that site.
"""

import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.reads import field, parse_json_object  # noqa: E402

PORT = TEST_PORTS["native_error_contract"]

app = HyperApp(title="native-error-contract-fixture")


@app.get("/alive")
def alive_route(request):
    return Response.text("ok")


@app.websocket("/ws")
async def ws_route(ws):
    await ws.accept()
    await ws.close()


def _raw(port: int, payload: bytes, timeout: float = 5.0) -> bytes:
    """One request, one connection, read to EOF."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            try:
                piece = sock.recv(65536)
            except TimeoutError, OSError:
                break
            if not piece:
                break
            chunks.append(piece)
    return b"".join(chunks)


def _split(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    """(status, lowercased headers, body) from a raw HTTP response."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1]) if len(lines[0].split(b" ")) > 1 else 0
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep:
            headers[name.decode("latin-1").strip().lower()] = value.decode(
                "latin-1"
            ).strip()
    return status, headers, body


def _assert_unified(label: str, raw: bytes, want_status: int) -> None:
    status, headers, body = _split(raw)
    if not check(f"{label} → {want_status}", status == want_status, f"got {status}"):
        return
    check(
        f"{label} is application/json",
        headers.get("content-type", "") == "application/json",
        f"content-type={headers.get('content-type')!r}",
    )
    parsed = parse_json_object(body.decode("utf-8"))
    check(
        f"{label} body is the unified shape",
        set(parsed) == {"detail", "status"},
        f"body={parsed!r}",
    )
    check(
        f"{label} body status matches the status line",
        field(parsed, "status", int) == want_status,
        f"body={parsed!r}",
    )
    check(
        f"{label} detail is a non-empty string",
        bool(field(parsed, "detail", str)),
        f"body={parsed!r}",
    )


def main() -> bool:
    with AppRunner("scripts.test_native_error_contract:app", port=PORT):
        base_headers = b"Host: t\r\nConnection: close\r\n"

        # The router's own 404 — the site that was ALREADY conforming, and the
        # reference the others were supposed to match.
        _assert_unified(
            "unknown route",
            _raw(PORT, b"GET /no-such-route HTTP/1.1\r\n" + base_headers + b"\r\n"),
            404,
        )

        # ── The WebSocket pre-upgrade ladder, rung by rung ──
        upgrade = (
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
        )
        _assert_unified(
            "ws upgrade with POST",
            _raw(PORT, b"POST /ws HTTP/1.1\r\nHost: t\r\n" + upgrade + b"\r\n"),
            405,
        )
        _assert_unified(
            "ws upgrade over HTTP/1.0",
            _raw(PORT, b"GET /ws HTTP/1.0\r\nHost: t\r\n" + upgrade + b"\r\n"),
            400,
        )
        _assert_unified(
            "ws upgrade with a duplicate security header",
            _raw(
                PORT,
                b"GET /ws HTTP/1.1\r\nHost: t\r\n"
                + upgrade
                + b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n",
            ),
            400,
        )
        _assert_unified(
            "ws upgrade with no key",
            _raw(
                PORT,
                b"GET /ws HTTP/1.1\r\nHost: t\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\r\n",
            ),
            400,
        )
        _assert_unified(
            "ws upgrade with a malformed key",
            _raw(
                PORT,
                b"GET /ws HTTP/1.1\r\nHost: t\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Key: not-a-nonce\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n",
            ),
            400,
        )

        # 426 also advertises the version we speak — the body must not have cost
        # the header the RFC requires.
        raw426 = _raw(
            PORT,
            b"GET /ws HTTP/1.1\r\nHost: t\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 99\r\n\r\n",
        )
        _assert_unified("ws upgrade with version 99", raw426, 426)
        _, headers426, _ = _split(raw426)
        check(
            "426 still advertises Sec-WebSocket-Version: 13",
            headers426.get("sec-websocket-version") == "13",
            f"headers={headers426!r}",
        )

        _assert_unified(
            "ws upgrade to an unknown path",
            _raw(PORT, b"GET /nope HTTP/1.1\r\nHost: t\r\n" + upgrade + b"\r\n"),
            404,
        )

        # ── A header block that never terminates, larger than the read buffer ──
        oversized = (
            b"GET /alive HTTP/1.1\r\nHost: t\r\n"
            + b"".join(b"X-Pad-%d: %s\r\n" % (i, b"p" * 200) for i in range(64))
            # deliberately no terminating blank line
        )
        _assert_unified("oversized header block", _raw(PORT, oversized), 431)

        # The server is still serving after every refusal — a conforming body is
        # worth nothing if producing it wedged the worker.
        status, _, body = _split(
            _raw(PORT, b"GET /alive HTTP/1.1\r\n" + base_headers + b"\r\n")
        )
        check(
            "server still serving",
            status == 200 and body == b"ok",
            f"{status} {body!r}",
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
