"""
Transparent query cache with write-through invalidation.

Provides automatic caching of QuerySet results with intelligent invalidation
when data changes. Uses the pluggable cache backends from cache.py.

Architecture:
- QueryCacheManager wraps any cache backend (LocMemCache/DatabaseCache/TwoTierCache)
- Cache keys are namespaced by table name (and a global generation) for
  targeted invalidation
- Invalidation is version-based (O(1), no key scanning):
  1. Table-level: any write to a table bumps its version, missing all cached
     queries for that table
  2. Row-level: a specific PK change is tracked separately for stats but, under
     version-based caching, still maps to a table-version bump (individual
     version-keyed entries can't be selectively removed)
  3. Global: invalidate_all() bumps a generation counter AND clears the backend
- FK dependency tracking: writing to a table also invalidates tables that JOIN to it
- Signal-driven: post_save/post_delete signals trigger automatic invalidation

Where the versions live
-----------------------
The version counters decide whether a cached value is still true, so they must
be readable and writable by everyone who can read that value. The authority
therefore follows the backend, which each backend declares through
``is_process_shared``:

* ``LocMemCache`` — values live in this process, so the counters do too
  (``LocalTableVersions``). Nothing outside this process can hold an entry
  these counters fail to describe.
* ``DatabaseCache``, or a ``TwoTierCache`` whose L2 is one — values are visible
  to every process on the database, so the counters live there as well
  (``SharedTableVersions``). A write in one process bumps a counter every other
  process reads, so their next lookup computes a new key and misses the
  pre-write entry.

Keeping the counters in one process's memory while the values are shared is the
one arrangement that serves stale rows: the writing process moves on to a new
key while every other process keeps computing the old one and keeps hitting its
own pre-write entry until that entry's TTL runs out.

Cost of the shared authority: a cached query reads the counters for the tables
its key names. That is ONE round trip covering all of them, and with
``QUERY_CACHE_VERSION_TTL_SECONDS`` above zero a process may reuse what it read for
that many seconds — trading a bounded staleness window for the round trip. An
invalidation costs one round trip per affected table.

What a hit hands back — the contract
------------------------------------
**A cached result is a SHARED, READ-ONLY SNAPSHOT.** Every caller that hits the
same entry is handed the same list holding the same model instances. Mutating
one of them — appending to the list, assigning to a field of a row, sorting it
in place — changes what every other caller of that query sees, on this thread
and on every other, until the entry's TTL runs out or a write bumps its table's
version. A caller that needs to modify a result copies it first. This is the
contract, not an implementation detail that might change: a caller that mutates
a cached result is the bug.

The contract is stated rather than enforced because both ways of enforcing it
were measured on this platform's threaded harness
(``scripts/bench_query_cache_hit_bisect.py``, one hundred rows, twenty-four
threads against a machine control near 6x) and both were worse than the thing
they fix:

* **Hydrating fresh rows per hit** — storing the raw records and building new
  instances for each caller — cost 86, 92 and 89 per cent of throughput at one,
  eight and twenty-four threads. It is not a candidate at any width.
* **Copying the LIST but not the rows** cost 19 per cent of throughput at one
  thread and 39 per cent at twenty-four (148,670 hits a second down to 90,037),
  because a list copy reference-counts every row it copies: it replaces one
  contended count with a hundred.

Handing back the shared list is not what limits a hit: the manager's get
against an entry every thread reads and against an entry only one thread reads
measure alike, and the whole hit — queryset, compiled SQL, result plan, key,
get — reads at the machine's control across twenty-four threads. What a caller
does NEXT is another matter: reading one attribute off every row of a cached
list, with no cache code involved at all, measures 0.96x across twenty-four
threads on its own. That ceiling belongs to sharing the rows, not to the cache
that found them, and the cached rows cannot be pinned: this cache evicts on TTL
and replaces entries on a version bump, and an immortal object is never freed.

How a result is keyed
---------------------
``QuerySet.all()`` keys a result by its result plan (a number this process
gives one model, result shape and SQL, never reused), the database it is read
from (its :class:`~hyperdjango.database.CacheSource` tag), the global
generation, the version of every table the result reads IN that database, and
the bind values in full (:func:`bind_params_text`) — see
:meth:`QueryCacheManager.make_result_key`. Nothing in a key is a digest: two
different queries cannot share one, and neither can one query on two
databases. A write bumps its tables in the database it went through, so it
moves only the keys of results read from there.

Usage:
    from hyperdjango.query_cache import get_query_cache, configure_query_cache

    # Configure (typically in app setup)
    configure_query_cache(backend=LocMemCache(max_size=5000), default_ttl=60)

    # QuerySet integration (automatic via .cache())
    users = await User.objects.cache(ttl=120).filter(active=True).all()

    # Per-model default TTL
    class Product(Model):
        class Meta:
            table = "products"
            cache_ttl_seconds = 300  # Cache all queries for 5 minutes

    # Manual invalidation
    cache = get_query_cache()
    await cache.invalidate_table("users")
    await cache.invalidate_row("users", 42)

    # Stats
    stats = cache.stats
    print(f"Hit rate: {stats.hit_rate:.1%}")
"""

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from hyperdjango.cache import LocMemCache
from hyperdjango.conf import get_setting
from hyperdjango.database import CacheSource, Database, get_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger as _logger
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.signals import post_delete, post_save
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import thread_slot
from hyperdjango.types import JSONValue
from hyperdjango.where import BindValue

# ── Native telemetry metrics ────────────────────────────────────────────────
#
# The transparent query cache — the one most requests actually go through —
# emitted nothing. No hit rate, no invalidation rate, no sign of whether the
# version counters had moved. "Is the cache working" and "did invalidation
# reach every process" were both unanswerable from a scrape: the only cache
# numbers it carried described `hyperdjango.cache` used directly.
#
# Both label sets are closed. A table name would be the obvious label and is
# exactly the wrong one — the number of tables is decided by an application's
# schema, not by this module, and a metric registry must not be sized by it.

# The metric objects are pinned: a module-level name holding an ordinary object
# is a reference count every request thread writes, which is the cost this
# file's hit path is trying to shed rather than add to. Every increment below
# goes through `inc`/`inc_tuple`, which return after one branch when telemetry
# is switched off — the production default. The cache's OWN accounting does not
# come from here; see `_CacheTally`.
_query_cache_total = immortal(
    _tel_metrics.CounterVec(
        "hyperdjango_query_cache_total",
        "Query-cache lookups by outcome. bypass means the cache was switched "
        "off, which would otherwise read as a collapse in hit rate.",
        label_names=("result",),
    )
)
_query_cache_invalidations = immortal(
    _tel_metrics.CounterVec(
        "hyperdjango_query_cache_invalidations_total",
        "Query-cache invalidations by scope. `shared` counts the version bumps "
        "that reached the shared store, which is the only signal that an "
        "invalidation made in one process was published to the rest.",
        label_names=("scope",),
    )
)
_query_cache_sets = immortal(
    _tel_metrics.Counter(
        "hyperdjango_query_cache_sets_total",
        "Query results written into the cache. Against the miss count it says "
        "how many misses actually produced a cacheable result.",
    )
)
_query_cache_tables_invalidated = immortal(
    _tel_metrics.Counter(
        "hyperdjango_query_cache_tables_invalidated_total",
        "Tables whose version a table invalidation bumped, counted one per "
        "table rather than one per call — a single write to a table with "
        "dependents invalidates all of them, and the fan-out is the number "
        "worth watching.",
    )
)

