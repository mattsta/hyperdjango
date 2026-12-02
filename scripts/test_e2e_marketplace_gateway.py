#!/usr/bin/env python3
# hyper-test: e2e
"""The reference gateway (GW1) end to end: an OpenAI-compatible call routed,
dialled, measured and reported, against a fake provider.

One fresh database (``hyper setup --drop --seed``) whose deployments point at
a fake OpenAI-compatible provider (``scripts/_fake_provider.py``, its own
native server: one scripted LANE per provider and region), and the
marketplace on the native server, allowed to dial loopback. Then, over HTTP
with initech's organization key:

  - **non-streamed**: a call only acme may serve answers 200 with the
    upstream's choices and OpenAI's ``usage`` read back from what the ingest
    took (prompt 30 of which 10 cached, completion 6 of which 2 reasoning),
    the request and provider named in headers; the request is succeeded and
    rated; its attempt row says succeeded, not streamed, with the upstream
    wall time at least what the fake was scripted to take and the tokens as
    reported; the upstream was sent the catalog model, not ours;
  - **streamed**: SSE relayed delta by delta (2 reasoning, 5 content), our
    usage chunk before ``[DONE]`` because the client asked, the attempt row
    streamed with each mark at least the time the fake could first have sent
    what it marks (first token 120 ms after dispatch, first content token
    160 ms, last token 240 ms), the marks in order, and an inter-token
    histogram; the upstream was asked for its usage chunk even
    when the client does not ask for ours (a second call, no usage chunk
    relayed, usage still taken);
  - **pre-first-byte fallback**: ``order: [globex, acme]``, globex answering
    503 — the answer is acme's (200), from a NEW request whose parent is
    closed ``failed``/``fallback``; the parent's attempt row says
    ``upstream_5xx`` 503, the child's succeeded. The same for a first byte
    that never comes (globex stalls past the gateway's first-byte deadline:
    ``timed_out``/``timeout_first_byte``) and for a deployment that refuses
    the connection (``connect``);
  - **mid-stream drop**: globex breaks its stream after two content deltas —
    the client has the two deltas and an error event (``stream_broken``, no
    ``[DONE]``), acme is never asked (no fallback after the first byte), the
    request is ``failed``/``stream_broken`` with no child, and its attempt
    row failed with a TTFT and no e2e;
  - **client disconnect**: a client reading a slow stream goes away after
    three events — the request is ``cancelled``, its attempt row
    ``cancelled``/``client_cancel`` with ``client_cancelled``, and the fake
    provider saw its reader go (the gateway stopped the upstream read), the
    stream never finished;
  - **the router's fail verb** (``POST /api/v1/requests/{uid}/fail``, rudy's
    ``usage.ingest``): ``none``, ``client_cancel``, an unknown class and an
    attempt naming another class are 400 and touch nothing; a customer key
    is 403; the failure is taken (``failed``/``stream_broken``, finished,
    its attempt row written), a replay answers ``duplicate``, another class
    is 409, an unknown request 404;
  - **a stream the server never started** (in process, the native pull
    released without a step): the request is cancelled at once and the fake
    provider saw its reader go — the relay owns the upstream and the
    request, and its close runs on a stream never started;
  - **a stream a middleware replaced** (in process, the gateway as the
    handler of a middleware chain whose middleware answers a plain response
    instead): the chain releases the dropped stream — cancelled at once, and
    the fake provider saw its reader go;
  - **a compressed stream the client leaves** (in process, the answer
    through ``CompressionMiddleware`` for a gzip client, the pull released
    before any step and after one): the compressor releases the SSE stream
    and so the relay — cancelled at once, the fake provider saw its reader go;
  - **a refused trailer** (in process, the ingest refusing the usage):
    the request fails at once as ``usage_refused``; streamed, the client has
    the content then an error event and no ``[DONE]``; non-streamed, 502;
  - **routing policy honoured**: "zero-training only" with ``order: [globex,
    acme]`` is served by acme (globex never asked); a flex-tier offer on an
    acme deployment in ap-northeast is served without a policy and refused
    (409, unified, naming ``regions``) under "no providers in Asia", the Asian
    lane not asked;
  - **quota refusal**: a key granted a plan of no requests is refused 429
    with the unified body and the RateLimit headers, nothing dialled;
  - **/v1/models**: OpenAI's list shape; initech may buy Llama in the
    standard tier from two providers and never sees globex's priority
    Mistral (private to umbrella), which umbrella's key does see.

Peak RSS: about 500 MB (this process, the setup subprocess, the marketplace
and the fake provider servers; a few dozen calls).

Usage:
    uv run hyper-test e2e_marketplace_gateway
"""

import asyncio
import os
import socket
import sys
import time as time_mod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import bearer, is_unified, mint, sign_in, with_db  # noqa: E402
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    http_get,
    http_post,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.app import _make_native_stream_pull  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.native import fast_json_dumps, fast_json_loads  # noqa: E402
from hyperdjango.native._coro import get_thread_event_loop  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.standalone_middleware import (  # noqa: E402
    CompressionMiddleware,
    MiddlewareStack,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    obj,
    objs,
    strs,
)
from services.marketplace import gateway as gateway_module  # noqa: E402
from services.marketplace.analytics import AttemptReport  # noqa: E402
from services.marketplace.gateway import (  # noqa: E402
    ALLOW_HTTP,
    ALLOWED_PRIVATE_NETWORKS,
    FIRST_BYTE_TIMEOUT_MS,
    REQUEST_HEADER,
    Gateway,
    parse_chat,
)
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    MetricPrice,
    OfferSpec,
    publish_offer,
)
from services.marketplace.models import (  # noqa: E402
    AttemptOutcome,
    AttemptTiming,
    Deployment,
    ErrorClass,
    InferenceRequest,
    Listing,
    Provider,
    Rating,
    RequestState,
)
from services.marketplace.reports import ProviderReport  # noqa: E402
from services.marketplace.router_reports import TrailerTaken  # noqa: E402
from services.marketplace.traffic import UsageRefused, UsageReport  # noqa: E402

