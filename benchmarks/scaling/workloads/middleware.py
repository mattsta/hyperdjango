"""The middleware chain's ambient reads, measured where they are paid.

``get_current_timeline()`` takes no arguments: every caller that wants the
spans of the request it is in — a middleware appending its own span, a handler
reading the chain's breakdown, a test asserting on it after the response — asks
this one function, and it has to find the answer without being told which
request or which thread is asking.

The registered curve is the POST-REQUEST read, once instrumentation is on. It
is the only read the request-scoped ContextVar cannot answer: a ContextVar set
inside the request's Task is gone from the thread's own context the moment the
Task finishes, so what answers here is the thread's mirror of its last
timeline, and where that mirror lives is the whole of this curve. An
application that never instruments a stack does not reach either — the
immortal latch in front of them answers first — and that path is measured as
``timeline`` in ``scripts/bench_thread_owned_state_scaling.py`` alongside the
in-request read.
"""

import asyncio
from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.immortal import _pin_recursive, immortal, immortalize_values, pin_class
from hyperdjango.performance import (
    PerformanceMiddleware,
    _perf_in_request,
    _perf_queries,
)
from hyperdjango.ratelimit import (
    CompiledRuleIndex,
    InMemoryRateLimitBackend,
    RateLimitMiddleware,
    _CompiledRule,
)
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import (
    CSRFMiddleware,
    MiddlewareStack,
    MiddlewareTimeline,
    _current_timeline,
    get_current_timeline,
)

_TIMELINE_COVERS = ("hyperdjango/standalone_middleware.py",)


async def _ok(request: object) -> str:
    return "ok"


async def _pass_through(request: object, call_next) -> object:
    return await call_next(request)


def make_timeline_read(_index: int) -> Callable[[int], None]:
    """Arm this thread exactly the way a served request arms it.

    One instrumented request is run to completion on this thread, through the
    real stack rather than by writing the mirror directly, so the workload
    measures whatever the platform's own write path produced. The ContextVar is
    then cleared: ``asyncio.run`` gives the request its own context, so the
    thread's context already holds the default, and setting it explicitly says
    that the post-request read — not the in-request one — is the subject.
    """
    stack = MiddlewareStack(instrument=True)
    stack.add(_pass_through)
    asyncio.run(stack.wrap(_ok)(Request()))
    _current_timeline.set(None)
    read = get_current_timeline

    def work(_i: int) -> None:
        read()

    return work


@register
def _timeline_read() -> ScalingWorkload:
    return ScalingWorkload(
        name="timeline_read",
        area="middleware",
        make_work=make_timeline_read,
        description="get_current_timeline() after the request, instrumented",
        covers=_TIMELINE_COVERS,
    )


def make_timeline_in_request(_index: int) -> Callable[[int], None]:
    """The per-span read, with a request in flight on this thread.

    Armed the same way as ``timeline_read``, then this thread's context is
    given a live timeline, which is what an instrumented stack sets for the
    duration of a request: every instrumented middleware span reads it once,
    and the ContextVar answers without the thread's mirror being consulted.
    First measured by ``scripts/bench_thread_owned_state_scaling.py`` at 0.24x
    on twenty-four threads — backwards — while the timeline was still reached
    through state every thread shared.
    """
    stack = MiddlewareStack(instrument=True)
    stack.add(_pass_through)
    asyncio.run(stack.wrap(_ok)(Request()))
    _current_timeline.set(MiddlewareTimeline())
    read = get_current_timeline

    def work(_i: int) -> None:
        read()

    return work


@register
def _timeline_in_request() -> ScalingWorkload:
    return ScalingWorkload(
        name="timeline_in_request",
        area="middleware",
        make_work=make_timeline_in_request,
        description="get_current_timeline() inside a request, instrumented",
        covers=_TIMELINE_COVERS,
    )


# ── The CSRF token mint ───────────────────────────────────────────────────────
_CSRF_COVERS = ("hyperdjango/standalone_middleware.py", "hyperdjango/native/_crypto.py")


