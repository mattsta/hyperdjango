# hyper-test: unit
"""A registered exception status survives ``debug=True``.

``register_exception_status`` is the ONE way a foreign exception declares the
HTTP status it means — an authorization failure is a 403, a policy conflict a
409 — and ``exception_to_response`` honours it. The application's own boundary
must honour it too, in both modes: with ``debug=True`` the debug traceback page
used to swallow every non-``HTTPException`` into a 500, so a declared 4xx became
a server error precisely where the developer was most likely to see it, while
production returned the correct status. A status that depends on ``DEBUG`` is
not a contract.

What is pinned here, for ``debug=True`` and ``debug=False`` alike:

  1. A registered 4xx returns ITS status with the safe detail body.
  2. A second registered 4xx, under a status nothing else here uses, does the
     same.
  3. An UNMAPPED exception is still a 500, and still renders the debug page for
     a client that asked for HTML (a server fault is where a traceback belongs,
     and the page is for the browser looking at it) — while a client that asked
     for no page gets the same unified body it would get in production.
  4. A registered 5xx keeps its status, and the same two answers by client.
  5. A registered exception's own message is NOT surfaced unless the
     registration marked it safe — debug mode may show the traceback, but the
     JSON contract does not change shape.
  6. A custom ``app.exception_handler`` still wins over both.
  7. A bare ``@app.exception_handler(Exception)`` — the catch-all a service
     ships to shape its 500s — is the LAST fallback, not the first word: it
     never turns a declared 409/404/402 or an ``HTTPException`` into a 500,
     and a handler registered for the exception's own class outranks it.

Run: uv run hyper-test exception_debug_status
"""

from hyperdjango import HyperApp
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.response import Response
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.reads import JSONObject, parse_json_object
from hyperdjango.testkit.reads import field as read_field


class PolicyConflict(Exception):
    """A declared 409 whose message is NOT safe to surface."""


class SafeNotFound(Exception):
    """A declared 404 whose message IS safe to surface."""


class DeclaredUnavailable(Exception):
    """A declared 5xx — status honoured, traceback still worth showing."""


class DeclaredPayment(Exception):
    """A declared 402 — same mechanism, a status nothing else in here uses."""


register_exception_status(PolicyConflict, 409)
register_exception_status(SafeNotFound, 404, safe_detail=True)
register_exception_status(DeclaredUnavailable, 503)
register_exception_status(DeclaredPayment, 402)


def _build(debug: bool, *, catch_all: bool = False) -> TestClient:
    app = HyperApp(title="exception-debug-status", debug=debug)

    if catch_all:
        # The shape a real service ships (services/full_stack/app.py): one
        # handler for everything, meant as the last word on a server fault.
        @app.exception_handler(Exception)
        async def handle_everything(request, exc):

            return Response.json({"detail": "Internal server error"}, status=500)

    @app.get("/conflict")
    async def conflict(request):
        raise PolicyConflict("tenant 42 already has an owner")

    @app.get("/missing")
    async def missing(request):
        raise SafeNotFound("no such organization")

    @app.get("/protocol")
    async def protocol(request):
        raise DeclaredPayment("payment required")

    @app.get("/unavailable")
    async def unavailable(request):
        raise DeclaredUnavailable("the upstream is down")

    @app.get("/http")
    async def http(request):
        raise HTTPException(429, "slow down")

    @app.get("/boom")
    async def boom(request):
        raise RuntimeError("internal detail xyzzy")

    return TestClient(app)


def _json(response: TestResponse) -> JSONObject:
    """The body as a JSON object; a body that is not one fails here, naming
    what it held."""
    return parse_json_object(response.text())


def test_mode(debug: bool) -> None:
    print(f"\n── debug={debug} ──")
    client = _build(debug)

    response = client.get("/conflict")
    body = _json(response)
    check(
        f"a registered 409 returns 409 (debug={debug})",
        response.status == 409,
        f"{response.status} {response.text()[:120]}",
    )
    check(
        f"with the unified body (debug={debug})",
        read_field(body, "status", int) == 409
        and read_field(body, "detail", str) == "Conflict",
        str(body),
    )
    check(
        f"and no unsafe message leaks (debug={debug})",
        "tenant 42" not in response.text(),
    )

    response = client.get("/missing")
    body = _json(response)
    check(
        f"a registered safe_detail 404 surfaces its message (debug={debug})",
        response.status == 404
        and read_field(body, "detail", str) == "no such organization",
        f"{response.status} {body}",
    )

    response = client.get("/protocol")
    body = _json(response)
    check(
        f"a second registered status is honoured (debug={debug})",
        response.status == 402 and read_field(body, "status", int) == 402,
        f"{response.status} {body}",
    )

    response = client.get("/unavailable")
    check(
        f"a registered 503 keeps its status (debug={debug})",
        response.status == 503,
        str(response.status),
    )
    if debug:
        page = client.get("/unavailable", headers={"accept": "text/html"})
        check(
            "a declared 5xx still renders the traceback page for a browser",
            "Traceback" in page.text(),
            page.text()[:160],
        )
        check(
            "and the same 5xx keeps the unified body for a client wanting no page",
            read_field(_json(response), "status", int) == 503,
            response.text()[:160],
        )

    response = client.get("/boom")
    check(
        f"an unmapped error is still a 500 (debug={debug})",
        response.status == 500,
        str(response.status),
    )
    if debug:
        page = client.get("/boom", headers={"accept": "text/html"})
        check(
            "an unmapped error still renders the traceback page for a browser",
            "Traceback" in page.text() and "RuntimeError" in page.text(),
            page.text()[:160],
        )
        check(
            "and a client that asked for no page gets the unified 500, not the page",
            _json(response) == {"detail": "Internal Server Error", "status": 500},
            response.text()[:160],
        )
    else:
        check(
            "and in production it leaks nothing",
            "xyzzy" not in response.text(),
            response.text()[:160],
        )


