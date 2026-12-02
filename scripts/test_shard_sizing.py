"""
Tests for the shard-count auto-tune (`conf.resolve_shard_count`).

Per-key striped maps (the rate-limit backend, which the WebSocket message
limiter and Room limits run on)
size their shard array from THREAD_POOL_SIZE instead of a hardcoded 16. The
multiplier comes from a measured sweep, not a guess — see the table in
`conf.py` and `scripts/bench_shared_cache.py --filter InMemoryRateLimitBackend`.

These tests pin the properties the rest of the platform relies on:

  * power of two, so `hash(key) & mask` is a valid substitute for `% n`
  * scales with THREAD_POOL_SIZE, clamped at both ends
  * never sliced so thin that a bounded map's per-shard budget thrashes
  * an explicit SHARD_COUNT setting wins over the auto-tune

# hyper-test: unit
"""

from unittest.mock import patch

from hyperdjango.conf import (
    DEFAULTS,
    MAX_SHARD_COUNT,
    MIN_ENTRIES_PER_SHARD,
    MIN_SHARD_COUNT,
    resolve_shard_count,
)
from hyperdjango.ratelimit import InMemoryRateLimitBackend


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def test_result_is_always_power_of_two() -> None:
    """`_shard_for` uses `& mask`, which is only equivalent to `% n` for
    powers of two. A non-power-of-two would silently strand shards."""
    for threads in (1, 2, 3, 7, 8, 24, 25, 63, 128):
        with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": threads, "SHARD_COUNT": 0}):
            n = resolve_shard_count()
            assert _is_power_of_two(n), f"threads={threads} -> {n} not a power of 2"
    print("  PASS: shard count is always a power of two")


def test_scales_with_thread_pool_size() -> None:
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 8, "SHARD_COUNT": 0}):
        small = resolve_shard_count()
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 64, "SHARD_COUNT": 0}):
        large = resolve_shard_count()
    assert large > small, f"{large} !> {small} — not tracking THREAD_POOL_SIZE"
    print(f"  PASS: scales with THREAD_POOL_SIZE (8t={small}, 64t={large})")


def test_default_thread_pool_lands_on_measured_optimum() -> None:
    """At the default 24 threads the sweep peaked at 512 shards.

    This pins the shipped default to the measurement rather than letting a
    refactor of the multiplier silently move it.
    """
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 24, "SHARD_COUNT": 0}):
        assert resolve_shard_count() == 512
    print("  PASS: 24 threads -> 512 shards (measured optimum)")


def test_clamped_at_both_ends() -> None:
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 1, "SHARD_COUNT": 0}):
        assert resolve_shard_count() >= MIN_SHARD_COUNT
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 4096, "SHARD_COUNT": 0}):
        assert resolve_shard_count() <= MAX_SHARD_COUNT
    print(f"  PASS: clamped to [{MIN_SHARD_COUNT}, {MAX_SHARD_COUNT}]")


def test_small_entry_budget_reduces_shards() -> None:
    """A bounded map splits its cap across shards.

    With a 256-entry budget and 512 shards each shard could hold zero, so
    every insert would evict — an LRU that never retains anything. The
    resolver must trade shards away to keep the per-shard slice usable.
    """
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 24, "SHARD_COUNT": 0}):
        unbounded = resolve_shard_count()
        bounded = resolve_shard_count(max_entries=256)
    assert bounded < unbounded, f"{bounded} not reduced from {unbounded}"
    assert bounded >= MIN_SHARD_COUNT
    assert 256 // bounded >= MIN_ENTRIES_PER_SHARD or bounded == MIN_SHARD_COUNT
    print(f"  PASS: 256-entry budget reduced {unbounded} -> {bounded} shards")


def test_large_entry_budget_does_not_reduce() -> None:
    """The shipped RATELIMIT_MAX_BUCKETS default must not trigger a reduction."""
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 24, "SHARD_COUNT": 0}):
        assert resolve_shard_count(max_entries=100_000) == resolve_shard_count()
    print("  PASS: 100k-entry budget leaves the auto-tune intact")


def test_explicit_setting_overrides_autotune() -> None:
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 24, "SHARD_COUNT": 32}):
        assert resolve_shard_count() == 32
    # Non-power-of-two input is rounded up rather than rejected.
    with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": 24, "SHARD_COUNT": 33}):
        assert resolve_shard_count() == 64
    print("  PASS: explicit SHARD_COUNT overrides the auto-tune")


def test_backends_use_the_policy() -> None:
    """The striped limiter must actually be wired to it, with a mask that
    matches its shard array — an off-by-one here would index out of range
    or strand half the shards. (The WebSocket and Room limits are keys on
    this same backend, so there is no second striped limiter to check.)"""
    limiter = InMemoryRateLimitBackend()
    name = type(limiter).__name__
    assert len(limiter._shards) == limiter._NUM_SHARDS, name
    assert len(limiter._locks) == limiter._NUM_SHARDS, name
    assert limiter._shard_mask == limiter._NUM_SHARDS - 1, name
    assert _is_power_of_two(limiter._NUM_SHARDS), name
    assert limiter._NUM_SHARDS > 16, f"{name} still on the old constant"
    print("  PASS: the limiter is wired to the shard policy")


def test_shard_index_in_range_for_hostile_keys() -> None:
    """`&` on a NEGATIVE hash must still land in [0, mask].

    Python's hash() returns negative values routinely, and `%` handled that
    for free. The mask does too, but only because Python's `&` is defined on
    the infinite two's-complement representation — worth pinning explicitly.
    """
    backend = InMemoryRateLimitBackend()
    for key in ("", "-1", "user:1", "\x00", "ünïcödé", "x" * 4096, "🔥"):
        idx = hash(key) & backend._shard_mask
        assert 0 <= idx < backend._NUM_SHARDS, f"{key!r} -> {idx}"
    print("  PASS: shard index in range for negative and hostile hashes")


def run_tests() -> None:
    tests = [
        ("power of two", test_result_is_always_power_of_two),
        ("scales with threads", test_scales_with_thread_pool_size),
        (
            "default hits measured optimum",
            test_default_thread_pool_lands_on_measured_optimum,
        ),
        ("clamped", test_clamped_at_both_ends),
        ("small budget reduces", test_small_entry_budget_reduces_shards),
        ("large budget intact", test_large_entry_budget_does_not_reduce),
        ("explicit override", test_explicit_setting_overrides_autotune),
        ("backends wired", test_backends_use_the_policy),
        ("hostile key index", test_shard_index_in_range_for_hostile_keys),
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
    print(f"Shard sizing: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
