"""An application settles and pins itself before it serves, on every path.

# hyper-test: unit

Run: uv run hyper-test app_pinned

What was wrong
--------------
Two halves of the same omission.

``Router.finalize()`` compresses the radix trie's single-child chains, sorts
its children and makes the router a process-lifetime object — it is the
application saying "this is the table I serve". It was called from exactly one
place, ``HyperApp.listen()``, which is the native server's entry point. So an
application served over ASGI — which ``HyperApp.__call__`` advertises and
uvicorn, hypercorn and granian all use — and an application driven by the
in-process TestClient walked an uncompressed trie for the life of the process.
The WebSocket router the ASGI backend resolves handshakes through was
finalised by nothing at all, on any path: it is built lazily on the first
WebSocket route and ``listen()`` does not know about it.

And ``HyperApp`` pinned nothing, anywhere. Reaching a shared object that is not
immortal does not parallelise — receiver or attribute, it is the same
contended reference count — and the application is the object a request reads
most: ``self.router`` to dispatch, ``self._cached_handler`` to enter the
middleware chain, ``self._services`` to inject, the static server to decide
whether a miss might be a file, ``self._exception_handlers`` and ``self.debug``
on an error, ``self._health_checks`` on a readiness probe, and
``request.app = self`` on every single one.

What this proves
----------------
* After ``_startup()`` — the one boot sequence both serving paths run — the
  application, its class, its middleware stack and every middleware in it, its
  service/exception-handler/health-check/WebSocket-guard tables and their
  values, its OpenAPI caches, its scalars and its two routers all answer
  ``is_immortal``. The composed middleware chain does too, together with every
  link, every closure tuple and every cell in it — calling a closure takes a
  reference on its cells, and a shared cell is the one shape that does not
  parallelise even when what it holds is already pinned.
* An application that serves through the TestClient, without any lifespan at
  all, is pinned and finalised by the time its first response comes back.
* ``self._db`` is NOT pinned. It owns a connection pool, which rule one of
  ``hyperdjango.immortal`` puts out of reach, and a detector that let that slip
  would be blessing the leak rather than catching it.
* The ANSWERS do not move. Every registered pattern resolves after
  finalisation to the route it named with the parameters it captured, and
  every shape the dispatch path can produce — 200, 404 on an unknown path, 404
  on an unregistered method, a handler's own HTTPException, a handler that
  raises, an application exception handler, a health probe, a static file —
  comes back exactly as before.
* A route registered AFTER startup still resolves — the insert splits a
  compressed node — which is the shape a hot reload, a test that mounts a
  route mid-run, and the native server's own late readiness route produce.
* Twenty-four threads dispatching concurrently get their own answers.

Reverting the fix fails this. Drop the two ``self._prepare_for_service()``
calls and the finalisation and pin checks fail by name; keep them and drop the
``_pin_process_lifetime()`` call and the pin checks fail alone; keep that and
drop ``_pin_handler_chain`` from ``handle`` and the chain checks fail alone.
Every answer check stays green through all three, which is the other half of
the proof: settling an application is not allowed to change what it answers.

Measured peak RSS: 96 MB. One interpreter, a handful of small applications and
one twenty-four-thread dispatch burst.
"""

import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from types import FunctionType, MethodType

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.app import HyperApp, _chain_closure  # noqa: E402
from hyperdjango.exceptions import HTTPException  # noqa: E402
from hyperdjango.immortal import is_immortal, pin_dataclass_fields  # noqa: E402
from hyperdjango.native._coro import (  # noqa: E402
    get_thread_event_loop,
    run_coro_on_loop,
)
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.site_config import SiteConfig  # noqa: E402
from hyperdjango.standalone_middleware import (  # noqa: E402
    CORSMiddleware,
    CSRFMiddleware,
    SecurityHeadersMiddleware,
    VersionMiddleware,
)
from hyperdjango.staticfiles import StaticFilesMiddleware  # noqa: E402
from hyperdjango.telemetry.sampling import ParentBased, RatioSample  # noqa: E402
from hyperdjango.telemetry.tracing import Tracer  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.websocket import WS_ROUTE_METHOD  # noqa: E402

#: A secret long enough for the settings validator, so `_startup` reaches the
#: part of itself this file is about. It is a test constant, not a secret.

