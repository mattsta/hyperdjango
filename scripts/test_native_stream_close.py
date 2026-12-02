"""A native stream the client abandons is closed by the chunk loop, not by a release.

# hyper-test: e2e

The native server (``scripts/_stream_close_fixture.py``) streams a chunk
every 20 ms forever; on its first step the generator parks the pull that
drives it in a reference cycle, and the server process runs with the cyclic
collector off. A client reads a few chunks and closes its socket. The chunk
loop's next write fails, and it calls the pull's ``close()``
(server.zig ``releaseStreamPull``): the generator's ``finally`` runs.

This is the detector for the close being an explicit protocol: a design
that closed the stream when the pull was RELEASED (a finalizer) never runs
here — the cycle keeps the pull alive and nothing collects it — and the
poll below ends with ``closed`` still 0.

A second client that reads the stream and leaves proves it again, and
``started`` / ``parked`` prove each stream really parked its pull.

Peak RSS: about 200 MB (this process and one native fixture server).

Run: uv run hyper-test native_stream_close
"""

import socket
import time

from e2e_helper import TEST_PORTS, AppRunner, http_get

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.reads import field

PORT = TEST_PORTS["native_stream_close"]
APP = "scripts._stream_close_fixture:app"

# timing-window: the longest the poll waits for the server's writes to find
# the client gone and the close to run; the poll ends the moment ``closed``
# moves, and the bound exists only so a close that never comes fails naming
# the counts instead of hanging.
WAIT_SECONDS = 20.0


def _read_then_leave(host: str, port: int, chunks: int) -> int:
    """GET /tick, read until ``chunks`` ticks arrived, close the socket.
    Returns the ticks seen."""
    request = f"GET /tick HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()
    seen = b""
    with socket.create_connection((host, port), timeout=WAIT_SECONDS) as sock:
        sock.sendall(request)
        while seen.count(b"tick ") < chunks:
            data = sock.recv(4096)
            if not data:
                break
            seen += data
    return seen.count(b"tick ")


def _closed_reaches(base: str, wanted: int) -> dict[str, int]:
    deadline = time.monotonic() + WAIT_SECONDS
    stats = http_get(f"{base}/stats").expect(200)
    while field(stats, "closed", int) < wanted and time.monotonic() < deadline:
        time.sleep(0.05)
        stats = http_get(f"{base}/stats").expect(200)
    return {k: field(stats, k, int) for k in ("started", "parked", "closed")}


def main() -> bool:
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        base = runner.url()
        for n in (1, 2):
            seen = _read_then_leave("127.0.0.1", PORT, 3)
            check(f"client {n} read three ticks, then left", seen >= 3, str(seen))
            counts = _closed_reaches(base, n)
            check(
                f"stream {n} parked its pull in a cycle, with the collector off",
                counts["started"] == n and counts["parked"] == n,
                str(counts),
            )
            check(
                f"stream {n}'s finally ran after its client left (the chunk "
                "loop's close, not a release)",
                counts["closed"] == n,
                str(counts),
            )
    return finish()


if __name__ == "__main__":
    run_main(main)
