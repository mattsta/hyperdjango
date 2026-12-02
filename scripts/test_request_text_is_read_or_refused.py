#!/usr/bin/env python3
# hyper-test: unit
"""A request body read as text is the text it spells, or a refusal naming why.

``Request.text()`` decoded the body with ``errors="replace"``: bytes that were
not UTF-8 became U+FFFD, so a handler read a value the client never sent and
nothing said so, while ``form()`` and the multipart text fields already refused
the same bytes. It also ignored the ``charset`` the Content-Type named, so a
Latin-1 body was read as UTF-8 (and its accented letters became U+FFFD).

Now the body is decoded with the charset the Content-Type names (UTF-8 when it
names none): bytes that are not text in that charset are the unified 400
naming the charset and the reason, and a charset the server has no text codec
for (an unknown name, or a bytes-to-bytes codec such as ``hex``) is a 415.

Proved here, on the Request itself and through a handler: UTF-8 and a declared
Latin-1 body read as their text; an invalid UTF-8 body and an invalid body in a
declared charset are refused with 400 and no U+FFFD anywhere; an unknown
charset and a non-text codec are refused with 415, the charset named cut to a
fixed length; an empty body is the empty string.

Measured peak RSS: 164 MB (run JSON peak_rss_mb).
"""

from __future__ import annotations

import asyncio

from hyperdjango import HyperApp, Response
from hyperdjango.exceptions import HTTPException
from hyperdjango.request import Request
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def _read(body: bytes, content_type: str | None) -> str | tuple[int, str]:
    """The text, or (status, detail) of the refusal."""
    headers = {} if content_type is None else {"content-type": content_type}
    request = Request(method="POST", path="/", headers=headers, body=body)
    try:
        return asyncio.run(request.text())
    except HTTPException as exc:
        return (exc.status_code, str(exc.detail))


def _on_the_request() -> None:
    print("\n── Request.text() ──")
    check(
        "a UTF-8 body reads as its text",
        _read("naïve ☃".encode(), "text/plain") == "naïve ☃",
    )
    check(
        "no charset named means UTF-8",
        _read("é".encode(), None) == "é",
    )
    check(
        "a declared Latin-1 body reads as Latin-1",
        _read("café".encode("latin-1"), "text/plain; charset=ISO-8859-1") == "café",
    )
    check(
        "a quoted, differently-cased charset parameter is honoured",
        _read("café".encode("latin-1"), 'text/plain; Charset="latin-1"') == "café",
    )
    check("an empty body is the empty string", _read(b"", "text/plain") == "")

    got = _read(b"ok \xff\xfe bad", "text/plain")
    check(
        "an invalid UTF-8 body is a 400 naming the charset",
        isinstance(got, tuple) and got[0] == 400 and "utf-8" in got[1],
        got,
    )
    check(
        "and nothing is replaced with U+FFFD",
        isinstance(got, tuple) and "�" not in got[1],
        got,
    )

    got = _read(b"\x80\x81", "text/plain; charset=ascii")
    check(
        "a body that is not text in its declared charset is a 400",
        isinstance(got, tuple) and got[0] == 400 and "ascii" in got[1],
        got,
    )

    got = _read(b"abc", "text/plain; charset=no-such-codec")
    check(
        "an unknown charset is a 415 naming it",
        isinstance(got, tuple) and got[0] == 415 and "no-such-codec" in got[1],
        got,
    )
    got = _read(b"abc", "text/plain; charset=hex")
    check(
        "a bytes-to-bytes codec is not a text charset: 415",
        isinstance(got, tuple) and got[0] == 415,
        got,
    )
    long_name = "x" * 5000
    got = _read(b"abc", f"text/plain; charset={long_name}")
    check(
        "a hostile charset name is echoed cut short",
        isinstance(got, tuple) and got[0] == 415 and len(got[1]) < 200,
        got if not isinstance(got, tuple) else (got[0], len(got[1])),
    )


app = HyperApp(title="request-text")


@app.post("/echo")
async def echo(request):
    return Response.json({"text": await request.text()})


def _through_a_handler() -> None:
    print("\n── through a handler ──")
    client = TestClient(app)
    r = client.post(
        "/echo",
        data="café".encode("latin-1"),
        headers={"content-type": "text/plain; charset=latin-1"},
    )
    check(
        "the handler reads the declared charset's text",
        r.status == 200 and r.json() == {"text": "café"},
        (r.status, r.text()),
    )
    r = client.post("/echo", data=b"\xc3\x28", headers={"content-type": "text/plain"})
    body = r.json()
    check(
        "an invalid body is the unified 400",
        r.status == 400
        and body.get("status") == 400
        and isinstance(body.get("detail"), str)
        and "utf-8" in body["detail"],
        body,
    )
    r = client.post(
        "/echo", data=b"abc", headers={"content-type": "text/plain; charset=klingon"}
    )
    check(
        "an unknown charset is the unified 415",
        r.status == 415 and r.json().get("status") == 415,
        (r.status, r.text()),
    )


def main() -> bool:
    _on_the_request()
    _through_a_handler()
    return finish()


if __name__ == "__main__":
    run_main(main)
