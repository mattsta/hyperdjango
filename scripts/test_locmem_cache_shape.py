#!/usr/bin/env python3
"""The in-process cache serves a hit without writing anything every thread shares.

What was wrong
--------------
``LocMemCache.get`` took the backend's mutex and called ``move_to_end`` on the
recency map on EVERY hit. Exact LRU is defined by the order of reads, so
maintaining it means writing a structure every worker thread shares each time
any of them reads — and on free-threaded 3.14 that is not a small constant, it
is the ceiling. Measured against the identical class with one backend per
thread, the shared backend served a hit at 4 % of what the machine's own
control demonstrates while the per-thread one reached 40 %, and the mutex
accounted for most of the gap. The module-level singletons the same read
reached by name — two telemetry counter vectors, the memoised key namespace,
the label tuples it built per call — accounted for the rest: each is an
ordinary object whose reference count all twenty-four threads contend for, and
together they cost MORE than the mutex did.

Why it mattered
---------------
``LocMemCache`` is what ``get_cache()`` returns when a deployment configures
nothing else, what the query cache holds result sets in when the process is
the whole deployment, and what the two-tier adapter's L1, ``@cached`` and the
template caches sit on. Every one of those hits ran through the one read path
above, from twenty-four threads, so the cache that exists to make a request
cheaper was capping how many requests the process could serve at once.

What this proves
----------------
* The read path takes no lock — read out of the source, so the claim cannot
  rot into a comment while the code grows a lock back.
* The module-level objects the read reaches by name are pinned, and the set is
  bounded: the counters and the label tuples, and NOT the backend instances,
  which are ordinary objects a caller may create and discard.
* Twenty-four threads reading one backend get a hundred per cent hit rate with
  the right value for every key — a lock-free read must not be able to hand
  back another key's value or a half-built entry.
* ``incr`` loses no updates under twenty-four threads: the counter that comes
  out equals the number of increments that went in, exactly.
* A TTL is observed by every thread — an entry is a hit before its expiry and
  a miss after it, on all of them, with the clock advanced rather than waited
  out.
* ``max_size`` holds while twenty-four threads insert concurrently, and the
  CLOCK hand keeps the entries that are being READ rather than evicting them
  because their insertion was old.
* ``get_or_set`` computes once when twenty-four callers miss the same key
  together, instead of twenty-four times.

Reverting the read path to the locked ``move_to_end`` — or dropping the pins,
``incr`` or the single-flight ``get_or_set`` — fails this file.

Measured peak RSS: 96 MB.

Run: uv run hyper-test locmem_cache_shape
"""

# hyper-test: unit

import ast
import pathlib
import threading
from concurrent.futures import ThreadPoolExecutor

import hyperdjango.cache as cachemod
from hyperdjango.cache import (
    _CACHE_MISS,
    _LOCMEM_CLEAR,
    _LOCMEM_DELETE,
    _LOCMEM_EVICT,
    _LOCMEM_EXPIRED,
    _LOCMEM_GET,
    _LOCMEM_HIT,
    _LOCMEM_INCR,
    _LOCMEM_MISS,
    _LOCMEM_SET,
    LocMemCache,
    _cache_op_kinds,
    _cache_ops,
)
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main

#: Twenty-four is the platform's default worker count, so it is the width every
#: concurrency check here runs at.
THREADS = 24

#: Hits per thread in the read check. Two point four million reads in total
#: against a thousand entries — enough that an interleaving which could hand
#: back the wrong value would have had millions of chances.
HITS_PER_THREAD = 100_000

#: The key space. A thousand small entries: the map is past the size where a
#: lookup is a single probe, and the whole fixture stays well under a megabyte.
KEY_COUNT = 1_000

#: Increments per thread in the lost-update check.
INCREMENTS_PER_THREAD = 1_000

_SOURCE = pathlib.Path(cachemod.__file__)


def _run(fn) -> list[object]:
    """Run ``fn(thread_index)`` on THREADS threads, re-raising the first failure."""
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        return [f.result() for f in [pool.submit(fn, t) for t in range(THREADS)]]


