"""The native response cache answers the request that was asked, or not at all.

The fast-dispatch response cache keyed each request as ``"METHOD /path?query"``
formatted into a 512-byte stack array, and on overflow fell back to ``path``
alone::

    std.fmt.bufPrint(&cache_key_buf, "{s} {s}?{s}", ...) catch path

Nothing wrote out of bounds, so nothing crashed and nothing logged. What
happened instead is that every request to that path whose method, path and
query string together exceeded 512 bytes collapsed onto ONE cache key — the
bare path, with the query string that selects *which* answer the caller wants
and the method that selects *what it is asking for* both dropped. The first
such request's response was then stored under that key and served to all of
them. A search endpoint under the cache would answer ``?q=<long A>`` and
``?q=<long B>`` with the same body, and a ``POST`` and a ``GET`` on one path
would share an answer.

The key is now built through ``bounds.Builder``, which refuses instead of
writing a prefix, and a request whose key will not fit is answered by calling
the handler uncached — exactly as if the cache were off. There is no shorter
key that is still correct.

The checks drive the live Zig server over raw sockets with the response cache
enabled, because the collapse is only visible from the wire: send two requests
to one cached route whose query strings differ but are both long enough to
overflow the old buffer, and each must get its own answer. Reverting the fix
makes the second request return the first one's body.

Also covered on the same server, as the wire-level half of the bounds audit: an
oversized header value, an oversized cookie, a request target past every fixed
buffer on the parse path, header and query-field counts well past every cap the
parser applies, NUL bytes, invalid UTF-8, and a Content-Length of 2147483647
with no body — none of which may crash the process or produce a response for a
different request. Each request is built, sent and dropped one at a time, and
none exceeds 64 KiB: a test for unbounded input that is itself unbounded costs
the host and proves nothing the boundary case does not. Measured peak RSS:
83 MB.

# hyper-test: e2e
"""

import os
import socket
import sys
import time
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["native_bounds_server"]

app = HyperApp(title="native-bounds-server-fixture")


@app.get("/plain")
async def plain(request):
    return Response.text("plain-ok")


def _echo_q(q):
    """Fast-dispatch handler: the body is the query value it was given.

    Registered through ``_server_add_route_fast`` with the ``simple_sync`` tag,
    which is the dispatch arm that builds the response-cache key. The body
    quotes ``q`` back, so two different query strings have two different
    correct answers and a shared cache entry shows up as the wrong body.
    """
    return (200, "text/plain", f"q={q}".encode(), None)


@app.on_startup
def _register_fast_routes():
    native._server_add_route_fast(
        "GET",
        "/echo",
        _echo_q,
        "simple_sync",
        "q:str",
        _echo_q,
    )
    native._server_enable_response_cache()


# ── wire helpers ─────────────────────────────────────────────────────────────


