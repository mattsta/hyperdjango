#!/usr/bin/env python3
"""Bisect the whole-application dispatch and the native coroutine driver at width.

Run: uv run python scripts/bench_dispatch_scale_bisect.py > logs/dispatch_bisect.log 2>&1

``app_dispatch_static`` (``HyperApp.handle`` through one middleware and the
router to a static handler) and ``coro_dispatch`` (``run_handler_coro`` on a
never-suspending coroutine) are the two rows every native request pays. This
harness takes each apart into the slices named below and measures every slice
at one and eight threads against the same run's no-shared-state control, so
the slice whose fraction of control drops is the one holding the shared touch.

Slices of ``HyperApp.handle``, innermost first:

``bare_handler``     the registered handler coroutine alone.
``dispatch``         ``app._dispatch`` — router resolve, DI check, coerce.
``guarded``          ``app._guarded_dispatch`` — the exception boundary on top.
``chain``            ``app._cached_handler`` — the composed middleware chain.
``handle``           ``app.handle`` — the whole row.
``handle_body``      ``handle``'s body copied into a module function, so a
                     difference from ``handle`` is the method, not its body.
``no_log_ctx``       that body without the log-context set/reset.
``no_request_id``    that body with the request id taken as a constant.
``no_app_store``     that body without the ``request.app`` store.

Slices of ``run_handler_coro``:

``coro_run``         the row itself.
``coro_loop_lookup`` ``get_thread_event_loop()`` alone.
``coro_task``        the eager ``Task`` around a ready coroutine on the
                     thread's loop, the running-loop slot installed around it.

``coro_task_named`` is the same step with a task name given, which skips the
interpreter's process-wide task-name counter; ``coroutine_only`` builds and
drives the handler coroutine with no Task at all.

``*_inherited`` / ``*_fresh`` run a slice inside a copy of the main thread's
context or inside an empty one. Direction only: one run, one host, fractions
of the SAME run's control.
"""

import contextvars
import sys
from asyncio import Task, events
from collections.abc import Callable
from pathlib import Path
from threading import get_ident

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.scaling.core import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)
from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_str,
)
from benchmarks.scaling.workloads.http import (  # noqa: E402
    _DISPATCH_APP,
    _DISPATCH_HEADERS,
    _static_handler,
)
from hyperdjango.app import (  # noqa: E402
    _request_log_context,
    _resolve_request_id,
)
from hyperdjango.logging._core import log_context  # noqa: E402
from hyperdjango.native._coro import (  # noqa: E402
    close_all_thread_loops,
    get_thread_event_loop,
    run_handler_coro,
)
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.standalone_middleware import is_cors_preflight  # noqa: E402

THREADS = (1, 8)
SECONDS = 0.25
REPEATS = 5

_run = drive_ready_coroutine
_APP = _DISPATCH_APP


def _request() -> Request:
    return Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(_DISPATCH_HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )


#: The main thread's context as it stands once the application is built — what
#: a thread started without ``context=`` would inherit.
_MAIN_CONTEXT = contextvars.copy_context()

# The chain is composed by the first request; compose it before any slice
# reads it, as a serving application's first request would.
_run(_APP.handle(_request()))


async def _handle_body(app, request):
    handler = app._cached_handler
    request.app = app
    request_id = _resolve_request_id(request)
    request.request_id = request_id
    token = log_context.set(_request_log_context(request_id))
    try:
        response = await handler(request)
    finally:
        log_context.reset(token)
    response.headers.setdefault("x-request-id", request_id)
    return response


async def _handle_no_log_ctx(app, request):
    handler = app._cached_handler
    request.app = app
    request_id = _resolve_request_id(request)
    request.request_id = request_id
    response = await handler(request)
    response.headers.setdefault("x-request-id", request_id)
    return response


async def _handle_no_request_id(app, request, request_id):
    handler = app._cached_handler
    request.app = app
    request.request_id = request_id
    token = log_context.set(_request_log_context(request_id))
    try:
        response = await handler(request)
    finally:
        log_context.reset(token)
    response.headers.setdefault("x-request-id", request_id)
    return response


async def _handle_no_app_store(app, request):
    handler = app._cached_handler
    request_id = _resolve_request_id(request)
    request.request_id = request_id
    token = log_context.set(_request_log_context(request_id))
    try:
        response = await handler(request)
    finally:
        log_context.reset(token)
    response.headers.setdefault("x-request-id", request_id)
    return response


def make_bare_handler(_index: int) -> Callable[[int], None]:
    request = _request()
    handler = _static_handler

    def work(_i: int) -> None:
        _run(handler(request))

    return work


def make_dispatch(_index: int) -> Callable[[int], None]:
    request = _request()
    dispatch = _APP._dispatch

    def work(_i: int) -> None:
        _run(dispatch(request))

    return work


def make_guarded(_index: int) -> Callable[[int], None]:
    request = _request()
    guarded = _APP._guarded_dispatch

    def work(_i: int) -> None:
        _run(guarded(request))

    return work


def make_chain(_index: int) -> Callable[[int], None]:
    request = _request()
    chain = _APP._cached_handler

    def work(_i: int) -> None:
        _run(chain(request))

    return work


def make_handle(_index: int) -> Callable[[int], None]:
    request = _request()
    app = _APP

    def work(_i: int) -> None:
        _run(app.handle(request))

    return work