_RESULT_HIT = immortal(("hit",))
_RESULT_MISS = immortal(("miss",))
_RESULT_BYPASS = immortal(("bypass",))

_SCOPE_TABLE = immortal(("table",))
_SCOPE_ROW = immortal(("row",))
_SCOPE_ALL = immortal(("all",))
_SCOPE_SHARED = immortal(("shared",))


# ---------------------------------------------------------------------------
# Cache stats
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CacheStats:
    """A snapshot of what the query cache has done, taken when it is asked for.

    It used to be a live tally: six integer attributes on one object hanging off
    the manager, incremented in place on every hit. A hit is the most frequent
    thing this module does and the manager is shared by every request thread, so
    that increment was a WRITE to one object all of them hold — worse at width
    than the shared read it sat beside, and measurably so: the manager's hit
    path reached 9 per cent of this machine's control curve where the backend
    read underneath it reached 27. It was also WRONG under concurrency, quietly:
    ``x += 1`` on a shared attribute is a read, an add and a store, and two
    threads that interleave them lose an increment.

    The counting moved onto a record each thread owns (see :class:`_CacheTally`)
    and this type is what summing those records produces — a value, frozen, with
    the same six fields and the same two derived properties it always had, so a
    caller that reads ``cache.stats.hit_rate`` does not know anything changed.
    What it cannot do any more is be written to: a snapshot with settable fields
    would be a number that looks like it means something and does not.
    """

    hits: int = 0
    misses: int = 0
    invalidations: int = 0
    table_invalidations: int = 0
    row_invalidations: int = 0
    sets: int = 0

    @property
    def total_requests(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float:
        total = self.total_requests
        if total == 0:
            return 0.0
        return self.hits / total

    def since(self, baseline: CacheStats) -> CacheStats:
        """This snapshot counted from ``baseline`` rather than from process start.

        The tallies count for the process; a manager reports what has happened
        since IT was made or last reset. The difference is that subtraction.
        """
        return CacheStats(
            hits=self.hits - baseline.hits,
            misses=self.misses - baseline.misses,
            invalidations=self.invalidations - baseline.invalidations,
            table_invalidations=self.table_invalidations - baseline.table_invalidations,
            row_invalidations=self.row_invalidations - baseline.row_invalidations,
            sets=self.sets - baseline.sets,
        )


@dataclass(slots=True)
class _CacheTally:
    """One thread's running count of what it did to the query cache.

    Every field is a plain attribute on an object NO other thread writes, so
    counting is a store to this thread's own memory rather than to a line every
    request thread shares. That is the whole point: the manager is one object
    all of them hold, and incrementing an attribute on it was the most
    expensive thing the hit path did at width — and lossy besides, since
    ``x += 1`` is three operations and two threads can interleave them.

    Reached through a native thread slot, which reads from the thread pointer
    with no Python container anywhere on the path. Registered in
    :data:`_TALLIES` when it is created so the diagnostic can find it; the
    registration is once per thread and its lock therefore never appears on a
    request path.
    """

    hits: int = 0
    misses: int = 0
    bypasses: int = 0
    sets: int = 0
    invalidations: int = 0
    table_invalidations: int = 0
    row_invalidations: int = 0


#: Every thread's tally, for summing. Threads live for the serve, so this grows
#: once per thread that ever touches the cache and never shrinks — there is no
#: reaper here by design.
_TALLIES: list[_CacheTally] = []
_TALLIES_LOCK = immortal(threading.Lock())
_TALLY_SLOT = thread_slot("query_cache.tally")


def _tally() -> _CacheTally:
    """This thread's tally, created on its first cache operation."""
    tally = _tls_get(_TALLY_SLOT)
    if tally is None:
        tally = _CacheTally()
        with _TALLIES_LOCK:
            _TALLIES.append(tally)
        _tls_set(_TALLY_SLOT, tally)
    return tally


def _read_cache_counters() -> CacheStats:
    """What every thread has counted so far, summed into one snapshot.

    Taken without the lock. Appending to the list is the only mutation and a
    list read during an append yields a consistent view of the entries already
    in it; a tally added mid-sum is a thread that has just started counting,
    and its first few operations landing in the next snapshot instead of this
    one is not a distinction any caller of a diagnostic can act on.
    """
    hits = misses = sets = 0
    invalidations = table_invalidations = row_invalidations = 0
    for tally in _TALLIES:
        hits += tally.hits
        misses += tally.misses
        sets += tally.sets
        invalidations += tally.invalidations
        table_invalidations += tally.table_invalidations
        row_invalidations += tally.row_invalidations
    return CacheStats(
        hits=hits,
        misses=misses,
        invalidations=invalidations,
        table_invalidations=table_invalidations,
        row_invalidations=row_invalidations,
        sets=sets,
    )


# ---------------------------------------------------------------------------
# Table dependency tracker — FK relationships for cascading invalidation
# ---------------------------------------------------------------------------


class DependencyTracker:
    """Tracks FK dependencies between tables for cascading cache invalidation.

    When table A has a FK to table B, a write to B should also invalidate
    cached queries for A (since JOINs may be stale).

    Thread-safe.
    """

    def __init__(self):
        # table -> set of tables that depend on it (have FK to it)
        self._dependents: dict[str, set[str]] = {}
        self._lock = threading.Lock()

    def register_dependency(self, source_table: str, target_table: str):
        """Register that source_table has a FK pointing to target_table.

        When target_table changes, source_table's cache should also be invalidated.

        Duplicate policy: this is an accumulating relation, not a name → value
        map — a target table has a SET of dependents, and registering a pair
        ADDS to it. So it cannot be a ``hyperdjango.extensions.Registry``: a
        second registration under a bound target is the normal case, not a
        conflict, and there is no binding for a later call to take over. The
        same pair twice is a no-op because the dependents are a set, and
        widening the set can only ever invalidate more than strictly needed,
        never less — the direction a cache may err in.
        """
        with self._lock:
            if target_table not in self._dependents:
                self._dependents[target_table] = set()
            self._dependents[target_table].add(source_table)

    def get_dependents(self, table: str) -> set[str]:
        """Get all tables that have FK dependencies on the given table."""
        with self._lock:
            return set(self._dependents.get(table, set()))

    def get_all_affected_tables(self, table: str) -> set[str]:
        """Get the table itself + all tables with FK dependencies on it.

        One level, not the transitive closure, on purpose. What keeps a cached
        result fresh is its key, which names the version of EVERY table the
        query reads — every join hop, every subquery, every prefetch (see
        ``QuerySet._get_involved_tables``); a write to any of them moves the
        key without help from this cascade. Walking the closure would add
        nothing to correctness and would multiply the bumps of every write —
        against a shared backend, one round trip each.
        """
        affected = {table}
        affected.update(self.get_dependents(table))
        return affected

    def clear(self):
        with self._lock:
            self._dependents.clear()


# ---------------------------------------------------------------------------
# Table version authorities
# ---------------------------------------------------------------------------

# Reserved in-memory slot name for the global generation counter. A table name
# can never collide with it: PostgreSQL identifiers cannot contain a NUL byte.
# It is never sent anywhere — _slot_key() maps it to its own key. Pinned: a
# thread's version view is read under it on every cached query, and a string
# that is not identifier-shaped is not interned, so the module-level name would
# otherwise be a reference count every request thread writes.
_GENERATION_SLOT = immortal("\x00generation")

# Prefix under which version counters are stored in a shared backend, kept
# distinct from the "qc:" prefix cached VALUES use so a counter and a result
# can never occupy the same key. The generation and the per-table counters get
# separate sub-namespaces, so no table name can name the generation counter.
_VERSION_KEY_PREFIX = "qcv:"


def _slot_key(slot: str, domain: str) -> str:
    """The shared-store key holding one slot's counter in one version domain.

    The generation is one counter for every domain (``invalidate_all`` is
    everything). A table's counter is per domain — a write bumps the table in
    the database it changed — and the domain is length-prefixed, so no domain
    and table pair can spell another's key.
    """
    if slot == _GENERATION_SLOT:
        return f"{_VERSION_KEY_PREFIX}g"
    return f"{_VERSION_KEY_PREFIX}t:{len(domain)}:{domain}{slot}"


@dataclass(frozen=True, slots=True, init=False)
class VersionSnapshot:
    """The versions one cache key needs, read as one consistent set.

    Built once per cached query. The ``__init__`` is written out: constructing
    one through the ``__init__`` a frozen dataclass generates read at 7–13 % of
    the machine's control at 24 threads on its own, and held the whole
    lock-free version read at 32–43 %; written out, the read measures 93–103 %
    (rule 4 of docs/performance-ramp.md).
    """

    generation: int
    versions: dict[str, int]

    def __init__(self, generation: int, versions: dict[str, int]) -> None:
        # dynamic-attr: VersionSnapshot is frozen — object.__setattr__ is the only way its own written __init__ can set its two fields
        object.__setattr__(self, "generation", generation)
        # dynamic-attr: as above, the second of the two frozen fields
        object.__setattr__(self, "versions", versions)


class SharedCounterStore(Protocol):
    """A cache backend that can hold monotonic counters every process sees.

    ``database`` is the version domain the counter belongs to ("" for the
    generation), recorded beside it so a reader of the store can tell which
    database's table a counter versions; the key already names it.
    """

    async def counter_incr(self, key: str, database: str) -> int: ...
    async def counter_read_many(self, keys: list[str]) -> dict[str, int]: ...


class TableVersionAuthority(Protocol):
    """Who decides the current version of a table.

    One interface with two implementations, chosen by where the cached values
    live, so every reader of a version — key building, invalidation,
    diagnostics — goes through the same calls whichever it is.

    A table's version is per version DOMAIN — the database the table is in, as
    :class:`~hyperdjango.database.CacheSource` names it — so a write to a table
    in one database moves only the keys of results read from that database.
    The generation is one for every domain. ``domain=""`` is the domain of a
    caller that names no database.
    """

    @property
    def is_shared(self) -> bool: ...
    async def read(
        self, tables: tuple[str, ...], domain: str = ""
    ) -> VersionSnapshot: ...
    async def bump(self, tables: tuple[str, ...], domain: str = "") -> None: ...
    async def bump_generation(self) -> None: ...
    def snapshot(self, domain: str = "") -> dict[str, int]: ...


#: Each thread's view of an installed ``LocalTableVersions``: authority →
#: domain → {table: version, _GENERATION_SLOT: generation}. See
#: ``LocalTableVersions``.
_VERSION_VIEW_SLOT: int = thread_slot("query_cache.version_view")


# eq=False: an authority is keyed by identity in each thread's view table, and
# two authorities holding equal counters are still two authorities.
@dataclass(slots=True, eq=False)
class LocalTableVersions:
    """Version authority for a backend whose values live in this process.

    Correct precisely because the values it versions are here too: no other
    process can be holding an entry these counters fail to describe.

    **Reads take no lock once installed.** Every cached query reads this
    authority to build its key, and a read that took ``_lock`` put one mutex
    every request thread contends for on every hit. An installed authority
    (``pin_process_lifetime``) gives each thread its own VIEW — a dictionary
    from table to version, plus the generation under ``_GENERATION_SLOT``,
    reached through a native thread slot — and a read answers from it.

    What makes a view safe to read without the lock is that nothing but its
    own thread ever puts a value into it, and it does so only under ``_lock``,
    copying the authoritative value. Every writer changes the authoritative
    value and REMOVES the key from every view in the same critical section —
    ``bump`` removes the tables it bumped, ``bump_generation`` empties every
    view. So an entry present in a view is the authoritative value, or a
    bump of it is still inside its critical section (it has not returned),
    and a read that finds every entry it needs present returns a
    (generation, versions) set that was current together: an entry cannot be
    replaced under a reader, only removed, and removal sends the read through
    the lock. A bump that has returned has already removed what it changed
    from every view, so no read that starts after it can compute the key it
    made stale.
    """

    # domain → table → version.
    _versions: dict[str, dict[str, int]] = field(default_factory=dict)
    _generation: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Every thread's view of this authority (appended under ``_lock``, once per
    # thread), so a writer can reach them all. Kept only once installed: a view
    # holds the authority for its thread's life, harmless only for a pinned one.
    # A view maps a domain to that domain's {table: version} plus the
    # generation under ``_GENERATION_SLOT``.
    _views: list[dict[str, dict[str, int]]] = field(default_factory=list)
    _viewed: bool = False

    @property
    def is_shared(self) -> bool:
        return False

    def pin_process_lifetime(self) -> None:
        """Pin this authority, its counter table and its lock, and turn on views.

        Every cache key is built from a ``read`` of this object, so on an
        installed manager it is read once per hit by every request thread. The
        table is cleared in place and never rebound, so the pinned dict is the
        one every later read sees; the counters written into it are ordinary
        integers and stay so.
        """
        immortal(self)
        immortal(self._versions)
        immortal(self._lock)
        immortal(self._views)
        self._viewed = True

    async def read(self, tables: tuple[str, ...], domain: str = "") -> VersionSnapshot:
        if self._viewed:
            views = _tls_get(_VERSION_VIEW_SLOT)
            if views is not None:
                view = views.get(self)
                if view is not None:
                    by_table = view.get(domain)
                    if by_table is not None:
                        # Absent only from a map a generation bump has just
                        # emptied under this read.
                        generation = by_table.get(_GENERATION_SLOT)
                        if generation is not None:
                            versions: dict[str, int] = {}
                            for table in tables:
                                version = by_table.get(table)
                                if version is None:
                                    break
                                versions[table] = version
                            else:
                                return VersionSnapshot(generation, versions)
            return self._read_into_view(tables, domain)
        with self._lock:
            current = self._versions.get(domain)
            return VersionSnapshot(
                generation=self._generation,
                versions={
                    t: 0 if current is None else current.get(t, 0) for t in tables
                },
            )

    def _read_into_view(self, tables: tuple[str, ...], domain: str) -> VersionSnapshot:
        """Read under the lock and leave what was read in this thread's view.

        The copies are new integers (``+ 0``): the authoritative ones are
        objects every thread's view would otherwise share.
        """
        views = _tls_get(_VERSION_VIEW_SLOT)
        if views is None:
            views = {}
            _tls_set(_VERSION_VIEW_SLOT, views)
        view = views.get(self)
        with self._lock:
            if view is None:
                view = {}
                views[self] = view
                self._views.append(view)
            by_table = view.get(domain)
            if by_table is None:
                by_table = {_GENERATION_SLOT: self._generation + 0}
                view[domain] = by_table
            generation = by_table[_GENERATION_SLOT]
            current = self._versions.get(domain)
            versions: dict[str, int] = {}
            for table in tables:
                version = (0 if current is None else current.get(table, 0)) + 0
                by_table[table] = version
                versions[table] = version
        return VersionSnapshot(generation, versions)

    async def bump(self, tables: tuple[str, ...], domain: str = "") -> None:
        with self._lock:
            current = self._versions.get(domain)
            if current is None:
                current = {}
                self._versions[domain] = current
            for table in tables:
                current[table] = current.get(table, 0) + 1
            for view in self._views:
                by_table = view.get(domain)
                if by_table is not None:
                    for table in tables:
                        by_table.pop(table, None)

    async def bump_generation(self) -> None:
        with self._lock:
            self._generation += 1
            self._versions.clear()
            for view in self._views:
                # Each domain's map is emptied as well as dropped: a read that
                # already holds one finds its next table gone and goes through
                # the lock, exactly as a table bump sends it.
                for by_table in view.values():
                    by_table.clear()
                view.clear()

    def snapshot(self, domain: str = "") -> dict[str, int]:
        with self._lock:
            return dict(self._versions.get(domain, {}))


@dataclass(slots=True)
class SharedTableVersions:
    """Version authority for a backend whose values every process can see.

    The counters live in the same store as the values, so a bump made by one
    process is read by all of them. What is kept locally is only a snapshot of
    what was last read, held for ``local_ttl_seconds`` seconds; at the default of zero
    the counters are read on every cached query and a write is visible to other
    processes as soon as it commits.

    The snapshot only ever moves FORWARD. A read that started before a local
    bump can return the older value, and letting it overwrite the newer one
    would move this process back onto a key it has already decided is stale —
    so every update takes the maximum.
    """

    backend: SharedCounterStore
    local_ttl_seconds: float
    clock: Callable[[], float] = time.monotonic
    _versions: dict[str, int] = field(default_factory=dict)
    _read_monotonic: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def is_shared(self) -> bool:
        return True

    # The local snapshot is keyed by the shared-store key (``_slot_key``), which
    # names the domain as well as the table.

    async def read(self, tables: tuple[str, ...], domain: str = "") -> VersionSnapshot:
        generation_key = _slot_key(_GENERATION_SLOT, domain)
        table_keys = [_slot_key(table, domain) for table in tables]
        now = self.clock()
        with self._lock:
            stale = [
                key
                for key in (generation_key, *table_keys)
                if key not in self._read_monotonic
                or now - self._read_monotonic[key] >= self.local_ttl_seconds
            ]
        if stale:
            fetched = await self.backend.counter_read_many(stale)
            with self._lock:
                for key in stale:
                    value = fetched.get(key, 0)
                    self._versions[key] = max(self._versions.get(key, 0), value)
                    self._read_monotonic[key] = now
        with self._lock:
            return VersionSnapshot(
                generation=self._versions.get(generation_key, 0),
                versions={
                    table: self._versions.get(key, 0)
                    for table, key in zip(tables, table_keys, strict=True)
                },
            )

    async def bump(self, tables: tuple[str, ...], domain: str = "") -> None:
        for table in tables:
            await self._bump_key(_slot_key(table, domain), domain)

    async def bump_generation(self) -> None:
        # Drop the whole snapshot: every per-table version read before this
        # generation belongs to keys no lookup will compute again.
        with self._lock:
            self._versions.clear()
            self._read_monotonic.clear()
        await self._bump_key(_slot_key(_GENERATION_SLOT, ""), "")

    async def _bump_key(self, key: str, domain: str) -> None:
        # Counted here rather than at the manager's invalidate* methods,
        # because this is where a bump actually reaches the shared store. One
        # invalidate_table over five FK-dependent tables publishes five
        # counters, and a process whose shared rate is zero while its table
        # rate is not has an invalidation that never left it.
        _query_cache_invalidations.inc_tuple(_SCOPE_SHARED)
        new_value = await self.backend.counter_incr(key, domain)
        with self._lock:
            self._versions[key] = max(self._versions.get(key, 0), new_value)
            # The writer sees its own bump immediately, whatever local_ttl_seconds is.
            self._read_monotonic[key] = self.clock()

    def snapshot(self, domain: str = "") -> dict[str, int]:
        prefix = _slot_key("", domain)
        with self._lock:
            return {
                key[len(prefix) :]: version
                for key, version in self._versions.items()
                if key.startswith(prefix) and len(key) > len(prefix)
            }


class VersionedCacheBackend(Protocol):
    """The cache-backend surface the query cache uses.

    ``is_process_shared`` is what decides which version authority applies, so
    it is part of the contract a backend must answer, not something inferred
    from its class.
    """

    is_process_shared: bool

    async def aget(self, key: str, default: JSONValue = None) -> JSONValue: ...
    async def aset(
        self, key: str, value: JSONValue, ttl: int | None = None
    ) -> None: ...
    async def aclear(self) -> None: ...


def _build_version_authority(
    backend: VersionedCacheBackend, local_ttl_seconds: float | None
) -> TableVersionAuthority:
    """Put the version counters wherever the cached values already are."""
    if not backend.is_process_shared:
        return LocalTableVersions()
    ttl = (
        get_setting("QUERY_CACHE_VERSION_TTL_SECONDS")
        if local_ttl_seconds is None
        else local_ttl_seconds
    )
    return SharedTableVersions(
        backend=backend,
        local_ttl_seconds=float(ttl),
    )


# ---------------------------------------------------------------------------
# Which database — the source a key and a bump are made for
# ---------------------------------------------------------------------------
#
# A result is keyed by the database it was read from (its source's ``tag``) and
# by the versions of its tables IN that database (its source's ``domain``), and
# a write bumps its tables in the database it wrote to. Without both, the same
# query through ``.using("analytics")`` and through the default database built
# one key and was handed whichever database's rows were cached first, and a
# write to either moved both. See ``hyperdjango.database.CacheSource`` for what
# names a database and why a physical replica shares its primary's domain.

#: The source of a caller that can name no framework database: no process
#: default is configured. Hand-built keys and invalidations with no database
#: land here, and so does a stand-in connection that declares it.
NO_DATABASE = immortal(CacheSource("", ""))


class SourcedConnection(Protocol):
    """A connection that is not a framework ``Database`` but says what it reads.

    ``QuerySet.using()`` takes any object with the query surface — a test
    stand-in, another driver's connection. Such an object is result-cached only
    when it declares the source its rows come from; one that declares none is
    read uncached, because nothing can say which database its rows are.
    """

    cache_source: CacheSource | None


def _declared_source(db: SourcedConnection) -> CacheSource | None:
    """The source a non-``Database`` connection declares, or None."""
    # dynamic-attr: a connection that is not a framework Database is any object with the query surface; whether it declares a cache source is the one thing that can be asked of it, and one that declares none is not cached
    return getattr(db, "cache_source", None)


def cache_source_of(db: Database | SourcedConnection) -> CacheSource | None:
    """``db``'s source, asking the server the first time; None: do not cache.

    The read path's resolver. For a ``Database`` after its first call it is
    one attribute read. A connection whose identity cannot be had — its pool
    is not open, the server did not answer, or it is not a ``Database`` and
    declares no source — is not cached through: a miss is always correct.
    """
    if isinstance(db, Database):
        source = db.cache_source
        if source is not None:
            return source
        try:
            return db.cache_source_now()
        except DatabaseError:
            return None
    return _declared_source(db)


def source_for_write(db: Database | SourcedConnection | None) -> CacheSource:
    """The source whose versions a write through ``db`` (or a hand call) bumps.

    ``None`` means the process default database, the connection a queryset
    without ``using()`` or a router reads through; with no default configured,
    the :data:`NO_DATABASE` source. A connection that is not a ``Database``
    bumps the source it declares (:data:`NO_DATABASE` when it declares none;
    nothing was cached through it then). Raises when the server cannot be
    asked who ``db`` is: an invalidation that cannot name its database must not
    be reported as done (``invalidate_or_defer`` falls back to
    ``invalidate_all``).
    """
    if db is None:
        try:
            db = get_db()
        # blind-except: get_db() raises when no DATABASE_URL is configured, and
        # a process with no framework database has no result read from one.
        except Exception:
            return NO_DATABASE
    source = db.cache_source_now() if isinstance(db, Database) else _declared_source(db)
    return NO_DATABASE if source is None else source


# ---------------------------------------------------------------------------
# Result keys
# ---------------------------------------------------------------------------
#
# A result key names ONE answer, so two queries whose answers can differ must
# never build the same key. The key therefore carries everything the answer
# depends on in full, and nothing is reduced to a digest: a key that is a hash
# of its inputs is a key two different inputs can share, and a shared key
# serves one query's rows to the other for the whole TTL. The dictionary that
# stores the key hashes it for the slot; equality is decided on the whole text.
#
# The bind values are encoded by type, not by ``repr`` of the parameter tuple.
# ``repr`` of the tuple was one text for ``(1,)``, and so was it the formatting
# of that tuple into an f-string — which reaches the tuple's ``__format__``
# through ``object.__format__``, a shared descriptor every hit reference-counts
# (3–6 % of the machine's control at 24 threads on its own, in
# ``scripts/bench_query_cache_hit_bisect.py``). Each value here is written by
# its exact type through the paths that touch nothing shared: an ``int`` and a
# ``str`` are formatted by the interpreter's exact-type fast paths.

#: Separator between two encoded bind values. Nothing an encoded value can
#: contain outside a length-prefixed field is this character.
_PARAM_SEP = "\x1e"

#: The longest parameter text a result is cached under. A key holds its bind
#: values in full, so an unbounded one — a ten-thousand-id ``__in`` list — would
#: be a cached key the size of its request, times the store's capacity. Past
#: this, the query runs uncached: a miss is always correct.
RESULT_KEY_MAX_PARAM_CHARS = 4096


def _foreign_param_text(value: BindValue, kind: type) -> str:
    """A bind value of a type without a fast path: its type and its ``repr``.

    Both are length-prefixed, so neither can be read as part of the other or
    of the next value. The type is named in full because two classes may share
    a ``repr`` for values that bind differently.
    """
    # dynamic-attr: kind is the runtime type of an arbitrary bind value; its module and qualified name are the only way to name it
    name = f"{kind.__module__}.{kind.__qualname__}"
    text = repr(value)
    return f"r{len(name)}:{name}{len(text)}:{text}"


def bind_params_text(params: Sequence[BindValue]) -> str:
    """The bind values of one query as text two different value lists never share.

    Each value starts with a tag naming its type: ``i`` an ``int`` (then its
    digits), ``s`` a ``str`` (then its length, a colon and the text), ``N``
    None, ``T``/``F`` a bool, ``f`` a float (its shortest round-trip ``repr``),
    and ``r`` any other type (its length-prefixed qualified name and ``repr``).
    Values are joined by :data:`_PARAM_SEP`, which only a length-prefixed field
    can contain — so the text reads back into exactly one list of (type,
    value) pairs. ``1``, ``True``, ``1.0`` and ``"1"`` are four keys: they
    compare equal in Python, and PostgreSQL does not answer them alike.
    """
    parts: list[str] = []
    for value in params:
        kind = type(value)
        if kind is int:
            parts.append(f"i{value}")
        elif kind is str:
            parts.append(f"s{len(value)}:{value}")
        elif value is None:
            parts.append("N")
        elif kind is bool:
            parts.append("T" if value else "F")
        elif kind is float:
            parts.append(f"f{value!r}")
        else:
            parts.append(_foreign_param_text(value, kind))
    return _PARAM_SEP.join(parts)


def _sql_and_params_text(sql: str, params: Sequence[BindValue]) -> str:
    """The SQL, length-prefixed, then its bind values."""
    return f"{len(sql)}:{sql}{bind_params_text(params)}"


# ---------------------------------------------------------------------------
# QueryCacheManager
# ---------------------------------------------------------------------------


class QueryCacheManager:
    """Transparent query cache with write-through invalidation.

    Wraps a cache backend (LocMemCache or DatabaseCache) and provides:
    - Table-namespaced cache keys for targeted invalidation
    - Table-level invalidation (all queries for a table)
    - Row-level invalidation (queries involving a specific PK)
    - FK dependency cascading (invalidate JOINed tables)
    - Cache statistics tracking
    - Per-table version counters for fast bulk invalidation

    Uses version-based invalidation: each table has a monotonically increasing
    version number. Cache keys include the version, so bumping the version
    instantly invalidates all cached queries for that table without scanning.

    The counters live in the backend it is given — this process's memory for a
    ``LocMemCache``, the shared store for a ``DatabaseCache`` or a
    ``TwoTierCache`` over one — so an invalidation in one process is seen by
    the rest. The RESULTS always live in this process's own object store: a
    result is a list of hydrated model instances (prefetched children, joined
    objects, annotations), which has no JSON form a shared store could give
    back as itself. A write anywhere bumps the shared version, so every
    process's key changes and its local result is simply never read again.

    Every method that touches the backend or the versions is awaitable, because
    a shared backend answers over the network and a shared counter is read from
    the same place.
    """

    def __init__(
        self,
        backend: VersionedCacheBackend | None = None,
        default_ttl: int = 60,
        version_local_ttl_seconds: float | None = None,
    ):
        self._backend = backend or LocMemCache(max_size=10000)
        # Hydrated results stay in an object store: the backend itself when it
        # is one (process-local), a store of this process's own when the
        # backend is shared and keeps only JSON values.
        self._results = (
            LocMemCache(max_size=10000)
            if self._backend.is_process_shared
            else self._backend
        )
        self.default_ttl = default_ttl
        self.dependencies = DependencyTracker()
        self._enabled = True
        # Where this manager's numbers start from. The counters behind them
        # belong to the process, so a manager reports the difference between
        # now and the moment it was made — which is what a manager's stats
        # always meant, and what a test that builds one and expects zeroes
        # depends on.
        self._stats_baseline = _read_cache_counters()
        # The single authority for "what version is this table at", placed
        # where the values it describes are stored.
        self._versions = _build_version_authority(
            self._backend, version_local_ttl_seconds
        )
        # Recorded as the process's query-cache authority the first time it
        # caches a result: a manager that only ever invalidates (every write
        # builds the default one) decides nothing any reader sees.
        self._announced = False

    @property
    def is_process_shared(self) -> bool:
        """True when the version counters live where every process reads them.

        Results are always this process's own; what makes them safe across
        processes is that a write anywhere changes the version every process
        keys them by, which holds exactly when the backend is shared.
        """
        return self._backend.is_process_shared

    def pin_process_lifetime(self) -> None:
        """Pin this manager and the process-local objects every hit reads.

        A hit reads the manager off the module (``get_query_cache()``), its
        version authority, and the in-process result store with its map — each
        an object every request thread shares, and each one a contended
        reference count per hit while it is ordinary. The cached RESULTS are
        not touched: they are evicted on TTL and replaced on a version bump,
        which is what rule two of :mod:`hyperdjango.immortal` keeps out of
        reach, and a hit hands back the stored list itself as a shared
        read-only snapshot (see :meth:`get`).

        Pinned only where the object is this process's own: the result store
        when it is a ``LocMemCache`` (it always is, unless a caller handed in a
        local backend of another kind), and the version authority when it is
        the in-process one. A shared backend and the authority that talks to
        it hold a database handle, and stay ordinary; the manager holding a
        reference to one is the same arrangement the served application has
        with its database, which it pins itself around and not through.

        Called when a manager is INSTALLED — :func:`set_query_cache`,
        :func:`configure_query_cache`, the default :func:`get_query_cache`
        builds — never by the constructor. Each installation keeps its manager
        and store in memory for the life of the process, bounded by the store's
        ``max_size``: an application installs one, and a test process that
        reconfigures per case holds one small store per case.

        Idempotent.
        """
        immortal(self)
        results = self._results
        if isinstance(results, LocMemCache):
            results.pin_process_lifetime()
        versions = self._versions
        if isinstance(versions, LocalTableVersions):
            versions.pin_process_lifetime()

    @property
    def stats(self) -> CacheStats:
        """What this manager has done since it was made or last reset.

        A fresh snapshot each time it is read. Nothing accumulates on the
        manager itself: an integer incremented in place on a shared object is
        the most expensive thing a hit path can do at width, and a hit is what
        this cache does most.

        The tallies underneath belong to the PROCESS, so "since it was made" is
        measured against them rather than against this manager's own counters —
        which means a manager also sees work that went through a manager built
        after it. One manager per process is the arrangement this module ships
        (:func:`get_query_cache` publishes exactly one and
        :func:`configure_query_cache` replaces it), and this is the stated price
        of keeping a per-hit write off an object every request thread holds.
        """
        return _read_cache_counters().since(self._stats_baseline)

    def reset_stats(self) -> None:
        """Start this manager's numbers again from now."""
        self._stats_baseline = _read_cache_counters()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool):
        self._enabled = value

    @property
    def versions_are_shared(self) -> bool:
        """True when a version bump here is seen by every other process."""
        return self._versions.is_shared

    # --- Cache key generation ---

    async def make_key(
        self,
        table: str,
        sql: str,
        params: Sequence[BindValue],
        database: Database | None = None,
    ) -> str:
        """Generate a cache key for a query over one table.

        Format: ``qc:{tag}g{generation}:{table}:v{version}:`` then the SQL
        (length-prefixed) and the bind values (:func:`bind_params_text`).
        ``tag`` names the database the query reads (``database``, else the
        process default — see :func:`source_for_write`) and the version is
        that database's.

        Both the global generation and the per-table version are embedded in
        the key, so bumping either makes all affected old keys miss without
        scanning. The SQL and the values are carried whole, never as a digest,
        so two different queries cannot share a key.

        This is the key for a caller addressing the cache by hand. A
        queryset's own result is keyed by :meth:`make_result_key`, which also
        names the model and the shape the rows are handed back in —
        ``QuerySet.result_cache_key()`` returns that key.
        """
        source = source_for_write(database)
        snapshot = await self._versions.read((table,), source.domain)
        text = _sql_and_params_text(sql, params)
        version = snapshot.versions[table]
        return f"qc:{source.tag}g{snapshot.generation}:{table}:v{version}:{text}"

    async def make_multi_table_key(
        self,
        tables: list[str],
        sql: str,
        params: Sequence[BindValue],
        database: Database | None = None,
    ) -> str:
        """Generate a cache key for a query spanning multiple tables (JOINs).

        Includes the global generation plus versions of ALL involved tables,
        so any table's change (or a global invalidate_all) invalidates the
        cached query. The database is named as in :meth:`make_key`.
        """
        source = source_for_write(database)
        ordered = tuple(sorted(tables))
        snapshot = await self._versions.read(ordered, source.domain)
        version_str = "|".join(f"{t}:v{snapshot.versions[t]}" for t in ordered)
        text = _sql_and_params_text(sql, params)
        return f"qc:{source.tag}g{snapshot.generation}:{version_str}:{text}"

    async def make_result_key(
        self,
        prefix: str,
        tables: tuple[str, ...],
        params: Sequence[BindValue],
        source: CacheSource,
    ) -> str | None:
        """The key one queryset's result is stored under, or None: not cached.

        ``prefix`` names the result plan — this process's number for one
        (model, result shape, SQL) — and ``tables`` are every table that
        result reads, in the plan's fixed order. The plan's number stands for
        its SQL and shape exactly (a new number for every new pair, never
        reused), so the key carries the number, the database the rows are read
        from (``source.tag``), the generation, the version of each table in
        that database (``source.domain``) in order, and the bind values in
        full. None when the values are longer than
        :data:`RESULT_KEY_MAX_PARAM_CHARS`.

        This is the hit path's key, so it builds one string from values this
        thread holds: no digest, no ``repr`` of a container, and the version
        read answers from the thread's own view. ``source`` is the pinned
        object the queryset's Database holds, resolved once per Database.
        """
        text = bind_params_text(params)
        if len(text) > RESULT_KEY_MAX_PARAM_CHARS:
            return None
        snapshot = await self._versions.read(tables, source.domain)
        versions = snapshot.versions
        tag = source.tag
        if len(tables) == 1:
            return f"{prefix}{tag}g{snapshot.generation}v{versions[tables[0]]}{_PARAM_SEP}{text}"
        version_text = ".".join([f"{versions[table]}" for table in tables])
        return f"{prefix}{tag}g{snapshot.generation}v{version_text}{_PARAM_SEP}{text}"

    # --- Get/Set ---

    async def get(self, key: str) -> JSONValue:
        """Get a cached query result. Returns None on miss.

        What comes back is the STORED object, not a copy: every caller that
        hits this key is handed the same list holding the same rows, and a
        caller that mutates one changes what every other caller sees. The
        section "What a hit hands back" in this module's docstring says why it
        is that way, what a caller that needs to modify a result does instead,
        and what was measured before it was written down.
        """
        if not self._enabled:
            # Counted apart from a miss: a switched-off cache and a cache that
            # is failing to hit look identical in a hit rate, and they are
            # different incidents.
            _tally().bypasses += 1
            _query_cache_total.inc_tuple(_RESULT_BYPASS)
            return None
        result = await self._results.aget(key)
        if result is not None:
            _tally().hits += 1
            _query_cache_total.inc_tuple(_RESULT_HIT)
        else:
            _tally().misses += 1
            _query_cache_total.inc_tuple(_RESULT_MISS)
        return result

    async def set(self, key: str, value: JSONValue, ttl: int | None = None):
        """Cache a query result."""
        if not self._enabled:
            return
        ttl = ttl or self.default_ttl
        if not self._announced:
            self._announced = True
            install_authority(AuthorityRole.QUERY_CACHE, self)
        await self._results.aset(key, value, ttl)
        _tally().sets += 1
        _query_cache_sets.inc()

    # --- Invalidation ---

    async def invalidate_table(self, table: str, database: Database | None = None):
        """Invalidate all cached queries for a table.

        Also cascades to tables with FK dependencies on this table.
        Uses version bumping for O(1) invalidation.

        The table is the one in ``database`` — the connection the write went
        through — or in the process default database when None (see
        :func:`source_for_write`). Results read from another database keep
        their entries: their tables did not change.
        """
        if not self._enabled:
            return

        source = source_for_write(database)
        affected = self.dependencies.get_all_affected_tables(table)
        await self._versions.bump(tuple(sorted(affected)), source.domain)
        tally = _tally()
        tally.table_invalidations += len(affected)
        tally.invalidations += 1
        _query_cache_tables_invalidated.inc(len(affected))
        _query_cache_invalidations.inc_tuple(_SCOPE_TABLE)

    async def invalidate_row(
        self, table: str, pk: int | str, database: Database | None = None
    ):
        """Invalidate cache entries related to a specific row.

        This is a more targeted invalidation — bumps the table version
        (since we can't selectively invalidate version-keyed entries)
        but tracks stats separately for monitoring. ``database`` is as in
        :meth:`invalidate_table`.
        """
        if not self._enabled:
            return

        # Version-based caching means row invalidation = table invalidation
        # But we track it separately for stats
        source = source_for_write(database)
        affected = (table, *sorted(self.dependencies.get_dependents(table)))
        await self._versions.bump(affected, source.domain)
        tally = _tally()
        tally.row_invalidations += 1
        tally.invalidations += 1
        _query_cache_invalidations.inc_tuple(_SCOPE_ROW)

    async def invalidate_all(self):
        """Invalidate the entire query cache.

        This:

        * advances the global generation counter, so every key computed
          before this call (regardless of per-table version) can never hit —
          including tables still at version 0 (read and cached but never
          written), which a per-table version bump would miss;
        * clears a PROCESS-LOCAL backend, evicting the dead entries instead of
          leaving them to occupy the LRU until they age out.

        A shared backend is not cleared, for two reasons. Its counters live in
        it, and wiping them would restart every version at zero while other
        processes still hold the numbers they read — they would go on computing
        keys this process will never write. And the store holds more than this
        cache: the application cache and anything else pointed at it would lose
        entries that have nothing to do with a query invalidation. Nothing is
        left reachable by not clearing: the generation this call advanced is
        shared too, so no process computes a key into the old one, and the dead
        entries fall out on their own TTL.
        """
        await self._versions.bump_generation()
        # The results are this process's own either way; the shared store,
        # which holds other things too, is never cleared.
        await self._results.aclear()
        _tally().invalidations += 1
        _query_cache_invalidations.inc_tuple(_SCOPE_ALL)

    # --- Registration ---

    def register_model(self, model_class):
        """Register a model's FK dependencies for cascading invalidation.

        Called automatically when models are defined.

        Duplicate policy: this binds no name — it reads the model's foreign
        keys and feeds each one to :meth:`DependencyTracker.register_dependency`,
        which accumulates. Registering the same model twice therefore adds the
        same pairs to the same sets and changes nothing, and a model redefined
        under the same table name (a reloaded module) contributes its current
        foreign keys on top of the ones it contributed before. That is the
        conservative direction: a dependency that is no longer real costs an
        extra invalidation, where a missing one serves a stale row.
        """
        meta = model_class._meta
        table = meta.table
        if not table:
            return

        for field_name, field_meta in meta.fields.items():
            if field_meta.foreign_key:
                # This model has a FK to field_meta.foreign_key
                # So changes to the FK target should invalidate queries on this model
                self.dependencies.register_dependency(table, field_meta.foreign_key)

    # --- Warm cache ---

    async def warm(self, key: str, value: JSONValue, ttl: int | None = None):
        """Pre-populate a cache entry (cache warming)."""
        await self.set(key, value, ttl)

    # --- Diagnostics ---

    def get_table_versions(self, database: Database | None = None) -> dict[str, int]:
        """Version counters this process has read or written, in one database.

        ``database`` as in :meth:`invalidate_table`: the process default when
        None. A reporting surface, not an authority: against a shared backend
        it is what was last read from the shared store, so a table another
        process has bumped since may be absent or behind. Building a cache key
        goes through ``make_key``, which reads the authority.
        """
        return self._versions.snapshot(source_for_write(database).domain)

    async def clear(self):
        """Clear all cached data and start a fresh generation.

        Advancing the generation rather than zeroing the counters keeps them
        monotonic, which matters for a shared backend: resetting them would
        leave other processes holding higher numbers and computing keys this
        one will never write.
        """
        await self.invalidate_all()
        self.reset_stats()

    def __repr__(self):
        return (
            f"QueryCacheManager(backend={type(self._backend).__name__}, "
            f"versions={type(self._versions).__name__}, "
            f"default_ttl={self.default_ttl}, "
            f"hit_rate={self.stats.hit_rate:.1%}, "
            f"tables={len(self._versions.snapshot(NO_DATABASE.domain))})"
        )


