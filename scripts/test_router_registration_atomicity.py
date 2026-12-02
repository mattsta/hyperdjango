"""Route registration is transactional, and malformed patterns are refused.

Two guarantees are covered here:

1. **Malformed patterns are a registration-time error.** A pattern the radix
   trie cannot represent as written used to be silently reinterpreted — an
   unclosed ``{`` became a LITERAL segment (so ``/a/{b`` only ever matched the
   literal text ``{b``), and a bare ``*`` became a wildcard captured under the
   invented name ``wildcard``. Both defects were invisible: registration
   "succeeded" and the intended route simply never matched. They now raise
   ``ValueError`` naming the exact typo.

2. **A refused registration changes nothing.** After a failed ``add``, the
   router resolves exactly the routes it resolved before, the native handler map
   holds no entry no route can reach, and the Python handler's refcount is
   unchanged (the old ordering incref'd and stored the handler BEFORE the
   fallible trie insert, so a refusal leaked the reference permanently).

# hyper-test: unit
"""

from __future__ import annotations

import json
import resource
import sys

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango import _hyperdjango_native as native

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        msg = f"FAIL: {name}" + (f" — {detail}" if detail else "")
        ERRORS.append(msg)
        print(f"  {msg}")


# ---------------------------------------------------------------------------
# Pattern validity — the reference predicate the native parser must agree with
# ---------------------------------------------------------------------------

# Patterns the trie refuses, paired with the substring the message must name so
# a caller can find the typo without reading the router source.
MALFORMED_PATTERNS: tuple[tuple[str, str], ...] = (
    ("/a/{b", "unclosed"),
    ("/{b", "unclosed"),
    ("/users/{id", "unclosed"),
    ("/{}", "empty parameter name"),
    ("/a/{}/b", "empty parameter name"),
    ("/{:int}", "empty parameter name"),
    ("/a{b}c", "misplaced"),
    ("/{a{b}}", "misplaced"),
    ("/a}b", "misplaced"),
    ("/}", "misplaced"),
    ("/*", "wildcard needs a name"),
    ("/files/*", "wildcard needs a name"),
    ("/files/*rest/edit", "matches every remaining"),
    ("/docs/{rest:path}/edit", "matches every remaining"),
    ("/docs/{a:path}/{b:path}", "matches every remaining"),
    ("users", "must start with '/'"),
    ("", "must start with '/'"),
)

WELL_FORMED_PATTERNS: tuple[str, ...] = (
    "/",
    "/users",
    "/users/{id}",
    "/users/{id:int}",
    "/a/{b}/c/{d}",
    "/files/*path",
    "/static/{filepath:path}",
    "/docs/{rest:path}/",
    "/api/v1/items",
    "/api/v1/items/{item_id:uuid}",
)


def segment_is_well_formed(seg: str) -> bool:
    """Reference implementation of the native per-segment pattern rules."""
    if seg.startswith("{"):
        if not seg.endswith("}") or len(seg) < 2:
            return False
        inner = seg[1:-1]
        if "{" in inner or "}" in inner:
            return False
        name = inner.split(":", 1)[0]
        return len(name) > 0
    if "{" in seg or "}" in seg:
        return False
    return seg != "*"


def segment_is_a_wildcard(seg: str) -> bool:
    """Does this segment take every REMAINING segment rather than just one?

    Two spellings, one meaning: the bare ``*name`` the trie has always had, and
    the ``{name:path}`` converter the Python router registers for a static
    tree. The same wildcard node matches both.
    """
    if seg.startswith("*"):
        return True
    return (
        seg.startswith("{")
        and seg.endswith("}")
        and seg[1:-1].split(":", 1)[1:] == ["path"]
    )


def pattern_is_well_formed(pattern: str) -> bool:
    if not pattern.startswith("/"):
        return False
    segments = [s for s in pattern.split("/") if s]
    if not all(segment_is_well_formed(s) for s in segments):
        return False
    # A wildcard takes everything left, so a segment written after one could
    # never match and the pattern does not say what it looks like it says.
    return not any(segment_is_a_wildcard(s) for s in segments[:-1])


