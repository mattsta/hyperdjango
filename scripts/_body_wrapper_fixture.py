"""App fixture for the body-wrapper release test. Not a showcase app.

Every body the handlers stream OWNS something to release (:class:`Owned`, an
iterator class as the gateway's relay is, so its release runs whether or not
a step ever did), and ``CompressionMiddleware`` wraps each one for a client
that accepts gzip — the wrapper whose close must reach the body.

  - ``GET /s/{name}``     — :data:`FINITE_CHUNKS` chunks, then the end;
  - ``GET /tick/{name}``  — a chunk every :data:`TICK_SECONDS`, forever: the
    client reads one and leaves, and only the wrapper's close ends it;
  - ``GET /drop/{name}``  — compressed, then REPLACED by a plain response in
    the middleware outside compression: the compressor is closed without a
    step, by the chain;
  - ``GET /quiet/{name}`` — server-sent events from a source with nothing to
    say (:class:`Quiet`, a dashboard of a quiet organization): only the
    stream's heartbeat ever writes, and only its close ends it.

``GET /stats`` answers, per stream name, how many times it was released
(``released``: the first of its end or its close) and how many times its
``aclose()`` was called (``closes``); ``POST /reset`` clears them.
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Request, Response
from hyperdjango.standalone_middleware import CompressionMiddleware
from hyperdjango.types import JSONValue

app = HyperApp(title="body-wrapper-fixture")

FINITE_CHUNKS = 5
# One tick of an endless stream: short, so the server's next write after the
# client left comes at once; the stream never ends on its own.
TICK_SECONDS = 0.005


@dataclass(slots=True)
class Counts:
    lock: threading.Lock = field(default_factory=threading.Lock)
    released: dict[str, int] = field(default_factory=dict)
    closes: dict[str, int] = field(default_factory=dict)

    def bump(self, table: dict[str, int], name: str) -> None:
        with self.lock:
            table[name] = table.get(name, 0) + 1

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self.lock:
            return {"released": dict(self.released), "closes": dict(self.closes)}

    def reset(self) -> None:
        with self.lock:
            self.released.clear()
            self.closes.clear()


COUNTS = Counts()


@dataclass(slots=True, eq=False)
class Owned:
    """A streamed body that owns a resource: released once, at its end or at
    its close, whichever comes first; every ``aclose()`` call is counted.
    ``chunks`` 0 streams forever, one chunk per :data:`TICK_SECONDS`."""

    name: str
    chunks: int
    sent: int = 0
    released: bool = False

    def __aiter__(self) -> Owned:
        return self

    async def __anext__(self) -> bytes:
        if self.released:
            raise StopAsyncIteration
        if self.chunks and self.sent == self.chunks:
            self._release()
            raise StopAsyncIteration
        if not self.chunks and self.sent:
            await asyncio.sleep(TICK_SECONDS)
        self.sent += 1
        return f"{self.name} {self.sent}\n".encode()

    async def aclose(self) -> None:
        COUNTS.bump(COUNTS.closes, self.name)
        self._release()

    def _release(self) -> None:
        if self.released:
            return
        self.released = True
        COUNTS.bump(COUNTS.released, self.name)


@dataclass(slots=True, eq=False)
class Quiet:
    """An event source whose next event never comes. Released once, at its
    close; every ``aclose()`` call is counted."""

    name: str
    released: bool = False

    def __aiter__(self) -> Quiet:
        return self

    async def __anext__(self) -> JSONValue:
        await asyncio.Event().wait()  # never set: nothing ever happens
        raise StopAsyncIteration

    async def aclose(self) -> None:
        COUNTS.bump(COUNTS.closes, self.name)
        if not self.released:
            self.released = True
            COUNTS.bump(COUNTS.released, self.name)


@app.middleware
async def drop(request: Request, call_next) -> Response:
    """Outside compression: replaces ``/drop/`` answers with a plain one."""
    response = await call_next(request)
    if request.path.startswith("/drop/"):
        return Response.text("replaced")
    return response


app.use(CompressionMiddleware(min_size=0))


@app.get("/s/{name}")
async def finite(request: Request, name: str) -> Response:
    return Response.stream(Owned(name, FINITE_CHUNKS))


@app.get("/tick/{name}")
async def endless(request: Request, name: str) -> Response:
    return Response.stream(Owned(name, 0))


@app.get("/drop/{name}")
async def dropped(request: Request, name: str) -> Response:
    return Response.stream(Owned(name, FINITE_CHUNKS))


@app.get("/quiet/{name}")
async def quiet(request: Request, name: str) -> Response:
    return Response.sse(Quiet(name))


@app.get("/stats")
async def stats(request: Request) -> Response:
    snapshot: dict[str, JSONValue] = dict(COUNTS.snapshot())
    return Response.json(snapshot)


@app.post("/reset")
async def reset(request: Request) -> Response:
    COUNTS.reset()
    return Response.json({"reset": True})


app.mount_health()