def make_csrf_token_mint(_index: int) -> Callable[[int], None]:
    """A first-visit request is minted a CSRF token: 32 random bytes,
    URL-safe encoded, signed with a truncated HMAC. One middleware per thread
    so nothing but the entropy source is shared."""
    middleware = CSRFMiddleware(
        secret=own_str("scaling-bench-csrf-secret-0123456789abcdef")
    )
    mint = middleware._generate_token

    def work(_i: int) -> None:
        mint()

    return work


@register
def _csrf_token_mint() -> ScalingWorkload:
    return ScalingWorkload(
        name="csrf_token_mint",
        area="middleware",
        make_work=make_csrf_token_mint,
        description="CSRFMiddleware._generate_token(), the first-visit token mint",
        covers=_CSRF_COVERS,
    )


#: The ONE CSRF middleware a served process has, built from a secret assembled
#: at run time — an ``os.environ`` read or an f-string, not a literal and not a
#: settings value — so the string itself is ordinary, which is the shape the
#: signing-key pin exists for. The instance is pinned because a served chain
#: pins every link it composes (``app._pin_handler_chain``); the secret string
#: is not, because nothing on the request path is supposed to reach it.
_SHARED_CSRF = immortal(
    CSRFMiddleware(secret=own_str("scaling-bench-csrf-secret-0123456789abcdef"))
)


def make_csrf_token_validate(_index: int) -> Callable[[int], None]:
    """A state-changing request's token checked by the shared middleware.

    Every unsafe request that carries a token pays this: split the token,
    recompute its truncated HMAC over the random half with the middleware's
    key, compare in constant time. The token is this thread's own, as a
    request's cookie value is; the middleware and its key are the process's.
    """
    validate = _SHARED_CSRF._validate_token
    token = own_str(_SHARED_CSRF._generate_token())

    def work(_i: int) -> None:
        validate(token)

    return work


@register
def _csrf_token_validate() -> ScalingWorkload:
    return ScalingWorkload(
        name="csrf_token_validate",
        area="middleware",
        make_work=make_csrf_token_validate,
        description=(
            "CSRFMiddleware._validate_token() on the one shared middleware, "
            "built from a run-time secret"
        ),
        covers=_CSRF_COVERS,
    )


# ── The tiered rate-limit rule index ─────────────────────────────────────────
_RATELIMIT_COVERS = ("hyperdjango/ratelimit.py",)

#: Rules across three (method, tier) buckets so a GET for the ``free`` tier
#: merge-scans more than one bucket, which is the shape a deployment with
#: per-tier and catch-all rules has. The matching rule has the lowest priority,
#: so every other candidate's path is tested first.
_RATE_RULES: list[dict[str, int | str | bool]] = [
    {
        "method": "GET",
        "tier": "free",
        "path_pattern": "/api/v1/search*",
        "priority": 50,
    },
    {
        "method": "GET",
        "tier": "free",
        "path_pattern": "/api/v?/export/*",
        "priority": 40,
    },
    {"method": "GET", "tier": "*", "path_pattern": "/admin/*", "priority": 30},
    {"method": "*", "tier": "free", "path_pattern": "/uploads/*", "priority": 20},
    {"method": "*", "tier": "*", "path_pattern": "*", "priority": 1},
]


def _pinned_rule_index() -> CompiledRuleIndex:
    """The index, its buckets and every compiled rule in them, pinned.

    The index is built once when the rules load and read by every request
    after, so everything a match walks is process-lifetime.
    """
    index = CompiledRuleIndex.build(_RATE_RULES)
    immortal(index)
    immortal(index._index)
    for key, bucket in index._index.items():
        _pin_recursive(key)
        immortal(bucket)
        for compiled in bucket:
            immortal(compiled)
            immortal(compiled.rule)
            immortalize_values(compiled.rule)
            immortal(compiled.path_pattern)
            immortal(compiled.prefix)
    pin_class(_CompiledRule)
    pin_class(CompiledRuleIndex)
    return index


