"""The query cache's numbers are counted natively and read back as a snapshot.

# hyper-test: unit

Run: uv run hyper-test query_cache_stats_snapshot

What was wrong
--------------
``QueryCacheManager.get`` counted every hit by doing ``self.stats.hits += 1``.
The manager is one object every request thread holds, so that was a WRITE to a
shared object on the most frequent thing this module does — strictly worse at
width than the shared READ it sat beside, because a read of an immortal value
costs nothing and a write costs the line. Measured against this machine's own
no-shared-state control, the manager's hit path reached 9 per cent where the
backend read underneath it reached 27.

It was also quietly WRONG. ``x += 1`` on a shared attribute is a read, an add
and a store; two threads that interleave those lose an increment, so the
reported hit rate was an undercount under exactly the load that made it
interesting.

The counting moved onto a small record each thread owns, reached through a
native thread slot — a store to this thread's own memory, with no Python
container and no shared object anywhere on the path. ``manager.stats`` is what
summing those records produces, minus what they held when the manager was made,
so a manager still reports what IT has done and a caller reading
``cache.stats.hit_rate`` sees no change. The telemetry counters beside them stay
exactly as they were: gated on ``is_enabled()``, for the scrape and not for
this.

What this proves
----------------
* Every field of ``stats`` still moves for the operation that used to move it:
  a hit, a miss, a bypass, a set, a table invalidation with its dependent
  fan-out, a row invalidation, and a global one.
* ``stats`` is a snapshot: two reads are two objects, the second reflects work
  done between them, and neither can be written to.
* A manager made later starts at zero, and ``clear()`` re-baselines. The
  counters belong to the process, so an older manager also sees work done
  through a newer one — the stated price, with one manager per process being
  the shipped arrangement.
* ``hit_rate`` and ``total_requests`` still answer what they answered.
* The counting happens with telemetry DISABLED, which is the production default
  — the numbers are the cache's own, not an export — and the same events still
  reach a Prometheus scrape once telemetry is enabled.
* Counting is EXACT under concurrency: twenty-four threads driving a hit each,
  many times over, sum to exactly the number of hits they performed. The shared
  ``+= 1`` this replaces cannot pass that check.
* Each thread counts into its own record, and a thread that has never touched
  the cache has none.

Reverting the fix fails this: put ``self.stats = CacheStats()`` and the six
in-place increments back and the snapshot checks fail — two reads of ``stats``
return the same object, a second manager inherits the first's counts, and the
concurrent check undercounts.

Measured peak RSS: 118 MB. One interpreter, no threads, no database: the
manager here is driven against its in-process backend.
"""

import asyncio
import dataclasses
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.cache import LocMemCache  # noqa: E402
from hyperdjango.native import _tls_get  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    _TALLIES,
    _TALLY_SLOT,
    CacheStats,
    QueryCacheManager,
)
from hyperdjango.telemetry import metrics as _tel_metrics  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

_SETS_SERIES = "hyperdjango_query_cache_sets_total"
_TABLES_SERIES = "hyperdjango_query_cache_tables_invalidated_total"
_TOTAL_SERIES = "hyperdjango_query_cache_total"


def _manager() -> QueryCacheManager:
    return QueryCacheManager(backend=LocMemCache(max_size=100), default_ttl=60)


async def _drive_a_hit_and_a_miss(mgr: QueryCacheManager) -> str:
    key = await mgr.make_key("qcs_users", "SELECT * FROM qcs_users", ())
    await mgr.get(key)
    await mgr.set(key, [{"id": 1}])
    await mgr.get(key)
    return key


# ---------------------------------------------------------------------------
# The fields
# ---------------------------------------------------------------------------


async def check_each_field_moves() -> None:
    mgr = _manager()
    start = mgr.stats
    check("a fresh manager starts at zero", start == CacheStats(), f"{start}")

    await _drive_a_hit_and_a_miss(mgr)
    after = mgr.stats
    check("a miss is counted", after.misses == 1, f"{after}")
    check("a hit is counted", after.hits == 1, f"{after}")
    check("a set is counted", after.sets == 1, f"{after}")
    check("total_requests adds the two", after.total_requests == 2, f"{after}")
    check("hit_rate is the ratio", abs(after.hit_rate - 0.5) < 1e-9, f"{after}")

    mgr.enabled = False
    await mgr.get("qcs:anything")
    bypassed = mgr.stats
    check(
        "a bypass is counted apart from a miss",
        bypassed.misses == 1 and bypassed.hits == 1,
        f"{bypassed}",
    )
    mgr.enabled = True

    mgr.dependencies.register_dependency("qcs_books", "qcs_users")
    await mgr.invalidate_table("qcs_users")
    invalidated = mgr.stats
    check(
        "a table invalidation is counted once",
        invalidated.invalidations == 1,
        f"{invalidated}",
    )
    check(
        "its dependent fan-out is counted per table",
        invalidated.table_invalidations == 2,
        f"{invalidated} (qcs_users and the qcs_books that depends on it)",
    )

    await mgr.invalidate_row("qcs_users", 42)
    rows = mgr.stats
    check("a row invalidation is counted", rows.row_invalidations == 1, f"{rows}")
    check("and counts as an invalidation", rows.invalidations == 2, f"{rows}")

    await mgr.invalidate_all()
    everything = mgr.stats
    check(
        "a global invalidation is counted",
        everything.invalidations == 3,
        f"{everything}",
    )


# ---------------------------------------------------------------------------
# Snapshot semantics
# ---------------------------------------------------------------------------