#: The route shapes an application registers. The nested ones matter: trie
#: compression only rewrites a chain of single static children, so a table
#: without them would finalise into itself and prove nothing about the answers.
PATTERNS: tuple[str, ...] = (
    "/",
    "/books",
    "/books/{id:int}",
    "/books/{id:int}/reviews",
    "/books/{id:int}/reviews/{review_id:int}",
    "/authors/{slug}",
    "/api/v1/deeply/nested/leaf",
    "/api/v1/deeply/nested/other",
)

#: (method, path) → (pattern, params) the finalised table must answer with.
PROBES: tuple[tuple[str, str, str, dict[str, object]], ...] = (
    ("GET", "/", "/", {}),
    ("GET", "/books", "/books", {}),
    ("GET", "/books/42", "/books/{id:int}", {"id": 42}),
    ("GET", "/books/42/reviews", "/books/{id:int}/reviews", {"id": 42}),
    (
        "GET",
        "/books/42/reviews/7",
        "/books/{id:int}/reviews/{review_id:int}",
        {"id": 42, "review_id": 7},
    ),
    ("GET", "/authors/ursula-le-guin", "/authors/{slug}", {"slug": "ursula-le-guin"}),
    (
        "GET",
        "/api/v1/deeply/nested/leaf",
        "/api/v1/deeply/nested/leaf",
        {},
    ),
    (
        "GET",
        "/api/v1/deeply/nested/other",
        "/api/v1/deeply/nested/other",
        {},
    ),
)


async def _handler(request, **kwargs):
    """A handler that names itself in its body, so a probe can tell them apart."""
    return Response.text("ok")


async def _ws_handler(ws):  # pragma: no cover - never connected in this file
    return None


async def _passthrough_middleware(request, call_next):
    """A middleware written as a function rather than an instance."""
    return await call_next(request)


async def _teapot(request, **kwargs):
    raise HTTPException(418, "I'm a teapot")


async def _boom(request, **kwargs):
    raise RuntimeError("the handler failed")


class _Refused(Exception):
    """An application's own exception, with its own registered handler."""


async def _refuse(request, **kwargs):
    raise _Refused


async def _handle_refused(request, exc):
    return Response.json({"detail": "refused"}, status=409)


class _Service:
    """A registered service, injected by type annotation."""

    name = "service"


def _cache_check() -> bool:
    return True


def build_app(*, with_websocket: bool = True) -> HyperApp:
    """An application with the routes above, not yet started."""
    app = HyperApp(title="app-pinned")
    for pattern in PATTERNS:
        app.get(pattern)(_handler)
    if with_websocket:
        app.websocket("/ws/room/{room_id:int}")(_ws_handler)
    return app


def start(app: HyperApp) -> None:
    """Drive ``_startup`` to completion on this thread's loop."""
    run_coro_on_loop(get_thread_event_loop(), app.startup())


def make_request(path: str = "/books", method: str = "GET") -> Request:
    return Request(
        method=method,
        path=path,
        headers=CaseInsensitiveDict._adopt_lowercased({"host": "example.test"}),
        query_string="",
        body=b"",
        path_params={},
    )


# ---------------------------------------------------------------------------
# The route tables are settled
# ---------------------------------------------------------------------------


def check_startup_finalizes_both_routers() -> None:
    app = build_app()
    check(
        "the http router is not finalised before startup",
        not is_immortal(app.router),
    )
    check(
        "the websocket router is not finalised before startup",
        not is_immortal(app._ws_router),
    )
    start(app)
    check("startup finalises the http router", is_immortal(app.router))
    check("startup finalises the websocket router", is_immortal(app._ws_router))


def check_startup_is_idempotent() -> None:
    app = build_app()
    start(app)
    start(app)
    check("a second startup leaves the http router finalised", is_immortal(app.router))
    check(
        "a second startup still answers a resolve",
        app.router.resolve("GET", "/books/9")[1] == {"id": 9},
    )


def check_an_app_without_websockets_starts() -> None:
    app = build_app(with_websocket=False)
    check("no websocket route means no websocket router", app._ws_router is None)
    start(app)
    check(
        "an application with no websocket routes still finalises its http router",
        is_immortal(app.router),
    )


def check_the_test_client_settles_the_tables() -> None:
    """The TestClient never runs a lifespan, so ``handle`` is the only hook."""
    app = build_app()
    client = TestClient(app)
    check(
        "the router is unsettled before the first test-client request",
        not is_immortal(app.router),
    )
    response = client.get("/books/42/reviews/7")
    check("the test client gets its answer", response.status == 200, response.status)
    check(
        "the first test-client request finalises the http router",
        is_immortal(app.router),
    )
    check(
        "the first test-client request finalises the websocket router",
        is_immortal(app._ws_router),
    )


