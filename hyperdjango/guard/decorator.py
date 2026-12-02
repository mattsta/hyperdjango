"""
HyperGuard @guard() decorator — declarative route protection.

Wraps a route handler with a compiled requirement chain. Requirements
are evaluated in order before the handler runs. Resolved resources
are available via request.guard.<name>.

Usage:
    from hyperdjango.guard import guard, Require

    @app.post("/f/{forum_name}/submit")
    @guard(
        Require.authenticated(redirect_url="/login"),
        Require.resource("forum", resolver=resolve_forum_write, from_path="forum_name"),
    )
    async def forum_submit(request, forum_name: str):
        forum = request.guard.forum  # Already resolved and validated
        ...

What ``@guard`` returns
-----------------------
A :class:`GuardedHandler`: one pinned object per guarded route, holding the
route's compiled spec and the handler it protects in two slots, and called the
way the handler would have been. It used to be a nested ``async def`` that
read ``spec`` and ``func`` out of two closure cells on every request. A cell is
shared by every thread serving the route and reading one does not parallelise,
however immortal what it holds (``docs/performance-ramp.md`` rule 4); the
object reads both off itself instead, through slots, which the interpreter
specialises to a fixed-offset load, and it is pinned — a declaration lives as
long as the route — so neither it nor what it holds is reference-counted on
the request path. ``scripts/bench_guard_wrapper_shape_scaling.py`` prices the
shapes side by side.

It is still what every consumer of a route handler expects a decorated
function to be: ``functools.wraps`` gives it the handler's name, qualified
name, module, docstring and ``__wrapped__`` in its own ``__dict__`` (where the
guard scanner and the OpenAPI generator find ``_guard_spec``), it is marked as
a coroutine function, and its ``__annotations__`` are the handler's — the
annotation-driven service injection reads them.
"""

import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango.admission import AdmittingHandler, RouteHandler
from hyperdjango.guard.evaluator import (
    _RedirectDenial,
    build_redirect_response,
    evaluate_guard,
)
from hyperdjango.guard.types import GuardRequirement, GuardSpec
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.request import Request
from hyperdjango.response import Response


def _handler_annotations(self: GuardedHandler) -> dict[str, object]:
    """The protected handler's annotations, read when asked, as a function's are."""
    # annotations-walk: a route handler function, not a model — this forwards
    # the function's own annotations so service injection reads them as it did.
    return self.func.__annotations__


class _FunctionSurface:
    """The part of a function's surface a slotted handler object cannot declare.

    A plain base, not a dataclass, because what it contributes is exactly what
    a dataclass cannot: an instance ``__dict__`` (``functools.wraps`` writes the
    handler's name, module and ``__wrapped__`` there, and the guard scanner
    reads ``_guard_spec`` out of it), a weak-reference slot, and
    ``__annotations__`` as a data descriptor forwarding to the wrapped handler.
    A class's own annotations are the metaclass's business and never reach an
    instance, so without the forward ``handler.__annotations__`` would be an
    ``AttributeError`` and service injection would silently inject nothing.
    It is read when asked rather than copied at decoration, because a
    handler's annotations are evaluated lazily and may name what is defined
    after the route.
    """

    __annotations__ = property(_handler_annotations)


@dataclass(slots=True, init=False, eq=False, repr=False)
class GuardedHandler(_FunctionSurface, AdmittingHandler):
    """A route handler behind its compiled guard chain.

    ``spec`` and ``func`` are slots, so the two reads every request makes are
    fixed-offset loads off an object the decorator pins. Everything else a
    decorated function carries lives in the instance ``__dict__`` inherited
    from :class:`_FunctionSurface`. Not frozen, because ``functools.wraps``
    writes to it; identity equality and hashing, as a function has; the
    constructor written out, since a request never builds one but a written
    one reads no cell either. An :class:`AdmittingHandler`, which is how
    dispatch recognises it without importing this package.
    """

    spec: GuardSpec
    func: RouteHandler

    def __init__(self, spec: GuardSpec, func: RouteHandler) -> None:
        self.spec = spec
        self.func = func

    async def __call__(self, request: Request, *args: object, **kwargs: object):
        refused = await self.admit(request)
        if refused is not None:
            return refused
        return await self.func(request, *args, **kwargs)

    async def admit(self, request: Request) -> Response | None:
        """Run the guard chain: None when the request may proceed (with
        ``request.guard`` set), the redirect a denial asks for otherwise; any
        other denial raises its HTTPException.

        Dispatch calls this on its own for a route that declares a typed body,
        BEFORE the body is read and validated, then calls :attr:`func`: who
        may make a request is decided before what the request says is looked
        at, so an anonymous caller with a malformed body is told 401, not a
        400 describing the body it was never allowed to send.
        """
        try:
            ctx = await evaluate_guard(request, self.spec)
        except _RedirectDenial as exc:
            return build_redirect_response(exc)
        request.guard = ctx
        return None


# Every guarded request calls one of these, and the interpreter reaches
# ``__call__`` off the class to do it.
pin_class(GuardedHandler)
immortal(GuardedHandler.__call__)
# Dispatch calls admit() on its own for a route that declares a body.
immortal(GuardedHandler.admit)


def guard(*requirements: GuardRequirement) -> Callable[[RouteHandler], GuardedHandler]:
    """Decorator that enforces a guard specification on a route handler.

    Requirements are evaluated in declaration order, short-circuiting on
    first failure. On success, request.guard is set to a GuardContext
    containing all resolved resources.

    Args:
        *requirements: One or more GuardRequirement instances from Require.* factories.

    Returns:
        Decorator that wraps the route handler in a :class:`GuardedHandler`.
    """
    spec = GuardSpec(requirements=tuple(requirements))

    def decorator(func: RouteHandler) -> GuardedHandler:
        handler = GuardedHandler(spec, immortal(func))
        functools.update_wrapper(handler, func)
        # A callable object is not a coroutine function by its code flags, and
        # the router decides how to call a handler by asking.
        inspect.markcoroutinefunction(handler)
        # Tag the handler so startup validation can detect guarded routes
        handler._guard_spec = spec
        # A route declaration lives as long as the process; the handler object
        # and its name are read by every request through it.
        return immortal(handler)

    return decorator
