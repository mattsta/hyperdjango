"""``Idempotency-Key``: an unsafe request executes at most once per key.

Implements the IETF ``draft-ietf-httpapi-idempotency-key-header`` semantics with
the behaviour payment APIs settled on. A client that may retry a ``POST`` or a
``PATCH`` sends ``Idempotency-Key: "<unique value>"``; the first request with
that key executes and its response is stored; a retry of the SAME request with
the same key gets the stored response back instead of running the handler a
second time.

What a keyed request gets:

* the first one executes, and its status, headers and body are stored for
  ``IDEMPOTENCY_TTL_SECONDS`` seconds;
* a repeat with the same request fingerprint (method, path, query and
  canonical body) is answered from the store, with ``Idempotent-Replayed:
  true`` — the handler does not run;
* a repeat with a different fingerprint is 422: the key names a different
  operation than the one it was first used for;
* a repeat while the first is still running is 409 with ``Retry-After``;
* on a route declared with :func:`require_idempotency_key`, a request with no
  key is 400.

The key is scoped per caller: ``(key, principal, method, path)``, where the
principal is every identity the request authenticated as (session user, API
key, organization key) plus the active tenant. A replay skips the handler and
with it the handler's authorization, so two callers — or one caller under two
authorities — must never share a namespace. A keyed request with no identity is
refused by default (``IDEMPOTENCY_ANONYMOUS``).

Storage is pluggable: :class:`MemoryIdempotencyBackend` here (one process), and
``hyperdjango.idempotency.database.DatabaseIdempotencyBackend`` (PostgreSQL,
shared by every process), which lives in its own module so importing this one
never registers a table.

Usage::

    from hyperdjango.idempotency import IdempotencyMiddleware, require_idempotency_key
    from hyperdjango.idempotency.database import DatabaseIdempotencyBackend

    app.use(SessionAuth(...))
    app.use(IdempotencyMiddleware(backend=DatabaseIdempotencyBackend()))

    @app.post("/payments")
    @require_idempotency_key
    async def create_payment(request): ...
"""

import contextvars
import functools
import inspect
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import ClassVar, Protocol

from hyperdjango.conf import get_setting, parse_idempotency_methods
from hyperdjango.enums import StrEnum
from hyperdjango.immortal import immortal
from hyperdjango.keybuilder import injective_join
from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import (
    BodyEncoder,
    IdentityEstablisher,
    MiddlewareOrder,
    TenantEstablisher,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.native._crypto import sha256_hex, token_hex
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import CSRFMiddleware, release_dropped_response
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import get_tenant
from hyperdjango.validation.core import BaseModel, Field, ValidationErrors

# ── The key ──────────────────────────────────────────────────────────────────

#: The request header, in the lower-case spelling request headers are held in.
IDEMPOTENCY_HEADER = "idempotency-key"

#: The longest key accepted, in characters. 255 is what payment APIs accept; a
#: UUID is 36, and nothing a client legitimately sends needs more.
KEY_MAX_LENGTH = 255

#: Visible ASCII except ``"`` and ``\\``. The draft makes the value a
#: Structured Field String, whose content is printable ASCII with ``"`` and
#: ``\\`` escaped; refusing those two (and space) means the quoted and the bare
#: spelling of a key are the same characters, with no escape grammar to get
#: wrong. Anchored with ``\\Z`` — the engine matches from the start.
KEY_PATTERN = r"[!#-\[\]-~]+\Z"


class IdempotencyKeyHeader(BaseModel):
    """The one declaration of what an ``Idempotency-Key`` value may be.

    Validated through the platform's engine, and the stored record's key column
    declares the same bounds from the same two constants.
    """

    key: str = Field(min_length=1, max_length=KEY_MAX_LENGTH, pattern=KEY_PATTERN)


def parse_idempotency_key(raw: str) -> str | None:
    """The key a header value carries, or None when it is not a valid key.

    Accepts the draft's Structured Field String (``"abc"``) and the bare token
    payment clients send (``abc``); both name the key ``abc``. A value longer
    than any valid key is refused before the engine sees it, so a hostile
    header costs one length test.
    """
    value = raw.strip(" \t")
    if len(value) > KEY_MAX_LENGTH + 2:
        return None
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1]
    try:
        IdempotencyKeyHeader(key=value)
    except ValidationErrors:
        return None
    return value


