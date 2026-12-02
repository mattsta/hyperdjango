"""A streaming response a middleware drops is released by the chain, once.

# hyper-test: e2e

A handler returns a streaming response whose body owns something to release
(``scripts/_dropped_stream_fixture.py``: an iterator class, as the gateway's
relay is, counting its release and every ``aclose()`` call). A middleware
then (1) replaces it with a plain response, (2) replaces it with another
stream, (3) raises after the handler returned — or keeps it, or moves its
body into a new response with ``Response.take_stream()``.

Nothing but the middleware chain can release a response it dropped: no
consumer ever sees it. Each link knows the response it received and the one
its middleware returned; where they differ (or the middleware raised) the
dropped body is closed there. The same chain runs on every dispatch path,
and this file proves it on each:

  - **in process** (``TestClient`` → ``HyperApp.handle``, the ASGI path, the
    delivered response then sent by ``Response.send`` as ASGI sends it): the
    dropped stream is released before the response is delivered, its
    ``aclose`` called exactly once; the delivered stream is released by its
    consumer, once; a moved body is NOT released by the chain;
  - **the native server** (``AppRunner``): the same counts after each
    request, read back from ``/stats`` — the dropped stream released once,
    the delivered one by the chunk loop, a 500 for the raising middleware;
  - **the stack itself**: the instrumented stack and a handler that does not
    record its response (``MiddlewareStack.wrap`` wraps it) release a dropped
    stream too, and a dropped body whose release raises is logged — the
    delivered response still goes out;
  - **a middleware that calls ``call_next`` twice** (a retry — on the
    stack, through TestClient and on the native server): every response
    its link received and did not return is released once, returning the
    second or the first, nested retries, a retry that then raises, the
    instrumented stack; ``Request._chain_received`` is empty afterwards.

Peak RSS: about 200 MB (this process and one native fixture server).

Run: uv run hyper-test dropped_stream_release
"""

import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _dropped_stream_fixture import (  # noqa: E402
    COUNTS,
    Owned,
    app,
    handler_stream,
    replacement_stream,
)
from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango.native._coro import (  # noqa: E402
    get_thread_event_loop,
    run_coro_on_loop,
)
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.standalone_middleware import MiddlewareStack  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.reads import JSONObject, has, obj  # noqa: E402
from hyperdjango.testkit.reads import field as read_field  # noqa: E402

PORT = TEST_PORTS["dropped_stream_release"]
APP = "scripts._dropped_stream_fixture:app"


@dataclass(slots=True)
class Sent:
    """What an ASGI ``send`` received."""

    messages: list[dict[str, bytes | int | bool | str]] = field(default_factory=list)

    async def __call__(self, message: dict[str, bytes | int | bool | str]) -> None:
        self.messages.append(message)


def _counts() -> tuple[dict[str, int], dict[str, int]]:
    snapshot = COUNTS.snapshot()
    return snapshot["released"], snapshot["closes"]


def _deliver(response: Response) -> None:
    """Send ``response`` as the ASGI path does (``Response.send``)."""
    run_coro_on_loop(get_thread_event_loop(), response.send(Sent()))


# ── in process: TestClient → HyperApp.handle, delivered by Response.send ─────


def in_process() -> None:
    print("\n── in process (TestClient / ASGI) ──")
    client = TestClient(app)

    for mode in ("plain", "stream", "raise"):
        COUNTS.reset()
        answer = client.get(f"/s/{mode}")
        dropped = handler_stream(mode)
        released, closes = _counts()
        check(
            f"{mode}: the dropped stream is released before anything is delivered",
            released == {dropped: 1} and closes == {dropped: 1},
            f"{released} {closes}",
        )
        delivered = answer._response
        if delivered.is_streaming:
            _deliver(delivered)
        released, closes = _counts()
        if mode == "stream":
            kept = replacement_stream(mode)
            check(
                "stream: the replacement is delivered and released by its "
                "consumer, the dropped one released once",
                released == {dropped: 1, kept: 1} and closes == {dropped: 1, kept: 1},
                f"{released} {closes}",
            )
        else:
            check(
                f"{mode}: the dropped stream stays released exactly once",
                released == {dropped: 1} and closes == {dropped: 1},
                f"{released} {closes}",
            )
        if mode == "plain":
            check(
                "plain: the middleware's plain response is delivered",
                answer.status == 200 and answer.body == b"replaced",
                f"{answer.status} {answer.body[:80]!r}",
            )
        if mode == "raise":
            check(
                "raise: the request is a 500",
                answer.status == 500,
                str(answer.status),
            )

    COUNTS.reset()
    answer = client.get("/s/retry")
    name = handler_stream("retry")
    released, closes = _counts()
    check(
        "retry: the first answer is released by the chain before delivery, "
        "the second is not",
        released == {name: 1} and closes == {name: 1},
        f"{released} {closes}",
    )
    _deliver(answer._response)
    released, closes = _counts()
    check(
        "retry: the delivered second answer is released by its consumer "
        "(send closes it after its end)",
        released == {name: 2} and closes == {name: 2},
        f"{released} {closes}",
    )

    for mode in ("keep", "take"):
        COUNTS.reset()
        answer = client.get(f"/s/{mode}")
        released, closes = _counts()
        check(
            f"{mode}: the chain does not release a stream it delivers",
            released == {} and closes == {},
            f"{released} {closes}",
        )
        _deliver(answer._response)
        released, _closes = _counts()
        check(
            f"{mode}: its consumer releases it, once",
            released == {handler_stream(mode): 1},
            str(released),
        )


