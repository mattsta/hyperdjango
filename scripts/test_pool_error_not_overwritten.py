#!/usr/bin/env python3
"""The native layer's one self-diagnosis reaches Python instead of being erased.

What was wrong: pg.zig pins one connection to each calling thread for that
thread's lifetime. A pool configured smaller than the number of threads that
query it therefore reaches a state with no way out — every connection is owned
by a thread that will never give it back, and a thread without one blocks in
``pool.acquire``'s timed wait for ten seconds with no wakeup path. The native
acquire detects exactly that and raises a sentence naming the pool size, the
number of threads holding every slot, and the setting to raise. Then every one
of its six callers — ``_db_query``, ``_db_query_dicts``, ``_db_query_json``,
``_db_execute``, ``_db_exec_many``, ``_db_pipeline`` — called ``py.setError``
unconditionally on the null return and replaced that sentence with "Database
connection unavailable".

Why it mattered: this is the only configuration mistake the native layer can
identify by itself, and it is one an operator cannot diagnose from the outside
— the symptom is a query that hangs and then fails, on a pool whose stats show
idle connections. The diagnosis was computed on every occurrence and thrown
away one stack frame later. It was seen live while the database scaling
workloads were being written, which is how it was found.

The fix sets the generic message only when the error indicator is clear, so a
caller that has a diagnosis raises the diagnosis and a caller that has none
raises its own message.

What this proves:

1. With every pool connection owned by other threads, all six entry points
   raise the undersized message BY NAME — it quotes "Pool undersized", the
   configured size, and ``HYPER_POOL_SIZE`` — and none of them raises the
   generic "Database connection unavailable".
2. The generic message is still raised where there is no diagnosis: a query on
   a pool handle that was never configured says "Database connection
   unavailable", so the guard did not turn a real error into a silent success
   or into a bare ``SystemError: returned NULL without setting an exception``.
3. The undersized acquire fails FAST: it answers without entering the timed
   wait the pool would otherwise have spent ten seconds in — the pool's own
   ``wait_count`` does not move.

Reverting the guard — calling ``py.setError`` unconditionally again — fails
check 1 on all six entry points, because each raises the generic sentence that
check 1 asserts is absent.

Peak RSS: the run JSON reports about 45 MB, the interpreter plus the extension
plus two parked threads. This file builds no large input at all.

Usage:
    uv run hyper-test pool_error_not_overwritten
"""

# hyper-test: db_isolated

from __future__ import annotations

import threading
from collections.abc import Callable

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_exec_many,
    _db_execute,
    _db_pipeline,
    _db_pool_stats,
    _db_query,
    _db_query_dicts,
    _db_query_json,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Every connection of the pool goes to one parked thread, so the calling
#: thread has none and cannot ever get one. Two is the smallest shape that is
#: still a pool rather than a single connection.
_POOL_SIZE = 2

#: A handle no ``_db_configure`` ever produced. The acquire returns null for it
#: without a diagnosis, which is the case the guard must leave alone.
_UNCONFIGURED_HANDLE = 999_999


def _park_every_connection(pool: int) -> tuple[list[threading.Thread], threading.Event]:
    """Start one thread per pool connection and leave each holding its slot.

    Each thread runs a query — which claims a thread-owned slot and pins that
    connection to the thread — and then waits. Nothing releases the slot while
    the thread is alive, which is the regime being reproduced.
    """
    holding = threading.Barrier(_POOL_SIZE + 1)
    release = threading.Event()

    def hold() -> None:
        _db_query(pool, "SELECT 1", [])
        holding.wait(timeout=30)
        release.wait(timeout=60)

    threads = [threading.Thread(target=hold, daemon=True) for _ in range(_POOL_SIZE)]
    for t in threads:
        t.start()
    holding.wait(timeout=30)
    return threads, release


def _raise_from(call: Callable[[], object]) -> BaseException | None:
    try:
        call()
    except BaseException as exc:  # noqa: BLE001
        # blind-except: the subject IS the exception the native layer raises;
        # every assertion below reads it.
        return exc
    return None


def main() -> bool:
    pool = isolated_native_pool(_POOL_SIZE)
    threads, release = _park_every_connection(pool)

    try:
        # ── 1: every entry point raises the diagnosis, not the generic line ──
        entry_points: list[tuple[str, Callable[[], object]]] = [
            ("_db_query", lambda: _db_query(pool, "SELECT 1", [])),
            ("_db_query_dicts", lambda: _db_query_dicts(pool, "SELECT 1", [])),
            ("_db_query_json", lambda: _db_query_json(pool, "SELECT 1", [])),
            ("_db_execute", lambda: _db_execute(pool, "SELECT 1", [])),
            ("_db_exec_many", lambda: _db_exec_many(pool, "SELECT $1::int", [[1]])),
            ("_db_pipeline", lambda: _db_pipeline(pool, ["SELECT 1"])),
        ]
        for name, call in entry_points:
            waits_before = _db_pool_stats(pool)["wait_count"]
            exc = _raise_from(call)
            waits = _db_pool_stats(pool)["wait_count"] - waits_before
            message = "" if exc is None else str(exc)
            check(f"{name} raises", exc is not None, "it returned instead")
            check(
                f"{name} names the undersized pool",
                "Pool undersized" in message,
                f"raised {message!r}",
            )
            check(
                f"{name} quotes the configured pool size",
                f"all {_POOL_SIZE} connections" in message,
                f"raised {message!r}",
            )
            check(
                f"{name} names the setting to raise",
                "HYPER_POOL_SIZE" in message,
                f"raised {message!r}",
            )
            check(
                f"{name} does NOT raise the generic message instead",
                "Database connection unavailable" not in message,
                f"the diagnosis was overwritten: {message!r}",
            )
            # ── 3: and it does so without entering the pool's timed wait ──
            # The pool counts every wait it enters; the fast-fail arm answers
            # before one, so the count does not move — a condition, not a
            # claim about how fast the machine returned.
            check(
                f"{name} fails fast (never enters the pool's timed wait)",
                waits == 0,
                f"entered the wait {waits} time(s) — the fast-fail arm was not reached",
            )
    finally:
        release.set()
        for t in threads:
            t.join(timeout=30)
        _db_close_pool(pool)

    # ── 2: with no diagnosis, the generic message is still what is raised ──
    exc = _raise_from(lambda: _db_query(_UNCONFIGURED_HANDLE, "SELECT 1", []))
    message = "" if exc is None else str(exc)
    check("an unconfigured handle still raises", exc is not None, "it returned")
    check(
        "an unconfigured handle raises the generic message",
        "Database connection unavailable" in message,
        f"raised {message!r}",
    )
    check(
        "an unconfigured handle does not raise a missing-exception error",
        "without setting an exception" not in message,
        f"raised {message!r}",
    )

    return finish()


if __name__ == "__main__":
    run_main(main)
