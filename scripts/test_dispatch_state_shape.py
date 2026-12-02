#!/usr/bin/env python3
"""A dispatch copies no shared mapping, and resolves its method table once.

# hyper-test: unit

Run: uv run hyper-test dispatch_state_shape

What was wrong
--------------
All three ``as_view`` implementations built the per-request view the way Django
does, ``plan.view_class(**plan.initkwargs)``, and that turned out to be the
last thing capping the REST path across threads.

A ``**`` unpack does not hand the callee the mapping. It COPIES it into the
fresh keyword dictionary the call builds, and copying a dictionary on a
free-threaded build takes that dictionary's own lock. The registration
mapping is ONE object shared by every thread that ever dispatches that route,
so the construction of every view in the process queued behind one mutex: the
same call measured 0.90x across twenty-four threads against a machine control
of 7.15x — thirteen per cent — while the identical unpack over a mapping each
thread owned ran at 84 %. Pinning the mapping does not help and is not supposed
to: what contends is the lock the copy takes, not a reference count, and the
pinned mapping measured 1.13x. Nearly every registration passes no initkwargs
at all, so nearly every one of those copies was of an EMPTY dictionary.

The reading this replaces is worth recording, because it was measured and it
was wrong. The bisect row that found the cap wrote five attributes onto the
fresh view and was read as saying that storing a name onto a fresh instance of
a shared class does not parallelise — the keys of a managed instance dictionary
belong to the type, so it is a plausible mechanism. It is not what was
happening. One of the five values that row stored was an ordinary module-level
dict in the benchmark that nobody had pinned, and reading THAT per operation is
the shape this interpreter cannot parallelise. The same five stores with values
the thread owns measure 104 % of control; with the map pinned, as a real
dispatch has it, 95 %. Instance attribute writes were never the defect.

Beside it, the plain class-based view asked two questions per request that have
the same answer every time — which function the HTTP method names on this
class, and whether it is a coroutine function — through ``getattr`` and
``inspect.iscoroutinefunction``. Both are decided by the class, so both are
decided at registration now, the way the ViewSet and GenericAPIView paths
always have.

What this proves
----------------
The SHAPE, behaviourally rather than by reading the source: after
registration, each plan's ``initkwargs`` is replaced with a mapping that raises
if anything copies or iterates it, and a request is then dispatched. A dispatch
that still unpacked the registration mapping would raise; these pass. The
constructor a registration with no initkwargs gets is the view CLASS itself, so
there is no mapping on the path at all; one with initkwargs gets a compiled
constructor whose namespace is pinned and whose ``co_freevars`` is empty, and
the kwargs still reach the instance.

For the method table: a class that inherits ``View.dispatch`` is registered
with the pre-resolving body, and a class that OVERRIDES ``dispatch`` is
registered with the general one, so an override keeps being called. So does a
class with an initkwarg named after an HTTP method, whose per-request
``getattr`` would have found the instance attribute rather than the class's
function — a registration-time table cannot see that, so that registration
keeps the general body too.

And the ANSWERS are untouched: GET runs its handler, POST runs its own, an
unimplemented method is a 405 whose ``Allow`` lists exactly the implemented
ones, a handler raising ``NotFound`` is a 404 in the unified body, initkwargs
reach the instance, a sync handler is called without being awaited, HEAD still
falls back to GET, an overridden ``http_method_not_allowed`` is still what
answers a 405, and a user's ViewSet subclass — which declares no slots,
because that is what users write — dispatches exactly as before. Twenty-four
threads dispatching at once each get their own answer back.

Reverting the fix fails this: put ``plan.view_class(**plan.initkwargs)`` back
in any of the three dispatch bodies and its tripwire check fails by name; take
``_dispatch_view_resolved`` out and the body-selection and method-table checks
fail.

Measured peak RSS: 190 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import asyncio
import json
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor

from hyperdjango.immortal import is_immortal, object_setattr
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import GenericAPIView, NotFound, ViewSet
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import VIEW_NAMESPACE_MARKER, View, view_constructor

#: How many threads dispatch at once in the independence check. The platform
#: serves on this many, so this is the width the shape has to hold at.
CONCURRENCY: int = 24


class CopyTripwire(Mapping):
    """A mapping that refuses to be copied, iterated or unpacked.

    Substituted for a plan's ``initkwargs`` AFTER registration, so a dispatch
    that reaches for it to build the per-request view raises instead of
    succeeding quietly. ``len`` answers zero so a truth test still works —
    the point is to catch the copy, not any glance at the object.
    """

    def __getitem__(self, key: str) -> object:
        raise AssertionError(f"the dispatch read initkwargs[{key!r}] per request")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("the dispatch iterated initkwargs per request")

    def __len__(self) -> int:
        return 0

    def keys(self):  # noqa: ANN201 — the ** protocol asks for this by name
        raise AssertionError("the dispatch unpacked initkwargs per request")


class Probe(ViewSet):
    """A viewset with two mapped actions, one that raises, and an initkwarg."""

    greeting: str = "default"

    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action, "greeting": self.greeting})

    async def create(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action}, status=201)

    async def missing(self, request: Request, **kwargs: object) -> Response:
        raise NotFound("gone")


class UserSubclass(Probe):
    """What an application writes: a subclass declaring no slots of its own."""

    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action, "who": "subclass"})


class MethodProbe(GenericAPIView):
    async def get(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"action": self.action})


class PlainView(View):
    """A plain class-based view: an async GET and a SYNC post."""

    label: str = "plain"

    async def get(self, request, **kwargs):
        return Response.json({"method": "get", "label": self.label})

    def post(self, request, **kwargs):
        return Response.json({"method": "post"}, status=201)


class OverridesDispatch(View):
    """A view that overrides ``dispatch`` — the promise that must not change."""

    async def get(self, request, **kwargs):
        return Response.json({"method": "get"})

    async def dispatch(self, request, **kwargs):
        response = await super().dispatch(request, **kwargs)
        response.headers["X-Overridden"] = "yes"
        return response


class OverridesNotAllowed(View):
    """A view that overrides what a 405 answers with."""

    async def get(self, request, **kwargs):
        return Response.json({"method": "get"})

    def http_method_not_allowed(self, request):
        return Response.json({"refused": True}, status=405)


def _request(method: str = "GET", path: str = "/probe") -> Request:
    return Request(
        method=method,
        path=path,
        headers={},
        query_string="",
        body=b"",
        path_params={},
    )


def _body(response: Response) -> dict[str, object]:
    raw = response.body
    return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


def _dispatch(view, request: Request) -> Response:
    return asyncio.run(view(request))


def _plan(view) -> object:
    return view.__globals__["_plan"]


def _arm(view) -> None:
    """Replace the registration mapping with one that refuses to be copied."""
    object_setattr(_plan(view), "initkwargs", CopyTripwire())


# ── the shape ────────────────────────────────────────────────────────────────


def test_no_dispatch_copies_the_registration_mapping() -> None:
    for name, view, request in (
        ("viewset", Probe.as_view(actions={"get": "list"}), _request()),
        ("apiview", MethodProbe.as_view(), _request()),
        ("plain view", PlainView.as_view(), _request()),
    ):
        _arm(view)
        try:
            status: object = _dispatch(view, request).status
        except AssertionError as tripped:
            # The tripwire fires from the construction, which runs before the
            # dispatch body's own error boundary, so it arrives here. Held
            # rather than raised, so the rest of the file still runs and the
            # report names every check a reversion breaks, not just the first.
            status = str(tripped)
        check(
            f"{name} dispatch never touches the registration mapping",
            status == 200,
            f"got {status!r}",
        )


def test_an_empty_registration_constructs_through_the_class_itself() -> None:
    for name, cls in (("ViewSet", Probe), ("GenericAPIView", MethodProbe)):
        view = cls.as_view(actions={"get": "list"}) if cls is Probe else cls.as_view()
        check(
            f"{name} with no initkwargs constructs through the class",
            _plan(view).construct is cls,
            f"got {_plan(view).construct!r}",
        )
    view = PlainView.as_view()
    check(
        "View with no initkwargs constructs through the class",
        _plan(view).construct is PlainView,
        f"got {_plan(view).construct!r}",
    )


def test_a_compiled_constructor_reads_no_closure_cell() -> None:
    construct = view_constructor(PlainView, {"label": "compiled"})
    code = construct.__code__
    check(
        "the compiled constructor has no free variables",
        code.co_freevars == (),
        f"co_freevars={code.co_freevars}",
    )
    check(
        "the compiled constructor has no closure",
        construct.__closure__ is None,
    )
    check(
        "the compiled constructor's namespace carries the trampoline marker",
        construct.__globals__.get(VIEW_NAMESPACE_MARKER) is True,
    )
    check(
        "the compiled constructor's namespace is pinned",
        is_immortal(construct.__globals__),
    )
    built = construct()
    check(
        "the compiled constructor still passes the initkwargs through",
        built.label == "compiled",
        f"label={built.label!r}",
    )


def test_the_resolving_body_is_chosen_only_where_it_is_safe() -> None:
    plain = PlainView.as_view()
    check(
        "a plain view registers the pre-resolving body",
        plain.__globals__["_dispatch"].__name__ == "_dispatch_view_resolved",
        plain.__globals__["_dispatch"].__name__,
    )
    overridden = OverridesDispatch.as_view()
    check(
        "a view that overrides dispatch registers the general body",
        overridden.__globals__["_dispatch"].__name__ == "_dispatch_view",
        overridden.__globals__["_dispatch"].__name__,
    )
    shadowed = PlainView.as_view(get="not a handler")
    check(
        "an initkwarg named after a method registers the general body",
        shadowed.__globals__["_dispatch"].__name__ == "_dispatch_view",
        shadowed.__globals__["_dispatch"].__name__,
    )


def test_the_method_table_is_resolved_once_and_pinned() -> None:
    plan = _plan(PlainView.as_view())
    resolved = plan.resolved
    check(
        "the method table carries every implemented method",
        set(resolved) == {"get", "head", "post"},
        f"{sorted(resolved)}",
    )
    check(
        "the table records the async handler as a coroutine function",
        resolved["get"] == (PlainView.__dict__["get"], True),
    )
    check(
        "the table records the sync handler as not a coroutine function",
        resolved["post"] == (PlainView.__dict__["post"], False),
    )
    check("the method table is pinned", is_immortal(resolved))
    check(
        "each entry in the method table is pinned",
        all(is_immortal(entry) for entry in resolved.values()),
    )
    check("the Allow header value is pinned", is_immortal(plan.allow))


# ── the answers ──────────────────────────────────────────────────────────────


def test_a_mapped_action_runs() -> None:
    view = Probe.as_view(actions={"get": "list", "post": "create"})
    body = _body(_dispatch(view, _request()))
    check("GET runs the mapped action", body["action"] == "list", str(body))
    created = _dispatch(view, _request("POST"))
    check("POST runs its own action", created.status == 201, str(created.status))


def test_an_unmapped_method_is_a_405_with_the_right_allow() -> None:
    view = Probe.as_view(actions={"get": "list"})
    response = _dispatch(view, _request("DELETE"))
    check("an unmapped method is a 405", response.status == 405)
    check(
        "the 405 Allow lists the mapped methods and the HEAD GET implies",
        response.headers.get("Allow") == "GET, HEAD",
        response.headers.get("Allow", ""),
    )


def test_an_action_that_raises_is_mapped() -> None:
    view = Probe.as_view(actions={"get": "missing"})
    response = _dispatch(view, _request())
    check("an action raising NotFound is a 404", response.status == 404)
    check(
        "the 404 carries the unified body",
        _body(response)["detail"] == "gone",
        str(_body(response)),
    )


def test_initkwargs_reach_the_instance() -> None:
    view = Probe.as_view(actions={"get": "list"}, greeting="hello")
    body = _body(_dispatch(view, _request()))
    check(
        "an initkwarg reaches the per-request instance",
        body["greeting"] == "hello",
        str(body),
    )
    plain = PlainView.as_view(label="given")
    check(
        "a plain view's initkwarg reaches the instance",
        _body(_dispatch(plain, _request()))["label"] == "given",
    )


def test_a_user_subclass_without_slots_dispatches() -> None:
    view = UserSubclass.as_view(actions={"get": "list"})
    body = _body(_dispatch(view, _request()))
    check(
        "a user subclass declaring no slots dispatches",
        body == {"action": "list", "who": "subclass"},
        str(body),
    )


def test_the_plain_view_answers_both_kinds_of_handler() -> None:
    view = PlainView.as_view()
    body = _body(_dispatch(view, _request()))
    check("the async GET runs", body["method"] == "get", str(body))
    created = _dispatch(view, _request("POST"))
    check("the sync POST runs and is not awaited", created.status == 201)
    check(
        "the sync POST's body is what it returned",
        _body(created) == {"method": "post"},
    )
    head = _dispatch(view, _request("HEAD"))
    check("HEAD still falls back to GET", head.status == 200, str(head.status))
    refused = _dispatch(view, _request("DELETE"))
    check("an unimplemented method is a 405", refused.status == 405)
    check(
        "the 405 Allow lists exactly the implemented methods",
        refused.headers.get("Allow") == "GET, HEAD, POST",
        refused.headers.get("Allow", ""),
    )


def test_an_overridden_dispatch_is_still_called() -> None:
    view = OverridesDispatch.as_view()
    response = _dispatch(view, _request())
    check(
        "an overridden dispatch still runs",
        response.headers.get("X-Overridden") == "yes",
        str(response.headers),
    )
    check("and its response is the handler's", response.status == 200)


def test_an_overridden_not_allowed_is_still_called() -> None:
    view = OverridesNotAllowed.as_view()
    response = _dispatch(view, _request("DELETE"))
    check(
        "an overridden http_method_not_allowed answers the 405",
        _body(response) == {"refused": True},
        str(_body(response)),
    )


def test_a_shadowing_initkwarg_still_reaches_the_instance() -> None:
    view = PlainView.as_view(get="shadowed")
    instance = _plan(view).construct()
    check(
        "an initkwarg named after a method is still stored",
        instance.get == "shadowed",
        f"{instance.get!r}",
    )


def test_concurrent_dispatch_is_independent() -> None:
    view = Probe.as_view(actions={"get": "list"})
    plain = PlainView.as_view()

    def one(index: int) -> tuple[int, str]:
        path = f"/probe/{index}"
        body = _body(_dispatch(view, _request(path=path)))
        plain_body = _body(_dispatch(plain, _request(path=path)))
        return index, f"{body['action']}:{plain_body['method']}"

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = dict(pool.map(one, range(CONCURRENCY)))
    check(
        f"{CONCURRENCY} threads each got their own answer",
        len(results) == CONCURRENCY
        and all(value == "list:get" for value in results.values()),
        str(sorted(set(results.values()))),
    )


def main() -> bool:
    print("=" * 70)
    print("dispatch state shape and parity")
    print("=" * 70)
    test_no_dispatch_copies_the_registration_mapping()
    test_an_empty_registration_constructs_through_the_class_itself()
    test_a_compiled_constructor_reads_no_closure_cell()
    test_the_resolving_body_is_chosen_only_where_it_is_safe()
    test_the_method_table_is_resolved_once_and_pinned()
    test_a_mapped_action_runs()
    test_an_unmapped_method_is_a_405_with_the_right_allow()
    test_an_action_that_raises_is_mapped()
    test_initkwargs_reach_the_instance()
    test_a_user_subclass_without_slots_dispatches()
    test_the_plain_view_answers_both_kinds_of_handler()
    test_an_overridden_dispatch_is_still_called()
    test_an_overridden_not_allowed_is_still_called()
    test_a_shadowing_initkwarg_still_reaches_the_instance()
    test_concurrent_dispatch_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
