"""The reference data-plane gateway: an OpenAI-compatible front door that routes, dials and measures.

The marketplace is a control and accounting plane; this module is the one
router that ships with it, so everything the plane records about a call —
its route, its usage, how fast it was — can be exercised end to end:

    POST /v1/chat/completions   OpenAI-compatible, streamed (SSE) or not
    GET  /v1/models             what the calling organization may buy now

An organization key (``Authorization: Bearer …``) holding
``inference.accept`` calls it; the organization pays.

**The flow of one call.**

1. *Accept* — the body is read into a
   :class:`~services.marketplace.accept.RequestOrder` (the catalog model, the
   tier from ``service_tier``, the input declared from the body's size, the
   most output from ``max_completion_tokens``/``max_tokens``, the request's
   own routing policy from OpenRouter's ``provider`` object, the parameters
   the body uses) and accepted by the one accept verb
   (:func:`~services.marketplace.accept.accept_request`: routing policy,
   quotas, reservations, the route frozen on the snapshot). A refusal is the
   accept's own (409 policy, 429 quota, 403, 404), unified.
2. *Dispatch* — to the snapshot's deployment's ``base_url`` +
   ``/chat/completions`` (the offer's deployment, or its listing's one
   deployment when the offer names none), over the platform's SSRF-pinned
   connect (:func:`hyperdjango.webhooks.resolve_target` judges every address
   the name resolves to under this gateway's target policy,
   :func:`hyperdjango.webhooks.connect_pinned` dials the judged address), the
   upstream model the listing's ``provider_ref`` (the catalog slug when it
   names none). Three deadlines bound it: connect, first byte, total
   (:data:`CONNECT_TIMEOUT_MS`, :data:`FIRST_BYTE_TIMEOUT_MS`,
   :data:`TOTAL_TIMEOUT_MS`).
3. *Measure* — PA1's marks on one monotonic clock
   (``time.monotonic_ns``): received, accepted, dispatched, upstream headers,
   first token (reasoning or content), first content token, last token,
   done — and the gaps between token-bearing deltas into a per-attempt
   exponential histogram (:data:`hyperdjango.sketch.LATENCY_US`), bounded
   whatever the stream's length (:class:`Marks`).
4. *Report* — in process, through the same functions the router-facing
   endpoints call (:mod:`services.marketplace.router_reports`): the trailer
   with the attempt's timing block (usage ingested, rating enqueued, the
   attempt row buffered), an attempt that produced no usage, a cancel, a
   failure. The timing block is validated by the one validator
   (:func:`~services.marketplace.analytics.attempt_report`).
5. *Fall back* — only before the first byte of an answer is relayed: a
   connect failure, a refused target, a TLS failure, a first-byte timeout,
   an upstream 429 or 5xx asks the fallback verb
   (:func:`~services.marketplace.fallback.fall_back`) for the next candidate
   of the route frozen on the snapshot (``route_candidates``) — a NEW
   request, the failed one closed — and dials it. After the first byte a
   failure is the request's (``failed``, its error class the
   ``error_code``) and the client is told on the stream: a second
   generation would be a different answer, never a retry of this one.
   An upstream 4xx other than 429 is the provider refusing THIS body: no
   candidate would take it better, so it fails the request and is answered
   (400 for 400/422, else 502).
6. *Cancel* — a streamed call whose client goes away, or whose stream the
   server never starts: the :class:`Relay` owns the upstream connection and
   the request from the moment it is returned, and the platform closes it on
   every way out (the native chunk loop's release of its pull,
   ``hyperdjango.app._NativeStreamPull``, through the SSE wrapper). Its
   explicit :meth:`Relay.aclose` — a class, so it runs on a stream never
   started, where a generator's would run nothing — stops the upstream read,
   closes the connection and reports the cancel through the
   router-reported cancel verb, with the cancelled attempt's timing
   (``client_cancelled``). No finalizer.
7. *A refused trailer* — the upstream answered and the ingest refused its
   usage (malformed or contradictory): the request fails at once as
   ``usage_refused`` (:func:`usage_refused`, the router-reported failure
   verb, the failed attempt's timing), never left in flight for the timeout
   job; a streaming client is told on the stream, a non-streamed one is
   answered 502.

**Usage** in the answer is OpenAI's ``usage`` shape read back from the
quantities the ingest took (the metric catalog's codes): ``prompt_tokens`` =
``tokens_in`` (every input token, cached included), ``completion_tokens`` =
``tokens_out`` (content and reasoning), ``prompt_tokens_details.
cached_tokens`` = ``cached_tokens_in``, ``completion_tokens_details.
reasoning_tokens`` = ``reasoning_tokens``. The upstream's usage is mapped
the other way (:func:`upstream_usage`) and every part is stated with its sum,
so a card that prices the parts apart is never handed a sum alone. A streamed
call always asks the upstream for its usage chunk
(``stream_options.include_usage``) and relays ours only when the client
asked for it.

All input is hostile, the upstream's included: the head is read by the
platform's bounded reader (:func:`hyperdjango.webhooks.read_response_head`),
a chunk-size line is at most 16 hex digits, one SSE event at most
:data:`MAX_SSE_EVENT` bytes, a non-streamed body at most
:data:`MAX_UPSTREAM_BODY`, a streamed one at most :data:`MAX_UPSTREAM_STREAM`,
and every token count an integer within :data:`TOKENS_MAX`.

Settings (registered here): the three deadlines, the target policy
(:data:`ALLOW_HTTP`, :data:`ALLOWED_PRIVATE_NETWORKS` — development only:
a loopback provider), and :data:`SEED_BASE_URL`, the template the seed writes
its deployments' base URLs from (``{provider}``, ``{region}``), so a test
points them at a fake provider.

**Between routers** (:mod:`services.marketplace.federation.forwarding`): a
request dispatched to a peer router's offer carries the key the peer issued
this router and the IRX hop headers (request id, path, hop limit, deadline,
the peer's offer, an ``irx:`` idempotency key); a request a peer forwards
here is refused on a loop (508), a passed deadline (504) or a reused key
(409) before it is accepted, pinned to the offer it names, served here when
it has no hop left, and due by its deadline.

Synthetic probes (:mod:`services.marketplace.probes`) call :meth:`Gateway.chat`
in-process as the platform's probe organization, pinned to the deployment's
offer they measure (``pinned_offer``).

Seams left for later rows: provider credentials (the deployment has no
secret store yet — no ``Authorization`` is sent to a provider's own
deployment).

Usage:
    install_gateway(app, enqueue_rating=enqueue_rating, perm_accept=PERM_ACCEPT)
"""

import asyncio
import ssl
import time
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

from hyperdjango import HTTPException, Response
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.immortal import pin_class, pin_constants
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.orgs import OrgPrincipal, require_org_id
from hyperdjango.outbound import BodyBroken, body_pieces, checked_header
from hyperdjango.sketch import LATENCY_US, ExpHistogram
from hyperdjango.types import JSONValue
from hyperdjango.units import UnitError
from hyperdjango.webhooks import (
    MalformedResponse,
    PinnedConnection,
    ResponseHead,
    TargetPolicy,
    WebhookTargetRefused,
    WebhookTargetUnresolved,
    connect_pinned,
    read_response_head,
    resolve_target,
)
from services.marketplace.accept import RequestOrder, accept_request, quote_route
from services.marketplace.analytics import (
    MAX_ATTEMPT_NO,
    AttemptFields,
    AttemptReport,
    attempt_report,
)
from services.marketplace.client_app_attribution import (
    CLIENT_APP_HEADER,
    REFERER_HEADERS,
)
from services.marketplace.contracts import NoContract
from services.marketplace.fallback import FallbackRefused, fall_back
from services.marketplace.federation.forwarding import (
    HopRefused,
    InboundHop,
    OutboundHop,
    inbound_hop,
    outbound_hop,
    receipt_sent,
    released,
    send_cancel,
    took,
)
from services.marketplace.federation.receipts import (
    IRX_RECEIPTS,
    RECEIPT_FIELD,
    SERVED_FACT,
    Ingest,
    sign_receipt,
    take_receipt,
    usage_digest,
)
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    AttemptOutcome,
    CatalogModel,
    Deployment,
    ErrorClass,
    Listing,
    PeerRouter,
    PriceParty,
    Provider,
    RequestSnapshot,
    ServiceTier,
    UsageSource,
)
from services.marketplace.quotas import QuotaExhausted
from services.marketplace.router_reports import (
    report_attempt,
    report_cancel,
    report_failure,
    report_trailer,
)
from services.marketplace.routing import (
    USED_PARAMETERS_MAX,
    RoutingPolicyRefused,
    parse_policy,
)
from services.marketplace.traffic import (
    RequestClosed,
    UnratableSale,
    UsageConflict,
    UsageRefused,
    UsageReport,
)

