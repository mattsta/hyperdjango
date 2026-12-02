"""A resolve returns the record the trie was given, and builds nothing it was given.

# hyper-test: unit

Run: uv run hyper-test router_resolve_shape
     uv run hyper-test router_resolve_shape --build=debug

What was wrong
--------------
The native trie answered a match with the KEY the route had been registered
under — a string built out of the trie's bytes, per resolve — and a dict keyed
by the names the trie carries, also built per resolve. ``Router.resolve`` then
hashed that fresh key through a shared dict to find the route record, compared
the trie's parameter names against the record's own, and built a SECOND dict by
running each captured value through the record's converter. Every step
re-derived per request something the process had settled once at registration.

Measured against this machine's own no-shared-state control, a static resolve
reached 34 % of it across twenty-four threads and a parameterised one 43 %,
while the trie underneath ran at 100 %. The bisect
(``scripts/bench_router_resolve_bisect.py``) put the rest in two places: the
per-resolve construction above, and — once that was gone — the fact that the
ROUTER is a shared object, so the method call and the one attribute read that
reaches the native handle each cost a reference count that all twenty-four
threads write to the same cache line.

Both are fixed. A registration hands the trie the record, the route's parameter
names and its converters; a match hands the record straight back, and a match
that captured nothing returns the record ITSELF, allocating nothing at all.
``finalize()`` pins the router, which is the application declaring that this is
the table it serves.

What this proves
----------------
* **The shape.** A match with no parameters IS the pinned record — not a tuple
  around it, not a key naming it. A match with parameters is that record and
  one dict. A converter that refuses its input answers with the record and
  ``None``, because an unslashed path whose pattern is slashed is a redirect
  before it is ever a conversion. Nothing matched is ``None``.
* **Nothing is rebuilt.** The keys of the parameter dict are the very string
  objects the route carries — asserted by identity, which no reconstruction
  can pass — and the values are already converted.
* **The allocation budget.** What one resolve hands back, counted as blocks
  the interpreter still holds when the answers are kept: one for a static
  match or a miss, and one more per converted value — measured at 0.99 and
  2.99, held under 1.2 and 3.2 here, so one extra object per resolve fails it.
  Fifty thousand resolves whose answers are dropped return the interpreter to
  the block count it started at, which is what says the native side gives back
  every reference it takes.
* **What a registration keeps is pinned, and so is the router itself.** The
  trie holds bare pointers to the record, its parameter names and its
  converters, so the registration pins all three — at the boundary whose
  correctness depends on it rather than in a caller that could forget. A
  finalised router answers ``is_immortal`` too; one that was never finalised
  does not, so a router built and dropped by a test is still collected.
* **Independence across threads.** Twenty-four threads resolving the same table
  concurrently each get the answer their own path asks for, and the parameter
  dicts they get back are separate objects.
* **Hostile input is refused the same way under both builds.** A path carrying
  a NUL, a lone surrogate, sixty-five segments where the walk holds sixty-four,
  and sixty-four kilobytes of path: each is an answer or a named exception,
  never a crash. A registration one over the sixteen parameters the binding
  arrays hold is refused before anything is written, and so is a name that is
  not a string and a converter list that does not match the names.

Reverting the fix fails this file: hand the trie no names and no converters at
registration — which is the answer it used to give, the trie's own names and
the captured text — and twenty-two of these checks fail, the conversions and
the name identities among them; drop the ``immortal(self)`` from ``finalize()``
and ``a finalised router is pinned`` fails.

Measured peak RSS: 81 MB — one interpreter, two routers, twenty-four threads
over a fixed table, and one sixty-four-kilobyte path built one at a time.
"""

from __future__ import annotations

import gc
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.router import Route, Router  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.settings import override_setting  # noqa: E402

#: The route shapes an application registers, including the two that make the
#: trie share a parameter node between routes that name it differently.
PATTERNS: tuple[str, ...] = (
    "/",
    "/health",
    "/books",
    "/books/{id:int}",
    "/books/{id:int}/reviews/{review_id:int}",
    "/authors/{slug}",
    "/admin/",
    "/admin/{model}/",
    "/assets/{filepath:path}",
    "/posts/{id:int}",
    "/posts/{post_id:int}/comments",
)