# ── Scope and fingerprint ────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class IdempotencyScope:
    """Where a key lives: one caller's key on one method and path.

    ``digest`` is the SHA-256 of the injective encoding of the four parts, so
    it is the store's primary key: fixed width whatever the path length, and no
    two distinct scopes share one. The parts are kept for operators reading
    the store.
    """

    principal: str
    method: str
    path: str
    key: str
    digest: str


def make_scope(principal: str, method: str, path: str, key: str) -> IdempotencyScope:
    encoded = injective_join((principal, method, path, key))
    digest = sha256_hex(encoded.encode("utf-8"))
    return IdempotencyScope(principal, method, path, key, digest)


type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)


def _keys_sorted(value: JsonValue) -> JsonValue:
    """``value`` with every object's keys in sorted order.

    The native encoder writes a dict in its insertion order, so sorting the
    keys here makes the encoding canonical without a second JSON codec.
    """
    if type(value) is dict:
        return {name: _keys_sorted(value[name]) for name in sorted(value)}
    if type(value) is list:
        return [_keys_sorted(item) for item in value]
    return value


def request_fingerprint(request: Request) -> str:
    """SHA-256 of what makes two requests the same operation.

    Method, path, raw query string, and the body — canonical when it is JSON
    (keys sorted, no insignificant whitespace), so a client that re-serialises
    the same object on retry is not told it sent a different request; any other
    body, or JSON the platform codec does not read, is compared byte for byte.
    The prefix is an injective encoding, so the body appended after it cannot
    be confused with any part of it.
    """
    body = request.body
    form = "raw"
    canonical = body
    if body:
        # bounded: one split at the first ";" of one header value, and the
        # header is part of the request head, which the native server refuses
        # with 431 when it does not fit its 8 KiB connection buffer
        media = request.headers.get("content-type", "").split(";", 1)[0]
        media = media.strip().lower()
        if media == "application/json" or media.endswith("+json"):
            # A body the codec refuses (malformed, too deep, a lone surrogate
            # it will not write back) keeps the byte-for-byte comparison.
            try:
                encoded = fast_json_dumps(_keys_sorted(fast_json_loads(body)))
            except ValueError, RecursionError:
                pass
            else:
                canonical = (
                    encoded if type(encoded) is bytes else encoded.encode("utf-8")
                )
                form = "json"
    head = injective_join((request.method, request.path, request.query_string, form))
    return sha256_hex(head.encode("utf-8") + b"\n" + canonical)


def request_principal(request: Request, *, anonymous: str) -> str | None:
    """The key namespace this request's caller owns, or None to refuse.

    Every identity the request authenticated as is part of it — the user, a
    platform API key, an organization API key with its scopes — because a
    replay skips the handler and so skips the handler's authorization: a
    narrower credential must never be answered with a response a wider one
    obtained. The active tenant is part of it for the same reason, since one
    user acting in two organizations acts under two authorities.

    With no identity at all, ``anonymous="client_ip"`` scopes the key to the
    resolved client address; ``"refuse"`` returns None.
    """
    parts: list[str] = []
    user = request.user
    if user is not None and user.is_authenticated:
        user_id = user.id
        if user_id is not None:
            parts.append(f"user:{user_id}")
        else:
            parts.append(f"user-name:{user.username}")
    org_principal = request.api_principal
    if org_principal is not None:
        # bounded: the scopes are the verified key row's, not request data, and
        # the route that mints a key caps the scope expression at 500
        # characters (APIKeyCreateRequest.scopes max_length)
        scopes = ",".join(sorted(org_principal.scopes))
        # The key itself, not only whose it is: two keys of one organization
        # with one scope list — two service accounts, two resource keys of
        # two different resources — are two callers, and a replay of one
        # must never answer the other.
        parts.append(
            f"org-key:{org_principal.org_id}:{org_principal.user_id}:"
            f"{org_principal.key_table}:{org_principal.key_id}:{scopes}"
        )
    api_key = request.api_key
    if request.api_key_valid and api_key:
        parts.append("api-key:" + sha256_hex(api_key.encode("utf-8")))
    if not parts:
        if anonymous != "client_ip":
            return None
        parts.append(f"ip:{request.client_ip}")
    tenant = get_tenant()
    if tenant is not None:
        parts.append(f"tenant:{tenant.kind}:{tenant.tenant_id}")
    return injective_join(parts)


