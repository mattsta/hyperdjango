"""A native auto-CRUD route is usable from a browser, and still runs no middleware.

What was wrong. ``app.add_db_route(...)`` registers a route the Zig server
answers from the PostgreSQL wire without entering Python, so the middleware
chain never sees it. Two things followed. The path had no ``OPTIONS`` entry
point, because it appears in no Python router and the native preflight sweep
walks the Python routes — so a preflight to it was answered 404 and a browser
never sent the real request. And the real request, when a browser did send a
simple one, came back with no ``Access-Control-Allow-Origin``, so the browser
discarded the response it had just been given. An auto-CRUD route is for data
that is already public — a published article, a product catalogue — which is
exactly the data a browser client fetches cross-origin, and it could not.

Why it mattered. Configuring ``CORSMiddleware`` and registering an auto-CRUD
route produced an endpoint that worked from curl and from a server, and failed
from every browser, with nothing in the configuration to point at.

The authority, stated in ``add_db_route``'s docstring, ``CORSMiddleware``'s and
docs/middleware.md: an auto-CRUD route runs NO middleware — no auth, no rate
limiting, no CSRF, no tenancy — and the two response headers it does carry are
configuration rendered into the native responder at startup, the static
security-header block and the CORS answer ``CORSMiddleware`` itself would have
written for the request's ``Origin``. Its preflight is the exception and is not
on that path at all: it is dispatched into the chain like every other
preflight, where the middleware answers it. Routing the whole request through
the chain instead was measured and rejected —
``scripts/bench_db_route_dispatch.py`` puts the cheapest possible chain twin at
32.4k rps against the native route's 115.0k, so the chain costs 71.8% of the
throughput the route exists to provide.

What this proves, over the wire against live native servers:

  * a preflight to an auto-CRUD path from an allowed origin is 204 carrying the
    configured origin, methods, headers, max-age and ``Vary: Origin``;
  * the actual cross-origin GET is 200 carrying ``Access-Control-Allow-Origin``
    for that origin — and so is the route's own 404 for a missing row;
  * the response is still framed as the native responder framed it: one
    ``Content-Type``, and no header name sent twice;
  * an origin the allowlist refuses is granted nothing, on both the preflight
    and the actual request, and is refused by the policy rather than by a 404;
  * a wildcard policy answers every request, including one carrying no
    ``Origin`` at all, exactly as ``CorsPolicy.resolve`` does;
  * with no CORS middleware installed nothing changed: a preflight is 404 and
    an actual request carries no CORS headers;
  * a plain ``OPTIONS`` (no ``Access-Control-Request-Method``) is still 404 —
    the entry point did not turn the path into a blanket 204;
  * and the fact the documentation states about everything else: a
    ``RateLimitMiddleware`` whose quota the auto-CRUD path would exhaust many
    times over never counts one of those requests, while the ordinary route
    beside it is throttled by the same limiter.

Reverting the native splice fails every allow-origin check on an actual
request; reverting the preflight entry point fails the preflight checks with a
404; routing the requests through the chain instead fails the rate-limit check.
"""

# hyper-test: e2e

import http.client
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.ratelimit import RateLimitMiddleware  # noqa: E402
from hyperdjango.standalone_middleware import CORSMiddleware  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

PORT = TEST_PORTS["db_route_cors"]
WILDCARD_PORT = TEST_PORTS["db_route_cors_wildcard"]
BARE_PORT = TEST_PORTS["db_route_cors_bare"]

DB_URL = isolated_database_url()

ALLOWED = "https://allowed.example"
DENIED = "https://evil.example"

# The limiter's quota. The auto-CRUD probe below sends more than this many
# requests, so a single counted one would exhaust it.
QUOTA = 30
NATIVE_PROBE = 40

TABLE_MAIN = "dbrc_items"
TABLE_WILD = "dbrc_wild_items"
TABLE_BARE = "dbrc_bare_items"


async def _seed(table: str) -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {table}")
    await db.execute(f"CREATE TABLE {table} (id int primary key, label text)")
    await db.execute(f"INSERT INTO {table} (id, label) VALUES ($1, $2)", 1, "widget")


# ── App under test: an allowlist policy, a limiter, and both kinds of route ──
app = HyperApp(title="DbRouteCorsFixture", database=DB_URL)
app.use(
    CORSMiddleware(
        origins=[ALLOWED],
        methods=["GET", "POST"],
        headers=["X-Custom", "Content-Type"],
        max_age=600,
    )
)
app.use(RateLimitMiddleware(max_requests=QUOTA, window_seconds=60))


@app.on_startup
async def _seed_main() -> None:
    await _seed(TABLE_MAIN)


app.add_db_route(
    "GET",
    "/items/{id}",
    table=TABLE_MAIN,
    op="select_one",
    pk_column="id",
    pk_param="id",
)


