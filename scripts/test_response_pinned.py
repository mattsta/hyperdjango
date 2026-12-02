"""Building a response reads nothing shared, and builds exactly what it did.

# hyper-test: unit

Run: uv run hyper-test response_pinned

What was wrong
--------------
Two rows of the scaling ledger — ``response_json_minimal`` and
``response_middleware_stack`` — sat at 29 % and 31 % of what this machine's own
no-shared-state control reaches, and they sat there TOGETHER: the second does
seven more dictionary writes than the first and measured the same, which ruled
the header writes out and left the construction itself. Nothing about a
response is shared by design; every thread builds its own. So the cost had to
be in what the constructor READS, and it was, in two places.

The first was the constructor the ``@dataclass`` decorator generated.
``dataclasses`` compiles ``__init__`` with ``exec`` inside a wrapper function,
so every default factory and every ``init=False`` default it has to apply
arrives as a closure cell. ``Response`` had five, read by ``LOAD_DEREF`` on
every construction. A cell is created once with the class and shared by every
thread, and a shared cell does not parallelise even when what it holds is
immortal — measured here, one value read through a shared cell reached 11.3 M/s
across eight threads against 182 M/s for the same value read through a pinned
module global. Pinning could not fix that shape; the cells had to go, which is
what ``init=False`` plus a written-out ``__init__`` does.

The second was the class object. A class read by name is normally free (the
interpreter defers a type's reference count), but ``Response.json`` builds a
BOUND METHOD holding the class as ``__self__``, and a reference stored inside
an object is a real one — so every ``Response.json(...)`` a handler writes was
an incref and a decref of one shared class that all twenty-four threads
contended for.

Measured on ``response_construct_bare``, the constructor went from 1.96 M/s
across eight threads and 1.89 M/s across twenty-four — no faster with three
times the threads — to 6.16 M/s and 10.48 M/s. ``response_json_minimal``
doubled at twenty-four threads and ``response_middleware_stack`` nearly so.

What this proves
----------------
Three things, because the first alone would let the second and third regress
silently:

* the SHAPE — ``Response.__init__`` has no free variables, so no construction
  reads a shared cell, and every module constant the response path touches
  (the CRLF table behind every header value, the cookie sanitiser's unsafe set
  and SameSite enum, the charset decision's type set, the Allow ordering, the
  unsatisfiable-Range sentinel, the default 401 challenge, the two file
  thresholds) plus both classes answer ``is_immortal``;
* the BEHAVIOUR is identical — status, body bytes, and the header map with its
  exact keys, spellings and insertion order, checked against literals recorded
  from the generated constructor for every ``Response.*`` entry point and for
  the seven-header shape the shipped middleware stack writes, plus the cookie
  lines ``set_cookie``/``delete_cookie`` produce and the ASGI wire block;
* the constructor is still PER-THREAD — twenty-four threads building responses
  at once get twenty-four distinct objects with twenty-four distinct header
  dicts and cookie lists, which is the property the default factory was there
  to provide and the written constructor has to keep providing.

Reverting the fix fails this: putting the ``pin_constants`` call back to an
earlier list (or removing it) fails every check in the pinning group by name,
and restoring ``@dataclass(slots=True)`` with the generated ``__init__`` fails
the free-variable check that is the whole point of the change.

Measured peak RSS: 96 MB. Twenty-four threads each building a few thousand
small responses, nothing retained past the check that reads it.
"""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import response as response_module  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.response import CookiePolicy, Response  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: Threads used for the independence check — the server's own worker count.
THREADS = 24

#: Responses each thread builds. Small enough to stay under a second, large
#: enough that two threads sharing a header dict would collide on almost every
#: iteration rather than by luck.
PER_THREAD = 500

#: The module constants the response path reads, in the order they are pinned.
#: Every one is created at import and read while a response is being built or
#: served; none is derived from a request.
PINNED_CONSTANTS: tuple[str, ...] = (
    "_HEADER_CTL_TABLE",
    "_COOKIE_UNSAFE",
    "_COOKIE_SAMESITE",
    "_COOKIE_VALUE_SAFE",
    "_TEXT_CONTENT_TYPES",
    "AUTH_CHALLENGE_HEADER",
    "DEFAULT_AUTH_CHALLENGE",
    "_ALLOW_ORDER",
    "_RANGE_UNSATISFIABLE",
    "_FILE_STREAM_THRESHOLD",
    "_FILE_CHUNK",
)