# ---------------------------------------------------------------------------
# Global singleton
# ---------------------------------------------------------------------------

_query_cache_manager: QueryCacheManager | None = None
_query_cache_lock = threading.Lock()


def get_query_cache() -> QueryCacheManager:
    """Get the global query cache manager. Creates a default if none configured."""
    global _query_cache_manager
    # Double-checked locking. Without it, a racing first-call on free-threaded
    # Python briefly runs two managers; a table version-bump on one is invisible
    # to the other, so cached queries go stale. The lock publishes exactly one.
    mgr = _query_cache_manager
    if mgr is not None:
        return mgr
    with _query_cache_lock:
        if _query_cache_manager is None:
            manager = QueryCacheManager()
            manager.pin_process_lifetime()
            _query_cache_manager = manager
        return _query_cache_manager


def set_query_cache(manager: QueryCacheManager | None):
    """Set the global query cache manager, or clear it with ``None``.

    A manager becomes the process's, and is pinned before it is published
    (see :meth:`QueryCacheManager.pin_process_lifetime`), so no request thread
    ever reads an installed manager that is still ordinary. ``None`` puts the
    module back to building its default on the next :func:`get_query_cache`.
    """
    global _query_cache_manager
    if isinstance(manager, QueryCacheManager):
        manager.pin_process_lifetime()
    _query_cache_manager = manager


