"""The gateway's pure parts, without a server or a database
(services.marketplace.gateway, hyperdjango.webhooks.read_response_head,
hyperdjango.app._NativeStreamPull, hyperdjango.response.Response.sse).

# hyper-test: unit

Proves:
  - a chat body is read into what accept is told (the catalog model, tier
    from ``service_tier``, input declared from the body's size, output from
    ``max_completion_tokens`` over ``max_tokens``, the parameters it uses,
    ``json_schema`` when the response format names one) and forwarded
    without the gateway's own keys; a malformed body is a 400 naming the
    field;
  - an upstream ``usage`` maps to the metric catalog with every part stated
    beside its sum, and back to OpenAI's shape; a count that is no count,
    or parts larger than their sum, fail the attempt by name;
  - the SSE reader answers events split across any byte boundary, joins
    multi-line data, ignores comments and other fields, and refuses an
    event past its bound;
  - a chunk's delta is read as content, reasoning or neither; an upstream
    error event fails the attempt;
  - the marks become a timing block the one validator takes, for a
    streamed success, a non-streamed success, a pre-first-byte failure and
    a cancel — the inter-token gaps an encoded histogram;
  - the platform's response-head reader skips interim responses, reads a
    Content-Length and a chunked framing (chunked wins over a length);
  - a native streaming pull closed before its stream ended (what the chunk
    loop does when the client went away) closes the stream — its ``finally``
    runs, with an await in it — once; an SSE response closed early closes the
    caller's iterator; an exhausted stream's close does nothing.

Peak RSS: about 200 MB (the service's modules imported; every input under
2 MB).
"""

import asyncio
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from hyperdjango import HTTPException  # noqa: E402
from hyperdjango.app import _make_native_stream_pull  # noqa: E402
from hyperdjango.native._coro import get_thread_event_loop  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.tenantref import tenant_context  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.webhooks import read_response_head  # noqa: E402
from services.marketplace.analytics import attempt_report  # noqa: E402
from services.marketplace.gateway import (  # noqa: E402
    MAX_SSE_EVENT,
    Marks,
    SseReader,
    UpstreamFailed,
    chunk_identity,
    openai_usage,
    parse_chat,
    read_delta,
    upstream_usage,
)
from services.marketplace.models import AttemptOutcome, ErrorClass  # noqa: E402


def _refused(what: str, fn, needle: str) -> None:
    try:
        fn()
    except (HTTPException, UpstreamFailed) as exc:
        check(what, needle in str(exc), str(exc))
        return
    check(what, False, "not refused")


def test_parse_chat() -> None:
    body = {
        "model": "meta-llama/llama-3.1-70b",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 50,
        "max_completion_tokens": 80,
        "temperature": 0.2,
        "tools": [{"type": "function"}],
        "response_format": {"type": "json_schema"},
        "service_tier": "flex",
        "provider": {"only": ["acme"]},
    }
    call = parse_chat(body, 401)
    check(
        "the call is read as accept is told",
        call.model == "meta-llama/llama-3.1-70b"
        and call.tier == "flex"
        and call.stream
        and call.include_usage
        and call.tokens_in == 101
        and call.max_tokens_out == 80
        and call.provider == {"only": ["acme"]}
        and call.used_parameters
        == ("response_format", "temperature", "tools", "json_schema"),
        repr(call),
    )
    check(
        "the upstream is sent the body without the gateway's keys",
        "provider" not in call.forward
        and "model" not in call.forward
        and call.forward["max_tokens"] == 50,
        repr(call.forward),
    )
    plain = parse_chat({"model": "m", "messages": [{}], "service_tier": "auto"}, 3)
    check(
        "defaults: standard tier, no stream, no output declared",
        plain.tier == "standard"
        and not plain.stream
        and plain.max_tokens_out == 0
        and plain.tokens_in == 1,
        repr(plain),
    )
    _refused("a body that is no object", lambda: parse_chat([], 2), "JSON object")
    _refused("no model", lambda: parse_chat({"messages": [{}]}, 10), "model")
    _refused(
        "no messages",
        lambda: parse_chat({"model": "m", "messages": []}, 10),
        "messages",
    )
    _refused(
        "a message that is no object",
        lambda: parse_chat({"model": "m", "messages": ["x"]}, 10),
        "messages",
    )
    _refused(
        "stream that is no boolean",
        lambda: parse_chat({"model": "m", "messages": [{}], "stream": 1}, 10),
        "stream",
    )
    _refused(
        "a negative max_tokens",
        lambda: parse_chat({"model": "m", "messages": [{}], "max_tokens": -1}, 10),
        "max_tokens",
    )
    _refused(
        "a boolean max_tokens",
        lambda: parse_chat({"model": "m", "messages": [{}], "max_tokens": True}, 10),
        "max_tokens",
    )


