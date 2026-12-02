"""
Simple async middleware protocol.

Middleware is an async callable: (request, next) -> response.
No Django dependency.

Usage:
    @app.middleware
    async def timing(request, call_next):
        start = time.monotonic()
        response = await call_next(request)
        elapsed = time.monotonic() - start
        response.headers["x-response-time"] = f"{elapsed:.4f}s"
        return response
"""

import contextvars
import gzip as _gzip
import hmac
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import ClassVar

from hyperdjango.cachecontrol import split_directive_names
from hyperdjango.conf import (
    ONE_DAY,
    get_setting,
)
from hyperdjango.cors import CorsPolicy
from hyperdjango.immortal import (
    immortal,
    is_immortal,
    object_setattr,
    pin_class,
    pin_frozen_value,
)
from hyperdjango.logging import logger as _logger

# The ordering vocabulary lives in hyperdjango.middleware.ordering, which imports
# nothing from the framework: some of the middlewares that declare ordering facts
# sit in modules THIS one imports (the logger, the telemetry facade), so the
# vocabulary has to be reachable from them without an import cycle.
from hyperdjango.middleware.ordering import (
    BodyEncoder,
    MiddlewareOrder,
    declared_order,
    order_refusal,
)
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.native._crypto import (
    hmac_sha256_hex_truncated,
    hmac_sha256_verify_truncated,
    signing_key,
    token_urlsafe,
)
from hyperdjango.pathprefix import NO_PREFIXES, PathPrefixes
from hyperdjango.response import CookiePolicy, Response, _sanitize_header, aclose_stream
from hyperdjango.security import SecurityEvent as _SecurityEvent
from hyperdjango.security import get_security_log as _get_security_log
from hyperdjango.security_headers import build_security_headers
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import thread_slot
from hyperdjango.versioning import (
    APP_VERSION_ACTION_HEADER_NAME,
    APP_VERSION_HEADER_NAME,
    CLIENT_VERSION_COOKIE_NAME,
    CLIENT_VERSION_HEADER_NAME,
    VERSION_ACTIONS,
    _escape_version_for_js,
    get_app_version,
    get_client_script,
)
from hyperdjango.versioning import (
    client_version as _client_version,
)

# One-shot flag for the "response is already compressed, skipping HTML
# injection" debug line. Injecting a <script> into gzipped bytes silently
# produces a corrupt body, so the skip is explicit — but it would otherwise
# log on EVERY HTML response, so it is emitted once per process.
_version_inject_skip_logged = False

# ── Native telemetry metrics (zero cost when disabled) ──────────────────────
#
# Registered at module load time — one FFI call each, once per process.
# When telemetry is disabled (production default) every .inc() call is one
# LOAD_GLOBAL + branch (~25 ns). When enabled it bumps a native atomic
# counter via a single FFI call.
#
# Counter cardinality is bounded — we deliberately label by *reason*
# (a small enum) rather than per-key/per-path so the time series stays
# manageable. Per-key data lives in `SecurityLog` for the audit trail.

_csrf_violations_total = _tel_metrics.CounterVec(
    "hyperdjango_csrf_violations_total",
    "CSRF token validation failures.",
    label_names=("reason",),
)

# Version cohort observability. Exactly three relations — app versions are
# opaque hashes with no ordering, so there is no stale/newer split to make.
_version_skew_requests_total = _tel_metrics.CounterVec(
    "hyperdjango_version_skew_requests_total",
    "Requests by client/server app-version relation.",
    label_names=("relation",),
)


@dataclass(slots=True)
class MiddlewareSpan:
    """Timing data for a single middleware in the execution chain.

    Captures both wall-clock duration and the middleware's identity.
    """

    name: str
    start_ns: int
    end_ns: int

    @property
    def duration_ns(self) -> int:
        """Duration in nanoseconds."""
        return self.end_ns - self.start_ns

    @property
    def duration_ms(self) -> float:
        """Duration in milliseconds."""
        return self.duration_ns / 1_000_000

    @property
    def duration_us(self) -> float:
        """Duration in microseconds."""
        return self.duration_ns / 1_000


@dataclass(slots=True, init=False)
class MiddlewareTimeline:
    """Complete execution timeline for a middleware chain.

    Collects per-middleware timing spans during a request. Provides
    total duration, breakdown per middleware, and identification of
    the slowest middleware.

    Constructor written out: a timeline is built per instrumented request, and
    the generated one read the span list's default factory — and the sentinel
    that goes with it — out of shared closure cells every time.
    """

    spans: list[MiddlewareSpan] = field(default_factory=list)
    request_start_ns: int = 0
    request_end_ns: int = 0

    def __init__(
        self,
        spans: list[MiddlewareSpan] | None = None,
        request_start_ns: int = 0,
        request_end_ns: int = 0,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        ``spans=None`` means "not given" — the fresh empty list the factory
        used to build.
        """
        self.spans = [] if spans is None else spans
        self.request_start_ns = request_start_ns
        self.request_end_ns = request_end_ns

    @property
    def total_ns(self) -> int:
        """Total request processing time in nanoseconds."""
        return self.request_end_ns - self.request_start_ns

    @property
    def total_ms(self) -> float:
        """Total request processing time in milliseconds."""
        return self.total_ns / 1_000_000

    @property
    def slowest(self) -> MiddlewareSpan | None:
        """The slowest middleware span, or None if no spans recorded."""
        if not self.spans:
            return None
        return max(self.spans, key=lambda s: s.duration_ns)

    def summary(self) -> list[dict[str, str | float]]:
        """Return a list of {name, duration_ms, percent} dicts for each middleware."""
        total = self.total_ns
        result: list[dict[str, str | float]] = []
        for span in self.spans:
            pct = (span.duration_ns / total * 100) if total > 0 else 0.0
            result.append(
                {
                    "name": span.name,
                    "duration_ms": round(span.duration_ms, 3),
                    "percent": round(pct, 1),
                }
            )
        return result


# Per-request timeline storage.
#
# The ContextVar is the reactor-safe channel: request-scoped state isolated per
# asyncio Task, so under a multiplexing reactor (or when instrumentation runs on
# the shared WS loop) many requests sharing one OS thread never bleed task A's
# spans into task B's timeline. This mirrors the ContextVar pattern i18n.py /
# tenancy.py use for their request-scoped state.
#
# The mirror below is what preserves the documented "access the timeline after
# request processing" behavior: a ContextVar set inside the request Task is not
# visible to the outer thread context once the Task finishes, whereas the
# mirror persists. Reads prefer the ContextVar (correct while concurrent
# requests are in flight on one thread) and fall back to the mirror
# (post-request / non-instrumented reads).
#
# `get_current_timeline` is ambient — it takes no arguments — so the reader has
# no object of its own to reach a mirror through. Every Python-level answer to
# that ends up reading a container every thread shares, and on the
# free-threaded build the shared touch IS the cost:
# `scripts/bench_per_thread_primitives_scaling.py`, per read, across 8 threads:
#
#   a native thread slot (`_tls_get`)                 141M/s   6.15x
#   a plain attribute on an object the thread owns    168M/s   5.62x
#   a `get_ident()` lookup in a dict NOTHING shares    63M/s   4.96x
#   `threading.local` attribute read                   13M/s   0.80x
#   a `get_ident()` lookup in a MODULE-level dict     2.1M/s   0.17x
#   an index into a module-level tuple                1.7M/s   0.14x
#
# The lookup is not what costs — the same lookup in an unshared dict is thirty
# times faster than in a shared one. A `threading.local` read is a container
# nobody shares, which is why a module-level table replacing it measured -70%
# here, and why the local held this mirror for as long as it was the best
# available shape.
#
# The slot below is the shape that reads nothing at all: an index into a Zig
# `threadlocal` array, reached from the calling thread's own thread pointer,
# with no Python container and no reference count on the path. It is allocated
# once, by name, at import, and `_tls_get` is bound as a module-level name so
# the read is one C call — reaching it through `hyperdjango.native._tls_get`
# per call would put a module object and an attribute lookup back on the path,
# which is the shared read the primitive exists to remove.
#
# Every module-level name this function loads per call is PINNED, and that is
# not a detail. A name whose value is an ordinary shared object costs a
# contended reference count on every load — the same cost the mirror is being
# moved out of — and it was the LARGER of the two here. Measured on this read
# at eight threads: pinning the ContextVar alone took it from 6.7M reads/s to
# 65M, and moving the mirror to the slot took it from 9.4M to 65M. The native
# callables (`_tls_get`, `_tls_set`) are pinned once where they are bound, in
# `hyperdjango.native`, for every consumer. Whoever adds a third module-level
# read to this function pins it too, or gives the curve back.
_current_timeline: contextvars.ContextVar[MiddlewareTimeline | None] = immortal(
    contextvars.ContextVar("hyperdjango_current_timeline", default=None)
)

#: This thread's last-seen middleware timeline. One object per live thread at
#: most — a slot holds what it was last given until the next write on that
#: thread, which for this slot is the next request that thread serves.
_TIMELINE_SLOT: int = thread_slot("standalone_middleware.timeline")

# Has any middleware stack in this process been built with instrumentation on?
# `get_current_timeline` reads this FIRST, and an application that never asked
# for the timeline — the default, and what every app in this repo does — then
# reads nothing shared at all.
#
# A module-level name whose value is IMMORTAL, like this bool, is the one
# module-level read that scales: 190M reads/s across 8 threads at 5.66x,
# against 3.5M at 0.12x for a name holding an ordinary object. So the latch is
# free where the two reads below are not.
#
# It latches on at wrap time and nothing turns it off: a stack, once built
# instrumented, stays that way, and an application that instruments one stack
# has opted into the timeline's cost everywhere.
_timeline_instrumented: bool = False


def get_current_timeline() -> MiddlewareTimeline | None:
    """Get the middleware timeline for the current request, or None if not instrumented.

    With nothing instrumented there is no timeline to find, and the latch says
    so before either shared object is touched. Otherwise the ContextVar is
    preferred — it is per Task, so concurrent requests on one thread do not
    bleed — and the thread's mirror answers once the request has finished and
    the Task's context is gone.
    """
    if not _timeline_instrumented:
        return None
    tl = _current_timeline.get()
    if tl is not None:
        return tl
    return _tls_get(_TIMELINE_SLOT)


def _describe_middleware(middleware) -> str:
    """How a middleware reads in a registration error message.

    A middleware is either a plain ``async def`` — where the qualified name is
    the useful thing — or an instance of a class with ``async __call__``, where
    the instance has no name of its own and the CLASS is what the author wrote.
    """
    # dynamic-attr: asking whether this is a named function or an instance; an
    # instance of an arbitrary middleware class has no __qualname__ at all.
    name = getattr(middleware, "__qualname__", None)
    if name is not None:
        return name
    return type(middleware).__name__


async def release_dropped_response(
    dropped: Response | None, kept: Response | None
) -> None:
    """Close the body of a streaming response the chain dropped for ``kept``.

    A middleware that REPLACES the response it received — with an error page,
    a cached answer, another stream — or raises after receiving it drops that
    response: nothing will ever stream it, so nothing else will ever close its
    body (an upstream connection, a file, a gateway relay). Its release runs
    here, now. The body is left alone when ``kept`` streams the same iterator
    (a middleware that moved it without :meth:`Response.take_stream`).

    A teardown that fails is logged, not raised: the response the chain is
    delivering (or the exception it is propagating) is what the request is
    about, and a dropped body's release must not replace it.
    """
    if not isinstance(dropped, Response):
        return
    stream = dropped._stream_iter
    if stream is None:
        return
    if isinstance(kept, Response) and kept._stream_iter is stream:
        return
    try:
        await dropped.release_stream()
    # blind-except: the release of a body nothing will stream; its failure is logged, and the delivered response (or the propagating exception) is not replaced by it
    except Exception:
        _logger.exception(
            "Releasing a streaming response the middleware chain dropped failed."
        )


def stash_received(request) -> None:
    """A middleware called ``call_next`` again: keep what it already received.

    Called where a response is about to be recorded (or a link entered) while
    ``request._chain_response`` still holds the answer of an earlier pass —
    the one the middleware outside holds and has not yet answered for. It is
    moved to ``request._chain_received`` so the second pass cannot overwrite
    it, and that middleware's link releases every response it received and
    did not return (:func:`_release_held`).
    """
    earlier = request._chain_response
    request._chain_response = None
    held = request._chain_received
    if held is None:
        request._chain_received = [earlier]
    else:
        held.append(earlier)


async def _release_held(request, mark: int, kept: Response | None) -> None:
    """Release the earlier responses a link's middleware received (those held
    past ``mark``) that it did not return as ``kept``."""
    held = request._chain_received
    # bounded: mark is len() of this same list, taken by the link on entry —
    # a count of responses the chain held, never a value the request carried
    earlier = held[mark:]
    # bounded: the same mark, into the same list
    del held[mark:]
    for response in earlier:
        if response is not kept:
            await release_dropped_response(response, kept)


async def _release_on_raise(request, mark: int) -> None:
    """A link's middleware raised: every response it received is dropped."""
    received = request._chain_response
    if received is not None:
        request._chain_response = None
        await release_dropped_response(received, None)
    held = request._chain_received
    if held is not None and len(held) > mark:
        await _release_held(request, mark, None)


