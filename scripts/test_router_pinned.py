"""Every object a route resolve touches is pinned, and resolve still answers the same.

# hyper-test: unit

Run: uv run hyper-test router_pinned

What was wrong
--------------
``Router.resolve`` runs at least once per request and does nothing that should
cap a machine: it calls a native radix trie, reads a dict, and reads five
fields off the record it found. Measured against this machine's own
no-shared-state control it reached 15 % of it for a static path and 14 % for a
parameterised one — adding threads barely moved it — while the trie underneath
scaled at better than 100 %.

The mechanism is the platform's central scaling finding. On the free-threaded
interpreter a read of an ordinary shared object writes a reference count that
every thread contends for, and resolve is made of exactly such reads: the
native binding it calls, the router's handle, the route table it consulted,
the ``Route`` that comes back, and that route's pattern, parameter names and
converters. Every one of those objects is created while the application is
being assembled and never changes afterwards, so every one of those reference
counts was paid for nothing.

The ROUTER ITSELF was the last one, and the largest: a resolve is a method call
on that object and reads the native handle off it, so reaching it costs the
same count even once its tables are pinned — 19 % of this machine's control
against 95 % with the object pinned, for the identical code. ``finalize()`` —
the application saying that this is the table it serves — is where it is pinned
now, and this file holds both halves of that: a finalised router answers
``is_immortal``, and one that was never finalised does not, which is what
bounds the set the pin creates.

What this proves
----------------
Both halves, because either alone is a trap:

* the OBJECTS — the router's four tables and its native handle, the five
  native bindings, the APPEND_SLASH sentinel and its fields, and for every
  registered route the record itself with its method, pattern, name, compiled
  regex, parameter-name list and converter list (and each parameter name
  inside that list) — answer ``is_immortal``, including for a route registered
  AFTER ``finalize()``, which is the shape a development hot reload produces;
* the ANSWERS are untouched: a fixed table of probes over a thirty-two-route
  router resolves to exactly the patterns and parameter values written down
  here, covering the static path, the integer and slug converters, the `:path`
  converter that spans segments and the traversal segments it refuses, a
  single-segment parameter that happens to be NAMED path and does not span,
  the HEAD alias of a GET route, an unregistered method, an unregistered path,
  a converter that refuses its input, the APPEND_SLASH redirect sentinel, and
  the parameter node the trie shares between two routes that name it
  differently — where the answer is each route's OWN name, whatever the trie
  calls that position.

The parameter names this checks for immortality are produced by a regex over
the pattern, not spelled as literals, so they are ordinary strings until
something pins them — a literal in module text is already immortal as a code
constant and asserting on one would pass with every pin removed.

Reverting the fix fails this: replace ``hyperdjango/router.py``'s import of
``immortal`` / ``immortalize_values`` / ``pin_constants`` with identity and
no-op stubs — which reverts every pin the MODULE makes and nothing else — and
twenty-nine of these ninety-two checks fail, each naming the object that is
no longer pinned, while every answer check stays green. That the answers do not
move is the other half of the proof: pinning is not allowed to change what
resolve returns.

The records and their parameter names survive that stub, and are meant to:
a registration hands them to the native trie, which keeps bare pointers to
them, so it is the REGISTRATION that pins them — at the boundary whose
correctness depends on it rather than in a caller that could forget.

Measured peak RSS: 47 MB. One interpreter, no threads, two small routers — the
file runs in under half a second, which is why the runner's sampler records no
RSS sample for it and this number is the process's own maximum resident set
size.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import router as router_mod  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.router import Route, Router  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.settings import override_setting  # noqa: E402

#: The route shapes a real application registers, each under GET and POST, so
#: the table the probes run against is thirty routes wide. The last two exist
#: to make the trie share a parameter node between two routes that name it
#: differently, which is the case a resolve has to answer with the route's own
#: names rather than the trie's.
PATTERNS: tuple[str, ...] = (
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
    "/static/{path}",
    "/assets/{filepath:path}",
    "/posts/{id:int}",
    "/posts/{post_id:int}/comments",
)


def _handler(request):
    """A plain function, so nothing about the handler's own lifetime is at play."""
    return None


