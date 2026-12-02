"""A thread waiting on a native lock outside the database driver does not stall
a stop-the-world pause.

What was wrong: on free-threaded CPython a stop-the-world pause (every garbage
collection) proceeds only once every ATTACHED thread reaches a safe point, and
a thread blocked in a native lock never reaches one. Two locks were taken that
way by threads holding their Python state:

- the server's route registry mutex (``zig/src/server.zig``), taken with a
  plain ``lock()`` by every registration; a registration runs Python under it
  (it raises its refusals, takes the handler's references), so its holder can
  be stopped at a safe point with the mutex held while a second registration
  waits for it attached;
- the WebSocket per-connection write mutex (``zig/src/websocket_server.zig``),
  taken attached by every send, held across a socket send that blocks for as
  long as the peer keeps its window shut, with the holder restoring its thread
  state while still holding it.

Either way, one collection on any thread then waited for the contending thread,
which waited for the holder: every Python thread in the process stopped.

The fix: the route registry is taken with ``py.Mutex.lockDetaching`` at every
site (one trylock when free; a waiter lets go of its thread state for the
wait), and every WebSocket write-mutex site releases its thread state BEFORE
taking the mutex and restores it AFTER releasing it.

What this proves, by ORDER of events: thread A holds the lock (a TEST-ONLY hook,
``zig/src/test_lock_hold.zig``, that takes the production mutex itself); thread
B goes through the production entry point — ``_server_add_route``,
``_ws_send``, ``_ws_try_send`` — and blocks on it; thread C runs
``gc.collect()`` and COMPLETES while A still holds the lock and B is still
blocked; only then is A released (by a pipe this file writes to), and only then
does B finish — with its route registered, or its frame on the peer's socket.
Before the fix C's collection could not finish while B waited; every Python
thread was parked, this file's main thread too, so A's own deadline was the only
thing that could end it, and A reports that it was the deadline.

Peak RSS: 49 MB (release); one socket pair and a handful of threads.

Run: uv run hyper-test native_lock_waiters_detached
     uv run hyper-test --build=debug native_lock_waiters_detached
"""

# hyper-test: unit

from __future__ import annotations

import gc
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _server_add_route,
    _server_route_registry_stats,
    _test_lock_hold,
    _test_lock_release_on,
    _test_ws_register,
    _ws_release,
    _ws_send,
    _ws_try_send,
)

from hyperdjango.testkit import check, finish, run_main

#: How long a waiter on C (or a join) may take before a hang is reported. Never
#: a pass condition: every pass below is an order of events.
HANG_REPORT_S = 20.0
#: A's own bound on holding the lock, past HANG_REPORT_S. Without the fix a
#: pending pause parks every Python thread — this file's main thread too, so it
#: can never release A — and only A's deadline ends it; A then answers that the
#: deadline released it, which is the failure.
BLOCKER_BOUND_MS = 30_000
#: Time for B to reach the lock after it signals it is about to call in. It
#: cannot make a correct build fail; a B that had not got there yet would only
#: leave that round unable to tell the defect from the fix. B is a native call
#: from a thread already running, so it arrives in microseconds.
SETTLE_S = 0.2
#: The opcode of a text frame.
TEXT_OPCODE = 0x1


@dataclass(slots=True)
class Ordering:
    """Events in the order they happened, across threads."""

    events: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def note(self, what: str) -> None:
        with self.lock:
            self.events.append(what)

    def snapshot(self) -> list[str]:
        with self.lock:
            return list(self.events)


@dataclass(slots=True)
class Outcome:
    """What a background call answered, or the exception it raised."""

    value: str = ""
    error: str = ""


def _in_thread(
    name: str, fn: Callable[[], str], order: Ordering, out: Outcome
) -> threading.Thread:
    def body() -> None:
        try:
            out.value = fn()
        # blind-except: the outcome IS the assertion — a raise is recorded and
        # checked by the caller, never swallowed.
        except Exception as exc:
            out.error = f"{type(exc).__name__}: {exc}"
        order.note(f"{name} done")

    t = threading.Thread(target=body, name=name, daemon=True)
    t.start()
    return t


@dataclass(slots=True)
class Scenario:
    """One lock, one contending production call."""

    label: str
    kind: str
    conn_id: int
    contend: Callable[[], str]