def _add(handle: int, method: str, pattern: str, key: str) -> None:
    """Register ``key`` as its own route record.

    A registration hands the trie the record a match should return along with
    the parameter names and converters that record carries. This file is about
    what the PATTERN parser accepts, so the key stands in for the record and no
    names are declared — every captured value stays the text the trie captured.
    """
    native._router_add(handle, method, pattern, key, key, (), ())


def _record(match: object) -> object | None:
    """The record a resolve answered with, whichever shape it used.

    A match that captured nothing is the record itself; one that captured
    something is a (record, params) pair.
    """
    if match is None:
        return None
    return match[0] if type(match) is tuple else match


# ---------------------------------------------------------------------------
# 1. Standalone router: malformed patterns raise, valid ones register
# ---------------------------------------------------------------------------


def test_malformed_patterns_raise() -> None:
    handle = native._router_new()
    try:
        for pattern, expected_fragment in MALFORMED_PATTERNS:
            try:
                _add(handle, "GET", pattern, f"GET {pattern}")
            except ValueError as exc:
                check(
                    f"malformed {pattern!r} rejected",
                    expected_fragment in str(exc),
                    f"message was {str(exc)!r}",
                )
            else:
                check(f"malformed {pattern!r} rejected", False, "no exception raised")
    finally:
        native._router_free(handle)


def test_well_formed_patterns_register() -> None:
    handle = native._router_new()
    try:
        for pattern in WELL_FORMED_PATTERNS:
            try:
                _add(handle, "GET", pattern, f"GET {pattern}")
                check(f"well-formed {pattern!r} accepted", True)
            except ValueError as exc:
                check(f"well-formed {pattern!r} accepted", False, str(exc))
    finally:
        native._router_free(handle)


# ---------------------------------------------------------------------------
# 2. A refused add leaves the router resolving exactly the prior routes
# ---------------------------------------------------------------------------

_BASELINE: tuple[tuple[str, str], ...] = (
    ("/", "/"),
    ("/users", "/users"),
    ("/users/{id}", "/users/42"),
    ("/api/v1/items", "/api/v1/items"),
    ("/api/v1/items/{item_id}", "/api/v1/items/9"),
    ("/api/v2/reports", "/api/v2/reports"),
)


def _resolve_all(handle: int) -> dict[str, str | None]:
    """Map each baseline probe URL to the handler key it currently resolves to."""
    out: dict[str, str | None] = {}
    for _pattern, probe in _BASELINE:
        out[probe] = _record(native._router_resolve(handle, "GET", probe))
    return out


def test_refused_add_does_not_disturb_existing_routes() -> None:
    handle = native._router_new()
    try:
        for pattern, _probe in _BASELINE:
            _add(handle, "GET", pattern, f"GET {pattern}")
        native._router_finalize(handle)
        before = _resolve_all(handle)

        refused = 0
        for pattern, _fragment in MALFORMED_PATTERNS:
            try:
                _add(handle, "GET", pattern, f"GET {pattern}")
            except ValueError:
                refused += 1
        check(
            "every malformed pattern was refused",
            refused == len(MALFORMED_PATTERNS),
            f"{refused}/{len(MALFORMED_PATTERNS)}",
        )

        after = _resolve_all(handle)
        check(
            "route set unchanged after refusals",
            before == after,
            f"{before} != {after}",
        )

        # And the refused patterns themselves resolve nothing new.
        stray = native._router_resolve(handle, "GET", "/a/{b")
        check("refused pattern did not register a literal route", stray is None)
    finally:
        native._router_free(handle)


