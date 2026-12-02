"""The shape dispatch recognises in a handler that decides who may call it.

A route whose handler takes a typed body has that body read and validated
before the handler runs. A handler that guards itself — ``@guard(...)``
returns one — must be asked first, so an anonymous caller with a malformed
body is told 401 rather than a 400 describing a body it was never allowed to
send. Dispatch (``hyperdjango.app``) therefore needs to recognise such a
handler, call its :meth:`AdmittingHandler.admit`, and then call the protected
function it holds directly.

It recognises it by this base class, which lives here, beneath both layers,
rather than by the guard's own class: naming ``GuardedHandler`` would make
importing the application import the whole guard package, and with it the
rate limiter and the authorization layer, whose models would then be
registered in every process that imports ``hyperdjango.app`` whether or not it
guards anything.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hyperdjango.request import Request
    from hyperdjango.response import Response

#: What a route handler is: ``async (request, *path_params) -> Response``.
type RouteHandler = Callable[..., Awaitable[Response]]


@dataclass(slots=True, init=False, eq=False, repr=False)
class AdmittingHandler:
    """A route handler that admits a request before its body is read.

    A subclass holds the function it protects (a :data:`RouteHandler`) in a
    ``func`` slot of its own and implements :meth:`admit`: None when the
    request may proceed, the response a refusal asks for otherwise (a refusal
    may also raise its ``HTTPException``). Dispatch then calls ``func``
    itself, so the admission does not run twice.

    No fields, so its slots are empty and a slotted subclass lays out as if
    this base were not there; no generated ``__init__``, ``__eq__`` or
    ``__repr__``, so a subclass keeps the identity equality and hashing a
    handler has, as a function does.
    """

    async def admit(self, request: Request) -> Response | None:
        raise NotImplementedError(
            f"{type(self).__qualname__} is an AdmittingHandler and must define admit()"
        )
