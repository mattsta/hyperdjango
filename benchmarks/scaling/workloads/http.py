"""The request/response edge: routing, request construction, headers, cookies.

Everything here runs at least once per request on the native path, before and
after the handler, and none of it can be amortised — a slow response build is
paid on every response and a router that does not scale caps the whole server
whatever the handlers do.

The subjects are deliberately shared where an application shares them (one
router for the process, one settings table behind ``APPEND_SLASH``) and
per-thread where a request owns them (each thread builds its own responses,
parses its own cookie header, constructs its own request). The inputs are
per-thread copies, because a shared argument string puts its own reference
count in the loop — see ``_fixtures``.
"""

from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import _router_resolve

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import (
    drive_ready_coroutine,
    own_bytes,
    own_str,
)
from hyperdjango.app import (
    HyperApp,
    _pin_handler_chain,
    _resolve_request_id,
    _serialize_extra_headers,
)
from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.permissions import (
    GenerationChanges,
    SharedAuthEpochs,
    policy_generation,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import _SessionDict
from hyperdjango.auth.user import SessionUser
from hyperdjango.body import body_parameter
from hyperdjango.conf import get_setting
from hyperdjango.exceptions import exception_to_response
from hyperdjango.immortal import immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.native import parse_cookies
from hyperdjango.native._coro import close_all_thread_loops, run_handler_coro
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.rest import (
    AnonRateThrottle,
    CacheableMixin,
    GenericAPIView,
    ModelSerializer,
    NestedViewSetMixin,
    ValidationError,
    ViewSet,
    _native_columns_sql,
)
from hyperdjango.router import Router
from hyperdjango.staticfiles import StaticFilesMiddleware
from hyperdjango.views import LoginRequiredMixin, PermissionRequiredMixin
from hyperdjango.views import View as BaseView

_RESPONSE_COVERS = ("hyperdjango/response.py",)
_ROUTER_COVERS = ("hyperdjango/router.py",)
_REQUEST_COVERS = ("hyperdjango/request.py",)
_COOKIE_COVERS = ("hyperdjango/native/__init__.py",)

#: The served app's key when no settings authority names one (a sweep run
#: outside the test runner, which exports its own).
_BENCH_SECRET_KEY = "scaling-bench-key-not-a-secret-just-a-benchmark-constant"

COOKIE_HEADER = (
    "session=8f14e45fceea167a5a36dedd4bea2543; csrftoken=abc123def456; "
    "theme=dark; hyper_client_version=1.4.2"
)

# The headers the native server hands Request(...) after lowercasing them in
# Zig. Mirrors the dispatch boundary in app.py exactly, including the adopt.
RAW_HEADERS: dict[str, str] = {
    "host": "example.test",
    "user-agent": "hyper-bench/1.0",
    "accept": "application/json",
    "accept-encoding": "gzip",
    "content-type": "application/json",
    "cookie": COOKIE_HEADER,
}


async def _handler(request: Request) -> Response:  # pragma: no cover - never called
    return Response.text("ok")


def _build_router() -> Router:
    """One router with the route shapes a real application registers."""
    router = Router()
    for pattern in (
        "/",
        "/health",
        "/version",
        "/books",
        "/books/{id:int}",
        "/books/{id:int}/reviews",
        "/books/{id:int}/reviews/{review_id:int}",
        "/authors",
        "/authors/{slug}",
        "/authors/{slug}/books",
        "/admin/",
        "/admin/{model}/",
        "/admin/{model}/{pk}/change/",
        "/static/{path}",
        "/api/v1/search",
    ):
        router.add("GET", pattern, _handler)
        router.add("POST", pattern, _handler)
    router.finalize()
    return router


# Shared for the process, as a served application has exactly one.
_ROUTER = _build_router()


def _eight_header_response() -> Response:
    """The subject of ``response_native_serialize``: one response per thread.

    The eight names and values are written as literals rather than through
    ``own_str``, and that is deliberate even though the module docstring above
    asks for per-thread inputs. The rule exists because a shared argument puts
    its own reference count in the loop; a code-constant string has none to put
    there — this build interns and IMMORTALISES the constants of every code
    object, so all eight names and all eight values answer ``is_immortal`` and
    ``dict.items()`` yields them without an atomic touch. Copying them per
    thread would make them mortal, which is the one change that could only add
    work. Middleware writes its header names as literals for the same reason,
    so this is also the shape a served response has.

    ``scripts/bench_response_serialize_bisect.py`` measures the walk on its own
    (``items_iter``) against the machine's control if that ever needs retesting.
    """
    response = Response.text("pong")
    headers = response.headers
    headers["x-request-id"] = "0123456789abcdef0123456789abcdef"
    headers["x-frame-options"] = "DENY"
    headers["x-content-type-options"] = "nosniff"
    headers["cache-control"] = "max-age=60"
    headers["vary"] = "Accept-Encoding"
    headers["content-encoding"] = "gzip"
    headers["content-length"] = "35"
    return response


# One payload shared by every thread, for the row that isolates the cost of the
# ARGUMENT's reference count from the cost of building the response around it.
# ``response_json_minimal`` beside it hands each thread its own payload, so the
# pair brackets the constructor: a gap between them is the argument, and what
# they have in common is the construction.
SHARED_JSON_PAYLOAD: dict[str, bool] = {"ok": True}

#: The same body as a frozendict: immutable, so the JSON writer reads it
#: without taking the dict's critical section (it takes one on a mutable
#: dict, which another thread could write mid-serialisation).
SHARED_FROZEN_JSON_PAYLOAD: frozendict[str, bool] = frozendict(SHARED_JSON_PAYLOAD)

# The seven headers the shipped middleware stack writes, as a template each
# thread copies per call — the shape every middleware-fed constructor passes.
MIDDLEWARE_HEADERS: dict[str, str] = {
    "x-request-id": "0123456789abcdef0123456789abcdef",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "cache-control": "max-age=60",
    "vary": "Accept-Encoding",
    "content-encoding": "gzip",
    "content-length": "35",
}


def make_json_minimal(_index: int) -> Callable[[int], None]:
    payload = {"ok": True}

    def work(_i: int) -> None:
        Response.json(payload)

    return work


def make_json_shared_body(_index: int) -> Callable[[int], None]:
    """``Response.json`` on a payload every thread shares.

    Against ``response_json_minimal``'s per-thread payload this says whether the
    body object's own reference count is in the loop, which decides whether the
    minimal row measures the response or measures its argument.
    """
    payload = SHARED_JSON_PAYLOAD

    def work(_i: int) -> None:
        Response.json(payload)

    return work


def make_construct_bare(_index: int) -> Callable[[int], None]:
    """The constructor with nothing else: no classmethod, no JSON, no headers.

    The floor of the response family. Whatever this row reaches is the ceiling
    every ``Response.*`` constructor above it can reach.
    """
    body = own_bytes(b"x")

    def work(_i: int) -> None:
        Response(body=body)

    return work


def make_construct_headers(_index: int) -> Callable[[int], None]:
    """The bare constructor handed the seven headers middleware writes.

    Against ``response_construct_bare`` this prices the header work itself — the
    dict copy and ``__post_init__``'s sanitising rebuild of it — separately from
    the construction that carries it.
    """
    body = own_bytes(b"x")
    template = dict(MIDDLEWARE_HEADERS)

    def work(_i: int) -> None:
        Response(body=body, headers=dict(template))

    return work


def make_text(_index: int) -> Callable[[int], None]:
    """``Response.text`` — a classmethod, an encode, and the constructor."""
    body = own_str("pong")

    def work(_i: int) -> None:
        Response.text(body)

    return work


def make_class_lookup(_index: int) -> Callable[[int], None]:
    """Reaching ``Response.json`` by name, without calling it.

    Every handler writes ``return Response.json(...)``, so this load — the name
    holding the class, then the classmethod descriptor bound through it —
    happens once per response before any work is done. It is the part of the
    family that touches purely shared objects, so if the family's ceiling sits
    here, nothing done inside the constructor can lift it.

    Deliberately NOT bound to a local first: reaching the class by module-global
    name is what a handler does and is exactly the shared read under test, so
    binding it away would measure the descriptor alone and answer a question
    nobody asked.
    """

    def work(_i: int) -> None:
        Response.json

    return work


def make_middleware_stack(_index: int) -> Callable[[int], None]:
    """The seven headers the shipped middleware stack writes on a response."""
    body = own_str("pong")
    request_id = own_str("0123456789abcdef0123456789abcdef")

    def work(_i: int) -> None:
        response = Response.text(body)
        headers = response.headers
        headers.setdefault("x-request-id", request_id)
        headers["X-Frame-Options"] = "DENY"
        headers["x-content-type-options"] = "nosniff"
        headers["Cache-Control"] = "max-age=60"
        headers["vary"] = "Accept-Encoding"
        headers["content-encoding"] = "gzip"
        headers["content-length"] = "35"

    return work


def make_native_serialize(_index: int) -> Callable[[int], None]:
    subject = _eight_header_response()  # this thread's own response
    serialize = _serialize_extra_headers

    def work(_i: int) -> None:
        serialize(subject)

    return work


def make_router_static(_index: int) -> Callable[[int], None]:
    resolve = _ROUTER.resolve
    method = own_str("GET")
    path = own_str("/health")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_router_dynamic(_index: int) -> Callable[[int], None]:
    resolve = _ROUTER.resolve
    method = own_str("GET")
    path = own_str("/books/4271/reviews/91")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_router_native(_index: int) -> Callable[[int], None]:
    """The radix trie alone, with no Python above it.

    The row that says which half of a resolve caps it. ``router_resolve_static``
    is this call plus a dict lookup and five field reads, so measuring the two
    together is the only way to tell a Python-side cost from one inside the
    extension. This row is what found the process-global reader lock the trie
    used to be reached through — 3.28 M resolves/s on one thread and 3.34 M/s on
    twenty-four, the flat line of one shared cache line — which is exactly the
    kind of thing this benchmark exists to make visible.
    """
    handle = _ROUTER._native_handle
    method = own_str("GET")
    path = own_str("/health")

    def work(_i: int) -> None:
        _router_resolve(handle, method, path)

    return work


def make_request_construct(_index: int) -> Callable[[int], None]:
    """What the native dispatch boundary does per request, minus the handler."""
    method = own_str("POST")
    path = own_str("/books/4271/reviews")
    query = own_str("page=2&per_page=50")
    body = b'{"rating":5,"text":"good"}'
    headers = dict(RAW_HEADERS)
    params = {"id": "4271"}
    # _adopt_lowercased is the exact call the native path makes: the Zig side
    # already lowercased the keys, so the map is taken as-is rather than rebuilt.
    adopt = CaseInsensitiveDict._adopt_lowercased

    def work(_i: int) -> None:
        Request(
            method=method,
            path=path,
            headers=adopt(dict(headers)),
            query_string=query,
            body=body,
            path_params=dict(params),
        )

    return work


def make_cookie_parse(_index: int) -> Callable[[int], None]:
    header = own_str(COOKIE_HEADER)

    def work(_i: int) -> None:
        parse_cookies(header)

    return work


@register
def _json_minimal() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_json_minimal",
        area="http",
        make_work=make_json_minimal,
        description="Response.json on a one-key body",
        covers=_RESPONSE_COVERS,
    )


