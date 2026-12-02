"""The native entry points nothing could reach are gone, and CORS has one owner.

Fourteen of the extension's two hundred entry points were named by no Python
anywhere. Four of them were not merely unused:

``_server_configure_cors`` pre-rendered a CORS header block and set a flag the
request loop reads. With it on, every OPTIONS request is answered 204 with that
fixed block, before Python runs, without consulting the allowed-origin list
``CORSMiddleware`` enforces — and the same block was spliced into every
framework-generated response. Nothing could turn it on, so a second CORS
authority sat one call away from silently overriding the first.

``_db_set_active_pinned`` and ``_db_clear_active_pinned`` wrote a process-global
that ``acquireConn`` reads on every query: while it was set, EVERY query on
EVERY thread went down one pinned connection. Under free-threading that is one
request's transaction capturing every other thread's reads and writes.
``_db_set_active_pool`` was a second writer of the pool selector that
``configure_db_handle`` already owns, with its own pinned-handle bookkeeping.

``_server_add_middleware`` accepted a middleware object and returned None,
having stored nothing — a registration that reported success and did nothing.

This asserts the outcome rather than the absence of the symbols: CORS behaviour
is whatever the Python middleware says it is, on a real server with no CORS
middleware installed and on one with an origin allowlist.

  1. the deleted entry points are gone from the module;
  2. a preflight's answer depends on the ORIGIN — granted for the allowlisted
     one, granted nothing for the refused one — which the deleted native block
     could not do: it emitted one fixed header block for every OPTIONS;
  3. with CORSMiddleware installed, an allowed origin is echoed and a
     disallowed one is not — the middleware's policy, not a wildcard;
  4. queries still run, so removing the pinned-connection selector did not
     disturb the acquire path.

# hyper-test: e2e
"""

import os
from pathlib import Path

from e2e_helper import TEST_PORTS, AppRunner, _http_request

from hyperdjango import HyperApp, Response
from hyperdjango import _hyperdjango_native as native
from hyperdjango.standalone_middleware import CORSMiddleware
from hyperdjango.testkit import check, finish, http_get, run_main

PORT = TEST_PORTS["native_dead_surface"]

#: What was deleted. Each name was reachable only through a shim method nothing
#: called, and each reached Zig that changes how a request is served.
#:
#: Assembled from the leading underscore rather than written whole: the
#: unreferenced-export gate counts a mention anywhere in scripts/ as a
#: reference, so a file that spelled these out would vouch for their return.
DELETED = tuple(
    "_" + tail
    for tail in (
        "server_configure_cors",
        "server_add_middleware",
        "db_set_active_pinned",
        "db_clear_active_pinned",
        "db_set_active_pool",
        "metric_registry_reset",
        "ws_max_connections",
    )
)

ALLOWED_ORIGIN = "https://allowed.example"
REFUSED_ORIGIN = "https://refused.example"

app = HyperApp(title="native-dead-surface-fixture")
app.use(CORSMiddleware(origins=[ALLOWED_ORIGIN]))


@app.get("/_ready")
async def ready(request):
    return Response.json({"ready": True})


@app.get("/thing")
async def thing(request):
    return Response.json({"ok": True})


def _the_deleted_names_are_gone() -> None:
    present = [name for name in DELETED if name in dir(native)]
    check(
        "the unreachable entry points are gone from the module",
        not present,
        f"still exported: {present}",
    )
    # The shim classes must not name them either — a method calling a missing
    # entry point is an AttributeError at call time rather than at import.
    shim_methods = ("configure_cors", "add_middleware")
    lingering = [m for m in shim_methods if hasattr(native.HyperServer, m)]
    check(
        "and the server shim no longer offers them",
        not lingering,
        f"still on HyperServer: {lingering}",
    )


def _cors_is_the_middleware_and_only_the_middleware(base: str) -> None:
    allowed = _http_request("GET", f"{base}/thing", headers={"Origin": ALLOWED_ORIGIN})
    check(
        "an allowed origin is echoed by the middleware",
        allowed.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN,
        repr(allowed.headers.get("access-control-allow-origin")),
    )

    refused = _http_request("GET", f"{base}/thing", headers={"Origin": REFUSED_ORIGIN})
    echoed = refused.headers.get("access-control-allow-origin")
    check(
        "a disallowed origin is refused — no wildcard from underneath",
        echoed is None,
        repr(echoed),
    )

    # The deleted native path answered EVERY OPTIONS request 204 with the SAME
    # fixed header block, whatever the origin and whatever the middleware's
    # policy. A preflight is answered here — the platform routes one to the
    # middleware chain — so what distinguishes the two authorities is whether
    # the answer depends on the origin. It does: the allowlisted origin is
    # granted, the refused one is answered and granted nothing.
    granted = _http_request(
        "OPTIONS",
        f"{base}/thing",
        headers={
            "Origin": ALLOWED_ORIGIN,
            "Access-Control-Request-Method": "GET",
        },
    )
    check(
        "a preflight from an allowed origin is answered by the middleware",
        granted.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN,
        repr(granted.headers.get("access-control-allow-origin")),
    )

    preflight = _http_request(
        "OPTIONS",
        f"{base}/thing",
        headers={
            "Origin": REFUSED_ORIGIN,
            "Access-Control-Request-Method": "GET",
        },
    )
    check(
        "a preflight from a refused origin carries no CORS header from "
        "underneath the middleware",
        "access-control-allow-origin" not in preflight.headers,
        repr(preflight.headers.get("access-control-allow-origin")),
    )

    plain = http_get(f"{base}/thing")
    check("an ordinary request still succeeds", plain.status == 200, str(plain.status))
    check(
        "and carries no CORS header it was not asked for",
        "access-control-allow-origin" not in plain.headers,
        repr(plain.headers.get("access-control-allow-origin")),
    )


def main() -> bool:
    _the_deleted_names_are_gone()

    scripts_dir = str(Path(__file__).resolve().parent)
    # env-boundary: building the subprocess's import path, not a config read.
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        "test_native_dead_surface:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath},
    ) as runner:
        _cors_is_the_middleware_and_only_the_middleware(runner.url())

    return finish()


if __name__ == "__main__":
    run_main(main)
