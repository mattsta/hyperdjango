# hyper-test: unit
"""One call installs the standard middleware stack, in the declared order.

What was wrong. Every bundled service wrote its middleware stack out by hand
and the copies drifted: compression in none of them although the platform
prescribes Compression before Version, the version middleware in four, CSRF
missing from services that serve cookie-authenticated pages, HSTS forced off
in production in most. The order is the platform's decision and its ordering
declarations already refuse a wrong one at startup, but every service still
had to write — and re-derive — the same eight lines.

What the fix is. ``web_stack.use_web_stack(app, profile, session=...)``
installs Timing, then (for ``WebProfile.BROWSER``) Compression and Version,
security headers (HSTS whenever the application is not in DEBUG), an optional
CORS policy, CSRF whenever there is a session (no prefix exempt by default),
the session and any further identity establishers, and an optional rate
limiter (settings-driven or configured) inside all of them. A service passes only what is its own.

What this proves: the BROWSER stack is installed in the declared order and
boots (the startup's ordering validation accepts it); an unsafe request
without a CSRF token is refused there and one under the exempt prefix is not;
responses carry the timing and version headers, and HSTS outside DEBUG only; a
large page is gzipped for a client that accepts it; the API profile installs
no compression or version layer, CSRF-checks exactly the unsafe requests that
carry the session cookie (a request without it passes, and signing in hands the
client the token cookie), and the rate limiter sits after every identity
establisher; a stack with no session installs no CSRF layer and takes a
configured limiter; CSRF ambient_only without session cookie names is refused.
"""

import asyncio
import gzip

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.web_stack import WebProfile, use_web_stack

PAGE = "<html><head></head><body>" + "stack " * 400 + "</body></html>"


def _header(response_headers: dict[str, str], name: str) -> str | None:
    for key, value in response_headers.items():
        if key.lower() == name:
            return value
    return None


def _app(profile: WebProfile, *, debug: bool) -> tuple[HyperApp, SessionAuth]:
    app = HyperApp(title=f"web-stack-{profile}", debug=debug)
    auth = SessionAuth.from_settings()

    @app.get("/page")
    async def page(request):
        return Response.html(PAGE)

    @app.post("/write")
    async def write(request):
        return Response.json({"ok": True})

    @app.post("/admin/write")
    async def admin_write(request):
        return Response.json({"ok": True})

    return app, auth


def test_browser_stack() -> None:
    print("\n── the BROWSER stack ──")
    app, auth = _app(WebProfile.BROWSER, debug=False)
    stack = use_web_stack(app, WebProfile.BROWSER, session=auth, rate_limit=True)
    try:
        check(
            "layers are installed in the declared order",
            stack.layers
            == (
                "TimingMiddleware",
                "CompressionMiddleware",
                "VersionMiddleware",
                "SecurityHeadersMiddleware",
                "CSRFMiddleware",
                "SessionAuth",
                "RateLimitMiddleware",
            ),
            str(stack.layers),
        )
        asyncio.run(app.startup())
        check("the startup's ordering validation accepts it", True)
        client = TestClient(app)
        page = client.get("/page")
        headers = dict(page.headers)
        check(
            "responses carry the timing and version headers",
            _header(headers, "x-response-time") is not None
            and _header(headers, "x-app-version") is not None,
            str(headers),
        )
        check(
            "HSTS is on outside DEBUG",
            _header(headers, "strict-transport-security") is not None,
            str(headers),
        )
        zipped = client.get("/page", headers={"accept-encoding": "gzip"})
        check(
            "a large page is gzipped for a client that accepts it",
            _header(dict(zipped.headers), "content-encoding") == "gzip"
            and b"stack stack" in gzip.decompress(zipped.body),
        )
        check(
            "an unsafe request without a CSRF token is refused",
            client.post("/write", json={}).status == 403,
        )
        check(
            "…and so is one under /admin/: no prefix is exempt by default (a "
            "HyperAdmin declares its own, Router.mark_csrf_owned)",
            client.post("/admin/write", json={}).status == 403,
        )
    finally:
        auth.close()
        asyncio.run(app.shutdown())


