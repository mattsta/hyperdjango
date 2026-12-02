"""A pool handle that names no pool is no pool, not "whichever one is open".

``retainPoolByHandle`` had two modes, and the acquire path used the forgiving
one: if the handle it was given named nothing, it fell back to the pool this
process configured last, and failing that to the first pool in the registry.
So ``-1`` was a usable handle whose meaning was "whichever database happens to
be open right now" — and it was usable from the FFI and from a natively
registered auto-CRUD route alike.

That is wrong twice over. It is wrong about correctness, in the same way a
route that resolves its database at request time is wrong: in an application
with a primary and a replica, a tenant pool, or any second ``Database`` opened
anywhere in the process, the answer depends on registration order rather than
on what the caller asked for.

And it is wrong about the pool. A connection resolved through the fallback does
not match any thread-owned slot — ``tryThreadOwned`` is keyed by the handle the
caller named — so every request checks a connection out of the pool afresh and
none of them come back through a slot. Under the pool-discipline concurrency
check that produced forty connections in use against sixteen thread slots, nine
acquire timeouts, and nine 500s, on a server whose pool was correctly sized.

The fallback is gone. ``retainPoolByHandle`` resolves the handle it is given or
returns nothing, and every acquire names its pool.

What this proves, over the wire against a live native server that HAS an open
pool — the only configuration in which the fallback could ever fire:

  * a native db route registered with a handle naming no pool refuses, with the
    framework's unified error body, rather than serving a row out of the pool
    that happens to be open. The row it would have served is there, in that
    pool, under that primary key, so a 200 carrying it is the fallback and a
    refusal is the fix.
  * the same route registered with the application's real handle serves the row,
    so the refusal above is about the handle and not about the route.
  * the FFI acquire refuses the same way: a warmup against handle -1 raises
    rather than warming statements on somebody else's connection.
  * the pool's own counters afterwards: every checked-out connection owned by
    exactly one thread slot, nothing waiting, no acquire timed out.

Reverting to the fallback lookup turns the first check into a 200 with the row.

# hyper-test: e2e
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["native_bounds_pool_handle"]
DB_URL = isolated_database_url()

TABLE = "nbph_items"
ROWS = 8

app = HyperApp(title="NativeBoundsPoolHandleFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
    for row_id in range(1, ROWS + 1):
        await db.execute(
            f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)",
            row_id,
            f"row-{row_id}",
        )


# The route bound to the application's own pool, through the supported API.
app.add_db_route(
    "GET", "/named/{id}", table=TABLE, op="select_one", pk_column="id", pk_param="id"
)


@app.on_startup
def _register_unnamed_route() -> None:
    """The same route, registered directly with a handle that names no pool.

    Registered through the raw entry point because ``add_db_route`` resolves an
    alias to a live pool handle at registration and refuses one it cannot
    resolve — which is the point of that API. This is the shape a caller using
    the native entry point directly can still produce, and it must not be
    answered out of whichever pool happens to be open.
    """
    native._db_add_route(
        "GET",
        "/unnamed/{id}",
        "select_one",
        TABLE,
        "id",
        "id",
        "id,label",
        -1,
    )


@app.get("/pool")
async def pool_stats(request):
    """The pool's own bookkeeping, so ownership can be asserted, not assumed."""
    return Response.json(get_db().pool_stats())


@app.get("/warmup-unnamed")
async def warmup_unnamed(request):
    """Ask the FFI to warm statements on a handle that names no pool."""
    try:
        native._db_warmup_statements(-1, [f"SELECT id FROM {TABLE} WHERE id = $1"])
    except (
        Exception
    ) as exc:  # blind-except: the check is which failure, reported as data
        return Response.json({"raised": type(exc).__name__, "detail": str(exc)[:200]})
    return Response.json({"raised": None, "detail": ""})


# ── checks ───────────────────────────────────────────────────────────────────


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


def check_named_route_serves_the_row() -> None:
    response = http_get(url("/named/3"))
    check(
        "a route bound to the application's pool serves its row",
        response.status == 200 and "row-3" in response.body,
        f"status={response.status} body={response.body[:120]!r}",
    )


def check_unnamed_route_refuses() -> None:
    response = http_get(url("/unnamed/3"))
    check(
        "a route whose handle names no pool does not serve a row",
        "row-3" not in response.body,
        f"status={response.status} body={response.body[:120]!r}",
    )
    check(
        "it refuses with a 5xx rather than a plausible success",
        500 <= response.status <= 599,
        f"status={response.status} body={response.body[:120]!r}",
    )
    body = response.object()
    check(
        "the refusal uses the framework's unified error body",
        "detail" in body and field(body, "status", int) == response.status,
        f"body={response.body[:160]!r}",
    )


def check_ffi_acquire_refuses() -> None:
    response = http_get(url("/warmup-unnamed"))
    check("the warmup FFI answers at all", response.status == 200, f"{response.status}")
    if response.status != 200:
        return
    payload = json.loads(response.body)
    check(
        "an FFI acquire on a handle that names no pool raises",
        payload["raised"] is not None,
        f"raised={payload['raised']} detail={payload['detail']!r}",
    )


def check_pool_bookkeeping() -> None:
    response = http_get(url("/pool"))
    check("the pool reports its stats", response.status == 200, f"{response.status}")
    if response.status != 200:
        return
    stats: dict[str, int] = json.loads(response.body)
    check(
        "every checked-out connection is owned by exactly one thread slot",
        stats["in_use"] == stats["thread_owned"],
        f"in_use={stats['in_use']} thread_owned={stats['thread_owned']}",
    )
    check(
        "nothing is left waiting on the pool",
        stats["waiters"] == 0,
        f"waiters={stats['waiters']}",
    )
    check(
        "no acquire timed out",
        stats["timeout_count"] == 0,
        f"timeout_count={stats['timeout_count']}",
    )


def run() -> None:
    check_named_route_serves_the_row()
    check_unnamed_route_refuses()
    check_ffi_acquire_refuses()
    check_pool_bookkeeping()


def main() -> bool:
    print("=" * 70)
    print("Native bounds: every acquire names its pool")
    print("=" * 70)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        f"{Path(__file__).stem}:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL},
    ):
        run()

    return finish()


if __name__ == "__main__":
    run_main(main)