# ── What is stored ───────────────────────────────────────────────────────────


class BodyOmitted(StrEnum):
    """Why a stored response holds no body. ``NONE`` means it holds one."""

    NONE = ""
    #: Larger than ``IDEMPOTENCY_MAX_RESPONSE_BYTES``.
    SIZE = "size"
    #: A streamed response: its bytes are produced while being sent.
    STREAMING = "streaming"
    #: The memory backend's byte budget was spent.
    CAPACITY = "capacity"


#: Response headers never stored. Each one belongs to the exchange that carried
#: it rather than to the operation's result:
#:
#: * ``set-cookie`` — a replay must not re-issue a session or CSRF cookie the
#:   first response minted; a rotated or ended session would come back to life;
#: * framing and hop-by-hop fields — the serializer frames the replayed bytes;
#: * per-request correlation and timing — the retry has its own request id,
#:   trace context, query counts and timings;
#: * rate-limit state and app-version headers — the middleware that owns them
#:   writes the current values on the way out.
_UNSTORED_HEADERS = frozenset(
    {
        "set-cookie",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "date",
        "age",
        "x-request-id",
        "traceparent",
        "tracestate",
        "server-timing",
        "x-response-time",
        "x-query-count",
        "x-query-time",
        "x-middleware-timeline",
        "retry-after-ms",
        "ratelimit",
        "ratelimit-policy",
        "x-app-version",
        "x-app-version-action",
    }
)
_UNSTORED_PREFIXES = ("x-ratelimit-", "x-profile")

#: Marks every replayed response, in the spelling payment APIs use.
REPLAYED_HEADER = "idempotent-replayed"
#: On a replay whose body was not kept, says why (a :class:`BodyOmitted` value).
BODY_OMITTED_HEADER = "idempotency-body-omitted"


@dataclass(frozen=True, slots=True)
class StoredResponse:
    """What a completed keyed request left for its retries."""

    status: int
    headers: dict[str, str]
    body: bytes
    body_omitted: BodyOmitted = BodyOmitted.NONE


def capture_response(response: Response, max_body_bytes: int) -> StoredResponse:
    """The stored form of ``response``: replayable headers, body within bound."""
    headers: dict[str, str] = {}
    for name, value in response.headers.items():
        lowered = name.lower()
        if lowered in _UNSTORED_HEADERS or lowered.startswith(_UNSTORED_PREFIXES):
            continue
        headers[lowered] = value
    if response.is_streaming:
        omitted = BodyOmitted.STREAMING
    elif len(response.body) > max_body_bytes:
        omitted = BodyOmitted.SIZE
    else:
        return StoredResponse(response.status, headers, response.body)
    # An empty body described as JSON would be a lie a client parses.
    headers.pop("content-type", None)
    return StoredResponse(response.status, headers, b"", omitted)


def replay_response(stored: StoredResponse) -> Response:
    """A fresh response from a stored one, marked as a replay."""
    response = Response(
        body=stored.body, status=stored.status, headers=dict(stored.headers)
    )
    response.headers[REPLAYED_HEADER] = "true"
    if stored.body_omitted is not BodyOmitted.NONE:
        response.headers[BODY_OMITTED_HEADER] = str(stored.body_omitted)
    return response


# ── Backends ─────────────────────────────────────────────────────────────────


class ClaimOutcome(StrEnum):
    """What a backend answered for a key."""

    #: This request owns the key: execute it, then complete or release.
    CLAIMED = "claimed"
    #: A completed request with the same fingerprint holds the key.
    REPLAY = "replay"
    #: A request with the same fingerprint holds the key and has not finished.
    IN_FLIGHT = "in_flight"
    #: The key was first used for a request with a different fingerprint.
    MISMATCH = "mismatch"
    #: The store has no room for another key.
    FULL = "full"


