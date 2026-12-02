"""CORS preflight reaches the middleware chain, on both dispatch paths.

What was wrong. A browser sends any non-simple cross-origin request (a JSON
POST, anything carrying Authorization) as two requests: an ``OPTIONS``
preflight carrying ``Access-Control-Request-Method``, then the real one — and
only if the preflight is answered with the right headers. An application does
not register an ``OPTIONS`` route for each path; the documented arrangement is
``app.use(CORSMiddleware(...))``, which answers preflight from the middleware
chain. On the native Zig server the chain never saw it: the radix trie is keyed
by method, ``OPTIONS /thing`` matched no handler, and the server answered 404
before any Python ran. ``GET /thing`` with an ``Origin`` header got correct
policy headers on the way out, so CORS looked configured and working while
every non-simple cross-origin call failed at the preflight.

Why it mattered. That is the whole of CORS for a browser client: a 404
preflight means the browser never sends the real request. The platform once had
a native CORS short-circuit, but nothing could turn it on and it was deleted, so
there was no working preflight on the production serving path at all.

The authority, stated in ``CORSMiddleware``'s docstring and docs/middleware.md:
an ``OPTIONS`` carrying ``Access-Control-Request-Method`` is a preflight and is
dispatched to the middleware chain for the path it names, resolved
method-agnostically — the path is served by some method, or the 404 stands. A
plain ``OPTIONS`` without that header is an ordinary request and keeps its old
meaning: per-method lookup, 404 when nothing is registered.

What this proves, over the wire against a live native server and in-process
against the ASGI path, for the same app object:

  * a preflight to a GET-only route is answered 204 with
    ``Access-Control-Allow-Methods`` / ``-Origin`` / ``-Headers`` / ``-Max-Age``
    from the configured policy;
  * a preflight from an origin the policy does not allow is refused BY THE
    POLICY — answered, with no ``Access-Control-Allow-Origin`` — not 404;
  * a preflight to a path no method serves is still 404;
  * a plain ``OPTIONS`` with no ``Access-Control-Request-Method`` is still 404
    on a GET-only route, with and without CORS installed;
  * the two dispatch paths return the same status for every one of those.

Reverting the dispatch change fails on the first one: the preflight goes back
to 404 and carries no CORS headers.
"""

# hyper-test: e2e

import http.client
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.standalone_middleware import CORSMiddleware  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["cors_preflight"]
BARE_PORT = TEST_PORTS["cors_preflight_bare"]

ALLOWED = "https://allowed.example"
DENIED = "https://evil.example"

# ── App under test: CORS installed, one GET-only route ───────────────────────
app = HyperApp(title="CorsPreflightFixture")
app.use(
    CORSMiddleware(
        origins=[ALLOWED],
        methods=["GET", "POST"],
        headers=["X-Custom", "Content-Type"],
        max_age=600,
    )
)


@app.get("/thing")
async def thing(request):
    return {"ok": True}


# ── Companion app: identical routes, NO CORS middleware ──────────────────────
bare_app = HyperApp(title="CorsPreflightBareFixture")


@bare_app.get("/thing")
async def bare_thing(request):
    return {"ok": True}


# ── Wire + in-process fetchers ───────────────────────────────────────────────


