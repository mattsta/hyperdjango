"""App fixture for the dropped-stream test. Not a showcase app.

``GET /s/{mode}`` returns a streaming response whose body OWNS something to
release (:class:`Owned` — an iterator class, as the gateway's relay is, so its
release runs whether or not a step ever did). One middleware, keyed by the
mode, does to that response what a middleware may:

  - ``keep``    — returns it (delivered: the consumer closes it);
  - ``plain``   — replaces it with a plain response (dropped);
  - ``stream``  — replaces it with ANOTHER stream (dropped; the new one is
    delivered);
  - ``take``    — moves its body into a new response with
    ``Response.take_stream()`` (not dropped: the body is still delivered);
  - ``raise``   — raises after receiving it (dropped; the request is a 500);
  - ``retry``   — calls ``call_next`` again and returns the second answer
    (the first dropped; both streams carry the handler's name, so it is
    released twice: once by the chain, once at the delivered one's end).

``GET /stats`` answers, per stream name, how many times it was released
(``released``: the first of its end or its close) and how many times its
``aclose()`` was called (``closes``) — a double close would show as 2.
"""

import threading
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Request, Response
from hyperdjango.types import JSONValue

app = HyperApp(title="dropped-stream-fixture")

CHUNKS = 3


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
    its close, whichever comes first; every ``aclose()`` call is counted."""

    name: str
    sent: int = 0
    released: bool = False

    def __aiter__(self) -> Owned:
        return self

    async def __anext__(self) -> bytes:
        if self.released:
            raise StopAsyncIteration
        if self.sent == CHUNKS:
            self._release()
            raise StopAsyncIteration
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


def handler_stream(mode: str) -> str:
    return f"handler:{mode}"


def replacement_stream(mode: str) -> str:
    return f"replacement:{mode}"


@app.middleware
async def act_on_the_stream(request: Request, call_next) -> Response:
    response = await call_next(request)
    if not request.path.startswith("/s/"):
        return response
    mode = request.path[len("/s/") :]
    if mode == "plain":
        return Response.text("replaced")
    if mode == "stream":
        return Response.stream(Owned(replacement_stream(mode)))
    if mode == "take":
        return Response.stream(response.take_stream(), status=201)
    if mode == "raise":
        raise RuntimeError("a middleware raised after the handler returned")
    if mode == "retry":
        # Called call_next again: the first answer is dropped for the second.
        return await call_next(request)
    return response


@app.get("/s/{mode}")
async def stream(request: Request, mode: str) -> Response:
    return Response.stream(Owned(handler_stream(mode)))


@app.get("/stats")
async def stats(request: Request) -> Response:
    snapshot: dict[str, JSONValue] = dict(COUNTS.snapshot())
    return Response.json(snapshot)


app.mount_health()
