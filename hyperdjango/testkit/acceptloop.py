"""A loopback listener served by one accept thread, closed without a race.

The defect this replaces: a test server parked a thread in ``accept()`` and
``close()`` closed the listening socket from another thread. A descriptor is a
number; the moment it is closed the process may hand the same number to the
next socket it opens. An accept thread that had already passed its stop check
and was entering ``accept()`` then accepted on that NEXT socket — the next
test's listener — and answered with the old server's handler. The symptom was a
request to a fresh server returning the previous server's response
(``serviceclient_unit``: a 409 server answered ``{"detail": "d404"}``), seen
under load and never in isolation. ``shutdown()`` does not help portably:
macOS refuses it on a listening socket (ENOTCONN).

So the listener is closed only after its accept thread has exited: ``close``
marks the loop stopping, wakes ``accept()`` with a connection of its own, joins
the thread (bounded), and then closes the socket. Nothing can accept on the
descriptor after that, because nothing that could is still running.
"""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.threadstart import platform_thread

#: How long ``close`` waits for the accept thread to leave. A handler that runs
#: inline on the accept thread delays the exit by its own run time.
ACCEPT_LOOP_JOIN_S = 10.0


@dataclass(slots=True)
class AcceptLoop:
    """One listening socket on 127.0.0.1 and the thread that accepts on it.

    ``on_accept`` runs on the accept thread with each accepted connection; it
    owns the connection (serve it inline, or hand it to a thread of its own).
    """

    on_accept: Callable[[socket.socket], None]
    backlog: int = 16
    port: int = field(init=False)
    _listener: socket.socket = field(init=False)
    _thread: threading.Thread = field(init=False)
    _stopping: threading.Event = field(default_factory=threading.Event, init=False)
    _closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(self.backlog)
        self.port = self._listener.getsockname()[1]
        self._thread = platform_thread(
            self._run, name=f"testkit.acceptloop:{self.port}"
        )
        self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            if self._stopping.is_set():
                conn.close()
                return
            self.on_accept(conn)

    def close(self) -> None:
        """Stop accepting and release the listener — after the thread is gone."""
        if self._closed:
            return
        self._closed = True
        self._stopping.set()
        # Wake the parked accept(); the loop sees the stop and leaves. Refused
        # only if the thread already left (the listener is still open, so the
        # connection would otherwise just queue and be reset by the close).
        with contextlib.suppress(OSError):
            socket.create_connection(
                ("127.0.0.1", self.port), timeout=ACCEPT_LOOP_JOIN_S
            ).close()
        self._thread.join(ACCEPT_LOOP_JOIN_S)
        if self._thread.is_alive():
            raise AssertionError(
                f"the accept thread on port {self.port} did not leave within "
                f"{ACCEPT_LOOP_JOIN_S}s of close() — a handler running on it is "
                "blocked; the listener is left open rather than closed under it"
            )
        self._listener.close()
