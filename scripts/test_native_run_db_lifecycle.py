"""A database-backed app served natively leaves no pool and no changed default behind.

# hyper-test: e2e

Run: uv run hyper-test native_run_db_lifecycle

What was wrong
--------------
``HyperApp._run_native`` configured the native server's database by calling
``get_db()`` before the startup ran. With no process default installed, that
built a second ``Database`` from ``DATABASE_URL``, opened a pool reference and
installed it as the default. The startup then connected ``app.db`` and adopted
it as the default, displacing the one just built; the shutdown disconnected
``app.db`` and put the displaced one back — still connected. Every native run
left one pool reference held to process exit, and every in-process restart
added another. And to close that stray, the shutdown disconnected whatever the
process default was at the time, so when a harness had installed a default of
its own on another schema, the application's shutdown closed the harness's
pool out from under it.

What the fix is
---------------
``_run_native`` runs the startup first and hands the native server the pool of
``app.db``, the one the startup connected, so no second Database is built. The
shutdown disconnects only ``app.db``; the process default is someone else's
unless the startup adopted it, and then it is ``app.db``.

What this proves
----------------
* With no default installed, two native runs in this process each leave the
  pool registry holding exactly the references it held before the run, and the
  process default unset.
* With a harness default on another schema installed, a native run leaves that
  default installed, connected, and answering a query.

Runs the native server in a background thread of this process (the pool
registry and the default database are per-process state). Memory: one small
app and two runs; the run JSON records a peak RSS of 226 MB.
"""

import asyncio
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

import hyperdjango.database as database_mod  # noqa: E402
from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()
PORT = TEST_PORTS["native_run_db_lifecycle"]

app = HyperApp(title="native-run-db-lifecycle", database=DB_URL)


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


def _pool_refs() -> int:
    """References the pool registry holds across every pool, right now."""
    with database_mod._pool_registry_lock:
        return sum(refs for _handle, refs in database_mod._pool_registry.values())


def _answers(port: int) -> bool:
    request = (
        f"GET /ping HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    )
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as conn:
            conn.settimeout(1.0)
            conn.sendall(request.encode())
            received = b""
            while chunk := conn.recv(65536):
                received += chunk
        return b"pong" in received
    except OSError:
        return False


def _serve_once() -> bool:
    """Start the app natively in a thread, wait until it answers, stop it."""
    server = threading.Thread(
        target=app.run,
        kwargs={"host": "127.0.0.1", "port": PORT},
        name="native-run-db-lifecycle",
        daemon=True,
    )
    server.start()
    deadline = time.monotonic() + 30.0
    served = False
    while time.monotonic() < deadline and server.is_alive():
        if _answers(PORT):
            served = True
            break
        time.sleep(0.05)
    native._server_shutdown()
    server.join(timeout=30.0)
    return served and not server.is_alive()


def test_no_pool_left_behind() -> None:
    set_db(None)
    before = _pool_refs()
    for attempt in (1, 2):
        check(f"run {attempt} served and stopped", _serve_once())
        check(
            f"run {attempt} left the pool registry as it found it",
            _pool_refs() == before,
            f"before={before} after={_pool_refs()}",
        )
        check(
            f"run {attempt} left no process default installed",
            database_mod._db is None,
            repr(database_mod._db),
        )


def test_harness_default_survives() -> None:
    harness = Database(DB_URL, search_path="public")
    asyncio.run(harness.connect())
    set_db(harness)
    try:
        check("run with a harness default served and stopped", _serve_once())
        check("the harness default is still installed", database_mod._db is harness)
        check("the harness default is still connected", harness.pool_handle is not None)
        answer = asyncio.run(harness.query_val("SELECT 1"))
        check("the harness default still answers", answer == 1, repr(answer))
    finally:
        set_db(None)
        asyncio.run(harness.disconnect())


def main() -> bool:
    test_no_pool_left_behind()
    test_harness_default_survives()
    return finish()


if __name__ == "__main__":
    run_main(main)
