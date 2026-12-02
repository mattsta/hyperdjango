# hyper-test: unit
"""``SessionAuth.login_and_redirect`` answers with a redirect.

What was wrong. ``login_and_redirect`` and ``login_async_and_redirect`` took
the caller's response, signed the session in on it, worked out where the
browser should go next (``?next=`` when safe, else LOGIN_REDIRECT_URL) into a
local — and returned the caller's response untouched. The computed URL was
never used: a handler that called the helper answered the sign-in POST with
whatever status its own response had (a 200) and no ``Location``, so the
browser stayed on the form.

Why it mattered. The method's one job beyond ``login`` is the redirect; a
helper named for it that does not redirect leaves every caller's sign-in
flow broken, silently.

What this proves. Both helpers return a 303 whose ``Location`` is the
request's ``?next=`` when it is a same-site path, LOGIN_REDIRECT_URL when there
is none, and LOGIN_REDIRECT_URL (never the target) for an absolute,
protocol-relative or backslash ``next``; the response carries the session
cookie, and the cookie authenticates the next request.
"""

from urllib.parse import quote

from hyperdjango.app import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main

SECRET = "login-and-redirect-secret-0123456789abcdef"
HOME = "/dashboard/"
USER = {"id": 41, "username": "redirected"}


def build_app(auth: SessionAuth) -> HyperApp:
    app = HyperApp()
    app.use(auth)

    @app.post("/signin-sync")
    async def signin_sync(request):
        return auth.login_and_redirect(dict(USER), request)

    @app.post("/signin-async")
    async def signin_async(request):
        return await auth.login_async_and_redirect(dict(USER), request)

    @app.get("/me")
    async def me(request):
        user = request.user
        return Response.json(
            {"id": user.id if user is not None else None},
        )

    return app


def check_flow(route: str) -> None:
    auth = SessionAuth(secret=SECRET)
    client = TestClient(build_app(auth))

    plain = client.post(route)
    check(
        f"{route}: a sign-in with no next is a 303 to LOGIN_REDIRECT_URL",
        plain.status == 303 and plain.headers.get("location") == HOME,
        f"{plain.status} {plain.headers.get('location')!r}",
    )
    check(
        f"{route}: the redirect carries the session cookie",
        auth.cookie_name in plain.headers.get("set-cookie", ""),
        plain.headers.get("set-cookie", ""),
    )
    signed_in = client.get("/me").json()
    check(
        f"{route}: the cookie it set authenticates the next request",
        signed_in["id"] == USER["id"],
        str(signed_in),
    )

    target = "/posts/7?tab=comments"
    followed = TestClient(build_app(auth)).post(f"{route}?next={quote(target)}")
    check(
        f"{route}: a same-site next is where the 303 goes",
        followed.status == 303 and followed.headers.get("location") == target,
        f"{followed.status} {followed.headers.get('location')!r}",
    )

    for hostile in ("https://evil.example/", "//evil.example/", "/\\evil.example"):
        refused = TestClient(build_app(auth)).post(
            f"{route}?next={quote(hostile, safe='')}"
        )
        check(
            f"{route}: next={hostile!r} is not followed off-site",
            refused.status == 303 and refused.headers.get("location") == HOME,
            f"{refused.status} {refused.headers.get('location')!r}",
        )


def main() -> int:
    with override_setting("LOGIN_REDIRECT_URL", HOME):
        check_flow("/signin-sync")
        check_flow("/signin-async")
    return finish()


if __name__ == "__main__":
    run_main(main)
