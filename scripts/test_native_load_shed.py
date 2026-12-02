"""A threaded server past its shed cap answers 503 and keeps nothing for it.

Threaded mode pins one worker per connection; past ``HTTP_MAX_PENDING`` queued
connections the accept thread answers a new one at once — the unified 503,
``Connection: close`` — and closes it, rather than queue it to starve.

That close happens at the client's connection rate on a connection the server
never read from, so HOW it closes matters. An orderly close (FIN) makes the
server the active closer: a shed connection can end in a TIME_WAIT on the
server's listening port, and a later client that reuses that address pair is
then at the mercy of the OS's TIME_WAIT rules — its connect() can wait the
TIME_WAIT out (a benchmark's wrk saw "unable to connect … Operation timed out"
in the overload band). The shed close is abortive instead: the 503 goes out,
then a RST, and the server holds no state for the connection.

What a shed client sees is therefore one of two immediate refusals, both
designed: it reads the 503 and then the reset, or — when the reset reaches it
before it reads (a client slow to return from connect() on a busy host) — the
reset alone. What it never sees is an orderly end of stream (the close that
leaves server state) or a connection left open.

So, with one worker (pinned by connection A) and a cap of one (connection B
queued), every further connection is shed, and each one:

* ends in a reset — never an orderly EOF, never open;
* received, before the reset, nothing or exactly the unified 503 with
  ``Connection: close`` (the reset follows the bytes in order, never cuts one).

    uv run hyper-test native_load_shed
"""

# hyper-test: e2e

import errno
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.reads import field, parse_json_object  # noqa: E402

HOST = "127.0.0.1"
APP = "services.hello.app:app"
PORT = TEST_PORTS["native_load_shed"]
SHED_ROUNDS = 5
READ_TIMEOUT_S = 10.0


def _open() -> socket.socket:
    sock = socket.create_connection((HOST, PORT), timeout=READ_TIMEOUT_S)
    sock.settimeout(READ_TIMEOUT_S)
    return sock


def _get(sock: socket.socket) -> int:
    """One keep-alive GET / and its status, the body consumed."""
    sock.sendall(
        f"GET / HTTP/1.1\r\nHost: {HOST}:{PORT}\r\nConnection: keep-alive\r\n\r\n".encode()
    )
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return 0
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk
    return int(head.split(b" ", 2)[1])


def _is_reset(exc: OSError) -> bool:
    return isinstance(exc, ConnectionResetError) or exc.errno == errno.ECONNRESET


def _shed_once() -> tuple[bytes, str]:
    """Connect once past the cap and read until the stream ends: what arrived,
    and how it ended — ``reset``, ``eof`` (an orderly close) or ``open``
    (nothing ended it within the read timeout)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(READ_TIMEOUT_S)
    data = b""
    try:
        try:
            sock.connect((HOST, PORT))
        except OSError as exc:
            # The reset reached this socket before connect() returned.
            if _is_reset(exc):
                return data, "reset"
            raise
        while True:
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                return data, "open"
            except OSError as exc:
                if _is_reset(exc):
                    return data, "reset"
                raise
            if not chunk:
                return data, "eof"
            data += chunk
    finally:
        sock.close()


def _is_unified_503(raw: bytes) -> bool:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = lines[0].split(b" ", 2)
    closes = any(
        line.lower().replace(b" ", b"") == b"connection:close" for line in lines[1:]
    )
    if len(status) < 2 or status[1] != b"503" or not closes:
        return False
    # A 503 that arrived is the unified body, read strictly: a body that is
    # not that object fails here, naming what it held.
    doc = parse_json_object(body.decode("utf-8"))
    field(doc, "detail", str)
    return field(doc, "status", int) == 503


def main() -> bool:
    print("\n── past the shed cap ──")
    with AppRunner(
        APP,
        host=HOST,
        port=PORT,
        readiness_path="/",
        env={
            "HYPER_HTTP_SERVER_MODEL": "threaded",
            "HYPER_THREAD_POOL_SIZE": "1",
            "HYPER_HTTP_MAX_PENDING": "1",
        },
    ):
        pinned = _open()
        queued: socket.socket | None = None
        read_503 = 0
        try:
            check("A is served and pins the one worker", _get(pinned) == 200)
            # The readiness probe's connection has closed; B fills the queue.
            queued = _open()
            for n in range(SHED_ROUNDS):
                raw, ended = _shed_once()
                check(
                    f"shed connection {n + 1} ends in a reset — the server kept "
                    "nothing for it (no orderly close, not left open)",
                    ended == "reset",
                    ended,
                )
                check(
                    f"shed connection {n + 1} received nothing or exactly the "
                    "unified 503 with Connection: close before it",
                    raw == b"" or _is_unified_503(raw),
                    repr(raw[:300]),
                )
                read_503 += 1 if raw else 0
        finally:
            pinned.close()
            if queued is not None:
                queued.close()
        print(f"  ({read_503}/{SHED_ROUNDS} shed connections read the 503 first)")
    return finish()


if __name__ == "__main__":
    run_main(main)
