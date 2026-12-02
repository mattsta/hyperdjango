"""The process's in-memory caches are pinned when installed, and cache the same.

# hyper-test: unit

Run: uv run hyper-test process_cache_pinned

What was wrong
--------------
The process's ``LocMemCache`` — what ``get_cache()`` hands every ``@cached``
call, and what the query cache keeps hydrated results in — is one object every
request thread reads, and a read of an ordinary shared object writes a
reference count every thread contends for. A hit passed through four of them:
the backend (handed to ``get`` as ``self``), its map (``self._cache``), and for
the query cache the manager (``get_query_cache()``) and its version authority.
None was pinned; ``get_cache()`` additionally took a mutex on every call.

What was measured, and what it means for this file
--------------------------------------------------
Pinning those objects is necessary and, today, not sufficient. On a shared map
whose stored keys and entries cost nothing, a lookup reads at 97-99 % of the
machine's control with the map pinned and at 5-8 % with it ordinary — every
ordinary object on the path is a ceiling of its own. But a real hit also hands
the free-threaded dict a key that is EQUAL to the stored one and never the same
object, and the dict takes a reference on the stored key string before it
compares it, then returns the stored entry with a reference taken on it. Those
two are shared and evictable, cannot be pinned, and hold the shared rows at a
fraction of the per-thread backend whether or not anything around them is
pinned (``LocMemCache.pin_process_lifetime`` carries the numbers). So this file
does not prove a throughput: it proves the lifetime decisions — which objects
are pinned, WHEN, and which are left ordinary — and that caching behaves
exactly as before on a pinned backend.

What this proves
----------------
* INSTALLING pins: ``set_cache`` and the default ``get_cache`` builds pin the
  backend, its map, its compute-lock map and its lock; ``configure_query_cache``
  / ``set_query_cache`` / the default ``get_query_cache`` pin the manager, its
  result store and map, and its in-process version authority with its table
  and lock.
* CONSTRUCTING does not: a backend or a manager that was never installed is
  ordinary, so a test's throwaway is freed like any other object; a manager
  over a process-SHARED backend pins its own result store but leaves the shared
  backend and the authority that talks to it ordinary.
* The evictable half stays ordinary: an entry stored in a pinned map is not
  immortal, and a value it held is freed once eviction drops it.
* ``get_cache()`` returns the installed backend without taking its lock.
* Behaviour is unchanged on a pinned backend: hit, miss, TTL expiry, CLOCK
  eviction keeping a read entry, delete, clear, incr; and on a pinned query
  cache: hit hands back the stored object itself (the shared read-only snapshot
  contract), a table invalidation and a generation bump both change the key
  and the old entry is never read again.

Measured peak RSS: the file finishes in well under a second, before the
runner's sampler takes a sample (``peak_rss_mb`` 0.0 in the run JSON). One
interpreter, no threads, backends of at most a few entries.
"""

import asyncio
import gc
import sys
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hyperdjango.cache as cache_module  # noqa: E402
import hyperdjango.query_cache as qc_module  # noqa: E402
from hyperdjango.cache import LocMemCache, get_cache, set_cache  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    LocalTableVersions,
    QueryCacheManager,
    SharedTableVersions,
    configure_query_cache,
    get_query_cache,
    set_query_cache,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402


@dataclass(slots=True)
class _Clock:
    """A clock the test advances, so TTL is proved without waiting."""

    now: float = 1_000.0

    def __call__(self) -> float:
        return self.now


class _Payload:
    """A value that can be weakly referenced, to see when a cache lets it go."""

    __slots__ = ("__weakref__", "label")

    def __init__(self, label: str) -> None:
        self.label = label


