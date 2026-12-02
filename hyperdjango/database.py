"""
Database connection manager.

Uses pg.zig (native Zig PostgreSQL driver) as the primary backend.
Binary protocol, prepared statement caching, connection pooling.

No Django dependency.

Usage:
    db = Database("postgres://localhost/mydb")
    await db.connect()
    rows = await db.query("SELECT * FROM users WHERE age > $1", 18)
    await db.disconnect()

Error taxonomy — THE contract for BOTH dispatch paths:
    Every database operation here — the direct-SQL interface (`query`,
    `query_one`, `query_val`, `execute`, `execute_many`, `pipeline`, `copy_*`,
    `explain`) AND the ORM built on top of it — raises ONE typed exception
    hierarchy for a given PostgreSQL failure, classified at the native FFI
    boundary by `_classify_pg_error` (the SAME classifier the Django backend's
    cursor path uses). The direct-SQL and ORM interfaces stay separate APIs at
    different levels; only the exception TYPES are unified. The class is chosen
    by the error's SQLSTATE — never its message — each SQLSTATE class going to
    the PEP 249 category its SQL-standard meaning belongs to, and every
    instance carries `.sqlstate` (and `.constraint_name`). From
    `hyperdjango.db.pgzig_connection`:
        * DataError            — class 22 (division by zero, bad input syntax,
                                 out of range; InvalidParameterValue is 22023)
        * IntegrityError       — class 23 (unique 23505, foreign key, not null,
                                 check)
        * ProgrammingError     — class 42 and kin (syntax, undefined objects,
                                 insufficient privilege; DuplicateTable 42P07,
                                 DuplicateDatabase 42P04)
        * OperationalError     — classes 08 / 53 / 55 / 57 … (connection loss,
                                 no connection, resources, object in use);
                                 TransactionRollback for class 40
        * InternalError        — classes 24 / 25 / XX
        * NotSupportedError    — class 0A
        * DatabaseError        — the base; a failure carrying no code
    A raw `RuntimeError` from a native op therefore never reaches callers: it is
    always the typed subclass. Framework-precondition failures that are NOT a
    server-side error (e.g. "Database not connected") keep raising `RuntimeError`
    — they are not a PostgreSQL result and have no place in this hierarchy.
"""

import asyncio
import datetime
import decimal
import enum
import inspect
import ipaddress
import itertools
import math as _math
import re as _re
import string
import threading
import time as _time
import uuid as _uuid
import weakref
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from queue import SimpleQueue
from typing import Final, Protocol, TypeVar
from urllib.parse import (
    parse_qsl,
    urlparse,
    urlsplit,
)

from hyperdjango import performance as _perf_module
from hyperdjango import profiling as _prof_module
from hyperdjango._hyperdjango_native import (
    _db_cancel,
    _db_cancel_begin,
    _db_cancel_end,
    _db_clear_stmt_cache,
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_copy_from,
    _db_copy_to,
    _db_driver_stats,
    _db_exec_many,
    _db_execute,
    _db_get_last_columns,
    _db_mark_per_op_thread,
    _db_pipeline,
    _db_pool_stats,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_extension_types,
    _db_register_hstore,
    _db_register_jsonb_type,
    _db_register_query,
    _db_register_vector,
    _db_take_driver_notes,
    _db_thread_holds_conn,
)
from hyperdjango._lazy import SafeLazy
from hyperdjango.boundedmap import BoundedMap, ThreadBoundedMap
from hyperdjango.conf import (
    DEFAULT_SLOW_QUERY_THRESHOLD_MS,
    fill_url_auth,
    split_search_path,
    unsplit_url,
    validate_search_path,
)
from hyperdjango.conf import get_setting as _get_setting
from hyperdjango.conf import parse_bool as _parse_bool
from hyperdjango.connparams import database_identity
from hyperdjango.db.pgzig_connection import DatabaseError, Jsonb, _classify_pg_error
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger
from hyperdjango.native import _tls_get, _tls_set, fast_json_loads, json_dumps_bind
from hyperdjango.pool import HeartbeatStats, PoolHeartbeat
from hyperdjango.poolprobe import SOURCE_DATABASE
from hyperdjango.poolprobe import arm as _arm_pool_probe
from hyperdjango.poolsize import db_offload_worker_count, resolve_pool_capacity
from hyperdjango.profiling import SQLQuery as _SQLQuery
from hyperdjango.sqlstatement import is_ddl_statement
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstart import BlockingOffloader, platform_thread
from hyperdjango.threadstate import thread_slot
from hyperdjango.types import JSONValue

# The platform's one jsonb parameter type: a `Jsonb` binds its document
# declared jsonb on every native query path. Registered here, at import,
# because a Database — the only way to bind one — imports this module first.
_db_register_jsonb_type(Jsonb)

# The driver's entry points are process-lifetime objects every query loads by
# name. An extension function is an ordinary object with a reference count the
# loading threads share, so each is pinned once here, where it is bound.
# ``_db_mark_per_op_thread`` is called by ``hyperdjango.threadstart`` (every
# platform thread and executor thread, once, as it starts), which sits on the
# bootstrap spine and so imports it guarded; naming it here is the hard import
# that makes an extension without it fail where the database is used.
for _native_entry in (
    _db_clear_stmt_cache,
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_copy_from,
    _db_copy_to,
    _db_exec_many,
    _db_execute,
    _db_get_last_columns,
    _db_mark_per_op_thread,
    _db_pipeline,
    _db_pool_stats,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_extension_types,
    _db_register_hstore,
    _db_register_query,
    _db_register_vector,
    _db_thread_holds_conn,
):
    immortal(_native_entry)
del _native_entry

# ── Native telemetry metrics (zero cost when telemetry disabled) ───────────
#
# Registered at module load time — one FFI call each, happens once per
# process. When telemetry is disabled these are pure no-ops (one
# LOAD_GLOBAL + branch, ~20-30 ns each). When enabled they bump native
# Counter/Histogram handles via a single FFI call each.

#
# Both carry the statement KIND, because one label-free distribution puts every
# query in the process into one curve: a regression in one statement is
# invisible under the aggregate unless it moves the whole p99, and "p99 went
# from 40 ms to 180 ms after Tuesday's deploy" has no attribution at all. The
# kind is the first SQL keyword folded into a closed set — never the statement
# text and never a fingerprint, which is the unbounded-cardinality failure.

#: First SQL keyword to the metric label it counts under. A closed set: every
#: keyword outside it (DDL, COPY, SET, EXPLAIN, a leading CTE) is `other`.
_QUERY_KIND_BY_KEYWORD: frozendict[str, str] = frozendict(
    {
        "select": "select",
        "insert": "insert",
        "update": "update",
        "delete": "delete",
        "begin": "begin",
        "commit": "commit",
        "rollback": "rollback",
        "savepoint": "begin",
        "release": "commit",
    }
)

_OTHER_QUERY_KIND = "other"

#: Each kind's label tuple, built once and pinned. A memo hit hands one of these
#: back, so a query thread writes no reference count on what it receives.
_QUERY_KIND_LABELS: frozendict[str, tuple[str]] = frozendict(
    {
        kind: immortal((kind,))
        for kind in sorted({*_QUERY_KIND_BY_KEYWORD.values(), _OTHER_QUERY_KIND})
    }
)
_QUERY_KIND_LABELS_BY_KEYWORD: frozendict[str, tuple[str]] = frozendict(
    {word: _QUERY_KIND_LABELS[kind] for word, kind in _QUERY_KIND_BY_KEYWORD.items()}
)
_OTHER_QUERY_KIND_LABELS: tuple[str] = _QUERY_KIND_LABELS[_OTHER_QUERY_KIND]

#: How much of a statement is read to find its first keyword. A prefix rather
#: than the whole string: `lstrip()` on a 2 KB pretty-printed query copies the
#: whole thing, and this runs once per query when telemetry is on.
_QUERY_KIND_PREFIX = 16

#: Statement text to its label tuple, memoised per THREAD. The ORM issues a
#: small, repeating set of compiled statements, so this turns the per-query
#: cost into one dict lookup on a string whose hash CPython has already cached.
#: Bounded (FIFO) because raw SQL can be built per call. Per thread because the
#: label is a pure function of the statement: one map every query thread wrote
#: on a miss and read on a hit is a shared, evicting map (performance-ramp rule
#: 14), and a thread classifying a statement another thread already classified
#: costs one split. The bound is per thread.
_QUERY_KIND_CACHE_MAX = 512
_QUERY_KINDS: ThreadBoundedMap[str, tuple[str]] = ThreadBoundedMap(
    "database.query_kinds", _QUERY_KIND_CACHE_MAX
)
_QUERY_KINDS_SLOT: int = _QUERY_KINDS.slot


def _query_kind(sql: str) -> str:
    """The metric label for a statement, from its first keyword."""
    return _query_kind_labels(sql)[0]


def _query_kind_labels(sql: str) -> tuple[str]:
    """The label tuple for a statement's kind, memoised on the statement."""
    memo = _tls_get(_QUERY_KINDS_SLOT)
    if memo is not None:
        cached = memo.get(sql)
        if cached is not None:
            return cached
    else:
        memo = _QUERY_KINDS.mine()
    # `split(maxsplit=1)` on the prefix handles the leading whitespace and the
    # separator in one call, and treats a newline as a separator — an ORM emits
    # pretty-printed SQL and a statement's kind must not depend on its layout.
    words = sql[:_QUERY_KIND_PREFIX].split(maxsplit=1)
    word = words[0] if words else ""
    labels = _QUERY_KIND_LABELS_BY_KEYWORD.get(word.lower(), _OTHER_QUERY_KIND_LABELS)
    memo[sql] = labels
    return labels


#: Unlabelled, and deliberately so: the histogram below already carries a
#: per-kind count in its `_count` series, so a second labelled counter would be
#: the same numbers at twice the per-query FFI cost. This stays the one cheap
#: total.
_db_queries_total = _tel_metrics.Counter(
    "hyperdjango_db_queries_total",
    "Total number of database queries executed",
)
_db_query_duration_seconds = _tel_metrics.HistogramVec(
    "hyperdjango_db_query_duration_seconds",
    "Database query execution duration in seconds, by statement kind.",
    label_names=("kind",),
)
_db_slow_queries_total = _tel_metrics.CounterVec(
    "hyperdjango_db_slow_queries_total",
    "Queries slower than the slow-query threshold, by statement kind. The "
    "rate an operator alerts on; the slow-query log and the performance "
    "dashboard hold the statements themselves.",
    label_names=("kind",),
)

#: Above this, a query is counted slow. The same threshold the slow-query log
#: and the performance dashboard default to, so the counter's rate and their
#: contents describe the same set of queries.
_SLOW_QUERY_THRESHOLD_NS = DEFAULT_SLOW_QUERY_THRESHOLD_MS * 1_000_000.0

# pg.zig pool gauges — sampled by the drain worker once per tick via the
# `_sample_pool_gauges` callback registered below.
#
# These gauges expose the contention metrics so a dashboard can alert on
# saturation BEFORE it shows up as request latency. `pool_waiters` is the live
# count of threads currently blocked in `timedWait`; `pool_in_use` is the count
# of pinned connections.
#
# Every pool reports through the same seven series, distinguished by a `pool`
# label carrying its alias: the module-global pool as `pool="default"`, the
# replicas a ConnectionManager opens and any pool an application builds itself
# under their own aliases. Before the label existed, a primary/replica
# deployment exported seven numbers for the primary, none for the replicas, and
# nothing anywhere saying the numbers described one pool of several: read
# traffic could stall against a saturated read pool while the pool dashboard
# stayed green. Aliases come from settings, so the label set is
# operator-declared and bounded, and `max by (pool)` works across all of them.

_POOL_LABELS: tuple[str, ...] = ("pool",)

_pool_total_connections = _tel_metrics.GaugeVec(
    "hyperdjango_pool_total_connections",
    "Configured pool size for one named database pool.",
    _POOL_LABELS,
)
_pool_in_use_connections = _tel_metrics.GaugeVec(
    "hyperdjango_pool_in_use_connections",
    "Currently-pinned connections in one named pool.",
    _POOL_LABELS,
)
_pool_available_connections = _tel_metrics.GaugeVec(
    "hyperdjango_pool_available_connections",
    "Currently-idle connections in one named pool.",
    _POOL_LABELS,
)
_pool_waiters = _tel_metrics.GaugeVec(
    "hyperdjango_pool_waiters",
    "Threads blocked waiting for a connection from one named pool; a steady "
    "non-zero value means that pool is undersized for its callers.",
    _POOL_LABELS,
)
_pool_max_waiters = _tel_metrics.GaugeVec(
    "hyperdjango_pool_max_waiters",
    "High-water mark for blocked threads on one named pool.",
    _POOL_LABELS,
)
_pool_acquire_count_total = _tel_metrics.GaugeVec(
    "hyperdjango_pool_acquires",
    "Cumulative acquires from one named pool.",
    _POOL_LABELS,
)
_pool_timeout_count_total = _tel_metrics.GaugeVec(
    "hyperdjango_pool_timeouts",
    "Cumulative acquire timeouts on one named pool.",
    _POOL_LABELS,
)

#: Stat key in `_db_pool_stats` to the gauge vector that publishes it.
_POOL_GAUGES: frozendict[str, _tel_metrics.GaugeVec] = frozendict(
    {
        "total": _pool_total_connections,
        "in_use": _pool_in_use_connections,
        "available": _pool_available_connections,
        "waiters": _pool_waiters,
        "max_waiters": _pool_max_waiters,
        "acquire_count": _pool_acquire_count_total,
        "timeout_count": _pool_timeout_count_total,
    }
)

#: Alias under which the module-global pool reports.
DEFAULT_POOL_ALIAS = "default"

# Additional pools to sample, by alias. Held weakly: a pool that nothing else
# references is closed and gone, and a metric must never be the reason it
# stays alive.
_sampled_pools: weakref.WeakValueDictionary[str, Database] = (
    weakref.WeakValueDictionary()
)
_sampled_pools_lock = threading.Lock()


def register_pool_for_sampling(alias: str, db: Database) -> None:
    """Include a non-default pool in the periodic pool gauges.

    Called by whatever owns the extra pool — `ConnectionManager` for each
    configured alias, or an application that builds a `Database` directly.
    The default alias is ignored: the module-global pool already reports
    under the unsuffixed names.

    The pool is also told its own alias, so anything else it publishes — its
    health heartbeat — lands under the same label rather than reporting every
    replica as the default pool.
    """
    if alias == DEFAULT_POOL_ALIAS:
        return
    db.alias = alias
    with _sampled_pools_lock:
        _sampled_pools[alias] = db


def unregister_pool_for_sampling(alias: str) -> None:
    """Stop sampling a pool that has been closed."""
    with _sampled_pools_lock:
        _sampled_pools.pop(alias, None)


def _read_pool_stats(db: Database) -> dict[str, int] | None:
    """One pool's native counters, or None when there is nothing to read."""
    if db is None or db._pool_handle < 0:
        return None
    try:
        stats = _db_pool_stats(db._pool_handle)
    # blind-except: telemetry sampler must never crash the metrics drain thread; a broken or torn-down pool handle (raced against this FFI call) is skipped this cycle.
    except Exception:
        return None
    # Defensive — `stats` may be empty if the pool was just torn down
    # between the handle check and the FFI call.
    return stats or None


def _publish_pool_stats(alias: str, stats: dict[str, int]) -> None:
    """Write one pool's readings to the seven gauge vectors under its alias."""
    labels = (alias,)
    for key, gauge in _POOL_GAUGES.items():
        gauge.set_tuple(labels, int(stats.get(key, 0)))


def _sample_pool_gauges() -> None:
    """Periodic sampler — pull pg.zig pool stats into Prometheus gauges.

    Registered with the telemetry sampler registry at module load time.
    The drain worker invokes this once per drain tick (default 1.0 s).

    Skips a pool when:
      * the global default `Database` instance has not been created yet
        (early boot, or apps that build their own Database directly)
      * the pool is closed / unconfigured
      * `_db_pool_stats` raises (the underlying FFI is defensive but a
        broken handle should never crash the drain thread)

    Reads `_db` directly (NOT `get_db()`) to avoid lazily creating a
    pool just to sample it — that would cause telemetry to deadlock
    on first access. If `_db` is None we skip the default pool and still
    sample the registered ones.
    """
    stats = _read_pool_stats(_db)
    if stats is not None:
        _publish_pool_stats(DEFAULT_POOL_ALIAS, stats)
    with _sampled_pools_lock:
        extra = list(_sampled_pools.items())
    for alias, db in extra:
        pool_stats = _read_pool_stats(db)
        if pool_stats is None:
            continue
        _publish_pool_stats(alias, pool_stats)


_tel_metrics.register_sampler(_sample_pool_gauges)


# ── The driver's own counters and notes ─────────────────────────────────────
#
# The native driver counts, process-wide, the connects it gave up on (by
# reason) and the pooled connections it closed and replaced (by reason), and
# keeps a bounded ring of the notes a handshake used to print to raw stderr.
# The sampler below publishes the counts as counters and writes the notes
# through the platform's logger; a connect failure drains the notes too, so
# they reach the log whether or not telemetry is on.

_db_connect_failures_total = _tel_metrics.CounterVec(
    "hyperdjango_db_connect_failures_total",
    "Connects the database driver gave up on, by reason: dns, refused, "
    "timeout, tls, gss, server_refused (authentication, an unknown database), "
    "not_target_session (no host was the target_session_attrs asked for), other.",
    label_names=("reason",),
)
_db_connections_replaced_total = _tel_metrics.CounterVec(
    "hyperdjango_db_connections_replaced_total",
    "Pooled connections the driver closed and replaced, by reason: broken (it "
    "came back mid-statement or failed), server_closed (the server ended the "
    "session while it sat idle -- a restart, a failover, a terminated backend), "
    "lifetime (POOL_MAX_LIFETIME_SECONDS), queries (POOL_MAX_QUERIES), "
    "reset_failed (its session reset failed).",
    label_names=("reason",),
)


@dataclass(slots=True, eq=False)
class _DriverCounts:
    """The driver's cumulative counts as last published, so each sample adds
    only what grew since (the counters are the process's own, from zero)."""

    published: dict[str, dict[str, int]] = field(
        default_factory=lambda: {"connect_failures": {}, "connections_replaced": {}}
    )
    lock: threading.Lock = field(default_factory=threading.Lock)


_driver_counts = _DriverCounts()
_DRIVER_SERIES: frozendict[str, _tel_metrics.CounterVec] = frozendict(
    {
        "connect_failures": _db_connect_failures_total,
        "connections_replaced": _db_connections_replaced_total,
    }
)


def log_driver_notes() -> int:
    """Write the notes the native driver recorded since the last call through
    the platform's logger (WARNING), oldest first; how many."""
    notes, dropped = _db_take_driver_notes()
    for note in notes:
        logger.warning("database driver: {note}", note=note)
    if dropped:
        logger.warning(
            "database driver: {n} older note(s) were overwritten before they "
            "were logged",
            n=dropped,
        )
    return len(notes)


def _sample_driver() -> None:
    """Periodic sampler: publish the driver's counts and log its notes."""
    log_driver_notes()
    stats = _db_driver_stats()
    with _driver_counts.lock:
        for family, series in _DRIVER_SERIES.items():
            seen = _driver_counts.published[family]
            for reason, total in stats[family].items():
                grew = total - seen.get(reason, 0)
                if grew > 0:
                    series.inc_tuple((reason,), grew)
                    seen[reason] = total


_tel_metrics.register_sampler(_sample_driver)


# ── Pool health gauges ──────────────────────────────────────────────────────
#
# Registered the first time a heartbeat is wired, NOT at module load like
# every other metric here. A health gauge is the one series whose absence and
# whose zero mean different things: a process with no heartbeat running would
# otherwise export hyperdjango_db_pool_healthy = 0 forever, which reads as an
# unhealthy pool and would page someone. No heartbeat, no series.


@dataclass(frozen=True, slots=True)
class _PoolHealthGauges:
    """The series a running heartbeat publishes, created on first use."""

    healthy: _tel_metrics.GaugeVec
    consecutive_failures: _tel_metrics.GaugeVec
    latency_avg_us: _tel_metrics.GaugeVec
    latency_p99_us: _tel_metrics.GaugeVec

    @classmethod
    def create(cls) -> _PoolHealthGauges:
        return cls(
            healthy=_tel_metrics.GaugeVec(
                "hyperdjango_db_pool_healthy",
                "1 when the pool's last heartbeats succeeded, 0 once it has "
                "failed the configured number in a row.",
                _POOL_LABELS,
            ),
            consecutive_failures=_tel_metrics.GaugeVec(
                "hyperdjango_db_pool_heartbeat_consecutive_failures",
                "Heartbeats this pool has failed in a row; 0 while healthy.",
                _POOL_LABELS,
            ),
            latency_avg_us=_tel_metrics.GaugeVec(
                "hyperdjango_db_pool_heartbeat_latency_avg_microseconds",
                "Mean heartbeat round-trip over the latency window.",
                _POOL_LABELS,
            ),
            latency_p99_us=_tel_metrics.GaugeVec(
                "hyperdjango_db_pool_heartbeat_latency_p99_microseconds",
                "99th-percentile heartbeat round-trip over the latency window.",
                _POOL_LABELS,
            ),
        )


_health_gauges: _PoolHealthGauges | None = None
#: Heartbeats to publish, by pool alias. Held weakly for the same reason the
#: sampled pools are: a metric must never keep a closed pool alive.
_heartbeats: weakref.WeakValueDictionary[str, PoolHeartbeat] = (
    weakref.WeakValueDictionary()
)
_heartbeats_lock = threading.Lock()


def register_pool_heartbeat(alias: str, heartbeat: PoolHeartbeat) -> None:
    """Publish ``heartbeat``'s verdict under ``alias`` once per drain tick.

    Creates the health gauges on the first call and registers the sampler
    then, so a process that never runs a heartbeat exports no health series
    at all rather than a flat zero that reads as an outage.
    """
    global _health_gauges
    with _heartbeats_lock:
        _heartbeats[alias] = heartbeat
        if _health_gauges is None:
            _health_gauges = _PoolHealthGauges.create()
            _tel_metrics.register_sampler(_sample_pool_health)


def unregister_pool_heartbeat(alias: str) -> None:
    """Stop publishing a heartbeat that has been stopped."""
    with _heartbeats_lock:
        _heartbeats.pop(alias, None)


def _sample_pool_health() -> None:
    """Periodic sampler — publish each registered heartbeat's last verdict."""
    gauges = _health_gauges
    if gauges is None:
        return
    with _heartbeats_lock:
        beating = list(_heartbeats.items())
    for alias, heartbeat in beating:
        stats = heartbeat.stats()
        labels = (alias,)
        gauges.healthy.set_tuple(labels, 1 if stats.healthy else 0)
        gauges.consecutive_failures.set_tuple(labels, stats.consecutive_failures)
        gauges.latency_avg_us.set_tuple(labels, int(stats.avg_latency_ms * 1000))
        gauges.latency_p99_us.set_tuple(labels, int(stats.p99_latency_ms * 1000))


class SlowQuerySink(Protocol):
    """What ``Database`` asks of the persistent slow-query log.

    The log itself is ``hyperdjango.slow_queries.SlowQueryLog``. Its table is a
    model, and the model layer imports this module, so this module names only
    the three calls it makes and reaches the class through the factory that
    module installs (:func:`install_slow_query_log`).
    """

    def record_sync(
        self, sql: str, duration_ms: float, params: list | None = None
    ) -> None: ...

    def start_writer(self) -> None: ...

    def stop_writer(self, timeout: float = 2.0) -> None: ...