def check_the_constructor_reads_no_shared_cell() -> None:
    """``__init__`` has no free variables — the change the measurement needed."""
    freevars = Response.__init__.__code__.co_freevars
    check(
        "Response.__init__ has no free variables",
        freevars == (),
        f"co_freevars={freevars!r} — a dataclass-generated __init__ reads one "
        f"shared closure cell per default on every construction, and a shared "
        f"cell does not parallelise even when its contents are immortal",
    )
    check(
        "__post_init__ has no free variables either",
        Response.__post_init__.__code__.co_freevars == (),
        f"co_freevars={Response.__post_init__.__code__.co_freevars!r}",
    )


def check_the_constants_are_pinned() -> None:
    """Every module constant a response build or serve touches."""
    for name in PINNED_CONSTANTS:
        # dynamic-attr: the constants are named as data so adding one is a line
        # in PINNED_CONSTANTS; there is no static spelling of "each of these".
        value = getattr(response_module, name)
        check(
            f"response.{name} is pinned",
            is_immortal(value),
            f"{name} is read on a per-request path, so every read of it is a "
            f"reference count twenty-four threads contend for",
        )


def check_the_classes_are_pinned() -> None:
    """``Response.json`` stores the class in the bound method it builds."""
    check(
        "Response the class is pinned",
        is_immortal(Response),
        "every Response.json(...) / Response.text(...) binds a method holding "
        "this class, which is a stored — real — reference",
    )
    check(
        "CookiePolicy the class is pinned",
        is_immortal(CookiePolicy),
        "constructed on the session-write path",
    )


def check_an_ordinary_object_is_still_ordinary() -> None:
    """Without this, an ``is_immortal`` that answered True for everything would
    make every check above pass while asserting nothing."""
    check(
        "a freshly built dict is not immortal",
        is_immortal({"ordinary": 1}) is False,
        "is_immortal answers True for everything — the checks above prove nothing",
    )
    check(
        "a response instance is not immortal",
        is_immortal(Response(body=b"x")) is False,
        "a per-request object must never be pinned: immortal means never "
        "freed, so a pinned response is a leak that grows with traffic",
    )


def _header_items(response: Response) -> list[tuple[str, str]]:
    """The header map as an ordered list, so key ORDER and CASE are compared."""
    return list(response.headers.items())


