"""Installing a Database completes while another thread waits inside the driver.

What was reported: with one racer's UPDATE parked on a row lock inside the
native driver, a second racer calling ``set_db()`` hung — its ``Thread.start``
never returned. ``set_db`` pins the Database it installs
(``Database.pin_process_lifetime`` → ``immortal()`` → ``_Py_SetImmortal``), and
the suspicion was that pinning stops the world, which a thread parked attached
in the driver would never let finish.

What the code says: pinning does not stop the world. ``lifetime.pin`` calls
``_Py_SetImmortal`` (``zig/src/lifetime.zig``), whose free-threaded body
(``Objects/object.c``, CPython 3.14.7) untracks a tracked object by clearing
a bit in ``ob_gc_bits`` with a relaxed atomic store
(``_PyObject_CLEAR_GC_BITS``, ``internal/pycore_gc.h``) and writes the object's
refcount fields — no pause is requested, no other thread is waited on. What
does stop the world is everything around it: a collection an allocation
starts (``Database()`` and ``Thread()`` allocate), a new thread's start-up. The
hang was the driver's parked thread holding its thread state ATTACHED, so any
such pause waited on it — fixed by the driver's blocking sections, which
detach every wait (``zig/src/pg/blocking.zig``). ``set_db`` therefore needs no
rule about running queries, and has none.

What this proves, by the order of events: A (a pinned connection) holds a row
lock; B's UPDATE of that row is parked on it (PostgreSQL reports B's backend
waiting on a Lock); C builds a Database, installs it with ``set_db()`` —
which pins it — then starts and joins a thread and runs a collection; C
COMPLETES while B is still parked; then A commits, and only then B finishes,
with its UPDATE applied on top of A's. The installed Database answers
``is_immortal`` and is the one ``get_db()`` returns.

Peak RSS: ~54 MB; one small pool, one-row statements.

Run: uv run hyper-test set_db_while_driver_waits
     uv run hyper-test --build=debug set_db_while_driver_waits
"""

# hyper-test: db_isolated

from __future__ import annotations

import gc
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_execute,
    _db_query,
)

from hyperdjango.database import Database, get_db, set_db
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends_on_pool

#: How long C (or a parked B) may take before its hang is reported. Never a
#: pass condition: every pass below is an order of events.
HANG_REPORT_S = 20.0
#: B's own bound on its wait (its lock_timeout), past HANG_REPORT_S, so that a
#: regression reports instead of hanging until the runner kills the file.
BLOCKER_BOUND_S = 30
POLL_S = 0.02
POLLS = 3000
TABLE = "setdb_row"
B_MARK = f"/* setdb-row-B {uuid.uuid4().hex} */"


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
    value: str = ""
    error: str = ""


@dataclass(slots=True)
class Installed:
    """The Database C installed."""

    db: Database | None = None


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


def _wait_until(what: str, probe: Callable[[], bool]) -> bool:
    for _ in range(POLLS):  # timing-window: bounds a setup that never parks B
        if probe():
            return True
        time.sleep(POLL_S)
    check(f"setup: {what}", False, "never observed")
    return False


def _install(installed: Installed) -> Callable[[], str]:
    def c_body() -> str:
        db = Database(isolated_database_url())
        set_db(db)
        installed.db = db
        started = threading.Thread(target=lambda: None, name="C-child")
        started.start()
        started.join()
        return f"installed; collected {gc.collect()}"

    return c_body


def set_db_while_b_parked(pool: int) -> None:
    _db_execute(pool, f"DROP TABLE IF EXISTS {TABLE}", [])
    _db_execute(
        pool, f"CREATE TABLE {TABLE} (id integer PRIMARY KEY, v integer NOT NULL)", []
    )
    _db_execute(pool, f"INSERT INTO {TABLE} VALUES (1, 0)", [])

    order = Ordering()
    installed = Installed()
    a = _db_conn_acquire(pool)
    try:
        _db_conn_execute(a, "BEGIN", [])
        _db_conn_execute(a, f"UPDATE {TABLE} SET v = v + 10 WHERE id = 1", [])

        def b_update() -> str:
            # timing-window: B's own bound; never reached when the driver detaches.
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

        c_out = Outcome()
        c = _run_in_thread("C set_db", _install(installed), order, c_out)
        c.join(HANG_REPORT_S)  # timing-window: turns the hang into a failure
        check(
            "set_db, a thread start and a collection complete while B is parked",
            not c.is_alive() and b.is_alive() and c_out.error == "",
            f"c_alive={c.is_alive()} b_alive={b.is_alive()} out={c_out} "
            f"order={order.snapshot()}",
        )
        check(
            "B is still parked on the row lock after C finished",
            _b_parked_on_lock(pool) and b.is_alive(),
            order.snapshot(),
        )
        order.note("A commits")
        _db_conn_execute(a, "COMMIT", [])
    finally:
        _db_conn_release(a)
    b.join(HANG_REPORT_S)  # timing-window: B finishes once A's lock is gone
    check(
        "C finished, then A committed, then B finished",
        order.snapshot() == ["C set_db done", "A commits", "B done"],
        order.snapshot(),
    )
    check("B's UPDATE succeeded", b_out.error == "" and b_out.value == "1", b_out)
    rows = _db_query(pool, f"SELECT v FROM {TABLE} WHERE id = 1", [])
    check("the row holds A's change and then B's", rows[0][0] == 11, rows)

    db = installed.db
    check(
        "the installed Database is pinned and is the process's",
        db is not None and is_immortal(db) and get_db() is db,
        repr(db),
    )
    set_db(None)
    _db_execute(pool, f"DROP TABLE {TABLE}", [])


def main() -> bool:
    pool = isolated_native_pool(4)
    try:
        set_db_while_b_parked(pool)
    finally:
        _db_close_pool(pool)
    return finish()


if __name__ == "__main__":
    run_main(main)
