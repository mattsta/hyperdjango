"""Every body wrapper releases the body it wraps when it is closed — once.

# hyper-test: e2e

A wrapper around a streamed body (the compressor, the SSE framer, the
tenant binding, an NDJSON mapping) is what every consumer closes: the native
chunk loop's ``close()`` when the client leaves, ``Response.send``'s
``finally``, the middleware chain dropping a response. Written as an async
generator, closing it released nothing it wrapped — closed before its first
step a generator runs none of its code, and ``async for`` never closes its
source. Each is now a class whose ``aclose()`` closes the wrapped body
whether or not a step ran. The wrapped body here (:class:`Owned` in
``scripts/_body_wrapper_fixture.py``) counts its release and every
``aclose()`` call on it, so "exactly once" is a count.

  - **each wrapper, in process**: ``_GzipStream`` (over an async body, a sync
    iterator with a close() and a list), ``MappedStream``, ``Response.sse``'s framer and
    the tenant-bound stream — closed never started, closed after one step,
    closed twice, and run to the end then closed: the body released exactly
    once every time, and the gzip output decompresses to the body's bytes;
  - **the idempotency decorator** refusing a streamed answer releases it;
  - **TestClient** (the ASGI path, delivered by ``Response.send``): a
    compressed stream a middleware drops is released by the chain before
    delivery; one whose client leaves after the first body message is
    released by ``send``'s close through the compressor;
  - **the native server**: the same drop, a compressed stream read
    to its end (gzip bytes that decompress to the body, released once), and
    an endless compressed stream the client leaves after its first chunk —
    the chunk loop's close reaches the body through the compressor;
  - **an idle event stream** (``Response.sse`` over a source that never
    speaks): in process, it writes its heartbeat comment each
    ``SSE_HEARTBEAT_SECONDS`` and an event that comes later is still
    delivered, none lost to a heartbeat; on the native server, a client that
    leaves it is found by the next heartbeat and the stream closed once — the
    worker thread is free. Before the heartbeat such a stream held its thread
    until its next event: never, for a quiet organization's dashboard (found
    by the HyperPager soak, PagerPlan H6).

Peak RSS: about 300 MB (this process and one native fixture server; measured 297 MB).

Run: uv run hyper-test body_wrapper_release
"""

import asyncio
import gzip
import socket
import sys
import time
import zlib
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _body_wrapper_fixture import COUNTS, FINITE_CHUNKS, Owned, Quiet, app  # noqa: E402
from e2e_helper import TEST_PORTS, AppRunner, http_get, http_post  # noqa: E402

from hyperdjango.idempotency import require_idempotency_key  # noqa: E402
from hyperdjango.native._coro import (  # noqa: E402
    get_thread_event_loop,
    run_coro_on_loop,
)
from hyperdjango.orgs.export import ExportChunk  # noqa: E402
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import (  # noqa: E402
    SSE_HEARTBEAT_FRAME,
    MappedStream,
    Response,
)
from hyperdjango.standalone_middleware import (  # noqa: E402
    CompressionMiddleware,
    MiddlewareStack,
)
from hyperdjango.tenantref import tenant_context  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, override_setting, run_main  # noqa: E402
from hyperdjango.testkit.reads import JSONObject, has, obj  # noqa: E402
from hyperdjango.testkit.reads import field as read_field  # noqa: E402

PORT = TEST_PORTS["body_wrapper_release"]
APP = "scripts._body_wrapper_fixture:app"
GZIP = {"accept-encoding": "gzip"}

# timing-window: the longest the native poll waits for the server's next
# write to find the client gone and the chunk loop's close to run; the poll
# ends the moment the release is counted, and the bound exists only so a
# release that never comes fails naming the counts instead of hanging.
WAIT_SECONDS = 20.0
#: An idle event stream's heartbeat, in process and on the native fixture.
HEARTBEAT_SECONDS = 0.1


def _counts(name: str) -> tuple[int, int]:
    snapshot = COUNTS.snapshot()
    return snapshot["released"].get(name, 0), snapshot["closes"].get(name, 0)


def _run[T](coro: Coroutine[None, None, T]) -> T:
    return run_coro_on_loop(get_thread_event_loop(), coro)


def _body_bytes(name: str, chunks: int) -> bytes:
    return b"".join(f"{name} {n}\n".encode() for n in range(1, chunks + 1))


# ── each wrapper, in process ─────────────────────────────────────────────────