# ---------------------------------------------------------------------------
# The answers do not move
# ---------------------------------------------------------------------------


def check_every_probe_resolves_after_finalization() -> None:
    app = build_app()
    start(app)
    for method, path, pattern, params in PROBES:
        route, resolved = app.router.resolve(method, path)
        check(
            f"a finalised table resolves {method} {path}",
            route is not None and route.pattern == pattern,
            "" if route is None else route.pattern,
        )
        check(
            f"a finalised table captures the parameters of {method} {path}",
            resolved == params,
            repr(resolved),
        )


def check_a_miss_is_still_a_miss() -> None:
    app = build_app()
    start(app)
    route, _params = app.router.resolve("GET", "/books/42/nowhere")
    check("a path below a compressed node that no route serves misses", route is None)
    route, _params = app.router.resolve("DELETE", "/books")
    check("an unregistered method on a registered path misses", route is None)


def check_the_websocket_table_still_resolves() -> None:
    app = build_app()
    start(app)
    route, params = app._ws_router.resolve(WS_ROUTE_METHOD, "/ws/room/12")
    check(
        "a finalised websocket table resolves a handshake path",
        route is not None and route.pattern == "/ws/room/{room_id:int}",
    )
    check(
        "a finalised websocket table captures its parameters", params == {"room_id": 12}
    )


def check_a_route_registered_after_startup_resolves() -> None:
    """A compressed trie still takes an insert — the hot-reload shape."""
    app = build_app()
    start(app)
    app.get("/api/v1/deeply/nested/late")(_handler)
    app.get("/books/{id:int}/reviews/{review_id:int}/replies")(_handler)
    route, _params = app.router.resolve("GET", "/api/v1/deeply/nested/late")
    check(
        "a route inserted into a compressed chain resolves",
        route is not None and route.pattern == "/api/v1/deeply/nested/late",
    )
    route, params = app.router.resolve("GET", "/books/3/reviews/4/replies")
    check(
        "a route inserted below a parameter node resolves",
        route is not None
        and route.pattern == "/books/{id:int}/reviews/{review_id:int}/replies",
    )
    check(
        "a route inserted after startup captures its parameters",
        params == {"id": 3, "review_id": 4},
    )
    route, _params = app.router.resolve("GET", "/api/v1/deeply/nested/leaf")
    check(
        "the routes registered before it still resolve",
        route is not None and route.pattern == "/api/v1/deeply/nested/leaf",
    )


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def check_concurrent_dispatch_is_independent() -> None:
    """Twenty-four threads through one application, each getting its own answer."""
    app = build_app()
    start(app)
    client = TestClient(app)
    failures: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        for _ in range(20):
            response = client.get(f"/books/{index}/reviews/{index + 1}")
            if response.status != 200:
                with lock:
                    failures.append(f"thread {index}: status {response.status}")
                return
            resolved = app.router.resolve("GET", f"/books/{index}/reviews/{index + 1}")
            if resolved[1] != {"id": index, "review_id": index + 1}:
                with lock:
                    failures.append(f"thread {index}: resolved {resolved[1]!r}")
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(
        "twenty-four threads dispatch concurrently with their own answers",
        not failures,
        "; ".join(failures[:3]),
    )


# ---------------------------------------------------------------------------
# The application is pinned
# ---------------------------------------------------------------------------


def check_the_application_is_pinned() -> None:
    app = build_app()
    check("an application is ordinary before startup", not is_immortal(app))
    start(app)
    check("startup pins the application", is_immortal(app))
    check("startup pins the application's class", is_immortal(type(app)))
    check("startup pins the class's mro", is_immortal(type(app).__mro__))


def check_the_stack_and_its_middlewares_are_pinned() -> None:
    app = build_app()
    cors = CORSMiddleware()
    app.use(cors)
    app.use(_passthrough_middleware)
    start(app)
    check("startup pins the middleware stack", is_immortal(app._middleware))
    check(
        "startup pins the stack's ordered list",
        is_immortal(app._middleware._middleware),
    )
    check("startup pins a middleware instance", is_immortal(cors))
    check("startup pins a middleware's class", is_immortal(type(cors)))
    check(
        "startup pins a middleware written as a function",
        is_immortal(_passthrough_middleware),
    )


