"""The request dispatch reaches nothing every serving thread shares, and answers the same.

# hyper-test: unit

Run: uv run hyper-test dispatch_shared_state

What was wrong
--------------
Four shapes held the per-request dispatch below the machine's no-shared-state
control on the scaling ledger, each a shared object every thread touched:

* **The context a measured thread ran in.** ``HyperApp.handle`` sets and resets
  the per-request log context, a pinned ContextVar. The scaling harness started
  its workers as plain ``threading.Thread``s, and on the free-threaded build
  such a thread starts in a copy of the starter's context — which shares the
  main thread's variable map, holding ``decimal``'s current context and the
  ``warnings`` context, ordinary objects. A ContextVar set/reset rebuilds the
  map's root node and takes and drops a reference on each entry in it, so the
  one log-context set per request read at 13-15 % of control in an inherited
  context and 112-130 % in an empty one; the whole ``handle`` 57-95 % against
  124-142 %. A native worker's thread state is built with no context at all,
  so the row was measuring the harness. The harness now starts every worker in
  an empty context, as the task queue starts its workers.
* **The worker's event loop, found through a shared table.** Every native
  dispatch asked ``_thread_loops_get(get_ident())``: a bound method of a
  module-level dict, an ordinary object, and the builtin ``get_ident``, another.
  The lookup alone read 8-9 % of control; kept in the thread's own native slot
  it reads 98-107 %, and ``run_handler_coro`` went from 54-58 % to 93-102 %.
  The builtins it calls around the eager Task (``get_ident``,
  ``_set_running_loop``, ``_swap_current_task``) are bound once and pinned, and
  the ``_asyncio.Task`` and ``Future`` types a dispatch allocates are pinned
  with the other interpreter types.
* **Names set at run time on per-request callables.** A coroutine takes a
  reference on its function's ``__name__`` and ``__qualname__``; a view built
  from a ``type()``-made class carried that class's ordinary name strings into
  its trampoline, and from there into any ``functools.wraps`` decorator's
  ``async def`` wrapper. The ``as_view`` trampolines and the native handler
  wrappers now pin the strings where they assign them
  (``tests/test_runtime_qualnames_pinned.py`` holds the whole package to it).
* **The application's own Database.** ``HyperApp.db`` built its Database
  lazily and kept it ordinary, while ``set_db``/``get_db`` pin the one they
  install; every query through ``app.db`` reached it as ``self``. The serving
  application's Database is now pinned through the same
  ``Database.pin_process_lifetime``.

What this proves
----------------
The OBJECTS: a harness worker starts in an empty context while the main
thread's has a variable set; the loop a thread gets is the one in its native
slot, one per thread, and the lookup's code names neither the table nor the
bound ``.get``; the builtins the eager step calls and the Task/Future types
are immortal; a view built from a ``type()``-made class, of each of the three
flavours, carries immortal names equal to the class's, and so does a
``functools.wraps`` wrapper around it and the native wrapper around that;
an application's Database is immortal once the application serves, whether it
was built before boot or after, and stays ordinary on one that never serves.

The ANSWERS, which none of this may move: a never-suspending handler returns
its value inside a registered current Task; a suspending one completes; a
handler's exception reaches the caller; a closed loop is replaced by an open
one; ``handle`` returns the same response with the same echoed request id in
an empty context and in an inherited one, and leaves the log context as it
found it.

Measured peak RSS: 148 MB (the run JSON's ``peak_rss_mb``); a handful of
threads, loops, view classes and one application.
"""

import asyncio
import contextvars
import functools
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.scaling.core import run_once  # noqa: E402
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine  # noqa: E402
from hyperdjango.app import HyperApp  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.logging._core import log_context  # noqa: E402
from hyperdjango.native import _coro, _tls_get  # noqa: E402
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.rest import GenericAPIView, ViewSet  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.views import View  # noqa: E402

THREADS = 4

_MARKER: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dispatch_shared_state_marker", default=None
)


def _runtime_name(stem: str) -> str:
    """A class name built at run time, as a generated or registered class has."""
    return "".join([stem, "Generated", "View"])


# ── the harness: a measured worker starts in an empty context ────────────────


def check_harness_workers_start_empty() -> None:
    token = _MARKER.set("main thread's value")
    seen: list[int] = [-1] * THREADS
    marker_seen: list[str | None] = ["unset"] * THREADS

    def make_work(index: int):
        seen[index] = len(contextvars.copy_context())
        marker_seen[index] = _MARKER.get()

        def work(_i: int) -> None:
            return None

        return work

    try:
        run_once(make_work, THREADS, 0.01)
    finally:
        _MARKER.reset(token)
    check(
        "every harness worker starts in an empty context",
        seen == [0] * THREADS,
        f"variables seen per worker: {seen} (the main thread had "
        f"{len(contextvars.copy_context()) + 1} while the workers started)",
    )
    check(
        "so the main thread's variables do not reach a worker",
        marker_seen == [None] * THREADS,
        repr(marker_seen),
    )


