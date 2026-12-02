# hyper-test: unit
"""A sync TestClient called inside a running loop waits a bounded time.

What was wrong. When a sync ``TestClient`` is called from inside a running
event loop (an async test), it completes the handler on a shared offload
thread and waited for it with ``future.result()`` -- no timeout. A handler
that never finished held the test, and the run, forever, with nothing naming
the request that hung.

What the fix is. ``TestClient(app, offload_timeout_seconds=...)`` (default
``DEFAULT_OFFLOAD_TIMEOUT_SECONDS``) bounds that wait; past it the request
raises ``TestClientRequestTimedOut`` (a ``TimeoutError``) naming the method,
the path and the bound. The wait is ``concurrent.futures.wait``, so a handler
that itself raises ``TimeoutError`` is answered as the app answers it (its
500), never mistaken for the bound.

What this proves: a handler that waits on an event nobody sets raises
``TestClientRequestTimedOut`` with the method, path and bound in its message;
a fast handler on the same path answers normally; a handler raising
``TimeoutError`` gets the app's 500; a non-positive bound is refused at
construction. The hung handler is released afterwards so no offload thread is
left blocked.

Measured peak RSS: ~170 MB.
"""

import asyncio
import threading

from hyperdjango import HyperApp
from hyperdjango.response import Response
from hyperdjango.testing import (
    DEFAULT_OFFLOAD_TIMEOUT_SECONDS,
    TestClient,
    TestClientRequestTimedOut,
)
from hyperdjango.testkit import check, finish, run_main

# A bound short enough to keep the file fast, long enough that the fast route
# never comes near it.
_BOUND_SECONDS = 0.5


def _app(release: threading.Event) -> HyperApp:
    app = HyperApp(title="testclient-offload-bound")

    @app.get("/hang")
    async def hang(request):
        # Blocks the offload thread's loop until the test releases it, the
        # shape of a handler that never completes. Bounded itself so a broken
        # test cannot leave the thread blocked past the run.
        release.wait(timeout=30)
        return Response.json({"released": True})

    @app.get("/fast")
    async def fast(request):
        return Response.json({"ok": True})

    @app.get("/own-timeout")
    async def own_timeout(request):
        raise TimeoutError("the handler's own timeout")

    return app


async def _inside_a_loop(client: TestClient) -> dict[str, object]:
    """Every call below runs with a loop running on this thread, so the sync
    client takes the offload path."""
    outcome: dict[str, object] = {}
    try:
        client.get("/hang")
        outcome["hang"] = "answered"
    except TestClientRequestTimedOut as exc:
        outcome["hang"] = exc
    outcome["fast"] = client.get("/fast").json()
    try:
        outcome["own"] = client.get("/own-timeout").status
    except TestClientRequestTimedOut as exc:
        outcome["own"] = exc
    return outcome


def main() -> int:
    release = threading.Event()
    client = TestClient(_app(release), offload_timeout_seconds=_BOUND_SECONDS)
    try:
        outcome = asyncio.run(_inside_a_loop(client))
    finally:
        release.set()

    hang = outcome["hang"]
    check(
        "a handler that never finishes raises TestClientRequestTimedOut",
        isinstance(hang, TestClientRequestTimedOut),
        detail=repr(hang),
    )
    if isinstance(hang, TestClientRequestTimedOut):
        message = str(hang)
        check(
            "the error names the method, the path and the bound",
            "GET /hang" in message
            and f"{_BOUND_SECONDS:g} s" in message
            and hang.timeout_seconds == _BOUND_SECONDS,
            detail=message,
        )
        check("it is a TimeoutError", isinstance(hang, TimeoutError))
    check(
        "a fast handler on the offload path answers normally",
        outcome["fast"] == {"ok": True},
        detail=repr(outcome["fast"]),
    )
    check(
        "a handler's own TimeoutError is the app's 500, not the client's bound",
        outcome["own"] == 500,
        detail=repr(outcome["own"]),
    )
    for bad in (0, -1.0):
        try:
            TestClient(HyperApp(title="bad-bound"), offload_timeout_seconds=bad)
            refused = False
        except ValueError:
            refused = True
        check(f"offload_timeout_seconds={bad!r} is refused", refused)
    check(
        "the default bound is a positive number of seconds",
        DEFAULT_OFFLOAD_TIMEOUT_SECONDS > 0
        and TestClient(HyperApp(title="default-bound")).offload_timeout_seconds
        == DEFAULT_OFFLOAD_TIMEOUT_SECONDS,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
