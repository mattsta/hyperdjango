#!/usr/bin/env python3
"""A closed pool's handle and leftover slot never name the pool that reuses its index.

What was wrong. A native pool handle was its registry index and nothing else,
and the registry gives a closed pool's index to the next ``_db_configure``.
Every question asked by handle was therefore asked by index:

* ``countThreadOwnedForPool`` counts the thread-owned slots recorded against a
  handle. A slot whose owner was mid-query when its pool closed is left alone
  by the close's reaper (reclaiming a mid-op connection would hand one socket
  to two threads) and stays recorded against the old handle until its owner
  touches it again. Once a new pool took the same index, that slot was counted
  as one of the NEW pool's connections, so the new pool's last caller was
  refused as "Pool undersized" while the pool still had a connection to give.
* The closed pool's owner, querying on the handle it still held, was served
  from whatever pool now sat at that index — a different pool, possibly a
  different database.
* A second ``_db_close_pool`` of the closed handle closed the new pool.

The handle now carries the registry entry's generation, bumped on every close
(handle = generation << 20 | index), and thread-owned slots record the whole
handle. A closed pool's handle names nothing, a slot left on it matches
nothing else, and its owner gives it back on its next touch.

What this proves, through the real driver:

1. A thread's slot on pool P1 is busy (blocked on an advisory lock) when P1 is
   closed; the next pool P2 takes P1's registry index under a new generation.
2. P2, sized N, is filled to exactly N thread-owned connections by N threads:
   every one is served, none is refused as undersized, and P2 reports N
   thread-owned connections.
3. P1's owner, querying on P1's handle, is refused with ``PoolClosed`` — not
   served from P2, not refused as undersized.
4. P1's handle names no pool in the stats, and closing it a second time leaves
   P2 open: its threads query it again and are served.

Peak RSS: about 50 MB (the interpreter, the extension and a handful of parked
threads); nothing here builds a large input.

# hyper-test: db_isolated
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: The size of the pool that reuses the closed pool's index.
NEW_POOL_SIZE = 3

#: Bound on waiting for a state the test itself set up (a thread blocked on the
#: lock, threads answered). Not an assertion: a condition that never arrives
#: fails the check that reads it.
SETUP_BOUND_S = 30.0

#: An advisory lock key of this run's own, so no other file's lock is waited on.
LOCK_KEY = secrets.randbits(30) + 1


@dataclass(slots=True)
class Outcome:
    """What one querying call got."""

    succeeded: bool = False
    error: str = ""
    answered: threading.Event = field(default_factory=threading.Event)


def _query_into(pool: int, sql: str, params: list[int], outcome: Outcome) -> None:
    try:
        _db_query(pool, sql, params)
        outcome.succeeded = True
    except Exception as exc:  # noqa: BLE001
        # blind-except: the exception IS the subject; the checks read it.
        outcome.error = str(exc)
    outcome.answered.set()


@dataclass(slots=True)
class OldOwner:
    """The thread whose slot on the first pool is busy when that pool closes."""

    blocked_query: Outcome = field(default_factory=Outcome)
    stale_query: Outcome = field(default_factory=Outcome)
    stale_again: Outcome = field(default_factory=Outcome)
    query_again: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


def _run_old_owner(pool: int, owner: OldOwner) -> None:
    # Claims this thread's slot on the pool, then blocks mid-query on the lock
    # the main thread holds: the slot is busy while the pool closes.
    _query_into(pool, "SELECT pg_advisory_lock($1)", [LOCK_KEY], owner.blocked_query)
    # Idle, still recorded against the closed pool, not touched again until told.
    owner.query_again.wait(timeout=120)
    _query_into(pool, "SELECT 1", [], owner.stale_query)
    _query_into(pool, "SELECT 1", [], owner.stale_again)


@dataclass(slots=True)
class Holder:
    """One of the threads that fills the new pool."""

    first: Outcome = field(default_factory=Outcome)
    second: Outcome = field(default_factory=Outcome)


@dataclass(slots=True)
class Holders:
    items: list[Holder] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)
    again: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


def _fill(pool: int, count: int) -> Holders:
    holders = Holders(items=[Holder() for _ in range(count)])
    start = threading.Barrier(count)

    def hold(holder: Holder) -> None:
        start.wait(timeout=SETUP_BOUND_S)
        _query_into(pool, "SELECT 1", [], holder.first)
        holders.again.wait(timeout=120)
        _query_into(pool, "SELECT 1", [], holder.second)
        holders.release.wait(timeout=120)

    holders.threads = [
        threading.Thread(target=hold, args=(h,), daemon=True) for h in holders.items
    ]
    for thread in holders.threads:
        thread.start()
    for holder in holders.items:
        holder.first.answered.wait(timeout=SETUP_BOUND_S)
    return holders


def _wait_for_lock_waiter(lock_pool: int) -> bool:
    deadline = time.monotonic() + SETUP_BOUND_S
    sql = (
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
        "AND NOT granted AND objid = $1::bigint::oid"
    )
    while time.monotonic() < deadline:
        if _db_query(lock_pool, sql, [LOCK_KEY])[0][0] == 1:
            return True
        time.sleep(0.005)
    return False


def check_reused_index() -> None:
    print("\n── a closed pool's slot and handle against the pool reusing its index ──")
    lock_pool = isolated_native_pool(1)
    old_pool = isolated_native_pool(1)
    new_pool = -1
    owner = OldOwner()
    holders = Holders()
    try:
        old_index = _db_pool_stats(old_pool)["registry_index"]
        _db_query(lock_pool, "SELECT pg_advisory_lock($1)", [LOCK_KEY])
        owner.thread = threading.Thread(
            target=_run_old_owner, args=(old_pool, owner), daemon=True
        )
        owner.thread.start()
        check(
            "the old pool's owner is blocked mid-query",
            _wait_for_lock_waiter(lock_pool),
        )

        # Closed while its owner's slot is busy: the reaper leaves that slot.
        _db_close_pool(old_pool)
        _db_query(lock_pool, "SELECT pg_advisory_unlock($1)", [LOCK_KEY])
        owner.blocked_query.answered.wait(timeout=SETUP_BOUND_S)
        check(
            "the owner's in-flight query finished on its own connection",
            owner.blocked_query.succeeded,
            owner.blocked_query.error,
        )

        new_pool = isolated_native_pool(NEW_POOL_SIZE)
        new_stats = _db_pool_stats(new_pool)
        check(
            "the new pool took the closed pool's registry index",
            new_stats["registry_index"] == old_index,
            f"old index {old_index}, new {new_stats['registry_index']}",
        )
        check(
            "under a handle of its own",
            new_pool != old_pool,
            f"old {old_pool}, new {new_pool}",
        )

        holders = _fill(new_pool, NEW_POOL_SIZE)
        errors = [h.first.error for h in holders.items if h.first.error]
        served = sum(1 for h in holders.items if h.first.succeeded)
        check(
            f"all {NEW_POOL_SIZE} threads filling the new pool were served",
            served == NEW_POOL_SIZE,
            f"{served} served, errors {errors}",
        )
        check(
            "none was refused as undersized",
            not any("Pool undersized" in e for e in errors),
            str(errors),
        )
        owned = _db_pool_stats(new_pool)["thread_owned"]
        check(
            f"the new pool counts exactly its {NEW_POOL_SIZE} thread-owned connections",
            owned == NEW_POOL_SIZE,
            f"thread_owned={owned}",
        )

        # The old owner's next query on the handle it still holds.
        owner.query_again.set()
        owner.stale_query.answered.wait(timeout=SETUP_BOUND_S)
        owner.stale_again.answered.wait(timeout=SETUP_BOUND_S)
        check(
            "the old owner's query on the closed handle is refused",
            not owner.stale_query.succeeded and bool(owner.stale_query.error),
            "it was served",
        )
        check(
            "by name, as a closed pool",
            "PoolClosed" in owner.stale_query.error,
            f"raised {owner.stale_query.error!r}",
        )
        check(
            "not as the new pool's undersized refusal",
            "Pool undersized" not in owner.stale_query.error,
            f"raised {owner.stale_query.error!r}",
        )
        check(
            "and again on the next query, once its leftover slot is given back",
            "PoolClosed" in owner.stale_again.error,
            f"raised {owner.stale_again.error!r}",
        )

        stale_stats = _db_pool_stats(old_pool)
        check(
            "the closed handle names no pool in the stats",
            "total" not in stale_stats,
            str(stale_stats),
        )
        # A second close of the closed handle must not reach the new pool.
        _db_close_pool(old_pool)
        holders.again.set()
        for holder in holders.items:
            holder.second.answered.wait(timeout=SETUP_BOUND_S)
        again_errors = [h.second.error for h in holders.items if h.second.error]
        check(
            "after a second close of the old handle the new pool still serves its threads",
            all(h.second.succeeded for h in holders.items),
            str(again_errors),
        )
        check(
            "and still reports its size",
            _db_pool_stats(new_pool).get("total") == NEW_POOL_SIZE,
            str(_db_pool_stats(new_pool)),
        )
    finally:
        owner.query_again.set()
        holders.again.set()
        holders.release.set()
        if owner.thread is not None:
            owner.thread.join(timeout=SETUP_BOUND_S)
        for thread in holders.threads:
            thread.join(timeout=SETUP_BOUND_S)
        if new_pool >= 0:
            _db_close_pool(new_pool)
        _db_close_pool(lock_pool)


def main() -> bool:
    check_reused_index()
    return finish()


if __name__ == "__main__":
    run_main(main)
