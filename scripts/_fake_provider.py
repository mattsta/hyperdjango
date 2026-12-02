"""A fake OpenAI-compatible inference provider, served natively, for the gateway's tests. Not a showcase app.

Every deployment the marketplace seed makes points at
``http://127.0.0.1:<port>/{provider}/{region}`` in the gateway e2e
(``MARKETPLACE_SEED_BASE_URL``), so each ``(provider, region)`` is a LANE of
this one server, scripted and counted on its own:

    POST /{provider}/{region}/chat/completions   the provider's answer
    POST /_script/{provider}/{region}            script the lane
    GET  /_stats/{provider}/{region}             what the lane saw

A script (:class:`Script`) says how the lane answers: ``mode`` —

    ok       answer: after ``first_token_ms``, ``reasoning`` reasoning
             deltas then ``tokens`` content deltas, ``token_ms`` apart (the
             same timing non-streamed, the whole body at the end), usage
             ``prompt`` prompt tokens of which ``cached`` cached;
    status   answer ``status`` (a 5xx, a 429, a 4xx) at once, no body a
             client could read as an answer;
    stall    say nothing for ``stall_ms`` (past the gateway's first-byte
             deadline), then answer as ``ok``;
    drop     stream as ``ok`` but break the connection after ``drop_after``
             content deltas (no terminating chunk: the stream is truncated).

``POST /_script`` takes ``{"default": {...}, "queue": [{...}, ...]}``: each
call takes the queue's head while there is one, then the default — a failure
schedule. ``GET /_stats`` answers the calls the lane took, the streams it
finished, the streams whose reader went away mid-stream (``aborted`` — what
proves the gateway stopped its upstream read when its client left), and the
last body it was sent.

Tokens are deterministic (``tok0 tok1 …``); the usage chunk is sent when the
body asks for it (``stream_options.include_usage``), as OpenAI does.

State is process-local and shared by the server's worker threads under one
lock (a test fixture: nothing here is on a hot path).
"""

import asyncio
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Request, Response
from hyperdjango.native import fast_json_dumps
from hyperdjango.types import JSONValue

app = HyperApp(title="fake-provider")


@dataclass(frozen=True, slots=True)
class Script:
    """How a lane answers one call (module docstring)."""

    mode: str = "ok"
    status: int = 200
    first_token_ms: int = 0
    token_ms: int = 0
    tokens: int = 3
    reasoning: int = 0
    prompt: int = 20
    cached: int = 0
    stall_ms: int = 0
    drop_after: int = 1


_MODES = frozenset({"ok", "status", "stall", "drop"})
_INT_FIELDS = (
    "status",
    "first_token_ms",
    "token_ms",
    "tokens",
    "reasoning",
    "prompt",
    "cached",
    "stall_ms",
    "drop_after",
)
_BOUND = 1_000_000


def _script(raw: JSONValue) -> Script:
    if not isinstance(raw, dict):
        raise ValueError("a script is an object")
    mode = raw.get("mode", "ok")
    if mode not in _MODES:
        raise ValueError(f"mode is one of {sorted(_MODES)}")
    values: dict[str, int] = {}
    for name in _INT_FIELDS:
        if name in raw:
            value = raw[name]
            if type(value) is not int or not 0 <= value <= _BOUND:
                raise ValueError(f"{name} is a whole number from 0 to {_BOUND}")
            values[name] = value
    return Script(mode=str(mode), **values)


@dataclass(slots=True)
class Lane:
    """One (provider, region)'s script and counts."""

    default: Script = field(default_factory=Script)
    queue: list[Script] = field(default_factory=list)
    requests: int = 0
    completed: int = 0
    aborted: int = 0
    last_body: JSONValue = None

    def take(self, body: JSONValue) -> Script:
        self.requests += 1
        self.last_body = body
        return self.queue.pop(0) if self.queue else self.default