def configure_query_cache(
    backend: VersionedCacheBackend | None = None,
    default_ttl: int = 60,
    enabled: bool = True,
    version_local_ttl_seconds: float | None = None,
) -> QueryCacheManager:
    """Configure the global query cache.

    Args:
        backend: Cache backend (LocMemCache, DatabaseCache or TwoTierCache).
            Defaults to LocMemCache. A backend that reports itself
            process-shared also becomes the home of the table-version
            counters, so an invalidation in one process is seen by the rest.
        default_ttl: Default TTL in seconds for cached queries.
        enabled: Whether caching is enabled.
        version_local_ttl_seconds: Override for ``QUERY_CACHE_VERSION_TTL_SECONDS`` — how long
            this process may reuse a version counter read from a shared
            backend. Ignored for a process-local backend, whose counters are
            never behind anything.

    Returns:
        The configured QueryCacheManager.
    """
    manager = QueryCacheManager(
        backend=backend,
        default_ttl=default_ttl,
        version_local_ttl_seconds=version_local_ttl_seconds,
    )
    manager.enabled = enabled
    set_query_cache(manager)
    return manager


# ---------------------------------------------------------------------------
# Signal handlers for auto-invalidation
# ---------------------------------------------------------------------------


async def _safe_invalidate(
    cache: QueryCacheManager, table: str, pk: int | str | None, db: Database | None
) -> None:
    """Invalidate a table/row, but never leave a stale positive entry.

    The whole point of an invalidation is data correctness: after a write, the
    old cached rows for ``table`` must stop being served. If the targeted
    invalidation raises (transient backend error, lock failure, ...), silently
    returning would leave the pre-write cache entries live and the query cache
    SILENTLY STALE. Instead we:

      1. fail LOUD — log the failure at error level with a traceback, so
         it is observable rather than swallowed; and
      2. fail SAFE — fall back to a global ``invalidate_all`` (bumps the
         generation counter and clears the backend), so subsequent reads
         MISS and re-fetch fresh rather than serve stale data.

    A missed-but-fresh cache is always correct; a stale-but-served cache is
    a correctness bug, so degrading to "miss everything" is the safe choice.
    """
    try:
        if pk is not None:
            await cache.invalidate_row(table, pk, db)
        else:
            await cache.invalidate_table(table, db)
    # blind-except: any backend/version failure here would otherwise leave a definitively-stale positive cache entry; we log loudly and fall back to a global invalidation so reads miss rather than serve stale data (correctness over cache-hit-rate).
    except Exception:
        _logger.opt(exception=True).error(
            "query cache invalidation failed for table {table!r} pk {pk!r}; "
            "falling back to invalidate_all to avoid serving stale data",
            table=table,
            pk=pk,
        )
        try:
            await cache.invalidate_all()
        # blind-except: if even the global fallback fails there is nothing
        # safe left to do but surface it as loudly as possible; re-raise so
        # send_robust captures it and the calling save/delete logs it too.
        except Exception:
            _logger.opt(exception=True).critical(
                "query cache invalidate_all fallback ALSO failed for "
                "table {table!r}; cache may be serving stale data",
                table=table,
            )
            raise


