"""
Correctness gate for the shared in-process cache candidates.

A faster cache that loses updates or serves torn values is worthless, so every
candidate benchmarked by `bench_shared_cache.py` must first clear this gate:
24 threads, real parallelism (3.14t, GIL off), checking the invariants that
free-threading actually threatens.

What each test is actually looking for:

  * lost updates — a read-modify-write that interleaves and drops an
    increment. Caught by asserting an EXACT expected total, never a range.
  * torn reads — a reader observing a value paired with another entry's TTL.
    Caught by storing values that carry their own key and re-checking on read.
  * unbounded growth — an eviction path that silently stops working under
    concurrency, which is how a "cache" turns into a memory leak.
  * crashes — the failure mode that motivated the incumbent's global lock
    (pure-Python SortedList mutation under 24 threads).

# hyper-test: unit
"""

import threading
from concurrent.futures import ThreadPoolExecutor

from _shared_cache_candidates import (
    LockedCounterTable,
    LockFreeTTLCache,
    ShardedCounterTable,
    ShardedLRUCache,
    ThreadStripedCounterTable,
)

THREADS = 24
OPS = 1_000


def _run(fn) -> list[object]:
    """Run `fn(thread_id)` on THREADS threads and re-raise the first failure."""
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        return [f.result() for f in [pool.submit(fn, t) for t in range(THREADS)]]


# ── KV candidates ────────────────────────────────────────────────────────────


def _kv_torn_read_check(cache, label: str) -> None:
    """Every value carries its own key, so a torn read is detectable.

    A reader that gets a value belonging to a DIFFERENT key has observed a
    structure mid-update. Under a correct implementation this is impossible
    no matter how the threads interleave.
    """
    errors: list[str] = []

    def worker(tid: int) -> None:
        for i in range(OPS):
            key = f"k{(i * 31 + tid) % 200}"
            cache.set(key, {"key": key, "tid": tid}, 60)
            got = cache.get(key)
            # A miss is legal (another thread may have evicted it); a HIT
            # carrying someone else's key is not.
            if got is not None and got["key"] != key:
                errors.append(f"{label}: key {key} returned {got['key']}")

    _run(worker)
    assert not errors, errors[:3]


def test_sharded_lru_no_torn_reads() -> None:
    _kv_torn_read_check(ShardedLRUCache(max_size=1_000), "ShardedLRUCache")
    print(f"  PASS: ShardedLRUCache no torn reads ({THREADS}t x {OPS})")


def test_lockfree_no_torn_reads() -> None:
    _kv_torn_read_check(LockFreeTTLCache(max_size=1_000), "LockFreeTTLCache")
    print(f"  PASS: LockFreeTTLCache no torn reads ({THREADS}t x {OPS})")


def test_sharded_lru_respects_capacity() -> None:
    """Eviction must keep working under concurrency, or this is a memory leak.

    The bound is per-shard, so the global ceiling is max_size (each of the 16
    shards independently caps at max_size/16) plus nothing — an implementation
    whose eviction loop raced would blow straight past it.
    """
    cache = ShardedLRUCache(max_size=512, shard_count=16)

    def worker(tid: int) -> None:
        for i in range(OPS):
            cache.set(f"k{tid}:{i}", i, 60)

    _run(worker)
    assert cache.count() <= 512, f"capacity exceeded: {cache.count()}"
    print(f"  PASS: ShardedLRUCache capacity bound held (n={cache.count()} <= 512)")


def test_lockfree_respects_capacity() -> None:
    """The single-flight trim must not let the map run away.

    Trimming is best-effort by design (a thread that finds the trim lock taken
    keeps inserting), so the map can overshoot `max_size` transiently. What it
    must NOT do is grow without bound, so the assertion allows headroom for
    in-flight inserts but would still fail on a trim that never fired.
    """
    cache = LockFreeTTLCache(max_size=512)

    def worker(tid: int) -> None:
        for i in range(OPS):
            cache.set(f"k{tid}:{i}", i, 60)

    _run(worker)
    ceiling = 512 * 4
    assert cache.count() <= ceiling, f"unbounded growth: {cache.count()}"
    print(f"  PASS: LockFreeTTLCache stayed bounded (n={cache.count()} <= {ceiling})")


