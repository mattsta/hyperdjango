"""One answer to a handle that names nothing, from every registry that issues one.

Six subsystems hand Python an opaque handle to a Zig object: the metric
registry, the router registry, the hash-ring table, the span ring, the template
cache and the pinned-connection table. Each had grown its own answer to being
handed a handle that names nothing.

    metric registry   RuntimeError: metric_counter_inc: invalid handle 999999
    hashring          RuntimeError: Invalid hash ring handle
    hashring free     None — silently
    router            RuntimeError: router: invalid handle 999999
    router free       None — silently
    span ring         None — silently
    template          RuntimeError: Invalid template capsule

So what a mistyped handle DID depended on which group you happened to call
into, two of them told the caller nothing at all, and none of them was the
exception a caller would think to catch: a bad handle is bad INPUT, and bad
input is a ValueError everywhere else in this extension. The metric registry
also parsed the handle as unsigned, so a caller passing -1 was told its handle
was 4294967295 — a number it had never written.

The rule now lives in one place, py.zig's setInvalidHandle: a handle that names
nothing in its registry is a ValueError naming the group and the handle, and a
handle whose object has been freed is the same answer. This feeds one bad handle
to at least one entry point per group and asserts they all answer that way.

The one documented exception is asserted too: a span handle whose slot the drain
has recycled is NOT a bad handle — it was a good one — so it stays a silent
no-op, because raising there would put an exception on the request path.

# hyper-test: unit
"""

import re

from hyperdjango._hyperdjango_native import (
    _db_conn_execute,
    _db_conn_release,
    _db_copy_from,
    _db_copy_to,
    _hashring_add_node,
    _hashring_free,
    _hashring_get_node,
    _hashring_new,
    _metric_counter_inc,
    _metric_counter_register,
    _metric_gauge_set,
    _metric_histogram_observe,
    _router_add,
    _router_free,
    _router_new,
    _router_resolve,
    _span_add_event,
    _span_configure,
    _span_end,
    _span_set_attr_str,
    _span_start,
    _template_alias,
)

from hyperdjango.testkit import check, finish, run_main

#: The shape every group must answer with.
_SHAPE = re.compile(r"^(?P<group>[a-z ]+): invalid handle (?P<handle>-?\d+)$")

_BOGUS = 999_999
_NEGATIVE = -1


#: The record a route registration binds; the trie keeps a pointer to it for
#: the life of the process, so it lives at module level. A route with no
#: parameters binds empty name and converter tuples.
_PROBE_ROUTE = "probe-route"


def _refusal(name: str, group: str, handle: int, call) -> None:
    """Call something with a bad handle and judge the refusal."""
    exc: BaseException | None = None
    try:
        call()
    except BaseException as caught:  # noqa: BLE001 - the type IS the subject
        exc = caught
    check(f"{name}: refused", exc is not None, "the call was accepted")
    if exc is None:
        return
    check(
        f"{name}: ValueError",
        isinstance(exc, ValueError) and not isinstance(exc, RuntimeError),
        f"{type(exc).__name__}: {exc}",
    )
    match = _SHAPE.match(str(exc))
    check(f"{name}: the platform's message shape", match is not None, str(exc))
    if match is None:
        return
    check(f"{name}: names the group", match.group("group") == group, str(exc))
    check(
        f"{name}: names the handle the caller passed",
        match.group("handle") == str(handle),
        str(exc),
    )


def _metric_registry() -> None:
    _refusal(
        "metric counter inc",
        "metric",
        _BOGUS,
        lambda: _metric_counter_inc(_BOGUS, 1),
    )
    _refusal("metric gauge set", "metric", _BOGUS, lambda: _metric_gauge_set(_BOGUS, 1))
    _refusal(
        "metric histogram observe",
        "metric",
        _BOGUS,
        lambda: _metric_histogram_observe(_BOGUS, 1.0),
    )
    # The handle is signed now, so -1 is reported as -1 and not as 4294967295.
    _refusal(
        "metric counter inc, negative handle",
        "metric",
        _NEGATIVE,
        lambda: _metric_counter_inc(_NEGATIVE, 1),
    )


def _router_registry() -> None:
    _refusal(
        "router resolve",
        "router",
        _BOGUS,
        lambda: _router_resolve(_BOGUS, "GET", "/"),
    )
    _refusal(
        "router add",
        "router",
        _BOGUS,
        lambda: _router_add(_BOGUS, "GET", "/x", "k", _PROBE_ROUTE, (), ()),
    )
    _refusal("router free", "router", _BOGUS, lambda: _router_free(_BOGUS))
    # A freed handle is the same answer as one that never existed: from the
    # caller's side they are the same mistake.
    handle = _router_new()
    _router_free(handle)
    _refusal(
        "router free, already freed", "router", handle, lambda: _router_free(handle)
    )
    _refusal(
        "router resolve, already freed",
        "router",
        handle,
        lambda: _router_resolve(handle, "GET", "/"),
    )


