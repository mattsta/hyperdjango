"""Values built once from immutable rows, kept for the life of the process.

Some objects a request needs are expensive to build and are derived entirely
from rows that never change after the transaction that wrote them commits: an
append-only rate card and its price rows, a weekly window and its spans, a
predicate. Rebuilding such an object on every request repeats the same
validation for the same answer. Keyed by the database it was read from and
the immutable id of the row it was built from, the built object is correct for
as long as the process lives — no TTL, no version counter and no
invalidation, because nothing it was built from can change.

:class:`BuildOnceCache` is that map, with five properties the request path
and the operator depend on:

* **Entries belong to a database.** Row id 7 in one database and row id 7 in
  another are two rows, and a process can read several databases: a
  ``using()`` call, a router, a ``Meta.database`` binding, a tenant database,
  a test with two isolated databases. So a cache holds one *shelf* per
  database, named by the identity the platform already asks each database's
  server for (:meth:`~hyperdjango.database.Database.cache_source_now`: the
  cluster, the database, the schemas its search path reaches, the role and
  whether it is a standby — never the URL, so two handles to one database
  share a shelf and two databases never do). :meth:`BuildOnceCache.on` names
  the shelf of a ``Database``; a value is read and stored there.
* **Reads take no lock.** :meth:`BuildOnceShelf.get` is one dict lookup on a
  dict that is only ever added to. On the free-threaded build a dict read does
  not take the dict's lock, and a stored value is never replaced or removed,
  so a reader sees either nothing (and builds) or the one value stored for
  that key. Resolving the shelf is one attribute read and one more such
  lookup, done once per request by a caller that reads many keys.
* **Bounded by refusing, never by evicting.** The cache holds at most
  ``capacity`` entries across all its shelves. A store past the cap is
  refused: the caller gets its freshly built value back and the next request
  builds again, which is correct and only slower, and
  :attr:`BuildOnceStats.overflowed` counts it. Because an entry is never
  evicted, every stored entry lives exactly as long as the process — which is
  what makes it legal to pin (:mod:`hyperdjango.immortal`, rule 2: never pin
  an entry a cache may evict). Stored keys and values are pinned WITH the
  immutable graph they are built from
  (:func:`~hyperdjango.immortal.pin_frozen_value`: every frozen dataclass
  field, tuple member and scalar reached), so a reader's lookup, the
  reference it takes on the value and every read it makes THROUGH the value —
  a price list's entries, a window's ranges — write no reference count every
  thread shares.
* **First build wins, so identity is stable.** Two requests that miss the same
  key at once may both build; the store is under a lock and keeps the first,
  and ``put`` returns the value that is in the cache. Every caller from then
  on gets the same object — a caller may hold on to it, compare it by
  identity, or hang derived state off it.
* **Every cache is named and seen.** A cache's ``name`` is its identity in
  the process: a second cache under a name already declared is refused, so an
  overflow is attributable to exactly one declaration. Hits and misses are
  counted in ``hyperdjango_buildonce_lookups_total{cache, result}`` (a native
  sharded counter; one branch when telemetry is off), and the drain worker's
  sampler publishes ``hyperdjango_buildonce_entries``, ``…_capacity`` and
  ``…_overflowed`` per cache. ``hyper doctor`` warns (``perf/buildonce``)
  when a running server reports a cache that has refused a store.

Which database. ``on(db)`` takes the ``Database`` the rows were read from.
``None`` is the database a query without ``using()`` or a router reads — the
connection manager's ``"default"``, else the process default — so a caller
that reads through the default database names nothing, and a caller whose
queries take a ``db`` passes the same ``db`` to the cache. A primary and its
standby are two shelves (the standby's result identity differs), which costs
one extra build per key and never hands a primary reader a value built from a
standby's view, matching the query-result cache. A pool that is not open
cannot be named, and ``on`` refuses it rather than guess.

Why never-evict, and what it asks of the owner. A pinned object is immortal:
its reference count never reaches zero, so it is never freed. Removing a
pinned value from the map would not return its memory — eviction of a pinned
entry is a leak with extra steps, and a generation scheme that retires a
whole map at a time would leak one generation per retirement. The only way to
free what a cache held is to not pin it, and an unpinned shared value is read
through a contended reference count (rule 6: 0.46x of the machine's control
where the pinned read scales at 6x) — which is the cost the cache exists to
remove. So the capacity IS the memory bound of the cache for the life of the
process, and the owner must do two things with it:

* declare a capacity sized for the set of keys that stay LIVE — the offers
  on sale, not every offer ever loaded, in every database the process serves
  them from — and treat a non-zero ``overflowed`` as a sizing defect (the
  metric and the doctor say which cache);
* admit only values that stay live: a value built from a row that has stopped
  being served (a closed offer, a superseded card) is built and used without
  ``put``, because it would hold a slot, forever, that a live key needs.

What may be cached: only a value that is a pure function of rows the
database will never change once they are visible — ``Meta.append_only`` rows
written in one transaction with everything the value reads. A value built from
a row that can be updated is not immutable, and this cache would serve its
stale form for the life of the process.

Usage:
    _WINDOWS: BuildOnceCache[int, WeeklyWindow] = BuildOnceCache("windows", 1024)

    shelf = _WINDOWS.on(db)  # the Database the rows are read from; None: default
    window = shelf.get(window_id)
    if window is None:
        window = shelf.put(window_id, build_window(rows))
"""

