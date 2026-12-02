"""A thread waiting inside the native PostgreSQL driver does not stall the process.

What was wrong: the driver (``zig/src/db.zig``, ``zig/src/pg/*.zig``) kept the
calling thread's Python thread state ATTACHED while it waited — in a socket
read for a query's answer (a row lock held by another session, a slow
statement), in the pool's condition wait for a free connection, in a connect's
handshake. On free-threaded CPython a stop-the-world pause — every garbage
collection, ``asyncio.all_tasks`` (which ``asyncio.run`` calls on the way out)
— proceeds only once every attached thread reaches a safe point, and a thread
parked in a native wait never reaches one. One request waiting on a row lock
plus a collection on any other thread stopped every thread in the process
until the query came back.

The fix: every wait the driver makes is a blocking section
(``zig/src/pg/blocking.zig``) that detaches the thread state for the wait and
reattaches it after (``pg_blocking_host`` in ``db.zig``); a wait made under a
lock has its section begun before the lock.

What this proves, each by ORDER of events, never by elapsed time:

- row lock: A (a pinned connection) holds a row lock; B's ``_db_execute`` of
  an UPDATE of that row is parked on it (PostgreSQL reports B's backend waiting
  on a Lock); C runs ``gc.collect()`` and, separately, D runs ``asyncio.run``
  of a coroutine that reads ``asyncio.all_tasks()`` — both COMPLETE while B is
  still parked; then A commits, and only then B finishes, with its UPDATE
  applied on top of A's.
- pool exhaustion: the one connection of a one-connection pool is pinned; B's
  ``_db_conn_acquire`` is parked in the pool's wait (the pool reports one
  waiter); C's ``gc.collect()`` completes while B waits; then the pin is
  released and only then B gets the connection.
- connect: B's ``_db_configure`` is mid-handshake with a server (this file's
  own socket) that has read B's startup packet and not answered; C's
  ``gc.collect()`` completes while B waits; then the server refuses the login
  and only then B's configure fails.
- LISTEN: with the listener thread parked in its read between notifications,
  C's ``gc.collect()`` completes, and a notification sent afterwards is still
  delivered to the callback.

Before the fix C hung in its collection until B's wait ended; the waits below
on C carry a join timeout only so that a hang is reported as a failure.

Peak RSS: 44 MB (release), 49 MB (Debug); three small pools, one-row statements.

Run: uv run hyper-test db_blocking_detached
     uv run hyper-test --build=debug db_blocking_detached
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
import gc
import socket
import struct
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_execute,
    _db_listen,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.nativepool import isolated_native_pool
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends_on_pool
from hyperdjango.testkit.pgwire import read_startup_packet

#: How long a waiter on C (or on a parked B) may take before its hang is
#: reported. Never a pass condition: every pass below is an order of events.
HANG_REPORT_S = 20.0
#: B's own bound on its wait (its lock_timeout, its pool's acquire timeout, its
#: connect budget), past HANG_REPORT_S. Without the fix, a pending pause parks
#: every Python thread — this file's main thread too, so it can never release
#: B — and only B's wait ending by itself lets the process report the failure
#: instead of hanging until the runner kills it. With the fix B is released
#: within milliseconds of parking.
BLOCKER_BOUND_S = 30
BLOCKER_BOUND_MS = BLOCKER_BOUND_S * 1000
#: Poll interval while waiting for PostgreSQL / the pool to report B parked.
POLL_S = 0.02
#: Polls before "B never parked" is reported (a setup failure, not the defect).
POLLS = 3000
#: The table this file's row-lock scenario contends on.
TABLE = "dbdetach_row"
#: Marks B's statement so its backend can be found in pg_stat_activity.
B_MARK = f"/* dbdetach-row-B {uuid.uuid4().hex} */"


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


def _run_in_thread(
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


def _collect() -> str:
    return f"collected {gc.collect()}"


async def _read_all_tasks() -> int:
    return len(asyncio.all_tasks())


def _asyncio_run() -> str:
    return f"all_tasks saw {asyncio.run(_read_all_tasks())}"


def _wait_until(what: str, probe: Callable[[], bool]) -> bool:
    for _ in range(POLLS):  # timing-window: bounds a setup that never parks B
        if probe():
            return True
        time.sleep(POLL_S)
    check(f"setup: {what}", False, "never observed")
    return False


def _stop_the_world_completes_while_parked(
    label: str, order: Ordering, b: threading.Thread, fn: Callable[[], str]
) -> None:
    """Run ``fn`` (a stop-the-world) on its own thread and prove it finished
    while ``b`` was still parked."""
    out = Outcome()
    c = _run_in_thread(label, fn, order, out)
    # timing-window: turns the hang this file detects into a failure
    c.join(HANG_REPORT_S)
    check(
        f"{label} completes while B is parked in the driver",
        not c.is_alive() and b.is_alive() and out.error == "",
        f"c_alive={c.is_alive()} b_alive={b.is_alive()} out={out} order={order.snapshot()}",
    )


# ── row lock ────────────────────────────────────────────────────────────────


def _b_parked_on_lock(pool: int) -> bool:
    return (
        count_backends_on_pool(
            pool,
            BackendMatch(
                query_like=f"%{B_MARK}%", this_database=True, waiting_on_lock=True
            ),
        )
        == 1
    )


def row_lock_wait(pool: int) -> None:
    _db_execute(pool, f"DROP TABLE IF EXISTS {TABLE}", [])
    _db_execute(
        pool, f"CREATE TABLE {TABLE} (id integer PRIMARY KEY, v integer NOT NULL)", []
    )
    _db_execute(pool, f"INSERT INTO {TABLE} VALUES (1, 0)", [])

    order = Ordering()
    a = _db_conn_acquire(pool)
    try:
        _db_conn_execute(a, "BEGIN", [])
        _db_conn_execute(a, f"UPDATE {TABLE} SET v = v + 10 WHERE id = 1", [])

        def b_update() -> str:
            # timing-window: B's own bound (see BLOCKER_BOUND_S); never reached
            # when the driver detaches.
            _db_execute(pool, f"SET lock_timeout = '{BLOCKER_BOUND_S}s'", [])
            return str(
                _db_execute(
                    pool, f"{B_MARK} UPDATE {TABLE} SET v = v + 1 WHERE id = 1", []
                )
            )

        b_out = Outcome()
        b = _run_in_thread("B", b_update, order, b_out)
        if not _wait_until(
            "B's UPDATE is parked on A's row lock", lambda: _b_parked_on_lock(pool)
        ):
            _db_conn_execute(a, "ROLLBACK", [])
            b.join(HANG_REPORT_S)  # timing-window: cleanup after a failed setup
            return

        _stop_the_world_completes_while_parked(
            "gc.collect (row lock)", order, b, _collect
        )
        _stop_the_world_completes_while_parked(
            "asyncio.run + all_tasks (row lock)", order, b, _asyncio_run
        )
        check(
            "B is still parked on the row lock after both pauses completed",
            _b_parked_on_lock(pool) and b.is_alive(),
            order.snapshot(),
        )

        order.note("A commits")
        _db_conn_execute(a, "COMMIT", [])
    finally:
        _db_conn_release(a)
    b.join(HANG_REPORT_S)  # timing-window: B finishes once A's lock is gone
    check(
        "row lock: the pauses finished, then A committed, then B finished",
        order.snapshot()
        == [
            "gc.collect (row lock) done",
            "asyncio.run + all_tasks (row lock) done",
            "A commits",
            "B done",
        ],
        order.snapshot(),
    )
    check("B's UPDATE succeeded", b_out.error == "" and b_out.value == "1", b_out)
    rows = _db_query(pool, f"SELECT v FROM {TABLE} WHERE id = 1", [])
    check("the row holds A's change and then B's", rows[0][0] == 11, rows)
    _db_execute(pool, f"DROP TABLE {TABLE}", [])


# ── pool exhaustion ─────────────────────────────────────────────────────────


def pool_wait() -> None:
    # B's bound here is the pool's acquire wait, its own setting since the
    # connect budget stopped doubling as it.
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", BLOCKER_BOUND_MS):
        pool = isolated_native_pool(1, connect_timeout_ms=BLOCKER_BOUND_MS)
    order = Ordering()
    try:
        held = _db_conn_acquire(pool)
        b_out = Outcome()
        b_handle: list[int] = []

        def b_acquire() -> str:
            b_handle.append(_db_conn_acquire(pool))
            return "acquired"

        b = _run_in_thread("B", b_acquire, order, b_out)
        if _wait_until(
            "B is waiting in the pool", lambda: _db_pool_stats(pool)["waiters"] == 1
        ):
            _stop_the_world_completes_while_parked(
                "gc.collect (pool wait)", order, b, _collect
            )
            check(
                "B is still waiting in the pool after the collection completed",
                _db_pool_stats(pool)["waiters"] == 1 and b.is_alive(),
                order.snapshot(),
            )
        order.note("pin released")
        _db_conn_release(held)
        # timing-window: B gets the connection once it is released
        b.join(HANG_REPORT_S)
        check(
            "pool wait: the collection finished, then the pin was released, then B acquired",
            order.snapshot()
            == ["gc.collect (pool wait) done", "pin released", "B done"],
            order.snapshot(),
        )
        check(
            "B acquired the released connection",
            b_out.error == "" and len(b_handle) == 1,
            b_out,
        )
        for h in b_handle:
            _db_conn_release(h)
    finally:
        _db_close_pool(pool)


# ── connect / handshake ─────────────────────────────────────────────────────


def _error_response(message: str) -> bytes:
    fields = b"SFATAL\x00VFATAL\x00C28000\x00M" + message.encode() + b"\x00\x00"
    return b"E" + struct.pack("!I", len(fields) + 4) + fields


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            return data
        data += chunk
    return data


@dataclass(slots=True)
class SilentServer:
    """Accepts one connection, reads the startup packet, answers nothing until
    told to refuse the login."""

    sock: socket.socket
    startup_seen: threading.Event = field(default_factory=threading.Event)
    refuse: threading.Event = field(default_factory=threading.Event)
    startup_len: int = 0

    def serve(self) -> None:
        conn, _ = self.sock.accept()
        with conn:
            body = read_startup_packet(conn) or b""
            self.startup_len = 4 + len(body)
            self.startup_seen.set()
            self.refuse.wait(HANG_REPORT_S)  # timing-window: the test sets it
            conn.sendall(_error_response("dbdetach probe refuses this login"))


def connect_wait() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    server = SilentServer(listener)
    srv = threading.Thread(target=server.serve, name="silent-server", daemon=True)
    srv.start()
    order = Ordering()
    b_out = Outcome()
    # db-url-fixture: this file's own silent socket, not a database; the login
    # it carries is refused by that socket and nothing reaches PostgreSQL.
    url = f"postgresql://dbdetach@127.0.0.1:{port}/dbdetach"
    try:
        b = _run_in_thread(
            "B",
            lambda: str(_db_configure(url, 1, BLOCKER_BOUND_MS, 0, None, None, 1)),
            order,
            b_out,
        )
        # timing-window: bounds a setup failure
        seen = server.startup_seen.wait(HANG_REPORT_S)
        check("setup: the server read B's startup packet", seen, "")
        if seen:
            _stop_the_world_completes_while_parked(
                "gc.collect (handshake)", order, b, _collect
            )
        order.note("server refuses")
        server.refuse.set()
        b.join(HANG_REPORT_S)  # timing-window: B fails once the login is refused
        srv.join(HANG_REPORT_S)  # timing-window: the server exits after answering
    finally:
        listener.close()
    check(
        "connect: the collection finished, then the server refused, then B's configure ended",
        order.snapshot() == ["gc.collect (handshake) done", "server refuses", "B done"],
        order.snapshot(),
    )
    check(
        "B's configure failed on the server's refusal of its first attempt, not by opening a pool",
        b_out.value == ""
        and "the server refused it" in b_out.error
        and "after 1 attempt" in b_out.error,
        b_out,
    )


# ── LISTEN ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Received:
    payloads: list[str] = field(default_factory=list)
    arrived: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def callback(self, channel: str, payload: str) -> None:
        with self.lock:
            self.payloads.append(payload)
        self.arrived.set()

    def take(self) -> list[str]:
        with self.lock:
            out = list(self.payloads)
            self.payloads.clear()
        self.arrived.clear()
        return out


def listen_wait(pool: int) -> None:
    channel = f"dbdetach_{uuid.uuid4().hex[:12]}"
    got = Received()
    _db_listen(isolated_database_url(), channel, got.callback)

    subscribed = False
    # timing-window: the listener subscribes asynchronously
    for _ in range(POLLS // 10):
        _db_query(pool, "SELECT pg_notify($1, $2)", [channel, "probe"])
        if got.arrived.wait(POLL_S * 10):
            subscribed = True
            break
    check("setup: the listener delivers notifications", subscribed, "")
    if not subscribed:
        return
    got.take()

    order = Ordering()
    out = Outcome()
    c = _run_in_thread("gc.collect (listen)", _collect, order, out)
    c.join(HANG_REPORT_S)  # timing-window: turns a hang into a failure
    check(
        "gc.collect completes while the listener is parked",
        not c.is_alive() and out.error == "",
        out,
    )

    _db_query(pool, "SELECT pg_notify($1, $2)", [channel, "after-collect"])
    # timing-window: bounds a lost notification
    arrived = got.arrived.wait(HANG_REPORT_S)
    check(
        "a notification after the collection is delivered",
        arrived and "after-collect" in got.take(),
        "",
    )


def main() -> bool:
    pool = isolated_native_pool(4)
    try:
        row_lock_wait(pool)
        listen_wait(pool)
    finally:
        _db_close_pool(pool)
    pool_wait()
    connect_wait()
    return finish()


if __name__ == "__main__":
    run_main(main)