def make_json_shared_frozen_body(_index: int) -> Callable[[int], None]:
    """``Response.json`` on a FROZEN payload every thread shares — the shape a
    constant response body should take (``response_json_shared_body`` is the
    same body as a mutable dict)."""
    payload = SHARED_FROZEN_JSON_PAYLOAD

    def work(_i: int) -> None:
        Response.json(payload)

    return work


@register
def _json_shared_frozen_body() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_json_shared_frozen_body",
        area="http",
        make_work=make_json_shared_frozen_body,
        description="Response.json on a one-key frozendict body every thread shares",
        covers=_RESPONSE_COVERS,
        reference=(
            "The shared body as a frozendict: no critical section, so a constant "
            "response body every thread returns should be one. Read against "
            "response_json_shared_body, its mutable twin."
        ),
    )


@register
def _json_shared_body() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_json_shared_body",
        area="http",
        make_work=make_json_shared_body,
        description="Response.json on a one-key body every thread shares",
        covers=_RESPONSE_COVERS,
        reference=(
            "A fixture that shares one unpinned body dict across threads; a "
            "handler returns per-request data (a dict literal is built per "
            "call), so the row prices the argument's reference count, which "
            "response_json_minimal is read against."
        ),
    )


@register
def _construct_bare() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_construct_bare",
        area="http",
        make_work=make_construct_bare,
        description="Response(body=...) — the constructor and nothing else",
        covers=_RESPONSE_COVERS,
    )


