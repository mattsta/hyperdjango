"""The installed caches answer a repeat read from the thread's own store, and never an old value.

# hyper-test: unit

Run: uv run hyper-test cache_store_thread_front

What was wrong
--------------
A hit on the process's ``LocMemCache`` read one map every request thread
shares. The free-threaded dict, handed a key that is equal to the stored one
but not the same object (a key built per request always is), takes a reference
on the STORED key before it compares it, and hands the stored entry back with a
reference taken on it; every thread reading that key writes both counts, and
both objects are evictable, so pinning cannot remove them. The shared hit read
15-20 % of the machine's control at 24 threads while the identical lookups in
a dictionary the reading thread owns read above 100 %. The query cache paid the
same on its result store, and in front of it ``LocalTableVersions.read`` took
the authority's mutex on every cached query to build the key, and built its
``VersionSnapshot`` through the constructor a frozen dataclass generates, which
held the read at 7-13 %.

What changed
------------
An installed backend keeps, per thread, a front of that thread's own answers
(its own key strings, its own records, its own copy of the expiry) reached
through a native thread slot; an installed version authority keeps, per thread,
a view of the versions it has read. Writers keep one invariant under the lock
they already take: a key is in a thread's front (a table in its view) only
while the shared store holds exactly what the record was copied from — every
replace, delete, in-place increment, clear, eviction, expiry sweep and bump
removes the key from every thread's front or view in the same critical
section, and a fill stores only if the store still holds what the lock-free
read found. Nothing but a thread's own fill ever ADDS to its front or view.

What this proves
----------------
* A repeat read on a thread is answered from that thread's front without
  reading the shared map, and what the front holds is the thread's own (key,
  record, expiry float), handing back the stored value itself.
* A write then a read never returns the old value on any thread: set over an
  existing key, delete, incr (which changes the entry in place), clear,
  eviction and TTL expiry each, with the key already in several threads' fronts.
* The fill race: a write landing between a thread's lock-free map read and its
  fill leaves the front empty for that key, so the next read on that thread
  returns the written value.
* Bounds: a thread's front never exceeds ``FRONT_MAX_ENTRIES`` records, and
  every record it holds names the entry the map holds for that key; the map
  still holds ``max_size``.
* The CLOCK bit stays honest: a key served only from fronts sets its entry's
  reference bit again within ``FRONT_REFRESH_HITS`` hits, so the eviction hand
  passes over it and takes a colder key.
* A backend or authority that was never installed keeps no front or view.
* Table versions: a bump or a generation bump that has returned is seen by the
  next read on every thread; a bump forced between the two lookups of one read
  yields the post-bump pair, never an old generation with a new version or the
  reverse; a multi-table read with a bump forced mid-read returns exactly the
  pre-bump or exactly the post-bump set.
* The query cache end to end: a thread's cached query key changes after an
  invalidation made on another thread, and its hit is then a miss.

Every interleaving is forced by the test (a hook inside a dict lookup, or a
step run on a named worker thread); nothing waits on a clock.

Measured peak RSS: well under the runner's first sample (0.0 in the run JSON);
one interpreter, four worker threads, a few thousand small records.
"""

import asyncio
import contextvars
import queue
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hyperdjango.cache as cache_module  # noqa: E402
import hyperdjango.query_cache as qc_module  # noqa: E402
from hyperdjango.cache import (  # noqa: E402
    FRONT_MAX_ENTRIES,
    FRONT_REFRESH_HITS,
    LocMemCache,
    make_cache_key,
)
from hyperdjango.native import _tls_get  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    LocalTableVersions,
    VersionSnapshot,
    configure_query_cache,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402

_MISS = "<miss>"


@dataclass(slots=True)
class _Clock:
    """A clock the test advances, so TTL is proved without waiting."""

    now: float = 1_000.0

    def __call__(self) -> float:
        return self.now


