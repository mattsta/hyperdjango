#!/usr/bin/env python3
"""Test connection timeout and query timeout configuration.

Tests:
1. Default connection (no explicit timeout) works
2. Explicit connect_timeout passes through to pool
3. Query timeout (statement_timeout) kills long-running queries
4. Query timeout does NOT affect fast queries
5. Connect timeout rejects unreachable hosts
6. Settings integration (conf.py defaults)
7. Timeout error messages are proper Python exceptions
"""

# hyper-test: db_isolated

import sys
import time

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_query,
)

from hyperdjango.testkit.nativepool import isolated_native_pool


def main():
    passed = 0
    failed = 0

    def check(name, condition, detail=""):
        nonlocal passed, failed
        if condition:
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name} — {detail}")
            failed += 1

    # ── Test 1: Default connection (backward compatible) ──────────────────
    print("\n=== Test 1: Default connection (no explicit timeouts) ===")
    pool = isolated_native_pool(2)
    check("default pool connects", pool >= 0, f"handle={pool}")
    rows = _db_query(pool, "SELECT 1", [])
    check("simple query works", len(rows) == 1 and rows[0][0] == 1, f"got {rows}")
    _db_close_pool(pool)

    # ── Test 2: Explicit connect timeout ──────────────────────────────────
    print("\n=== Test 2: Explicit connect timeout ===")
    pool = isolated_native_pool(2, 5000, 0)  # 5s connect, no query timeout
    check("pool with 5s connect timeout works", pool >= 0)
    rows = _db_query(pool, "SELECT 42", [])
    check("query works with connect timeout set", rows[0][0] == 42)
    _db_close_pool(pool)

    # ── Test 3: Query timeout kills long queries ──────────────────────────
    print("\n=== Test 3: Query timeout (statement_timeout) ===")
    pool = isolated_native_pool(2, 10000, 500)  # 500ms query timeout
    check("pool with 500ms query timeout", pool >= 0)

    # Fast query should succeed
    rows = _db_query(pool, "SELECT 1", [])
    check("fast query succeeds under timeout", len(rows) == 1)

    # Slow query should be killed by PostgreSQL
    timed_out = False
    try:
        _db_query(pool, "SELECT pg_sleep(5)", [])  # 5s sleep vs 500ms timeout
    except RuntimeError as e:
        timed_out = True
        check("slow query raises RuntimeError", True)
        # The proof that the 500 ms statement_timeout cut the 5 s sleep short is
        # PostgreSQL's own verdict: SQLSTATE 57014, "canceling statement due to
        # statement timeout". A sleep that ran to its end returns a row, and a
        # cancellation for any other reason says so — how long either took is
        # the host's load, not the setting.
        err_msg = str(e).lower()
        check(
            "PostgreSQL cancelled the sleep for its statement timeout",
            "statement timeout" in err_msg,
            f"msg: {e}",
        )

    if not timed_out:
        check(
            "slow query was cancelled by timeout",
            False,
            "pg_sleep(5) completed without timeout!",
        )

    # Connection should still be usable after timeout
    rows = _db_query(pool, "SELECT 'still alive'", [])
    check(
        "connection usable after timeout",
        len(rows) == 1 and rows[0][0] == "still alive",
    )
    _db_close_pool(pool)

    # ── Test 4: No query timeout (0 = unlimited) ─────────────────────────
    print("\n=== Test 4: No query timeout (unlimited) ===")
    pool = isolated_native_pool(2, 10000, 0)  # no query timeout
    # pg_sleep(0.1) = 100ms — should complete fine with no timeout
    t0 = time.perf_counter()
    rows = _db_query(pool, "SELECT pg_sleep(0.1)", [])
    elapsed = time.perf_counter() - t0
    check("100ms query completes with no timeout", len(rows) == 1)
    # The sleep ran to its end rather than being cut short. How much longer
    # than 100 ms the round trip took is the host's load, not the setting.
    check("the 100 ms sleep ran to its end", elapsed > 0.05, f"took {elapsed:.2f}s")
    _db_close_pool(pool)

    # ── Test 5: Connect timeout with unreachable host ─────────────────────
    print("\n=== Test 5: Connect timeout with unreachable host ===")
    # Use a non-routable IP to trigger connect timeout
    # db-url-fixture: TEST-NET-1, reserved by RFC 5737 and routed nowhere. The
    # point of the address is that the connection never completes.
    bad_conn_str = "postgresql://user:pass@192.0.2.1:5432/nope"
    t0 = time.perf_counter()
    try:
        # 1s connect timeout — should fail fast instead of hanging
        bad_pool = _db_configure(bad_conn_str, 1, 1000, 0)
        # If we somehow connected, clean up
        _db_close_pool(bad_pool)
        check("unreachable host raises error", False, "connected to non-routable IP!")
    except RuntimeError:
        elapsed = time.perf_counter() - t0
        check("unreachable host raises RuntimeError", True)
        # Nothing but a clock separates "the 1 s connect timeout fired" from
        # "the kernel gave up on the SYN" (~75 s on macOS, ~127 s on Linux), so
        # this is a window — set against the kernel's give-up, not against how
        # fast this machine is.
        # timing-window: 30 s is thirty times the configured 1 s timeout and
        # well under half the fastest kernel SYN give-up.
        check(
            "connect timeout fired before the kernel gave up",
            elapsed < 30.0,
            f"took {elapsed:.2f}s",
        )

    # ── Test 6: Settings integration ──────────────────────────────────────
    print("\n=== Test 6: Settings integration ===")
    from hyperdjango.conf import DEFAULTS, get_setting

    check(
        "CONNECT_TIMEOUT_MS default is 10000", DEFAULTS["CONNECT_TIMEOUT_MS"] == 10000
    )
    check(
        "QUERY_TIMEOUT_MS default is None (no limit)",
        DEFAULTS["QUERY_TIMEOUT_MS"] is None,
    )
    check("get_setting CONNECT_TIMEOUT_MS", get_setting("CONNECT_TIMEOUT_MS") == 10000)
    check("get_setting QUERY_TIMEOUT_MS", get_setting("QUERY_TIMEOUT_MS") is None)

    # ── Summary ───────────────────────────────────────────────────────────
    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed")
    if failed > 0:
        sys.exit(1)
    print("All connection timeout tests passed!")


if __name__ == "__main__":
    main()
