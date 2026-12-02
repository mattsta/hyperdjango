"""The platform's one bounded map: a count or byte budget, FIFO or LRU.

Every in-process memo that must not grow without bound — a statement's kind
label, a public id's encoding, a static file's bytes, a compiled template, a
signing certificate, a dedupe key — keeps its entries here. What differs
between them is not the structure but WHO may touch it, so the structure comes
in one shape and three ways of holding it.

The structure: :class:`BoundedMap`
----------------------------------
An ``OrderedDict`` that enforces its own bound on every store:

* **count** (``capacity=``) — at most that many entries;
* **bytes** (``max_bytes=``) — the sizes the caller states with
  :meth:`BoundedMap.put` sum to at most that; an entry larger than the whole
  budget is not stored (it would evict everything else to hold one value);
* both at once, when a site needs both.

**Eviction order** (:class:`Eviction`) is the order entries leave in, oldest
first. ``FIFO``: by first store — re-storing a key replaces its value in
place, and a read changes nothing. ``LRU``: by last use — re-storing moves the
key to the newest end, and so does :meth:`BoundedMap.lookup`. A byte-budget
map re-stores at the newest end under either order, so a replaced entry is
never the one its own store evicts.

Reads are the inherited C methods — ``get``, ``[]``, ``in``, ``len`` — with no
recency and no Python frame: on a per-thread memo the hit path costs what a
dict lookup costs. ``lookup`` is the LRU read; it reorders, so it is a write.
Stores go through :meth:`BoundedMap.put` or ``m[key] = value`` (count maps
only — a byte map needs the size), and removals (``pop``, ``del``,
``popitem``, ``clear``) keep the byte total right. ``evictions`` counts what
the bound pushed out, and ``on_evict=`` is told each key it pushes out (a
store whose readers keep their own copies of its entries drops the key from
them there, so nothing outlives the bound).

**There is no third policy.** A memo that empties itself completely when it
fills throws its hottest entries away with its coldest, and every miss after
the clear pays at once; ``tests/test_bounded_maps_one_primitive.py`` refuses
that shape outside this module. A map that must START OVER — a board whose
absent key reads as "nothing there", which may not lose an entry between a
decision and the read it decided — is not evicting at all, and says so where
it clears.

**One writer at a time.** A ``BoundedMap`` takes no lock. Its compound
operations (check the bound, evict, store) must not interleave with another
writer's, or the bound can be overshot by one entry per racing writer and the
byte total can drift. One exception is allowed, on a count map: a ``clear``
from another thread (an owner's per-thread view torn down by an invalidation
pushed to every thread) may land between the owner's bound check and its
eviction, and the eviction then finds nothing to evict and the store goes
on. Concurrent READERS are safe: every single ``OrderedDict``
operation is atomic on the free-threaded build (``scripts/probe_shared_ordereddict.py``
races 24 threads through unlocked and lock-free-read shapes and finds the
linked list and the dict in step every time). What a builtin dict evicted with
``del d[next(iter(d))]`` does under the same race is the reason this module
exists: the fresh iterator raises ``RuntimeError: dictionary changed size during
iteration`` whenever another thread stored meanwhile, the eviction is lost, and
the map grows without bound (two million entries against a bound of sixteen in
that probe).

The three ways of holding it
----------------------------
* **Owned by one thread** — :class:`ThreadBoundedMap`. Each thread keeps its
  own ``BoundedMap`` in a native thread slot (:mod:`hyperdjango.threadstate`):
  no lock, no shared object on the hit path. For a memo whose value is a pure
  function of its key (a statement's kind label, a public id's encoding, a
  time-bucketed rendering): another thread computing the same answer once is
  cheaper than every thread queuing on one map (docs/performance-ramp.md rules
  2 and 14 — a shared map whose entries are evicted cannot be pinned into
  scaling). The bound is per thread. A site that keys several per-thread maps
  by an owner (one per manager, one per decorated function) keeps its own
  table of them in its own slot and holds a ``BoundedMap`` per owner.
* **Shared, behind its own lock** — :class:`LockedBoundedMap`. For a map whose
  bound is a property of the PROCESS, not of a thread: a byte budget on file
  contents, which twenty-four per-thread copies would multiply by twenty-four,
  or entries expensive enough that building them once matters more than the
  read. Stores always take the lock; reads take it when they must reorder
  (``LRU`` with ``lock_free_reads=False``) and never otherwise.
* **Shared, behind the caller's lock** — a bare ``BoundedMap`` inside a
  critical section the caller already holds for its own reasons (a ring
  buffer's lock that also covers its dedupe map; an engine lock that also
  guards a side table of modification times). The caller's lock is the one
  writer; lock-free readers stay safe.

``tests/test_bounded_maps_one_primitive.py`` holds ``hyperdjango/`` and
``services/`` to this: no ``popitem(last=False)``, ``move_to_end``,
``OrderedDict`` or front-of-dict eviction outside this module, except the
named second-chance policies that are a different algorithm.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.enums import Enum, StrEnum
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.threadstate import thread_slot

__all__ = [
    "BoundedMap",
    "Eviction",
    "LockedBoundedMap",
    "ThreadBoundedMap",
]


class Eviction(StrEnum):
    """Which entry a full map gives up first."""

    #: The entry stored first. A read never reorders; a re-store keeps its place.
    FIFO = "fifo"
    #: The entry used least recently. ``lookup`` and a re-store move a key to
    #: the newest end.
    LRU = "lru"


class _Missing(Enum):
    """``pop`` was given no default: a miss raises, as ``dict.pop`` does."""

    TOKEN = 0


_MISSING = _Missing.TOKEN

#: The base class's store and oldest-first pop, bound once: a store overrides
#: ``__setitem__`` and ``popitem``, so it reaches the storage through these.
#: Pinned: every store on every thread calls them.
_od_setitem = immortal(OrderedDict.__setitem__)
_od_popitem = immortal(OrderedDict.popitem)


def _checked_bound(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ValueError(f"BoundedMap {name} must be a positive int, got {value!r}")
    return value


class BoundedMap[K, V](OrderedDict[K, V]):
    """An ``OrderedDict`` that holds itself to a count and/or byte bound.

    Args:
        capacity: at most this many entries (None: no count bound).
        max_bytes: at most this many bytes, as stated per entry to
            :meth:`put` (None: no byte bound).
        eviction: :attr:`Eviction.FIFO` (default) or :attr:`Eviction.LRU`.
        on_evict: called with each key the bound pushes out, by the writer
            doing the store (None: nobody is told). Not called for a removal
            the caller asked for (``pop``, ``del``, ``popitem``, ``clear``).

    At least one bound is required: an unbounded map is a plain dict.

    One writer at a time (module docstring); readers are free.
    """

    # slots-required: a @dataclass cannot model an ``OrderedDict`` subclass.
    __slots__ = (
        "_capacity",
        "_evictions",
        "_lru",
        "_max_bytes",
        "_on_evict",
        "_sizes",
        "_total",
    )

    _capacity: int | None
    _max_bytes: int | None
    _lru: bool
    _sizes: dict[K, int] | None
    _total: int
    _evictions: int
    _on_evict: Callable[[K], None] | None

    def __init__(
        self,
        capacity: int | None = None,
        *,
        max_bytes: int | None = None,
        eviction: Eviction = Eviction.FIFO,
        on_evict: Callable[[K], None] | None = None,
    ) -> None:
        OrderedDict.__init__(self)
        self._capacity = _checked_bound("capacity", capacity)
        self._max_bytes = _checked_bound("max_bytes", max_bytes)
        if self._capacity is None and self._max_bytes is None:
            raise ValueError("BoundedMap needs a bound: capacity=, max_bytes= or both")
        self._lru = eviction is Eviction.LRU
        self._sizes = {} if self._max_bytes is not None else None
        self._total = 0
        self._evictions = 0
        self._on_evict = on_evict

    # ── reads ──────────────────────────────────────────────────────────────
    # get / [] / in / len are the inherited C methods: no recency, no frame.

    def lookup(self, key: K) -> V | None:
        """``get``, and on an LRU map a hit becomes the most recently used.

        A reorder is a write: call it as the map's one writer.
        """
        value = self.get(key)
        if value is not None and self._lru:
            self.move_to_end(key)
        return value

    @property
    def capacity(self) -> int | None:
        return self._capacity

    @property
    def max_bytes(self) -> int | None:
        return self._max_bytes

    @property
    def total_bytes(self) -> int:
        """The sizes of the entries held, as stated to :meth:`put`."""
        return self._total

    @property
    def evictions(self) -> int:
        """Entries the bound pushed out since construction (or the last
        :meth:`reset_evictions`)."""
        return self._evictions

    def reset_evictions(self) -> None:
        self._evictions = 0

    def set_capacity(self, capacity: int) -> None:
        """Move the count bound, evicting the oldest entries past a lower one.

        For a bound read from settings the first time the map is used rather
        than when it was built. A write: call it as the map's one writer.
        """
        self._capacity = _checked_bound("capacity", capacity)
        while len(self) > capacity and self._evict_oldest():
            pass

    # ── stores ─────────────────────────────────────────────────────────────

    def __setitem__(self, key: K, value: V) -> None:
        # The count-bounded store, inlined: on a memo this is every miss, and
        # a frame per miss measured 7 % of the single-thread miss path.
        if self._sizes is not None:
            raise TypeError(
                "a byte-budget BoundedMap stores through put(key, value, size)"
            )
        if key in self:
            if self._lru:
                self.move_to_end(key)
        else:
            capacity = self._capacity
            if capacity is not None and len(self) >= capacity:
                try:
                    evicted, _ = _od_popitem(self, False)
                except KeyError:
                    # Another thread cleared the map since the bound check
                    # (module docstring): nothing is left to evict.
                    pass
                else:
                    self._evictions += 1
                    on_evict = self._on_evict
                    if on_evict is not None:
                        on_evict(evicted)
        _od_setitem(self, key, value)

    def put(self, key: K, value: V, size: int = 0) -> bool:
        """Store ``value`` under ``key``, evicting to the bound.

        ``size`` is the entry's share of ``max_bytes`` (ignored without one).
        Returns False, storing nothing, when the entry alone exceeds the byte
        budget; an earlier entry for ``key`` is then removed, since the caller
        is replacing it.
        """
        sizes = self._sizes
        if sizes is not None and size > self._max_bytes:
            self.pop(key, None)
            return False
        self._store(key, value, size)
        return True

    def _store(self, key: K, value: V, size: int) -> None:
        sizes = self._sizes
        if key in self:
            if sizes is not None:
                self._total -= sizes[key]
                self.move_to_end(key)
            elif self._lru:
                self.move_to_end(key)
            _od_setitem(self, key, value)
        else:
            capacity = self._capacity
            if capacity is not None and len(self) >= capacity:
                self._evict_oldest()
            _od_setitem(self, key, value)

        if sizes is not None:
            sizes[key] = size
            self._total += size
            budget = self._max_bytes
            # The new entry is at the newest end and fits on its own (put
            # checked), so evicting from the oldest end never reaches it.
            while self._total > budget and self._evict_oldest():
                pass

    def _evict_oldest(self) -> bool:
        """Push out the oldest entry; False when there was none to push (a
        clear from another thread landed first)."""
        try:
            key, _ = _od_popitem(self, False)
        except KeyError:
            return False
        sizes = self._sizes
        if sizes is not None:
            self._total -= sizes.pop(key)
        self._evictions += 1
        on_evict = self._on_evict
        if on_evict is not None:
            on_evict(key)
        return True

    # ── removals: the byte total follows every one ─────────────────────────

    def pop(self, key: K, default: V | None | _Missing = _MISSING) -> V | None:
        # One OrderedDict operation, so a pop racing a clear from another
        # thread (a per-thread front invalidated under its owner's lock while
        # the owner drops an entry) finds the key or does not -- never a
        # KeyError between a check and the pop.
        value = OrderedDict.pop(self, key, _MISSING)
        if value is _MISSING:
            if default is _MISSING:
                raise KeyError(key)
            return default
        sizes = self._sizes
        if sizes is not None:
            self._total -= sizes.pop(key)
        return value

    def __delitem__(self, key: K) -> None:
        self.pop(key)

    def popitem(self, last: bool = True) -> tuple[K, V]:
        key, value = OrderedDict.popitem(self, last=last)
        sizes = self._sizes
        if sizes is not None:
            self._total -= sizes.pop(key)
        return key, value

    def clear(self) -> None:
        OrderedDict.clear(self)
        if self._sizes is not None:
            self._sizes.clear()
        self._total = 0


pin_class(BoundedMap)


@dataclass(slots=True, eq=False, init=False)
class LockedBoundedMap[K, V]:
    """A :class:`BoundedMap` the whole process shares, behind its own lock.

    Every store and removal takes the lock. A read takes it only when it must
    reorder — an ``LRU`` map whose reads mark recency — and with
    ``lock_free_reads=True`` reads never take it and never reorder (recency
    then follows stores alone, which is what a memo that is filled once and
    read for the life of the process wants).
    """

    _map: BoundedMap[K, V]
    _lock: threading.Lock
    _lock_free_reads: bool

    def __init__(
        self,
        capacity: int | None = None,
        *,
        max_bytes: int | None = None,
        eviction: Eviction = Eviction.LRU,
        lock_free_reads: bool = False,
    ) -> None:
        self._map = BoundedMap(capacity, max_bytes=max_bytes, eviction=eviction)
        self._lock = threading.Lock()
        self._lock_free_reads = lock_free_reads or eviction is Eviction.FIFO

    def get(self, key: K) -> V | None:
        storage = self._map
        if self._lock_free_reads:
            return storage.get(key)
        # An LRU read: the reorder is inlined so the critical section every
        # reader queues on holds two C calls and no Python frame.
        with self._lock:
            value = storage.get(key)
            if value is not None:
                storage.move_to_end(key)
            return value

    def put(self, key: K, value: V, size: int = 0) -> bool:
        with self._lock:
            return self._map.put(key, value, size)

    def pop(self, key: K, default: V | None = None) -> V | None:
        with self._lock:
            return self._map.pop(key, default)

    def pop_if(self, key: K, expected: V) -> bool:
        """Remove ``key`` only while it still holds ``expected`` (the very
        object), so a reader that found an entry stale cannot drop the fresh
        one another thread stored after it looked."""
        with self._lock:
            if self._map.get(key) is not expected:
                return False
            self._map.pop(key)
            return True

    def clear(self) -> None:
        with self._lock:
            self._map.clear()

    def __len__(self) -> int:
        return len(self._map)

    def __contains__(self, key: K) -> bool:
        return key in self._map

    def keys(self) -> list[K]:
        """The keys held now, oldest first (a copy)."""
        with self._lock:
            return list(self._map)

    def values(self) -> list[V]:
        """The values held now, oldest first (a copy)."""
        with self._lock:
            return list(self._map.values())

    @property
    def total_bytes(self) -> int:
        return self._map.total_bytes

    @property
    def evictions(self) -> int:
        return self._map.evictions

    def reset_evictions(self) -> None:
        with self._lock:
            self._map.reset_evictions()

    def set_capacity(self, capacity: int) -> None:
        """Move the count bound (see :meth:`BoundedMap.set_capacity`)."""
        with self._lock:
            self._map.set_capacity(capacity)

    def pin(self) -> LockedBoundedMap[K, V]:
        """Pin this map, its storage and its lock for the life of the process,
        and return it: for a map every request thread reaches
        (docs/performance-ramp.md rule 1). The ENTRIES stay ordinary — they
        are evicted.
        """
        immortal(self)
        immortal(self._map)
        immortal(self._lock)
        return self


pin_class(LockedBoundedMap)


@dataclass(slots=True, eq=False, init=False)
class ThreadBoundedMap[K, V]:
    """One :class:`BoundedMap` per thread, in a native thread slot.

    Build once, at module level (it allocates its slot by ``name``, and the
    slot registry refuses a second allocation of a name). The hit path a hot
    caller inlines is::

        memo = _tls_get(_MEMO.slot)
        if memo is not None:
            found = memo.get(key)
            if found is not None:
                return found
        else:
            memo = _MEMO.mine()

    and :meth:`get` is the same in one call for a caller that is not hot.
    Nothing on it is shared but this pinned descriptor; the bound is per
    thread. :meth:`sizes` reads every thread's current size, for diagnosis.
    """

    name: str
    slot: int
    _capacity: int | None
    _max_bytes: int | None
    _eviction: Eviction
    _maps: list[BoundedMap[K, V]] = field(default_factory=list)
    _registry_lock: threading.Lock = field(default_factory=threading.Lock)

    def __init__(
        self,
        name: str,
        capacity: int | None = None,
        *,
        max_bytes: int | None = None,
        eviction: Eviction = Eviction.FIFO,
    ) -> None:
        # Checked here so a bad bound fails at import, not on a thread's
        # first call.
        BoundedMap(capacity, max_bytes=max_bytes, eviction=eviction)
        self.name = name
        self.slot = thread_slot(name)
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._eviction = eviction
        self._maps = []
        self._registry_lock = threading.Lock()
        immortal(self)

    def mine(self) -> BoundedMap[K, V]:
        """The calling thread's map, created on its first use."""
        found: BoundedMap[K, V] | None = _tls_get(self.slot)
        if found is not None:
            return found
        made: BoundedMap[K, V] = BoundedMap(
            self._capacity, max_bytes=self._max_bytes, eviction=self._eviction
        )
        with self._registry_lock:
            self._maps.append(made)
        _tls_set(self.slot, made)
        return made

    def get(self, key: K) -> V | None:
        """The calling thread's entry for ``key`` (no recency)."""
        found: BoundedMap[K, V] | None = _tls_get(self.slot)
        if found is None:
            return None
        return found.get(key)

    def sizes(self) -> list[int]:
        """Every thread's current entry count, in the order threads arrived."""
        with self._registry_lock:
            maps = list(self._maps)
        return [len(m) for m in maps]


pin_class(ThreadBoundedMap)