_RULE_INDEX = _pinned_rule_index()


def make_ratelimit_rule_match(_index: int) -> Callable[[int], None]:
    """``CompiledRuleIndex.match`` on the index every thread shares.

    Once per rate-limited request under rule-based limits: the method and tier
    pick the buckets, and each candidate rule's path pattern is tested in
    priority order until one matches.
    """
    match = _RULE_INDEX.match
    path = own_str("/api/v1/books/42")
    method = own_str("GET")
    tier = own_str("free")

    def work(_i: int) -> None:
        match(path, method, tier)

    return work


@register
def _ratelimit_rule_match() -> ScalingWorkload:
    return ScalingWorkload(
        name="ratelimit_rule_match",
        area="middleware",
        make_work=make_ratelimit_rule_match,
        description="CompiledRuleIndex.match over five rules in three buckets, shared index",
        covers=_RATELIMIT_COVERS,
    )


# ── The rate limiter's allowed-path headers ──────────────────────────────────


def _pinned_rate_limiter() -> RateLimitMiddleware:
    """One limiter every thread shares, pinned the way ``HyperApp`` pins the
    middleware it installs at startup."""
    limiter = RateLimitMiddleware(
        max_requests=600,
        window_seconds=60,
        policy_name="api-minute",
        backend=InMemoryRateLimitBackend(),
    )
    immortal(limiter)
    pin_class(RateLimitMiddleware)
    return limiter


_RATE_LIMITER = _pinned_rate_limiter()


def make_ratelimit_allowed_headers(_index: int) -> Callable[[int], None]:
    """The headers an admitted request's response is given on the way out.

    Once per rate-limited response: one lookup on the response's own header
    map decides whether another limit already named itself there (the merge
    path, taken only then), and the allowed path writes the precomputed
    policy and the per-request remaining/reset. The response is this
    thread's own, emptied before each call as a fresh response's map is.
    """
    set_headers = _RATE_LIMITER._set_ratelimit_headers
    response = Response.json({"ok": True})
    headers = response.headers

    def work(_i: int) -> None:
        headers.clear()
        set_headers(response, 42, 17)

    return work


@register
def _ratelimit_allowed_headers() -> ScalingWorkload:
    return ScalingWorkload(
        name="ratelimit_allowed_headers",
        area="middleware",
        make_work=make_ratelimit_allowed_headers,
        description="RateLimitMiddleware allowed-path headers on an owned response, shared limiter",
        covers=_RATELIMIT_COVERS,
    )


_PERF_COVERS = ("hyperdjango/performance.py",)

#: One middleware every thread records into, as a server has one.
pin_class(PerformanceMiddleware)
_PERF = immortal(PerformanceMiddleware())


def make_perf_record_query(_index: int) -> Callable[[int], None]:
    """``PerformanceMiddleware.record_query`` inside a request window.

    The per-query hook the database layer calls while the middleware is
    installed. The window is opened on the measuring thread itself, on its
    first call (``make_work`` may run elsewhere); the queue is left unset so
    the row prices the counting the hook does per query and nothing grows.
    It took one lock all threads share until each thread counted on its own
    shard (a Tachyon live profile found it holding a quarter of the server's
    CPU samples).
    """
    record = _PERF.record_query
    sql = own_str("SELECT id FROM books WHERE id = $1")
    armed: list[bool] = [False]

    def work(_i: int) -> None:
        if not armed[0]:
            _perf_in_request.set(True)
            _perf_queries.set(None)
            armed[0] = True
        record(sql, 0.4)

    return work


@register
def _perf_record_query() -> ScalingWorkload:
    return ScalingWorkload(
        name="perf_record_query",
        area="middleware",
        make_work=make_perf_record_query,
        description="PerformanceMiddleware.record_query per query, inside a request window",
        covers=_PERF_COVERS,
    )