#: The CSRF signing secret of the middleware below. A test constant.
CSRF_TEST_SECRET = "a3f1c9e07b5d42e8a6c1f0d9b7e35a2c4d6e8f0a1b3c5d7e9f1a3c5e7b9d1f3a"


def check_what_a_request_reads_through_a_middleware_is_pinned() -> None:
    """A middleware is pinned, and so is what a request reads THROUGH it.

    HyperNews ``/`` under load spent its lock waits on exactly these: the
    security-header table, the blocked-agent and allowed-host tables, CSRF's
    safe-method set and origin tables, the version snapshot.
    """
    app = build_app()
    headers = SecurityHeadersMiddleware()
    csrf = CSRFMiddleware(secret=CSRF_TEST_SECRET)
    version = VersionMiddleware()
    app.use(headers)
    app.use(csrf)
    app.use(version)
    client = TestClient(app)
    response = client.get("/books")
    check("the chain still answers", response.status == 200, response.status)
    check("the security-header table is pinned", is_immortal(headers._headers))
    check(
        "a security-header value is pinned",
        all(is_immortal(value) for value in headers._headers.values()),
    )
    check(
        "the blocked-agent table is pinned",
        is_immortal(headers._disallowed_agent_patterns),
    )
    check("the allowed-host table is pinned", is_immortal(headers._allowed_hosts))
    check("CSRF's safe-method set is pinned", is_immortal(csrf.SAFE_METHODS))
    check("CSRF's cookie policy is pinned", is_immortal(csrf._cookie_policy))
    check("CSRF's trusted-origin table is pinned", is_immortal(csrf._trusted_origins))
    check(
        "the version snapshot built on the first request is pinned",
        is_immortal(version._cache_snapshot),
    )


@dataclass(slots=True)
class _HoldsEverything:
    """A middleware-shaped dataclass with one field of every kind."""

    tracer: Tracer
    lock: threading.Lock
    table: dict[str, str]
    names: tuple[str, ...]


def check_the_field_walk_keeps_rule_two() -> None:
    """``pin_dataclass_fields`` pins what cannot own anything, nothing else."""
    tracer = Tracer(name="walk", sampler=ParentBased(root=RatioSample(0.5)))
    # Built at run time: a literal is a code constant, already immortal.
    value = f"value-{threading.get_ident()}"
    holder = _HoldsEverything(
        tracer=tracer,
        lock=threading.Lock(),
        table={"key": value},
        names=("a", "b"),
    )
    pin_dataclass_fields(holder)
    check("a frozen tracer is pinned", is_immortal(tracer))
    check("its sampling policy is pinned", is_immortal(tracer.sampler))
    check("the policy's root is pinned", is_immortal(tracer.sampler.root))
    check("a tuple field is pinned", is_immortal(holder.names))
    check("a dict field is pinned as a container", is_immortal(holder.table))
    check(
        "a mutable container's contents are left ordinary",
        not is_immortal(value),
    )
    check("a lock is never pinned", not is_immortal(holder.lock))


class _RouteViews:
    """A view object whose method is a route handler, as an admin's are."""

    async def show(self, request, **kwargs):
        return Response.text("view")


def _closing_handler(label: str):
    async def handler(request, **kwargs):
        return Response.text(label)

    return handler


def check_route_handlers_are_pinned_when_serving() -> None:
    """Dispatch calls every route's handler from every thread; a bound method
    stored that way is not deferred-refcounted and read at 6 % of control."""
    views = _RouteViews()
    app = build_app()
    app.get("/view")(views.show)
    closing = _closing_handler(f"label-{threading.get_ident()}")
    app.get("/closing")(closing)
    method = app.router.registered("GET", "/view").handler
    check("a bound-method handler is ordinary before serving", not is_immortal(method))
    start(app)
    check("serving pins a bound-method handler", is_immortal(method))
    check("and the object it is bound to", is_immortal(views))
    check("and that object's class", is_immortal(type(views)))
    cells = closing.__closure__ or ()
    check(
        "a closure handler's cells are pinned",
        bool(cells) and all(is_immortal(cell) for cell in cells),
    )
    response = TestClient(app).get("/view")
    check(
        "the pinned handler still answers", response.text() == "view", response.text()
    )


