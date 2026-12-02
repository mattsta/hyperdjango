# hyper-test: unit
"""CSRF checks every cookie-carrying request and lets a key-only machine call through.

A service whose JSON API is called both by machines with an organization key
and by a browser with the session cookie had two choices under the browser
profile, and both were wrong. Leave the API under CSRF, and every key-only
machine call was refused 403: the CSRF middleware sits outside the key
authentication, so it cannot see that a key authenticated the request. Exempt
the API by path (what two services did, and why metering_api ran the API
profile with no CSRF at all), and every session-cookie call to it — a
completion, a plan change, a key mint — was open to a cross-site post riding
the signed-in user's cookie.

The distinction that matters is not the path but the credential. A forged
cross-site request can carry only what the browser attaches on its own — the
session cookie — and cannot set ``Authorization`` or ``X-API-Key``. So
``CSRFMiddleware(session_cookies=...)`` passes an unsafe request that presents
a key and carries no session cookie (its one identity is the key, which the key
authentication then accepts or refuses with 401), and checks everything else.
``use_web_stack(..., WebProfile.BROWSER)`` names the application's session
cookie, so every browser-profile service gets it.

What this proves:

- a key-only POST (``Bearer`` or ``X-API-Key``) passes CSRF;
- the same POST carrying the session cookie is refused, as is a POST with no
  credential and one whose ``Authorization`` is not a bearer key;
- without ``session_cookies`` nothing is exempted (the default is unchanged);
- a browser-profile stack refuses a session-cookie POST without the token and
  admits it with the token, and admits a key-only POST.

Run: uv run hyper-test csrf_key_only_requests
"""

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.web_stack import WebProfile, use_web_stack

SESSION = "sessionid"
SECRET = "csrf-key-only-requests-test-secret-0123456789abcdef"


def _app(csrf: CSRFMiddleware) -> HyperApp:
    app = HyperApp(title="csrf-key-only")
    app.use(csrf)

    @app.post("/write")
    async def write(request):
        return Response.json({"ok": True})

    return app


def test_middleware() -> None:
    client = TestClient(
        _app(CSRFMiddleware(secret=SECRET, session_cookies=frozenset({SESSION})))
    )
    cases = (
        (
            "a bearer key and no session cookie passes",
            {"authorization": "Bearer k1"},
            200,
        ),
        ("an X-API-Key and no session cookie passes", {"x-api-key": "k1"}, 200),
        (
            "a key beside the session cookie is checked, and refused without a token",
            {"authorization": "Bearer k1", "cookie": f"{SESSION}=abc"},
            403,
        ),
        ("no credential at all is refused without a token", {}, 403),
        (
            "an Authorization that is not a bearer key is refused",
            {"authorization": "Basic dXNlcjpwYXNz"},
            403,
        ),
        ("an empty bearer is refused", {"authorization": "Bearer  "}, 403),
    )
    for label, headers, expected in cases:
        status = client.post("/write", json={}, headers=headers).status
        check(label, status == expected, f"{status}, expected {expected}")

    default = TestClient(_app(CSRFMiddleware(secret=SECRET)))
    status = default.post(
        "/write", json={}, headers={"authorization": "Bearer k1"}
    ).status
    check(
        "without session_cookies a key-only request is checked like any other",
        status == 403,
        str(status),
    )


def test_browser_stack() -> None:
    app = HyperApp(title="csrf-browser-stack")
    auth = SessionAuth.from_settings()
    use_web_stack(app, WebProfile.BROWSER, session=auth)

    @app.get("/page")
    async def page(request):
        return Response.json({"ok": True})

    @app.post("/api/write")
    async def write(request):
        return Response.json({"ok": True})

    client = TestClient(app)
    minted = client.get("/page")
    token = ""
    for part in minted.headers.get("set-cookie", "").split(","):
        pair = part.split(";")[0].strip()
        if pair.startswith("csrftoken="):
            token = pair.split("=", 1)[1]
    check(
        "a first visit is handed a CSRF token",
        bool(token),
        minted.headers.get("set-cookie", ""),
    )
    session_cookie = f"{auth.cookie_name}=not-a-session"

    refused = TestClient(app).post(
        "/api/write", json={}, headers={"cookie": session_cookie}
    )
    check(
        "a browser profile refuses a session-cookie POST to the API without the token",
        refused.status == 403,
        str(refused.status),
    )
    admitted = TestClient(app).post(
        "/api/write",
        json={},
        headers={
            "cookie": f"{session_cookie}; csrftoken={token}",
            "x-csrftoken": token,
        },
    )
    check(
        "and admits it carrying the token",
        admitted.status == 200,
        str(admitted.status),
    )
    keyed = TestClient(app).post(
        "/api/write", json={}, headers={"authorization": "Bearer machine-key"}
    )
    check(
        "a key-only machine POST needs no token and no path exemption",
        keyed.status == 200,
        str(keyed.status),
    )


def main() -> bool:
    print("\n── the middleware ──")
    test_middleware()
    print("\n── the browser stack ──")
    test_browser_stack()
    return finish()


if __name__ == "__main__":
    run_main(main)