# ── Settings ─────────────────────────────────────────────────────────────────

CONNECT_TIMEOUT_MS = "MARKETPLACE_GATEWAY_CONNECT_TIMEOUT_MS"
FIRST_BYTE_TIMEOUT_MS = "MARKETPLACE_GATEWAY_FIRST_BYTE_TIMEOUT_MS"
TOTAL_TIMEOUT_MS = "MARKETPLACE_GATEWAY_TOTAL_TIMEOUT_MS"
ALLOW_HTTP = "MARKETPLACE_GATEWAY_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "MARKETPLACE_GATEWAY_ALLOWED_PRIVATE_NETWORKS"
SEED_BASE_URL = "MARKETPLACE_SEED_BASE_URL"

_HOUR_MS = 3_600_000

register_setting(
    SettingDefinition(
        name=CONNECT_TIMEOUT_MS,
        type=int,
        default=5_000,
        min_value=1,
        max_value=_HOUR_MS,
        description="the gateway's bound on resolving and connecting to a "
        "provider's deployment, per attempt (ms)",
    )
)
register_setting(
    SettingDefinition(
        name=FIRST_BYTE_TIMEOUT_MS,
        type=int,
        default=60_000,
        min_value=1,
        max_value=_HOUR_MS,
        description="the gateway's bound from dispatch to the upstream "
        "response's head, per attempt (ms); past it the attempt times out "
        "and the call falls back",
    )
)
register_setting(
    SettingDefinition(
        name=TOTAL_TIMEOUT_MS,
        type=int,
        default=600_000,
        min_value=1,
        max_value=_HOUR_MS,
        description="the gateway's bound from dispatch to the upstream "
        "response's end, per attempt (ms)",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: the gateway may dial a plain-http deployment",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses the "
        "gateway may dial (a provider on loopback)",
    )
)
register_setting(
    SettingDefinition(
        name=SEED_BASE_URL,
        type=str,
        default="https://{provider}.example/{region}",
        description="the base URL the seed gives each deployment it makes, "
        "with {provider} and {region} filled in",
    )
)

# ── Bounds ───────────────────────────────────────────────────────────────────

MAX_UPSTREAM_BODY = 16 * 1024 * 1024
"""The largest non-streamed upstream answer the gateway reads."""

MAX_UPSTREAM_STREAM = 256 * 1024 * 1024
"""The most bytes one streamed upstream answer may carry."""

MAX_SSE_EVENT = 1024 * 1024
"""The longest one SSE event of an upstream stream may be."""

LINE_LIMIT = 64 * 1024
"""The longest line (status, header, chunk size) the upstream reader buffers."""

TOKENS_MAX = 10**9
"""The largest token count an upstream usage may state."""

MAX_MESSAGES = 4096
"""The most messages one call may carry."""

DECLARED_BYTES_PER_TOKEN = 4
"""How many bytes of the request body the gateway declares as one input
token at accept (a bound for routing and quotas; the trailer's measured
``tokens_in`` is what is billed)."""

_ERROR_EXCERPT = 300

CHAT_PATH = "/chat/completions"
REQUEST_HEADER = "X-Marketplace-Request"
PROVIDER_HEADER = "X-Marketplace-Provider"

# OpenAI request keys that are parameters a deployment declares it supports
# (the attribute registry's parameter codes), sent as ``used_parameters``.
_PARAMETER_KEYS: frozenset[str] = frozenset(
    {
        "tools",
        "tool_choice",
        "response_format",
        "logprobs",
        "seed",
        "stop",
        "temperature",
    }
)
# Keys the gateway reads and never forwards as they came.
_GATEWAY_KEYS: frozenset[str] = frozenset({"provider", "model"})
_FALLBACK_ERRORS: frozenset[ErrorClass] = frozenset(
    {
        ErrorClass.CONNECT,
        ErrorClass.TLS,
        ErrorClass.TIMEOUT_FIRST_BYTE,
        ErrorClass.UPSTREAM_429,
        ErrorClass.UPSTREAM_5XX,
    }
)
_CLIENT_STATUS_FOR_UPSTREAM_4XX: frozenset[int] = frozenset({400, 422})
_FALLBACK_REFUSALS = (
    FallbackRefused,
    QuotaExhausted,
    NoContract,
    UnratableSale,
    RoutingPolicyRefused,
    RequestClosed,
    MarketNotFound,
)

_USAGE_REFUSALS = (UsageRefused, UsageConflict, UnitError)
"""What the ingest refuses an upstream's usage by — a malformed or
contradictory trailer (the attempt's timing block included), or one a replay
contradicts: the request is failed ``usage_refused`` at once."""


# ── The call ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ChatCall:
    """An OpenAI chat-completions body as the gateway reads it: what accept
    is told (the catalog model, tier, declared input and output, the
    request's own policy and the parameters the body uses), whether it
    streams and the client asked for the usage chunk, and the body the
    upstream is sent (the gateway's own keys dropped)."""

    model: str
    tier: str
    stream: bool
    include_usage: bool
    tokens_in: int
    max_tokens_out: int
    provider: dict[str, JSONValue] | None
    used_parameters: tuple[str, ...]
    forward: dict[str, JSONValue]


def _refuse(field: str, message: str) -> HTTPException:
    return HTTPException(400, f"{field}: {message}", errors={field: [message]})


def _whole(raw: dict[str, JSONValue], key: str, hi: int) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= hi:
        raise _refuse(key, f"a whole number from 0 to {hi}")
    return value