#: How many threads resolve concurrently — the platform's own worker count.
THREADS = 24

#: Resolves per thread in the concurrency check. Small on purpose: what is
#: being asserted is independence, not throughput.
RESOLVES_PER_THREAD = 2_000

#: Resolves in the leak check.
LEAK_RESOLVES = 50_000

#: The longest path this file builds, one at a time.
LONG_PATH_BYTES = 64 * 1024

#: The trie walks at most this many segments; one more is a miss, not a fault.
MAX_PATH_SEGMENTS = 64

#: The parameter names and converters a binding holds.
MAX_ROUTE_PARAMS = 16


def _handler(request):
    return None


def build_router() -> Router:
    router = Router()
    for pattern in PATTERNS:
        router.add("GET", pattern, _handler)
        router.add("POST", pattern, _handler)
    router.finalize()
    return router


# ---------------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------------


def check_a_static_match_is_the_record_itself(router: Router) -> None:
    """No tuple, no dict, no key: the pinned record and nothing else."""
    route = router._route_map["GET /health"]
    answer = native._router_resolve(router._native_handle, "GET", "/health")
    check(
        "the trie answers a static match with the record it was given",
        answer is route,
        f"got {answer!r}",
    )
    check(
        "a miss is None",
        native._router_resolve(router._native_handle, "GET", "/nothing") is None,
    )


def check_a_parameterised_match_is_the_record_and_one_dict(router: Router) -> None:
    """The record, and the parameters already converted and already named."""
    route = router._route_map["GET /books/{id:int}/reviews/{review_id:int}"]
    answer = native._router_resolve(
        router._native_handle, "GET", "/books/4271/reviews/91"
    )
    check(
        "the trie answers a parameterised match with (record, params)",
        type(answer) is tuple and len(answer) == 2 and answer[0] is route,
        f"got {answer!r}",
    )
    params = answer[1]
    check(
        "the values arrive converted, not as text",
        params == {"id": 4271, "review_id": 91},
        f"got {params!r}",
    )


def check_the_parameter_names_are_the_records_own_objects(router: Router) -> None:
    """Identity, not equality: a rebuilt name would pass an equality check.

    The names a resolve uses as dict keys are the strings the record has
    carried since registration. Nothing is built from the trie's bytes per
    request, and there is no way to fake that: two equal strings are two
    objects unless one IS the other.
    """
    route = router._route_map["GET /books/{id:int}/reviews/{review_id:int}"]
    _, params = native._router_resolve(
        router._native_handle, "GET", "/books/4271/reviews/91"
    )
    keys = list(params)
    check(
        "the dict is keyed by the record's own name objects",
        len(keys) == 2
        and keys[0] is route.param_names[0]
        and keys[1] is route.param_names[1],
        f"got {[id(k) for k in keys]} against {[id(n) for n in route.param_names]}",
    )
    check(
        "and those names are pinned",
        all(is_immortal(name) for name in route.param_names),
    )


def check_a_refused_conversion_still_names_the_route(router: Router) -> None:
    """`{id:int}` matched by text that is not a number.

    The route matched the SHAPE of the path, so the caller is told which route
    that was — an unslashed path whose pattern is slashed is a redirect before
    it is ever a conversion — and ``Router.resolve`` turns it into the same
    "nothing serves this" it has always answered.
    """
    route = router._route_map["GET /books/{id:int}"]
    answer = native._router_resolve(router._native_handle, "GET", "/books/nine")
    check(
        "a refused conversion answers (record, None)",
        answer == (route, None) and answer[0] is route,
        f"got {answer!r}",
    )
    check(
        "and resolve turns that into no match",
        router.resolve("GET", "/books/nine") == (None, {}),
        f"got {router.resolve('GET', '/books/nine')!r}",
    )


