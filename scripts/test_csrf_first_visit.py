# hyper-test: e2e
"""A first-time visitor's first POST, on both dispatch paths.

``CSRFMiddleware`` mints a token for a visitor who arrives with no CSRF cookie
and sets it on the response — but the form in that same response is rendered
BEFORE the cookie exists, so unless the token is published on the request the
first POST carries an empty field and is a 403. These checks pin the
publication and the cookie semantics it must not change, through the ASGI
``TestClient`` and through the native server, because a form login that works
in one and not the other is the drift this suite exists to catch.

Run: uv run hyper-test csrf_first_visit
"""

from pathlib import Path

from hyperdjango import HyperApp
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import CSRFMiddleware

CSRF_SECRET = "csrf-first-visit-secret-0123456789"
FORM_TYPE = "application/x-www-form-urlencoded"

app = HyperApp(debug=False)
app.use(CSRFMiddleware(secret=CSRF_SECRET, cookie_httponly=False))


@app.get("/form")
async def form(request):
    """Render the token exactly as a template context processor reads it."""
    token = request.cookies.get("csrftoken", "")
    return Response.html(
        '<form method="post" action="/submit">'
        f'<input type="hidden" name="_csrf_token" value="{token}">'
        "</form>"
    )


@app.get("/public")
async def public(request):
    """A page the same for every client, declared shared-cacheable."""
    return Response.json({"public": True}).cache_control(public=True, max_age=60)


@app.get("/public-then-private")
async def public_then_private(request):
    """``public`` in one Cache-Control spelling, ``private`` in another: the
    response is the client's own (every header counts, not the first)."""
    return Response(
        body=b"{}",
        content_type="application/json",
        headers={"Cache-Control": "public, max-age=60", "cache-control": "private"},
    )


@app.get("/public-no-store")
async def public_no_store(request):
    """``public`` beside ``no-store``: nothing may keep it, so it is not a
    shared answer."""
    return Response.json({}, headers={"cache-control": "public, no-store"})


@app.get("/s-maxage")
async def s_maxage(request):
    """``s-maxage`` alone lets a shared cache store the response."""
    return Response.json({}, headers={"cache-control": "s-maxage=60"})


@app.post("/submit")
async def submit(request):
    """Reached only when the token validated."""
    return {"accepted": True}


def _token_in(html: str) -> str:
    """The token the rendered form carries."""
    marker = 'name="_csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def main() -> bool:
    from e2e_helper import TEST_PORTS, AppRunner, Session, http_post

    from hyperdjango.testing import TestClient
    from hyperdjango.testkit import check, finish

    print("\n── ASGI dispatch path ──")
    client = TestClient(app)
    resp = client.get("/form")
    asgi_token = _token_in(resp.text())
    check(
        "the first response's form carries a real token",
        len(asgi_token) > 40 and "." in asgi_token,
        asgi_token,
    )
    cookie_header = "".join(
        value for key, value in resp.headers.items() if key.lower() == "set-cookie"
    )
    check(
        "the same token is set as the cookie",
        f"csrftoken={asgi_token}" in cookie_header,
        cookie_header,
    )

    posted = client.post(
        "/submit",
        data=f"_csrf_token={asgi_token}",
        headers={"content-type": FORM_TYPE},
    )
    check(
        "the first POST validates with only the form field",
        posted.status == 200 and posted.json() == {"accepted": True},
        f"{posted.status} {posted.text()}",
    )

    missing = client.post(
        "/submit", data="_csrf_token=", headers={"content-type": FORM_TYPE}
    )
    check(
        "an empty token is still refused",
        missing.status == 403,
        f"{missing.status} {missing.text()}",
    )

    shared = TestClient(app).get("/public")
    shared_cookies = [
        value for key, value in shared.headers.items() if key.lower() == "set-cookie"
    ]
    check(
        "a response declared public mints no token onto a first visitor: no "
        "cookie, no Vary: Cookie (a shared cache may keep it)",
        shared.status == 200
        and not shared_cookies
        and "cookie" not in shared.headers.get("vary", "").lower(),
        f"{shared.status} {shared_cookies} {shared.headers}",
    )

    def _minted(path: str) -> bool:
        got = TestClient(app).get(path)
        return got.status == 200 and any(
            key.lower() == "set-cookie" and "csrftoken=" in value
            for key, value in got.headers.items()
        )

    check(
        "a second Cache-Control header saying private makes the response the "
        "client's own: the token is minted",
        _minted("/public-then-private"),
    )
    check(
        "public beside no-store is not shared: the token is minted",
        _minted("/public-no-store"),
    )
    check(
        "s-maxage alone is shared-cacheable: no token minted",
        not _minted("/s-maxage"),
    )

    print("\n── native dispatch path ──")
    with AppRunner(
        "test_csrf_first_visit:app",
        port=TEST_PORTS["csrf_first_visit"],
        readiness_path="/form",
        env={"PYTHONPATH": str(Path(__file__).resolve().parent)},
    ) as runner:
        session = Session(runner.url())
        page = session.get("/form")
        native_token = _token_in(page.body)
        check(
            "the native first response's form carries a real token",
            len(native_token) > 40 and "." in native_token,
            native_token,
        )
        check(
            "the native response sets that same token as the cookie",
            page.cookies.get("csrftoken") == native_token,
            str(page.cookies),
        )

        # Posted WITHOUT an X-CSRFToken header — a browser submitting the
        # rendered form sends the field and the cookie, nothing else — so
        # http_post is used directly rather than Session, which adds the
        # header for its double-submit callers.
        posted = http_post(
            runner.url("/submit"),
            body=f"_csrf_token={native_token}",
            content_type=FORM_TYPE,
            headers={"Cookie": f"csrftoken={native_token}"},
        )
        check(
            "the native first POST validates with only the form field",
            posted.status == 200 and posted.json == {"accepted": True},
            f"{posted.status} {posted.body}",
        )

        second = session.get("/form")
        check(
            "a visitor who already has the cookie gets no new one",
            not second.cookies and _token_in(second.body) == native_token,
            f"{second.cookies} {_token_in(second.body)}",
        )

    return finish()


if __name__ == "__main__":
    from hyperdjango.testkit import run_main

    run_main(main)