@register
def _construct_headers() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_construct_headers",
        area="http",
        make_work=make_construct_headers,
        description="Response(body=..., headers=...) with the seven middleware headers",
        covers=_RESPONSE_COVERS,
    )


@register
def _text() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_text",
        area="http",
        make_work=make_text,
        description="Response.text on a four-character body",
        covers=_RESPONSE_COVERS,
    )


@register
def _class_lookup() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_class_lookup",
        area="http",
        make_work=make_class_lookup,
        description="reaching Response.json by name, without calling it",
        covers=_RESPONSE_COVERS,
    )


@register
def _middleware_stack() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_middleware_stack",
        area="http",
        make_work=make_middleware_stack,
        description="a text response plus the seven headers middleware writes",
        covers=_RESPONSE_COVERS,
    )


@register
def _native_serialize() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_native_serialize",
        area="http",
        make_work=make_native_serialize,
        description="serializing an eight-header response for the native wire",
        covers=("hyperdjango/response.py", "hyperdjango/app.py"),
    )


@register
def _router_static() -> ScalingWorkload:
    return ScalingWorkload(
        name="router_resolve_static",
        area="http",
        make_work=make_router_static,
        description="radix-trie resolve of a static path on a 30-route table",
        covers=_ROUTER_COVERS,
    )


@register
def _router_dynamic() -> ScalingWorkload:
    return ScalingWorkload(
        name="router_resolve_dynamic",
        area="http",
        make_work=make_router_dynamic,
        description="radix-trie resolve of a two-parameter path",
        covers=_ROUTER_COVERS,
    )


@register
def _router_native() -> ScalingWorkload:
    return ScalingWorkload(
        name="router_resolve_native",
        area="http",
        make_work=make_router_native,
        description="the radix trie alone, called directly, with no Python above it",
        covers=("zig/src/router_bridge.zig", "zig/src/router.zig"),
    )


@register
def _request_construct() -> ScalingWorkload:
    return ScalingWorkload(
        name="request_construct",
        area="http",
        make_work=make_request_construct,
        description="Request built the way the native dispatch boundary builds it",
        covers=_REQUEST_COVERS,
    )


@register
def _cookie_parse() -> ScalingWorkload:
    return ScalingWorkload(
        name="cookie_parse",
        area="http",
        make_work=make_cookie_parse,
        description="native parse of a four-cookie Cookie header",
        covers=_COOKIE_COVERS,
    )


# ── Class-based dispatch ──────────────────────────────────────────────────────
#
# Between the router and the handler body sits `as_view()`'s returned callable.
# Every REST request in the platform goes through one of the three below, and
# none of them was measured before: a ViewSet's action-mapped dispatch, a
# GenericAPIView's method-name dispatch, and the plain class-based view in
# `views.py` that both of those inherit from.
#
# The subjects are deliberately built ONCE and shared, because an application
# registers a route once and every thread then calls the same callable — which
# is the property under test. The request each thread dispatches is its own,
# built exactly the way `request_construct` builds one, so what the curve shows
# is the dispatch and not the argument.

_DISPATCH_HEADERS: dict[str, str] = {
    "host": "example.test",
    "user-agent": "hyper-bench/1.0",
    "accept": "application/json",
}

# The body each dispatch workload's action returns is built inside the action,
# per call, not read from a module constant. It is small so the response build
# does not swamp the dispatch it is measuring, and it is the call's own object
# because a shared payload puts its reference count in the loop and caps the row
# at what that one refcount reaches whatever the dispatch does — the pair
# response_json_minimal / response_json_shared_body above measures exactly that
# difference, and a real action returns per-request data anyway.


class _BenchViewSet(ViewSet):
    """A ViewSet with one action and no database, serializer or pagination."""

    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"ok": "yes"})


class _BenchAPIView(GenericAPIView):
    """A GenericAPIView with one method handler and nothing else."""

    async def get(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"ok": "yes"})


class _BenchCBV(BaseView):
    """The plain class-based view `views.py` ships, with one handler."""

    async def get(self, request, **kwargs):
        return Response.json({"ok": "yes"})


# Registered once, as an application registers a route once.
_VIEWSET_HANDLER = _BenchViewSet.as_view(actions={"get": "list"})
_APIVIEW_HANDLER = _BenchAPIView.as_view()
_CBV_HANDLER = _BenchCBV.as_view()


def _dispatch_request() -> Request:
    """One thread's own GET request, shaped like the native boundary's."""
    return Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(_DISPATCH_HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )


#: Drives a dispatch coroutine to its answer without an event loop. Every await
#: on these paths — authentication over an empty tuple, one AllowAny
#: permission, an empty throttle list, the handler itself — completes on its
#: first step; see the fixture for why a loop would measure itself.
_resolve = drive_ready_coroutine


def make_viewset_dispatch(_index: int) -> Callable[[int], None]:
    handler = _VIEWSET_HANDLER
    request = _dispatch_request()

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


def make_apiview_dispatch(_index: int) -> Callable[[int], None]:
    handler = _APIVIEW_HANDLER
    request = _dispatch_request()

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


def make_cbv_dispatch(_index: int) -> Callable[[int], None]:
    handler = _CBV_HANDLER
    request = _dispatch_request()

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


@register
def _viewset_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="rest_viewset_dispatch",
        area="http",
        make_work=make_viewset_dispatch,
        description="a ViewSet action dispatched through as_view(), no database",
        covers=("hyperdjango/rest.py",),
    )


@register
def _apiview_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="rest_apiview_dispatch",
        area="http",
        make_work=make_apiview_dispatch,
        description="a GenericAPIView GET dispatched through as_view(), no database",
        covers=("hyperdjango/rest.py",),
    )


@register
def _cbv_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="cbv_view_dispatch",
        area="http",
        make_work=make_cbv_dispatch,
        description="a plain class-based view GET dispatched through as_view()",
        covers=("hyperdjango/views.py",),
    )


