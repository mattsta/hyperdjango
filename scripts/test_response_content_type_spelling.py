"""A Content-Type passed in ``headers=`` frames the body under any spelling.

# hyper-test: unit

Run: uv run hyper-test response_content_type_spelling

What was wrong
--------------
``Response.__post_init__`` looked for the caller's Content-Type only under the
lower-case key: ``setdefault("content-type", content_type)`` when a
``content_type`` was given, the ``text/plain`` default when none was and the
lower-case key was absent. A caller who wrote ``headers={"Content-Type":
"application/xml"}`` — the spelling every HTTP reference uses — therefore got
the default written beside it under ``content-type``. Both serializers then
chose the lower-case entry: the native tuple reads ``headers["content-type"]``
directly, and ``fold_header_spellings`` keeps the lower-case value for
content-type. The body went out as ``text/plain`` (or, through
``Response.json``, as ``application/json`` when the caller asked for
``application/problem+json``), while the same response written in lower case
went out as the caller asked. Field names are case-insensitive (RFC 9110
section 5.1); the spelling decided the type.

Why it mattered
---------------
A client dispatches on Content-Type: an XML or problem-details body labelled
as plain text or generic JSON is parsed wrong or not at all, and nothing on
the server side says so.

What this proves
----------------
On BOTH wires — the ASGI header list and the native tuple (its content-type
slot and extra-header block) — a Content-Type passed in ``headers=`` under
``Content-Type`` or ``CONTENT-TYPE`` goes out exactly once with the caller's
value, over the ``text/plain`` default, over the type ``Response.json``,
``Response.html`` and ``Response.stream`` fill in, and over an explicit
``content_type=`` — the same outcome the lower-case spelling always had, so a
response's wire no longer depends on how the name was spelled. Without such a
header, ``Response.json/html/text/file`` and the bare constructor frame the
body with exactly the types they always did.

Measured peak RSS: 165 MB. No server, no database.
"""

import asyncio
import contextlib
from pathlib import Path

from hyperdjango.app import _response_to_zig_stream_tuple, _response_to_zig_tuple
from hyperdjango.response import Response, guess_content_type
from hyperdjango.testkit import check, finish, run_main


async def _asgi_wire(response: Response) -> list[tuple[str, str]]:
    """The header list ``Response.send`` hands an ASGI server."""
    started: list[list[tuple[bytes, bytes]]] = []

    async def send(message):
        if message["type"] == "http.response.start":
            started.append(message["headers"])
        if response._streaming:
            # The start event is all this reads; stop before draining the body.
            raise asyncio.CancelledError

    with contextlib.suppress(asyncio.CancelledError):
        await response.send(send)
    return [
        (name.decode("latin-1"), value.decode("latin-1")) for name, value in started[0]
    ]


def _native_wire(response: Response) -> list[tuple[str, str]]:
    """The header list the native tuple puts on the wire (content-type from its slot)."""
    if response._streaming:
        _status, content_type, _body, extra, _pull = _response_to_zig_stream_tuple(
            response, None
        )
    else:
        _status, content_type, _body, extra = _response_to_zig_tuple(response)
    wire = [("content-type", content_type)]
    for line in (extra or "").split("\r\n"):
        if line:
            name, _, value = line.partition(":")
            wire.append((name.strip().lower(), value.strip()))
    return wire


def _content_types(build) -> list[tuple[str, list[str]]]:
    """Every content-type line on each wire of a freshly built response."""
    asgi = asyncio.run(_asgi_wire(build()))
    native = _native_wire(build())
    return [
        ("ASGI", [value for name, value in asgi if name == "content-type"]),
        ("native", [value for name, value in native if name == "content-type"]),
    ]


def _expect(label: str, build, wanted: str) -> None:
    for wire, values in _content_types(build):
        check(
            f"{label} [{wire}]: one content-type line, {wanted!r}",
            values == [wanted],
            repr(values),
        )


async def _chunks():
    yield b"a,b\n"


def check_explicit_header_wins_under_any_spelling() -> None:
    print("\n=== a Content-Type in headers= under any spelling ===")
    for spelling in ("content-type", "Content-Type", "CONTENT-TYPE"):
        _expect(
            f"Response(headers={{{spelling!r}: xml}}) over the text/plain default",
            lambda spelling=spelling: Response(
                b"<a/>", headers={spelling: "application/xml"}
            ),
            "application/xml",
        )
        _expect(
            f"Response.json(headers={{{spelling!r}: problem+json}})",
            lambda spelling=spelling: Response.json(
                {"detail": "x"}, headers={spelling: "application/problem+json"}
            ),
            "application/problem+json",
        )
        _expect(
            f"Response.html(headers={{{spelling!r}: xhtml}})",
            lambda spelling=spelling: Response.html(
                "<p/>", headers={spelling: "application/xhtml+xml"}
            ),
            "application/xhtml+xml",
        )
        _expect(
            f"Response(content_type=..., headers={{{spelling!r}: ...}})",
            lambda spelling=spelling: Response(
                b"x", content_type="text/plain", headers={spelling: "text/csv"}
            ),
            "text/csv",
        )
        _expect(
            f"Response.stream(headers={{{spelling!r}: csv}})",
            lambda spelling=spelling: Response.stream(
                _chunks(), headers={spelling: "text/csv"}
            ),
            "text/csv",
        )
    response = Response(b"<a/>", headers={"Content-Type": "application/xml"})
    check(
        "the header is held under the one lower-case key",
        [name for name in response.headers if name.lower() == "content-type"]
        == ["content-type"]
        and response.headers["content-type"] == "application/xml",
        repr(response.headers),
    )
    injected = Response(b"x", headers={"Content-Type": "text/csv\r\nX-Evil: 1"})
    check(
        "a moved value is the sanitized one",
        injected.headers["content-type"] == "text/csv",
        repr(injected.headers),
    )


def check_constructors_without_the_header_unchanged() -> None:
    print("\n=== constructors without a Content-Type header ===")
    _expect("Response()", lambda: Response(b"x"), "text/plain; charset=utf-8")
    _expect(
        "Response(content_type=...)",
        lambda: Response(b"x", content_type="image/png"),
        "image/png",
    )
    _expect(
        "Response.json",
        lambda: Response.json({"a": 1}, headers={"X-Trace": "1"}),
        "application/json; charset=utf-8",
    )
    _expect("Response.html", lambda: Response.html("<p/>"), "text/html; charset=utf-8")
    _expect("Response.text", lambda: Response.text("hi"), "text/plain; charset=utf-8")
    here = str(Path(__file__))
    _expect("Response.file", lambda: Response.file(here), guess_content_type(here))
    _expect(
        "Response.file(content_type=...)",
        lambda: Response.file(here, content_type="text/x-script"),
        "text/x-script",
    )


def main() -> bool:
    check_explicit_header_wins_under_any_spelling()
    check_constructors_without_the_header_unchanged()
    return finish()


if __name__ == "__main__":
    run_main(main)