def test_refused_add_on_a_compressed_trie() -> None:
    """Same invariant when the trie has compressed prefixes to split."""
    handle = native._router_new()
    try:
        for pattern in ("/api/v1/deep/items", "/api/v1/deep/orders"):
            _add(handle, "GET", pattern, f"GET {pattern}")
        native._router_finalize(handle)

        try:
            _add(handle, "GET", "/api/v1/deep/{", "GET bad")
            check("compressed-trie refusal raised", False, "no exception raised")
        except ValueError:
            check("compressed-trie refusal raised", True)

        for pattern in ("/api/v1/deep/items", "/api/v1/deep/orders"):
            match = native._router_resolve(handle, "GET", pattern)
            check(
                f"{pattern} still resolves after refusal",
                _record(match) == f"GET {pattern}",
                f"got {match}",
            )
    finally:
        native._router_free(handle)


# ---------------------------------------------------------------------------
# 3. Native server registration: no orphan map entry, no leaked handler ref
# ---------------------------------------------------------------------------


def test_server_add_route_refusal_leaves_handler_refcount_unchanged() -> None:
    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    # sys.getrefcount's own temporary reference is constant across both reads,
    # so the DELTA is what matters, not the absolute value.
    before = sys.getrefcount(handler)
    try:
        native._server_add_route("GET", "/atomicity/{bad", handler)
        check(
            "server_add_route refused malformed pattern", False, "no exception raised"
        )
    except ValueError:
        check("server_add_route refused malformed pattern", True)
    after = sys.getrefcount(handler)
    check(
        "refused registration did not incref the handler",
        after == before,
        f"refcount {before} -> {after}",
    )


def test_server_add_route_variants_refuse_malformed_patterns() -> None:
    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    variants: tuple[tuple[str, object], ...] = (
        ("_server_add_route", lambda p: native._server_add_route("GET", p, handler)),
        (
            "_server_add_route_typed",
            lambda p: native._server_add_route_typed("GET", p, handler, ""),
        ),
        (
            "_server_add_route_fast",
            lambda p: native._server_add_route_fast(
                "GET", p, handler, "simple_sync", "", handler
            ),
        ),
        (
            "_server_add_route_async_fast",
            lambda p: native._server_add_route_async_fast(
                "GET", p, handler, "async_fast", "", handler
            ),
        ),
    )
    for name, call in variants:
        before = sys.getrefcount(handler)
        try:
            call(f"/atomicity/{name}/*")
            check(f"{name} refused bare wildcard", False, "no exception raised")
        except ValueError:
            check(f"{name} refused bare wildcard", True)
        after = sys.getrefcount(handler)
        check(
            f"{name} refusal did not incref the handler",
            after == before,
            f"refcount {before} -> {after}",
        )


def test_server_add_route_accepts_well_formed_patterns() -> None:
    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    for i, pattern in enumerate(
        ("/atomicity/ok", "/atomicity/ok/{id:int}", "/atomicity/*rest")
    ):
        try:
            native._server_add_route(f"CHECK{i}", pattern, handler)
            check(f"server_add_route accepted {pattern!r}", True)
        except ValueError as exc:
            check(f"server_add_route accepted {pattern!r}", False, str(exc))


# ---------------------------------------------------------------------------
# 3b. Re-registering a route replaces the entry instead of stacking references
# ---------------------------------------------------------------------------
#
# Re-registration is routine: the dev-server hot reload re-imports the module
# and re-runs every route decorator, so a long-lived process registers the same
# method+path over and over. The handler map used to overwrite the value while
# keeping the old key, so each pass stranded the previous handler's reference
# (the callable, its module and its closure could never be collected) plus the
# key and the duplicated metadata strings.


def _reregister(register, times: int) -> None:
    for _ in range(times):
        register()


def test_re_registration_holds_exactly_one_reference() -> None:
    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    base = sys.getrefcount(handler)
    native._server_add_route("REREG", "/rereg/plain", handler)
    after_first = sys.getrefcount(handler)
    check(
        "first registration takes exactly one reference",
        after_first == base + 1,
        f"refcount {base} -> {after_first}",
    )

    _reregister(
        lambda: native._server_add_route("REREG", "/rereg/plain", handler), 10_000
    )
    after_many = sys.getrefcount(handler)
    check(
        "10 000 re-registrations still hold exactly one reference",
        after_many == after_first,
        f"refcount {after_first} -> {after_many}",
    )


