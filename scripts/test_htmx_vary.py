#!/usr/bin/env python3
# hyper-test: unit
"""A handler that answers htmx differently tells caches it does.

What was wrong. Three services answered one URL two ways — a fragment when
htmx asked (``HX-Request: true``), a page or a redirect otherwise — by reading
the header by hand, and no response said ``Vary: HX-Request``, so a cache
keyed by URL could store the fragment and serve it as the page. The platform's
``vary_on_headers`` decorator, the obvious tool, joined its names onto
whatever ``Vary`` value it found by string concatenation: a name the handler
or a middleware had already put there appeared twice, and a lowercase
``vary`` written upstream was left beside a second, capitalised ``Vary``.

What the fix is. ``hyperdjango.htmx.is_htmx(request)`` is the branch and
``@vary_on_htmx`` the declaration; ``vary_on_headers`` merges each name
through ``merge_vary``, the one Vary merger.

What this proves. ``is_htmx`` is true for ``HX-Request: true`` and for nothing
else; a decorated handler's response carries ``HX-Request`` in ``Vary`` on
both branches; a ``vary`` the handler already set is extended in place, not
duplicated beside a second header; a name already present is not repeated.

Measured peak RSS: 60 MB (run JSON peak_rss_mb); a handful of responses.
"""

import asyncio

from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.shortcuts import vary_on_headers
from hyperdjango.testkit import check, finish, run_main


def _request(value: str | None) -> Request:
    headers = {} if value is None else {"hx-request": value}
    return Request(method="GET", path="/inbox/count", headers=headers)


@vary_on_htmx
async def badge(request: Request) -> Response:
    if is_htmx(request):
        return Response.html("<span>3</span>")
    return Response.json({"unread": 3})


@vary_on_htmx
async def already_varies(request: Request) -> Response:
    response = Response.html("<p>hi</p>")
    response.headers["vary"] = "Cookie, hx-request"
    return response


@vary_on_headers("Cookie")
async def cookie_page(request: Request) -> Response:
    response = Response.html("<p>page</p>")
    response.headers["vary"] = "Accept-Encoding"
    return response


def _vary_headers(response: Response) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k.lower() == "vary"}


async def _run() -> None:
    check("HX-Request: true is htmx", is_htmx(_request("true")))
    for value in (None, "", "false", "1", "TRUE"):
        check(f"HX-Request {value!r} is not htmx", not is_htmx(_request(value)))

    fragment = await badge(_request("true"))
    page = await badge(_request(None))
    check("the fragment is the htmx branch", fragment.body == b"<span>3</span>")
    for label, response in (("fragment", fragment), ("page", page)):
        varies = _vary_headers(response)
        check(
            f"the {label} says it varies by HX-Request",
            list(varies.values()) == ["HX-Request"],
            f"{varies}",
        )

    merged = _vary_headers(await already_varies(_request(None)))
    check(
        "a Vary the handler set is kept, in its spelling, without a repeat",
        merged == {"vary": "Cookie, hx-request"},
        f"{merged}",
    )

    cookie = _vary_headers(await cookie_page(_request(None)))
    check(
        "vary_on_headers extends the existing header instead of adding a second",
        cookie == {"vary": "Accept-Encoding, Cookie"},
        f"{cookie}",
    )


def main() -> bool:
    asyncio.run(_run())
    return finish()


if __name__ == "__main__":
    run_main(main)