@dataclass(slots=True)
class _Worker:
    """A thread that runs the steps it is handed, one at a time, in order.

    Threads live for the run, as serving threads live for the serve, so each
    keeps its front and its version view between steps.
    """

    name: str
    inbox: queue.Queue[Callable[[], JSONValue] | None] = field(
        default_factory=queue.Queue
    )
    outbox: queue.Queue[tuple[bool, JSONValue | BaseException]] = field(
        default_factory=queue.Queue
    )
    thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self._loop,
            name=self.name,
            daemon=True,
            context=contextvars.Context(),
        )
        self.thread.start()

    def _loop(self) -> None:
        while True:
            step = self.inbox.get()
            if step is None:
                return
            try:
                self.outbox.put((True, step()))
            # blind-except: the step's exception is carried to the main thread and re-raised there.
            except BaseException as exc:  # noqa: BLE001
                self.outbox.put((False, exc))

    def run(self, step: Callable[[], JSONValue]) -> JSONValue:
        self.inbox.put(step)
        ok, result = self.outbox.get()
        if not ok:
            raise result
        return result

    def stop(self) -> None:
        self.inbox.put(None)
        if self.thread is not None:
            self.thread.join()


class _CountingMap(dict[str, cache_module._CacheEntry]):
    """The backend's map, counting ``get`` calls and able to run one hook.

    ``hook`` runs once, right after the lookup it follows has found its entry
    and before the caller sees it: the window between a thread's lock-free
    read and its fill.
    """

    __slots__ = ("gets", "hook")

    def __init__(self) -> None:
        super().__init__()
        self.gets = 0
        self.hook: Callable[[], None] | None = None

    def get(self, key, default=None):  # noqa: ANN001, ANN201 — dict's own signature
        self.gets += 1
        found = super().get(key, default)
        hook = self.hook
        if hook is not None:
            self.hook = None
            hook()
        return found


class _HookedView(dict[str, int]):
    """A thread's version view that runs one hook on one lookup."""

    __slots__ = ("hook", "on_key")

    def __init__(self, source: dict[str, int], on_key: str, hook: Callable[[], None]):
        super().__init__(source)
        self.on_key = on_key
        self.hook: Callable[[], None] | None = hook

    def get(self, key, default=None):  # noqa: ANN001, ANN201 — dict's own signature
        hook = self.hook
        if hook is not None and key == self.on_key:
            self.hook = None
            hook()
        return super().get(key, default)


def _installed(max_size: int = 64, clock: _Clock | None = None) -> LocMemCache:
    backend = LocMemCache(max_size=max_size, clock=clock or _Clock())
    backend._cache = _CountingMap()
    backend.pin_process_lifetime()
    return backend


def _front(backend: LocMemCache) -> dict[str, cache_module._FrontEntry] | None:
    fronts = _tls_get(cache_module._FRONT_SLOT)
    if fronts is None:
        return None
    return fronts.get(backend)


def _read(backend: LocMemCache, key: str) -> Callable[[], JSONValue]:
    return lambda: backend.get(key, _MISS)


def _drive(coro):  # noqa: ANN001, ANN201 — any coroutine that never suspends
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise RuntimeError("the coroutine suspended")


def test_front_hit(workers: list[_Worker]) -> None:
    backend = _installed()
    backend.set("k", {"v": 1})
    value = backend._cache[make_cache_key("k")].value
    worker = workers[0]
    first = worker.run(_read(backend, "k"))
    gets_after_first = backend._cache.gets
    second = worker.run(_read(backend, "k"))
    check("front: a first read returns the stored value itself", first is value)
    check("front: a repeat read returns the stored value itself", second is value)
    check(
        "front: a repeat read on the thread does not read the shared map",
        backend._cache.gets == gets_after_first,
        f"gets {gets_after_first} -> {backend._cache.gets}",
    )

    def inspect() -> JSONValue:
        front = _front(backend)
        full_key = make_cache_key("k")
        record = front[full_key] if front is not None else None
        shared = backend._cache[full_key]
        stored_key = next(k for k in front if k == full_key) if front else None
        return [
            record is not None,
            record is not None and record.expires_unix is not shared.expires_unix,
            record is not None and record.shared is shared,
            stored_key is not None
            and stored_key
            is not next(k for k in dict.keys(backend._cache) if k == full_key),
        ]

    present, own_float, names_entry, own_key = worker.run(inspect)
    check("front: the thread holds a record for the key", present)
    check("front: the record's expiry is the thread's own float", own_float)
    check("front: the record names the map's entry", names_entry)
    check("front: the front's key is not the map's key object", own_key)
    check(
        "front: the main thread, which never read, holds no record",
        _front(backend) is None,
    )