def test_lockfree_ttl_expiry() -> None:
    """An already-expired entry must read as a miss, not as a stale hit."""
    cache = LockFreeTTLCache(max_size=64)
    cache.set("fresh", "yes", 300)
    cache.set("stale", "no", -1)  # already expired on arrival
    assert cache.get("fresh") == "yes"
    assert cache.get("stale") is None
    assert cache.get("never-set") is None
    print("  PASS: LockFreeTTLCache TTL expiry")


def test_sharded_lru_ttl_expiry() -> None:
    cache = ShardedLRUCache(max_size=64)
    cache.set("fresh", "yes", 300)
    cache.set("stale", "no", -1)
    assert cache.get("fresh") == "yes"
    assert cache.get("stale") is None
    print("  PASS: ShardedLRUCache TTL expiry")


def test_sharded_lru_delete() -> None:
    cache = ShardedLRUCache(max_size=64)
    cache.set("a", 1, 60)
    assert cache.delete("a") is True
    assert cache.delete("a") is False
    assert cache.get("a") is None
    print("  PASS: ShardedLRUCache delete semantics")


# ── Counter candidates ───────────────────────────────────────────────────────
#
# EXACT totals only. A range assertion would pass on a table that drops
# updates, which is precisely the bug these structures exist to prevent.


def _counter_exactness(table, label: str, *, reads_total: bool) -> None:
    def worker(tid: int) -> None:
        for _ in range(OPS):
            table.incr("hits", 1)
            table.incr(f"per_thread:{tid % 8}", 1)

    _run(worker)
    expected = THREADS * OPS
    total = table.read("hits")
    assert total == expected, f"{label}: lost updates — {total} != {expected}"

    snapshot = table.snapshot()
    assert snapshot["hits"] == expected, f"{label}: snapshot disagrees with read"
    per_thread = sum(v for k, v in snapshot.items() if k.startswith("per_thread:"))
    assert per_thread == expected, f"{label}: per-key total {per_thread} != {expected}"
    if reads_total:
        print(f"  PASS: {label} exact under {THREADS}t x {OPS} ({total} increments)")
    else:
        print(f"  PASS: {label} exact via summed slots ({total} increments)")


def test_locked_counter_exact() -> None:
    _counter_exactness(LockedCounterTable(), "LockedCounterTable", reads_total=True)


def test_sharded_counter_exact() -> None:
    _counter_exactness(
        ShardedCounterTable(shard_count=16), "ShardedCounterTable", reads_total=True
    )


def test_thread_striped_counter_exact() -> None:
    _counter_exactness(
        ThreadStripedCounterTable(),
        "ThreadStripedCounterTable",
        reads_total=False,
    )


def test_sharded_counter_returns_running_total() -> None:
    """The property that disqualifies the thread-striped table for rate limits.

    A rate limiter must learn "you are now at N" from the increment itself.
    ShardedCounterTable can answer that; ThreadStripedCounterTable structurally
    cannot, because a thread's slot knows only its own share.
    """
    table = ShardedCounterTable(shard_count=4)
    seen: list[int] = []
    lock = threading.Lock()

    def worker(_tid: int) -> None:
        local = [table.incr("quota", 1) for _ in range(100)]
        with lock:
            seen.extend(local)

    _run(worker)
    # Every increment returned a distinct running total: no two callers were
    # handed the same "you are at N", which is what makes a limit enforceable.
    assert len(set(seen)) == len(seen) == THREADS * 100, "duplicate running totals"
    assert max(seen) == THREADS * 100
    print(f"  PASS: ShardedCounterTable running totals unique (max={max(seen)})")


def run_tests() -> None:
    tests = [
        ("ShardedLRUCache torn reads", test_sharded_lru_no_torn_reads),
        ("LockFreeTTLCache torn reads", test_lockfree_no_torn_reads),
        ("ShardedLRUCache capacity", test_sharded_lru_respects_capacity),
        ("LockFreeTTLCache bounded", test_lockfree_respects_capacity),
        ("LockFreeTTLCache TTL", test_lockfree_ttl_expiry),
        ("ShardedLRUCache TTL", test_sharded_lru_ttl_expiry),
        ("ShardedLRUCache delete", test_sharded_lru_delete),
        ("LockedCounterTable exact", test_locked_counter_exact),
        ("ShardedCounterTable exact", test_sharded_counter_exact),
        ("ThreadStripedCounterTable exact", test_thread_striped_counter_exact),
        (
            "ShardedCounterTable running total",
            test_sharded_counter_returns_running_total,
        ),
    ]

    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {exc}")
            failed += 1

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"Shared cache candidates: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