@dataclass(slots=True, eq=False)
class SyncBody:
    """A sync iterator body with a ``close()``, as a generator has: counts
    its steps and its closes (a class, so a close before any step counts)."""

    name: str
    closed: int = 0
    stepped: int = 0

    def __iter__(self) -> SyncBody:
        return self

    def __next__(self) -> bytes:
        if self.closed or self.stepped == FINITE_CHUNKS:
            raise StopIteration
        self.stepped += 1
        return f"{self.name} {self.stepped}\n".encode()

    def close(self) -> None:
        self.closed += 1


def _gzip(
    body: AsyncIterator[bytes] | Iterable[bytes | str],
) -> AsyncIterator[bytes]:
    """``body`` as CompressionMiddleware delivers it."""
    response = Response.stream(body)

    async def handler(request: Request) -> Response:
        return response

    stack = MiddlewareStack()
    stack.add(CompressionMiddleware(min_size=0))
    delivered = _run(stack.wrap(handler)(Request(headers=dict(GZIP))))
    check(
        "compression wraps the stream",
        delivered.headers.get("content-encoding") == "gzip",
        str(delivered.headers),
    )
    return delivered._stream_iter


def _sse(body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    return Response.sse(body)._stream_iter


def _mapped(body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    return MappedStream(body, bytes.upper)


def _tenant_bound(body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    with tenant_context(7):
        return Response.stream(body)._stream_iter


WRAPPERS: dict[str, Callable[[AsyncIterator[bytes]], AsyncIterator[bytes]]] = {
    "gzip": _gzip,
    "sse": _sse,
    "mapped": _mapped,
    "tenant": _tenant_bound,
}


async def _drain(stream: AsyncIterator[bytes]) -> list[bytes]:
    return [chunk async for chunk in stream]


def each_wrapper() -> None:
    print("\n── each wrapper, in process ──")
    for kind, wrap in WRAPPERS.items():
        name = f"{kind}:never"
        stream = wrap(Owned(name, FINITE_CHUNKS))
        check(
            f"{kind}: a wrapper class, not a generator",
            type(stream).__name__ != "async_generator",
            type(stream).__name__,
        )
        _run(stream.aclose())
        check(
            f"{kind}: closed never started — the body released once",
            _counts(name) == (1, 1),
            str(_counts(name)),
        )
        _run(stream.aclose())
        check(
            f"{kind}: closed again — nothing more",
            _counts(name) == (1, 1),
            str(_counts(name)),
        )

        name = f"{kind}:mid"
        stream = wrap(Owned(name, FINITE_CHUNKS))
        first = _run(stream.__anext__())
        _run(stream.aclose())
        check(
            f"{kind}: closed after one step — the body released once",
            bool(first) and _counts(name) == (1, 1),
            f"{first!r} {_counts(name)}",
        )
        check(
            f"{kind}: a closed wrapper steps no further",
            _run(_drain(stream)) == [],
        )

        name = f"{kind}:end"
        stream = wrap(Owned(name, FINITE_CHUNKS))
        out = _run(_drain(stream))
        _run(stream.aclose())
        released, _closes = _counts(name)
        check(
            f"{kind}: run to its end, then closed — released once",
            released == 1 and len(out) >= 1,
            f"{_counts(name)} {len(out)}",
        )
        if kind == "gzip":
            check(
                "gzip: the output decompresses to the body's bytes",
                gzip.decompress(b"".join(out)) == _body_bytes(name, FINITE_CHUNKS),
            )

    # The compressor over a sync body: a generator is closed, a list is read.
    sync_never = SyncBody("sync:never")
    stream = _gzip(sync_never)
    _run(stream.aclose())
    check(
        "gzip over a sync iterator, closed never started: its close() ran once",
        sync_never.closed == 1 and sync_never.stepped == 0,
        f"{sync_never}",
    )
    sync_mid = SyncBody("sync:mid")
    stream = _gzip(sync_mid)
    _run(stream.__anext__())
    _run(stream.aclose())
    check(
        "gzip over a sync iterator, closed after one step: its close() ran once",
        sync_mid.closed == 1 and sync_mid.stepped == 1,
        f"{sync_mid}",
    )
    listed = [b"alpha\n", "beta\n", b"gamma\n"]
    out = _run(_drain(_gzip(listed)))
    check(
        "gzip over a list: every item, str encoded, then the trailer",
        gzip.decompress(b"".join(out)) == b"alpha\nbeta\ngamma\n",
        repr(out)[:120],
    )

    # The organization export's NDJSON mapping.
    name = "export:never"
    rows = MappedStream(_Chunks(name), _export_line_for_test)
    _run(rows.aclose())
    check(
        "the export's NDJSON stream, closed never started: the export closed",
        _counts(name) == (1, 1),
        str(_counts(name)),
    )


@dataclass(slots=True, eq=False)
class _Chunks:
    """An export source that counts its release in the fixture's table."""

    name: str
    released: bool = False

    def __aiter__(self) -> _Chunks:
        return self

    async def __anext__(self) -> ExportChunk:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        COUNTS.bump(COUNTS.closes, self.name)
        if not self.released:
            self.released = True
            COUNTS.bump(COUNTS.released, self.name)


def _export_line_for_test(chunk: ExportChunk) -> bytes:
    return chunk.model.encode()


# ── the idempotency decorator ────────────────────────────────────────────────


def idempotency_refusal() -> None:
    print("\n── the idempotency decorator ──")
    name = "idempotency"

    @require_idempotency_key
    async def handler(request: Request) -> Response:
        return Response.stream(Owned(name, FINITE_CHUNKS))

    answer = _run(handler(Request(method="GET", path="/pay")))
    check(
        "a streamed answer it cannot store is refused (500) and released once",
        answer.status == 500 and _counts(name) == (1, 1),
        f"{answer.status} {_counts(name)}",
    )


# ── TestClient: the ASGI path ────────────────────────────────────────────────


@dataclass(slots=True)
class LeavingSend:
    """An ASGI ``send`` whose client leaves after the first body message."""

    messages: list[dict[str, bytes | int | bool | str]] = field(default_factory=list)

    async def __call__(self, message: dict[str, bytes | int | bool | str]) -> None:
        self.messages.append(message)
        if message["type"] == "http.response.body":
            raise ConnectionResetError("the client went away")


def test_client() -> None:
    print("\n── TestClient (ASGI path) ──")
    client = TestClient(app)

    answer = client.get("/drop/tc-drop", headers=dict(GZIP))
    check(
        "a compressed stream a middleware drops: released once, before delivery",
        answer.status == 200
        and answer.body == b"replaced"
        and _counts("tc-drop") == (1, 1),
        f"{answer.status} {_counts('tc-drop')}",
    )

    answer = client.get("/tick/tc-left", headers=dict(GZIP))
    delivered = answer._response
    check(
        "the endless stream is delivered gzip-compressed",
        delivered.is_streaming and delivered.headers.get("content-encoding") == "gzip",
        str(delivered.headers),
    )
    leaving = LeavingSend()
    left = False
    try:
        _run(delivered.send(leaving))
    except ConnectionResetError:
        left = True
    check(
        "the client leaves after the first body message: send's close reaches "
        "the body through the compressor, once",
        left and _counts("tc-left") == (1, 1),
        f"{left} {_counts('tc-left')} {len(leaving.messages)}",
    )


# ── the native server ────────────────────────────────────────────────────────


def _count(table: JSONObject, name: str) -> int:
    return read_field(table, name, int) if has(table, name) else 0


def _stats(base: str) -> tuple[JSONObject, JSONObject]:
    body = http_get(f"{base}/stats").expect(200)
    return obj(body, "released"), obj(body, "closes")


def _gzip_body(host: str, port: int, path: str) -> tuple[int, bytes]:
    """GET ``path`` accepting gzip on a raw socket; the status and the
    de-chunked body (read to the end: the fixture's finite streams end)."""
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        "Accept-Encoding: gzip\r\nConnection: close\r\n\r\n"
    ).encode()
    raw = b""
    with socket.create_connection((host, port), timeout=WAIT_SECONDS) as sock:
        sock.sendall(request)
        while True:
            data = sock.recv(65536)
            if not data:
                break
            raw += data
    head, _, rest = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    body = b""
    while rest:
        size_line, _, rest = rest.partition(b"\r\n")
        size = int(size_line, 16)
        if size == 0:
            break
        body += rest[:size]
        rest = rest[size + 2 :]
    return status, body


def _read_first_gzip_chunk_then_leave(host: str, port: int, path: str) -> bool:
    """GET an endless compressed stream, read until gzip bytes arrived, close."""
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAccept-Encoding: gzip\r\n\r\n"
    ).encode()
    raw = b""
    with socket.create_connection((host, port), timeout=WAIT_SECONDS) as sock:
        sock.sendall(request)
        while b"\x1f\x8b" not in raw.partition(b"\r\n\r\n")[2]:
            data = sock.recv(4096)
            if not data:
                break
            raw += data
    return b"content-encoding: gzip" in raw.lower()


@dataclass(slots=True, eq=False)
class Later:
    """One event, :data:`LATER_SECONDS` after the stream starts, then the end:
    longer than the heartbeat, so heartbeats come first."""

    sent: bool = False

    def __aiter__(self) -> Later:
        return self

    async def __anext__(self) -> JSONObject:
        if self.sent:
            raise StopAsyncIteration
        await asyncio.sleep(LATER_SECONDS)
        self.sent = True
        return {"event": "moved", "data": "later"}


LATER_SECONDS = 0.35


def sse_heartbeat() -> None:
    print("\n── an idle event stream, in process ──")
    with override_setting("SSE_HEARTBEAT_SECONDS", HEARTBEAT_SECONDS):
        quiet = Quiet("p-quiet")
        stream = Response.sse(quiet)._stream_iter
        later = Response.sse(Later())._stream_iter

    async def first_then_close() -> str:
        frame = await stream.__anext__()
        await stream.aclose()
        return frame

    frame = _run(first_then_close())
    released, closes = _counts("p-quiet")
    check(
        "an idle event stream writes its heartbeat comment, and its close "
        "releases the source once",
        frame == SSE_HEARTBEAT_FRAME and (released, closes) == (1, 1),
        f"{frame!r} {released} {closes}",
    )

    async def drain() -> list[str]:
        frames: list[str] = []
        async for item in later:
            frames.append(item)
        return frames

    frames = _run(drain())
    check(
        "an event that comes after heartbeats is still delivered: no event is "
        "lost to a heartbeat",
        len(frames) >= 2
        and all(f == SSE_HEARTBEAT_FRAME for f in frames[:-1])
        and frames[-1] == "event: moved\ndata: later\n\n",
        repr(frames),
    )


def _read_heartbeat_then_leave(host: str, port: int, path: str) -> bool:
    """GET an idle event stream, read until its first heartbeat, close."""
    request = f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()
    raw = b""
    with socket.create_connection((host, port), timeout=WAIT_SECONDS) as sock:
        sock.sendall(request)
        while SSE_HEARTBEAT_FRAME.encode() not in raw:
            data = sock.recv(4096)
            if not data:
                break
            raw += data
    return SSE_HEARTBEAT_FRAME.encode() in raw


def native() -> None:
    print("\n── the native server ──")
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPER_SSE_HEARTBEAT_SECONDS": str(HEARTBEAT_SECONDS)},
    ) as runner:
        base = runner.url()
        host, port_text = base.removeprefix("http://").split(":")
        port = int(port_text)
        http_post(f"{base}/reset", {}).expect(200)

        status, body = _gzip_body(host, port, "/s/n-full")
        released, closes = _stats(base)
        check(
            "a compressed stream read to its end: gzip that decompresses to the "
            "body, the body released once",
            status == 200
            and zlib.decompress(body, 16 + zlib.MAX_WBITS)
            == _body_bytes("n-full", FINITE_CHUNKS)
            and _count(released, "n-full") == 1
            and _count(closes, "n-full") <= 1,
            f"{status} {released} {closes} {body[:40]!r}",
        )

        answer = http_get(f"{base}/drop/n-drop", headers=dict(GZIP))
        released, closes = _stats(base)
        check(
            "a compressed stream a middleware drops: released once, by the chain",
            answer.status == 200
            and answer.body == "replaced"
            and _count(released, "n-drop") == 1
            and _count(closes, "n-drop") == 1,
            f"{answer.status} {released} {closes}",
        )

        gzipped = _read_first_gzip_chunk_then_leave(host, port, "/tick/n-left")
        deadline = time.monotonic() + WAIT_SECONDS
        released, closes = _stats(base)
        while _count(released, "n-left") == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
            released, closes = _stats(base)
        check(
            "an endless compressed stream the client leaves: the chunk loop's "
            "close reaches the body through the compressor, once",
            gzipped
            and _count(released, "n-left") == 1
            and _count(closes, "n-left") == 1,
            f"{gzipped} {released} {closes}",
        )

        beat = _read_heartbeat_then_leave(host, port, "/quiet/n-quiet")
        deadline = time.monotonic() + WAIT_SECONDS
        released, closes = _stats(base)
        while _count(released, "n-quiet") == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
            released, closes = _stats(base)
        check(
            "an idle event stream the client leaves: the next heartbeat finds "
            "the client gone, and the stream is closed once (its worker free)",
            beat
            and _count(released, "n-quiet") == 1
            and _count(closes, "n-quiet") == 1,
            f"{beat} {released} {closes}",
        )


def main() -> bool:
    each_wrapper()
    idempotency_refusal()
    test_client()
    sse_heartbeat()
    native()
    return finish()


if __name__ == "__main__":
    run_main(main)