def check_resolve_returns_the_registered_records(router: Router) -> None:
    """Every answer is the record in the route map, by identity."""
    for method, path, key in (
        ("GET", "/health", "GET /health"),
        ("POST", "/health", "POST /health"),
        ("HEAD", "/health", "GET /health"),
        ("GET", "/books/4271", "GET /books/{id:int}"),
        ("GET", "/authors/ada", "GET /authors/{slug}"),
        ("GET", "/assets/css/site.css", "GET /assets/{filepath:path}"),
    ):
        route, _ = router.resolve(method, path)
        expected = router._route_map[key]
        check(
            f"resolve({method} {path}) returns the registered record",
            route is expected,
            f"got {route!r}, expected {expected!r}",
        )
        check(
            f"resolve({method} {path}) returns a pinned record",
            is_immortal(route),
        )


# ---------------------------------------------------------------------------
# Parity over the corpus
# ---------------------------------------------------------------------------

#: ``(method, path)`` → ``(pattern or None, params)``. Written down rather than
#: computed, so a change in what a resolve answers is a change to this file.
#: It covers the shared parameter node, the catch-all, both converters, the
#: converter that refuses, and the paths the trie will not walk.
PROBES: tuple[tuple[str, str, str | None, dict[str, object]], ...] = (
    ("GET", "/health", "/health", {}),
    ("GET", "/", "/", {}),
    ("GET", "/books", "/books", {}),
    ("GET", "/books/4271", "/books/{id:int}", {"id": 4271}),
    (
        "GET",
        "/books/4271/reviews/91",
        "/books/{id:int}/reviews/{review_id:int}",
        {"id": 4271, "review_id": 91},
    ),
    ("GET", "/authors/ada-lovelace", "/authors/{slug}", {"slug": "ada-lovelace"}),
    ("GET", "/assets/site.css", "/assets/{filepath:path}", {"filepath": "site.css"}),
    (
        "GET",
        "/assets/css/vendor/site.css",
        "/assets/{filepath:path}",
        {"filepath": "css/vendor/site.css"},
    ),
    ("GET", "/assets/../secret", None, {}),
    ("HEAD", "/health", "/health", {}),
    # The trie shares the parameter node between /posts/{id} and
    # /posts/{post_id}/comments — it is named once, by whichever registered
    # first — and the answer is the route's OWN name either way.
    ("GET", "/posts/7", "/posts/{id:int}", {"id": 7}),
    ("GET", "/posts/7/comments", "/posts/{post_id:int}/comments", {"post_id": 7}),
    # An int converter that refuses its input is a miss, not an exception.
    ("GET", "/books/not-a-number", None, {}),
    ("GET", "/nothing/here", None, {}),
    ("DELETE", "/health", None, {}),
)


def check_the_answers(router: Router) -> None:
    with override_setting("APPEND_SLASH", True):
        for method, path, expected_pattern, expected_params in PROBES:
            route, params = router.resolve(method, path)
            actual = None if route is None else route.pattern
            check(
                f"resolve({method} {path}) → {expected_pattern}",
                actual == expected_pattern and params == expected_params,
                f"got {actual!r} {params!r}",
            )
            for name, value in expected_params.items():
                check(
                    f"resolve({method} {path})[{name!r}] is a {type(value).__name__}",
                    type(params[name]) is type(value),
                    f"got {type(params[name]).__name__}",
                )


def check_append_slash_still_wins_over_a_refused_conversion(router: Router) -> None:
    """The redirect is decided before the conversion, as it always was.

    ``/admin/{model}/`` ends in a slash, so a path without one is a redirect
    even when the route would not have served it — the client is told where the
    content lives, and the request that follows is judged on its own.
    """
    with override_setting("APPEND_SLASH", True):
        route, params = router.resolve("GET", "/admin/books")
        check(
            "an unslashed path matched by a slashed pattern redirects",
            route is not None and route.name == "_append_slash_redirect",
            f"got {route!r}",
        )
        check(
            "the redirect carries the slashed path",
            params == {"redirect_to": "/admin/books/"},
            f"got {params!r}",
        )
    with override_setting("APPEND_SLASH", False):
        route, params = router.resolve("GET", "/admin/books")
        check(
            "with APPEND_SLASH off the slashed route serves it",
            route is not None and route.pattern == "/admin/{model}/",
            f"got {route!r}",
        )