import re
import threading
from dataclasses import dataclass, field

from hyperdjango.database import CacheSource, Database, get_db
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal, pin_class, pin_frozen_value
from hyperdjango.multi_db import get_connections
from hyperdjango.telemetry.metrics import CounterVec, GaugeVec, register_sampler

#: A cache name is a Prometheus label value and an operator's handle: lowercase,
#: dotted by owner (``marketplace.offer_cards``), bounded.
_NAME = immortal(re.compile(r"[a-z][a-z0-9_.]{0,63}\Z"))

_caches: Registry[str, BuildOnceCache] = Registry(
    subject="build-once cache", call="BuildOnceCache"
)

_lookups_total = CounterVec(
    "hyperdjango_buildonce_lookups_total",
    "BuildOnceCache lookups by cache and result (hit: the built value was "
    "stored; miss: the caller builds). Cache names are declared in code, so "
    "the label set is bounded by the application",
    label_names=("cache", "result"),
)
_entries = GaugeVec(
    "hyperdjango_buildonce_entries",
    "Values a BuildOnceCache holds across its databases (never evicted: they "
    "live for the process)",
    label_names=("cache",),
)
_capacity = GaugeVec(
    "hyperdjango_buildonce_capacity",
    "The entry cap a BuildOnceCache declared",
    label_names=("cache",),
)
_overflowed = GaugeVec(
    "hyperdjango_buildonce_overflowed",
    "Stores a BuildOnceCache refused because it was full since the process "
    "started; above zero, every miss for a key past the cap rebuilds on every "
    "request — size the cache for its live set",
    label_names=("cache",),
)


@dataclass(frozen=True, slots=True)
class BuildOnceStats:
    """How full a cache is and how often a store was refused for the cap.

    ``size`` counts the entries of every database's shelf together (the cap is
    one bound for the cache); ``databases`` is how many shelves it holds.
    """

    name: str
    size: int
    capacity: int
    overflowed: int
    databases: int


def _default_database() -> Database:
    """The database a query without ``using()`` or a router reads.

    The one a queryset of an unrouted model resolves to: the installed
    connection manager's ``"default"`` when it has one, else the process
    default (:func:`~hyperdjango.database.get_db`).
    """
    configured = get_connections().get("default")
    return get_db() if configured is None else configured


@dataclass(slots=True, eq=False)
class BuildOnceShelf[K, V]:
    """One database's entries of a :class:`BuildOnceCache`.

    Got from :meth:`BuildOnceCache.on` (by ``Database``) or
    :meth:`BuildOnceCache.shelf` (by :class:`~hyperdjango.database.CacheSource`),
    and the same object for the life of the process, so a caller that reads
    many keys from one database resolves the database once and reads the
    shelf: :meth:`get` is the one lock-free dict lookup the module docstring
    describes. Stores go through the cache, which owns the lock, the cap and
    the refused-store count every shelf shares.
    """

    cache: BuildOnceCache[K, V]
    source: CacheSource
    _entries: dict[K, V] = field(init=False, repr=False)
    _hit: tuple[str, str] = field(init=False, repr=False)
    _miss: tuple[str, str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # Only ever added to, and the one dict for the life of the shelf, so
        # it is pinned with the shelf: a read of it is not a shared refcount.
        self._entries = immortal({})
        self._hit = self.cache._hit
        self._miss = self.cache._miss
        # Held in the cache's shelf table for the life of the process, and
        # read by every lookup: pinned (rule 1).
        immortal(self)

    def get(self, key: K) -> V | None:
        """The value stored for ``key`` in this database, or ``None``.

        Takes no lock."""
        found = self._entries.get(key)
        _lookups_total.inc_tuple(self._miss if found is None else self._hit)
        return found

    def put(self, key: K, value: V) -> V:
        """Store ``value`` for ``key`` in this database unless one is stored.

        Returns the value already stored when another caller got there first
        (so every caller shares one object), ``value`` itself once stored, and
        ``value`` uncached when the cache is full.
        """
        return self.cache._store(self._entries, key, value)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: K) -> bool:
        return key in self._entries


pin_class(BuildOnceShelf)


