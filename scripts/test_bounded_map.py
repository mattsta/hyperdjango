"""
The platform's one bounded map (``hyperdjango.boundedmap``): bounds, order,
byte accounting, and the three ways of holding it under twenty-four threads.

# hyper-test: unit

Run: uv run hyper-test bounded_map

What this proves
----------------
* **Count bound, FIFO.** A map of capacity N holds exactly the N newest keys
  after any number of stores; a re-store keeps its place; a read reorders
  nothing.
* **Count bound, LRU.** ``lookup`` and a re-store make a key the newest; the
  least recently used key is the one evicted.
* **Byte budget.** The total is exactly the sum of the sizes held, through
  stores, replacements, evictions, ``pop``, ``del``, ``popitem`` and
  ``clear``; an entry larger than the whole budget is refused and removes the
  entry it replaced; a store never evicts itself.
* **Refusals.** No bound, a bound below one, a non-int bound, and
  ``m[k] = v`` on a byte map are refused by name.
* **Per-thread maps.** Twenty-four threads each hold exactly their own keys,
  each bounded on its own; ``sizes()`` reads every thread's count; the slot is
  the one allocated by name and a second allocation of the name is refused.
* **Shared, behind its own lock.** Twenty-four threads store and read one
  ``LockedBoundedMap``: the count never exceeds the bound at the end, the
  byte total equals the sizes held, nothing raised. ``pop_if`` removes only
  the entry the caller saw.
* **Shared, behind the caller's lock, with lock-free readers.** Writers under
  one lock, readers with none: nothing raises and the structure is intact
  (``len`` equals the keys iterated, every iterated key is found).
* **set_capacity and pin.** Lowering a bound evicts the oldest past it,
  raising it lets the map grow; ``LockedBoundedMap.pin()`` pins the map, its
  storage and its lock.
* **The classes are pinned** (docs/performance-ramp.md rules 5 and 16).

Measured peak RSS: about 70 MB (24 threads, short keys).
"""

import threading

from hyperdjango.boundedmap import (
    BoundedMap,
    Eviction,
    LockedBoundedMap,
    ThreadBoundedMap,
)
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _tls_get
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstate import allocated_slots

THREADS = 24

_PER_THREAD = ThreadBoundedMap[int, int]("test_bounded_map.per_thread", 32)


def _raises(fn, kind: type[BaseException]) -> str:
    try:
        fn()
    except kind as exc:
        return str(exc)
    return ""


def test_count_fifo() -> None:
    m: BoundedMap[int, str] = BoundedMap(4)
    for i in range(10):
        m[i] = str(i)
    check("a FIFO map keeps exactly the newest four", list(m) == [6, 7, 8, 9])
    check(
        "the six oldest were counted as evictions", m.evictions == 6, f"{m.evictions}"
    )
    m[7] = "seven"
    check(
        "a re-store replaces in place and keeps the key's position",
        list(m) == [6, 7, 8, 9] and m[7] == "seven",
        f"{list(m)}",
    )
    m.get(6)
    m.lookup(6)
    m[10] = "10"
    check(
        "a read reorders nothing: the first-stored key is evicted",
        list(m) == [7, 8, 9, 10],
        f"{list(m)}",
    )


def test_count_lru() -> None:
    m: BoundedMap[str, int] = BoundedMap(3, eviction=Eviction.LRU)
    m["a"] = 1
    m["b"] = 2
    m["c"] = 3
    check("lookup answers the value", m.lookup("a") == 1)
    m["d"] = 4
    check(
        "the least recently used key is evicted, not the oldest stored",
        list(m) == ["c", "a", "d"],
        f"{list(m)}",
    )
    m["c"] = 30
    check("a re-store makes a key the newest", list(m) == ["a", "d", "c"])
    check("get does not reorder", m.get("a") == 1 and list(m)[0] == "a")
    check("lookup of a missing key is None", m.lookup("zzz") is None)


def test_byte_budget() -> None:
    m: BoundedMap[str, bytes] = BoundedMap(max_bytes=100, eviction=Eviction.LRU)
    for name in ("a", "b", "c"):
        check(f"{name} stored", m.put(name, b"x", 30))
    check("total is the sizes held", m.total_bytes == 90, f"{m.total_bytes}")
    m.put("d", b"x", 30)
    check(
        "the oldest entry makes room for a new one",
        list(m) == ["b", "c", "d"] and m.total_bytes == 90,
        f"{list(m)} {m.total_bytes}",
    )
    m.put("b", b"y", 50)
    check(
        "a replacement moves to the newest end and its old size leaves",
        list(m) == ["d", "b"] and m.total_bytes == 80,
        f"{list(m)} {m.total_bytes}",
    )
    stored = m.put("d", b"z", 101)
    check(
        "an entry larger than the whole budget is refused and removes the old one",
        not stored and "d" not in m and m.total_bytes == 50,
        f"{stored} {list(m)} {m.total_bytes}",
    )
    m.put("e", b"e", 100)
    check(
        "a store of exactly the budget evicts everything else but never itself",
        list(m) == ["e"] and m.total_bytes == 100,
        f"{list(m)} {m.total_bytes}",
    )
    m.put("f", b"f", 10)
    m.put("g", b"g", 10)
    check("evicted to fit", list(m) == ["f", "g"] and m.total_bytes == 20)
    check("pop answers the value", m.pop("f") == b"f" and m.total_bytes == 10)
    check("pop with a default answers it", m.pop("nope", None) is None)
    check(
        "pop without a default raises KeyError",
        _raises(lambda: m.pop("x"), KeyError) != "",
    )
    m.put("h", b"h", 5)
    del m["g"]
    check("del keeps the total", m.total_bytes == 5, f"{m.total_bytes}")
    m.put("i", b"i", 7)
    m.popitem(last=False)
    check("popitem keeps the total", m.total_bytes == 7, f"{m.total_bytes}")
    m.clear()
    check("clear zeroes the total", m.total_bytes == 0 and len(m) == 0)


