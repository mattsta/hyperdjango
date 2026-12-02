#!/usr/bin/env python3
"""Where a route resolve's remaining cost sits, cut into the pieces it is made of.

``benchmarks/scaling``'s ``router_resolve_static`` and ``router_resolve_dynamic``
rows say what ``Router.resolve`` reaches across twenty-four threads, and
``router_resolve_native`` says what the trie underneath reaches. When the
Python rows sit short of the machine's own control, this program says WHICH
part of the method is holding them there: the same path measured one construct
at a time, each against the same control.

The subjects, in the order a resolve performs them:

* ``method_upper`` / ``method_isupper`` — the case normalisation of the method.
  ``upper()`` builds a string per call even when the method is already
  uppercase, which every served request's is; ``isupper()`` answers without
  allocating. The pair is what decided the spelling in ``resolve``.
* ``handle_read`` — ``self._native_handle`` off the router, one instance
  attribute read on an object every thread shares.
* ``native_static`` / ``native_dynamic`` — ``_router_resolve`` alone. The
  static answer is the pinned record itself and allocates nothing; the dynamic
  one allocates a dict, a tuple and one string per captured value.
* ``type_is_tuple`` — the shape test that tells those two answers apart.
* ``route_attr`` — ``route.ends_with_slash``, the slot read that decides
  whether the APPEND_SLASH setting is consulted at all.
* ``path_endswith`` — ``path.endswith("/")``.
* ``append_slash_setting`` — ``get_setting("APPEND_SLASH")``, which the
  reordered condition now reaches only for a pattern that ends in a slash.
  Measured here because the ledger records it as a path that runs BACKWARDS
  with thread count, and a resolve that consulted it unconditionally inherited
  that.
* ``empty_dict`` — the ``{}`` a static resolve returns, and ``result_tuple``
  the pair it returns it in: the two allocations left on the static path.
* ``static`` / ``dynamic`` — the whole method, the registry rows' subjects.

Usage:
    uv run python scripts/bench_router_resolve_bisect.py
    uv run python scripts/bench_router_resolve_bisect.py --threads 1,8,24

Measured peak RSS: 120 MB (one interpreter, one router, no database).
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from hyperdjango._hyperdjango_native import _router_resolve  # noqa: E402

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.conf import get_setting  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.router import Router  # noqa: E402

#: The route table the scaling rows use, so the pieces and the whole are
#: measured against the same trie.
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
    "/api/v1/search",
)


def _handler(request: object) -> None:
    return None


def _build() -> Router:
    router = Router()
    for pattern in PATTERNS:
        router.add("GET", pattern, _handler)
        router.add("POST", pattern, _handler)
    router.finalize()
    return router


_ROUTER = _build()
_STATIC_ROUTE = _ROUTER._route_map["GET /health"]


def make_method_upper(_index: int) -> Callable[[int], None]:
    method = own_str("GET")

    def work(_i: int) -> None:
        method.upper()

    return work


def make_method_isupper(_index: int) -> Callable[[int], None]:
    method = own_str("GET")

    def work(_i: int) -> None:
        if not method.isupper():
            method.upper()

    return work


def make_handle_read(_index: int) -> Callable[[int], None]:
    router = _ROUTER

    def work(_i: int) -> None:
        router._native_handle  # noqa: B018

    return work


class _PlainHolder:
    """A router-shaped holder: an ordinary class with an instance dict."""

    def __init__(self, handle: int) -> None:
        self.handle = handle


@dataclass(slots=True)
class _SlottedHolder:
    """The same field in a slot instead of an instance dict."""

    handle: int


_SHARED_PLAIN = _PlainHolder(_ROUTER._native_handle)
_PINNED_PLAIN = immortal(_PlainHolder(_ROUTER._native_handle))
_SHARED_SLOTTED = _SlottedHolder(_ROUTER._native_handle)


def make_attr_shared_plain(_index: int) -> Callable[[int], None]:
    holder = _SHARED_PLAIN

    def work(_i: int) -> None:
        holder.handle  # noqa: B018

    return work


def make_attr_pinned_plain(_index: int) -> Callable[[int], None]:
    holder = _PINNED_PLAIN

    def work(_i: int) -> None:
        holder.handle  # noqa: B018

    return work


def make_attr_shared_slotted(_index: int) -> Callable[[int], None]:
    holder = _SHARED_SLOTTED

    def work(_i: int) -> None:
        holder.handle  # noqa: B018

    return work


def make_attr_owned_plain(_index: int) -> Callable[[int], None]:
    holder = _PlainHolder(_ROUTER._native_handle)  # this thread's own

    def work(_i: int) -> None:
        holder.handle  # noqa: B018

    return work


def make_method_lookup_shared(_index: int) -> Callable[[int], None]:
    """``router.resolve`` — the bound method every caller reaches for.

    A different path from a data attribute: it never touches the instance's own
    storage, it finds a function on the type and builds a bound method around
    it. Whether THAT parallelises decides whether a caller can reach a shared
    object's method at all, or only one that is pinned.
    """
    router = _ROUTER

    def work(_i: int) -> None:
        router.resolve  # noqa: B018

    return work


def make_method_lookup_owned(_index: int) -> Callable[[int], None]:
    router = _build()  # this thread's own router

    def work(_i: int) -> None:
        router.resolve  # noqa: B018

    return work


class _SelfProbe:
    """One method that reads one attribute — a resolve's first two acts.

    Reached the way a request reaches ``Router.resolve``: through a bound
    method the caller holds, so ``self`` arrives as an argument rather than
    being loaded from a cell. That distinction is the whole reason this probe
    exists beside ``attr_shared_plain``, which loads its subject from a cell
    and therefore measures the load rather than the read.
    """

    def __init__(self, handle: int) -> None:
        self.handle = handle

    def read(self) -> int:
        return self.handle


_SHARED_SELF = _SelfProbe(_ROUTER._native_handle)
_PINNED_SELF = immortal(_SelfProbe(_ROUTER._native_handle))


def make_self_attr_shared(_index: int) -> Callable[[int], None]:
    read = _SHARED_SELF.read  # this thread's own bound method

    def work(_i: int) -> None:
        read()

    return work


def make_self_attr_pinned(_index: int) -> Callable[[int], None]:
    read = _PINNED_SELF.read

    def work(_i: int) -> None:
        read()

    return work


def make_global_read(_index: int) -> Callable[[int], None]:
    """One module global, loaded by name — pinned value, ordinary module dict."""

    def work(_i: int) -> None:
        _router_resolve  # noqa: B018

    return work


def make_native_static(_index: int) -> Callable[[int], None]:
    handle = _ROUTER._native_handle
    method = own_str("GET")
    path = own_str("/health")

    def work(_i: int) -> None:
        _router_resolve(handle, method, path)

    return work


def make_native_dynamic(_index: int) -> Callable[[int], None]:
    handle = _ROUTER._native_handle
    method = own_str("GET")
    path = own_str("/books/4271/reviews/91")

    def work(_i: int) -> None:
        _router_resolve(handle, method, path)

    return work


def make_type_is_tuple(_index: int) -> Callable[[int], None]:
    subject = _STATIC_ROUTE

    def work(_i: int) -> None:
        if type(subject) is not tuple:
            pass

    return work


def make_route_attr(_index: int) -> Callable[[int], None]:
    route = _STATIC_ROUTE

    def work(_i: int) -> None:
        route.ends_with_slash  # noqa: B018

    return work


def make_path_endswith(_index: int) -> Callable[[int], None]:
    path = own_str("/health")

    def work(_i: int) -> None:
        path.endswith("/")

    return work


def make_append_slash_setting(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        get_setting("APPEND_SLASH")

    return work


def make_empty_dict(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        {}  # noqa: B018

    return work


def make_result_tuple(_index: int) -> Callable[[int], None]:
    route = _STATIC_ROUTE

    def work(_i: int) -> None:
        (route, {})  # noqa: B018

    return work


#: The same table, with the ROUTER pinned. A resolve is a method call on this
#: object and reads the native handle off it, and neither of those is a read
#: the interpreter can parallelise while the object is an ordinary one.
_PINNED_ROUTER = immortal(_build())


def make_static_pinned_router(_index: int) -> Callable[[int], None]:
    resolve = _PINNED_ROUTER.resolve
    method = own_str("GET")
    path = own_str("/health")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_dynamic_pinned_router(_index: int) -> Callable[[int], None]:
    resolve = _PINNED_ROUTER.resolve
    method = own_str("GET")
    path = own_str("/books/4271/reviews/91")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_static(_index: int) -> Callable[[int], None]:
    resolve = _ROUTER.resolve
    method = own_str("GET")
    path = own_str("/health")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_dynamic(_index: int) -> Callable[[int], None]:
    resolve = _ROUTER.resolve
    method = own_str("GET")
    path = own_str("/books/4271/reviews/91")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("method_upper", make_method_upper),
    ("method_isupper", make_method_isupper),
    ("handle_read", make_handle_read),
    ("attr_shared_plain", make_attr_shared_plain),
    ("attr_pinned_plain", make_attr_pinned_plain),
    ("attr_shared_slotted", make_attr_shared_slotted),
    ("attr_owned_plain", make_attr_owned_plain),
    ("method_lookup_shared", make_method_lookup_shared),
    ("method_lookup_owned", make_method_lookup_owned),
    ("self_attr_shared", make_self_attr_shared),
    ("self_attr_pinned", make_self_attr_pinned),
    ("global_read", make_global_read),
    ("native_static", make_native_static),
    ("native_dynamic", make_native_dynamic),
    ("type_is_tuple", make_type_is_tuple),
    ("route_attr", make_route_attr),
    ("path_endswith", make_path_endswith),
    ("append_slash_setting", make_append_slash_setting),
    ("empty_dict", make_empty_dict),
    ("result_tuple", make_result_tuple),
    ("static", make_static),
    ("static_pinned_router", make_static_pinned_router),
    ("dynamic", make_dynamic),
    ("dynamic_pinned_router", make_dynamic_pinned_router),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("Route resolve — where the remaining cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    for name, make in SUBJECTS:
        result = measure_scaling(make, threads=threads, seconds=args.seconds)
        print(f"\n{name}")
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            fraction = speedup / control[point.threads]
            print(
                f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} ops/s  "
                f"{1e9 / point.ops_per_sec * point.threads:>8,.0f} ns/op  "
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
