#!/usr/bin/env python3
"""Counts that arrive with a request: headers, cookies, bulk rows.

What was wrong:

``Request.from_asgi`` built its header dict from ``scope["headers"]`` with no
ceiling on the count. That list is assembled by the upstream ASGI server from
the wire, and nothing in this process chose its length: a hundred thousand
headers became a hundred thousand latin-1-decoded str keys, a hundred thousand
values and a dict of them, all before a handler ran. The native server path has
its own header handling; this is the other front door and it had none.

``Request.cookies`` degrades a hostile Cookie header to a best-effort split
instead of raising, which stops a malformed header from ending a request and
does nothing at all about the count. One header carrying a hundred thousand
semicolons became a dict of a hundred thousand names, every one of them a str
this process allocated because a client typed a separator.

The three REST bulk mixins each compared ``len(data)`` against the view's own
``max_bulk_size`` with a hand-written message. A view may raise that number,
and nothing capped how far — so the view's policy WAS the platform's ceiling.

What this proves: a request carrying more headers or cookies than the ceiling
is refused with the unified 400 naming the parameter and the ceiling, and the
refusal happens before the decode or the parse that the count would multiply
(the header case is asserted by refusing a scope whose values would raise on
decode if they were ever touched, the cookie case by what the refusal
allocated — a parse of tens of thousands of cookies is megabytes, the refusal
a few kilobytes); a bulk body over the ceiling is refused the same way (its
serializer is a tripwire); and an ordinary request with ordinary headers and cookies still
parses them all.

Reverting any of the three fails this file: the hostile cases then return a
parsed dict or a processed batch and there is no refusal to read.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. Its largest single input is one 200 000-character
cookie header (0.2 MB), built once and dropped.

Usage:
    uv run hyper-test request_count_bounds
"""

# hyper-test: unit

import asyncio

from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_cookies, max_headers
from hyperdjango.request import Request
from hyperdjango.rest import BulkCreateMixin
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation

#: The largest single input this file builds.
MAX_INPUT_BYTES = 256 * 1024

#: The most a refused hostile cookie header may cost to refuse. Parsing the
#: tens of thousands of cookies it carries builds a str per name and value and
#: a dict of them — megabytes; counting its separators builds nothing. What was
#: built, never how fast the machine is.
COOKIE_REFUSAL_BYTES = MAX_INPUT_BYTES // 4


#: Raised by this file's own tripwires when work happened that the ceiling was
#: supposed to prevent. It is reported as a failed check, never allowed to
#: abort the file — a detector that crashes tells you less than one that fails.
class WorkLeaked(Exception):
    pass


def refusal(fn) -> tuple[HTTPException | None, int, str]:
    """(the refusal, the most bytes the call held at once, the leaked work)."""
    measured = measure_allocation(fn)
    match measured.raised:
        case HTTPException() as exc:
            return exc, measured.peak_bytes, ""
        case WorkLeaked() as leak:
            return None, measured.peak_bytes, str(leak)
        case None:
            return None, measured.peak_bytes, ""
        case other:
            raise other


def assert_refused(
    label: str, fn, param: str, *, most_bytes: int | None = None
) -> None:
    """``fn`` is refused naming ``param``; with ``most_bytes``, having built
    less than that on the way (the work the count would multiply)."""
    exc, held, leaked = refusal(fn)
    check(
        f"{label} refuses",
        exc is not None,
        leaked or "it was accepted instead",
    )
    if exc is None:
        return
    check(f"{label} refuses with 400", exc.status_code == 400, str(exc.status_code))
    check(f"{label} names the parameter", f"'{param}'" in exc.detail, exc.detail)
    check(
        f"{label} maps the parameter in errors",
        exc.errors is not None and param in exc.errors,
        repr(exc.errors),
    )
    if most_bytes is not None:
        check(
            f"{label} refuses before the parse the count would multiply",
            held < most_bytes,
            f"held {held} bytes",
        )