def build_router() -> Router:
    router = Router()
    for pattern in PATTERNS:
        router.add("GET", pattern, _handler)
        router.add("POST", pattern, _handler)
    router.finalize()
    return router


# ---------------------------------------------------------------------------
# The objects
# ---------------------------------------------------------------------------

WHY = (
    "resolve loads it on every request, so while it is an ordinary object "
    "every one of those loads is a reference count all twenty-four request "
    "threads write to the same cache line"
)


def check_router_tables_are_pinned(router: Router) -> None:
    """The router, the four tables it keeps, and the handle it calls with."""
    named: tuple[tuple[str, object], ...] = (
        ("itself, once finalised (a resolve is a method call on it)", router),
        ("_route_map", router._route_map),
        ("_native_handle (read on every resolve)", router._native_handle),
        ("_all_routes", router._all_routes),
        ("_methods (read by serves_path)", router._methods),
        ("_html_surface_prefixes", router._html_surface_prefixes),
    )
    for label, obj in named:
        check(f"pinned: Router.{label}", is_immortal(obj), WHY)
    provisional = Router()
    provisional.add("GET", "/provisional", _handler)
    check(
        "NOT pinned: a router that was never finalised",
        not is_immortal(provisional),
        "the pin lands at finalize(), so a router a test builds and drops is "
        "still collected — which is what bounds the set of routers that live "
        "for the process",
    )
    check(
        "and it still resolves",
        provisional.resolve("GET", "/provisional")[0] is not None,
    )


def check_native_bindings_are_pinned() -> None:
    """The extension functions the module binds once at import.

    An extension function object is not deferred-refcounted the way a Python
    function is, so loading ``_router_resolve`` by name costs a reference
    count — once per resolve.
    """
    named: tuple[tuple[str, object], ...] = (
        ("_router_resolve", router_mod._router_resolve),
        ("_router_add", router_mod._router_add),
        ("_router_new", router_mod._router_new),
        ("_router_finalize", router_mod._router_finalize),
        ("_router_free", router_mod._router_free),
    )
    for label, obj in named:
        check(f"pinned: router.{label}", is_immortal(obj), WHY)


def check_route_record_is_pinned(label: str, route: Route) -> None:
    """One route record and everything resolve reads off it."""
    check(f"pinned: {label} record", is_immortal(route), WHY)
    check(f"pinned: {label}.method", is_immortal(route.method), WHY)
    check(f"pinned: {label}.pattern", is_immortal(route.pattern), WHY)
    check(f"pinned: {label}.name", is_immortal(route.name), WHY)
    check(f"pinned: {label}._regex", is_immortal(route._regex), WHY)
    check(f"pinned: {label}.param_names", is_immortal(route.param_names), WHY)
    check(
        f"pinned: {label}.param_converters",
        is_immortal(route.param_converters),
        WHY,
    )
    for param_name in route.param_names:
        check(
            f"pinned: {label}.param_names[{param_name!r}]",
            is_immortal(param_name),
            "the regex produced this string at registration, so it is an "
            "ordinary object until something pins it, and resolve loads every "
            "one of them on a parameterised path",
        )


def check_every_registered_route_is_pinned(router: Router) -> None:
    """Every record in the map, not a sample of them."""
    unpinned: list[str] = []
    for key, route in router._route_map.items():
        if not is_immortal(route):
            unpinned.append(key)
    check(
        f"pinned: all {len(router._route_map)} records in _route_map",
        not unpinned,
        f"unpinned: {unpinned[:5]}",
    )
    # And in full for the two shapes resolve treats differently.
    check_route_record_is_pinned("GET /health", router._route_map["GET /health"])
    check_route_record_is_pinned(
        "GET /books/{id:int}/reviews/{review_id:int}",
        router._route_map["GET /books/{id:int}/reviews/{review_id:int}"],
    )


def check_the_redirect_sentinel_is_pinned() -> None:
    """Every APPEND_SLASH redirect in the process returns this one object."""
    check_route_record_is_pinned(
        "_APPEND_SLASH_REDIRECT", router_mod._APPEND_SLASH_REDIRECT
    )