# ── the coroutine driver: the loop is the thread's own ───────────────────────


def check_loop_is_in_the_threads_slot() -> None:
    _coro.close_all_thread_loops()
    loops: dict[int, int] = {}
    in_slot: dict[int, bool] = {}
    lock = threading.Lock()
    barrier = threading.Barrier(THREADS)

    def run(index: int) -> None:
        first = _coro.get_thread_event_loop()
        barrier.wait()
        second = _coro.get_thread_event_loop()
        with lock:
            loops[index] = id(first) if first is second else -1
            in_slot[index] = _tls_get(_coro._LOOP_SLOT) is first

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        "a thread asking twice gets the same loop",
        -1 not in loops.values(),
        repr(loops),
    )
    check(
        f"{THREADS} live threads hold {THREADS} distinct loops",
        len(set(loops.values())) == THREADS,
        repr(loops),
    )
    check(
        "each thread's loop is the one in its native slot",
        all(in_slot.values()) and len(in_slot) == THREADS,
        repr(in_slot),
    )
    _coro.close_all_thread_loops()


def check_lookup_reads_no_shared_table() -> None:
    names = set(_coro.get_thread_event_loop.__code__.co_names)
    check(
        "the per-dispatch lookup reads the thread slot",
        {"_tls_get", "_LOOP_SLOT"} <= names,
        repr(sorted(names)),
    )
    check(
        "and names neither the loop table nor a bound method of it",
        not names & {"_thread_loops", "_thread_loops_get", "get_ident"},
        repr(sorted(names)),
    )
    step = set(_coro.run_coro_on_loop.__code__.co_names)
    check(
        "the eager step reaches its builtins through pinned module names",
        {"_get_ident", "_set_running_loop"} <= step
        and not step & {"events", "tasks", "get_ident"},
        repr(sorted(step)),
    )


def check_driver_objects_are_immortal() -> None:
    for label, obj in (
        ("_get_ident", _coro._get_ident),
        ("_set_running_loop", _coro._set_running_loop),
        ("_swap_current_task", _coro._swap_current_task),
        ("asyncio.Task", asyncio.Task),
        ("asyncio.Future", asyncio.Future),
    ):
        check(f"{label} is immortal", is_immortal(obj))


async def _returns_current_task_flag() -> bool:
    return asyncio.current_task() is not None


async def _suspends_then_returns() -> str:
    await asyncio.sleep(0)
    return "resumed"


class _HandlerFailure(Exception):
    pass


async def _raises() -> None:
    raise _HandlerFailure("from the handler")


def check_driver_answers() -> None:
    _coro.close_all_thread_loops()
    check(
        "a never-suspending handler runs inside a registered Task",
        _coro.run_handler_coro(_returns_current_task_flag()) is True,
    )
    check(
        "a suspending handler completes on the thread's loop",
        _coro.run_handler_coro(_suspends_then_returns()) == "resumed",
    )
    raised = None
    try:
        _coro.run_handler_coro(_raises())
    except _HandlerFailure as exc:
        raised = str(exc)
    check(
        "a handler's exception reaches the caller",
        raised == "from the handler",
        repr(raised),
    )
    before = _coro.get_thread_event_loop()
    _coro.close_all_thread_loops()
    after = _coro.get_thread_event_loop()
    check(
        "after shutdown closes it, the thread gets a new open loop",
        before.is_closed() and not after.is_closed() and after is not before,
    )
    check(
        "and the new loop is registered for the next shutdown",
        any(loop is after for loop in _coro._thread_loops.values()),
    )
    _coro.close_all_thread_loops()


# ── names set at run time are pinned ─────────────────────────────────────────


async def _get(self, request, **kwargs):
    return Response.text("ok")


async def _list(self, request, **kwargs):
    return Response.text("ok")


def _names_pinned(label: str, view, cls: type) -> None:
    check(
        f"{label}: the view keeps the class's names",
        view.__name__ == cls.__name__ and view.__qualname__ == cls.__qualname__,
        f"{view.__name__!r} / {view.__qualname__!r}",
    )
    check(
        f"{label}: both name strings are immortal",
        is_immortal(view.__name__) and is_immortal(view.__qualname__),
    )