@app.get("/chain")
async def chain(request):
    """An ordinary route, so the limiter's reach can be seen at all."""
    return Response.json({"ok": True})


# ── Companion: a wildcard policy, which answers regardless of Origin ─────────
wild_app = HyperApp(title="DbRouteCorsWildcardFixture", database=DB_URL)
wild_app.use(CORSMiddleware(origins=["*"]))


@wild_app.on_startup
async def _seed_wild() -> None:
    await _seed(TABLE_WILD)


wild_app.add_db_route(
    "GET",
    "/items/{id}",
    table=TABLE_WILD,
    op="select_one",
    pk_column="id",
    pk_param="id",
)


# ── Companion: no CORS middleware at all — nothing may have changed ──────────
bare_app = HyperApp(title="DbRouteCorsBareFixture", database=DB_URL)


@bare_app.on_startup
async def _seed_bare() -> None:
    await _seed(TABLE_BARE)


bare_app.add_db_route(
    "GET",
    "/items/{id}",
    table=TABLE_BARE,
    op="select_one",
    pk_column="id",
    pk_param="id",
)


# ── Wire fetcher ─────────────────────────────────────────────────────────────


def fetch_raw(
    port: int, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, list[tuple[str, str]]]:
    """One request to a live native server → (status, header lines in order).

    The line LIST, not a dict: splicing a rendered block into a response that
    already frames its own headers can emit a name twice, and a dict hides
    exactly that.
    """
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        response.read()
        return response.status, [(k.lower(), v) for k, v in response.getheaders()]
    finally:
        conn.close()


def fetch(
    port: int, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str]]:
    """One request to a live native server → (status, lowercased headers)."""
    status, lines = fetch_raw(port, method, path, headers)
    return status, dict(lines)


def preflight_headers(origin: str, request_method: str = "GET") -> dict[str, str]:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": request_method,
        "Access-Control-Request-Headers": "X-Custom",
    }


# ── The corpus ───────────────────────────────────────────────────────────────


def check_preflight(port: int) -> None:
    status, headers = fetch(port, "OPTIONS", "/items/1", preflight_headers(ALLOWED))
    check("preflight to an auto-CRUD path is 204", status == 204, f"got {status}")
    check(
        "preflight echoes the allowed origin",
        headers.get("access-control-allow-origin") == ALLOWED,
        f"got {headers.get('access-control-allow-origin')!r}",
    )
    methods = headers.get("access-control-allow-methods", "")
    check(
        "preflight carries the configured methods",
        "GET" in methods and "POST" in methods,
        f"got {methods!r}",
    )
    check(
        "preflight carries the configured headers",
        "X-Custom" in headers.get("access-control-allow-headers", ""),
        f"got {headers.get('access-control-allow-headers')!r}",
    )
    check(
        "preflight carries the configured max-age",
        headers.get("access-control-max-age") == "600",
        f"got {headers.get('access-control-max-age')!r}",
    )
    check(
        "preflight varies by Origin",
        "origin" in headers.get("vary", "").lower(),
        f"got {headers.get('vary')!r}",
    )

    status, headers = fetch(port, "OPTIONS", "/items/1", preflight_headers(DENIED))
    check(
        "a refused origin's preflight is answered by the policy, not a 404",
        status != 404,
        f"got {status}",
    )
    check(
        "a refused origin's preflight is granted nothing",
        "access-control-allow-origin" not in headers,
        f"got {headers.get('access-control-allow-origin')!r}",
    )

    status, _ = fetch(port, "OPTIONS", "/items/1", {"Origin": ALLOWED})
    check(
        "a plain OPTIONS on an auto-CRUD path is still 404",
        status == 404,
        f"got {status}",
    )

    status, _ = fetch(port, "OPTIONS", "/nothing/1", preflight_headers(ALLOWED))
    check(
        "a preflight to a path nothing serves is still 404",
        status == 404,
        f"got {status}",
    )