def test_catch_all_mode(debug: bool) -> None:
    """A bare ``@app.exception_handler(Exception)`` is a fallback, not a veto.

    Registering one is how a service shapes its 500s. It must not silently
    reclassify every exception that declared a status of its own: a 409 that
    became a 500 because somebody added a catch-all is a contract broken from
    a distance, and invisible until a client complains.
    """
    print(f"\n── catch-all handler, debug={debug} ──")
    client = _build(debug, catch_all=True)

    response = client.get("/conflict")
    body = _json(response)
    check(
        f"a registered 409 outranks the catch-all (debug={debug})",
        response.status == 409 and read_field(body, "status", int) == 409,
        f"{response.status} {response.text()[:160]}",
    )
    response = client.get("/missing")
    body = _json(response)
    check(
        f"a registered safe 404 outranks the catch-all (debug={debug})",
        response.status == 404
        and read_field(body, "detail", str) == "no such organization",
        f"{response.status} {body}",
    )
    response = client.get("/protocol")
    check(
        f"a registered 402 outranks the catch-all (debug={debug})",
        response.status == 402,
        f"{response.status} {response.text()[:160]}",
    )

    response = client.get("/http")
    body = _json(response)
    check(
        f"an HTTPException outranks the catch-all (debug={debug})",
        response.status == 429 and read_field(body, "detail", str) == "slow down",
        f"{response.status} {body}",
    )

    # A declared 5xx and an unmapped error are server faults: exactly what the
    # catch-all was registered for, in both modes — it replaces the debug page.
    response = client.get("/unavailable")
    check(
        f"a declared 5xx reaches the catch-all (debug={debug})",
        response.status == 500
        and read_field(_json(response), "detail", str) == "Internal server error",
        f"{response.status} {response.text()[:160]}",
    )
    response = client.get("/boom")
    check(
        f"an unmapped error reaches the catch-all (debug={debug})",
        response.status == 500
        and read_field(_json(response), "detail", str) == "Internal server error",
        f"{response.status} {response.text()[:160]}",
    )
    check(
        f"the catch-all replaces the debug traceback page (debug={debug})",
        "Traceback" not in response.text(),
        response.text()[:160],
    )


def test_specific_handler_outranks_catch_all() -> None:
    """Between two matching handlers, the more specific registration wins."""
    print("\n── A specific handler outranks a catch-all ──")
    app = HyperApp(title="exception-catch-all-order", debug=False)

    @app.exception_handler(Exception)
    async def handle_everything(request, exc):
        return Response.json({"detail": "generic"}, status=500)

    @app.exception_handler(PolicyConflict)
    async def handle_conflict(request, exc):
        return Response.json({"detail": "specific"}, status=418)

    @app.get("/conflict")
    async def conflict(request):
        raise PolicyConflict("nope")

    @app.get("/boom")
    async def boom(request):
        raise RuntimeError("no handler of its own")

    client = TestClient(app)
    response = client.get("/conflict")
    check(
        "the handler registered for the exception's own class wins",
        response.status == 418,
        f"{response.status} {response.text()[:120]}",
    )
    response = client.get("/boom")
    check(
        "an exception with no specific handler still reaches the catch-all",
        response.status == 500
        and read_field(_json(response), "detail", str) == "generic",
        f"{response.status} {response.text()[:120]}",
    )


def test_custom_handler_still_wins() -> None:
    print("\n── A custom handler outranks the registry ──")
    app = HyperApp(title="exception-debug-handler", debug=True)

    @app.exception_handler(PolicyConflict)
    async def handle(request, exc):

        return Response.json({"detail": "handled", "status": 418}, status=418)

    @app.get("/conflict")
    async def conflict(request):
        raise PolicyConflict("nope")

    response = TestClient(app).get("/conflict")
    check(
        "the registered handler wins over the registered status",
        response.status == 418,
        f"{response.status} {response.text()[:120]}",
    )


def main() -> bool:
    test_mode(True)
    test_mode(False)
    test_catch_all_mode(True)
    test_catch_all_mode(False)
    test_specific_handler_outranks_catch_all()
    test_custom_handler_still_wins()
    return finish()


if __name__ == "__main__":
    run_main(main)
