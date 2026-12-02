# hyper-test: unit
"""A cookie header the caller passes to TestClient is the one the app receives.

What was wrong. ``TestClient.request`` built the cookie header from its jar
whenever the jar held anything, and wrote it over the ``cookie`` header the
caller passed. A test that meant to send one exact header — a hostile one, a
second identity's — silently sent the jar instead, once any earlier response
had set a cookie. The bounds fuzz's over-the-ceiling cookie header stopped
reaching the application as soon as the API stack began minting the CSRF
token cookie, and the refusal it checks for could no longer happen.

What the fix is. The jar supplies the cookie header only when the caller names
none (in any letter case). ``TestClient.cookie(name)`` reads the jar, so a test
replays a session cookie or echoes a CSRF token without reaching into it.

What this proves: ``cookie()`` returns a jarred value and ``None`` for an unset
name; with a cookie in the jar, a request with no cookie header
sends the jar; a request with ``cookie`` or ``Cookie`` sends exactly that
header and nothing from the jar.
"""

from hyperdjango import HyperApp
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def _app() -> HyperApp:
    app = HyperApp(title="testclient-cookie-header")

    @app.get("/set")
    async def set_cookie(request):
        response = Response.json({"ok": True})
        response.set_cookie("jarred", "from-jar")
        return response

    @app.get("/echo")
    async def echo(request):
        return Response.json(dict(request.cookies))

    return app


def main() -> int:
    client = TestClient(_app())
    client.get("/set")
    check(
        "cookie() reads the jar: a set cookie, and None for an unset one",
        client.cookie("jarred") == "from-jar" and client.cookie("absent") is None,
    )
    check(
        "with no cookie header, the jar is sent",
        client.get("/echo").json() == {"jarred": "from-jar"},
    )
    check(
        "a lower-case cookie header the caller passes is sent as given",
        client.get("/echo", headers={"cookie": "mine=1"}).json() == {"mine": "1"},
    )
    check(
        "…and so is one spelled Cookie",
        client.get("/echo", headers={"Cookie": "mine=2"}).json() == {"mine": "2"},
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
