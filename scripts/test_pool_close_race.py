#!/usr/bin/env python3
"""Pool close vs in-flight operation lifetime race (native `db_close_pool`).

`_db_close_pool` destroys the native pg pool while OTHER threads may still be
inside an operation that resolved the same pool handle — a pinned acquire
(`_db_conn_acquire`), a query on a checked-out connection, or the release that
returns it. On the multiplexing DB path those operations run on offload
executor threads with no lock ordering against `Database.disconnect()`, so a
close that lands mid-operation frees the pool under the operation's feet and
the subsequent `pool.acquire()` / `conn.release()` is a use-after-free SIGSEGV
(observed in CI as `test_pinned_conns_r9` dying with exit -11 during teardown).

This file drives that exact interleaving deterministically hard: hammer
threads run tight acquire→execute→release (pinned path) and plain-query
(pool acquire/release path) loops against a fresh pool while the main thread
closes it mid-storm. Correct behavior: every in-flight operation either
completes against the still-alive pool or fails with a clean RuntimeError
("PoolClosed" / "Query failed" / no pool) once the handle is closed — the
process must never die.

How a round ends. Closing a pool wakes every thread waiting in its acquire,
and each leaves with PoolClosed at once. So the pool here is opened with the
platform's own connect timeout (a healthy connect on a loaded host is never
cut short) and an acquire timeout far longer than any round is allowed to
take: a round finishes because the close woke its waiters, and a hammer that
instead came back with PoolAcquireTimeout, or had not come back by the join,
is a failure. The pool used to wake nobody, its one timeout served as both
budgets, and this file had to shrink the connect budget to a per-round share
of its own run time — which a loaded host's first connect then overran.

Usage:
    uv run hyper-test pool_close_race
    DATABASE_URL=... uv run python scripts/test_pool_close_race.py
"""

# hyper-test: db_isolated

import random
import threading
import time

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_release,
    _db_execute,
    _db_mark_per_op_thread,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.conf import get_setting
