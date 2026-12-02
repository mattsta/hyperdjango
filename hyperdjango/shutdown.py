"""The serving process's shutdown signal: what long-lived responses watch.

On SIGTERM or SIGINT (or ``_server_shutdown()``) the native server stops
accepting, then waits up to ``NATIVE_DRAIN_TIMEOUT_S`` for every request in
flight before the ``on_shutdown`` hooks run. A request that never finishes by
itself — a Server-Sent Events stream — would hold that wait to its bound on
every deploy and restart. So, after it stops accepting and before it waits, the
server calls :meth:`ServerShutdown.begin` of :data:`SERVER_SHUTDOWN` (the hook
:func:`arm_server_shutdown` registers; every native boot runs it through
``prepare_native_server``), and every waiter wakes on its own event loop.

``Response.sse`` streams are waiters: each ends with an ``ended`` event whose
data is ``{"reason": "shutdown"}`` and a ``retry`` hint
(``SSE_SHUTDOWN_RETRY_MS``), then closes — so the browser reconnects, to
another replica or to this one restarted, and the drain waits only for the
ordinary requests, which still finish. No application code is needed: a
stream gets this by being ``Response.sse``.

Native WebSocket connections are waiters too
(:func:`hyperdjango.websocket.serve_until_shutdown`): each is sent a close
frame with 1001 (going away) and released when its client answers. The drain
waits for open WebSocket connections as well, so that close reaches the wire.

A long-lived response of another shape takes a waiter itself::

    shutdown = SERVER_SHUTDOWN.waiter()      # on the response's loop
    try:
        ...  # await asyncio.wait((work, shutdown), return_when=FIRST_COMPLETED)
    finally:
        SERVER_SHUTDOWN.forget(shutdown)
"""

import asyncio
import contextlib
import threading
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _server_set_shutdown_begin
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger

#: The ``reason`` of the ``ended`` event a stream ends with at shutdown.
SHUTDOWN_REASON = "shutdown"


def _resolve(waiter: asyncio.Future[None]) -> None:
    """Wake ``waiter``. Runs on its loop."""
    if not waiter.done():
        waiter.set_result(None)


@dataclass(slots=True, eq=False)
class ServerShutdown:
    """Whether this serving process is shutting down, and who waits to know.

    A waiter is a future on the loop that asked for it (:meth:`waiter`);
    :meth:`begin` resolves every one on its own loop, once. A waiter asked
    for after the shutdown began is already resolved. Registration is once
    per long-lived response, never per request, so the lock is not on a hot
    path.
    """

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _begun: bool = False
    _waiters: dict[asyncio.Future[None], asyncio.AbstractEventLoop] = field(
        default_factory=dict
    )

    @property
    def begun(self) -> bool:
        """Whether the shutdown began."""
        return self._begun

    def waiter(self) -> asyncio.Future[None]:
        """A future on the running loop that resolves when the shutdown
        begins (now, if it already has). Give it back with :meth:`forget`."""
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        with self._lock:
            if self._begun:
                waiter.set_result(None)
            else:
                self._waiters[waiter] = loop
        return waiter

    def forget(self, waiter: asyncio.Future[None]) -> None:
        """Stop tracking ``waiter`` (its response ended). Idempotent."""
        with self._lock:
            self._waiters.pop(waiter, None)

    def waiting(self) -> int:
        """How many waiters the shutdown would wake now."""
        with self._lock:
            return len(self._waiters)

    def begin(self) -> None:
        """The shutdown began: wake every waiter on its own loop. Idempotent.

        The native server calls this on the thread that runs it, after it
        stops accepting and before it drains in-flight requests.
        """
        with self._lock:
            if self._begun:
                return
            self._begun = True
            waiters, self._waiters = self._waiters, {}
        for waiter, loop in waiters.items():
            # A closed loop: the response that waited is gone already.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_resolve, waiter)
        logger.info(
            "Shutdown: told {count} long-lived response(s) to end before the drain",
            count=len(waiters),
        )

    def reset(self) -> None:
        """Not shutting down, nobody waiting: the state a server run starts
        from (an in-process restart runs again after a shutdown)."""
        with self._lock:
            self._begun = False
            self._waiters.clear()


pin_class(ServerShutdown)

#: The one shutdown signal of this process.
SERVER_SHUTDOWN = ServerShutdown()


def arm_server_shutdown() -> None:
    """Start a server run not shutting down, and register
    :meth:`ServerShutdown.begin` as the native server's shutdown hook.

    Called by ``prepare_native_server`` on every native boot, before the
    server runs (the native layer refuses the hook while it runs).
    """
    SERVER_SHUTDOWN.reset()
    _server_set_shutdown_begin(SERVER_SHUTDOWN.begin)


__all__ = [
    "SERVER_SHUTDOWN",
    "SHUTDOWN_REASON",
    "ServerShutdown",
    "arm_server_shutdown",
]