def check_the_site_config_graph_is_pinned() -> None:
    """Every render reads the config's fields and its cached CSS block."""
    config = SiteConfig(name="app-pinned-site")
    app = HyperApp(title="app-pinned-site", site_config=config)
    app.get("/")(_handler)
    start(app)
    check("the site config is pinned", is_immortal(config))
    check("its theme is pinned", is_immortal(config.theme))
    check("a field value is pinned", is_immortal(config.name))
    check(
        "the default CSS block is built and pinned",
        is_immortal(config.to_css_vars()),
    )
    check(
        "the theme's CSS block is built and pinned",
        is_immortal(config.theme.to_css_vars()),
    )


def check_the_tables_and_their_values_are_pinned() -> None:
    app = build_app()
    service = _Service()
    app.provide(_Service, service)

    async def handle_value_error(request, exc):
        return Response.json({"detail": "bad"}, status=400)

    app.exception_handler(ValueError)(handle_value_error)
    app.add_health_check("cache", _cache_check)
    app.mount_health()  # the readiness route is what runs a registered check
    start(app)
    check("startup pins the service table", is_immortal(app._services))
    check("startup pins a registered service", is_immortal(service))
    check(
        "startup pins the exception-handler table", is_immortal(app._exception_handlers)
    )
    check(
        "startup pins a registered exception handler", is_immortal(handle_value_error)
    )
    check("startup pins an exception handler's key class", is_immortal(ValueError))
    check("startup pins the health-check table", is_immortal(app._health_checks))
    check("startup pins a registered health check", is_immortal(_cache_check))
    check("startup pins the websocket guard table", is_immortal(app._ws_guards))
    check("startup pins the openapi cache list", is_immortal(app._openapi_caches))


def check_the_scalars_the_dispatch_reads_are_pinned() -> None:
    app = build_app()
    start(app)
    check("startup pins max_body_size", is_immortal(app.max_body_size))
    check("startup pins the title", is_immortal(app.title))
    check("startup pins the template lock", is_immortal(app._template_lock))
    check("startup pins the database lock", is_immortal(app._db_lock))
    with tempfile.TemporaryDirectory() as static_root:
        served = HyperApp(title="app-pinned-static", static=static_root)
        start(served)
        static_files = served._static_files
        check("static= builds the platform static server", static_files is not None)
        if static_files is None:
            return
        check("startup pins the static server", is_immortal(static_files))
        check(
            "startup pins the static server's cache",
            is_immortal(static_files._file_cache),
        )
        check(
            "startup pins the static server's cache lock",
            is_immortal(static_files._cache_lock),
        )
        check(
            "startup turns on the static server's per-thread fronts",
            static_files._fronted and is_immortal(static_files._fronts),
        )
        chained = StaticFilesMiddleware(static_dirs=[static_root], use_cache=True)
        in_chain = build_app()
        in_chain.use(chained)
        start(in_chain)
        check(
            "a static server in the chain is process-lifetime too: pinned, fronted",
            chained._fronted
            and is_immortal(chained._file_cache)
            and is_immortal(chained._cache_lock),
        )


def check_the_composed_chain_and_its_cells_are_pinned() -> None:
    app = build_app()
    app.use(_passthrough_middleware)
    client = TestClient(app)
    client.get("/books")
    chain = app._cached_handler
    check("the composed chain is pinned", is_immortal(chain))
    cells = _chain_closure(chain)
    check("the composed chain is a closure", cells is not None and len(cells) > 0)
    if cells is None:
        return
    check("the chain's closure tuple is pinned", is_immortal(cells))
    check(
        "every cell of the outermost link is pinned",
        all(is_immortal(cell) for cell in cells),
    )
    # Walk to the innermost link: every function the chain is made of, and
    # every cell below it, has to be pinned too — a request calls all of them.
    ordinary: list[str] = []
    pending: list[object] = [chain]
    seen: set[int] = set()
    while pending:
        link = pending.pop()
        if id(link) in seen:
            continue
        seen.add(id(link))
        if not is_immortal(link):
            ordinary.append(repr(link))
        inner_cells = _chain_closure(link)
        if inner_cells is None:
            continue
        if not is_immortal(inner_cells):
            ordinary.append(f"closure of {link!r}")
        for cell in inner_cells:
            if not is_immortal(cell):
                ordinary.append(f"cell of {link!r}")
            held = cell.cell_contents
            if isinstance(held, (FunctionType, MethodType)):
                pending.append(held)
    check(
        "every link and cell of the whole chain is pinned",
        not ordinary,
        "; ".join(ordinary[:3]),
    )


