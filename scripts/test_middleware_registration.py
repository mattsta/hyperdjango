# hyper-test: unit
"""``app.use()`` refuses what the chain cannot run, and can be undone.

The mechanism every application touches first had the least validation of any
extension point in the platform. ``use()`` gated on ``callable(middleware)``
and nothing else, while the chain builder awaits every middleware
unconditionally. A plain ``def mw(request, call_next)`` returning a ``Response``
was therefore accepted at registration and raised ``TypeError: object Response
can't be used in 'await' expression`` on EVERY request — a total outage whose
cause was a line that had succeeded.

Two more gaps sat beside it. The same object could be added twice, so a
middleware installed both directly and by a subsystem installer ran twice per
request with nothing saying so — the exact failure ``install_organizations``
refuses in its first four lines, for one subsystem only. And there was no
removal at all, which is why an uninstaller had to reach into
``MiddlewareStack._middleware`` and do the list surgery itself.

What this proves, on the wire through a real ``HyperApp`` and ``TestClient``:

  * A sync middleware is refused AT ``app.use()``, and the error says what the
    chain does and what to change.
  * An async middleware is accepted and actually runs — the refusal above is
    not just "reject everything".
  * The same middleware object twice is refused, and the request that follows
    shows the middleware ran ONCE.
  * ``app.remove_middleware`` takes it out, the handler still serves, and the
    middleware's effect is gone from the response — including after the chain
    has already been built and cached, which is the half a private-list removal
    silently got wrong.
  * A non-callable is refused with a TypeError naming it.

Reverting the checks in ``use()`` makes the refusal checks fail, and the sync
middleware then produces a 500 on a request that had nothing wrong with it.

Run: uv run hyper-test middleware_registration
"""

from hyperdjango import HyperApp
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def _refusal(fn) -> str:
    """Run ``fn``; return the refusal message, or "" if it was accepted."""
    try:
        fn()
    except (TypeError, ValueError) as exc:
        return str(exc)
    return ""


class SyncMiddleware:
    """An instance whose ``__call__`` is not a coroutine function.

    The instance shape matters on its own: a bare ``iscoroutinefunction`` on the
    object answers False for EVERY instance, async or not, so the check has to
    look at the type's ``__call__``.
    """

    def __call__(self, request, call_next):
        return Response.json({"ok": True})


class AsyncMiddleware:
    """The same shape, declared correctly."""

    def __init__(self, marker: str) -> None:
        self.marker = marker

    async def __call__(self, request, call_next):
        response = await call_next(request)
        response.headers["x-mw-count"] = str(
            int(response.headers.get("x-mw-count", "0")) + 1
        )
        response.headers["x-mw-marker"] = self.marker
        return response


def sync_function_middleware(request, call_next):
    """A plain def — the shape that used to 500 on every request."""
    return Response.json({"ok": True})


def test_sync_is_refused_at_registration() -> None:
    app = HyperApp(title="mw-sync")

    message = _refusal(lambda: app.use(sync_function_middleware))
    check("a sync function middleware is refused", message != "", "accepted")
    check(
        "the message names the middleware",
        "sync_function_middleware" in message,
        message,
    )
    check(
        "and says the chain awaits it",
        "await" in message,
        message,
    )

    message = _refusal(lambda: app.use(SyncMiddleware()))
    check("a sync __call__ instance is refused too", message != "", "accepted")
    check("the message names its class", "SyncMiddleware" in message, message)

    message = _refusal(lambda: app.use("not a middleware"))
    check("a non-callable is refused", message != "", "accepted")
    check("and the message shows it", "not a middleware" in message, message)

    check("nothing landed in the stack", len(app._middleware._middleware) == 0)


def test_async_runs_once_and_dedups() -> None:
    app = HyperApp(title="mw-async")
    mw = AsyncMiddleware("alpha")
    app.use(mw)

    @app.get("/ping")
    async def ping(request):
        return Response.json({"ok": True})

    client = TestClient(app)
    response = client.get("/ping")
    check("the async middleware is accepted and runs", response.status == 200)
    check(
        "it ran exactly once",
        response.headers.get("x-mw-count") == "1",
        str(dict(response.headers)),
    )

    message = _refusal(lambda: app.use(mw))
    check("adding the SAME object again is refused", message != "", "accepted")
    check(
        "the message names the middleware and says it would run twice",
        "AsyncMiddleware" in message and "twice" in message,
        message,
    )

    response = client.get("/ping")
    check(
        "and it still runs exactly once afterwards",
        response.headers.get("x-mw-count") == "1",
        str(dict(response.headers)),
    )

    # A DIFFERENT instance of the same class is a legitimate composition.
    second = AsyncMiddleware("beta")
    app.use(second)
    response = client.get("/ping")
    check(
        "a second distinct instance stacks",
        response.headers.get("x-mw-count") == "2",
        str(dict(response.headers)),
    )


def test_removal_takes_effect_after_the_chain_is_cached() -> None:
    app = HyperApp(title="mw-remove")
    mw = AsyncMiddleware("gamma")
    app.use(mw)

    @app.get("/ping")
    async def ping(request):
        return Response.json({"ok": True})

    client = TestClient(app)
    response = client.get("/ping")
    check(
        "the middleware is in the chain to begin with",
        response.headers.get("x-mw-marker") == "gamma",
        str(dict(response.headers)),
    )

    check(
        "remove_middleware reports it was installed", app.remove_middleware(mw) is True
    )
    response = client.get("/ping")
    check("the handler still serves", response.status == 200)
    check(
        "and the removed middleware no longer touches the response",
        response.headers.get("x-mw-marker") is None,
        str(dict(response.headers)),
    )
    check(
        "removing it again reports it was not installed",
        app.remove_middleware(mw) is False,
    )
    check(
        "and a middleware never installed is not reported as removed",
        app.remove_middleware(AsyncMiddleware("delta")) is False,
    )


def main() -> bool:
    test_sync_is_refused_at_registration()
    test_async_runs_once_and_dedups()
    test_removal_takes_effect_after_the_chain_is_cached()
    return finish()


if __name__ == "__main__":
    run_main(main)