def _hashring_registry() -> None:
    _refusal(
        "hashring get_node",
        "hashring",
        _BOGUS,
        lambda: _hashring_get_node(_BOGUS, "k"),
    )
    _refusal(
        "hashring add_node",
        "hashring",
        _BOGUS,
        lambda: _hashring_add_node(_BOGUS, "n", 1, 0, None),
    )
    _refusal("hashring free", "hashring", _BOGUS, lambda: _hashring_free(_BOGUS))
    # 4 replicas is every ketama point one MD5 digest holds, so it is the most
    # a ring will take; the ring's volume is the vnode count. This test's
    # subject is the handle policy, not the ring's shape.
    handle = _hashring_new(4, 160)
    _hashring_free(handle)
    _refusal(
        "hashring free, already freed",
        "hashring",
        handle,
        lambda: _hashring_free(handle),
    )


def _pinned_connection_table() -> None:
    # A pinned handle lives below -1; a pool index (>= 0) and -1 name no
    # pinned connection, and neither does a pinned-space value past the table.
    for bad in (_BOGUS, 0, _NEGATIVE, -(1 << 40)):
        _refusal(
            f"db conn execute {bad}",
            "db connection",
            bad,
            lambda bad=bad: _db_conn_execute(bad, "SELECT 1", []),
        )
        _refusal(
            f"db conn release {bad}",
            "db connection",
            bad,
            lambda bad=bad: _db_conn_release(bad),
        )
        _refusal(
            f"db copy to {bad}",
            "db connection",
            bad,
            lambda bad=bad: _db_copy_to(bad, "COPY t TO STDOUT"),
        )
        _refusal(
            f"db copy from {bad}",
            "db connection",
            bad,
            lambda bad=bad: _db_copy_from(bad, "COPY t FROM STDIN", []),
        )


def _span_ring() -> None:
    # A slot index past the end of the ring names nothing any ring in this
    # process ever issued.
    _span_configure(256)
    fabricated = (1 << 62) | 7
    _refusal("span end", "span", fabricated, lambda: _span_end(fabricated))
    _refusal(
        "span set_attr_str",
        "span",
        fabricated,
        lambda: _span_set_attr_str(fabricated, "k", "v"),
    )
    _refusal(
        "span add_event", "span", fabricated, lambda: _span_add_event(fabricated, "e")
    )


def _a_recycled_span_handle_is_still_a_no_op() -> None:
    """The documented exception, asserted rather than assumed.

    A handle whose slot the drain has recycled WAS valid. Refusing it would put
    an exception on the request path, which is the one thing span recording must
    never do — so it stays the silent no-op it has always been.
    """
    handle = _span_start(1, 2, 3, "probe", 1)
    if handle == 0:
        check("a span was recorded to recycle", False, "the ring issued no handle")
        return
    _span_end(handle)
    # Same slot, a generation that has moved on: structurally in range, so this
    # is a stale handle rather than a fabricated one.
    stale = handle ^ 0xFF
    raised: BaseException | None = None
    try:
        _span_end(stale)
        _span_set_attr_str(stale, "k", "v")
        _span_add_event(stale, "e")
    except BaseException as exc:  # noqa: BLE001 - the absence IS the subject
        raised = exc
    check(
        "a recycled span handle is a no-op, not a refusal",
        raised is None,
        f"{type(raised).__name__}: {raised}",
    )


def _template_cache() -> None:
    exc: BaseException | None = None
    try:
        _template_alias(object())
    except BaseException as caught:  # noqa: BLE001 - the type IS the subject
        exc = caught
    check("template alias: refused", exc is not None, "the call was accepted")
    if exc is None:
        return
    check(
        "template alias: ValueError",
        isinstance(exc, ValueError) and not isinstance(exc, RuntimeError),
        f"{type(exc).__name__}: {exc}",
    )
    check(
        "template alias: names the group and says what a handle is",
        str(exc).startswith("template: invalid handle"),
        str(exc),
    )


def _a_good_handle_still_works() -> None:
    """The rule must refuse bad handles without refusing good ones."""
    counter = _metric_counter_register("hyperdjango_handle_policy_probe", "probe")
    _metric_counter_inc(counter, 1)
    check("a live metric handle is accepted", True)

    router = _router_new()
    _router_add(router, "GET", "/probe", "probe", _PROBE_ROUTE, (), ())
    resolved = _router_resolve(router, "GET", "/probe")
    check("a live router handle resolves", resolved is not None, repr(resolved))
    _router_free(router)

    ring = _hashring_new(4, 160)
    _hashring_add_node(ring, "node-a", 1, 0, None)
    check("a live hashring handle is accepted", True)
    _hashring_free(ring)


def main() -> bool:
    print("\n── every registry answers a bad handle the same way ──")
    _metric_registry()
    _router_registry()
    _hashring_registry()
    _pinned_connection_table()
    _span_ring()
    _template_cache()

    print("\n── and the one documented exception stays silent ──")
    _a_recycled_span_handle_is_still_a_no_op()

    print("\n── while a live handle is untouched ──")
    _a_good_handle_still_works()
    return finish()


if __name__ == "__main__":
    run_main(main)
