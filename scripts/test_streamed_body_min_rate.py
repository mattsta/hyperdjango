"""A body streamed past MAX_BODY_SIZE is held to a minimum rate, and never truncated silently.

# hyper-test: e2e
# hyper-test-concurrency: exclusive

Run: uv run hyper-test streamed_body_min_rate

A body within MAX_BODY_SIZE waits on the reactor while it arrives, so a slow
client holds no worker. A body past it is pulled by its handler through
``request.stream()``, on the handler's worker. That reader used to block on
each chunk for up to the receive timeout (30 s), so a client trickling a byte
per timeout held the worker for as long as it liked, and a client that closed
early handed the handler a short body that looked complete.

Now each wait is bounded by ``REQUEST_BODY_MIN_RATE`` after
``REQUEST_BODY_MIN_RATE_GRACE_MS``:

* a complete body streams through whole;
* a client that stops sending partway is answered 408 once it falls below
  the floor, and the handler sees the refusal, not a short body;
* a client that closes partway makes ``request.stream()`` raise 400 in the
  handler, so a truncated upload never passes as a complete one;
* the server holds the rate and grace it was configured with
  (``_native_config_snapshot``).

Measured peak RSS: about 120 MB (one interpreter, the in-process server).
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.exceptions import HTTPException  # noqa: E402
from hyperdjango.testkit import check, finish, override_setting, run_main  # noqa: E402

PORT = TEST_PORTS["streamed_body_min_rate"]

#: Small enough that every body below streams.
MAX_BODY = 1024
#: The floor and its grace, short so a stalled client is refused quickly.
MIN_RATE = 1000
GRACE_MS = 300
#: How long the test waits on any one answer before calling it a hang.
HANG_GUARD_S = 20.0

#: The streaming threshold is the app's own (resolved at construction), so it
#: is given here rather than through a setting overridden after import.
app = HyperApp(title="streamed-body-min-rate-fixture", max_body_size=MAX_BODY)

#: What each streaming handler saw, by request tag: the byte count, or the
#: status of the refusal request.stream() raised.
_seen: dict[str, int | str] = {}
_seen_lock = threading.Lock()


@app.post("/upload/{tag}")
async def upload(request, tag: str):
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
    except HTTPException as exc:
        with _seen_lock:
            _seen[tag] = f"refused {exc.status_code}"
        raise
    with _seen_lock:
        _seen[tag] = total
    return Response.text(str(total))


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


def head(tag: str, length: int) -> bytes:
    return (
        f"POST /upload/{tag} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n"
        f"Connection: close\r\nContent-Length: {length}\r\n\r\n"
    ).encode()


def status_of(sock: socket.socket) -> int:
    buf = b""
    while b"\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return 0
        buf += chunk
    return int(buf.split(b" ", 2)[1])


def wait_ready() -> bool:
    end = time.monotonic() + 60.0
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=2.0) as sock:
                sock.sendall(
                    b"GET /ping HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
                )
                if status_of(sock) == 200:
                    return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def seen(tag: str) -> int | str | None:
    """What the handler recorded for ``tag``, once it has (hang-guarded)."""
    end = (
        time.monotonic() + HANG_GUARD_S
    )  # timing-window: a hang guard, not an assertion
    while time.monotonic() < end:
        with _seen_lock:
            if tag in _seen:
                return _seen[tag]
        time.sleep(0.01)
    return None


def test_the_server_holds_the_configured_floor() -> None:
    snap = native._native_config_snapshot()
    check(
        "the native server holds the configured rate and grace",
        snap["body_min_rate"] == MIN_RATE
        and snap["body_min_rate_grace_ms"] == GRACE_MS,
        f"{snap['body_min_rate']} {snap['body_min_rate_grace_ms']}",
    )


def test_a_complete_body_streams_whole() -> None:
    """Streamed, not buffered: the handler reads it through request.stream()'s
    native reader (``_stream_content_length`` set), and it arrives whole."""
    length = 50 * 1024
    with socket.create_connection(("127.0.0.1", PORT)) as sock:
        sock.settimeout(HANG_GUARD_S)
        sock.sendall(head("whole", length) + b"x" * length)
        status = status_of(sock)
    check(
        "a complete body past MAX_BODY_SIZE streams through whole",
        status == 200 and seen("whole") == length,
        f"{status} {seen('whole')!r}",
    )


def test_a_stalled_body_is_refused() -> None:
    with socket.create_connection(("127.0.0.1", PORT)) as sock:
        sock.settimeout(HANG_GUARD_S)
        sock.sendall(head("stalled", 100_000) + b"x" * 2_000)
        status = status_of(sock)
    check(
        "a body that stops arriving is answered 408 once below the floor",
        status == 408,
        str(status),
    )
    check(
        "and the handler saw the refusal, not a short body",
        seen("stalled") == "refused 408",
        repr(seen("stalled")),
    )


def test_a_truncated_body_never_passes_as_complete() -> None:
    with socket.create_connection(("127.0.0.1", PORT)) as sock:
        sock.sendall(head("truncated", 100_000) + b"x" * 3_000)
    check(
        "a client that closes partway makes the handler's stream raise 400",
        seen("truncated") == "refused 400",
        repr(seen("truncated")),
    )


def main() -> bool:
    print("=" * 70)
    print("streamed request bodies: minimum rate and truncation")
    print("=" * 70)
    with (
        override_setting("REQUEST_BODY_MIN_RATE", MIN_RATE),
        override_setting("REQUEST_BODY_MIN_RATE_GRACE_MS", GRACE_MS),
    ):
        server = threading.Thread(
            target=app.run,
            kwargs={"host": "127.0.0.1", "port": PORT},
            name="streamed-body-server",
            daemon=True,
        )
        server.start()
        if not check("the server came up", wait_ready(), f"port {PORT}"):
            return finish()
        try:
            test_the_server_holds_the_configured_floor()
            test_a_complete_body_streams_whole()
            test_a_stalled_body_is_refused()
            test_a_truncated_body_never_passes_as_complete()
        finally:
            native._server_shutdown()
            server.join(timeout=60.0)
    check("the server shut down cleanly", not server.is_alive())
    return finish()


if __name__ == "__main__":
    run_main(main)
