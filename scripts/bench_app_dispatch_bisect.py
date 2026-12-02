#!/usr/bin/env python3
"""Where an application's per-request dispatch cost sits, arm by arm.

``benchmarks/scaling``'s ``app_dispatch_static`` row says what
``HyperApp.handle`` reaches across twenty-four threads. When it sits short of
the machine's own control, this program says WHICH part of the path is holding
it there — every arm measured in the SAME process against the SAME control, so
a loaded host moves all of them together instead of moving the answer.

The four whole-dispatch arms are the ladder the conclusion rests on:

* ``dispatch_unpinned`` — an application that never settled: unfinalised
  routers, nothing pinned, the shape everything served over ASGI or the
  TestClient had before.
* ``dispatch_finalized`` — the route tables finalised (and so the routers
  pinned) and nothing else.
* ``dispatch_pinned`` — the application brought up through its own startup:
  routers finalised, application and its tables pinned, chain cells pinned.
* ``dispatch_owned`` — each thread dispatching through its OWN application.
  Nothing is shared, so this is the ceiling any amount of pinning can reach;
  an arm that matches it has nothing shared left on its path.

The constituent arms cut the same path into the reads it is made of: the
attribute read off the application (shared against pinned), the composed
middleware chain called with shared cells against pinned ones, and the fixed
per-request work in ``handle`` that no pin can touch — the request id, the log
context, the preflight question, the response coercion and the header
``setdefault``.

Usage:
    uv run python scripts/bench_app_dispatch_bisect.py
    uv run python scripts/bench_app_dispatch_bisect.py --threads 1,8,24

Measured peak RSS: 210 MB (one interpreter per run, one application per arm
plus one per thread for the owned arm, no database).
"""

import argparse
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.app import (  # noqa: E402
    HyperApp,
    _pin_handler_chain,
    _request_log_context,
    _resolve_request_id,
    coerce_response,
)
from hyperdjango.immortal import immortal, is_immortal  # noqa: E402
from hyperdjango.logging._core import log_context  # noqa: E402
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.standalone_middleware import (  # noqa: E402
    MiddlewareStack,
    is_cors_preflight,
)

#: Long enough for the settings validator, so `_startup` reaches the part of
#: itself these arms are about. A benchmark constant, not a secret.
BENCH_SECRET_KEY = "app-dispatch-bisect-key-not-a-secret-value"

PATTERNS: tuple[str, ...] = (
    "/",
    "/books",
    "/books/{id:int}",
    "/books/{id:int}/reviews",
    "/authors/{slug}",
)

HEADERS: dict[str, str] = {
    "host": "example.test",
    "user-agent": "hyper-bench/1.0",
    "accept": "application/json",
}


async def _handler(request: Request, **kwargs: object) -> Response:
    return Response.text("ok")


async def _passthrough(request: Request, call_next):
    return await call_next(request)


def _resolve(coro) -> object:
    """Drive a dispatch coroutine that never suspends to its return value."""
    try:
        coro.send(None)
    except StopIteration as finished:
        return finished.value
    coro.close()
    raise RuntimeError(
        "the dispatch suspended: this harness measures the synchronous "
        "dispatch path and cannot time a coroutine that yields"
    )


def build_app(*, prepared: bool, finalized: bool) -> HyperApp:
    """An application in one of the three settled states the arms compare."""
    app = HyperApp(title="bisect", secret_key=BENCH_SECRET_KEY)
    app.use(_passthrough)
    for pattern in PATTERNS:
        app.get(pattern)(_handler)
    if prepared:
        _resolve(app.startup())
    elif finalized:
        # The route tables settled and nothing else: the flag is set by hand so
        # the first `handle` does not go on to pin the application too.
        app.router.finalize()
        app._prepared_for_service = True
    else:
        # Neither: the flag is set so the first `handle` settles nothing at all.
        app._prepared_for_service = True
    return app


_UNPINNED_APP = build_app(prepared=False, finalized=False)
_FINALIZED_APP = build_app(prepared=False, finalized=True)
_PINNED_APP = build_app(prepared=True, finalized=True)


def _request() -> Request:
    return Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )


# ── The whole dispatch ────────────────────────────────────────────────────────


def make_dispatch_unpinned(_index: int) -> Callable[[int], None]:
    app = _UNPINNED_APP
    request = _request()

    def work(_i: int) -> None:
        _resolve(app.handle(request))

    return work