# ── The native-JSON list response's one shared-table read ─────────────────────
#
# A REST list response that takes the native JSON path builds no Python objects
# at all: the SELECT column string is memoised per (serializer class, table)
# and the rows go from the PostgreSQL wire to JSON bytes in Zig. What is left
# on the Python side of it is this lookup, once per list request, and it is the
# whole of what this row measures — a shared module-level table reached by
# name, with a key the caller assembles.


class _ColumnsBook(TimestampMixin, Model):
    """A model whose columns are all native-safe, so the memo has an answer."""

    class Meta:
        table = "bench_scaling_columns_book"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=80)
    pages: int = Field(default=0)


class _ColumnsBookSerializer(ModelSerializer):
    """An identity serializer: the shape the native path requires."""

    class Meta:
        model = _ColumnsBook
        fields = ("id", "title", "pages")


class _ColumnsViewSet(ViewSet):
    model = _ColumnsBook
    serializer_class = _ColumnsBookSerializer


def make_native_list_columns_lookup(_index: int) -> Callable[[int], None]:
    """``_native_columns_sql(view)`` — the memo read a list response makes.

    The view is this thread's own, because a dispatch builds one per request;
    the TABLE it reads is the process's, which is the property under test. The
    first call is driven here so the loop measures hits rather than the build.
    """
    view = _ColumnsViewSet()
    columns_sql = _native_columns_sql
    columns_sql(view)

    def work(_i: int) -> None:
        columns_sql(view)

    return work


@register
def _native_list_columns_lookup() -> ScalingWorkload:
    return ScalingWorkload(
        name="rest_native_list_columns_lookup",
        area="http",
        make_work=make_native_list_columns_lookup,
        description="the memoised SELECT column string a native JSON list reads",
        covers=("hyperdjango/rest.py",),
    )


# ── The whole application dispatch ────────────────────────────────────────────
#
# Every row above measures one constituent of a request. This one measures the
# path that joins them: `HyperApp.handle`, which is what both serving backends
# call once per request — request-id resolution, the log context, the composed
# middleware chain, the guarded dispatch boundary, the router, service
# injection and the handler's return coerced into a `Response`. There is no
# database and no template in it, so what the curve shows is the framework's
# own per-request work and nothing an application chose to put underneath it.
#
# The application is built ONCE and shared, because a process has exactly one
# and every worker thread calls into that same object — which is the property
# under test. Each thread dispatches its own `Request`, built the way
# `request_construct` builds one.


async def _static_handler(request: Request) -> Response:
    """A handler that touches nothing but the response and its own body."""
    return Response.text("ok")


async def _passthrough_middleware(request: Request, call_next):
    """One middleware, so the composed chain is measured rather than skipped.

    A served application always has some; what a chain costs per link is the
    thing an application cannot amortise, and a stack of zero would measure a
    path no deployment runs.
    """
    return await call_next(request)


def _build_dispatch_app() -> HyperApp:
    """The one application the dispatch row drives, brought fully up.

    ``_startup`` is driven here rather than skipped because startup is where a
    served application settles what the request path then reads — the composed
    stack is validated, the routers are finalised, and everything that lives
    for the process is pinned. An application measured before its own startup
    is not the application that serves.
    """
    # The key a settings authority already names (the test runner exports one);
    # a sweep outside the runner has none, so the benchmark names its own.
    app = HyperApp(
        title="scaling",
        secret_key=get_setting("SECRET_KEY") or _BENCH_SECRET_KEY,
    )
    app.use(_passthrough_middleware)
    for pattern in ("/", "/books", "/books/{id:int}", "/authors/{slug}"):
        app.get(pattern)(_static_handler)
    _resolve(app._startup())
    return app


_DISPATCH_APP = _build_dispatch_app()


def make_app_dispatch_static(_index: int) -> Callable[[int], None]:
    """``app.handle(request)`` on a registered static route, no database."""
    app = _DISPATCH_APP
    request = Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(_DISPATCH_HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )

    def work(_i: int) -> None:
        _resolve(app.handle(request))

    return work


@register
def _app_dispatch_static() -> ScalingWorkload:
    return ScalingWorkload(
        name="app_dispatch_static",
        area="http",
        make_work=make_app_dispatch_static,
        description="HyperApp.handle through the middleware chain and router to a handler",
        covers=("hyperdjango/app.py",),
    )


class _BenchViews:
    """A view object whose method is a route handler, as an admin's are."""

    async def show(self, request: Request) -> Response:
        return Response.text("ok")


def _native_wrapper(handler: Callable[..., object]) -> Callable[..., object]:
    """The route wrapper the native server is handed, built as `_run_native`
    builds it, over the dispatch app's middleware and resolver."""
    app = _DISPATCH_APP
    route = app.router.registered("GET", "/books")
    assert route is not None
    return HyperApp._wrap_handler_for_zig(
        handler,
        app._middleware,
        app._resolve_exception,
        app=app,
        converting=None,
        body=body_parameter(route),
    )


_WRAPPER = _native_wrapper(_static_handler)
_WRAPPER_PINNED = _pin_handler_chain(_native_wrapper(_static_handler))
_WRAPPER_METHOD = _native_wrapper(_BenchViews().show)
_WRAPPER_METHOD_PINNED = _pin_handler_chain(_native_wrapper(_BenchViews().show))
_PEER: tuple[str, int] = immortal(("127.0.0.1", 50000))


def _wrapper_work(wrapper: Callable[..., object]) -> Callable[[int], None]:
    method = own_str("GET")
    path = own_str("/books")

    def work(_i: int) -> None:
        # A fresh header dict per call, as the native server builds one.
        wrapper(
            method, path, b"", "", dict(_DISPATCH_HEADERS), {}, None, None, _PEER, True
        )

    return work


def make_native_wrapper_call(_index: int) -> Callable[[int], None]:
    return _wrapper_work(_WRAPPER)


def make_native_wrapper_call_pinned(_index: int) -> Callable[[int], None]:
    return _wrapper_work(_WRAPPER_PINNED)


def make_native_wrapper_method_call(_index: int) -> Callable[[int], None]:
    return _wrapper_work(_WRAPPER_METHOD)