def check_view_names_are_pinned() -> None:
    cls = type(_runtime_name("Plain"), (View,), {"get": _get, "__module__": __name__})
    check(
        "the fixture's class name is an ordinary string (the case under test)",
        not is_immortal(type(_runtime_name("Probe"), (View,), {}).__qualname__),
    )
    _names_pinned("View.as_view", cls.as_view(), cls)
    viewset = type(
        _runtime_name("Set"), (ViewSet,), {"list": _list, "__module__": __name__}
    )
    _names_pinned("ViewSet.as_view", viewset.as_view(actions={"get": "list"}), viewset)
    api = type(
        _runtime_name("Api"), (GenericAPIView,), {"get": _get, "__module__": __name__}
    )
    _names_pinned("GenericAPIView.as_view", api.as_view(), api)


def check_wrapped_names_are_pinned() -> None:
    cls = type(_runtime_name("Wrapped"), (View,), {"get": _get, "__module__": __name__})
    view = cls.as_view()

    def decorate(func):
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            return await func(request, *args, **kwargs)

        return wrapper

    wrapped = decorate(view)
    check(
        "a functools.wraps async wrapper around the view carries immortal names",
        is_immortal(wrapped.__name__) and is_immortal(wrapped.__qualname__),
        f"{wrapped.__name__!r} / {wrapped.__qualname__!r}",
    )
    native = HyperApp._wrap_async_for_zig(wrapped)
    check(
        "the native wrapper around it keeps the name, immortal",
        native.__name__ == cls.__name__ and is_immortal(native.__name__),
        repr(native.__name__),
    )


# ── handle: the same answer in either context ────────────────────────────────


async def _static(request):
    return Response.text("ok")


async def _passthrough(request, call_next):
    return await call_next(request)


def _app() -> HyperApp:
    app = HyperApp(title="dispatch-shared-state")
    app.use(_passthrough)
    app.get("/books")(_static)
    return app


def _request() -> Request:
    return Request(
        method="GET",
        path="/books",
        headers=CaseInsensitiveDict._adopt_lowercased(
            {"host": "example.test", "x-request-id": "req-123"}
        ),
        query_string="",
        body=b"",
        path_params={},
    )


def check_handle_answers_alike_in_either_context() -> None:
    app = _app()
    token = _MARKER.set("main thread's value")
    inherited = contextvars.copy_context()
    _MARKER.reset(token)
    answers: dict[str, tuple[int, bytes, str | None, object]] = {}
    for label, ctx in (("empty", contextvars.Context()), ("inherited", inherited)):

        def run() -> None:
            response = drive_ready_coroutine(app.handle(_request()))
            answers[label] = (
                response.status,
                response.body,
                response.headers.get("x-request-id"),
                log_context.get(),
            )

        ctx.run(run)
    for label, (status, body, request_id, after) in answers.items():
        check(
            f"handle in an {label} context answers 200 'ok'",
            status == 200 and body == b"ok",
            f"{status} {body!r}",
        )
        check(
            f"handle in an {label} context echoes the inbound request id",
            request_id == "req-123",
            repr(request_id),
        )
        check(
            f"handle in an {label} context leaves the log context as it found it",
            after is None,
            repr(after),
        )


# ── app.db: the serving application's Database is pinned ─────────────────────

#: Never connected: building a Database and pinning it opens nothing.
_UNCONNECTED_URL = "postgresql://localhost/hd_dispatch_shared_state_unconnected"


def _db_app() -> HyperApp:
    return HyperApp(
        title="dispatch-shared-state-db",
        database=_UNCONNECTED_URL,
    )


def check_app_db_is_pinned_once_serving() -> None:
    before_boot = _db_app()
    early = before_boot.db
    check(
        "a Database an application built and never served through stays ordinary",
        not is_immortal(early),
        "a test that builds an application and drops it must free its Database",
    )
    before_boot._prepare_for_service()
    check(
        "the Database built before boot is the one served, and is immortal",
        before_boot.db is early and is_immortal(early),
    )

    after_boot = _db_app()
    after_boot._prepare_for_service()
    late = after_boot.db
    check(
        "a Database built after the application began serving is immortal",
        is_immortal(late) and after_boot.db is late,
    )


def main() -> bool:
    print("=" * 70)
    print("Request dispatch: nothing shared on the path; answers unchanged")
    print("=" * 70)
    check_harness_workers_start_empty()
    check_loop_is_in_the_threads_slot()
    check_lookup_reads_no_shared_table()
    check_driver_objects_are_immortal()
    check_driver_answers()
    check_view_names_are_pinned()
    check_wrapped_names_are_pinned()
    check_handle_answers_alike_in_either_context()
    check_app_db_is_pinned_once_serving()
    return finish()


if __name__ == "__main__":
    run_main(main)