@dataclass(slots=True)
class _SharedStub:
    """A backend that says its values are visible to every process.

    Enough of the shared-store surface for a manager to be built over it; a
    manager over one keeps its RESULTS in a store of its own, which is the
    object this file asks about.
    """

    is_process_shared: bool = True
    counters: dict[str, int] = field(default_factory=dict)

    async def aget(self, key: str, default: JSONValue = None) -> JSONValue:
        return default

    async def aset(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        return None

    async def aclear(self) -> None:
        return None

    async def counter_incr(self, key: str, database: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def counter_read_many(self, keys: list[str]) -> dict[str, int]:
        return {key: self.counters.get(key, 0) for key in keys}


def _backend_is_pinned(label: str, backend: LocMemCache) -> None:
    check(f"{label}: the backend is immortal", is_immortal(backend))
    check(f"{label}: its map is immortal", is_immortal(backend._cache))
    check(
        f"{label}: its compute-lock map is immortal",
        is_immortal(backend._compute_locks),
    )
    check(f"{label}: its lock is immortal", is_immortal(backend._lock))


def check_set_cache_pins() -> None:
    backend = LocMemCache(max_size=8)
    check(
        "a constructed backend is ordinary until installed",
        not is_immortal(backend) and not is_immortal(backend._cache),
    )
    set_cache(backend)
    _backend_is_pinned("set_cache", backend)
    check("get_cache hands back the installed backend", get_cache() is backend)


def check_get_cache_default_pins_and_reads_without_the_lock() -> None:
    set_cache(None)
    built = get_cache()
    check(
        "the default get_cache builds is a LocMemCache",
        type(built) is LocMemCache,
        repr(type(built)),
    )
    _backend_is_pinned("default get_cache", built)
    # Held by this thread for the rest of the check: a get_cache that still
    # took the lock on every call would block here forever, so the answer is
    # read on another thread with a deadline.
    answers: list[LocMemCache] = []
    with cache_module._default_cache_lock:
        reader = _start_reader(answers)
        reader.join(timeout=5.0)
        finished = not reader.is_alive()
    reader.join()
    check(
        "get_cache returns the installed backend while its lock is held",
        finished and answers == [built],
        "get_cache blocked on the lock: every @cached call serialises on it",
    )


def _start_reader(answers: list[LocMemCache]) -> threading.Thread:
    def read() -> None:
        answers.append(get_cache())

    thread = threading.Thread(target=read)
    thread.start()
    return thread


def check_entries_stay_ordinary_and_are_freed() -> None:
    clock = _Clock()
    backend = LocMemCache(max_size=2, clock=clock)
    set_cache(backend)
    doomed = _Payload("doomed")
    ref = weakref.ref(doomed)
    backend.set("a", doomed)
    del doomed
    entry = backend._cache[cache_module.make_cache_key("a")]
    check("an entry in a pinned map is ordinary", not is_immortal(entry))
    del entry
    backend.set("b", _Payload("b"))
    backend.set("c", _Payload("c"))  # evicts "a": never read, oldest
    gc.collect()
    check(
        "a value evicted from a pinned map is freed",
        ref() is None,
        "pinning the map kept an evicted entry alive",
    )


def check_locmem_behaviour_on_a_pinned_backend() -> None:
    clock = _Clock()
    backend = LocMemCache(max_size=3, clock=clock)
    set_cache(backend)
    check("miss returns the default", backend.get("nope", "dflt") == "dflt")
    backend.set("k", {"v": 1})
    check("hit returns the stored value", backend.get("k") == {"v": 1})
    backend.set("ttl", "short", ttl=10)
    clock.now += 5
    check("an entry is a hit before its TTL", backend.get("ttl") == "short")
    clock.now += 6
    check("and a miss after it", backend.get("ttl") is None)
    # CLOCK: "k" has been read, "ttl" is expired — the hand takes "ttl".
    backend.set("x", 1)
    backend.set("y", 2)
    check("a read entry survives eviction", backend.get("k") == {"v": 1})
    check("the bound holds", len(backend._cache) <= 3, str(len(backend._cache)))
    check("incr starts a missing counter at delta", backend.incr("n", 2) == 2)
    check("incr adds to it", backend.incr("n", 3) == 5)
    check("delete reports an existing key", backend.delete("k") is True)
    check("and the key is gone", backend.get("k") is None)
    map_before = backend._cache
    backend.clear()
    check("clear empties the map", len(backend._cache) == 0)
    check(
        "clear keeps the pinned map object",
        backend._cache is map_before and is_immortal(backend._cache),
    )


def check_query_cache_install_pins() -> None:
    manager = QueryCacheManager(backend=LocMemCache(max_size=16))
    check(
        "a constructed manager is ordinary until installed",
        not is_immortal(manager) and not is_immortal(manager._results),
    )
    set_query_cache(manager)
    check("set_query_cache pins the manager", is_immortal(manager))
    _backend_is_pinned("installed manager's store", manager._results)
    versions = manager._versions
    check(
        "the in-process version authority is the local one",
        type(versions) is LocalTableVersions,
        repr(type(versions)),
    )
    check("the version authority is immortal", is_immortal(versions))
    check("its table is immortal", is_immortal(versions._versions))
    check("its lock is immortal", is_immortal(versions._lock))

    configured = configure_query_cache(backend=LocMemCache(max_size=16))
    check("configure_query_cache pins what it installs", is_immortal(configured))

    set_query_cache(None)
    default = get_query_cache()
    check("the default get_query_cache builds is pinned", is_immortal(default))
    check("and its store", is_immortal(default._results._cache))


def check_shared_backend_is_left_ordinary() -> None:
    stub = _SharedStub()
    manager = QueryCacheManager(backend=stub, version_local_ttl_seconds=0.0)
    set_query_cache(manager)
    check("the manager over a shared backend is pinned", is_immortal(manager))
    check(
        "its own result store is pinned",
        type(manager._results) is LocMemCache and is_immortal(manager._results),
    )
    check("the shared backend is left ordinary", not is_immortal(stub))
    check(
        "the shared version authority is left ordinary",
        type(manager._versions) is SharedTableVersions
        and not is_immortal(manager._versions),
        repr(type(manager._versions)),
    )


async def _query_cache_behaviour() -> None:
    manager = configure_query_cache(backend=LocMemCache(max_size=16), default_ttl=60)
    rows = [{"id": 1}, {"id": 2}]
    key = await manager.make_key("books", "SELECT * FROM books", ())
    check("a miss before anything is stored", await manager.get(key) is None)
    await manager.set(key, rows)
    hit = await manager.get(key)
    check(
        "a hit hands back the stored list itself — the shared snapshot",
        hit is rows,
        "a hit copied the result; the contract is one shared read-only object",
    )
    check(
        "the same query computes the same key",
        await manager.make_key("books", "SELECT * FROM books", ()) == key,
    )
    await manager.invalidate_table("books")
    bumped = await manager.make_key("books", "SELECT * FROM books", ())
    check("a table invalidation changes the key", bumped != key)
    check("the new key misses", await manager.get(bumped) is None)
    await manager.set(bumped, rows)
    other = await manager.make_key("authors", "SELECT * FROM authors", ())
    await manager.set(other, [{"id": 9}])
    await manager.invalidate_all()
    check(
        "a generation bump changes every key",
        await manager.make_key("authors", "SELECT * FROM authors", ()) != other,
    )
    check(
        "and clears the in-process results",
        await manager.get(bumped) is None and await manager.get(other) is None,
    )
    check(
        "the pinned authority kept its table object through the bump",
        is_immortal(manager._versions._versions),
    )


def main() -> bool:
    print("=" * 70)
    print("Process caches: pinned when installed, never when built; same answers")
    print("=" * 70)
    saved_cache = cache_module._default_cache
    saved_manager = qc_module._query_cache_manager
    try:
        check_set_cache_pins()
        check_get_cache_default_pins_and_reads_without_the_lock()
        check_entries_stay_ordinary_and_are_freed()
        check_locmem_behaviour_on_a_pinned_backend()
        check_query_cache_install_pins()
        check_shared_backend_is_left_ordinary()
        asyncio.run(_query_cache_behaviour())
        check(
            "the reader distinguishes: an ordinary dict is not immortal",
            is_immortal({"ordinary": 1}) is False,
        )
    finally:
        set_cache(saved_cache)
        set_query_cache(saved_manager)
    return finish()


if __name__ == "__main__":
    run_main(main)