def run_scenario(sc: Scenario) -> tuple[Outcome, list[str]]:
    """A holds, B contends, C collects; answers B's outcome and the order."""
    order = Ordering()
    release_r, release_w = os.pipe()
    held = threading.Event()
    b_calling = threading.Event()
    a_out = Outcome()
    b_out = Outcome()
    c_out = Outcome()

    def hold() -> str:
        _test_lock_hold(sc.kind, sc.conn_id)
        held.set()
        return (
            "pipe" if _test_lock_release_on(release_r, BLOCKER_BOUND_MS) else "deadline"
        )

    def contend() -> str:
        b_calling.set()
        return sc.contend()

    def collect() -> str:
        return str(gc.collect())

    try:
        a = _in_thread("A", hold, order, a_out)
        check(f"{sc.label}: A holds the lock", held.wait(HANG_REPORT_S), a_out.error)
        b = _in_thread("B", contend, order, b_out)
        b_calling.wait(HANG_REPORT_S)
        # timing-window: B's call reaches the lock within the settle window; the
        # check right after says whether it is parked there.
        time.sleep(SETTLE_S)
        check(
            f"{sc.label}: B is parked on the lock while A holds it",
            "B done" not in order.snapshot(),
            repr(order.snapshot()) + b_out.error,
        )
        c = _in_thread("C", collect, order, c_out)
        # timing-window: turns a stalled collection into a reported failure.
        c.join(HANG_REPORT_S)
        order.note("released A")
        os.write(release_w, b"x")
        # timing-window: each join turns a hang into a reported failure.
        a.join(HANG_REPORT_S + BLOCKER_BOUND_MS / 1000)
        b.join(HANG_REPORT_S)
        c.join(HANG_REPORT_S)
    finally:
        os.close(release_r)
        os.close(release_w)

    events = order.snapshot()
    check(
        f"{sc.label}: A was released by this test, not by its deadline",
        a_out.value == "pipe",
        f"A answered {a_out.value!r} {a_out.error}; order {events}",
    )
    check(
        f"{sc.label}: the collection completed while A held the lock and B waited",
        "C done" in events
        and events.index("C done") < events.index("released A")
        and ("B done" not in events or events.index("C done") < events.index("B done")),
        repr(events) + c_out.error,
    )
    check(
        f"{sc.label}: B finished only after A let go",
        "B done" in events and events.index("released A") < events.index("B done"),
        repr(events),
    )
    return b_out, events


def test_route_registration_waits_detached() -> None:
    print("\n-- route registry: a registration waiting on the registry mutex --")
    before = _server_route_registry_stats()["routes"]
    path = f"/__native_lock_probe/{uuid.uuid4().hex}"

    def register() -> str:
        _server_add_route("GET", path, lambda request: None)
        return "registered"

    b_out, _ = run_scenario(
        Scenario(
            label="route registry", kind="route_registry", conn_id=0, contend=register
        )
    )
    check(
        "route registry: B's registration went through after the wait",
        b_out.value == "registered" and b_out.error == "",
        b_out.error,
    )
    check(
        "route registry: the table holds one more route",
        _server_route_registry_stats()["routes"] == before + 1,
        repr(_server_route_registry_stats()),
    )


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def test_websocket_send_waits_detached() -> None:
    for label, send in (
        ("ws_send", lambda cid, text: str(_ws_send(cid, text))),
        (
            "ws_try_send",
            lambda cid, text: str(_ws_try_send(cid, TEXT_OPCODE, text.encode())),
        ),
    ):
        print(f"\n-- WebSocket write mutex: {label} waiting on it --")
        server_side, peer = socket.socketpair()
        peer.settimeout(HANG_REPORT_S)
        conn_id = _test_ws_register(server_side.detach())
        check(f"{label}: a connection is registered", conn_id > 0, str(conn_id))
        text = "hello"
        try:
            b_out, _ = run_scenario(
                Scenario(
                    label=label,
                    kind="ws_write",
                    conn_id=conn_id,
                    contend=lambda cid=conn_id: send(cid, text),
                )
            )
            check(f"{label}: B's send returned", b_out.error == "", b_out.error)
            frame = _read_exact(peer, 2 + len(text))
            check(
                f"{label}: the peer received the text frame B sent",
                frame == bytes([0x80 | TEXT_OPCODE, len(text)]) + text.encode(),
                repr(frame),
            )
        finally:
            _ws_release(conn_id)
            peer.close()


def main() -> bool:
    test_route_registration_waits_detached()
    test_websocket_send_waits_detached()
    return finish()


if __name__ == "__main__":
    run_main(main)