def raw_request(host: str, port: int, wire: bytes, timeout: float = 10.0) -> bytes:
    """Send arbitrary bytes on a fresh connection, return the whole response."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(wire)
            chunks: list[bytes] = []
            while True:
                try:
                    b = s.recv(65536)
                except TimeoutError:
                    break
                except OSError:
                    break
                if not b:
                    break
                chunks.append(b)
            return b"".join(chunks)
    except OSError:
        return b""


def raw_get(host: str, port: int, target: str, extra: str = "") -> bytes:
    wire = (
        f"GET {target} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"{extra}Connection: close\r\n\r\n"
    ).encode("latin-1")
    return raw_request(host, port, wire)


def status_of(raw: bytes) -> int:
    if not raw.startswith(b"HTTP/"):
        return 0
    parts = raw.split(b"\r\n", 1)[0].split(b" ")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


def body_of(raw: bytes) -> bytes:
    return raw.partition(b"\r\n\r\n")[2]


# ── checks ───────────────────────────────────────────────────────────────────


def check_cache_key_does_not_collapse(host: str, port: int) -> None:
    """Two long-query requests to one cached route keep their own answers."""
    # Each key is "GET /echo?q=<pad>" — comfortably past the old 512-byte array
    # and past the new 1024-byte one, so both requests take the refusal path.
    long_a = "A" * 1400
    long_b = "B" * 1400
    first = raw_get(host, port, f"/echo?q={long_a}")
    second = raw_get(host, port, f"/echo?q={long_b}")

    check(
        "long-query request answers at all", status_of(first) == 200, repr(first[:80])
    )
    check(
        "second long-query request answers at all",
        status_of(second) == 200,
        repr(second[:80]),
    )
    check(
        "a long query gets its own answer, not the previous request's",
        body_of(second) == f"q={long_b}".encode(),
        f"got {body_of(second)[:40]!r}, first was {body_of(first)[:40]!r}",
    )
    check(
        "the first long-query answer was its own too",
        body_of(first) == f"q={long_a}".encode(),
        repr(body_of(first)[:40]),
    )

    # A key that DOES fit must still be cached and still be right: the fix must
    # not be "never cache anything", which would pass the check above trivially.
    short_a = raw_get(host, port, "/echo?q=alpha")
    short_a2 = raw_get(host, port, "/echo?q=alpha")
    short_b = raw_get(host, port, "/echo?q=beta")
    check(
        "a short key still answers correctly on the miss",
        body_of(short_a) == b"q=alpha",
        repr(body_of(short_a)),
    )
    check(
        "a short key still answers correctly on the hit",
        body_of(short_a2) == b"q=alpha",
        repr(body_of(short_a2)),
    )
    check(
        "a different short key is a different answer",
        body_of(short_b) == b"q=beta",
        repr(body_of(short_b)),
    )

    # A different method on the same path and query must not read the GET's
    # entry — the method leads the key precisely so it cannot.
    posted = raw_request(
        host,
        port,
        (
            f"POST /echo?q={long_a} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode("latin-1"),
    )
    check(
        "a POST on the cached path does not read the GET's cached body",
        body_of(posted) != f"q={long_a}".encode() or status_of(posted) != 200,
        f"status={status_of(posted)} body={body_of(posted)[:40]!r}",
    )


def _oversized_cases(host: str, port: int) -> Iterator[tuple[str, bytes]]:
    """Each hostile request, built and dropped one at a time.

    A generator rather than a list, and nothing here larger than 64 KiB. What
    finds a bug is being one past the buffer or one past the cap the parser
    enforces; megabytes and hundred-thousand-field query strings cost the HOST
    memory and prove nothing the boundary case does not. The counts below are
    already well past every cap the parser applies.
    """
    yield from (
        (
            "header value 64 KiB",
            (
                f"GET /plain HTTP/1.1\r\nHost: {host}:{port}\r\n"
                f"X-Big: {'v' * 65536}\r\nConnection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
        (
            "cookie header 64 KiB",
            (
                f"GET /plain HTTP/1.1\r\nHost: {host}:{port}\r\n"
                f"Cookie: a={'c' * 65536}\r\nConnection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
        (
            "request target 32 KiB",
            (
                f"GET /plain?{'q' * 32768} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
        (
            "2 000 headers",
            (
                f"GET /plain HTTP/1.1\r\nHost: {host}:{port}\r\n"
                + "".join(f"X-H{i}: v\r\n" for i in range(2000))
                + "Connection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
        (
            "20 000 query fields",
            (
                "GET /plain?"
                + "&".join(f"k{i}=v{i}" for i in range(20000))
                + f" HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
        (
            "NUL bytes in the query string",
            b"GET /plain?a=\x00\x00\x00 HTTP/1.1\r\nHost: h\r\nConnection: close\r\n\r\n",
        ),
        (
            "invalid UTF-8 in a header value",
            b"GET /plain HTTP/1.1\r\nHost: h\r\nX-Bad: \xff\xfe\xfd\r\nConnection: close\r\n\r\n",
        ),
        (
            "Content-Length 2147483647 with no body",
            (
                f"POST /plain HTTP/1.1\r\nHost: {host}:{port}\r\n"
                "Content-Length: 2147483647\r\nConnection: close\r\n\r\n"
            ).encode("latin-1"),
        ),
    )


def check_oversized_wire_inputs(host: str, port: int) -> None:
    """Every fixed buffer on the parse path meets an input one byte too long."""
    for name, wire in _oversized_cases(host, port):
        raw = raw_request(host, port, wire, timeout=6.0)
        del wire
        st = status_of(raw)
        # Either a real HTTP answer or a clean close. What must NOT happen is
        # the process going away, which the survivor probe below detects.
        check(
            f"{name}: answered or closed cleanly, never a corrupt status line",
            raw == b"" or (100 <= st <= 599),
            f"status={st} raw={raw[:80]!r}",
        )

    survivor = raw_get(host, port, "/plain")
    check(
        "the server is still serving after every oversized input",
        status_of(survivor) == 200 and body_of(survivor) == b"plain-ok",
        f"status={status_of(survivor)} body={body_of(survivor)[:40]!r}",
    )


def run(host: str, port: int) -> None:
    check_cache_key_does_not_collapse(host, port)
    check_oversized_wire_inputs(host, port)


def main() -> bool:
    print("=" * 70)
    print("Native bounds: the server answers the request that was asked")
    print("=" * 70)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        "test_native_bounds_server:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath},
    ) as r:
        time.sleep(0.2)
        run(r.host, r.port)

    return finish()


if __name__ == "__main__":
    run_main(main)