from hyperdjango.testkit import (
    TestRun,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

ROUNDS = 25
PINNED_HAMMERS = 4
QUERY_HAMMERS = 4  # unmarked threads → thread-owned slot path (claim/lazy/reap)
OFFLOAD_HAMMERS = 4  # offload-marked threads → per-op acquire/release path
POOL_SIZE = 3  # smaller than the hammer count → real acquire contention
# The platform's connect budget, not a share of this file's: a round no longer
# pays any timeout, so there is nothing to trade it against.
CONNECT_TIMEOUT_MS = int(get_setting("CONNECT_TIMEOUT_MS"))
QUERY_TIMEOUT_MS = CONNECT_TIMEOUT_MS
# The longest a hammer may take to come back after the close: a connect a
# growing acquire began just before it (one connect budget) and the query it
# then runs. A hang detector, not a speed claim.
JOIN_CEILING_S = CONNECT_TIMEOUT_MS / 1000 * 2
# Far past the join: a waiter that the close did not wake would still be
# waiting when the join gives up on it, and could never pass for one it woke.
ACQUIRE_TIMEOUT_MS = min(int(JOIN_CEILING_S * 1000) * 30, 3_600_000)
# Close lands anywhere from "immediately" to "mid-steady-state" so successive
# rounds sweep the window across acquire, execute, and release.
CLOSE_DELAY_RANGE_S = (0.0, 0.03)
# The message a waiter the close did not wake would have ended with.
ACQUIRE_TIMEOUT_PREFIX = "PoolAcquireTimeout"


def _clean_failure(exc: RuntimeError, errors: list[str], where: str) -> None:
    """A RuntimeError is how a closed pool answers — unless it is a timeout."""
    if str(exc).startswith(ACQUIRE_TIMEOUT_PREFIX):
        errors.append(f"{where}: waited out its acquire timeout: {exc}")


def _pinned_hammer(handle: int, stop: threading.Event, errors: list[str]) -> None:
    while not stop.is_set():
        try:
            h = _db_conn_acquire(handle)
        except RuntimeError as exc:
            _clean_failure(exc, errors, "pinned acquire")
            return  # pool closed — clean
        try:
            _db_execute(h, "SELECT 1", [])
        except RuntimeError:
            pass  # connection torn down mid-query — clean typed failure
        except BaseException as exc:  # noqa: BLE001 - anything else is a bug
            errors.append(f"pinned execute raised {exc!r}")
        finally:
            try:
                _db_conn_release(h)
            except BaseException as exc:  # noqa: BLE001
                errors.append(f"pinned release raised {exc!r}")


def _query_hammer(handle: int, stop: threading.Event, errors: list[str]) -> None:
    while not stop.is_set():
        try:
            _db_query(handle, "SELECT 1", [])
        except RuntimeError as exc:
            _clean_failure(exc, errors, "plain query")
            return  # pool closed — clean
        except BaseException as exc:  # noqa: BLE001
            errors.append(f"plain query raised {exc!r}")
            return


def _offload_hammer(handle: int, stop: threading.Event, errors: list[str]) -> None:
    # The multiplexing-loop DB executor path: worker threads marked so every
    # query acquires from the pool and releases per op — the exact path the
    # CI teardown SIGSEGV crashed on.
    _db_mark_per_op_thread()
    _query_hammer(handle, stop, errors)


def _round(rnd: int, rng: random.Random, errors: list[str]) -> None:
    handle = _db_configure(
        DB_URL, POOL_SIZE, CONNECT_TIMEOUT_MS, QUERY_TIMEOUT_MS, None, None
    )
    held = _db_pool_stats(handle)
    if held["acquire_timeout_ms"] != ACQUIRE_TIMEOUT_MS:
        errors.append(
            f"round {rnd}: pool holds acquire timeout {held['acquire_timeout_ms']}, "
            f"not the {ACQUIRE_TIMEOUT_MS} the setting names"
        )
    if held["connect_timeout_ms"] != CONNECT_TIMEOUT_MS:
        errors.append(
            f"round {rnd}: pool holds connect timeout {held['connect_timeout_ms']}, "
            f"not the platform's {CONNECT_TIMEOUT_MS}"
        )
    stop = threading.Event()
    targets = (
        [_pinned_hammer] * PINNED_HAMMERS
        + [_query_hammer] * QUERY_HAMMERS
        + [_offload_hammer] * OFFLOAD_HAMMERS
    )
    threads = [
        threading.Thread(target=t, args=(handle, stop, errors), daemon=True)
        for t in targets
    ]
    for t in threads:
        t.start()

    time.sleep(rng.uniform(*CLOSE_DELAY_RANGE_S))
    _db_close_pool(handle)

    stop.set()
    for t in threads:
        t.join(timeout=JOIN_CEILING_S)
        if t.is_alive():
            errors.append(f"round {rnd}: hammer thread still running after close")


def main() -> bool:
    run = TestRun()
    print("=" * 64)
    print("Pool close vs in-flight native op race")
    print(
        f"{ROUNDS} rounds, connect {CONNECT_TIMEOUT_MS} ms, acquire "
        f"{ACQUIRE_TIMEOUT_MS} ms, {JOIN_CEILING_S:.0f}s join"
    )
    print("=" * 64)
    rng = random.Random(0xC10E5)

    errors: list[str] = []
    with override_setting("DB_POOL_ACQUIRE_TIMEOUT_MS", ACQUIRE_TIMEOUT_MS):
        for rnd in range(ROUNDS):
            _round(rnd, rng, errors)
            survived = f"round {rnd + 1:2d}/{ROUNDS}: close mid-storm survived"
            if errors:
                run.check(survived, False, errors[0])
                break
            run.check(survived, True)

    if errors:
        print(f"\nFAIL: {errors[0]} ({len(errors)} error(s) total)")
    else:
        print("(each round = one pool closed mid-storm, every hammer woken by it)")
    print()
    return run.finish()


if __name__ == "__main__":
    run_main(main)