def make_native_wrapper_method_call_pinned(_index: int) -> Callable[[int], None]:
    return _wrapper_work(_WRAPPER_METHOD_PINNED)


_NATIVE_WRAPPER_REFERENCE = (
    "the route wrapper the native server calls: as registered vs pinned with its "
    "cells (a shared closure's cells and a stored bound method)"
)


def _native_wrapper_row(
    name: str, make_work: Callable[[int], Callable[[int], None]], description: str
) -> Callable[[], ScalingWorkload]:
    def build() -> ScalingWorkload:
        return ScalingWorkload(
            name=name,
            area="http",
            make_work=make_work,
            description=description,
            reference=_NATIVE_WRAPPER_REFERENCE,
            covers=("hyperdjango/app.py",),
        )

    return build


for _wrapper_build in (
    _native_wrapper_row(
        "native_wrapper_call",
        make_native_wrapper_call,
        "the native route wrapper over a function handler, as registered",
    ),
    _native_wrapper_row(
        "native_wrapper_call_pinned",
        make_native_wrapper_call_pinned,
        "the same wrapper pinned with its cells (_pin_handler_chain)",
    ),
    _native_wrapper_row(
        "native_wrapper_method_call",
        make_native_wrapper_method_call,
        "the native route wrapper over a bound-method handler, as registered",
    ),
    _native_wrapper_row(
        "native_wrapper_method_call_pinned",
        make_native_wrapper_method_call_pinned,
        "the same wrapper pinned with its cells and the handler's instance",
    ),
):
    register(_wrapper_build)


def make_request_id_mint(_index: int) -> Callable[[int], None]:
    """The correlation id every request without one inbound is minted.

    A request carrying neither ``X-Request-ID`` nor ``traceparent`` and no
    live span reaches the mint on the app's dispatch boundary; the app-pin
    bisect read that mint as the largest single per-thread piece left in a
    dispatch. The request is built once per thread with the fixture headers
    (none of which is an id), so every call takes the minting branch.
    """
    request = Request(
        method=own_str("GET"),
        path=own_str("/health"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(RAW_HEADERS)),
        query_string=own_str(""),
        body=b"",
        path_params={},
    )
    resolve = _resolve_request_id

    def work(_i: int) -> None:
        resolve(request)

    return work


@register
def _request_id_mint() -> ScalingWorkload:
    return ScalingWorkload(
        name="request_id_mint",
        area="http",
        make_work=make_request_id_mint,
        description="the correlation id minted for a request that carries none",
        covers=("hyperdjango/app.py",),
    )


# ── The error path, the session map, and the two mixin dispatches ─────────────
#
# Three shapes that a dispatch reaches through and that none of the rows above
# covers. Each is a place where a method found its base through a zero-argument
# ``super()``: an exception's constructor chain, the session mapping's mutators,
# and a view mixin's ``dispatch``. A zero-argument ``super()`` loads the
# method's ``__class__`` closure cell on every call, and a closure cell is one
# object every thread in the process shares, so these are read as much for what
# reaching the base costs at width as for what the work itself costs.


def make_api_exception_build(_index: int) -> Callable[[int], None]:
    """``ValidationError(detail)`` — the object every 400 response starts as.

    The detail is this thread's own, because a handler builds its own message.
    What is shared is the two constructors it runs through, ``APIException``'s
    and ``HTTPException``'s, which is the property under test.
    """
    build = ValidationError
    detail = own_str("This field is required.")

    def work(_i: int) -> None:
        build(detail)

    return work


@register
def _api_exception_build() -> ScalingWorkload:
    return ScalingWorkload(
        name="api_exception_build",
        area="http",
        make_work=make_api_exception_build,
        description="the APIException a REST error response is built from",
        covers=("hyperdjango/rest.py", "hyperdjango/exceptions.py"),
    )


#: What a session store hands back for a logged-in user: the identity keys the
#: auth-hash and epoch checks read, plus the application state a page keeps.
SESSION_PAYLOAD: dict[str, object] = {
    "user_id": 4271,
    "username": "alice",
    "auth_hash": "4f9d2c1b8a7e6053",
    "_epoch": 7,
    "theme": "dark",
}


def make_session_dict_construct(_index: int) -> Callable[[int], None]:
    """``_SessionDict(data)`` — built once per request that carries a session.

    The payload is this thread's own dict, the way a store hands back a decoded
    one per request; the constructor is what is being measured.
    """
    build = _SessionDict
    data = dict(SESSION_PAYLOAD)

    def work(_i: int) -> None:
        build(data)

    return work


def make_session_dict_set(_index: int) -> Callable[[int], None]:
    """``session[key] = value`` — an application write through the bridge.

    Every write goes through the reserved-key guard and then the base mapping,
    and marks the session modified so it is persisted after the response.
    """
    session = _SessionDict(dict(SESSION_PAYLOAD))
    key = own_str("cart_items")

    def work(_i: int) -> None:
        session[key] = 3

    return work


def make_session_stamp_fresh(index: int) -> Callable[[int], None]:
    """``stale_authorization_stamp`` on a fresh session — every authenticated request.

    The one freshness decision ``SessionAuth.resolve`` (HTTP and the WebSocket
    upgrade) and the admin gate share: the user's epoch read from the
    process-local authority and one comparison against the adopted policy
    generation. The coroutine completes without suspending against a
    process-local authority, so it is driven by one ``send``. Each thread has
    its own user id and its own session dict, the way each request has its own.
    """
    user_id = 90_000 + index
    session = {
        "user_id": user_id,
        "_auth_epoch": 0,
        "_policy_generation": policy_generation(),
    }
    decide = stale_authorization_stamp

    def work(_i: int) -> None:
        coro = decide(session, user_id)
        try:
            coro.send(None)
        except StopIteration:
            return

    return work


def make_session_stamp_fresh_orgs(index: int) -> Callable[[int], None]:
    """``stale_authorization_stamp`` on a fresh session carrying organizations.

    The same decision as ``session_stamp_fresh`` for a session an organization
    layer materialized: three memberships, in the JSON shape the session store
    hands back, so the per-organization generation compare walks what a real
    request walks. Each thread has its own organizations, so no two threads
    read the same generation entry.
    """
    user_id = 91_000 + index
    base = 500_000 + index * 3
    session = {
        "user_id": user_id,
        "_auth_epoch": 0,
        "_policy_generation": policy_generation(),
        "orgs": [
            {"id": base + k, "slug": f"o{base + k}", "name": "o", "roles": []}
            for k in range(3)
        ],
        "active_org_id": base,
    }
    decide = stale_authorization_stamp

    def work(_i: int) -> None:
        coro = decide(session, user_id)
        try:
            coro.send(None)
        except StopIteration:
            return

    return work