def _active_transaction_db(db: Database | None) -> Database | None:
    """Return the Database the write went through iff a transaction is
    CURRENTLY active on this thread/task for it, else ``None``.

    A cross-subsystem race motivates this: a write may run within
    ``async with db.transaction():`` — i.e. BEFORE COMMIT. Invalidating the
    version key inline there lets a concurrent reader (between the bump and the
    COMMIT) re-populate the NEW version key with the OLD committed rows,
    serving stale data for the full TTL. So when a transaction is live we defer
    invalidation to on_commit.

    ``db`` is the connection the caller wrote through. It matters which one:
    a transaction is open on a particular ``Database``, so asking the process
    default about a write made through a second connection (a replica router, a
    ``using()`` alias, a per-tenant pool) answers about the wrong session and
    the deferral is skipped exactly where it was needed. Callers that genuinely
    do not know their connection pass ``None`` and the process default answers.

    Detection routes through the single public ``Database.in_transaction()``
    authority so there is one definition of "inside a transaction" across the
    framework. We only READ the Database, never mutate it.
    """
    if not isinstance(db, Database):
        # ``None`` (the caller does not know its connection) and any object that
        # is not the framework's own ``Database`` — a model wired to another
        # driver's connection object, as the auth suite's Django-backed double
        # is — both mean "no framework transaction we can ask about", so the
        # process default answers. A transaction exists only on a ``Database``.
        try:
            db = get_db()
        # get_db() raises when no DATABASE_URL is configured (and there is then no
        # framework transaction the write could be inside), so "no active
        # transaction" → inline invalidation is the correct, safe fallback.
        # blind-except: no DB configured ⇒ no active tx; caller invalidates inline, nothing swallowed.
        except Exception:
            return None
    return db if db.in_transaction() else None