PORT = TEST_PORTS["marketplace_gateway"]
UPSTREAM_PORT = TEST_PORTS["marketplace_gateway_upstream"]
REFUSED_PORT = TEST_PORTS["marketplace_gateway_refused"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")
FAKE_APP = "scripts._fake_provider:app"

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
FIRST_BYTE_MS = 1500
"""The gateway's first-byte deadline in this file: a stall past it falls
back."""

# timing-window: the longest a poll waits for a background effect (the attempt
# writer's flush, the rater, the fake provider noticing its reader left); each
# poll ends as soon as the effect is there, and the bound exists only so a
# missing effect fails naming what was waited for instead of hanging.
WAIT_SECONDS = 20.0

ACME = "acme/us-east"
GLOBEX = "globex/eu-west"
ACME_ASIA = "acme/ap-northeast"


# ── The fake provider ────────────────────────────────────────────────────────


def script(fake: str, lane: str, default: JSONObject, queue: list[JSONObject]) -> None:
    r = http_post(f"{fake}/_script/{lane}", {"default": default, "queue": queue})
    check(f"the fake provider's {lane} lane is scripted", r.status == 200, r.body)


def stats(fake: str, lane: str) -> JSONObject:
    return http_get(f"{fake}/_stats/{lane}").expect(200)


def _requests(fake: str, lane: str) -> int:
    return field(stats(fake, lane), "requests", int)


# ── Calls ────────────────────────────────────────────────────────────────────


def chat(base: str, key: str, body: JSONObject) -> E2EResponse:
    return http_post(
        f"{base}/v1/chat/completions",
        body,
        headers={"Authorization": f"Bearer {key}"},
    )


def _body(
    provider: JSONObject | None = None, **more: JSONObject | str | bool
) -> JSONObject:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
    }
    if provider is not None:
        body["provider"] = provider
    body.update(more)
    return body


def events(r: E2EResponse) -> list[str]:
    """The SSE ``data`` payloads of a streamed answer, in order."""
    return [
        line[len("data: ") :]
        for line in r.body.split("\n")
        if line.startswith("data: ")
    ]


def _deltas(payloads: list[str], kind: str) -> int:
    count = 0
    for payload in payloads:
        if payload == "[DONE]":
            continue
        chunk = E2EResponse(200, {}, payload).object()
        for choice in objs(chunk, "choices"):
            delta = obj(choice, "delta")
            if kind in delta and delta[kind]:
                count += 1
    return count


# ── The database ─────────────────────────────────────────────────────────────


async def _request(uid: str, db: Database) -> InferenceRequest | None:
    return await InferenceRequest.objects.using(db).filter(uid=uid).first()


def request_row(uid: str) -> InferenceRequest:
    found = asyncio.run(with_db(DB_URL, lambda db: _request(uid, db)))
    if found is None:
        raise AssertionError(f"request {uid} is not in the database")
    return found


async def _child(request_id: int, db: Database) -> InferenceRequest | None:
    return (
        await InferenceRequest.objects.using(db)
        .filter(parent_request_id=request_id)
        .first()
    )


def child_of(uid: str) -> InferenceRequest | None:
    parent = request_row(uid)
    return asyncio.run(with_db(DB_URL, lambda db: _child(parent.id, db)))


async def _parent(request_id: int | None, db: Database) -> InferenceRequest | None:
    if request_id is None:
        return None
    return await InferenceRequest.objects.using(db).filter(id=request_id).first()


def parent_of(uid: str) -> InferenceRequest | None:
    row = request_row(uid)
    return asyncio.run(with_db(DB_URL, lambda db: _parent(row.parent_request_id, db)))


async def _attempts(request_id: int, db: Database) -> list[AttemptTiming]:
    return (
        await AttemptTiming.objects.using(db)
        .filter(request_id=request_id)
        .order_by("attempt_no")
        .all()
    )


def attempts(uid: str, expected: int) -> list[AttemptTiming]:
    """The request's attempt rows, polled until ``expected`` are written
    (the attempt writer flushes in the background)."""
    request_id = request_row(uid).id
    deadline = time_mod.monotonic() + WAIT_SECONDS
    found = asyncio.run(with_db(DB_URL, lambda db: _attempts(request_id, db)))
    while len(found) < expected and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        found = asyncio.run(with_db(DB_URL, lambda db: _attempts(request_id, db)))
    return found


async def _ratings(request_id: int, db: Database) -> int:
    return await Rating.objects.using(db).filter(request_id=request_id).count()


def rated(uid: str) -> bool:
    request_id = request_row(uid).id
    deadline = time_mod.monotonic() + WAIT_SECONDS
    while time_mod.monotonic() < deadline:
        if asyncio.run(with_db(DB_URL, lambda db: _ratings(request_id, db))) > 0:
            return True
        time_mod.sleep(0.1)
    return False


def state_becomes(uid: str, state: RequestState) -> InferenceRequest:
    deadline = time_mod.monotonic() + WAIT_SECONDS
    row = request_row(uid)
    while row.state is not state and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        row = request_row(uid)
    return row


def _one(rows: list[AttemptTiming], what: str) -> AttemptTiming:
    check(f"{what}: one attempt row", len(rows) == 1, str(len(rows)))
    return rows[0]


# ── Tours ────────────────────────────────────────────────────────────────────