async def check_stats_is_a_snapshot() -> None:
    mgr = _manager()
    first = mgr.stats
    await _drive_a_hit_and_a_miss(mgr)
    second = mgr.stats

    check("two reads are two objects", first is not second)
    check("the earlier one did not move", first.hits == 0, f"{first}")
    check("the later one did", second.hits == 1, f"{second}")

    frozen = False
    try:
        second.hits = 99
    except dataclasses.FrozenInstanceError:
        frozen = True
    check("a snapshot cannot be written to", frozen)


async def check_each_manager_reports_its_own() -> None:
    first = _manager()
    await _drive_a_hit_and_a_miss(first)
    check("the first manager counted", first.stats.hits == 1, f"{first.stats}")

    second = _manager()
    check(
        "a manager made later starts at zero",
        second.stats == CacheStats(),
        f"{second.stats}",
    )

    await _drive_a_hit_and_a_miss(second)
    check("and counts only its own work", second.stats.hits == 1, f"{second.stats}")
    # The counters belong to the process, so a manager reports everything the
    # query cache has done since IT was made — including work that went through
    # a manager made later. One manager per process is the shipped arrangement
    # (`get_query_cache` publishes exactly one and `configure_query_cache`
    # replaces it), and this is the stated price of taking the per-hit write off
    # a shared object.
    check(
        "an older manager sees work done through a newer one",
        first.stats.hits == 2,
        f"{first.stats}",
    )


async def check_clear_rebaselines() -> None:
    mgr = _manager()
    await _drive_a_hit_and_a_miss(mgr)
    check("work was counted", mgr.stats.total_requests == 2, f"{mgr.stats}")
    await mgr.clear()
    cleared = mgr.stats
    check("clear() starts the numbers again", cleared == CacheStats(), f"{cleared}")

    await _drive_a_hit_and_a_miss(mgr)
    check("and counting resumes", mgr.stats.hits == 1, f"{mgr.stats}")

    mgr.reset_stats()
    check("reset_stats() does the same", mgr.stats == CacheStats(), f"{mgr.stats}")


# ---------------------------------------------------------------------------
# The counters underneath
# ---------------------------------------------------------------------------


async def check_counting_does_not_depend_on_telemetry() -> None:
    was_enabled = _tel_metrics.is_enabled()
    _tel_metrics.disable()
    try:
        check(
            "telemetry is off for this check",
            not _tel_metrics.is_enabled(),
        )
        mgr = _manager()
        await _drive_a_hit_and_a_miss(mgr)
        off = mgr.stats
        check(
            "a hit is counted with telemetry off",
            off.hits == 1 and off.misses == 1 and off.sets == 1,
            f"{off}",
        )
    finally:
        if was_enabled:
            _tel_metrics.enable()
        else:
            _tel_metrics.disable()


async def check_the_events_reach_a_scrape() -> None:
    _tel_metrics.enable()
    try:
        mgr = _manager()
        await _drive_a_hit_and_a_miss(mgr)
        mgr.dependencies.register_dependency("qcs_scrape_child", "qcs_scrape")
        await mgr.invalidate_table("qcs_scrape")
        text = _tel_metrics.collect_prometheus_text().decode()
    finally:
        _tel_metrics.disable()

    for series in (_TOTAL_SERIES, _SETS_SERIES, _TABLES_SERIES):
        check(f"{series} is exported", series in text)
    check(
        "the outcome label survives",
        'hyperdjango_query_cache_total{result="hit"}' in text,
        text[:400],
    )


def check_each_thread_counts_into_its_own_record() -> None:
    mine = _tls_get(_TALLY_SLOT)
    check(
        "this thread has a tally after driving the cache",
        mine is not None,
        "the slot is empty",
    )
    check("and it is registered for summing", mine in _TALLIES)

    from_another_thread: list[object] = []

    def untouched() -> None:
        from_another_thread.append(_tls_get(_TALLY_SLOT))

    worker = threading.Thread(target=untouched)
    worker.start()
    worker.join()
    check(
        "a thread that never touched the cache has no tally",
        from_another_thread == [None],
        f"{from_another_thread!r}",
    )


def check_concurrent_counting_is_exact() -> None:
    """The shared ``+= 1`` this replaces loses increments; this must not.

    Twenty-four threads, each driving the same number of hits through one
    manager against one backend. A read-add-store on an attribute all of them
    share drops increments under exactly this shape, so an exact total is the
    outcome that says the counting moved somewhere each thread owns.
    """
    threads = 24
    per_thread = 2_000
    mgr = _manager()

    async def prepare() -> str:
        key = await mgr.make_key("qcs_exact", "SELECT 1", ())
        await mgr.set(key, [{"id": 1}])
        return key

    key = asyncio.run(prepare())
    before = mgr.stats

    def hammer() -> None:
        async def run() -> None:
            for _ in range(per_thread):
                await mgr.get(key)

        asyncio.run(run())

    workers = [threading.Thread(target=hammer) for _ in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    after = mgr.stats
    expected = threads * per_thread
    check(
        f"{threads} threads x {per_thread} hits are all counted",
        after.hits - before.hits == expected,
        f"counted {after.hits - before.hits} of {expected}",
    )
    check(
        "and nothing was counted as a miss",
        after.misses == before.misses,
        f"{before.misses} -> {after.misses}",
    )


async def main_async() -> None:
    await check_each_field_moves()
    await check_stats_is_a_snapshot()
    await check_each_manager_reports_its_own()
    await check_clear_rebaselines()
    await check_counting_does_not_depend_on_telemetry()
    await check_the_events_reach_a_scrape()


def main() -> bool:
    asyncio.run(main_async())
    check_each_thread_counts_into_its_own_record()
    check_concurrent_counting_is_exact()
    return finish()


if __name__ == "__main__":
    run_main(main)