def check_a_custom_converter_runs(router: Router) -> None:
    """A converter that is neither `str` nor `int` is applied, and can refuse.

    ``Route.CONVERTERS`` is a table an application can extend, so the trie is
    handed the callable rather than a description of it — the answer is what
    that table says, not a second opinion about it.
    """

    def even_only(raw: str) -> int:
        value = int(raw)
        if value % 2:
            raise ValueError("odd")
        return value * 10

    Route.CONVERTERS["even"] = (even_only, r"(\d+)")
    try:
        router.add("GET", "/even/{n:even}", _handler, name="even")
        route, params = router.resolve("GET", "/even/4")
        check(
            "a custom converter's result is what the resolve answers",
            route is not None and params == {"n": 40},
            f"got {route!r} {params!r}",
        )
        check(
            "a custom converter that refuses makes the path a miss",
            router.resolve("GET", "/even/5") == (None, {}),
            f"got {router.resolve('GET', '/even/5')!r}",
        )
    finally:
        del Route.CONVERTERS["even"]


# ---------------------------------------------------------------------------
# The pin, and what it costs
# ---------------------------------------------------------------------------


def check_a_finalised_router_is_pinned(router: Router) -> None:
    """The router is a process-lifetime object exactly once it serves.

    A resolve is a method call on this object that reads the native handle off
    it, and neither read parallelises while the object is an ordinary one:
    19 % of this machine's control across twenty-four threads unpinned, 95 %
    pinned, with the identical code.
    """
    check(
        "a finalised router is pinned",
        is_immortal(router),
        "a resolve calls a method on this object and reads its handle, and "
        "both of those are reference counts twenty-four threads write to the "
        "same cache line while it is an ordinary object",
    )
    provisional = Router()
    provisional.add("GET", "/provisional", _handler)
    check(
        "a router that was never finalised is not pinned",
        not is_immortal(provisional),
        "a router built and dropped — by a test, or while an application is "
        "still being assembled — must still be collected, which is what bounds "
        "the set the pin above creates",
    )
    check(
        "and it still resolves",
        provisional.resolve("GET", "/provisional")[0] is not None,
    )


def check_a_registration_pins_what_it_hands_over() -> None:
    """The trie keeps bare pointers, so the boundary pins what it keeps."""
    handle = native._router_new()
    try:
        record = ["a record nothing else holds"]
        name = "".join(("par", "am"))  # built, so not already a code constant
        check("the record is ordinary before registration", not is_immortal(record))
        check("the name is ordinary before registration", not is_immortal(name))
        native._router_add(handle, "GET", "/pin/{param}", "k", record, (name,), (None,))
        check("registering a record pins it", is_immortal(record))
        check("registering a name pins it", is_immortal(name))
        answer = native._router_resolve(handle, "GET", "/pin/7")
        check(
            "and the match hands that very record back",
            type(answer) is tuple and answer[0] is record,
            f"got {answer!r}",
        )
    finally:
        native._router_free(handle)


@dataclass(slots=True)
class _Budget:
    """Blocks the interpreter still holds per answer, and what was counted."""

    per_resolve: float
    total: int
    count: int


def _retained_blocks(router: Router, method: str, path: str, count: int) -> _Budget:
    """Blocks retained per resolve when every answer is kept.

    Net allocation over a loop that drops its answers says nothing — the
    intermediates a resolve builds are freed inside it, so a path that builds
    four objects and a path that builds none look identical. Keeping every
    answer makes the count say what a resolve HANDS BACK, which is the part
    that changed: a key string and a second dict are gone from it.
    """
    resolve = router.resolve
    kept: list[object] = []
    resolve(method, path)  # warm any per-call specialisation
    gc.collect()
    before = sys.getallocatedblocks()
    for _ in range(count):
        kept.append(resolve(method, path))
    after = sys.getallocatedblocks()
    # The list itself grows; measure it away rather than guess at it.
    overhead = sys.getsizeof(kept) // 8
    total = after - before - overhead
    kept.clear()
    return _Budget(per_resolve=total / count, total=total, count=count)


