"""A native auto-CRUD route refuses in the same shape as the rest of the server.

What was wrong. ``handleDbRoute`` answered every failure with a body it spelled
itself — ``{"error": "Not found"}``, ``{"error": "Query failed"}``, ``{"error":
"Invalid JSON"}`` — while every other error the native server originates goes
through ``sendErrorResponse`` and comes out as the platform's unified
``{"detail", "status"}``. So the one path in the server that answers a request
without entering Python was also the one path whose errors a client had to
parse differently: no ``status`` field, a key nothing else uses, and no way to
tell a 404 from a 500 except by the status line.

The gate that exists to prevent exactly this could not see it. ``handleDbRoute``
is handed its writers as function POINTERS — the caller splices per-request CORS
headers the responder knows nothing about — and the by-site native scan
enumerated writers by NAME, so it walked past every one of those calls and
reported a clean file it had never read. The scan now follows a pointer by its
SIGNATURE, and ``tests/test_error_contract.py`` asserts db.zig's site count so
losing them again fails loudly instead of passing quietly.

What this proves, on the wire against a live native server: a row that is not
there, a query that cannot run, and a body that is not JSON each come back with
the status they should and the unified body — a ``detail`` string, a ``status``
integer matching the status line, and no ``error`` key — with
``application/json`` on all three.

Reverting the routing through the error writer fails every body check here, and
reverting the scan's pointer-following fails the gate's own site assertions.
"""

# hyper-test: e2e

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import E2EResponse, http_get, http_post  # noqa: E402
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["db_route_error_contract"]
DB_URL = isolated_database_url()

TABLE = "dbec_items"
#: A table nothing creates, so the statement built against it fails at the
#: server rather than in the route's own argument checks.
MISSING_TABLE = "dbec_no_such_table"


app = HyperApp(title="DbRouteErrorContractFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
    await db.execute(f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)", 1, "widget")


app.add_db_route(
    "GET", "/items/{id}", table=TABLE, op="select_one", pk_column="id", pk_param="id"
)
# A custom query carries its SQL in `table` — this one names a table that does
# not exist, which is the cheapest way to make the route's query fail for real.
app.add_db_route(
    "GET",
    "/broken",
    table=f"SELECT * FROM {MISSING_TABLE}",
    op="custom_query",
    pk_column="",
    pk_param="",
)
app.add_db_route(
    "POST",
    "/items",
    table=TABLE,
    op="insert",
    pk_column="id",
    pk_param="id",
    columns="id,label",
)


# ── The corpus ───────────────────────────────────────────────────────────────


def check_unified(label: str, response: E2EResponse, status: int) -> None:
    """One refusal, judged the way a client would have to parse it."""
    check(
        f"{label} answers {status}", response.status == status, f"got {response.status}"
    )
    check(
        f"{label} is served as JSON",
        "application/json" in response.headers.get("content-type", ""),
        f"got {response.headers.get('content-type')!r}",
    )
    body = response.object()
    check(
        f"{label} carries a detail string",
        field(body, "detail", str) != "",
        f"got {body!r}",
    )
    check(
        f"{label} carries the status as an integer matching the status line",
        field(body, "status", int) == status,
        f"got {body!r}",
    )
    check(
        f"{label} carries no bespoke error key",
        "error" not in body,
        f"got {body!r}",
    )


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


def run() -> None:
    check_unified("a row that is not there", http_get(url("/items/999")), 404)
    check_unified("a query that cannot run", http_get(url("/broken")), 500)
    check_unified(
        "a body that is not JSON",
        http_post(url("/items"), body="not json at all"),
        400,
    )

    # The success it refuses FROM: a route that answers nothing correctly makes
    # every refusal above meaningless.
    ok = http_get(url("/items/1"))
    check("the same route serves a row it has", ok.status == 200, f"got {ok.status}")
    check("and the row is the row", '"label"' in ok.body, f"got {ok.body[:200]!r}")


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL}
    with AppRunner(f"{module}:app", port=PORT, env=env):
        run()
    return finish()


if __name__ == "__main__":
    run_main(main)