def _body_variant(body) -> Callable[[int], Callable[[int], None]]:
    def make(_index: int) -> Callable[[int], None]:
        request = _request()
        app = _APP
        # Rebound here so the work closure's cell is this thread's own: a cell
        # of the enclosing call would be one cell every thread reads.
        own_body = body

        def work(_i: int) -> None:
            _run(own_body(app, request))

        return work

    return make


def make_no_request_id(_index: int) -> Callable[[int], None]:
    request = _request()
    app = _APP
    rid = own_str("0123456789abcdef0123456789abcdef")

    def work(_i: int) -> None:
        _run(_handle_no_request_id(app, request, rid))

    return work


def make_mint(_index: int) -> Callable[[int], None]:
    request = _request()
    mint = _resolve_request_id

    def work(_i: int) -> None:
        mint(request)

    return work


def make_log_ctx(_index: int) -> Callable[[int], None]:
    rid = own_str("0123456789abcdef0123456789abcdef")
    var = log_context
    build = _request_log_context

    def work(_i: int) -> None:
        var.reset(var.set(build(rid)))

    return work


def _in_context(fresh: bool, make):
    """Run a slice's work inside a context the thread builds for itself.

    ``fresh`` is an empty ``Context`` — what a native worker thread has, since
    its thread state starts with none; otherwise a copy of the main thread's
    context, which on the free-threaded build is what a ``threading.Thread``
    started without ``context=`` runs in. Both arms pay the same
    ``Context.run`` per call, so their difference is what the context holds.
    """

    def make_in(_index: int) -> Callable[[int], None]:
        inner = make(_index)
        ctx = contextvars.Context() if fresh else _MAIN_CONTEXT.copy()
        run = ctx.run

        def work(i: int) -> None:
            run(inner, i)

        return work

    return make_in


def make_app_store(_index: int) -> Callable[[int], None]:
    request = _request()
    app = _APP

    def work(_i: int) -> None:
        request.app = app

    return work


def make_preflight(_index: int) -> Callable[[int], None]:
    request = _request()
    test = is_cors_preflight

    def work(_i: int) -> None:
        test(request)

    return work


async def _ready() -> int:
    return 1


def make_coro_run(_index: int) -> Callable[[int], None]:
    run = run_handler_coro
    handler = _ready

    def work(_i: int) -> None:
        run(handler())

    return work


def make_coro_loop_lookup(_index: int) -> Callable[[int], None]:
    lookup = get_thread_event_loop

    def work(_i: int) -> None:
        lookup()

    return work


def make_coro_task(_index: int) -> Callable[[int], None]:
    loop = get_thread_event_loop()
    handler = _ready
    set_running = events._set_running_loop

    def work(_i: int) -> None:
        set_running(loop)
        loop._thread_id = get_ident()
        try:
            task = Task(handler(), loop=loop, eager_start=True)
        finally:
            loop._thread_id = None
            set_running(None)
        task.result()

    return work


def make_coro_task_named(_index: int) -> Callable[[int], None]:
    loop = get_thread_event_loop()
    handler = _ready
    set_running = events._set_running_loop
    name = "request"

    def work(_i: int) -> None:
        set_running(loop)
        loop._thread_id = get_ident()
        try:
            task = Task(handler(), loop=loop, eager_start=True, name=name)
        finally:
            loop._thread_id = None
            set_running(None)
        task.result()

    return work


def make_coroutine_only(_index: int) -> Callable[[int], None]:
    handler = _ready

    def work(_i: int) -> None:
        _run(handler())

    return work


def _fraction(result: ScalingResult, control: ScalingResult, threads: int) -> float:
    base = control.speedup_at(threads)
    return result.speedup_at(threads) / base if base > 0 else 0.0


def _report(label: str, result: ScalingResult, control: ScalingResult) -> None:
    one = result.baseline
    print(
        f"{label:<32} 1t {one / 1e6:7.3f} M/s   8t {result.speedup_at(8):5.2f}x   "
        f"{_fraction(result, control, 8) * 100:6.1f} % of control",
        flush=True,
    )


def _measure(label: str, make) -> None:
    control = measure_control(THREADS, SECONDS)
    result = measure_scaling(make, THREADS, SECONDS, label=label, repeats=REPEATS)
    _report(label, result, control)


def main() -> None:
    selected = set(sys.argv[1:])

    def want(name: str) -> bool:
        return not selected or name in selected

    unpinned: list[tuple[str, Callable]] = [
        ("bare_handler", make_bare_handler),
        ("dispatch", make_dispatch),
        ("guarded", make_guarded),
        ("chain", make_chain),
        ("handle", make_handle),
        ("handle_body", _body_variant(_handle_body)),
        ("no_log_ctx", _body_variant(_handle_no_log_ctx)),
        ("no_request_id", make_no_request_id),
        ("no_app_store", _body_variant(_handle_no_app_store)),
        ("mint", make_mint),
        ("log_ctx", make_log_ctx),
        ("log_ctx_inherited", _in_context(False, make_log_ctx)),
        ("log_ctx_fresh", _in_context(True, make_log_ctx)),
        ("handle_inherited", _in_context(False, make_handle)),
        ("handle_fresh", _in_context(True, make_handle)),
        ("app_store", make_app_store),
        ("preflight", make_preflight),
        ("coro_run", make_coro_run),
        ("coro_loop_lookup", make_coro_loop_lookup),
        ("coro_task", make_coro_task),
        ("coro_task_named", make_coro_task_named),
        ("coroutine_only", make_coroutine_only),
    ]
    for name, make in unpinned:
        if want(name):
            _measure(name, make)

    close_all_thread_loops()


if __name__ == "__main__":
    main()