def _recording(handler):
    """The chain's innermost handler, recording what it returned as the
    response the innermost link receives (see ``Request._chain_response``)."""

    async def recorded(request):
        response = await handler(request)
        if request._chain_response is not None:
            stash_received(request)
        request._chain_response = response
        return response

    return recorded


class MiddlewareStack:
    """Ordered stack of middleware that wraps a handler.

    When instrument=True, wraps each middleware with nanosecond timing.
    Access the timeline via get_current_timeline() during or after request processing,
    or via the X-Middleware-Timeline response header.

    **Dropped streams are released by the chain.** Every link knows the
    response it received (``request._chain_response``, recorded by the link
    or handler inside it) and the one its middleware returned. When they
    differ, or the middleware raised, the received response is dropped, and
    a streaming body in it is closed there (:func:`release_dropped_response`) — the
    one explicit release point, the same on the native server, under ASGI
    and in the TestClient, because all three run this chain. A body a
    middleware wants to keep streaming in a new response it moves with
    :meth:`Response.take_stream`. The delivered response's body is closed by
    whoever streams it (the native chunk loop, ``Response.send``).

    A middleware that calls ``call_next`` more than once (a retry) received
    every pass's response: the earlier ones are held in
    ``request._chain_received`` (:func:`stash_received` — a link entered, or
    the handler recording, while the slot still holds an earlier pass's
    answer), and its link releases each one it did not return. The cost on a
    request that replaces nothing and retries nothing is two ``None`` checks
    and one identity check per link.
    """

    def __init__(self, instrument: bool = False):
        self._middleware: list[Callable] = []
        self._instrument = instrument

    def add(self, middleware_func):
        """Add middleware to the stack. First added = outermost.

        Duplicate policy: the stack is an ordered pipeline, so it STACKs —
        different middlewares with the same behaviour are a legitimate
        composition — but the SAME object twice is refused, because a
        middleware installed both directly and by an installer would otherwise
        run twice per request with nothing saying so.

        Per-application state, built while the application is being constructed
        and before anything serves, so no lock: see ``hyperdjango.extensions``.
        """
        for existing in self._middleware:
            if existing is middleware_func:
                raise ValueError(
                    f"{_describe_middleware(middleware_func)} is already in this "
                    f"application's middleware stack. Adding the same object "
                    f"twice runs it twice on every request — usually one "
                    f"app.use() plus an installer that wires the same instance."
                )
        self._middleware.append(middleware_func)

    def remove(self, middleware_func) -> bool:
        """Take ``middleware_func`` back out of the stack, by identity.

        Returns whether it was there. Uninstalling a subsystem is a public
        operation: without this an uninstaller has to reach into
        ``stack._middleware`` and do the list surgery itself.
        """
        for index, existing in enumerate(self._middleware):
            if existing is middleware_func:
                del self._middleware[index]
                return True
        return False

    def validate(self) -> None:
        """Enforce every ordering fact the stack's middlewares declare.

        Called once at startup, before the server binds, from the one startup
        sequence both serving paths share. The stack owns the ordered list, so
        it owns the check; it stays entirely generic — it reads
        :class:`MiddlewareOrder` declarations and never names a middleware.

        A violated constraint is a hard refusal rather than a warning, because
        every case it can catch is silent at runtime: version injection into
        already-compressed bytes is simply skipped, and a rate limiter that
        cannot see the caller collapses every authenticated user into one
        bucket. Both look like working applications.
        """
        middlewares = list(self._middleware)
        for idx, mw in enumerate(middlewares):
            order = declared_order(mw)
            if not order.after and not order.before:
                continue
            for other_idx, other in enumerate(middlewares):
                if other is mw:
                    continue
                if other_idx > idx:
                    for required in order.after:
                        if isinstance(other, required):
                            raise RuntimeError(
                                order_refusal(
                                    mw, required, other, order.reason, owner_first=False
                                )
                            )
                else:
                    for required in order.before:
                        if isinstance(other, required):
                            raise RuntimeError(
                                order_refusal(
                                    mw, required, other, order.reason, owner_first=True
                                )
                            )

    def wrap(self, handler, *, handler_records: bool = False):
        """Wrap a handler with all middleware, returning a single callable.

        ``handler_records=True`` says the handler itself stores the response
        it returns in ``request._chain_response`` (the application's own
        innermost dispatch does, so its chain carries no extra frame); any
        other handler is wrapped once to record it.
        """
        if self._instrument:
            return self._wrap_instrumented(handler)
        if not self._middleware:
            return handler
        wrapped = handler if handler_records else _recording(handler)
        for mw in reversed(self._middleware):
            wrapped = self._make_next(mw, wrapped)
        return wrapped

    def _wrap_instrumented(self, handler):
        """Build an instrumented middleware chain with per-middleware timing."""
        global _timeline_instrumented

        # From here on this process has a timeline to find, so
        # `get_current_timeline` stops short-circuiting.
        _timeline_instrumented = True

        # Wrap the innermost handler to record its timing as "handler"
        async def timed_handler(request):
            start = time.perf_counter_ns()
            result = await handler(request)
            end = time.perf_counter_ns()
            if request._chain_response is not None:
                stash_received(request)
            request._chain_response = result
            timeline = get_current_timeline()
            if timeline is not None:
                timeline.spans.append(
                    MiddlewareSpan(
                        name="handler",
                        start_ns=start,
                        end_ns=end,
                    )
                )
            return result

        wrapped = timed_handler
        for mw in reversed(self._middleware):
            wrapped = self._make_timed_next(mw, wrapped)

        async def instrumented_entry(request):
            timeline = MiddlewareTimeline()
            timeline.request_start_ns = time.perf_counter_ns()
            # ContextVar for per-Task isolation; the thread's slot so the
            # timeline stays readable after the request (preserved behavior).
            _current_timeline.set(timeline)
            _tls_set(_TIMELINE_SLOT, timeline)
            try:
                response = await wrapped(request)
                return response
            finally:
                timeline.request_end_ns = time.perf_counter_ns()

        return instrumented_entry

    @staticmethod
    def _make_next(middleware, inner):
        async def wrapped(request):
            if request._chain_response is not None:
                # The middleware outside called call_next again.
                stash_received(request)
            held = request._chain_received
            mark = 0 if held is None else len(held)
            try:
                result = await middleware(request, inner)
            except BaseException:
                await _release_on_raise(request, mark)
                raise
            received = request._chain_response
            request._chain_response = result
            if received is not result and received is not None:
                await release_dropped_response(received, result)
            held = request._chain_received
            if held is not None and len(held) > mark:
                await _release_held(request, mark, result)
            return result

        return wrapped

    @staticmethod
    def _make_timed_next(middleware, inner):
        mw_name = _middleware_name(middleware)

        async def wrapped(request):
            if request._chain_response is not None:
                # The middleware outside called call_next again.
                stash_received(request)
            held = request._chain_received
            mark = 0 if held is None else len(held)
            start = time.perf_counter_ns()
            try:
                result = await middleware(request, inner)
            except BaseException:
                await _release_on_raise(request, mark)
                raise
            end = time.perf_counter_ns()
            received = request._chain_response
            request._chain_response = result
            if received is not result and received is not None:
                await release_dropped_response(received, result)
            held = request._chain_received
            if held is not None and len(held) > mark:
                await _release_held(request, mark, result)
            timeline = get_current_timeline()
            if timeline is not None:
                timeline.spans.append(
                    MiddlewareSpan(
                        name=mw_name,
                        start_ns=start,
                        end_ns=end,
                    )
                )
            return result

        return wrapped


