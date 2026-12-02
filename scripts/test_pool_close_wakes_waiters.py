#!/usr/bin/env python3
"""Closing a pool wakes every thread waiting in it, and the acquire wait has
its own budget.

What was wrong: the native pool (`zig/src/pg/pool.zig`) parks a thread that
finds every connection checked out in a condition wait bounded by the pool's
timeout, and `_db_close_pool` only set an advisory "closing" flag — it never
signalled that condition. A thread already waiting therefore slept out its
whole timeout on a pool nobody would ever hand a connection back to, and came
back with the same anonymous "Database connection unavailable" a timeout gave.
And `_db_configure` built the pool with ONE number as both the connect budget
and that acquire wait, so a caller could not give waiters a long queue without
also giving a dead host as long to be noticed. `scripts/test_pool_close_race.py`
had to cut its connect budget to a per-round share of its own run time to keep
its rounds short, and flaked when a loaded host's first connect ran past it.

The fix: `Pool.markClosing` stores the flag and broadcasts the condition under
the pool's lock; `acquire` reads the flag at every pass of its wait loop and
leaves with `error.PoolClosed`, which the extension raises as `DbError`
SQLSTATE 08003 (connection_does_not_exist — an OperationalError) with a
message beginning `PoolClosed`. The acquire wait is `DB_POOL_ACQUIRE_TIMEOUT_MS`,
pulled by `_db_configure` from the settings at each open, separate from the
connect timeout the caller passes; running it out is SQLSTATE 53300 with a
message beginning `PoolAcquireTimeout`.

What this proves, each by its outcome:

* With the pool's one connection pinned and the acquire timeout set to ten
  minutes, six threads (four pinned acquires, two offload-worker queries) are
  counted waiting by the pool; the pool is closed; every one of them has come
  back within the join and every one ended with PoolClosed (08003, filed as an
  OperationalError) — none with a timeout, which could not have fired before
  the join gave up.
* With the acquire timeout set to 300 ms and the connect timeout the
  platform's, the pool reports the two budgets as two numbers, and a waiter on
  a pinned-out pool ends with PoolAcquireTimeout (53300), counted as a timeout
  and not as a close.
* An acquire timeout of 0 is refused by name at configure and opens no pool.

Peak RSS: ~55 MB; one pool of one connection per scenario.

Run: uv run hyper-test pool_close_wakes_waiters
"""

# hyper-test: db_isolated

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    DbError,
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_release,
    _db_mark_per_op_thread,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.conf import get_setting
from hyperdjango.db.pgzig_connection import OperationalError, _exception_class_for
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
CONNECT_TIMEOUT_MS = int(get_setting("CONNECT_TIMEOUT_MS"))
# Ten minutes: no waiter can reach this before the join below gives up on it.
LONG_ACQUIRE_TIMEOUT_MS = 600_000
# Upper bound on a woken thread's return — a hang detector, far below the
# acquire timeout, so a thread back within it was woken, not timed out.
JOIN_S = 60.0
# How long to let the waiters get into the pool's wait before calling it a
# failure to start (thread start plus one blocking acquire call each).
PARK_DEADLINE_S = 60.0
PINNED_WAITERS = 4
QUERY_WAITERS = 2
SHORT_ACQUIRE_TIMEOUT_MS = 300


@dataclass(slots=True)
class Outcome:
    """What one waiter came back with."""

    error: DbError | None = None
    other: str = ""
    acquired: bool = False


@dataclass(slots=True)
class Waiters:
    outcomes: list[Outcome] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)


def _pinned_waiter(handle: int, out: Outcome) -> None:
    try:
        pinned = _db_conn_acquire(handle)
    except DbError as exc:
        out.error = exc
        return
    except BaseException as exc:  # noqa: BLE001 - recorded, asserted on below
        out.other = repr(exc)
        return
    out.acquired = True
    _db_conn_release(pinned)


def _query_waiter(handle: int, out: Outcome) -> None:
    # Offload-marked: acquires from the pool per query through the shared
    # acquire path every _db_query takes, never a thread-owned slot.
    _db_mark_per_op_thread()
    try:
        _db_query(handle, "SELECT 1", [])
    except DbError as exc:
        out.error = exc
        return
    except BaseException as exc:  # noqa: BLE001 - recorded, asserted on below
        out.other = repr(exc)
        return
    out.acquired = True


def _start(handle: int) -> Waiters:
    w = Waiters()
    for target in [_pinned_waiter] * PINNED_WAITERS + [_query_waiter] * QUERY_WAITERS:
        out = Outcome()
        t = threading.Thread(target=target, args=(handle, out), daemon=True)
        w.outcomes.append(out)
        w.threads.append(t)
        t.start()
    return w


def _parked(handle: int, count: int) -> int:
    """Poll the pool until `count` threads wait in it; return what it counts."""
    deadline = time.monotonic() + PARK_DEADLINE_S
    waiting = int(_db_pool_stats(handle)["waiters"])
    while waiting < count and time.monotonic() < deadline:
        time.sleep(0.005)
        waiting = int(_db_pool_stats(handle)["waiters"])
    return waiting