def test_writes_reach_every_thread(workers: list[_Worker]) -> None:
    clock = _Clock()
    backend = _installed(clock=clock)

    def everyone_reads(key: str) -> list[JSONValue]:
        return [w.run(_read(backend, key)) for w in workers]

    backend.set("s", "old")
    everyone_reads("s")
    everyone_reads("s")
    backend.set("s", "new")
    check(
        "set over a key: every thread reads the new value",
        everyone_reads("s") == ["new"] * len(workers),
    )

    backend.set("d", "here")
    everyone_reads("d")
    backend.delete("d")
    check(
        "delete: every thread reads a miss",
        everyone_reads("d") == [_MISS] * len(workers),
    )

    backend.set("n", 5)
    everyone_reads("n")
    backend.incr("n", 2)
    check(
        "incr in place: every thread reads the new count",
        everyone_reads("n") == [7] * len(workers),
    )
    backend.set("n", "text")
    everyone_reads("n")
    backend.incr("n")
    check(
        "incr over a non-int: every thread reads the restart",
        everyone_reads("n") == [1] * len(workers),
    )

    backend.set("c", "kept")
    everyone_reads("c")
    backend.clear()
    check(
        "clear: every thread reads a miss",
        everyone_reads("c") == [_MISS] * len(workers),
    )
    check(
        "clear: every thread's front for the backend is empty",
        all(len(front) == 0 for front in backend._fronts),
    )

    backend.set("t", "short", ttl=10)
    everyone_reads("t")
    everyone_reads("t")
    clock.now += 11
    check(
        "ttl: past the expiry every thread reads a miss",
        everyone_reads("t") == [_MISS] * len(workers),
    )
    check(
        "ttl: an expired record leaves the reading thread's front",
        all(make_cache_key("t") not in front for front in backend._fronts),
    )


def test_eviction_drops_fronts(workers: list[_Worker]) -> None:
    backend = _installed(max_size=4)
    for key in ("a", "b", "c", "d"):
        backend.set(key, key.upper())
    for worker in workers:
        for key in ("a", "b", "c", "d"):
            worker.run(_read(backend, key))
    # Every entry was read, so the hand makes a full revolution and takes the
    # oldest, "a".
    backend.set("e", "E")
    check("eviction: the map keeps max_size", len(backend._cache) == 4)
    check(
        "eviction: the evicted key reads a miss on every thread",
        [w.run(_read(backend, "a")) for w in workers] == [_MISS] * len(workers),
    )
    check(
        "eviction: has() and get() agree on every thread",
        all(w.run(lambda: backend.has("a")) is False for w in workers),
    )
    consistent = all(
        full_key in backend._cache and record.shared is backend._cache[full_key]
        for front in backend._fronts
        for full_key, record in list(front.items())
    )
    check("bounds: every front record names the entry the map holds", consistent)


def test_fill_race(workers: list[_Worker]) -> None:
    backend = _installed()
    backend.set("r", "v1")
    writer = workers[1]

    def write_between() -> None:
        # Another thread's write, landing after the reader's lock-free lookup
        # and before its fill takes the lock.
        writer.run(lambda: backend.set("r", "v2"))

    backend._cache.hook = write_between
    reader = workers[0]
    first = reader.run(_read(backend, "r"))
    second = reader.run(_read(backend, "r"))
    check("fill race: the racing read returns what it found (v1)", first == "v1")
    check(
        "fill race: the next read on that thread returns v2",
        second == "v2",
        repr(second),
    )
    held = reader.run(lambda: make_cache_key("r") in (_front(backend) or {}))
    check("fill race: the thread's front holds the key again after a clean read", held)