def make_dispatch_finalized(_index: int) -> Callable[[int], None]:
    app = _FINALIZED_APP
    request = _request()

    def work(_i: int) -> None:
        _resolve(app.handle(request))

    return work


def make_dispatch_pinned(_index: int) -> Callable[[int], None]:
    app = _PINNED_APP
    request = _request()

    def work(_i: int) -> None:
        _resolve(app.handle(request))

    return work


def make_dispatch_owned(_index: int) -> Callable[[int], None]:
    """This thread's own application: the ceiling, nothing shared at all."""
    app = build_app(prepared=True, finalized=True)
    request = _request()

    def work(_i: int) -> None:
        _resolve(app.handle(request))

    return work


# ── The reads the dispatch is made of ─────────────────────────────────────────


def make_app_attr_unpinned(_index: int) -> Callable[[int], None]:
    app = _UNPINNED_APP

    def work(_i: int) -> None:
        app.router  # noqa: B018

    return work


def make_app_attr_pinned(_index: int) -> Callable[[int], None]:
    app = _PINNED_APP

    def work(_i: int) -> None:
        app.router  # noqa: B018

    return work


def make_app_attr_pinned_scalar(_index: int) -> Callable[[int], None]:
    """A pinned SCALAR off the pinned application, beside the pinned record.

    Here to tell two things apart that read identically at the call site: the
    receiver's own reference count, and the value's. Both are pinned in this
    arm, so what is left is the attribute machinery itself.
    """
    app = _PINNED_APP

    def work(_i: int) -> None:
        app.max_body_size  # noqa: B018

    return work


def make_app_attr_pinned_middleware(_index: int) -> Callable[[int], None]:
    app = _PINNED_APP

    def work(_i: int) -> None:
        app._middleware  # noqa: B018

    return work


def make_app_attr_pinned_title(_index: int) -> Callable[[int], None]:
    app = _PINNED_APP

    def work(_i: int) -> None:
        app.title  # noqa: B018

    return work


def make_app_attr_owned_router(_index: int) -> Callable[[int], None]:
    """``app.router`` off THIS thread's own application, pinned the same way."""
    app = build_app(prepared=True, finalized=True)

    def work(_i: int) -> None:
        app.router  # noqa: B018

    return work


class _Holder:
    """One pinned object holding one attribute, to split the name from the value.

    ``app.router`` and ``app._middleware`` are the same instruction over the
    same pinned receiver and read wildly differently, so the two halves have to
    be separable: this holder reads the SAME values off a receiver that has
    nothing else on it.
    """

    def __init__(self, value: object) -> None:
        self.value = value


_HOLDER_ROUTER = immortal(_Holder(_PINNED_APP.router))
_HOLDER_STACK = immortal(_Holder(_PINNED_APP._middleware))


def make_holder_router(_index: int) -> Callable[[int], None]:
    holder = _HOLDER_ROUTER

    def work(_i: int) -> None:
        holder.value  # noqa: B018

    return work


def make_holder_stack(_index: int) -> Callable[[int], None]:
    holder = _HOLDER_STACK

    def work(_i: int) -> None:
        holder.value  # noqa: B018

    return work


def make_cached_handler_unpinned(_index: int) -> Callable[[int], None]:
    app = _UNPINNED_APP

    def work(_i: int) -> None:
        app._cached_handler  # noqa: B018

    return work


def make_cached_handler_pinned(_index: int) -> Callable[[int], None]:
    app = _PINNED_APP

    def work(_i: int) -> None:
        app._cached_handler  # noqa: B018

    return work


def _two_link_chain(*, pinned: bool):
    """A two-link chain over a fresh leaf.

    Every function in it is built here rather than read from module scope, so
    the pinned arm and the shared arm have no object in common: pinning the
    chain reaches the leaf through a cell, and a shared leaf would leave the
    "shared" arm measuring a pinned one.
    """

    async def outer(request: Request, call_next):
        return await call_next(request)

    async def inner(request: Request, call_next):
        return await call_next(request)

    async def leaf(request: Request) -> Response:
        return Response.text("ok")

    stack = MiddlewareStack()
    stack.add(outer)
    stack.add(inner)
    chain = stack.wrap(leaf)
    return _pin_handler_chain(chain) if pinned else chain


_CHAIN_SHARED = _two_link_chain(pinned=False)
_CHAIN_PINNED = _two_link_chain(pinned=True)


def make_chain_shared_cells(_index: int) -> Callable[[int], None]:
    chain = _CHAIN_SHARED
    request = _request()

    def work(_i: int) -> None:
        _resolve(chain(request))

    return work


