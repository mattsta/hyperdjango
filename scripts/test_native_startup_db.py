# hyper-test: e2e
"""A startup hook that touches ``app.db`` works on BOTH serving paths.

``HyperApp`` boots two ways — the ASGI lifespan and the native Zig server — and
for a long time only the first of them connected the application's database
before running the ``on_startup`` hooks. Every hook that queries ``app.db``
(the organizations installer's DDL, an application's own seed or schema check)
therefore worked under a lifespan and died with "Database not connected" on the
native server: the path the application is actually deployed on, and the one
no in-process ``TestClient`` test can see.

Both paths now run one shared startup routine, and this file holds them to the
same answer:

  1. Under the native Zig server (``AppRunner``), a hook that SELECTs through
     ``app.db`` completes and the route reporting what it read serves 200.
  2. Through the ASGI lifespan, the same application, the same hook, the same
     result — and no hook is asked to connect anything itself.
  3. Shutdown is symmetric: the lifespan's shutdown disconnects the pool the
     startup connected, after the shutdown hooks have run.

The fixture application lives in this file and is imported by the spawned
server, so what boots natively is exactly what boots in-process.

Run: uv run hyper-test native_startup_db
"""

import asyncio
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, nullable  # noqa: E402

# From the shared registry, so HYPER_TEST_PORT_OFFSET shifts it with every
# other server port. As a literal it was also another file's reserved port.
PORT = TEST_PORTS["native_startup_db"]

# env-boundary: suite-local database locator, the same one every e2e file here
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# What the startup hook managed to do, in the process that ran it.
STARTUP: dict[str, object] = {"queried": None, "error": ""}

app = HyperApp(title="native-startup-db", database=DB_URL)


@app.on_startup
async def _query_the_database() -> None:
    """Read through ``app.db`` — no connect() of its own, deliberately.

    This is the shape every real startup hook has: it assumes the framework
    handed it a usable pool. If the boot sequence did not connect one, this
    raises and the server never becomes ready.
    """
    try:
        STARTUP["queried"] = await app.db.query_val("SELECT 1")
    # blind-except: the fixture reports the failure through its route instead
    # of aborting the boot, so the test can name what went wrong
    except Exception as exc:
        STARTUP["error"] = f"{type(exc).__name__}: {exc}"


@app.get("/startup")
async def startup_report(request):
    """What the startup hook saw."""
    return {"queried": STARTUP["queried"], "error": STARTUP["error"]}


def _reset() -> None:
    STARTUP["queried"] = None
    STARTUP["error"] = ""


class Lifespan:
    """Drives the ASGI lifespan protocol the way a real ASGI server does.

    One long-lived call to the application, messages pushed in as the test
    reaches each phase — not two independent calls, which is a protocol the
    application never actually sees.
    """

    def __init__(self, application) -> None:
        self._app = application
        self._incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self._task: asyncio.Task | None = None

    async def _receive(self) -> dict:
        return await self._incoming.get()

    async def _send(self, message: dict) -> None:
        self.sent.append(message)

    async def _await_reply(self, suffix: str) -> None:
        for _ in range(200):
            for message in self.sent:
                if message["type"].endswith(".failed"):
                    raise AssertionError(str(message))
                if message["type"].endswith(suffix):
                    return
            await asyncio.sleep(0.01)
        raise AssertionError(f"no lifespan.*{suffix} within the timeout")

    async def startup(self) -> None:
        self._task = asyncio.ensure_future(
            self._app({"type": "lifespan"}, self._receive, self._send)
        )
        await self._incoming.put({"type": "lifespan.startup"})
        await self._await_reply("startup.complete")

    async def shutdown(self) -> None:
        await self._incoming.put({"type": "lifespan.shutdown"})
        await self._await_reply("shutdown.complete")
        if self._task is not None:
            await self._task


def test_native() -> None:
    print("\n── Native Zig server ──")
    with AppRunner(
        module_app="test_native_startup_db:app",
        port=PORT,
        env={"PYTHONPATH": f"{_SCRIPTS}:{_SCRIPTS.parent}"},
    ) as runner:
        response = http_get(runner.url("/startup"))
    check(
        "the native server becomes ready with a db-touching startup hook",
        response.status == 200,
        f"{response.status} {response.body[:200]}",
    )
    reported = response.expect(200)
    check(
        "the hook read through app.db, with no connect() of its own",
        nullable(reported, "queried", int) == 1,
        response.body[:200],
    )
    check(
        "and it reported no connection error",
        field(reported, "error", str) == "",
        response.body[:200],
    )


async def _run_lifespan_case() -> None:
    print("\n── ASGI lifespan ──")
    _reset()
    lifespan = Lifespan(app)
    await lifespan.startup()
    check(
        "the lifespan connects app.db before the hooks, same as the native path",
        STARTUP["queried"] == 1,
        f"{STARTUP}",
    )
    check("and the hook saw no error", STARTUP["error"] == "", str(STARTUP["error"]))
    check(
        "the pool the startup connected is usable after it",
        await app.db.query_val("SELECT 2") == 2,
    )

    print("\n── Shutdown parity ──")
    seen: list[str] = []

    @app.on_shutdown
    async def _note() -> None:
        seen.append("hook")

    await lifespan.shutdown()
    check("shutdown hooks run", seen == ["hook"], str(seen))
    check(
        "and the database is disconnected afterwards",
        app.db._pool_handle is None,
        str(app.db._pool_handle),
    )


def main() -> bool:
    test_native()
    asyncio.run(_run_lifespan_case())
    return finish()


if __name__ == "__main__":
    run_main(main)
