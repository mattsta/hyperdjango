#!/usr/bin/env python3
"""The callable as_view() returns reads no closure cell, and answers the same.

# hyper-test: unit

Run: uv run hyper-test viewset_dispatch_shape

What was wrong
--------------
Every REST request in this platform passes through whatever ``as_view()``
handed the router, and all three of them — ``ViewSet.as_view``,
``GenericAPIView.as_view`` and the plain class-based ``View.as_view`` — handed
back a CLOSURE. That put a shared closure cell in front of each of the things a
request needs before it can reach a handler: the view class, the initkwargs,
the action map, the parent lookup, the pre-resolved dispatch table and the
Allow header a 405 carries.

A shared cell is the one read this interpreter cannot parallelise. It does not
matter that what the cell holds never changes, and it does not matter that the
object inside it is immortal: the cell itself is shared, and reading it
measured 11.3 M/s against 182 M/s for the identical value reached as a name
whose value is pinned. So the dispatch layer capped the whole REST path — a
ViewSet action measured 21 % of this machine's own no-shared-state control
across twenty-four threads, and 34 % across eight.

A second, larger cost sat beside it and had the same shape. A view reads almost
none of its configuration out of its own class dict: ``permission_classes``,
``authentication_classes``, ``throttle_classes``, ``metadata_class`` and
``http_method_names`` are declared on a BASE, and a subclass that does not
override one gets the base's object through an instance read that misses and
walks the MRO. ``pin_class`` pins a class, its MRO and the constants in THAT
class's own dict, so pinning the registered view left every one of those base
objects ordinary. Reading ``permission_classes`` — a one-element tuple declared
on ``ViewSet`` — measured 20.9 M/s on one thread and 3.7 M/s at 0.18x across
twenty-four, the extra threads taking work away, while the three attributes
beside it whose values happened to be immortal already ran at 74–118 % of
control. Pinning the whole MRO took that read to 93 %.

What this proves
----------------
Both halves, because either alone is a trap:

* the SHAPE — each of the three ``as_view`` results has an empty
  ``co_freevars`` and no ``__closure__`` at all; what it reads instead is a
  namespace carrying the trampoline marker, which is itself immortal, with an
  immortal plan inside it; the class-dict constants a dispatch reads off the
  BASES of a registered view are immortal, including the one declared on
  ``ViewSet`` rather than on the subclass; and the returned callable still
  answers ``inspect.iscoroutinefunction``, which is what ``Route`` reads once
  at registration to decide whether to await it.
* the ANSWERS are untouched — a mapped method runs its action, an unmapped one
  is a 405 whose ``Allow`` lists exactly the mapped methods, an action that
  raises ``NotFound`` is a 404 in the unified body, ``initkwargs`` reach the
  instance, a nested viewset's ``parent_lookup`` reaches it too, the
  ``perform_*`` hook a mixin defines still runs, ``HEAD`` still falls back to
  ``GET`` on a method-dispatched view, ``OPTIONS`` still returns metadata, and
  the published ``view_class`` / ``dispatch_methods`` / ``actions`` are what
  they were.

And that the two shapes are independent of each other across threads:
twenty-four threads dispatching the same registered callable at once each get
their own response, carrying their own request's path back, with no state
leaking between them.

Reverting the fix fails this: put the dispatch body back inside ``as_view`` as
a closure and the ``co_freevars`` checks fail by name; take ``pin_view_class``
back to ``pin_class`` and the base-class-constant checks fail, naming the
attribute that is no longer pinned. Neither reversion moves a single answer
check, which is the other half of the proof — none of this is allowed to change
what a dispatch returns.

Measured peak RSS: 190 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

from hyperdjango.immortal import is_immortal
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import (
    APIViewDispatch,
    GenericAPIView,
    NotFound,
    ViewSet,
    ViewSetDispatch,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import VIEW_NAMESPACE_MARKER, View, ViewDispatch

#: How many threads dispatch at once in the independence check. The platform
#: serves on this many, so this is the width the shape has to hold at.
CONCURRENCY: int = 24


class Probe(ViewSet):
    """A viewset with two mapped actions, one that raises, and an initkwarg."""

    greeting: str = "default"

    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json(
            {
                "action": self.action,
                "path": request.path,
                "greeting": self.greeting,
                "parent_lookup": self._parent_lookup,
            }
        )

    async def create(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action}, status=201)

    async def missing(self, request: Request, **kwargs: object) -> Response:
        raise NotFound("gone")


class HookProbe(ViewSet):
    """A viewset whose action calls a hook a subclass overrides."""

    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"hook": await self.perform_probe()})

    async def perform_probe(self) -> str:
        return "base"


class HookSubclass(HookProbe):
    async def perform_probe(self) -> str:
        return "subclass"


class MethodProbe(GenericAPIView):
    """A method-dispatched view: no action map, handlers named for methods."""

    async def get(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action, "path": request.path})

    async def patch(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action})


class PlainProbe(View):
    """The class-based view views.py ships."""

    label = "plain"

    async def get(self, request, **kwargs):
        return Response.json({"label": self.label, "path": request.path})


def _request(method: str, path: str = "/probe") -> Request:
    return Request(method=method, path=path)


def _run(coro):
    return asyncio.run(coro)


def _body(response: Response) -> dict[str, object]:
    raw = response.body
    return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


def test_no_handler_reads_a_closure_cell() -> None:
    """The half a pin cannot reach: the cell itself has to be gone."""
    handlers = (
        ("ViewSet", Probe.as_view(actions={"get": "list", "post": "create"})),
        ("GenericAPIView", MethodProbe.as_view()),
        ("View", PlainProbe.as_view()),
    )
    for label, handler in handlers:
        freevars = handler.__code__.co_freevars
        check(
            f"{label}: the handler reads no closure cell",
            freevars == (),
            f"reads {len(freevars)} cell(s): {', '.join(freevars)}",
        )
        check(
            f"{label}: the handler has no closure at all", handler.__closure__ is None
        )
        namespace = handler.__globals__
        check(
            f"{label}: it reads a generated namespace, not a module's globals",
            VIEW_NAMESPACE_MARKER in namespace,
        )
        check(f"{label}: that namespace is pinned", is_immortal(namespace))
        # Read with .get because this check has to REPORT a reverted shape, not
        # die on it: a handler that went back to a closure has no plan here.
        plan = namespace.get("_plan")
        check(f"{label}: the plan is bound in that namespace", plan is not None)
        check(
            f"{label}: the plan inside it is pinned",
            plan is not None and is_immortal(plan),
        )
        check(
            f"{label}: it still answers as a coroutine function",
            asyncio.iscoroutinefunction(handler),
            "Route.is_async reads this once at registration to decide whether "
            "to await the handler",
        )
        coro = handler(_request("GET"))
        check(f"{label}: calling it returns a coroutine", asyncio.iscoroutine(coro))
        coro.close()


def test_the_plan_classes_are_pinned() -> None:
    """Every field a dispatch reads off its plan is found through these."""
    for cls in (ViewSetDispatch, APIViewDispatch, ViewDispatch):
        check(f"{cls.__name__} is pinned", is_immortal(cls))
        check(f"{cls.__name__}.__mro__ is pinned", is_immortal(cls.__mro__))


def test_base_class_constants_are_pinned() -> None:
    """The half a written constructor cannot reach: the BASE's own dict.

    These are spelled as reads out of the base's ``__dict__`` rather than off
    the subclass, because that is exactly the object a dispatch's instance read
    falls through to and exactly the one ``pin_class(cls)`` never reached.
    """
    Probe.as_view(actions={"get": "list"})
    MethodProbe.as_view()
    PlainProbe.as_view()
    for owner, name in (
        (ViewSet, "permission_classes"),
        (ViewSet, "authentication_classes"),
        (ViewSet, "throttle_classes"),
        (ViewSet, "parser_classes"),
        (ViewSet, "renderer_classes"),
        (GenericAPIView, "permission_classes"),
        (GenericAPIView, "parser_classes"),
        (View, "http_method_names"),
    ):
        value = owner.__dict__[name]
        check(
            f"{owner.__name__}.{name} is pinned",
            is_immortal(value),
            "a dispatch reads this through an instance read that misses the "
            "subclass and walks the MRO to here",
        )
    check(
        "the metadata class a viewset reaches by name is pinned",
        is_immortal(ViewSet.__dict__["metadata_class"]),
    )


def test_a_mapped_action_runs() -> None:
    handler = Probe.as_view(actions={"get": "list", "post": "create"})
    response = _run(handler(_request("GET", "/probe/one")))
    check("GET runs the mapped action", response.status == 200, str(response.status))
    body = _body(response)
    check("the action name reached the instance", body["action"] == "list", str(body))
    check("the request reached the action", body["path"] == "/probe/one", str(body))
    created = _run(handler(_request("POST")))
    check("POST runs its own action", created.status == 201, str(created.status))
    check("and reports its own name", _body(created)["action"] == "create")


def test_an_unmapped_method_is_a_405_with_the_right_allow() -> None:
    handler = Probe.as_view(actions={"get": "list", "post": "create"})
    response = _run(handler(_request("DELETE")))
    check("an unmapped method is refused", response.status == 405, str(response.status))
    allow = set(response.headers["Allow"].replace(" ", "").split(","))
    check(
        "Allow lists exactly the mapped methods, plus HEAD for GET",
        allow == {"GET", "HEAD", "POST"},
        response.headers["Allow"],
    )
    check(
        "the refusal carries the unified body",
        _body(response)["status"] == 405,
        str(_body(response)),
    )


def test_an_action_that_raises_is_mapped() -> None:
    handler = Probe.as_view(actions={"get": "missing"})
    response = _run(handler(_request("GET")))
    check("NotFound from an action is a 404", response.status == 404)
    check(
        "in the unified body",
        _body(response) == {"detail": "gone", "status": 404},
        str(_body(response)),
    )


def test_initkwargs_and_parent_lookup_reach_the_instance() -> None:
    handler = Probe.as_view(
        actions={"get": "list"}, parent_lookup="author_id", greeting="hello"
    )
    body = _body(_run(handler(_request("GET"))))
    check("an initkwarg reached the instance", body["greeting"] == "hello", str(body))
    check(
        "the parent lookup reached it too",
        body["parent_lookup"] == "author_id",
        str(body),
    )
    plain = _body(_run(Probe.as_view(actions={"get": "list"})(_request("GET"))))
    check(
        "and a registration without one is unaffected", plain["greeting"] == "default"
    )
    check("with an empty parent lookup", plain["parent_lookup"] == "")


def test_an_overridden_hook_still_runs() -> None:
    base = _body(_run(HookProbe.as_view(actions={"get": "list"})(_request("GET"))))
    sub = _body(_run(HookSubclass.as_view(actions={"get": "list"})(_request("GET"))))
    check("the base hook runs for the base", base["hook"] == "base", str(base))
    check("the override runs for the subclass", sub["hook"] == "subclass", str(sub))


def test_method_dispatch_is_unchanged() -> None:
    handler = MethodProbe.as_view()
    body = _body(_run(handler(_request("GET", "/m"))))
    check("GET dispatches by method name", body["action"] == "get", str(body))
    check("and sees the request", body["path"] == "/m", str(body))
    patched = _body(_run(handler(_request("PATCH"))))
    check(
        "PATCH still reports itself as partial_update",
        patched["action"] == "partial_update",
        str(patched),
    )
    head = _run(handler(_request("HEAD")))
    check("HEAD still falls back to GET", head.status == 200, str(head.status))
    options = _run(handler(_request("OPTIONS")))
    check("OPTIONS still returns metadata", options.status == 200)
    check("with a name in it", "name" in _body(options), str(_body(options)))
    refused = _run(handler(_request("DELETE")))
    check("an unimplemented method is a 405", refused.status == 405)
    allow = set(refused.headers["Allow"].replace(" ", "").split(","))
    check(
        "whose Allow lists what is implemented", {"GET", "PATCH"} <= allow, str(allow)
    )


def test_the_plain_class_based_view_is_unchanged() -> None:
    handler = PlainProbe.as_view()
    body = _body(_run(handler(_request("GET", "/plain"))))
    check("it dispatches to get()", body["path"] == "/plain", str(body))
    check("reading a class attribute", body["label"] == "plain", str(body))
    labelled = _body(_run(PlainProbe.as_view(label="other")(_request("GET"))))
    check(
        "an initkwarg still overrides it", labelled["label"] == "other", str(labelled)
    )
    refused = _run(handler(_request("POST")))
    check("an unimplemented method is a 405", refused.status == 405)
    check(
        "carrying an Allow built from what it implements",
        "GET" in refused.headers["Allow"],
        refused.headers["Allow"],
    )


def test_the_published_attributes_are_what_they_were() -> None:
    actions = {"get": "list", "post": "create"}
    handler = Probe.as_view(actions=actions)
    check("view_class is published", handler.view_class is Probe)
    check(
        "dispatch_methods is the mapped set",
        handler.dispatch_methods == frozenset({"get", "post"}),
        str(handler.dispatch_methods),
    )
    check("actions is published", handler.actions == actions, str(handler.actions))
    check("the name is the class's", handler.__name__ == "Probe")
    check("and so is the qualified name", handler.__qualname__ == Probe.__qualname__)
    method_handler = MethodProbe.as_view()
    check(
        "a method-dispatched view publishes its class",
        method_handler.view_class is MethodProbe,
    )
    check(
        "and the methods it really implements",
        "get" in method_handler.dispatch_methods
        and "delete" not in method_handler.dispatch_methods,
        str(method_handler.dispatch_methods),
    )


def test_concurrent_dispatch_is_independent() -> None:
    """Twenty-four threads through ONE registered callable, at once.

    Each thread asks for its own path and must get its own answer back. A
    shared plan is only correct if nothing per-request is reachable through it,
    and this is the check that would catch a dispatch that started writing
    request state onto something the registration owns.
    """
    handler = Probe.as_view(actions={"get": "list"})

    def dispatch(index: int) -> tuple[int, str]:
        response = asyncio.run(handler(_request("GET", f"/probe/{index}")))
        return response.status, str(_body(response)["path"])

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        answers = list(pool.map(dispatch, range(CONCURRENCY)))

    check(
        "every concurrent dispatch answered 200",
        all(status == 200 for status, _ in answers),
        str([status for status, _ in answers]),
    )
    check(
        "and each one carried back its own request's path",
        [path for _, path in answers] == [f"/probe/{i}" for i in range(CONCURRENCY)],
        str([path for _, path in answers]),
    )


def main() -> bool:
    print("=" * 70)
    print("as_view dispatch shape and parity")
    print("=" * 70)
    test_no_handler_reads_a_closure_cell()
    test_the_plan_classes_are_pinned()
    test_base_class_constants_are_pinned()
    test_a_mapped_action_runs()
    test_an_unmapped_method_is_a_405_with_the_right_allow()
    test_an_action_that_raises_is_mapped()
    test_initkwargs_and_parent_lookup_reach_the_instance()
    test_an_overridden_hook_still_runs()
    test_method_dispatch_is_unchanged()
    test_the_plain_class_based_view_is_unchanged()
    test_the_published_attributes_are_what_they_were()
    test_concurrent_dispatch_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
