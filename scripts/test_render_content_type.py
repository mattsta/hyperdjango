"""A rendered template carries the content type its caller asked for.

# hyper-test: unit

What was wrong
--------------
``shortcuts.render(request, name, ctx, content_type=...)`` accepted a content
type and dropped it: ``HyperApp.render`` always built ``Response.html``, so a
view rendering a plain-text or XML template asked for ``text/plain`` or
``application/xml`` and served ``text/html; charset=utf-8``.

What the fix is
---------------
``HyperApp.render`` takes ``content_type`` (default
``text/html; charset=utf-8``) and the shortcut passes it through. The body is
the rendered text encoded as UTF-8, so the header goes through
``response.rendered_content_type``: a text type without a charset gains
``; charset=utf-8``, a type already declaring UTF-8 is kept as written, a
binary type is left bare, and a type naming any other charset (or an empty
type) is refused by name before the template renders.

What this proves, by outcome
----------------------------
The default is HTML with UTF-8. ``text/plain`` and ``application/xml`` through
the shortcut and through the app come back as those types with the UTF-8
charset, and the body is the UTF-8 bytes of the rendered text. A declared
UTF-8 charset is kept verbatim. A latin-1 charset and an empty type are
refused, naming the charset / the emptiness.

Measured peak RSS: ~160 MB (run JSON ``peak_rss_mb``).
"""

import shutil

from hyperdjango.app import HyperApp
from hyperdjango.request import Request
from hyperdjango.shortcuts import render
from hyperdjango.testkit import check, finish, run_main, scratch_dir

TEMPLATE = "<note>{{ word }}</note>"
WORD = "café"


def _refused(app: HyperApp, request: Request, content_type: str) -> str:
    try:
        render(request, "note.xml", {"word": WORD}, content_type=content_type)
    except ValueError as exc:
        return str(exc)
    return ""


def _renders(app: HyperApp) -> None:
    request = Request(method="GET", path="/note")
    request.app = app
    expected_body = f"<note>{WORD}</note>".encode()

    default = render(request, "note.xml", {"word": WORD})
    check(
        "the default is HTML with UTF-8",
        default.headers["content-type"] == "text/html; charset=utf-8",
        default.headers["content-type"],
    )

    plain = render(request, "note.xml", {"word": WORD}, content_type="text/plain")
    check(
        "text/plain through the shortcut is served as text/plain, UTF-8",
        plain.headers["content-type"] == "text/plain; charset=utf-8",
        plain.headers["content-type"],
    )
    check("and its body is the UTF-8 rendering", plain.body == expected_body)

    xml = app.render("note.xml", {"word": WORD}, content_type="application/xml")
    check(
        "application/xml through the app is served as application/xml, UTF-8",
        xml.headers["content-type"] == "application/xml; charset=utf-8",
        xml.headers["content-type"],
    )
    check("and its body is the UTF-8 rendering", xml.body == expected_body)

    declared = render(
        request, "note.xml", {"word": WORD}, content_type='text/csv; charset="UTF-8"'
    )
    check(
        "a declared UTF-8 charset is kept as written",
        declared.headers["content-type"] == 'text/csv; charset="UTF-8"',
        declared.headers["content-type"],
    )

    bare = render(
        request,
        "note.xml",
        {"word": WORD},
        content_type="application/octet-stream",
        status=201,
    )
    check(
        "a binary type is left bare, with the status the caller asked for",
        bare.headers["content-type"] == "application/octet-stream"
        and bare.status == 201,
        f"{bare.headers['content-type']} {bare.status}",
    )

    latin = _refused(app, request, "text/plain; charset=latin-1")
    check(
        "a non-UTF-8 charset is refused by name",
        "latin-1" in latin and "UTF-8" in latin,
        latin,
    )
    empty = _refused(app, request, "  ; charset=utf-8")
    check("an empty media type is refused by name", "empty" in empty, empty)


def main() -> bool:
    tmp = scratch_dir("render_content_type")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        (tmp / "note.xml").write_text(TEMPLATE, encoding="utf-8")
        _renders(HyperApp(title="render-ct", templates=str(tmp)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