def check_the_converter_tables_are_pinned() -> None:
    """The two class tables that turn a pattern into a record."""
    check("pinned: Route.PARAM_PATTERN", is_immortal(Route.PARAM_PATTERN), WHY)
    check("pinned: Route.CONVERTERS", is_immortal(Route.CONVERTERS), WHY)
    for type_name, entry in Route.CONVERTERS.items():
        check(
            f"pinned: Route.CONVERTERS[{type_name!r}]",
            is_immortal(entry),
            "a table named process-lifetime has its values pinned too",
        )


def check_a_route_registered_after_startup_is_pinned(router: Router) -> None:
    """The hot-reload shape: a route added after finalize().

    Development hot reload re-runs a module's decorators, so routes arrive
    after the trie has been finalised and after requests have been served. A
    pin that only happened during a startup phase would miss every one of them.
    """
    router.add("GET", "/late/{late_id:int}", _handler, name="late")
    route = router._route_map["GET /late/{late_id:int}"]
    check_route_record_is_pinned(
        "GET /late/{late_id:int} (added after finalize)", route
    )
    resolved, params = router.resolve("GET", "/late/9")
    check(
        "a route added after finalize still resolves",
        resolved is route and params == {"late_id": 9},
        f"got {resolved!r} {params!r}",
    )


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------

#: ``(method, path)`` → ``(pattern or None, params)``. Written down rather than
#: computed, so a change in what resolve answers is a change to this file.
PROBES: tuple[tuple[str, str, str | None, dict[str, object]], ...] = (
    ("GET", "/health", "/health", {}),
    ("POST", "/health", "/health", {}),
    ("GET", "/", "/", {}),
    ("GET", "/books", "/books", {}),
    ("GET", "/books/4271", "/books/{id:int}", {"id": 4271}),
    ("GET", "/books/4271/reviews", "/books/{id:int}/reviews", {"id": 4271}),
    (
        "GET",
        "/books/4271/reviews/91",
        "/books/{id:int}/reviews/{review_id:int}",
        {"id": 4271, "review_id": 91},
    ),
    ("GET", "/authors/ada-lovelace", "/authors/{slug}", {"slug": "ada-lovelace"}),
    # A single-segment parameter named "path": the trie's parameter nodes match
    # one segment, so a deeper path is a miss and not a greedy match.
    ("GET", "/static/site.css", "/static/{path}", {"path": "site.css"}),
    ("GET", "/static/css/site.css", None, {}),
    # A `:path` parameter is the one that spans segments. The trie registers it
    # as a wildcard, so it takes the rest of the path, joined, and refuses a
    # traversal segment in any spelling rather than handing one to a handler.
    ("GET", "/assets/site.css", "/assets/{filepath:path}", {"filepath": "site.css"}),
    (
        "GET",
        "/assets/css/vendor/site.css",
        "/assets/{filepath:path}",
        {"filepath": "css/vendor/site.css"},
    ),
    ("GET", "/assets/../secret", None, {}),
    ("GET", "/assets/css/%2e%2e/secret", None, {}),
    # HEAD is registered as an alias of every GET route.
    ("HEAD", "/health", "/health", {}),
    # The trie shares the parameter node between /posts/{id} and
    # /posts/{post_id}/comments — it is named once, by whichever registered
    # first — so the names it returns for the second route do not match the
    # route's own and resolve falls back to that route's regex.
    ("GET", "/posts/7", "/posts/{id:int}", {"id": 7}),
    ("GET", "/posts/7/comments", "/posts/{post_id:int}/comments", {"post_id": 7}),
    # An int converter that refuses its input is a miss, not an exception.
    ("GET", "/books/not-a-number", None, {}),
    # Nothing is registered for this path, or for this method on that path.
    ("GET", "/nothing/here", None, {}),
    ("DELETE", "/health", None, {}),
)


def check_resolve_answers_are_unchanged(router: Router) -> None:
    """The whole probe table, with APPEND_SLASH on as an application runs it."""
    with override_setting("APPEND_SLASH", True):
        for method, path, expected_pattern, expected_params in PROBES:
            route, params = router.resolve(method, path)
            actual_pattern = None if route is None else route.pattern
            check(
                f"resolve({method} {path}) → {expected_pattern}",
                actual_pattern == expected_pattern and params == expected_params,
                f"got {actual_pattern!r} {params!r}",
            )
            if expected_params:
                types_match = all(
                    type(params[name]) is type(value)
                    for name, value in expected_params.items()
                )
                check(
                    f"resolve({method} {path}) converted types",
                    types_match,
                    f"got {[(k, type(v).__name__) for k, v in params.items()]}",
                )


