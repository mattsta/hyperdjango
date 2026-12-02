"""
Standalone router — maps URL patterns to handlers.

Supports:
- Decorator-based registration (@app.get("/path"))
- File-based discovery (views/ directory)
- Path parameters: /users/{id} with type conversion
- Method-specific handlers (GET, POST, PUT, PATCH, DELETE)
- URL namespaces and includes for modular route organization
- Namespaced reverse() resolution (e.g., reverse("blog:post-detail", id=1))

No Django dependency.
"""

import contextlib
import inspect
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from hyperdjango._hyperdjango_native import (
    _path_param_convert,
    _router_add,
    _router_finalize,
    _router_free,
    _router_new,
    _router_resolve,
)
from hyperdjango.conf import get_setting
from hyperdjango.immortal import (
    immortal,
    immortalize_values,
    pin_class,
    pin_constants,
)
from hyperdjango.pathprefix import NO_PREFIXES, PathPrefixes

if TYPE_CHECKING:
    from hyperdjango.body import BodyParameter, QueryParameter

type PathValue = int | float | bool | str


@dataclass(frozen=True, slots=True)
class AppPathConverter:
    """A converter an application added to ``Route.CONVERTERS``, as one call.

    The entry is ``(callable, pattern)``: the pattern is the match test and the
    callable makes the value. Built-in converters are read natively by one
    grammar (``zig/src/path_param.zig``); an application's converter can only
    be run by Python, so this object is what every dispatch path runs for it —
    the trie's resolve (ASGI dispatch and the TestClient), ``Route.match``, the
    native HTTP server's handler wrapper and the native WebSocket upgrade gate.
    A segment the pattern does not fully match is refused exactly as a
    callable that raises ValueError or TypeError is: the route does not match.
    """

    name: str
    regex: re.Pattern[str]
    convert: Callable[[str], PathValue]

    def __call__(self, text: str) -> PathValue:
        if self.regex.fullmatch(text) is None:
            raise ValueError(f"path segment does not read as {self.name}")
        return self.convert(text)


