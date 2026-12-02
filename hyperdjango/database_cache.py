"""DatabaseCache: the cache backend kept in PostgreSQL, in ``hyper_cache``.

Every process pointed at the same database shares its rows, so it is the
backend for a multi-server deployment (alone, or as a ``TwoTierCache``'s L2).
The table is ``DatabaseCacheEntry`` (``hyperdjango.query_cache_versions``),
created by ``hyper setup``; its ``value`` column is bound through that model's
JSON writer, and its expired rows go through the model's ``Meta.retention``
— from the cache's own write path (``PeriodicReap``) and from the platform
sweeper. It lives above the model layer, in its own module, because
``hyperdjango.cache`` is imported while the model layer is still loading.

Usage:
    from hyperdjango.database_cache import DatabaseCache

    cache = DatabaseCache(db)
    await cache.set("user:42", {"name": "Alice"}, ttl=300)
    user = await cache.get("user:42")
"""

from hyperdjango.cache import (
    DATABASE_BACKEND,
    DEFAULT_REAP_INTERVAL_SECONDS,
    OP_CLEAR,
    OP_DELETE,
    OP_GET,
    OP_INCR,
    OP_SET,
    QUERY_CACHE_VERSIONS_TABLE,
    PeriodicReap,
    _cache_op_kinds,
    _cache_ops,
    make_cache_key,
)
from hyperdjango.conf import get_setting
from hyperdjango.database import transaction_db
from hyperdjango.jsonvalue import require_json_value
from hyperdjango.logging import logger as _logger
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.retention import expire
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.model import stored_container_value

__all__ = ["DatabaseCache"]

#: The JSON writers of the model whose table this cache writes, read once:
#: the ``value`` column is bound through them exactly as the ORM binds it.
_ENTRY_JSON_WRITERS: dict[str, type | None] = (
    DatabaseCacheEntry.__dhi_container_writers__
)

#: Batches one write-path reap deletes at most, so a backlog is worked off
#: over several intervals instead of stalling the write that found it due.
_REAP_MAX_BATCHES = 20


def _stored_document(value: JSONValue) -> JSONValue:
    """The bind value a ``hyper_cache`` row's ``value`` column takes, or a refusal.

    The row is read back untyped, so it can give back only JSON's own values;
    anything else — a Decimal, a datetime, a UUID, an enum member, a tuple, a
    set, bytes, a key that is not a str, NaN or ±Infinity at any depth — is
    refused by name (``require_json_value``) before any SQL is sent, where
    the model writer would have spelled it as its JSON form and the untyped
    read handed back a str. What passes is bound exactly as the ORM binds the
    model's column (``stored_container_value`` over ``DatabaseCacheEntry``'s
    JSON writers): a scalar as its JSON text, so ``"12"`` stays the string,
    ``"done"`` is a JSON string rather than invalid JSON and ``0.0`` stays a
    float; a dict or list serialized by the driver. One spelling of the
    column, whichever path wrote the row.
    """
    require_json_value(value, "DatabaseCache value")
    return stored_container_value(_ENTRY_JSON_WRITERS, "value", value)


