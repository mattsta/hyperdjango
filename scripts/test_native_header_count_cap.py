"""REQUEST_MAX_HEADERS is a ceiling on the only server this platform ships.

What was wrong
--------------
``hyperdjango/limits.py:max_headers()`` had exactly one caller — inside
``Request.from_asgi``. The native server does not go through ``from_asgi``: it
builds the header dict itself and hands it straight to ``Request(...)``, and its
own header parser had no count cap. The only bound on the native path was the
8 KiB header block, under which about two thousand minimal headers fit.

So ``docs/security.md`` telling an operator to "lower REQUEST_MAX_HEADERS for a
public edge" changed nothing about the server they were running, and
``conf.py``'s "Maximum headers one request may carry" was not a maximum.

The fix
-------
The count is taken by the single header walk ``scanRequestHead`` already does
and compared against ``server_config.max_request_headers`` before the WebSocket
ladder, before framing, and before any of it becomes a Python object — a ceiling
applied after the allocation is not a ceiling. The value reaches the native
layer through ``_export_native_config``, the one sanctioned settings bridge, so
the setting is its single source; ``_native_config_snapshot()`` reads back what
the server actually resolved.

What this proves
----------------
At the cap the request is served; one header over it is answered 431 with the
unified error body and ``Connection: close``; and the snapshot reports the
number the server is enforcing. Reverting the cap makes the over-cap request
succeed, which is the defect.

# hyper-test: e2e
"""

import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import contextlib

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.limits import max_headers  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.reads import field, parse_json_object  # noqa: E402

PORT = TEST_PORTS["native_header_count_cap"]

app = HyperApp(title="native-header-count-fixture")


@app.get("/count")
async def count(request) -> Response:
    """Echo how many headers the request actually carried."""
    return Response.json({"headers": len(request.headers)})


@app.get("/native-config")
async def native_config(request) -> Response:
    from hyperdjango._hyperdjango_native import _native_config_snapshot

    return Response.json(_native_config_snapshot())


def _raw(host: str, port: int, payload: bytes) -> bytes:
    """Send raw bytes and read whatever comes back before the socket ends.

    A refusal is written and the socket closed while the client may still be
    writing, so both halves can see an RST — the response bytes are already in
    the receive buffer when that happens, and they are what is being asserted on.
    """
    with socket.create_connection((host, port), timeout=5) as s:
        data = b""
        with contextlib.suppress(ConnectionResetError, BrokenPipeError):
            s.sendall(payload)
        s.settimeout(5)
        while len(data) < 65536:
            try:
                chunk = s.recv(4096)
            except TimeoutError, ConnectionResetError:
                break
            if not chunk:
                break
            data += chunk
        return data


def _request_with(host: str, port: int, extra: int) -> bytes:
    """A GET carrying `extra` X-N headers on top of Host and Connection."""
    lines = [b"GET /count HTTP/1.1", b"Host: t", b"Connection: close"]
    lines.extend(b"X-%d: v" % i for i in range(extra))
    return _raw(host, port, b"\r\n".join(lines) + b"\r\n\r\n")


def _status(raw: bytes) -> int:
    parts = raw.split(b"\r\n", 1)[0].split(b" ")
    return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0


def _body(raw: bytes) -> bytes:
    return raw.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in raw else b""


def _connection_token(raw: bytes) -> str:
    head = raw.split(b"\r\n\r\n", 1)[0]
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"connection":
            return value.strip().decode("latin-1").lower()
    return ""


def main() -> bool:
    cap = max_headers()
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    with AppRunner(
        "test_native_header_count_cap:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath},
    ) as r:
        host, port = r.host, r.port

        snapshot = parse_json_object(
            _body(
                _raw(
                    host,
                    port,
                    b"GET /native-config HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n",
                )
            ).decode("utf-8")
        )
        resolved = field(snapshot, "max_request_headers", int)
        check(
            "the server resolved the setting's value as its header ceiling",
            resolved == cap,
            f"snapshot {resolved} vs setting {cap}",
        )

        # Host + Connection are two of the count, so `cap - 2` extras lands
        # exactly on the ceiling.
        at_cap = _request_with(host, port, cap - 2)
        check(
            "a request at the cap is served",
            _status(at_cap) == 200,
            f"got {_status(at_cap)}",
        )
        check(
            "…and carried every header",
            field(parse_json_object(_body(at_cap).decode("utf-8")), "headers", int)
            == cap,
            _body(at_cap)[:120].decode("latin-1", "replace"),
        )

        over = _request_with(host, port, cap - 1)
        check(
            "one header over the cap is refused",
            _status(over) == 431,
            f"got {_status(over)}",
        )
        check(
            "…with the unified error body",
            field(parse_json_object(_body(over).decode("utf-8")), "status", int) == 431,
            _body(over)[:160].decode("latin-1", "replace"),
        )
        check(
            "…and the connection it is about to close",
            _connection_token(over) == "close",
            f"got {_connection_token(over)!r}",
        )

        # Far over the cap but still inside the 8 KiB header block — the region
        # the old code accepted, about two thousand headers wide.
        flood = _request_with(host, port, 900)
        check(
            "a header flood under 8 KiB is refused too",
            _status(flood) == 431,
            f"got {_status(flood)}",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