def test_both_bounds() -> None:
    m: BoundedMap[int, int] = BoundedMap(3, max_bytes=1000)
    for i in range(5):
        m.put(i, i, 10)
    check("the count bound holds under a roomy byte budget", list(m) == [2, 3, 4])
    check("and the total follows", m.total_bytes == 30, f"{m.total_bytes}")


def test_refusals() -> None:
    check(
        "no bound is refused",
        "needs a bound" in _raises(lambda: BoundedMap(), ValueError),
    )
    check("capacity 0 is refused", _raises(lambda: BoundedMap(0), ValueError) != "")
    check(
        "a negative byte budget is refused",
        _raises(lambda: BoundedMap(max_bytes=-1), ValueError) != "",
    )
    check(
        "a bool capacity is refused",
        _raises(lambda: BoundedMap(True), ValueError) != "",
    )
    byte_map: BoundedMap[str, int] = BoundedMap(max_bytes=10)

    def store() -> None:
        byte_map["k"] = 1

    check(
        "a byte map refuses m[k] = v: it needs the size",
        "put(key, value, size)" in _raises(store, TypeError),
    )


def test_per_thread_maps() -> None:
    held: dict[int, list[int]] = {}
    sizes_seen: list[int] = []
    lock = threading.Lock()
    done = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        mine = _PER_THREAD.mine()
        base = index * 1000
        for i in range(100):
            mine[base + i] = i
        done.wait()
        own = _tls_get(_PER_THREAD.slot)
        with lock:
            held[index] = list(own)
            sizes_seen.append(len(own))
        check_get = _PER_THREAD.get(base + 99)
        if check_get != 99:
            with lock:
                held[index] = []

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    exact = [
        i
        for i, keys in held.items()
        if keys == list(range(i * 1000 + 68, i * 1000 + 100))
    ]
    check(
        "each thread holds exactly its own 32 newest keys",
        len(exact) == THREADS,
        f"{THREADS - len(exact)} threads differ",
    )
    check("every thread bounded on its own", sizes_seen == [32] * THREADS)
    check(
        "sizes() reads every thread's count",
        _PER_THREAD.sizes().count(32) >= THREADS,
        f"{_PER_THREAD.sizes()}",
    )
    check(
        "the main thread has no map until it asks",
        _tls_get(_PER_THREAD.slot) is None and _PER_THREAD.get(5) is None,
    )
    check(
        "the slot is the one allocated by name",
        allocated_slots()["test_bounded_map.per_thread"].index == _PER_THREAD.slot,
    )
    check(
        "a second allocation of the name is refused",
        _raises(lambda: ThreadBoundedMap("test_bounded_map.per_thread", 4), ValueError)
        != "",
    )


def test_locked_shared_map() -> None:
    shared: LockedBoundedMap[str, bytes] = LockedBoundedMap(64, max_bytes=4096)
    errors: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        start.wait()
        try:
            for i in range(3000):
                key = f"{index}-{i % 200}"
                if shared.get(key) is None:
                    shared.put(key, b"v", 1 + (i % 97))
                if i % 50 == 0:
                    shared.pop(f"{index}-{(i + 7) % 200}")
        # blind-except: the stress test's job is to report whatever a racing
        # writer raised rather than die on it.
        except BaseException as exc:
            with lock:
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("no thread raised", not errors, f"{errors[:3]}")
    check("the count bound held", len(shared) <= 64, f"{len(shared)}")
    held_sizes = sum(shared._map._sizes.values())
    check(
        "the byte total equals the sizes held",
        shared.total_bytes == held_sizes and shared.total_bytes <= 4096,
        f"{shared.total_bytes} vs {held_sizes}",
    )
    entry = b"seen"
    shared.put("k", entry, 1)
    newer = b"newer"
    check("pop_if refuses an entry that changed", not shared.pop_if("k", newer))
    check("pop_if removes the entry the caller saw", shared.pop_if("k", entry))
    check("and it is gone", "k" not in shared)


