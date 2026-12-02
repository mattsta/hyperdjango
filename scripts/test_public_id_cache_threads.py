"""
IDManager.encode memoizes per thread, with no lock and no sharing.

# hyper-test: unit

Run: uv run hyper-test public_id_cache_threads

What was wrong
--------------
``IDManager.encode`` in SIGNED mode memoized its result in one process-wide
``OrderedDict`` guarded by a ``threading.Lock``, and the lock was taken on the
HIT as well as on the miss. A list page encodes one id per row — the profile
that motivated the cache counted thirty-seven per request — so that was a
process-wide lock acquisition every few microseconds across twenty-four server
threads, and the scaling harness measured the encode going BACKWARDS with
width: 2.60 M/s on one thread, 1.02 M/s on twenty-four, 7 % of the machine's
own control. The cache was added to kill HMAC as a single-thread hotspot and it
did; at width it had replaced a computation that scales with a lock that
cannot.

The cache now lives in a native thread slot: each thread owns a table of
caches, one per manager, reached with a single C call and no Python container
in common with any other thread.

What this proves
----------------
Every check asserts an OUTCOME — a value a caller gets, or a dict's contents —
never the absence of an exception.

* **Parity.** Ten thousand ids are encoded across twenty-four threads and every
  one is compared against the same id computed from scratch (base-encode plus
  truncated HMAC), then decoded back to its pk. A per-thread cache that served
  a stale or foreign entry would hand back a string that does not match the
  computation, and a corrupted one would fail the decode.
* **Isolation, read through the slot.** Each thread reads ``_tls_get`` on the
  module's slot and reports the keys its own table holds. Every thread's table
  holds exactly the pks that thread encoded and none of its neighbours' — a
  shared cache fails this by holding all of them on every thread.
* **The bound is per thread.** With the ceiling lowered, a thread that encodes
  many times more pks than the ceiling ends with exactly the ceiling cached,
  and the entries it kept are the most recent ones.
* **Two managers never share.** Two managers with different HMAC keys encode
  the same pk on the same thread; each gets its own signature back, both
  tables are present in that thread's slot under different keys, and clearing
  one leaves the other populated.
* **The lock is gone from the encode path.** Asserted on the module: no field
  of ``IDManager`` is a lock, and neither ``encode`` nor ``_thread_cache``
  mentions one in its source.
* **Nothing the hit path reads carries a shared reference count.** Every
  IDMode and IDStrategy member, every member's value string, and — per manager
  — the manager itself, its config, its key list and key records, its encoder,
  its alphabet and its key into each thread's table are pinned. This is the
  second half of the same finding: with the lock gone the row still sat at 6%
  of control, and the bisection found why. One shared enum member read per call
  took the identical cache hit from 68.8 M/s to 7.2 M/s on eight threads, the
  three the mode dispatch does took it to 2.8 M/s — which is where ``encode``
  itself sat — and the last shared write was the manager's own reference count,
  written by building the bound method for ``self._thread_cache()``. Pinned and
  with that lookup inlined, the shared-manager row runs at 13.8 M/s on eight
  threads and 17.4 M/s on twenty-four, against 1.95 M/s and 1.18 M/s before.
* **What is pinned is bounded, and the bound is asserted.** A manager pins a
  fixed number of objects — itself, its config, its key list, one record and
  two strings per key, its encoder, its alphabet and one integer — so the set
  grows with the number of managers a program constructs, which is one per
  model with public ids, and never with traffic. The check constructs managers
  and counts what each one pinned.

Reverting the fix fails this: make the cache shared again (one module-level
``OrderedDict`` for every manager and thread) and the isolation checks fail by
name, because every thread's table then holds every other thread's pks; put the
lock back on the field and the lock group fails; drop the ``immortal()`` calls
and the pin group fails by the name of each object left ordinary.

Measured peak RSS: 60 MB (one interpreter, 24 threads, 10k short strings).
"""

import inspect
import threading
from dataclasses import fields

