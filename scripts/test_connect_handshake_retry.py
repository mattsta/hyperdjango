#!/usr/bin/env python3
"""A handshake aborted by a saturated server is retried; a rejected role is not.

The pool's connect path already carries bounded retry-with-backoff machinery.
This suite proves it actually engages for the failure a loaded PostgreSQL
produces — the connection is accepted and then torn down partway through the
startup/authentication exchange — and proves it stays out of the way when the
server answers with a real rejection.

The synthetic server lives in scripts/_handshake_proxy.py.

Tests:
1. A pool whose first handshakes are reset still comes up and serves queries.
2. The same under concurrent pool creation (connection-storm shape).
3. A reset arriving before the startup packet is read is ridden out too.
4. A rejected role fails fast instead of burning the whole retry budget.
5. A rejected role behind a resetting front-end still fails fast.
6. Resets beyond the retry budget still surface an error (no infinite retry).
"""

# hyper-test: db_isolated

import pathlib
import re
import sys
import threading
import time
from urllib.parse import quote, urlsplit, urlunsplit

# The synthetic PostgreSQL front-end lives beside this file, not on the package
# path — it has to be importable both here and as a child process entry point.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _handshake_proxy import ProxyProcess  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_query,
)

from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
)  # noqa: E402

# Enough budget that the backoff ladder (25ms doubling, capped at 500ms) can
# absorb a long reset streak. Whether a failure was retried is read from the
# driver's own attempt count, never from how long the call took.
CONNECT_TIMEOUT_MS = 10_000
# The driver's ceiling on handshake attempts per connection
# (zig/src/pg/pool.zig CONNECT_MAX_ATTEMPTS), mirrored so a change on one side
# is a failure here rather than a check that stopped checking.
CONNECT_MAX_ATTEMPTS = 64
# The backoff ladder and the least window a retry is started with
# (CONNECT_BACKOFF_BASE_NS / _CAP_NS / CONNECT_MIN_ATTEMPT_NS), mirrored the
# same way: the driver also gives up when the next backoff would leave less
# than that window, rather than start an attempt that cannot complete.
CONNECT_BACKOFF_BASE_MS = 25
CONNECT_BACKOFF_CAP_MS = 500
CONNECT_MIN_ATTEMPT_MS = 50


def _no_room_for_another(attempts: int, elapsed_ms: int, budget_ms: int) -> bool:
    """The driver's third stopping rule: what is left of the budget would not
    cover the backoff after `attempts` failures plus the least attempt window."""
    backoff = min(
        CONNECT_BACKOFF_BASE_MS << min(attempts - 1, 20), CONNECT_BACKOFF_CAP_MS
    )
    # A lower bound on the driver's own reported elapsed time, like the
    # budget-spent rule beside it: it stopped no earlier than the point where
    # the remainder could not hold another backoff and attempt window.
    return elapsed_ms >= budget_ms - backoff - CONNECT_MIN_ATTEMPT_MS


#: Test 7's resets before the silent server: enough of the backoff ladder to
#: separate one budget from two, leaving room for the stalled attempt to arrive.
RESETS_BEFORE_STALL = 5


def _ladder_ms(failures: int) -> int:
    """The driver's total backoff sleep after ``failures`` failed attempts."""
    return sum(
        min(CONNECT_BACKOFF_BASE_MS << min(k, 20), CONNECT_BACKOFF_CAP_MS)
        for k in range(failures)
    )


#: Test 7's connect budget. The attempt after the resets is started only while
#: more than the next backoff plus the least attempt window is left, so the
#: resets' own time must fit in what the ladder leaves of the budget: at
#: 1500 ms that was ~275 ms for five resets (55 ms each), and on a loaded macOS
#: runner, where a refused or reset connect took ~100 ms to be reported, the
#: driver rightly started no sixth attempt and the silent server was never
#: reached. At 3000 ms the resets have 1775 ms between them.
STALL_BUDGET_MS = 3000
#: Below this the driver kept to one budget; the defect -- the stalled attempt
#: given a fresh budget after the ladder -- ends past the budget by the whole
#: ladder. Half the ladder separates the two whatever the budget (a ratio of
#: the budget, the old 1.25x, separated them only while the ladder was a
#: quarter of it).
STALL_BOUND_MS = STALL_BUDGET_MS + _ladder_ms(RESETS_BEFORE_STALL) // 2
# A role name no PostgreSQL installation will have: the server answers with an
# ErrorResponse, which is a decision and must never be retried.
REJECTED_ROLE = "hyper_no_such_role_handshake_probe"