@dataclass(slots=True)
class Lanes:
    """Every lane, under one lock."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    lanes: dict[str, Lane] = field(default_factory=dict)

    def lane(self, name: str) -> Lane:
        found = self.lanes.get(name)
        if found is None:
            found = self.lanes[name] = Lane()
        return found


LANES = Lanes()


def _lane_name(provider: str, region: str) -> str:
    return f"{provider}/{region}"


@app.post("/_script/{provider}/{region}")
async def script_lane(request: Request, provider: str, region: str) -> Response:
    raw = await request.json()
    if not isinstance(raw, dict):
        return Response.error(400, "the body is an object")
    try:
        default = _script(raw.get("default", {}))
        queued = raw.get("queue", [])
        if not isinstance(queued, list):
            raise ValueError("queue is a list of scripts")
        queue = [_script(item) for item in queued]
    except ValueError as exc:
        return Response.error(400, str(exc))
    with LANES.lock:
        lane = LANES.lane(_lane_name(provider, region))
        lane.default = default
        lane.queue = queue
    return Response.json({"lane": _lane_name(provider, region), "queued": len(queue)})


@app.get("/_stats/{provider}/{region}")
async def lane_stats(request: Request, provider: str, region: str) -> Response:
    with LANES.lock:
        lane = LANES.lane(_lane_name(provider, region))
        answer: dict[str, JSONValue] = {
            "requests": lane.requests,
            "completed": lane.completed,
            "aborted": lane.aborted,
            "last_body": lane.last_body,
        }
    return Response.json(answer)


def _usage(script: Script) -> dict[str, JSONValue]:
    completion = script.tokens + script.reasoning
    return {
        "prompt_tokens": script.prompt,
        "completion_tokens": completion,
        "total_tokens": script.prompt + completion,
        "prompt_tokens_details": {"cached_tokens": script.cached},
        "completion_tokens_details": {"reasoning_tokens": script.reasoning},
    }


def _chunk(
    ident: str, model: str, delta: dict[str, JSONValue], finish: str | None
) -> dict[str, JSONValue]:
    return {
        "id": ident,
        "object": "chat.completion.chunk",
        "created": 1_700_000_000,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _dumps(value: JSONValue) -> str:
    raw = fast_json_dumps(value)
    return raw.decode("utf-8") if isinstance(raw, bytes) else raw


def _ms(value: int) -> float:
    return value / 1000


async def _stream(
    name: str, script: Script, ident: str, model: str, include_usage: bool
) -> AsyncIterator[str]:
    finished = False
    try:
        await asyncio.sleep(_ms(script.first_token_ms))
        for i in range(script.reasoning):
            if i:
                await asyncio.sleep(_ms(script.token_ms))
            yield _dumps(_chunk(ident, model, {"reasoning": f"r{i}"}, None))
        for i in range(script.tokens):
            if i or script.reasoning:
                await asyncio.sleep(_ms(script.token_ms))
            if script.mode == "drop" and i == script.drop_after:
                raise ConnectionAbortedError("the fake provider drops the stream")
            yield _dumps(_chunk(ident, model, {"content": f"tok{i} "}, None))
        yield _dumps(_chunk(ident, model, {}, "stop"))
        if include_usage:
            yield _dumps(
                {
                    "id": ident,
                    "object": "chat.completion.chunk",
                    "created": 1_700_000_000,
                    "model": model,
                    "choices": [],
                    "usage": _usage(script),
                }
            )
        yield "[DONE]"
        finished = True
    finally:
        with LANES.lock:
            lane = LANES.lane(name)
            if finished:
                lane.completed += 1
            elif script.mode != "drop":
                lane.aborted += 1


@app.post("/{provider}/{region}/chat/completions")
async def chat(request: Request, provider: str, region: str) -> Response:
    body = await request.json()
    if not isinstance(body, dict):
        return Response.error(400, "the body is an object")
    name = _lane_name(provider, region)
    with LANES.lock:
        script = LANES.lane(name).take(body)
    if script.mode == "status":
        return Response.error(
            script.status, f"the fake provider answers {script.status}"
        )
    if script.mode == "stall":
        await asyncio.sleep(_ms(script.stall_ms))
    model = body.get("model")
    model_name = model if isinstance(model, str) else ""
    ident = f"chatcmpl-{provider}-{region}"
    if body.get("stream") is True:
        options = body.get("stream_options")
        include_usage = (
            isinstance(options, dict) and options.get("include_usage") is True
        )
        return Response.sse(_stream(name, script, ident, model_name, include_usage))
    await asyncio.sleep(
        _ms(script.first_token_ms + script.token_ms * max(0, script.tokens - 1))
    )
    with LANES.lock:
        LANES.lane(name).completed += 1
    return Response.json(
        {
            "id": ident,
            "object": "chat.completion",
            "created": 1_700_000_000,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "".join(f"tok{i} " for i in range(script.tokens)),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": _usage(script),
        }
    )


app.mount_health()