def check_the_allocation_budget(router: Router) -> None:
    """What a resolve hands back, in blocks, stated as a number.

    A static answer is a pair holding the pinned record and an empty dict, and
    nothing else: no key string, no parameter dict built in the extension and
    thrown away, no second dict built in Python. A two-parameter answer is that
    plus one object per converted value. The budgets are the measured numbers
    with room for rounding, not round numbers with room for growth — an extra
    object per resolve has to fail here or the bound says nothing.
    """
    static = _retained_blocks(router, "GET", "/health", 2_000)
    check(
        f"a static resolve retains {static.per_resolve:.2f} blocks (budget 1.2)",
        static.per_resolve <= 1.2,
        "a static answer is one tuple and one empty dict; anything more is "
        "something being built that the registration already settled",
    )
    dynamic = _retained_blocks(router, "GET", "/books/4271/reviews/91", 2_000)
    check(
        f"a two-parameter resolve retains {dynamic.per_resolve:.2f} blocks "
        f"(budget 3.2)",
        dynamic.per_resolve <= 3.2,
        "the tuple, the dict and one object per converted value — the names "
        "are the record's own objects and are not counted because they are not "
        "built",
    )
    miss = _retained_blocks(router, "GET", "/nothing/here", 2_000)
    check(
        f"a miss retains {miss.per_resolve:.2f} blocks (budget 1.2)",
        miss.per_resolve <= 1.2,
        "a miss is the same pair with nothing in it",
    )


def check_resolving_does_not_leak(router: Router) -> None:
    """Fifty thousand resolves, answers dropped, back to the block count."""
    resolve = router.resolve
    for _ in range(1_000):
        resolve("GET", "/books/4271/reviews/91")
    gc.collect()
    before = sys.getallocatedblocks()
    for _ in range(LEAK_RESOLVES):
        resolve("GET", "/books/4271/reviews/91")
        resolve("GET", "/health")
        resolve("GET", "/nothing/here")
    gc.collect()
    after = sys.getallocatedblocks()
    check(
        f"{LEAK_RESOLVES} resolves leak nothing (delta {after - before} blocks)",
        after - before < 1_000,
        "the extension holds borrowed pointers to the record and its names; a "
        "reference taken and not given back shows up here",
    )


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _ThreadResult:
    wrong: list[str] = field(default_factory=list)
    shared: list[str] = field(default_factory=list)