def test_front_bound(workers: list[_Worker]) -> None:
    backend = _installed(max_size=FRONT_MAX_ENTRIES * 2)
    count = FRONT_MAX_ENTRIES + 10
    for n in range(count):
        backend.set(f"b{n}", n)
    worker = workers[2]

    def read_all() -> JSONValue:
        return [backend.get(f"b{n}", _MISS) for n in range(count)]

    values = worker.run(read_all)
    check("front bound: every key read returns its value", values == list(range(count)))
    size, oldest_gone, newest_there = worker.run(
        lambda: [
            len(_front(backend)),
            make_cache_key("b0") not in _front(backend),
            make_cache_key(f"b{count - 1}") in _front(backend),
        ]
    )
    check(
        "front bound: a thread's front holds at most FRONT_MAX_ENTRIES",
        size == FRONT_MAX_ENTRIES,
        str(size),
    )
    check("front bound: the thread's oldest answer was the one dropped", oldest_gone)
    check("front bound: the newest answer is held", newest_there)
    check(
        "front bound: a dropped answer still reads through the map",
        worker.run(_read(backend, "b0")) == 0,
    )


def test_clock_bit_refresh(workers: list[_Worker]) -> None:
    backend = _installed(max_size=3)
    backend.set("hot", "H")
    backend.set("x", "X")
    backend.set("y", "Y")
    worker = workers[3]
    worker.run(_read(backend, "hot"))
    # A revolution of the hand cleared every bit; from here "hot" is read only
    # from the thread's front.
    for entry in backend._cache.values():
        entry.referenced = False
    for _ in range(FRONT_REFRESH_HITS + 1):
        worker.run(_read(backend, "hot"))
    check(
        "clock: front hits set the entry's reference bit again",
        backend._cache[make_cache_key("hot")].referenced,
    )
    backend.set("z", "Z")
    check(
        "clock: the hot key survives the next eviction",
        worker.run(_read(backend, "hot")) == "H",
    )
    check("clock: a colder key was taken instead", backend.get("x", _MISS) == _MISS)


def test_uninstalled_has_no_front(workers: list[_Worker]) -> None:
    backend = LocMemCache(max_size=8)
    backend.set("u", 1)
    worker = workers[0]
    worker.run(_read(backend, "u"))
    worker.run(_read(backend, "u"))
    check(
        "uninstalled backend: no thread keeps a front for it",
        worker.run(lambda: _front(backend) is None),
    )
    check("uninstalled backend: no front is registered", backend._fronts == [])
    authority = LocalTableVersions()
    worker.run(lambda: _drive(authority.read(("t",))))
    views = worker.run(lambda: _tls_get(qc_module._VERSION_VIEW_SLOT))
    check(
        "uninstalled authority: no thread keeps a view of it",
        views is None or authority not in views,
    )


def _installed_authority() -> LocalTableVersions:
    authority = LocalTableVersions()
    authority.pin_process_lifetime()
    return authority


def _pair(
    authority: LocalTableVersions, tables: tuple[str, ...]
) -> Callable[[], JSONValue]:
    def read() -> JSONValue:
        snapshot: VersionSnapshot = _drive(authority.read(tables))
        return [snapshot.generation, [snapshot.versions[t] for t in tables]]

    return read


def test_versions_after_bump(workers: list[_Worker]) -> None:
    authority = _installed_authority()
    for worker in workers:
        worker.run(_pair(authority, ("a", "b")))
    _drive(authority.bump(("a",)))
    check(
        "versions: a returned bump is read by every thread",
        [w.run(_pair(authority, ("a", "b"))) for w in workers]
        == [[0, [1, 0]]] * len(workers),
    )
    _drive(authority.bump_generation())
    check(
        "versions: a returned generation bump is read by every thread",
        [w.run(_pair(authority, ("a", "b"))) for w in workers]
        == [[1, [0, 0]]] * len(workers),
    )
    for _ in range(300):
        _drive(authority.bump(("a",)))
    check(
        "versions: past the small ints every thread reads the current number",
        [w.run(_pair(authority, ("a",))) for w in workers]
        == [[1, [300]]] * len(workers),
    )


