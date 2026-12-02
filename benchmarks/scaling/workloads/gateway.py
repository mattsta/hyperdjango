"""Gateway — the reference data-plane gateway's in-process relay path, per call.

``gw_stream_relay``
    one streamed answer's work in the gateway with the network taken out:
    the upstream's bytes (an OpenAI-compatible SSE stream of 2 reasoning and
    30 content deltas, a finish chunk, the usage chunk and ``[DONE]``, cut
    into 512-byte reads as a socket hands them over) through the SSE reader
    (``SseReader.feed``), every event read as a delta (``read_delta``), every
    token-bearing delta marked on the attempt's clock (``Marks.token`` — the
    inter-token histogram), the upstream usage mapped to the metric catalog
    (``upstream_usage(...).metrics()``) and the attempt's timing block built
    and validated by the one validator (``Marks.report`` →
    ``attempt_report``) — everything between the upstream socket and the
    in-process report, which is the database's.

Every thread owns its stream bytes and its marks; what they share is what
the gateway shares in production — the pinned modules, the latency sketch's
spec and boundary table, the metric catalog the timing block is bounded by.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from hyperdjango.native import fast_json_dumps
from hyperdjango.types import JSONValue
from services.marketplace.gateway import (
    Marks,
    SseReader,
    read_delta,
    upstream_usage,
)
from services.marketplace.models import AttemptOutcome, ErrorClass

_COVERS = (
    "services/marketplace/gateway.py",
    "services/marketplace/analytics.py",
    "hyperdjango/sketch.py",
)

_READ = 512
_REASONING = 2
_CONTENT = 30


def _event(value: JSONValue) -> bytes:
    raw = fast_json_dumps(value)
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return f"data: {text}\n\n".encode()


def _stream(index: int) -> tuple[bytes, ...]:
    """This thread's own upstream stream, cut into socket-sized reads."""
    ident = f"chatcmpl-{index}"
    parts: list[bytes] = []
    for i in range(_REASONING):
        parts.append(
            _event(
                {
                    "id": ident,
                    "created": 1,
                    "choices": [{"index": 0, "delta": {"reasoning": f"r{i}"}}],
                }
            )
        )
    for i in range(_CONTENT):
        parts.append(
            _event(
                {
                    "id": ident,
                    "created": 1,
                    "choices": [{"index": 0, "delta": {"content": f"tok{i} "}}],
                }
            )
        )
    parts.append(
        _event({"id": ident, "choices": [{"delta": {}, "finish_reason": "stop"}]})
    )
    parts.append(
        _event(
            {
                "id": ident,
                "choices": [],
                "usage": {
                    "prompt_tokens": 400 + index,
                    "completion_tokens": _REASONING + _CONTENT,
                    "prompt_tokens_details": {"cached_tokens": 100},
                    "completion_tokens_details": {"reasoning_tokens": _REASONING},
                },
            }
        )
    )
    parts.append(b"data: [DONE]\n\n")
    whole = b"".join(parts)
    return tuple(whole[i : i + _READ] for i in range(0, len(whole), _READ))


def make_gw_stream_relay(index: int) -> Callable[[int], None]:
    reads = _stream(index)
    feed_delta = read_delta
    usage_of = upstream_usage

    def work(i: int) -> None:
        clock = i * 1_000_000_000
        marks = Marks(clock, clock + 20_000, clock + 30_000)
        marks.headers = clock + 40_000
        sse = SseReader()
        usage: JSONValue = None
        now = clock + 50_000
        for piece in reads:
            now += 7_000
            for data in sse.feed(piece):
                if data == "[DONE]":
                    break
                delta = feed_delta(data)
                if delta.usage is not None:
                    usage = delta.usage
                if delta.content or delta.reasoning:
                    marks.token(now, delta.content)
        metrics = usage_of(usage).metrics()
        marks.done = now + 1_000
        marks.report(1, AttemptOutcome.SUCCEEDED, ErrorClass.NONE, 200, True)
        if metrics["tokens_out"] != _REASONING + _CONTENT:
            raise RuntimeError("the relayed usage is not the stream's")

    return work


@register
def _gw_stream_relay() -> ScalingWorkload:
    return ScalingWorkload(
        name="gw_stream_relay",
        area="gateway",
        make_work=make_gw_stream_relay,
        description=(
            "gateway relay of one streamed answer without the network: SSE "
            "reader over 512-byte reads, 32 deltas read and marked, usage "
            "mapped to the catalog, the timing block built and validated"
        ),
        covers=_COVERS,
    )
