# Query Cache

Transparent query result caching with version-based invalidation, FK dependency tracking, and signal-driven auto-invalidation. Cache query results in memory or PostgreSQL UNLOGGED tables with zero application code changes via `Meta.cache_ttl_seconds` or explicit `.cache()` calls.

## Quick Start

```python
from hyperdjango.query_cache import configure_query_cache
from hyperdjango.cache import LocMemCache

# Configure at app startup
configure_query_cache(
    backend=LocMemCache(max_size=5000),
    default_ttl=60,
    enabled=True,
)

# Use via QuerySet — cached for 120 seconds
users = await User.objects.cache(ttl=120).filter(active=True).all()


# Or set a per-model default TTL
class Product(Model):
    class Meta:
        table = "products"
        cache_ttl_seconds = 300  # Cache all queries for 5 minutes

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    price: float = Field()
```

## How It Works

### What a Hit Hands Back: a Shared, Read-Only Snapshot

A cache hit returns **the cached objects themselves**, not copies. Every caller that hits the same key gets the same list and the same model instances:

```python
first = await Product.objects.cache(ttl=60).filter(active=True).all()
second = await Product.objects.cache(ttl=60).filter(active=True).all()

first is second  # True  — the same list object
first[0] is second[0]  # True  — the same instances
```

That is deliberate, and it is what makes a hit cost what it costs: re-hydrating a fresh object graph on every hit was measured at **-77% / -49% / -48%** throughput at 1 / 8 / 24 threads on a 10-row result, and **-86% / -92% / -89%** on a 100-row result.

**A cached result is therefore read-only. Treat it as a snapshot:**

