"""htmx: a handler that answers a fragment to htmx and a page to a browser.

htmx marks its requests with ``HX-Request: true``, and a handler that answers
those with a fragment and every other request with a full page (or a
redirect) answers ONE URL two ways. A cache in front of it keys by URL — and
by whatever ``Vary`` names — so unless the response says it varies by
``HX-Request``, the fragment is stored and later served as the page, or the
page swapped into a fragment's slot. Three services branched this way by
reading the header by hand, and none said so.

The branch goes through :func:`is_htmx`, and the handler is decorated with
:func:`vary_on_htmx`, which merges ``HX-Request`` into ``Vary`` on every
response it returns — the fragment and the page alike, since a cache must
tell them apart from both sides::

    @app.get("/inbox/count")
    @vary_on_htmx
    async def inbox_count(request):
        if is_htmx(request):
            return app.render("_partials/badge.html", {...}, request=request)
        return Response.json({...})

``tests/test_htmx_branches_vary.py`` refuses a service handler that reads the
header by hand, or that branches on :func:`is_htmx` without the decorator.
"""

from collections.abc import Awaitable, Callable

from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.shortcuts import vary_on_headers

__all__ = ["HX_REQUEST", "is_htmx", "vary_on_htmx"]

#: The request header htmx sets on every request it makes.
HX_REQUEST = "HX-Request"


def is_htmx(request: Request) -> bool:
    """Whether htmx made ``request`` (it sends ``HX-Request: true``)."""
    return request.headers.get("hx-request") == "true"


def vary_on_htmx[**P](
    func: Callable[P, Awaitable[Response]],
) -> Callable[P, Awaitable[Response]]:
    """Merge ``HX-Request`` into ``Vary`` on every response ``func`` returns."""
    return vary_on_headers(HX_REQUEST)(func)