class DatabaseCache:
    """PostgreSQL UNLOGGED table cache.

    Multi-server coordination via shared PostgreSQL.
    UNLOGGED tables skip WAL writes for fast ephemeral data.

    Two-column value design:
    - value (JSONB): structured data — pg.zig returns native Python objects on read
    - counter (BIGINT): atomic integer counters — clean SQL arithmetic, no casting

    A value is stored as a jsonb document and read back untyped, so this
    cache holds JSON's own values only: None, bool, int, float, str, list and
    dict with str keys. ``set`` and ``get_or_set`` refuse anything else (a
    Decimal, a datetime, a UUID, an enum member, a tuple, NaN ...) by name
    rather than store its text and hand back a str; convert such a value to
    its JSON form explicitly at the call site. ``LocMemCache`` holds any
    object as itself.

    ``is_process_shared`` is True. Every process pointed at the same database
    sees the same rows, so a fact stored here is one fact for the whole
    deployment — which is what lets a subsystem whose VALUES live here keep the
    counters that decide those values' freshness here too, rather than in one
    process's memory where the other processes cannot see them.
    """

    is_process_shared: bool = True

    def __init__(
        self,
        db,
        default_ttl: int | None = None,
        *,
        reap_interval_seconds: float = DEFAULT_REAP_INTERVAL_SECONDS,
    ):
        self.db = db
        self.default_ttl = (
            default_ttl if default_ttl is not None else get_setting("CACHE_TTL_SECONDS")
        )
        self._is_async = True
        # Expired rows are deleted from the write path, once per interval —
        # see PeriodicReap.
        self._reap = PeriodicReap(reap_interval_seconds)

    async def _reap_expired(self) -> None:
        """Run :meth:`cleanup` when it is due, never inside a transaction.

        Inside the caller's transaction the DELETE would ride it (and roll
        back with it), so the reap waits for a write made outside one. A reap
        that fails is logged and costs nothing but the rows it would have
        deleted: the write it follows has already landed.
        """
        if transaction_db(self.db) is not None or not self._reap.due():
            return
        try:
            await expire(DatabaseCacheEntry, max_batches=_REAP_MAX_BATCHES, db=self.db)
        # blind-except: the cache write this follows has succeeded; a failed
        # sweep of OTHER keys' expired rows must not turn it into an error. The
        # next interval retries, and the failure is logged with its cause.
        except Exception:
            _logger.exception("hyper_cache expired-row reap failed")

    async def get(self, key: str, default: JSONValue = None) -> JSONValue:
        """Get a value by key. Returns default if missing or expired."""
        full_key = make_cache_key(key)
        row = await self.db.query_one(
            "SELECT value, counter FROM hyper_cache WHERE key = $1 AND expires_at > NOW()",
            full_key,
        )
        _cache_op_kinds.inc_tuple((DATABASE_BACKEND, OP_GET))
        if row is None:
            _cache_ops.inc_tuple((DATABASE_BACKEND, "miss"))
            return default
        _cache_ops.inc_tuple((DATABASE_BACKEND, "hit"))
        val = row["value"] if isinstance(row, dict) else row[0]
        ctr = row["counter"] if isinstance(row, dict) else row[1]
        # counter column takes priority when set (from incr)
        if ctr is not None:
            return ctr
        return val

    async def set(self, key: str, value: JSONValue, ttl: int | None = None):
        """Set a value with optional TTL in seconds."""
        full_key = make_cache_key(key)
        ttl = ttl if ttl is not None else self.default_ttl
        json_val = _stored_document(value)
        _cache_op_kinds.inc_tuple((DATABASE_BACKEND, OP_SET))
        await self.db.execute(
            "INSERT INTO hyper_cache (key, value, counter, expires_at) "
            "VALUES ($1, $2, NULL, NOW() + $3 * INTERVAL '1 second') "
            "ON CONFLICT (key) DO UPDATE SET value = $2, counter = NULL, "
            "expires_at = NOW() + $3 * INTERVAL '1 second'",
            full_key,
            json_val,
            int(ttl),
        )
        await self._reap_expired()

    async def delete(self, key: str) -> bool:
        """Delete a key. Returns True if it existed."""
        full_key = make_cache_key(key)
        _cache_op_kinds.inc_tuple((DATABASE_BACKEND, OP_DELETE))
        # execute() returns the affected-row count: non-zero iff the key existed.
        return (
            await self.db.execute("DELETE FROM hyper_cache WHERE key = $1", full_key)
            != 0
        )

    async def clear(self):
        """Clear all cached entries."""
        _cache_op_kinds.inc_tuple((DATABASE_BACKEND, OP_CLEAR))
        await self.db.execute("DELETE FROM hyper_cache")

    async def has(self, key: str) -> bool:
        """Check if a key exists and is not expired."""
        full_key = make_cache_key(key)
        row = await self.db.query_val(
            "SELECT 1 FROM hyper_cache WHERE key = $1 AND expires_at > NOW()",
            full_key,
        )
        return row is not None

    async def count(self) -> int:
        """Count non-expired entries."""
        return await self.db.query_val(
            "SELECT COUNT(*) FROM hyper_cache WHERE expires_at > NOW()"
        )

    async def cleanup(self) -> int:
        """Delete every expired entry now; returns how many went.

        The same batched deletion the retention sweeper and the write path's
        reap run for ``DatabaseCacheEntry``'s ``Meta.retention``, carried to
        the end rather than a bounded number of batches.
        """
        return await expire(DatabaseCacheEntry, db=self.db)

    async def get_or_set(
        self, key: str, default_func, ttl: int | None = None
    ) -> JSONValue:
        """Get value or compute and set it if missing.

        Race-safe: on cache miss, uses INSERT...ON CONFLICT...RETURNING to
        atomically store the computed value. If another connection inserts
        between the SELECT and INSERT, the existing unexpired value wins
        (no unnecessary overwrite).
        """
        full_key = make_cache_key(key)
        ttl = ttl if ttl is not None else self.default_ttl

        # Phase 1: check cache
        row = await self.db.query_one(
            "SELECT value, counter FROM hyper_cache "
            "WHERE key = $1 AND expires_at > NOW()",
            full_key,
        )
        if row is not None:
            ctr = row["counter"] if isinstance(row, dict) else row[1]
            if ctr is not None:
                return ctr
            return row["value"] if isinstance(row, dict) else row[0]

        # Phase 2: compute and store atomically
        value = default_func()
        json_val = _stored_document(value)

        # INSERT...ON CONFLICT with expiry-aware update + RETURNING.
        # If another connection inserted a valid value between Phase 1 and 2,
        # we preserve their value (CASE WHEN expires_at > NOW()).
        row = await self.db.query_one(
            "INSERT INTO hyper_cache (key, value, counter, expires_at) "
            "VALUES ($1, $2, NULL, NOW() + $3 * INTERVAL '1 second') "
            "ON CONFLICT (key) DO UPDATE SET "
            "  value = CASE WHEN hyper_cache.expires_at <= NOW() "
            "    THEN EXCLUDED.value ELSE hyper_cache.value END, "
            "  counter = CASE WHEN hyper_cache.expires_at <= NOW() "
            "    THEN NULL ELSE hyper_cache.counter END, "
            "  expires_at = CASE WHEN hyper_cache.expires_at <= NOW() "
            "    THEN EXCLUDED.expires_at ELSE hyper_cache.expires_at END "
            "RETURNING value, counter",
            full_key,
            json_val,
            int(ttl),
        )
        await self._reap_expired()
        if row:
            ctr = row["counter"] if isinstance(row, dict) else row[1]
            if ctr is not None:
                return ctr
            # The RETURNING value is JSONB — if another thread won the race,
            # we get their value. Parse it back since we can't distinguish.
            stored = row["value"] if isinstance(row, dict) else row[0]
            return stored
        return value

    async def get_many(self, keys: list[str]) -> dict[str, JSONValue]:
        """Get multiple values by keys."""
        if not keys:
            return {}
        full_keys = [make_cache_key(k) for k in keys]
        # Reverse map: full_key -> original key
        reverse_map = dict(zip(full_keys, keys))
        placeholders = ", ".join(f"${i + 1}" for i in range(len(full_keys)))
        rows = await self.db.query(
            f"SELECT key, value, counter FROM hyper_cache "
            f"WHERE key IN ({placeholders}) AND expires_at > NOW()",
            *full_keys,
        )
        result = {}
        for row in rows:
            row_key = row["key"] if isinstance(row, dict) else row[0]
            original_key = reverse_map.get(row_key, row_key)
            ctr = row["counter"] if isinstance(row, dict) else row[2]
            if ctr is not None:
                result[original_key] = ctr
            else:
                result[original_key] = row["value"] if isinstance(row, dict) else row[1]
        return result

    async def set_many(self, mapping: dict[str, JSONValue], ttl: int | None = None):
        """Set multiple key-value pairs."""
        for key, value in mapping.items():
            await self.set(key, value, ttl)

    async def delete_many(self, keys: list[str]):
        """Delete multiple keys."""
        if not keys:
            return
        full_keys = [make_cache_key(k) for k in keys]
        placeholders = ", ".join(f"${i + 1}" for i in range(len(full_keys)))
        await self.db.execute(
            f"DELETE FROM hyper_cache WHERE key IN ({placeholders})",
            *full_keys,
        )

    async def incr(self, key: str, delta: int = 1) -> int:
        """Atomic increment. Creates key with delta if missing.

        Uses dedicated BIGINT counter column — clean atomic SQL, no type casting.
        """
        full_key = make_cache_key(key)
        ttl_seconds = int(self.default_ttl)
        _cache_op_kinds.inc_tuple((DATABASE_BACKEND, OP_INCR))
        # Expiry-aware upsert (mirrors set()/get_or_set()): if the existing row
        # is already expired, RESET the counter to `delta` and stamp a fresh
        # expires_at instead of incrementing a stale value forever. Without this,
        # an expired counter keeps climbing from its old value while get()/has()
        # (which filter on expires_at > NOW()) report it as gone.
        row = await self.db.query_one(
            "INSERT INTO hyper_cache (key, value, counter, expires_at) "
            "VALUES ($1, NULL, $2, NOW() + $3 * INTERVAL '1 second') "
            "ON CONFLICT (key) DO UPDATE SET "
            "  counter = CASE WHEN hyper_cache.expires_at <= NOW() "
            "    THEN EXCLUDED.counter "
            "    ELSE COALESCE(hyper_cache.counter, 0) + EXCLUDED.counter END, "
            "  value = NULL, "
            "  expires_at = CASE WHEN hyper_cache.expires_at <= NOW() "
            "    THEN EXCLUDED.expires_at ELSE hyper_cache.expires_at END "
            "RETURNING counter",
            full_key,
            delta,
            ttl_seconds,
        )
        await self._reap_expired()
        if row:
            val = row["counter"] if isinstance(row, dict) else row[0]
            return int(val)
        return delta

    async def aget(self, key: str, default: JSONValue = None) -> JSONValue:
        """Async spelling of :meth:`get` — see ``LocMemCache.aget``."""
        return await self.get(key, default)

    async def aset(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        """Async spelling of :meth:`set`."""
        await self.set(key, value, ttl)

    async def aclear(self) -> None:
        """Async spelling of :meth:`clear`."""
        await self.clear()

    # ── Shared monotonic counters ──────────────────────────────────────────
    #
    # A counter read and written here is ONE counter for every process on this
    # database. That is the whole point: a subsystem whose cached values live
    # in this store can keep the counters that decide those values' freshness
    # beside them, so a bump made by one process is seen by all of them.
    #
    # The counters do NOT live in ``hyper_cache``. A version counter is only
    # correct while it only ever rises: a process that read version 5 keeps
    # computing keys at 5 or above, and results it cached under an older key
    # are still in its own store. ``clear()`` deleted every row of
    # ``hyper_cache``, the retention sweep deleted the counter rows it thought
    # idle, and the table is UNLOGGED, so a crash truncated it; each restarted
    # the counters at zero, the next writes bumped them to 1, 2, … — numbers
    # no process's key moves past — and every cached query kept serving the
    # rows it held before the writes. The counters therefore live in their own
    # logged table, ``hyper_query_cache_versions`` (``QueryCacheVersion``,
    # created by ``hyper setup`` like every other table), which nothing clears
    # and nothing expires: one row per versioned table, rising for the life
    # of the deployment.

    async def counter_incr(self, key: str, database: str) -> int:
        """Add one to a shared counter and return its new value.

        ``database`` is the version domain the counter belongs to (the
        query cache's name for the database whose table it versions, "" for
        the generation), written beside it. The key already names it; the
        column is what lets a reader of the table tell the rows apart.
        """
        slot = make_cache_key(key)
        row = await self.db.query_one(
            f"INSERT INTO {QUERY_CACHE_VERSIONS_TABLE} "  # noqa: S608 - constant table name
            "(slot, database, version, created_at, updated_at) "
            "VALUES ($1, $2, 1, NOW(), NOW()) "
            "ON CONFLICT (slot) DO UPDATE SET "
            f"version = {QUERY_CACHE_VERSIONS_TABLE}.version + 1, updated_at = NOW() "
            "RETURNING version",
            slot,
            database,
        )
        val = row["version"] if isinstance(row, dict) else row[0]
        return int(val)

    async def counter_read_many(self, keys: list[str]) -> dict[str, int]:
        """Read several shared counters in ONE round trip.

        Returns a value for every requested key; a counter that has never been
        bumped reads as 0, which is the same answer a fresh deployment gives.
        """
        if not keys:
            return {}
        slots = [make_cache_key(k) for k in keys]
        placeholders = ", ".join(f"${i + 1}" for i in range(len(slots)))
        rows = await self.db.query(
            f"SELECT slot, version FROM {QUERY_CACHE_VERSIONS_TABLE} "  # noqa: S608 - placeholders only
            f"WHERE slot IN ({placeholders})",
            *slots,
        )
        by_slot: dict[str, int] = {}
        for row in rows:
            slot = row["slot"] if isinstance(row, dict) else row[0]
            version = row["version"] if isinstance(row, dict) else row[1]
            by_slot[slot] = int(version)
        return {
            key: by_slot.get(slot, 0) for key, slot in zip(keys, slots, strict=True)
        }
