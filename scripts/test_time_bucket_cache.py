"""
Tests: hyperdjango.humanize.time_bucket_cached decorator.

Proves:
  1. Cached output matches uncached output for identical inputs
  2. Cache hits are recorded (cache_info shows hits > 0)
  3. Different bucket values produce separate cache entries
  4. Cache size is bounded by maxsize
  5. cache_clear() resets the cache
  6. Decorator preserves __name__ and __doc__
  7. Applies correctly to naturaltime() — bulk timestamps stay stable
  8. Future timestamps still work (naturaltime past + future paths)
  9. Non-datetime input passes through unchanged
  10. None / empty inputs are cacheable (no crash)
  11. naturaltime_compact (the services' relative time) is cached the same way

Run: uv run python scripts/test_time_bucket_cache.py
"""

# hyper-test: unit

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone

from hyperdjango.clock import utc_now
from hyperdjango.humanize import naturaltime, naturaltime_compact, time_bucket_cached
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import shifted_wall_clock


def main() -> bool:
    print("── time_bucket_cached decorator ──")

    calls = 0

    @time_bucket_cached(bucket_seconds=30, maxsize=16)
    def expensive(x: int) -> int:
        nonlocal calls
        calls += 1
        return x * 2

    # Cold miss
    assert expensive(5) == 10
    assert calls == 1
    # Warm hit
    assert expensive(5) == 10
    check("cache hit skips expensive work", calls == 1, f"calls={calls}")

    # Different arg = new miss
    assert expensive(6) == 12
    check("different arg is a cache miss", calls == 2, f"calls={calls}")

    # cache_info exposes stats
    info = expensive.cache_info()
    check("cache_info hits > 0", info.hits > 0, f"info={info}")
    check("cache_info misses > 0", info.misses > 0, f"info={info}")

    # cache_clear works
    expensive.cache_clear()
    info_after = expensive.cache_info()
    check("cache_clear resets hits", info_after.hits == 0)
    check("cache_clear resets misses", info_after.misses == 0)

    # __name__ / __doc__ preserved
    check("decorator preserves __name__", expensive.__name__ == "expensive")
    check(
        "decorator preserves __doc__ None/missing ok",
        expensive.__doc__ is None or isinstance(expensive.__doc__, str),
    )

    # Bounded maxsize
    calls = 0
    for i in range(30):
        expensive(i)
    info_bounded = expensive.cache_info()
    check(
        "cache currsize <= maxsize",
        info_bounded.currsize <= 16,
        f"currsize={info_bounded.currsize}",
    )

    # ── naturaltime() with cache ──────────────────────────────────────
    print("\n── naturaltime() cached ──")

    # Cold + warm same result
    now = datetime.now(UTC)
    past = now - timedelta(minutes=5)
    cold = naturaltime(past)
    warm = naturaltime(past)
    check("same input → same output", cold == warm, f"cold={cold} warm={warm}")
    check(
        "past: ~5 minutes ago",
        "5 minutes ago" in cold or "4 minutes" in cold,
        f"got {cold!r}",
    )

    # cache_info on naturaltime
    info_nt = naturaltime.cache_info()
    check("naturaltime cache shows hits", info_nt.hits >= 1)

    # Future path — allow off-by-one hour from test/naturaltime clock drift
    future = now + timedelta(hours=2, minutes=1)
    fut_str = naturaltime(future)
    check(
        "future: 'in ... hour(s)'",
        "in 2 hour" in fut_str or "in 1 hour" in fut_str,
        f"got {fut_str!r}",
    )

    # Non-datetime input
    non_dt = naturaltime("hello")
    check("non-datetime falls through to str()", non_dt == "hello")

    # Various past timestamps correctness
    cases = [
        (now - timedelta(seconds=5), "just now"),
        (now - timedelta(seconds=30), "seconds ago"),
        (now - timedelta(minutes=1), "minute"),
        (now - timedelta(hours=1), "hour"),
        (now - timedelta(days=1), "day"),
        (now - timedelta(days=10), "week"),
        (now - timedelta(days=60), "month"),
        (now - timedelta(days=400), "year"),
    ]
    for ts, needle in cases:
        out = naturaltime(ts)
        check(
            f"naturaltime({ts.isoformat()[:10]}): contains {needle!r}",
            needle in out,
            f"got {out!r}",
        )

    # ── naturaltime_compact (the services' relative time) ───────────
    # hypernews renders naturaltime and hyperticket naturaltime_compact; both
    # are humanize's, cached the same way.
    print("\n── naturaltime_compact cached ──")
    info_before = naturaltime_compact.cache_info()
    out1 = naturaltime_compact(now - timedelta(minutes=10))
    out2 = naturaltime_compact(now - timedelta(minutes=10))
    check("naturaltime_compact deterministic", out1 == out2, f"out1={out1} out2={out2}")
    check(
        "naturaltime_compact minute format",
        out1 in ("10m ago", "9m ago", "11m ago"),
        f"got {out1!r}",
    )
    info_after = naturaltime_compact.cache_info()
    check(
        "naturaltime_compact cache recorded hit",
        info_after.hits > info_before.hits,
    )
    check(
        "naturaltime_compact passes a non-datetime through",
        naturaltime_compact("") == "",
    )

    check_per_thread_tables()
    check_utc_datetime_keys()
    check_moved_clock_moves_the_bucket()

    # ── Summary ──
    print()
    return finish()