@dataclass(slots=True)
class _ReadyEpochStore:
    """A process-shared epoch store whose every call completes on its first step.

    The shared authority reaches its store once per user per window; what is
    measured is the read BETWEEN those, so the store only has to answer without
    suspending, the way ``drive_ready_coroutine`` requires.
    """

    is_process_shared: bool = True

    async def bump_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        return dict.fromkeys(user_ids, 1)

    async def read_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        return dict.fromkeys(user_ids, 0)

    async def read_generation_changes(
        self, since: int, names: tuple[str, ...]
    ) -> GenerationChanges:
        return GenerationChanges(policy=0, org_seq=0, orgs={})


@dataclass(slots=True)
class _SharedAuthorityInstall:
    """The shared authority a workload installs, and the one it put back."""

    previous: _permissions.LocalAuthEpochs | SharedAuthEpochs | None = None


_SHARED_INSTALL = immortal(_SharedAuthorityInstall())


def _install_shared_authority() -> None:
    """Serve the stamp compare from a process-shared authority, as a deployment
    over ``DatabaseSessionStore`` does. The window is an hour, so the measured
    reads are the ones inside it — the per-request path — and never the store.
    """
    _SHARED_INSTALL.previous = _permissions._auth_epochs
    _permissions._auth_epochs = immortal(
        SharedAuthEpochs(store=_ReadyEpochStore(), local_ttl_seconds=3600.0)
    )


def _restore_authority() -> None:
    previous = _SHARED_INSTALL.previous
    if previous is not None:
        _permissions._auth_epochs = previous
        _SHARED_INSTALL.previous = None


def make_session_stamp_fresh_shared(index: int) -> Callable[[int], None]:
    """``stale_authorization_stamp`` on a fresh session under a SHARED authority.

    The same decision as ``session_stamp_fresh``, with the epoch authority a
    deployment gets from a process-shared session store: the user's epoch and
    the policy generation come from the snapshot read at most once per
    ``AUTH_EPOCH_LOCAL_TTL_SECONDS``, and every request in between reads that
    snapshot. The first call reads the store (the ready store answers without
    suspending); every call after it is the in-window read.
    """
    user_id = 92_000 + index
    session = {
        "user_id": user_id,
        "_auth_epoch": 0,
        "_policy_generation": policy_generation(),
    }
    decide = stale_authorization_stamp
    drive_ready_coroutine(decide(session, user_id))

    def work(_i: int) -> None:
        coro = decide(session, user_id)
        try:
            coro.send(None)
        except StopIteration:
            return

    return work


@register
def _session_stamp_fresh_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="session_stamp_fresh_shared",
        area="http",
        make_work=make_session_stamp_fresh_shared,
        description=(
            "the per-request stamp compare under a process-shared epoch authority"
        ),
        covers=("hyperdjango/auth/permissions.py", "hyperdjango/auth/sessions.py"),
        setup=_install_shared_authority,
        teardown=_restore_authority,
    )


@register
def _session_stamp_fresh() -> ScalingWorkload:
    return ScalingWorkload(
        name="session_stamp_fresh",
        area="http",
        make_work=make_session_stamp_fresh,
        description="the per-request (user epoch, policy generation) compare",
        covers=("hyperdjango/auth/permissions.py", "hyperdjango/auth/sessions.py"),
    )


@register
def _session_stamp_fresh_orgs() -> ScalingWorkload:
    return ScalingWorkload(
        name="session_stamp_fresh_orgs",
        area="http",
        make_work=make_session_stamp_fresh_orgs,
        description="the per-request stamp compare on a session with 3 organizations",
        covers=("hyperdjango/auth/permissions.py", "hyperdjango/auth/sessions.py"),
    )


@register
def _session_dict_construct() -> ScalingWorkload:
    return ScalingWorkload(
        name="session_dict_construct",
        area="http",
        make_work=make_session_dict_construct,
        description="request.session built from the store's decoded payload",
        covers=("hyperdjango/auth/sessions.py",),
    )


@register
def _session_dict_set() -> ScalingWorkload:
    return ScalingWorkload(
        name="session_dict_set",
        area="http",
        make_work=make_session_dict_set,
        description="an application write through the session bridge",
        covers=("hyperdjango/auth/sessions.py",),
    )


class _BenchGuardedCBV(LoginRequiredMixin, BaseView):
    """The same one-handler view behind the authentication mixin.

    ``LoginRequiredMixin.dispatch`` reads the request's user, decides, and hands
    the request on to the view's own dispatch — the hop this row prices.
    """

    async def get(self, request, **kwargs):
        return Response.json({"ok": "yes"})


_GUARDED_CBV_HANDLER = _BenchGuardedCBV.as_view()


def make_guarded_cbv_dispatch(_index: int) -> Callable[[int], None]:
    handler = _GUARDED_CBV_HANDLER
    request = _dispatch_request()
    request.user = SessionUser({"id": 1 + _index, "username": "alice"})

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


@register
def _guarded_cbv_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="cbv_view_dispatch_mixin",
        area="http",
        make_work=make_guarded_cbv_dispatch,
        description="a class-based view GET through the login-required mixin",
        covers=("hyperdjango/views.py",),
    )


# ── Several guarded views on one thread ──────────────────────────────────────
#
# The row above registers ONE guarded class, so whatever the guard's dispatch
# reads off the view's class is only ever read off that one class and stays
# specialised. An application registers dozens, and a thread serving it
# dispatches through a different one on almost every request. These five are
# the smallest set that covers every guard shape — login alone, permission
# alone, and both stacked — and each call walks them in turn, which is what a
# mixed route table looks like to one worker.


class _BenchLoginA(LoginRequiredMixin, BaseView):
    async def get(self, request, **kwargs):
        return Response.json({"ok": "login-a"})