def test_caller_locked_with_lock_free_readers() -> None:
    m: BoundedMap[str, int] = BoundedMap(16, eviction=Eviction.LRU)
    write_lock = threading.Lock()
    errors: list[str] = []
    record = threading.Lock()
    start = threading.Barrier(THREADS)
    writers = THREADS // 4

    def worker(index: int) -> None:
        start.wait()
        try:
            for i in range(20_000):
                key = f"k{(index * 7 + i) % 64}"
                if index < writers:
                    with write_lock:
                        m[key] = i
                        m.lookup(f"k{i % 64}")
                else:
                    m.get(key)
        # blind-except: as above.
        except BaseException as exc:
            with record:
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    keys = list(m)
    check("no reader or writer raised", not errors, f"{errors[:3]}")
    check("the bound held", len(m) == 16, f"{len(m)}")
    check(
        "the list and the dict agree",
        len(keys) == len(m) and all(k in m for k in keys),
    )


def test_set_capacity_and_pin() -> None:
    m: BoundedMap[int, int] = BoundedMap(8)
    for i in range(8):
        m[i] = i
    m.set_capacity(3)
    check(
        "lowering the bound evicts the oldest past it",
        list(m) == [5, 6, 7] and m.capacity == 3,
        f"{list(m)}",
    )
    m.set_capacity(5)
    m[8] = 8
    m[9] = 9
    check("raising it lets the map grow to it", list(m) == [5, 6, 7, 8, 9])
    check(
        "a bad bound is refused",
        _raises(lambda: m.set_capacity(0), ValueError) != "",
    )
    shared: LockedBoundedMap[str, int] = LockedBoundedMap(4)
    check("pin() hands the map back", shared.pin() is shared)
    check(
        "pin() pins the map, its storage and its lock",
        is_immortal(shared) and is_immortal(shared._map) and is_immortal(shared._lock),
    )
    shared.put("k", 1)
    check("and the map still stores and reads", shared.get("k") == 1)


def test_on_evict() -> None:
    told: list[str] = []
    m: BoundedMap[str, int] = BoundedMap(2, on_evict=told.append)
    for key in ("a", "b", "c", "d"):
        m[key] = 1
    check("a count map names each key its bound evicts", told == ["a", "b"], f"{told}")
    m.pop("c")
    m.clear()
    check("a removal the caller asked for is not an eviction", told == ["a", "b"])
    told.clear()
    sized: BoundedMap[str, bytes] = BoundedMap(
        max_bytes=100, eviction=Eviction.LRU, on_evict=told.append
    )
    for key in ("a", "b", "c"):
        sized.put(key, b"x", 40)
    check("a byte map names what its budget evicts", told == ["a"], f"{told}")
    sized.put("big", b"x", 500)
    check("a refused oversized entry evicts nothing", told == ["a"], f"{told}")
    lowered: list[int] = []
    shrinking: BoundedMap[int, int] = BoundedMap(4, on_evict=lowered.append)
    for i in range(4):
        shrinking[i] = i
    shrinking.set_capacity(1)
    check("set_capacity names what it evicts", lowered == [0, 1, 2], f"{lowered}")


def test_cross_thread_clear_during_eviction() -> None:
    """A per-thread map another thread may clear (an invalidation pushed to
    every thread's view) must not raise from the owner's eviction when the
    clear lands between the owner's bound check and its eviction."""
    m: BoundedMap[int, int] = BoundedMap(8)
    stop = threading.Event()
    errors: list[str] = []

    def clearer() -> None:
        while not stop.is_set():
            m.clear()

    def owner() -> None:
        try:
            for i in range(200_000):
                m[i] = i
        except Exception as exc:  # noqa: BLE001 -- the failure is the finding
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=clearer), threading.Thread(target=owner)]
    for t in threads:
        t.start()
    threads[1].join()
    stop.set()
    threads[0].join()
    check("the owner's stores never raise", errors == [], f"{errors[:1]}")
    check("the bound still holds", len(m) <= 8, f"{len(m)}")


def test_pinned() -> None:
    check(
        "the three classes are pinned",
        is_immortal(BoundedMap)
        and is_immortal(LockedBoundedMap)
        and is_immortal(ThreadBoundedMap),
    )
    check("a per-thread descriptor is pinned", is_immortal(_PER_THREAD))
    check(
        "a map's entries stay ordinary: they are evicted",
        not is_immortal(BoundedMap(2)),
    )


def main() -> bool:
    print("=" * 70)
    print("hyperdjango.boundedmap — one bounded map")
    print("=" * 70)
    test_count_fifo()
    test_count_lru()
    test_byte_budget()
    test_both_bounds()
    test_refusals()
    test_per_thread_maps()
    test_locked_shared_map()
    test_caller_locked_with_lock_free_readers()
    test_set_capacity_and_pin()
    test_on_evict()
    test_cross_thread_clear_during_eviction()
    test_pinned()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