# ── the native server ─────────────────────────────────────────────────────────


def _count(table: JSONObject, name: str) -> int:
    """How many times ``name`` was counted in a ``/stats`` table (0: never)."""
    return read_field(table, name, int) if has(table, name) else 0


def _stats(base: str) -> tuple[JSONObject, JSONObject]:
    body = http_get(f"{base}/stats").expect(200)
    return obj(body, "released"), obj(body, "closes")


def native() -> None:
    print("\n── the native server ──")
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        base = runner.url()
        expected_status = {
            "plain": 200,
            "stream": 200,
            "raise": 500,
            "keep": 200,
            "take": 201,
        }
        for mode, status in expected_status.items():
            answer = http_get(f"{base}/s/{mode}")
            check(
                f"{mode}: answered {status}",
                answer.status == status,
                f"{answer.status} {answer.body[:120]}",
            )
            released, closes = _stats(base)
            name = handler_stream(mode)
            check(
                f"{mode}: the handler's stream was released exactly once",
                _count(released, name) == 1,
                f"{released} {closes}",
            )
            if mode in ("plain", "stream", "raise"):
                check(
                    f"{mode}: dropped — its aclose ran exactly once (the chain's)",
                    _count(closes, name) == 1,
                    str(closes),
                )
            else:
                check(
                    f"{mode}: delivered — the chunk loop took it to its end and "
                    "never closed it twice",
                    _count(closes, name) <= 1 and answer.body.count(f"{name} ") == 3,
                    f"{closes} {answer.body[:120]}",
                )
        answer = http_get(f"{base}/s/retry")
        released, closes = _stats(base)
        name = handler_stream("retry")
        check(
            "retry: the first answer released once by the chain, the second "
            "delivered to its end and released there",
            answer.status == 200
            and answer.body.count(f"{name} ") == 3
            and _count(released, name) == 2
            and _count(closes, name) == 1,
            f"{answer.status} {released} {closes}",
        )
        replacement = replacement_stream("stream")
        released, closes = _stats(base)
        check(
            "stream: the replacement was delivered by the chunk loop and released once",
            _count(released, replacement) == 1 and _count(closes, replacement) <= 1,
            f"{released} {closes}",
        )


# ── the stack itself ──────────────────────────────────────────────────────────


@dataclass(slots=True, eq=False)
class Refusing:
    """A body whose release raises."""

    closes: int = 0

    def __aiter__(self) -> Refusing:
        return self

    async def __anext__(self) -> bytes:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closes += 1
        raise OSError("the upstream is already gone")


async def _replace(request: Request, call_next) -> Response:
    await call_next(request)
    return Response.text("replaced")


def stack() -> None:
    print("\n── the stack itself ──")
    loop = get_thread_event_loop()

    for instrument in (False, True):
        COUNTS.reset()
        name = f"unrecorded:{instrument}"

        async def handler(request: Request, name: str = name) -> Response:
            return Response.stream(Owned(name))

        chain_stack = MiddlewareStack(instrument=instrument)
        chain_stack.add(_replace)
        delivered = run_coro_on_loop(loop, chain_stack.wrap(handler)(Request()))
        released, closes = _counts()
        check(
            f"instrument={instrument}: a handler that records nothing still has "
            "its dropped stream released, once",
            released == {name: 1}
            and closes == {name: 1}
            and isinstance(delivered, Response)
            and delivered.body == b"replaced",
            f"{released} {closes}",
        )

    refusing = Refusing()

    async def refusing_handler(request: Request) -> Response:
        return Response.stream(refusing)

    chain_stack = MiddlewareStack()
    chain_stack.add(_replace)
    delivered = run_coro_on_loop(loop, chain_stack.wrap(refusing_handler)(Request()))
    check(
        "a dropped body whose release raises: tried once, logged, and the "
        "replacement still delivered",
        refusing.closes == 1
        and isinstance(delivered, Response)
        and delivered.body == b"replaced",
        f"{refusing.closes} {delivered!r}",
    )