def parse_chat(raw: JSONValue, body_bytes: int) -> ChatCall:
    """``raw`` (the parsed body, ``body_bytes`` long) as a :class:`ChatCall`,
    or a 400 naming the field."""
    if not isinstance(raw, dict):
        raise HTTPException(400, "the body is a JSON object")
    model = raw.get("model")
    if not isinstance(model, str) or not 1 <= len(model) <= 200:
        raise _refuse("model", "a catalog model's slug, 1 to 200 characters")
    messages = raw.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES:
        raise _refuse("messages", f"a list of 1 to {MAX_MESSAGES} messages")
    if not all(isinstance(m, dict) for m in messages):
        raise _refuse("messages", "every message is an object")
    stream = raw.get("stream", False)
    if type(stream) is not bool:
        raise _refuse("stream", "true or false")
    include_usage = False
    options = raw.get("stream_options")
    if options is not None:
        if not isinstance(options, dict):
            raise _refuse("stream_options", "an object")
        asked = options.get("include_usage", False)
        if type(asked) is not bool:
            raise _refuse("stream_options.include_usage", "true or false")
        include_usage = asked
    tier = raw.get("service_tier")
    if tier is None or tier in ("auto", "default"):
        tier = "standard"
    elif not isinstance(tier, str) or not 1 <= len(tier) <= 32:
        raise _refuse("service_tier", "a service tier's code")
    completion = _whole(raw, "max_completion_tokens", 10_000_000)
    legacy = _whole(raw, "max_tokens", 10_000_000)
    most_out = completion if completion is not None else legacy
    provider = raw.get("provider")
    if provider is not None and not isinstance(provider, dict):
        raise _refuse("provider", "a routing policy object")
    used = sorted(key for key in raw if key in _PARAMETER_KEYS)
    response_format = raw.get("response_format")
    if (
        isinstance(response_format, dict)
        and response_format.get("type") == "json_schema"
    ):
        used.append("json_schema")
    forward = {k: v for k, v in raw.items() if k not in _GATEWAY_KEYS}
    return ChatCall(
        model=model,
        tier=tier,
        stream=stream,
        include_usage=include_usage,
        tokens_in=-(-body_bytes // DECLARED_BYTES_PER_TOKEN),
        max_tokens_out=0 if most_out is None else most_out,
        provider=provider,
        used_parameters=tuple(used[:USED_PARAMETERS_MAX]),
        forward=forward,
    )


def order_of(call: ChatCall, client_app: str, referer: str) -> RequestOrder:
    """What accept is asked for ``call``."""
    return RequestOrder(
        model=call.model,
        mode="realtime",
        tier=call.tier,
        tokens_in=call.tokens_in,
        max_tokens_out=call.max_tokens_out,
        client_app=client_app,
        referer=referer,
        provider=None if call.provider is None else parse_policy(call.provider),
        used_parameters=call.used_parameters,
    )


# ── Marks ────────────────────────────────────────────────────────────────────


def _us(later: int | None, earlier: int) -> int | None:
    return None if later is None else (later - earlier) // 1000


@dataclass(slots=True, init=False)
class Marks:
    """One attempt's marks on the one monotonic clock (``monotonic_ns``) and
    its inter-token gaps (a histogram bounded whatever the stream's length).
    ``recv`` is when the gateway held the whole client request; ``accept``
    when the route that dispatched this attempt was chosen (accept, or the
    fallback that made this request)."""

    recv: int
    accept: int
    dispatch: int
    headers: int | None
    first_any: int | None
    first_content: int | None
    last: int | None
    done: int | None
    prev_token: int | None
    itl: ExpHistogram | None

    def __init__(self, recv: int, accept: int, dispatch: int) -> None:
        self.recv = recv
        self.accept = accept
        self.dispatch = dispatch
        self.headers = None
        self.first_any = None
        self.first_content = None
        self.last = None
        self.done = None
        self.prev_token = None
        self.itl = None

    def token(self, now: int, content: bool) -> None:
        """A delta carrying generated tokens was observed at ``now``
        (``content``: content or a tool call, else reasoning).

        ``now`` is when the relay read the upstream piece carrying the delta,
        and the relay reads the next piece only once the previous event has
        been handed on. So every mark is at or after the moment the provider
        sent the token (a floor measured from dispatch holds under any load),
        and the first mark is prompt; a later mark trails its arrival by
        whatever the relay was still doing, and every delta of one piece shares
        one mark — the gaps are the spacing the gateway observed, which under a
        loaded relay is smaller or larger than the provider's."""
        if self.first_any is None:
            self.first_any = now
        if content and self.first_content is None:
            self.first_content = now
        previous = self.prev_token
        if previous is not None:
            itl = self.itl
            if itl is None:
                itl = self.itl = ExpHistogram(LATENCY_US)
            gap = (now - previous) // 1000
            itl.add(max(0, gap))
        self.prev_token = now
        self.last = now

    def fields(
        self,
        attempt_no: int,
        outcome: AttemptOutcome,
        error: ErrorClass,
        upstream_status: int | None,
        streamed: bool,
        *,
        client_cancelled: bool = False,
    ) -> AttemptFields:
        """The attempt's timing block, as a router sends it."""
        dispatch = self.dispatch
        itl = self.itl
        return AttemptFields(
            attempt_no,
            outcome.value,
            (dispatch - self.recv) // 1000,
            (self.accept - self.recv) // 1000,
            error.value,
            upstream_status,
            streamed,
            _us(self.headers, dispatch),
            _us(self.first_any, dispatch) if streamed else None,
            _us(self.first_content, dispatch) if streamed else None,
            _us(self.last, dispatch) if outcome is AttemptOutcome.SUCCEEDED else None,
            _us(self.done, self.recv),
            client_cancelled,
            None
            if itl is None or not streamed
            else b64encode(itl.encode()).decode("ascii"),
            None,
        )

    def report(
        self,
        attempt_no: int,
        outcome: AttemptOutcome,
        error: ErrorClass,
        upstream_status: int | None,
        streamed: bool,
        *,
        client_cancelled: bool = False,
    ) -> AttemptReport:
        """The timing block validated by the one validator."""
        return attempt_report(
            self.fields(
                attempt_no,
                outcome,
                error,
                upstream_status,
                streamed,
                client_cancelled=client_cancelled,
            )
        )


# ── Usage ────────────────────────────────────────────────────────────────────


class UpstreamFailed(Exception):
    """An attempt that did not produce an answer: how it ended (outcome and
    error class), the upstream status when there was one and what went
    wrong."""

    def __init__(
        self,
        outcome: AttemptOutcome,
        error: ErrorClass,
        detail: str,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.outcome = outcome
        self.error = error
        self.detail = detail
        self.upstream_status = upstream_status


def _broken(detail: str) -> UpstreamFailed:
    return UpstreamFailed(AttemptOutcome.FAILED, ErrorClass.STREAM_BROKEN, detail)


def _count(parent: JSONValue, key: str) -> int:
    if not isinstance(parent, dict):
        return 0
    value = parent.get(key, 0)
    if value is None:
        return 0
    if type(value) is not int or not 0 <= value <= TOKENS_MAX:
        raise _broken(f"the upstream usage's {key} is not a token count")
    return value


@dataclass(frozen=True, slots=True)
class UpstreamUsage:
    """What the upstream said the call used, in OpenAI's terms."""

    prompt: int
    completion: int
    reasoning: int
    cached: int
    cache_write: int

    def metrics(self) -> dict[str, int]:
        """The usage as the metric catalog's quantities — every part stated
        with its sum, so a card pricing parts apart is never handed a sum
        alone."""
        uncached = self.prompt - self.cached - self.cache_write
        content = self.completion - self.reasoning
        if uncached < 0:
            raise _broken(
                f"the upstream says {self.cached} cached and {self.cache_write} "
                f"cache-written input tokens of {self.prompt}"
            )
        if content < 0:
            raise _broken(
                f"the upstream says {self.reasoning} reasoning tokens of "
                f"{self.completion} completion tokens"
            )
        return {
            "tokens_in": self.prompt,
            "uncached_tokens_in": uncached,
            "cached_tokens_in": self.cached,
            "cache_write_tokens_in": self.cache_write,
            "tokens_out": self.completion,
            "content_tokens_out": content,
            "reasoning_tokens": self.reasoning,
        }


def upstream_usage(raw: JSONValue) -> UpstreamUsage:
    """An OpenAI ``usage`` object as :class:`UpstreamUsage`, or the attempt's
    failure naming what is wrong with it."""
    if not isinstance(raw, dict):
        raise _broken("the upstream answer carries no usage")
    prompt_details = raw.get("prompt_tokens_details")
    completion_details = raw.get("completion_tokens_details")
    return UpstreamUsage(
        prompt=_count(raw, "prompt_tokens"),
        completion=_count(raw, "completion_tokens"),
        reasoning=_count(completion_details, "reasoning_tokens"),
        cached=_count(prompt_details, "cached_tokens"),
        cache_write=_count(prompt_details, "cache_write_tokens"),
    )


def _whole_of(quantities: Mapping[str, Decimal], code: str) -> int:
    value = quantities.get(code)
    return 0 if value is None else int(value)


def openai_usage(quantities: Mapping[str, Decimal]) -> dict[str, JSONValue]:
    """OpenAI's ``usage`` from the quantities the ingest took (catalog codes,
    canonical units — tokens are whole)."""
    prompt = _whole_of(quantities, "tokens_in")
    completion = _whole_of(quantities, "tokens_out")
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {
            "cached_tokens": _whole_of(quantities, "cached_tokens_in")
        },
        "completion_tokens_details": {
            "reasoning_tokens": _whole_of(quantities, "reasoning_tokens")
        },
    }


def _answer_finish(choices: JSONValue) -> str | None:
    """A non-streamed answer's finish reason: its first choice's."""
    if type(choices) is not list or not choices:
        return None
    first = choices[0]
    if type(first) is not dict:
        return None
    reason = first.get("finish_reason")
    return reason if type(reason) is str else None


def _finish_facts(finish: str | None) -> dict[str, str]:
    if finish is None or not 1 <= len(finish) <= 32 or not finish.isascii():
        return {}
    return {"finish_reason": finish}


# ── The stream ───────────────────────────────────────────────────────────────


@dataclass(slots=True, init=False)
class SseReader:
    """Server-sent events out of upstream bytes: fed as they arrive, it
    answers each complete event's ``data`` (its ``data:`` lines joined;
    comments and other fields ignored), holding at most
    :data:`MAX_SSE_EVENT` bytes of an unfinished one. Lines are cut by the
    C-level split of what arrived onto the unfinished line before it — one
    copy of the tail per read, never a copy per line."""

    pending: bytes
    data: list[str]
    held: int

    def __init__(self) -> None:
        self.pending = b""
        self.data = []
        self.held = 0

    def feed(self, raw: bytes) -> list[str]:
        """The events ``raw`` completed, in order."""
        pending = self.pending
        lines = (pending + raw if pending else raw).split(b"\n")
        self.pending = lines.pop()
        events: list[str] = []
        data = self.data
        for line in lines:
            if line.endswith(b"\r"):
                line = line[:-1]
            if not line:
                if data:
                    events.append(data[0] if len(data) == 1 else "\n".join(data))
                    data = self.data = []
                    self.held = 0
                continue
            if line.startswith(b"data:"):
                value = line[6:] if line.startswith(b"data: ") else line[5:]
                data.append(value.decode("utf-8", errors="replace"))
                self.held += len(value)
        if len(self.pending) + self.held > MAX_SSE_EVENT:
            raise _broken(f"an upstream event is longer than {MAX_SSE_EVENT} bytes")
        return events


@dataclass(slots=True, init=False)
class Delta:
    """What one upstream chunk says: whether it carries generated tokens
    (content or a tool call; reasoning), its finish reason, its usage,
    whether it is relayed to the client (a chunk with choices) and the chunk
    itself (what our usage chunk reads ``id`` and ``created`` from). Built
    per upstream event, so the constructor is written."""

    content: bool
    reasoning: bool
    finish: str | None
    usage: JSONValue
    relay: bool
    chunk: dict[str, JSONValue]

    def __init__(
        self,
        content: bool,
        reasoning: bool,
        finish: str | None,
        usage: JSONValue,
        relay: bool,
        chunk: dict[str, JSONValue],
    ) -> None:
        self.content = content
        self.reasoning = reasoning
        self.finish = finish
        self.usage = usage
        self.relay = relay
        self.chunk = chunk


def read_delta(data: str) -> Delta:
    """One upstream event's ``data`` as a :class:`Delta`, or the attempt's
    failure when it is not a chunk (or is an upstream error)."""
    try:
        chunk = fast_json_loads(data)
    except ValueError:
        raise _broken("an upstream event is not JSON") from None
    if type(chunk) is not dict:
        raise _broken("an upstream event is not a chunk object")
    if "error" in chunk:
        raise _broken(f"the upstream sent an error: {str(chunk['error'])[:200]}")
    usage = chunk.get("usage")
    choices = chunk.get("choices")
    if type(choices) is not list or not choices:
        return Delta(False, False, None, usage, False, chunk)
    first = choices[0]
    if type(first) is not dict:
        raise _broken("an upstream choice is not an object")
    delta = first.get("delta")
    content = reasoning = False
    if type(delta) is dict:
        text = delta.get("content")
        if type(text) is str and text:
            content = True
        else:
            calls = delta.get("tool_calls")
            content = type(calls) is list and calls != []
            if not content:
                thought = delta.get("reasoning")
                if thought is None:
                    thought = delta.get("reasoning_content")
                reasoning = type(thought) is str and thought != ""
    finish = first.get("finish_reason")
    return Delta(
        content,
        reasoning,
        finish if type(finish) is str else None,
        usage,
        True,
        chunk,
    )


def chunk_identity(chunk: dict[str, JSONValue]) -> tuple[str | None, int | None]:
    """A chunk's ``id`` (bounded) and ``created``, when they are what they
    should be."""
    ident = chunk.get("id")
    created = chunk.get("created")
    return (
        ident if type(ident) is str and len(ident) <= 128 else None,
        created if type(created) is int else None,
    )


# ── Upstream HTTP ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Deadlines:
    """One attempt's bounds, in seconds."""

    connect: float
    first_byte: float
    total: float

    @classmethod
    def from_settings(cls) -> Deadlines:
        return cls(
            get_setting(CONNECT_TIMEOUT_MS) / 1000,
            get_setting(FIRST_BYTE_TIMEOUT_MS) / 1000,
            get_setting(TOTAL_TIMEOUT_MS) / 1000,
        )


def target_policy() -> TargetPolicy:
    """The addresses the gateway may dial: public ones, and the development
    networks the settings let through."""
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


@dataclass(slots=True)
class Upstream:
    """An upstream answer whose head has arrived: the connection, the head
    and the attempt's total deadline (monotonic seconds)."""

    pinned: PinnedConnection
    head: ResponseHead
    deadline: float

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise UpstreamFailed(
                AttemptOutcome.TIMED_OUT,
                ErrorClass.TIMEOUT_TOTAL,
                "the upstream answer ran past the gateway's total deadline",
                self.head.status,
            )
        return left

    async def _read(self, awaitable: Awaitable[bytes]) -> bytes:
        try:
            async with asyncio.timeout(self.remaining()):
                return await awaitable
        except TimeoutError:
            raise UpstreamFailed(
                AttemptOutcome.TIMED_OUT,
                ErrorClass.TIMEOUT_TOTAL,
                "the upstream answer ran past the gateway's total deadline",
                self.head.status,
            ) from None
        except asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError:
            raise _broken("the upstream connection broke mid-answer") from None

    async def pieces(self, limit: int) -> AsyncIterator[bytes]:
        """The body's bytes as they arrive (chunked, sized or to the close),
        at most ``limit`` in all — the platform's one bounded body reader
        (:func:`hyperdjango.outbound.body_pieces`), each read under this
        attempt's total deadline."""
        pieces = body_pieces(self.pinned.reader, self.head, limit, self._read)
        try:
            async for piece in pieces:
                yield piece
        except BodyBroken as exc:
            raise _broken(f"the upstream answer: {exc}") from None
        finally:
            await pieces.aclose()

    async def close(self) -> None:
        """Close the connection now — the transport's socket is released
        only when its loop runs, so the close is waited for (bounded)."""
        writer = self.pinned.writer
        writer.close()
        try:
            async with asyncio.timeout(1.0):
                await writer.wait_closed()
        except TimeoutError, OSError, ssl.SSLError:
            return


def _upstream_request(
    host_header: str,
    target: str,
    body: bytes,
    uid: str,
    attempt_no: int,
    stream: bool,
    hop: OutboundHop | None,
) -> bytes:
    """The request line, headers and body of one attempt — to a peer router
    with its key and the IRX hop headers
    (:mod:`services.marketplace.federation.forwarding`)."""
    key = (
        f"mkt:{uid}:{attempt_no}"
        if hop is None
        else f"irx:{hop.ours}:{uid}:{attempt_no}"
    )
    extra = (
        ""
        if hop is None
        else "".join(
            f"{checked_header(name, value)}\r\n"
            for name, value in (("Authorization", hop.authorization), *hop.headers)
        )
    )
    head = (
        f"POST {target} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "Content-Type: application/json\r\n"
        f"Accept: {'text/event-stream' if stream else 'application/json'}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Idempotency-Key: {key}\r\n"
        f"{REQUEST_HEADER}: {uid}\r\n"
        f"{extra}"
        "User-Agent: hyperdjango-marketplace-gateway/1\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


async def _excerpt(upstream: Upstream) -> str:
    """The first bytes of an upstream error answer, printable (bounded)."""
    raw = b""
    pieces = upstream.pieces(MAX_UPSTREAM_BODY)
    try:
        async for piece in pieces:
            raw += piece
            if len(raw) >= _ERROR_EXCERPT:
                break
    except UpstreamFailed:
        pass
    finally:
        await pieces.aclose()
    text = raw[:_ERROR_EXCERPT].decode("utf-8", errors="replace")
    return "".join(c if c.isprintable() else " " for c in text)


async def open_upstream(
    base_url: str,
    body: bytes,
    *,
    uid: str,
    attempt_no: int,
    stream: bool,
    marks: Marks,
    deadlines: Deadlines,
    hop: OutboundHop | None = None,
) -> Upstream:
    """Dial ``base_url``'s chat endpoint through the SSRF-pinned connect and
    read the answer's head; ``marks.dispatch`` is set when the dial starts
    and ``marks.headers`` when the head is in. A 2xx answer is returned open;
    anything else is :class:`UpstreamFailed` (the connection closed)."""
    url = base_url.rstrip("/") + CHAT_PATH
    marks.dispatch = time.monotonic_ns()
    if hop is not None and hop.deadline is not None:
        # A peer hop is due at the deadline it states, whatever a quote for
        # its lock took before the dial: every wait ends there.
        left = max(0.0, (hop.deadline - utc_now()).total_seconds())
        deadlines = replace(
            deadlines,
            connect=min(deadlines.connect, left),
            total=min(deadlines.total, left),
            first_byte=min(deadlines.first_byte, left),
        )
    total_deadline = time.monotonic() + deadlines.total
    try:
        async with asyncio.timeout(deadlines.connect):
            target = await resolve_target(url, policy=target_policy())
            pinned = await connect_pinned(target, limit=LINE_LIMIT)
    except (WebhookTargetRefused, WebhookTargetUnresolved) as exc:
        raise UpstreamFailed(
            AttemptOutcome.FAILED, ErrorClass.CONNECT, f"the deployment: {exc}"
        ) from None
    except TimeoutError:
        raise UpstreamFailed(
            AttemptOutcome.TIMED_OUT,
            ErrorClass.TIMEOUT_FIRST_BYTE,
            "the deployment did not accept a connection in time",
        ) from None
    except ssl.SSLError as exc:
        raise UpstreamFailed(
            AttemptOutcome.FAILED, ErrorClass.TLS, f"TLS with the deployment: {exc}"
        ) from None
    except OSError as exc:
        raise UpstreamFailed(
            AttemptOutcome.FAILED,
            ErrorClass.CONNECT,
            f"the deployment refused the connection: {exc.strerror or exc}",
        ) from None
    try:
        async with asyncio.timeout(deadlines.first_byte):
            pinned.writer.write(
                _upstream_request(
                    target.host_header,
                    target.request_target,
                    body,
                    uid,
                    attempt_no,
                    stream,
                    hop,
                )
            )
            await pinned.writer.drain()
            head = await read_response_head(pinned.reader)
    except TimeoutError:
        await Upstream(pinned, ResponseHead(0, None, False), total_deadline).close()
        raise UpstreamFailed(
            AttemptOutcome.TIMED_OUT,
            ErrorClass.TIMEOUT_FIRST_BYTE,
            "the deployment did not answer in time",
        ) from None
    except (MalformedResponse, OSError) as exc:
        await Upstream(pinned, ResponseHead(0, None, False), total_deadline).close()
        raise UpstreamFailed(
            AttemptOutcome.FAILED,
            ErrorClass.CONNECT,
            f"the deployment's answer is not HTTP: {exc}",
        ) from None
    marks.headers = time.monotonic_ns()
    upstream = Upstream(pinned, head, total_deadline)
    status = head.status
    if 200 <= status < 300:
        return upstream
    excerpt = await _excerpt(upstream)
    await upstream.close()
    if status == 429:
        error = ErrorClass.UPSTREAM_429
    elif status >= 500:
        error = ErrorClass.UPSTREAM_5XX
    elif status >= 400:
        error = ErrorClass.UPSTREAM_4XX
    else:
        error = ErrorClass.CONNECT
    raise UpstreamFailed(
        AttemptOutcome.FAILED,
        error,
        f"the deployment answered {status}: {excerpt}",
        status,
    )


# ── Where a request is dispatched ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Route:
    """The request being dispatched: its uid, frozen snapshot and provider,
    and where its snapshot says it runs (base URL, upstream model)."""

    uid: str
    snapshot: RequestSnapshot
    provider: str
    base_url: str
    upstream_model: str
    hop: OutboundHop | None = None
    refused: str = ""
    """Why the dispatch may not go (a peer hop refused — its attempt fails
    and falls back), ``""`` when it may."""


async def route_of(
    uid: str,
    snapshot: RequestSnapshot,
    provider: str,
    db: Database,
    *,
    inbound: InboundHop | None = None,
    total: float = 0.0,
) -> Route:
    """Where request ``uid`` runs: its snapshot's deployment, or its
    listing's one deployment when the offer named none (an empty base URL
    when there is none to dial — the attempt's connect failure); to a peer
    router, the hop it is dispatched with (``inbound`` the hop it arrived
    by, ``total`` the attempt's total deadline in seconds)."""
    listing = await Listing.objects.using(db).filter(id=snapshot.listing_id).first()
    deployment: Deployment | None = None
    if snapshot.deployment_id is not None:
        deployment = (
            await Deployment.objects.using(db).filter(id=snapshot.deployment_id).first()
        )
    else:
        found = (
            await Deployment.objects.using(db)
            .filter(listing_id=snapshot.listing_id)
            .limit(2)
            .all()
        )
        if len(found) == 1:
            deployment = found[0]
    model = await CatalogModel.objects.using(db).filter(id=snapshot.model_id).first()
    upstream_model = (
        listing.provider_ref
        if listing is not None and listing.provider_ref
        else ("" if model is None else model.slug)
    )
    try:
        hop = await outbound_hop(snapshot, uid, inbound, total, utc_now(), db)
    except HopRefused as exc:
        return Route(uid, snapshot, provider, "", upstream_model, None, str(exc))
    return Route(
        uid,
        snapshot,
        provider,
        "" if deployment is None else deployment.base_url,
        upstream_model,
        hop,
    )


# ── The gateway ──────────────────────────────────────────────────────────────


async def _give_up(route: Route, outcome: AttemptOutcome, db: Database) -> None:
    """An attempt dispatched to a peer router that timed out or whose client
    left: cancel it at the peer too (best effort — the peer may still be
    generating; :func:`~services.marketplace.federation.forwarding.
    send_cancel`)."""
    if route.hop is not None and outcome in (
        AttemptOutcome.TIMED_OUT,
        AttemptOutcome.CANCELLED,
    ):
        await send_cancel(route.hop, route.uid, db)


@dataclass(frozen=True, slots=True)
class Failure:
    """A pre-first-byte attempt that failed: its number, provider and how."""

    attempt_no: int
    provider: str
    error: ErrorClass
    upstream_status: int | None
    detail: str

    def label(self) -> str:
        status = "" if self.upstream_status is None else f" {self.upstream_status}"
        return f"{self.attempt_no} {self.provider} {self.error.value}{status}"


def _failed_answer(
    failures: list[Failure], refusal: str, headers: dict[str, str] | None = None
) -> Response:
    """The client's answer when no attempt produced one: 400 when the last
    provider refused THIS body (400/422), 504 when it timed out, else 502 —
    the unified body naming every attempt (``headers``: the request and
    provider it failed on, when the upstream answered)."""
    last = failures[-1]
    if (
        last.error is ErrorClass.UPSTREAM_4XX
        and last.upstream_status in _CLIENT_STATUS_FOR_UPSTREAM_4XX
    ):
        status = 400
    elif last.error in (ErrorClass.TIMEOUT_FIRST_BYTE, ErrorClass.TIMEOUT_TOTAL):
        status = 504
    else:
        status = 502
    detail = (
        last.detail
        if last.error is ErrorClass.USAGE_REFUSED
        else f"no provider answered: {last.detail}"
    )
    if refusal:
        detail = f"{detail}; no fallback: {refusal}"
    errors: dict[str, JSONValue] = {"attempts": [f.label() for f in failures]}
    return Response.error(status, detail[:1000], errors=errors, headers=headers)


async def usage_refused(
    route: Route,
    marks: Marks,
    attempt_no: int,
    upstream_status: int | None,
    streamed: bool,
    refused: Exception,
    db: Database,
) -> Failure:
    """The upstream answered and the ingest refused the usage it reported:
    fail the request now as ``usage_refused`` (its place in flight freed,
    billed nothing), with the failed attempt's timing and the refusal logged
    — never left in flight for the answer deadline's timeout job. The
    failure the client is answered with."""
    detail = f"the upstream's usage was refused: {refused}"
    logger.warning(
        "gateway: the usage of {uid} was refused, the request fails: {exc}",
        uid=route.uid,
        exc=refused,
    )
    if marks.done is None:
        marks.done = time.monotonic_ns()
    timing = marks.report(
        attempt_no,
        AttemptOutcome.FAILED,
        ErrorClass.USAGE_REFUSED,
        upstream_status,
        streamed,
    )
    try:
        await report_failure(route.uid, ErrorClass.USAGE_REFUSED, timing, db=db)
    except (RequestClosed, MarketNotFound) as exc:
        logger.warning(
            "gateway: failure of {uid} not taken: {exc}", uid=route.uid, exc=exc
        )
    return Failure(
        attempt_no, route.provider, ErrorClass.USAGE_REFUSED, upstream_status, detail
    )


@dataclass(frozen=True, slots=True)
class Gateway:
    """The gateway as installed: the rater's enqueue (what an ingest
    schedules)."""

    enqueue_rating: Callable[[int], Awaitable[None]]
    ingest_receipt: Ingest

    async def _signed(
        self,
        inbound: InboundHop | None,
        route: Route,
        metrics: Mapping[str, int],
        facts: Mapping[str, str],
        marks: Marks,
        db: Database,
    ) -> str:
        """Serving a peer's forwarded request: the receipt of the usage just
        taken (``""`` otherwise) — with how long this router took, from
        holding the request to its last byte, so the peer can read what the
        hop added — and the peer's numbers recorded."""
        if inbound is None:
            return ""
        stated = dict(facts)
        if marks.last is not None:
            stated[SERVED_FACT] = str(max(0, (marks.last - marks.recv) // 1_000))
        token = await sign_receipt(
            inbound, route.uid, metrics, stated, "provisional", db
        )
        if token:
            await receipt_sent(
                inbound.peer.id, inbound.idempotency_key, usage_digest(metrics), db
            )
        return token

    async def _received(self, route: Route, token: JSONValue, db: Database) -> None:
        """Relaying a peer's answer: take the receipt it carried. The answer
        was already reported (billed): nothing the receipt raises may fail
        it — it is counted and logged, and the final receipt the peer pushes
        (or the statement) settles what this one did not."""
        if route.hop is None or not isinstance(token, str):
            return
        try:
            peer = (
                await PeerRouter.objects.using(db).filter(id=route.hop.peer_id).first()
            )
            if peer is not None:
                await take_receipt(peer, route.uid, token, self.ingest_receipt, db)
        except Exception as exc:  # noqa: BLE001  # blind-except: never fails a billed answer
            IRX_RECEIPTS.inc_tuple(("taken", "failed"))
            logger.warning(
                "irx: the receipt relayed with {uid} was not taken: {kind}: {why}",
                uid=route.uid,
                kind=type(exc).__name__,
                why=str(exc)[:200],
            )

    async def chat(
        self,
        call: ChatCall,
        *,
        org_id: int,
        user_id: int | None,
        key_id: int | None,
        client_app: str,
        referer: str,
        received: int,
        db: Database,
        inbound: InboundHop | None = None,
        pinned_offer: int | None = None,
    ) -> Response:
        """Accept, dispatch (falling back before the first byte), relay and
        report one call (module docstring) — a peer router's (``inbound``)
        pinned to its offer, served here when it has no hop left, due by
        its deadline; a synthetic probe's pinned to the offer it measures
        (``pinned_offer``)."""
        order = order_of(call, client_app, referer)
        if pinned_offer is not None:
            order = replace(order, pinned_offer=pinned_offer)
        deadlines = Deadlines.from_settings()
        if inbound is not None:
            order = replace(
                order,
                pinned_offer=inbound.offer_id,
                local_only=inbound.hop_limit == 0,
                price_lock=inbound.price_lock,
            )
            # The arrived deadline bounds every wait of the dispatch: the
            # first byte too, or a transit would wait its own first-byte
            # window on a stalled origin long after the request is dead
            # upstream.
            total = inbound.total_seconds(deadlines.total, utc_now())
            deadlines = replace(
                deadlines, total=total, first_byte=min(deadlines.first_byte, total)
            )
        try:
            accepted = await accept_request(
                order,
                org_id=org_id,
                user_id=user_id,
                key_id=key_id,
                db=db,
            )
        except Exception:
            # blind-except: whatever refused the accept, the peer's key
            # generated nothing and is freed for its retry; the refusal
            # itself propagates unchanged.
            if inbound is not None:
                await released(inbound, db)
            raise
        if inbound is not None:
            await took(inbound, accepted.request.uid, db)
        route = await route_of(
            accepted.request.uid,
            accepted.snapshot,
            accepted.provider.slug,
            db,
            inbound=inbound,
            total=deadlines.total,
        )
        accepted_monotonic_ns = time.monotonic_ns()
        failures: list[Failure] = []
        for attempt_no in range(1, MAX_ATTEMPT_NO + 1):
            marks = Marks(received, accepted_monotonic_ns, accepted_monotonic_ns)
            forward = dict(call.forward)
            forward["model"] = route.upstream_model
            if call.stream:
                options = forward.get("stream_options")
                merged = dict(options) if isinstance(options, dict) else {}
                merged["include_usage"] = True
                forward["stream_options"] = merged
            raw = fast_json_dumps(forward)
            body = raw if isinstance(raw, bytes) else raw.encode("utf-8")
            try:
                if route.refused:
                    marks.dispatch = time.monotonic_ns()
                    raise UpstreamFailed(
                        AttemptOutcome.FAILED, ErrorClass.CONNECT, route.refused
                    )
                if not route.base_url:
                    marks.dispatch = time.monotonic_ns()
                    raise UpstreamFailed(
                        AttemptOutcome.FAILED,
                        ErrorClass.CONNECT,
                        "the offer's deployment has no base URL to dial",
                    )
                upstream = await open_upstream(
                    route.base_url,
                    body,
                    uid=route.uid,
                    attempt_no=attempt_no,
                    stream=call.stream,
                    marks=marks,
                    deadlines=deadlines,
                    hop=route.hop,
                )
            except UpstreamFailed as failed:
                await _give_up(route, failed.outcome, db)
                failures.append(
                    Failure(
                        attempt_no,
                        route.provider,
                        failed.error,
                        failed.upstream_status,
                        failed.detail,
                    )
                )
                timing = marks.report(
                    attempt_no,
                    failed.outcome,
                    failed.error,
                    failed.upstream_status,
                    call.stream,
                )
                if failed.error not in _FALLBACK_ERRORS:
                    await report_failure(route.uid, timing.error_class, timing, db=db)
                    return _failed_answer(failures, "")
                if attempt_no == MAX_ATTEMPT_NO:
                    # The attempt number is bounded (the timing block's
                    # ``attempt_no``): the last one fails its request rather
                    # than open one no attempt would dispatch.
                    await report_failure(route.uid, timing.error_class, timing, db=db)
                    return _failed_answer(
                        failures, f"{MAX_ATTEMPT_NO} attempts made, the most a call has"
                    )
                try:
                    fell = await fall_back(route.uid, db=db)
                except _FALLBACK_REFUSALS as refused:
                    await report_failure(route.uid, timing.error_class, timing, db=db)
                    return _failed_answer(failures, str(refused))
                await report_attempt(route.uid, timing, db)
                if inbound is not None:
                    await took(inbound, fell.request.uid, db)
                accepted_monotonic_ns = time.monotonic_ns()
                route = await route_of(
                    fell.request.uid,
                    fell.snapshot,
                    fell.provider,
                    db,
                    inbound=inbound,
                    total=deadlines.total,
                )
                continue
            headers = {REQUEST_HEADER: route.uid, PROVIDER_HEADER: route.provider}
            if call.stream:
                # The relay owns the upstream and the request from here: the
                # platform closes it (aclose) on every way out, a stream it
                # never started included.
                relay = Relay(
                    self, route, call, upstream, marks, attempt_no, db, inbound
                )
                return Response.sse(relay, headers=headers)
            return await self._answer(
                route, call, upstream, marks, attempt_no, db, inbound
            )
        raise RuntimeError("the attempt loop answers by its last attempt")

    async def _answer(
        self,
        route: Route,
        call: ChatCall,
        upstream: Upstream,
        marks: Marks,
        attempt_no: int,
        db: Database,
        inbound: InboundHop | None = None,
    ) -> Response:
        """A non-streamed answer: read, report, relay with our usage — a
        peer's receipt taken from it, ours added for a peer we serve."""
        headers = {REQUEST_HEADER: route.uid, PROVIDER_HEADER: route.provider}
        try:
            raw = b""
            pieces = upstream.pieces(MAX_UPSTREAM_BODY)
            try:
                async for piece in pieces:
                    raw += piece
            finally:
                await pieces.aclose()
            marks.last = time.monotonic_ns()
            try:
                answer = fast_json_loads(raw)
            except ValueError:
                raise _broken("the upstream answer is not JSON") from None
            if not isinstance(answer, dict):
                raise _broken("the upstream answer is not an object")
            used = upstream_usage(answer.get("usage"))
            finish = _answer_finish(answer.get("choices"))
            metrics = used.metrics()
        except UpstreamFailed as failed:
            await upstream.close()
            await _give_up(route, failed.outcome, db)
            marks.done = time.monotonic_ns()
            timing = marks.report(
                attempt_no,
                failed.outcome,
                failed.error,
                upstream.head.status,
                False,
            )
            await report_failure(route.uid, timing.error_class, timing, db=db)
            failure = Failure(
                attempt_no,
                route.provider,
                failed.error,
                upstream.head.status,
                failed.detail,
            )
            return _failed_answer([failure], "", headers)
        await upstream.close()
        marks.done = time.monotonic_ns()
        timing = marks.report(
            attempt_no,
            AttemptOutcome.SUCCEEDED,
            ErrorClass.NONE,
            upstream.head.status,
            False,
        )
        try:
            taken = await report_trailer(
                route.uid,
                UsageReport(
                    source=UsageSource.STREAM_TRAILER,
                    metrics=metrics,
                    facts=_finish_facts(finish),
                ),
                timing,
                enqueue_rating=self.enqueue_rating,
                db=db,
            )
        except _USAGE_REFUSALS as refused:
            failure = await usage_refused(
                route, marks, attempt_no, upstream.head.status, False, refused, db
            )
            return _failed_answer([failure], "", headers)
        await self._received(route, answer.pop(RECEIPT_FIELD, None), db)
        answer["usage"] = openai_usage(taken.ingested.usage)
        answer["model"] = call.model
        answer["provider"] = route.provider
        receipt = await self._signed(
            inbound, route, metrics, _finish_facts(finish), marks, db
        )
        if receipt:
            answer[RECEIPT_FIELD] = receipt
        return Response.json(answer, headers=headers)


@dataclass(slots=True, init=False)
class Relay:
    """One streamed answer being relayed to the client, and the owner of its
    upstream connection and its request until both are released: the
    upstream events passed through as they arrive (the client's SSE ``data``
    payloads — the relay is the async iterator the response streams), the
    marks taken, and — when the stream ends — the trailer reported and our
    usage chunk sent (asked for) before ``[DONE]``.

    :meth:`aclose` is the explicit release, called by the platform on every
    way out of the response (the native chunk loop's close of its pull, the
    SSE wrapper's): idempotent, and it works on a stream never started — an
    async generator closed before its first step runs none of its code, so
    the relay is a class, not a generator. Closed before the stream ended
    (the client went away, or the server never started the stream) it
    closes the upstream and reports the cancel. No finalizer: nothing waits
    for the collector."""

    gateway: Gateway
    route: Route
    call: ChatCall
    upstream: Upstream
    marks: Marks
    attempt_no: int
    db: Database
    inbound: InboundHop | None
    reported: bool
    closed: bool
    _events: AsyncGenerator[str] | None

    def __init__(
        self,
        gateway: Gateway,
        route: Route,
        call: ChatCall,
        upstream: Upstream,
        marks: Marks,
        attempt_no: int,
        db: Database,
        inbound: InboundHop | None = None,
    ) -> None:
        self.gateway = gateway
        self.route = route
        self.call = call
        self.upstream = upstream
        self.marks = marks
        self.attempt_no = attempt_no
        self.db = db
        self.inbound = inbound
        self.reported = False
        self.closed = False
        self._events = None

    def __aiter__(self) -> Relay:
        return self

    async def __anext__(self) -> str:
        if self.closed:
            raise StopAsyncIteration
        events = self._events
        if events is None:
            events = self._events = self.events()
        return await events.__anext__()

    async def aclose(self) -> None:
        """Release the call now (idempotent): stop the upstream read, close
        the upstream connection and — when the stream did not end with its
        trailer or its failure reported — report the cancel with the
        attempt's timing (``client_cancelled``)."""
        if self.closed:
            return
        self.closed = True
        events = self._events
        if events is not None:
            await events.aclose()
        await self.upstream.close()
        if self.reported:
            return
        self.reported = True
        await _give_up(self.route, AttemptOutcome.CANCELLED, self.db)
        marks = self.marks
        marks.done = time.monotonic_ns()
        timing = marks.report(
            self.attempt_no,
            AttemptOutcome.CANCELLED,
            ErrorClass.CLIENT_CANCEL,
            self.upstream.head.status,
            True,
            client_cancelled=True,
        )
        try:
            await report_cancel(self.route.uid, timing, db=self.db)
        except (RequestClosed, MarketNotFound) as exc:
            logger.warning(
                "gateway: cancel of {uid} not taken: {exc}",
                uid=self.route.uid,
                exc=exc,
            )

    async def events(self) -> AsyncGenerator[str]:
        """The client's SSE ``data`` payloads, in order."""
        marks = self.marks
        sse = SseReader()
        usage: JSONValue = None
        finish: str | None = None
        first_id: str | None = None
        created: int | None = None
        receipt: JSONValue = None
        done = False
        pieces = self.upstream.pieces(MAX_UPSTREAM_STREAM)
        try:
            async for piece in pieces:
                now = time.monotonic_ns()
                for data in sse.feed(piece):
                    if data == "[DONE]":
                        done = True
                        break
                    delta = read_delta(data)
                    if RECEIPT_FIELD in delta.chunk:
                        receipt = delta.chunk[RECEIPT_FIELD]
                    if delta.usage is not None:
                        usage = delta.usage
                    if delta.finish is not None:
                        finish = delta.finish
                    if delta.content or delta.reasoning:
                        marks.token(now, delta.content)
                    if delta.relay:
                        if first_id is None:
                            first_id, created = chunk_identity(delta.chunk)
                        yield data
                if done:
                    break
            if usage is None:
                raise _broken("the upstream stream ended without its usage")
            metrics = upstream_usage(usage).metrics()
        except UpstreamFailed as failed:
            await self._failed(failed)
            yield _error_event(failed)
            return
        finally:
            # Closed early (aclose), the upstream read stops here; the relay's
            # aclose then closes the connection and reports the cancel.
            await pieces.aclose()
        await self.upstream.close()
        if marks.last is None:
            marks.last = time.monotonic_ns()
        marks.done = time.monotonic_ns()
        status = self.upstream.head.status
        timing = marks.report(
            self.attempt_no, AttemptOutcome.SUCCEEDED, ErrorClass.NONE, status, True
        )
        self.reported = True
        try:
            taken = await report_trailer(
                self.route.uid,
                UsageReport(
                    source=UsageSource.STREAM_TRAILER,
                    metrics=metrics,
                    facts=_finish_facts(finish),
                ),
                timing,
                enqueue_rating=self.gateway.enqueue_rating,
                db=self.db,
            )
        except _USAGE_REFUSALS as refused:
            # The usage refused mid-stream: the request fails now (never left
            # in flight for the timeout job) and the client is told.
            failure = await usage_refused(
                self.route, marks, self.attempt_no, status, True, refused, self.db
            )
            yield _error_event(
                UpstreamFailed(
                    AttemptOutcome.FAILED, failure.error, failure.detail, status
                )
            )
            return
        if self.call.include_usage:
            final: dict[str, JSONValue] = {
                "id": self.route.uid if first_id is None else first_id,
                "object": "chat.completion.chunk",
                "created": 0 if created is None else created,
                "model": self.call.model,
                "provider": self.route.provider,
                "choices": [],
                "usage": openai_usage(taken.ingested.usage),
            }
            yield _dumps(final)
        await self.gateway._received(self.route, receipt, self.db)
        signed = await self.gateway._signed(
            self.inbound,
            self.route,
            metrics,
            _finish_facts(finish),
            self.marks,
            self.db,
        )
        if signed:
            yield _dumps({RECEIPT_FIELD: signed})
        yield "[DONE]"

    async def _failed(self, failed: UpstreamFailed) -> None:
        """The stream broke after its first byte: the request fails (no
        fallback — a new generation is a new request)."""
        await self.upstream.close()
        await _give_up(self.route, failed.outcome, self.db)
        if self.reported:
            return
        self.reported = True
        self.marks.done = time.monotonic_ns()
        timing = self.marks.report(
            self.attempt_no,
            failed.outcome,
            failed.error,
            self.upstream.head.status,
            True,
        )
        await report_failure(self.route.uid, timing.error_class, timing, db=self.db)


def _dumps(value: JSONValue) -> str:
    raw = fast_json_dumps(value)
    return raw.decode("utf-8") if isinstance(raw, bytes) else raw


def _error_event(failed: UpstreamFailed) -> str:
    """The event that tells a streaming client its answer broke."""
    return _dumps(
        {
            "error": {
                "message": failed.detail[:500],
                "type": "upstream_error",
                "code": failed.error.value,
            }
        }
    )


# ── /v1/models ───────────────────────────────────────────────────────────────


async def models_for(
    org_id: int, key_id: int | None, currency: str, db: Database
) -> list[dict[str, JSONValue]]:
    """The catalog models the organization may buy now in real time, in
    ``currency``: each model with a candidate the accept pipeline would
    route to (its routing policy, the providers' access rules and the
    disclosure rule applied), by tier — with the first candidate's provider,
    its customer prices and its measured TTFT and output speed (``None``
    when unmeasured or withheld)."""
    models = await CatalogModel.objects.using(db).order_by("slug").all()
    tiers = await ServiceTier.objects.using(db).order_by("rank").all()
    listed: list[dict[str, JSONValue]] = []
    for model in models:
        offered: list[dict[str, JSONValue]] = []
        for tier in tiers:
            _, ranked = await quote_route(
                RequestOrder(
                    model=model.slug,
                    mode="realtime",
                    tier=tier.code,
                    tokens_in=1,
                    max_tokens_out=1,
                    currency=currency,
                ),
                utc_now(),
                org_id=org_id,
                key_id=key_id,
                db=db,
            )
            if not ranked.candidates:
                continue
            top = ranked.candidates[0]
            line = top.line
            provider = await _provider_slug(line.provider_id, db)
            offered.append(
                {
                    "tier": tier.code,
                    "providers": len(ranked.candidates),
                    "top_provider": provider,
                    "pricing": [
                        {
                            "metric": row.dimension,
                            "amount": str(row.amount),
                            "per": str(row.per),
                            "unit": row.unit,
                        }
                        for row in line.selection.rows
                        if row.party is PriceParty.CUSTOMER
                    ],
                    "ttft_p50_us": top.ttft_p50_us,
                    "tps_p50_milli": top.tps_p50_milli,
                }
            )
        if offered:
            listed.append(
                {
                    "id": model.slug,
                    "object": "model",
                    "created": int(model.created_at.timestamp()),
                    "owned_by": "marketplace",
                    "context_length": model.context_window,
                    "max_output": model.max_output,
                    "currency": currency,
                    "tiers": offered,
                }
            )
    return listed


async def _provider_slug(provider_id: int, db: Database) -> str:
    provider = await Provider.objects.using(db).filter(id=provider_id).first()
    return "" if provider is None else provider.slug


# ── Installation ─────────────────────────────────────────────────────────────


def _key_id(request) -> int | None:
    """The API key the call was sent with (``None``: a session)."""
    user = request.user
    return user.key_id if isinstance(user, OrgPrincipal) else None


def install_gateway(
    app,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    ingest_receipt: Ingest,
    perm_accept: str,
) -> Gateway:
    """Register ``/v1/chat/completions`` and ``/v1/models`` on ``app``
    (``ingest_receipt``: the provider-report verb a peer's usage receipt is
    taken through)."""
    gateway = Gateway(enqueue_rating, ingest_receipt)

    @app.post("/v1/chat/completions")
    @guard(Require.org_member(), Require.org_permission(perm_accept))
    async def v1_chat_completions(request):
        """OpenAI-compatible chat completions through the marketplace: the
        call is accepted (routing policy, quotas), dispatched to the chosen
        deployment (falling back before the first byte), measured and
        reported. ``stream: true`` answers server-sent events. 400 for a
        body it cannot read, the accept's refusals (403, 404, 409, 429),
        502/504 when no provider answered (the attempts named)."""
        received = time.monotonic_ns()
        call = parse_chat(await request.json(), len(request.body))
        headers = request.headers
        db = get_db()
        inbound = await inbound_hop(headers, require_org_id(), utc_now(), db)
        referer = ""
        for name in REFERER_HEADERS:
            referer = headers.get(name, "")
            if referer:
                break
        user = request.user
        return await gateway.chat(
            call,
            org_id=require_org_id(),
            user_id=user.id,
            key_id=_key_id(request),
            client_app=headers.get(CLIENT_APP_HEADER, ""),
            referer=referer,
            received=received,
            db=db,
            inbound=inbound,
        )

    @app.get("/v1/models")
    @guard(Require.org_member())
    async def v1_models(request):
        """The catalog models the organization may buy now, OpenAI's list
        shape with the marketplace's tiers, prices and measured speed."""
        currency = request.query("currency") or "USD"
        if len(currency) != 3 or not currency.isalpha():
            raise HTTPException(400, "currency is a three-letter code")
        data = await models_for(
            require_org_id(), _key_id(request), currency.upper(), get_db()
        )
        return {"object": "list", "data": data}

    return gateway


for _cls in (
    ChatCall,
    Marks,
    UpstreamUsage,
    SseReader,
    Delta,
    Deadlines,
    Upstream,
    Route,
    Failure,
    Gateway,
    Relay,
):
    pin_class(_cls)
pin_constants(
    globals(),
    (
        "_PARAMETER_KEYS",
        "_GATEWAY_KEYS",
        "_FALLBACK_ERRORS",
        "_CLIENT_STATUS_FOR_UPSTREAM_4XX",
    ),
)