def non_streamed(base: str, fake: str, key: str) -> None:
    print("\n── non-streamed ──")
    script(
        fake,
        ACME,
        {
            "tokens": 4,
            "reasoning": 2,
            "prompt": 30,
            "cached": 10,
            "first_token_ms": 50,
            "token_ms": 10,
        },
        [],
    )
    r = chat(base, key, _body({"only": ["acme"]}))
    answer = r.expect(200)
    uid = r.headers.get("x-marketplace-request", "")
    usage = obj(answer, "usage")
    check(
        "the answer is acme's, named in the headers",
        r.headers.get("x-marketplace-provider") == "acme" and uid.startswith("req_"),
        str(r.headers),
    )
    check(
        "OpenAI's usage, read back from what the ingest took",
        field(usage, "prompt_tokens", int) == 30
        and field(usage, "completion_tokens", int) == 6
        and field(usage, "total_tokens", int) == 36
        and field(usage, "prompt_tokens_details.cached_tokens", int) == 10
        and field(usage, "completion_tokens_details.reasoning_tokens", int) == 2,
        str(usage),
    )
    check(
        "the upstream's choices are relayed",
        field(objs(answer, "choices")[0], "message.content", str)
        == "tok0 tok1 tok2 tok3 ",
        r.body[:300],
    )
    sent = obj(stats(fake, ACME), "last_body")
    check(
        "the upstream was sent the catalog model, without the gateway's keys",
        field(sent, "model", str) == LLAMA and "provider" not in sent,
        str(sent)[:300],
    )
    row = state_becomes(uid, RequestState.SUCCEEDED)
    check("the request succeeded", row.state is RequestState.SUCCEEDED, str(row.state))
    check("the request is rated", rated(uid))
    timing = _one(attempts(uid, 1), "non-streamed")
    check(
        "its attempt row: succeeded, not streamed, the tokens as reported",
        timing.outcome is AttemptOutcome.SUCCEEDED
        and not timing.streamed
        and timing.attempt_no == 1
        and timing.input_total == 30
        and timing.cache_read == 10
        and timing.out_gen == 6
        and timing.reasoning == 2
        and timing.upstream_status == 200,
        str(timing.to_dict())[:400],
    )
    check(
        "the upstream wall time is at least what the fake took (80 ms)",
        timing.ttfb_us is not None
        and timing.ttfb_us >= 80_000
        and timing.e2e_us is not None
        and timing.e2e_us >= timing.ttfb_us
        and timing.ttft_us is None
        and timing.route_us <= timing.queue_us
        and timing.client_e2e_us is not None
        and timing.client_e2e_us >= timing.queue_us + timing.e2e_us,
        str(timing.to_dict())[:400],
    )


def streamed(base: str, fake: str, key: str) -> None:
    print("\n── streamed ──")
    script(
        fake,
        ACME,
        {
            "tokens": 5,
            "reasoning": 2,
            "prompt": 12,
            "first_token_ms": 120,
            "token_ms": 20,
        },
        [],
    )
    r = chat(
        base,
        key,
        _body({"only": ["acme"]}, stream=True, stream_options={"include_usage": True}),
    )
    check("a streamed call answers 200", r.status == 200, r.body[:300])
    check(
        "as server-sent events",
        r.headers.get("content-type", "").startswith("text/event-stream"),
        str(r.headers),
    )
    uid = r.headers.get("x-marketplace-request", "")
    payloads = events(r)
    check(
        "the stream ends with [DONE]", payloads[-1:] == ["[DONE]"], str(payloads)[-200:]
    )
    check(
        "every delta is relayed (2 reasoning, 5 content)",
        _deltas(payloads, "reasoning") == 2 and _deltas(payloads, "content") == 5,
        str(payloads)[:500],
    )
    final = E2EResponse(200, {}, payloads[-2]).object()
    usage = obj(final, "usage")
    check(
        "our usage chunk comes before [DONE] (the client asked)",
        arr(final, "choices") == []
        and field(usage, "completion_tokens", int) == 7
        and field(usage, "completion_tokens_details.reasoning_tokens", int) == 2
        and field(usage, "prompt_tokens", int) == 12,
        str(final)[:300],
    )
    check("the streamed request is rated", rated(uid))
    timing = _one(attempts(uid, 1), "streamed")
    check(
        "its attempt row is streamed and succeeded",
        timing.outcome is AttemptOutcome.SUCCEEDED and timing.streamed,
        str(timing.to_dict())[:400],
    )
    # Every mark is the gateway OBSERVING a token, measured from dispatch, and
    # the fake cannot send a token before its scripted time after the request
    # reached it (after dispatch): first token 120 ms, then 20 ms per token —
    # r0 120, r1 140, tok0 160, ..., tok4 240. An observation can only come
    # later than the send, so each mark has that floor, whatever the load.
    # The DIFFERENCE between two marks has no floor: the gateway reads the next
    # piece only once the previous event is relayed, so under load the first
    # token is observed late and the ones already buffered right after it.
    # "Content at least 40 ms after the first token" and "last token at least
    # 120 ms after it" — the only clauses of the old row the Debug full run
    # could fail — were claims about the gateway's promptness, not conditions.
    ttft, content, last = timing.ttft_us, timing.ttft_content_us, timing.e2e_us
    check(
        "each mark at least the fake's scripted send time after dispatch "
        "(first token 120 ms, first content 160 ms, last token 240 ms), in order",
        ttft is not None
        and content is not None
        and last is not None
        and ttft >= 120_000
        and content >= 120_000 + 2 * 20_000
        and last >= 120_000 + 6 * 20_000
        and ttft <= content <= last
        and timing.itl is not None,
        f"ttft_us={ttft} ttft_content_us={content} e2e_us={last} "
        f"itl={'set' if timing.itl is not None else None}",
    )
    r = chat(base, key, _body({"only": ["acme"]}, stream=True))
    payloads = events(r)
    sent = obj(stats(fake, ACME), "last_body")
    check(
        "without include_usage no usage chunk is relayed",
        r.status == 200
        and payloads[-1:] == ["[DONE]"]
        and all('"usage"' not in p for p in payloads),
        str(payloads)[-300:],
    )
    check(
        "…yet the upstream was asked for its usage, and the usage is taken",
        field(sent, "stream_options.include_usage", bool) is True
        and rated(r.headers.get("x-marketplace-request", "")),
        str(sent)[:300],
    )