# The driver states its own accounting in the failure it raises:
#   "... err=error.SocketTimedOut (after 8 attempt(s), 1508ms, budget 1500ms)"
# Those milliseconds are measured INSIDE the handshake loop, so they answer
# "did the driver honour its deadline" without the scheduler delay that
# surrounds the call. Timing the call from out here measures this machine's
# load as much as the driver, which is why these assertions read the report.
_ACCOUNTING_RE = re.compile(r"after (\d+) attempt\(s\), (\d+)ms, budget (\d+)ms")


def driver_accounting(message: str) -> tuple[int, int, int] | None:
    """(attempts, elapsed_ms, budget_ms) the driver reported, or None."""
    m = _ACCOUNTING_RE.search(message)
    if m is None:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


#: The locator this run gave the file, taken apart once. Everything below is
#: that locator with one part changed — the server it points at, or the role it
#: authenticates as — so the proxied connection reaches the SAME database the
#: run provisioned, with the same credentials, and nothing here re-resolves the
#: PG* environment into a second answer about where the database is.
_LOCATOR = urlsplit(isolated_database_url())


def upstream() -> tuple[str, int]:
    """The real server the proxy forwards to, read off the run's own locator."""
    host = _LOCATOR.hostname or "127.0.0.1"
    # A unix-socket host cannot be proxied over TCP; fall back to loopback.
    if host.startswith("/"):
        host = "127.0.0.1"
    return host, _LOCATOR.port or 5432


def conn_str(host: str, port: int, *, user: str | None = None) -> str:
    """This file's locator, re-pointed at `host`:`port` (and optionally a role).

    In clear text (sslmode=disable): the handshakes counted here are the retry
    policy's, and under the default sslmode=prefer a server WITH TLS (CI's)
    adds one by design -- a session it refuses over TLS is tried again in
    clear text, as libpq does -- so a rejected role would reach it twice.
    """
    resolved = quote(user or _LOCATOR.username or "postgres", safe="")
    password = quote(_LOCATOR.password or "", safe="")
    netloc = f"{resolved}:{password}@{host}:{port}"
    query = "&".join(part for part in (_LOCATOR.query, "sslmode=disable") if part)
    return urlunsplit(_LOCATOR._replace(netloc=netloc, query=query))


