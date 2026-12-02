"""Caching — the in-process backend every cache hit that is not in a database goes through.

``LocMemCache`` is what ``get_cache()`` hands back when nothing else is
configured, what the query cache holds its cached result sets in when the
deployment is one process, and what ``@cached``, the two-tier adapter's L1 and
the template caches all read. A hit on it is therefore one of the most
frequently executed reads the platform has, and it is executed from every
worker thread against ONE backend object.

That is the whole question these two rows exist to answer. They are the same
call, the same keys and the same stored values; the only difference between
them is whether the backend object is shared between the threads or belongs to
the thread reading it. A backend whose read path touches something shared per
hit — a mutex, a recency list it has to reorder, a module-level counter — reads
the same on one thread and caps the machine on twenty-four, and the gap between
these two rows is exactly the size of that cap.

``locmem_cache_get_shared``  one backend, every thread, a thousand keys, every
                             read a hit. The shape a served process actually
                             has.
``locmem_cache_get_own``     the identical call against a backend this thread
                             built, holding the SAME value objects. The
                             ceiling the shared row is measured against: what
                             is left when the backend is not shared is the cost
                             of the stored values themselves, which no cache
                             can remove.
"""

import itertools
from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.cache import LocMemCache, set_cache
from hyperdjango.cache_adapters import StampedeProtection
from hyperdjango.database import CacheSource, Database
from hyperdjango.immortal import immortal
from hyperdjango.query_cache import LocalTableVersions
from hyperdjango.types import JSONValue

_CACHE_COVERS = ("hyperdjango/cache.py",)

#: A thousand keys is enough that the backend's map is past the size where a
#: dict lookup is a single probe into a tiny table, and small enough that every
#: read is a hit with no eviction anywhere in the measurement.
KEY_COUNT = 1_000

#: Room for every key with no eviction: what is being measured is the read
#: path, and an eviction firing mid-run would measure the write path instead.
BACKEND_CAPACITY = 4 * KEY_COUNT

#: The keys, and the values stored under them. Both are module-level and
#: SHARED on purpose: a real cache serves one value object to every thread that
#: asks for its key, so a workload that gave each thread its own values would
#: measure a cache nobody has.
KEYS: tuple[str, ...] = tuple(f"session:{n:05d}" for n in range(KEY_COUNT))
VALUES: tuple[JSONValue, ...] = tuple(
    {"id": n, "name": f"user-{n}", "roles": ["reader", "member"], "plan": "pro"}
    for n in range(KEY_COUNT)
)

#: The one backend the shared row reads. Built at import, populated once: the
#: row measures reads, so every write happens before any thread starts.
#: Installed as the process's cache, which is what a served process's shared
#: backend is — and installing it is what pins it, so the row prices the
#: backend a deployment actually reads rather than an uninstalled twin.
SHARED_BACKEND = LocMemCache(max_size=BACKEND_CAPACITY)
set_cache(SHARED_BACKEND)
for _key, _value in zip(KEYS, VALUES, strict=True):
    SHARED_BACKEND.set(_key, _value)


def _own_keys() -> list[str]:
    """This thread's own copies of the key strings.

    Same characters, different objects. A thread that read the module-level
    key tuple per call would incur a reference count on a shared string on
    every iteration, and then the row would be measuring the harness rather
    than the backend — the mistake that produced three wrong conclusions
    before it was written down.
    """
    return ["".join([key[:1], key[1:]]) for key in KEYS]


def make_locmem_get_shared(_index: int) -> Callable[[int], None]:
    """Every thread reads the one backend, cycling its own key list."""
    # `cycle` over this thread's own key list: one C-level `next` per call, so
    # the loop around the call under test is as close to free as the harness
    # can make it.
    cursor = itertools.cycle(_own_keys())
    backend = SHARED_BACKEND

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_locmem_get_own(_index: int) -> Callable[[int], None]:
    """The same read against a backend this thread owns, holding the same values.

    The stored objects come from the shared ``VALUES`` tuple, so a hit hands
    back the same object the shared row hands back and the two differ in one
    thing only: whether the backend is shared.
    """
    backend = LocMemCache(max_size=BACKEND_CAPACITY)
    keys = _own_keys()
    for key, value in zip(keys, VALUES, strict=True):
        backend.set(key, value)
    cursor = itertools.cycle(keys)

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


@register
def _locmem_get_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="locmem_cache_get_shared",
        area="caching",
        make_work=make_locmem_get_shared,
        description="LocMemCache.get hit on the one backend every thread shares",
        covers=_CACHE_COVERS,
    )


@register
def _locmem_get_own() -> ScalingWorkload:
    return ScalingWorkload(
        name="locmem_cache_get_own",
        area="caching",
        make_work=make_locmem_get_own,
        description="the same hit against a per-thread backend holding the same values",
        covers=_CACHE_COVERS,
    )


# ── The query cache's table-version read ──────────────────────────────────────
#
# Every cached query builds its key from the current version of each table it
# reads, so an installed in-process version authority is read once per cached
# query by every request thread. The row prices that read alone: one table, an
# authority installed the way a served process's is, versions past the small
# integers so the numbers it hands back are ordinary objects.
_VERSION_COVERS = ("hyperdjango/query_cache.py",)
_VERSION_TABLE = "bench_rows"
#: Bumps applied before measuring: past 256 the version is not an immortal
#: small int, which is the shape a table that has seen writes has.
_VERSION_BUMPS = 300

VERSION_AUTHORITY = LocalTableVersions()
VERSION_AUTHORITY.pin_process_lifetime()
for _ in range(_VERSION_BUMPS):
    drive_ready_coroutine(VERSION_AUTHORITY.bump((_VERSION_TABLE,)))