def _hook_view(
    authority: LocalTableVersions, on_key: str, hook: Callable[[], None]
) -> Callable[[], JSONValue]:
    """Replace this thread's view of the no-database domain with one that runs
    ``hook`` on one lookup.

    A view maps each version domain to its table map; the reads under test
    name no database, so the map they read is the one under ``""``.
    """

    def install() -> JSONValue:
        views = _tls_get(qc_module._VERSION_VIEW_SLOT)
        view = views[authority]
        with authority._lock:
            view[""] = _HookedView(view[""], on_key, hook)
        return None

    return install


def test_versions_forced_interleave(workers: list[_Worker]) -> None:
    worker = workers[0]
    other = workers[1]

    # A generation bump between the generation lookup and the table lookup.
    authority = _installed_authority()
    _drive(authority.bump(("t",)))
    worker.run(_pair(authority, ("t",)))
    worker.run(
        _hook_view(
            authority,
            "t",
            lambda: other.run(lambda: _drive(authority.bump_generation())),
        )
    )
    check(
        "interleave: a generation bump mid-read yields the post-bump pair",
        worker.run(_pair(authority, ("t",))) == [1, [0]],
    )

    # A table bump between the generation lookup and the table lookup.
    authority = _installed_authority()
    worker.run(_pair(authority, ("t",)))
    worker.run(
        _hook_view(
            authority, "t", lambda: other.run(lambda: _drive(authority.bump(("t",))))
        )
    )
    check(
        "interleave: a table bump mid-read yields the post-bump version",
        worker.run(_pair(authority, ("t",))) == [0, [1]],
    )

    # A multi-table read with the FIRST table bumped while the second is looked
    # up: the answer is exactly one whole state, never a mix.
    authority = _installed_authority()
    worker.run(_pair(authority, ("a", "b")))
    worker.run(
        _hook_view(
            authority, "b", lambda: other.run(lambda: _drive(authority.bump(("a",))))
        )
    )
    result = worker.run(_pair(authority, ("a", "b")))
    check(
        "interleave: a multi-table read with a bump mid-read is one whole state",
        result in ([0, [0, 0]], [0, [1, 0]]),
        repr(result),
    )
    check(
        "interleave: the read after it sees the bump",
        worker.run(_pair(authority, ("a", "b"))) == [0, [1, 0]],
    )


def test_query_cache_end_to_end(workers: list[_Worker]) -> None:
    manager = configure_query_cache(backend=LocMemCache(max_size=64), default_ttl=300)
    sql = 'SELECT "id" FROM "items" WHERE "id" = $1'
    rows = [{"id": 1}]
    worker = workers[2]

    def hit() -> JSONValue:
        loop = asyncio.new_event_loop()
        try:
            key = loop.run_until_complete(manager.make_key("items", sql, (1,)))
            return [key, loop.run_until_complete(manager.get(key))]
        finally:
            loop.close()

    key, first = worker.run(hit)
    _drive(manager.set(key, rows))
    key_again, second = worker.run(hit)
    check("query cache: the thread's key is stable before a write", key_again == key)
    check("query cache: the thread hits the stored result", second is rows)
    other = workers[3]
    other.run(lambda: asyncio.run(manager.invalidate_table("items")))
    key_after, third = worker.run(hit)
    check(
        "query cache: an invalidation on another thread changes the key",
        key_after != key,
    )
    check("query cache: the old result is not returned after it", third is None)


def main() -> bool:
    workers = [_Worker(name=f"front-{n}") for n in range(4)]
    for worker in workers:
        worker.start()
    try:
        test_front_hit(workers)
        test_writes_reach_every_thread(workers)
        test_eviction_drops_fronts(workers)
        test_fill_race(workers)
        test_front_bound(workers)
        test_clock_bit_refresh(workers)
        test_uninstalled_has_no_front(workers)
        test_versions_after_bump(workers)
        test_versions_forced_interleave(workers)
        test_query_cache_end_to_end(workers)
    finally:
        for worker in workers:
            worker.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