def native_fetch(
    port: int, method: str, path: str, headers: dict[str, str]
) -> tuple[int, dict[str, str]]:
    """One request to the live native server → (status, lowercased headers)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}
    finally:
        conn.close()


def asgi_fetch(
    client: TestClient, method: str, path: str, headers: dict[str, str]
) -> tuple[int, dict[str, str]]:
    """The same request through the in-process ASGI path."""
    response = client.request(method, path, headers=headers)
    return response.status, {k.lower(): v for k, v in response.headers.items()}


def preflight_headers(origin: str, request_method: str = "POST") -> dict[str, str]:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": request_method,
        "Access-Control-Request-Headers": "X-Custom",
    }


# ── The corpus ───────────────────────────────────────────────────────────────


def check_allowed_preflight(label: str, status: int, headers: dict[str, str]) -> None:
    """A preflight from an allowed origin: answered 204, with the policy."""
    check(
        f"{label}: preflight to a GET-only route is 204", status == 204, f"got {status}"
    )
    check(
        f"{label}: Access-Control-Allow-Origin echoes the allowed origin",
        headers.get("access-control-allow-origin") == ALLOWED,
        f"got {headers.get('access-control-allow-origin')!r}",
    )
    methods = headers.get("access-control-allow-methods", "")
    check(
        f"{label}: Access-Control-Allow-Methods carries the configured methods",
        "GET" in methods and "POST" in methods,
        f"got {methods!r}",
    )
    allow_headers = headers.get("access-control-allow-headers", "")
    check(
        f"{label}: Access-Control-Allow-Headers carries the configured headers",
        "X-Custom" in allow_headers,
        f"got {allow_headers!r}",
    )
    check(
        f"{label}: Access-Control-Max-Age is the configured age",
        headers.get("access-control-max-age") == "600",
        f"got {headers.get('access-control-max-age')!r}",
    )
    check(
        f"{label}: the response varies by Origin",
        "origin" in headers.get("vary", "").lower(),
        f"got {headers.get('vary')!r}",
    )


def check_denied_preflight(label: str, status: int, headers: dict[str, str]) -> None:
    """A preflight from a disallowed origin: refused by the POLICY, not routing."""
    check(
        f"{label}: a disallowed origin is refused by the policy, not by a 404",
        status != 404,
        f"got {status}",
    )
    check(
        f"{label}: no Access-Control-Allow-Origin is granted",
        "access-control-allow-origin" not in headers,
        f"got {headers.get('access-control-allow-origin')!r}",
    )


def run(port: int, bare_port: int) -> None:
    client = TestClient(app)
    bare_client = TestClient(bare_app)

    # 1. Preflight to a GET-only route — the case that was 404 on native.
    n_status, n_headers = native_fetch(
        port, "OPTIONS", "/thing", preflight_headers(ALLOWED)
    )
    check_allowed_preflight("native", n_status, n_headers)
    a_status, a_headers = asgi_fetch(
        client, "OPTIONS", "/thing", preflight_headers(ALLOWED)
    )
    check_allowed_preflight("asgi", a_status, a_headers)
    check(
        "both paths agree on the allowed preflight status",
        n_status == a_status,
        f"native={n_status} asgi={a_status}",
    )

    # 2. Preflight from an origin the policy does not allow.
    n_status, n_headers = native_fetch(
        port, "OPTIONS", "/thing", preflight_headers(DENIED)
    )
    check_denied_preflight("native", n_status, n_headers)
    a_status, a_headers = asgi_fetch(
        client, "OPTIONS", "/thing", preflight_headers(DENIED)
    )
    check_denied_preflight("asgi", a_status, a_headers)
    check(
        "both paths agree on the denied preflight status",
        n_status == a_status,
        f"native={n_status} asgi={a_status}",
    )

    # 3. Preflight to a path no method serves — 404 stays right.
    n_status, _ = native_fetch(
        port, "OPTIONS", "/nothing-serves-this", preflight_headers(ALLOWED)
    )
    check(
        "native: preflight to an unserved path is 404",
        n_status == 404,
        f"got {n_status}",
    )
    a_status, _ = asgi_fetch(
        client, "OPTIONS", "/nothing-serves-this", preflight_headers(ALLOWED)
    )
    check(
        "asgi: preflight to an unserved path is 404", a_status == 404, f"got {a_status}"
    )

    # 4. A plain OPTIONS with no Access-Control-Request-Method is not a
    #    preflight and keeps its old meaning: no OPTIONS route, 404.
    n_status, _ = native_fetch(port, "OPTIONS", "/thing", {"Origin": ALLOWED})
    check(
        "native: a plain OPTIONS on a GET-only route is 404",
        n_status == 404,
        f"got {n_status}",
    )
    a_status, _ = asgi_fetch(client, "OPTIONS", "/thing", {"Origin": ALLOWED})
    check(
        "asgi: a plain OPTIONS on a GET-only route is 404",
        a_status == 404,
        f"got {a_status}",
    )

    # 5. The simple-request path is untouched: GET with an Origin still gets
    #    its policy headers (this is what looked healthy while preflight 404'd).
    n_status, n_headers = native_fetch(port, "GET", "/thing", {"Origin": ALLOWED})
    check(
        "native: a simple GET still carries the policy",
        n_status == 200,
        f"got {n_status}",
    )
    check(
        "native: a simple GET echoes the allowed origin",
        n_headers.get("access-control-allow-origin") == ALLOWED,
        f"got {n_headers.get('access-control-allow-origin')!r}",
    )

    # 6. An app with NO CORS middleware answers a preflight exactly as before:
    #    nothing in the chain claims it, so the unserved method is a 404. This
    #    is what keeps the reach mechanism from turning every path into a 204.
    n_status, _ = native_fetch(
        bare_port, "OPTIONS", "/thing", preflight_headers(ALLOWED)
    )
    check(
        "native, no CORS installed: a preflight is still 404",
        n_status == 404,
        f"got {n_status}",
    )
    a_status, _ = asgi_fetch(
        bare_client, "OPTIONS", "/thing", preflight_headers(ALLOWED)
    )
    check(
        "asgi, no CORS installed: a preflight is still 404",
        a_status == 404,
        f"got {a_status}",
    )


def main() -> bool:
    # The server subprocess imports THIS module and serves the same app
    # objects, so both dispatch paths are given structurally identical input.
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem

    with (
        AppRunner(f"{module}:app", port=PORT, env={"PYTHONPATH": pythonpath}),
        AppRunner(f"{module}:bare_app", port=BARE_PORT, env={"PYTHONPATH": pythonpath}),
    ):
        run(PORT, BARE_PORT)
    return finish()


if __name__ == "__main__":
    run_main(main)