# ── a middleware that calls call_next twice ──────────────────────────────────


@dataclass(slots=True)
class Handler:
    """A handler streaming a fresh Owned body per call: ``{prefix}#{n}``."""

    prefix: str
    calls: int = 0

    async def __call__(self, request: Request) -> Response:
        self.calls += 1
        return Response.stream(Owned(f"{self.prefix}#{self.calls}"))


def _retry(keep: str) -> Callable[[Request, Callable], Awaitable[Response]]:
    async def retry(request: Request, call_next) -> Response:
        first = await call_next(request)
        second = await call_next(request)
        return first if keep == "first" else second

    return retry


async def _retry_then_raise(request: Request, call_next) -> Response:
    await call_next(request)
    await call_next(request)
    raise RuntimeError("the retry failed too")


def _released(prefix: str, n: int) -> list[int]:
    """How many times each of ``prefix#1..n`` was released."""
    released, _closes = _counts()
    return [released.get(f"{prefix}#{k}", 0) for k in range(1, n + 1)]


def retries() -> None:
    print("\n── a middleware that calls call_next twice ──")
    loop = get_thread_event_loop()
    for instrument in (False, True):
        for keep in ("second", "first"):
            COUNTS.reset()
            prefix = f"retry:{keep}:{instrument}"
            chain_stack = MiddlewareStack(instrument=instrument)
            chain_stack.add(_retry(keep))
            request = Request()
            delivered = run_coro_on_loop(
                loop, chain_stack.wrap(Handler(prefix))(request)
            )
            expected = [1, 0] if keep == "second" else [0, 1]
            check(
                f"instrument={instrument}, returns the {keep}: the other "
                "released once, the delivered one untouched",
                _released(prefix, 2) == expected
                and delivered.is_streaming
                and not request._chain_received,
                f"{_released(prefix, 2)} {request._chain_received}",
            )
            _deliver(delivered)
            check(
                f"instrument={instrument}, returns the {keep}: its consumer "
                "releases the delivered one, once",
                _released(prefix, 2) == [1, 1],
                str(_released(prefix, 2)),
            )

        COUNTS.reset()
        prefix = f"raise:{instrument}"
        chain_stack = MiddlewareStack(instrument=instrument)
        chain_stack.add(_retry_then_raise)
        request = Request()
        raised = False
        try:
            run_coro_on_loop(loop, chain_stack.wrap(Handler(prefix))(request))
        except RuntimeError:
            raised = True
        check(
            f"instrument={instrument}, retries then raises: both released once",
            raised and _released(prefix, 2) == [1, 1] and not request._chain_received,
            f"{_released(prefix, 2)} {request._chain_received}",
        )

    # Nested: the outer retries and keeps its FIRST answer, the inner retries
    # and keeps its SECOND. Handler calls 1..4; the inner drops 1 and 3, the
    # outer receives 2 and 4 and drops 4 — its first answer (2) is delivered.
    COUNTS.reset()
    prefix = "nested"
    chain_stack = MiddlewareStack()
    chain_stack.add(_retry("first"))
    chain_stack.add(_retry("second"))
    request = Request()
    delivered = run_coro_on_loop(loop, chain_stack.wrap(Handler(prefix))(request))
    check(
        "nested retries: 1, 3 and 4 released once each, 2 delivered untouched",
        _released(prefix, 4) == [1, 0, 1, 1] and not request._chain_received,
        f"{_released(prefix, 4)} {request._chain_received}",
    )
    _deliver(delivered)
    check(
        "nested retries: the delivered one released by its consumer",
        _released(prefix, 4) == [1, 1, 1, 1],
        str(_released(prefix, 4)),
    )

    # One Request dispatched twice (a caller reusing it): the first dispatch's
    # delivered response is not an earlier pass of the second — nothing is
    # held for it and the chain releases nothing it delivered.
    COUNTS.reset()
    request = Request(method="GET", path="/s/keep")
    first = run_coro_on_loop(loop, app.handle(request))
    second = run_coro_on_loop(loop, app.handle(request))
    released, _closes = _counts()
    check(
        "a request dispatched twice: nothing held, nothing released by the chain",
        released == {}
        and not request._chain_received
        and first.is_streaming
        and second.is_streaming,
        f"{released} {request._chain_received}",
    )
    _deliver(first)
    _deliver(second)


def main() -> bool:
    in_process()
    stack()
    retries()
    native()
    return finish()


if __name__ == "__main__":
    run_main(main)