@dataclass(frozen=True, slots=True)
class Claim:
    """A backend's answer. ``token`` is set on CLAIMED, ``stored`` on REPLAY."""

    outcome: ClaimOutcome
    token: str = ""
    stored: StoredResponse | None = None


class IdempotencyBackend(Protocol):
    """Where claims and stored responses live.

    ``claim`` must be atomic: of any number of concurrent claims on one scope,
    exactly one is CLAIMED. ``complete`` and ``release`` act only when ``token``
    still owns the scope — a claim taken over after its lease ended is no
    longer the caller's to finish.
    """

    async def claim(
        self, scope: IdempotencyScope, fingerprint: str, ttl: int, lease: int
    ) -> Claim: ...

    async def complete(
        self, scope: IdempotencyScope, token: str, stored: StoredResponse, ttl: int
    ) -> bool: ...

    async def release(self, scope: IdempotencyScope, token: str) -> bool: ...

    async def purge_expired(self) -> int: ...


class EntryState(StrEnum):
    IN_FLIGHT = "in_flight"
    COMPLETE = "complete"


@dataclass(slots=True)
class _MemoryEntry:
    fingerprint: str
    state: EntryState
    token: str
    lease_until: float
    expires_monotonic: float
    stored: StoredResponse | None = None


@dataclass(frozen=True, slots=True)
class MemoryIdempotencyStats:
    """Entries held (live or not yet purged) and stored body bytes."""

    entries: int
    body_bytes: int