def test_re_registration_releases_the_displaced_handler() -> None:
    def first() -> tuple[int, str, bytes]:
        return (200, "application/json", b"1")

    def second() -> tuple[int, str, bytes]:
        return (200, "application/json", b"2")

    first_base = sys.getrefcount(first)
    native._server_add_route("REREG", "/rereg/displaced", first)
    check(
        "displaced handler was referenced while registered",
        sys.getrefcount(first) == first_base + 1,
    )

    native._server_add_route("REREG", "/rereg/displaced", second)
    check(
        "replacing a route gives the previous handler's reference back",
        sys.getrefcount(first) == first_base,
        f"refcount {first_base} -> {sys.getrefcount(first)}",
    )
    check(
        "the replacement handler holds the route's reference",
        sys.getrefcount(second) >= 2,
    )


def test_re_registration_is_stable_across_every_variant() -> None:
    """Each registration entry point owns different strings and references —
    typed owns its param metadata, fast owns two strings and two references,
    model owns the parameter name and the model class — so each must give all of
    it back when it is replaced."""

    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    variants: tuple[tuple[str, object, int], ...] = (
        (
            "_server_add_route_typed",
            lambda: native._server_add_route_typed(
                "REREG", "/rereg/typed/{id:int}", handler, "id:int"
            ),
            1,
        ),
        (
            "_server_add_route_fast",
            lambda: native._server_add_route_fast(
                "REREG", "/rereg/fast", handler, "simple_sync", "", handler
            ),
            2,  # handler is passed as both the handler and the original
        ),
    )
    for name, register, per_registration in variants:
        base = sys.getrefcount(handler)
        register()
        after_first = sys.getrefcount(handler)
        check(
            f"{name} takes {per_registration} reference(s) on first registration",
            after_first == base + per_registration,
            f"refcount {base} -> {after_first}",
        )
        _reregister(register, 10_000)
        after_many = sys.getrefcount(handler)
        check(
            f"{name} holds the same references after 10 000 re-registrations",
            after_many == after_first,
            f"refcount {after_first} -> {after_many}",
        )


