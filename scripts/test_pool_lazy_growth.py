#!/usr/bin/env python3
"""A pool opens what it needs, not what it was configured to hold.

Creating a pool used to open every one of its connections before returning, so
process startup cost scaled with the configured ceiling rather than with the
work the process does. The postmaster accepts every socket instantly and then
forks backends one at a time, so many processes starting together queue behind
each other's forks; past a point the connections at the back of that queue miss
the connect timeout and pool creation fails outright — for connections nobody
was going to use.

The pool now opens a small eager set and fills the rest on demand, one slot per
acquire that finds the free-list empty. These tests pin that contract:

1. init opens exactly the eager count; the rest of the slots stay empty
2. the eager count is clamped to [1, size] (never zero — credentials must be
   proven at init; never above size — there is no slot for it)
3. an acquire with an empty free-list grows instead of waiting
4. growth stops at `size`
5. a grown connection is a full pool member (queries, returns to the free-list)
6. the process-wide storm the old behavior caused is gone: N processes creating
   pools simultaneously cause N * eager backends, not N * size

Run:  uv run hyper-test pool_lazy_growth
"""

# hyper-test: db_isolated

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_pool_stats,
    _db_query,
)

from hyperdjango.testkit.nativepool import isolated_native_pool

_PASS = 0
_FAIL = 0

_REPO_ROOT = Path(__file__).resolve().parent.parent
# Every process in the storm phase creates a pool at this ceiling. Eager-open
# behavior would ask PostgreSQL for _STORM_PROCS * _STORM_SIZE backend forks in
# one instant; on-demand growth asks for _STORM_PROCS * eager.
_STORM_PROCS = 12
_STORM_SIZE = 32


def check(name: str, condition: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def configure(size: int, eager: int) -> int:
    """A pool of `size` on this file's own database, `eager` slots pre-filled."""
    return isolated_native_pool(size, 10000, 0, None, None, eager)


def backends_of(handle: int) -> int:
    """Connections this pool has actually opened = size - never-filled slots."""
    stats = _db_pool_stats(handle)
    return int(stats["total"]) - int(stats["missing"])


# ── 1-2: init opens the eager count, clamped to [1, size] ────────────────────


def test_init_opens_only_the_eager_count() -> None:
    print("\n=== init opens only the eager count ===")
    handle = configure(size=8, eager=2)
    try:
        stats = _db_pool_stats(handle)
        check("pool capacity is the configured size", stats["total"] == 8, str(stats))
        check("eager connections are resident", stats["available"] == 2, str(stats))
        check("the other six slots are empty", stats["missing"] == 6, str(stats))
        check("nothing is checked out yet", stats["in_use"] == 0, str(stats))
        check("only two backends were opened", backends_of(handle) == 2)
    finally:
        _db_close_pool(handle)


def test_eager_count_is_clamped() -> None:
    print("\n=== the eager count is clamped to [1, size] ===")
    # 0 means "the pool's own safe minimum" — never actually zero, because a
    # pool that opened nothing would report a bad host or a refused role from
    # the first query instead of from creation.
    handle = configure(size=8, eager=0)
    try:
        stats = _db_pool_stats(handle)
        check(
            "zero falls back to a non-empty minimum",
            1 <= stats["available"] <= 8,
            str(stats),
        )
        check(
            "the minimum is small, not the whole pool",
            stats["available"] < 8,
            str(stats),
        )
    finally:
        _db_close_pool(handle)

    # Above the ceiling there is no slot to put the connection in.
    handle = configure(size=3, eager=99)
    try:
        stats = _db_pool_stats(handle)
        check("eager above size is capped at size", stats["available"] == 3, str(stats))
        check("nothing is left missing", stats["missing"] == 0, str(stats))
    finally:
        _db_close_pool(handle)


def test_bad_credentials_still_fail_at_creation() -> None:
    print("\n=== a pool that cannot connect still fails at creation ===")
    # The eager minimum is what preserves this: creation, not the first query,
    # is where an unreachable host or a wrong database is reported.
    failed = False
    detail = ""
    try:
        handle = _db_configure(
            # db-url-fixture: a role and a database that do not exist. Creation
            # failing IS the assertion; nothing is ever read or written here.
            "postgresql://nosuchrole:@127.0.0.1:5432/nosuchdatabase_hyper",
            8,
            2000,
            0,
            None,
            None,
            0,
        )
        _db_close_pool(handle)
    except Exception as exc:  # noqa: BLE001 - the message IS the assertion
        failed = True
        detail = str(exc)
    check("creation raises rather than returning a broken pool", failed, detail)
    check(
        "the message names the connection it could not make",
        "connect" in detail.lower(),
        detail,
    )


# ── 3-5: acquire grows, growth stops at size, grown conns are full members ───


def test_acquire_grows_on_demand() -> None:
    print("\n=== an acquire with an empty free-list grows the pool ===")
    handle = configure(size=6, eager=1)
    try:
        before = backends_of(handle)
        check("one backend before any query", before == 1, f"got {before}")

        # A query takes the one resident connection and pins it to this thread.
        rows = _db_query(handle, "select 1 as n", [])
        check("the first query works off the eager connection", len(rows) == 1)

        # A second thread's worth of work has no resident connection left, so
        # the pool fills an empty slot for it rather than waiting.
        results: list[int] = []
        errors: list[str] = []

        def worker() -> None:
            try:
                _db_query(handle, "select 2 as n", [])
                results.append(backends_of(handle))
            except Exception as exc:  # noqa: BLE001 - reported as a failure below
                errors.append(str(exc))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=30)
        check("the second thread's query completed", not errors, "; ".join(errors))
        check("it did not block", not thread.is_alive())
        check(
            "growing added exactly one backend",
            results == [2],
            f"got {results}",
        )
        check(
            "capacity is untouched by growth",
            _db_pool_stats(handle)["total"] == 6,
            str(_db_pool_stats(handle)),
        )
    finally:
        _db_close_pool(handle)