def _join(w: Waiters) -> int:
    """Join every waiter; return how many are still running."""
    for t in w.threads:
        t.join(timeout=JOIN_S)
    return sum(1 for t in w.threads if t.is_alive())


def test_close_wakes_every_waiter() -> None:
    print("\n-- closing the pool wakes every waiter with PoolClosed --")
    total = PINNED_WAITERS + QUERY_WAITERS
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", LONG_ACQUIRE_TIMEOUT_MS):
        handle = _db_configure(DB_URL, 1, CONNECT_TIMEOUT_MS, 0, None, None)
    held = _db_conn_acquire(handle)
    waiters = _start(handle)
    waiting = _parked(handle, total)
    check(
        f"the pool counts all {total} threads waiting for its one connection",
        waiting == total,
        f"waiters={waiting}",
    )

    _db_close_pool(handle)
    still_running = _join(waiters)
    check(
        f"every waiter came back within {JOIN_S:.0f}s of the close "
        f"(acquire timeout {LONG_ACQUIRE_TIMEOUT_MS} ms)",
        still_running == 0,
        f"{still_running} still waiting",
    )

    closed = [
        o
        for o in waiters.outcomes
        if o.error is not None
        and o.error.sqlstate == "08003"
        and str(o.error).startswith("PoolClosed")
    ]
    check(
        f"every waiter ended with PoolClosed (08003), {len(closed)}/{total}",
        len(closed) == total,
        "; ".join(
            f"acquired={o.acquired} other={o.other!r} "
            f"error={o.error!r} sqlstate={o.error.sqlstate if o.error else ''}"
            for o in waiters.outcomes
        ),
    )
    check(
        "no waiter ran out its acquire timeout",
        not any(
            o.error is not None and str(o.error).startswith("PoolAcquireTimeout")
            for o in waiters.outcomes
        ),
    )
    check(
        "PoolClosed is filed as an OperationalError",
        _exception_class_for("08003") is OperationalError,
    )

    # The connection pinned before the close still goes home, and the last
    # reference to the closed pool goes with it.
    _db_conn_release(held)
    try:
        _db_conn_acquire(handle)
        refused = False
    except DbError as exc:
        refused = exc.sqlstate == "08003"
    check("an acquire on the closed handle is refused as no connection", refused)


def test_acquire_timeout_is_its_own_budget() -> None:
    print("\n-- the acquire wait has a budget of its own --")
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", SHORT_ACQUIRE_TIMEOUT_MS):
        handle = _db_configure(DB_URL, 1, CONNECT_TIMEOUT_MS, 0, None, None)
    try:
        stats = _db_pool_stats(handle)
        check(
            "the pool holds the acquire timeout the setting names",
            stats["acquire_timeout_ms"] == SHORT_ACQUIRE_TIMEOUT_MS,
            f"acquire_timeout_ms={stats['acquire_timeout_ms']}",
        )
        check(
            "and the connect timeout its caller passed, separately",
            stats["connect_timeout_ms"] == CONNECT_TIMEOUT_MS,
            f"connect_timeout_ms={stats['connect_timeout_ms']}",
        )
        held = _db_conn_acquire(handle)
        out = Outcome()
        t = threading.Thread(target=_pinned_waiter, args=(handle, out), daemon=True)
        t.start()
        t.join(timeout=JOIN_S)
        check("the waiter came back", not t.is_alive())
        check(
            "a waiter nobody hands a connection ends with PoolAcquireTimeout (53300)",
            out.error is not None
            and out.error.sqlstate == "53300"
            and str(out.error).startswith("PoolAcquireTimeout"),
            f"error={out.error!r} other={out.other!r} acquired={out.acquired}",
        )
        after = _db_pool_stats(handle)
        check(
            "counted as a timeout, not a close",
            after["timeout_count"] == 1 and after["closed_count"] == 0,
            f"timeout_count={after['timeout_count']} closed_count={after['closed_count']}",
        )
        _db_conn_release(held)
    finally:
        _db_close_pool(handle)


def test_zero_acquire_timeout_refused() -> None:
    print("\n-- an acquire timeout of 0 is refused by name --")
    # A pool that opens becomes the active one; a refused configure leaves the
    # active handle where it was.
    before = int(_db_pool_stats(-1)["active_handle"])
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", 0):
        try:
            handle = _db_configure(DB_URL, 1, CONNECT_TIMEOUT_MS, 0, None, None)
            refused = ""
            _db_close_pool(handle)
        except ValueError as exc:
            refused = str(exc)
    check(
        "configure refuses it naming the setting",
        "DB_POOL_ACQUIRE_TIMEOUT_MS" in refused,
        refused,
    )
    check(
        "and opens no pool",
        int(_db_pool_stats(-1)["active_handle"]) == before,
    )


def main() -> bool:
    test_close_wakes_every_waiter()
    test_acquire_timeout_is_its_own_budget()
    test_zero_acquire_timeout_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