- do not mutate an instance you got from a cached query — the edit is visible to every other caller of that key, and it is not written anywhere;
- do not append to, sort in place, or `pop()` from the returned list — the next caller gets your modified list;
- to change a row, re-fetch it without the cache (see [Cache Bypass for Fresh Queries](#cache-bypass-for-fresh-queries)), or copy what you need out of the snapshot first:

```python
rows = await Product.objects.cache(ttl=60).all()

names = [p.name for p in rows]  # fine — reads
ordered = sorted(rows, key=...)  # fine — builds a new list
rows.append(Product(...))  # WRONG — changes the next caller's result
rows[0].price = D("1.00")  # WRONG — changes the next caller's row
```

A queryset that is not cached (no `.cache()`, no `Meta.cache_ttl_seconds`) returns fresh objects every time and carries none of this.

### Reads Inside a Transaction Are Not Cached

A read issued inside `async with db.transaction():` sees that transaction's own uncommitted rows, which no other connection can see. Such a result is **never stored**: publishing it would make one writer's un-committed edit the answer every other caller gets for the rest of the TTL, and a rollback would leave the cache holding rows that never existed. Version-based invalidation could not take it back, because the write that bumps the version is itself deferred to `COMMIT`.

The **lookup** still happens inside a transaction, and can still hit — what it returns is committed data, which is what a cache is for. So inside a transaction:

- a read that hits is served from the cache, as usual;
- a read that misses goes to the database and its result is used but not stored;
- after `COMMIT`, the deferred invalidation bumps the table's version, and the next read stores under the new key as usual.

### Version-Based Invalidation

Each table has a monotonically increasing version counter. Cache keys embed the current version number, so bumping the version instantly invalidates all cached queries for that table -- no scanning or deletion required.

A queryset's result key is `qr{plan}␟d{database}␟g{generation}v{versions}␞{bind values}`:

- `qr{plan}` is the result plan: a number this process gives one (model, result shape, SQL) the first time a cached query of that shape runs, and never reuses. The shape is what decides the rows besides the SQL — the model (a proxy and its base run the same SQL and build different objects), the `values()`/`values_list()`/`flat` mode, the `join_related` aliases, the prefetches and the tables raw fragments declare. The plan also holds the tables the result reads, so a hit finds both with two lookups instead of working them out again.
- `d{database}` names the database the rows are read from — see "One Database's Results, One Database's Versions" below.
- `g{generation}` is a global counter that `invalidate_all()` advances; it makes even a table still at version 0 (cached but never written) miss.
- `v{versions}` is the version of every table the result reads, in the plan's order, in that database.
- the bind values follow in full, each tagged by its type (`bind_params_text`): `1`, `True`, `1.0` and `"1"` are four different keys. Nothing in the key is a digest, so two different queries cannot share one. A query whose bind values run past 4096 characters of key text is not result-cached.

`await queryset.result_cache_key()` returns the key `all()` uses right now, for warming a result by hand.

When a write occurs on a table (save, delete, update), its version is bumped. All existing cache keys containing the old version automatically miss on lookup because the new key includes the new version number.

```
# Before write: version = 5
Cache key: qr7␟d1␟g0v5␞i42

# After write to users table: version → 6
Lookup key: qr7␟d1␟g0v6␞i42  ← different key, cache miss
Old entry:  qr7␟d1␟g0v5␞i42  ← naturally expires via TTL
```

This gives O(1) invalidation regardless of how many cached queries exist for a table.

### One Database's Results, One Database's Versions

The same SQL against two databases is two answers, and a write changes a table in ONE database. So a result key names the database the queryset reads — whichever `.using()`, `Meta.database`, the router or the process default chose — and a table's version counter is kept per database: a write through a connection bumps its tables in that connection's database only. The same query through `.using("analytics")` and through the default database gets two entries, and a write to `orders` in the analytics database leaves the primary's cached `orders` results standing.

What "the database" means is asked of the server, once per `Database` object (`Database.cache_source_now()`, kept on `db.cache_source`), not read off its URL:

- the **version domain** — which physical tables the connection's unqualified names reach: the cluster's `pg_control_system().system_identifier`, `current_database()` and the schemas `current_schemas(false)` resolves the search path to. Two spellings of one database (`localhost` or `127.0.0.1`, a user in the URL or from the environment) are one domain, and so is a **physical standby** of that cluster, which shares the primary's system identifier. That last point is what makes the usual router correct: reads go to the replica, writes to the primary, and a write's bump reaches the counters the replica's cached reads are keyed by. A domain taken from the URL would give the replica counters no write ever moves.
- the **result identity** — the domain, the role (`current_user`: row security answers two roles differently) and whether the server is a standby. A standby's results are kept apart from the primary's: they lag it, and a caller reading its own write from the primary must not be handed rows a replica read before that write arrived. A replica read after the write's bump but before replication reached it can still cache pre-write rows under the new version — that is caching a lagging replica at all, and a model that must read its own writes reads from the primary (`.using("default")` or a router that says so).

Two pools or two `Database` objects on the same database and role resolve to the same pinned source, so they share cached results and each other's invalidations. A connection that is not a framework `Database` (another driver's object passed to `using()`) is not result-cached.

A role that may not execute `pg_control_system()` gets a domain without the cluster (the database and schemas still separate it), and a result identity that adds the pool's address without its password, so two clusters are never handed each other's rows. A **logical** replica has its own system identifier and so its own domain: a write to the primary does not reach the counters its cached reads are keyed by, and results read from it are only as fresh as their TTL.

The hand API — `make_key`, `make_multi_table_key`, `invalidate_table`, `invalidate_row`, `get_table_versions` — takes a `database=` argument naming the `Database` the table is in; without it, the process default database (`get_db()`), the one a queryset without `using()` or a router reads. Invalidate a table written through another connection by naming it.

### Where the Version Counters Live

The counters decide whether a cached value is still true, so they live wherever that value lives. Each backend declares which that is through `is_process_shared`:

| Backend         | `is_process_shared` | Counters live in             |
| --------------- | ------------------- | ---------------------------- |
| `LocMemCache`   | `False`             | this process's memory        |
| `DatabaseCache` | `True`              | `hyper_query_cache_versions` |
| `TwoTierCache`  | whatever L2 answers | L2, never L1                 |

With a process-local backend nothing outside the process can hold an entry the local counters fail to describe, so local counters are the whole story.

With a shared backend they are not. If the counters stayed in one process's memory, a write in process A would move A's counter and leave B's untouched: B would keep computing the old key, keep hitting the rows it cached before the write, and serve them for that entry's full TTL. Keeping the counters in the shared store is what makes an invalidation in one process reach the others -- B's next lookup reads the counter A bumped, computes a new key, and misses.

**Cost.** Against a shared backend, building a cache key reads the counters for the tables the key names: one round trip covering all of them. An invalidation costs one round trip per affected table. `QUERY_CACHE_VERSION_TTL_SECONDS` (default `0.0`) lets a process reuse counters it has already read for that many seconds, trading a bounded staleness window for that round trip; at the default, a committed write is visible to every other process immediately.

`invalidate_all()` advances the shared generation but does **not** clear a shared backend. The store holds the counters themselves, and it holds other subsystems' entries; the generation bump already makes every query-cache entry unreachable in every process, and the dead entries fall out on their own TTL (or with `DatabaseCache.cleanup()`). A process-local backend is still cleared, since nothing else reads it.

The shared counters live in a logged table of their own, `hyper_query_cache_versions` (model `QueryCacheVersion`, created by `hyper setup` in every application), not beside the values in `hyper_cache`. A counter is only correct while it only ever rises: a process that has read version 5 keeps computing keys at 5 or above, and results it cached under older keys are still in its own store. Kept in `hyper_cache`, the counters were deleted by `DatabaseCache.clear()`, by the [retention sweep](retention.md) and by a crash of that UNLOGGED table, and the next writes numbered 1, 2, … again — numbers no process's key moves past, so cached queries kept serving the rows from before those writes. Nothing clears or expires the counters table: one row per versioned table in each database, rising for the life of the deployment. A row's `slot` is its key — the database's version domain, length-prefixed, then the table — and its `database` column records the domain on its own (`""` for the generation, which is one for every database). A table created before the `database` column existed is brought forward by `hyper setup`'s schema repair.

### Multi-Table Cache Keys

The cache key includes the version of EVERY table the query reads (`QuerySet._get_involved_tables`): the base table; every table a forward foreign-key traversal joins (in a filter, an ordering, a `values()` projection) and every `select_related` target; the inner tables of `Exists`/`NotExists` filters — a condition across a reverse relation (`Author.objects.filter(book__title=...)`) is one — and of every `field__in=<QuerySet>` or `Subquery` value, recursively, in keyword conditions and Q leaves alike; the tables an annotation's `Subquery` reads; every `prefetch_related` target and M2M junction; and the tables each `where_raw()` fragment and `with_cte()` body declares with `tables=(...)`. Raw SQL is opaque to the cache, so a queryset holding a fragment that declares nothing is **not result-cached at all** — pass `tables=()` for a fragment over the model's own columns. Any table's version change invalidates the cached result. Writes that raise no save signal move versions too: `M2MManager.add/remove/clear/set` move the junction's, and `loaddata` moves every table it loaded (after the commit when inside a transaction):

```
# Query on orders joining users (orders v3, users v5)
Cache key: qr9␟d1␟g0v3.5␞i42

# Write to orders: orders version → 4
Lookup key: qr9␟d1␟g0v4.5␞i42  ← miss
```

### FK Dependency Tracking

When table A has a foreign key to table B, a write to B also invalidates cached queries for A. This prevents stale JOINed results.

Dependencies are registered automatically when models are defined via `register_model()`. For example, if `Product` has a FK to `Category`:

```
Write to categories table
  → bump categories version (invalidates category queries)
  → bump products version (invalidates product queries that JOIN categories)
```

This cascade is automatic -- you do not need to manually track dependencies.

### Signal-Driven Auto-Invalidation

`post_save` and `post_delete` signals are connected automatically when the `query_cache` module is imported. Any model save or delete triggers cache invalidation for the affected table and all its dependents.

The signal handlers are installed with `dispatch_uid` to prevent duplicate connections:

- `post_save` -> invalidates by row (bumps table version + dependent tables)
- `post_delete` -> invalidates by row (bumps table version + dependent tables)

No manual invalidation is needed for standard ORM operations.

## Configuration

### In-Memory Cache (Default)

```python
from hyperdjango.query_cache import configure_query_cache
from hyperdjango.cache import LocMemCache

configure_query_cache(
    backend=LocMemCache(max_size=10000),  # LRU cache, max 10k entries
    default_ttl=60,  # Default TTL in seconds
    enabled=True,  # Enable/disable globally
)
```

### Database-Backed Cache

For shared cache across processes, use PostgreSQL UNLOGGED tables:

```python
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.database import get_db

backend = DatabaseCache(get_db())  # its table, hyper_cache, comes from `hyper setup`

configure_query_cache(backend=backend, default_ttl=300)
```

The table-version counters move into the same table, so a write in one process invalidates the other processes' cached reads. See [Where the Version Counters Live](#where-the-version-counters-live) for what that costs.

A `TwoTierCache` gets the same treatment when its L2 is shared -- L1 serves reads, and the counters that decide whether an L1 entry is still current are read from L2:

```python
from hyperdjango.cache_adapters import TwoTierCache

configure_query_cache(
    backend=TwoTierCache(LocMemCache(max_size=5000), backend, l1_ttl=10),
    default_ttl=300,
)
```

### Configuration Parameters

| Parameter           | Type            | Default                       | Description                                                         |
| ------------------- | --------------- | ----------------------------- | ------------------------------------------------------------------- |
| `backend`           | cache backend   | `LocMemCache(max_size=10000)` | Cache storage backend; also decides where the version counters live |
| `default_ttl`       | `int`           | `60`                          | Default cache TTL in seconds                                        |
| `enabled`           | `bool`          | `True`                        | Enable or disable caching globally                                  |
| `version_local_ttl_seconds` | `float \| None` | `QUERY_CACHE_VERSION_TTL_SECONDS`     | Override the reuse window for counters read from a shared backend   |

### Settings

| Setting                         | Type    | Default             | Description                                                                                    |
| ------------------------------- | ------- | ------------------- | ---------------------------------------------------------------------------------------------- |
| `QUERY_CACHE_VERSION_TTL_SECONDS`       | `float` | `0.0`               | Seconds a process may reuse a version counter read from a shared backend; 0 reads it each time |

## Per-Model Cache Configuration

### Meta.cache_ttl_seconds

Set a default cache TTL for all queries on a model:

```python
class Product(Model):
    class Meta:
        table = "products"
        cache_ttl_seconds = 300  # 5 minutes

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    price: float = Field()


class Setting(Model):
    class Meta:
        table = "settings"
        cache_ttl_seconds = 3600  # 1 hour — settings change rarely

    key: str = Field(primary_key=True)
    value: str = Field()
```

When `Meta.cache_ttl_seconds` is set, all queries on that model are automatically cached without needing `.cache()`:

```python
# Automatically cached for 300 seconds (Meta.cache_ttl_seconds)
products = await Product.objects.filter(active=True).all()

# Automatically cached for 3600 seconds
setting = await Setting.objects.get(key="site_name")
```

### Explicit .cache() Override

The `.cache()` QuerySet method overrides `Meta.cache_ttl_seconds` for a specific query:

```python
# Override Meta.cache_ttl_seconds with explicit TTL
products = await Product.objects.cache(ttl=10).filter(flash_sale=True).all()

# Use Meta.cache_ttl_seconds (no .cache() call needed)
products = await Product.objects.filter(active=True).all()
```

### TTL Resolution Order

1. Explicit `.cache(ttl=N)` on the QuerySet (highest priority)
2. `Meta.cache_ttl_seconds` on the model class
3. No caching (if neither is set)

## QueryCacheManager API

Access the global cache manager:

```python
from hyperdjango.query_cache import get_query_cache

cache = get_query_cache()
```

Every method that reads a version or touches the backend is awaitable, because against a shared backend both of those go over the network.

### Cache Key Generation

```python
# Single-table query key, in the default database (or database=db)
key = await cache.make_key("users", sql, params)
# Returns: "qc:d{database}␟g{generation}:users:v{version}:{len(sql)}:{sql}{bind values}"

# Multi-table query key (JOINs)
key = await cache.make_multi_table_key(["users", "orders"], sql, params, database=db)
# Returns: "qc:d{database}␟g{generation}:orders:v{version}|users:v{version}:{len(sql)}:{sql}{bind values}"

# The key a queryset's own result is stored under
key = await User.objects.filter(active=True).result_cache_key()
```

These are the keys for addressing the cache by hand. The SQL and the bind values are carried in full (no digest), so two different queries never share a key; the version numbers are embedded for instant invalidation. A queryset's result is keyed differently — by its result plan, see "Version-Based Invalidation" — because the SQL alone does not say which model or shape the rows come back in; warm a queryset's result under `result_cache_key()`, not `make_key()`.

### Get / Set

```python
# Get a cached result (returns None on miss)
result = await cache.get(key)

# Cache a result with TTL
await cache.set(key, value, ttl=120)

# Cache with default TTL
await cache.set(key, value)  # Uses default_ttl from configuration
```

### Invalidation

```python
# Invalidate all cached queries for a table in the default database
# Also cascades to tables with FK dependencies
await cache.invalidate_table("users")

# ... or for the table in another database
await cache.invalidate_table("events", database=get_connections()["analytics"])

# Invalidate queries involving a specific row
# Under version-based caching, this bumps the table version
await cache.invalidate_row("users", 42)

# Invalidate everything (all tables, all queries)
await cache.invalidate_all()
```

### Table-Level Invalidation Cascade

When you invalidate a table, all dependent tables are also invalidated:

```python
# Given: Product has FK to Category
# invalidate_table("categories") bumps:
#   - categories version (invalidates category queries)
#   - products version (invalidates product queries)
await cache.invalidate_table("categories")
```

### Row-Level Invalidation

Row-level invalidation bumps the table version (since version-keyed entries cannot be selectively invalidated) but tracks the event separately in statistics for monitoring:

```python
await cache.invalidate_row("users", 42)
# Bumps users version + dependent table versions
# Stats: row_invalidations += 1
```

### Cache Control

```python
# Disable caching globally (queries bypass cache)
cache.enabled = False

# Re-enable caching
cache.enabled = True

# Clear all cached data and start a fresh generation
await cache.clear()
```

## Cache Warming

Pre-populate the cache with known-hot queries:

```python
cache = get_query_cache()

# Warm a specific cache entry
await cache.warm(key, value, ttl=300)


# Warm pattern: run queries at startup
async def warm_cache():
    """Pre-populate cache with frequently accessed data."""
    # These queries will be cached automatically
    await Product.objects.cache(ttl=600).filter(featured=True).all()
    await Category.objects.cache(ttl=3600).all()
    await Setting.objects.cache(ttl=3600).all()
```

### Startup Cache Warming

```python
from hyperdjango import HyperApp

app = HyperApp()


@app.on_startup
async def startup():
    configure_query_cache(
        backend=LocMemCache(max_size=10000),
        default_ttl=60,
    )
    await warm_cache()
```

## Cache Statistics

Track cache performance with built-in statistics:

```python
cache = get_query_cache()
stats = cache.stats

# Hit/miss tracking
stats.hits  # Number of cache hits
stats.misses  # Number of cache misses
stats.hit_rate  # Hit ratio (0.0 to 1.0)
stats.total_requests  # hits + misses

# Write tracking
stats.sets  # Number of cache writes

# Invalidation tracking
stats.invalidations  # Total invalidation events
stats.table_invalidations  # Table-level invalidation count
stats.row_invalidations  # Row-level invalidation count

# Reset all counters
stats.reset()
```

### Monitoring Cache Performance

```python
@app.route("/admin/cache-stats")
async def cache_stats_view(request):
    cache = get_query_cache()
    stats = cache.stats
    return Response.json(
        {
            "hit_rate": f"{stats.hit_rate:.1%}",
            "hits": stats.hits,
            "misses": stats.misses,
            "total_requests": stats.total_requests,
            "sets": stats.sets,
            "invalidations": stats.invalidations,
            "table_invalidations": stats.table_invalidations,
            "row_invalidations": stats.row_invalidations,
            "table_versions": cache.get_table_versions(),
        }
    )
```

### Interpreting Hit Rate

| Hit Rate | Interpretation | Action                                                    |
| -------- | -------------- | --------------------------------------------------------- |
| > 90%    | Excellent      | Cache is working well                                     |
| 70-90%   | Good           | Consider increasing TTL for stable data                   |
| 50-70%   | Moderate       | Review invalidation patterns, may be too aggressive       |
| < 50%    | Poor           | Data changes too frequently for caching, or TTL too short |

## Cache Bypass for Fresh Queries

When you need guaranteed-fresh data, bypass the cache:

```python
# Option 1: Temporarily disable caching
cache = get_query_cache()
cache.enabled = False
fresh_data = await User.objects.filter(active=True).all()
cache.enabled = True


# Option 2: Don't use .cache() and don't set Meta.cache_ttl_seconds
# Queries without caching configuration are never cached
class TransientData(Model):
    class Meta:
        table = "transient_data"
        # No cache_ttl_seconds — queries always hit the database


# Option 3: Invalidate before reading
await cache.invalidate_table("users")
fresh_users = await User.objects.cache(ttl=60).filter(active=True).all()
```

## Manual Invalidation

For bulk operations or raw SQL that bypasses ORM signals:

```python
from hyperdjango.query_cache import get_query_cache
from hyperdjango.database import get_db

cache = get_query_cache()
db = get_db()

# Raw SQL update (doesn't trigger post_save signal)
await db.execute(
    "UPDATE products SET price = price * 1.1 WHERE category_id = $1", (cat_id,)
)

# Manually invalidate since signals didn't fire
await cache.invalidate_table("products")

# Bulk delete via raw SQL
await db.execute("DELETE FROM sessions WHERE expires_at < NOW()")
await cache.invalidate_table("sessions")
```

Without `database=` the table invalidated is the one in the process default database. A raw write through another connection names it: `await cache.invalidate_table("events", database=analytics_db)`.

## Dependency Registration

FK dependencies are registered automatically when models are defined. For manual registration (custom dependencies, views, etc.):

```python
cache = get_query_cache()

# Register: changes to "categories" should invalidate "products" cache
cache.dependencies.register_dependency("products", "categories")

# Query dependencies
dependents = cache.dependencies.get_dependents("categories")
# Returns: {"products"}

# Get all affected tables (table + dependents)
affected = cache.dependencies.get_all_affected_tables("categories")
# Returns: {"categories", "products"}

# Clear all registered dependencies
cache.dependencies.clear()
```

### Automatic FK Registration

When a model with foreign keys is registered with the query cache, dependencies are auto-detected:

```python
class Category(Model):
    class Meta:
        table = "categories"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


class Product(Model):
    class Meta:
        table = "products"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    category_id: int = Field(foreign_key=Category)


# When Product is registered:
# cache.dependencies.register_dependency("products", "categories")
# Now: write to categories → invalidates both categories AND products cache
```

## Invalidation Cascade Example

A complete walkthrough of how invalidation cascades work:

```python
# Models
class Category(Model):
    class Meta:
        table = "categories"
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


class Product(Model):
    class Meta:
        table = "products"
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    category_id: int = Field(foreign_key=Category)


# Step 1: Query products (cached at products v0)
products = await Product.objects.filter(category_id=1).all()
# Cache key: qc:products:v0:{hash}

# Step 2: Query categories (cached at categories v0)
categories = await Category.objects.all()
# Cache key: qc:categories:v0:{hash}

# Step 3: Update a category
category = await Category.objects.get(id=1)
category.name = "Updated Name"
await category.save()
# post_save signal fires:
#   1. categories version bumped: 0 → 1
#   2. products version bumped: 0 → 1 (FK dependency)

# Step 4: Query products again (cache miss — version changed)
products = await Product.objects.filter(category_id=1).all()
# New cache key: qc:products:v1:{hash} — different from v0, so cache miss
# Fresh data fetched from database and cached at v1
```

## Global Access

```python
from hyperdjango.query_cache import (
    get_query_cache,
    set_query_cache,
    configure_query_cache,
    QueryCacheManager,
)

# Get the global singleton (creates a default if none configured)
cache = get_query_cache()

# Replace with a custom instance
manager = QueryCacheManager(backend=my_backend, default_ttl=120)
set_query_cache(manager)

# Configure with convenience function (creates and sets)
cache = configure_query_cache(backend=my_backend, default_ttl=120)
```

## Table Version Diagnostics

Inspect current version counters to understand invalidation patterns:

```python
cache = get_query_cache()

# Get the table version counters of the default database (or database=db)
versions = cache.get_table_versions()
# {"users": 5, "products": 12, "categories": 3, "orders": 47}

# High version numbers indicate frequent writes (and frequent invalidation)
for table, version in sorted(versions.items(), key=lambda x: -x[1]):
    print(f"{table}: v{version}")
```

Tables with very high version numbers relative to others may not benefit from caching (too many invalidations). Consider:

- Removing `cache_ttl_seconds` for high-churn tables
- Using shorter TTLs for moderate-churn tables
- Using longer TTLs for low-churn reference data

## Practical Patterns

### Reference Data Caching

Cache rarely-changing reference data with long TTLs:

```python
class Country(Model):
    class Meta:
        table = "countries"
        cache_ttl_seconds = 86400  # 24 hours


class Currency(Model):
    class Meta:
        table = "currencies"
        cache_ttl_seconds = 3600  # 1 hour


class Setting(Model):
    class Meta:
        table = "settings"
        cache_ttl_seconds = 600  # 10 minutes
```

### Hot Query Caching

Cache specific expensive queries:

```python
# Dashboard stats — cached 5 minutes
stats = await Order.objects.cache(ttl=300).aggregate(
    total=Count("id"),
    revenue=Sum("amount"),
)

# Product listing — cached 1 minute
products = (
    await Product.objects.cache(ttl=60)
    .filter(
        active=True,
    )
    .order_by("-created_at")
    .limit(50)
)
```

### Cache-Aside for Complex Queries

For queries involving raw SQL or complex logic, use the cache API directly:

```python
cache = get_query_cache()

key = await cache.make_key("dashboard", "custom_stats_query", ())
result = await cache.get(key)

if result is None:
    db = get_db()
    result = await db.query("""
        SELECT
            date_trunc('day', created_at) as day,
            COUNT(*) as orders,
            SUM(amount) as revenue
        FROM orders
        WHERE created_at > NOW() - INTERVAL '30 days'
        GROUP BY 1
        ORDER BY 1
    """)
    await cache.set(key, result, ttl=300)
```

## Reference

### Imports

```python
from hyperdjango.query_cache import (
    QueryCacheManager,  # Cache manager class
    CacheStats,  # Statistics dataclass
    DependencyTracker,  # FK dependency tracker
    get_query_cache,  # Get global singleton
    set_query_cache,  # Set global singleton
    configure_query_cache,  # Configure and set
)
```

### QueryCacheManager API

| Method                                      | Returns             | Description                     |
| ------------------------------------------- | ------------------- | ------------------------------- |
| `make_key(table, sql, params, database=None)` | `str`             | Generate versioned cache key    |
| `make_multi_table_key(tables, sql, params, database=None)` | `str` | Multi-table versioned key       |
| `get(key)`                                  | `Any \| None`       | Get cached result               |
| `set(key, value, ttl)`                      | None                | Cache a result                  |
| `invalidate_table(table, database=None)`    | None                | Invalidate table + dependents   |
| `invalidate_row(table, pk, database=None)`  | None                | Invalidate by row               |
| `invalidate_all()`                          | None                | Invalidate everything           |
| `register_model(model_class)`               | None                | Register FK dependencies        |
| `warm(key, value, ttl)`                     | None                | Pre-populate cache              |
| `get_table_versions(database=None)`         | `dict[str, int]`    | One database's version counters |
| `clear()`                                   | None                | Clear all data + reset versions |
| `enabled`                                   | `bool`              | Get/set enabled state           |
| `stats`                                     | `CacheStats`        | Access statistics               |
| `dependencies`                              | `DependencyTracker` | Access dependency tracker       |

### CacheStats Fields

| Field                 | Type    | Description               |
| --------------------- | ------- | ------------------------- |
| `hits`                | `int`   | Cache hit count           |
| `misses`              | `int`   | Cache miss count          |
| `hit_rate`            | `float` | `hits / (hits + misses)`  |
| `total_requests`      | `int`   | `hits + misses`           |
| `sets`                | `int`   | Cache write count         |
| `invalidations`       | `int`   | Total invalidation events |
| `table_invalidations` | `int`   | Table-level invalidations |
| `row_invalidations`   | `int`   | Row-level invalidations   |
| `reset()`             | None    | Reset all counters to 0   |

### DependencyTracker API

| Method                                | Returns    | Description                  |
| ------------------------------------- | ---------- | ---------------------------- |
| `register_dependency(source, target)` | None       | source has FK to target      |
| `get_dependents(table)`               | `set[str]` | Tables with FK to this table |
| `get_all_affected_tables(table)`      | `set[str]` | Table + all dependents       |
| `clear()`                             | None       | Clear all dependencies       |
