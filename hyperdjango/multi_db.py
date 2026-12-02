"""
Multi-database routing — manage multiple named database connections.

Supports read replicas, per-model database binding, and explicit database
selection via QuerySet.using().

Usage:
    from hyperdjango.multi_db import ConnectionManager, DatabaseRouter

    # Register named connections
    connections = ConnectionManager()
    await connections.configure({
        "default": "postgres://localhost/myapp",
        "replica": "postgres://replica-host/myapp",
        "analytics": "postgres://analytics-host/warehouse",
    })

    # Route reads to replica, writes to primary
    class MyRouter(DatabaseRouter):
        def db_for_read(self, model):
            return "replica"
        def db_for_write(self, model):
            return "default"

    connections.router = MyRouter()

    # Per-model binding
    class AnalyticsEvent(Model):
        class Meta:
            table = "events"
            database = "analytics"

    # Explicit selection
    users = await User.objects.using("replica").filter(active=True).all()
"""

import contextlib
import threading

from hyperdjango.database import (
    Database,
    register_pool_for_sampling,
    set_db,
    unregister_pool_for_sampling,
)
from hyperdjango.immortal import ProcessSlot, immortal, pin_class

# ---------------------------------------------------------------------------
# Connection Manager — named database pool registry
# ---------------------------------------------------------------------------


#: A named database's config dict, as :meth:`ConnectionManager.configure`
#: takes it: :class:`Database`'s own parameters.
type DatabaseConfig = dict[str, str | int | None]

#: The keys a config dict may carry -- :class:`Database`'s parameters.
DATABASE_CONFIG_KEYS: frozenset[str] = frozenset(
    {"url", "min_size", "max_size", "search_path"}
)

#: Keys other libraries spell that mean one of ours, refused naming ours.
_CONFIG_KEY_INSTEAD: frozendict[str, str] = frozendict(
    {
        "pool_size": "max_size",
        "max_connections": "max_size",
        "min_connections": "min_size",
        "dsn": "url",
    }
)


def database_arguments(
    name: str, config: str | DatabaseConfig
) -> tuple[str, dict[str, int | str | None]]:
    """``(url, Database keyword arguments)`` for database ``name``'s config;
    ValueError naming the database and the key for a key that is not one of
    :data:`DATABASE_CONFIG_KEYS`, a missing ``url``, or a value of the wrong
    type."""
    if isinstance(config, str):
        return config, {}
    unknown = sorted(set(config) - DATABASE_CONFIG_KEYS)
    if unknown:
        key = unknown[0]
        instead = _CONFIG_KEY_INSTEAD.get(key)
        hint = (
            f"write {instead!r}"
            if instead
            else f"the keys are {', '.join(sorted(DATABASE_CONFIG_KEYS))}"
        )
        raise ValueError(
            f"databases[{name!r}] has the key {key!r}, which is not a Database "
            f"parameter: {hint}"
        )
    url = config.get("url")
    if not isinstance(url, str) or not url:
        raise ValueError(f"databases[{name!r}] names no 'url'")
    sizes: dict[str, int | str | None] = {}
    for key in ("min_size", "max_size"):
        value = config.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            raise ValueError(
                f"databases[{name!r}][{key!r}] is {value!r}; an int, or unsaid "
                "for the platform's sizing"
            )
        sizes[key] = value
    search_path = config.get("search_path", "")
    if not isinstance(search_path, str):
        raise ValueError(
            f"databases[{name!r}]['search_path'] is {search_path!r}; a str"
        )
    sizes["search_path"] = search_path
    return url, sizes