#: Builds the slow-query log for a ``Database`` that settings ask to keep one.
#: Installed by ``hyperdjango.slow_queries`` when it is imported.
_slow_query_log_factory: Callable[[Database], SlowQuerySink] | None = None


def install_slow_query_log(factory: Callable[[Database], SlowQuerySink]) -> None:
    """Install the factory ``Database`` builds its slow-query log with.

    Duplicate policy: installing the same factory again is a no-op; a
    different one raises ``ValueError`` — there is one slow-query log table,
    and a second writer for it would be a second authority over its rows.
    """
    global _slow_query_log_factory
    if _slow_query_log_factory is not None and _slow_query_log_factory is not factory:
        raise ValueError(
            "a slow-query log factory is already installed "
            f"({_slow_query_log_factory!r}); refusing {factory!r}"
        )
    _slow_query_log_factory = factory


#: The slow-query log fed by the per-query stats path, when one is configured.
#: Module-level rather than per-instance because `_record_query_stats` is a
#: static method on the query path and must reach it with one attribute load.
_slow_query_sink: SlowQuerySink | None = None


def set_slow_query_sink(sink: SlowQuerySink | None) -> None:
    """Install (or clear) the log that receives statements over the threshold.

    The slow-query counter and this log then describe the same set of
    queries: one is the rate an operator alerts on, the other is what they
    read afterwards to find out which statements those were.
    """
    global _slow_query_sink
    _slow_query_sink = sink


def _should_track_query() -> bool:
    """Return True if any active consumer wants per-query timing stats.

    Four independent consumers can request tracking; the condition is
    their disjunction:

      1. `PerformanceMiddleware` (debug dashboard, N+1 detection, /debug)
      2. `profiling.RequestProfile` (per-request flame graphs)
      3. `hyperdjango.telemetry` (native Prometheus metrics + spans)
      4. the persistent slow-query log, when one is configured

    When ALL of them are inactive (the production default), every query
    method takes the fast path: direct FFI call, no timing, no stats.
    Saves ~1 μs per query of pure-Python tracking dispatch.

    Single source of truth — any code that wants to branch on "is
    somebody observing query stats right now?" MUST call this helper
    instead of duplicating the disjunction inline. Adding a new
    consumer is a one-line change here instead of 6+ method updates.

    The profile is read from its ContextVar, which is the authority for
    which REQUEST is being profiled — not from a per-thread mirror of it,
    which answers a different question as soon as two requests share a
    thread. The latch in front of it keeps a process that never profiles
    from reading the variable at all: a ContextVar caches its answer on the
    shared variable object keyed by the reading thread, so N threads reading
    one variable write that cache on every get.
    """
    return (
        _perf_module._perf_middleware is not None
        or (
            _prof_module._profiling_ever_started
            and _prof_module._current_profile.get() is not None
        )
        or _tel_metrics.is_enabled()
        or _slow_query_sink is not None
    )


# ── Lock-free native query handles ─────────────────────────────────────────
#
# Each distinct SQL string maps to a native registry handle (see the Zig
# "Lock-free query registry" comment). With a handle, `_db_query_dicts`
# skips BOTH process-global mutexes the handle-less path takes per call
# (prep-statement name lookup + interned-column-key lookup) — critical for free-threaded
# scaling, where those mutexes reserialized every parallel query despite the
# thread-owned-connection design.
#
# The native registry is a FIXED 4096-slot append-only table, so we must NOT
# feed it unbounded one-off SQL (paginated queries, per-cardinality prefetch
# IN/ANY lists, ad-hoc user SQL) or it fills and returns -1 forever. Two
# guards keep both this dict AND the native registry bounded:
#
#   * Register only on the SECOND sighting of a SQL string. One-off SQL then
#     only ever touches `_query_seen_once` (a bounded set) and never consumes
#     a registry slot; genuinely-repeated query shapes register on reuse and
#     reap the lock-free fast path.
#   * Both structures are bounded maps (`hyperdjango.boundedmap`, FIFO): past
#     the bound the OLDEST statement gives way, so a hot query stored early is
#     re-registered once when it reaches the front, rather than every query at
#     once on a wholesale clear. We never cache a -1 result, so a transiently
#     full registry doesn't permanently poison a SQL's entry.
#
# Held shared, behind `_query_cache_lock`: the lock is the one writer (a store
# checks the bound, evicts and stores, and two of those must not interleave),
# readers take nothing — the hit is the map's own C `get`, as it was on the
# dict. Shared rather than per thread because "seen twice" is a fact about
# the PROCESS, and the registry behind it is one: per-thread maps would each
# need their own second sighting. A write happens on a first or second
# sighting only, never on a hit.
#
# Both maps live for the process and every `query()` reads the first, so both
# are pinned (a shared container read per query is a reference count every
# querying thread writes). A handle is an index into the native registry's
# fixed slots, and past the small-int cache an ordinary integer every thread
# running that statement would take a reference on; so the value stored is the
# pinned integer from `_QUERY_HANDLE_INTS`, one per slot, built once —
# re-registering after an eviction stores the same object again rather than
# pinning a new one. The SQL keys are not pinned: they are evicted (rule two
# of `hyperdjango.immortal`).
_QUERY_CACHE_MAX = 4096
#: The native registry's slot count (``MAX_REGISTERED_QUERIES`` in db.zig).
_QUERY_REGISTRY_SLOTS = 4096
_QUERY_HANDLE_INTS: tuple[int, ...] = immortal(
    tuple(immortal(i) for i in range(_QUERY_REGISTRY_SLOTS))
)
#: sql → handle (>= 0 only).
_query_handle_cache: BoundedMap[str, int] = immortal(BoundedMap(_QUERY_CACHE_MAX))
#: sql seen once, awaiting a second sighting (the value is always True).
_query_seen_once: BoundedMap[str, bool] = immortal(BoundedMap(_QUERY_CACHE_MAX))
#: The one writer of both maps above; never taken by a hit.
_query_cache_lock = immortal(threading.Lock())


def _query_handle(sql: str) -> int:
    """Return the lock-free registry handle for ``sql``, registering it only on
    its second sighting so one-off SQL never consumes a native registry slot.
    ``-1`` means "no handle" and the native dict path uses its shared locked
    caches (always correct, just not lock-free)."""
    handle = _query_handle_cache.get(sql)
    if handle is not None:
        return handle

    # Not registered yet. First sighting → remember it and use the fallback;
    # only a repeated query is worth a scarce registry slot.
    if sql not in _query_seen_once:
        with _query_cache_lock:
            _query_seen_once[sql] = True
        return -1

    # Second sighting → register now.
    handle = _db_register_query(sql)
    if handle < 0:
        # Registry full — fall back WITHOUT caching -1 (don't poison the cache
        # nor grow it with dead entries).
        return -1
    if handle < _QUERY_REGISTRY_SLOTS:
        handle = _QUERY_HANDLE_INTS[handle]
    with _query_cache_lock:
        _query_handle_cache[sql] = handle
        _query_seen_once.pop(sql, None)
    return handle


def _stmt_creates_extension(sql: str, name: str) -> bool:
    """True if ``sql`` is a ``CREATE EXTENSION`` that may install ``name``.

    Kept cheap for the hot ``execute()`` path: a normal INSERT/UPDATE/DELETE
    is rejected by the leading-token check before any full-string lowercasing
    happens. Only actual ``CREATE EXTENSION`` DDL pays for the name scan.
    """
    if not sql.lstrip()[:16].lower().startswith("create extension"):
        return False
    return name in sql.lower()


def _after_statement(handle: int, sql: str) -> None:
    """What a statement that just ran leaves the driver owing.

    The pgvector type OID only exists in pg_type *after* the extension is
    installed. ``connect()`` registers it eagerly, but a program that runs
    ``CREATE EXTENSION vector`` after connecting (the common case: a fresh
    database, a migration, or a test) would otherwise leave the OID at 0 — and
    every vector column would decode to None instead of list[float]. So it is
    re-registered the moment such a statement runs, regardless of
    connect-vs-CREATE ordering; hstore the same.

    A prepared statement is cached under its SQL TEXT, and PostgreSQL pins its
    PARAMETER type OIDs at Parse time. DDL that changes a column's type — the
    canonical `integer` → `bigint` widening, a table dropped and recreated with
    a different column type — leaves the cached statement binding the OLD type,
    and PostgreSQL reports that as an ordinary value error (`out of range for
    type integer`, `is of type numeric but expression is of type text`), not as
    one of the retryable cached-plan SQLSTATEs. Every INSERT through that
    statement text then fails for the life of the process, naming a type the
    column no longer has. So DDL drops the cache, the way the Django backend's
    cursor path does — both paths asking `is_ddl_statement` so a statement
    cannot invalidate on one interface and not the other.
    """
    if _stmt_creates_extension(sql, "vector"):
        _db_register_vector(handle)
    if _stmt_creates_extension(sql, "hstore"):
        _db_register_hstore(handle)
    if is_ddl_statement(sql):
        _db_clear_stmt_cache()


# ── Off-loop execution of blocking native queries ──────────────────────────
#
# The native `_db_query_*` / `_db_execute` calls are a fully synchronous
# PostgreSQL round-trip: the calling OS thread is busy for the query's whole
# duration, and if the pool is exhausted it parks in the native
# `pool.acquire()` timedWait. These methods are `async def`, so how they run
# depends on the ROLE of the event loop driving them:
#
#   * Thread-per-request loops (the documented HTTP model: one loop per Zig
#     worker thread, one request at a time; also tests, scripts, startup,
#     thread-mode WS). The loop drives a SINGLE flow of awaits, so a blocking
#     round-trip only stalls the very request that is waiting for it. Running
#     INLINE is optimal: no thread hop, and — critically — the query stays on
#     the calling thread, which owns exactly one pinned pool connection. This
#     is what keeps the connection budget = THREAD_POOL_SIZE + headroom
#     (see `resolve_pool_capacity`).
#
#   * MULTIPLEXING loops (the high-performance default for real concurrency:
#     the shared WebSocket event-loop pool today, the HTTP reactor tomorrow).
#     One loop drives MANY connections, so a blocking round-trip would stall
#     all of them. Such loops OFFLOAD the round-trip to a small, bounded,
#     process-wide DB executor so the loop stays responsive. Free-threaded
#     Python (3.14t, no GIL) runs the executor thread in true parallel.
#
# The offload is therefore automatic on exactly the loops that need it — it
# is not an opt-in: the default high-performance concurrency models (shared
# WS pool, reactor) flag their loops multiplexing at creation via
# `mark_loop_multiplexing`, and everything else stays inline. The executor is
# sized through the settings system (`DB_OFFLOAD_WORKERS`) and its slots are
# folded into the pool budget so it never over-subscribes PostgreSQL.
#
#   * A loop that is one INDEPENDENT flow among many in its process -- a job
#     worker of a fleet (`hyperdjango/jobs/fleet.py`) runs one loop
#     per thread, each driving its job and its heartbeat -- is flagged with an
#     offloader of its OWN (`mark_loop_multiplexing(loop, offloader=...)`). The
#     shared executor caps the whole process at its few threads and puts every
#     loop's every statement through one submit lock; measured on a 24-worker
#     fleet, the submit and its future hand-off were the largest busy frames
#     and every worker's statements queued behind 8 threads. The loop's own
#     offloader (threadstart.BlockingOffloader) is per-op too, skips the
#     concurrent.futures hand-off, and whoever builds it sizes the pool.

_T = TypeVar("_T")

# Flag set on loops that multiplex many connections: its value is the loop's
# LoopOffload. DB round-trips on such loops offload to its executor; every
# other loop runs inline.
_MULTIPLEXING_LOOP_ATTR = "_hyperdjango_multiplexing"

# Allowlist of SQL isolation levels. The value is interpolated into a BEGIN
# statement (not a bind param — PostgreSQL doesn't parametrize it), so it MUST be
# a fixed allowlisted keyword, never raw caller input.
_ISOLATION_LEVELS = frozendict(
    {
        "read_committed": "READ COMMITTED",
        "repeatable_read": "REPEATABLE READ",
        "serializable": "SERIALIZABLE",
        "read_uncommitted": "READ UNCOMMITTED",
    }
)


def _begin_statement(isolation_level: str | None) -> str:
    """Build the outermost BEGIN, optionally with an allowlisted isolation level.

    Raises ValueError for an unknown level (never interpolates raw input).
    """
    if isolation_level is None:
        return "BEGIN"
    level = _ISOLATION_LEVELS.get(isolation_level.lower())
    if level is None:
        raise ValueError(
            f"unknown isolation_level {isolation_level!r}; "
            f"choose one of {sorted(_ISOLATION_LEVELS)}"
        )
    return f"BEGIN ISOLATION LEVEL {level}"


class StatementTimeoutOutsideTransactionError(RuntimeError):
    """``set_statement_timeout`` was called with no transaction open.

    ``SET LOCAL`` outside a transaction is a no-op on the server (it warns and
    changes nothing), so a timeout set there would protect nothing.
    """


#: The largest ``statement_timeout`` PostgreSQL accepts, in milliseconds
#: (the GUC is an int; ``INT_MAX``).
STATEMENT_TIMEOUT_MAX_MS = 2_147_483_647


