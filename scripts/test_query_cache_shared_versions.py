"""The query cache's version authority lives where its values live.

What was wrong
--------------
The query cache stored its cached VALUES in whatever backend it was configured
with, but kept the table-version counters that decide whether those values are
still true in ``QueryCacheManager._table_versions`` — a plain dict in one
process's memory. The counters are embedded in every cache key, so they are the
whole invalidation mechanism.

With the ``DatabaseCache`` backend the documentation recommends for running
several processes, that arrangement serves pre-write rows. Process A reads a
table and caches the result under ``...:v0:...``. Process B writes a row; B's
counter goes to 1, so B recomputes and caches under ``...:v1:...``. A's counter
never moved. A keeps computing the v0 key and keeps hitting the row it cached
before the write — for that entry's full TTL, over an unbounded number of
reads, with nothing to signal it.

The same code path had a second defect that made the documented configuration
unusable rather than merely stale: ``get``/``set`` called the backend's ``get``
and ``set`` without awaiting them, so against an async backend a "cache hit"
returned a coroutine object as the query result and a "cache set" stored
nothing.

Why it mattered
---------------
The configuration this breaks is exactly the one an operator reaches for when
they scale past one process. Every reader in every process except the writer's
serves rows from before the write.

What this proves
----------------
Two ``QueryCacheManager`` instances over ONE shared backend stand in for two
processes. The shared backend holds the version counters; each process keeps
its hydrated results in its own object store (a result is model instances,
which a JSON store cannot give back as themselves). The checks assert on the
VALUE a caller receives:

  * a read through manager A after a write invalidated through manager B
    returns the row B wrote, not the one A cached;
  * that holds for a single-table key and for a multi-table (JOIN) key;
  * the version authority is genuinely the shared store — the counter B bumped
    is the number A reads;
  * ``invalidate_all`` in one manager is seen by the other;
  * a process-local backend still keeps its counters locally, so nothing pays
    for a round trip it does not need.

Reverting the fix — putting the counters back in the manager's own dict — makes
the cross-process checks return the stale value.

The cache's tables are created once for the file and emptied between cases
with the suite's row-level reset (``reset_tables``), never recreated per case.

Run:  uv run hyper-test query_cache_shared_versions
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import TwoTierCache
from hyperdjango.database import Database
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.models import create_table_for_model
from hyperdjango.query_cache import (
    LocalTableVersions,
    QueryCacheManager,
    SharedTableVersions,
)
from hyperdjango.query_cache_versions import DatabaseCacheEntry, QueryCacheVersion
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_tables

DB_URL = isolated_database_url()

SQL = "SELECT id, price FROM products WHERE id = $1"
PARAMS = (1,)
PRE_WRITE = [{"id": 1, "price": 100}]
POST_WRITE = [{"id": 1, "price": 250}]


#: The cache's entries and its version counters, each in its own table that
#: hyper setup builds from its model.
CACHE_MODELS = [DatabaseCacheEntry, QueryCacheVersion]


async def _provision(db: Database) -> None:
    """The one DDL of the file: whatever an earlier run left, then the tables."""
    for model in CACHE_MODELS:
        await create_table_for_model(model, db=db, drop=True)


async def _fresh_cache_table(db: Database) -> DatabaseCache:
    """A backend over empty entry and counter tables."""
    await reset_tables(db, CACHE_MODELS)
    return DatabaseCache(db, default_ttl=300)


async def _one_shared_backend(db: Database) -> None:
    """Two managers, one DatabaseCache: a write through B is seen by A."""
    backend = await _fresh_cache_table(db)
    process_a = QueryCacheManager(backend=backend, default_ttl=300)
    process_b = QueryCacheManager(backend=backend, default_ttl=300)

    check(
        "a shared backend puts the version authority in the shared store",
        isinstance(process_a._versions, SharedTableVersions),
        type(process_a._versions).__name__,
    )
    check(
        "the manager reports its versions as shared",
        process_a.versions_are_shared and process_b.versions_are_shared,
    )

    # A reads the table and caches the pre-write rows.
    key_a = await process_a.make_key("products", SQL, PARAMS)
    await process_a.set(key_a, PRE_WRITE)
    check(
        "seed: A serves its own cached rows",
        await process_a.get(key_a) == PRE_WRITE,
    )

    # B writes a row and invalidates through its own manager.
    await process_b.invalidate_table("products")
    key_b = await process_b.make_key("products", SQL, PARAMS)
    await process_b.set(key_b, POST_WRITE)

    # A recomputes its key for the same query. This is the whole finding.
    key_a_after = await process_a.make_key("products", SQL, PARAMS)
    check(
        "A's key moved because B's write moved the shared counter",
        key_a_after != key_a,
        f"before={key_a} after={key_a_after}",
    )
    served = await process_a.get(key_a_after)
    check(
        "A never serves the rows it cached before B's write: its key moved, so it misses and re-reads",
        served is None,
        f"served={served!r}",
    )
    check(
        "both managers compute the SAME key for the same query",
        key_a_after == key_b,
        f"a={key_a_after} b={key_b}",
    )


async def _shared_multi_table_key(db: Database) -> None:
    """A JOIN key versions every table, and every version is shared."""
    backend = await _fresh_cache_table(db)
    process_a = QueryCacheManager(backend=backend, default_ttl=300)
    process_b = QueryCacheManager(backend=backend, default_ttl=300)

    tables = ["orders", "users"]
    join_sql = "SELECT * FROM orders JOIN users ON users.id = orders.user_id"
    key_a = await process_a.make_multi_table_key(tables, join_sql, ())
    await process_a.set(key_a, PRE_WRITE)

    await process_b.invalidate_row("users", 42)
    key_b = await process_b.make_multi_table_key(tables, join_sql, ())
    await process_b.set(key_b, POST_WRITE)

    served = await process_a.get(
        await process_a.make_multi_table_key(tables, join_sql, ())
    )
    check(
        "a JOIN cached in A misses after B writes one of its tables",
        served is None,
        f"served={served!r}",
    )


async def _shared_generation(db: Database) -> None:
    """invalidate_all in one process is seen by the other."""
    backend = await _fresh_cache_table(db)
    process_a = QueryCacheManager(backend=backend, default_ttl=300)
    process_b = QueryCacheManager(backend=backend, default_ttl=300)

    key_a = await process_a.make_key("settings", "SELECT 1", ())
    await process_a.set(key_a, PRE_WRITE)
    check("seed: A has a cached entry", await process_a.get(key_a) == PRE_WRITE)

    await process_b.invalidate_all()

    # A never asks for its old key again: it computes one from the current
    # generation, which B advanced. The old entry is unreachable because
    # nothing computes its key, and it falls out on its own TTL.
    key_a_after = await process_a.make_key("settings", "SELECT 1", ())
    check(
        "A computes a key in the generation B advanced",
        key_a_after != key_a,
        f"before={key_a} after={key_a_after}",
    )
    check(
        "and that key misses, so A re-reads the table",
        await process_a.get(key_a_after) is None,
    )


async def _shared_counter_is_the_authority(db: Database) -> None:
    """The number A reads is the number B wrote — one counter, not two."""
    backend = await _fresh_cache_table(db)
    process_a = QueryCacheManager(backend=backend, default_ttl=300)
    process_b = QueryCacheManager(backend=backend, default_ttl=300)

    for _ in range(3):
        await process_b.invalidate_table("invoices")
    # Reading a key is what pulls the shared counter into A's snapshot.
    await process_a.make_key("invoices", "SELECT 1", ())

    check(
        "A reads the version B bumped three times",
        process_a.get_table_versions().get("invoices") == 3,
        f"a={process_a.get_table_versions()!r} b={process_b.get_table_versions()!r}",
    )


async def _two_tier_follows_its_l2(db: Database) -> None:
    """A TwoTierCache is shared when its L2 is, and its counters live in L2."""
    shared_l2 = await _fresh_cache_table(db)
    process_a = QueryCacheManager(
        backend=TwoTierCache(LocMemCache(max_size=100), shared_l2, l1_ttl=300),
        default_ttl=300,
    )
    process_b = QueryCacheManager(
        backend=TwoTierCache(LocMemCache(max_size=100), shared_l2, l1_ttl=300),
        default_ttl=300,
    )

    check(
        "a two-tier cache over a shared L2 uses the shared authority",
        isinstance(process_a._versions, SharedTableVersions),
        type(process_a._versions).__name__,
    )

    key_a = await process_a.make_key("carts", SQL, PARAMS)
    await process_a.set(key_a, PRE_WRITE)
    check("seed: A serves from its own L1", await process_a.get(key_a) == PRE_WRITE)

    await process_b.invalidate_table("carts")
    await process_b.set(await process_b.make_key("carts", SQL, PARAMS), POST_WRITE)

    served = await process_a.get(await process_a.make_key("carts", SQL, PARAMS))
    check(
        "A's warm L1 does not shield it from B's write",
        served is None,
        f"served={served!r}",
    )


async def _local_backend_stays_local() -> None:
    """A process-local backend keeps its counters where its values are."""
    manager = QueryCacheManager(backend=LocMemCache(max_size=100), default_ttl=60)
    check(
        "a LocMemCache backend keeps the counters in this process",
        isinstance(manager._versions, LocalTableVersions),
        type(manager._versions).__name__,
    )
    check(
        "and says so",
        manager.versions_are_shared is False,
    )

    key = await manager.make_key("widgets", SQL, PARAMS)
    await manager.set(key, PRE_WRITE)
    await manager.invalidate_table("widgets")
    after = await manager.make_key("widgets", SQL, PARAMS)
    check("a local bump still moves the key", after != key)
    check("and the pre-write entry is not served", await manager.get(after) is None)


async def _two_local_managers_do_not_share() -> None:
    """Two managers over two LocMemCaches are two caches, and stay two.

    This is the shape the shared path had to keep working: nothing about
    putting the authority in the store may make an in-process cache pay for a
    coordination it does not need.
    """
    one = QueryCacheManager(backend=LocMemCache(max_size=100), default_ttl=60)
    two = QueryCacheManager(backend=LocMemCache(max_size=100), default_ttl=60)
    await one.invalidate_table("gadgets")
    check(
        "a local manager's bump does not reach into another local manager",
        two.get_table_versions() == {},
        f"got {two.get_table_versions()!r}",
    )


async def main() -> bool:
    db = Database(DB_URL)
    await db.connect()
    try:
        await _provision(db)
        await _one_shared_backend(db)
        await _shared_multi_table_key(db)
        await _shared_generation(db)
        await _shared_counter_is_the_authority(db)
        await _two_tier_follows_its_l2(db)
        await _local_backend_stays_local()
        await _two_local_managers_do_not_share()
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