async def _set_base_url(deployment_id: int, base_url: str, db: Database) -> None:
    await (
        Deployment.objects.using(db).filter(id=deployment_id).update(base_url=base_url)
    )


async def _globex_llama_deployment(db: Database) -> int:
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    listing = (
        await Listing.objects.using(db)
        .filter(provider_id=globex.id, display_name="Llama 3.1 70B (bf16)")
        .first()
    )
    deployment = (
        await Deployment.objects.using(db).filter(listing_id=listing.id).first()
    )
    return deployment.id


def _fell_back(
    base: str, fake: str, key: str, failure: JSONObject, error: ErrorClass, stream: bool
) -> None:
    script(fake, GLOBEX, {}, [failure] if failure else [])
    script(fake, ACME, {"tokens": 3, "prompt": 9}, [])
    globex_before = _requests(fake, GLOBEX)
    acme_before = _requests(fake, ACME)
    body = _body({"order": ["globex", "acme"]}, stream=stream)
    r = chat(base, key, body)
    uid = r.headers.get("x-marketplace-request", "")
    check(
        f"{error.value}: the answer is acme's (200)",
        r.status == 200 and r.headers.get("x-marketplace-provider") == "acme",
        f"{r.status} {r.body[:300]}",
    )
    parent = parent_of(uid)
    check(
        f"{error.value}: from a new request whose parent was closed by its fallback",
        parent is not None
        and parent.state is RequestState.FAILED
        and parent.error_code == "fallback",
        "" if parent is None else f"{parent.state} {parent.error_code}",
    )
    if parent is None:
        return
    first = _one(attempts(parent.uid, 1), f"{error.value} parent")
    second = _one(attempts(uid, 1), f"{error.value} child")
    check(
        f"{error.value}: the parent's attempt row names the failure, the child's succeeded",
        first.attempt_no == 1
        and first.error_class is error
        and second.attempt_no == 2
        and second.outcome is AttemptOutcome.SUCCEEDED,
        f"{first.to_dict()} {second.to_dict()}"[:500],
    )
    check(
        f"{error.value}: acme was asked once more",
        _requests(fake, ACME) == acme_before + 1,
    )
    if error is not ErrorClass.CONNECT:
        check(
            f"{error.value}: globex was asked once",
            _requests(fake, GLOBEX) == globex_before + 1,
        )
    if error is ErrorClass.UPSTREAM_5XX:
        check(
            "the 5xx is recorded with its status",
            first.upstream_status == 503
            and first.outcome is AttemptOutcome.FAILED
            and first.ttfb_us is not None,
            str(first.to_dict())[:300],
        )
    if error is ErrorClass.TIMEOUT_FIRST_BYTE:
        check(
            "the stall is a first-byte timeout at the gateway's deadline",
            first.outcome is AttemptOutcome.TIMED_OUT and first.ttfb_us is None,
            str(first.to_dict())[:300],
        )


def fallbacks(base: str, fake: str, key: str) -> None:
    print("\n── pre-first-byte fallback ──")
    _fell_back(
        base,
        fake,
        key,
        {"mode": "status", "status": 503},
        ErrorClass.UPSTREAM_5XX,
        False,
    )
    _fell_back(
        base,
        fake,
        key,
        {"mode": "stall", "stall_ms": FIRST_BYTE_MS + 1500},
        ErrorClass.TIMEOUT_FIRST_BYTE,
        True,
    )
    deployment = asyncio.run(with_db(DB_URL, _globex_llama_deployment))
    fake_url = f"http://127.0.0.1:{UPSTREAM_PORT}/globex/eu-west"
    refused = f"http://127.0.0.1:{REFUSED_PORT}/globex/eu-west"
    asyncio.run(with_db(DB_URL, lambda db: _set_base_url(deployment, refused, db)))
    try:
        _fell_back(base, fake, key, {}, ErrorClass.CONNECT, False)
    finally:
        asyncio.run(with_db(DB_URL, lambda db: _set_base_url(deployment, fake_url, db)))


def mid_stream_drop(base: str, fake: str, key: str) -> None:
    print("\n── mid-stream drop ──")
    script(fake, GLOBEX, {}, [{"mode": "drop", "tokens": 5, "drop_after": 2}])
    acme_before = _requests(fake, ACME)
    r = chat(base, key, _body({"order": ["globex", "acme"]}, stream=True))
    uid = r.headers.get("x-marketplace-request", "")
    payloads = events(r)
    check(
        "the client has globex's two deltas, then an error event, no [DONE]",
        r.status == 200
        and r.headers.get("x-marketplace-provider") == "globex"
        and _deltas(payloads[:-1], "content") == 2
        and "[DONE]" not in payloads
        and field(E2EResponse(200, {}, payloads[-1]).object(), "error.code", str)
        == ErrorClass.STREAM_BROKEN.value,
        str(payloads)[-400:],
    )
    check(
        "acme is never asked (no fallback after the first byte)",
        _requests(fake, ACME) == acme_before,
    )
    row = request_row(uid)
    check(
        "the request failed as stream_broken, with no child",
        row.state is RequestState.FAILED
        and row.error_code == ErrorClass.STREAM_BROKEN.value
        and child_of(uid) is None,
        f"{row.state} {row.error_code}",
    )
    timing = _one(attempts(uid, 1), "dropped")
    check(
        "its attempt row failed, with a TTFT and no e2e",
        timing.outcome is AttemptOutcome.FAILED
        and timing.error_class is ErrorClass.STREAM_BROKEN
        and timing.ttft_us is not None
        and timing.e2e_us is None
        and timing.streamed,
        str(timing.to_dict())[:400],
    )