def test_growth_stops_at_size() -> None:
    print("\n=== concurrent demand grows the pool to size and no further ===")
    # `size` concurrent workers, each pinning one connection: exactly enough
    # demand to fill every empty slot at once. One more would be the separately
    # documented undersized-pool regime (more worker threads than slots), which
    # is not what this test is about.
    size = 4
    handle = configure(size=size, eager=1)
    try:
        barrier = threading.Barrier(size + 1)
        errors: list[str] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=30)
                _db_query(handle, "select pg_sleep(0.05)", [])
            except Exception as exc:  # noqa: BLE001 - reported as a failure below
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(size)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=30)
        for thread in threads:
            thread.join(timeout=60)

        check("every worker finished", all(not t.is_alive() for t in threads))
        check("no worker errored", not errors, "; ".join(errors[:2]))
        opened = backends_of(handle)
        check(
            "the pool opened at most `size` backends",
            opened <= size,
            f"opened {opened} for size {size}",
        )
        stats = _db_pool_stats(handle)
        check(
            "available + in_use + missing still accounts for every slot",
            stats["available"] + stats["in_use"] + stats["missing"] == size,
            str(stats),
        )
    finally:
        _db_close_pool(handle)


# ── 6: the startup storm itself ──────────────────────────────────────────────


def _storm_child(eager: int) -> int:
    """Child entry point: create one pool, print the backends it opened."""
    handle = configure(size=_STORM_SIZE, eager=eager)
    print(json.dumps({"backends": backends_of(handle)}), flush=True)
    _db_close_pool(handle)
    return 0


def _run_storm(eager: int) -> tuple[int, float, int]:
    """Run `_STORM_PROCS` pool creations at once.

    Returns (total backends opened, wall seconds, processes that failed).
    """
    children = [
        subprocess.Popen(
            [sys.executable, __file__, "--storm-child", str(eager)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=str(_REPO_ROOT),
        )
        for _ in range(_STORM_PROCS)
    ]
    start = time.monotonic()
    backends = 0
    failures = 0
    for child in children:
        out, _ = child.communicate(timeout=300)
        payload = [ln for ln in out.splitlines() if ln.startswith("{")]
        if child.returncode != 0 or not payload:
            failures += 1
            continue
        backends += int(json.loads(payload[-1])["backends"])
    return backends, time.monotonic() - start, failures


def test_simultaneous_pool_creation_does_not_storm() -> None:
    print("\n=== simultaneous pool creation asks for a bounded number of forks ===")
    eager_backends, eager_secs, eager_fails = _run_storm(_STORM_SIZE)
    lazy_backends, lazy_secs, lazy_fails = _run_storm(0)

    check("no process failed opening the whole pool", eager_fails == 0)
    check("no process failed with on-demand growth", lazy_fails == 0)
    check(
        "opening the whole pool costs one backend per slot per process",
        eager_backends == _STORM_PROCS * _STORM_SIZE,
        f"got {eager_backends}",
    )
    check(
        "on-demand growth costs a small constant per process",
        lazy_backends <= _STORM_PROCS * 4,
        f"got {lazy_backends} for {_STORM_PROCS} processes",
    )
    # The point of the change: the demand the postmaster sees at startup is
    # proportional to the work, not to the ceiling. A factor this large is far
    # outside the run-to-run noise of a loaded machine.
    check(
        "on-demand growth causes at least 4x fewer backends",
        lazy_backends * 4 <= eager_backends,
        f"lazy={lazy_backends} eager={eager_backends}",
    )
    print(
        f"    → whole-pool: {eager_backends} backends in {eager_secs:.2f}s | "
        f"on-demand: {lazy_backends} backends in {lazy_secs:.2f}s"
    )


def main() -> int:
    if len(sys.argv) > 2 and sys.argv[1] == "--storm-child":
        return _storm_child(int(sys.argv[2]))

    test_init_opens_only_the_eager_count()
    test_eager_count_is_clamped()
    test_bad_credentials_still_fail_at_creation()
    test_acquire_grows_on_demand()
    test_growth_stops_at_size()
    test_simultaneous_pool_creation_does_not_storm()

    print(f"\n{'=' * 60}")
    print(f"Results: {_PASS} passed, {_FAIL} failed")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