async def invalidate_or_defer(
    cache: QueryCacheManager,
    table: str,
    pk: int | str | None = None,
    db: Database | None = None,
) -> None:
    """Invalidate now (autocommit) or defer to COMMIT (active transaction).

    This is the ONE door every write path takes to the query cache — the
    lifecycle signals, and the set-based ORM writes (``update``, ``delete``,
    ``bulk_create``, ``bulk_update``) that do not raise a per-row signal. A path
    that calls ``invalidate_table`` directly instead re-opens the window this
    function exists to close, and does so silently: the stale entry it lets a
    concurrent reader install stands for the whole TTL.

    ``db.on_commit`` runs the callback ONLY after the outermost COMMIT and
    DISCARDS it on rollback (database.py) — exactly the semantics we want:
    on rollback the rows never changed, so skipping invalidation is correct
    and avoids needlessly missing the cache. The callback list has the same
    thread/task affinity as the transaction, so this is correct under
    free-threading. ``table``/``pk`` are captured by value at call time.

    The deferred callback is a named coroutine function rather than a
    lambda because ``on_commit`` awaits a callback only when
    ``iscoroutinefunction`` says so, and a lambda that RETURNS a coroutine
    does not say so — it would be called, produce a coroutine nothing runs,
    and the invalidation would never happen.
    """
    active = _active_transaction_db(db)
    if active is None:
        await _safe_invalidate(cache, table, pk, db)
        return

    async def _invalidate_after_commit() -> None:
        await _safe_invalidate(cache, table, pk, db)

    active.on_commit(_invalidate_after_commit)