@dataclass(slots=True, eq=False)
class BuildOnceCache[K, V]:
    """A capacity-bounded, never-evicting map of built values, by database
    and immutable key.

    ``V`` is never ``None``: a lookup answers ``None`` for a key with no value.
    ``name`` is the cache's identity in the process — a second cache under a
    declared name is refused. Entries are kept per database; :meth:`on` names
    one database's :class:`BuildOnceShelf`. See the module docstring for which
    database, when a value may be cached, why reads take no lock, and how to
    size it.
    """

    name: str
    capacity: int
    _shelves: dict[str, BuildOnceShelf[K, V]] = field(init=False, repr=False)
    _lock: threading.Lock = field(init=False, repr=False)
    _size: int = field(init=False, default=0)
    _overflowed: int = field(init=False, default=0)
    _hit: tuple[str, str] = field(init=False, repr=False)
    _miss: tuple[str, str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError(
                f"BuildOnceCache name must be lowercase letters, digits, '_' "
                f"and '.', starting with a letter, at most 64 chars; got "
                f"{self.name!r}"
            )
        if self.capacity < 1:
            raise ValueError(
                f"BuildOnceCache {self.name!r}: capacity must be >= 1, got "
                f"{self.capacity!r}"
            )
        # Shelf by source tag: only ever added to (one per database the
        # process builds from) and read by every lookup that names a
        # database, so pinned for the reason each shelf's table is.
        self._shelves = immortal({})
        self._lock = threading.Lock()
        # The label tuples every lookup passes, built once; the name inside
        # them is pinned too, since pinning a tuple leaves its members
        # ordinary (rule 6).
        immortal(self.name)
        self._hit = immortal((self.name, "hit"))
        self._miss = immortal((self.name, "miss"))
        _caches.register(self.name, self)
        # Registered by name for the life of the process, so the cache itself
        # is process-lifetime: pinned, or every thread's lookup writes one
        # shared reference count on it (rule 1).
        immortal(self)

    def shelf(self, source: CacheSource) -> BuildOnceShelf[K, V]:
        """The entries of the database ``source`` names, made on first ask.

        ``source`` is what the platform knows a database by
        (:meth:`~hyperdjango.database.Database.cache_source_now`): two handles
        to one database share a source, two databases never do.
        """
        found = self._shelves.get(source.tag)
        if found is not None:
            return found
        with self._lock:
            found = self._shelves.get(source.tag)
            if found is None:
                found = BuildOnceShelf(self, source)
                self._shelves[immortal(source.tag)] = found
            return found

    def on(self, db: Database | None = None) -> BuildOnceShelf[K, V]:
        """The entries of ``db``, the database the rows are read from.

        ``None`` is the database a query without ``using()`` or a router
        reads (the connection manager's ``"default"``, else the process
        default). A caller whose rows come through ``using(db)``, a router or
        a ``Meta.database`` binding passes that ``Database``. Once a database
        has been named it is one attribute read; the first ask of a pool asks
        its server (``cache_source_now``). Raises when the database cannot be
        named — its pool is not open — because a value that cannot say which
        database it was built from must not be shared.
        """
        database = _default_database() if db is None else db
        source = database.cache_source
        if source is None:
            source = database.cache_source_now()
            if source is None:
                raise RuntimeError(
                    f"BuildOnceCache {self.name!r}: the database's pool is not "
                    f"open, so which database a value is built from cannot be "
                    f"named; connect() it before reading through the cache"
                )
        return self.shelf(source)

    def get(self, key: K, db: Database | None = None) -> V | None:
        """The value stored for ``key`` in ``db`` (see :meth:`on`), or None.

        Takes no lock. A caller reading many keys names the database once,
        ``shelf = cache.on(db)``, and reads the shelf."""
        return self.on(db).get(key)

    def put(self, key: K, value: V, db: Database | None = None) -> V:
        """Store ``value`` for ``key`` in ``db`` (see :meth:`on`) unless one is
        stored; the value in force (see :meth:`BuildOnceShelf.put`)."""
        return self._store(self.on(db)._entries, key, value)

    def _store(self, entries: dict[K, V], key: K, value: V) -> V:
        """First-wins store into one shelf's table, under the cache's cap."""
        with self._lock:
            found = entries.get(key)
            if found is not None:
                return found
            if self._size >= self.capacity:
                self._overflowed += 1
                return value
            # Never evicted, so both live for the process: pinned (see the
            # module docstring and hyperdjango.immortal rule 2). The value is
            # pinned with the immutable graph it is built from, because a
            # reader reads THROUGH it (hyperdjango.immortal.pin_frozen_value).
            pin_frozen_value(key)
            pin_frozen_value(value)
            entries[immortal(key)] = immortal(value)
            self._size += 1
            return value

    def __len__(self) -> int:
        """Entries across every database's shelf."""
        return self._size

    def stats(self) -> BuildOnceStats:
        """A snapshot of the cache's size, capacity and refused stores."""
        with self._lock:
            return BuildOnceStats(
                self.name,
                self._size,
                self.capacity,
                self._overflowed,
                len(self._shelves),
            )


pin_class(BuildOnceCache)


pin_class(BuildOnceShelf)
pin_class(BuildOnceCache)


def build_once_stats() -> tuple[BuildOnceStats, ...]:
    """Every declared cache's stats, by name."""
    caches = _caches.snapshot()
    return tuple(caches[name].stats() for name in sorted(caches))


def _sample_build_once() -> None:
    """Publish every cache's size, capacity and refused stores (drain tick)."""
    for stats in build_once_stats():
        labels = (stats.name,)
        _entries.set_tuple(labels, stats.size)
        _capacity.set_tuple(labels, stats.capacity)
        _overflowed.set_tuple(labels, stats.overflowed)


register_sampler(_sample_build_once)