def check_the_shared_parameter_node_is_covered(router: Router) -> None:
    """The probe table really does cover a route the trie names differently.

    The trie shares one parameter node between ``/posts/{id}`` and
    ``/posts/{post_id}/comments`` — whichever registered first names it — so at
    that position the trie carries ``id`` for both routes. A resolve never
    consults the trie's names: captures arrive in the order a pattern declares
    them, and each route's own names are used in that order. Asserting the
    answer alone would not say that the trie really does disagree here, so this
    asserts the disagreement and the probe table asserts that the answer is the
    route's own name regardless.
    """
    first = router._route_map["GET /posts/{id:int}"]
    second = router._route_map["GET /posts/{post_id:int}/comments"]
    check(
        "two routes share a parameter position under different names",
        first.param_names == ["id"] and second.param_names == ["post_id"],
        f"{first.param_names} / {second.param_names}",
    )
    route, params = router.resolve("GET", "/posts/7/comments")
    check(
        "the shared position answers with the route's own name, not the trie's",
        route is second and params == {"post_id": 7},
        f"got {route!r} {params!r}",
    )


def check_append_slash_returns_the_sentinel(router: Router) -> None:
    """A path missing the trailing slash its pattern has is a redirect."""
    with override_setting("APPEND_SLASH", True):
        route, params = router.resolve("GET", "/admin")
        check(
            "APPEND_SLASH: /admin returns the redirect sentinel",
            route is router_mod._APPEND_SLASH_REDIRECT,
            f"got {route!r}",
        )
        check(
            "APPEND_SLASH: the sentinel carries the slashed path",
            params == {"redirect_to": "/admin/"},
            f"got {params!r}",
        )
        route, params = router.resolve("GET", "/admin/")
        check(
            "APPEND_SLASH: the slashed path itself is served, not redirected",
            route is not None and route.pattern == "/admin/" and params == {},
            f"got {route!r} {params!r}",
        )

    with override_setting("APPEND_SLASH", False):
        route, _ = router.resolve("GET", "/admin")
        check(
            "APPEND_SLASH off: /admin is served by the slashed route",
            route is not None and route.pattern == "/admin/",
            f"got {route!r}",
        )


def check_a_second_router_is_independent() -> None:
    """Pinning a router's tables does not make two routers share them."""
    first = build_router()
    second = Router()
    second.add("GET", "/only-here", _handler)
    check(
        "two routers keep separate maps",
        first._route_map is not second._route_map
        and "GET /only-here" not in first._route_map,
        "a pinned table is still this instance's table",
    )
    check(
        "the second router resolves its own route",
        second.resolve("GET", "/only-here")[0] is second._route_map["GET /only-here"],
        "resolve found something other than this router's record",
    )
    check(
        "the second router does not resolve the first router's routes",
        second.resolve("GET", "/health") == (None, {}),
        "a route leaked between routers",
    )


def check_an_ordinary_object_is_not_immortal() -> None:
    """The reader distinguishes; without this every row above proves nothing."""
    check(
        "an ordinary dict is not immortal",
        is_immortal({"ordinary": 1}) is False,
        "is_immortal answered True for a freshly built dict",
    )


def main() -> bool:
    print("=" * 70)
    print("Router: every object a resolve touches is pinned; the answers hold")
    print("=" * 70)
    router = build_router()
    check_router_tables_are_pinned(router)
    check_native_bindings_are_pinned()
    check_every_registered_route_is_pinned(router)
    check_the_redirect_sentinel_is_pinned()
    check_the_converter_tables_are_pinned()
    check_a_route_registered_after_startup_is_pinned(router)
    check_resolve_answers_are_unchanged(router)
    check_the_shared_parameter_node_is_covered(router)
    check_append_slash_returns_the_sentinel(router)
    check_a_second_router_is_independent()
    check_an_ordinary_object_is_not_immortal()
    return finish()


if __name__ == "__main__":
    run_main(main)