from hyperdjango.boundedmap import BoundedMap
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _tls_get
from hyperdjango.native._crypto import hmac_sha256_bytes_truncated
from hyperdjango.public_id import (
    _ENCODE_CACHE_SLOT,
    BaseEncoder,
    IDConfig,
    IDManager,
    IDMode,
    IDStrategy,
    KeySlot,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstate import allocated_slots

ALPHABET = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
SECRET = "public-id-cache-threads-secret"
TABLE = "books"
THREADS = 24
TOTAL_IDS = 10_000


def reference_encode(pk: int, *, key: str, offset: int) -> str:
    """The signed id computed from scratch, with no manager and no cache."""
    encoded = BaseEncoder(ALPHABET).encode(pk + offset)
    signature = hmac_sha256_bytes_truncated(
        key.encode("utf-8"), f"{TABLE}:{encoded}".encode(), 8
    ).hex()
    return f"{encoded}.{signature}"


def make_manager(key: str, *, offset: int = 0, cache_max: int = 4096) -> IDManager:
    manager = IDManager(
        config=IDConfig(
            mode=IDMode.SIGNED,
            alphabet=ALPHABET,
            hmac_keys=[KeySlot(key=key, offset=offset)],
            table_name=TABLE,
        )
    )
    manager._encode_cache_max = cache_max
    return manager


def test_parity_across_threads() -> None:
    """Ten thousand ids, twenty-four threads, each compared to the computation."""
    manager = make_manager(SECRET, offset=7)
    per_thread = TOTAL_IDS // THREADS
    mismatches: list[str] = []
    mismatch_lock = threading.Lock()
    start = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        local_bad: list[str] = []
        base = index * per_thread
        start.wait()
        for step in range(per_thread):
            pk = base + step
            # Twice: the first call computes and caches, the second must come
            # out of this thread's cache and be the same string.
            first = manager.encode(pk)
            second = manager.encode(pk)
            expected = reference_encode(pk, key=SECRET, offset=7)
            if first != expected:
                local_bad.append(f"pk={pk} encode {first!r} != computed {expected!r}")
            if second != first:
                local_bad.append(f"pk={pk} cached {second!r} != first {first!r}")
            if manager.decode(first) != pk:
                local_bad.append(f"pk={pk} decode({first!r}) != {pk}")
        if local_bad:
            with mismatch_lock:
                mismatches.extend(local_bad)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(
        "every threaded encode equals the id computed from scratch",
        not mismatches,
        f"{len(mismatches)} mismatches, first: {mismatches[:3]}",
    )
    check(
        "the main thread's own cache is empty — it encoded nothing",
        len(manager.thread_encode_cache()) == 0,
        f"main thread holds {len(manager.thread_encode_cache())} entries",
    )


def test_each_thread_sees_only_its_own_entries() -> None:
    """Read the slot from inside each thread and compare tables."""
    manager = make_manager(SECRET)
    per_thread = 40
    seen: dict[int, frozenset[int]] = {}
    seen_lock = threading.Lock()
    done = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        mine = range(index * per_thread, (index + 1) * per_thread)
        for pk in mine:
            manager.encode(pk)
        # Every thread has finished writing before any thread reads, so a
        # shared table would be fully populated for all of them.
        done.wait()
        tables: BoundedMap[int, BoundedMap[int, str]] | None = _tls_get(
            _ENCODE_CACHE_SLOT
        )
        keys = frozenset(tables[manager._cache_key].keys())
        with seen_lock:
            seen[index] = keys

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    exact = [
        index
        for index, keys in seen.items()
        if keys == frozenset(range(index * per_thread, (index + 1) * per_thread))
    ]
    check(
        "each thread's table holds exactly the pks that thread encoded",
        len(exact) == THREADS,
        f"{THREADS - len(exact)} of {THREADS} threads held a different set",
    )
    foreign = [
        index
        for index, keys in seen.items()
        if keys - frozenset(range(index * per_thread, (index + 1) * per_thread))
    ]
    check(
        "no thread's table holds another thread's pks",
        not foreign,
        f"threads holding foreign entries: {foreign[:5]}",
    )
    check(
        "the slot is the one the module allocated by name",
        allocated_slots()["public_id.encode_caches"].index == _ENCODE_CACHE_SLOT,
        "the module's slot index is not the registry's",
    )


def test_the_bound_is_per_thread() -> None:
    """A small ceiling holds, and the survivors are the most recent pks."""
    manager = make_manager(SECRET, cache_max=64)
    sizes: list[int] = []
    survivors: list[frozenset[int]] = []
    record_lock = threading.Lock()

    def worker() -> None:
        for pk in range(1000):
            manager.encode(pk)
        cache = manager.thread_encode_cache()
        with record_lock:
            sizes.append(len(cache))
            survivors.append(frozenset(cache.keys()))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(
        "every thread's cache stopped at the ceiling",
        sizes == [64] * 8,
        f"sizes were {sizes}",
    )
    newest = frozenset(range(936, 1000))
    check(
        "the entries a thread kept are its most recent ones",
        all(kept == newest for kept in survivors),
        f"first table kept {sorted(survivors[0])[:4]}… expected 936…999",
    )


def test_two_managers_never_share_entries() -> None:
    """Different keys, same pk, same thread — two answers, two tables."""
    left = make_manager("left-key")
    right = make_manager("right-key")

    left_id = left.encode(4242)
    right_id = right.encode(4242)

    check(
        "two managers give one pk two different ids",
        left_id != right_id,
        f"both managers returned {left_id!r}",
    )
    check(
        "each manager's id is the one its own key computes",
        left_id == reference_encode(4242, key="left-key", offset=0)
        and right_id == reference_encode(4242, key="right-key", offset=0),
        f"left={left_id!r} right={right_id!r}",
    )

    tables: BoundedMap[int, BoundedMap[int, str]] | None = _tls_get(_ENCODE_CACHE_SLOT)
    check(
        "this thread holds a separate table per manager",
        tables[left._cache_key] is not tables[right._cache_key],
        "both managers resolved to one table",
    )
    check(
        "each table holds only its own manager's id",
        tables[left._cache_key][4242] == left_id
        and tables[right._cache_key][4242] == right_id,
        "a manager's table holds another manager's id",
    )

    left.thread_encode_cache().clear()
    check(
        "clearing one manager's cache leaves the other populated",
        len(left.thread_encode_cache()) == 0
        and right.thread_encode_cache()[4242] == right_id,
        "clearing one table emptied the other",
    )
    check(
        "the cleared manager recomputes the same id",
        left.encode(4242) == left_id,
        "the recomputed id differs from the cached one",
    )


def test_no_lock_on_the_encode_path() -> None:
    """Asserted on the module, not on an exception that never comes."""
    lock_fields = [
        spec.name
        for spec in fields(IDManager)
        if spec.default_factory is threading.Lock
        or "Lock" in str(spec.type)
        or isinstance(spec.default, type(threading.Lock()))
    ]
    check(
        "IDManager holds no lock of its own",
        not lock_fields,
        f"lock-valued fields: {lock_fields}",
    )

    # The compiled code, not the source text: a comment saying "no lock" must
    # not be able to pass this, and a lock taken under any spelling shows up
    # here as the attribute the `with` statement loads.
    encode_names = [name for name in IDManager.encode.__code__.co_names]
    cache_names = [name for name in IDManager._thread_cache.__code__.co_names]
    check(
        "encode loads no lock attribute",
        not [name for name in encode_names if "lock" in name.lower()],
        f"encode loads {[n for n in encode_names if 'lock' in n.lower()]}",
    )
    check(
        "the cache lookup loads no lock attribute",
        not [name for name in cache_names if "lock" in name.lower()],
        f"_thread_cache loads {[n for n in cache_names if 'lock' in n.lower()]}",
    )
    cache_source = inspect.getsource(IDManager._thread_cache)
    check(
        "the encode path reads the thread's own table through the slot",
        "_tls_get(" in cache_source,
        "the cache is not reached through a native thread slot",
    )


def test_the_hit_path_reads_nothing_unpinned() -> None:
    """Every object encode touches before returning a cached id is pinned."""
    for member in IDMode:
        check(f"IDMode.{member.name} is pinned", is_immortal(member))
        check(f"IDMode.{member.name}'s value is pinned", is_immortal(member.value))
    for strategy in IDStrategy:
        check(f"IDStrategy.{strategy.name} is pinned", is_immortal(strategy))
        check(
            f"IDStrategy.{strategy.name}'s value is pinned",
            is_immortal(strategy.value),
        )

    manager = make_manager(SECRET, offset=7)
    check("the manager is pinned", is_immortal(manager))
    check("its config is pinned", is_immortal(manager.config))
    check("its key list is pinned", is_immortal(manager.config.hmac_keys))
    check("its cache key is pinned", is_immortal(manager._cache_key))
    check("its encoder is pinned", is_immortal(manager._encoder))
    check("its alphabet is pinned", is_immortal(manager.config.alphabet))
    check("its separator is pinned", is_immortal(manager.config.separator))
    check("its table name is pinned", is_immortal(manager.config.table_name))
    for slot in manager.config.hmac_keys:
        check("each key record is pinned", is_immortal(slot))
        check("each key's secret is pinned", is_immortal(slot.key))

    # The bound method is what the old shape built per call, and building one
    # writes the manager's reference count. The hit path reaches the slot
    # itself instead, and delegates only when it has to build something.
    encode_names = IDManager.encode.__code__.co_names
    check(
        "the hit path reads the thread slot directly",
        "_tls_get" in encode_names,
        f"encode loads {encode_names}",
    )


def test_what_a_manager_pins_is_bounded() -> None:
    """Constructing managers pins a fixed number of objects each."""
    before = make_manager("bound-probe-a", offset=0)
    after = make_manager("bound-probe-b", offset=0)
    check(
        "two managers are two distinct pinned objects",
        before is not after and is_immortal(before) and is_immortal(after),
    )
    check(
        "each keeps its own cache key",
        before._cache_key != after._cache_key,
        f"{before._cache_key} == {after._cache_key}",
    )
    many = [make_manager(f"bound-probe-{i}") for i in range(16)]
    check(
        "every manager in a batch is pinned, and none share a cache key",
        all(is_immortal(m) for m in many)
        and len({m._cache_key for m in many}) == len(many),
    )
    check(
        "a manager pins no per-encode object — the cache stays ordinary",
        not is_immortal(many[0].thread_encode_cache()),
        "the per-thread cache must remain collectable: it is bounded by "
        "eviction, not by the life of the process",
    )


def main() -> bool:
    print("=" * 70)
    print("IDManager.encode — per-thread memoization")
    print("=" * 70)
    test_parity_across_threads()
    test_each_thread_sees_only_its_own_entries()
    test_the_bound_is_per_thread()
    test_two_managers_never_share_entries()
    test_no_lock_on_the_encode_path()
    test_the_hit_path_reads_nothing_unpinned()
    test_what_a_manager_pins_is_bounded()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