def _middleware_name(mw) -> str:
    """Extract a readable name from a middleware callable."""
    if hasattr(mw, "__name__"):
        return mw.__name__
    cls = type(mw)
    if cls.__name__ != "function":
        return cls.__name__
    return repr(mw)


def merge_vary(response, field_name: str) -> None:
    """Add ``field_name`` to the response's Vary header, once.

    A plain ``setdefault("vary", ...)`` is a no-op when an upstream already set
    a different Vary field, and a plain append can emit the same field twice.
    Read the existing value, add the field only if absent (case-insensitively),
    and write it back preserving the caller's header casing. ``Response.headers``
    is a plain dict — the two serializers fold names once per response, so a
    header write stays a C-level store — which means BOTH spellings are read
    here and whichever an upstream already used is the one written back, rather
    than a second Vary appearing beside it.
    """
    existing = response.headers.get("vary") or response.headers.get("Vary") or ""
    tokens = [tok.strip() for tok in existing.split(",") if tok.strip()]
    wanted = field_name.lower()
    if not any(tok.lower() == wanted for tok in tokens):
        tokens.append(field_name)
    value = ", ".join(tokens)
    if "Vary" in response.headers and "vary" not in response.headers:
        response.headers["Vary"] = value
    else:
        response.headers["vary"] = value


# --- Built-in middleware ---


#: The request header a browser sends on a CORS preflight, naming the method it
#: intends to use. Its presence is what makes an ``OPTIONS`` a preflight rather
#: than an ordinary request, so it is the one fact both dispatch paths read.
PREFLIGHT_METHOD_HEADER = "access-control-request-method"


def is_cors_preflight(request) -> bool:
    """Is this request a CORS preflight?

    THE definition, for the whole platform: an ``OPTIONS`` carrying
    ``Access-Control-Request-Method``. Both serving paths ask this — the ASGI
    dispatcher before it runs the chain, the native registration sweep through
    the entry point it installs — so "preflight" cannot come to mean two things.
    """
    return request.method == "OPTIONS" and PREFLIGHT_METHOD_HEADER in request.headers


@dataclass(frozen=True, slots=True, init=False)
class NativeCorsAnswer:
    """The exact header bytes a policy grants one request ``Origin``.

    ``origin`` is the request Origin these bytes answer, or ``"*"`` when the
    policy is origin-independent and every request gets the same answer.
    ``block`` is a ready-to-splice ``"\\r\\nName: Value"`` run — produced by
    running the middleware's own header writer over a probe response, so it is
    what the middleware would have written rather than a second rendering of
    the same policy.
    """

    origin: str
    block: str

    def __init__(self, origin: str, block: str) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, so the generated constructor read ``object.__setattr__`` out of
        a shared closure cell once per field.
        """
        object_setattr(self, "origin", origin)
        object_setattr(self, "block", block)


@dataclass(slots=True)
class CORSMiddleware:
    """Cross-Origin Resource Sharing middleware.

    A browser sends any non-simple cross-origin request — a JSON POST, anything
    carrying ``Authorization`` — as two: an ``OPTIONS`` preflight carrying
    ``Access-Control-Request-Method``, and then the real request, only if the
    preflight was answered with the matching policy. An application does not
    register an ``OPTIONS`` route per path, so the platform routes a preflight
    HERE, and this is where the rule is stated:

    * An ``OPTIONS`` carrying ``Access-Control-Request-Method`` is a preflight.
      It is dispatched to the middleware chain for the path it names, resolved
      METHOD-AGNOSTICALLY: the path is served by some method, or a 404 is still
      the right answer. This middleware answers it — 204 with
      ``Access-Control-Allow-Origin`` / ``-Methods`` / ``-Headers`` /
      ``-Max-Age`` when the policy allows the origin, and 204 with none of them
      when it does not (the refusal a browser understands; a 404 would be read
      as a routing mistake).
    * An ``OPTIONS`` WITHOUT that header is an ordinary request. It is routed by
      method like any other, so an application's own ``OPTIONS`` handler runs
      and a path with none answers 404. This middleware only decorates the
      response, exactly as it does for a ``GET``.

    Both dispatch paths implement that one rule: :meth:`HyperApp.handle` gates
    the ASGI chain on it, and :meth:`HyperApp._run_native` installs a preflight
    entry point in the native router for every path some method serves, because
    the native radix trie is keyed by method and would otherwise answer 404
    before any Python ran.

    A native auto-CRUD route (:meth:`HyperApp.add_db_route`) is the one request
    this middleware does not run on, because nothing Python does: the Zig server
    answers it from the PostgreSQL wire without entering the interpreter, which
    is the whole point of registering one. Its PREFLIGHT still arrives here
    through the same entry point as every other path — a preflight is answered
    from the request alone and is not on anyone's throughput path. Its actual
    response is decorated natively from :meth:`native_answers`, the bytes THIS
    class would have written, so the policy is still decided in exactly one
    place and the native side only splices what it was handed.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: a preflight carries no credentials and is "
            "answered from the request alone, so an identity establisher "
            "on either side of it changes nothing."
        )
    )

    origins: list[str] = field(default_factory=lambda: ["*"])
    methods: list[str] = field(
        default_factory=lambda: ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    )
    headers: list[str] = field(default_factory=lambda: ["*"])
    expose_headers: list[str] = field(default_factory=list)
    allow_credentials: bool = False
    max_age: int = ONE_DAY
    # Cached joined-header strings — built once at __post_init__ so we don't
    # rebuild ", ".join(...) on every response.
    _methods_joined: str = field(init=False, repr=False, default="")
    _headers_joined: str = field(init=False, repr=False, default="")
    _expose_headers_str: str = field(init=False, repr=False, default="")
    _max_age_str: str = field(init=False, repr=False, default="")
    _policy: CorsPolicy = field(init=False, repr=False, default=None)

    def __post_init__(self) -> None:
        self._methods_joined = ", ".join(self.methods)
        self._headers_joined = ", ".join(self.headers)
        self._expose_headers_str = ", ".join(self.expose_headers)
        self._max_age_str = str(self.max_age)
        # The one CORS decision authority (also used by the Django adapter).
        # It rejects the wildcard+credentials account-takeover combination here.
        self._policy = CorsPolicy(self.origins, self.allow_credentials)

    async def __call__(self, request, call_next):
        origin = request.headers.get("origin", "")
        # A preflight is answered here and goes no further: there is no handler
        # to run, and the path it names may serve no OPTIONS at all. Every OTHER
        # OPTIONS is an ordinary request — it reaches the application's own
        # handler (or its 404) and is decorated on the way out like a GET.
        if is_cors_preflight(request):
            return self._preflight_response(origin)
        response = await call_next(request)
        self._add_cors_headers(response, origin, preflight=False)
        return response

    def native_answers(self) -> tuple[NativeCorsAnswer, ...]:
        """What this policy grants, per origin, as splice-ready header bytes.

        For a route the middleware chain never sees — a native auto-CRUD route,
        answered in Zig — this is how the policy reaches the response without a
        second implementation of it deciding anything. Each answer is rendered
        by asking ``_add_cors_headers`` itself what it would write for that
        origin on an actual (non-preflight) response, so the two can only ever
        disagree by this method not being called.

        A wildcard policy answers every request the same way and yields the
        single ``"*"`` entry; an allowlist yields one entry per origin, each
        already carrying the echoed ``Access-Control-Allow-Origin`` and the
        ``Vary: Origin`` that echo requires. An origin the policy refuses
        appears nowhere, which is how the native side knows to grant nothing.
        """
        # A wildcard policy resolves the same decision for every Origin, so it
        # is ONE answer keyed "*" — listing an allowlist alongside the wildcard
        # would render the same bytes several times under origins that never
        # get consulted.
        origins = ["*"] if self._policy.allow_any_origin else list(self.origins)
        answers: list[NativeCorsAnswer] = []
        for origin in origins:
            probe = Response.empty(status=204)
            # What the probe already carries is the Response class's own doing
            # (a default Content-Type among it) and belongs to the response the
            # native responder is writing, not to this policy. The answer is the
            # DIFFERENCE the writer makes — splicing anything else would send a
            # second Content-Type line on every auto-CRUD response.
            before = dict(probe.headers)
            self._add_cors_headers(probe, origin, preflight=False)
            written = {
                name: value
                for name, value in probe.headers.items()
                if before.get(name) != value
            }
            if not written:
                continue
            block = "".join(
                f"\r\n{_sanitize_header(name)}: {_sanitize_header(value)}"
                for name, value in written.items()
            )
            answers.append(NativeCorsAnswer(origin=origin, block=block))
        return tuple(answers)

    def _preflight_response(self, origin):
        resp = Response.empty(status=204)
        self._add_cors_headers(resp, origin, preflight=True)
        resp.headers["access-control-max-age"] = self._max_age_str
        return resp

    def _add_cors_headers(self, response, origin, preflight=False):
        decision = self._policy.resolve(origin)
        if decision is None:
            return
        if decision.vary_origin:
            # We are echoing a specific origin back — the response varies by
            # Origin and must be marked so caches never serve one origin's
            # Access-Control-Allow-Origin to another.
            merge_vary(response, "Origin")
        response.headers["access-control-allow-origin"] = decision.allow_origin
        response.headers["access-control-allow-methods"] = self._methods_joined
        response.headers["access-control-allow-headers"] = self._headers_joined
        # Access-Control-Expose-Headers only applies to actual responses, not
        # preflight — it tells the browser which response headers JS may read.
        if not preflight and self._expose_headers_str:
            response.headers["access-control-expose-headers"] = self._expose_headers_str
        if decision.allow_credentials:
            response.headers["access-control-allow-credentials"] = "true"


@dataclass(slots=True)
class LoggingMiddleware:
    """Request/response logging."""

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it logs method, path and status, none of "
            "which another middleware establishes. Register it outermost "
            "to have it see rejected requests too."
        )
    )

    async def __call__(self, request, call_next):
        start = time.monotonic()
        response = await call_next(request)
        elapsed = time.monotonic() - start
        _logger.info(
            "{method} {path} → {status} ({elapsed:.3f}s)",
            method=request.method,
            path=request.path,
            status=response.status,
            elapsed=elapsed,
        )
        return response


