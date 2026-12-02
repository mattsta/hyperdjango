"""Every native worker builds its per-thread state at boot, not on its first request.

A freshly booted server paid for each worker's lazily built state on that
worker's first request — its event loop, the database connection the pool pins
to it — so the first requests after every boot were the slow ones (HyperNews
`/`: first request ~140x the steady state, the first ten ~4x).

The native server now runs a start hook on each worker thread, on its own
thread state, before the worker takes any work (``_server_set_worker_start``):
the platform's warm-up first (the event loop; the pinned connection when the
application's database is open), then the application's ``on_worker_start``
hooks. So, read through an endpoint before anything else asked for it:

* the application's hook ran once on every worker thread, and the platform's
  warm-up had already installed that thread's event loop;
* with an open database, the pool already holds one thread-owned connection
  per worker — no request has touched the database yet.

With ``WORKER_WARMUP`` off the application's hooks still run, and the platform's
warm-up does not: the loop and the connection are built lazily, as before.

    uv run hyper-test worker_start
"""

# hyper-test: e2e

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field  # noqa: E402

WORKERS = 4

_APP = """
import threading
from hyperdjango import HyperApp, Response
from hyperdjango.database import open_db
from hyperdjango.native._coro import _thread_loops
from hyperdjango._hyperdjango_native import _db_pool_stats

app = HyperApp(title="worker-start"{database})
started: dict[int, bool] = {{}}
lock = threading.Lock()


@app.on_worker_start
def record() -> None:
    with lock:
        started[threading.get_ident()] = threading.get_ident() in _thread_loops


@app.get("/started")
async def started_view(request):
    with lock:
        seen = dict(started)
    db = open_db()
    owned = -1 if db is None else _db_pool_stats(db._pool_handle)["thread_owned"]
    return Response.json(
        {{
            "workers": len(seen),
            "loops_ready": sum(1 for ready in seen.values() if ready),
            "this_thread_started": threading.get_ident() in seen,
            "thread_owned": owned,
        }}
    )


app.run(host="127.0.0.1", port={port})
"""


def _started(port: int, database: str, warmup: bool = True) -> dict[str, int | bool]:
    source = _APP.format(
        port=port, database=f", database={database!r}" if database else ""
    )
    runner = AppRunner(
        app_source=source,
        port=port,
        readiness_path="/started",
        env={
            "HYPER_THREAD_POOL_SIZE": str(WORKERS),
            "HYPER_WORKER_WARMUP": "1" if warmup else "0",
        },
    )
    with runner:
        body = http_get(f"http://127.0.0.1:{port}/started").expect(200)
        return {
            "workers": field(body, "workers", int),
            "loops_ready": field(body, "loops_ready", int),
            "this_thread_started": field(body, "this_thread_started", bool),
            "thread_owned": field(body, "thread_owned", int),
        }


def main() -> bool:
    print("\n── no database ──")
    plain = _started(TEST_PORTS["worker_start_plain"], "")
    check(
        f"the hook ran once on each of the {WORKERS} workers",
        plain["workers"] == WORKERS and plain["this_thread_started"] is True,
        str(plain),
    )
    check(
        "each worker's event loop was installed before its hooks ran",
        plain["loops_ready"] == WORKERS,
        str(plain),
    )
    check(
        "no database was opened for an application without one",
        plain["thread_owned"] == -1,
        str(plain),
    )

    print("\n── with an open database ──")
    with_db = _started(TEST_PORTS["worker_start_db"], isolated_database_url())
    check(
        "every worker took its pinned connection at boot",
        with_db["workers"] == WORKERS and with_db["thread_owned"] >= WORKERS,
        str(with_db),
    )

    print("\n── WORKER_WARMUP off ──")
    off = _started(
        TEST_PORTS["worker_start_off"], isolated_database_url(), warmup=False
    )
    check(
        "the application's hooks still run on every worker",
        off["workers"] == WORKERS,
        str(off),
    )
    check(
        "but no worker built its loop or took a connection at boot",
        off["loops_ready"] == 0 and off["thread_owned"] < WORKERS,
        str(off),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
