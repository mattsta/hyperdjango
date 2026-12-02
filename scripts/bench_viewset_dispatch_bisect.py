#!/usr/bin/env python3
"""Where the REST dispatch path's remaining thread-scaling cost sits.

``benchmarks/scaling``'s ``rest_viewset_dispatch`` row says what the callable
``ViewSet.as_view()`` returns reaches across twenty-four threads. When that row
sits short of the machine's own control, this program says WHICH part of the
dispatch is holding it there, by measuring the same path cut into the pieces it
is made of and each piece against the same control:

* ``instantiate`` — ``cls(**initkwargs)`` alone, the per-request view object.
* ``instance_writes`` — the same object plus the five attributes a dispatch
  writes onto it, and the row that was read wrong for a while. It measured 9 %
  of control where ``instantiate`` measured 103 %, which was taken to mean
  that storing a name onto a fresh instance of a shared class does not
  parallelise. It does. One of the five values this row stores is an ordinary
  module-level dict in this file that nobody pinned, and reading THAT per
  operation is the shape the interpreter cannot parallelise:
  ``instance_writes_owned`` performs the identical five stores with values the
  thread owns and measures 104 %, ``instance_writes_pinned_map`` — the shape a
  real dispatch has, since ``as_view`` pins the action map — 95 %, and
  ``shared_global_read``, which is that one unpinned global load and nothing
  else, 3 %. The row is kept unchanged as the measurement of record, with its
  controls beside it.
* ``instantiate_from_plan`` — ``plan.view_class(**plan.initkwargs)``, the call
  the dispatch really made, against ``instantiate`` which calls the same class
  with no arguments. 16 % against 103 %, while ``plan_read_view_class`` and
  ``plan_read_initkwargs`` each read at over 140 %: it is neither name that
  costs, it is the ``**``. ``call_unpack_shared_empty`` /
  ``call_unpack_pinned_empty`` / ``call_unpack_owned_empty`` isolate it —
  0.90x, 1.13x and 6.01x — which says the contention is the lock the COPY
  takes on the source mapping, not a reference count, since pinning it does
  nothing.
* ``plan_reads`` — the six fields the dispatch reads off its frozen plan, with
  a row per field. Five of them read at 144–254 % of control; ``plan.allow``,
  the only one nobody had pinned, at 22 %.
* ``scaffold`` — the dispatch body with the awaits and the action taken out:
  the plan reads, those five writes, the configuration reads, the method
  lookup and the tuple unpack, in the same try block.
* ``trampoline`` — the compiled callable itself, its two pinned globals and
  one coroutine; ``coroutine_roundtrip`` is one coroutine and nothing else.
* ``action_call`` — the action as dispatch calls it, off the pinned map.
* ``class_reads`` — the four class attributes dispatch consults before it does
  anything (``versioning_class``, ``metadata_class``, ``permission_classes``,
  ``authentication_classes``), each an instance read that misses and falls
  through to the class.
* ``permission_check`` — one ``AllowAny`` built and awaited, which is what
  ``check_permissions`` does per request.
* ``preamble`` — instantiate plus authentication plus permissions plus
  throttles: everything before the method lookup.
* ``method_lookup`` — ``request.method.lower()`` and the pinned resolved-map
  get, the part the plan was built to make free.
* ``handler_body`` — the action body alone: ``Response.json`` over a body the
  thread owns, and over one every thread shares, which is the pair that says
  how much of a row is its payload's reference count rather than its code.
* ``full`` — the whole dispatch, the registry row's subject, for scale.

Usage:
    uv run python scripts/bench_viewset_dispatch_bisect.py
    uv run python scripts/bench_viewset_dispatch_bisect.py --threads 1,8,24

Measured peak RSS: 120 MB (one interpreter, no fixtures, no database).
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.rest import AllowAny, ViewSet  # noqa: E402
from hyperdjango.views import compile_view_trampoline  # noqa: E402

HEADERS: dict[str, str] = {
    "host": "example.test",
    "user-agent": "hyper-bench/1.0",
    "accept": "application/json",
}

SHARED_BODY: dict[str, str] = {"ok": "yes"}

#: The action map a dispatch assigns onto every viewset it builds.
SHARED_ACTIONS: dict[str, str] = {"get": "list"}

#: The same map, PINNED — which is what a real dispatch stores, because
#: ``as_view`` pins the action map at registration. The pair separates the five
#: stores from the load that fetches something to store.
PINNED_ACTIONS: dict[str, str] = immortal({"get": "list"})

#: An empty mapping every thread shares, and the same one pinned. What
#: ``as_view()`` stores as a registration's initkwargs when the caller passed
#: none, which is almost every registration there is.
SHARED_EMPTY: dict[str, object] = {}
PINNED_EMPTY: dict[str, object] = immortal({})


class _Subject(ViewSet):
    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"ok": "yes"})


_HANDLER = _Subject.as_view(actions={"get": "list"})
_PLAN_RESOLVED = _HANDLER.__globals__["_plan"].resolved


def _request() -> Request:
    return Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased(dict(HEADERS)),
        query_string="",
        body=b"",
        path_params={},
    )


def _resolve(coro) -> object:
    try:
        coro.send(None)
    except StopIteration as finished:
        return finished.value
    coro.close()
    raise RuntimeError("the dispatch suspended")


def make_full(_index: int) -> Callable[[int], None]:
    handler = _HANDLER
    request = _request()

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


def make_instantiate(_index: int) -> Callable[[int], None]:
    cls = _Subject

    def work(_i: int) -> None:
        cls()

    return work


def make_instance_writes(_index: int) -> Callable[[int], None]:
    """The five attributes a dispatch writes onto the viewset it just built.

    Against ``instantiate``, which builds the same object and writes nothing,
    this is the whole difference. A per-request object's own dictionary looks
    like the last place a thread could contend, which is exactly why it has to
    be measured rather than assumed: the keys of a managed instance dictionary
    are shared with the TYPE, so the first store of a name the type has not
    seen in that position is not a per-object write at all.
    """
    cls = _Subject
    request = _request()
    action = "list"

    def work(_i: int) -> None:
        view = cls()
        view._action_map = SHARED_ACTIONS
        view._parent_lookup = ""
        view.request = request
        view.kwargs = {}
        view.action = action

    return work


def make_instance_writes_owned(_index: int) -> Callable[[int], None]:
    """``instance_writes`` with every value one the calling thread owns.

    The row above reads ``SHARED_ACTIONS`` — an ordinary module-level dict that
    nobody pinned — out of this module's globals on every operation, which is
    the one shape on this interpreter that runs backwards with thread count.
    Whether the five STORES cost anything therefore cannot be read off that row
    at all, and this one answers it: identical stores, identical fresh object,
    values this thread built. Read the two together with
    ``shared_global_read``, which is that single global load and nothing else.
    """
    cls = _Subject
    request = _request()
    action = "list"
    actions: dict[str, str] = {"get": "list"}

    def work(_i: int) -> None:
        view = cls()
        view._action_map = actions
        view._parent_lookup = ""
        view.request = request
        view.kwargs = {}
        view.action = action

    return work


def make_instance_writes_pinned_map(_index: int) -> Callable[[int], None]:
    """``instance_writes`` where the shared map read per operation is PINNED.

    What the dispatch really does: ``plan.actions`` is pinned at registration,
    so the map a request stores onto the view is immortal. This row differs
    from ``instance_writes`` in that one property and nothing else.
    """
    cls = _Subject
    request = _request()
    action = "list"

    def work(_i: int) -> None:
        view = cls()
        view._action_map = PINNED_ACTIONS
        view._parent_lookup = ""
        view.request = request
        view.kwargs = {}
        view.action = action

    return work


def make_instantiate_from_plan(_index: int) -> Callable[[int], None]:
    """``plan.view_class(**plan.initkwargs)`` — how a dispatch really builds it.

    ``instantiate`` calls the class with no arguments off a local. This one
    reaches both names through the plan and unpacks the registration kwargs,
    which is the call the composed body makes.
    """
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.view_class(**plan.initkwargs)

    return work


def make_plan_reads(_index: int) -> Callable[[int], None]:
    """The six fields a viewset dispatch reads off its frozen plan."""
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.view_class
        plan.initkwargs
        plan.actions
        plan.parent_lookup
        plan.resolved
        plan.allow

    return work


def make_call_unpack_shared_empty(_index: int) -> Callable[[int], None]:
    """``cls(**mapping)`` where the mapping is one object every thread shares.

    ``instantiate`` calls the same class with no arguments at all and scales;
    ``instantiate_from_plan`` makes the identical call through a ``**`` unpack
    of the plan's registration kwargs and does not. A ``**`` unpack does not
    hand the callee the mapping, it COPIES it, and a copy of a dict on this
    build takes that dict's own lock — so one shared mapping, empty or not,
    serialises every dispatch in the process. These three rows are that claim
    with the mapping's owner as the only variable.
    """
    cls = _Subject
    shared = SHARED_EMPTY

    def work(_i: int) -> None:
        cls(**shared)

    return work


def make_call_unpack_owned_empty(_index: int) -> Callable[[int], None]:
    """The same unpack over a mapping this thread alone holds."""
    cls = _Subject
    owned: dict[str, object] = {}

    def work(_i: int) -> None:
        cls(**owned)

    return work


def make_call_unpack_pinned_empty(_index: int) -> Callable[[int], None]:
    """The same unpack over a shared mapping that is PINNED.

    Pinning takes the reference count off the read; it cannot take the copy's
    lock off the call, which is what makes this row the one that says whether
    the defect is reference counting or the copy.
    """
    cls = _Subject
    pinned = PINNED_EMPTY

    def work(_i: int) -> None:
        cls(**pinned)

    return work


def make_plan_read_view_class(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.view_class

    return work


def make_plan_read_initkwargs(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.initkwargs

    return work


def make_plan_read_actions(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.actions

    return work


def make_plan_read_parent_lookup(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.parent_lookup

    return work


def make_plan_read_resolved(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.resolved

    return work


def make_plan_read_allow(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]

    def work(_i: int) -> None:
        plan.allow

    return work


def make_scaffold_writes(_index: int) -> Callable[[int], None]:
    """Build the view off the plan and store the four values the plan supplies.

    ``instance_writes_owned`` proves the stores scale when the values come from
    the thread. This row asks the same question of the values a REGISTRATION
    supplies, which is where a shared object that nobody pinned would hide.
    """
    plan = _HANDLER.__globals__["_plan"]
    request = _request()

    def work(_i: int) -> None:
        view = plan.view_class(**plan.initkwargs)
        view._action_map = plan.actions
        view._parent_lookup = plan.parent_lookup
        view.request = request
        view.kwargs = {}

    return work


def make_resolved_unpack(_index: int) -> Callable[[int], None]:
    """The method lookup and the four-way unpack of what it hands back."""
    plan = _HANDLER.__globals__["_plan"]
    request = _request()

    def work(_i: int) -> None:
        resolved = plan.resolved.get(request.method.lower())
        _name, _handler, _is_async, _meta = resolved

    return work


def make_shared_global_read(_index: int) -> Callable[[int], None]:
    """One load of an ordinary module-level object, nothing else.

    The control that says how much of ``instance_writes`` is its stores and how
    much is the global it reads to have something to store.
    """

    def work(_i: int) -> None:
        if SHARED_ACTIONS:
            return

    return work


def make_class_reads(_index: int) -> Callable[[int], None]:
    view = _Subject()

    def work(_i: int) -> None:
        view.versioning_class
        view.metadata_class
        view.permission_classes
        view.authentication_classes

    return work


def make_read_versioning(_index: int) -> Callable[[int], None]:
    view = _Subject()

    def work(_i: int) -> None:
        view.versioning_class

    return work


def make_read_metadata(_index: int) -> Callable[[int], None]:
    view = _Subject()

    def work(_i: int) -> None:
        view.metadata_class

    return work


def make_read_permissions(_index: int) -> Callable[[int], None]:
    view = _Subject()

    def work(_i: int) -> None:
        view.permission_classes

    return work


def make_read_authentication(_index: int) -> Callable[[int], None]:
    view = _Subject()

    def work(_i: int) -> None:
        view.authentication_classes

    return work


def make_permission_check(_index: int) -> Callable[[int], None]:
    view = _Subject()
    request = _request()

    def work(_i: int) -> None:
        _resolve(AllowAny().has_permission(request, view))

    return work


def make_preamble(_index: int) -> Callable[[int], None]:
    cls = _Subject
    request = _request()

    def work(_i: int) -> None:
        view = cls()
        _resolve(view.perform_authentication(request))
        _resolve(view.check_permissions(request))
        _resolve(view.check_throttles(request))

    return work


def make_method_lookup(_index: int) -> Callable[[int], None]:
    resolved = _PLAN_RESOLVED
    request = _request()

    def work(_i: int) -> None:
        resolved.get(request.method.lower())

    return work


async def _noop_dispatch(plan, request, kwargs):
    return None


async def _scaffold_dispatch(plan, request, kwargs):
    """`_dispatch_viewset` with the awaits and the action taken out.

    What is left is everything the composed body does that no other row here
    measures: the six plan reads, the five instance writes onto the fresh
    viewset, the two configuration reads, the method lookup and the tuple
    unpack, inside the same try block. When `full` sits well under every part
    it is made of, this is the row that says whether the gap is in that
    scaffolding or in how the parts compose.
    """
    self = plan.view_class(**plan.initkwargs)
    self._action_map = plan.actions
    self._parent_lookup = plan.parent_lookup
    self.request = request
    self.kwargs = kwargs
    try:
        if self.versioning_class is not None:
            request.version = self.versioning_class().determine_version(request)
        method = request.method.lower()
        if method == "options" and self.metadata_class is not None:
            return None
        resolved = plan.resolved.get(method)
        if resolved is None:
            return None
        action_name, handler, is_async, action_meta = resolved
        self.action = action_name
        return action_meta is not None and is_async and handler is not None
    # blind-except: a measurement scaffold, shaped like the body it mirrors
    except Exception:  # noqa: BLE001
        return None


_NOOP_HANDLER = compile_view_trampoline(_noop_dispatch, _HANDLER.__globals__["_plan"])


def make_coroutine_roundtrip(_index: int) -> Callable[[int], None]:
    """One coroutine object created and driven to its result, nothing else.

    The dispatch builds five of these per request — its own, three in the
    preamble, and the action's — so whatever this row reaches is a ceiling the
    whole path is under.
    """
    request = _request()
    dispatch = _noop_dispatch

    def work(_i: int) -> None:
        _resolve(dispatch(None, request, None))

    return work


def make_scaffold(_index: int) -> Callable[[int], None]:
    plan = _HANDLER.__globals__["_plan"]
    request = _request()
    dispatch = _scaffold_dispatch

    def work(_i: int) -> None:
        _resolve(dispatch(plan, request, {}))

    return work


def make_trampoline(_index: int) -> Callable[[int], None]:
    """The compiled callable itself: its two pinned globals and one coroutine."""
    handler = _NOOP_HANDLER
    request = _request()

    def work(_i: int) -> None:
        _resolve(handler(request))

    return work


def make_action_call(_index: int) -> Callable[[int], None]:
    """The action as dispatch calls it: the raw function, off the pinned map."""
    view = _Subject()
    request = _request()
    action = _PLAN_RESOLVED["get"][1]

    def work(_i: int) -> None:
        _resolve(action(view, request))

    return work


def make_handler_own_body(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        Response.json({"ok": "yes"})

    return work


def make_handler_shared_body(_index: int) -> Callable[[int], None]:
    body = SHARED_BODY

    def work(_i: int) -> None:
        Response.json(body)

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("full", make_full),
    ("preamble", make_preamble),
    ("instantiate", make_instantiate),
    ("instance_writes", make_instance_writes),
    ("instance_writes_owned", make_instance_writes_owned),
    ("instance_writes_pinned_map", make_instance_writes_pinned_map),
    ("shared_global_read", make_shared_global_read),
    ("instantiate_from_plan", make_instantiate_from_plan),
    ("plan_reads", make_plan_reads),
    ("call_unpack_shared_empty", make_call_unpack_shared_empty),
    ("call_unpack_pinned_empty", make_call_unpack_pinned_empty),
    ("call_unpack_owned_empty", make_call_unpack_owned_empty),
    ("plan_read_view_class", make_plan_read_view_class),
    ("plan_read_initkwargs", make_plan_read_initkwargs),
    ("plan_read_actions", make_plan_read_actions),
    ("plan_read_parent_lookup", make_plan_read_parent_lookup),
    ("plan_read_resolved", make_plan_read_resolved),
    ("plan_read_allow", make_plan_read_allow),
    ("scaffold_writes", make_scaffold_writes),
    ("resolved_unpack", make_resolved_unpack),
    ("class_reads", make_class_reads),
    ("read_versioning_class", make_read_versioning),
    ("read_metadata_class", make_read_metadata),
    ("read_permission_classes", make_read_permissions),
    ("read_authentication_classes", make_read_authentication),
    ("permission_check", make_permission_check),
    ("method_lookup", make_method_lookup),
    ("coroutine_roundtrip", make_coroutine_roundtrip),
    ("scaffold", make_scaffold),
    ("trampoline", make_trampoline),
    ("action_call", make_action_call),
    ("handler_own_body", make_handler_own_body),
    ("handler_shared_body", make_handler_shared_body),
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
    print("ViewSet dispatch — where the remaining cost is")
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
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