class TimingMiddleware:
    """Adds X-Response-Time header. Stateless — no fields needed."""

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it measures whatever it wraps. Where it sits "
            "decides WHAT is timed, not whether the timing is correct."
        )
    )

    async def __call__(self, request, call_next):
        start = time.monotonic()
        response = await call_next(request)
        elapsed = time.monotonic() - start
        response.headers["x-response-time"] = f"{elapsed:.6f}s"
        return response


@dataclass(slots=True)
class SecurityHeadersMiddleware:
    """Add common security headers to all responses.

    Reads defaults from conf.py settings (X_FRAME_OPTIONS, SECURE_CROSS_ORIGIN_OPENER_POLICY,
    SECURE_CSP, SECURE_CONTENT_TYPE_NOSNIFF, SECURE_REFERRER_POLICY, SECURE_SSL_REDIRECT,
    SECURE_REDIRECT_EXEMPT, SECURE_SSL_HOST, SECURE_PROXY_SSL_HEADER).
    Constructor parameters override conf.py values.

    Usage:
        app.use(SecurityHeadersMiddleware())
        app.use(SecurityHeadersMiddleware(hsts=True))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it writes response headers from settings "
            "alone. Register it outermost so the headers are set on error "
            "responses an inner middleware produced too."
        )
    )

    content_type_nosniff: bool | None = None
    frame_options: str | None = None
    hsts: bool = False
    hsts_max_age: int = 31536000
    csp: str | dict[str, str] | None = None
    referrer_policy: str | None = None
    permissions_policy: str | None = None
    cross_origin_opener_policy: str | None = None
    ssl_redirect: bool | None = None
    ssl_host: str | None = None
    proxy_ssl_header: str | None = None
    redirect_exempt: list[str] | None = None
    # Immutable, so the application's pin of this middleware reaches them
    # (immortal.pin_dataclass_fields): every request reads all three.
    _headers: frozendict[str, str] = field(init=False, default=frozendict())
    _redirect_exempt_patterns: tuple[re.Pattern[str], ...] = field(
        init=False, default=()
    )
    _disallowed_agent_patterns: tuple[re.Pattern[str], ...] = field(
        init=False, default=()
    )
    _ssl_redirect: bool = field(init=False, default=False)
    _ssl_host: str = field(init=False, default="")
    _proxy_ssl_header: str = field(init=False, default="")
    _prepend_www: bool = field(init=False, default=False)
    _allowed_hosts: tuple[str, ...] = field(init=False, default=())

    def __post_init__(self):
        # Resolve from conf.py settings, constructor params override
        nosniff = (
            self.content_type_nosniff
            if self.content_type_nosniff is not None
            else get_setting("SECURE_CONTENT_TYPE_NOSNIFF")
        )
        frame_opt = (
            self.frame_options
            if self.frame_options is not None
            else get_setting("X_FRAME_OPTIONS")
        )
        coop = (
            self.cross_origin_opener_policy
            if self.cross_origin_opener_policy is not None
            else get_setting("SECURE_CROSS_ORIGIN_OPENER_POLICY")
        )
        ref_policy = (
            self.referrer_policy
            if self.referrer_policy is not None
            else get_setting("SECURE_REFERRER_POLICY")
        )
        csp_value = self.csp if self.csp is not None else get_setting("SECURE_CSP")
        self._ssl_redirect = (
            self.ssl_redirect
            if self.ssl_redirect is not None
            else get_setting("SECURE_SSL_REDIRECT")
        )
        self._ssl_host = (
            self.ssl_host
            if self.ssl_host is not None
            else get_setting("SECURE_SSL_HOST")
        )
        self._proxy_ssl_header = (
            self.proxy_ssl_header
            if self.proxy_ssl_header is not None
            else get_setting("SECURE_PROXY_SSL_HEADER")
        )

        self._prepend_www = get_setting("PREPEND_WWW")
        # Snapshot ALLOWED_HOSTS so the SSL / PREPEND_WWW redirects can
        # validate the client-controlled Host header before building a
        # Location from it — otherwise `Host: evil.com` yields an
        # open-redirect (https://evil.com/...).
        self._allowed_hosts = tuple(get_setting("ALLOWED_HOSTS") or ())

        exempt = (
            self.redirect_exempt
            if self.redirect_exempt is not None
            else get_setting("SECURE_REDIRECT_EXEMPT")
        )
        self._redirect_exempt_patterns = tuple(re.compile(p) for p in exempt)

        # DISALLOWED_USER_AGENTS: compile regex patterns for blocking
        disallowed_agents = get_setting("DISALLOWED_USER_AGENTS")
        self._disallowed_agent_patterns = tuple(
            re.compile(p) for p in disallowed_agents
        )

        hsts_seconds = (
            self.hsts_max_age if self.hsts else get_setting("SECURE_HSTS_SECONDS")
        )
        # The one security-header set (also used by the Django adapter).
        self._headers = frozendict(
            build_security_headers(
                nosniff=nosniff,
                frame_options=frame_opt,
                hsts_seconds=hsts_seconds,
                hsts_include_subdomains=get_setting("SECURE_HSTS_INCLUDE_SUBDOMAINS"),
                hsts_preload=get_setting("SECURE_HSTS_PRELOAD"),
                csp=csp_value,
                referrer_policy=ref_policy,
                permissions_policy=self.permissions_policy,
                cross_origin_opener_policy=coop,
            )
        )

    def _is_secure(self, request) -> bool:
        """Check if request is secure, considering proxy SSL header."""
        if self._proxy_ssl_header:
            header_val = request.headers.get(self._proxy_ssl_header.lower(), "")
            if header_val == "https":
                return True
        if request.scope:
            return request.scope.get("scheme") == "https"
        return request.headers.get("x-forwarded-proto") == "https"

    def _is_exempt(self, path: str) -> bool:
        """Check if path is exempt from SSL redirect."""
        for pattern in self._redirect_exempt_patterns:
            if pattern.search(path):
                return True
        return False

    def _host_allowed(self, host: str) -> bool:
        """Validate a client-supplied Host header against ALLOWED_HOSTS.

        Django-style matching: an exact hostname, a leading-dot pattern
        (".example.com" matches example.com and any subdomain), or "*"
        (matches anything). The port and any IPv6 brackets are stripped
        before comparison. Used to gate host-derived redirects so a
        forged Host header cannot drive an open redirect.
        """
        if not host:
            return False
        # No explicit allowlist configured (dev default): permit the host. A
        # same-host scheme/www redirect is not an open redirect, and gating it
        # here would break the redirect entirely when ALLOWED_HOSTS is unset.
        # A CONFIGURED allowlist still enforces (a forged Host is rejected).
        if not self._allowed_hosts:
            return True
        # Strip port. For bracketed IPv6 (`[::1]:8000`) only the trailing
        # `:port` after the closing bracket is a port separator.
        if host.startswith("["):
            bare = host.partition("]")[0].lstrip("[")
        else:
            bare = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        bare = bare.lower().rstrip(".")
        for pattern in self._allowed_hosts:
            pat = pattern.lower()
            if pat == "*":
                return True
            if pat.startswith("."):
                # ".example.com" matches example.com and *.example.com
                if bare == pat[1:] or bare.endswith(pat):
                    return True
            elif bare == pat:
                return True
        return False

    async def __call__(self, request, call_next):
        # Host-header validation. When an ALLOWED_HOSTS allowlist is configured,
        # reject a request whose effective Host is not on it BEFORE any app code
        # runs. request.host (which honors USE_X_FORWARDED_HOST) is what views use
        # to build absolute URLs — password-reset / email-verification links,
        # redirects — and what response caches key on, so an unvalidated forged
        # Host is a header-injection / web-cache-poisoning / account-takeover
        # vector. Django rejects the identical case with 400; we now match. Dev
        # (empty allowlist) intentionally stays open so localhost just works.
        if self._allowed_hosts and not self._host_allowed(request.host):
            return Response.error(400, "Bad Request (invalid Host header)")

        # DISALLOWED_USER_AGENTS check
        if self._disallowed_agent_patterns:
            user_agent = request.headers.get("user-agent", "")
            for pattern in self._disallowed_agent_patterns:
                if pattern.search(user_agent):
                    return Response.error(403, "Forbidden")

        # PREPEND_WWW redirect check. The Host header is client-controlled,
        # so only build a Location from it when it passes ALLOWED_HOSTS —
        # otherwise a forged Host drives an open redirect.
        if self._prepend_www:
            host = request.headers.get("host", "")
            if host and not host.startswith("www.") and self._host_allowed(host):
                scheme = "https" if self._is_secure(request) else "http"
                redirect_url = f"{scheme}://www.{host}{request.path}"
                return Response.redirect(redirect_url, status=301)

        # SSL redirect check. Prefer the configured canonical SSL host; only
        # fall back to the request Host header when it is an allowed host.
        if self._ssl_redirect and not self._is_secure(request):
            if not self._is_exempt(request.path):
                host = self._ssl_host
                if not host:
                    req_host = request.headers.get("host", "")
                    host = req_host if self._host_allowed(req_host) else ""
                if host:
                    redirect_url = f"https://{host}{request.path}"
                    return Response.redirect(redirect_url, status=301)

        response = await call_next(request)
        for k, v in self._headers.items():
            response.headers.setdefault(k, v)
        return response


def _gzip_acceptable(accept_encoding):
    """Decide whether gzip may be used per an Accept-Encoding header.

    Parses the header into (token, q) pairs (RFC 9110 quality values)
    and honors explicit refusal — unlike a bare ``"gzip" in header``
    substring test, which would wrongly compress for ``gzip;q=0``,
    ignore a ``*`` wildcard, and mis-handle ``identity;q=0``. gzip is
    acceptable when it appears with q>0; failing that, a ``*`` with q>0
    permits it (unless gzip was explicitly listed at q=0). Tokens are
    matched case-insensitively so ``GZIP`` is honored.

    A module-level function rather than a ``@staticmethod`` on the
    middleware, because ``self._gzip_acceptable(...)`` cannot be
    specialised: a staticmethod is a non-overriding descriptor, which
    ``_Py_Specialize_LoadAttr`` declines outright (``case NON_OVERRIDING``
    with no instance shadow returns without specialising, CPython 3.14
    ``Python/specialize.c:1294``). The read then runs the generic
    ``PyObject_GetAttr`` and takes the middleware instance's per-object
    critical section on every request — and the middleware instance is
    shared by all twenty-four server threads. Reached as a global, it is a
    ``LOAD_GLOBAL`` of a deferred-refcounted function instead.
    """
    gzip_q = None
    star_q = None
    for part in accept_encoding.split(","):
        part = part.strip()
        if not part:
            continue
        token, _, params = part.partition(";")
        token = token.strip().lower()
        q = 1.0
        if params:
            for param in params.split(";"):
                param = param.strip()
                if param[:2].lower() == "q=":
                    try:
                        q = float(param[2:])
                    except ValueError:
                        q = 1.0
                    break
        if token == "gzip":
            gzip_q = q
        elif token == "*":
            star_q = q
    if gzip_q is not None:
        return gzip_q > 0
    if star_q is not None:
        return star_q > 0
    return False


def _response_has_header(response, name):
    """Case-insensitive presence check over the response header dict.

    Module-level for the same reason as :func:`_gzip_acceptable`.
    """
    return any(k.lower() == name for k in response.headers)


_SHARED_DIRECTIVES = immortal(frozenset({"public", "s-maxage"}))
_UNSHARED_DIRECTIVES = immortal(frozenset({"private", "no-store"}))


def _shared_cacheable(response) -> bool:
    """Whether the response is the same answer for every client: its
    Cache-Control says ``public`` or ``s-maxage`` (RFC 9111 §5.2.2.9-10, a
    shared cache may store it) and nothing says ``private`` or ``no-store``.
    Every Cache-Control header counts, whatever its spelling — a second
    header adding ``private`` makes the response the client's own."""
    names: frozenset[str] = frozenset()
    for key, value in response.headers.items():
        if key.lower() == "cache-control":
            names |= split_directive_names(value)
    if not names:
        return False
    # Membership, not `names & _SHARED_DIRECTIVES`: a set operation locks both
    # operands on the free-threaded build, so every response on every thread
    # took the lock of the same module-level set — 398 of the 450 lock waits
    # left in a native sample of HyperNews `/` once its slot reads were pinned.
    shared = False
    for name in names:
        if name in _UNSHARED_DIRECTIVES:
            return False
        if name in _SHARED_DIRECTIVES:
            shared = True
    return shared