def check_every_constructor_builds_what_it_built() -> None:
    """Status, body and the exact header map, against recorded literals.

    The expectations are written out rather than computed, so they still
    describe the generated constructor's behaviour after the generated
    constructor is gone.
    """
    plain = Response(body=b"hello")
    check("bare: status", plain.status == 200, f"{plain.status}")
    check("bare: body", plain.body == b"hello", f"{plain.body!r}")
    check(
        "bare: headers",
        _header_items(plain) == [("content-type", "text/plain; charset=utf-8")],
        f"{_header_items(plain)}",
    )
    check("bare: cookies start empty", plain._cookies == [], f"{plain._cookies}")
    check("bare: not streaming", plain._streaming is False, f"{plain._streaming}")
    check("bare: no stream iterator", plain._stream_iter is None, "")

    coerced = Response(body="héllo")
    check(
        "a str body is encoded utf-8",
        coerced.body == "héllo".encode(),
        f"{coerced.body!r}",
    )
    numeric = Response(body=42)
    check("a non-bytes body is str()-ed then encoded", numeric.body == b"42", "")

    positional = Response(b"p", 201, {"X-Case": "kept"}, "text/csv")
    check(
        "the four parameters are still positional in this order",
        positional.body == b"p"
        and positional.status == 201
        and positional.content_type == "text/csv",
        f"{positional!r}",
    )
    check(
        "a caller header keeps its spelling and comes before content-type",
        _header_items(positional) == [("X-Case", "kept"), ("content-type", "text/csv")],
        f"{_header_items(positional)}",
    )

    supplied = Response(body=b"", headers={"content-type": "application/pdf"})
    check(
        "a caller content-type wins over the default",
        _header_items(supplied) == [("content-type", "application/pdf")],
        f"{_header_items(supplied)}",
    )

    injected = Response(body=b"", headers={"x-note": "v1\r\nX-Injected: x"})
    check(
        "a CRLF header value is still truncated at the split",
        injected.headers["x-note"] == "v1",
        f"{injected.headers['x-note']!r}",
    )

    js = Response.json({"ok": True})
    check("json: status", js.status == 200, f"{js.status}")
    check("json: body", js.body == b'{"ok":true}', f"{js.body!r}")
    check(
        "json: headers",
        _header_items(js) == [("content-type", "application/json; charset=utf-8")],
        f"{_header_items(js)}",
    )

    html = Response.html("<p>hi</p>", status=201)
    check(
        "html: status, body and headers",
        html.status == 201
        and html.body == b"<p>hi</p>"
        and _header_items(html) == [("content-type", "text/html; charset=utf-8")],
        f"{html.status} {html.body!r} {_header_items(html)}",
    )

    text = Response.text("pong")
    check(
        "text: body and headers",
        text.body == b"pong"
        and _header_items(text) == [("content-type", "text/plain; charset=utf-8")],
        f"{text.body!r} {_header_items(text)}",
    )

    redirect = Response.redirect("/café?q=1")
    check(
        "redirect: status, empty body, encoded Location before content-type",
        redirect.status == 302
        and redirect.body == b""
        and _header_items(redirect)
        == [
            ("location", "/caf%C3%A9?q=1"),
            ("content-type", "text/plain; charset=utf-8"),
        ],
        f"{redirect.status} {_header_items(redirect)}",
    )

    empty = Response.empty()
    check(
        "empty: 204 with the default content type",
        empty.status == 204
        and empty.body == b""
        and _header_items(empty) == [("content-type", "text/plain; charset=utf-8")],
        f"{empty.status} {_header_items(empty)}",
    )

    err = Response.error(404)
    check(
        "error: the unified body with the standard phrase",
        err.status == 404 and err.body == b'{"detail":"Not Found","status":404}',
        f"{err.status} {err.body!r}",
    )
    unauthorized = Response.error(401)
    check(
        "error: a 401 still gets its WWW-Authenticate challenge",
        _header_items(unauthorized)
        == [
            ("WWW-Authenticate", 'Session realm="api"'),
            ("content-type", "application/json; charset=utf-8"),
        ],
        f"{_header_items(unauthorized)}",
    )


def check_the_middleware_shape_is_unchanged() -> None:
    """The seven headers the shipped stack writes, on a text response."""
    response = Response.text("pong")
    response.headers.setdefault("x-request-id", "0123456789abcdef")
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["Cache-Control"] = "max-age=60"
    response.headers["vary"] = "Accept-Encoding"
    response.headers["content-encoding"] = "gzip"
    response.headers["content-length"] = "4"
    check(
        "the seven middleware headers keep their spelling and order",
        _header_items(response)
        == [
            ("content-type", "text/plain; charset=utf-8"),
            ("x-request-id", "0123456789abcdef"),
            ("X-Frame-Options", "DENY"),
            ("x-content-type-options", "nosniff"),
            ("Cache-Control", "max-age=60"),
            ("vary", "Accept-Encoding"),
            ("content-encoding", "gzip"),
            ("content-length", "4"),
        ],
        f"{_header_items(response)}",
    )
    check(
        "the ASGI wire block folds them and frames the length itself",
        response._wire_headers()
        == [
            (b"x-request-id", b"0123456789abcdef"),
            (b"x-frame-options", b"DENY"),
            (b"x-content-type-options", b"nosniff"),
            (b"cache-control", b"max-age=60"),
            (b"vary", b"Accept-Encoding"),
            (b"content-encoding", b"gzip"),
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"content-length", b"4"),
        ],
        f"{response._wire_headers()}",
    )


