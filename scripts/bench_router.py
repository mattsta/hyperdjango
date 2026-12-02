#!/usr/bin/env python3
"""
Benchmark: Native radix trie router vs Python regex router.

Route resolution for static routes, dynamic routes with one to three
parameters, and a miss. Every row is the median of three runs, each sized from
a calibration burst to reach the Stability Rule's five-second floor, with the
jitter printed beside it.

Run: uv run python scripts/bench_router.py
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _stability import Measurement, Stability, measure, report  # noqa: E402

from hyperdjango.router import Router  # noqa: E402

#: Resolving a route is hundreds of nanoseconds, so the five-second floor is
#: tens of millions of iterations. The cap bounds that; the rule's
#: million-operation clause admits the result when the cap binds.
RULE = Stability(max_ops=20_000_000)


@dataclass(frozen=True, slots=True)
class RouteCase:
    """One resolution the benchmark measures."""

    label: str
    method: str
    path: str


CASES: tuple[RouteCase, ...] = (
    RouteCase("Static route", "GET", "/api/v1/resource5"),
    RouteCase("Dynamic 1 param (/users/42)", "GET", "/users/42"),
    RouteCase("Dynamic 2 params", "GET", "/users/42/posts/7"),
    RouteCase("Dynamic 3 params", "GET", "/orgs/acme/teams/eng/members/alice"),
    RouteCase("Miss (no match)", "GET", "/nonexistent/path/here"),
)


def build_router() -> tuple[Router, bool]:
    """The route table every case resolves against."""
    router = Router()

    def handler():
        pass

    for i in range(20):
        router.add("GET", f"/api/v1/resource{i}", handler)

    router.add("GET", "/users/{id:int}", handler)
    router.add("GET", "/users/{id:int}/posts/{post_id:int}", handler)
    router.add("GET", "/products/{slug:str}", handler)
    router.add("GET", "/files/{path:path}", handler)
    router.add("POST", "/users/{id:int}/comments", handler)
    router.add("PUT", "/users/{id:int}", handler)
    router.add("DELETE", "/users/{id:int}", handler)
    router.add("GET", "/orgs/{org}/teams/{team}/members/{member}", handler)

    using_native = router._native_handle is not None

    # Optimize router: compress paths, sort children (like app.run() does)
    router.finalize()
    return router, using_native


def check_resolutions(router: Router) -> None:
    """Every case resolves to what it claims before any of them is timed.

    A benchmark of a router that is silently missing every route measures the
    miss path and calls it a hit.
    """
    route, params = router.resolve("GET", "/users/42")
    assert route is not None and params.get("id") == 42
    route, params = router.resolve("GET", "/users/42/posts/7")
    assert route is not None and params.get("id") == 42 and params.get("post_id") == 7
    route, _ = router.resolve("GET", "/orgs/acme/teams/eng/members/alice")
    assert route is not None
    route, _ = router.resolve("GET", "/api/v1/resource5")
    assert route is not None
    route, _ = router.resolve("GET", "/nonexistent/path/here")
    assert route is None


def _resolver(router: Router, method: str, path: str) -> Callable[[], object]:
    """A no-argument call of one resolution, for the timing loop."""

    def resolve() -> object:
        return router.resolve(method, path)

    return resolve


def bench_router() -> list[Measurement]:
    router, using_native = build_router()
    check_resolutions(router)

    print(f"Router: {'Native radix trie (Zig)' if using_native else 'Python regex'}")
    print(
        f"Stability Rule: median of {RULE.runs} runs, each sized for "
        f"{RULE.min_seconds:.0f}s (capped at {RULE.max_ops:,} ops)"
    )
    print("=" * 110)

    # One closure per case, built before timing: every figure carries the same
    # one Python frame, so the cases compare with each other.
    measurements = [
        measure(case.label, _resolver(router, case.method, case.path), RULE)
        for case in CASES
    ]
    print(report(measurements))
    return measurements


if __name__ == "__main__":
    bench_router()