def _response_is_encoded(response) -> bool:
    """True when the response body is already content-encoded.

    Response headers are a plain dict, so the lookup is case-insensitive by
    scan. Module-level for the same reason as :func:`_gzip_acceptable`: the
    version middleware asks this once per HTML response it injects into, and
    a staticmethod reached through ``self`` is a read that never specialises.
    """
    for k, v in response.headers.items():
        if k.lower() == "content-encoding" and v:
            return True
    return False


@dataclass(slots=True)
class CompressionMiddleware(BodyEncoder):
    """Gzip compression for responses above a minimum size.

    Checks Accept-Encoding header and compresses response body with gzip.
    Skips already-compressed content types (images, video, etc.).

    Declares the :class:`BodyEncoder` capability: it rewrites the response
    body into an encoded form, so anything that needs the decoded bytes must
    be registered AFTER it (inside it).

    Usage:
        app.use(CompressionMiddleware(min_size=500))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement of its own: it declares the BodyEncoder "
            "capability instead, and the middlewares that need decoded "
            "bytes state their constraint against that."
        )
    )

    min_size: int = 500
    level: int = 6
    _skip_types: frozenset = field(
        init=False,
        default=frozenset(
            {
                "image/",
                "video/",
                "audio/",
                "application/zip",
                "application/gzip",
                "application/x-bzip2",
            }
        ),
    )

    def _breach_unsafe(self, response):
        """Refuse to compress responses that likely reflect a per-user secret
        alongside attacker-influenced input.

        When a body contains both a secret (a CSRF token, a session id) and
        text the attacker controls, compressing it turns the response SIZE
        into an oracle: the attacker submits a guess, and the body shrinks
        whenever the guess matches a prefix of the secret, recovering it a
        byte at a time over many requests. We cannot tell which bodies are
        vulnerable, so we skip on two conservative signals:

          * an RFC 9111 ``no-transform`` Cache-Control directive, which by
            spec forbids any content-coding change (must always be honored);
          * a ``Set-Cookie`` header, a strong marker of authenticated /
            per-user content.

        Ordinary cacheable public responses (no cookie, no ``no-transform``)
        are still compressed.
        """
        # Set-Cookie: structured list (set_cookie) or a directly-assigned
        # header value, either case.
        if response._cookies or _response_has_header(response, "set-cookie"):
            return True
        cache_control = (
            response.headers.get("cache-control")
            or response.headers.get("Cache-Control")
            or ""
        )
        return "no-transform" in split_directive_names(cache_control)

    async def __call__(self, request, call_next):
        accept = request.headers.get("accept-encoding", "")
        if not _gzip_acceptable(accept):
            return await call_next(request)

        response = await call_next(request)

        # Status guard: only transform ordinary full-body 2xx responses.
        # A 206 Partial Content carries a Content-Range describing offsets
        # into the UNCOMPRESSED body; gzipping it changes the byte length
        # and invalidates that range (produces a corrupt ranged download).
        # 204 No Content has no body to compress. Anything outside 2xx
        # (redirects, 304 Not Modified, errors) is left untouched too.
        if not (200 <= response.status < 300) or response.status in (204, 206):
            return response
        if _response_has_header(response, "content-range"):
            return response

        ct = response.headers.get("content-type", "")
        if any(ct.startswith(skip) for skip in self._skip_types):
            return response
        if "content-encoding" in response.headers:
            return response
        # BREACH: never compress responses likely to carry a per-user secret,
        # and always honor a no-transform directive. See _breach_unsafe.
        if self._breach_unsafe(response):
            return response

        if response.is_streaming:
            # Compress streaming responses chunk-by-chunk so we don't buffer
            # the entire body in memory before sending — important for SSE,
            # large file downloads, and any open-ended iterator. Drop the
            # Content-Length header since the compressed size is unknown.
            response._stream_iter = _GzipStream.over(response._stream_iter, self.level)
            response.headers["content-encoding"] = "gzip"
            response.headers.pop("content-length", None)
            merge_vary(response, "Accept-Encoding")
            return response

        if len(response.body) < self.min_size:
            return response

        compressed = _gzip.compress(response.body, compresslevel=self.level)
        if len(compressed) < len(response.body):
            response.body = compressed
            response.headers["content-encoding"] = "gzip"
            response.headers["content-length"] = str(len(compressed))
            merge_vary(response, "Accept-Encoding")

        return response


@dataclass(slots=True, init=False)
class _BytesAccumulator:
    """Minimal write-only buffer for GzipFile streaming output.

    Built once per compressed streaming response, so its constructor is on a
    request path: written out because the generated one reads the buffer's
    default factory out of a shared closure cell.
    """

    data: bytearray = field(default_factory=bytearray)

    def __init__(self, data: bytearray | None = None) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        self.data = bytearray() if data is None else data

    def write(self, b: bytes) -> int:
        self.data.extend(b)
        return len(b)

    def flush(self) -> None:
        pass


# What a sync body's ``next(..., default)`` answers once it is exhausted.
_SYNC_BODY_END = immortal(object())


@dataclass(slots=True, eq=False)
class _GzipStream:
    """A streamed body gzip-compressed chunk by chunk (``CompressionMiddleware``).

    Each step pulls one chunk of the wrapped body, writes it through the
    compressor with a sync flush and hands on what that produced; the end of
    the body emits the gzip trailer. The wrapped body is an async iterator
    (``Response.stream``) or a plain iterable (``is_async`` False).

    A class, never an async generator: the wrapper is what a consumer closes
    (the client went away, the native chunk loop's ``close()``, the chain
    releasing a response it dropped), and a generator closed before its first
    step runs none of its code, while ``async for`` never closes its source —
    the wrapped body (an upstream connection, a gateway relay, a file) would
    wait for the collector, which cannot run an async ``finally``.
    :meth:`aclose` releases it whether or not a step ran, exactly once.
    """

    source: AsyncIterator[bytes | str] | Iterator[bytes | str]
    is_async: bool
    buf: _BytesAccumulator
    compressor: _gzip.GzipFile
    ended: bool = False
    closed: bool = False

    @classmethod
    def over(
        cls,
        body: AsyncIterable[bytes | str] | Iterable[bytes | str],
        level: int,
    ) -> _GzipStream:
        buf = _BytesAccumulator()
        compressor = _gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=level)
        if isinstance(body, AsyncIterable):
            return cls(aiter(body), True, buf, compressor)
        return cls(iter(body), False, buf, compressor)

    def __aiter__(self) -> _GzipStream:
        return self

    async def __anext__(self) -> bytes:
        if self.ended or self.closed:
            raise StopAsyncIteration
        data = self.buf.data
        compressor = self.compressor
        while True:
            if self.is_async:
                try:
                    chunk = await self.source.__anext__()
                except StopAsyncIteration:
                    chunk = _SYNC_BODY_END
            else:
                chunk = next(self.source, _SYNC_BODY_END)
            if chunk is _SYNC_BODY_END:
                self.ended = True
                compressor.close()  # emits the gzip trailer
                if not data:
                    raise StopAsyncIteration
            else:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                compressor.write(chunk)
                compressor.flush(_gzip.zlib.Z_SYNC_FLUSH)
                if not data:
                    continue
            out = bytes(data)
            data.clear()
            return out

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        source = self.source
        if self.is_async:
            await aclose_stream(source)
            return
        # dynamic-attr: close is the sync-generator capability of the Iterator protocol, absent on a plain iterator (a list's)
        close = getattr(source, "close", None)
        if close is not None:
            close()


# Built once per compressed streaming response on every worker thread
# (free-threading rule: pin hot classes).
pin_class(_GzipStream)


#: The form field a CSRF token travels in by default. A request body read as a
#: form (``hyperdjango.body``) drops it: it is transport, not content.
CSRF_FORM_FIELD = "_csrf_token"


def _carries_session_cookie(request, session_cookies: frozenset[str]) -> bool:
    """Whether the request carries any of ``session_cookies`` — the ambient
    credentials a browser attaches to a forged cross-site request on its own."""
    cookies = request.cookies
    for name in session_cookies:
        if name in cookies:
            return True
    return False


def _presents_key_without_session(request, session_cookies: frozenset[str]) -> bool:
    """Whether the request's only credential is an API key it presents itself.

    A key travels in ``Authorization: Bearer <key>`` or ``X-API-Key`` — headers
    a cross-site form or navigation cannot set — and the request carries none
    of ``session_cookies``, the ambient credentials a browser would attach to a
    forged request on its own.
    """
    if _carries_session_cookie(request, session_cookies):
        return False
    headers = request.headers
    if headers.get("x-api-key"):
        return True
    scheme, _, value = headers.get("authorization", "").partition(" ")
    return scheme.lower() == "bearer" and bool(value.strip())


@dataclass(slots=True)
class CSRFMiddleware:
    """CSRF protection using double-submit cookie pattern.

    Safe methods (GET, HEAD, OPTIONS) pass through.
    Unsafe methods require valid CSRF token in header or form field.

    On a safe request that carries no CSRF cookie yet, the token the response
    will set is published on ``request.cookies[CSRF_COOKIE_NAME]`` BEFORE the
    handler runs, so a first-time visitor's form renders the real token and
    their first POST validates. Templates and handlers therefore read the token
    from ``request.cookies`` on every request, first visit or not.

    Reads defaults from conf.py settings (CSRF_COOKIE_NAME, CSRF_COOKIE_DOMAIN,
    CSRF_COOKIE_PATH, CSRF_COOKIE_AGE_SECONDS, CSRF_HEADER_NAME, CSRF_TRUSTED_ORIGINS,
    CSRF_COOKIE_SECURE, CSRF_COOKIE_HTTPONLY, CSRF_COOKIE_SAMESITE).
    Constructor parameters override conf.py values.

    Usage:
        app.use(CSRFMiddleware(secret="your-secret"))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: the double-submit check reads its own cookie "
            "and header directly and never consults request.user, so it is "
            "correct on either side of an identity establisher."
        )
    )

    SAFE_METHODS: frozenset = field(
        init=False, default=frozenset({"GET", "HEAD", "OPTIONS"})
    )

    # No hardcoded default: a CSRF secret baked into this (public, open-source)
    # file would be known to every attacker who reads the repo, letting them mint
    # valid CSRF tokens and defeat the protection entirely. Left empty here and
    # resolved from configured secrets in __post_init__ (fail-closed on a
    # placeholder/empty result). See _FORBIDDEN_SECRETS.
    secret: str = ""
    cookie_name: str | None = None
    header_name: str | None = None
    field_name: str = CSRF_FORM_FIELD
    cookie_domain: str | None = None
    cookie_path: str | None = None
    cookie_age: int | None = None
    cookie_secure: bool | None = None
    cookie_httponly: bool | None = None
    cookie_samesite: str | None = None
    trusted_origins: list[str] | None = None
    exempt_paths: set[str] = field(default_factory=set)
    exempt_prefixes: set[str] = field(default_factory=set)
    # The cookies that carry an ambient identity — the session. When named, an
    # unsafe request that presents an API key (``Authorization: Bearer`` or
    # ``X-API-Key``) and carries none of them is not checked: a forged
    # cross-site request can ride only what the browser attaches on its own,
    # and without a session cookie the request's one identity is the key it
    # presents, which the key authentication then accepts or refuses with a
    # 401. A key-carrying request that ALSO carries a session cookie is
    # checked like any other, because the key does not replace the session as
    # its identity. Empty (the default) exempts nothing.
    session_cookies: frozenset[str] = frozenset()
    # Check ONLY the unsafe requests that carry one of ``session_cookies``. A
    # forged cross-site request can ride only a credential the browser
    # attaches on its own, and for an application whose clients present
    # their credential on each request (an API) that credential is the
    # session cookie and nothing else; a request without it is passed, and
    # the token cookie is minted on its response when the client has none, so
    # a client that has just signed in holds the token its next cookie
    # request must echo. Requires ``session_cookies``.
    ambient_only: bool = False
    # The exempt prefixes, matched on a segment boundary ("/admin" exempts
    # /admin/... and never /administrator).
    _exempt_prefixes: PathPrefixes = field(init=False, default=NO_PREFIXES)
    _cookie_name: str = field(init=False, default="")
    _header_name: str = field(init=False, default="")
    _cookie_domain: str = field(init=False, default="")
    _cookie_path: str = field(init=False, default="/")
    _cookie_age: int = field(init=False, default=31449600)
    _cookie_secure: bool = field(init=False, default=False)
    _cookie_httponly: bool = field(init=False, default=True)
    _cookie_samesite: str = field(init=False, default="Lax")
    # The resolved attribute set of the token cookie, in one frozen value, so
    # any future clear of it is written at the scope the mint used rather than
    # at delete_cookie's defaults.
    _cookie_policy: CookiePolicy = field(
        init=False, repr=False, default=CookiePolicy(name="csrftoken")
    )
    # The resolved secret as HMAC key bytes, encoded once and pinned, so the
    # per-request sign and verify read a pinned object instead of taking a
    # reference on (and encoding) a secret string every thread shares.
    _signing_key: bytes = field(init=False, repr=False, default=b"")
    _trusted_origins: tuple[str, ...] = field(init=False, default=())
    # Pre-parsed origin patterns for O(1) exact match + fast wildcard check
    _exact_origins: frozenset[str] = field(init=False, default_factory=frozenset)
    _wildcard_origins: tuple[tuple[str, str], ...] = field(
        init=False, default=()
    )  # (scheme, domain)

    # Placeholder/empty secrets that must never sign CSRF tokens — a token signed
    # with a well-known or empty key is trivially forgeable by anyone who reads
    # the (public) source, defeating CSRF protection. Mirrors the same guard in
    # PasswordResetTokenGenerator.
    _FORBIDDEN_SECRETS: frozenset = field(
        init=False,
        default=frozenset(
            {"", "csrf-secret-change-me", "change-me", "changeme", "secret", "default"}
        ),
    )

    def __post_init__(self):
        if self.ambient_only and not self.session_cookies:
            raise ValueError(
                "CSRFMiddleware(ambient_only=True) checks the requests that "
                "carry a session cookie, so it needs session_cookies= naming "
                "them; without them it would check nothing."
            )
        # Resolve the signing secret: an explicit strong secret wins; otherwise
        # fall back to configured CSRF_SECRET/SESSION_SECRET/SECRET_KEY (which are
        # a per-process random value at worst — never a source-known constant).
        # Fail closed if nothing usable is configured.
        resolved = self.secret
        if not resolved or resolved.strip().lower() in self._FORBIDDEN_SECRETS:
            resolved = (
                get_setting("CSRF_SECRET")
                or get_setting("SESSION_SECRET")
                or get_setting("SECRET_KEY")
                or ""
            )
        if not resolved or resolved.strip().lower() in self._FORBIDDEN_SECRETS:
            raise ValueError(
                "CSRFMiddleware requires a real secret. Pass secret=<strong random> "
                "or set SECRET_KEY / CSRF_SECRET; the built-in placeholder is refused "
                "because a secret in public source makes CSRF tokens forgeable."
            )
        self.secret = resolved
        self._signing_key = signing_key(resolved)

        self._cookie_name = (
            self.cookie_name
            if self.cookie_name is not None
            else get_setting("CSRF_COOKIE_NAME")
        )
        self._cookie_domain = (
            self.cookie_domain
            if self.cookie_domain is not None
            else get_setting("CSRF_COOKIE_DOMAIN")
        )
        self._cookie_path = (
            self.cookie_path
            if self.cookie_path is not None
            else get_setting("CSRF_COOKIE_PATH")
        )
        self._cookie_age = (
            self.cookie_age
            if self.cookie_age is not None
            else get_setting("CSRF_COOKIE_AGE_SECONDS")
        )
        self._cookie_secure = (
            self.cookie_secure
            if self.cookie_secure is not None
            else get_setting("CSRF_COOKIE_SECURE")
        )
        self._cookie_httponly = (
            self.cookie_httponly
            if self.cookie_httponly is not None
            else get_setting("CSRF_COOKIE_HTTPONLY")
        )
        self._cookie_samesite = (
            self.cookie_samesite
            if self.cookie_samesite is not None
            else get_setting("CSRF_COOKIE_SAMESITE")
        )
        self._cookie_policy = CookiePolicy(
            name=self._cookie_name,
            max_age=self._cookie_age,
            path=self._cookie_path,
            domain=self._cookie_domain or None,
            httponly=self._cookie_httponly,
            secure=self._cookie_secure,
            samesite=self._cookie_samesite,
        )
        self._trusted_origins = tuple(
            self.trusted_origins
            if self.trusted_origins is not None
            else get_setting("CSRF_TRUSTED_ORIGINS")
        )
        # Normalize header name: conf stores as "X-CSRFToken", we need lowercase for header lookup
        raw_header = (
            self.header_name
            if self.header_name is not None
            else get_setting("CSRF_HEADER_NAME")
        )
        self._header_name = raw_header.lower()
        self._exempt_prefixes = PathPrefixes.of(
            self.exempt_prefixes, what="CSRFMiddleware exempt_prefixes"
        )
        # Pre-parse trusted origins: split into exact set + wildcard list
        exact = set()
        wildcards = []
        for origin in self._trusted_origins:
            if origin.startswith("https://*.") or origin.startswith("http://*."):
                scheme_end = origin.index("://")
                scheme = origin[:scheme_end]
                domain = origin[scheme_end + 5 :]  # skip "://*."
                wildcards.append((scheme, domain))
            else:
                exact.add(origin)
        self._exact_origins = frozenset(exact)
        self._wildcard_origins = tuple(wildcards)

    def _generate_token(self):
        token = token_urlsafe(32)
        sig = hmac_sha256_hex_truncated(self._signing_key, token.encode(), 16)
        return f"{token}.{sig}"

    def _validate_token(self, token):
        if not token or "." not in token:
            return False
        data, sig = token.rsplit(".", 1)
        if not sig.isascii():
            return False  # Valid signatures are always hex (ASCII)
        return hmac_sha256_verify_truncated(
            self._signing_key, data.encode("utf-8", errors="replace"), sig, 16
        )

    def _origin_is_trusted(self, request) -> bool:
        """Check if the request origin is in CSRF_TRUSTED_ORIGINS.

        Uses pre-parsed frozenset for O(1) exact match, then checks
        wildcard patterns only if no exact match found.
        """
        if not self._trusted_origins:
            return False
        origin = request.headers.get("origin", "")
        if not origin:
            return False
        # O(1) exact match
        if origin in self._exact_origins:
            return True
        # Wildcard subdomain matching (pre-parsed scheme + domain)
        if self._wildcard_origins and "://" in origin:
            scheme_end = origin.index("://")
            # bounded: both halves of the Origin header, which is part of the
            # request head — the native server refuses a head that does not fit
            # its 8 KiB connection buffer with 431
            origin_scheme = origin[:scheme_end]
            # bounded: the remainder of that same header value
            origin_host = origin[scheme_end + 3 :]
            for trusted_scheme, trusted_domain in self._wildcard_origins:
                if origin_scheme == trusted_scheme and (
                    origin_host == trusted_domain
                    or origin_host.endswith("." + trusted_domain)
                ):
                    return True
        return False

    async def __call__(self, request, call_next):
        existing_token = request.cookies.get(self._cookie_name)
        if not existing_token:
            existing_token = self._generate_token()

        if request.method in self.SAFE_METHODS:
            had_cookie = bool(request.cookies.get(self._cookie_name))
            if not had_cookie:
                # Publish the token this response is ABOUT to set, on the
                # request, before the handler runs. A first-time visitor's
                # form otherwise renders an empty token (the cookie only
                # exists on the response) and their first POST is a 403 —
                # every template reads the token from request.cookies, so
                # that is where the minted one belongs. Cookie semantics are
                # unchanged: the same value is set exactly once, below.
                request.cookies[self._cookie_name] = existing_token
            response = await call_next(request)
            # A response its handler declared shared-cacheable (``public``)
            # is the same for every client: minting this client's token onto
            # it would either poison a shared cache with one client's cookie
            # or, as the cache rules require, make it uncacheable. Such a
            # page renders no form, so it mints nothing; the client's next
            # page that does mints the token.
            if not had_cookie and not _shared_cacheable(response):
                self._cookie_policy.apply(response, existing_token)
                # This response is specific to the client we just minted a
                # token for — the rendered body normally embeds the very token
                # in the cookie. Declare the dependency so any shared cache
                # between us and the browser keys on the Cookie header instead
                # of cross-serving one client's token to the next.
                merge_vary(response, "Cookie")
            return response

        if request.path in self.exempt_paths:
            return await call_next(request)

        if self._exempt_prefixes.matches(request.path):
            return await call_next(request)

        # A surface that checks its own token (HyperAdmin) declared itself on
        # the router; judging its form field by this layer's cookie would
        # refuse every one of its writes.
        if request.app is not None and request.app.router.owns_csrf(request.path):
            return await call_next(request)

        if request.api_key_valid:
            return await call_next(request)

        if self.ambient_only and not _carries_session_cookie(
            request, self.session_cookies
        ):
            had_cookie = bool(request.cookies.get(self._cookie_name))
            response = await call_next(request)
            if not had_cookie and not _shared_cacheable(response):
                self._cookie_policy.apply(response, existing_token)
                merge_vary(response, "Cookie")
            return response

        if self.session_cookies and _presents_key_without_session(
            request, self.session_cookies
        ):
            return await call_next(request)

        # Trusted origins skip CSRF token check
        if self._origin_is_trusted(request):
            return await call_next(request)

        token = request.headers.get(self._header_name)
        if not token:
            # Parse form body to extract CSRF token from form fields
            form_data = await request.form()
            if form_data:
                form_tokens = form_data.get(self.field_name, [])
                token = form_tokens[0] if form_tokens else None

        cookie_token = request.cookies.get(self._cookie_name)

        # Double-submit pattern: token must match cookie AND be validly signed
        if not token or not cookie_token:
            _csrf_violations_total.inc_tuple(("missing",))
            sec_log = _get_security_log()
            if sec_log is not None:
                try:
                    await sec_log.log_from_request(
                        _SecurityEvent.CSRF_VIOLATION,
                        request,
                        detail="token missing",
                    )
                # blind-except: SecurityLog audit write is best-effort telemetry; a logging-backend failure is warned about but must not break CSRF handling.
                except Exception as e:
                    _logger.warning("SecurityLog.log_from_request failed: {err}", err=e)
            return Response.error(403, "CSRF token missing")
        if not hmac.compare_digest(token, cookie_token):
            _csrf_violations_total.inc_tuple(("mismatch",))
            sec_log = _get_security_log()
            if sec_log is not None:
                try:
                    await sec_log.log_from_request(
                        _SecurityEvent.CSRF_VIOLATION,
                        request,
                        detail="token mismatch",
                    )
                # blind-except: SecurityLog audit write is best-effort telemetry; a logging-backend failure is warned about but must not break CSRF handling.
                except Exception as e:
                    _logger.warning("SecurityLog.log_from_request failed: {err}", err=e)
            return Response.error(403, "CSRF token mismatch")

        # Verify the server-minted HMAC signature on BOTH the cookie token and
        # the submitted token. Equality alone (plain double-submit) is
        # bypassable: an attacker who can plant a cookie can echo the same value
        # in the header/form. Requiring a valid signature means only tokens this
        # server issued (via _generate_token) are accepted.
        if not self._validate_token(cookie_token) or not self._validate_token(token):
            _csrf_violations_total.inc_tuple(("bad_signature",))
            sec_log = _get_security_log()
            if sec_log is not None:
                try:
                    await sec_log.log_from_request(
                        _SecurityEvent.CSRF_VIOLATION,
                        request,
                        detail="token signature invalid",
                    )
                # blind-except: SecurityLog audit write is best-effort telemetry; a logging-backend failure is warned about but must not break CSRF handling.
                except Exception as e:
                    _logger.warning("SecurityLog.log_from_request failed: {err}", err=e)
            return Response.error(403, "CSRF token invalid")

        return await call_next(request)