def check_actual_request(port: int) -> None:
    status, headers = fetch(port, "GET", "/items/1", {"Origin": ALLOWED})
    check("the auto-CRUD row is served", status == 200, f"got {status}")
    check(
        "the auto-CRUD response echoes the allowed origin",
        headers.get("access-control-allow-origin") == ALLOWED,
        f"got {headers.get('access-control-allow-origin')!r}",
    )
    check(
        "the auto-CRUD response varies by Origin",
        "origin" in headers.get("vary", "").lower(),
        f"got {headers.get('vary')!r}",
    )
    check(
        "the auto-CRUD response is still framed correctly",
        headers.get("content-type", "").startswith("application/json"),
        f"got {headers.get('content-type')!r}",
    )

    # The spliced block sits inside a response the native writer already framed,
    # so it must carry the policy and NOTHING the writer had already said.
    _, lines = fetch_raw(port, "GET", "/items/1", {"Origin": ALLOWED})
    repeated = sorted(
        {n for n in (n for n, _ in lines) if [x for x, _ in lines].count(n) > 1}
    )
    check(
        "no header is sent twice on an auto-CRUD response",
        not repeated,
        f"repeated: {repeated}",
    )

    # The responder's OWN 404 is a response the middleware would have decorated,
    # and a browser has to be able to read the status to act on it.
    status, headers = fetch(port, "GET", "/items/999999", {"Origin": ALLOWED})
    check("a missing row is the route's 404", status == 404, f"got {status}")
    check(
        "the route's 404 carries the policy too",
        headers.get("access-control-allow-origin") == ALLOWED,
        f"got {headers.get('access-control-allow-origin')!r}",
    )

    status, headers = fetch(port, "GET", "/items/1", {"Origin": DENIED})
    check("a refused origin is still served the row", status == 200, f"got {status}")
    check(
        "a refused origin is granted nothing on the actual response",
        "access-control-allow-origin" not in headers,
        f"got {headers.get('access-control-allow-origin')!r}",
    )


def check_wildcard(port: int) -> None:
    status, headers = fetch(port, "GET", "/items/1", {"Origin": DENIED})
    check("wildcard policy serves the row", status == 200, f"got {status}")
    check(
        "wildcard policy grants any origin the literal *",
        headers.get("access-control-allow-origin") == "*",
        f"got {headers.get('access-control-allow-origin')!r}",
    )
    check(
        "wildcard policy does not vary by Origin",
        "origin" not in headers.get("vary", "").lower(),
        f"got {headers.get('vary')!r}",
    )

    # CorsPolicy.resolve answers a wildcard for an EMPTY origin too, so the
    # native lookup has to as well or the two disagree about the same policy.
    status, headers = fetch(port, "GET", "/items/1")
    check(
        "wildcard policy serves a request with no Origin",
        status == 200,
        f"got {status}",
    )
    check(
        "wildcard policy grants * to a request carrying no Origin",
        headers.get("access-control-allow-origin") == "*",
        f"got {headers.get('access-control-allow-origin')!r}",
    )


def check_bare(port: int) -> None:
    status, headers = fetch(port, "GET", "/items/1", {"Origin": ALLOWED})
    check(
        "with no CORS installed the row is still served", status == 200, f"got {status}"
    )
    check(
        "with no CORS installed no policy headers appear",
        "access-control-allow-origin" not in headers,
        f"got {headers.get('access-control-allow-origin')!r}",
    )
    status, _ = fetch(port, "OPTIONS", "/items/1", preflight_headers(ALLOWED))
    check(
        "with no CORS installed a preflight is 404, as it always was",
        status == 404,
        f"got {status}",
    )


def check_no_middleware_runs(port: int) -> None:
    """The documented fact about everything that is NOT CORS.

    The limiter's quota is exhausted several times over by the auto-CRUD probe.
    If one of those requests entered the chain, the ordinary route beside it
    would already be throttled when it is asked next.
    """
    statuses = {fetch(port, "GET", "/items/1")[0] for _ in range(NATIVE_PROBE)}
    check(
        f"{NATIVE_PROBE} auto-CRUD requests against a quota of {QUOTA} are all served",
        statuses == {200},
        f"got statuses {sorted(statuses)}",
    )

    status, _ = fetch(port, "GET", "/chain")
    check(
        "the ordinary route's quota was not spent by the auto-CRUD requests",
        status == 200,
        f"got {status}",
    )

    throttled = False
    for _ in range(QUOTA + 5):
        if fetch(port, "GET", "/chain")[0] == 429:
            throttled = True
            break
    check(
        "the same limiter does throttle the ordinary route",
        throttled,
        "no 429 — the limiter is not actually enforcing, so the pass above proves nothing",
    )


def run() -> None:
    check_preflight(PORT)
    check_actual_request(PORT)
    check_wildcard(WILDCARD_PORT)
    check_bare(BARE_PORT)
    # Last: it deliberately exhausts the limiter for the rest of the window.
    check_no_middleware_runs(PORT)


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    # HYPER_LOAD_TEST would disable the limiter outright, and the limiter is how
    # this file proves what does NOT run.
    env = {
        "PYTHONPATH": pythonpath,
        "DATABASE_URL": DB_URL,
        "HYPER_LOAD_TEST": "0",
    }

    with (
        AppRunner(f"{module}:app", port=PORT, env=env),
        AppRunner(f"{module}:wild_app", port=WILDCARD_PORT, env=env),
        AppRunner(f"{module}:bare_app", port=BARE_PORT, env=env),
    ):
        run()
    return finish()


if __name__ == "__main__":
    run_main(main)