def make_query_cache_version_read(_index: int) -> Callable[[int], None]:
    """Read one table's (generation, version) from the one installed authority."""
    authority = VERSION_AUTHORITY
    tables = (own_str(_VERSION_TABLE),)

    def work(_i: int) -> None:
        drive_ready_coroutine(authority.read(tables))

    return work


@register
def _query_cache_version_read() -> ScalingWorkload:
    return ScalingWorkload(
        name="query_cache_version_read",
        area="caching",
        make_work=make_query_cache_version_read,
        description="the installed in-process table-version read one cached query makes",
        covers=_VERSION_COVERS,
    )


# ── Stampede protection: the XFetch draw on every hit ─────────────────────────
_STAMPEDE_COVERS = ("hyperdjango/cache_adapters.py", "hyperdjango/native/_crypto.py")


def make_stampede_get_hot(_index: int) -> Callable[[int], None]:
    """A warm entry read through StampedeProtection: every hit draws one
    random number for the probabilistic early-expiry decision. One cache per
    thread, so the draw is the only thing that can be shared."""
    cache = StampedeProtection(backend=LocMemCache(), beta=1.0)
    key = own_str("hot-entry")
    cache.set(key, {"answer": 42}, ttl=3600, compute_time_ms=50.0)

    def work(_i: int) -> None:
        cache.get(key)

    return work


@register
def _stampede_get_hot() -> ScalingWorkload:
    return ScalingWorkload(
        name="stampede_get_hot",
        area="caching",
        make_work=make_stampede_get_hot,
        description="StampedeProtection.get() on a warm entry, the XFetch draw per hit",
        covers=_STAMPEDE_COVERS,
    )


# ── BuildOnceCache: the lock-free read of a value built once ──────────────────
#
# A quote reads one built offer per candidate from a process-wide
# BuildOnceCache, from every worker thread against the one cache. It names the
# database once per request (``cache.on(db)``) and reads that database's shelf
# per key: a dict lookup on a pinned dict plus the hit/miss count every lookup
# makes (a native sharded counter behind one branch when telemetry is off).
# The reference row is the bare pinned-dict read, so the pair prices the
# count; ``buildonce_get_db`` prices naming the database on every key instead
# of once.
_BUILDONCE_COVERS = ("hyperdjango/buildonce.py",)

#: One entry per key a quote would read; values are small tuples, pinned by
#: the store exactly as a built offer is.
BUILDONCE_KEYS = 1_000

BUILDONCE_CACHE: BuildOnceCache[int, tuple[int, str]] = BuildOnceCache(
    "bench.scaling_buildonce", BUILDONCE_KEYS
)

#: A Database the cache names without a server: its source is declared, as a
#: test double's is, so no pool is opened. Process-lifetime, as the database a
#: request reads through is.
BUILDONCE_DB = Database("postgresql://localhost/bench_scaling_buildonce")
BUILDONCE_DB.cache_source = immortal(
    CacheSource(immortal("bench\x1f"), immortal("bench"))
)
BUILDONCE_DB.pin_process_lifetime()
BUILDONCE_SHELF = BUILDONCE_CACHE.on(BUILDONCE_DB)
for _n in range(BUILDONCE_KEYS):
    BUILDONCE_SHELF.put(10_000 + _n, (_n, f"offer-{_n}"))


def _own_buildonce_keys() -> list[int]:
    """This thread's own int objects for the keys (past the small-int cache)."""
    return [int(str(10_000 + n)) for n in range(BUILDONCE_KEYS)]


def make_buildonce_get_shared(_index: int) -> Callable[[int], None]:
    """Every thread reads the one database's shelf, cycling its own keys;
    every read hits."""
    cursor = itertools.cycle(_own_buildonce_keys())
    shelf = BUILDONCE_SHELF

    def work(_i: int) -> None:
        shelf.get(next(cursor))

    return work


def make_buildonce_get_db(_index: int) -> Callable[[int], None]:
    """The same hit, naming the database on every key: ``cache.get(key, db)``."""
    cursor = itertools.cycle(_own_buildonce_keys())
    cache = BUILDONCE_CACHE
    db = BUILDONCE_DB

    def work(_i: int) -> None:
        cache.get(next(cursor), db)

    return work


def make_buildonce_bare_dict_get(_index: int) -> Callable[[int], None]:
    """The same hit as a bare read of the shelf's pinned dict, uncounted."""
    cursor = itertools.cycle(_own_buildonce_keys())
    entries = BUILDONCE_SHELF._entries

    def work(_i: int) -> None:
        entries.get(next(cursor))

    return work


@register
def _buildonce_get_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="buildonce_get_shared",
        area="caching",
        make_work=make_buildonce_get_shared,
        description="BuildOnceShelf.get hit on the one shelf every thread shares",
        covers=_BUILDONCE_COVERS,
    )


@register
def _buildonce_get_db() -> ScalingWorkload:
    return ScalingWorkload(
        name="buildonce_get_db",
        area="caching",
        make_work=make_buildonce_get_db,
        description="BuildOnceCache.get(key, db) hit: the database named per key",
        covers=_BUILDONCE_COVERS,
    )


@register
def _buildonce_bare_dict_get() -> ScalingWorkload:
    return ScalingWorkload(
        name="buildonce_bare_dict_get",
        area="caching",
        make_work=make_buildonce_bare_dict_get,
        description="the same hit as a bare pinned-dict read, without the lookup count",
        covers=_BUILDONCE_COVERS,
        reference="the read BuildOnceShelf.get makes, without counting hits and misses",
    )