# ---------------------------------------------------------------------------
# Version middleware — X-App-Version header + HTMX mismatch detection
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class VersionMiddleware:
    """Version cohort headers + operator-owned stale-client policy.

    Response side, on every response:

    - ``X-App-Version`` — the version that produced this response.
    - ``X-App-Version-Action`` — the OPERATOR's policy for what a stale
      client should do (``prompt`` | ``reload`` | ``warn`` | ``ignore``),
      resolved from ``APP_VERSION_MISMATCH``. Emitted even for ``ignore``,
      because that value is itself a directive telling already-instrumented
      older clients to stand down.

    HTML responses additionally get ``window.__hyperAppVersion`` plus the
    ``window.hyperVersion`` API before ``</head>``, and the mismatch /
    cohort-broadcast script before ``</body>``.

    Request side (when ``APP_VERSION_CLIENT_BROADCAST`` is on): parses the
    client's own version from ``X-Client-Version`` / ``hyper_client_version``
    onto ``request.client_version`` and bumps
    ``hyperdjango_version_skew_requests_total{relation}``.

    Ordering: HTML injection needs the DECODED body, so this middleware must
    see the response before any :class:`BodyEncoder` encodes it — i.e. it must
    be the INNER one (registered with ``app.use()`` AFTER every encoder).
    A response that already carries ``Content-Encoding`` is skipped at
    runtime, and the declared ``middleware_order`` rejects the wrong order at
    startup.

    Performance: the version string and pre-built HTML injection snippet are
    cached. Only a single string comparison detects staleness. The per-request
    hot path for JSON/API responses is two dict assignments.

    Settings:
        ``APP_VERSION_HEADER`` (bool, default True) — emit headers on all responses.
        ``APP_VERSION_MISMATCH`` (str, default "prompt") — client action on mismatch:
            "prompt" shows a user-initiated reload banner, "reload" reloads at
            the next navigation boundary, "warn" logs to console, "ignore"
            disables mismatch script injection entirely.
        ``APP_VERSION_CLIENT_BROADCAST`` (bool, default True) — gates the whole
            cohort-broadcast feature (client header + cookie, inbound parse,
            skew metric).
    """

    _enabled: bool = field(default=True, init=False, repr=False)
    _inject_script: bool = field(default=True, init=False, repr=False)
    _inject_html: bool = field(default=True, init=False, repr=False)
    _broadcast: bool = field(default=True, init=False, repr=False)
    _mismatch_action: str = field(default="prompt", init=False, repr=False)
    _action_header: str = field(default="prompt", init=False, repr=False)
    # Body script for the resolved (action, broadcast) policy, pre-encoded once
    # at init — it does not vary with the version, only the head tag does.
    _body_script: bytes = field(default=b"", init=False, repr=False)
    # Pre-sanitized version string + pre-built injection bytes, held as ONE
    # immutable (raw_version, header, inject_bytes) tuple and swapped atomically.
    # The guard (raw_version) travels WITH its data, so a concurrent request can
    # never see an updated guard paired with a stale/empty header or inject.
    _cache_snapshot: tuple[str, str, bytes] = field(
        default=("", "", b""), init=False, repr=False
    )

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({BodyEncoder}),
        reason=(
            "HTML injection needs the decoded body: an encoder that runs first "
            "on the way out leaves this middleware gzipped bytes it can only "
            "skip, so the version script is silently never injected."
        ),
    )

    def __post_init__(self) -> None:
        self._enabled = bool(get_setting("APP_VERSION_HEADER"))
        self._mismatch_action = str(get_setting("APP_VERSION_MISMATCH"))
        # Fail at construction, not at first request: an action no client
        # understands would silently degrade to a policy the operator did not
        # choose. This middleware owns the setting, so it owns the check.
        if self._mismatch_action not in VERSION_ACTIONS:
            allowed = ", ".join(sorted(VERSION_ACTIONS))
            raise RuntimeError(
                f"APP_VERSION_MISMATCH is {self._mismatch_action!r} — "
                f"allowed values are: {allowed}."
            )
        self._broadcast = bool(get_setting("APP_VERSION_CLIENT_BROADCAST"))
        # "ignore" keeps its historical meaning: no mismatch script at all.
        self._inject_script = self._mismatch_action != "ignore"
        # …but the cohort broadcast is a separate feature with its own switch,
        # so HTML is still touched when only broadcast is on.
        self._inject_html = self._inject_script or self._broadcast
        self._action_header = _sanitize_header(self._mismatch_action)
        script = get_client_script(self._mismatch_action, self._broadcast)
        self._body_script = script.body.encode("utf-8")

    def _refresh_cache(self, raw_version: str) -> tuple[str, str, bytes]:
        """Rebuild the cache snapshot. Sanitization runs once per version change.

        Builds the full (raw, header, inject) tuple first, then publishes it with
        a single atomic reference swap — never a field-by-field partial update.
        """
        header = _sanitize_header(raw_version)
        inject = b""
        if self._inject_html:
            # Pre-build the head injection once so the hot path never re-runs
            # json.dumps / sanitize on an HTML response. The client API script
            # reads window.__hyperAppVersion, so it must follow the version tag.
            safe_js = _escape_version_for_js(header)
            head_script = get_client_script(self._mismatch_action, self._broadcast).head
            inject = (
                f"<script>window.__hyperAppVersion={safe_js};</script>{head_script}"
            ).encode()
        snapshot = (raw_version, header, inject)
        # Every response reads the snapshot. Once this middleware is serving
        # (pinned by its application) the snapshot is pinned as it is
        # published — one per version this process sees, which is bounded by
        # its deploys.
        if is_immortal(self):
            pin_frozen_value(snapshot)
        self._cache_snapshot = snapshot  # atomic reference swap (guard + data)
        return snapshot

    def _record_client_version(self, request, raw_version: str) -> None:
        """Parse the client's own version and record the cohort relation.

        Runs before the handler so handlers and downstream middleware can read
        ``request.client_version``. Zero telemetry cost when disabled — the
        CounterVec short-circuits on a module-level flag.
        """
        client = _client_version(request)
        request.client_version = client
        if not client:
            relation = "unversioned"
        elif client == raw_version:
            relation = "match"
        else:
            relation = "skew"
        _version_skew_requests_total.inc_tuple((relation,))

    async def __call__(self, request, call_next):
        # The inbound cohort parse has ONE switch (APP_VERSION_CLIENT_BROADCAST)
        # and is independent of APP_VERSION_HEADER: an operator may route on the
        # client's version without echoing the server's on every response.
        if self._broadcast:
            self._record_client_version(request, get_app_version().version)

        response = await call_next(request)
        if not self._enabled:
            return response

        raw_version = get_app_version().version
        # Bind the snapshot once; the guard (snap[0]) is paired with its data.
        snap = self._cache_snapshot
        if raw_version != snap[0]:
            snap = self._refresh_cache(raw_version)
        _raw_cached, header, inject = snap

        response.headers[APP_VERSION_HEADER_NAME] = header
        response.headers[APP_VERSION_ACTION_HEADER_NAME] = self._action_header

        # HTML injection for cohort broadcast + mismatch detection.
        # Uses pre-built bytes from _refresh_cache — no json.dumps or
        # sanitization per request. Only byte-level rfind + concatenation.
        if self._inject_html and inject:
            ct = response.content_type or ""
            if "text/html" in ct and response.body:
                if _response_is_encoded(response):
                    # Splicing a <script> into gzipped bytes yields a corrupt
                    # body. Historically this failed silently; make it explicit.
                    global _version_inject_skip_logged
                    if not _version_inject_skip_logged:
                        _version_inject_skip_logged = True
                        _logger.debug(
                            "VersionMiddleware: skipping HTML injection on a "
                            "content-encoded response. Register "
                            "CompressionMiddleware BEFORE VersionMiddleware so "
                            "injection sees uncompressed bytes."
                        )
                    return response
                body = response.body
                # Scan cost discipline: </body> sits at the END of a document,
                # so rfind touches only trailing bytes; </head> sits near the
                # START, so a forward find touches only leading bytes. The
                # previous `b"</body>" in body` gate + rfind(b"</head>") pair
                # scanned the FULL body twice per response — measured at
                # 7.5 us per scan on rendered pages (2x 896 ms across a 60K-
                # request profile window).
                body_idx = body.rfind(b"</body>")
                if body_idx != -1:
                    # Inject version meta + client API before </head>
                    head_idx = body.find(b"</head>", 0, body_idx)
                    if head_idx != -1:
                        # bounded: an index into the RESPONSE body this process
                        # just rendered, found by rfind/find in that same body
                        body = body[:head_idx] + inject + body[head_idx:]
                        body_idx += len(inject)
                    # Inject mismatch / broadcast script before </body>
                    if self._body_script:
                        # bounded: the same, an index into our own response body
                        body = body[:body_idx] + self._body_script + body[body_idx:]
                    response.body = body
                    response.headers["content-length"] = str(len(body))

        return response