@dataclass(slots=True)
class MemoryIdempotencyBackend:
    """One process's claims and responses, bounded in entries and bytes.

    Right for a single process and for tests; a deployment of more than one
    process needs the PostgreSQL backend, or a retry landing on another process
    executes again. When ``max_entries`` live keys exist a new claim is refused
    (the middleware answers 503) rather than evicting a live key, because
    evicting one lets its retry execute a second time. A response that would
    pass ``max_bytes`` is stored with its body omitted, for the same reason.
    """

    max_entries: int = 10_000
    max_bytes: int = 64 * 1024 * 1024
    _entries: dict[str, _MemoryEntry] = field(default_factory=dict, init=False)
    _bytes: int = field(default=0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def _drop(self, digest: str, entry: _MemoryEntry) -> None:
        del self._entries[digest]
        if entry.stored is not None:
            self._bytes -= len(entry.stored.body)

    def _purge_locked(self, now: float) -> int:
        dead = [d for d, e in self._entries.items() if _entry_is_dead(e, now)]
        for digest in dead:
            self._drop(digest, self._entries[digest])
        return len(dead)

    async def claim(
        self, scope: IdempotencyScope, fingerprint: str, ttl: int, lease: int
    ) -> Claim:
        now = time.monotonic()
        digest = scope.digest
        with self._lock:
            entry = self._entries.get(digest)
            if entry is not None and _entry_is_dead(entry, now):
                self._drop(digest, entry)
                entry = None
            if entry is None:
                if len(self._entries) >= self.max_entries:
                    self._purge_locked(now)
                    if len(self._entries) >= self.max_entries:
                        return Claim(ClaimOutcome.FULL)
                token = token_hex(16)
                self._entries[digest] = _MemoryEntry(
                    fingerprint=fingerprint,
                    state=EntryState.IN_FLIGHT,
                    token=token,
                    lease_until=now + lease,
                    expires_monotonic=now + ttl,
                )
                return Claim(ClaimOutcome.CLAIMED, token=token)
            if entry.fingerprint != fingerprint:
                return Claim(ClaimOutcome.MISMATCH)
            if entry.state is EntryState.IN_FLIGHT:
                return Claim(ClaimOutcome.IN_FLIGHT)
            return Claim(ClaimOutcome.REPLAY, stored=entry.stored)

    async def complete(
        self, scope: IdempotencyScope, token: str, stored: StoredResponse, ttl: int
    ) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(scope.digest)
            if (
                entry is None
                or entry.token != token
                or entry.state is not EntryState.IN_FLIGHT
            ):
                return False
            if self._bytes + len(stored.body) > self.max_bytes:
                headers = dict(stored.headers)
                headers.pop("content-type", None)
                stored = StoredResponse(
                    stored.status, headers, b"", BodyOmitted.CAPACITY
                )
            entry.state = EntryState.COMPLETE
            entry.stored = stored
            entry.expires_monotonic = now + ttl
            self._bytes += len(stored.body)
            return True

    async def release(self, scope: IdempotencyScope, token: str) -> bool:
        with self._lock:
            entry = self._entries.get(scope.digest)
            if (
                entry is None
                or entry.token != token
                or entry.state is not EntryState.IN_FLIGHT
            ):
                return False
            self._drop(scope.digest, entry)
            return True

    async def purge_expired(self) -> int:
        with self._lock:
            return self._purge_locked(time.monotonic())

    def stats(self) -> MemoryIdempotencyStats:
        """How much of the two budgets is in use."""
        with self._lock:
            return MemoryIdempotencyStats(len(self._entries), self._bytes)


def _entry_is_dead(entry: _MemoryEntry, now: float) -> bool:
    """Expired, or an unfinished claim whose lease has run out."""
    if entry.expires_monotonic <= now:
        return True
    return entry.state is EntryState.IN_FLIGHT and entry.lease_until <= now


# ── Telemetry ────────────────────────────────────────────────────────────────

_idempotency_total = _tel_metrics.CounterVec(
    "hyperdjango_idempotency_total",
    "Keyed requests by outcome: stored (executed, response kept), replayed, "
    "conflict (in flight), mismatch (key reused for another request), missing "
    "(required key absent), invalid (malformed key or no identity), "
    "unavailable (store full).",
    label_names=("result",),
)
_RESULT_STORED = ("stored",)
_RESULT_REPLAYED = ("replayed",)
_RESULT_CONFLICT = ("conflict",)
_RESULT_MISMATCH = ("mismatch",)
_RESULT_MISSING = ("missing",)
_RESULT_INVALID = ("invalid",)
_RESULT_UNAVAILABLE = ("unavailable",)

# ── The claim a request is running under ─────────────────────────────────────

#: Set by the middleware for exactly the duration of a claimed request's
#: handler chain, so :func:`require_idempotency_key` can tell a claimed request
#: from one the middleware never saw. Pinned: it is reached by name.
_active_claim: contextvars.ContextVar[IdempotencyScope | None] = immortal(
    contextvars.ContextVar("hyper_idempotency_claim", default=None)
)


def active_idempotency_scope() -> IdempotencyScope | None:
    """The scope the current request claimed, or None outside a keyed request."""
    return _active_claim.get()


# ── The middleware ───────────────────────────────────────────────────────────

#: Seconds a 409 or 503 tells the client to wait. The first request usually
#: finishes in well under a second; a client polling at this interval finds the
#: stored response as soon as it exists.
RETRY_AFTER_SECONDS = "1"


@dataclass(slots=True)
class IdempotencyMiddleware:
    """Execute each keyed unsafe request at most once; replay it after.

    A request without the header, or with a method outside
    ``IDEMPOTENCY_METHODS``, costs one header lookup and one set membership
    test and goes straight on. Every setting is read here, at construction.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset(
            {IdentityEstablisher, TenantEstablisher, BodyEncoder, CSRFMiddleware}
        ),
        reason=(
            "The key namespace is the caller's identity and tenant, so both must "
            "be established before the key is looked up — outside them every "
            "caller shares one namespace and can replay another's response. It "
            "must sit inside any body encoder, or it stores the encoded bytes and "
            "replays them to a client that never asked for that encoding; and "
            "inside CSRF, so a replay is never an answer to a request CSRF would "
            "have refused."
        ),
    )

    backend: IdempotencyBackend = field(default_factory=MemoryIdempotencyBackend)
    methods: frozenset[str] | None = None
    ttl_seconds: int | None = None
    lease_seconds: int | None = None
    max_response_bytes: int | None = None
    anonymous: str | None = None

    def __post_init__(self) -> None:
        if self.methods is None:
            self.methods = parse_idempotency_methods(
                str(get_setting("IDEMPOTENCY_METHODS"))
            )
        else:
            self.methods = parse_idempotency_methods(",".join(self.methods))
        if self.ttl_seconds is None:
            self.ttl_seconds = int(get_setting("IDEMPOTENCY_TTL_SECONDS"))
        if self.lease_seconds is None:
            self.lease_seconds = int(get_setting("IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS"))
        if self.max_response_bytes is None:
            self.max_response_bytes = int(get_setting("IDEMPOTENCY_MAX_RESPONSE_BYTES"))
        if self.anonymous is None:
            self.anonymous = str(get_setting("IDEMPOTENCY_ANONYMOUS"))
        if self.anonymous not in ("refuse", "client_ip"):
            raise ValueError(
                f"IdempotencyMiddleware(anonymous={self.anonymous!r}): expected "
                "'refuse' or 'client_ip'"
            )
        if (
            self.ttl_seconds <= 0
            or self.lease_seconds <= 0
            or self.max_response_bytes < 0
        ):
            raise ValueError(
                "IdempotencyMiddleware: ttl and lease must be positive and "
                "max_response_bytes non-negative"
            )

    async def __call__(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        raw_key = request.headers.get(IDEMPOTENCY_HEADER)
        if raw_key is None or request.method not in self.methods:
            return await call_next(request)
        return await self._keyed(request, raw_key, call_next)

    async def _keyed(
        self,
        request: Request,
        raw_key: str,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        key = parse_idempotency_key(raw_key)
        if key is None:
            _idempotency_total.inc_tuple(_RESULT_INVALID)
            return _refusal(
                400,
                f"Idempotency-Key must be 1-{KEY_MAX_LENGTH} visible ASCII "
                "characters other than '\"' and '\\', optionally quoted.",
            )
        principal = request_principal(request, anonymous=self.anonymous)
        if principal is None:
            _idempotency_total.inc_tuple(_RESULT_INVALID)
            return _refusal(
                400,
                "Idempotency-Key is honoured only for an authenticated caller: "
                "the key namespace is per caller.",
            )
        if request._stream_content_length:
            _idempotency_total.inc_tuple(_RESULT_INVALID)
            return _refusal(
                400,
                "Idempotency-Key cannot be honoured for a streamed request body: "
                "it has to be read whole to be compared with a retry.",
            )
        scope = make_scope(principal, request.method, request.path, key)
        fingerprint = request_fingerprint(request)
        claim = await self.backend.claim(
            scope, fingerprint, self.ttl_seconds, self.lease_seconds
        )
        outcome = claim.outcome
        if outcome is ClaimOutcome.REPLAY:
            _idempotency_total.inc_tuple(_RESULT_REPLAYED)
            return replay_response(claim.stored)
        if outcome is ClaimOutcome.MISMATCH:
            _idempotency_total.inc_tuple(_RESULT_MISMATCH)
            return _refusal(
                422,
                "This Idempotency-Key was first used for a different request "
                "(method, path, query or body); use a new key for a new request.",
            )
        if outcome is ClaimOutcome.IN_FLIGHT:
            _idempotency_total.inc_tuple(_RESULT_CONFLICT)
            return Response.error(
                409,
                "A request with this Idempotency-Key is still being processed; "
                "retry after it completes.",
                headers={"retry-after": RETRY_AFTER_SECONDS},
            )
        if outcome is ClaimOutcome.FULL:
            _idempotency_total.inc_tuple(_RESULT_UNAVAILABLE)
            return Response.error(
                503,
                "The idempotency store is full; retry shortly.",
                headers={"retry-after": RETRY_AFTER_SECONDS},
            )

        token = claim.token
        context_token = _active_claim.set(scope)
        try:
            response = await call_next(request)
        except BaseException:
            await self._release(scope, token)
            raise
        finally:
            _active_claim.reset(context_token)

        stored = capture_response(response, self.max_response_bytes)
        completed = await self.backend.complete(scope, token, stored, self.ttl_seconds)
        if completed:
            _idempotency_total.inc_tuple(_RESULT_STORED)
        else:
            logger.warning(
                "Idempotency claim on {method} {path} was lost before its "
                "response could be stored (its lease of {lease}s ended and a "
                "retry took it over); raise IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS above "
                "the slowest keyed handler.",
                method=request.method,
                path=request.path,
                lease=self.lease_seconds,
            )
        return response

    async def _release(self, scope: IdempotencyScope, token: str) -> None:
        """Give the key back after the chain raised instead of answering.

        Nothing was answered, so there is nothing to replay; a retry should
        execute. A failure to release is logged, not raised, so it cannot
        replace the exception that is already on its way out — the claim then
        frees itself when its lease ends.
        """
        try:
            await self.backend.release(scope, token)
        # blind-except: the chain's own exception is already propagating; a release failure must not replace it, and the lease frees the key regardless
        except Exception as exc:
            logger.error("Idempotency claim could not be released: {error}", error=exc)


def _refusal(status: int, message: str) -> Response:
    """The unified error body, with the message against the header's name."""
    return Response.error(status, message, errors={"Idempotency-Key": [message]})


# ── Per-route requirement ────────────────────────────────────────────────────

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def require_idempotency_key(func: Callable) -> Callable:
    """Declare that a route's unsafe requests must carry an ``Idempotency-Key``.

    A request without the header is answered 400 and the handler does not run.
    The route also promises replayable results, so a streamed response from it
    is refused with 500 — it cannot be stored for a retry. A keyed request that
    reaches the handler without :class:`IdempotencyMiddleware` having claimed it
    (the middleware is not installed, or its ``IDEMPOTENCY_METHODS`` omit this
    method) is refused with 500 rather than run without the guarantee.
    """
    is_async = inspect.iscoroutinefunction(func)

    @functools.wraps(func)
    async def wrapper(request: Request, *args, **kwargs):
        if request.method not in _SAFE_METHODS and _active_claim.get() is None:
            if request.headers.get(IDEMPOTENCY_HEADER) is None:
                _idempotency_total.inc_tuple(_RESULT_MISSING)
                return _refusal(
                    400, "This endpoint requires an Idempotency-Key header."
                )
            logger.error(
                "{method} {path} requires an Idempotency-Key and carried one, "
                "but no IdempotencyMiddleware claimed it: install the middleware "
                "and include {method} in IDEMPOTENCY_METHODS.",
                method=request.method,
                path=request.path,
            )
            return Response.error(
                500, "Idempotency-Key handling is not configured for this route."
            )
        result = (
            await func(request, *args, **kwargs)
            if is_async
            else func(request, *args, **kwargs)
        )
        if isinstance(result, Response) and result.is_streaming:
            logger.error(
                "{method} {path} requires an Idempotency-Key but returned a "
                "streamed response, which cannot be stored for replay.",
                method=request.method,
                path=request.path,
            )
            # The streamed response is dropped for the refusal: nothing will
            # ever stream it, so its body (an upstream, a cursor, a file) is
            # released here, now (a failed release is logged): the middleware
            # chain never sees it.
            await release_dropped_response(result, None)
            return Response.error(
                500, "This endpoint returned a response that cannot be replayed."
            )
        return result

    return wrapper


__all__ = [
    "BODY_OMITTED_HEADER",
    "IDEMPOTENCY_HEADER",
    "KEY_MAX_LENGTH",
    "KEY_PATTERN",
    "REPLAYED_HEADER",
    "BodyOmitted",
    "Claim",
    "ClaimOutcome",
    "EntryState",
    "IdempotencyBackend",
    "IdempotencyKeyHeader",
    "IdempotencyMiddleware",
    "IdempotencyScope",
    "MemoryIdempotencyBackend",
    "MemoryIdempotencyStats",
    "StoredResponse",
    "active_idempotency_scope",
    "capture_response",
    "make_scope",
    "parse_idempotency_key",
    "replay_response",
    "request_fingerprint",
    "request_principal",
    "require_idempotency_key",
]