def make_chain_pinned_cells(_index: int) -> Callable[[int], None]:
    chain = _CHAIN_PINNED
    request = _request()

    def work(_i: int) -> None:
        _resolve(chain(request))

    return work


def make_router_resolve_pinned(_index: int) -> Callable[[int], None]:
    resolve = _PINNED_APP.router.resolve
    method = own_str("GET")
    path = own_str("/books")

    def work(_i: int) -> None:
        resolve(method, path)

    return work


def make_request_id(_index: int) -> Callable[[int], None]:
    request = _request()

    def work(_i: int) -> None:
        _resolve_request_id(request)

    return work


def make_request_id_inbound(_index: int) -> Callable[[int], None]:
    """The same call on a request that ARRIVED with a usable correlation id.

    The adopt path returns without minting, so the difference between this arm
    and ``request_id`` is the mint and nothing else.
    """
    headers = dict(HEADERS)
    headers["x-request-id"] = own_str("0123456789abcdef0123456789abcdef")
    request = Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(headers),
        query_string="",
        body=b"",
        path_params={},
    )

    def work(_i: int) -> None:
        _resolve_request_id(request)

    return work


def make_uuid4_hex(_index: int) -> Callable[[int], None]:
    """``uuid.uuid4().hex`` alone — what a request that mints its own id pays."""

    def work(_i: int) -> None:
        uuid.uuid4().hex  # noqa: B018

    return work


def make_log_context(_index: int) -> Callable[[int], None]:
    request_id = own_str("0123456789abcdef0123456789abcdef")

    def work(_i: int) -> None:
        token = log_context.set(_request_log_context(request_id))
        log_context.reset(token)

    return work


def make_cors_preflight_question(_index: int) -> Callable[[int], None]:
    request = _request()

    def work(_i: int) -> None:
        is_cors_preflight(request)

    return work


def make_coerce_response(_index: int) -> Callable[[int], None]:
    response = Response.text("ok")

    def work(_i: int) -> None:
        coerce_response(response)

    return work


def make_header_setdefault(_index: int) -> Callable[[int], None]:
    response = Response.text("ok")
    headers = response.headers
    request_id = own_str("0123456789abcdef0123456789abcdef")

    def work(_i: int) -> None:
        headers.setdefault("x-request-id", request_id)

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("dispatch_unpinned", make_dispatch_unpinned),
    ("dispatch_finalized", make_dispatch_finalized),
    ("dispatch_pinned", make_dispatch_pinned),
    ("dispatch_owned", make_dispatch_owned),
    ("app_attr_unpinned", make_app_attr_unpinned),
    ("app_attr_pinned", make_app_attr_pinned),
    ("app_attr_pinned_scalar", make_app_attr_pinned_scalar),
    ("app_attr_pinned_middleware", make_app_attr_pinned_middleware),
    ("app_attr_pinned_title", make_app_attr_pinned_title),
    ("app_attr_owned_router", make_app_attr_owned_router),
    ("holder_router", make_holder_router),
    ("holder_stack", make_holder_stack),
    ("cached_handler_unpinned", make_cached_handler_unpinned),
    ("cached_handler_pinned", make_cached_handler_pinned),
    ("chain_shared_cells", make_chain_shared_cells),
    ("chain_pinned_cells", make_chain_pinned_cells),
    ("router_resolve_pinned", make_router_resolve_pinned),
    ("request_id", make_request_id),
    ("request_id_inbound", make_request_id_inbound),
    ("uuid4_hex", make_uuid4_hex),
    ("log_context", make_log_context),
    ("cors_preflight_question", make_cors_preflight_question),
    ("coerce_response", make_coerce_response),
    ("header_setdefault", make_header_setdefault),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())
    only = frozenset(args.only)

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("Application dispatch — where the remaining cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    # What each arm's subject actually is, so a surprising row can be read
    # against the state it was measured in rather than against an assumption.
    for label, app in (("unpinned", _UNPINNED_APP), ("pinned", _PINNED_APP)):
        print(
            f"  {label} app: app={is_immortal(app)} "
            f"router={is_immortal(app.router)} "
            f"stack={is_immortal(app._middleware)} "
            f"chain={is_immortal(app._cached_handler)} "
            f"max_body_size={is_immortal(app.max_body_size)}"
        )
    for name, make in SUBJECTS:
        if only and name not in only:
            continue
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