def check_concurrent_resolves_are_independent(router: Router) -> None:
    """Twenty-four threads, each asking for its own path, each answered.

    Every thread resolves a parameterised path carrying its own number, so an
    answer that belonged to another thread is visible as a wrong value rather
    than having to be inferred. The dicts are compared by identity as well: a
    parameter dict handed to two threads would be a request reading another
    request's parameters.
    """
    results = [_ThreadResult() for _ in range(THREADS)]
    seen: dict[int, int] = {}
    seen_lock = threading.Lock()
    start = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        out = results[index]
        resolve = router.resolve
        path = f"/books/{index}/reviews/{index + 100}"
        expected = {"id": index, "review_id": index + 100}
        local_ids: list[int] = []
        start.wait()
        for _ in range(RESOLVES_PER_THREAD):
            route, params = resolve("GET", path)
            if route is None or params != expected:
                out.wrong.append(f"{path} → {route!r} {params!r}")
                break
            local_ids.append(id(params))
        with seen_lock:
            for ident in local_ids[:64]:
                if seen.setdefault(ident, index) != index:
                    out.shared.append(f"dict {ident} also went to another thread")

    threads = [
        threading.Thread(target=worker, args=(i,), daemon=True) for i in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    wrong = [line for r in results for line in r.wrong]
    check(
        f"{THREADS} threads × {RESOLVES_PER_THREAD} resolves all answered correctly",
        not wrong,
        f"{len(wrong)} wrong, first: {wrong[:2]}",
    )
    live = [line for r in results for line in r.shared]
    check(
        "no two threads were handed the same parameter dict",
        not live,
        f"{live[:2]}",
    )


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------


def _refused(label: str, call, *args) -> None:
    try:
        call(*args)
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        check(label, True, str(exc))
        return
    check(label, False, "no exception raised")


def check_hostile_paths(router: Router) -> None:
    """A path is request-derived text of any length and any content."""
    handle = router._native_handle
    _refused(
        "a path carrying a NUL is refused, not truncated at it",
        native._router_resolve,
        handle,
        "GET",
        "/books/4\x00271",
    )
    _refused(
        "a path carrying a lone surrogate is refused",
        native._router_resolve,
        handle,
        "GET",
        "/books/\udcff",
    )
    _refused(
        "a method carrying a NUL is refused",
        native._router_resolve,
        handle,
        "GE\x00T",
        "/health",
    )

    # One over the segment buffer the walk holds: a miss, and nothing else.
    at_limit = "/" + "/".join("s" for _ in range(MAX_PATH_SEGMENTS))
    one_over = "/" + "/".join("s" for _ in range(MAX_PATH_SEGMENTS + 1))
    check(
        f"a {MAX_PATH_SEGMENTS}-segment path answers",
        native._router_resolve(handle, "GET", at_limit) is None,
        "nothing is registered at that depth, so a miss is the answer",
    )
    check(
        f"a {MAX_PATH_SEGMENTS + 1}-segment path is a miss, not a fault",
        native._router_resolve(handle, "GET", one_over) is None,
    )

    long_path = "/assets/" + "a" * LONG_PATH_BYTES
    route, params = router.resolve("GET", long_path)
    check(
        f"a {LONG_PATH_BYTES // 1024} KiB path is matched by the catch-all, whole",
        route is not None
        and route.pattern == "/assets/{filepath:path}"
        and params == {"filepath": "a" * LONG_PATH_BYTES},
        f"got {route!r} and a {len(params.get('filepath', ''))}-byte value",
    )
    del long_path, params


def check_hostile_registrations() -> None:
    """The binding arrays are fixed, and a caller fills them directly."""
    handle = native._router_new()
    try:
        names = tuple(f"p{i}" for i in range(MAX_ROUTE_PARAMS))
        native._router_add(
            handle,
            "GET",
            "/at-limit",
            "k",
            "k",
            names,
            (None,) * MAX_ROUTE_PARAMS,
        )
        check(
            f"a record declaring {MAX_ROUTE_PARAMS} names registers",
            native._router_resolve(handle, "GET", "/at-limit") == "k",
        )
        _refused(
            f"a record declaring {MAX_ROUTE_PARAMS + 1} names is refused",
            native._router_add,
            handle,
            "GET",
            "/over",
            "k2",
            "k2",
            names + ("one_too_many",),
            (None,) * (MAX_ROUTE_PARAMS + 1),
        )
        check(
            "the refused registration left no route behind",
            native._router_resolve(handle, "GET", "/over") is None,
        )
        _refused(
            "a parameter name that is not a str is refused",
            native._router_add,
            handle,
            "GET",
            "/bad-name",
            "k3",
            "k3",
            (7,),
            (None,),
        )
        _refused(
            "one converter too few is refused",
            native._router_add,
            handle,
            "GET",
            "/short",
            "k4",
            "k4",
            ("a", "b"),
            (None,),
        )
        _refused(
            "names that are not a tuple are refused",
            native._router_add,
            handle,
            "GET",
            "/not-a-tuple",
            "k5",
            "k5",
            ["a"],
            (None,),
        )
        check(
            "none of the refusals registered anything",
            native._router_resolve(handle, "GET", "/bad-name") is None
            and native._router_resolve(handle, "GET", "/short") is None
            and native._router_resolve(handle, "GET", "/not-a-tuple") is None,
        )
    finally:
        native._router_free(handle)


def main() -> bool:
    print("=" * 70)
    print(f"Router resolve shape — {native._build_mode()} build")
    print("=" * 70)
    router = build_router()
    check_a_static_match_is_the_record_itself(router)
    check_a_parameterised_match_is_the_record_and_one_dict(router)
    check_the_parameter_names_are_the_records_own_objects(router)
    check_a_refused_conversion_still_names_the_route(router)
    check_resolve_returns_the_registered_records(router)
    check_the_answers(router)
    check_append_slash_still_wins_over_a_refused_conversion(router)
    check_a_custom_converter_runs(router)
    check_a_finalised_router_is_pinned(router)
    check_a_registration_pins_what_it_hands_over()
    check_the_allocation_budget(router)
    check_resolving_does_not_leak(router)
    check_concurrent_resolves_are_independent(router)
    check_hostile_paths(router)
    check_hostile_registrations()
    return finish()


if __name__ == "__main__":
    run_main(main)