# ---------------------------------------------------------------------------
# Version routing middleware — blue/green, canary, split testing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class VersionRouterMiddleware:
    """Route requests based on the requesting page's own app version.

    Reads ``X-Client-Version`` from the request (or the
    ``hyper_client_version`` cookie the injected head script writes). If the
    version is in ``version_map``, sets ``x-backend-target`` on the response
    for upstream proxy routing (nginx, Envoy, etc.). Unknown versions return
    409 Conflict.

    This is the app-aware signaling layer for proxies that want it. Because
    the client now broadcasts its version on every request, the primary load
    balancer pattern is a plain REQUEST-side map on ``X-Client-Version`` /
    ``hyper_client_version`` — no response post-processing needed.

    Usage::

        app.use(VersionRouterMiddleware(
            version_map={"v1": "backend-v1", "v2": "backend-v2"},
            default_version="v2",
        ))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it routes on the client version header or "
            "cookie the request already carries, which no middleware "
            "establishes."
        )
    )

    version_map: dict[str, str] = field(default_factory=dict)
    default_version: str = ""
    request_header: str = CLIENT_VERSION_HEADER_NAME
    response_header: str = "x-app-served-version"
    routing_header: str = "x-backend-target"
    # Pre-sanitized version_map values — built once at init, not per-request
    _safe_map: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._safe_map = {k: _sanitize_header(v) for k, v in self.version_map.items()}
        # A default_version outside the map would 409 EVERY request carrying
        # no client version — the exact traffic the default exists to serve.
        # A silent full outage becomes a boot error instead.
        if (
            self.default_version
            and self.version_map
            and self.default_version not in self.version_map
        ):
            available = ", ".join(sorted(self.version_map))
            raise ValueError(
                f"VersionRouterMiddleware default_version "
                f"{self.default_version!r} is not in version_map "
                f"(available: {available})"
            )

    async def __call__(self, request, call_next):
        # Shared parse: header first, cookie fallback, CRLF-sanitized and
        # length-capped (the value is attacker-controlled).
        requested = _client_version(
            request, self.request_header, CLIENT_VERSION_COOKIE_NAME
        )

        # Use default if no version requested
        if not requested:
            requested = self.default_version

        # Route known versions
        if requested and self.version_map:
            backend = self._safe_map.get(requested)
            if backend is not None:
                response = await call_next(request)
                response.headers[self.routing_header] = backend
                response.headers[self.response_header] = requested
                return response
            # Unknown version requested — 409 Conflict.
            # Unified error contract: {"detail", "status"}. The requested version
            # and the sorted list of known versions are embedded in `detail` so
            # the client keeps that hint without breaking the uniform shape.
            # bounded: the version map this middleware was configured with, one
            # entry per backend an operator declared
            available = ", ".join(sorted(self.version_map))
            return Response.error(
                409,
                f"Unknown app version '{requested}'. Available versions: {available}",
            )

        response = await call_next(request)
        response.headers[self.response_header] = get_app_version().version
        return response


# ── Security-middleware presence, published for the doctor ───────────────────
#
# Whether an application installed its security headers, its CSRF protection or
# its CORS policy is a fact about the middleware stack THAT process composed —
# not about a settings file, and not something a `hyper doctor` running in its
# own process can see. A check that inspected a live app object used to ask it;
# that check is gone, and with it the only asker. So the application answers
# once at startup, into the scrape, where the doctor and an operator's own
# dashboard can both read it.
#
# The label set is fixed and tiny — one value per middleware the platform
# ships — so the family stays three series whatever an application does.

_security_middleware_configured = _tel_metrics.GaugeVec(
    "hyperdjango_security_middleware_configured",
    "1 when this process installed the named security middleware, 0 when it "
    "did not. Absent security headers leave clickjacking, MIME sniffing and "
    "referrer leakage to the browser's defaults; absent CSRF leaves every "
    "cookie-authenticated write forgeable from another origin; absent CORS "
    "means a browser client on another origin cannot call the API at all.",
    label_names=("kind",),
)

#: The middlewares whose presence is published, by the label each is published
#: under. A class, not a name: a subclass of one of these IS that protection,
#: and an application that wraps or specializes one should still count.
SECURITY_MIDDLEWARE_KINDS: tuple[tuple[str, type], ...] = (
    ("security_headers", SecurityHeadersMiddleware),
    ("csrf", CSRFMiddleware),
    ("cors", CORSMiddleware),
)


def publish_security_middleware_presence(installed: list) -> dict[str, bool]:
    """Publish which security middlewares ``installed`` contains.

    Called from the one startup sequence both serving paths share, so the
    answer describes the stack that is actually about to serve traffic. Returns
    what it published, so a caller can assert on it without parsing a scrape.
    """
    present = {
        kind: any(isinstance(mw, cls) for mw in installed)
        for kind, cls in SECURITY_MIDDLEWARE_KINDS
    }
    for kind, is_present in present.items():
        _security_middleware_configured.set_tuple((kind,), 1 if is_present else 0)
    return present


# The three classes this module builds per request rather than per application.
# A `MiddlewareSpan` is created per middleware per request when the chain is
# instrumented and a `MiddlewareTimeline` holds them; `NativeCorsAnswer` is the
# rendered policy the native auto-CRUD routes are handed. The middleware
# classes themselves are constructed once at startup and read only their own
# instance attributes afterwards, so they are not on this list.
for _middleware_record_class in (
    MiddlewareSpan,
    MiddlewareTimeline,
    NativeCorsAnswer,
    _BytesAccumulator,
):
    pin_class(_middleware_record_class)

del _middleware_record_class