def check_cookies_are_written_the_same_way() -> None:
    """``set_cookie`` and ``delete_cookie`` against recorded literals."""
    response = Response.text("ok")
    response.set_cookie("session", "abc def", max_age=60, samesite="strict")
    check(
        "set_cookie: the cookie line",
        response._cookies
        == ["session=abc%20def; Path=/; SameSite=Strict; Max-Age=60; HttpOnly"],
        f"{response._cookies}",
    )
    check(
        "set_cookie: the joined compat mirror",
        response.headers["set-cookie"] == response._cookies[0],
        f"{response.headers.get('set-cookie')!r}",
    )
    response.set_cookie("theme", "dark", httponly=False)
    check(
        "a second cookie is a second line, not a second value",
        response._cookie_lines()
        == [
            "session=abc%20def; Path=/; SameSite=Strict; Max-Age=60; HttpOnly",
            "theme=dark; Path=/; SameSite=Lax",
        ],
        f"{response._cookie_lines()}",
    )
    cleared = Response.empty()
    cleared.delete_cookie("session", path="/app")
    check(
        "delete_cookie: expires at the scope it names",
        cleared._cookies == ["session=; Path=/app; SameSite=Lax; Max-Age=0; HttpOnly"],
        f"{cleared._cookies}",
    )
    policy = CookiePolicy(name="csrftoken", path="/app", httponly=False)
    applied = policy.apply(Response.empty(), "tok")
    check(
        "CookiePolicy.apply writes at the policy's scope",
        applied._cookies == ["csrftoken=tok; Path=/app; SameSite=Lax"],
        f"{applied._cookies}",
    )
    check(
        "CookiePolicy.clear expires at the same scope",
        policy.clear(Response.empty())._cookies
        == ["csrftoken=; Path=/app; SameSite=Lax; Max-Age=0"],
        f"{policy.clear(Response.empty())._cookies}",
    )


def check_threads_get_independent_responses() -> None:
    """Twenty-four threads building at once share no header dict, no cookie
    list and no response object.

    This is the property the default factory existed to provide. A written
    constructor that hoisted either container to module scope — the obvious
    way to save the allocation — would pass every behaviour check above while
    two concurrent requests silently shared a header map.
    """
    header_ids: list[set[int]] = [set() for _ in range(THREADS)]
    cookie_ids: list[set[int]] = [set() for _ in range(THREADS)]
    wrong: list[str] = []
    barrier = threading.Barrier(THREADS)

    def build(index: int) -> None:
        marker = f"t{index}"
        barrier.wait()
        for _ in range(PER_THREAD):
            response = Response.json({"thread": index})
            response.headers["x-thread"] = marker
            response.set_cookie("who", marker)
            if response.headers["x-thread"] != marker:
                wrong.append(f"thread {index} saw {response.headers['x-thread']}")
            if response._cookies != [f"who={marker}; Path=/; SameSite=Lax; HttpOnly"]:
                wrong.append(f"thread {index} saw cookies {response._cookies}")
            header_ids[index].add(id(response.headers))
            cookie_ids[index].add(id(response._cookies))

    workers = [threading.Thread(target=build, args=(i,)) for i in range(THREADS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    check(
        f"{THREADS} threads × {PER_THREAD} responses saw only their own values",
        not wrong,
        "; ".join(wrong[:3]),
    )
    # Identities are recycled as responses are freed, so two threads CAN see
    # the same address at different times. What must never happen is one
    # thread's header dict being the object every thread got: that would show
    # up as a single shared identity across the whole run.
    all_headers = set().union(*header_ids)
    all_cookies = set().union(*cookie_ids)
    check(
        "the header dict is built per response, not shared",
        len(all_headers) > THREADS,
        f"only {len(all_headers)} distinct header dicts across "
        f"{THREADS * PER_THREAD} responses",
    )
    check(
        "the cookie list is built per response, not shared",
        len(all_cookies) > THREADS,
        f"only {len(all_cookies)} distinct cookie lists across "
        f"{THREADS * PER_THREAD} responses",
    )


def main() -> bool:
    print("=" * 70)
    print("Response: the constructor reads nothing shared, and builds the same")
    print("=" * 70)
    check_the_constructor_reads_no_shared_cell()
    check_the_constants_are_pinned()
    check_the_classes_are_pinned()
    check_an_ordinary_object_is_still_ordinary()
    check_every_constructor_builds_what_it_built()
    check_the_middleware_shape_is_unchanged()
    check_cookies_are_written_the_same_way()
    check_threads_get_independent_responses()
    return finish()


if __name__ == "__main__":
    run_main(main)
