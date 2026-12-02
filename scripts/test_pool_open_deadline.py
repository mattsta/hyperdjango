# hyper-test: unit
"""Opening a pool finishes inside the connect budget, whatever the server does.

What was wrong
--------------
``Database.connect`` → ``_db_configure`` → ``Pool.init`` opens connections and
then ``open_pool`` reads two catalogue answers (the pgvector and hstore type
OIDs). Two waits in that sequence were not bounded by ``CONNECT_TIMEOUT_MS``:

* The handshake clamped each socket read to what was left of the budget, but
  SO_RCVTIMEO bounds ONE ``read()`` and every arriving byte re-arms it. The
  exchange is several reads — the authentication request, then ParameterStatus
  / BackendKeyData / ReadyForQuery — so a server slow at each step took the
  full remainder at each read (one attempt ran to several budgets), and a
  server that trickled its messages kept the handshake alive with no end.
* The catalogue reads ran as ordinary queries, which clear the receive timeout
  (``startFlow(null)``); with no statement_timeout configured, a server that
  accepted the query and did not answer held ``connect()`` for as long as it
  stayed silent. When that read failed for any reason, ``open_pool`` also left
  the pool it had just registered behind, with nothing that would release it.

Under a saturated suite every one of these waits is stretched, and the file's
own timeout is where they end — at a Python frame inside the pool open, with a
database snapshot that says nothing. A bound is what turns that into a named
error at the budget.

What this proves
----------------
Against a scripted PostgreSQL stand-in on a loopback socket, with a 1000 ms
connect budget:

* a server that authenticates and then sends a ParameterStatus every 300 ms
  and never ReadyForQuery — each read answered well inside its own timeout —
  makes ``connect()`` end with SocketTimedOut, having used the budget (the old
  reader never failed: every message re-armed the timeout);
* a server that completes the handshake and then never answers a query makes
  ``connect()`` end with the error naming the catalogue budget, and the pool
  registry holds no pool afterwards.

Each connect runs on a worker thread with a join ceiling, and the stand-in's
sockets are closed afterwards, so a regression is reported as a failed check
rather than as a hung file.

Peak RSS: under 120 MB — one process, a handful of loopback sockets.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from dataclasses import dataclass, field

from hyperdjango.database import Database, pool_registry_stats
from hyperdjango.db import OperationalError
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.acceptloop import AcceptLoop
from hyperdjango.testkit.pgwire import read_startup_packet

BUDGET_MS = 1000
#: Gap between trickled ParameterStatus messages — well inside one read's
#: timeout, so only a deadline over the whole exchange can end it.
TRICKLE_S = 0.3
#: How long a connect may take before the check calls it unbounded.
JOIN_CEILING_S = 15.0


def _msg(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!i", len(body) + 4) + body


AUTH_OK = _msg(b"R", struct.pack("!i", 0))
KEY_DATA = _msg(b"K", struct.pack("!ii", 4242, 7))
READY = _msg(b"Z", b"I")
PARAM = _msg(b"S", b"application_name\x00stand-in\x00")


def _read_startup(conn: socket.socket) -> bool:
    return read_startup_packet(conn) is not None


@dataclass(slots=True)
class StandIn:
    """A loopback listener that plays one scripted PostgreSQL behaviour."""

    mode: str
    # testkit.acceptloop: closed only after its accept thread has left, so the
    # descriptor is never reused under this stand-in's accept().
    loop: AcceptLoop = field(init=False)
    conns: list[socket.socket] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.loop = AcceptLoop(on_accept=self._accepted)

    @property
    def url(self) -> str:
        return f"postgres://standin@127.0.0.1:{self.loop.port}/standin"

    def _accepted(self, conn: socket.socket) -> None:
        self.conns.append(conn)
        threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            if not _read_startup(conn):
                return
            conn.sendall(AUTH_OK)
            if self.mode == "trickle":
                while not self.stop.is_set():
                    conn.sendall(PARAM)
                    time.sleep(TRICKLE_S)
                return
            conn.sendall(PARAM + KEY_DATA + READY)
            # "silent": read whatever the client sends and never answer it.
            while not self.stop.is_set() and conn.recv(65536):
                pass
        except OSError:
            return

    def close(self) -> None:
        self.stop.set()
        self.loop.close()
        for conn in self.conns:
            conn.close()


@dataclass(slots=True)
class Outcome:
    error: str = ""
    elapsed_s: float = 0.0
    finished: bool = False


def _connect_on_thread(url: str) -> Outcome:
    outcome = Outcome()

    def run() -> None:
        started = time.monotonic()
        db = Database(url)
        try:
            asyncio.run(db.connect())
        except OperationalError as exc:
            outcome.error = str(exc)
        else:
            asyncio.run(db.disconnect())
        outcome.elapsed_s = time.monotonic() - started
        outcome.finished = True

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(JOIN_CEILING_S)
    return outcome


def _check_trickled_handshake_is_bounded() -> None:
    server = StandIn("trickle")
    try:
        outcome = _connect_on_thread(server.url)
    finally:
        server.close()
    check(
        "a handshake the server trickles ends (it is not re-armed forever)",
        outcome.finished,
        f"connect still running after {JOIN_CEILING_S}s",
    )
    check(
        "it fails as a socket timeout",
        "SocketTimedOut" in outcome.error,
        outcome.error or "(connect succeeded)",
    )
    # That it ENDS is the check above (a re-armed read never does); that it
    # ended BY the budget is the error it names and the time it spent — a
    # lower bound, a claim about the code. An upper one would be a claim about
    # how fast this machine was scheduled.
    check(
        "it ends by the connect budget, having used it",
        outcome.elapsed_s >= BUDGET_MS / 1000 * 0.9,
        f"{outcome.elapsed_s:.2f}s for a {BUDGET_MS}ms budget",
    )


def _check_silent_catalogue_is_bounded() -> None:
    before = pool_registry_stats()["pools"]
    server = StandIn("silent")
    try:
        outcome = _connect_on_thread(server.url)
    finally:
        server.close()
    check(
        "a catalogue read the server never answers ends",
        outcome.finished,
        f"connect still running after {JOIN_CEILING_S}s",
    )
    check(
        "it fails naming the connect budget",
        f"did not answer within the {BUDGET_MS}ms connect budget" in outcome.error,
        outcome.error or "(connect succeeded)",
    )
    check(
        "the failed open leaves no pool registered",
        pool_registry_stats()["pools"] == before,
        f"{pool_registry_stats()} (before: {before} pools)",
    )


def main() -> int:
    with override_setting("CONNECT_TIMEOUT_MS", BUDGET_MS):
        _check_trickled_handshake_is_bounded()
        _check_silent_catalogue_is_bounded()
    return finish()


if __name__ == "__main__":
    run_main(main)