def statement_timeout_ms(seconds: float) -> int:
    """A statement timeout in seconds as the whole milliseconds the server takes.

    Refuses a bool (an int to Python, never a duration), a non-number, a value
    that is not finite, and anything that rounds outside ``1 ..
    STATEMENT_TIMEOUT_MAX_MS`` ms: ``0`` means "no timeout" to PostgreSQL, and
    a caller who asked for a timeout must not silently get none.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise TypeError(
            f"statement_timeout is seconds as an int or float, got "
            f"{type(seconds).__name__}: {seconds!r}"
        )
    if not _math.isfinite(seconds):
        raise ValueError(f"statement_timeout must be finite, got {seconds!r}")
    ms = round(seconds * 1000)
    if ms < 1 or ms > STATEMENT_TIMEOUT_MAX_MS:
        raise ValueError(
            f"statement_timeout {seconds!r}s is {ms} ms; it must be between 1 ms "
            f"and {STATEMENT_TIMEOUT_MAX_MS} ms"
        )
    return ms


_NESTED_STATEMENT_TIMEOUT_REFUSAL = (
    "statement_timeout can only be set on the outermost transaction, not a "
    "nested (savepoint) block: a SET LOCAL made at a savepoint outlives its "
    "RELEASE and would bound the enclosing transaction too; call "
    "db.set_statement_timeout(seconds) inside the block if that is meant"
)


def _statement_timeout_statement(seconds: float) -> str:
    """The ``SET LOCAL`` for a validated timeout; the value is an int, never text."""
    return f"SET LOCAL statement_timeout = {statement_timeout_ms(seconds)}"


@dataclass(frozen=True, slots=True)
class LoopOffload:
    """Where a multiplexing loop's blocking DB round-trips run.

    ``offloader`` None is the process-wide bounded DB offloader; an
    offloader is the loop's own (see :func:`mark_loop_multiplexing`).
    """

    offloader: BlockingOffloader | None = None

    async def run[T](
        self, op: Callable[[], T], ticket: _CancelTicket | None = None
    ) -> T:
        """``op`` on the offloader's threads, cancellable on the SERVER: a
        cancellation of the awaiting task sends PostgreSQL a CancelRequest
        for the statement ``op`` has in flight (``_CancelTicket``), so the
        statement stops rather than running on, holding its connection,
        until it ends or its ``statement_timeout``."""
        offloader = self.offloader
        if offloader is None:
            offloader = _db_offloader()
        if ticket is None:
            ticket = _CancelTicket()
        try:
            return await offloader.run(ticket.bind(op))
        except asyncio.CancelledError:
            ticket.cancel()
            raise


#: The marker every loop flagged without an executor of its own carries: one
#: object every such loop's every query reads, so pinned.
_SHARED_OFFLOAD: Final[LoopOffload] = immortal(LoopOffload())


def mark_loop_multiplexing(
    loop: asyncio.AbstractEventLoop,
    *,
    offloader: BlockingOffloader | None = None,
) -> None:
    """Flag an event loop as multiplexing many connections/requests.

    Blocking native DB round-trips on a flagged loop are offloaded to the
    bounded DB executor so one query can't stall the other connections the
    loop is driving. Called by the runtime where it owns such loops — the
    shared WebSocket event-loop pool, and (later) the HTTP reactor. Loops
    that are NOT flagged (thread-per-request HTTP, tests, scripts, startup,
    thread-mode WS) run inline, which is optimal for a single-flow loop and
    preserves the pinned-connection-per-thread budget.

    ``offloader`` gives the loop threads of its OWN, for a loop that is one
    independent flow among many in its process (a job worker of a fleet):
    its round-trips never queue behind the other loops', and they reach those
    threads through a :class:`~hyperdjango.threadstart.BlockingOffloader`
    (one queue put, one ``call_soon_threadsafe``) rather than the
    ``concurrent.futures`` hand-off -- a process-global submit lock and a
    future condition both sides take at once -- that was the largest busy
    frame of a 24-loop fleet. Its threads are per-op database threads, its
    owner closes it, and the ``Database`` it serves is sized for them.
    """
    marker = _SHARED_OFFLOAD if offloader is None else LoopOffload(offloader)
    # Some loop implementations forbid arbitrary attributes; falling back to
    # inline is always correct (just not de-stalled).
    with suppress(AttributeError, TypeError):
        # dynamic-attr: injecting a framework marker (name held in a module constant) onto a foreign asyncio event-loop object that does not declare it
        setattr(loop, _MULTIPLEXING_LOOP_ATTR, marker)


def _loop_offload(loop: asyncio.AbstractEventLoop | None) -> LoopOffload | None:
    """The loop's LoopOffload when it is flagged multiplexing, else None (a
    loop never flagged, or one a test un-flagged by setting the marker False)."""
    # dynamic-attr: reading the framework marker (name held in a module constant) that may have been injected onto a foreign asyncio event-loop object
    return getattr(loop, _MULTIPLEXING_LOOP_ATTR, None) or None


def _make_db_offloader() -> BlockingOffloader:
    # Every BlockingOffloader thread is a per-op database thread: it
    # acquires and releases a pool connection PER OP instead of pinning one
    # thread-owned connection for its lifetime. These threads serve arbitrary
    # unrelated tasks' queries, so a pinned connection would never return to the
    # pool while the loop is idle (inflating `in_use`, starving other consumers)
    # AND would carry session state (SET / search_path / cursors) between
    # unrelated tasks. See `per_op_thread` in zig/src/db.zig and
    # `hyperdjango.threadstart`.
    #
    # Isolating, for the same reason in the Python layer: the offloader is
    # built by the first multiplexed query, inside that query's request
    # context, and each op runs as the query that submitted it, never as
    # whichever submit started its thread.
    #
    # A BlockingOffloader rather than a ContextIsolatingExecutor through
    # run_in_executor: the concurrent.futures hand-off -- the module-global
    # submit lock every executor takes and a future condition the loop and
    # the thread take at the same instant -- was ~70% of a 24-loop process's
    # busy samples. Measured by the scaling twins db_offload_shared /
    # db_offload_own (benchmarks/scaling/workloads/orm.py).
    return BlockingOffloader(
        threads=max(1, db_offload_worker_count()), name="hyperdjango-db"
    )


# Bounded, process-wide offloader for off-loop blocking DB round-trips. Built
# lazily via SafeLazy (the one audited double-checked-locking primitive): a pure
# thread-per-request (HTTP-only) deployment never offloads, so this offloader and
# its pool connections never exist. Under free-threaded CPython a racing first
# call must NOT build 14 offloaders (14× the DB-connection budget) — SafeLazy
# builds exactly once. One per process; never one-per-connection.
_db_offloader_lazy: SafeLazy[BlockingOffloader] = SafeLazy(_make_db_offloader)


def _db_offloader() -> BlockingOffloader:
    return _db_offloader_lazy.get()


#: The running loop, or None — the variant that answers rather than raises, so
#: a coroutine driven by hand (no loop, nothing to multiplex) reads as inline.
#: An interpreter function every query calls, pinned where it is bound.
_get_running_loop = immortal(asyncio._get_running_loop)


def _loop_is_multiplexing() -> bool:
    """Whether the running loop was flagged by :func:`mark_loop_multiplexing`."""
    return _loop_offload(_get_running_loop()) is not None


def _query_runs_bare(db: Database) -> bool:
    """Whether a query may call the driver inline with nothing around it.

    True exactly when every layer ``_run_tracked``/``_run_op`` would add is
    absent, so calling the driver directly is the same operation minus the
    layers: no task-scoped transaction in this flow (``_effective_handle``
    would answer the pool handle), no ``execute_wrapper`` installed in this
    flow, no observer asking for timings (``_should_track_query``), and a loop
    that is not multiplexing — on a single-flow loop ``_run_op`` runs the call
    inline whether or not a thread-level transaction is open, so that depth
    need not be read at all.

    This is the production shape, and it is the one the per-query closures,
    the three extra coroutine frames and the error-classifying wrapper were
    paying for on every query: each closure built per call takes a reference on
    its code object and its module's globals, which every querying thread
    shares.
    """
    return (
        _tx_context.get() is None
        and _execute_wrapper_context.get() is None
        and not _should_track_query()
        and not _loop_is_multiplexing()
        and not _held_by_another_flow(db)
    )


def _held_by_another_flow(db: Database) -> bool:
    """Whether another flow's transaction holds this thread's connection of
    ``db``'s pool — a sibling task's, or another handle's on the pool. The
    record is this thread's own (one native slot read; nothing another
    thread writes), empty outside every transaction."""
    owners = _tls_get(_TX_OWNER_SLOT)
    if not owners:
        return False
    owner = owners.get(db._pool_handle)
    return owner is not None and (owner.db is not db or owner not in _HELD_OWNERS.get())


# ── Cancelling an offloaded statement on the server ─────────────────────────
#
# An offloaded op runs on a thread the awaiting task does not own, so cancelling
# the task (``task.cancel()``, ``asyncio.timeout``, ``wait_for``, a job's
# deadline) used to abandon the await and nothing else: the statement ran on
# in the server until it ended or hit ``statement_timeout``, holding its
# connection (asyncpg sent a CancelRequest; the job engine relied on it). Now the
# cancellation reaches the server (``zig/src/pg/cancel.zig``):
#
#   * the op's thread opens a cancellable operation (``_db_cancel_begin``)
#     before it runs and closes it after; each statement it starts records the
#     session's cancel key and address natively;
#   * the cancelled task hands the operation's token to a canceller thread
#     (never the loop: a cancel is a connect), which sends the CancelRequest for
#     the statement in flight -- over TLS when the session is, to the address
#     the session is connected to -- and waits for the server to close it;
#   * the statement ends with SQLSTATE 57014 and the op's thread reads it to
#     ReadyForQuery as any error, so its connection goes back to the pool clean;
#     the connection is not handed on until the cancel is resolved, so a cancel
#     that arrives after the statement finished lands on an idle server process
#     (which ignores it), never on the next statement the connection runs;
#   * a cancel that comes before the op started, or between its statements,
#     refuses the next statement it would start -- it is never sent;
#   * a cancel that reaches the server between a statement's round trips (a
#     first run's Parse round and its Bind + Execute, with a catalogue read in
#     between; an executemany's batches) finds the process idle, which
#     PostgreSQL ignores: the statement's next round is refused with 57014
#     instead of sent.
#
# Only an OFFLOADED op can be cancelled mid-statement: an inline op (a
# single-flow loop) runs on the loop's own thread, which cannot run the
# cancellation until the op has returned.


@dataclass(slots=True, eq=False)
class _CancelTicket:
    """One offloaded op, as its awaiting task cancels it: the native token of
    the cancellable operation while it runs, and whether a cancel came first.
    The lock is the op's own (never shared): it orders "the op began" against
    "the task was cancelled" so exactly one of them sees the other."""

    token: int = 0
    cancelled: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def bind[T](self, op: Callable[[], T]) -> Callable[[], T]:
        """``op`` as a cancellable operation on the thread that runs it."""

        def cancellable() -> T:
            with self.lock:
                if self.cancelled:
                    # Cancelled before it began: it never runs. Raised on
                    # the op's thread, where nobody awaits it but a shield.
                    raise asyncio.CancelledError
                self.token = _db_cancel_begin()
            try:
                return op()
            finally:
                with self.lock:
                    self.token = 0
                _db_cancel_end()

        return cancellable

    def cancel(self) -> None:
        """Cancel the op on the server (its statement in flight), or keep it
        from starting one. Returns at once: the request is sent by the
        canceller thread."""
        with self.lock:
            self.cancelled = True
            token = self.token
        if token:
            _cancel_sender().submit(token)


@dataclass(slots=True, eq=False)
class _CancelSender:
    """The threads CancelRequests are sent from: off every event loop (a
    cancel is a connect, a TLS handshake when the session is encrypted, and a
    wait for the server to close the cancel connection, all under the pool's
    connect budget), started on demand up to ``threads`` and kept for the
    serve."""

    threads: int
    _queue: SimpleQueue[int] = field(default_factory=SimpleQueue)
    _started: int = 0
    _grow_lock: threading.Lock = field(default_factory=threading.Lock)

    def submit(self, token: int) -> None:
        self._queue.put(token)
        # Racy by design, as BlockingOffloader's growth: at worst one thread
        # starts sooner than needed, never more than ``threads``.
        if self._started == 0 or (
            self._started < self.threads and self._queue.qsize() > 0
        ):
            self._grow()

    def _grow(self) -> None:
        with self._grow_lock:
            if self._started >= self.threads:
                return
            self._started += 1
            index = self._started
        platform_thread(self._serve, name=f"hyperdjango-db-cancel-{index}").start()

    def _serve(self) -> None:
        get = self._queue.get
        while True:
            token = get()
            try:
                result = _db_cancel(token)
            except RuntimeError as exc:
                _cancel_counts.count("failed")
                # The statement runs on until it ends or its statement_timeout;
                # nobody awaits this thread, so the reason goes to the log.
                logger.warning(
                    "a statement's cancel request was not delivered: {why}", why=exc
                )
            else:
                _cancel_counts.count(result)


#: What a cancel came to: the CancelRequest was sent for a statement in
#: flight, refused the operation's next statement (``pending``), found the
#: operation already over (``finished``), or could not be delivered.
CANCEL_RESULTS: Final = ("sent", "pending", "finished", "failed")

_db_cancel_total = _tel_metrics.CounterVec(
    "hyperdjango_db_cancel_total",
    "Cancellations of offloaded database operations, by result: sent (a "
    "CancelRequest for the statement in flight), pending (its next statement "
    "refused), finished (nothing left to cancel), failed (not delivered).",
    label_names=("result",),
)


@dataclass(frozen=True, slots=True)
class CancelStats:
    """How this process's statement cancellations went (:func:`cancel_stats`),
    by result -- each of :data:`CANCEL_RESULTS`."""

    sent: int
    pending: int
    finished: int
    failed: int


@dataclass(slots=True, eq=False)
class _CancelCounts:
    """The process's cancellation counts. A cancel is rare (a cancelled task,
    a timeout), so one lock is no cost; the counter beside it is the
    telemetry series."""

    by_result: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(CANCEL_RESULTS, 0)
    )
    lock: threading.Lock = field(default_factory=threading.Lock)

    def count(self, result: str) -> None:
        with self.lock:
            self.by_result[result] = self.by_result.get(result, 0) + 1
        _db_cancel_total.inc_tuple((result,))

    def snapshot(self) -> CancelStats:
        with self.lock:
            return CancelStats(**{r: self.by_result.get(r, 0) for r in CANCEL_RESULTS})


_cancel_counts = _CancelCounts()


def cancel_stats() -> CancelStats:
    """How this process's cancellations of offloaded database operations
    went: sent to the server, refused before the next statement, finding the
    operation already over, or not delivered."""
    return _cancel_counts.snapshot()


#: Threads sending CancelRequests: two, so one cancel waiting out an
#: unreachable server's connect budget does not hold up the next.
_CANCEL_SENDER_THREADS: Final = 2


def _make_cancel_sender() -> _CancelSender:
    return _CancelSender(threads=_CANCEL_SENDER_THREADS)


_cancel_sender_lazy: SafeLazy[_CancelSender] = SafeLazy(_make_cancel_sender)


def _cancel_sender() -> _CancelSender:
    return _cancel_sender_lazy.get()


async def _run_db_blocking[T](
    op: Callable[[], T], ticket: _CancelTicket | None = None
) -> T:
    """Run a blocking native DB op with the correct event-loop semantics for
    the current loop's role: inline on a single-flow loop, offloaded to the
    DB executor on a multiplexing loop. See the module note above.

    Offloaded, the op is cancellable on the server (``_CancelTicket``):
    ``ticket`` is the caller's when it must cancel the op itself (a shielded
    await, ``_run_db_settled``).
    """
    loop = asyncio.get_running_loop()
    offload = _loop_offload(loop)
    if offload is not None:
        return await offload.run(op, ticket)
    return op()


def _classify_call[T](native_call: Callable[[], _T]) -> Callable[[], _T]:
    """Wrap a RAW native FFI call so a PostgreSQL failure surfaces as the unified
    typed exception hierarchy instead of a bare ``RuntimeError``.

    The native ``_db_*`` FFI raises ``DbError`` (a ``RuntimeError``) carrying
    the SQLSTATE of any database failure. This wrapper routes it through
    ``_classify_pg_error`` — the SAME classifier the Django backend's
    cursor path applies — so a given Postgres error raises the IDENTICAL typed
    class (IntegrityError, OperationalError, ProgrammingError, DataError, ...)
    whether it reaches the caller via the native direct-SQL / ORM path or the
    cursor path. See the module docstring for the full mapping.

    Applied to the raw FFI call ONLY — before any ``execute_wrapper`` is composed
    around it — so a user wrapper that deliberately raises ``RuntimeError`` (e.g.
    a test guard that blocks queries) is never reclassified.
    """

    def classified() -> _T:
        try:
            return native_call()
        except RuntimeError as exc:
            raise _classify_pg_error(exc) from exc

    return classified


@dataclass
class ExplainNode:
    """A single node in a PostgreSQL query plan tree."""

    node_type: str
    relation: str
    index_name: str
    startup_cost: float
    total_cost: float
    plan_rows: int
    plan_width: int
    actual_startup_time: float
    actual_total_time: float
    actual_rows: int
    actual_loops: int
    shared_hit_blocks: int
    shared_read_blocks: int
    children: list[ExplainNode] = field(default_factory=list)
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def is_seq_scan(self) -> bool:
        return self.node_type == "Seq Scan"

    @property
    def is_index_scan(self) -> bool:
        return self.node_type in ("Index Scan", "Index Only Scan", "Bitmap Index Scan")


@dataclass
class ExplainResult:
    """Structured result from EXPLAIN / EXPLAIN ANALYZE.

    Attributes:
        text: The full text plan output.
        plan: Root ExplainNode (parsed from JSON format).
        planning_time: Planning time in ms (ANALYZE only).
        execution_time: Execution time in ms (ANALYZE only).
        analyzed: Whether ANALYZE was used (actual times available).

    Usage:
        result = await db.explain("SELECT * FROM users WHERE id = $1", 1, analyze=True)
        print(result.execution_time)        # 0.042
        print(result.has_seq_scan)           # False
        print(result.seq_scan_tables)        # []
        print(result.index_scans)            # [ExplainNode(...)]
        print(result.text)                   # Full plan text
    """

    text: str
    plan: ExplainNode | None
    planning_time: float
    execution_time: float
    analyzed: bool

    @property
    def has_seq_scan(self) -> bool:
        """True if any node in the plan uses a sequential scan."""
        return bool(self.seq_scan_tables)

    @property
    def seq_scan_tables(self) -> list[str]:
        """List of table names that use sequential scans."""
        if self.plan is None:
            return []
        tables: list[str] = []
        _collect_seq_scans(self.plan, tables)
        return tables

    @property
    def index_scans(self) -> list[ExplainNode]:
        """List of all index scan nodes in the plan."""
        if self.plan is None:
            return []
        nodes: list[ExplainNode] = []
        _collect_index_scans(self.plan, nodes)
        return nodes

    @property
    def all_nodes(self) -> list[ExplainNode]:
        """Flat list of all nodes in the plan tree (pre-order)."""
        if self.plan is None:
            return []
        nodes: list[ExplainNode] = []
        _collect_all_nodes(self.plan, nodes)
        return nodes


def _collect_seq_scans(node: ExplainNode, out: list[str]) -> None:
    if node.is_seq_scan and node.relation:
        out.append(node.relation)
    for child in node.children:
        _collect_seq_scans(child, out)


def _collect_index_scans(node: ExplainNode, out: list[ExplainNode]) -> None:
    if node.is_index_scan:
        out.append(node)
    for child in node.children:
        _collect_index_scans(child, out)


def _collect_all_nodes(node: ExplainNode, out: list[ExplainNode]) -> None:
    out.append(node)
    for child in node.children:
        _collect_all_nodes(child, out)


def _parse_plan_node(raw: dict[str, object]) -> ExplainNode:
    """Parse a single plan node from PostgreSQL JSON EXPLAIN output."""
    children = [_parse_plan_node(c) for c in raw.get("Plans", [])]
    # Collect extra fields not in the main dataclass
    known = {
        "Node Type",
        "Relation Name",
        "Index Name",
        "Startup Cost",
        "Total Cost",
        "Plan Rows",
        "Plan Width",
        "Actual Startup Time",
        "Actual Total Time",
        "Actual Rows",
        "Actual Loops",
        "Shared Hit Blocks",
        "Shared Read Blocks",
        "Plans",
    }
    extra = {k: v for k, v in raw.items() if k not in known}
    return ExplainNode(
        node_type=raw.get("Node Type", ""),
        relation=raw.get("Relation Name", ""),
        index_name=raw.get("Index Name", ""),
        startup_cost=float(raw.get("Startup Cost", 0)),
        total_cost=float(raw.get("Total Cost", 0)),
        plan_rows=int(raw.get("Plan Rows", 0)),
        plan_width=int(raw.get("Plan Width", 0)),
        actual_startup_time=float(raw.get("Actual Startup Time", 0)),
        actual_total_time=float(raw.get("Actual Total Time", 0)),
        actual_rows=int(raw.get("Actual Rows", 0)),
        actual_loops=int(raw.get("Actual Loops", 0)),
        shared_hit_blocks=int(raw.get("Shared Hit Blocks", 0)),
        shared_read_blocks=int(raw.get("Shared Read Blocks", 0)),
        children=children,
        extra=extra,
    )


# Pool deduplication registry — shared across Database instances.
# Key: (normalized_url, max_size, min_size) → (pool_handle, ref_count)
# min_size is part of the key so two Database instances that ask for the same
# URL/max_size but a DIFFERENT min_size get their own registry entry instead of
# silently aliasing one pool (the pre-#10 key was (url, max_size) only).
# Thread-safe via _pool_registry_lock. Read and written only while a Database
# is being constructed or released — pool registration, never per request.
# not-request-path: pool registration at Database construction/release only
_pool_registry: dict[tuple[str, int, int, str], tuple[int, int]] = {}
_pool_registry_lock = threading.Lock()


# Connections opened before `connect()` returns. The pool's CAPACITY is still
# `max_size`; this is only how much of it exists up front. Two is enough to
# prove the host, credentials and database are real and to hand a second
# arriving thread a connection without a handshake, while leaving the other
# thirty slots to be opened by the acquires that actually need them.
_POOL_DEFAULT_MIN_SIZE = 2


def _acquire_pool(
    conn_url: str, max_size: int, min_size: int = 2, search_path: str = ""
) -> int:
    """Get or create a pool handle. Increments ref count for shared pools.

    ``min_size`` is the number of connections the native pool opens BEFORE
    ``_db_configure`` returns; the remaining ``max_size - min_size`` slots are
    filled on demand, by the acquire that first needs one. It also participates
    in the dedup key so differently-warmed pools do not alias.

    ``search_path`` is part of the dedup key for a stronger reason than warmth:
    two pools on the SAME database with different search paths resolve the same
    unqualified table name to different tables, so sharing one handle between
    them would silently serve one caller the other's rows.
    """
    key = (conn_url, max_size, min_size, search_path)
    with _pool_registry_lock:
        if key in _pool_registry:
            handle, ref_count = _pool_registry[key]
            _pool_registry[key] = (handle, ref_count + 1)
            return handle
    # Read rotation settings from the conf system (4-tier resolution)
    # None is no rotation by that rule; the native call takes None as such
    # (and refuses 0, which is not a spelling of "off").
    max_queries: int | None = _get_setting("POOL_MAX_QUERIES")
    max_lifetime: int | None = _get_setting("POOL_MAX_LIFETIME_SECONDS")
    # Honor the configured CONNECT_TIMEOUT_MS / QUERY_TIMEOUT_MS (ms) instead of the
    # old hardcoded 10000 / 0, matching db/pgzig_connection.py._create_pool.
    connect_timeout = int(_get_setting("CONNECT_TIMEOUT_MS") or 10000)
    # None is "no statement timeout"; the native call spells that 0.
    query_timeout_ms = _get_setting("QUERY_TIMEOUT_MS")
    query_timeout = 0 if query_timeout_ms is None else int(query_timeout_ms)
    # Create new pool outside lock (Zig call may block). Classified like every
    # other native call: a refused or unreachable server is OperationalError
    # (SQLSTATE class 08), never a bare RuntimeError a caller has to know about.
    try:
        handle = _classify_call(
            lambda: _db_configure(
                conn_url,
                max_size,
                connect_timeout,
                query_timeout,
                max_queries,
                max_lifetime,
                min_size,
                search_path or None,
            )
        )()
    except DatabaseError:
        # What the handshake noted (each attempt's failure, a refusal's
        # SQLSTATE) goes to the log beside the raised error.
        log_driver_notes()
        raise
    with _pool_registry_lock:
        # Check again — another thread may have created the same pool
        if key in _pool_registry:
            existing_handle, ref_count = _pool_registry[key]
            _pool_registry[key] = (existing_handle, ref_count + 1)
            # Close the pool we just created (duplicate)
            with suppress(RuntimeError):
                _db_close_pool(handle)
            return existing_handle
        _pool_registry[key] = (handle, 1)
    # A process the test runner started answers its hang report with every
    # live pool's counters (hyperdjango.poolprobe); a no-op everywhere else.
    _arm_pool_probe(SOURCE_DATABASE, live_pool_handles)
    return handle


def _release_pool(
    conn_url: str, max_size: int, min_size: int = 2, search_path: str = ""
) -> None:
    """Decrement ref count. Close pool when last reference is released.

    ``min_size`` and ``search_path`` must match the values passed to
    ``_acquire_pool`` so the same registry entry is decremented (both are part
    of the key).
    """
    key = (conn_url, max_size, min_size, search_path)
    with _pool_registry_lock:
        if key not in _pool_registry:
            return
        handle, ref_count = _pool_registry[key]
        if ref_count <= 1:
            del _pool_registry[key]
            with suppress(RuntimeError):
                _db_close_pool(handle)
        else:
            _pool_registry[key] = (handle, ref_count - 1)


def live_pool_handles() -> tuple[tuple[int, int], ...]:
    """Every open pool a ``Database`` holds, as ``(handle, refs)``."""
    with _pool_registry_lock:
        return tuple(_pool_registry.values())


def pool_registry_stats() -> dict[str, int]:
    """Return pool registry statistics: {pools, total_refs}."""
    with _pool_registry_lock:
        total_refs = sum(rc for _, rc in _pool_registry.values())
        return {"pools": len(_pool_registry), "total_refs": total_refs}


def _ensure_url_user(url: str) -> str:
    """Reject a URL that names no database, then complete its auth/host.

    The single connection-URL authority (``conf.resolve_database_url``) decides
    WHICH database and already fills auth/host/port for URLs it returns. This
    reasserts that for URLs handed straight to ``Database(url=...)``: the
    ``PG*``/OS filling is delegated to ``conf.fill_url_auth`` (the sole DB-env
    boundary), so this layer does not read the environment itself.

    A URL that names NO database is rejected: connecting anyway would silently
    fall through to a role-named default database, so a URL "missing only the
    dbname" is a misconfiguration, not something to paper over.
    """
    parsed = urlparse(url)
    dbname = parsed.path.lstrip("/")
    # The database may be named in the query string (libpq's `dbname`) or by
    # the connection service section the URL names.
    named_elsewhere = any(
        key in ("dbname", "service")
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    )
    if not dbname and not named_elsewhere:
        raise RuntimeError(
            f"Database URL {url!r} names no database. Include a database name "
            f"(e.g. postgres://host/mydb) or set DATABASE_URL / "
            f"HYPER_DATABASE_URL / PGDATABASE."
        )
    return fill_url_auth(url)


# ── COPY text format — the one encoder every COPY writer uses ────────────────
#
# PostgreSQL's COPY *text* format is not "tab-separated values". Inside a field
# a backslash introduces an escape, a tab ends the field, a newline ends the
# ROW, and the two-character sequence ``\N`` is SQL NULL. A writer that joins
# ``str(v)`` with tabs therefore lets one caller-supplied value decide how many
# rows land in the table and what is in them: ``"ok\n999\tinjected"`` written
# into a two-column table arrives as TWO rows, one of which the caller never
# passed, with no error and a rowcount of 2. A value holding a lone backslash
# is silently mangled, the four characters ``\N`` become SQL NULL, and ``None``
# becomes the string ``"None"``.
#
# So the bytes of a COPY row are decided in exactly one place. ``pg_text_of``
# says what one Python value's PostgreSQL text form is — the same answer the
# bind-parameter path gives, so a row imported by COPY holds what the identical
# row INSERTed holds. ``encode_copy_field`` frames that text for the COPY wire
# and ``encode_copy_row`` joins the fields. ``decode_copy_row`` is the inverse,
# for the lines ``copy_to`` returns: PostgreSQL escapes on the way out for the
# same reason this escapes on the way in, so splitting a COPY TO line on a tab
# is right only until a value contains one.

_COPY_FIELD_ESCAPES = str.maketrans(
    {
        "\\": "\\\\",
        "\b": "\\b",
        "\f": "\\f",
        "\n": "\\n",
        "\r": "\\r",
        "\t": "\\t",
        "\v": "\\v",
    }
)

# Exactly the characters `_COPY_FIELD_ESCAPES` rewrites. A bulk import is
# overwhelmingly made of values holding none of them, and this scan answers that
# in C without a per-character table lookup — so escaping costs the ordinary row
# one scan rather than a translate.
_copy_field_needs_escape = _re.compile("[\\\\\b\f\n\r\t\v]").search

#: The COPY text format's spelling of SQL NULL.
COPY_NULL = "\\N"

_COPY_UNESCAPES = frozendict(
    {
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
    }
)

_HEX_DIGITS = string.hexdigits
_OCTAL_DIGITS = string.octdigits

# An array-literal element must be quoted when its text could be mistaken for
# the literal's own punctuation.
_array_needs_quote = _re.compile(r'[{}",\\\s]').search

# Types whose ``str()`` IS the PostgreSQL text form of the value — which is how
# the native bind path sends them (``extractParams``' final branch). Listed
# rather than assumed: a type that is NOT here is refused by name instead of
# having its ``repr`` written into a column.
_PG_TEXT_TYPES: tuple[type, ...] = (
    decimal.Decimal,
    datetime.datetime,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    _uuid.UUID,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
)


def _float_text(value: float) -> str:
    """A float's PostgreSQL text form: the three special names the native bind
    path writes, and shortest-round-trip decimal for everything else."""
    if value != value:
        return "NaN"
    if value == _math.inf:
        return "Infinity"
    if value == -_math.inf:
        return "-Infinity"
    return repr(value)


def pg_array_literal(seq: Sequence[object]) -> str:
    """A flat Python sequence as a PostgreSQL array literal ``{a,b}``.

    The array-literal counterpart of ``pg_text_of``: ``NULL`` for ``None``, a
    nested sequence recursed into, and any element text that could be mistaken
    for the literal's own punctuation double-quoted with its quotes and
    backslashes escaped.
    """
    parts: list[str] = []
    for elem in seq:
        if elem is None:
            parts.append("NULL")
            continue
        if isinstance(elem, (list, tuple)):
            parts.append(pg_array_literal(elem))
            continue
        text = pg_text_of(elem)
        if text == "" or text.upper() == "NULL" or _array_needs_quote(text):
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'"{escaped}"')
        else:
            parts.append(text)
    return "{" + ",".join(parts) + "}"


def pg_sequence_text(seq: Sequence[object]) -> str:
    """A Python list/tuple as the text the bind path sends for it.

    Mirrors the native rule exactly: a sequence that is empty, or that holds a
    container, is a JSON document (it is bound to a JSON/JSONB column), written
    by the bind writer's rules — JSON's own values only, so a tuple or a
    Decimal inside it is refused by name exactly as the bind path refuses it;
    a flat sequence is a PostgreSQL array literal.
    """
    if not seq:
        return "[]"
    if any(isinstance(e, (dict, list, tuple)) for e in seq):
        return json_dumps_bind(seq).decode("utf-8")
    return pg_array_literal(seq)


def pg_text_of(value: object) -> str:
    """The PostgreSQL text representation of one Python value.

    The same text the native bind path puts on the wire, so a row written by
    COPY holds what the identical row written by INSERT holds. ``None`` has no
    text form — it is SQL NULL, which each framing spells differently — so it
    is refused here and answered by the caller.

    A type this does not know is a ``TypeError`` naming it, never ``str()``: an
    unknown object's ``str()`` is its ``repr``, and writing a repr into a
    column is the corruption this function exists to prevent.
    """
    cls = type(value)
    # Exact-type fast paths first — what a bulk import is actually made of,
    # one pointer comparison each.
    if cls is str:
        return value
    if cls is int:
        return repr(value)
    if cls is float:
        return _float_text(value)
    if cls is bool:
        return "true" if value else "false"
    if cls is bytes or cls is bytearray or cls is memoryview:
        return "\\x" + bytes(value).hex()
    if value is None:
        raise TypeError(
            "COPY: None is SQL NULL, which the field and array framings spell "
            "differently; it has no bare text form"
        )
    # Subclasses and the rest, most specific first. An Enum is unwrapped to its
    # ``.value`` exactly as ``_prep_args`` unwraps it for a bind
    # parameter, because ``str(member)`` is "Colour.RED" while the column holds
    # the value.
    if isinstance(value, enum.Enum):
        return pg_text_of(value.value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return repr(int(value))
    if isinstance(value, float):
        return _float_text(float(value))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, str):
        # The bind path reads the str's own UTF-8, never a subclass __str__.
        return str.__str__(value)
    if isinstance(value, (dict, frozendict)):
        # The bind path writes a dict (or frozendict) parameter with the bind
        # writer, whatever the column, so COPY does too — and refuses a
        # frozendict by the same name.
        return json_dumps_bind(value).decode("utf-8")
    if isinstance(value, (list, tuple)):
        return pg_sequence_text(value)
    if isinstance(value, _PG_TEXT_TYPES):
        return str(value)
    raise TypeError(
        f"COPY: cannot encode a value of type {type(value).__name__!r} "
        f"({value!r}) — pass its PostgreSQL text form as a str"
    )


def encode_copy_field(value: object, as_json: bool = False) -> str:
    """One value as one COPY text field: SQL NULL, or the value's text with
    every byte COPY gives a meaning to escaped.

    ``as_json`` says the field's column is json/jsonb. A list, tuple or dict
    there is its JSON document, written by the rules a bind parameter follows
    (``json_dumps_bind``: a NaN, bytes or a non-str key is a ValueError naming
    it). Without it a list is the PostgreSQL array literal an array column
    reads, which a jsonb column refuses. Any other value — a str included —
    is its text, never reinterpreted.
    """
    if value is None:
        return COPY_NULL
    if as_json and isinstance(value, (list, tuple, dict, frozendict)):
        text = json_dumps_bind(value).decode("utf-8")
    else:
        text = pg_text_of(value)
    if _copy_field_needs_escape(text) is None:
        return text
    return text.translate(_COPY_FIELD_ESCAPES)


def encode_copy_row(
    row: Sequence[object], json_columns: frozenset[int] = frozenset()
) -> str:
    """One row as one COPY text line, terminating newline included.

    ``json_columns`` are the positions whose column is json/jsonb (see
    ``encode_copy_field``); ``Database.copy_from`` reads them from the catalog.
    """
    if not json_columns:
        return "\t".join([encode_copy_field(v) for v in row]) + "\n"
    return (
        "\t".join([encode_copy_field(v, i in json_columns) for i, v in enumerate(row)])
        + "\n"
    )


# The columns of a table whose type (or a domain's base type) is json (114) or
# jsonb (3802). COPY text carries no type, so ``copy_from`` asks once per call.
_COPY_JSON_COLUMNS_SQL = (
    "SELECT a.attname FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
    "WHERE a.attrelid = $1::text::regclass AND a.attnum > 0 AND NOT a.attisdropped "
    "AND COALESCE(NULLIF(t.typbasetype, 0), a.atttypid) IN (114, 3802)"
)


def _column_name(identifier: str) -> str:
    """The catalog name a COPY column list entry refers to: a quoted identifier
    is its text, an unquoted one folds to lower case, as PostgreSQL folds it."""
    if len(identifier) >= 2 and identifier[0] == '"' and identifier[-1] == '"':
        return identifier[1:-1].replace('""', '"')
    return identifier.lower()


def decode_copy_field(text: str) -> str | None:
    """The value a COPY text field carries — the inverse of
    ``encode_copy_field``; ``\\N`` is SQL NULL (``None``)."""
    if text == COPY_NULL:
        return None
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        named = _COPY_UNESCAPES.get(nxt)
        if named is not None:
            out.append(named)
            i += 2
        elif nxt == "x" and i + 2 < n and text[i + 2] in _HEX_DIGITS:
            j = i + 2
            while j < n and j < i + 4 and text[j] in _HEX_DIGITS:
                j += 1
            out.append(chr(int(text[i + 2 : j], 16)))
            i = j
        elif nxt in _OCTAL_DIGITS:
            j = i + 1
            while j < n and j < i + 4 and text[j] in _OCTAL_DIGITS:
                j += 1
            out.append(chr(int(text[i + 1 : j], 8)))
            i = j
        else:
            # Any other pair is the second character itself, which is how the
            # backslash ``encode_copy_field`` doubled comes back.
            out.append(nxt)
            i += 2
    return "".join(out)


def decode_copy_row(line: str) -> list[str | None]:
    """The fields one COPY TO STDOUT line carries.

    ``copy_to`` returns the server's lines verbatim and PostgreSQL escapes on
    the way out, so this — not ``line.split("\\t")`` — is what reads them.
    """
    return [decode_copy_field(f) for f in line.removesuffix("\n").split("\t")]


#: What a transaction holds back until it ends: a callable taking no
#: arguments, sync or returning an awaitable (a coroutine function, a
#: ``functools.partial`` of one, a lambda that returns a coroutine). The
#: runner calls it and awaits whatever it returns, so every one of those
#: spellings runs — deciding by ``iscoroutinefunction`` alone silently dropped
#: the lambda.
type Effect = Callable[[], Awaitable[None] | None]


@dataclass(slots=True, frozen=True)
class _RollbackEffect:
    """A compensation registered with :meth:`Database.on_rollback`.

    Kept in the SAME list as the commit callbacks, wrapped so the commit
    runner can skip it. One list is what makes a savepoint's boundary cover
    both kinds at once: the index read when the savepoint opened splits the
    enclosing transaction's effects from the block's, whichever kind they are,
    so rolling the block back runs the block's compensations and drops the
    block's announcements in one cut.
    """

    fn: Effect


@dataclass(slots=True)
class _ThreadTxState:
    """One thread's transaction state for one ``Database`` — a plain object
    that thread owns.

    Mutations (depth on every BEGIN/COMMIT/SAVEPOINT, callback-list install)
    land HERE, and the object is found through the calling thread's own native
    slot (:data:`_TX_SLOT`), never through anything another thread reads. A
    ``threading.local`` would serialise every write process-wide on the
    free-threaded build, and the table this replaced — one ``get_ident()``-keyed
    dict per ``Database``, reached through a bound ``get`` stored on the
    instance — made every query take a reference on that instance, on the
    bound method and on the table, all three shared by every serving thread:
    ``Database.in_transaction()`` read at 15-23 % of the machine's control at
    eight threads."""

    depth: int = 0
    callbacks: list | None = None

    def idle(self) -> bool:
        """Carries nothing a fresh state would not: no transaction open and no
        callback waiting. Dropping an idle state changes no answer."""
        return self.depth == 0 and not self.callbacks


#: The calling thread's transaction states, one per ``Database`` it has asked,
#: keyed by :attr:`Database._tx_key`. The dict in the slot is created by the
#: thread on its first question and only that thread ever reads or writes it.
_TX_SLOT = thread_slot("database.tx_states")


@dataclass(slots=True, eq=False)
class _ConnectionOwner:
    """One thread-local transaction holding this thread's connection of a
    pool: the handle that opened it. The flow it belongs to is the context
    that carries this very object in :data:`_HELD_OWNERS` — the opening
    flow and every task it starts (a child copies its parent's context),
    never a sibling started outside it."""

    db: Database


#: The thread-local transactions this flow (and its children) are inside —
#: set by the outermost BEGIN for the block's life. A transaction holding the
#: thread's connection that is NOT in it belongs to another flow (row C31:
#: task identity mistook a child task, a deadline handler's, for another flow).
_HELD_OWNERS: ContextVar[tuple[_ConnectionOwner, ...]] = immortal(
    ContextVar("hyperdjango_db_held_owners", default=())
)


#: The calling thread's owner record per pool handle — the thread-owned
#: connection's identity (two handles on one locator share a pool, so they
#: share the connection). Set by the thread-local outermost BEGIN, cleared when
#: it ends; a transaction any OTHER handle or task opens on this thread while
#: one is set takes the task-scoped path, its own pinned connection, instead of
#: running inside the open one (two tasks gathered on a script's loop, a second
#: handle opened inside a first's block).
_TX_OWNER_SLOT = thread_slot("database.tx_owners")


def _connection_owners() -> dict[int, _ConnectionOwner]:
    owners = _tls_get(_TX_OWNER_SLOT)
    if owners is None:
        owners = {}
        _tls_set(_TX_OWNER_SLOT, owners)
    return owners


# A memory bound on one THREAD's dict, not a lifecycle: a served process has a
# handful of Databases, so the dict settles at that size. A test process builds
# thousands and throws them away; once a thread's dict reaches this size the
# next install drops every idle state in it, which answers nothing differently
# (an absent state reads exactly like an idle one).
_TX_STATES_SWEEP_AT = 1024

#: Hands out each Database's transaction key. A key is never reused, so a state
#: left in a thread's dict by a Database that has since been freed can never be
#: found by a later one — which a key derived from ``id()`` could not promise.
#: A counter OBJECT advanced under the lock, never a rebound module int: a
#: Database may be made after boot (a scheduler pass opening its firer session
#: on first use), and serving must rebind no module global
#: (scripts/test_no_module_writes_after_boot.py).
_tx_key_lock = threading.Lock()
_tx_keys = itertools.count(1)


def _next_tx_key() -> int:
    with _tx_key_lock:
        return next(_tx_keys)


def _install_thread_tx_state(key: int) -> _ThreadTxState:
    """This thread's state for the Database keyed ``key``, created on first
    touch. Off the steady path: one insert per thread per Database."""
    states = _tls_get(_TX_SLOT)
    if states is None:
        states = {}
        _tls_set(_TX_SLOT, states)
    elif len(states) >= _TX_STATES_SWEEP_AT:
        for idle in [k for k, s in states.items() if s.idle()]:
            del states[idle]
    state = _ThreadTxState()
    states[key] = state
    return state


@dataclass(slots=True)
class _TaskTxState:
    """Task-scoped transaction state used on MULTIPLEXING loops.

    A multiplexing loop drives many coroutines on ONE thread, so the thread-
    owned pinned connection + per-thread ``_ThreadTxState`` depth are shared by every
    coroutine — two concurrent ``transaction()`` blocks would issue each other's
    SAVEPOINTs on one connection and commit/rollback together. This state instead
    lives in a ``ContextVar`` (per asyncio Task), and each transaction OWNS a
    dedicated pool connection for its whole lifetime so its queries route to that
    connection and nothing else.

    ``depth`` 0 is a ``Database.hold_connection()`` block: the connection is
    held and routed to the same way, with no transaction open on it.
    """

    depth: int
    # The pinned handle _db_conn_acquire returned (always < -1). The same
    # value routes queries (_db_query/_db_execute), COPY and the release: the
    # native layer never hands out a raw slot index, which would also be a
    # valid pool index and so would run on a different pool.
    pinned_handle: int
    callbacks: list
    # Serializes every operation that touches this transaction's ONE pinned
    # connection. asyncio.Task copies the ContextVar, so a CHILD task spawned
    # inside ``async with db.transaction():`` inherits this SAME state and routes
    # to the SAME connection; each op is offloaded to a SEPARATE executor thread,
    # so without mutual exclusion two sibling tasks (e.g. ``asyncio.gather``) put
    # two commands in flight on one pg connection → wire-protocol desync under
    # free-threading. Held around every pinned-connection op (in-body queries AND
    # BEGIN/COMMIT/SAVEPOINT/RELEASE) plus the ``depth`` mutation. Non-reentrant:
    # no lock-holding path re-enters another lock-taking path in the same task
    # (control statements call ``_run_db_settled`` directly, never ``_run_op``;
    # on_commit callbacks run AFTER the COMMIT lock is released). Bound to the
    # transaction's loop on first acquire (all ops share that one loop thread).
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class _Once:
    """A one-shot latch: ``first()`` returns True exactly once, then False.

    Loop-thread cleanup (a Future done-callback, a ``finally`` release) can be
    driven more than once for a single pinned-connection checkout under the
    free-threaded scheduler. A duplicate ``_db_conn_release`` of a slot that
    another task has since reclaimed would return that task's LIVE connection to
    the pool. This latch makes such cleanup exactly-once at its call site — the
    idempotency lives in one named primitive instead of ad-hoc flags. Loop
    callbacks are serialized on the loop thread, so no lock is needed.
    """

    _fired: bool = False

    def first(self) -> bool:
        if self._fired:
            return False
        self._fired = True
        return True


# Per-asyncio-Task transaction registry for multiplexing loops. Maps
# ``id(Database)`` → ``_TaskTxState`` so a single Task can hold independent
# transactions on multiple Database instances. ContextVars give each Task its
# own view even though many Tasks share one loop thread; the value is treated
# copy-on-write (a fresh dict per outermost enter) so a child Task spawned mid-
# transaction never mutates its parent's registry.
#
# PINNED: the name is loaded on every transactional query, and a module-level
# name whose value is an ordinary object costs a reference count every serving
# thread contends for. The variable lives for the process — it is created once
# at import and never rebuilt — which is what makes it eligible; what it HOLDS
# is per-Task and stays an ordinary object.
_tx_context: ContextVar[dict[int, _TaskTxState] | None] = immortal(
    ContextVar("hyperdjango_db_tx", default=None)
)

# The query-instrumentation stacks, on the same shape and for the same reasons.
# Maps ``id(Database)`` → the wrappers THIS flow has installed on that
# instance, innermost last. A ContextVar rather than a threading.local because
# a WRITE to a threading.local serializes process-wide on free-threaded builds,
# and this one is written twice per instrumented block; and because a task
# started inside the block must inherit the instrumentation, which is what a
# ContextVar gives and a thread-keyed table does not.
#
# Both the registry and each instance's tuple are REPLACED, never mutated, so
# overlapping `execute_wrapper` blocks cannot interleave: one flow's wrapper is
# invisible to every other, and leaving a block removes the wrapper that block
# installed by identity rather than whichever one is last. A process-shared
# list, appended on enter and pop()ed on exit, removed whichever wrapper
# happened to be LAST: two concurrent blocks each took the other's, and
# meanwhile every wrapper saw every thread's queries. The documented uses are
# exactly the concurrent ones — query counting, timing, and the guard that
# asserts a handler issues no queries at all.
#
# ONE variable for the process, not one per Database. A ContextVar built per
# instance — which is what the per-instance name `hyperdjango_execute_wrappers_
# <id>` was — is an object the interpreter keeps for the life of the context it
# was set in and cannot be pinned, because the set of them is bounded only by
# how many Databases a process builds; and every query read it off the
# instance's `__dict__`, a reference count every serving thread contends for.
# Keyed by ``id(self)``, the instance's entry exists only while a block on it
# is open — the last wrapper to leave drops the key — so an id the allocator
# later reuses cannot find a predecessor's stack waiting for it.
#
# PINNED for the reason `_tx_context` is: the name is loaded on every query.
_execute_wrapper_context: ContextVar[dict[int, tuple[Callable, ...]] | None] = immortal(
    ContextVar("hyperdjango_db_execute_wrappers", default=None)
)

# The databases this flow has entered ``transaction()`` on, outermost first.
# ``transaction_db()`` with no handle named answers from here: code that
# announces a write — a task enqueue, a channel publish, a signal, a
# notification — without holding the connection it went through asks about the
# transaction its caller is in, on whichever handle that is. Asking only the
# process default missed a transaction on any other handle (a script's own
# ``Database(url)``, a router-chosen or per-tenant pool), and the announcement
# went out before a COMMIT that might never come. The tuple is replaced, never
# mutated, so a task started inside the block inherits it and nothing a child
# does reaches its parent. PINNED for the reason ``_tx_context`` is.
_flow_transactions: ContextVar[tuple[Database, ...]] = immortal(
    ContextVar("hyperdjango_flow_transactions", default=())
)


async def ensure_database_exists(db_url: str) -> bool:
    """Create the target database when it does not exist. Returns True when
    this call created it, False when it already existed (or the URL names no
    database to create).

    ``hyper setup`` is the platform's DDL authority, and the database itself
    is DDL: a fresh machine — or any harness pointed at a new app — must not
    need a secret ``createdb`` step before setup can run. Connects to the
    ``postgres`` maintenance database on the same server with the same
    credentials, checks ``pg_database``, and issues ``CREATE DATABASE``.
    Losing a concurrent-create race counts as 'already existed' — the goal
    state is reached either way.
    """
    parts = urlsplit(fill_url_auth(db_url))
    dbname = parts.path.lstrip("/")
    if not dbname:
        return False
    # The maintenance connection drops any search path the target's locator
    # carried: the schema belongs to the database being created, and naming it
    # on a connection to `postgres` describes a schema that is not there.
    maint = Database(
        split_search_path(unsplit_url(parts._replace(path="/postgres"))).url,
        min_size=1,
        max_size=2,
    )
    await maint.connect()
    try:
        exists = await maint.query_val(
            "SELECT 1 FROM pg_database WHERE datname = $1", dbname
        )
        if exists is not None:
            return False
        quoted = dbname.replace('"', '""')
        try:
            await maint.execute(f'CREATE DATABASE "{quoted}"')
        except DatabaseError, RuntimeError:
            # Concurrent creator won the race; verify rather than assume.
            exists = await maint.query_val(
                "SELECT 1 FROM pg_database WHERE datname = $1", dbname
            )
            if exists is None:
                raise
            return False
        return True
    finally:
        await maint.disconnect()


_EnumType = enum.EnumType


def _prep_args(args):
    """Prepare query arguments for the native driver.

    Converts Enum instances to their .value so pg.zig receives plain
    Python scalars (str/int/float) instead of Enum wrappers.

    The native param path accepts any sequence (list OR tuple), so the
    overwhelmingly common cases — no params, or params with no Enums —
    return the original ``args`` untouched instead of allocating a fresh
    list and running a per-arg ``isinstance`` on the hot query path.
    """
    if not args:
        return args
    for a in args:
        # Asked of the argument's METACLASS by identity first. An Enum member's
        # class is built by ``EnumType``; every ordinary parameter's class
        # (int, str, datetime, UUID, dict, a user class) is built by ``type``,
        # and that answers with one comparison. An ``isinstance`` that MISSES —
        # which is every non-Enum parameter — does not stop at the type check:
        # it goes on to look ``__class__`` up on the argument, a descriptor
        # every querying thread shares. Measured on one int at eight threads:
        # ``isinstance(a, enum.Enum)`` 34 % of the machine's control,
        # ``isinstance(type(a), EnumType)`` 14 %, this 106 %
        # (``scripts/bench_db_path_scaling.py``, the ``prep_shape_*`` rows).
        meta = type(type(a))
        if meta is not type and issubclass(meta, _EnumType):
            # At least one Enum — materialize the converted list.
            return [x.value if isinstance(x, enum.Enum) else x for x in args]
    return args


def _record_query_stats(sql: str, start_ns: int) -> None:
    """Report query duration to PerformanceMiddleware + RequestProfile
    and bump the native telemetry metrics.

    ONLY called from the slow path of the query methods after the
    fast-path tracking-disabled check has already returned. Inside
    this body we know at least one of (perf middleware, request
    profile, telemetry) is active.
    """
    duration_ns = _time.monotonic_ns() - start_ns
    duration_ms = duration_ns / 1_000_000.0
    perf = _perf_module._perf_middleware
    if perf is not None:
        perf.record_query(sql, duration_ms)
    # Per-request profile integration (profiling.py). The ContextVar is
    # read, so the query is attributed to the REQUEST that issued it even
    # when several requests share this thread — and it is read only in a
    # process that has actually profiled something, which is what keeps a
    # telemetry-enabled production process off the variable entirely.
    if _prof_module._profiling_ever_started:
        profile = _prof_module._current_profile.get()
        if profile is not None:
            profile.sql_queries.append(_SQLQuery(sql=sql, duration_ns=duration_ns))
            profile.sql_total_ns += duration_ns
    # Native telemetry — zero cost when telemetry disabled. Each vector
    # does its own `_enabled` branch, so this is three no-op returns when
    # the master switch is off. The kind derivation is behind the same
    # branch so a disabled process never parses a statement.
    #
    # This feeds Prometheus and nothing else. PerformanceMiddleware above
    # keeps its own normalized-SQL aggregation for the debug dashboard and
    # N+1 detection, and the slow-query log keeps the statements: the
    # counter here is the RATE an operator alerts on, and those two are
    # where the alert is then investigated. Deliberately not merged —
    # they answer different questions for different readers.
    _db_queries_total.inc(1)
    if _tel_metrics.is_enabled():
        kind = _query_kind_labels(sql)
        _db_query_duration_seconds.observe_tuple(kind, duration_ns / 1e9)
        if duration_ns > _SLOW_QUERY_THRESHOLD_NS:
            _db_slow_queries_total.inc_tuple(kind)
    # The same statements the counter above counts, kept rather than only
    # tallied, when a log is configured. `record_sync` buffers and returns
    # — the write happens on the log's own thread, so a slow query is
    # never made slower by being recorded, and the INSERT that records it
    # cannot be recorded in turn.
    sink = _slow_query_sink
    if sink is not None and duration_ns > _SLOW_QUERY_THRESHOLD_NS:
        sink.record_sync(sql, duration_ms)


def _compose_execute_wrapper(wrapper: Callable, inner: Callable) -> Callable:
    """Bind one execute_wrapper around an inner ``execute(sql, params)``
    callable (factory avoids the late-binding closure trap in a loop)."""

    def wrapped(sql, params):
        return wrapper(inner, sql, params)

    return wrapped


async def _run_db_settled[T](fn: Callable[[], T]) -> T:
    """Run a blocking DB op on the executor, guaranteeing it has SETTLED
    before this coroutine returns OR propagates — even when the Task is
    cancelled mid-flight.

    The multiplexed-transaction control statements (BEGIN/COMMIT/SAVEPOINT/
    RELEASE) all run on a single PINNED pg connection whose error-path
    cleanup (ROLLBACK, RELEASE SAVEPOINT, connection release) runs INLINE
    and synchronously. A plain ``await _run_db_blocking(...)`` returns to
    that inline cleanup the instant the Task is cancelled — while the DB
    executor thread is STILL running the abandoned statement on the very
    same connection. Two commands in flight on one pg connection under
    no-GIL desync the wire protocol.

    This wrapper shields the offloaded op and, if a cancellation lands
    while it is still running, keeps waiting for it to settle before
    re-raising the cancellation. By the time control reaches any inline
    cleanup the pinned connection is provably idle, so the handoff is
    single-writer.

    The cancellation is not only absorbed: it is sent to the server
    (``_CancelTicket``), so the statement in flight stops with SQLSTATE 57014
    and the op settles as soon as the server has processed the request --
    not when the statement would have ended, or at its statement timeout.
    What remains unbounded is a server or network that cannot be reached at
    all (the cancel's connect fails too): the op's read then waits for TCP
    keepalive or the unacknowledged-send bound (``DB_TCP_KEEPALIVE*``,
    ``DB_TCP_USER_TIMEOUT_MS``) to declare the peer dead, and a
    ``QUERY_TIMEOUT_MS`` bounds a statement whatever happens to its caller.
    """
    ticket = _CancelTicket()
    fut = asyncio.ensure_future(_run_db_blocking(fn, ticket))
    cancelled: BaseException | None = None
    while True:
        try:
            result = await asyncio.shield(fut)
            break
        except asyncio.CancelledError as exc:
            # Our Task was cancelled (shield keeps ``fut`` itself alive).
            if cancelled is None:
                cancelled = exc
                ticket.cancel()
            if fut.done():
                break
            # Op still touching the pinned connection — absorb the cancel
            # and loop back to wait for it to finish before we let cleanup
            # run. Never leave the connection with an in-flight command.
            continue
        except BaseException as exc:  # blind-except: re-raised -- the cancellation, when the op ended because of it, else this
            if cancelled is not None:
                # The op ended because it was cancelled (57014, or refused
                # before it began): the caller asked for the cancellation.
                raise cancelled from exc
            raise
    if cancelled is not None:
        raise cancelled
    return result


async def _run_rollback_effects(compensations: list[_RollbackEffect]) -> None:
    """Run a rolled-back block's compensations, each isolated.

    Called only when the block registered one, so a rollback with none —
    every rollback that does not involve a file or the like — awaits
    nothing and keeps the cleanup path synchronous. The exception that
    caused the rollback is what the caller re-raises; a compensation that
    fails is logged, never allowed to replace it.
    """
    for comp in compensations:
        try:
            result = comp.fn()
            if inspect.isawaitable(result):
                await result
        # blind-except: the rollback is already done and the caller is
        # about to re-raise the exception that caused it. A failing
        # compensation must not replace that exception or stop the next
        # compensation; it is logged with its name.
        except Exception:
            logger.exception(
                "on_rollback compensation {cb} failed after the ROLLBACK; "
                "the remaining compensations still run",
                # dynamic-attr: an arbitrary user-supplied callable — a
                # function, a partial, a bound method — so no known type
                # carries __qualname__; repr() is the fallback.
                cb=getattr(comp.fn, "__qualname__", repr(comp.fn)),
            )


# ---------------------------------------------------------------------------
# Which database a cached result came from
# ---------------------------------------------------------------------------
#
# The query-result cache keys a result by what produced it, and the database is
# part of that: the same SQL against two databases is two answers. It also
# keeps a version counter per table that a write bumps, and a counter belongs
# to the TABLE a write changes — which is a table in one database, not a table
# name. So each Database answers two questions about itself, once, from the
# server rather than from its URL:
#
# * its version DOMAIN — which physical tables its unqualified names reach: the
#   cluster (``pg_control_system().system_identifier``), the database and the
#   schemas its search path resolves to. Every connection to those tables names
#   the same domain whatever URL spelled it (``localhost`` or ``127.0.0.1``, a
#   user in the URL or from the environment), and so does a PHYSICAL STANDBY of
#   that cluster, which shares the primary's system identifier: a write through
#   the primary bumps the counter the replica's cached reads are keyed by. That
#   is the one arrangement a router that reads from a replica and writes to the
#   primary needs, and a domain derived from the URL would break it — the
#   replica's entries would be keyed by counters no write ever moves.
# * its RESULT identity — the domain plus what else decides the rows a query
#   returns: the role (row security answers two roles differently) and whether
#   the server is a standby. Results read from a standby lag the primary, so a
#   standby's results and the primary's are kept apart: a read-your-writes
#   caller on the primary is never handed rows a replica read before the write
#   reached it. Two handles to the same database with the same role share
#   results, which is what makes a second pool on one database worth caching
#   through.
#
# Neither is a connection: pools, handles and pool sizes do not enter them.
#
# A role that may not read ``pg_control_system()`` gets a domain without the
# cluster (still the database and schemas — over-sharing a counter only costs a
# miss), and its result identity carries the pool's address instead, so two
# clusters are never handed each other's rows.
#
# A name is not a creation. A database dropped and created again under the
# same name, or a schema recreated, is new tables whose row ids restart; a
# ``pg_basebackup`` clone or a promoted standby keeps the cluster's system
# identifier. So the domain also carries what a creation or a divergence
# changes: the database's OID and each schema's OID (a recreate allocates new
# ones; a physical standby replays the same ones), and the cluster's
# TIMELINE — a promotion, and a clone brought up as its own primary, start a
# new timeline, so the old lineage's cached answers and shelved builds are not
# read against it. A handle computes its identity once: a database recreated
# under a live handle is reached through a new handle (a fresh process, or a
# new ``Database``), which asks again.

#: The schemas a search path resolves to, each with its OID.
_SCHEMAS_WITH_OIDS = (
    "(SELECT coalesce(string_agg(quote_ident(s) || '@' || "
    "(SELECT oid FROM pg_namespace WHERE nspname = s)::text, ',' ORDER BY n), '') "
    "FROM unnest(current_schemas(false)) WITH ORDINALITY AS u(s, n))"
)

#: The server's own description of the database a pool reaches.
_CACHE_SOURCE_SQL = (
    "SELECT (SELECT system_identifier || '/' || "
    "(SELECT timeline_id FROM pg_control_checkpoint()) FROM pg_control_system()), "
    "current_database() || '@' || "
    "(SELECT oid FROM pg_database WHERE datname = current_database())::text, "
    f"{_SCHEMAS_WITH_OIDS}, "
    "current_user, pg_is_in_recovery()"
)
#: The same, for a role that may not read the control file.
_CACHE_SOURCE_SQL_NO_CLUSTER = (
    "SELECT NULL::text, current_database() || '@' || "
    "(SELECT oid FROM pg_database WHERE datname = current_database())::text, "
    f"{_SCHEMAS_WITH_OIDS}, "
    "current_user, pg_is_in_recovery()"
)
_SQLSTATE_INSUFFICIENT_PRIVILEGE = "42501"


@dataclass(frozen=True, slots=True)
class CacheSource:
    """What the query cache knows a Database by. See the section above.

    ``tag`` is ``d<number>`` and a unit separator, the number this process
    gives one result identity and never reuses; it goes into every result key
    read through a Database with that identity. ``domain`` names the tables the
    Database's version counters describe, the same text in every process, so a
    shared version store can hold it.

    One object per result identity, pinned with both strings: every cached
    query reads it, and two Databases on one identity hold the same one.
    """

    tag: str
    domain: str


# Read on every cached query; a class statement run at import.
pin_class(CacheSource)

#: result identity → its source. Grows once per distinct database identity a
#: process caches through; never shrinks, since a tag must not be reused.
_cache_sources: dict[str, CacheSource] = {}
_cache_sources_lock = threading.Lock()


def _intern_cache_source(result_identity: str, domain: str) -> CacheSource:
    """The one source for ``result_identity``, made on first ask."""
    with _cache_sources_lock:
        source = _cache_sources.get(result_identity)
        if source is None:
            source = CacheSource(
                immortal(f"d{len(_cache_sources) + 1}\x1f"), immortal(domain)
            )
            immortal(source)
            _cache_sources[result_identity] = source
        return source


class Database:
    """Async database connection pool backed by pg.zig.

    Uses the native Zig PostgreSQL driver for all operations.
    Binary protocol, prepared statement caching, connection pooling.
    """

    #: What the query cache knows this database by, once :meth:`cache_source_now`
    #: has asked the server; None before. A class default as well as an
    #: instance attribute so an instance built through ``__new__`` (a test
    #: double) reads None rather than raising on the cached-query path.
    cache_source: CacheSource | None = None

    def __init__(
        self,
        url,
        min_size: int | None = None,
        max_size: int | None = None,
        search_path: str = "",
    ):
        self.url = url
        # Which schema every connection of this pool resolves unqualified names
        # in. It reaches PostgreSQL as a STARTUP parameter, so it applies to the
        # connections the pool opens on demand, the one it pins to each worker
        # thread for life, the one it pins for a transaction, and the ones it
        # reopens after a drop — none of which a `SET search_path` would reach.
        #
        # Two sources, explicit first: the argument, then a `?search_path=` on
        # the URL. The URL form exists because a locator is the one string that
        # survives being passed to a subprocess through the environment, which
        # is how a schema reaches `hyper setup` and an app server started
        # underneath a test. Schema-per-tenant deployments use the argument.
        from_url = split_search_path(url).search_path
        self.search_path = validate_search_path(search_path) or from_url
        # `min_size` is how many connections exist the moment `connect()`
        # returns. It is NOT a capacity floor: the pool opens the rest of
        # `max_size` on demand, one slot per acquire that finds the free-list
        # empty. Keeping it small is what keeps process startup from asking
        # PostgreSQL to fork a whole pool's worth of backends at once — the
        # postmaster forks serially, so simultaneous starts queue behind each
        # other and the last connections can miss the connect timeout entirely.
        # Raise it to pre-warm a latency-sensitive service.
        #
        # Resolution order mirrors `max_size`: explicit arg, then the
        # `POOL_MIN_SIZE` setting, then the built-in default.
        if min_size is None:
            configured_min = int(_get_setting("POOL_MIN_SIZE") or 0)
            min_size = configured_min if configured_min > 0 else _POOL_DEFAULT_MIN_SIZE
        self.min_size = min_size
        # Pool size, and the reason for it, from the one equation — explicit
        # `max_size=N`, else the `POOL_SIZE` setting, else derived from the
        # worker count the native server actually starts. The capacity object
        # is kept so anything reporting on this pool quotes the same number
        # AND the rule that produced it rather than recomputing either.
        self._requested_max_size = max_size
        self.capacity = resolve_pool_capacity(max_size)
        self.max_size = self.capacity.resolved
        self._pool = None
        self._pool_handle = None
        self._backend = None
        self._conn_url: str | None = None
        # The alias this pool reports under. `register_pool_for_sampling` sets
        # it for the pools a ConnectionManager owns; everything else is the
        # default pool as far as metrics are concerned.
        self.alias = DEFAULT_POOL_ALIAS
        # Pool operations this process asked for. Decided here, from settings,
        # so a Database knows at construction what it will run; started in
        # `connect()`, because neither can do anything before there is a pool
        # to probe or a table to write to, and stopped in `disconnect()`.
        # Both default off and cost nothing then: no thread, no table, no
        # metric series.
        self._heartbeat: PoolHeartbeat | None = (
            PoolHeartbeat(
                self,
                interval_seconds=float(_get_setting("DB_HEALTHCHECK_INTERVAL_SECONDS")),
                failure_threshold=int(_get_setting("DB_HEALTHCHECK_FAILURE_THRESHOLD")),
            )
            if _parse_bool(_get_setting("DB_HEALTHCHECK_ENABLED"))
            else None
        )
        self._slow_query_log: SlowQuerySink | None = None
        if _parse_bool(_get_setting("DB_SLOW_QUERY_LOG_ENABLED")):
            if _slow_query_log_factory is None:
                raise RuntimeError(
                    "DB_SLOW_QUERY_LOG_ENABLED is on, but the slow-query log is "
                    "not installed: import hyperdjango.slow_queries (HyperApp "
                    "does) so its table is a model hyper setup creates"
                )
            self._slow_query_log = _slow_query_log_factory(self)
        # Transaction depth AND the pending on_commit callback list are both
        # per-thread: a callback registered inside one thread's transaction
        # must only ever be fired or discarded by that same thread's
        # COMMIT/ROLLBACK. A process-shared list races catastrophically under
        # free-threading — thread B's COMMIT would fire thread A's not-yet-
        # committed callbacks, and A's ROLLBACK would discard B's pending ones.
        # The state lives in each thread's own slot, keyed by this number, so
        # it is per INSTANCE as well as per thread: two Databases never
        # cross-wire each other's depths. See `_tx_depth`.
        self._tx_key: int = _next_tx_key()
        self.cache_source = None
        # Query instrumentation is scoped the same way, for the same reason: a
        # wrapper belongs to the flow that installed it. Its stack is not kept
        # on the instance at all — it lives in the one module-level
        # `_execute_wrapper_context` registry, keyed by instance, exactly the
        # way `_tx_context` keys per-Task transaction state. See there for why
        # one pinned variable rather than one per instance.

    @property
    def _execute_wrappers(self) -> tuple[Callable, ...]:
        """The wrappers installed by THIS flow, first registered innermost.

        Empty for a caller that installed none, whatever another thread or task
        is doing at the same moment. The registry is absent for a process that
        has never instrumented a query, which is the steady state and the one
        this reads first.
        """
        registry = _execute_wrapper_context.get()
        if registry is None:
            return ()
        return registry.get(id(self), ())

    @property
    def _tx_depth(self) -> _ThreadTxState:
        """Per-instance, per-thread transaction state (depth + on_commit callbacks).

        The steady path is one read of this instance's key, one native call
        into the calling thread's own slot and one read of a dict only this
        thread touches — nothing another thread writes or counts references on,
        beyond the instance itself (pinned when it is the process's database;
        see :meth:`pin_process_lifetime`).

        The ``except AttributeError`` is what makes the state *always* present,
        including on an instance built via ``Database.__new__`` that never ran
        ``__init__`` (a test double, an unpickled instance). That is a branch
        the interpreter does not take when the attribute is there.
        """
        try:
            key = self._tx_key
        except AttributeError:
            key = self._install_tx_key()
        states = _tls_get(_TX_SLOT)
        if states is not None:
            state = states.get(key)
            if state is not None:
                return state
        return _install_thread_tx_state(key)

    def _install_tx_key(self) -> int:
        """Give an instance built through ``Database.__new__`` its key. Once.

        Published under the key lock and re-read there, so two threads reaching
        a fresh instance at the same moment agree on ONE key. Two keys would
        leave one thread's state keyed by a number the instance no longer
        answers with: every later query on that thread would find no state,
        read depth 0 and run as though it were outside the transaction it is
        inside. Stored by assignment rather than into ``__dict__``, which would
        materialise the dict and stop every later attribute read on this
        instance from specialising.
        """
        with _tx_key_lock:
            try:
                return self._tx_key
            except AttributeError:
                key = next(_tx_keys)
                self._tx_key = key
                return key

    def pin_process_lifetime(self) -> None:
        """Declare this Database the process's own, and pin it.

        Every query the process makes reaches this one object — as ``self`` of
        ``execute``/``query``, for its pool handle and for its transaction key
        — and on the free-threaded interpreter each of those is a reference
        count every serving thread writes. Pinned, none of them is.

        Why pinning is allowed here, when rule two of
        :mod:`hyperdjango.immortal` keeps anything owning a connection out of
        reach: a Database owns no connection. Its pool lives in the native
        registry, counted by ``_acquire_pool``/``_release_pool`` and released by
        :meth:`disconnect`, an explicit call pinning does not touch — there is
        no ``__del__`` and no finaliser whose not running would leak a socket.
        What pinning keeps is the Python object and what it references.

        Called by what INSTALLS a Database as the process's — :func:`set_db`
        and the default :func:`get_db` build — never by the constructor, so a
        Database a test builds and drops is freed like any other object. The
        price is the one pinning always has: a Database installed and later
        replaced stays in memory, once per installation.

        The key is pinned with it because it is read on every transaction
        question and a key past the interpreter's small-int cache is an
        ordinary object. The pool handle is pinned where :meth:`open_pool` takes
        it: a pool reopened at a closed pool's registry index carries its
        generation above bit 20, past the small-int cache.

        Pinning asks for no stop-the-world pause (``_Py_SetImmortal`` clears a
        GC bit and writes the refcount fields; see ``zig/src/lifetime.zig``), so
        installing a Database while other threads run queries — or wait inside
        the driver, which does its waiting detached — is safe
        (``scripts/test_set_db_while_driver_waits.py``).

        Idempotent.
        """
        try:
            key = self._tx_key
        except AttributeError:
            key = self._install_tx_key()
        immortal(self)
        immortal(key)

    def open_pool(self) -> None:
        """Acquire this instance's pool. The ONE way a Database gets a handle.

        Synchronous because everything it does is: ``_db_configure`` is a
        blocking C call. ``connect()`` awaits the background pool operations
        after it; ``get_db()`` calls this directly, which is the point of its
        existing — ``get_db`` used to repeat these five lines itself, and when
        the search path was added to the pool key the copy did not get it, so a
        process reached through ``get_db()`` connected to the right database in
        the wrong schema and every table was missing. One path, one place to
        extend.
        """
        if self._pool is not None:
            return
        # Resolved again at the moment the pool is created, so a setting that
        # changed between construction and connect is the one the pool is
        # made with.
        self.capacity = resolve_pool_capacity(self._requested_max_size)
        self.max_size = self.capacity.resolved
        # The schema parameter comes OFF the URL before the driver sees it: it
        # is a connection setting, not part of the address, and leaving it on
        # would make two pools on one database look like pools on two — the
        # dedup key carries it separately, which is what keeps them apart.
        self._conn_url = split_search_path(_ensure_url_user(self.url)).url
        self._pool_handle = _acquire_pool(
            self._conn_url, self.max_size, self.min_size, self.search_path
        )
        # Read on every query from every thread. A handle whose registry index
        # was reused carries a generation above bit 20, so it is an ordinary
        # int shared by every thread unless pinned; one pin per pool opened,
        # never per request.
        immortal(self._pool_handle)
        # The pgvector and hstore type OIDs are this database's: the driver
        # keeps them per pool, so each pool learns its own here, in one
        # catalogue read. It runs under the connect budget; a read that fails
        # or does not answer in time fails the open, and the pool reference
        # taken above is given back — otherwise the registry keeps a pool (and
        # its connections) that no Database will ever release.
        # Classified like the configure call before it, so a connect fails one
        # way whichever of its two native steps the server stopped answering.
        handle = self._pool_handle
        try:
            _classify_call(lambda: _db_register_extension_types(handle))()
        except DatabaseError:
            _release_pool(
                self._conn_url, self.max_size, self.min_size, self.search_path
            )
            self._pool_handle = None
            self._conn_url = None
            raise
        self._backend = "pgzig"
        self._pool = True

    async def connect(self):
        """Create or reuse a connection pool via pg.zig.

        Pool deduplication: if another Database instance already created a pool
        with the same connection string, size and search path, the existing pool
        handle is shared (ref-counted). This avoids redundant 50-100ms pool
        creation for applications using multiple Database instances with the
        same URL.
        """
        if self._pool is not None:
            return
        self.open_pool()
        await self._start_pool_operations()

    async def _start_pool_operations(self) -> None:
        """Start whichever background pool operations settings asked for.

        Here rather than in ``__init__`` because both need a live pool: the
        heartbeat probes it, and the slow-query log's writer writes through it
        (to the table ``hyper setup`` created from its model).
        Each runs on its own thread, not as a task on this loop — under the
        native server this loop stops being driven the moment startup
        finishes, so a task scheduled on it would be created and never run.
        """
        if self._heartbeat is not None:
            register_pool_heartbeat(self.alias, self._heartbeat)
            self._heartbeat.start_in_thread()
        if self._slow_query_log is not None:
            self._slow_query_log.start_writer()
            set_slow_query_sink(self._slow_query_log)

    async def _stop_pool_operations(self) -> None:
        """Stop what ``_start_pool_operations`` started, flushing what is held.

        Runs BEFORE the pool reference is released: the writer's final flush
        and the heartbeat's last beat both need a connection.
        """
        if self._heartbeat is not None:
            self._heartbeat.stop()
            unregister_pool_heartbeat(self.alias)
        if self._slow_query_log is not None:
            set_slow_query_sink(None)
            self._slow_query_log.stop_writer()

    async def disconnect(self):
        """Release connection pool reference. Pool is closed when last reference is released."""
        await self._stop_pool_operations()
        if self._pool_handle is not None and self._conn_url is not None:
            _release_pool(
                self._conn_url, self.max_size, self.min_size, self.search_path
            )
        self._pool = None
        self._pool_handle = None
        self._backend = None
        self._conn_url = None

    def _check_pool(self):
        if self._pool is None:
            raise RuntimeError("Database not connected. Call await db.connect() first.")

    def _task_tx(self) -> _TaskTxState | None:
        """The current asyncio Task's transaction state for THIS database, or
        None. Populated only by `transaction()` on multiplexing loops and on
        per-op threads; on a request worker's loop this is always None and the
        thread-local `_tx_depth` path is used instead."""
        m = _tx_context.get()
        if m is None:
            return None
        return m.get(id(self))

    def same_database_as(self, other: Database) -> bool:
        """Whether ``other`` connects to the database and schema this one does.

        Two handles built from one locator — an application's own and the one a
        test or a script opened beside it, or two pools of different sizes — are
        two ``Database`` objects on one database: a row written through either
        lands in the same table. Answered from the locators -- the hosts, role
        and database the native parser reads each URL to reach
        (``connparams.database_identity``), and the schema -- never by
        connecting, so a handle that was never opened can still be compared.
        Session labels are not identity: the job engine's housekeeping handle
        names its sessions (``fallback_application_name``) and is still the
        application's database. Comparing the URL text called those two
        different, and a deadline that enqueued inside the sweeper's
        transaction was refused as a cross-database enqueue on every attempt.
        """
        if other is self:
            return True
        return (
            database_identity(_ensure_url_user(self.url))
            == database_identity(_ensure_url_user(other.url))
            and self.search_path == other.search_path
        )

    def in_transaction(self) -> bool:
        """True iff a framework transaction is CURRENTLY open on this
        thread/task for this database.

        This is the single public authority for "am I inside a transaction?"
        It reads exactly the same per-thread / per-task state ``transaction()``
        itself consults — the task-scoped state on multiplexing loops, else the
        thread-local BEGIN/COMMIT nesting depth on single-flow loops. Subsystems
        that must defer work until after COMMIT (query-cache invalidation, the
        batch writer's flush guard) route through here rather than reaching into
        private transaction state.
        """
        state = self._task_tx()
        if state is not None:
            # depth 0 is a `hold_connection()` block: a held connection, no
            # transaction open on it.
            return state.depth > 0
        if self._tx_depth.depth == 0:
            return False
        # The thread's depth counts the flow that opened it: a sibling task on
        # this thread (or another handle's flow) is not inside that transaction.
        return not _held_by_another_flow(self)

    @property
    def pool_handle(self) -> int | None:
        """This database's pool, as the native layer names it.

        The public form of the handle, for a caller that hands a POOL to native
        code rather than running a query through this object — a native
        auto-CRUD route bound to one connection alias is the case that needs
        one. ``None`` until :meth:`connect` has opened the pool.
        """
        return self._pool_handle

    def cache_source_now(self) -> CacheSource | None:
        """What the query cache knows this database by; None before a pool.

        Asked of the server once per instance, the first time the query cache
        reads or invalidates through it, and kept in :attr:`cache_source`, so
        every later cached query reads one attribute. One catalogue read on
        this thread's own connection, straight to the driver: it is the
        cache's question, not the application's, and it is not counted as the
        application's query. See the section above :class:`CacheSource` for
        what is asked and why the server is the one asked.

        Two threads asking at once each ask the server and are handed the same
        pinned source. A failure raises (a typed :class:`DatabaseError`) and
        is not remembered, so the next call asks again. A role that may not
        read ``pg_control_system()`` is the one refusal answered instead —
        with a domain without the cluster, and a result identity carrying the
        pool's address.
        """
        source = self.cache_source
        if source is not None:
            return source
        handle = self._pool_handle
        if handle is None:
            return None
        cluster_known = True
        try:
            rows = _db_query(handle, _CACHE_SOURCE_SQL, _prep_args(()))
        except RuntimeError as exc:
            error = _classify_pg_error(exc)
            if error.sqlstate != _SQLSTATE_INSUFFICIENT_PRIVILEGE:
                raise error from exc
            cluster_known = False
            try:
                rows = _db_query(handle, _CACHE_SOURCE_SQL_NO_CLUSTER, _prep_args(()))
            except RuntimeError as again:
                raise _classify_pg_error(again) from again
        system_id, dbname, schemas, role, standby = rows[0]
        cluster = f"{system_id}" if cluster_known else "?"
        domain = f"{cluster}:{len(dbname)}:{dbname}{schemas}"
        where = "s" if standby else "p"
        result_identity = f"{domain}\x1f{len(role)}:{role}{where}"
        if not cluster_known:
            # Which database the URL reaches, as the connection parser reads
            # it (hosts, role, database -- no password, no session labels):
            # the same answer Database.__eq__ compares by. Its dataclass repr
            # is its fields, a stable key.
            reached = database_identity(self._conn_url or _ensure_url_user(self.url))
            result_identity = f"{result_identity}\x1f{reached!r}"
        source = _intern_cache_source(result_identity, domain)
        self.cache_source = source
        return source

    def _effective_handle(self) -> int:
        """Pool handle to route a query to.

        Inside a task-scoped (multiplexing-loop) transaction, returns the
        NEGATIVE-encoded handle of that transaction's dedicated pinned
        connection so the query runs on it (and sees its uncommitted writes).
        Otherwise the shared pool handle (thread-owned-slot fast path)."""
        state = self._task_tx()
        if state is not None:
            return state.pinned_handle
        return self._pool_handle

    async def _run_op(self, op: Callable[[], _T]) -> _T:
        """Run a blocking native DB op with the right event-loop semantics.

        * Inside a THREAD-LOCAL (single-flow-loop) transaction, run INLINE: that
          transaction pins the loop THREAD's pool connection, so the op must stay
          on this thread — offloading to an executor thread would use a different
          pooled connection (a separate autocommit session) and silently drop the
          write from the transaction.
        * Otherwise offload on multiplexing loops (inline elsewhere) via
          `_run_db_blocking`. This covers both plain queries AND task-scoped
          transactions: a task-scoped op already targets its transaction's
          dedicated connection by explicit handle (`_effective_handle`), so
          offloading it is safe — and keeps the multiplexing loop responsive.
          A single Task's queries are await-serialized, so its connection is
          never touched concurrently.
        """
        state = self._task_tx()
        if state is None and _held_by_another_flow(self):
            # Another flow's transaction holds this thread's connection (a
            # sibling task, or another handle on this pool): this statement
            # runs on a connection of its own — a per-op executor thread takes
            # one and gives it back — never inside that transaction.
            offload = _loop_offload(asyncio.get_running_loop()) or _SHARED_OFFLOAD
            return await offload.run(op)
        # _ThreadTxState defaults `depth` to 0, so direct access
        # is always safe (returns 0 on threads that never opened a transaction).
        if state is None and self._tx_depth.depth > 0:
            return op()
        if (
            state is not None
            and state.depth == 0
            and _loop_offload(asyncio.get_running_loop()) is None
        ):
            # A `hold_connection()` block on a single-flow loop: the op is a
            # synchronous native call on this thread, so nothing else can be in
            # flight on the held connection while it runs and the lock and the
            # settle-shield have nothing to guard -- run it inline, as an
            # unheld statement on this loop runs.
            return op()
        if state is not None:
            # Task-scoped (multiplexing) transaction: this op runs on the pinned
            # connection. Hold the per-transaction lock so a SIBLING task sharing
            # this state (child Task spawned inside the block, e.g. via
            # asyncio.gather) can't run its own op on the SAME pinned connection
            # concurrently — that would put two commands in flight on one pg
            # connection → wire desync under free-threading. Then use the
            # settle-shield so a cancellation mid-query can't resume into the
            # transaction's inline cleanup (ROLLBACK + connection release) while
            # the executor thread is STILL mid-query on that same connection.
            # The lock is non-reentrant but safe: ``op`` is a native call that
            # never re-enters ``_run_op``, and the tx control statements take the
            # lock separately (never nested under this one in the same task).
            async with state.lock:
                return await _run_db_settled(op)
        return await _run_db_blocking(op)

    def _apply_execute_wrappers(
        self, sql: str, params, native_call: Callable[[], _T]
    ) -> Callable[[], _T]:
        """Compose the active ``execute_wrapper`` callbacks around the native
        round-trip. Each wrapper is invoked as ``wrapper(execute, sql, params)``
        and must call ``execute(sql, params)`` to proceed; the innermost
        ``execute`` performs the real query. The last-registered wrapper is
        outermost (matches the enter/exit stack in `execute_wrapper`). Returns
        ``native_call`` unchanged when none are registered (zero overhead)."""
        wrappers = self._execute_wrappers
        if not wrappers:
            return native_call

        def base_execute(_sql, _params):
            return native_call()

        call = base_execute
        for wrapper in wrappers:  # first registered → innermost, last → outermost
            call = _compose_execute_wrapper(wrapper, call)
        return lambda: call(sql, params)

    async def _run_tracked(self, sql, native_call: Callable[[], _T], params=()) -> _T:
        """Execute a blocking native DB round-trip with the standard
        track/no-track stats wrapper, offloaded off multiplexing loops.

        `native_call` is a zero-arg callable performing the FFI round-trip.
        The stats wrapper (when a consumer is watching — see
        `_should_track_query`) is applied *inside* the offloaded op so the
        recorded duration measures the round-trip itself, not executor queue
        time. On a dedicated loop, or inside a transaction, it runs inline.

        Any active `execute_wrapper()` callbacks are composed around the native
        call first (so they see the real ``sql``/``params`` and can time, log,
        or block the query), then the stats timer wraps that.
        """
        # Unify the error taxonomy at the native boundary: a PostgreSQL failure
        # from the raw FFI call surfaces as the typed hierarchy (see module
        # docstring) — identical to the Django backend's cursor path. Wrap the RAW
        # call so classification sits INSIDE any execute_wrapper: a wrapper that
        # deliberately raises RuntimeError is left untouched.
        native_call = _classify_call(native_call)
        if self._execute_wrappers:
            native_call = self._apply_execute_wrappers(sql, params, native_call)
        if not _should_track_query():
            # Fast path: no observer is watching — no timestamp, no stats.
            return await self._run_op(native_call)

        def _op() -> _T:
            start = _time.monotonic_ns()
            try:
                return native_call()
            finally:
                _record_query_stats(sql, start)

        return await self._run_op(_op)

    async def query(self, sql, *args):
        """Execute a query and return all rows as dicts.

        Uses native dict building: dicts are constructed in Zig with pre-interned
        column name keys. Zero per-row string allocation, no Python-side zip/dict.
        """
        self._check_pool()
        prep = _prep_args(args)
        qh = _query_handle(sql)
        if _query_runs_bare(self):
            try:
                return _db_query_dicts(self._pool_handle, sql, prep, qh)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        handle = self._effective_handle()
        return await self._run_tracked(
            sql, lambda: _db_query_dicts(handle, sql, prep, qh), prep
        )

    async def query_tuples(self, sql, *args):
        """Execute a query and return all rows as tuples.

        Lower-level than query() — returns raw tuples without column names.
        Used by .values_list(flat=True) and internal code that doesn't need dicts.
        """
        self._check_pool()
        prep = _prep_args(args)
        if _query_runs_bare(self):
            try:
                return _db_query(self._pool_handle, sql, prep)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        handle = self._effective_handle()
        return await self._run_tracked(sql, lambda: _db_query(handle, sql, prep), prep)

    async def query_json(self, sql, *args) -> bytes:
        """Execute a query and return results as a JSON bytes array.

        Builds JSON directly in Zig from PostgreSQL binary wire protocol.
        No Python dict creation, no json.dumps. Returns bytes like:
        b'[{"id":1,"name":"Alice"},{"id":2,"name":"Bob"}]'

        Ideal for REST API responses where the result goes straight to HTTP.
        """
        self._check_pool()
        prep = _prep_args(args)
        if _query_runs_bare(self):
            try:
                return _db_query_json(self._pool_handle, sql, prep)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        handle = self._effective_handle()
        return await self._run_tracked(
            sql, lambda: _db_query_json(handle, sql, prep), prep
        )

    async def query_one(self, sql, *args):
        """Execute a query and return a single row as dict, or None."""
        self._check_pool()
        prep = _prep_args(args)
        qh = _query_handle(sql)
        if _query_runs_bare(self):
            try:
                rows = _db_query_dicts(self._pool_handle, sql, prep, qh)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        else:
            handle = self._effective_handle()
            rows = await self._run_tracked(
                sql, lambda: _db_query_dicts(handle, sql, prep, qh), prep
            )
        return rows[0] if rows else None

    async def query_val(self, sql, *args):
        """Execute a query and return a single scalar value."""
        self._check_pool()
        prep = _prep_args(args)
        if _query_runs_bare(self):
            try:
                raw_rows = _db_query(self._pool_handle, sql, prep)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        else:
            handle = self._effective_handle()
            raw_rows = await self._run_tracked(
                sql, lambda: _db_query(handle, sql, prep), prep
            )
        if raw_rows and len(raw_rows[0]) > 0:
            return raw_rows[0][0]
        return None

    async def execute(self, sql, *args) -> int:
        """Execute a statement (INSERT, UPDATE, DELETE) and return the affected-row count.

        Returns the number of rows affected as a plain ``int`` — e.g. ``1`` for a
        single-row INSERT, ``5`` for an UPDATE that touched five rows, ``0`` when
        nothing matched. The native ``_db_execute`` already hands back that integer
        (parsed from PostgreSQL's command tag), so we return it directly.

            deleted = await db.execute("DELETE FROM sessions WHERE expires_at < NOW()")
            if deleted:
                logger.info("purged {n} expired sessions", n=deleted)
        """
        self._check_pool()
        prep = _prep_args(args)
        if _query_runs_bare(self):
            handle = self._pool_handle
            try:
                affected = _db_execute(handle, sql, prep)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        else:
            handle = self._effective_handle()
            affected = int(
                await self._run_tracked(
                    sql, lambda: _db_execute(handle, sql, prep), prep
                )
            )
        # What the statement leaves the driver owing — see `_after_statement`,
        # spelled out inline here because this is the per-request path.
        if _stmt_creates_extension(sql, "vector"):
            _db_register_vector(handle)
        if _stmt_creates_extension(sql, "hstore"):
            _db_register_hstore(handle)
        if is_ddl_statement(sql):
            _db_clear_stmt_cache()
        return affected

    async def execute_script(self, statements: Sequence[str]) -> None:
        """Run parameterless statements as ONE message: one round trip.

        The statements travel as a single simple-query message. Outside a
        transaction PostgreSQL runs such a message as one implicit
        transaction: every statement commits together or none does, and a
        ``SET LOCAL`` in it lasts until the message ends. Inside a transaction
        the statements join that transaction, as ``execute`` would.

        This is how a caller that must run several statements — a table, its
        indexes and triggers — pays one round trip and one commit for them
        instead of a BEGIN, the statements and a COMMIT each. On a busy host
        every round trip waits for both processes to be scheduled and every
        commit for its WAL flush, so that count is what the wall time
        multiplies.

        Each statement gets what ``execute`` gives it afterwards: a DDL
        statement drops the prepared-statement cache, a ``CREATE EXTENSION``
        for vector or hstore registers its type. A failing statement raises
        the typed error, and outside a transaction nothing in the message has
        taken effect.

        Statements carry no parameters and no trailing separator; an empty
        one is refused (PostgreSQL answers it with a message no execute
        expects).
        """
        self._check_pool()
        cleaned = [s.strip().rstrip(";").rstrip() for s in statements]
        if not cleaned or not all(cleaned):
            raise ValueError("execute_script needs at least one non-empty statement")
        sql = ";\n".join(cleaned)
        no_params: list[object] = []
        if _query_runs_bare(self):
            handle = self._pool_handle
            try:
                _db_execute(handle, sql, no_params)
            except RuntimeError as exc:
                raise _classify_pg_error(exc) from exc
        else:
            handle = self._effective_handle()
            await self._run_tracked(
                sql, lambda: _db_execute(handle, sql, no_params), no_params
            )
        for statement in cleaned:
            _after_statement(handle, statement)

    async def explain(
        self,
        sql: str,
        *args: object,
        analyze: bool = False,
        buffers: bool = False,
        verbose: bool = False,
    ) -> ExplainResult:
        """Run EXPLAIN on a query and return structured results.

        Returns an ExplainResult with the parsed plan tree, execution time,
        and convenience properties for checking index usage.

        Args:
            sql: The SQL query to explain.
            *args: Query parameters.
            analyze: If True, actually execute the query (EXPLAIN ANALYZE).
            buffers: If True, include buffer usage stats (requires analyze=True).
            verbose: If True, include verbose output.

        Usage:
            # Basic plan (no execution)
            result = await db.explain("SELECT * FROM users WHERE id = $1", 1)
            print(result.plan.node_type)  # "Index Scan"

            # With execution timing
            result = await db.explain("SELECT * FROM users", analyze=True, buffers=True)
            print(result.execution_time)     # 0.042 (ms)
            print(result.has_seq_scan)       # True
            print(result.seq_scan_tables)    # ["users"]

            # Assert performance in tests
            result = await db.explain(query, analyze=True)
            assert not result.has_seq_scan, f"Seq scan on: {result.seq_scan_tables}"
            assert result.execution_time < 5.0, f"Too slow: {result.execution_time}ms"
        """
        self._check_pool()

        # Build EXPLAIN options
        options = ["FORMAT JSON"]
        if analyze:
            options.append("ANALYZE")
        if buffers:
            options.append("BUFFERS")
        if verbose:
            options.append("VERBOSE")
        options_str = ", ".join(options)

        # Run EXPLAIN with JSON format for structured parsing
        explain_sql = f"EXPLAIN ({options_str}) {sql}"
        handle = self._effective_handle()
        explain_args = list(args)
        json_rows = await self._run_op(
            _classify_call(lambda: _db_query(handle, explain_sql, explain_args))
        )

        # PostgreSQL returns EXPLAIN JSON as a single row with a single column
        # containing the JSON array as a string
        raw_json = json_rows[0][0]
        plan_data = fast_json_loads(raw_json) if isinstance(raw_json, str) else raw_json

        # plan_data is a list with one element (the top-level plan object)
        top = plan_data[0] if plan_data else {}
        plan_raw = top.get("Plan", {})
        plan_node = _parse_plan_node(plan_raw) if plan_raw else None

        planning_time = float(top.get("Planning Time", 0))
        execution_time = float(top.get("Execution Time", 0))

        # Also get the text format for human-readable output
        text_options = []
        if analyze:
            text_options.append("ANALYZE")
        if buffers:
            text_options.append("BUFFERS")
        if verbose:
            text_options.append("VERBOSE")
        if text_options:
            text_sql = f"EXPLAIN ({', '.join(text_options)}) {sql}"
        else:
            text_sql = f"EXPLAIN {sql}"
        text_rows = await self._run_op(
            _classify_call(lambda: _db_query(handle, text_sql, explain_args))
        )
        text = "\n".join(
            list(row.values())[0] if isinstance(row, dict) else row[0]
            for row in text_rows
        )

        return ExplainResult(
            text=text,
            plan=plan_node,
            planning_time=planning_time,
            execution_time=execution_time,
            analyzed=analyze,
        )

    async def execute_many(self, sql, args_list):
        """Execute a statement with many parameter sets.

        Uses native batched wire protocol: Parse+Describe once, then N×(Bind+Execute)
        with 256KB flush batches. 10-100x faster than individual execute() calls
        for bulk INSERT/UPDATE operations.
        """
        self._check_pool()
        # Defensive copy per row: `_prep_args` may return the CALLER's own list
        # unchanged (no-Enum fast path), and `_run_op` defers the native write
        # to an executor thread — a caller mutating its arg_set list mid-flight
        # would otherwise change what gets written. `list(...)` snapshots each
        # set now. (Per-query `*args` are fresh tuples, so only the batch path
        # needs this.)
        rows = [list(_prep_args(arg_set)) for arg_set in args_list]
        if rows:
            handle = self._effective_handle()
            native_call = self._apply_execute_wrappers(
                sql, rows, _classify_call(lambda: _db_exec_many(handle, sql, rows))
            )
            await self._run_op(native_call)

    async def pipeline(self, queries: list[str]) -> list[list[tuple]]:
        """Send N SQL strings in one write and read their results in order.

        Each string is a simple-protocol query: no bind parameters (use
        ``query()`` for those), each its own statement, every value decoded
        from PostgreSQL's text format. The answer is one list of row tuples
        per query. A query the server refuses raises the typed error for its
        SQLSTATE, naming which query failed; outside a transaction the
        others still ran and committed, inside one the server refused every
        later one as well.
        """
        self._check_pool()
        handle = self._effective_handle()
        return await self._run_op(_classify_call(lambda: _db_pipeline(handle, queries)))

    async def copy_from(
        self, table: str, columns: list[str], rows: Sequence[Sequence[object]]
    ) -> int:
        """Bulk insert rows using PostgreSQL COPY FROM STDIN protocol.

        42.8x faster than individual INSERTs for large datasets. Each row is
        encoded as one COPY text line by ``encode_copy_row`` and sent over the
        COPY wire protocol — no per-row round-trips.

        Every value is encoded by ``pg_text_of``, which is the same text the
        bind-parameter path sends, so a row imported here holds exactly what
        the identical row written by ``INSERT`` holds — including a value that
        contains a tab, a newline, a backslash or the two characters ``\\N``,
        none of which can end the field or the row or become SQL NULL. ``None``
        IS SQL NULL. A value of a type this cannot encode is a ``TypeError``
        naming the type, never its ``repr`` written into the column. A list,
        tuple or dict for a json/jsonb column (read from the catalog once per
        call) is its JSON document by the bind-parameter rules; a row the
        server refuses raises with the server's own message.

        Acquires a pinned connection for the COPY operation and releases it
        when complete.

        Args:
            table: Target table name.
            columns: Column names (e.g., ["id", "name", "email"]).
            rows: List of rows, each row a list of values.

        Returns:
            Number of rows copied.

        Usage:
            count = await db.copy_from("users", ["name", "email"], [
                ["Alice", "alice@example.com"],
                ["Bob", "bob@example.com"],
            ])
        """
        self._check_pool()
        col_list = ", ".join(columns)
        copy_sql = f"COPY {table} ({col_list}) FROM STDIN"
        # COPY text carries no type, and a list has two spellings: the array
        # literal an array column reads and the JSON document a json/jsonb
        # column reads. The catalog says which columns are JSON, once per call.
        json_names = {
            r["attname"] for r in await self.query(_COPY_JSON_COLUMNS_SQL, table)
        }
        json_columns = frozenset(
            i for i, name in enumerate(columns) if _column_name(name) in json_names
        )
        # Native expects a list of COPY text lines, each with its terminating
        # newline; `encode_copy_row` is the only thing that builds one.
        text_rows = [encode_copy_row(row, json_columns) for row in rows]

        state = self._task_tx()
        if state is not None:
            # Inside a task-scoped (multiplexing) transaction: COPY must run on
            # the transaction's OWN pinned connection so the bulk insert
            # participates in the transaction (rolls back with it, sees its
            # uncommitted rows) instead of landing on a separate autocommit
            # connection. `_run_op` holds the tx lock and settle-shield.
            return await self._run_op(
                _classify_call(
                    lambda: _db_copy_from(state.pinned_handle, copy_sql, text_rows)
                )
            )

        # No task-scoped transaction: dedicated, non-pinned connection.
        # acquire + COPY + release all run on ONE thread, so the whole block is
        # offloaded as a unit — bulk COPY must not stall a multiplexing loop for
        # its full duration. (A THREAD-LOCAL single-flow transaction cannot be
        # joined here: `_db_copy_from` requires a pinned handle and the
        # thread-owned tx connection is not one — a native-API limitation.)
        pool_handle = self._pool_handle

        def _op() -> int:
            conn_handle = _db_conn_acquire(pool_handle)
            try:
                return _db_copy_from(conn_handle, copy_sql, text_rows)
            finally:
                _db_conn_release(conn_handle)

        return await _run_db_blocking(_classify_call(_op))

    async def copy_to(self, sql: str) -> list[str]:
        """Export rows using PostgreSQL COPY TO STDOUT protocol.

        Acquires a pinned connection for the COPY operation and releases it
        when complete.

        Args:
            sql: COPY SQL statement (e.g., "COPY users TO STDOUT").

        Returns:
            The server's COPY text lines, verbatim. PostgreSQL escapes a tab,
            a newline, a carriage return and a backslash inside a field and
            writes SQL NULL as ``\\N``, so read a line with ``decode_copy_row``
            — splitting on a tab is right only until a value contains one.

        Usage:
            rows = await db.copy_to("COPY users TO STDOUT")
            for row in rows:
                name, email = decode_copy_row(row)
        """
        self._check_pool()

        state = self._task_tx()
        if state is not None:
            # Inside a task-scoped (multiplexing) transaction: export from the
            # transaction's OWN pinned connection so it sees the transaction's
            # uncommitted rows (`_run_op` holds the tx lock + shield).
            return await self._run_op(
                _classify_call(lambda: _db_copy_to(state.pinned_handle, sql))
            )

        # No task-scoped transaction: dedicated, non-pinned connection (see the
        # copy_from note re: the thread-local single-flow tx native limitation).
        pool_handle = self._pool_handle

        def _op() -> list[str]:
            conn_handle = _db_conn_acquire(pool_handle)
            try:
                return _db_copy_to(conn_handle, sql)
            finally:
                _db_conn_release(conn_handle)

        return await _run_db_blocking(_classify_call(_op))

    async def server_cursor(
        self, sql: str, params: list[object] | None = None, page_size: int = 100
    ) -> DatabaseServerCursor:
        """Create a real PostgreSQL server-side cursor for large result streaming.

        Acquires a pinned connection, sends BEGIN + DECLARE CURSOR, and returns
        a cursor object that can FETCH pages. The cursor MUST be closed when done
        (use as async context manager).

        This pins a pool connection for the cursor's lifetime. Use sparingly —
        each active cursor consumes one pool slot.

        Usage:
            async with await db.server_cursor("SELECT * FROM big_table WHERE status = $1", ["active"]) as cursor:
                while True:
                    rows = await cursor.fetch_page()
                    if not rows:
                        break
                    process(rows)
        """
        self._check_pool()

        # Inside an existing transaction (task-scoped multiplexing OR thread-
        # local single-flow), the cursor must live on the transaction's OWN
        # connection so FETCH sees its uncommitted rows and the cursor is
        # discarded when the transaction rolls back — NOT on a separate
        # autocommit connection with its own BEGIN/COMMIT. `_effective_handle`
        # resolves to the pinned handle (task-scoped) or the thread-owned pool
        # handle (thread-local); both are honoured by `_db_query`/`_db_execute`
        # via `acquireConnByHandle`. DECLARE only (no BEGIN — already open);
        # `_run_op` serializes it under the tx lock (task-scoped) or runs it
        # inline (thread-local). The surrounding transaction owns COMMIT/ROLLBACK
        # and the connection release, so the returned cursor is "borrowed".
        if self.in_transaction():
            handle = self._effective_handle()
            cursor_name = f"hyper_sc_{_uuid.uuid4().hex[:12]}"
            declare_sql = f'DECLARE "{cursor_name}" CURSOR FOR {sql}'
            # A failed DECLARE aborts the caller's transaction; let it propagate
            # (their transaction() block rolls back) — do NOT release the
            # connection here, we do not own it.
            await self._run_op(
                _classify_call(lambda: _db_execute(handle, declare_sql, params or []))
            )
            return DatabaseServerCursor(
                cursor_name=cursor_name,
                conn_handle=-1,  # not owned — never released by the cursor
                pool_handle=self._pool_handle,
                page_size=page_size,
                _db_query=_db_query,
                _db_conn_execute=_db_conn_execute,
                _db_conn_release=_db_conn_release,
                _get_last_columns=_db_get_last_columns,
                query_handle=handle,
                owns_connection=False,
                _db_execute=_db_execute,
            )

        # Acquire pinned connection from pool (classified: a pool that cannot
        # open a connection is the platform's OperationalError).
        conn_handle = _classify_call(lambda: _db_conn_acquire(self._pool_handle))()

        # BEGIN + DECLARE must be wrapped: until DatabaseServerCursor exists,
        # this pinned connection has no owner to release it. If DECLARE raises
        # (bad SQL, missing table), the slot would leak and repeats drain the
        # pool. Roll back and release here, then re-raise.
        try:
            # Begin transaction (required for DECLARE CURSOR). Classify the raw
            # FFI error so a bad DECLARE (missing table, syntax error) raises the
            # SAME typed exception here on the autocommit path as it does inside a
            # transaction — one taxonomy regardless of the cursor's tx context.
            _classify_call(lambda: _db_conn_execute(conn_handle, "BEGIN", []))()

            # Generate unique cursor name
            cursor_name = f"hyper_sc_{_uuid.uuid4().hex[:12]}"

            # Build DECLARE CURSOR SQL
            declare_sql = f'DECLARE "{cursor_name}" CURSOR FOR {sql}'
            _classify_call(
                lambda: _db_conn_execute(conn_handle, declare_sql, params or [])
            )()
        except BaseException:
            # Release the pinned connection, but never let a cleanup failure
            # mask the original BEGIN/DECLARE error — suppress both cleanup steps.
            with suppress(Exception):
                _db_conn_execute(conn_handle, "ROLLBACK", [])
            with suppress(Exception):
                _db_conn_release(conn_handle)
            raise

        return DatabaseServerCursor(
            cursor_name=cursor_name,
            conn_handle=conn_handle,
            pool_handle=self._pool_handle,
            page_size=page_size,
            _db_query=_db_query,
            _db_conn_execute=_db_conn_execute,
            _db_conn_release=_db_conn_release,
            _get_last_columns=_db_get_last_columns,
        )

    def on_commit(self, callback: Effect) -> Effect:
        """Register a callback to run after the current transaction commits.

        Callbacks are called in registration order after COMMIT. If the
        transaction rolls back, callbacks are discarded — and a SAVEPOINT that
        rolls back counts as a rollback for everything registered inside it: a
        callback announces a write the block made, so undoing the block drops
        the announcement with it. The enclosing transaction's own callbacks are
        untouched, and a sibling block entered afterwards starts from the same
        boundary.

        With no transaction open the write it announces has already committed
        (autocommit), so the callback runs NOW, before this returns, and what
        it raises reaches the caller. It used to be queued on the thread's
        list instead, where the next UNRELATED transaction on this thread
        committed it — or rolled it back and dropped it — and until then it
        announced nothing at all. This method is synchronous and so cannot
        await: an async callback with no transaction open is refused by name.
        :meth:`defer_effect` is the spelling that works either way.

        Can be used as a decorator or called directly:

            db.on_commit(lambda: print("committed!"))

            @db.on_commit
            def after_commit():
                send_notification()

        Args:
            callback: Callable (sync, or async inside a transaction) to run
                after commit.
        """
        if self.in_transaction():
            self._get_on_commit_callbacks().append(callback)
            return callback  # allow use as decorator
        if inspect.iscoroutinefunction(callback):
            raise TypeError(
                "on_commit() with no transaction open runs the callback now, "
                "and a synchronous call cannot await an async one; use "
                "`await db.defer_effect(callback)`, which runs it now or after "
                "COMMIT"
            )
        result = callback()
        if inspect.isawaitable(result):
            # Closing a coroutine keeps it from warning "never awaited".
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError(
                "on_commit() with no transaction open runs the callback now, "
                "and it returned an awaitable a synchronous call cannot await; "
                "use `await db.defer_effect(callback)`"
            )
        return callback

    async def defer_effect(self, effect: Effect) -> None:
        """Run ``effect`` once the write it announces is visible to everyone.

        The ONE primitive for work that must not happen before COMMIT — a
        signal, a task enqueue, a NOTIFY, a file delete, a session or cache
        invalidation. Inside a transaction on this database it is queued and
        runs after the outermost COMMIT, in registration order; a rollback
        drops it, and a SAVEPOINT that rolls back drops everything queued
        inside it. With no transaction open the write has already committed,
        so it runs now and what it raises reaches the caller.

        After COMMIT each effect is isolated: one that raises is logged and the
        rest still run, because the write stands and nobody is left to receive
        the exception (see :meth:`_run_on_commit_callbacks`).

        The cost is one list append inside a transaction and one call outside
        it — nothing is allocated for a caller that has no transaction open.
        """
        if self.in_transaction():
            self._get_on_commit_callbacks().append(effect)
            return
        result = effect()
        if inspect.isawaitable(result):
            await result

    def on_rollback(self, compensation: Effect) -> None:
        """Undo, on rollback, a side effect already made outside the database.

        The mirror of :meth:`defer_effect` for work that has to happen BEFORE
        COMMIT — a file written so the row about to reference it can be
        committed — and must be taken back when the row never lands. It runs
        after the ROLLBACK (or the ROLLBACK TO SAVEPOINT of the block that
        registered it), most recent first; a COMMIT discards it.

        With no transaction open there is nothing that can roll back, so it is
        not registered at all. A compensation must not write to the database:
        it runs while the transaction that registered it is being unwound.
        """
        if self.in_transaction():
            self._get_on_commit_callbacks().append(_RollbackEffect(compensation))

    def _get_on_commit_callbacks(self) -> list[object]:
        """Return the pending on_commit callback list for the current scope.

        Inside a task-scoped (multiplexing-loop) transaction the list lives on
        the ``_TaskTxState`` so it shares that transaction's TASK affinity —
        consumed only by that task's own COMMIT/ROLLBACK. Otherwise it lives on
        the thread-local ``_tx_depth`` (single-flow loops): created lazily on
        first registration, consumed only by that thread's COMMIT/ROLLBACK.
        Never shared across tasks or threads.
        """
        state = self._task_tx()
        if state is not None:
            return state.callbacks
        callbacks = self._tx_depth.callbacks
        if callbacks is None:
            callbacks = []
            self._tx_depth.callbacks = callbacks
        return callbacks

    def _discard_callbacks_from(self, mark: int) -> list[_RollbackEffect]:
        """Drop the effects registered since ``mark``; return its compensations.

        ``mark`` is the callback-list length read when a SAVEPOINT was opened
        (0 for the outermost transaction), which is exactly the boundary
        between the enclosing transaction's effects and that block's own: every
        index at or past it was registered inside the block, including inside
        any nested block that had already released. Rolling the block back
        therefore truncates to ``mark`` — the block's announcements go, the
        enclosing transaction's stay, and a sibling block entered next reads
        the same boundary again.

        The block's :meth:`on_rollback` compensations are handed back, most
        recent first, for the caller to run once the ROLLBACK has been issued —
        they undo what the block did outside the database, in the reverse of
        the order it did it.

        In-place (``del`` on a slice) because callers hold the list this method
        was handed, not a copy of it.
        """
        callbacks = self._get_on_commit_callbacks()
        if len(callbacks) <= mark:
            return []
        compensations = [
            cb for cb in reversed(callbacks[mark:]) if isinstance(cb, _RollbackEffect)
        ]
        del callbacks[mark:]
        return compensations

    async def _run_on_commit_callbacks(self) -> None:
        """Execute and clear the current scope's on_commit callbacks.

        Runs AFTER the COMMIT has been issued and its context has closed, and
        every callback is isolated: one that raises is logged and the rest
        still run.

        Both of those are the same decision. These callbacks announce a fact
        the database has already accepted — a cache to drop, a session to
        invalidate, a signal to send — so one that fails cannot be allowed to
        unwind the write, and cannot be allowed to cancel the announcements
        queued behind it. A cache invalidation that throws must not silently
        take the session invalidation registered after it with it.

        This mirrors the isolation ``_shutdown`` gives shutdown hooks and
        ``send_robust`` gives signal receivers, for the same reason: past the
        commit there is nothing left to abort, so the only useful behaviour is
        to finish the work and say loudly what failed.
        """
        callbacks = self._get_on_commit_callbacks()
        pending = callbacks[:]
        callbacks.clear()
        await self._run_committed(pending)

    async def _run_committed(self, pending: list[object]) -> None:
        """Run ``pending`` — a committed transaction's callbacks, already taken
        off its list — each isolated (see :meth:`_run_on_commit_callbacks`)."""
        for cb in pending:
            if isinstance(cb, _RollbackEffect):
                # The transaction committed: nothing is taken back.
                continue
            try:
                result = cb()
                if inspect.isawaitable(result):
                    await result
            # blind-except: the transaction has already committed, so there
            # is nothing left to abort and no caller who can act on the type.
            # Every failure is logged with the callback's name and the rest
            # still run — see this method's docstring for why that is the only
            # useful behaviour past the commit.
            except Exception:
                logger.exception(
                    "on_commit callback {cb} failed AFTER the transaction "
                    "committed; the write stands and the remaining callbacks "
                    "still run",
                    # dynamic-attr: cb is an arbitrary user-supplied callable —
                    # a function, a bound method, a partial, a callable object
                    # — so there is no known type whose __qualname__ can be
                    # read directly, and repr() is the fallback when it has no
                    # name at all.
                    cb=getattr(cb, "__qualname__", repr(cb)),
                )

    @asynccontextmanager
    async def hold_connection(self):
        """Hold ONE pool connection for this flow until the block ends, with
        no transaction open on it.

        Every statement in the block runs on that connection and commits on
        its own, as it would outside the block; what the block removes is the
        per-statement checkout. A per-op thread (every thread the platform
        starts -- see ``hyperdjango.threadstart``) otherwise takes a pool
        connection for each statement and gives it back, and the pool resets
        the session on every give-back (``RESET ALL; CLOSE ALL; UNLISTEN *``,
        one round trip), so a loop of short statements on such a thread pays
        two round trips per statement. Inside the block it pays one, and the
        session is reset once, when the connection goes back.

        A ``transaction()`` opened inside the block runs on the held
        connection (BEGIN ... COMMIT on it) and leaves it held. Inside a
        transaction, inside another held block, and on a thread that already
        owns a connection for its life (a native request worker on its own
        loop) there is nothing to hold and the block changes nothing.

        Usage:
            async with db.hold_connection():
                while (row := await db.query_one(CLAIM_SQL, queue)) is not None:
                    await db.execute(FINISH_SQL, row["id"])
        """
        self._check_pool()
        if (
            self._task_tx() is not None
            or self.in_transaction()
            or (
                _loop_offload(asyncio.get_running_loop()) is None
                and not _held_by_another_flow(self)
                # Asked last: on a thread that is about to use its own
                # connection it claims the slot its first statement would.
                and _db_thread_holds_conn(self._pool_handle)
            )
        ):
            yield self
            return

        pool_handle = self._pool_handle
        # Same cancellation discipline as the task-scoped transaction's
        # acquire: the acquire runs to completion even if this Task is
        # cancelled while awaiting it, so it is shielded, and a cancelled
        # waiter's connection is released once the acquire settles -- exactly
        # once (`_Once`), since a duplicate release of a since-reused pinned
        # slot would hand back another flow's live connection.
        acquire_fut = asyncio.ensure_future(
            _run_db_blocking(_classify_call(lambda: _db_conn_acquire(pool_handle)))
        )
        try:
            pinned = await asyncio.shield(acquire_fut)
        except BaseException:
            orphan_once = _Once()

            def _release_orphan(fut: asyncio.Future[int]) -> None:
                if (
                    fut.cancelled()
                    or fut.exception() is not None
                    or not orphan_once.first()
                ):
                    return
                with suppress(Exception):
                    _db_conn_release(fut.result())

            acquire_fut.add_done_callback(_release_orphan)
            raise
        # depth 0: the connection is held and no transaction is open on it
        # (see `_TaskTxState`). Copy-on-write, as the transaction's registry.
        state = _TaskTxState(depth=0, pinned_handle=pinned, callbacks=[])
        current = _tx_context.get()
        registry = dict(current) if current else {}
        registry[id(self)] = state
        token = _tx_context.set(registry)
        try:
            yield self
        finally:
            _tx_context.reset(token)
            with suppress(Exception):
                _db_conn_release(pinned)

    @asynccontextmanager
    async def _transaction_on_held(
        self,
        state: _TaskTxState,
        *,
        isolation_level: str | None,
        timeout_sql: str | None,
    ):
        """The outermost transaction of a ``hold_connection()`` block: BEGIN on
        the held connection, COMMIT or ROLLBACK on it, and the connection stays
        held. Control statements settle under the state's lock, as the
        task-scoped transaction's do (see `_transaction_multiplexed`)."""
        pinned = state.pinned_handle
        async with state.lock:
            await _run_db_settled(
                _classify_call(
                    lambda: _db_execute(pinned, _begin_statement(isolation_level), [])
                )
            )
            state.depth = 1
        committed: list[object] | None = None
        try:
            if timeout_sql is not None:
                async with state.lock:
                    await _run_db_settled(
                        _classify_call(lambda: _db_execute(pinned, timeout_sql, []))
                    )
            yield self
            async with state.lock:
                await _run_db_settled(
                    _classify_call(lambda: _db_execute(pinned, "COMMIT", []))
                )
            committed = state.callbacks[:]
            state.callbacks.clear()
        except BaseException:
            compensations = self._discard_callbacks_from(0)
            with suppress(Exception):
                _db_execute(pinned, "ROLLBACK", [])
            state.depth = 0
            if compensations:
                await _run_rollback_effects(compensations)
            raise
        finally:
            state.depth = 0
        if committed is not None:
            await self._run_committed(committed)

    @asynccontextmanager
    async def transaction(
        self,
        savepoint_name: str | None = None,
        *,
        isolation_level: str | None = None,
        statement_timeout_seconds: float | None = None,
    ):
        """Context manager for a database transaction with savepoint support.

        Supports nesting: outer call uses BEGIN/COMMIT, inner calls use
        SAVEPOINT/RELEASE SAVEPOINT. Inner rollback only affects the savepoint,
        not the outer transaction.

        ``isolation_level`` (outermost transaction only) selects the SQL isolation
        level — ``"read_committed"`` (PostgreSQL default), ``"repeatable_read"``,
        or ``"serializable"`` — for operations that need protection from phantom
        reads / write skew (balances, inventory, bookings). It is refused on a
        nested (savepoint) transaction, which inherits the outer level.

        ``statement_timeout_seconds`` (outermost transaction only) bounds every
        statement in the block: it is issued as ``SET LOCAL statement_timeout``
        right after BEGIN on the transaction's own connection, so it ends with
        the transaction and the pooled connection's next user never sees it. A
        statement that outlives it raises
        :class:`~hyperdjango.db.pgzig_connection.QueryCanceled` (SQLSTATE
        57014) and the transaction rolls back. Validated by
        :func:`statement_timeout_ms` before BEGIN. Refused on a nested block: a
        ``SET LOCAL`` made at a savepoint outlives its RELEASE, so it would bound
        the enclosing transaction too — call :meth:`set_statement_timeout`
        inside the block when that is what is meant.

        on_commit() callbacks are executed after the outermost COMMIT.

        Usage:
            async with db.transaction():          # BEGIN
                await db.execute("INSERT ...")
                db.on_commit(lambda: print("done!"))
                async with db.transaction():      # SAVEPOINT sp_2
                    await db.execute("INSERT ...")
                # RELEASE SAVEPOINT sp_2
            # COMMIT → on_commit callbacks run here

            async with db.transaction(isolation_level="serializable"):
                await db.execute("UPDATE accounts SET ...")

            async with db.transaction(statement_timeout_seconds=30):
                await db.execute("UPDATE ledger SET ...")  # cancelled past 30 s
        """
        self._check_pool()
        # Validated before anything is sent, so a bad value never opens (and
        # then has to roll back) a transaction.
        timeout_sql = (
            None
            if statement_timeout_seconds is None
            else _statement_timeout_statement(statement_timeout_seconds)
        )

        # This flow's open transactions, which `transaction_db()` answers
        # from (see `_flow_transactions`). A block nested on the handle
        # already innermost adds nothing.
        flow = _flow_transactions.get()
        token = (
            None if flow and flow[-1] is self else _flow_transactions.set((*flow, self))
        )
        try:
            # On a MULTIPLEXING loop (shared WS pool / reactor) many coroutines run
            # on one thread and share the thread's pinned pool connection + the
            # thread-local `_tx_depth` — so two concurrent transactions would issue
            # each other's SAVEPOINTs on one connection. On a PER-OP thread (every
            # thread the platform starts: task workers, schedulers, background
            # jobs, executor threads — see `hyperdjango.threadstart`) there is no
            # thread-owned connection at all: each statement on the pool handle
            # takes a connection and gives it back, so a BEGIN would land on one
            # connection and the next statement on another. Both run a TASK-scoped
            # transaction that owns its OWN pinned connection (see
            # `_transaction_multiplexed`). On a request worker's single-flow loop
            # the thread-local path is correct and connection-efficient, so it is
            # preserved byte-for-byte below.
            loop = asyncio.get_running_loop()
            owner = _connection_owners().get(self._pool_handle)
            # Another flow holds this thread's connection in a transaction (a
            # sibling task, or this task through another handle on one pool),
            # or this task's transaction already runs on its own connection:
            # the task-scoped path, never a statement inside another's block.
            shared = owner is not None and (
                owner.db is not self or owner not in _HELD_OWNERS.get()
            )
            # And a thread whose statements do not all land on one connection
            # -- a per-op thread, or one that found every thread-owned slot
            # taken (more worker threads than the native slot table holds) --
            # gets the task-scoped path too: on the thread-local path its
            # BEGIN would go to one connection and its next statement to
            # another, autocommitted (`_db_thread_holds_conn`). Asked last,
            # for the outermost block only, so it is asked exactly when the
            # thread is about to send BEGIN on its own connection (and claims
            # the slot that BEGIN would); a nested block runs where its outer
            # one does.
            if (
                _loop_offload(loop) is not None
                or shared
                or self._task_tx() is not None
                or (
                    self._tx_depth.depth == 0
                    and not _db_thread_holds_conn(self._pool_handle)
                )
            ):
                async with self._transaction_multiplexed(
                    savepoint_name,
                    isolation_level=isolation_level,
                    timeout_sql=timeout_sql,
                ) as db:
                    yield db
                return

            # Track nesting depth per-thread (_ThreadTxState defaults .depth to 0).
            depth = self._tx_depth.depth

            if depth == 0:
                # Outermost: real transaction (optionally at a chosen isolation level).
                # Control statements classify too (a COMMIT can fail with a
                # serialization/deadlock error) so the whole transaction speaks the
                # unified taxonomy, not just the queries inside it.
                _classify_call(
                    lambda: _db_execute(
                        self._pool_handle, _begin_statement(isolation_level), []
                    )
                )()
                self._tx_depth.depth = 1
                owners = _connection_owners()
                held = _ConnectionOwner(self)
                owners[self._pool_handle] = held
                held_token = _HELD_OWNERS.set((*_HELD_OWNERS.get(), held))
                committed = False
                try:
                    # Inside the try, so a refused SET rolls the BEGIN back.
                    if timeout_sql is not None:
                        _classify_call(
                            lambda: _db_execute(self._pool_handle, timeout_sql, [])
                        )()
                    yield self
                    _classify_call(
                        lambda: _db_execute(self._pool_handle, "COMMIT", [])
                    )()
                    committed = True
                except BaseException:
                    # BaseException (not just Exception) so asyncio.CancelledError
                    # — client disconnect / request timeout mid-transaction — still
                    # rolls back. Without it the cancelled writes stay on the pinned
                    # connection and the NEXT transaction on this loop thread commits
                    # them silently (proven: "idle in transaction" + committed
                    # cancelled INSERT).
                    # Discard on_commit callbacks on rollback (this thread's only),
                    # keeping the compensations to run once the ROLLBACK is issued.
                    compensations = self._discard_callbacks_from(0)
                    with suppress(Exception):
                        _db_execute(self._pool_handle, "ROLLBACK", [])
                    if compensations:
                        self._tx_depth.depth = 0
                        await _run_rollback_effects(compensations)
                    raise
                finally:
                    self._tx_depth.depth = 0
                    owners.pop(self._pool_handle, None)
                    _HELD_OWNERS.reset(held_token)
                # Past the COMMIT and outside its try: a failing callback can no
                # longer be mistaken for a failed transaction.
                if committed:
                    await self._run_on_commit_callbacks()
            else:
                # Nested: use savepoint. Isolation level is a property of the whole
                # transaction and can't be changed at a savepoint — refuse it here so
                # a caller isn't misled into thinking a nested block runs stricter.
                if isolation_level is not None:
                    raise ValueError(
                        "isolation_level can only be set on the outermost transaction, "
                        "not a nested (savepoint) block"
                    )
                if timeout_sql is not None:
                    raise ValueError(_NESTED_STATEMENT_TIMEOUT_REFUSAL)
                sp_name = savepoint_name or f"sp_{depth + 1}"
                # Where this block's own on_commit callbacks will start. Everything
                # from here on is announcing a write this savepoint made, so the
                # rollback arm truncates back to it — see `_discard_callbacks_from`.
                callback_mark = len(self._get_on_commit_callbacks())
                _classify_call(
                    lambda: _db_execute(self._pool_handle, f"SAVEPOINT {sp_name}", [])
                )()
                self._tx_depth.depth = depth + 1
                try:
                    yield self
                    _classify_call(
                        lambda: _db_execute(
                            self._pool_handle, f"RELEASE SAVEPOINT {sp_name}", []
                        )
                    )()
                except BaseException:
                    # BaseException so CancelledError rolls the savepoint back too
                    # (see the outer arm) rather than leaving it half-applied.
                    compensations = self._discard_callbacks_from(callback_mark)
                    with suppress(Exception):
                        _db_execute(
                            self._pool_handle, f"ROLLBACK TO SAVEPOINT {sp_name}", []
                        )
                    if compensations:
                        self._tx_depth.depth = depth
                        await _run_rollback_effects(compensations)
                    raise
                finally:
                    self._tx_depth.depth = depth
        finally:
            if token is not None:
                _flow_transactions.reset(token)

    @asynccontextmanager
    async def _transaction_multiplexed(
        self,
        savepoint_name: str | None = None,
        *,
        isolation_level: str | None = None,
        timeout_sql: str | None = None,
    ):
        """Task-scoped transaction for multiplexing loops and per-op threads.

        The outermost enter ACQUIRES A DEDICATED pool connection and pins it for
        the whole block; every query in the block routes to it via
        `_effective_handle` (task-scoped state in `_tx_context`), so concurrent
        transactions on the same loop can never touch each other's connection or
        nesting depth. Nested enters use SAVEPOINTs on that same connection.
        The connection acquire and BEGIN/COMMIT/SAVEPOINT/RELEASE are offloaded
        to the DB executor so they don't stall the loop. Error-path cleanup
        (ROLLBACK, connection release) runs INLINE and synchronously — a native
        call, not an ``await`` — so a cancellation propagating through the block
        can't re-raise inside cleanup and mask the original exception.
        """
        state = self._task_tx()
        if state is not None and state.depth == 0:
            # A `hold_connection()` block with no transaction open yet: the
            # outermost BEGIN goes on the held connection, which stays held.
            async with self._transaction_on_held(
                state, isolation_level=isolation_level, timeout_sql=timeout_sql
            ) as db:
                yield db
            return
        if state is not None:
            # Nested: SAVEPOINT on this transaction's own pinned connection.
            # Isolation level belongs to the whole transaction — refuse it here
            # (mirrors the thread-local path) rather than silently ignore it.
            if isolation_level is not None:
                raise ValueError(
                    "isolation_level can only be set on the outermost transaction, "
                    "not a nested (savepoint) block"
                )
            if timeout_sql is not None:
                raise ValueError(_NESTED_STATEMENT_TIMEOUT_REFUSAL)
            pinned = state.pinned_handle
            # Hold the transaction lock across BOTH the depth read (for the
            # default savepoint name) AND the increment: two sibling tasks
            # entering a nested block concurrently would otherwise both read the
            # same ``depth`` and pick the same ``sp_N`` name, then both increment
            # → colliding SAVEPOINTs / corrupted depth. ``sp_name`` is finalized
            # here so the except/finally arms below can reference it.
            sp_name = savepoint_name
            # Read under the same lock as the depth, for the same reason: it is
            # this block's on_commit boundary, and the rollback arm truncates
            # back to it so a rolled-back savepoint's callbacks never announce a
            # write that was undone.
            callback_mark = 0
            async with state.lock:
                if sp_name is None:
                    sp_name = f"sp_{state.depth + 1}"
                callback_mark = len(state.callbacks)
                # Settle the SAVEPOINT before releasing the lock (and before
                # propagating any cancellation): an abandoned in-flight SAVEPOINT
                # would race the outer transaction's inline ROLLBACK on this same
                # pinned connection.
                await _run_db_settled(
                    _classify_call(
                        lambda: _db_execute(pinned, f"SAVEPOINT {sp_name}", [])
                    )
                )
                state.depth += 1
            try:
                yield self
                # Settle RELEASE before the except-path ROLLBACK TO SAVEPOINT
                # below can touch the same connection under cancellation. Under
                # the lock so a sibling op can't be mid-flight on the connection.
                async with state.lock:
                    await _run_db_settled(
                        _classify_call(
                            lambda: _db_execute(
                                pinned, f"RELEASE SAVEPOINT {sp_name}", []
                            )
                        )
                    )
            except BaseException:
                compensations = self._discard_callbacks_from(callback_mark)
                with suppress(Exception):
                    _db_execute(pinned, f"ROLLBACK TO SAVEPOINT {sp_name}", [])
                if compensations:
                    await _run_rollback_effects(compensations)
                raise
            finally:
                # Plain decrement (no lock): it derives nothing and is atomic on
                # the single loop thread. Keeping it await-free means a
                # cancellation propagating through cleanup can't strand ``depth``
                # one too high — mirrors the original synchronous restore.
                state.depth -= 1
            return

        # Outermost: acquire a dedicated connection and BEGIN on it.
        pool_handle = self._pool_handle

        # Acquire + BEGIN as ONE offloaded op that owns its own cleanup: if BEGIN
        # fails it releases the connection internally and only ever returns a
        # handle once the connection is fully pinned AND a transaction is open.
        def _acquire_and_begin() -> int:
            # Classified like the BEGIN after it: a pool that cannot open a
            # connection (a restarting or failed-over server) is the
            # platform's OperationalError, never the driver's raw DbError --
            # which every caller's `except DatabaseError` would miss.
            h = _classify_call(lambda: _db_conn_acquire(pool_handle))()
            try:
                _classify_call(
                    lambda: _db_execute(h, _begin_statement(isolation_level), [])
                )()
            except BaseException:
                with suppress(Exception):
                    _db_conn_release(h)
                raise
            if timeout_sql is not None:
                try:
                    _classify_call(lambda: _db_execute(h, timeout_sql, []))()
                except BaseException:
                    # The BEGIN is open: end it before the connection goes back.
                    with suppress(Exception):
                        _db_execute(h, "ROLLBACK", [])
                    with suppress(Exception):
                        _db_conn_release(h)
                    raise
            return h

        # CANCELLATION SAFETY: the acquire is offloaded to the DB executor and
        # runs to completion even if THIS Task is cancelled while awaiting it —
        # so a naive `await` would pin a connection whose handle we then throw
        # away (leak). Shield the op so cancellation can't abandon it, and if we
        # are cancelled anyway, register a done-callback that rolls back and
        # releases the connection once the shielded op settles. Cleanup runs
        # inline (native, no await) — consistent with the error-path policy in
        # this method's docstring.
        begin_fut = asyncio.ensure_future(_run_db_blocking(_acquire_and_begin))
        try:
            pinned = await asyncio.shield(begin_fut)
        except BaseException:
            orphan_once = _Once()

            def _release_orphan(fut: asyncio.Future[int]) -> None:
                # Only a fully-successful acquire+BEGIN leaves a connection we
                # own; a failed op already released it internally. And release
                # exactly once (orphan_once): under the free-threaded scheduler
                # this cleanup can be driven more than once, and a duplicate
                # release of a since-reused pinned slot would return ANOTHER
                # task's live connection to the pool (a "steal").
                if (
                    fut.cancelled()
                    or fut.exception() is not None
                    or not orphan_once.first()
                ):
                    return
                h = fut.result()
                with suppress(Exception):
                    _db_execute(h, "ROLLBACK", [])
                with suppress(Exception):
                    _db_conn_release(h)

            begin_fut.add_done_callback(_release_orphan)
            raise
        state = _TaskTxState(
            depth=1,
            pinned_handle=pinned,
            callbacks=[],
        )
        # Copy-on-write the registry so a child Task spawned mid-transaction
        # can't mutate this Task's (or its parent's) view.
        current = _tx_context.get()
        registry = dict(current) if current else {}
        registry[id(self)] = state
        token = _tx_context.set(registry)
        # Exactly-once release for the success/finally path too — same no-GIL
        # duplicate-dispatch hazard as the orphan callback above.
        release_once = _Once()
        committed: list[object] | None = None
        try:
            yield self
            # Settle the COMMIT before the except-path inline ROLLBACK (and the
            # finally-path connection release) can run: under cancellation an
            # unshielded COMMIT await would resume into that cleanup while the
            # executor thread was still committing on this same pinned
            # connection → two concurrent commands → protocol desync. Under the
            # lock so a sibling task's op can't be in flight on the connection
            # while we COMMIT.
            async with state.lock:
                await _run_db_settled(
                    _classify_call(lambda: _db_execute(pinned, "COMMIT", []))
                )
            # This transaction's callbacks, taken while its state still
            # resolves them; they run once its context has closed.
            committed = state.callbacks[:]
            state.callbacks.clear()
        except BaseException:
            # Discard this transaction's on_commit callbacks on rollback,
            # keeping the compensations to run once the ROLLBACK is issued.
            compensations = self._discard_callbacks_from(0)
            with suppress(Exception):
                _db_execute(pinned, "ROLLBACK", [])
            if compensations:
                await _run_rollback_effects(compensations)
            raise
        finally:
            _tx_context.reset(token)
            if release_once.first():
                with suppress(Exception):
                    _db_conn_release(pinned)
        # Past the COMMIT, the context closed and the connection given back —
        # as on the thread-local path: a callback announces a committed fact,
        # and the transaction it asks about (``transaction_db()``,
        # ``in_transaction()``) is the enclosing one, if any.
        if committed is not None:
            await self._run_committed(committed)

    @contextmanager
    def execute_wrapper(self, wrapper: Callable):
        """Context manager for query instrumentation.

        The wrapper function is called for every query executed by THIS flow
        while the context manager is active — this thread, and any task it
        starts from inside the block. It receives (execute, sql, params) and
        must call execute(sql, params) to proceed. A query issued concurrently
        by another thread or another task does not pass through it, and leaving
        this block removes this block's wrapper and no other's.

        Usage:
            def log_queries(execute, sql, params):
                start = time.perf_counter()
                result = execute(sql, params)
                elapsed = time.perf_counter() - start
                print(f"{elapsed*1000:.1f}ms: {sql}")
                return result

            with db.execute_wrapper(log_queries):
                await db.query("SELECT * FROM users")

            # Block all queries (useful in tests)
            def block_queries(execute, sql, params):
                raise RuntimeError(f"Unexpected query: {sql}")

            with db.execute_wrapper(block_queries):
                # Any query here raises RuntimeError
                ...
        """
        key = id(self)
        # Replace, never mutate — both the registry and this instance's stack
        # within it — and on the way out remove THIS wrapper by identity rather
        # than whichever one happens to be last. Between them those two rules
        # make the block's scope exact: the ContextVar keeps a concurrent
        # flow's wrapper out of this stack entirely, and the identity search
        # means leaving cannot take a wrapper this block did not install —
        # including when two blocks on one flow are left in the order they were
        # entered rather than the reverse. The last occurrence is the one
        # removed, so installing the same callable twice is two independent
        # blocks. The registry is copied rather than updated in place because a
        # child task shares its parent's dict object until one of them writes.
        registry = _execute_wrapper_context.get()
        entered = {} if registry is None else dict(registry)
        entered[key] = (*entered.get(key, ()), wrapper)
        _execute_wrapper_context.set(entered)
        try:
            yield
        finally:
            current = _execute_wrapper_context.get()
            stack = () if current is None else current.get(key, ())
            for i in range(len(stack) - 1, -1, -1):
                if stack[i] is wrapper:
                    remaining = stack[:i] + stack[i + 1 :]
                    left = dict(current)
                    # The key goes when its last wrapper does, so the registry
                    # holds nothing for an instance no block is open on.
                    if remaining:
                        left[key] = remaining
                    else:
                        del left[key]
                    _execute_wrapper_context.set(left or None)
                    break

    @asynccontextmanager
    async def atomic(
        self,
        savepoint_name: str | None = None,
        *,
        isolation_level: str | None = None,
        statement_timeout_seconds: float | None = None,
    ):
        """Alias for transaction()."""
        async with self.transaction(
            savepoint_name=savepoint_name,
            isolation_level=isolation_level,
            statement_timeout_seconds=statement_timeout_seconds,
        ):
            yield self

    async def set_statement_timeout(self, seconds: float) -> None:
        """Bound every later statement of the open transaction to ``seconds``.

        Issues ``SET LOCAL statement_timeout`` on the transaction's own
        connection, so the bound lasts until the transaction ends — COMMIT or
        ROLLBACK resets it, and the pooled connection's next user runs with the
        server default. Set inside a savepoint, it outlives that savepoint's
        RELEASE and is undone by its ROLLBACK TO (PostgreSQL's ``SET LOCAL``
        rule). A statement that outlives it raises
        :class:`~hyperdjango.db.pgzig_connection.QueryCanceled`.

        Raises :class:`StatementTimeoutOutsideTransactionError` when no
        transaction is open: a ``SET LOCAL`` there changes nothing, so the
        caller would believe in a bound that does not exist. The value is
        validated by :func:`statement_timeout_ms` first.
        """
        sql = _statement_timeout_statement(seconds)
        if not self.in_transaction():
            raise StatementTimeoutOutsideTransactionError(
                f"set_statement_timeout({seconds!r}) outside a transaction: "
                f"SET LOCAL would end with the statement and bound nothing; "
                f"call it inside `async with db.transaction():`, or pass "
                f"`db.transaction(statement_timeout_seconds=...)`"
            )
        await self.execute(sql)

    def heartbeat_stats(self) -> HeartbeatStats | None:
        """The pool heartbeat's health snapshot, or None when this process
        runs none (``DB_HEALTHCHECK_ENABLED`` off, the default).

        The heartbeat is decided at construction and runs from ``connect()``
        to ``disconnect()`` (``running`` says which); the snapshot is the
        same one its ``hyperdjango_db_pool_heartbeat_*`` series publish.
        """
        if self._heartbeat is None:
            return None
        return self._heartbeat.stats()

    def pool_stats(self) -> dict[str, int | str]:
        """Return connection pool statistics.

        Counters are integers; ``database`` and ``search_path`` are the strings
        the NATIVE pool holds, so a reader can tell a pool that was given a
        schema from one that silently was not (``search_path`` is empty for the
        server's own default). How the pool's newest connection is carried:
        ``host`` (``host:port`` of the target's host it reached -- a failover
        list's current server -- or a socket directory; "" before the first
        connect), ``tls`` and ``gss`` (1 when the session is TLS / GSSAPI
        encrypted) and ``tls_version`` (``TLSv1.3``; "" in clear text).
        """
        self._check_pool()
        return _db_pool_stats(self._pool_handle)

    @property
    def is_connected(self):
        return self._pool is not None

    @property
    def backend(self):
        return self._backend or "none"

    def __repr__(self):
        return f"Database({self.url!r}, backend={self.backend})"


# Every query finds its method on this class and every transaction question
# reaches the `_tx_depth` property on it; the state class is built on each
# thread's first question. Both are class statements run at import.
pin_class(Database)
pin_class(_ThreadTxState)


# Global database instance — lazily created from settings on first use.
# No manual set_db() required for common usage.
_db: Database | None = None
_db_lock = threading.Lock()


def get_db() -> Database:
    """Get the default database connection.

    Lazily creates and connects a Database instance from the DATABASE_URL
    setting on first access. Thread-safe.

    Connection is synchronous — pg.zig pool creation via _db_configure is
    a blocking C call (~10ms) that doesn't need an event loop.
    """
    global _db
    if _db is not None:
        return _db
    with _db_lock:
        # Double-check after lock
        if _db is not None:
            return _db
        url = _get_setting("DATABASE_URL")
        if not url:
            raise RuntimeError(
                "No database configured. Set DATABASE_URL in settings or "
                "pass database= to HyperApp()."
            )
        db = Database(url)
        # Direct synchronous pool acquisition — Database.connect() is async in
        # signature only for the background pool operations it starts after
        # this, and there is no loop here to start them on.
        db.open_pool()
        db.pin_process_lifetime()
        _db = db
        return _db


def open_db() -> Database | None:
    """The default database when it is already open, else ``None`` — for code
    that must use the application's database but never open one itself (a
    worker's warm-up: an application that never touches a database must not
    get a pool because a worker started)."""
    db = _db
    return db if db is not None and db.is_connected else None


def set_db(db: Database | None):
    """Explicitly set the global database instance (or clear it with ``None``).

    Used by CLI commands and test infrastructure. For normal app usage,
    get_db() auto-creates from DATABASE_URL setting.

    Installing a Database is what makes it the process's — every query from
    here on reaches it — so it is pinned here, as the default build in
    :func:`get_db` pins its own. See :meth:`Database.pin_process_lifetime`.
    """
    global _db
    if db is not None:
        db.pin_process_lifetime()
    _db = db


@dataclass(frozen=True, slots=True)
class DefaultAdoption:
    """What :func:`adopt_default_db` did: whether ``db`` became the default,
    and the default it displaced (to put back when ``db``'s owner stops)."""

    db: Database
    adopted: bool
    displaced: Database | None


def release_default_db(adoption: DefaultAdoption) -> None:
    """Put back the default an adoption displaced, if ``db`` is still it.

    The mirror of :func:`adopt_default_db`, called when the application that
    adopted stops: a caller that installed a default before starting the
    application (``hyper setup`` running a seed, a test) gets its own back,
    connected, instead of the application's disconnected one.
    """
    global _db
    if not adoption.adopted:
        return
    with _db_lock:
        if _db is adoption.db:
            _db = adoption.displaced


def adopt_default_db(db: Database) -> DefaultAdoption:
    """Make ``db`` the process default unless a different database is.

    What an application's startup calls on its connected ``app.db``. A model
    queries the process default and an application's own subsystems (the
    organizations layer, a meter engine) write through ``app.db``; when the
    two are different ``Database`` objects on the same connection string, a
    transaction opened on one is invisible to the other, and every service
    that noticed wrote a ``set_db(app.db)`` startup hook to close the gap.

    Installed when there is no default yet, or when the default connects to
    the same database and schema (a duplicate ``get_db`` built lazily before
    boot). A default on another database or schema was installed on purpose
    — a test harness's, a second application's — and is left alone. The
    record it returns is what :func:`release_default_db` needs to put the
    displaced default back when the application stops. A ``db`` that already
    is the default was installed by someone else and is not adopted again.
    """
    global _db
    with _db_lock:
        current = _db
        if current is db or (
            current is not None
            and (current.url != db.url or current.search_path != db.search_path)
        ):
            return DefaultAdoption(db=db, adopted=False, displaced=None)
        db.pin_process_lifetime()
        _db = db
        return DefaultAdoption(db=db, adopted=True, displaced=current)


def jsonb_param(value: JSONValue) -> Jsonb:
    """``value`` as a jsonb parameter: a :class:`Jsonb` of its document.

    The driver writes the JSON document itself only for a dict or a list; a
    scalar is sent as its text, so a ``str`` bound to a jsonb parameter would
    reach the server as ``abc`` (not JSON) and ``"5"`` would come back as the
    number 5. Passing any JSON value through this — an object, an array, a
    string, a number, a boolean, ``None`` as JSON ``null`` — binds exactly that
    value, declared jsonb, and it reads back as itself. A value with no JSON
    form (NaN, bytes, a datetime, a non-str key) is a ``ValueError`` naming
    it, never a stand-in. For SQL NULL, bind ``None`` directly instead.
    """
    return Jsonb.of(value)


def transaction_db(db: Database | None = None) -> Database | None:
    """The database a transaction is open on for this flow, or None.

    ``db`` is the connection the caller wrote through — it matters which one,
    because a transaction is open on a particular :class:`Database`, and
    asking the process default about a write made through a router-chosen,
    ``using()`` or per-tenant connection answers about the wrong session.

    ``None``, or an object that is not a framework ``Database`` (a model wired
    to another driver's connection), is a caller that does not hold the
    connection — a task enqueue, a channel publish, a signal — and it is
    answered with the transaction this flow is in, on whichever handle
    ``transaction()`` / ``atomic()`` opened it: the innermost one still open.
    A flow in no transaction asks the process default as it stands: when none
    has been installed there is no transaction on it, and this never builds
    one just to ask — :func:`get_db` would open a pool to answer a question
    whose answer is already "no".
    """
    if not isinstance(db, Database):
        for open_db in reversed(_flow_transactions.get()):
            # A handle whose block is finishing — its COMMIT issued, its
            # on_commit callbacks running — is no longer in a transaction, and
            # the flow's answer is the one around it.
            if open_db.in_transaction():
                return open_db
    target = db if isinstance(db, Database) else _db
    if target is None or not target.in_transaction():
        return None
    return target


async def defer_effect(effect: Effect, db: Database | None = None) -> None:
    """:meth:`Database.defer_effect` on ``db``, or on the flow's transaction.

    For a caller that announces a write but does not hold the connection it
    went through — a signal, a channel publish, a task enqueue. Without
    ``db`` the effect waits for the transaction this flow is in, on whichever
    handle it was opened (:func:`transaction_db`). With no
    transaction open on that database (or no database at all) the effect runs
    now.
    """
    target = transaction_db(db)
    if target is not None:
        target._get_on_commit_callbacks().append(effect)
        return
    result = effect()
    if inspect.isawaitable(result):
        await result


@dataclass(slots=True)
class CursorPage:
    """A single page of results from a server-side cursor."""

    rows: list[dict[str, object]]
    page_number: int
    row_count: int
    total_fetched: int
    is_last: bool


class DatabaseServerCursor:
    """Real PostgreSQL server-side cursor with DECLARE CURSOR / FETCH / CLOSE.

    Pins a pool connection for the cursor's lifetime. The cursor operates
    inside a transaction (BEGIN) that is committed on close.

    This is NOT the keyset pagination trick — this is a real database cursor
    that holds position in the result set. The database maintains the cursor
    state, and FETCH retrieves the next N rows without re-executing the query.

    Properties:
    - O(1) memory per page (only current page in memory)
    - O(1) per FETCH (no OFFSET scanning, no re-execution)
    - Requires a pinned pool connection (consumes one pool slot)
    - Must be explicitly closed (connection is not returned to pool until close)
    - Works with read replicas (create from replica Database instance)

    Usage:
        async with await db.server_cursor("SELECT * FROM big_table", page_size=100) as cursor:
            async for page in cursor:
                print(f"Page {page.page_number}: {len(page.rows)} rows")
                process(page.rows)

    For read-replica routing:
        replica_db = connection_manager["replica"]
        async with await replica_db.server_cursor(sql) as cursor:
            async for page in cursor:
                ...
    """

    def __init__(
        self,
        cursor_name: str,
        conn_handle: int,
        pool_handle: int,
        page_size: int,
        _db_query: object,
        _db_conn_execute: object,
        _db_conn_release: object,
        _get_last_columns: object,
        query_handle: int | None = None,
        owns_connection: bool = True,
        _db_execute: object = None,
    ):
        self.cursor_name = cursor_name
        self._conn_handle = conn_handle
        self._pool_handle = pool_handle
        self.page_size = page_size
        self._query = _db_query
        self._execute = _db_conn_execute
        self._release = _db_conn_release
        self._get_columns = _get_last_columns
        self._closed = False
        self._exhausted = False
        self.total_fetched: int = 0
        # When the cursor is created INSIDE a caller's transaction it borrows
        # that transaction's connection: FETCH/CLOSE route through
        # ``_query_handle`` (the transaction's effective handle, resolved by
        # ``acquireConnByHandle``) via ``_db_query``/``_db_execute``, and the
        # cursor never issues BEGIN/COMMIT/ROLLBACK or releases the connection —
        # the surrounding ``transaction()`` owns that lifecycle. When it owns its
        # own connection (no active transaction) ``query_handle`` is None and
        # its own pinned handle (``conn_handle``) carries FETCH, COMMIT and the
        # release.
        self._query_handle = query_handle
        self._owns_connection = owns_connection
        self._db_execute = _db_execute

    async def fetch_page(self) -> list[dict[str, object]]:
        """Fetch the next page of rows from the server-side cursor.

        Returns a list of dicts (column_name → value), or empty list if exhausted.
        Uses FETCH N FROM cursor — the database maintains position.
        """
        if self._closed or self._exhausted:
            return []

        # Borrowed cursor: FETCH on the transaction's effective handle. Owned
        # cursor: its own pinned handle.
        pinned_h = (
            self._query_handle if self._query_handle is not None else self._conn_handle
        )
        fetch_sql = f'FETCH {self.page_size} FROM "{self.cursor_name}"'
        # Classify a FETCH failure into the unified typed hierarchy, matching
        # every other query path.
        raw_rows = _classify_call(lambda: self._query(pinned_h, fetch_sql, []))()

        if not raw_rows:
            self._exhausted = True
            return []

        if len(raw_rows) < self.page_size:
            self._exhausted = True

        self.total_fetched += len(raw_rows)

        # Convert tuples to dicts
        cols = self._get_columns()
        col_names = (
            [c[0] for c in cols] if cols else [str(i) for i in range(len(raw_rows[0]))]
        )
        return [dict(zip(col_names, row)) for row in raw_rows]

    async def close(self) -> None:
        """Close the cursor, commit the transaction, and release the connection back to pool."""
        if self._closed:
            return
        self._closed = True
        if not self._owns_connection:
            # Borrowed the surrounding transaction's connection: CLOSE the cursor
            # only. The transaction owns BEGIN/COMMIT/ROLLBACK and the connection
            # release — committing or releasing here would break it. Best-effort:
            # if the transaction already aborted, CLOSE fails harmlessly.
            with suppress(Exception):
                self._db_execute(self._query_handle, f'CLOSE "{self.cursor_name}"', [])
            return
        try:
            self._execute(self._conn_handle, f'CLOSE "{self.cursor_name}"', [])
            self._execute(self._conn_handle, "COMMIT", [])
        # blind-except: cursor teardown — if CLOSE/COMMIT fails (aborted tx, dead conn) we roll back best-effort; the connection is always released in the finally, so nothing leaks.
        except Exception:
            with suppress(Exception):
                self._execute(self._conn_handle, "ROLLBACK", [])
        finally:
            with suppress(Exception):
                self._release(self._conn_handle)

    @property
    def is_exhausted(self) -> bool:
        return self._exhausted

    async def pages(self):
        """Async generator that yields CursorPage objects.

        Auto-closes the cursor and releases the pinned pool connection
        when iteration completes (exhausted or break).

        Usage:
            async for page in cursor.pages():
                print(f"Page {page.page_number}: {page.row_count} rows, last={page.is_last}")
                for row in page.rows:
                    process(row)
            # Connection is auto-released here
        """
        page_number = 0
        try:
            while True:
                rows = await self.fetch_page()
                if not rows:
                    return
                page_number += 1
                yield CursorPage(
                    rows=rows,
                    page_number=page_number,
                    row_count=len(rows),
                    total_fetched=self.total_fetched,
                    is_last=self._exhausted,
                )
        finally:
            await self.close()

    def __aiter__(self):
        """Async iterate over CursorPage objects.

        Usage:
            async for page in cursor:
                process(page.rows)
        """
        return self.pages()

    async def __aenter__(self) -> DatabaseServerCursor:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()


# ── The stdlib classes a decoded column IS ──────────────────────────────────
#
# A UUID and an INET column are built by the driver filling the class's slots,
# so nothing in `uuid` or `ipaddress` is read to CONSTRUCT one any more. Two
# things still read these classes on a per-row path: a CIDR column, which the
# driver hands to `ip_network` because a network is derived arithmetic rather
# than a slot to fill, and everything a caller does with a decoded value —
# `str(value)`, `value.version`, `value.packed`, a comparison, an `isinstance`
# that answers False. All of those walk the MRO and read what the class bodies
# declare: the address-width masks, the maximum prefix lengths, the format
# strings. On the free-threaded build each of those reads carries a shared
# reference count, and an `isinstance` that answers False walks the whole MRO
# tuple per check.
#
# The set is bounded and stated: the method resolution orders of these eight
# stdlib classes, each a class statement executed once at import of a stdlib
# module and therefore alive for the process. Pinning the MRO entries
# individually — rather than only the eight leaves — is what reaches the mask
# constants, which live in the private base classes' dicts and not in the
# concrete class's own.
for _decoded_class in (
    _uuid.UUID,
    _uuid.SafeUUID,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
):
    for _decoded_base in _decoded_class.__mro__:
        pin_class(_decoded_base)

del _decoded_class
del _decoded_base