def test_usage() -> None:
    used = upstream_usage(
        {
            "prompt_tokens": 30,
            "completion_tokens": 6,
            "prompt_tokens_details": {"cached_tokens": 10},
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
    )
    metrics = used.metrics()
    check(
        "every part is stated beside its sum",
        metrics
        == {
            "tokens_in": 30,
            "uncached_tokens_in": 20,
            "cached_tokens_in": 10,
            "cache_write_tokens_in": 0,
            "tokens_out": 6,
            "content_tokens_out": 4,
            "reasoning_tokens": 2,
        },
        repr(metrics),
    )
    back = openai_usage({code: Decimal(v) for code, v in metrics.items()})
    check(
        "and read back in OpenAI's shape",
        back
        == {
            "prompt_tokens": 30,
            "completion_tokens": 6,
            "total_tokens": 36,
            "prompt_tokens_details": {"cached_tokens": 10},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
        repr(back),
    )
    _refused("no usage", lambda: upstream_usage(None), "no usage")
    _refused(
        "a count that is a float",
        lambda: upstream_usage({"prompt_tokens": 1.5}),
        "prompt_tokens",
    )
    _refused(
        "a count that is a boolean",
        lambda: upstream_usage({"completion_tokens": True}),
        "completion_tokens",
    )
    _refused(
        "more cached than prompt",
        lambda: upstream_usage(
            {"prompt_tokens": 3, "prompt_tokens_details": {"cached_tokens": 4}}
        ).metrics(),
        "cached",
    )
    _refused(
        "more reasoning than completion",
        lambda: upstream_usage(
            {
                "completion_tokens": 1,
                "completion_tokens_details": {"reasoning_tokens": 2},
            }
        ).metrics(),
        "reasoning",
    )


_STREAM = (
    b": keep-alive\n\n"
    b'data: {"id":"c1","created":7,"choices":[{"delta":{"reasoning":"r"}}]}\n\n'
    b'event: message\ndata: {"id":"c1","choices":[{"delta":{"content":"a"}}]}\r\n\r\n'
    b'data: {"choices":[{"delta":{},\ndata: "finish_reason":"stop"}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":1}}\n\n'
    b"data: [DONE]\n\n"
)


@settings(max_examples=60, deadline=None)
@given(st.lists(st.integers(min_value=0, max_value=len(_STREAM)), max_size=12))
def test_sse_split_anywhere(cuts: list[int]) -> None:
    reader = SseReader()
    got: list[str] = []
    start = 0
    for cut in sorted(cuts):
        got.extend(reader.feed(_STREAM[start:cut]))
        start = max(start, cut)
    got.extend(reader.feed(_STREAM[start:]))
    assert len(got) == 5, got
    assert got[-1] == "[DONE]"
    assert got[2] == '{"choices":[{"delta":{},\n"finish_reason":"stop"}]}'


def test_sse_and_deltas() -> None:
    test_sse_split_anywhere()
    check("SSE events are read across any split", True)
    events = SseReader().feed(_STREAM)
    first, second, third, fourth = (read_delta(e) for e in events[:4])
    check(
        "a reasoning delta, a content delta, a finish, a usage-only chunk",
        first.reasoning
        and not first.content
        and chunk_identity(first.chunk) == ("c1", 7)
        and second.content
        and third.finish == "stop"
        and not third.content
        and not fourth.relay
        and fourth.usage == {"prompt_tokens": 1},
        repr((first, second, third, fourth)),
    )
    tool = read_delta('{"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}')
    check("a tool-call delta is content", tool.content, repr(tool))
    _refused(
        "an upstream error event fails the attempt",
        lambda: read_delta('{"error":{"message":"overloaded"}}'),
        "overloaded",
    )
    _refused("an event that is no JSON", lambda: read_delta("{nope"), "not JSON")
    reader = SseReader()
    _refused(
        "an event past its bound",
        lambda: reader.feed(b"data: " + b"x" * (MAX_SSE_EVENT + 1)),
        "longer than",
    )


def test_marks() -> None:
    ms = 1_000_000
    marks = Marks(0, 2 * ms, 3 * ms)
    marks.headers = 5 * ms
    marks.token(100 * ms, False)
    marks.token(120 * ms, True)
    marks.token(150 * ms, True)
    marks.done = 160 * ms
    report = marks.report(1, AttemptOutcome.SUCCEEDED, ErrorClass.NONE, 200, True)
    check(
        "a streamed success is a block the validator takes",
        report.queue_us == 3000
        and report.route_us == 2000
        and report.ttfb_us == 2000
        and report.ttft_us == 97_000
        and report.ttft_content_us == 117_000
        and report.e2e_us == 147_000
        and report.client_e2e_us == 160_000
        and report.itl is not None
        and report.itl.count == 2,
        repr(report),
    )
    plain = Marks(0, ms, ms)
    plain.headers = 40 * ms
    plain.last = 41 * ms
    plain.done = 42 * ms
    report = plain.report(1, AttemptOutcome.SUCCEEDED, ErrorClass.NONE, 200, False)
    check(
        "a non-streamed success carries no token timings",
        report.ttft_us is None and report.itl is None and report.e2e_us == 40_000,
        repr(report),
    )
    failed = Marks(0, ms, ms)
    failed.headers = 3 * ms
    report = failed.report(
        1, AttemptOutcome.FAILED, ErrorClass.UPSTREAM_5XX, 503, False
    )
    check(
        "a 5xx before the first byte: a ttfb, no e2e",
        report.ttfb_us == 2000 and report.e2e_us is None,
        repr(report),
    )
    cancelled = Marks(0, ms, ms)
    cancelled.headers = 2 * ms
    cancelled.token(10 * ms, True)
    cancelled.done = 11 * ms
    report = cancelled.report(
        2,
        AttemptOutcome.CANCELLED,
        ErrorClass.CLIENT_CANCEL,
        200,
        True,
        client_cancelled=True,
    )
    check(
        "a cancel: its TTFT, no e2e, the client's time",
        report.client_cancelled
        and report.ttft_us == 9000
        and report.e2e_us is None
        and report.client_e2e_us == 11_000,
        repr(report),
    )
    check(
        "the block is the validator's own type",
        type(
            attempt_report(
                plain.fields(1, AttemptOutcome.SUCCEEDED, ErrorClass.NONE, 200, False)
            )
        ).__name__
        == "AttemptReport",
    )


async def _head(raw: bytes):
    reader = asyncio.StreamReader(limit=65536)
    reader.feed_data(raw)
    reader.feed_eof()
    return await read_response_head(reader)


def test_response_head() -> None:
    head = asyncio.run(
        _head(
            b"HTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n"
            b"Content-Length: 12\r\n\r\n"
        )
    )
    check(
        "interim skipped; chunked wins over a length",
        head.status == 200 and head.chunked and head.content_length is None,
        repr(head),
    )
    head = asyncio.run(_head(b"HTTP/1.1 503 Busy\r\ncontent-length: 7\r\n\r\n"))
    check(
        "a sized answer",
        head.status == 503 and not head.chunked and head.content_length == 7,
        repr(head),
    )


async def _through_the_loop() -> None:
    """Suspend on a future the loop resolves: an ``await`` that only a
    running loop completes, as an upstream close does."""
    loop = asyncio.get_running_loop()
    resolved: asyncio.Future[None] = loop.create_future()
    loop.call_soon(resolved.set_result, None)
    await resolved


@dataclass(slots=True, eq=False)
class _Owned:
    """A stream that owns something to release — an iterator class, as the
    gateway's relay is, so its release runs even when no step ever did."""

    name: str
    released: list[str]
    closed: bool = False

    def __aiter__(self) -> _Owned:
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        await _through_the_loop()
        self.released.append(self.name)


def test_stream_closed_on_release() -> None:
    loop = get_thread_event_loop()
    closed: list[str] = []

    async def gen():
        try:
            yield b"one"
            yield b"two"
        finally:
            await _through_the_loop()
            closed.append("gen")

    pull = _make_native_stream_pull(gen(), loop)
    check("the first chunk is pulled", pull() == b"one")
    pull.close()
    pull.close()
    check(
        "a pull closed before its stream ended closes the stream (its async "
        "finally ran, once)",
        closed == ["gen"],
        repr(closed),
    )

    async def events():
        try:
            yield "a"
            yield "b"
        finally:
            await _through_the_loop()
            closed.append("events")

    response = Response.sse(events())
    pull = _make_native_stream_pull(response._stream_iter, loop)
    check("an SSE event is pulled", pull() == b"data: a\n\n")
    pull.close()
    pull.close()
    check(
        "an SSE response closed early closes the caller's iterator",
        closed == ["gen", "events"],
        repr(closed),
    )

    released: list[str] = []
    pull = _make_native_stream_pull(
        Response.sse(_Owned("never-started", released))._stream_iter, loop
    )
    pull.close()
    pull.close()
    check(
        "an SSE response the server never started still releases what it "
        "streams (its aclose ran, once)",
        released == ["never-started"],
        repr(released),
    )
    with tenant_context(7, (7,), slug="acme"):
        bound = Response.stream(_Owned("tenant-bound", released))
    pull = _make_native_stream_pull(bound._stream_iter, loop)
    pull.close()
    check(
        "a tenant-bound stream never started releases what it wraps too",
        released == ["never-started", "tenant-bound"],
        repr(released),
    )

    async def done():
        yield b"x"

    pull = _make_native_stream_pull(done(), loop)
    pull()
    check("an exhausted stream ends with None", pull() is None)
    pull.close()
    check("an exhausted stream's close is a no-op", not pull.open)


def main() -> bool:
    test_parse_chat()
    test_usage()
    test_sse_and_deltas()
    test_marks()
    test_response_head()
    test_stream_closed_on_release()
    return finish()


if __name__ == "__main__":
    run_main(main)