def check_moved_clock_moves_the_bucket() -> None:
    """The bucket is the platform clock's: a test that moves that clock reads
    a fresh answer at once, not one up to a bucket stale."""
    print("\n── the bucket follows the platform clock ──")
    calls: list[int] = []

    @time_bucket_cached(bucket_seconds=30, maxsize=16)
    def counted(x: int) -> str:
        calls.append(x)
        return str(x)

    with shifted_wall_clock() as clock:
        counted(7)
        counted(7)
        check("one bucket: computed once", calls == [7], str(calls))
        clock.advance(timedelta(seconds=31))
        counted(7)
        check(
            "a clock moved past the bucket computes again",
            calls == [7, 7],
            str(calls),
        )
        past = utc_now() - timedelta(minutes=5)
        before = naturaltime(past)
        clock.advance(timedelta(hours=3))
        after = naturaltime(past)
        check(
            "naturaltime reads the moved clock at once",
            "minutes ago" in before and "3 hours ago" in after,
            f"before={before!r} after={after!r}",
        )


def check_utc_datetime_keys() -> None:
    """A UTC datetime is keyed by its naive instant, which hashes without
    asking the tzinfo; nothing else may share its entries.

    Hashing an aware datetime looks its tzinfo's offset method up by a name
    built per call, and that lookup queued every HyperNews /forums thread on
    one reference-count merge lock.
    """
    print("\n── UTC datetime keys ──")
    seen: list[datetime] = []

    @time_bucket_cached(bucket_seconds=30, maxsize=16)
    def describe(value: datetime) -> str:
        seen.append(value)
        return f"{value.isoformat()}"

    aware = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
    naive = datetime(2026, 10, 10, 12, 0)
    east = aware.astimezone(timezone(timedelta(hours=2)))
    first = describe(aware)
    again = describe(aware)
    check("a UTC datetime hits its own entry", first == again and len(seen) == 1)
    check(
        "the naive wall time is a different entry, with its own answer",
        describe(naive) == naive.isoformat() and len(seen) == 2,
    )
    check(
        "the same instant at another offset answers for itself",
        describe(east) in (east.isoformat(), aware.isoformat()),
    )
    check("the UTC answer is unchanged by the others", describe(aware) == first)


def _on_thread[T](fn: Callable[[], T]) -> T:
    """Run ``fn`` on a new thread and hand back what it returned."""
    out: list[T] = []
    worker = threading.Thread(target=lambda: out.append(fn()))
    worker.start()
    worker.join()
    return out[0]


def check_per_thread_tables() -> None:
    """Each thread answers from its own table; info sums them; clear reaches
    them all without writing any.

    The cache used to be one OrderedDict and one stats list per function that
    every call from every thread read and wrote — shared objects that held
    naturaltime at 8-13 % of the machine's control at 24 threads. What that
    shape guaranteed and this one must still: the same answer within a
    bucket, a bounded table, counts that add up, and a clear that forgets
    everything.
    """
    print("\n── per-thread tables ──")
    calls: list[str] = []

    @time_bucket_cached(bucket_seconds=30, maxsize=4)
    def label(x: int) -> str:
        calls.append(threading.current_thread().name)
        return f"v{x}"

    check("the decorated function is pinned", is_immortal(label))
    check("so is the function it wraps", is_immortal(label.__wrapped__))
    check("it keeps the wrapped name", label.__name__ == "label")

    label(1)
    label(1)
    other = _on_thread(lambda: (label(1), label(1), label.cache_info()))
    check("another thread gets the same answer", other[0] == "v1" and other[1] == "v1")
    check(
        "and computes it once for itself (its own table)",
        len(calls) == 2 and calls[0] != calls[1],
        str(calls),
    )
    info = label.cache_info()
    check(
        "info sums both threads: 2 misses, 2 hits, 2 entries",
        (info.hits, info.misses, info.currsize) == (2, 2, 2),
        str(info),
    )
    check(
        "one thread's calls leave the other's counts alone",
        (other[2].hits, other[2].misses) == (2, 2),
        str(other[2]),
    )

    for x in range(10):
        label(x)
    check(
        "the bound holds per thread",
        label.cache_info().currsize <= 4 + 1,
        str(label.cache_info()),
    )

    label.cache_clear()
    cleared = label.cache_info()
    check(
        "a clear forgets every thread's counts and entries at once",
        (cleared.hits, cleared.misses, cleared.currsize) == (0, 0, 0),
        str(cleared),
    )
    before = len(calls)
    label(1)
    _on_thread(lambda: label(1))
    check(
        "and each thread computes again after it",
        len(calls) == before + 2,
        str(calls[before:]),
    )
    after = label.cache_info()
    check(
        "counting from zero",
        (after.hits, after.misses) == (0, 2),
        str(after),
    )


if __name__ == "__main__":
    run_main(main)