def main() -> bool:
    host, port = upstream()

    # ── Test 1: mid-handshake resets are ridden out ───────────────────────
    print("\n=== Test 1: pool survives 8 aborted handshakes ===")
    with ProxyProcess(host, port, reset_count=8) as proxy:
        message = ""
        pool = -1
        try:
            pool = _db_configure(
                conn_str("127.0.0.1", proxy.port), 2, CONNECT_TIMEOUT_MS, 0
            )
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            message = str(exc)
        # Coming up IS recovering inside the budget: the driver gives up the
        # moment its connect budget is spent, so a pool past it is an error.
        check("pool came up despite reset handshakes", pool >= 0, f"err={message}")
        if pool >= 0:
            rows = _db_query(pool, "SELECT 1", [])
            check("query works through the proxy", rows[0][0] == 1, f"rows={rows}")
            _db_close_pool(pool)
        stats = proxy.stats
        check("every scripted reset was consumed", stats.reset == 8, f"stats={stats}")
        check(
            "retry attempts outnumber the pool size",
            stats.accepted > 2,
            f"stats={stats}",
        )

    # ── Test 2: same, under concurrent pool creation ──────────────────────
    print("\n=== Test 2: connection storm across 4 concurrent pools ===")
    with ProxyProcess(host, port, reset_count=10) as proxy:
        uri = conn_str("127.0.0.1", proxy.port)
        handles: list[int] = []
        errors: list[str] = []
        lock = threading.Lock()

        def make_pool() -> None:
            try:
                handle = _db_configure(uri, 2, CONNECT_TIMEOUT_MS, 0)
            except Exception as exc:  # noqa: BLE001 — recorded, asserted below
                with lock:
                    errors.append(str(exc))
                return
            with lock:
                handles.append(handle)

        threads = [threading.Thread(target=make_pool) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60.0)
        check("no pool failed to come up", not errors, f"errors={errors}")
        check("all 4 pools created", len(handles) == 4, f"handles={handles}")
        for handle in handles:
            rows = _db_query(handle, "SELECT 2", [])
            check(f"pool {handle} serves queries", rows[0][0] == 2, f"rows={rows}")
            _db_close_pool(handle)
        stats = proxy.stats
        check("all 10 scripted resets consumed", stats.reset == 10, f"stats={stats}")

    # ── Test 3: reset before the startup packet is read ───────────────────
    print("\n=== Test 3: reset on the write side of the handshake ===")
    with ProxyProcess(host, port, reset_count=6, read_startup=False) as proxy:
        message = ""
        pool = -1
        try:
            pool = _db_configure(
                conn_str("127.0.0.1", proxy.port), 1, CONNECT_TIMEOUT_MS, 0
            )
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            message = str(exc)
        check("pool came up", pool >= 0, f"err={message}")
        if pool >= 0:
            rows = _db_query(pool, "SELECT 3", [])
            check("query works", rows[0][0] == 3, f"rows={rows}")
            _db_close_pool(pool)

    # ── Test 4: a rejected role fails fast ────────────────────────────────
    print("\n=== Test 4: rejected role is not retried ===")
    message = ""
    try:
        handle = _db_configure(
            conn_str(host, port, user=REJECTED_ROLE), 1, CONNECT_TIMEOUT_MS, 0
        )
        _db_close_pool(handle)
    except Exception as exc:  # noqa: BLE001 — the failure IS the assertion
        message = str(exc)
    check("bad role raised", bool(message), f"message={message!r}")
    accounting = driver_accounting(message)
    check(
        "bad role failed on its first attempt (the budget was not burned "
        "retrying a decision)",
        accounting is not None and accounting[0] == 1,
        f"accounting={accounting} message={message!r}",
    )
    check(
        "message names the server rejection",
        "the server refused it" in message
        and 'hyper_no_such_role_handshake_probe" does not exist' in message
        and "28000" in message,
        f"message={message!r}",
    )

    # ── Test 5: rejected role behind a resetting front-end ────────────────
    print("\n=== Test 5: rejection after transient resets still fails fast ===")
    with ProxyProcess(host, port, reset_count=3) as proxy:
        message = ""
        try:
            handle = _db_configure(
                conn_str("127.0.0.1", proxy.port, user=REJECTED_ROLE),
                1,
                CONNECT_TIMEOUT_MS,
                0,
            )
            _db_close_pool(handle)
        except Exception as exc:  # noqa: BLE001 — the failure IS the assertion
            message = str(exc)
        check("bad role behind proxy raised", bool(message), f"message={message!r}")
        stats = proxy.stats
        accounting = driver_accounting(message)
        check(
            "stopped as soon as the server answered: the resets, then one "
            "attempt that reached the server, and none after it",
            accounting is not None and accounting[0] == stats.reset + 1,
            f"accounting={accounting} stats={stats}",
        )
        check(
            "transient resets were ridden out first", stats.reset == 3, f"stats={stats}"
        )
        check(
            "exactly one handshake reached the server",
            stats.proxied == 1,
            f"stats={stats}",
        )

    # ── Test 6: retry is bounded, not infinite ────────────────────────────
    print("\n=== Test 6: an endlessly resetting server still errors out ===")
    with ProxyProcess(host, port, reset_count=1_000_000) as proxy:
        message = ""
        try:
            handle = _db_configure(conn_str("127.0.0.1", proxy.port), 1, 1500, 0)
            _db_close_pool(handle)
        except Exception as exc:  # noqa: BLE001 — the failure IS the assertion
            message = str(exc)
        check("endless reset eventually raised", bool(message), f"message={message!r}")
        accounting = driver_accounting(message)
        check(
            "the driver reported its own accounting",
            accounting is not None,
            f"message={message!r}",
        )
        if accounting is not None:
            attempts, elapsed_ms, budget_ms = accounting
            # Raising at all is "not endlessly"; WHY it stopped is the driver's
            # rule — its budget spent, its attempt ceiling reached, or no room
            # left for another attempt — read from its own report, never from
            # how long the call took.
            check(
                "gave up by its own rule: the budget spent, the attempts "
                "exhausted, or no room for another attempt",
                elapsed_ms >= budget_ms
                or attempts == CONNECT_MAX_ATTEMPTS
                or _no_room_for_another(attempts, elapsed_ms, budget_ms),
                f"driver elapsed={elapsed_ms}ms budget={budget_ms}ms "
                f"attempts={attempts}",
            )

    # ── Test 7: a retried attempt cannot restart the whole timeout ────────
    # Five resets spend 775ms of the budget in the backoff ladder
    # (25+50+100+200+400); the attempt after them reaches a server that goes
    # silent. That attempt gets only what is LEFT of the deadline, not another
    # full budget, so the caller is not made to wait for two timeouts stacked
    # end to end. The budget leaves the resets room to take their own time
    # (STALL_BUDGET_MS), and the bound separates one budget from two by half
    # the ladder whatever the budget is (STALL_BOUND_MS).
    print("\n=== Test 7: a stalled retry is bounded by the remaining budget ===")
    with ProxyProcess(host, port, reset_count=RESETS_BEFORE_STALL, stall=True) as proxy:
        t0 = time.perf_counter()
        message = ""
        try:
            handle = _db_configure(
                conn_str("127.0.0.1", proxy.port), 1, STALL_BUDGET_MS, 0
            )
            _db_close_pool(handle)
        except Exception as exc:  # noqa: BLE001 — the failure IS the assertion
            message = str(exc)
        elapsed = time.perf_counter() - t0
        check("silent server eventually raised", bool(message), f"message={message!r}")
        stats = proxy.stats
        # `accepted`, not `stalled`: the proxy's accept loop records a
        # connection the instant it takes it, whereas `stalled` is recorded by
        # the per-connection handler thread. The driver abandons the seventh
        # attempt the moment its budget runs out, and under load it can publish
        # that verdict before the proxy's handler thread has been scheduled at
        # all — a race in the PROXY's bookkeeping, not a fact about the driver.
        # One accepted connection past the resets is exactly the claim being
        # made: an attempt after them reached the server. Its stall is
        # structural (index > reset_count with stall set), not observed.
        check(
            "the silent server was actually reached",
            stats.reset == RESETS_BEFORE_STALL
            and stats.accepted >= RESETS_BEFORE_STALL + 1,
            f"stats={stats}",
        )
        accounting = driver_accounting(message)
        check(
            "the driver reported its own accounting",
            accounting is not None,
            f"message={message!r}",
        )
        if accounting is not None:
            attempts, elapsed_ms, budget_ms = accounting
            # With the clamp the driver ends at its deadline (~1x the budget);
            # the defect would be the ladder plus a fresh budget. STALL_BOUND_MS
            # (the budget plus half the ladder) sits between them.
            # timing-window: the clamp IS a deadline, and nothing but time
            # distinguishes it — the same attempts happen with or without it.
            # The number is the driver's own, measured inside its handshake
            # loop (not the scheduling around this call).
            check(
                "one budget, not two stacked end to end",
                budget_ms == STALL_BUDGET_MS and elapsed_ms < STALL_BOUND_MS,
                f"driver elapsed={elapsed_ms}ms budget={budget_ms}ms "
                f"attempts={attempts} (wall {elapsed:.2f}s)",
            )

    return finish()


if __name__ == "__main__":
    run_main(main)
