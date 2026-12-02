"""
Why the striped rate-limit shards carry a lock, when Python dicts are already
thread-safe.

The objection is correct on its own terms: under free-threaded 3.14t a builtin
dict has per-object locking, so `d[k] = v`, `d.get(k)`, `d.pop(k)` are each
atomic. Guarding a single dict operation with a `threading.Lock` is pure
overhead, and the cache candidates in `_shared_cache_candidates.py`
deliberately do NOT do it — `LockFreeTTLCache` runs its whole get/set path
unlocked and benchmarks ~5.8x faster than the locked incumbent as a result.

The rate limiter is a different shape. `check_and_increment` is a COMPOUND
read-modify-write: read the bucket, refill tokens by elapsed time, roll the
fixed window, compare the request against the remaining allowance, write the
bucket back, and return the admit decision. Dict atomicity makes each of those
steps individually safe and says nothing about the sequence. Two threads can
both read "one token left", both conclude "admitted", and both write back — the
dict is never corrupted, and the limiter has just admitted twice its budget.

That is a lost update, and for a rate limiter the lost update IS the bug: the
whole contract is that the check and the decrement happen together.

These tests demonstrate it directly, on the real shipped backend and on a
lock-free replica of the same transaction.

# hyper-test: unit
"""

from concurrent.futures import ThreadPoolExecutor

from hyperdjango.ratelimit import InMemoryRateLimitBackend

THREADS = 24
BUDGET = 50


def _hammer(fn, calls: int) -> int:
    """Run `fn()` concurrently and count how many returned True."""
    per_thread = max(1, calls // THREADS)

    def worker(_tid: int) -> int:
        return sum(1 for _ in range(per_thread) if fn())

    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        return sum(f.result() for f in [pool.submit(worker, t) for t in range(THREADS)])


def test_locked_backend_never_over_admits() -> None:
    """The invariant that matters: the shipped limiter admits EXACTLY its budget.

    One key, so every one of the 24 threads contends on the same shard — the
    worst case for the lock and the only case where correctness is at risk.
    """
    for trial in range(10):
        backend = InMemoryRateLimitBackend()
        admitted = _hammer(
            lambda: backend.check_and_increment("hot", BUDGET, 3600)[0],
            calls=THREADS * 20,
        )
        assert admitted == BUDGET, (
            f"trial {trial}: admitted {admitted} on a budget of {BUDGET} "
            "— the transaction is not atomic"
        )
    print(f"  PASS: locked backend admitted exactly {BUDGET} in 10/10 trials")


class _UnlockedBucket:
    """The same transaction with the lock removed.

    The dict is still fully thread-safe; only the compound sequence is
    unguarded. If dict atomicity were sufficient, this would also admit
    exactly BUDGET.
    """

    def __init__(self) -> None:
        self._buckets: dict[str, int] = {}

    def check_and_increment(self, key: str, max_requests: int) -> bool:
        used = self._buckets.get(key, 0)  # atomic read
        if used >= max_requests:  # ...decision made on a value
            return False  # ...that another thread may
        self._buckets[key] = used + 1  # ...already have superseded
        return True


def test_unlocked_transaction_loses_updates() -> None:
    """Proof that dict thread-safety does not make the sequence atomic.

    Detecting this needs care. Racing against a SMALL budget is a weak probe:
    a budget of 50 means only ~50 executions ever reach the admit path, so
    there are only ~50 nanosecond-wide windows to interleave, and 20 trials of
    that found nothing. The bug is real but rare per-opportunity, so the probe
    has to maximise opportunities rather than trials.

    So: set the budget effectively infinite, take the admit path on EVERY call,
    and compare two numbers that must agree if the transaction is atomic —
    the number of admits handed out, and the counter those admits incremented.
    Every divergence is one lost update: two threads read the same value, both
    wrote back value+1, and one increment vanished.

    In a real limiter a vanished increment is an over-admission: the counter
    under-reports consumption, so the budget outlives the requests that spent
    it.
    """
    unlimited = 1 << 40
    for trial in range(10):
        bucket = _UnlockedBucket()
        admits = _hammer(
            lambda: bucket.check_and_increment("hot", unlimited),
            calls=THREADS * 5_000,
        )
        counted = bucket._buckets["hot"]
        if counted < admits:
            print(
                f"  PASS: unlocked transaction handed out {admits} admits but "
                f"counted only {counted} — {admits - counted} lost updates "
                "(the dict never corrupted; the sequence did)"
            )
            return
    raise AssertionError(
        f"no lost update in 10 trials of {THREADS * 5_000} ops; the "
        "interleaving window may have closed — re-check before trusting this"
    )


def test_single_dict_op_needs_no_lock() -> None:
    """The other half: a SINGLE dict op really is safe unguarded.

    24 threads writing and reading one shared dict with no lock at all. No
    corruption, no lost keys, no exceptions — which is exactly why the cache
    candidates skip the lock and only the compound-transaction paths keep it.
    """
    shared: dict[str, int] = {}
    errors: list[str] = []

    def worker(tid: int) -> None:
        for i in range(2_000):
            key = f"k{tid}:{i}"
            shared[key] = i
            if shared.get(key) != i:
                errors.append(key)

    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        for f in [pool.submit(worker, t) for t in range(THREADS)]:
            f.result()

    assert not errors, errors[:3]
    assert len(shared) == THREADS * 2_000, f"lost keys: {len(shared)}"
    print(f"  PASS: unguarded dict held {len(shared)} keys across {THREADS} threads")


def test_lock_is_per_shard_not_global() -> None:
    """The lock exists, but it is not a bottleneck by construction.

    Distinct keys land on distinct shards, so the only contention is between
    concurrent requests for the SAME key — the set that must serialize anyway
    for the answer to be correct.
    """
    backend = InMemoryRateLimitBackend()
    shards_hit = {id(backend._shard_for(f"user:{i}")[1]) for i in range(1_000)}
    assert len(shards_hit) > 1, "all keys collided onto one shard"
    print(
        f"  PASS: 1000 keys spread over {len(shards_hit)} of "
        f"{backend._NUM_SHARDS} shard locks"
    )


def run_tests() -> None:
    tests = [
        ("locked backend exact", test_locked_backend_never_over_admits),
        ("unlocked transaction loses updates", test_unlocked_transaction_loses_updates),
        ("single dict op needs no lock", test_single_dict_op_needs_no_lock),
        ("lock is per-shard", test_lock_is_per_shard_not_global),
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
    print(f"Shard lock necessity: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