def _method_source(class_name: str, method_name: str) -> ast.FunctionDef:
    tree = ast.parse(_SOURCE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return item
    raise AssertionError(f"{class_name}.{method_name} is not in {_SOURCE}")


def _takes_the_lock(method: ast.FunctionDef) -> bool:
    """True when the method body enters ``self._lock`` anywhere inside it."""
    for node in ast.walk(method):
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            expr = item.context_expr
            if (
                isinstance(expr, ast.Attribute)
                and expr.attr == "_lock"
                and isinstance(expr.value, ast.Name)
                and expr.value.id == "self"
            ):
                return True
    return False


def test_read_path_takes_no_lock() -> None:
    """The two read methods must not enter the backend's mutex."""
    print("\n=== read path holds no lock ===")
    for method_name in ("get", "has"):
        method = _method_source("LocMemCache", method_name)
        check(
            f"LocMemCache.{method_name} takes no lock",
            not _takes_the_lock(method),
            "the read path entered self._lock",
        )
    # The mutation paths still take it — a lock-free WRITE path would be a
    # different defect, so this check is what stops the fix from going too far.
    for method_name in ("set", "delete", "clear", "incr"):
        method = _method_source("LocMemCache", method_name)
        check(
            f"LocMemCache.{method_name} still takes the lock",
            _takes_the_lock(method),
            "a mutation path stopped serialising",
        )


def test_shared_module_objects_are_pinned() -> None:
    """Every module-level object the read reaches by name is process-lifetime."""
    print("\n=== module-level singletons on the read path are pinned ===")
    check("the read-outcome counter is pinned", is_immortal(_cache_ops))
    check("the operation-kind counter is pinned", is_immortal(_cache_op_kinds))
    check("the miss sentinel is pinned", is_immortal(_CACHE_MISS))
    labels = (
        _LOCMEM_HIT,
        _LOCMEM_MISS,
        _LOCMEM_EXPIRED,
        _LOCMEM_GET,
        _LOCMEM_SET,
        _LOCMEM_DELETE,
        _LOCMEM_CLEAR,
        _LOCMEM_INCR,
        _LOCMEM_EVICT,
    )
    check("the label set is the nine declared", len(labels) == 9, str(len(labels)))
    check(
        "every label tuple is pinned",
        all(is_immortal(label) for label in labels),
        "a label tuple was left ordinary",
    )
    check(
        "the strings inside the label tuples are pinned too",
        all(is_immortal(part) for label in labels for part in label),
        "a label string was left ordinary",
    )
    # The bound: what is pinned is fixed by program text. A backend INSTANCE is
    # not — callers build and discard them — so pinning one would be a set that
    # grows with use, and nothing here does it.
    backend = LocMemCache(max_size=8)
    check(
        "a backend instance is not pinned",
        not is_immortal(backend),
        "the backend object was pinned, which is an unbounded set",
    )
    check(
        "the backend's map is not pinned",
        not is_immortal(backend._cache),
        "the backend's map was pinned, which is an unbounded set",
    )
    check(
        "no shared namespace memo is left on the module",
        "_namespace_memo" not in vars(cachemod),
        "make_cache_key still reads a module-level memo",
    )


def test_every_thread_hits_and_gets_its_own_key() -> None:
    """Twenty-four threads, one backend: every read a hit, every value correct."""
    print(f"\n=== {THREADS} threads × {HITS_PER_THREAD:,} reads of one backend ===")
    cache = LocMemCache(max_size=KEY_COUNT * 4)
    for n in range(KEY_COUNT):
        cache.set(f"k{n}", {"n": n})

    def worker(index: int) -> tuple[int, int]:
        misses = 0
        wrong = 0
        cursor = index
        for _ in range(HITS_PER_THREAD):
            cursor += 1
            if cursor >= KEY_COUNT:
                cursor = 0
            value = cache.get(f"k{cursor}")
            if value is None:
                misses += 1
            elif value["n"] != cursor:
                wrong += 1
        return misses, wrong

    results = _run(worker)
    misses = sum(m for m, _ in results)
    wrong = sum(w for _, w in results)
    total = THREADS * HITS_PER_THREAD
    check("no read missed", misses == 0, f"{misses} of {total} reads missed")
    check(
        "no read returned another key's value",
        wrong == 0,
        f"{wrong} of {total} reads were the wrong value",
    )


def test_incr_loses_no_updates() -> None:
    """The counter that comes out equals the increments that went in, exactly."""
    print("\n=== incr under concurrency ===")
    cache = LocMemCache(max_size=64)

    def worker(_index: int) -> None:
        for _ in range(INCREMENTS_PER_THREAD):
            cache.incr("hits")

    _run(worker)
    expected = THREADS * INCREMENTS_PER_THREAD
    check(
        "every increment landed",
        cache.get("hits") == expected,
        f"{cache.get('hits')} != {expected}",
    )
    check("incr starts a missing key at delta", LocMemCache().incr("fresh", 5) == 5)


def test_ttl_is_observed_by_every_thread() -> None:
    """An entry is a hit before its expiry and a miss after it, on all threads."""
    print("\n=== TTL seen by every thread ===")
    now = [1_000.0]
    cache = LocMemCache(max_size=16, clock=lambda: now[0])
    cache.set("session", {"user": 7}, ttl=10)

    def read(_index: int) -> object:
        return cache.get("session")

    before = _run(read)
    check(
        "every thread sees the live entry",
        all(value == {"user": 7} for value in before),
        f"{before.count(None)} thread(s) missed a live entry",
    )
    now[0] = 1_011.0
    after = _run(read)
    check(
        "every thread sees the expired entry as a miss",
        all(value is None for value in after),
        f"{sum(1 for v in after if v is not None)} thread(s) saw an expired entry",
    )
    check("an expired entry is not counted", cache.count() == 0)
    check("has() agrees with get() after expiry", cache.has("session") is False)


def test_max_size_holds_under_concurrent_inserts() -> None:
    """The bound is never exceeded while twenty-four threads insert."""
    print("\n=== max_size under concurrent inserts ===")
    limit = 200
    cache = LocMemCache(max_size=limit)
    over = []
    stop = threading.Event()

    def watcher() -> None:
        while not stop.is_set():
            size = len(cache._cache)
            if size > limit:
                over.append(size)

    observer = threading.Thread(target=watcher)
    observer.start()
    try:

        def worker(index: int) -> None:
            for n in range(500):
                cache.set(f"t{index}:{n}", n)

        _run(worker)
    finally:
        stop.set()
        observer.join()

    check(
        "the bound held at every sample taken during the inserts",
        not over,
        f"observed up to {max(over) if over else 0} entries for a limit of {limit}",
    )
    check(
        "the bound holds after the inserts",
        len(cache._cache) <= limit,
        f"{len(cache._cache)} > {limit}",
    )


def test_clock_keeps_what_is_being_read() -> None:
    """A value that is being read survives eviction; one that is not does not."""
    print("\n=== CLOCK keeps the entries that are read ===")
    cache = LocMemCache(max_size=4)
    for name in ("a", "b", "c", "d"):
        cache.set(name, name)
    # "a" and "b" are in use; "c" and "d" have not been read since they landed.
    cache.get("a")
    cache.get("b")
    cache.set("e", "e")
    cache.set("f", "f")
    check("an entry under read survives eviction", cache.get("a") == "a")
    check("the second entry under read survives too", cache.get("b") == "b")
    check("the newest entries are present", cache.get("f") == "f")
    check("an unread entry was the victim", cache.get("c") is None)

    # Every resident entry read since the last sweep: the hand comes all the
    # way round, spends the revolution, and still evicts exactly one. A policy
    # that could not find a victim here would either loop or breach the bound.
    hot = LocMemCache(max_size=4)
    for name in ("p", "q", "r", "s"):
        hot.set(name, name)
        hot.get(name)
    hot.set("t", "t")
    check("a fully-read cache still evicts", len(hot._cache) == 4, str(len(hot._cache)))
    check("the newest entry is the one that landed", hot.get("t") == "t")


def test_get_or_set_computes_once() -> None:
    """Twenty-four callers miss the same key; one of them computes."""
    print("\n=== get_or_set is single-flight ===")
    cache = LocMemCache(max_size=16)
    calls = []
    calls_lock = threading.Lock()
    gate = threading.Barrier(THREADS)

    def compute() -> int:
        with calls_lock:
            calls.append(1)
        # Real work, not a sleep: it widens the window every other caller would
        # have used to start computing the same thing, without making the
        # assertion depend on how fast the machine is.
        total = 0
        for n in range(200_000):
            total += n
        return total

    def worker(_index: int) -> int:
        gate.wait()
        return cache.get_or_set("expensive", compute, ttl=60)

    answers = _run(worker)
    check("the value was computed once", len(calls) == 1, f"computed {len(calls)}×")
    check(
        "every caller got the same answer",
        len(set(answers)) == 1 and answers[0] == sum(range(200_000)),
        f"{len(set(answers))} distinct answers",
    )
    check("the answer is cached afterwards", cache.get("expensive") == answers[0])

    # A failing computation leaves nothing behind and does not wedge the key.
    def boom() -> int:
        raise ValueError("no")

    raised = False
    try:
        cache.get_or_set("fragile", boom)
    except ValueError:
        raised = True
    check("an exception from the computation reaches the caller", raised)
    check("a failed computation caches nothing", cache.get("fragile") is None)
    check("the key is usable afterwards", cache.get_or_set("fragile", lambda: 3) == 3)


def main() -> bool:
    test_read_path_takes_no_lock()
    test_shared_module_objects_are_pinned()
    test_every_thread_hits_and_gets_its_own_key()
    test_incr_loses_no_updates()
    test_ttl_is_observed_by_every_thread()
    test_max_size_holds_under_concurrent_inserts()
    test_clock_keeps_what_is_being_read()
    test_get_or_set_computes_once()
    return finish()


if __name__ == "__main__":
    run_main(main)