class _BenchLoginB(LoginRequiredMixin, BaseView):
    async def get(self, request, **kwargs):
        return Response.json({"ok": "login-b"})


class _BenchPermA(PermissionRequiredMixin, BaseView):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"ok": "perm-a"})


class _BenchPermB(PermissionRequiredMixin, BaseView):
    permission_required = ["edit_user"]

    async def get(self, request, **kwargs):
        return Response.json({"ok": "perm-b"})


class _BenchBothGuards(LoginRequiredMixin, PermissionRequiredMixin, BaseView):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"ok": "both"})


# One registration per class, made once, as an application makes them.
_GUARDED_LOGIN_A = _BenchLoginA.as_view()
_GUARDED_PERM_A = _BenchPermA.as_view()
_GUARDED_LOGIN_B = _BenchLoginB.as_view()
_GUARDED_BOTH = _BenchBothGuards.as_view()
_GUARDED_PERM_B = _BenchPermB.as_view()


def make_guarded_many_dispatch(_index: int) -> Callable[[int], None]:
    """Five guarded registrations dispatched in turn, every guard passing.

    The user carries the permission every permission guard asks for, so each
    dispatch reaches its handler through the whole guard chain — refusals are
    not what a serving thread spends its time on. One call is the five
    dispatches, so the row reports dispatches per second.
    """
    login_a = _GUARDED_LOGIN_A
    perm_a = _GUARDED_PERM_A
    login_b = _GUARDED_LOGIN_B
    both = _GUARDED_BOTH
    perm_b = _GUARDED_PERM_B
    request = _dispatch_request()
    request.user = SessionUser(
        {"id": 1 + _index, "username": "alice", "permissions": ["edit_user"]}
    )

    def work(_i: int) -> None:
        _resolve(login_a(request))
        _resolve(perm_a(request))
        _resolve(login_b(request))
        _resolve(both(request))
        _resolve(perm_b(request))

    return work


@register
def _guarded_many_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="cbv_view_dispatch_guarded_many",
        area="http",
        make_work=make_guarded_many_dispatch,
        description="five guarded class-based views GET in turn on each thread",
        covers=("hyperdjango/views.py",),
        ops_per_call=5,
    )


class _NestedBook(TimestampMixin, Model):
    """A child resource, the shape a nested route serves."""

    class Meta:
        table = "bench_scaling_nested_book"

    id: int = Field(primary_key=True, auto=True)
    author_id: int = Field(default=0)
    title: str = Field(max_length=80)


class _NestedBookSerializer(ModelSerializer):
    class Meta:
        model = _NestedBook
        fields = ("id", "author_id", "title")


class _NestedBookViewSet(NestedViewSetMixin, ViewSet):
    """A child viewset mounted under its parent, as `NestedRouter` mounts one."""

    model = _NestedBook
    serializer_class = _NestedBookSerializer
    parent_lookup_field = "author_id"


def make_nested_get_queryset(_index: int) -> Callable[[int], None]:
    """``NestedViewSetMixin.get_queryset`` — once per request on a nested route.

    The view and its URL kwargs are this thread's own, because a dispatch builds
    one per request. No database is touched: the mixin asks its base for the
    queryset and narrows it, and neither step executes anything.
    """
    view = _NestedBookViewSet()
    view._parent_lookup = "author_id"
    view.kwargs = {"author_id": 7 + _index}
    get_queryset = view.get_queryset

    def work(_i: int) -> None:
        get_queryset()

    return work


@register
def _nested_get_queryset() -> ScalingWorkload:
    return ScalingWorkload(
        name="nested_viewset_get_queryset",
        area="http",
        make_work=make_nested_get_queryset,
        description="the parent-scoped queryset a nested route builds per request",
        covers=("hyperdjango/rest.py",),
    )


def make_exception_to_response(_index: int) -> Callable[[int], None]:
    """``exception_to_response(exc)`` — the whole error-response policy.

    ``api_exception_build`` above stops at the exception object; this is what
    happens to it next, on every error a client is told about: the status is
    resolved, the body dict is built, and ``Response.json`` serializes it. The
    exception is this thread's own because a handler raises its own. Until
    this package the function also ran an ``import`` statement on each call,
    which is why the row is registered separately from the constructor.
    """
    to_response = exception_to_response
    exc = ValidationError(own_str("This field is required."))

    def work(_i: int) -> None:
        to_response(exc)

    return work


@register
def _exception_to_response() -> ScalingWorkload:
    return ScalingWorkload(
        name="exception_to_response",
        area="http",
        make_work=make_exception_to_response,
        description="the Response an escaped exception is turned into",
        covers=("hyperdjango/exceptions.py",),
    )


# ── Static files, conditional REST responses, throttles ──────────────────────
#
# Three per-request paths whose helpers were written as staticmethods and
# reached through ``self``. A staticmethod read that way never specialises
# (``Python/specialize.c``, the non-overriding-descriptor case), so each call
# is a generic attribute lookup on the owner — on the one middleware instance
# every thread shares, that lookup takes the instance's lock.

_STATIC_COVERS = ("hyperdjango/staticfiles.py",)

#: A content-hashed asset name, so the Cache-Control build asks whether the
#: name carries a hash and answers ``immutable``.
_STATIC_PATH = "css/app.a1b2c3d4e5f6.css"

_STATIC_HEADERS: dict[str, str] = {
    "host": "example.test",
    "user-agent": "hyper-bench/1.0",
    "accept": "text/css,*/*;q=0.1",
    "accept-encoding": "gzip, deflate, br",
}


def _pinned_static_middleware() -> StaticFilesMiddleware:
    """One middleware for the process, pinned the way the served app pins it."""
    middleware = StaticFilesMiddleware(static_dirs=[], use_cache=True)
    middleware.pin_process_lifetime()
    return middleware


_STATIC_MIDDLEWARE = _pinned_static_middleware()


