# hyper-test: unit
"""One authority for an exception's HTTP status, agreed on the wire.

Four mechanisms declared an exception's status: raise an ``HTTPException``,
put an ``http_status`` int on the class, call ``register_exception_status``,
or register an ``@app.exception_handler``. The module docstring named two of
them, described the first as reading "an ``http_status`` int attribute on the
class/instance" when the resolver only ever read the class, and never mentioned
the handler — which outranks all three. The attribute protocol had zero users
anywhere in the framework or the shipped services.

That combination is how an exception ends up a 500. An author wanting a 409
reads the docstring, picks the mechanism that reads like a protocol, writes
``self.http_status = 409`` where the rest of the exception's state lives, and
gets a 500: an instance attribute was never consulted, nothing errors, and
nothing warns.

So the attribute is gone and ``register_exception_status`` is the one way a
foreign exception declares a status. This test goes through a real
``HyperApp`` and ``TestClient`` — the wire, not the mapper — because the
boundary walks the mechanisms in its own order and the question is what a
CLIENT is told, in both ``debug`` modes and with and without a catch-all
handler installed.

What it proves:

  * Each surviving route — a raised ``HTTPException``, a registered type, a
    registered handler — puts ITS status and the unified ``{"detail","status"}``
    body on the wire.
  * They agree: a type registered as 409 answers 409 whichever of the others is
    also in play, and a handler registered for that same type wins, which is
    the stated precedence.
  * An ``http_status`` attribute — on the class OR on the instance, the two
    spellings the old docstring conflated — declares nothing, and the response
    is a 500 that leaks neither the attribute nor the message. A mechanism that
    half-works is worse than one that does not exist, so this is pinned.
  * Nothing about any of it depends on ``debug``.

Restoring the deleted hook makes the ``http_status`` checks fail: the
class-attribute route answers 418 instead of 500.

Run: uv run hyper-test exception_status_authority
"""

from hyperdjango import HyperApp
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.response import Response
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.reads import JSONObject, parse_json_object
from hyperdjango.testkit.reads import field as read_field


class RegisteredConflict(Exception):
    """Declares 409 the one supported way."""


class HandledFault(Exception):
    """Declares 409 by registration AND has a handler — the handler wins."""


class ClassAttrStatus(Exception):
    """Carries the deleted protocol attribute on the CLASS."""

    http_status = 418


class InstanceAttrStatus(Exception):
    """Carries the deleted protocol attribute on the INSTANCE.

    This is the spelling the old module docstring advertised and the resolver
    never read, which is the whole reason the mechanism is gone.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.http_status = 418


register_exception_status(RegisteredConflict, 409)
register_exception_status(HandledFault, 409)


def _build(debug: bool, *, catch_all: bool) -> TestClient:
    app = HyperApp(title="exception-status-authority", debug=debug)

    if catch_all:

        @app.exception_handler(Exception)
        async def shape_server_faults(request, exc):
            return Response.json({"detail": "Internal server error"}, status=500)

    @app.exception_handler(HandledFault)
    async def handle_fault(request, exc):
        return Response.json({"detail": "handled", "status": 403}, status=403)

    @app.get("/raised")
    async def raised(request):
        raise HTTPException(429, "slow down")

    @app.get("/registered")
    async def registered(request):
        raise RegisteredConflict("tenant already has an owner")

    @app.get("/handled")
    async def handled(request):
        raise HandledFault("registered 409, handled 403")

    @app.get("/class-attr")
    async def class_attr(request):
        raise ClassAttrStatus("teapot on the class")

    @app.get("/instance-attr")
    async def instance_attr(request):
        raise InstanceAttrStatus("teapot on the instance")

    return TestClient(app)


def _json(response: TestResponse) -> JSONObject:
    """The body as a JSON object; a body that is not one fails here, naming
    what it held."""
    return parse_json_object(response.text())


def _unified(body: JSONObject, status: int) -> bool:
    """The platform's error body: a detail string and the matching status int.
    A missing or mistyped ``detail``/``status`` fails at its read."""
    read_field(body, "detail", str)
    return read_field(body, "status", int) == status


def exercise(debug: bool, catch_all: bool) -> None:
    label = f"debug={debug} catch_all={catch_all}"
    print(f"\n── {label} ──")
    client = _build(debug, catch_all=catch_all)

    response = client.get("/raised")
    body = _json(response)
    check(
        f"a raised HTTPException answers 429 ({label})",
        response.status == 429 and _unified(body, 429),
        f"{response.status} {response.text()[:160]}",
    )
    check(
        f"and carries its own detail ({label})",
        read_field(body, "detail", str) == "slow down",
        str(body),
    )

    response = client.get("/registered")
    body = _json(response)
    check(
        f"a registered type answers 409 with the unified body ({label})",
        response.status == 409 and _unified(body, 409),
        f"{response.status} {response.text()[:160]}",
    )
    check(
        f"and an unsafe message does not reach the client ({label})",
        "tenant already has an owner" not in response.text(),
        response.text()[:160],
    )

    response = client.get("/handled")
    body = _json(response)
    check(
        f"a handler registered for the type outranks its 409 ({label})",
        response.status == 403 and read_field(body, "detail", str) == "handled",
        f"{response.status} {response.text()[:160]}",
    )

    for path, where in (("/class-attr", "class"), ("/instance-attr", "instance")):
        response = client.get(path)
        text = response.text()
        check(
            f"an http_status on the {where} declares nothing — 500 ({label})",
            response.status == 500,
            f"{response.status} {text[:160]}",
        )
        check(
            f"and the {where} attribute's value never reaches the client ({label})",
            "418" not in text,
            text[:200],
        )
        if not debug:
            check(
                f"and in production the message does not leak ({label}, {where})",
                "teapot" not in text,
                text[:200],
            )


def main() -> bool:
    for debug in (False, True):
        for catch_all in (False, True):
            exercise(debug, catch_all)
    return finish()


if __name__ == "__main__":
    run_main(main)