class ConnectionManager:
    """Manages multiple named database connections.

    Each connection is a Database instance with its own pool.
    The "default" connection is used when no explicit database is specified.
    """

    def __init__(self):
        self._databases: dict[str, Database] = {}
        self._configs: dict[str, str] = {}
        self.router: DatabaseRouter | None = None

    async def configure(self, databases: dict[str, str | DatabaseConfig]):
        """Configure and connect to multiple databases.

        Args:
            databases: Dict of name -> URL string or config dict.
                Config dict keys: ``url`` (required), ``min_size``,
                ``max_size``, ``search_path`` -- :class:`Database`'s own
                parameters. An unsaid size is the platform's
                (``capacity.resolve_pool_size``: never below the worker
                count, the regime that refuses ``PoolUndersized``), never a
                number of this method's own; any other key is refused by name
                before a pool opens (``pool_size`` names ``max_size``).
        """
        # Every config is checked before any pool opens: a refused key in the
        # third database must not leave the first two connected.
        planned = [
            (name, *database_arguments(name, c)) for name, c in databases.items()
        ]
        # Open every pool first, tracking what THIS call opened. If any
        # connect() fails, close the pools we already opened before re-raising
        # — otherwise a partial failure leaks live connections that no longer
        # have any owner. Registration is all-or-nothing for this batch.
        opened: list[tuple[str, str, Database]] = []
        try:
            for name, url, sizes in planned:
                db = Database(url, **sizes)
                await db.connect()
                opened.append((name, url, db))
        except Exception:
            for _name, _url, db in opened:
                with contextlib.suppress(Exception):
                    await db.disconnect()
            raise

        for name, url, db in opened:
            # A named connection is the process's, as the default one is once
            # set_db installs it: every cached read routed here reads its
            # cache source off it, so it is pinned the same way.
            db.pin_process_lifetime()
            self._databases[name] = db
            self._configs[name] = url
            # Saturation on a replica pool is invisible unless it is sampled:
            # the default sampler sees only the module-global pool, so a read
            # pool could sit at its waiter limit while the pool dashboard —
            # which is the primary's — stayed green.
            register_pool_for_sampling(name, db)

        # Set the default global db
        if "default" in self._databases:
            set_db(self._databases["default"])

    def pin_process_lifetime(self) -> None:
        """Pin this manager and its connection table, once installed.

        Every queryset resolves its database through the installed manager —
        ``get_connections()``, then the table of named connections — including
        on a query-cache hit, which must name the database it reads before it
        can find the entry. Each is an object every request thread reads, and
        an ordinary one is a reference count they all write. The table is
        mutated in place and never rebound, so the pinned dict is the one every
        later read sees. Idempotent.
        """
        immortal(self)
        immortal(self._databases)

    def __getitem__(self, name: str) -> Database:
        """Get a database connection by name."""
        if name not in self._databases:
            raise KeyError(
                f"Database '{name}' not configured. "
                f"Available: {', '.join(self._databases.keys())}"
            )
        return self._databases[name]

    def __contains__(self, name: str) -> bool:
        return name in self._databases

    @property
    def databases(self) -> dict[str, Database]:
        """All configured databases."""
        return dict(self._databases)

    def get(self, name: str, default: Database | None = None) -> Database | None:
        """Get a database connection by name, or default."""
        return self._databases.get(name, default)

    def resolve_for_read(self, model_class=None) -> Database:
        """Resolve which database to use for reads.

        Priority:
        1. model_class.Meta.database (if set)
        2. router.db_for_read(model_class) (if router configured)
        3. "default"
        """
        # Check per-model binding
        if model_class is not None:
            # dynamic-attr: probing an arbitrary caller-supplied ``model_class`` for an optional ``_meta`` (it may be a non-Model object)
            meta = getattr(model_class, "_meta", None)
            if meta and hasattr(meta, "database") and meta.database:
                return self[meta.database]

        # Check router
        if self.router is not None and model_class is not None:
            db_name = self.router.db_for_read(model_class)
            if db_name is not None:
                return self[db_name]

        return self["default"]

    def resolve_for_write(self, model_class=None) -> Database:
        """Resolve which database to use for writes.

        Priority:
        1. model_class.Meta.database (if set)
        2. router.db_for_write(model_class) (if router configured)
        3. "default"
        """
        if model_class is not None:
            # dynamic-attr: probing an arbitrary caller-supplied ``model_class`` for an optional ``_meta`` (it may be a non-Model object)
            meta = getattr(model_class, "_meta", None)
            if meta and hasattr(meta, "database") and meta.database:
                return self[meta.database]

        if self.router is not None and model_class is not None:
            db_name = self.router.db_for_write(model_class)
            if db_name is not None:
                return self[db_name]

        return self["default"]

    async def close_all(self):
        """Close all database connections."""
        for name, db in self._databases.items():
            # Deregistered before the close so the gauges cannot keep serving
            # a closed pool's last readings, which look like a healthy idle
            # pool rather than an absent one.
            unregister_pool_for_sampling(name)
            await db.disconnect()
        self._databases.clear()
        self._configs.clear()


# ---------------------------------------------------------------------------
# Database Router — route reads/writes to different databases
# ---------------------------------------------------------------------------


class DatabaseRouter:
    """Base class for database routers.

    Override db_for_read() and db_for_write() to control routing.
    Return None to fall through to the next router or default.
    """

    def db_for_read(self, model) -> str | None:
        """Return the database alias to use for reads, or None for default."""
        return None

    def db_for_write(self, model) -> str | None:
        """Return the database alias to use for writes, or None for default."""
        return None

    def allow_relation(self, obj1, obj2) -> bool | None:
        """Return True/False to allow/deny cross-db relations, None to defer."""
        return None

    def allow_migrate(self, db: str, model) -> bool | None:
        """Return True/False to allow/deny migration, None to defer."""
        return None


# ---------------------------------------------------------------------------
# Built-in routers
# ---------------------------------------------------------------------------


class PrimaryReplicaRouter(DatabaseRouter):
    """Routes all reads to a replica, all writes to primary (default).

    Args:
        replica: Name of the replica database (default: "replica")
        primary: Name of the primary database (default: "default")
    """

    def __init__(self, replica: str = "replica", primary: str = "default"):
        self.replica = replica
        self.primary = primary

    def db_for_read(self, model) -> str:
        return self.replica

    def db_for_write(self, model) -> str:
        return self.primary


# ---------------------------------------------------------------------------
# Global connection manager (singleton)
# ---------------------------------------------------------------------------

_connections: ProcessSlot[ConnectionManager] = immortal(ProcessSlot())
_connections_lock = threading.Lock()


def get_connections() -> ConnectionManager:
    """Get the global connection manager."""
    # Double-checked locking: a racing first-call on free-threaded Python would
    # otherwise build two managers, and callers holding different registries
    # would route to different pools. The lock publishes exactly one.
    conns = _connections.value
    if conns is not None:
        return conns
    with _connections_lock:
        if _connections.value is None:
            manager = ConnectionManager()
            manager.pin_process_lifetime()
            _connections.value = manager
        return _connections.value


def set_connections(manager: ConnectionManager | None):
    """Set the global connection manager, or clear it with ``None``.

    An installed manager is pinned before it is published (see
    :meth:`ConnectionManager.pin_process_lifetime`); ``None`` puts the module
    back to building an empty one on the next :func:`get_connections`.
    """
    if manager is not None:
        manager.pin_process_lifetime()
    _connections.value = manager


# Every queryset finds ``resolve_for_read``/``__getitem__`` on this class; a
# class statement run at import.
pin_class(ConnectionManager)