def _peak_rss_kb() -> int:
    """Peak resident set size in KB, whatever this platform reports it in."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // 1024 if sys.platform == "darwin" else peak


def test_re_attaching_a_body_schema_frees_the_displaced_one() -> None:
    """Attaching a body schema parses a FRESH one every time.

    The parsed schema is a tree of its own allocations — the model name, every
    field name, a boxed sub-schema per nested model, a type list per union field.
    Storing it used to overwrite whatever was under that key, stranding the whole
    tree. Re-attachment is routine (an in-process module reload re-runs every
    route decorator, and each registration re-attaches its schema), so that was
    one leaked schema tree per route per pass.

    Three things are asserted: a schema can only be attached to a route that
    exists, the registry holds ONE schema for one path no matter how many times
    it is attached, and the process does not grow by the size of the trees it
    has replaced.
    """
    schema_json = json.dumps(
        {
            "name": "Order",
            "fields": [
                {"name": "reference", "type": "str", "min_length": 1, "max_length": 64},
                {
                    "name": "customer",
                    "type": "object",
                    "schema": {
                        "name": "Customer",
                        "fields": [
                            {"name": "email", "type": "str"},
                            {
                                "name": "tier",
                                "type": "union",
                                "union_types": ["str", "int"],
                            },
                        ],
                    },
                },
                {
                    "name": "lines",
                    "type": "array",
                    "items_schema": {
                        "name": "Line",
                        "fields": [
                            {"name": "sku", "type": "str"},
                            {"name": "qty", "type": "int", "ge": 1},
                        ],
                    },
                },
                {"name": "tags", "type": "array", "items_type": "str"},
                {"name": "total", "type": "float", "gt": 0},
            ],
        }
    )

    def handler() -> tuple[int, str, bytes]:
        return (200, "application/json", b"{}")

    def register() -> None:
        native._server_set_route_schema("REREG", "/rereg/validated", schema_json)

    # A schema for a route nothing serves would sit there doing nothing, and the
    # misspelling that put it there would never surface — so it is refused.
    try:
        native._server_set_route_schema("REREG", "/rereg/nosuchroute", schema_json)
        check("a schema for an unregistered route is refused", False, "no exception")
    except RuntimeError as exc:
        check(
            "a schema for an unregistered route is refused",
            "no route registered" in str(exc),
            str(exc),
        )

    native._server_add_route("REREG", "/rereg/validated", handler)

    schemas_before = native._server_route_registry_stats()["model_schemas"]
    register()
    schemas_after_first = native._server_route_registry_stats()["model_schemas"]
    check(
        "attaching a body schema stores one schema",
        schemas_after_first == schemas_before + 1,
        f"{schemas_before} -> {schemas_after_first}",
    )

    # Warm up first: the opening passes are also the allocator settling into its
    # arenas, which is not what this measures.
    _reregister(register, 2_000)
    baseline_kb = _peak_rss_kb()
    _reregister(register, 20_000)
    growth_kb = _peak_rss_kb() - baseline_kb

    schemas_after_many = native._server_route_registry_stats()["model_schemas"]
    check(
        "22 000 re-attachments of one path still hold one schema",
        schemas_after_many == schemas_after_first,
        f"{schemas_after_first} -> {schemas_after_many}",
    )
    # Each displaced tree is roughly a kilobyte, so stranding them costs tens of
    # megabytes over this many passes. The bound is loose enough to absorb
    # allocator noise and still far below what the leak produced.
    check(
        f"the displaced schemas were freed, not stranded (+{growth_kb} KB)",
        growth_kb < 8_000,
        f"peak RSS grew {growth_kb} KB over 20 000 re-registrations",
    )


def test_re_registering_a_db_route_frees_the_displaced_entry() -> None:
    """A db route entry is entirely heap, and every byte of it is per-registration.

    The table name, one string per column plus the array holding them, the pk
    column and parameter names, the four SQL statements rendered at registration
    time and the prepared-statement cache name are all built fresh on each pass.
    Retiring only the box that held them stranded every one of those strings,
    once per re-registration of the route.

    Forty columns makes each entry a few kilobytes, so the difference between
    freeing and stranding is tens of megabytes over this many passes.
    """
    columns = ",".join(f"column_with_a_reasonably_long_name_{i:03d}" for i in range(40))

    def register() -> None:
        native._db_add_route(
            "REREGDB",
            "/rereg/dbroute/{wid}",
            "select_one",
            "widgets_table",
            "widget_id",
            "wid",
            columns,
            # The pool this route would read. -1 names no pool, and that is the
            # honest answer here: this process opens no database, and the route
            # is registered twenty thousand times to watch the displaced
            # entries be freed, never dispatched. A handle naming nothing no
            # longer resolves to "whichever pool was opened last", so -1 now
            # says exactly what is true instead of quietly meaning something.
            -1,
        )

    before = native._server_route_registry_stats()["db_routes"]
    register()
    after_first = native._server_route_registry_stats()["db_routes"]
    check(
        "registering a db route stores one entry",
        after_first == before + 1,
        f"{before} -> {after_first}",
    )

    # Warm up first: the opening passes are also the allocator settling into its
    # arenas, which is not what this measures.
    _reregister(register, 2_000)
    baseline_kb = _peak_rss_kb()
    _reregister(register, 20_000)
    growth_kb = _peak_rss_kb() - baseline_kb

    after_many = native._server_route_registry_stats()["db_routes"]
    check(
        "22 000 re-registrations of one db path still hold one entry",
        after_many == after_first,
        f"{after_first} -> {after_many}",
    )
    check(
        f"the displaced db entries were freed, not stranded (+{growth_kb} KB)",
        growth_kb < 8_000,
        f"peak RSS grew {growth_kb} KB over 20 000 re-registrations",
    )


# ---------------------------------------------------------------------------
# 4. Hypothesis fuzz over path patterns
# ---------------------------------------------------------------------------

_SEGMENT_ALPHABET = "ab_-.019"

_segment = st.one_of(
    st.text(min_size=1, max_size=6, alphabet=_SEGMENT_ALPHABET),
    st.text(min_size=0, max_size=6, alphabet=_SEGMENT_ALPHABET).map(
        lambda s: "{" + s + "}"
    ),
    st.text(min_size=0, max_size=6, alphabet=_SEGMENT_ALPHABET).map(lambda s: "{" + s),
    st.text(min_size=0, max_size=6, alphabet=_SEGMENT_ALPHABET).map(lambda s: "*" + s),
    st.text(min_size=1, max_size=4, alphabet=_SEGMENT_ALPHABET).map(
        lambda s: "{" + s + ":path}"
    ),
    st.text(min_size=1, max_size=4, alphabet=_SEGMENT_ALPHABET).map(
        lambda s: "{" + s + ":int}"
    ),
    st.just("{}"),
    st.just("*"),
    st.just("}"),
)

_pattern = st.lists(_segment, min_size=1, max_size=4).map(
    lambda parts: "/" + "/".join(parts)
)


@given(pattern=_pattern)
@settings(max_examples=400, deadline=None)
def fuzz_acceptance_matches_the_rules(pattern: str) -> None:
    """The native parser accepts a pattern exactly when the rules say it is valid."""
    handle = native._router_new()
    try:
        expected_ok = pattern_is_well_formed(pattern)
        try:
            _add(handle, "GET", pattern, "k")
            actual_ok = True
        except ValueError:
            actual_ok = False
        assert actual_ok == expected_ok, (
            f"pattern {pattern!r}: native accepted={actual_ok}, rules say {expected_ok}"
        )
    finally:
        native._router_free(handle)


@given(bad=_pattern)
@settings(max_examples=300, deadline=None)
def fuzz_refusal_never_disturbs_registered_routes(bad: str) -> None:
    """Whatever a pattern does, the routes registered before it keep resolving."""
    handle = native._router_new()
    try:
        for pattern, _probe in _BASELINE:
            _add(handle, "GET", pattern, f"GET {pattern}")
        before = _resolve_all(handle)
        try:
            _add(handle, "GET", bad, "GET bad")
        except ValueError:
            after = _resolve_all(handle)
            assert before == after, (
                f"{bad!r} refusal disturbed routes: {before} != {after}"
            )
    finally:
        native._router_free(handle)


def main() -> int:
    print("=" * 70)
    print("  Route registration atomicity + pattern validation")
    print("=" * 70)

    print("\n=== Standalone router: pattern validation ===")
    test_malformed_patterns_raise()
    test_well_formed_patterns_register()

    print("\n=== Standalone router: refusal leaves the trie untouched ===")
    test_refused_add_does_not_disturb_existing_routes()
    test_refused_add_on_a_compressed_trie()

    print("\n=== Native server registration ===")
    test_server_add_route_refusal_leaves_handler_refcount_unchanged()
    test_server_add_route_variants_refuse_malformed_patterns()
    test_server_add_route_accepts_well_formed_patterns()

    print("\n=== Native server re-registration ===")
    test_re_registration_holds_exactly_one_reference()
    test_re_registration_releases_the_displaced_handler()
    test_re_registration_is_stable_across_every_variant()
    test_re_attaching_a_body_schema_frees_the_displaced_one()
    test_re_registering_a_db_route_frees_the_displaced_entry()

    print("\n=== Hypothesis fuzz over path patterns ===")
    for name, fn in (
        ("acceptance matches the pattern rules", fuzz_acceptance_matches_the_rules),
        (
            "refusal never disturbs registered routes",
            fuzz_refusal_never_disturbs_registered_routes,
        ),
    ):
        try:
            fn()
            check(name, True)
        except Exception as exc:  # noqa: BLE001 — report the falsifying example
            check(name, False, str(exc)[:300])

    print(f"\n{'=' * 70}")
    print(f"Results: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