@dataclass(slots=True, init=False)
class Route:
    """A single route mapping pattern → handler.

    The constructor is written out rather than generated because a slotted
    dataclass applies every ``init=False`` default through a CLOSURE CELL —
    this class had four — and a cell is one object every thread that builds a
    route shares. Routes are built at registration rather than per request, so
    what it buys is one shape for the platform rather than a per-request win:
    a dataclass on a hot path, or next to one, writes its constructor.
    """

    PARAM_PATTERN = re.compile(r"\{(\w+)(?::(\w+))?\}")

    #: Converter name → (the Python type of the value, the segment grammar).
    #: A segment that does not read as its converter does not match the route:
    #: the request is answered as an unmatched path (404), never handed to the
    #: handler as a substitute value. The grammar is enforced natively — by
    #: ``_router_resolve`` for this router (ASGI dispatch, TestClient), by the
    #: native HTTP server and by the native WebSocket gate — from one
    #: definition in ``zig/src/path_param.zig``; the regexes here state the same
    #: grammar for ``Route.match``. int: ``[+-]?[0-9]+`` within the signed
    #: 64-bit range. float: a finite decimal or exponent literal, no nan/inf.
    #: bool: exactly ``true``/``false``/``1``/``0``. uuid: 8-4-4-4-12 hex in
    #: either case (RFC 4122 §3: UUID text input is case-insensitive), handed
    #: to the handler as the text sent. slug: ASCII letters, digits, ``-`` and
    #: ``_``.
    #:
    #: An application adds a converter by adding an entry: its callable makes
    #: the value and its pattern is the match test (a segment the pattern does
    #: not fully match, or the callable refuses with ValueError/TypeError, does
    #: not match the route). Every dispatch path applies it the same way — see
    #: ``AppPathConverter``.
    CONVERTERS = {
        "int": (int, r"([+-]?[0-9]+)"),
        "float": (
            float,
            r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)",
        ),
        "bool": (bool, r"(true|false|1|0)"),
        "str": (str, r"([^/]+)"),
        "slug": (str, r"([-A-Za-z0-9_]+)"),
        "uuid": (
            str,
            r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
        ),
        "path": (str, r"(.+)"),
    }

    #: The converters whose grammar the native layer reads (every other name
    #: in CONVERTERS hands the text through).
    NATIVE_KINDS = frozenset({"int", "float", "bool", "uuid", "slug"})
    #: The converters whose value is the captured text itself.
    TEXT_KINDS = frozenset({"str", "path"})

    method: str
    pattern: str
    handler: Any
    name: str | None = None
    param_names: list[str] = field(default_factory=list, init=False, repr=False)
    param_converters: list[type] = field(default_factory=list, init=False, repr=False)
    #: Positional with ``param_names``: the converter NAME the pattern declared
    #: (``"str"`` when it declared none).
    param_kinds: list[str] = field(default_factory=list, init=False, repr=False)
    _regex: Any = field(default=None, init=False, repr=False)
    is_async: bool = field(default=False, init=False)
    #: Does this route's pattern end in a slash? Answered here, once, because
    #: ``resolve`` asks it of every match it makes: a path without a trailing
    #: slash matched by a pattern with one is the APPEND_SLASH redirect. It is
    #: also what puts the SETTING read behind a test of the route's own text —
    #: the setting only matters for a pattern shaped like this, and a lookup
    #: through the settings tiers on every resolve was the larger cost.
    ends_with_slash: bool = field(default=False, init=False, repr=False)
    #: What the native trie is handed at registration so that a match can be
    #: answered without asking anything again: the parameter names in the order
    #: the pattern declares them (which is the order captures arrive in), and
    #: positionally beside them what to make of each captured value — ``None``
    #: to keep the text, a built-in converter's NAME for the trie to read with
    #: its native grammar, otherwise a callable to run over it.
    native_param_names: tuple[str, ...] = field(default=(), init=False, repr=False)
    native_converters: tuple[object | None, ...] = field(
        default=(), init=False, repr=False
    )
    #: The positions an APPLICATION converter reads, as (parameter name,
    #: converter). Empty for a route that declares only built-in converters,
    #: which is what lets the native server skip Python conversion for it.
    app_converters: tuple[tuple[str, AppPathConverter], ...] = field(
        default=(), init=False, repr=False
    )
    #: The request body the handler declares by a typed parameter, resolved on
    #: first use by ``hyperdjango.body.body_parameter`` (a handler's
    #: annotations are evaluated lazily, so it cannot be read here).
    body: BodyParameter | None = field(default=None, init=False, repr=False)
    body_resolved: bool = field(default=False, init=False, repr=False)
    #: The query model the handler declares by a typed parameter, resolved on
    #: first use by ``hyperdjango.body.query_parameter`` for the same reason.
    query: QueryParameter | None = field(default=None, init=False, repr=False)
    query_resolved: bool = field(default=False, init=False, repr=False)

    def __init__(
        self,
        method: str,
        pattern: str,
        handler: Any,
        name: str | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults, same ``__post_init__`` at
        the end; the four private fields are stored with the values the
        generated constructor read out of its cells.
        """
        self.method = method
        self.pattern = pattern
        self.handler = handler
        self.name = name
        self.param_names = []
        self.param_converters = []
        self.param_kinds = []
        self._regex = None
        self.is_async = False
        self.ends_with_slash = False
        self.native_param_names = ()
        self.native_converters = ()
        self.app_converters = ()
        self.body = None
        self.body_resolved = False
        self.query = None
        self.query_resolved = False
        self.__post_init__()

    def __post_init__(self):
        self.method = self.method.upper()
        if self.name is None:
            self.name = self._identity_name()
        self.is_async = inspect.iscoroutinefunction(self.handler)

        # Parse path parameters
        regex_pattern = "^"
        last_end = 0
        for match in self.PARAM_PATTERN.finditer(self.pattern):
            regex_pattern += re.escape(self.pattern[last_end : match.start()])

            param_name = match.group(1)
            param_type = match.group(2) or "str"
            converter, regex_part = self.CONVERTERS.get(param_type, (str, r"([^/]+)"))

            self.param_names.append(param_name)
            self.param_converters.append(converter)
            self.param_kinds.append(param_type)
            regex_pattern += regex_part
            last_end = match.end()

        regex_pattern += re.escape(self.pattern[last_end:]) + "$"
        self._regex = re.compile(regex_pattern)

        self.ends_with_slash = self.pattern.endswith("/")
        self.native_param_names = tuple(self.param_names)
        # A built-in converter travels to the trie by NAME, and the trie reads
        # the captured bytes with that converter's native grammar — the same
        # one the native server and the WebSocket gate read — so every dispatch
        # path agrees on which text names this route. `str`/`path` are what the
        # trie already hands back, so they are "no converter". A converter an
        # application adds to CONVERTERS travels as the callable to apply.
        #
        # An APPLICATION converter — any other name CONVERTERS carries, bar the
        # text-only `str` and `path` — travels as an AppPathConverter, which
        # runs its pattern and then its callable, so the pattern is enforced
        # on every dispatch path rather than by `Route.match` alone.
        natives: list[object | None] = []
        apps: list[tuple[str, AppPathConverter]] = []
        for name, kind in zip(self.param_names, self.param_kinds):
            if kind in self.NATIVE_KINDS:
                natives.append(kind)
            elif kind in self.TEXT_KINDS or kind not in self.CONVERTERS:
                natives.append(None)
            else:
                converter, regex_part = self.CONVERTERS[kind]
                app_converter = AppPathConverter(
                    kind, re.compile(regex_part), converter
                )
                natives.append(app_converter)
                apps.append((name, app_converter))
        self.native_converters = tuple(natives)
        self.app_converters = tuple(apps)

    def apply_app_converters(
        self, params: dict[str, PathValue]
    ) -> dict[str, PathValue] | None:
        """Run this route's application converters over captured TEXT.

        What the native server's dispatch calls for a route that has any: the
        native layer judges and types the built-in converters itself and hands
        an application converter's segment through as its decoded text, so this
        is the step that gives the handler the value the Python router gives
        it. Returns the parameters with those positions converted, or None when
        one refuses (the route does not match: a 404). A converter that raises
        anything else raises here, as it does in the trie's resolve.
        """
        converted = dict(params)
        for name, converter in self.app_converters:
            try:
                converted[name] = converter(params[name])
            except ValueError, TypeError:
                return None
        return converted

    def match(self, path):
        """Try to match a path. Returns dict of params or None."""
        m = self._regex.match(path)
        if m is None:
            return None

        params = {}
        for i, name in enumerate(self.param_names):
            raw = m.group(i + 1)
            converter = self.native_converters[i]
            try:
                if converter is None:
                    params[name] = raw
                elif type(converter) is str:
                    params[name] = _path_param_convert(converter, raw)
                else:
                    params[name] = converter(raw)
            except ValueError, TypeError:
                return None
        return params

    @property
    def is_static(self):
        """True if this route has no path parameters."""
        return len(self.param_names) == 0

    def _identity_callable(self) -> tuple[object, object]:
        """Resolve the handler to the object that carries its identity.

        A handler is any callable the user registered: a plain function, an
        async function, a lambda, a decorated function, a bound method, or an
        INSTANCE of a class with __call__. Names and module paths should come
        from the user's own function rather than from whatever wrapper it
        arrived in, so decorator wrappers and methods are unwrapped here. A callable instance has none of
        those attributes — it is its class that is named — so both the unwrapped
        callable and the original target are returned and the caller picks.
        """
        target = self.handler
        func = inspect.unwrap(target)
        # dynamic-attr: handler is an arbitrary user callable (function, method, lambda, callable instance); only methods carry __func__
        wrapped = getattr(func, "__func__", None)
        if wrapped is not None:
            func = wrapped
        return func, target

    def _identity_name(self) -> str:
        """The route's default name: the handler's own name.

        Used when a route is registered without an explicit ``name=``. Reading
        ``handler.__name__`` directly was wrong for a callable INSTANCE, which
        has no ``__name__`` — registering one raised AttributeError at import
        time, even though ``view_path`` already knew how to name that shape.
        """
        func, target = self._identity_callable()
        # dynamic-attr: callable instances and some builtins lack __name__; not statically guaranteed on an arbitrary handler
        name = getattr(func, "__name__", None)
        if name is not None:
            return name
        # Callable instance — it is the class that carries the name.
        return type(target).__name__

    @property
    def view_path(self) -> str:
        """Dotted path to the view callable: module + qualified name.

        Resolves the underlying callable for decorator wrappers and bound
        methods, then returns ``handler.__module__ + "." + handler.__qualname__``.
        Falls back gracefully (e.g. ``"<lambda>"``, ``repr``) when the handler
        exposes neither attribute (callable instances, builtins).
        """
        func, target = self._identity_callable()

        # dynamic-attr: callable instances and some builtins lack __module__/__qualname__; not statically guaranteed on an arbitrary handler
        module = getattr(func, "__module__", None)
        # dynamic-attr: callable instances lack __qualname__; not statically guaranteed on an arbitrary handler
        qualname = getattr(func, "__qualname__", None)
        if qualname is None:
            # Callable instance (no __qualname__) — use its class.
            cls = type(target)
            module = cls.__module__
            qualname = cls.__qualname__

        if module:
            return f"{module}.{qualname}"
        return qualname


def _pin_route(route: Route) -> Route:
    """Pin a registered route, and everything ``resolve`` reads off it.

    A ``Route`` is a record of the application's own text: built while the
    application is assembled, then read unchanged until the process exits. On
    the free-threaded interpreter each of those reads is a reference count that
    every request thread writes to the same cache line, which is why a resolve
    that does no I/O and takes no lock still lost throughput as threads were
    added. Pinning the record and the objects ``resolve`` loads off it removes
    those counts from the request path permanently, for one call per route at
    registration time.

    The handler is not pinned HERE: ``resolve`` never loads it, and a route
    registered by a test that never serves should not pin a user callable. The
    pinned record does HOLD its handler, so a handler and whatever it is bound
    to live as long as the process — the lifetime a served application gives
    them anyway. Dispatch is what calls the handler, and the application pins
    it when it starts serving (``HyperApp._pin_process_lifetime``, the native
    route wrappers in ``_run_native``): a function object is deferred-
    refcounted by the interpreter, but a BOUND METHOD is not — an admin view's
    method stored in a route and called from every thread read at 6 % of the
    machine's control, pinned with its object 112 %.

    What becomes permanent is bounded by program text: one record, and the
    handful of strings and lists it holds, per route the application
    registers. Re-registering a pattern — a development hot reload re-running
    the decorators over a reloaded module — replaces the map entry and leaves
    the previous record pinned, so the set grows by the route count once per
    reload. That is a development-only path, and the bound is worth stating
    because there is no un-pin.
    """
    immortal(route)
    immortal(route.method)
    immortal(route.pattern)
    immortal(route.name)
    immortal(route._regex)
    immortal(route.param_names)
    immortal(route.param_converters)
    immortal(route.param_kinds)
    # The two tables the trie is handed at registration. Their CONTENTS are
    # pinned by the registration itself — the trie keeps bare pointers to the
    # names and converters and must outlive nothing — so what is pinned here is
    # the tuples, which hold them until then.
    immortal(route.native_param_names)
    immortal(route.native_converters)
    immortal(route.app_converters)
    for param_name in route.param_names:
        # Parsed out of the pattern by a regex, so these are fresh strings
        # rather than the interned constants the pattern itself is made of —
        # and resolve loads every one of them on a parameterised path.
        immortal(param_name)
    for converter in route.param_converters:
        immortal(converter)
    return route


# Sentinel route returned when APPEND_SLASH triggers a redirect. Pinned like
# any registered route: every APPEND_SLASH redirect returns this one object.
_APPEND_SLASH_REDIRECT = _pin_route(
    Route(
        method="GET",
        pattern="/",
        handler=lambda request: None,
        name="_append_slash_redirect",
    )
)


#: The standard methods, in the order the native router lists them in a 405's
#: ``Allow`` (``zig/src/router.zig`` ``Method``).
_ALLOW_METHODS: tuple[str, ...] = immortal(
    ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "CONNECT", "TRACE")
)


class Router:
    """URL router with native Zig radix trie.

    Uses a compiled radix trie for O(log n) parameterized routing.
    Native Zig extension is required — no fallback.
    """

    def __init__(self):
        # The router's four tables are pinned the moment they are created, and
        # the native handle with them. Every one of them is loaded off `self`
        # on a request path — `_native_handle` on every single resolve — and an
        # ordinary container costs a contended reference count
        # on each such load. Pinning a container leaves it fully mutable, which
        # is what registration needs; what it fixes is only the cost of reading
        # the name. The router OBJECT is not pinned HERE: it owns the native
        # trie and frees it in __del__, and a router that is still being
        # assembled — or built by a test and dropped — must stay collectable.
        # `finalize()` is where it stops being provisional and is pinned; see
        # there for what that costs and why a resolve needs it. A discarded
        # router leaves these five objects behind, which is bounded by the
        # number of routers a process builds — one per application plus one per
        # sub-router mounted with include(), all at import.
        #
        # All routes for listing and handler lookup
        self._all_routes: list[Route] = immortal([])
        # handler_key → Route: the registration record, "what is registered for
        # this method and pattern". A resolve no longer reads it — the trie
        # returns the record itself — so this is now consulted only when
        # something asks ABOUT the route table rather than routing a request.
        self._route_map: dict[str, Route] = immortal({})
        # Every method something is registered under, so a method-agnostic
        # question ("does ANY method serve this path") asks the trie once per
        # method in use rather than once per method that exists.
        self._methods: set[str] = immortal(set())
        # Prefixes mounted with a HUMAN surface — pages, forms, an admin panel
        # — rather than an API. Read only by the OpenAPI generator, which walks
        # this same route table: a document that describes a browser panel's
        # HTML pages as JSON operations, with the shared JSON Error component
        # on their 4xx, tells a client the opposite of what those routes answer.
        self._html_surface_prefixes: list[str] = immortal([])
        # Prefixes whose routes check a CSRF token of their own — HyperAdmin
        # binds its token to its own session cookie. The stack's CSRF layer
        # stands aside there: judging the same form field by its own cookie,
        # it refused every admin form whenever an application's exemptions
        # did not happen to name the admin's prefix.
        self._csrf_owned: PathPrefixes = NO_PREFIXES

        self._native_handle = immortal(_router_new())

    def __del__(self):
        with contextlib.suppress(Exception):
            _router_free(self._native_handle)

    def mark_html_surface(self, prefix: str) -> None:
        """Declare every route at or below ``prefix`` a human HTML surface."""
        trimmed = prefix.strip("/")
        normalized = f"/{trimmed}" if trimmed else "/"
        if normalized not in self._html_surface_prefixes:
            self._html_surface_prefixes.append(normalized)

    def mark_csrf_owned(self, prefix: str) -> None:
        """Declare that the routes at or below ``prefix`` check their own CSRF
        token, so the stack's CSRFMiddleware does not check them again."""
        trimmed = prefix.strip("/")
        normalized = f"/{trimmed}" if trimmed else "/"
        self._csrf_owned = immortal(
            PathPrefixes.of(
                {*self._csrf_owned.exact, normalized}, what="Router.mark_csrf_owned"
            )
        )

    def owns_csrf(self, path: str) -> bool:
        """True when ``path`` lies at or below a prefix whose routes check their
        own CSRF token (segment boundary: ``/admin`` owns ``/admin/x``, not
        ``/administer``)."""
        return self._csrf_owned.matches(path)

    def is_html_surface(self, pattern: str) -> bool:
        """True when ``pattern`` lies at or below a declared HTML surface."""
        for prefix in self._html_surface_prefixes:
            if prefix == "/":
                return True
            if pattern == prefix or pattern.startswith(f"{prefix}/"):
                return True
        return False

    def add(self, method, pattern, handler, name=None):
        """Register a route.

        Raises:
            TypeError: if ``handler`` is not callable. Checked here, the one
                choke point every route registration funnels through, because a
                non-callable stored now fails at DISPATCH instead — a bare
                ``TypeError: 'str' object is not callable`` raised deep inside
                the request path, with nothing to say which route is at fault.
        """
        if not callable(handler):
            raise TypeError(
                f"handler for route {method} {pattern!r} must be callable, "
                f"got {type(handler).__name__}"
            )
        route = _pin_route(Route(method, pattern, handler, name))
        self._all_routes.append(route)
        self._methods.add(route.method)

        # Unique key for this route (used by native router)
        key = f"{route.method} {pattern}"
        self._route_map[key] = route

        # Register in the native radix trie, which is handed the pattern as
        # WRITTEN. The trie parses converter annotations itself: it strips
        # `{id:int}` to the parameter `id`, and it reads `{name:path}` as the
        # wildcard that spans segments, which is what makes a nested path
        # resolve. Rewriting the pattern here first would put a second opinion
        # about what a pattern means in front of the one that decides — and the
        # native server registers the same pattern with the same trie through a
        # route this method never sees, so the second opinion would only ever
        # cover half the registrations.
        #
        # The record itself goes with it, along with the two tables a match
        # needs to be answered — the parameter names and what to make of each
        # captured value. A resolve then returns this record directly instead of
        # rebuilding the key as a string and looking it up in `_route_map`, and
        # builds the parameter dict once, with these names, instead of twice.
        # Everything handed over here is pinned by the registration, which is
        # what makes the trie's pointer to it safe for the life of the process.
        _router_add(
            self._native_handle,
            route.method,
            pattern,
            key,
            route,
            route.native_param_names,
            route.native_converters,
        )
        if route.method == "GET":
            head_key = f"HEAD {pattern}"
            self._route_map[head_key] = route
            _router_add(
                self._native_handle,
                "HEAD",
                pattern,
                head_key,
                route,
                route.native_param_names,
                route.native_converters,
            )

    def finalize(self):
        """Optimize the native router: compress paths, sort children.

        Call after all routes are registered, before serving requests.
        Called automatically by HyperApp.listen().

        It is also where the router itself becomes a process-lifetime object
        and is pinned, because this call is the application saying that this is
        the table it serves. Until then a router is provisional — something
        being assembled, or built by a test — and pinning one would pin a set
        with no bound.

        The pin is not a refinement. A resolve is a METHOD CALL on this object
        that reads the native handle off it, and neither of those reads
        parallelises while the object is an ordinary one: measured against this
        machine's own control, a static resolve through an unpinned router
        reached 19 % of it across twenty-four threads and 95 % through a pinned
        one, with the identical code — 3.6 M resolves/s against 26.5 M/s. The
        mechanism is the platform's central finding, applied to the object
        rather than to its tables: reaching a shared object costs a reference
        count every thread writes to the same cache line, and the tables being
        pinned does nothing for the object that holds them.
        ``scripts/bench_router_resolve_bisect.py`` carries the pair as
        ``static`` / ``static_pinned_router``.

        What becomes permanent is this record, and with it the native trie it
        owns — ``__del__`` can no longer run — so the set is bounded by the
        number of route tables a process puts into service. An application has
        one, plus one per sub-router mounted with ``include()``; a development
        hot reload that builds a whole new application adds one per reload.
        A router that is never finalised is still collected exactly as before,
        which is what keeps a test that builds a router per case from
        accumulating them.
        """
        _router_finalize(self._native_handle)
        immortal(self)

    def serves_path(self, path: str) -> bool:
        """Does SOME registered method serve ``path``?

        The method-agnostic question, asked when a request has to be judged by
        its path alone: a CORS preflight names a path and a method it INTENDS to
        use, and neither the intended method nor ``OPTIONS`` is necessarily
        registered. Answered through the same trie ``resolve`` uses, once per
        method actually in use, so it can never disagree with what dispatch
        would do — a path this returns False for is a path every method 404s.
        """
        return any(
            self.resolve(method, path)[0] is not None for method in self._methods
        )

    def registered(self, method: str, pattern: str) -> Route | None:
        """The record registered for ``method`` and ``pattern``, if any."""
        return self._route_map.get(f"{method.upper()} {pattern}")

    def patterns_without_method(self, method: str) -> list[str]:
        """Every registered pattern that has no route for ``method``.

        Registration-time question: the native server's radix trie is keyed by
        method and answers 404 for a method a pattern does not carry, before any
        Python runs. A path-level entry point installed for these patterns is
        what lets a request judged by path — a CORS preflight — reach the
        middleware chain there.
        """
        covered = {
            route.pattern for route in self._all_routes if route.method == method
        }
        seen: set[str] = set()
        out: list[str] = []
        for route in self._all_routes:
            if route.pattern in covered or route.pattern in seen:
                continue
            seen.add(route.pattern)
            out.append(route.pattern)
        return out

    def resolve(self, method, path):
        """Find a matching route for a method and path.

        Uses native Zig radix trie for O(log n) resolution.
        If APPEND_SLASH is True and path lacks a trailing slash, tries
        path + "/" and returns a redirect sentinel if that matches.

        Returns:
            (route, path_params) tuple, or (None, {}) if no match.

        What this does NOT do any more is the reason it is worth reading. The
        trie used to answer with the KEY a route was registered under, and this
        method turned that key back into a record through a shared dict, then
        compared the trie's parameter names against the record's own, then built
        a second dict by running each captured value through the record's
        converter. Every one of those steps re-derived, per request, something
        the process settled once at registration, and each of them allocated:
        the key string, the trie's dict, the names inside it, the tuple holding
        them. The trie is handed all of it at registration now and hands the
        record straight back, so a match with no parameters allocates nothing
        below this line and a match with parameters allocates one dict.

        The trie's names are no longer consulted at ALL, which also removes the
        case they used to make trouble in: a parameter node shared between
        ``/posts/{id}`` and ``/posts/{post_id}/comments`` carries whichever name
        registered first, so the names the trie returned for the second route
        were not that route's names, and this method fell back to re-matching
        the path with the route's own regex to recover them. Captures arrive in
        the order the pattern declares them either way, so the record's own
        names are simply used in that order and the two can never disagree.
        """
        if not method.isupper():
            method = method.upper()

        result = _router_resolve(self._native_handle, method, path)
        if result is None:
            return None, {}

        if type(result) is not tuple:
            # A match that captured nothing: the record itself, no allocation.
            if (
                result.ends_with_slash
                and not path.endswith("/")
                and get_setting("APPEND_SLASH")
            ):
                return _APPEND_SLASH_REDIRECT, {"redirect_to": path + "/"}
            return result, {}

        route, params = result
        # APPEND_SLASH: if the path lacks a trailing slash but the matched
        # route's pattern has one, signal a redirect instead of serving the
        # content directly. Asked in this order deliberately: the two questions
        # about this request's own text are free, and the SETTING — four tiers
        # and a dict read — is only reached for a pattern that could redirect.
        if (
            route.ends_with_slash
            and not path.endswith("/")
            and get_setting("APPEND_SLASH")
        ):
            return _APPEND_SLASH_REDIRECT, {"redirect_to": path + "/"}
        if params is None:
            # A converter refused a captured value — `{id:int}` matched by text
            # that is not a number. The route matched the SHAPE of the path and
            # nothing serves it, which is what this has always answered.
            return None, {}
        return route, params

    def allowed_methods(self, path: str) -> tuple[str, ...]:
        """The standard methods some route serves ``path`` with — what a 405's
        ``Allow`` names when the request's own method is not one of them.

        Each is this router's own :meth:`resolve`, so a converter that refuses
        the path's text (``/items/abc`` on ``{id:int}``) serves it under no
        method and the request stays a 404, exactly as the native server
        judges it. HEAD is listed where GET is: the GET route answers it.
        Asked on the miss path only.
        """
        allowed: list[str] = []
        for method in _ALLOW_METHODS:
            route, _params = self.resolve(method, path)
            if route is not None and method not in allowed:
                allowed.append(method)
                if method == "GET" and "HEAD" not in allowed:
                    allowed.append("HEAD")
        return tuple(allowed)

    def include(self, prefix: str, routes, namespace: str | None = None):
        """Mount a sub-router or route list at a prefix.

        Args:
            prefix: URL prefix (e.g., "/api/v1" or "/blog")
            routes: A Router instance, or a list of (method, pattern, handler, name) tuples
            namespace: Optional namespace for reverse() resolution

        Usage:
            # Mount a sub-router
            blog_router = Router()
            blog_router.get("/", list_posts, name="list")
            blog_router.get("/{id:int}", post_detail, name="detail")

            app.router.include("/blog", blog_router, namespace="blog")
            # Creates: /blog/ and /blog/{id:int}
            # Reverse: app.router.reverse("blog:detail", id=42) → "/blog/42"

            # Mount a list of route tuples
            app.router.include("/api", [
                ("GET", "/users", list_users, "users"),
                ("GET", "/users/{id}", get_user, "user-detail"),
            ], namespace="api")
        """
        # Normalize prefix: ensure starts with /, no trailing /
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        prefix = prefix.rstrip("/")

        if isinstance(routes, Router):
            for route in routes._all_routes:
                full_pattern = prefix + route.pattern
                full_name = f"{namespace}:{route.name}" if namespace else route.name
                self.add(route.method, full_pattern, route.handler, name=full_name)
        else:
            # List of (method, pattern, handler, name) tuples
            for entry in routes:
                if len(entry) == 4:
                    method, pattern, handler, name = entry
                elif len(entry) == 3:
                    method, pattern, handler = entry
                    name = handler.__name__
                else:
                    raise ValueError(
                        f"Route entry must be (method, pattern, handler[, name]), got {len(entry)} items"
                    )
                full_pattern = prefix + pattern
                full_name = f"{namespace}:{name}" if namespace else name
                self.add(method, full_pattern, handler, name=full_name)

    def routes(self):
        """List all registered routes."""
        return list(self._all_routes)

    def reverse(self, name: str, **kwargs) -> str:
        """Resolve a route name to a URL path.

        Supports namespaced names: "namespace:name" resolves within the namespace.

        Usage:
            url = router.reverse("product_detail", id=42)
            # Returns "/products/42"

            url = router.reverse("blog:detail", id=7)
            # Returns "/blog/7"

        Raises ValueError if the route name is not found.
        """
        for route in self._all_routes:
            if route.name == name:
                path = route.pattern
                for param_name, value in kwargs.items():
                    path = path.replace(f"{{{param_name}}}", str(value))
                    path = re.sub(rf"\{{{param_name}:\w+\}}", str(value), path)
                return path
        raise ValueError(f"No route named '{name}'")

    # --- Decorator shortcuts ---

    def get(self, pattern, name=None):
        def decorator(func):
            self.add("GET", pattern, func, name)
            return func

        return decorator

    def post(self, pattern, name=None):
        def decorator(func):
            self.add("POST", pattern, func, name)
            return func

        return decorator

    def put(self, pattern, name=None):
        def decorator(func):
            self.add("PUT", pattern, func, name)
            return func

        return decorator

    def patch(self, pattern, name=None):
        def decorator(func):
            self.add("PATCH", pattern, func, name)
            return func

        return decorator

    def delete(self, pattern, name=None):
        def decorator(func):
            self.add("DELETE", pattern, func, name)
            return func

        return decorator

    def route(self, pattern, methods=None, name=None):
        """Register a handler for multiple methods."""
        methods = methods or ["GET"]

        def decorator(func):
            for method in methods:
                self.add(method, pattern, func, name)
            return func

        return decorator


# The names `resolve` loads per call, and the two tables that turn a pattern
# into a route record. The five native bindings are extension function objects
# bound once at import — unlike a Python function they are not deferred-
# refcounted, so loading one by name costs a contended reference count, and
# `_router_resolve` is loaded on every resolve. `_APPEND_SLASH_REDIRECT` is the
# one object every APPEND_SLASH redirect returns; `Route.CONVERTERS` and
# `Route.PARAM_PATTERN` are read once per registration rather than per resolve,
# and are pinned here because they are the same kind of thing and the cost of
# pinning them is one call at import.
pin_constants(
    globals(),
    (
        "_APPEND_SLASH_REDIRECT",
        "_router_add",
        "_router_finalize",
        "_router_free",
        "_router_new",
        "_router_resolve",
    ),
)
immortal(Route.PARAM_PATTERN)
immortal(Route.CONVERTERS)
immortalize_values(Route.CONVERTERS)
# A Route is built per registration and read on every resolve — the record the
# trie hands back, whose `handler` and `is_async` a dispatch reads off the
# instance and whose converter tables live on the class.
pin_class(Route)
# An application converter is called on every request its route serves.
pin_class(AppPathConverter)