class Undecodable(bytes):
    """A header value that raises the moment anything decodes it.

    The point of the count check is that it runs BEFORE the decode loop. If the
    loop ever touches one of these, the test sees a UnicodeDecodeError instead
    of the refusal and says so.
    """

    def decode(self, *args: object, **kwargs: object) -> str:
        raise WorkLeaked("a refused request decoded a header value")


def asgi_scope(header_count: int) -> dict[str, object]:
    return {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [
            (f"x-h{i}".encode(), Undecodable(b"v")) for i in range(header_count)
        ],
    }


def test_header_count() -> None:
    assert_refused(
        "100 000 headers",
        lambda: Request.from_asgi(asgi_scope(100_000)),
        "headers",
    )
    assert_refused(
        "one header over the ceiling",
        lambda: Request.from_asgi(asgi_scope(max_headers() + 1)),
        "headers",
    )

    # At the ceiling the decode DOES run, so use real values there.
    ok_scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [(f"x-h{i}".encode(), b"v") for i in range(max_headers())],
    }
    request = Request.from_asgi(ok_scope)
    check(
        "every header at the ceiling is parsed",
        len(request.headers) == max_headers(),
        str(len(request.headers)),
    )


def test_cookie_count() -> None:
    hostile = ";".join(f"c{i}=v" for i in range(25_000))
    assert len(hostile) <= MAX_INPUT_BYTES, len(hostile)
    assert_refused(
        "25 000 cookies in one header",
        lambda: Request(headers={"cookie": hostile}).cookies,
        "cookie",
        most_bytes=COOKIE_REFUSAL_BYTES,
    )
    bare = ";" * 200_000
    assert len(bare) <= MAX_INPUT_BYTES
    assert_refused(
        "200 000 bare separators",
        lambda: Request(headers={"cookie": bare}).cookies,
        "cookie",
        most_bytes=COOKIE_REFUSAL_BYTES,
    )
    over = ";".join(f"c{i}=v" for i in range(max_cookies() + 1))
    assert_refused(
        "one cookie over the ceiling",
        lambda: Request(headers={"cookie": over}).cookies,
        "cookie",
    )

    at_ceiling = ";".join(f"c{i}=v" for i in range(max_cookies()))
    parsed = Request(headers={"cookie": at_ceiling}).cookies
    check(
        "every cookie at the ceiling is parsed",
        len(parsed) == max_cookies(),
        str(len(parsed)),
    )
    ordinary = Request(headers={"cookie": "sessionid=abc; csrftoken=def"}).cookies
    check(
        "an ordinary cookie header still parses",
        ordinary.get("sessionid") == "abc" and ordinary.get("csrftoken") == "def",
        str(ordinary),
    )
    check("no cookie header is an empty dict", Request().cookies == {})


class _BulkView(BulkCreateMixin):
    """Only the ceiling is exercised; nothing past it may run."""

    max_bulk_size: int = 100

    def __init__(self) -> None:
        self.rows: list[object] = []

    async def get_request_data(self, request: Request) -> list[object]:
        return self.rows

    def get_serializer(self, **kwargs: object) -> object:
        raise WorkLeaked("a refused bulk request built a serializer")


def test_bulk_rows() -> None:
    view = _BulkView()
    view.rows = [{"name": "x"} for _ in range(100_000)]
    assert_refused(
        "100 000 bulk rows",
        lambda: asyncio.run(view.bulk_create(Request(method="POST", path="/bulk"))),
        "body",
    )
    view.rows = [{"name": "x"} for _ in range(view.max_bulk_size + 1)]
    assert_refused(
        "one bulk row over the view's policy",
        lambda: asyncio.run(view.bulk_create(Request(method="POST", path="/bulk"))),
        "body",
    )


def main() -> bool:
    test_header_count()
    test_cookie_count()
    test_bulk_rows()
    return finish()


if __name__ == "__main__":
    run_main(main)