def _read_events_then_leave(base: str, key: str, wanted: int) -> tuple[str, int]:
    """Stream a call on a raw socket, read until ``wanted`` events arrived,
    and close — the client going away. Returns the request's uid and the
    events seen."""
    host, port = base.removeprefix("http://").split(":")
    raw_body = fast_json_dumps(_body({"only": ["acme"]}, stream=True))
    body = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")
    head = (
        "POST /v1/chat/completions HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Authorization: Bearer {key}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    raw = b""
    with socket.create_connection((host, int(port)), timeout=WAIT_SECONDS) as sock:
        sock.sendall(head + body)
        while raw.count(b"data: ") < wanted:
            data = sock.recv(65536)
            if not data:
                break
            raw += data
    text = raw.decode("utf-8", errors="replace")
    uid = ""
    for line in text.split("\r\n"):
        if line.lower().startswith("x-marketplace-request:"):
            uid = line.split(":", 1)[1].strip()
    return uid, text.count("data: ")


def disconnect(base: str, fake: str, key: str) -> None:
    print("\n── client disconnect ──")
    script(fake, ACME, {"tokens": 200, "token_ms": 25, "prompt": 5}, [])
    before = stats(fake, ACME)
    uid, seen = _read_events_then_leave(base, key, 3)
    check(
        "the client read three events, then left",
        seen >= 3 and uid != "",
        f"{uid} {seen}",
    )
    row = state_becomes(uid, RequestState.CANCELLED)
    check(
        "the request is cancelled",
        row.state is RequestState.CANCELLED,
        str(row.state),
    )
    timing = _one(attempts(uid, 1), "cancelled")
    check(
        "its attempt row: cancelled by the client, with the TTFT it had",
        timing.outcome is AttemptOutcome.CANCELLED
        and timing.error_class is ErrorClass.CLIENT_CANCEL
        and timing.client_cancelled
        and timing.ttft_us is not None
        and timing.e2e_us is None,
        str(timing.to_dict())[:400],
    )
    deadline = time_mod.monotonic() + WAIT_SECONDS
    after = stats(fake, ACME)
    while (
        field(after, "aborted", int) == field(before, "aborted", int)
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.1)
        after = stats(fake, ACME)
    check(
        "the upstream read stopped: the fake provider saw its reader go, "
        "the stream never finished",
        field(after, "aborted", int) == field(before, "aborted", int) + 1
        and field(after, "completed", int) == field(before, "completed", int),
        f"{before} {after}",
    )


def _fail(router: Session, uid: str, body: JSONObject) -> E2EResponse:
    return router.post(f"/api/v1/requests/{uid}/fail", body)


def fail_verb(base: str, key: str) -> None:
    """An external router fails a request in flight over HTTP: by its error
    class, idempotently, with the failed attempt's timing; refused by name
    for a class that is no failure or an attempt that says otherwise."""
    print("\n── the router's fail verb ──")
    accepted = Session(base).post(
        "/api/v1/requests",
        {"model": LLAMA, "tokens_in": 100, "max_tokens_out": 10},
        headers=bearer(key),
    )
    uid = field(accepted.expect(201), "id", str)
    router = sign_in(base, "rudy")
    attempt: JSONObject = {
        "attempt_no": 1,
        "outcome": "failed",
        "error_class": "stream_broken",
        "queue_us": 0,
        "route_us": 0,
        "streamed": True,
    }
    for what, body in (
        ("an error class that is no failure (none)", {"error_class": "none"}),
        ("a cancel's class (client_cancel)", {"error_class": "client_cancel"}),
        ("an unknown class", {"error_class": "gremlins"}),
        (
            "an attempt whose error class is not the failure's",
            {"error_class": "connect", "attempt": attempt},
        ),
    ):
        r = _fail(router, uid, body)
        check(f"{what} is refused 400, unified", is_unified(r, 400), r.body[:300])
    check(
        "nothing refused touched the request: still running",
        request_row(uid).state is RequestState.RUNNING,
        str(request_row(uid).state),
    )
    customer = Session(base).post(
        f"/api/v1/requests/{uid}/fail",
        {"error_class": "stream_broken"},
        headers=bearer(key),
    )
    check(
        "a customer's key may not fail a request (403, the router's verb)",
        is_unified(customer, 403),
        f"{customer.status} {customer.body[:200]}",
    )
    r = _fail(router, uid, {"error_class": "stream_broken", "attempt": attempt})
    taken = r.expect(200)
    check(
        "the router fails it: failed, stream_broken, the attempt buffered",
        field(taken, "state", str) == RequestState.FAILED.value
        and field(taken, "error_code", str) == "stream_broken"
        and not field(taken, "duplicate", bool)
        and "attempt" in taken,
        r.body[:400],
    )
    row = request_row(uid)
    check(
        "the request is failed and finished in the database",
        row.state is RequestState.FAILED
        and row.error_code == "stream_broken"
        and row.finished_at is not None,
        f"{row.state} {row.error_code} {row.finished_at}",
    )
    again = _fail(router, uid, {"error_class": "stream_broken", "attempt": attempt})
    check(
        "the same failure again is a replay: 200, duplicate, no attempt buffered",
        again.status == 200
        and field(again.object(), "duplicate", bool)
        and "attempt" not in again.object(),
        again.body[:300],
    )
    other = _fail(router, uid, {"error_class": "upstream_5xx"})
    check(
        "another failure of a request already failed is 409, unified",
        is_unified(other, 409),
        f"{other.status} {other.body[:200]}",
    )
    missing = _fail(router, "req_nope", {"error_class": "stream_broken"})
    check(
        "a request that does not exist is 404, unified",
        is_unified(missing, 404),
        f"{missing.status} {missing.body[:200]}",
    )
    timing = _one(attempts(uid, 1), "failed over HTTP")
    check(
        "its attempt row: failed, stream_broken",
        timing.outcome is AttemptOutcome.FAILED
        and timing.error_class is ErrorClass.STREAM_BROKEN,
        str(timing.to_dict())[:300],
    )


# ── In process: what the platform does with a relay it never streams ─────────


@dataclass(frozen=True, slots=True)
class _Released:
    """A call the gateway answered in process, and what became of it."""

    uid: str
    state: RequestState | None
    error_code: str
    frames: list[str]
    answer_status: int


async def _no_receipt(_provider: Provider, _report: ProviderReport) -> None:
    """No peer's receipt reaches an in-process call (it dials no peer)."""


async def _no_enqueue(_request_id: int) -> None:
    """Rating is not what these in-process calls are about."""
    return None


def _in_process(body: JSONObject, drive: str) -> _Released:
    """Call the gateway in process for initech on the thread's own loop (the
    loop a native worker drives a stream on) and, for a stream, do what the
    native chunk loop does: ``drive`` ``never`` — release the pull without
    one step (a stream the server never started); ``all`` — pull to the end,
    then release; ``replaced`` — the answer is the handler of a middleware
    chain whose middleware replaces it, so no chunk loop ever sees it."""
    loop = get_thread_event_loop()
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    try:
        with (
            override_setting(ALLOW_HTTP, True),
            override_setting(ALLOWED_PRIVATE_NETWORKS, ["127.0.0.1/32"]),
            override_setting(FIRST_BYTE_TIMEOUT_MS, FIRST_BYTE_MS),
        ):
            return _call_in_process(body, drive, loop, db)
    finally:
        loop.run_until_complete(db.disconnect())


async def _through_a_replacing_middleware(call: Awaitable[Response]) -> Response:
    """The gateway's answer as the handler of a middleware chain whose one
    middleware REPLACES it with a plain response — the chain every dispatch
    path runs. Returns the gateway's own answer (the one the chain dropped),
    for its request id."""
    answers: list[Response] = []

    async def handler(request: Request) -> Response:
        answer = await call
        answers.append(answer)
        return answer

    async def replace(request: Request, call_next: Callable) -> Response:
        await call_next(request)
        return Response.text("replaced by a middleware")

    stack = MiddlewareStack()
    stack.add(replace)
    delivered = await stack.wrap(handler)(
        Request(method="POST", path="/v1/chat/completions")
    )
    check(
        "the middleware's plain response is the one delivered",
        not delivered.is_streaming and delivered.body == b"replaced by a middleware",
        repr(delivered.body)[:200],
    )
    return answers[0]


async def _through_compression(call: Awaitable[Response]) -> Response:
    """The gateway's answer as the handler of a chain whose one middleware is
    ``CompressionMiddleware`` for a client accepting gzip: the SSE stream is
    delivered wrapped in the compressor, which then owns the relay."""

    async def handler(request: Request) -> Response:
        return await call

    stack = MiddlewareStack()
    stack.add(CompressionMiddleware(min_size=0))
    delivered = await stack.wrap(handler)(
        Request(
            method="POST",
            path="/v1/chat/completions",
            headers={"accept-encoding": "gzip"},
        )
    )
    check(
        "the SSE answer is delivered gzip-compressed",
        delivered.is_streaming and delivered.headers.get("content-encoding") == "gzip",
        str(delivered.headers)[:200],
    )
    return delivered


def _call_in_process(
    body: JSONObject, drive: str, loop: asyncio.AbstractEventLoop, db: Database
) -> _Released:
    org_id = loop.run_until_complete(_org_id("initech", db))
    raw = fast_json_dumps(body)
    size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    call = Gateway(_no_enqueue, _no_receipt).chat(
        parse_chat(body, size),
        org_id=org_id,
        user_id=None,
        key_id=None,
        client_app="",
        referer="",
        received=time_mod.monotonic_ns(),
        db=db,
    )
    if drive == "replaced":
        answer = loop.run_until_complete(_through_a_replacing_middleware(call))
    elif drive in ("gzip_never", "gzip_left"):
        answer = loop.run_until_complete(_through_compression(call))
    else:
        answer = loop.run_until_complete(call)
    uid = answer.headers.get(REQUEST_HEADER, "")
    frames: list[str] = []
    if answer._streaming and drive != "replaced":
        # What the native chunk loop does with the response's stream: pull
        # it one step at a time on the worker's loop, and release the pull
        # (its close) on the way out — here with no step at all for a stream
        # the server never started.
        pull = _make_native_stream_pull(answer._stream_iter, loop)
        if drive == "all":
            chunk = pull()
            while chunk is not None:
                frames.append(chunk.decode("utf-8"))
                chunk = pull()
        elif drive == "gzip_left":
            # One compressed chunk reaches the client, then it leaves.
            first = pull()
            check(
                "the compressed stream's first chunk is gzip",
                first is not None and first[:2] == b"\x1f\x8b",
                repr(first)[:80],
            )
        pull.close()
    row = loop.run_until_complete(_request(uid, db))
    return _Released(
        uid,
        None if row is None else row.state,
        "" if row is None else row.error_code,
        frames,
        answer.status,
    )


def _frame_data(frames: list[str]) -> list[str]:
    return [
        line[len("data: ") :]
        for frame in frames
        for line in frame.split("\n")
        if line.startswith("data: ")
    ]


def unstarted_stream(fake: str) -> None:
    """A streamed answer the server never starts is released at once: the
    upstream connection closed (the provider saw its reader go, its stream
    never finished) and the request cancelled — not left in flight for the
    timeout job."""
    print("\n── a stream the server never started ──")
    _released_at_once(fake, "never", "the relay")


def replaced_stream(fake: str) -> None:
    """A streamed answer a middleware replaces is released by the chain: the
    upstream connection closed and the request cancelled, though no chunk
    loop ever saw the stream."""
    print("\n── a stream a middleware replaced ──")
    _released_at_once(fake, "replaced", "the middleware chain")


def compressed_stream(fake: str) -> None:
    """The streamed answer compressed by ``CompressionMiddleware``: the
    compressor wraps the SSE stream, which wraps the relay. A client that
    leaves — before the first chunk, or after one — releases the relay
    through both wrappers at once: the upstream closed, the request
    cancelled."""
    print("\n── a compressed stream the client leaves ──")
    _released_at_once(fake, "gzip_never", "the compressor, never started,")
    _released_at_once(fake, "gzip_left", "the compressor, left mid-stream,")


def _released_at_once(fake: str, drive: str, who: str) -> None:
    script(fake, ACME, {"tokens": 200, "token_ms": 25, "prompt": 5}, [])
    before = stats(fake, ACME)
    done = _in_process(_body({"only": ["acme"]}, stream=True), drive)
    check(
        f"{who} released the request at once: cancelled",
        done.uid != "" and done.state is RequestState.CANCELLED,
        f"{done.uid} {done.state}",
    )
    deadline = time_mod.monotonic() + WAIT_SECONDS
    after = stats(fake, ACME)
    while (
        field(after, "aborted", int) == field(before, "aborted", int)
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.1)
        after = stats(fake, ACME)
    check(
        "the upstream connection was closed: the fake provider saw its reader "
        "go, and the stream never finished",
        field(after, "aborted", int) == field(before, "aborted", int) + 1
        and field(after, "completed", int) == field(before, "completed", int),
        f"{before} {after}",
    )


async def _refused_trailer(
    uid: str,
    usage: UsageReport,
    timing: AttemptReport | None,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    db: Database,
) -> TrailerTaken:
    """``report_trailer`` as the ingest answers a malformed or contradictory
    trailer: refused."""
    raise UsageRefused(f"the usage of {uid} contradicts itself")


def usage_refused(fake: str) -> None:
    """A trailer the ingest refuses fails the request at once, as
    ``usage_refused`` — mid-stream the client is told on the stream (an
    error event, no ``[DONE]``), non-streamed it is answered 502."""
    print("\n── a refused trailer ──")
    script(fake, ACME, {"tokens": 3, "prompt": 5}, [])
    with patch.object(gateway_module, "report_trailer", new=_refused_trailer):
        streamed_call = _in_process(_body({"only": ["acme"]}, stream=True), "all")
        plain = _in_process(_body({"only": ["acme"]}), "all")
    payloads = _frame_data(streamed_call.frames)
    last = fast_json_loads(payloads[-1]) if payloads else None
    check(
        "streamed: the content was relayed, then an error event usage_refused, "
        "no [DONE]",
        len(payloads) >= 2
        and "[DONE]" not in payloads
        and isinstance(last, dict)
        and field(last, "error.code", str) == ErrorClass.USAGE_REFUSED.value,
        str(payloads)[-300:],
    )
    for what, done in (("streamed", streamed_call), ("non-streamed", plain)):
        check(
            f"{what}: the request failed at once, usage_refused",
            done.state is RequestState.FAILED
            and done.error_code == ErrorClass.USAGE_REFUSED.value,
            f"{done.uid} {done.state} {done.error_code}",
        )
    check(
        "non-streamed: the client is answered 502",
        plain.answer_status == 502,
        str(plain.answer_status),
    )


async def _asia_offer(deployment_id: int, db: Database) -> None:
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    deployment = await Deployment.objects.using(db).filter(id=deployment_id).first()
    await publish_offer(
        acme,
        OfferSpec(
            listing_id=deployment.listing_id,
            mode="realtime",
            tier="flex",
            deployment_id=deployment_id,
            cards=(
                CardSpec(
                    "gateway-asia",
                    "USD",
                    (
                        MetricPrice("tokens_in", Decimal(1), unit="M_tokens"),
                        MetricPrice("tokens_out", Decimal(2), unit="M_tokens"),
                    ),
                ),
            ),
        ),
        by=None,
        db=db,
    )


def policy(base: str, fake: str, key: str, pat: Session) -> None:
    print("\n── routing policy honoured ──")
    script(fake, ACME, {"tokens": 2}, [])
    script(fake, GLOBEX, {"tokens": 2}, [])
    globex_before = _requests(fake, GLOBEX)
    r = chat(base, key, _body({"data_collection": "deny", "order": ["globex", "acme"]}))
    check(
        "zero-training only: served by acme though the order prefers globex",
        r.status == 200
        and r.headers.get("x-marketplace-provider") == "acme"
        and _requests(fake, GLOBEX) == globex_before,
        f"{r.status} {r.body[:300]}",
    )
    listings = objs(pat.get("/api/provider").expect(200), "listings")
    listing = next(
        field(x, "id", int)
        for x in listings
        if field(x, "display_name", str) == "Llama 3.1 70B (fp8)"
    )
    made = pat.post(
        f"/api/provider/listings/{listing}/deployments",
        {
            "region": "ap-northeast",
            "quantization": "fp8",
            "base_url": f"http://127.0.0.1:{UPSTREAM_PORT}/{ACME_ASIA}",
        },
    ).expect(201)
    deployment = field(made, "id", int)
    pat.put(
        f"/api/provider/deployments/{deployment}/policy",
        {
            "training_use": "never",
            "prompt_retention": "none",
            "operator_jurisdiction": "JP",
            "processing_regions": ["ap-northeast"],
            "moderation": "provider",
            "certifications": [],
            "supported_parameters": [],
        },
    ).expect(201)
    asyncio.run(with_db(DB_URL, lambda db: _asia_offer(deployment, db)))
    script(fake, ACME_ASIA, {"tokens": 2}, [])
    r = chat(
        base,
        key,
        _body({"regions": {"deny": ["asia"]}}, service_tier="flex"),
    )
    check(
        "no providers in Asia: the flex call is refused 409 naming regions",
        is_unified(r, 409)
        and "regions" in strs(obj(r.object(), "errors"), "no_offer_matches_policy"),
        r.body[:400],
    )
    check("…and the Asian lane was never asked", _requests(fake, ACME_ASIA) == 0)
    r = chat(base, key, _body(service_tier="flex"))
    check(
        "without the policy the flex call is served in Asia",
        r.status == 200 and _requests(fake, ACME_ASIA) == 1,
        f"{r.status} {r.body[:300]}",
    )


async def _org_id(slug: str, db: Database) -> int:
    org = await Organization.objects.using(db).filter(slug=slug).first()
    return org.id


def quota(base: str, fake: str, cara: Session, admin: Session) -> None:
    print("\n── quota refusal ──")
    limited = mint(cara, "initech", "gateway-limited")
    admin.post(
        "/api/quota-plans", {"name": "gateway-none", "requests_per_minute": 0}
    ).expect(201)
    initech = asyncio.run(with_db(DB_URL, lambda db: _org_id("initech", db)))
    admin.post(
        "/api/quotas",
        {
            "org_id": initech,
            "plan": "gateway-none",
            "mode": "realtime",
            "key_id": limited.id,
        },
    ).expect(201)
    before = _requests(fake, ACME) + _requests(fake, GLOBEX)
    r = chat(base, limited.raw, _body())
    check(
        "a key with no requests left is refused 429, unified, with RateLimit headers",
        is_unified(r, 429) and "ratelimit" in r.headers,
        f"{r.status} {r.headers} {r.body[:300]}",
    )
    check(
        "nothing was dialled",
        _requests(fake, ACME) + _requests(fake, GLOBEX) == before,
    )


def _model(listing: JSONObject, slug: str) -> JSONObject | None:
    for item in objs(listing, "data"):
        if field(item, "id", str) == slug:
            return item
    return None


def _tiers(model: JSONObject | None) -> set[str]:
    if model is None:
        return set()
    return {field(t, "tier", str) for t in objs(model, "tiers")}


def models(base: str, key: str, uma_key: str) -> None:
    print("\n── /v1/models ──")
    auth = {"Authorization": f"Bearer {key}"}
    listing = http_get(f"{base}/v1/models", headers=auth).expect(200)
    llama = _model(listing, LLAMA)
    check(
        "OpenAI's list shape, Llama buyable in the standard tier from two providers",
        field(listing, "object", str) == "list"
        and llama is not None
        and field(llama, "object", str) == "model"
        and any(
            field(t, "tier", str) == "standard"
            and field(t, "providers", int) >= 2
            and len(objs(t, "pricing")) >= 1
            for t in objs(llama, "tiers")
        ),
        str(llama)[:500],
    )
    check(
        "initech never sees globex's priority Mistral (private to umbrella)",
        "priority" not in _tiers(_model(listing, MISTRAL)),
        str(_model(listing, MISTRAL))[:300],
    )
    theirs = http_get(
        f"{base}/v1/models", headers={"Authorization": f"Bearer {uma_key}"}
    ).expect(200)
    check(
        "umbrella does see it",
        "priority" in _tiers(_model(theirs, MISTRAL)),
        str(_model(theirs, MISTRAL))[:300],
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — the reference gateway against a fake provider")
    print("=" * 64)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_SEED_BASE_URL": (
            f"http://127.0.0.1:{UPSTREAM_PORT}/{{provider}}/{{region}}"
        ),
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    server_env = {
        **env,
        # Development target settings: the fake provider is on loopback.
        "HYPER_MARKETPLACE_GATEWAY_ALLOW_HTTP": "1",
        "HYPER_MARKETPLACE_GATEWAY_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
        "HYPER_MARKETPLACE_GATEWAY_FIRST_BYTE_TIMEOUT_MS": str(FIRST_BYTE_MS),
    }
    with (
        AppRunner(FAKE_APP, port=UPSTREAM_PORT, readiness_path="/health") as upstream,
        AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner,
    ):
        base = runner.url()
        fake = upstream.url()
        cara = sign_in(base, "cara")
        uma = sign_in(base, "uma")
        pat = sign_in(base, "pat")
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        key = mint(cara, "initech", "gateway").raw
        uma_key = mint(uma, "umbrella", "gateway").raw
        non_streamed(base, fake, key)
        streamed(base, fake, key)
        fallbacks(base, fake, key)
        mid_stream_drop(base, fake, key)
        disconnect(base, fake, key)
        fail_verb(base, key)
        unstarted_stream(fake)
        replaced_stream(fake)
        compressed_stream(fake)
        usage_refused(fake)
        policy(base, fake, key, pat)
        quota(base, fake, cara, admin)
        models(base, key, uma_key)
    return finish()


if __name__ == "__main__":
    run_main(main)