def _install_signal_handlers():
    """Connect cache invalidation to model lifecycle signals.

    Called once during module initialization. Handlers invalidate the
    query cache whenever a model instance is saved or deleted.
    """

    @post_save.connect(dispatch_uid="query_cache_post_save")
    async def _on_post_save(sender, **kwargs):
        instance = kwargs.get("instance")
        if instance is None:
            return
        cache = get_query_cache()
        # ``using`` is the connection save() actually wrote through; without it
        # a write on a non-default Database inside a transaction would be judged
        # against the process default and invalidated inline.
        await invalidate_or_defer(
            cache, instance._meta.table, instance.pk, kwargs.get("using")
        )

    @post_delete.connect(dispatch_uid="query_cache_post_delete")
    async def _on_post_delete(sender, **kwargs):
        instance = kwargs.get("instance")
        if instance is None:
            return
        cache = get_query_cache()
        await invalidate_or_defer(
            cache, instance._meta.table, instance.pk, kwargs.get("using")
        )


# Install handlers on module import
_install_signal_handlers()


# The classes on the hit path. Every ``all()`` against a cacheable model reaches
# the manager, calls a method on it, calls one on its backend and one on its
# version authority; each of those calls finds its function on the class, and on
# the free-threaded interpreter a class lookup takes a real reference to what it
# finds. The classes themselves live for the process — they are class statements
# executed at import — so they are pinned here, with their MROs and the
# constants in their bodies.
#
# The MANAGER INSTANCE is pinned where it is INSTALLED, not here and not by its
# constructor (see ``QueryCacheManager.pin_process_lifetime``). An earlier
# decision left it ordinary so that a process reconfiguring once per test case
# would not keep each manager. What reversed it is a measurement of the map
# underneath: a shared dict whose stored keys and entries cost nothing read at
# 97-99 % of the machine's control when the dict itself was pinned and at 5-8 %
# when it was not — every ordinary object a hit passes through is a cap of its
# own, and the manager, its version authority and its store are each one. With
# the store's per-thread fronts and the authority's per-thread views answering
# a repeat hit, the cache's part of a hit shares nothing else but the stored
# result it hands back, so an ordinary manager would now be the whole ceiling. A manager built and never installed is still freed
# like any other object; one installed and later replaced stays, bounded by its
# store.
for _cache_class in (
    QueryCacheManager,
    CacheStats,
    DependencyTracker,
    VersionSnapshot,
    LocalTableVersions,
    SharedTableVersions,
):
    pin_class(_cache_class)

del _cache_class