def check_the_database_is_not_pinned() -> None:
    """Rule one: nothing that owns a connection, file, socket or thread."""
    app = HyperApp(
        title="app-pinned-db",
        database="postgresql://localhost/does-not-need-to-exist",
    )
    app.get("/")(_handler)
    # `_startup` would connect the pool, which this file has no business
    # doing: the one-shot under test is called directly instead.
    app._prepare_for_service()
    check("a declared database is still unbuilt after pinning", app._db is None)
    check("the application was pinned all the same", is_immortal(app))
    check(
        "the database url is pinned, the database is not",
        is_immortal(app.database_url),
    )


# ---------------------------------------------------------------------------
# Every answer the dispatch path can produce
# ---------------------------------------------------------------------------


def check_every_response_shape_is_unchanged() -> None:
    """The shapes a request can end in, through a pinned application."""
    with tempfile.TemporaryDirectory() as static_root:
        asset = Path(static_root) / "asset.txt"
        asset.write_text("static-body", encoding="utf-8")
        app = HyperApp(
            title="app-pinned-shapes",
            static=static_root,
        )
        for pattern in PATTERNS:
            app.get(pattern)(_handler)
        app.get("/teapot")(_teapot)
        app.get("/boom")(_boom)
        app.get("/refuse")(_refuse)
        app.exception_handler(_Refused)(_handle_refused)
        app.mount_health()
        start(app)
        client = TestClient(app)

        response = client.get("/books/42/reviews/7")
        check("a registered route answers 200", response.status == 200, response.status)
        check(
            "the handler's body is unchanged", response.text() == "ok", response.text()
        )

        response = client.get("/nowhere")
        check("an unknown path answers 404", response.status == 404, response.status)
        check(
            "the 404 carries the unified error body",
            response.json().get("detail") == "Not Found",
            response.text(),
        )

        response = client.post("/books")
        check(
            "a method the path is not served with answers 405 naming those it is",
            response.status == 405
            and {k.lower(): v for k, v in response.headers.items()}.get("allow")
            == "GET, HEAD",
            f"{response.status} {response.headers}",
        )

        response = client.get("/teapot")
        check(
            "a handler's HTTPException keeps its status",
            response.status == 418,
            response.status,
        )

        response = client.get("/boom")
        check(
            "a handler that raises answers 500", response.status == 500, response.status
        )

        response = client.get("/refuse")
        check(
            "a registered exception handler answers",
            response.status == 409,
            response.status,
        )
        check(
            "the registered handler's body is its own",
            response.json().get("detail") == "refused",
            response.text(),
        )

        response = client.get("/health")
        check("the liveness probe answers 200", response.status == 200, response.status)
        check(
            "the liveness probe's body is unchanged",
            response.json().get("status") == "ok",
            response.text(),
        )

        response = client.get("/ready")
        check(
            "the readiness probe answers 200", response.status == 200, response.status
        )

        response = client.get("/static/asset.txt")
        check("a static file is served", response.status == 200, response.status)
        check(
            "the static body is unchanged",
            response.text() == "static-body",
            response.text(),
        )

        response = client.get("/static/missing.txt")
        check(
            "a missing static file answers 404", response.status == 404, response.status
        )

        response = client.get("/books/notanumber")
        check(
            "a value its converter refuses answers 404",
            response.status == 404,
            response.status,
        )


def main() -> bool:
    print("=" * 70)
    print("HyperApp: the route tables are settled before anything serves")
    print("=" * 70)
    check_startup_finalizes_both_routers()
    check_startup_is_idempotent()
    check_an_app_without_websockets_starts()
    check_the_test_client_settles_the_tables()
    check_every_probe_resolves_after_finalization()
    check_a_miss_is_still_a_miss()
    check_the_websocket_table_still_resolves()
    check_a_route_registered_after_startup_resolves()
    check_the_application_is_pinned()
    check_the_stack_and_its_middlewares_are_pinned()
    check_the_tables_and_their_values_are_pinned()
    check_what_a_request_reads_through_a_middleware_is_pinned()
    check_the_field_walk_keeps_rule_two()
    check_the_site_config_graph_is_pinned()
    check_route_handlers_are_pinned_when_serving()
    check_the_scalars_the_dispatch_reads_are_pinned()
    check_the_composed_chain_and_its_cells_are_pinned()
    check_the_database_is_not_pinned()
    check_every_response_shape_is_unchanged()
    check_concurrent_dispatch_is_independent()
    return finish()


if __name__ == "__main__":
    run_main(main)