def make_static_build_response(_index: int) -> Callable[[int], None]:
    """``StaticFilesMiddleware._build_response`` for a cached, gzip-accepted asset.

    What every static hit runs once the file is found: the conditional checks,
    the header block with its Cache-Control (which asks whether the name is
    content-hashed), and the Accept-Encoding negotiation that picks the
    pre-compressed body. The middleware is the one every thread shares; the
    request and the cached bytes are this thread's own, as a cache entry's
    bytes are read, not written, by the request serving them.
    """
    build = _STATIC_MIDDLEWARE._build_response
    request = Request(
        method=own_str("GET"),
        path=own_str("/static/" + _STATIC_PATH),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(_STATIC_HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )
    content = own_bytes(b"body{margin:0;padding:0}" * 8)
    gzipped = own_bytes(b"\x1f\x8b-precompressed-bytes")
    content_type = own_str("text/css; charset=utf-8")
    etag = own_str("a1b2c3d4e5f6")
    path = own_str(_STATIC_PATH)

    def work(_i: int) -> None:
        build(request, content, gzipped, content_type, etag, 1_700_000_000.0, path)

    return work


@register
def _static_build_response() -> ScalingWorkload:
    return ScalingWorkload(
        name="static_build_response",
        area="http",
        make_work=make_static_build_response,
        description="a static hit's headers and gzip negotiation on the shared middleware",
        covers=_STATIC_COVERS,
    )


#: The assets the cache-hit row finds in the shared middleware's file cache,
#: and the modification time each was read at.
_STATIC_CACHED_NAMES = tuple(f"css/part{n}.a1b2c3d4e5f6.css" for n in range(8))
_STATIC_CACHED_MTIME = 1_700_000_000.0

for _name in _STATIC_CACHED_NAMES:
    _STATIC_MIDDLEWARE._store_file(
        _name,
        b"body{margin:0;padding:0}" * 8,
        b"\x1f\x8b-precompressed-bytes",
        "text/css; charset=utf-8",
        "a1b2c3d4e5f6",
        _STATIC_CACHED_MTIME,
    )
del _name


def make_static_file_cache_hit(_index: int) -> Callable[[int], None]:
    """``StaticFilesMiddleware._cached_file`` finding a fresh entry.

    The in-memory file cache every static hit consults once the file is found
    and stat'ed: one process-lifetime middleware, one byte-budgeted cache
    shared by every thread, a thread's repeat hit answered from its own front
    and the store's recency marked once per ``STATIC_FRONT_REFRESH_HITS``. The
    names are this thread's own copies; the cache and its entries are the
    process's.
    """
    lookup = _STATIC_MIDDLEWARE._cached_file
    names = tuple(own_str(name) for name in _STATIC_CACHED_NAMES)
    count = len(names)
    mtime = _STATIC_CACHED_MTIME + 0.0

    def work(i: int) -> None:
        lookup(names[i % count], mtime)

    return work


@register
def _static_file_cache_hit() -> ScalingWorkload:
    return ScalingWorkload(
        name="static_file_cache_hit",
        area="http",
        make_work=make_static_file_cache_hit,
        description="a fresh hit in the shared middleware's byte-budgeted file cache",
        covers=_STATIC_COVERS,
    )


class _BenchCacheable(CacheableMixin):
    """The conditional-response mixin on its own, as a view composes it."""

    cache_max_age = 60


def make_rest_etag_conditional(_index: int) -> Callable[[int], None]:
    """``CacheableMixin._check_conditional`` against a three-tag If-None-Match.

    A cacheable GET compares the response's ETag with every tag the client
    sent. None matches here, so each call unquotes the server's tag and all
    three of the client's. The view is this thread's own, as dispatch builds
    one per request.
    """
    view = _BenchCacheable()
    check_conditional = view._check_conditional
    headers = dict(_DISPATCH_HEADERS)
    headers["if-none-match"] = own_str('W/"aaaa1111", "bbbb2222", W/"cccc3333"')
    request = Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(headers),
        query_string="",
        body=b"",
        path_params={},
    )
    etag = own_str('W/"dddd4444"')

    def work(_i: int) -> None:
        check_conditional(request, etag)

    return work


@register
def _rest_etag_conditional() -> ScalingWorkload:
    return ScalingWorkload(
        name="rest_etag_conditional",
        area="http",
        make_work=make_rest_etag_conditional,
        description="a cacheable GET's ETag compared against three If-None-Match tags",
        covers=("hyperdjango/rest.py",),
    )


def make_rest_throttle_construct(_index: int) -> Callable[[int], None]:
    """``AnonRateThrottle()`` — one per throttle class per throttled request.

    Dispatch instantiates each of the view's throttle classes per request, and
    the constructor parses the class's rate string into a count and a window.
    """
    build = AnonRateThrottle

    def work(_i: int) -> None:
        build()

    return work


@register
def _rest_throttle_construct() -> ScalingWorkload:
    return ScalingWorkload(
        name="rest_throttle_construct",
        area="http",
        make_work=make_rest_throttle_construct,
        description="a rate throttle built per throttled request, parsing its rate",
        covers=("hyperdjango/rest.py",),
    )


# ── The native dispatch's coroutine runner ────────────────────────────────────
#
# A handler registered without the app wrapper is a bare coroutine function,
# and the native server resolves every request to one through
# `run_handler_coro`: find this worker's persistent event loop, poke it into
# looking like it is running, start the coroutine as an eager Task, read the
# result. `app.handle` reaches the same `run_coro_on_loop` through
# `_run_dispatch`, so this row is the loop lookup and the eager Task every
# native request pays before the handler body runs.
#
# First measured by `scripts/bench_thread_owned_state_scaling.py`, where it
# read 2.3x at twenty-four threads — it scales, well short of the control, on
# the one path every request takes.


async def _never_suspends() -> int:
    """A handler body that returns on its first step."""
    return 1


def make_coro_dispatch(_index: int) -> Callable[[int], None]:
    """``run_handler_coro`` on a coroutine that never suspends.

    The loop is this thread's own, created on the first call and found in the
    process table by thread id on every call after, as a native worker's is.
    The coroutine is built per call because a request builds one.
    """
    run = run_handler_coro
    handler = _never_suspends

    def work(_i: int) -> None:
        run(handler())

    return work


@register
def _coro_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="coro_dispatch",
        area="http",
        make_work=make_coro_dispatch,
        description=(
            "native._coro.run_handler_coro on a never-suspending coroutine, "
            "the loop lookup and eager Task every native dispatch pays"
        ),
        covers=("hyperdjango/native/_coro.py",),
        teardown=close_all_thread_loops,
    )