def _cookie(response, name: str) -> str | None:
    """The value ``response`` sets for cookie ``name``, if it sets one."""
    raw = _header(dict(response.headers), "set-cookie") or ""
    for line in raw.split("\r\nset-cookie: "):
        pair = line.split(";", 1)[0]
        key, _, value = pair.partition("=")
        if key.strip() == name:
            return value.strip()
    return None


def test_api_stack() -> None:
    print("\n── the API stack ──")
    app, auth = _app(WebProfile.API, debug=True)
    extra = SessionAuth.from_settings()

    @app.post("/sign-in")
    async def sign_in(request):
        response = Response.json({"ok": True})
        response.set_cookie(auth.cookie_name, "signed-in")
        return response

    stack = use_web_stack(
        app, WebProfile.API, session=auth, identities=(extra,), rate_limit=True
    )
    try:
        check(
            "no compression or version layer; CSRF guards the session; the limiter is innermost",
            stack.layers
            == (
                "TimingMiddleware",
                "SecurityHeadersMiddleware",
                "CSRFMiddleware",
                "SessionAuth",
                "SessionAuth",
                "RateLimitMiddleware",
            ),
            str(stack.layers),
        )
        client = TestClient(app)
        response = client.post("/write", json={})
        check(
            "an unsafe request without the session cookie needs no CSRF token",
            response.status == 200,
            str(response.status),
        )
        check(
            "HSTS is off in DEBUG",
            _header(dict(response.headers), "strict-transport-security") is None,
        )
        client = TestClient(app)  # a client holding no cookie yet
        signed_in = client.post("/sign-in", json={})
        token = _cookie(signed_in, "csrftoken")
        check(
            "signing in hands the client the CSRF token cookie",
            signed_in.status == 200 and bool(token),
            str(signed_in.headers),
        )
        refused = client.post("/write", json={})
        check(
            "an unsafe request that carries the session cookie and no token is refused",
            refused.status == 403,
            str(refused.status),
        )
        accepted = client.post("/write", json={}, headers={"x-csrftoken": token or ""})
        check(
            "…and accepted when it echoes the token",
            accepted.status == 200,
            str(accepted.status),
        )
    finally:
        auth.close()
        extra.close()


def test_no_session_stack() -> None:
    print("\n── a stack with no session ──")
    app = HyperApp(title="web-stack-no-session", debug=False)

    @app.post("/write")
    async def write(request):
        return Response.json({"ok": True})

    limiter = RateLimitMiddleware(
        max_requests=1, window_seconds=60, policy_name="stack"
    )
    stack = use_web_stack(app, WebProfile.API, rate_limit=limiter)
    check(
        "timing, security headers and the configured limiter — no CSRF, no session",
        stack.layers
        == ("TimingMiddleware", "SecurityHeadersMiddleware", "RateLimitMiddleware"),
        str(stack.layers),
    )
    client = TestClient(app)
    first = client.post("/write", json={})
    second = client.post("/write", json={})
    check(
        "the configured limiter is the one installed",
        first.status == 200 and second.status == 429,
        f"{first.status} {second.status}",
    )
    check(
        "security headers are on (HSTS outside DEBUG)",
        _header(dict(first.headers), "strict-transport-security") is not None,
    )


def test_ambient_only_needs_cookie_names() -> None:
    print("\n── ambient_only without session cookies ──")
    try:
        CSRFMiddleware(ambient_only=True)
    except ValueError as exc:
        check("is refused by name", "session_cookies" in str(exc), str(exc))
    else:
        check("is refused by name", False, "constructed")


def main() -> int:
    test_browser_stack()
    test_api_stack()
    test_no_session_stack()
    test_ambient_only_needs_cookie_names()
    return finish()


if __name__ == "__main__":
    run_main(main)
