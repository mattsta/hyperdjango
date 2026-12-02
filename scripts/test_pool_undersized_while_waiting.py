#!/usr/bin/env python3
"""A thread waiting in a pool is told the pool is undersized once it is.

What was wrong. pg.zig pins one pool connection to every thread that queries,
for the thread's life, so a pool with fewer connections than querying threads
reaches a state no wait can leave: every connection is owned by a thread that
will not give it back. ``acquireConnByHandle`` detects that and refuses with
"Pool undersized" instead of entering the pool's timed wait — but it asked
ONCE, before ``pool.acquire``. A thread that arrived while any connection was
still merely checked out (a peer still connecting before it claimed its slot —
the pool grows lazily, so that is a whole handshake wide — or a connection
held for a transaction) entered the wait, and when that connection then became
thread-owned nothing woke the waiter or asked again: it slept out the whole
acquire timeout and surfaced as ``PoolAcquireTimeout``, the message that tells
an operator to wait longer rather than to size the pool. That is what ten
threads starting at once on an eight-connection pool saw. A transaction's own
acquire (``_db_conn_acquire``) never asked at all, so BEGIN on a pool whose
every connection was thread-owned waited out the timeout too.

The pool now asks its caller's question every time it is about to wait
(``Pool.acquireUnless``), and the thread that claims a pool's last connection
for its slot wakes the waiters (``Pool.wakeWaiters``) so each asks again. The
transaction acquire asks the same question.

What this proves, through the real driver on a pool whose acquire timeout is
set to five seconds (so the old behaviour answers ``PoolAcquireTimeout`` and
the fixed one ``Pool undersized`` — the error KIND is the assertion, never an
elapsed time):

1. Two threads parked in the wait while the last connection is held for a
   transaction: when it is released, one gets it and claims its slot, and the
   other leaves with "Pool undersized", not a timeout; the pool records no
   timeout and no waiter is left behind.
2. A transaction's acquire on a pool whose every connection is thread-owned is
   refused with "Pool undersized", not a timeout.
3. The shape it was seen in: pool size + 2 threads querying at once. Exactly
   the pool's size of them succeed and the other two are refused with "Pool
   undersized", whichever side of the check each one arrived on.

Peak RSS: about 50 MB (the interpreter, the extension and a handful of parked
threads); nothing here builds a large input.

# hyper-test: db_isolated
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_conn_acquire,
    _db_conn_release,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

POOL_SIZE = 3

#: The pool's acquire timeout for this file. Short enough that the old
#: behaviour finishes the file with a ``PoolAcquireTimeout`` to read rather
#: than hanging it; the fixed behaviour never reaches it.
ACQUIRE_TIMEOUT_MS = 5000

#: Bound on waiting for a state the test itself set up (threads parked,
#: threads joined). Not an assertion: a condition that never arrives fails
#: the check that reads it.
SETUP_BOUND_S = 30.0


@dataclass(slots=True)
class Outcome:
    """What one querying thread got."""

    succeeded: bool = False
    error: str = ""
    #: Set once the query has answered either way.
    answered: threading.Event = field(default_factory=threading.Event)


@dataclass(slots=True)
class Holders:
    """Threads that each hold one thread-owned connection until released."""

    threads: list[threading.Thread] = field(default_factory=list)
    release: threading.Event = field(default_factory=threading.Event)


def _pool() -> int:
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", ACQUIRE_TIMEOUT_MS):
        return isolated_native_pool(POOL_SIZE)


def _hold(pool: int, count: int) -> Holders:
    """Start ``count`` threads that query once — claiming a slot each — and
    stay alive until released."""
    holders = Holders()
    ready = threading.Barrier(count + 1)

    def hold() -> None:
        _db_query(pool, "SELECT 1", [])
        ready.wait(timeout=SETUP_BOUND_S)
        holders.release.wait(timeout=120)

    holders.threads = [threading.Thread(target=hold, daemon=True) for _ in range(count)]
    for thread in holders.threads:
        thread.start()
    ready.wait(timeout=SETUP_BOUND_S)
    return holders


def _query_into(pool: int, outcome: Outcome, keep: threading.Event) -> None:
    try:
        _db_query(pool, "SELECT 1", [])
        outcome.succeeded = True
    except Exception as exc:  # noqa: BLE001
        # blind-except: the exception IS the subject; the checks read it.
        outcome.error = str(exc)
    outcome.answered.set()
    # A thread that got a connection keeps it (and its slot) for the rest of
    # the check, as a serving thread would.
    keep.wait(timeout=120)


def _wait_for_waiters(pool: int, want: int) -> int:
    deadline = time.monotonic() + SETUP_BOUND_S
    seen = _db_pool_stats(pool)["waiters"]
    while seen != want and time.monotonic() < deadline:
        time.sleep(0.005)
        seen = _db_pool_stats(pool)["waiters"]
    return seen


def _await_answers(outcomes: list[Outcome]) -> None:
    """Block until every querying thread has its answer (bounded; a thread
    that never answers leaves its outcome empty for the checks to report)."""
    for outcome in outcomes:
        outcome.answered.wait(timeout=SETUP_BOUND_S)


def _finish_threads(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(timeout=SETUP_BOUND_S)


def check_parked_waiter_is_told() -> None:
    print("\n── a parked waiter is told once the last connection is thread-owned ──")
    pool = _pool()
    pinned = _db_conn_acquire(pool)
    holders = _hold(pool, POOL_SIZE - 1)
    keep = threading.Event()
    outcomes = [Outcome(), Outcome()]
    waiters = [
        threading.Thread(target=_query_into, args=(pool, o, keep), daemon=True)
        for o in outcomes
    ]
    try:
        for thread in waiters:
            thread.start()
        parked = _wait_for_waiters(pool, 2)
        check("both threads are waiting in the pool", parked == 2, f"waiters={parked}")
        # The transaction ends: its connection goes back, one waiter takes it
        # and claims it for its slot, and now every connection is thread-owned.
        _db_conn_release(pinned)
        pinned = None
        _await_answers(outcomes)
        succeeded = [o for o in outcomes if o.succeeded]
        refused = [o for o in outcomes if o.error]
        check("one waiter got the released connection", len(succeeded) == 1)
        check("the other was refused", len(refused) == 1, str(outcomes))
        message = refused[0].error if refused else ""
        check(
            "with the undersized diagnosis",
            "Pool undersized" in message,
            f"raised {message!r}",
        )
        check(
            "not an acquire timeout",
            "PoolAcquireTimeout" not in message,
            f"raised {message!r}",
        )
        stats = _db_pool_stats(pool)
        check("the pool recorded no timeout", stats["timeout_count"] == 0, str(stats))
        check("and no waiter is left in it", stats["waiters"] == 0, str(stats))
    finally:
        if pinned is not None:
            _db_conn_release(pinned)
        keep.set()
        holders.release.set()
        _finish_threads(waiters)
        _finish_threads(holders.threads)
        _db_close_pool(pool)


def check_transaction_acquire_is_told() -> None:
    print("\n── a transaction's acquire on a fully thread-owned pool ──")
    pool = _pool()
    holders = _hold(pool, POOL_SIZE)
    try:
        message = ""
        try:
            handle = _db_conn_acquire(pool)
            _db_conn_release(handle)
        except Exception as exc:  # noqa: BLE001
            # blind-except: the exception IS the subject.
            message = str(exc)
        check(
            "is refused with the undersized diagnosis",
            "Pool undersized" in message,
            f"raised {message!r}",
        )
        check(
            "not an acquire timeout",
            "PoolAcquireTimeout" not in message,
            f"raised {message!r}",
        )
        stats = _db_pool_stats(pool)
        check("the pool recorded no timeout", stats["timeout_count"] == 0, str(stats))
    finally:
        holders.release.set()
        _finish_threads(holders.threads)
        _db_close_pool(pool)


def check_threads_starting_at_once() -> None:
    print(f"\n── {POOL_SIZE + 2} threads querying at once on {POOL_SIZE} ──")
    pool = _pool()
    keep = threading.Event()
    start = threading.Barrier(POOL_SIZE + 2)
    outcomes = [Outcome() for _ in range(POOL_SIZE + 2)]

    def run(outcome: Outcome) -> None:
        start.wait(timeout=SETUP_BOUND_S)
        _query_into(pool, outcome, keep)

    threads = [threading.Thread(target=run, args=(o,), daemon=True) for o in outcomes]
    try:
        for thread in threads:
            thread.start()
        _await_answers(outcomes)
        succeeded = sum(1 for o in outcomes if o.succeeded)
        errors = [o.error for o in outcomes if o.error]
        check(
            f"exactly {POOL_SIZE} threads got a connection",
            succeeded == POOL_SIZE,
            f"{succeeded} succeeded",
        )
        check(
            "the other two were refused as undersized",
            len(errors) == 2 and all("Pool undersized" in e for e in errors),
            str(errors),
        )
        check(
            "neither waited out the acquire timeout",
            not any("PoolAcquireTimeout" in e for e in errors),
            str(errors),
        )
    finally:
        keep.set()
        _finish_threads(threads)
        _db_close_pool(pool)


def main() -> bool:
    check_parked_waiter_is_told()
    check_transaction_acquire_is_told()
    check_threads_starting_at_once()
    return finish()


if __name__ == "__main__":
    run_main(main)
